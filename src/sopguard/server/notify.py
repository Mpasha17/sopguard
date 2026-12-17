"""Escalation notifications: POST a short message to a webhook (generic JSON or Slack incoming webhook).

Delivery runs on a background thread with retries, so a slow or failing webhook never delays a decision.
Payloads carry ids, rule ids and SOP citations, never message text or tool arguments.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

log = logging.getLogger("sopguard.notify")


class EscalationNotifier:
    def __init__(
        self,
        url: str,
        fmt: str = "json",
        public_url: str = "",
        client: httpx.Client | None = None,
        attempts: int = 3,
        backoff_s: float = 1.0,
    ) -> None:
        self.url = url
        self.fmt = fmt
        self.public_url = public_url
        self.client = client or httpx.Client(timeout=10)
        self.attempts = attempts
        self.backoff_s = backoff_s
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sopguard-notify")

    def payload(self, review: dict[str, Any]) -> dict[str, Any]:
        d = review.get("decision") or {}
        cites = ", ".join(d.get("citations") or []) or "steer budget"
        link = f"{self.public_url}/ui#review={review['id']}" if self.public_url else ""
        text = (
            f":rotating_light: SOPGuard escalation in session {review['session_id']}: "
            f"{review.get('summary', '')} [{cites}]" + (f" - review: {link}" if link else "")
        )
        if self.fmt == "slack":
            return {"text": text}
        return {
            "event": "sopguard.escalation",
            "text": text,
            "review_id": review["id"],
            "session_id": review["session_id"],
            "decision_id": review.get("decision_id"),
            "rule_ids": review.get("rule_ids", []),
            "citations": d.get("citations") or [],
            "tool": review.get("tool"),
            "created_at": review.get("created_at"),
            "url": link,
        }

    def send(self, review: dict[str, Any]) -> None:
        self._pool.submit(self._deliver, self.payload(review))

    def _deliver(self, body: dict[str, Any]) -> bool:
        for attempt in range(1, self.attempts + 1):
            try:
                r = self.client.post(self.url, json=body)
                if r.status_code < 300:
                    return True
                retryable = r.status_code == 429 or r.status_code >= 500
                log.warning("escalation webhook returned %s", r.status_code, extra={"attempt": attempt})
                if not retryable:
                    return False
            except httpx.HTTPError as e:
                log.warning("escalation webhook failed: %s", type(e).__name__, extra={"attempt": attempt})
            time.sleep(self.backoff_s * 2 ** (attempt - 1))
        return False

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=False)
        self.client.close()
