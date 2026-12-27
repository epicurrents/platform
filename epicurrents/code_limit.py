"""A limit on wrong guesses for routes that let a caller in on a code alone.

Some routes, mostly a project's own, take a short code that a person reads off a screen: whoever knows it is let in
without an account. The request throttle (``epicurrents.throttle``) allows an address without an account a thousand
requests a minute, since a whole class or hospital can share one, and that is far too many tries at a short code. The
login lockouts (``user.lockout``) count against an account, and here there is none.

:class:`FailedCodeLimit` counts the wrong codes that come from one address and refuses further tries from it once there
are too many. Only wrong codes count, so a class that types its code correctly never meets the limit however many
people share the address, and the default leaves room for their typing errors::

    _JOIN_CODES = FailedCodeLimit("myproject.join")

    def join(request, code: str):
        _JOIN_CODES.check(request)
        session = Session.objects.filter(code=code).first()
        if session is None:
            _JOIN_CODES.record_failure(request)
            raise HttpError(404, "No such code")

The limit slows guessing and does not replace a long code. One address gets about ``failures`` tries per ``window``,
14,400 a day at the defaults; requests already past :meth:`~FailedCodeLimit.check` when the last one is counted are
still answered. An attacker may hold many addresses, and each code in use is another one to hit. Eight characters drawn
at random from 32 leave room for both; six digits do not.

An address that reaches the limit is refused with the right code too. Otherwise the refusal would tell a guesser which
code was right. A correct code does not clear the count either, or one known code would buy endless tries at the
others.

Unlike the request throttle this does not fail open: a cache error propagates and the request fails, as at login. The
count is as good as the cache: the production settings' Redis is shared by every worker, while the development default
keeps one per process and drops entries when it is full.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from django.core.cache import cache
from ninja.errors import HttpError

from epicurrents.security_log import get_client_ip, log_security_event
from epicurrents.throttle import client_network


@dataclass(frozen=True)
class FailedCodeLimit:
    """How many wrong codes one address may send to the routes that share a *scope*.

    ``scope`` names the kind of code, prefixed with the app or project (``"myproject.join"``). Every route that answers
    whether a code of that kind exists shares one, or each route is a fresh budget. It is written to the security log,
    so it never carries a code. ``failures`` wrong codes are allowed in ``window`` seconds, counted from the first of
    them; the address is refused for what is left of that time.
    """

    scope: str
    failures: int = 100
    window: int = 600

    def __post_init__(self):
        if self.failures < 1 or self.window < 1:
            raise ValueError("a failed-code limit needs at least one failure and one second")

    def check(self, request) -> None:
        """Raise 429 when the caller's address has used up its wrong codes. Call it before looking the code up."""
        if cache.get(self._key(request), 0) >= self.failures:
            raise HttpError(429, "Too many wrong codes from this network. Please try again later.")

    def record_failure(self, request) -> None:
        """Count one wrong code from the caller's address, and log it once when that reaches the limit.

        Call it for every code the route turns down, an expired or withdrawn one included. It does not raise, so the
        route gives its ordinary answer to the code that reached the limit, and the next one is refused.
        """
        key = self._key(request)
        cache.add(key, 0, timeout=self.window)
        try:
            count = cache.incr(key)
        except ValueError:
            # The key expired between the add and the incr, and its window with it.
            cache.add(key, 1, timeout=self.window)
            count = 1
        if count == 1:
            # Redis makes a key that expired just before the incr anew, without an expiry, which would never let go.
            cache.touch(key, self.window)
        if count == self.failures:
            log_security_event(
                "auth.code_lockout",
                ip=get_client_ip(request),
                scope=self.scope,
                failures=self.failures,
                window_seconds=self.window,
            )

    def _key(self, request) -> str:
        """The counter's cache key: the scope and the address, an IPv6 one by its /64, hashed together."""
        identity = f"{self.scope} {client_network(get_client_ip(request))}"
        return f"code_failures:{hashlib.sha256(identity.encode()).hexdigest()[:32]}"
