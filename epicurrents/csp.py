"""Variants of the deployment's Content-Security-Policy for responses that need one source more than the rest.

``SecurityHeadersMiddleware`` puts ``settings.CONTENT_SECURITY_POLICY`` on every response that does not already carry a
policy, so a view that needs a different one sets its own. Starting from the configured policy keeps whatever the
deployment added to it, and keeps the relaxation on the one response.
"""

import secrets
from collections.abc import Callable

from django.conf import settings


def extend(directives: list[str], name: str, source: str) -> None:
    """Add *source* to directive *name*, deriving the directive from default-src when the policy has none.

    Naming the directive keeps the addition from opening more than that one
    fetch type, which widening default-src would.
    """
    for i, directive in enumerate(directives):
        if directive.split()[0] == name:
            if source not in directive.split():
                directives[i] = f"{directive} {source}"
            return
    default = next((d for d in directives if d.split()[0] == "default-src"), "default-src 'self'")
    directives.append(f"{name} {' '.join(default.split()[1:])} {source}")


def replace(directives: list[str], name: str, value: str) -> None:
    """Set directive *name* to *value*, replacing the policy's own sources for it."""
    for i, directive in enumerate(directives):
        if directive.split()[0] == name:
            directives[i] = f"{name} {value}"
            return
    directives.append(f"{name} {value}")


def varied_policy(change: Callable[[list[str]], None]) -> tuple[str, str] | None:
    """The ``(header, value)`` of the configured policy after *change* edited its directives; ``None`` when CSP is off."""
    policy = (getattr(settings, "CONTENT_SECURITY_POLICY", "") or "").strip()
    directives = [d.strip() for d in policy.split(";") if d.strip()]
    if not directives:
        return None
    change(directives)
    report_only = bool(getattr(settings, "CSP_REPORT_ONLY", True))
    header = "Content-Security-Policy-Report-Only" if report_only else "Content-Security-Policy"
    return header, "; ".join(directives)


def _allow_nonce(directives: list[str], nonce: str) -> None:
    # A deployment that allows 'unsafe-inline' itself needs no nonce, and with one a browser would ignore the allowance.
    script_src = next((d for d in directives if d.split()[0] == "script-src"), "")
    if "'unsafe-inline'" not in script_src.split():
        extend(directives, "script-src", f"'nonce-{nonce}'")


def with_inline_scripts(render: Callable[[str], object]):
    """The response *render* builds, allowed to run the inline ``<script nonce="…">`` tags it carries.

    *render* gets a nonce made for this one response. The response must not be cached: a nonce served twice is one an
    injected script can know.
    """
    nonce = secrets.token_urlsafe(16)
    response = render(nonce)
    policy = varied_policy(lambda directives: _allow_nonce(directives, nonce))
    if policy:
        response[policy[0]] = policy[1]
    return response
