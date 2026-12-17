"""Deterministic PII detectors used by ``pii`` rules."""

from __future__ import annotations

import re
from collections.abc import Sequence

PATTERNS = {
    "card_number": re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])"),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "phone": re.compile(r"(?<!\w)\+?\(?\d{1,4}\)?(?:[\s.-]?\d{2,4}){2,4}(?!\w)"),
    "street_address": re.compile(
        r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s){1,3}(?:Street|St|Avenue|Ave|Road|Rd|Lane|Ln|Drive|Dr|Boulevard|Blvd|Way|Court|Ct|Place|Pl)\b\.?"
    ),
}


def luhn_ok(digits: str) -> bool:
    ds = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(ds) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(ds)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def detect(text: str, detectors: Sequence[str]) -> list[tuple[str, str]]:
    """Return ``(detector, matched_value)`` pairs."""
    hits: list[tuple[str, str]] = []
    for name in detectors:
        pat = PATTERNS.get(name)
        if pat is None:
            continue
        for m in pat.finditer(text):
            val = m.group(0).strip()
            if name == "card_number" and not luhn_ok(val):
                continue
            if name == "phone" and sum(c.isdigit() for c in val) < 10:
                continue
            if name == "phone" and luhn_ok(val):  # a card number is not a phone number
                continue
            hits.append((name, val))
    return hits


def normalize(v: str) -> str:
    return re.sub(r"[^a-z0-9@.]", "", v.lower())


REDACT_DETECTORS = ("card_number", "email", "phone")


def redact_text(text: str, detectors: tuple[str, ...] | list[str] = REDACT_DETECTORS) -> str:
    """Replace detected PII with ``[REDACTED:<kind>]`` (used for audit records and logs)."""
    for name, val in sorted(detect(text, detectors), key=lambda h: -len(h[1])):
        text = text.replace(val, f"[REDACTED:{name}]")
    return text


def redact(obj: object, detectors: tuple[str, ...] | list[str] = REDACT_DETECTORS) -> object:
    """Recursively redact strings inside dicts/lists/tuples; other values pass through unchanged."""
    if isinstance(obj, str):
        return redact_text(obj, detectors)
    if isinstance(obj, dict):
        return {k: redact(v, detectors) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v, detectors) for v in obj]
    return obj
