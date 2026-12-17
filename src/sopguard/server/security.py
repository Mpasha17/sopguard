"""API-key authentication, reviewer authorisation, rate limiting and request-size limits."""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
import time
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send


def key_id(key: str) -> str:
    """Stable, non-reversible id for a key (safe to log)."""
    return "key_" + hashlib.sha256(key.encode()).hexdigest()[:10]


@dataclass(frozen=True)
class Principal:
    id: str  # key id, or "anonymous" when auth is off
    reviewer: bool
    authenticated: bool
    tenant: str | None = None  # set when the key is bound to one tenant


class Authenticator:
    """Checks ``x-api-key`` / ``x-sopguard-key`` / ``Authorization: Bearer`` against configured keys in constant time.

    With no keys configured, auth is off and every caller is an anonymous reviewer (local development only;
    the service logs a warning at startup).
    """

    def __init__(
        self, api_keys: list[str], reviewer_keys: list[str], tenant_keys: dict[str, str] | None = None
    ) -> None:
        self.reviewer_keys = list(reviewer_keys)
        self.tenant_keys = dict(tenant_keys or {})  # key -> tenant
        self.api_keys = list(dict.fromkeys(list(api_keys) + self.reviewer_keys + list(self.tenant_keys)))

    @property
    def enabled(self) -> bool:
        return bool(self.api_keys)

    @staticmethod
    def _match(candidate: str, keys: list[str]) -> bool:
        found = False
        for k in keys:  # compare against every key so timing does not reveal which one matched
            found |= hmac.compare_digest(candidate.encode(), k.encode())
        return found

    def authenticate(self, headers: Any, allow_bearer: bool = True) -> Principal | None:
        if not self.enabled:
            return Principal("anonymous", reviewer=True, authenticated=False)
        cand = headers.get("x-sopguard-key") or headers.get("x-api-key") or ""
        if not cand and allow_bearer:
            auth = headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                cand = auth[7:].strip()
        if not cand or not self._match(cand, self.api_keys):
            return None
        reviewer = self._match(cand, self.reviewer_keys) if self.reviewer_keys else True
        tenant = next((t for k, t in self.tenant_keys.items() if hmac.compare_digest(cand.encode(), k.encode())), None)
        return Principal(key_id(cand), reviewer=reviewer, authenticated=True, tenant=tenant)


class RateLimiter:
    """Token bucket per client: ``per_minute`` requests, bursting up to the same number."""

    def __init__(self, per_minute: int, max_clients: int = 50_000) -> None:
        self.rate = per_minute / 60.0
        self.capacity = float(per_minute)
        self.max_clients = max_clients
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.capacity > 0

    def hit(self, client: str) -> float:
        """Consume one token. Returns 0 if allowed, else the seconds to wait."""
        if not self.enabled:
            return 0.0
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(client, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            if tokens >= 1:
                self._buckets[client] = (tokens - 1, now)
                wait = 0.0
            else:
                self._buckets[client] = (tokens, now)
                wait = (1 - tokens) / self.rate
            if len(self._buckets) > self.max_clients:  # drop the idlest buckets
                for k, _ in sorted(self._buckets.items(), key=lambda kv: kv[1][1])[: self.max_clients // 10]:
                    self._buckets.pop(k, None)
            return wait


class BodySizeLimit:
    """ASGI middleware: reject request bodies over ``max_bytes`` with 413 (checks Content-Length and streamed bodies)."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.max_bytes <= 0:
            await self.app(scope, receive, send)
            return
        for k, v in scope.get("headers", []):
            if k == b"content-length":
                try:
                    too_big = int(v) > self.max_bytes
                except ValueError:
                    too_big = True
                if too_big:
                    await _reject(send, self.max_bytes)
                    return
        seen = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > self.max_bytes:
                    raise _TooLarge()
            return msg

        async def tracking_send(msg: Message) -> None:
            nonlocal started
            if msg["type"] == "http.response.start":
                started = True
            await send(msg)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _TooLarge:
            if not started:
                await _reject(send, self.max_bytes)


class _TooLarge(Exception):
    pass


async def _reject(send: Send, limit: int) -> None:
    body = ('{"detail":"request body exceeds ' + str(limit) + ' bytes"}').encode()
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": body})


def retry_after_header(wait: float) -> dict[str, str]:
    return {"Retry-After": str(max(1, math.ceil(wait)))}
