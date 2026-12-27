"""Accounts confined to named routes, for a project that signs people in without giving them an account of their own.

⚠️ LOAD-BEARING: the only thing between a confined account and every route an ordinary account has. A path or method
taken for a named or open one, or the middleware lost from ``MIDDLEWARE``, gives it uploads, datasets and the user
search again, with no error anywhere. Contract test: user/tests/test_confinement.py. See
docs/agent-rules/load-bearing-files.md before editing.

A project that admits a browser on a code, such as a class joining a session, signs it in to an ordinary account, and
an ordinary account may upload recordings, make datasets, search for people and rename itself. The project confines such
accounts from its ``AppConfig.ready`` with :func:`register_confinement`: it says which accounts, and the routes they
use. Every other API request of theirs is refused, a route added to the platform later included.

The routes open before the user agreement is accepted are open to a confined account too
(:func:`user.agreement.is_open_route`): its auth state, the agreement itself, signing in, out and in as someone else,
resetting a password by email, dropping a push subscription, and the operational paths. An open route still decides for itself what the account may do there; confinement only takes away.

Only a session account can be confined. A request without one has no account, and its grants decide what it reaches.
"""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from django.http import JsonResponse
from django.urls import Resolver404, resolve

# The API mount shapes the audit middleware recognises, which every API mount has to match.
from epicurrents.middleware import _API_PATH_RE
from epicurrents.security_log import get_client_ip, log_security_event
from user.agreement import is_open_route

#: The response ``code`` of a refusal.
ACCOUNT_CONFINED = "account_confined"


@dataclass(frozen=True)
class Confinement:
    """Which accounts are confined, and the routes, as (compiled path pattern, methods), left to them."""

    applies_to: Callable
    routes: tuple[tuple[re.Pattern, frozenset[str]], ...]

    def allows(self, path: str, method: str) -> bool:
        """Whether an account confined by this one may call ``path`` with ``method``."""
        return any(method in methods and pattern.match(path) for pattern, methods in self.routes)


_CONFINEMENTS: dict[str, Confinement] = {}


def register_confinement(name: str, applies_to: Callable, routes: Iterable[tuple[str, Iterable[str]]]) -> None:
    """Confine the accounts ``applies_to(user)`` answers true for to ``routes``. Called from ``AppConfig.ready``.

    ``name`` identifies the confinement in the security log; registering a name again replaces it. ``routes`` are pairs
    of a regular expression, matched against the whole path, and the HTTP methods allowed on it. An account that more
    than one confinement covers reaches only what all of them allow.

    ``applies_to`` is asked on every API request to a route the confinement does not allow, by every signed-in account,
    so keep it to an indexed query. An error in it fails the request rather than letting it through.
    """
    compiled = []
    for pattern, methods in routes:
        if isinstance(methods, str) or not (methods := frozenset(method.upper() for method in methods)):
            raise ValueError(f"The route {pattern!r} of the confinement {name!r} must list its methods.")
        compiled.append((re.compile(rf"(?:{pattern})\Z"), methods))
    _CONFINEMENTS[name] = Confinement(applies_to=applies_to, routes=tuple(compiled))


def refusing_confinement(user, path: str, method: str) -> str | None:
    """The name of the confinement that keeps ``user`` from calling ``path`` with ``method``, or ``None``."""
    if not _CONFINEMENTS or not _API_PATH_RE.match(path) or is_open_route(path, method):
        return None
    for name, confinement in _CONFINEMENTS.items():
        # The routes first: they cost no query, and most requests of a confined account are to them.
        if not confinement.allows(path, method) and confinement.applies_to(user):
            return name
    return None


def _route_of(path: str) -> str | None:
    """The URL pattern ``path`` matches, for the log: the path itself may carry a project's code or token."""
    try:
        return resolve(path).route
    except Resolver404:
        return None


class ConfinedAccountMiddleware:
    """Answer 403 to an API request that a confined account makes to a route its confinement does not name.

    Runs after ``AuthenticationMiddleware``, which it reads, and before ``ApiActivityLoggingMiddleware``, so a refusal
    writes no ``Activity`` row. It is logged as a security event instead.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if not _CONFINEMENTS or user is None or not user.is_authenticated:
            return self.get_response(request)
        name = refusing_confinement(user, request.path_info, request.method)
        if name is None:
            return self.get_response(request)
        log_security_event(
            "permission.confined_account_refused",
            actor_id=user.pk,
            confinement=name,
            method=request.method,
            route=_route_of(request.path_info),
            ip=get_client_ip(request),
        )
        response = JsonResponse({"detail": "This account cannot use this.", "code": ACCOUNT_CONFINED}, status=403)
        # The refusal returns before the inner middleware that would set it.
        response["Cache-Control"] = "no-store"
        return response
