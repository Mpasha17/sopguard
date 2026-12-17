"""Audit log of every supervisor decision.

Records go to up to three places: a bounded in-memory window (for quick lookups and the demo), an append-only
JSONL file, and a SQLite :class:`~sopguard.storage.Store` (queryable, survives restarts). With
``redact=True`` card numbers, emails and phone numbers in arguments, messages and violation details are replaced
by ``[REDACTED:<kind>]`` *before* anything is written, so the log itself never holds them.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sopguard.runtime import pii
from sopguard.runtime.decision import Decision

if TYPE_CHECKING:
    from sopguard.storage import Store

_REDACT_FIELDS = ("args", "message", "violations", "guidance", "note")


class AuditLog:
    def __init__(
        self,
        path: str | Path | None = None,
        policy_hash: str = "",
        *,
        store: Store | None = None,
        redact: bool = False,
        max_records: int | None = 50_000,
        tenant: str | None = None,
        mode: str | None = None,
    ) -> None:
        self.tenant = tenant
        self.mode = mode
        self.path = Path(path) if path else None
        self.policy_hash = policy_hash
        self.store = store
        self.redact = redact
        self.records: deque[dict[str, Any]] = deque(maxlen=max_records)
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def to_record(self, decision: Decision) -> dict[str, Any]:
        rec = decision.model_dump(mode="json")
        rec["policy_hash"] = self.policy_hash
        rec["citations"] = decision.citations()
        if self.tenant:
            rec["tenant"] = self.tenant
        if self.mode:
            rec["mode"] = self.mode
        if self.redact:
            for k in _REDACT_FIELDS:
                if rec.get(k):
                    rec[k] = pii.redact(rec[k])
            rec["redacted"] = True
        return rec

    def write(self, decision: Decision) -> dict[str, Any]:
        rec = self.to_record(decision)
        with self._lock:
            self.records.append(rec)
            if self.path:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, default=str) + "\n")
        if self.store is not None:
            self.store.add_decision(rec)
        return rec

    def for_session(self, session_id: str) -> list[dict[str, Any]]:
        if self.store is not None:
            return self.store.decisions(session_id=session_id, limit=10_000, tenant=self.tenant)
        return [r for r in self.records if r["session_id"] == session_id]

    def summary(self) -> dict[str, int]:
        if self.store is not None:
            return self.store.decision_counts(tenant=self.tenant)
        out: dict[str, int] = {}
        for r in self.records:
            out[r["action"]] = out.get(r["action"], 0) + 1
        return out
