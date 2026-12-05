"""Bound anonymous OAuth registration and request bodies before persistence."""
from collections import Counter, deque
import ipaddress
import math
import threading
import time
from typing import Any, Iterable, Sequence

from starlette.responses import JSONResponse


_TrustedNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_trusted_proxies(
    proxies: Sequence[str] | Iterable[str] | str | None,
) -> tuple[_TrustedNetwork, ...]:
    """Parse trusted reverse-proxy IPs or CIDRs, rejecting malformed entries."""
    if proxies is None:
        return ()
    if isinstance(proxies, str):
        raw_items = [item.strip() for item in proxies.split(",") if item.strip()]
    else:
        raw_items = []
        for item in proxies:
            if isinstance(item, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
                raw_items.append(str(item))
            else:
                text = str(item).strip()
                if text:
                    raw_items.append(text)
    networks: list[_TrustedNetwork] = []
    for entry in raw_items:
        networks.append(ipaddress.ip_network(entry, strict=False))
    return tuple(networks)


def _ip_in_trusted(
    raw: str, trusted: tuple[_TrustedNetwork, ...],
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return None
    if any(address in network for network in trusted):
        return address
    return None


def client_ip_from_scope(
    scope: dict[str, Any],
    trusted_proxies: tuple[_TrustedNetwork, ...] = (),
) -> str:
    """Return the effective client IP for rate-limiting and throttle keying.

    When ``trusted_proxies`` is empty, forwarded headers are never trusted and
    the direct socket peer address is always returned. When the direct peer is
    a configured trusted reverse proxy (for example Caddy on a Docker bridge),
    the rightmost non-trusted valid IP in ``X-Forwarded-For`` is returned so
    external clients cannot spoof earlier hops and all users do not collapse
    into one reverse-proxy bucket.
    """
    peer = str((scope.get("client") or ("unknown",))[0]).strip() or "unknown"
    if not trusted_proxies or _ip_in_trusted(peer, trusted_proxies) is None:
        return peer
    forwarded_values: list[str] = []
    for name, value in scope.get("headers") or ():
        header_name = (
            name.decode("latin1") if isinstance(name, (bytes, bytearray)) else str(name)
        ).lower()
        if header_name == "x-forwarded-for":
            header_val = (
                value.decode("latin1")
                if isinstance(value, (bytes, bytearray))
                else str(value)
            )
            forwarded_values.append(header_val)
    if not forwarded_values:
        return peer
    hops = [
        hop.strip()
        for entry in forwarded_values
        for hop in entry.split(",")
        if hop.strip()
    ]
    for hop in reversed(hops):
        try:
            address = ipaddress.ip_address(hop)
        except ValueError:
            return peer
        if not any(address in network for network in trusted_proxies):
            return str(address)
    return peer


class RequestBodyLimitMiddleware:
    """Bound every HTTP body, including bodies without Content-Length.

    The per-route Content-Length checks are bypassable with chunked transfer
    encoding; this middleware reads the real stream with a hard cap and
    replays the buffered body to the app, so no handler can buffer an
    attacker-controlled unbounded body.
    """

    def __init__(self, app: Any, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        buffer = bytearray()
        total = 0
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                return
            chunk = bytes(message.get("body", b""))
            total += len(chunk)
            if total > self.max_bytes:
                response = JSONResponse(
                    status_code=413,
                    content={"detail": {"code": "request_too_large"}},
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
                await response(scope, receive, send)
                return
            buffer.extend(chunk)
            if not message.get("more_body", False):
                break
        body = bytes(buffer)
        replayed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay_receive, send)


class OAuthRegistrationLimitMiddleware:
    """Single-process ingress limit with bounded, expiring accounting.

    The supported hosted server uses one process. The catalog also enforces a
    durable total cap, serialized across processes; this limiter never writes
    one database row per attacker-controlled IP address.
    """

    protected_path = "/oauth/register"

    def __init__(self, app, *, global_limit=300, client_limit=20,
                 window_seconds=3600, clock=time.monotonic,
                 trusted_proxies: Sequence[str] | Iterable[str] | str | None = ()):
        self.app = app
        self.global_limit = global_limit
        self.client_limit = client_limit
        self.window_seconds = window_seconds
        self.clock = clock
        self.trusted_proxies = parse_trusted_proxies(trusted_proxies)
        self._requests = deque()
        self._clients = Counter()
        self._lock = threading.Lock()

    def _protected(self, scope) -> bool:
        return (scope.get("method") == "POST"
                and scope.get("path", "").rstrip("/") == self.protected_path)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self._protected(scope):
            await self.app(scope, receive, send)
            return
        client = client_ip_from_scope(scope, self.trusted_proxies)
        with self._lock:
            now = self.clock()
            while self._requests and self._requests[0][0] <= now - self.window_seconds:
                _, expired_client = self._requests.popleft()
                self._clients[expired_client] -= 1
                if not self._clients[expired_client]:
                    del self._clients[expired_client]
            blocked = (len(self._requests) >= self.global_limit
                       or self._clients[client] >= self.client_limit)
            retry_after = max(1, math.ceil(self.window_seconds))
            if not blocked:
                self._requests.append((now, client))
                self._clients[client] += 1
        if blocked:
            response = JSONResponse(
                {"error": "rate_limit_exceeded"}, status_code=429,
                headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class LoginRateLimitMiddleware(OAuthRegistrationLimitMiddleware):
    """Ingress limit for /auth/login: rejected requests never touch the catalog.

    The login throttle is keyed per (tenant, email), so a peer posting distinct
    syntactically-valid emails never approaches the failure lockout while each
    request inserts one durable auth_attempts row and pays a full scrypt
    verify. A per-peer ingress limit bounds both effects without writing any
    rejection rows of its own.
    """

    protected_path = "/auth/login"

    def __init__(self, app, *, global_limit=600, client_limit=60,
                 window_seconds=3600, clock=time.monotonic,
                 trusted_proxies: Sequence[str] | Iterable[str] | str | None = ()):
        super().__init__(
            app, global_limit=global_limit, client_limit=client_limit,
            window_seconds=window_seconds, clock=clock,
            trusted_proxies=trusted_proxies)


class SpectatorRateLimitMiddleware(OAuthRegistrationLimitMiddleware):
    """Per-IP and global sliding-window rate limiter for unauthenticated /api/v2/public/* spectator routes."""

    protected_prefix = "/api/v2/public/"

    def __init__(self, app, *, global_limit=1200, client_limit=120,
                 window_seconds=60, clock=time.monotonic,
                 trusted_proxies: Sequence[str] | Iterable[str] | str | None = ()):
        super().__init__(
            app, global_limit=global_limit, client_limit=client_limit,
            window_seconds=window_seconds, clock=clock,
            trusted_proxies=trusted_proxies)

    def _protected(self, scope) -> bool:
        path = str(scope.get("path", ""))
        return path.startswith(self.protected_prefix) or path == self.protected_prefix.rstrip("/")


def same_origin(origin: str, url: Any) -> bool:
    """Compare browser origins including scheme and effective port."""
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(origin)
        target = urlsplit(str(url))
        scheme = {"ws": "http", "wss": "https"}.get(target.scheme, target.scheme)
        return (parsed.scheme in {"http", "https"}
                and parsed.hostname is not None
                and not parsed.username and not parsed.password
                and not parsed.path and not parsed.query and not parsed.fragment
                and (parsed.scheme, parsed.hostname, parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80))
                == (scheme, target.hostname, target.port if target.port is not None else (443 if scheme == "https" else 80)))
    except ValueError:
        return False
