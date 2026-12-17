"""Semantic diff between two compiled policies (what an SOP change actually changes at runtime)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sopguard.policy.schema import Policy

_IGNORE = {"citation"}


@dataclass
class PolicyDiff:
    old_hash: str
    new_hash: str
    added: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    changed: list[dict[str, Any]] = field(default_factory=list)  # {"id", "changes": {field: [old, new]}}
    moved: list[dict[str, Any]] = field(default_factory=list)  # citation changes only
    settings: dict[str, list[Any]] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.moved or self.settings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_hash": self.old_hash,
            "new_hash": self.new_hash,
            "added": self.added,
            "removed": self.removed,
            "changed": self.changed,
            "moved": self.moved,
            "settings": self.settings,
        }

    def render(self) -> str:
        if self.empty:
            return f"No runtime changes ({self.old_hash} -> {self.new_hash})."
        lines = [f"Policy diff {self.old_hash} -> {self.new_hash}"]
        for r in self.added:
            lines.append(f"+ {r['id']:<34} [{r['type']}] -> {r.get('on_violation', '')}  {r.get('citation', '')}")
        for r in self.removed:
            lines.append(f"- {r['id']:<34} [{r['type']}]")
        for c in self.changed:
            lines.append(f"~ {c['id']}")
            for k, (a, b) in c["changes"].items():
                lines.append(f"    {k}: {a!r} -> {b!r}")
        for m in self.moved:
            lines.append(f"  {m['id']} moved: {m['from']!r} -> {m['to']!r}")
        for k, (a, b) in self.settings.items():
            lines.append(f"* {k}: {a!r} -> {b!r}")
        return "\n".join(lines)


def diff_policies(old: Policy, new: Policy) -> PolicyDiff:
    d = PolicyDiff(old.source_hash, new.source_hash)
    a = {r.id: r.model_dump(mode="json") for r in old.rules}
    b = {r.id: r.model_dump(mode="json") for r in new.rules}
    d.added = [b[k] for k in b if k not in a]
    d.removed = [a[k] for k in a if k not in b]
    for k in a.keys() & b.keys():
        changes = {
            f: [a[k].get(f), b[k].get(f)]
            for f in sorted(set(a[k]) | set(b[k]))
            if f not in _IGNORE and a[k].get(f) != b[k].get(f)
        }
        if changes:
            d.changed.append({"id": k, "changes": changes})
        if a[k].get("citation") != b[k].get("citation"):
            d.moved.append({"id": k, "from": a[k].get("citation"), "to": b[k].get("citation")})
    d.changed.sort(key=lambda c: c["id"])
    d.moved.sort(key=lambda c: c["id"])
    for key in ("name", "version", "tools", "lets", "budgets", "identity"):
        x, y = getattr(old, key), getattr(new, key)
        x = x.model_dump() if hasattr(x, "model_dump") else x
        y = y.model_dump() if hasattr(y, "model_dump") else y
        if x != y:
            d.settings[key] = [x, y]
    return d
