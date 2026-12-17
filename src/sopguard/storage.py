"""SQLite persistence for the audit log, session state and the human review queue.

One file holds everything a SOPGuard service needs to survive a restart:

* ``decisions``  every supervisor decision (the audit log), indexed by session, action and time;
* ``sessions``   the tracked task state of each conversation, so a restart or a second worker picks up where
  the last one stopped;
* ``reviews``    escalations waiting for a human, and what the human decided.

The schema is versioned with ``PRAGMA user_version`` and upgraded by :meth:`Store.migrate`, which runs on
open. Migrations are only ever appended to :data:`MIGRATIONS`, so an older database is upgraded in place.

SQLite in WAL mode fits a single host (one or more workers sharing a volume). For several hosts, use sticky
sessions or one replica per volume; see ``docs/OPERATIONS.md``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE IF NOT EXISTS decisions (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        ts REAL NOT NULL,
        action TEXT NOT NULL,
        kind TEXT NOT NULL,
        tool TEXT,
        rule_ids TEXT NOT NULL DEFAULT '',
        policy_hash TEXT NOT NULL DEFAULT '',
        record TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_decisions_session ON decisions(session_id, ts);
    CREATE INDEX IF NOT EXISTS ix_decisions_action ON decisions(action, ts);
    CREATE INDEX IF NOT EXISTS ix_decisions_ts ON decisions(ts);
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        state TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS ix_sessions_updated ON sessions(updated_at);
    CREATE TABLE IF NOT EXISTS reviews (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        decision_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        status TEXT NOT NULL,
        rule_ids TEXT NOT NULL,
        kind TEXT NOT NULL,
        tool TEXT,
        summary TEXT NOT NULL,
        record TEXT NOT NULL,
        resolved_at REAL,
        resolved_by TEXT,
        note TEXT
    );
    CREATE INDEX IF NOT EXISTS ix_reviews_status ON reviews(status, created_at);
    CREATE INDEX IF NOT EXISTS ix_reviews_session ON reviews(session_id)
    """,
    # 2: multi-tenant policies and policy versioning
    """
    ALTER TABLE decisions ADD COLUMN tenant TEXT NOT NULL DEFAULT 'default';
    ALTER TABLE reviews ADD COLUMN tenant TEXT NOT NULL DEFAULT 'default';
    CREATE INDEX IF NOT EXISTS ix_decisions_tenant ON decisions(tenant, ts);
    CREATE INDEX IF NOT EXISTS ix_reviews_tenant ON reviews(tenant, status, created_at);
    CREATE TABLE IF NOT EXISTS policy_versions (
        tenant TEXT NOT NULL,
        hash TEXT NOT NULL,
        name TEXT NOT NULL,
        version TEXT NOT NULL,
        rules INTEGER NOT NULL,
        source TEXT NOT NULL,
        fmt TEXT NOT NULL,
        created_at REAL NOT NULL,
        activated_at REAL NOT NULL,
        PRIMARY KEY (tenant, hash)
    )
    """,
]

REVIEW_STATUSES = ("pending", "approved", "rejected")


class Store:
    """Thread-safe SQLite store. ``path`` may be ``":memory:"`` for tests and throwaway services."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self.migrate()

    @classmethod
    def from_url(cls, url: str) -> Store:
        """``sqlite:///path/to.db``, ``sqlite://:memory:`` or a bare path."""
        for prefix in ("sqlite:///", "sqlite://"):
            if url.startswith(prefix):
                url = url[len(prefix) :]
                break
        return cls(url or ":memory:")

    # ------------------------------------------------------------------ schema
    @property
    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def migrate(self) -> int:
        """Apply pending migrations (safe with several processes at once). Returns the schema version."""
        with self._lock:
            for target, sql in enumerate(MIGRATIONS, start=1):
                if self.schema_version >= target:
                    continue
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if self.schema_version < target:  # re-check under the write lock
                        for stmt in sql.split(";"):
                            if stmt.strip():
                                self._conn.execute(stmt)
                        self._conn.execute(f"PRAGMA user_version = {target}")
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
            return self.schema_version

    def ping(self) -> bool:
        with self._lock:
            return bool(self._conn.execute("SELECT 1").fetchone()[0] == 1)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    # ------------------------------------------------------------------ decisions (audit log)
    def add_decision(self, rec: dict[str, Any]) -> None:
        rule_ids = ",".join(v.get("rule_id", "") for v in rec.get("violations") or [])
        self._exec(
            "INSERT OR REPLACE INTO decisions (id, session_id, ts, action, kind, tool, rule_ids, policy_hash, record, tenant)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                rec["id"],
                rec["session_id"],
                float(rec.get("ts") or time.time()),
                rec["action"],
                rec.get("kind", ""),
                rec.get("tool"),
                rule_ids,
                rec.get("policy_hash", ""),
                json.dumps(rec, default=str),
                rec.get("tenant") or "default",
            ),
        )

    def decisions(
        self,
        session_id: str | None = None,
        action: str | None = None,
        interventions_only: bool = False,
        rule_id: str | None = None,
        since: float | None = None,
        limit: int = 100,
        newest_first: bool = False,
        tenant: str | None = None,
    ) -> list[dict[str, Any]]:
        """The newest ``limit`` matching decisions, oldest first unless ``newest_first``."""
        where: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            where.append("session_id = ?")
            params.append(session_id)
        if action:
            where.append("action = ?")
            params.append(action)
        if interventions_only:
            where.append("action != 'allow'")
        if rule_id:
            where.append("(',' || rule_ids || ',') LIKE ?")
            params.append(f"%,{rule_id},%")
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if tenant is not None:
            where.append("tenant = ?")
            params.append(tenant)
        inner = "SELECT record, ts, rowid AS rid FROM decisions"
        if where:
            inner += " WHERE " + " AND ".join(where)
        order = "DESC" if newest_first else "ASC"
        sql = f"SELECT record FROM ({inner} ORDER BY ts DESC, rid DESC LIMIT ?) ORDER BY ts {order}, rid {order}"
        params.append(max(1, min(int(limit), 10_000)))
        return [json.loads(r[0]) for r in self._exec(sql, tuple(params)).fetchall()]

    def decision(self, decision_id: str) -> dict[str, Any] | None:
        row = self._exec("SELECT record FROM decisions WHERE id = ?", (decision_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def decision_counts(self, since: float | None = None, tenant: str | None = None) -> dict[str, int]:
        where: list[str] = []
        params: list[Any] = []
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if tenant is not None:
            where.append("tenant = ?")
            params.append(tenant)
        sql = "SELECT action, COUNT(*) FROM decisions" + (" WHERE " + " AND ".join(where) if where else "")
        return {a: int(n) for a, n in self._exec(sql + " GROUP BY action", tuple(params)).fetchall()}

    def rule_counts(self, since: float | None = None, tenant: str | None = None, limit: int = 20) -> dict[str, int]:
        """How often each rule fired (non-allow decisions), most frequent first."""
        where = ["action != 'allow'"]
        params: list[Any] = []
        if since is not None:
            where.append("ts >= ?")
            params.append(since)
        if tenant is not None:
            where.append("tenant = ?")
            params.append(tenant)
        counts: dict[str, int] = {}
        for (ids,) in self._exec("SELECT rule_ids FROM decisions WHERE " + " AND ".join(where), tuple(params)):
            for r in (ids or "").split(","):
                if r:
                    counts[r] = counts.get(r, 0) + 1
        return dict(sorted(counts.items(), key=lambda kv: -kv[1])[:limit])

    def purge_decisions(self, older_than: float) -> int:
        return int(self._exec("DELETE FROM decisions WHERE ts < ?", (older_than,)).rowcount)

    # ------------------------------------------------------------------ sessions
    def load_session(self, session_id: str) -> tuple[dict[str, Any], int] | None:
        row = self._exec("SELECT state, version FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return (json.loads(row[0]), int(row[1])) if row else None

    def session_version(self, session_id: str) -> int | None:
        row = self._exec("SELECT version FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return int(row[0]) if row else None

    def save_session(self, session_id: str, state: dict[str, Any]) -> int:
        """Upsert the state and return its new version."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (id, state, version, updated_at) VALUES (?, ?, 1, ?) "
                "ON CONFLICT(id) DO UPDATE SET state = excluded.state, version = sessions.version + 1, "
                "updated_at = excluded.updated_at",
                (session_id, json.dumps(state, default=str), time.time()),
            )
            row = self._conn.execute("SELECT version FROM sessions WHERE id = ?", (session_id,)).fetchone()
            return int(row[0])

    def delete_session(self, session_id: str) -> bool:
        return bool(self._exec("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount > 0)

    def purge_sessions(self, older_than: float) -> int:
        return int(self._exec("DELETE FROM sessions WHERE updated_at < ?", (older_than,)).rowcount)

    def count_sessions(self) -> int:
        return int(self._exec("SELECT COUNT(*) FROM sessions").fetchone()[0])

    # ------------------------------------------------------------------ review queue
    def add_review(self, decision: dict[str, Any], summary: str) -> dict[str, Any]:
        rid = "rev_" + uuid.uuid4().hex[:12]
        rule_ids = [v.get("rule_id", "") for v in decision.get("violations") or []]
        self._exec(
            "INSERT INTO reviews (id, session_id, decision_id, created_at, status, rule_ids, kind, tool, summary, record, tenant)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                rid,
                decision["session_id"],
                decision["id"],
                time.time(),
                "pending",
                ",".join(rule_ids),
                decision.get("kind", ""),
                decision.get("tool"),
                summary,
                json.dumps(decision, default=str),
                decision.get("tenant") or "default",
            ),
        )
        review = self.review(rid)
        assert review is not None
        return review

    @staticmethod
    def _review_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["rule_ids"] = [r for r in (d.get("rule_ids") or "").split(",") if r]
        d["decision"] = json.loads(d.pop("record"))
        return d

    def review(self, review_id: str) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return self._review_row(row) if row else None

    def reviews(
        self,
        status: str | None = "pending",
        session_id: str | None = None,
        limit: int = 100,
        tenant: str | None = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if tenant is not None:
            where.append("tenant = ?")
            params.append(tenant)
        if status:
            where.append("status = ?")
            params.append(status)
        if session_id:
            where.append("session_id = ?")
            params.append(session_id)
        sql = "SELECT * FROM reviews" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return [self._review_row(r) for r in self._exec(sql, tuple(params)).fetchall()]

    def resolve_review(self, review_id: str, status: str, by: str, note: str = "") -> dict[str, Any] | None:
        """Move a *pending* review to approved/rejected. None if it does not exist or was already resolved."""
        if status not in ("approved", "rejected"):
            raise ValueError(f"invalid review status {status!r}")
        cur = self._exec(
            "UPDATE reviews SET status = ?, resolved_at = ?, resolved_by = ?, note = ? WHERE id = ? AND status = 'pending'",
            (status, time.time(), by, note, review_id),
        )
        return self.review(review_id) if cur.rowcount else None

    def count_reviews(self, status: str = "pending", tenant: str | None = None) -> int:
        if tenant is None:
            return int(self._exec("SELECT COUNT(*) FROM reviews WHERE status = ?", (status,)).fetchone()[0])
        sql = "SELECT COUNT(*) FROM reviews WHERE status = ? AND tenant = ?"
        return int(self._exec(sql, (status, tenant)).fetchone()[0])

    # ------------------------------------------------------------------ policy versions
    def register_policy(
        self, tenant: str, hash_: str, name: str, version: str, rules: int, source: str, fmt: str
    ) -> dict[str, Any]:
        """Record a policy version (idempotent per tenant+hash) and mark it as the active one."""
        now = time.time()
        self._exec(
            "INSERT INTO policy_versions (tenant, hash, name, version, rules, source, fmt, created_at, activated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(tenant, hash) DO UPDATE SET activated_at = excluded.activated_at",
            (tenant, hash_, name, version, rules, source, fmt, now, now),
        )
        v = self.policy_version(tenant, hash_)
        assert v is not None
        return v

    def policy_versions(self, tenant: str) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT tenant, hash, name, version, rules, fmt, created_at, activated_at FROM policy_versions"
            " WHERE tenant = ? ORDER BY activated_at DESC",
            (tenant,),
        ).fetchall()
        out = [dict(r) for r in rows]
        for i, r in enumerate(out):
            r["active"] = i == 0
        return out

    def policy_version(self, tenant: str, hash_: str) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM policy_versions WHERE tenant = ? AND hash = ?", (tenant, hash_)).fetchone()
        return dict(row) if row else None
