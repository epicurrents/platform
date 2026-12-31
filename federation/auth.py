"""Federation authentication utilities.

⚠️ LOAD-BEARING — federated auth surface.
Every check in this file is a defense layer against cross-instance
authentication bypass.  Silent weakening of any single one
— removing the ``alg`` check, the ``aud`` literal match, the ``iat``
bounds, the signature verification, the SSRF guard, the strict TLS
context, the ``is_trusted`` gate, the ``jti`` replay cache, or the
request binding — opens a high-impact gap with no visible test
failure on the affected code path. See AGENTS.md → *Load-bearing
files* before modifying.

The contract tests are in ``federation/tests/test_auth.py`` and cover
the full surface: JWT verify failures (alg / sig / exp / aud / iat /
tampered), iat validation edge cases, replay detection, leeway
behaviour, fetch_peer_public_key (TLS context strictness, oversize
response cap, network errors), SSRF guard across all blocked IP
categories, local-key consistency, and parse_federation_auth issuer
normalisation.  Adding a new check here needs a matching contract
test; weakening an existing check should make a contract test fail.

Instance identity is established by an Ed25519 key pair.  The public key is
published at ``/.well-known/epicurrents-federation.json``; remote instances
fetch it to verify inbound JWT signatures.

Outbound requests carry ``Authorization: FederatedBearer <jwt>`` where the JWT
is signed with this instance's private key.  Remote instances verify it by
fetching and caching the public key from the well-known URL.

Key storage
-----------
Keys are stored as raw Ed25519 bytes encoded as URL-safe base64 (no padding) in
``FEDERATION_PUBLIC_KEY`` and ``FEDERATION_PRIVATE_KEY`` environment variables —
the same compact format used by VAPID keys.

JWT format
----------
Standard three-part JWT (header.payload.signature).  Algorithm: ``EdDSA``.

Payload claims:
    ``iss``  Issuing instance URL
    ``aud``  Intended recipient instance URL
    ``sub``  Remote user identifier (string PK on the remote instance)
    ``iat``  Issued-at timestamp (Unix seconds)
    ``exp``  Expiry timestamp (Unix seconds)
    ``jti``  Random nonce for replay detection (UUID4 hex)
    ``htm``  HTTP method the token authorises (upper-case)
    ``htp``  Decoded request path the token authorises
    ``bnd``  Digest over the remaining bound request context (see below)

Request binding
---------------
A token authorises **one request**, not a peer-user pair for a window.
Without ``htm`` / ``htp`` / ``bnd`` the token is an interchangeable bearer
credential: anyone who obtains one before it is spent can redirect it at a
different operation on a different object — a full-file download in place of
a metadata read — because nothing in the signature says what was asked for.
That makes TLS the authority rather than a second layer, which inverts the
design this module exists to hold up.

The claims are checked in :func:`parse_federation_auth` against the request
actually received. ``bnd`` covers request context that is not in the method
or the path but still changes what is served — today the ``Range`` header,
which decides *which bytes* a download returns. It is a digest rather than
the value itself so the claim set stays fixed-size as more context is bound.

Deliberately **not** bound: the absolute URI. ``aud`` is already matched
literally against this instance's ``FEDERATION_INSTANCE_URL``, so scheme and
host are covered without asking the receiver to reconstruct them from
forwarded headers behind the proxy overlay — a reconstruction that fails
opaquely (every federated request 401s) when the proxy configuration drifts.
The query string is likewise unbound, for the reason DPoP (RFC 9449) omits
it: intermediaries rewrite it. Anything in the query that changes what is
served belongs in ``bnd``.

Both ``create_jwt`` and ``verify_jwt`` take the binding inputs as *required*
keyword arguments. That is deliberate, and follows ``offload_file_response``
in :mod:`epicurrents.offload`: a new call site cannot acquire an unbound
token by not thinking about it, because there is no default to fall back to.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from epicurrents.outbound import RefuseRedirects

if TYPE_CHECKING:
    from federation.models import FederatedPeer


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Base64url helpers
# ---------------------------------------------------------------------------


def _b64_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------------------
# Key generation and loading
# ---------------------------------------------------------------------------


def generate_keypair() -> tuple[str, str]:
    """Generate a new Ed25519 key pair.

    Returns ``(public_b64, private_b64)`` as URL-safe base64 strings (43 chars
    each, no padding) suitable for storing in environment variables.
    """
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    private_raw = private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    public_raw = public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return _b64_encode(public_raw), _b64_encode(private_raw)


def load_private_key(b64: str) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from its URL-safe base64 representation."""
    return Ed25519PrivateKey.from_private_bytes(_b64_decode(b64))


def load_public_key(b64: str) -> Ed25519PublicKey:
    """Load an Ed25519 public key from its URL-safe base64 representation."""
    return Ed25519PublicKey.from_public_bytes(_b64_decode(b64))


def get_local_private_key() -> Ed25519PrivateKey:
    """Load this instance's private key from settings.

    Raises ``ValueError`` if ``FEDERATION_PRIVATE_KEY`` is not configured.
    """
    from django.conf import settings

    b64 = getattr(settings, "FEDERATION_PRIVATE_KEY", "").strip()
    if not b64:
        raise ValueError("FEDERATION_PRIVATE_KEY is not configured")
    return load_private_key(b64)


def get_local_public_key() -> Ed25519PublicKey:
    """Load this instance's public key from settings."""
    from django.conf import settings

    b64 = getattr(settings, "FEDERATION_PUBLIC_KEY", "").strip()
    if not b64:
        raise ValueError("FEDERATION_PUBLIC_KEY is not configured")
    return load_public_key(b64)


def get_local_instance_url() -> str:
    """Return the configured instance URL, or raise if not set."""
    from django.conf import settings

    url = getattr(settings, "FEDERATION_INSTANCE_URL", "").strip().rstrip("/")
    if not url:
        raise ValueError("FEDERATION_INSTANCE_URL is not configured")
    return url


def is_federation_configured() -> bool:
    """Return True if all three federation settings are non-empty."""
    from django.conf import settings

    return bool(
        getattr(settings, "FEDERATION_INSTANCE_URL", "").strip()
        and getattr(settings, "FEDERATION_PUBLIC_KEY", "").strip()
        and getattr(settings, "FEDERATION_PRIVATE_KEY", "").strip()
    )


def assert_local_keys_consistent() -> None:
    """Verify that ``FEDERATION_PUBLIC_KEY`` matches ``FEDERATION_PRIVATE_KEY``.

    Half-completed rotations — env file edited but service not restarted, or
    vice versa — silently leave the instance publishing a public key that does
    not match its outbound signatures.  Every peer then rejects this instance's
    JWTs with no obvious symptom on the local side.  Running this at startup
    catches the mismatch at the deploy that introduced it instead of at the
    next peer interaction.

    Silently returns when federation is not configured (the typical
    non-federated deployment).

    Raises:
        django.core.exceptions.ImproperlyConfigured: keys are configured but
        the public key does not match the one derived from the private key,
        or either key is malformed.
    """
    from django.core.exceptions import ImproperlyConfigured

    if not is_federation_configured():
        return

    try:
        priv = get_local_private_key()
        pub = get_local_public_key()
    except ValueError as exc:
        raise ImproperlyConfigured(f"Federation key configuration invalid: {exc}") from exc

    derived = priv.public_key().public_bytes_raw()
    configured = pub.public_bytes_raw()
    if derived != configured:
        raise ImproperlyConfigured(
            "FEDERATION_PUBLIC_KEY does not match the public key derived from "
            "FEDERATION_PRIVATE_KEY. This usually means a key rotation completed "
            "partially (env file edited, containers not recreated, or vice versa). "
            "Verify both env vars and recreate the containers (docker compose up -d, with "
            "COMPOSE_FILE set on production; a restart keeps the old values)."
        )

    # If a rotation overlap is announced, the NEXT pair must also be consistent.
    # Both halves are required together: NEXT public without NEXT private (or
    # vice versa) leaves the operator unable to promote.
    from django.conf import settings as _s

    next_pub_b64 = getattr(_s, "FEDERATION_PUBLIC_KEY_NEXT", "").strip()
    next_priv_b64 = getattr(_s, "FEDERATION_PRIVATE_KEY_NEXT", "").strip()
    if next_pub_b64 or next_priv_b64:
        if not (next_pub_b64 and next_priv_b64):
            raise ImproperlyConfigured(
                "FEDERATION_PUBLIC_KEY_NEXT and FEDERATION_PRIVATE_KEY_NEXT must "
                "be set together (rotation overlap) or both unset.  One is "
                "currently empty."
            )
        try:
            next_priv = load_private_key(next_priv_b64)
            next_pub = load_public_key(next_pub_b64)
        except ValueError as exc:
            raise ImproperlyConfigured(f"Federation NEXT key configuration invalid: {exc}") from exc
        if next_priv.public_key().public_bytes_raw() != next_pub.public_bytes_raw():
            raise ImproperlyConfigured(
                "FEDERATION_PUBLIC_KEY_NEXT does not match the public key derived "
                "from FEDERATION_PRIVATE_KEY_NEXT.  Re-run 'rotate_federation_keys "
                "--announce' to regenerate a consistent NEXT pair."
            )


# ---------------------------------------------------------------------------
# Request binding
# ---------------------------------------------------------------------------


def bound_path_from_url(url: str) -> str:
    """Return the bound path claim for a URL this instance is about to request.

    The issuing side of the comparison. Query and fragment are dropped (see the
    module docstring on why the query is not bound) and the path is
    percent-decoded exactly once, because a URL carries it encoded.

    Pairs with :func:`bound_path_from_request_path`, and the pair only agrees if
    each side decodes exactly once in total. Django has already decoded by the
    time the verifier sees a path, which is why that half must not decode again
    — a segment holding a literal ``%20`` reaches the wire as ``%2520`` and
    would otherwise resolve to ``%20`` here and to a space there.
    """
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    return path if path.startswith("/") else "/" + path


def bound_path_from_request_path(path: str) -> str:
    """Return the bound path claim for an inbound request's ``request.path``.

    The verifying side. Deliberately does **not** percent-decode: Django decodes
    ``request.path`` before any view sees it, so decoding again would consume a
    second layer the issuer never applied. See :func:`bound_path_from_url`.

    It also does not split off a query, which would be worse than useless here.
    Django puts the query in ``QUERY_STRING``, never in ``request.path``, so
    there is none to remove — while a path segment that arrived percent-encoded
    as ``%3F`` or ``%23`` has already been decoded to a literal ``?`` or ``#``,
    and splitting on it would silently discard the rest of the path. The issuer
    splits the raw URL, where those characters are genuine delimiters, and so
    keeps the whole path; the two halves must not disagree about that.
    """
    return path if path.startswith("/") else "/" + path


def _claim_fingerprint(value: object) -> str:
    """Return a short correlation hash of a peer-supplied claim, for log messages.

    Errors naming a claimed value — the algorithm, the audience, the request
    binding — reach ``log_security_event`` as the ``reason`` field, which is a
    permanent operator-visible stream. The claimed values are free text chosen
    by the sender: by whoever signed the token for a payload claim, and by
    anyone at all for ``alg``, since the header is checked before the signature.
    Echoing them verbatim would let that sender write arbitrary content — a
    name, an email address — into the stream, which the security-log rules
    forbid and no erasure path can reach. A truncated digest still lets a SIEM group repeated attempts from one
    source, which is the only thing the value was wanted for.

    Matches the ``email_hash`` / ``query_hash`` convention in
    :mod:`user.api.v1.ninja`.
    """
    return hashlib.sha256(str(value).encode()).hexdigest()[:16]


def compute_request_binding(*, range_header: str = "") -> str:
    """Return the ``bnd`` claim covering bound request context beyond method and path.

    Context that changes *what is served* but appears in neither the method nor
    the path belongs here. Today that is the ``Range`` header, which decides
    which bytes a download returns — an unbound token for a metadata read would
    otherwise be usable to pull an arbitrary byte range of the same object.

    Serialised as ``<key>=<value>`` pairs joined by ``\\n`` in a fixed key
    order, so adding a field later cannot silently change the digest of an
    existing one. A digest rather than the values themselves keeps the claim
    fixed-size as more context is bound.
    """
    payload = f"range={range_header.strip()}"
    return _b64_encode(hashlib.sha256(payload.encode()).digest())


# ---------------------------------------------------------------------------
# JWT creation and verification
# ---------------------------------------------------------------------------

# Clock-skew tolerance for the ``exp`` and ``iat`` checks. Federated peers run on
# independent machines; sub-second to multi-second skew between them is normal even
# with NTP. Without leeway, a brand-new token from a peer whose clock is one second
# ahead is rejected as already expired. 30 seconds is conservative enough that
# legitimate skew passes while still bounding replay value below the token lifetime.
DEFAULT_JWT_LEEWAY = 30

# Maximum acceptable age of an inbound token, from the verifier's perspective. The
# ``exp`` check alone bounds replay to whatever TTL the issuer chose, which could be
# larger than this instance is willing to accept. Capping ``iat`` age at the verifier
# side enforces a deployment-wide ceiling on token validity regardless of what the
# issuer claims.
DEFAULT_MAX_JWT_AGE = 60

# Lifetime of an outbound token, deliberately the same constant as the ceiling above:
# a receiver refuses a token older than DEFAULT_MAX_JWT_AGE whatever its ``exp`` says,
# so issuing longer-lived tokens would buy nothing and invite the two to drift apart.
DEFAULT_JWT_TTL = DEFAULT_MAX_JWT_AGE


def create_jwt(
    private_key: Ed25519PrivateKey,
    *,
    issuer: str,
    audience: str,
    subject: str,
    method: str,
    path: str,
    range_header: str = "",
    ttl: int = DEFAULT_JWT_TTL,
    jti: str | None = None,
) -> str:
    """Create a signed federation JWT bound to one specific request.

    A random ``jti`` (UUID4 hex) is generated for each token unless caller
    supplies one — the receiving instance uses ``jti`` to detect replays
    within the validity window (see :func:`parse_federation_auth`).

    ``method`` and ``path`` are required rather than defaulted because a token
    that authorises everything is precisely the failure this binding exists to
    prevent, and a default would let a new call site mint one without deciding
    to. Mint one token per request; a token is spent by its first use.

    Args:
        private_key: Ed25519 signing key.
        issuer: Canonical URL of the issuing instance (``iss`` claim).
        audience: Canonical URL of the target instance (``aud`` claim).
        subject: Remote user identifier on the issuing instance (``sub`` claim).
        method: HTTP method this token authorises, e.g. ``"GET"`` (``htm``).
        path: Request path or full URL this token authorises; query and fragment are
            discarded and the path is percent-decoded (``htp``).
        range_header: ``Range`` header value the request will carry, if any. Bound via
            ``bnd`` so a token minted for one byte range cannot fetch another.
        ttl: Token lifetime in seconds. Defaults to ``DEFAULT_JWT_TTL``, which is the age
            ceiling a receiver applies, so a longer value is refused on arrival anyway.
        jti: Optional explicit token id. Tests use this to forge collisions;
            production callers should let the default UUID4 stand.

    Returns:
        Compact serialised JWT string.
    """
    header = _b64_encode(json.dumps({"alg": "EdDSA", "typ": "JWT"}, separators=(",", ":")).encode())
    now = int(time.time())
    payload = _b64_encode(
        json.dumps(
            {
                "iss": issuer,
                "aud": audience,
                "sub": subject,
                "iat": now,
                "exp": now + ttl,
                "jti": jti if jti is not None else uuid.uuid4().hex,
                "htm": method.upper(),
                "htp": bound_path_from_url(path),
                "bnd": compute_request_binding(range_header=range_header),
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode()
    sig = _b64_encode(private_key.sign(signing_input))
    return f"{header}.{payload}.{sig}"


def _timestamp_claim(payload: dict, name: str) -> int:
    """Return the value of a mandatory time claim, or raise ``ValueError``.

    Only a JSON integer is accepted. A float, a numeric string or a boolean is
    refused rather than converted, since ``create_jwt`` emits integers and a
    lenient conversion would widen what a load-bearing check admits. So are the
    ``NaN`` and ``Infinity`` that ``json.loads`` accepts: every comparison with
    NaN is false, so an ``exp`` compared as received would never expire.
    """
    value = payload.get(name)
    if value is None:
        raise ValueError(f"JWT missing '{name}' claim")
    if isinstance(value, bool) or not isinstance(value, int):
        # ValueError rather than TypeError: every caller of verify_jwt catches ValueError alone.
        raise ValueError(f"JWT '{name}' claim is not a valid timestamp")  # noqa: TRY004
    return value


def verify_jwt(
    token: str,
    public_key: Ed25519PublicKey,
    *,
    audience: str,
    method: str,
    path: str,
    range_header: str = "",
    leeway: int = DEFAULT_JWT_LEEWAY,
    max_age: int = DEFAULT_MAX_JWT_AGE,
) -> dict:
    """Verify a federation JWT and return its payload.

    Validates: signature, ``alg``, ``exp`` (a present integer, with leeway),
    ``iat`` (a present integer, not in the future modulo leeway, not older than
    ``max_age + leeway``),
    ``aud``, and the request binding (``htm`` / ``htp`` / ``bnd``). Replay
    detection via ``jti`` is *not* done here — it is stateful and lives in
    :func:`parse_federation_auth`.

    The binding arguments are required for the same reason they are required on
    :func:`create_jwt`: a caller that omits them would be verifying a token
    against no request at all, which is not a check.

    Args:
        token: Compact serialised JWT string.
        public_key: Ed25519 key of the claimed issuer.
        audience: Expected ``aud`` claim value (this instance's URL).
        method: HTTP method of the request actually received.
        path: Path of the request actually received; normalised as on the issuing side.
        range_header: ``Range`` header of the request actually received, empty when absent.
        leeway: Seconds of tolerance applied to the ``exp`` and ``iat``
            time-bound checks, to absorb clock skew between peers. Defaults
            to ``DEFAULT_JWT_LEEWAY`` (30 s). Pass ``leeway=0`` for strict
            comparison (testing only — in production any non-zero skew between
            peers will cause sporadic "expired" failures on freshly-issued
            tokens).
        max_age: Maximum acceptable age of the token relative to its ``iat``
            claim. Defaults to ``DEFAULT_MAX_JWT_AGE`` (60 s) — a token whose
            ``iat`` is older than this is rejected even if its ``exp`` claims
            it should still be valid, capping the verifier's exposure to
            issuers that pick over-generous TTLs.

    Returns:
        Decoded payload dict, in which ``exp`` and ``iat`` are integers.

    Raises:
        ``ValueError`` on any failure (malformed token, bad signature, expired
        token, ``exp`` or ``iat`` missing, non-integer or out of bounds,
        audience or binding mismatch).
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed JWT: expected three dot-separated parts")

    header_enc, payload_enc, sig_enc = parts
    signing_input = f"{header_enc}.{payload_enc}".encode()

    try:
        header = json.loads(_b64_decode(header_enc))
    except Exception:
        raise ValueError("JWT header is not valid JSON")
    # Checked before anything reads a field: the header arrives before any signature
    # check, so a non-object here is input from anyone, and ``.get`` on it would escape
    # as an AttributeError. ValueError rather than TypeError, as every caller catches it alone.
    if not isinstance(header, dict):
        raise ValueError("JWT header is not a JSON object")  # noqa: TRY004

    if header.get("alg") != "EdDSA":
        # Defensive: Ed25519 verify will fail on a forged signature anyway, but
        # explicit alg rejection blocks ``alg: "none"`` style attacks and gives
        # operators a clearer diagnostic than "Invalid JWT signature".
        raise ValueError(f"JWT alg must be 'EdDSA', got claim-hash {_claim_fingerprint(header.get('alg'))}")

    try:
        public_key.verify(_b64_decode(sig_enc), signing_input)
    except InvalidSignature:
        raise ValueError("Invalid JWT signature")

    try:
        payload = json.loads(_b64_decode(payload_enc))
    except Exception:
        raise ValueError("JWT payload is not valid JSON")
    if not isinstance(payload, dict):
        raise ValueError("JWT payload is not a JSON object")  # noqa: TRY004

    now = int(time.time())

    # Token is expired iff ``now`` is past ``exp + leeway`` — i.e. the leeway
    # extends the validity window into the future from the issuer's claimed exp.
    exp = _timestamp_claim(payload, "exp")
    if exp + leeway < now:
        raise ValueError("JWT has expired")

    # ``iat`` is mandatory: ``create_jwt`` has always emitted it, and the
    # ``iat``-age check is the second axis of replay defense.  A token whose
    # ``iat`` claims to be in the future (modulo leeway) suggests a misconfigured
    # peer clock; one whose ``iat`` is older than ``max_age`` is a replay or an
    # over-generous issuer TTL — either way, reject.
    iat = _timestamp_claim(payload, "iat")
    if iat - leeway > now:
        raise ValueError("JWT 'iat' is in the future")
    if iat + max_age + leeway < now:
        raise ValueError("JWT 'iat' is too old")

    if payload.get("aud") != audience:
        raise ValueError(
            f"JWT audience mismatch: expected '{audience}', got claim-hash {_claim_fingerprint(payload.get('aud'))}"
        )

    # Request binding. Checked last so that a token failing both a time bound
    # and its binding reports the time bound — the more likely misconfiguration,
    # and the one whose message points at the real cause.
    #
    # Each claim is mandatory. Reading a missing one as "unbound, therefore
    # acceptable" would defeat the check: an attacker chooses which claims to
    # omit, so an optional check is one the attacker has already skipped.
    expected_htm = method.upper()
    expected_htp = bound_path_from_request_path(path)
    expected_bnd = compute_request_binding(range_header=range_header)

    if "htm" not in payload or "htp" not in payload or "bnd" not in payload:
        raise ValueError(
            "JWT is missing request binding claims (htm/htp/bnd); the issuing peer "
            "is running a release older than the one that made binding mandatory"
        )
    # The expected values are safe to name: this runs only on a matched Django
    # route, so they are a real endpoint and its opaque hash parameters. The
    # *claimed* values are free text from the token and are fingerprinted
    # instead — see :func:`_claim_fingerprint`.
    if payload.get("htm") != expected_htm:
        raise ValueError(
            f"JWT method binding mismatch: request is '{expected_htm}', "
            f"token authorises claim-hash {_claim_fingerprint(payload.get('htm'))}"
        )
    if payload.get("htp") != expected_htp:
        raise ValueError(
            f"JWT path binding mismatch: request is '{expected_htp}', "
            f"token authorises claim-hash {_claim_fingerprint(payload.get('htp'))}"
        )
    if payload.get("bnd") != expected_bnd:
        raise ValueError(
            "JWT request-context binding mismatch (bnd); Range header does not match the one the token authorises"
        )

    return payload


# ---------------------------------------------------------------------------
# Remote key fetching
# ---------------------------------------------------------------------------

WELL_KNOWN_PATH = "/.well-known/epicurrents-federation.json"

# A legitimate well-known response is ~100 bytes (a 43-char base64 key wrapped
# in JSON). 64 KiB is generous headroom while bounding a hostile or compromised
# peer that might stream gigabytes back.
MAX_WELL_KNOWN_RESPONSE_SIZE = 64 * 1024

# NAT64 translation prefixes — the well-known prefix (RFC 6052) and the
# local-use prefix (RFC 8215). Addresses inside them embed an IPv4 target
# that a NAT64 gateway connects to, which can be RFC 1918 space.
_NAT64_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


#: Prefix lengths that would reopen the guard wholesale rather than carve a hole in it.
#: Listing a default route is how "allow the one network I federate over" turns into
#: "allow anything" by accident, so it is refused with a pointer at the blunt override
#: that says the same thing out loud.
_DEFAULT_ROUTES = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))


def _allowed_peer_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Parse ``FEDERATION_ALLOWED_PEER_CIDRS`` into networks the guard will admit.

    Re-parsed on every call rather than cached. Peer checks are rare — registering a
    peer, refreshing a key — and a module-level cache would outlive a settings change
    in the same process, which is the opposite of what an operator narrowing the list
    expects.

    Raises:
        ImproperlyConfigured: an entry is not a CIDR, carries host bits, or is a
            default route.
    """
    from django.conf import settings
    from django.core.exceptions import ImproperlyConfigured

    networks = []
    for entry in getattr(settings, "FEDERATION_ALLOWED_PEER_CIDRS", ()) or ():
        entry = entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry)
        except ValueError as exc:
            raise ImproperlyConfigured(
                f"FEDERATION_ALLOWED_PEER_CIDRS entry {entry!r} is not a CIDR: {exc}. "
                "Give the network address rather than a host inside it (100.64.0.0/10, not 100.64.0.1/10)."
            ) from exc
        if network in _DEFAULT_ROUTES:
            raise ImproperlyConfigured(
                f"FEDERATION_ALLOWED_PEER_CIDRS entry {entry!r} is a default route, which disables the "
                "SSRF guard entirely. List the network you federate over, or set "
                "FEDERATION_ALLOW_PRIVATE_PEER_URLS=True if that is really what you mean."
            )
        networks.append(network)
    return tuple(networks)


def _check_url_is_safe(url: str) -> None:
    """Reject URLs that resolve to non-globally-routable addresses.

    Defends against SSRF: a compromised superuser could register a peer URL
    pointing at internal services (RDS, the cloud metadata endpoint at
    ``169.254.169.254``, localhost) and use ``fetch_peer_public_key`` to
    probe them.  Resolving the hostname and rejecting any non-global IP
    blocks the obvious cases.

    Does **not** defend against DNS rebinding (TOCTOU between resolution
    here and the connection inside :func:`open_url`).  That
    requires pinning the resolved IP for the urllib call, which is non-
    trivial and out of scope for the initial guard.

    Override via ``FEDERATION_ALLOW_PRIVATE_PEER_URLS = True`` for dev
    environments that legitimately federate against localhost — never in
    production.

    Raises:
        ValueError: the URL is one two parsers can read differently, its
            hostname is missing, DNS lookup failed, or any resolved address is
            not globally routable.
    """
    from django.conf import settings

    if getattr(settings, "FEDERATION_ALLOW_PRIVATE_PEER_URLS", False):
        return

    # The HTTP client parses the URL again. Where the two readings can differ, the host checked here is not the one
    # connected to: urllib3 ends the authority at a backslash, so ``https://127.0.0.1\\@public.example/`` is
    # public.example to urlparse and 127.0.0.1 to it, and both clients decode a percent-encoded host that urlparse
    # leaves as written. No legitimate address needs any of this.
    parts = urllib.parse.urlparse(url)
    unreadable = "\\" in url or not url.isascii() or any(c <= " " or c == "\x7f" for c in url)
    if unreadable or "@" in parts.netloc or "%" in parts.netloc:
        raise ValueError(
            "URL carries userinfo, a backslash, a space, a non-ASCII character or a percent-encoded host (SSRF guard)."
        )

    host = parts.hostname
    if not host:
        raise ValueError(f"URL has no hostname: {url}")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"DNS lookup failed for {host}: {exc}") from exc

    # Parsed before the loop so a malformed setting fails on its own terms rather than
    # once per resolved address, and so the error names the setting rather than the URL.
    allowed_networks = _allowed_peer_networks()

    for info in infos:
        addr = info[4][0]
        # Strip IPv6 zone identifier if present (e.g. "fe80::1%eth0").
        addr = addr.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue  # Skip unparseable entries; getaddrinfo returns dicts on some platforms
        # ``is_global`` is True only for globally-routable IPs.  Excludes
        # private (RFC 1918 / RFC 4193), loopback, link-local, multicast,
        # reserved, and unspecified.
        if not ip.is_global and not any(ip in network for network in allowed_networks):
            raise ValueError(
                f"URL {url} resolves to non-public address {addr} — refusing to fetch (SSRF guard). "
                "Add its network to FEDERATION_ALLOWED_PEER_CIDRS if this peer is reachable only over a "
                "private network this deployment is on."
            )
        # NAT64 prefixes report ``is_global=True`` in the stdlib, but a
        # local NAT64 gateway translates them onto arbitrary IPv4 targets
        # — including RFC 1918 space — so they re-open the hole the
        # is_global check closes. No legitimate peer URL resolves here.
        # Checked after the allowlist and never exempted by it: a listed CIDR
        # says "this network is mine", which a translation prefix never is.
        if any(ip in prefix for prefix in _NAT64_PREFIXES):
            raise ValueError(f"URL {url} resolves to NAT64-translated address {addr} — refusing to fetch (SSRF guard).")


def check_url_is_safe(url: str) -> None:
    """SSRF guard for any outbound URL the platform stores or fetches.

    Public entry point for callers outside the federation app (e.g. push
    subscription endpoints in ``notifications``) so the resolve-and-reject
    logic lives in one place. Delegates to ``_check_url_is_safe``; the
    ``FEDERATION_ALLOW_PRIVATE_PEER_URLS`` development override applies
    here too, which lets dev environments target localhost services.

    ``FEDERATION_ALLOWED_PEER_CIDRS`` applies here as well, despite naming
    peers: the guard is shared, so a deployment that carves out its overlay
    network for federation carves it out for every caller of this function.
    Worth knowing before adding one — the setting reads narrower than it is.

    Raises:
        ValueError: hostname missing, DNS lookup failed, or any resolved
            address is not globally routable.
    """
    _check_url_is_safe(url)


def _build_tls_context() -> ssl.SSLContext:
    """Build the SSL context used for outbound federation HTTP requests.

    Pins the security posture explicitly so it cannot silently regress: a
    future refactor that bypasses this helper (e.g. ``ssl._create_unverified_context()``)
    will diverge from the asserted invariant in ``test_tls_context_is_strict``.

    Modern Python's ``ssl.create_default_context()`` already returns a context
    with these settings; making them explicit is the point.
    """
    ctx = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def open_url(request, *, timeout: float):
    """Open an outbound federation request under the strict TLS context, following no redirect.

    ``urllib.request.urlopen`` follows a redirect to any address, so a peer that
    passed the SSRF guard could answer with one and have the platform fetch an
    internal address the guard refuses (3a-03). urllib also copies the
    ``Authorization`` header to the redirect's target. A peer is addressed by
    the URL it was registered under and has no reason to redirect.

    Raises ``urllib.error.HTTPError`` for a 3xx answer, as for a 4xx.
    """
    opener = urllib.request.build_opener(RefuseRedirects(), urllib.request.HTTPSHandler(context=_build_tls_context()))
    return opener.open(request, timeout=timeout)


def fetch_peer_public_key(instance_url: str, timeout: int | None = None) -> tuple[str, str]:
    """Fetch the peer's current and (optional) next public key.

    Contacts ``{instance_url}/.well-known/epicurrents-federation.json`` and
    returns ``(current, next)`` — ``next`` is an empty string when the peer is
    not announcing a rotation overlap.

    ``timeout`` defaults to ``FEDERATION_KEY_FETCH_TIMEOUT``, read here rather than
    at each call site so a deployment whose peer is slow to answer can raise it once.

    Both keys are validated as parseable Ed25519 keys before return; an
    advertised but malformed ``federation_public_key_next`` is treated as
    fatal, not silently dropped, so peer admins notice the typo.

    Raises:
        ``ValueError`` if the endpoint is unreachable, the response is
        malformed, exceeds ``MAX_WELL_KNOWN_RESPONSE_SIZE``, or either key
        cannot be parsed.
    """
    if timeout is None:
        from django.conf import settings

        timeout = getattr(settings, "FEDERATION_KEY_FETCH_TIMEOUT", 10)

    url = instance_url.rstrip("/") + WELL_KNOWN_PATH
    # SSRF guard runs before the request goes out — see ``_check_url_is_safe``
    # for the threat model.  Raises ValueError on a non-public target; that
    # propagates to the existing except-block below.
    _check_url_is_safe(url)
    try:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "epicurrents-federation/1",
            },
        )
        with open_url(req, timeout=timeout) as resp:
            # Read one byte past the cap so we can detect oversize responses.
            raw = resp.read(MAX_WELL_KNOWN_RESPONSE_SIZE + 1)
        if len(raw) > MAX_WELL_KNOWN_RESPONSE_SIZE:
            raise ValueError(f"Federation endpoint at {url} returned more than {MAX_WELL_KNOWN_RESPONSE_SIZE} bytes")
        data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise ValueError(
                f"Federation endpoint at {url} answered with a redirect ({exc.code}), which is not followed. "
                "Register the peer under the address it answers on."
            ) from exc
        raise ValueError(f"Could not reach federation endpoint at {url}: {exc}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Could not reach federation endpoint at {url}: {exc}") from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Failed to fetch federation key from {url}: {exc}") from exc

    key_b64 = data.get("federation_public_key", "")
    if not key_b64:
        raise ValueError(f"No 'federation_public_key' in response from {url}")

    try:
        load_public_key(key_b64)  # validate it parses
    except Exception as exc:
        raise ValueError(f"Invalid public key returned from {url}: {exc}") from exc

    # Optional rotation-overlap field.  Present iff the peer has set
    # FEDERATION_PUBLIC_KEY_NEXT on its side.
    next_key_b64 = data.get("federation_public_key_next", "")
    if next_key_b64:
        try:
            load_public_key(next_key_b64)
        except Exception as exc:
            raise ValueError(f"Invalid 'federation_public_key_next' returned from {url}: {exc}") from exc

    return key_b64, next_key_b64


# ---------------------------------------------------------------------------
# Inbound request authentication
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FederationAuthResult:
    """Outcome of validating an inbound ``FederatedBearer`` JWT.

    On success, ``peer`` and ``remote_user_id`` are populated and ``error`` is
    ``None``.  On failure, ``error`` carries ``(status_code, message)`` for HTTP
    wrappers that raise; ``peer`` is ``None`` and ``remote_user_id`` is empty.
    """

    peer: FederatedPeer | None
    remote_user_id: str
    error: tuple[int, str] | None

    @property
    def ok(self) -> bool:
        return self.error is None


def parse_federation_auth(request) -> FederationAuthResult:
    """Validate an inbound ``FederatedBearer`` JWT and return the outcome.

    Single source of truth for federation request authentication.  Wrappers in
    the API layers convert the result into either an HTTP error (raising) or a
    ``None`` sentinel (non-destructive).  The ``iss`` claim is normalised with
    ``.strip().rstrip("/")`` so peers whose ``FEDERATION_INSTANCE_URL`` has a
    trailing slash resolve to the same DB row on every code path.
    """
    # Lazy import: federation.models requires Django apps to be loaded, but
    # federation.auth is also imported by management commands during settings
    # discovery.
    from epicurrents.security_log import get_client_ip, log_security_event
    from federation.models import FederatedPeer

    def fail(code: int, msg: str, peer: FederatedPeer | None = None) -> FederationAuthResult:
        log_security_event(
            "federation.auth_failed",
            ip=get_client_ip(request),
            code=code,
            reason=msg,
            peer_url=peer.url if peer is not None else None,
            peer_id=peer.pk if peer is not None else None,
        )
        return FederationAuthResult(peer=None, remote_user_id="", error=(code, msg))

    if not is_federation_configured():
        return fail(403, "Federation is not enabled on this instance")

    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("FederatedBearer "):
        return fail(401, "FederatedBearer token required")

    token = auth_header[len("FederatedBearer ") :]

    parts = token.split(".")
    if len(parts) != 3:
        return fail(401, "Malformed federation token")

    try:
        payload_json = _b64_decode(parts[1])
        claims = json.loads(payload_json)
        issuer = claims.get("iss", "").strip().rstrip("/")
    except Exception:
        return fail(401, "Malformed federation token")

    if not issuer:
        return fail(401, "Federation token missing 'iss' claim")

    peer = FederatedPeer.objects.filter(url=issuer).first()
    if peer is None or not peer.is_trusted:
        return fail(401, "Unknown or untrusted federation peer", peer=peer)

    # During a rotation overlap, the peer may sign tokens with either of two
    # keys.  Try the current key first; if signature verification fails AND
    # the peer has advertised a ``public_key_next``, retry with that.  Errors
    # that are not signature-related (expired, wrong audience, malformed) are
    # not retried — those are not rotation symptoms.
    # The binding is derived from the request in hand, never from the token —
    # reading the expected values out of the claims would make every comparison
    # trivially true.
    bound_method = request.method
    bound_path = request.path
    bound_range = request.META.get("HTTP_RANGE", "")

    try:
        local_url = get_local_instance_url()
        public_key = load_public_key(peer.public_key)
        try:
            payload = verify_jwt(
                token,
                public_key,
                audience=local_url,
                method=bound_method,
                path=bound_path,
                range_header=bound_range,
            )
        except ValueError as exc:
            if "signature" not in str(exc).lower() or not peer.public_key_next:
                raise
            next_key = load_public_key(peer.public_key_next)
            payload = verify_jwt(
                token,
                next_key,
                audience=local_url,
                method=bound_method,
                path=bound_path,
                range_header=bound_range,
            )
    except ValueError as exc:
        return fail(401, str(exc), peer=peer)

    # Replay detection. ``verify_jwt`` has already bounded the token's age via
    # ``iat`` + ``exp``; the ``jti`` nonce cache catches replays *within* that
    # window, which the time checks alone cannot.
    jti = payload.get("jti", "")
    if not jti:
        # Mandatory. An absent claim cannot mean "skip the check": the sender
        # chooses what to send, so an optional check is one an attacker
        # replaying a captured token has already turned off.
        return fail(401, "Federation token missing 'jti' claim", peer=peer)
    # The last second at which this token still passes ``verify_jwt``, read from
    # its own claims, which ``verify_jwt`` has confirmed are integers.
    not_after = min(
        payload["exp"] + DEFAULT_JWT_LEEWAY,
        payload["iat"] + DEFAULT_MAX_JWT_AGE + DEFAULT_JWT_LEEWAY,
    )
    if not _check_and_remember_jti(jti, not_after=not_after):
        return fail(401, "JWT replay detected", peer=peer)

    return FederationAuthResult(
        peer=peer,
        remote_user_id=payload.get("sub", ""),
        error=None,
    )


def try_federation_auth(request) -> tuple[FederatedPeer, str] | None:
    """Non-raising wrapper around :func:`parse_federation_auth`.

    Returns ``(peer, remote_user_id)`` on success or ``None`` on any failure —
    suitable for endpoints that accept either session-authenticated users or
    federated peers and need to silently fall through when the request is not
    a federation request.

    Short-circuits when the request carries no ``FederatedBearer`` header:
    ``parse_federation_auth`` would otherwise emit ``federation.auth_failed``
    on every anonymous request to a dual-auth endpoint (e.g. the recordings
    list polled by HomeView), turning routine "you need to log in" 401s
    into a stream of security events on instances that don't run
    federation at all. Endpoints that *require* federation auth go
    through ``parse_federation_auth`` directly and keep the full
    audit-event surface.
    """
    auth_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not auth_header.startswith("FederatedBearer "):
        return None
    result = parse_federation_auth(request)
    return (result.peer, result.remote_user_id) if result.ok else None


# Key prefix for the nonce cache.  Bounded namespace so a future operator
# inspecting the Redis keyspace can grep for federation entries.
JTI_CACHE_PREFIX = "fed-jti:"

# Seconds a nonce is kept beyond the moment its token stops verifying, so a cache
# that expires a key slightly early cannot reopen the replay window at its edge.
JTI_CACHE_MARGIN = 5


def _check_and_remember_jti(jti: str, *, not_after: int) -> bool:
    """Atomically mark ``jti`` as seen. Returns False if it was already seen.

    Uses Django's cache, which is ``LocMemCache`` in dev/test and ``RedisCache``
    in production (per ``epicurrents/settings/production.py``). ``cache.add``
    is atomic across processes when backed by Redis — important because
    gunicorn runs multiple workers and a single-process LocMemCache would only
    protect within one worker.

    ``not_after`` is the last second, from the token's own ``iat`` and ``exp``,
    at which the token carrying ``jti`` would still pass ``verify_jwt``. The
    nonce is kept until then plus ``JTI_CACHE_MARGIN``; after that the time
    checks reject the token, so forgetting the nonce weakens nothing.

    The lifetime must be anchored to the token rather than to the moment it is
    first seen. When this instance's clock runs behind the issuer's, a fresh
    token arrives up to ``DEFAULT_JWT_LEEWAY`` seconds before its own ``iat``,
    and a lifetime counted from arrival would expire while the token is still
    verifiable. Required rather than defaulted, so a new caller cannot restore a
    fixed lifetime by omission.
    """
    from django.core.cache import cache

    key = f"{JTI_CACHE_PREFIX}{jti}"
    timeout = max(1, not_after - int(time.time())) + JTI_CACHE_MARGIN
    return bool(cache.add(key, 1, timeout=timeout))
