"""Global per-identity request-rate throttle for the REST API surface.

The auth endpoints already carry NAT-safe throttles (login per-username,
password-reset per-email, federation per-peer). This module adds a ceiling on
everything else — uploads, annotations, library, and the anonymous
``?share_token=`` read paths — so a single identity cannot flood the API or
enumerate share tokens unbounded.

The deployment population is the binding constraint. Instances serve NAT'd
shared-egress groups (a classroom annotating from one access point, a hospital
behind a corporate proxy) that all present as a single client IP, so a naive
per-IP throttle would lock out a whole room for one user's behaviour. A signed-in
caller is therefore counted per account alone. A caller without an account is
counted against the client IP always, under its own much higher ceiling
(``API_THROTTLE_IP_RATE``), and in addition against the share token it presents
from that IP and the session it holds, under the per-scope rates. The token is
counted per IP because a publicly listed one is everybody's: a bucket of its own
would let one client spend it for every other reader. The IP count is what binds an
enumeration: the token and the session cookie are values the caller picks, so a
bucket keyed on either alone is a fresh budget per request (0a-02). An IPv6 client is
counted by its /64, since it picks its own addresses within one. A session counts only when it
exists on the server.

Counting reuses the cache ``add`` + ``incr`` idiom from
``federation.limits`` — atomic across workers when backed by Redis, fine on
``LocMemCache`` single-process. Everything is gated by ``API_THROTTLE_ENABLED``
(off in development) and tuned through ``API_THROTTLE_RATES`` /
``API_THROTTLE_SCOPE_MAP`` / ``API_THROTTLE_IP_RATE``, all of which a project
plugin may override or zero out. A limit of ``0`` disables that tier.

The throttle fails **open**: any cache error or unexpected condition lets the
request through rather than 500-ing the API. For this feature degraded-but-
available is the correct failure direction — the cost of an outage on the happy
path outweighs the cost of a brief unthrottled window.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import time

from django.conf import settings
from django.core.cache import cache

from epicurrents.security_log import get_client_ip, log_security_event

logger = logging.getLogger(__name__)

# The API mount shape is the audit middleware's ``_API_PATH_RE``, read at call time because that module imports this
# one. One matcher means every mount the audit trail covers, plugin mounts (``/plugin/<name>/api/vN/``) included, is
# throttled too (0a-03).

# Cache-key prefix — namespaced so an operator inspecting Redis can grep it.
_PREFIX = "throttle:"
_WINDOW = 60


def _minute_bucket() -> str:
    """Return the current UTC minute as a string for cache-key bucketing."""
    return time.strftime("%Y%m%d%H%M", time.gmtime())


def _seconds_until_next_minute() -> int:
    """Return whole seconds remaining in the current minute bucket."""
    return _WINDOW - int(time.time()) % _WINDOW


def _scope_for_path(path: str) -> str:
    """Return the throttle scope for *path* from ``API_THROTTLE_SCOPE_MAP``.

    The map is an ordered sequence of ``(prefix, scope)`` pairs; the first
    matching prefix wins. Paths matching none fall to the ``"default"`` scope.
    """
    for prefix, scope in getattr(settings, "API_THROTTLE_SCOPE_MAP", ()):
        if path.startswith(prefix):
            return scope
    return "default"


def _identities(request) -> list[tuple[str, str]]:
    """Resolve the ``(kind, key)`` buckets the request is counted against.

    A signed-in user is one bucket, their account. Anyone else is counted against the client IP, then against the
    share token they present from it, then against their session where the server holds one. The token is stripped as
    the resolver strips it, or each padding of one token would be a bucket of its own. The token and the session key
    are hashed so neither credential lands in the cache keyspace raw.
    """
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return [("user", str(user.pk))]
    ip = _client_network(get_client_ip(request))
    buckets = [("ip", ip)]
    token = (request.GET.get("share_token") or "").strip()
    if token:
        buckets.append(("token", hashlib.sha256(f"{ip} {token}".encode()).hexdigest()[:32]))
    session_key = _existing_session_key(request)
    if session_key:
        buckets.append(("session", hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:32]))
    return buckets


def _client_network(ip: str | None) -> str:
    """What the address *ip* is counted as: itself, or for IPv6 its /64, the block one client picks its addresses from."""
    try:
        address = ipaddress.ip_address(ip or "")
    except ValueError:
        return ip or "unknown"
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.ip_network((int(address), 64), strict=False))


def _existing_session_key(request) -> str | None:
    """The request's session key when the server holds that session, else ``None``: a made-up cookie is no identity."""
    session = getattr(request, "session", None)
    session_key = getattr(session, "session_key", None)
    if not session_key:
        return None
    exists = getattr(session, "exists", None)
    if exists is None or not exists(session_key):
        return None
    return session_key


def _limit_for(kind: str, scope: str) -> int:
    """Return the per-minute request ceiling for an identity kind + scope.

    IP-keyed (unidentified) callers use the single high ``API_THROTTLE_IP_RATE``
    ceiling; identified callers use the per-scope ``API_THROTTLE_RATES`` value,
    falling back to the ``"default"`` scope rate. ``0`` means that tier is off.
    """
    if kind == "ip":
        return int(getattr(settings, "API_THROTTLE_IP_RATE", 0))
    rates = getattr(settings, "API_THROTTLE_RATES", {})
    return int(rates.get(scope, rates.get("default", 0)))


def _count(scope: str, kind: str, ident: str, path: str) -> int | None:
    """Count one request against one bucket; the ``Retry-After`` seconds when that bucket is over its limit."""
    limit = _limit_for(kind, scope)
    if limit <= 0:
        return None
    key = f"{_PREFIX}{scope}:{kind}:{ident}:{_minute_bucket()}"
    # Seed atomically then increment, mirroring federation.limits — the
    # minute-bucket TTL auto-expires stale counters if a worker crashes.
    cache.add(key, 0, timeout=_WINDOW + 5)
    try:
        count = cache.incr(key)
    except ValueError:
        # Race: the key expired between add and incr. Re-seed at 1.
        cache.add(key, 1, timeout=_WINDOW + 5)
        count = 1
    if count > limit:
        log_security_event(
            "throttle.rate_limited",
            scope=scope,
            identity_kind=kind,
            limit=limit,
            count=count,
            path=path,
        )
        return _seconds_until_next_minute()
    return None


def check_request_throttle(request) -> int | None:
    """Return a ``Retry-After`` second count if the request is over its limit.

    Returns ``None`` when the throttle is disabled, the path is not an API
    mount, the relevant tier's limit is ``0``, or the caller is within budget.
    Never raises — any failure resolving the cache returns ``None`` (fail open).
    """
    if not getattr(settings, "API_THROTTLE_ENABLED", False):
        return None
    try:
        from epicurrents.middleware import _API_PATH_RE

        path = request.path_info
        if not _API_PATH_RE.match(path):
            return None
        scope = _scope_for_path(path)
        for kind, ident in _identities(request):
            retry = _count(scope, kind, ident, path)
            if retry is not None:
                return retry
    except Exception:
        logger.exception("API throttle check failed; allowing the request.")
        return None
    return None
