"""Structured logger for security-relevant events.

⚠️ LOAD-BEARING — SIEM rule surface.
Three pieces of this module are operator-visible API that SIEM rules
pivot on:
1. The logger name ``"epicurrents.security"`` (line below) — log shippers
   filter on this name.
2. The structured-log key ``"security_event_type"`` (passed via
   ``extra=...``) — alert rules filter on this field.
3. The well-known set of ``event_type`` tokens enumerated below — rules
   match specific tokens like ``auth.login_failed``.
A silent rename of any of these — without coordinating the SIEM
configuration — leaves the application logging happily while every
downstream rule stops matching.  See AGENTS.md → *Load-bearing files*
before modifying.  The contract tests are
``epicurrents/tests/test_security_log_taxonomy.py`` (event-type set)
and ``epicurrents/tests/test_security_log_emission.py`` (logger name
and extra-key shape).

Emits WARNING entries to the ``epicurrents.security`` logger so that operators
can route them to a SIEM / log shipper (Loki, ELK, Sentry, Datadog, …) and
build alerting on top. The format is intentionally narrow: a stable
``event_type`` token plus structured ``extra`` fields. Avoid free-form
messages — pattern-matching downstream depends on the ``event_type`` set
remaining well-known.

Event types in current use:

- ``auth.login_failed`` — single failed login attempt (one entry per attempt).
- ``auth.login_lockout`` — failure threshold reached; the account is now in
  the lockout window.
- ``auth.login_blocked`` — login attempt during an active lockout.
- ``auth.code_lockout`` — one address sent as many wrong codes as
  ``epicurrents.code_limit`` allows and is refused until the window ends, for
  a route that lets a caller in on a code alone. Logged once per window, not
  per refused request. One is what a shared network's typing errors can
  cause; a run of them, or several addresses at once, is somebody guessing.
  Fields: ``ip``, ``scope`` (the kind of code, never the code), ``failures``,
  ``window_seconds``.
- ``auth.password_reset_rate_limited`` — repeated reset requests for one email.
- ``auth.2fa_failed`` — a second-factor code was rejected. ``actor_id``
  identifies the account; ``attempts`` counts consecutive failures at the login
  prompt, and ``phase="enrolment"`` marks the confirmation step instead, where
  a wrong code is an unscanned QR rather than a guess.
- ``auth.2fa_blocked`` — a code was submitted during an active lockout, the
  second-factor counterpart of ``auth.login_blocked``.
- ``auth.2fa_lockout`` — wrong second-factor codes reached the threshold, at
  the login prompt, an enrolment's confirmation or a step-up. ``actor_id``;
  ``lockouts`` counts the lockouts since the factor was last proven and
  ``lockout_seconds`` is how long this one lasts, doubling each time. Whoever
  causes one holds the account's password or a session of it, so one that is
  not the holder's own is a stolen credential. The address is on the
  ``auth.2fa_failed`` or ``auth.stepup_failed`` before it.
- ``auth.2fa_backup_used`` — a login consumed a recovery code rather than a
  generated one. Expected occasionally and worth watching in bulk: ``remaining``
  carries how many are left, and a run of these across accounts is what
  authenticator-stripping looks like.
- ``auth.2fa_enrolment_required`` — a correct password was refused a session
  because the deployment requires a second factor and the account has none.
  ``actor_id``. Not a failure: the login continues into enrolment. Worth a rule
  only as a volume signal — a sustained rise after either
  ``TWO_FACTOR_REQUIRED_*`` setting is switched on means accounts are meeting
  the requirement and not completing it.
- ``auth.2fa_enrolled`` — an account confirmed a second factor for itself.
  ``actor_id`` identifies it.
- ``auth.2fa_disabled`` — an account removed its own second factor, having
  re-confirmed its password. ``actor_id`` identifies it.
- ``auth.2fa_reset`` — an operator removed an account's second factor through
  the administration surface. ``actor_id`` is the operator, ``target_id`` the
  account. The intended use is a lost authenticator, and the reason to alert on
  it is that it is also how an attacker with an operator session would disarm
  an account before taking it over.
- ``auth.2fa_reauth_failed`` — a wrong password at the re-confirmation step
  guarding a change to an account's own second factor. ``actor_id`` identifies
  the session's account; a run of these means a hijacked session probing for
  the password rather than a user mistyping it.
- ``auth.oidc_denied`` — an OpenID Connect (external) login was rejected. The
  ``reason`` field carries the cause: ``provider_error``, ``state_mismatch``,
  ``invalid_token``, ``issuer_mismatch``, ``audience_mismatch``,
  ``tenant_mismatch``, ``nonce_mismatch``, ``domain_not_allowed``,
  ``auto_create_disabled``, ``inactive_user``, or ``provider_unavailable``.
  The ``provider`` field names the identity provider (e.g. ``entra``). No
  email / subject is logged — the reason token is sufficient.
- ``auth.password_reset_refused_external`` — a password-reset link was asked
  for, and withheld, for an account that signs in through an identity provider
  and has no local password. Confirming such a link would mint a password that
  bypasses the tenant and email-domain gates the provider login is subject to,
  so the request is answered ``ok`` like every other reset request and no mail
  is sent. ``target_id`` is the account (the caller is anonymous, so there is
  no actor) and ``provider`` names the provider. A run of these against one
  account is someone testing whether the external accounts have a second way
  in.
- ``auth.cross_site_body_refused`` — a request body not declared as JSON was
  refused, and the browser said that another site sent it
  (``Sec-Fetch-Site: cross-site``): the shape of a forged login. No account is
  named, since the body is not read. ``ip`` is the visitor whose browser was
  used, not the page's author. Fields: ``ip``, ``path``, ``method``.
- ``auth.email_changed`` — an account changed its own email address through
  ``PATCH /me``, having passed step-up. ``actor_id`` identifies it. The address
  is where a reset link goes, so a change followed shortly by a reset request
  is the shape of a session being turned into an account.
- ``admin.account_created`` — an operator created an account. ``actor_id`` is
  the operator, ``target_id`` the account; ``is_staff``, ``is_superuser`` and
  ``invited`` describe it. A new superuser is worth an alert on its own.
- ``admin.account_privilege_changed`` — an operator changed an account's
  ``is_staff`` or ``is_superuser``, or reactivated it. ``actor_id``,
  ``target_id``, ``fields`` (what changed) and the resulting ``is_staff``,
  ``is_superuser``, ``is_active``.
- ``admin.account_email_changed`` — an operator changed an account's email
  address. ``actor_id``, ``target_id``.
- ``admin.superuser_changed`` — ``manage.py superuser`` promoted, demoted,
  deactivated or activated a superuser, or set its email or password, from a
  shell; the account API refuses all of these. ``target_id``, ``action`` and
  ``interface`` (``command``). There is no ``actor_id``: the shell is the actor.
- ``admin.password_set`` — an operator set another account's password.
  ``actor_id``, ``target_id``.
- ``admin.invitation_sent`` — an operator asked for an account's invitation to
  be sent again. ``actor_id``, ``target_id``, and ``sent``, false when no mail
  backend is configured and nothing was queued.
- ``admin.group_membership_granted`` — an operator added members to a group.
  ``actor_id``, and either ``target_id`` with ``group_ids`` (from the account
  side) or ``group_id`` with ``added_count`` (from the group side).
- ``admin.group_roles_granted`` — an operator set a project role on a group,
  granting it to every member. ``actor_id``, ``group_id``, ``roles`` (keys).
- ``permission.denied`` — a centralised ``ensure_*`` permission check refused
  the request. The specific permission (read / write / modify / annotate)
  is carried in the ``permission`` field.
- ``permission.confined_account_refused`` — an account a project confined to
  named routes called another one. ``actor_id``, ``confinement`` (its name),
  ``method``, ``route`` (the URL pattern, not the path, which may carry a
  code) and ``ip``. A frontend that offers such an account a page it cannot
  use causes these as well as somebody trying routes by hand.
- ``permission.grant_amplification_refused`` — a grant-creation request tried
  to confer rights beyond those the grantor holds on the object (write without
  write, raw bytes to a grantor served de-identified, or an expiry outliving
  a row the grant depends on). Local and federated grants alike; a refusal
  from a management command carries no ``ip``. ``actor_id``,
  ``object_type``, ``object_id``, ``reason`` (the refused dimension). A run
  of these from one actor is what probing the delegation cap looks like.
- ``permission.author_grant_revoke_refused`` — a share-holder tried to revoke
  the object author's own access-right row, which would lock the author out
  of read paths that resolve through it. ``actor_id``, ``object_type``,
  ``object_id``.
- ``permission.own_grant_revoke_refused`` — a share-holder tried to revoke a
  row whose removal would widen somebody's read from de-identified: their
  own, a group's, another delegate's, or the one a giver's right rests on. ``actor_id``,
  ``object_type``, ``object_id``.
- ``federation.auth_failed`` — inbound FederatedBearer JWT rejected at
  ``parse_federation_auth``. The ``reason`` field carries the specific cause
  (malformed, expired, unknown peer, signature, replay, audience, …).
- ``notifications.subscription_rejected`` — a push-subscription registration
  was refused. The ``reason`` field carries the cause: ``non_https_endpoint``
  or ``unsafe_endpoint`` (the endpoint URL failed the SSRF guard), or
  ``endpoint_owned_by_other_user`` (an attempt to re-register an endpoint
  already bound to another account; the request is acknowledged but the
  existing row is left untouched). ``actor_id`` identifies the caller.
- ``notifications.endpoint_refused`` — a stored push endpoint failed the SSRF
  guard when a notification was about to go to it, so its name resolves
  elsewhere than when it was registered, or not at all. ``actor_id`` is the
  subscription's owner, ``subscription_id`` the row.
- ``audit.hash_verification_failed`` — an ``ObjectChangeLog`` row's stored
  ``after_hash`` does not match a fresh recompute of its contents. Emitted
  from the rollback path when refusing to restore a tampered (or corrupted)
  row. ``change_id``, ``content_type``, ``object_id``, ``action``, and
  ``actor_id`` fields carry the locator. Also emitted by an erasure that
  scrubbed a row which no longer verified: the row is scrubbed but left
  unsealed, so it keeps failing (``reason="scrubbed_unsealed"``).
- ``audit.chain_break`` — periodic ``verify_audit_integrity`` walked a
  per-content_type chain and found a row whose ``after_hash`` no longer
  recomputes (or whose ``prev_hash`` does not match the previous row's
  ``after_hash``). Fields: ``content_type``,
  ``first_break_sequence_no``, ``downstream_break_count``.
- ``audit.chain_gap`` — periodic check found missing ``sequence_no``
  values inside an otherwise-populated chain shard. Fields:
  ``content_type``, ``missing_sequence_nos``.
- ``audit.genesis_invalid`` — the first row of a v3 chain shard does
  not reference the per-shard genesis sentinel; either the chain was
  lifted from another shard or the first row's ``prev_hash`` was
  tampered with. Field: ``content_type``.
- ``audit.hash_key_missing`` — periodic check could not verify a chain
  because the row's ``hash_key_version`` is absent from
  ``settings.ACTIVITY_HASH_KEYS``. Distinct from
  ``audit.hash_verification_failed``: that one means the row's hash
  didn't recompute; this one means the key needed to recompute was
  unavailable. Fields: ``content_type``, ``reason``.
- ``audit.unchained_row_invalid`` — periodic check verified the rows of a
  shard that sit outside its chain (v1, v2) and some did not recompute, or
  carry the unkeyed v1 hash past ``ACTIVITY_HASH_UNKEYED_THROUGH``. Fields:
  ``content_type``, ``failed_count``.
- ``audit.verification_error`` — verifying one shard raised an error other
  than a missing key; the check reports it and walks the other shards.
  Fields: ``content_type``, ``error`` (the exception's class name).
- ``audit.user_sequence_behind`` — periodic check found the user table's key
  sequence behind the highest user key that ``ObjectChangeLog.performed_by``,
  ``Activity.actor`` or ``MaintenancePackage.uploaded_by`` still holds, which
  outlive their accounts. The next account would take a deleted account's key
  and its attribution. A ``loaddata`` or a restore moves a sequence back; set it
  past the highest kept key. Fields: ``sequence_last``, ``highest_kept_key``.
- ``audit.derived_state_mismatch`` — periodic check recomputed a
  derived-row digest (e.g. ``signal_info_digest`` for a ``Recording``)
  and the result diverged from the value stored in
  ``ObjectChangeLog.extra_payload``. Fields: ``change_id``,
  ``content_type``, ``object_id``, ``digest_key``.
- ``audit.derived_state_no_digester`` — an ``extra_payload`` key has
  no registered digester so the value cannot be recomputed at check
  time. Operational signal, not a tamper alarm: usually means a
  module deregistered a digester or a row predates a digester
  rename. Fields: ``change_id``, ``content_type``, ``digest_key``.
- ``audit.activity_digest_mismatch`` — periodic check recomputed the digest
  over one UTC day of ``Activity`` rows, the record of who read and signed in,
  and it is not the one sealed: rows of that day were changed, removed or added
  since. Fields: ``day``, ``sealed_rows``, ``found_rows``; equal counts mean a
  row was changed. All three are empty for a seal that cannot be read.
- ``audit.activity_digest_missing`` — days since the first sealed one that
  should have a digest have none, so nothing vouches for their rows. Usually a
  scheduler that has not run, which is also how sealing would be stopped on
  purpose. Fields: ``first_day``, ``days``.
- ``audit.activity_digest_late`` — days were sealed long after they ended.
  Either the scheduler stood still, or their seals were cut from the end of the
  chain and the platform sealed the days again as it found them; where the
  anchors are on, they tell which. Repeats every run until
  ``accept_activity_days`` settles the days. Fields: ``first_day``, ``days``.
- ``audit.activity_digest_accepted`` — an operator ran ``accept_activity_days``
  on a day that differed from its seal or was sealed late, and the day counts as
  it now is. Once per day accepted. Fields: ``day``, ``sealed_rows``,
  ``found_rows``.
- ``audit.anchor_mismatch`` — an audit-chain head published to the anchor
  receiver no longer agrees with the chain: rows at or before it were
  rewritten, possibly under a stolen HMAC key, or deleted. Emitted by
  ``activity.anchoring`` before a bundle is sent, by ``manage.py
  verify_anchors`` (``source="export"``), and by the evidence host's
  receiver, which writes it to its own Loki. Fields: ``content_type``
  (``app_label.model``), ``anchored_sequence_no``, ``kind``
  (``history_rewritten``, ``chain_shortened``, ``shard_missing``,
  ``prior_unconfirmed``), ``key_id``. A database restored from a backup
  older than the newest anchor reports ``chain_shortened`` once per shard,
  which is also what deleting the newest rows looks like.
- ``audit.anchor_publish_failed`` — a run of the anchoring task could not
  publish. ``reason`` is ``url_missing``, ``key_missing``, ``key_invalid``,
  ``credential_missing``, ``unreachable``, ``refused`` (the evidence host
  turned the request away), ``receiver_error`` (it answered 5xx) or
  ``bad_response``. Repeats every run until fixed; the receiver's absence
  rule fires too.

The evidence host's anchor receiver writes two more tokens to its own Loki,
never through this helper: ``audit.anchor_received`` for every bundle it
stores (``shards``, ``key_id``), whose absence is the receiver-side alarm,
and ``audit.anchor_rejected`` for a bundle it did not keep (``reason`` is
``signature``, ``malformed``, ``too_large``, or ``store_truncated`` at start
for stored lines a crash left unreadable, counted in ``lines``). A
``signature`` rejection means something holding the shipping credential but
not the anchoring key tried to publish. The receiver's own
``audit.anchor_mismatch`` carries ``detected_at`` beside the fields above,
since a line its Loki did not take is pushed again later. The two tokens
are named here so that no application event takes either.
- ``auth.stepup_failed`` — a step-up confirmation (``user.stepup``) before a
  sensitive request was refused. ``reason`` is ``password``, ``second_factor``
  or ``locked_out``; ``actor_id`` identifies the account, and ``attempts`` (on
  the first two) counts failures toward the step-up lockout, which shares its
  failures with the login lockouts.
- ``maintenance.job_requested`` — a superuser requested a maintenance
  operation. Fields: ``job_id``, ``operation``, ``executor``, ``actor_id``, and
  ``sole_superuser`` (true, and present only then) when the operation takes
  two superusers and the only one carried it alone: a restore of the database,
  or, with ``REMOTE_UPDATE_SECOND_SUPERUSER`` on, an update they uploaded
  themselves. ``awaiting_approval`` (true, present only then) when the job
  waits for a second superuser.
- ``maintenance.job_approved`` — a second superuser approved a restore of the
  database, which then went to the host agent. Fields: ``job_id``,
  ``operation``, ``actor_id``, ``requested_by_id``.
- ``maintenance.rollback_requested`` — a superuser asked for an update to be
  rolled back; ``reason`` carries the job's state at the time
  (``awaiting_verification`` or ``succeeded``). Fields: ``job_id``,
  ``actor_id``, and ``sole_superuser`` as above for a confirmed update.
- ``maintenance.job_state`` — a job changed state as reported by its executor:
  the celery tier at completion, the host agent through the spool. Also when a
  request that waited for approval was cancelled or lapsed. Recorded
  here because a rollback restores the database dump and erases the audit rows
  written since the update's snapshot; the log stream survives. Fields:
  ``job_id``, ``operation``, ``state``, ``reason``.
- ``maintenance.job_abandoned`` — a superuser failed a job in flight as
  ``abandoned`` because its executor is gone: a celery-tier job whose worker
  left no outcome, or a host-tier job while the agent's heartbeat is stale or
  absent. Frees the one-in-flight slot, so a job the executor is in fact still
  running can have a second started beside it; worth an alert. Fields:
  ``job_id``, ``operation``, ``executor``, ``state_before``, ``actor_id``.
- ``maintenance.package_uploaded`` — a superuser uploaded an update package
  that passed every check and now sits in the spool, where a request may name
  it; the moment new code enters a deployment. Fields: ``sha256``,
  ``version``, ``pruned`` (older packages removed to make room), ``actor_id``.
- ``maintenance.package_rejected`` — an uploaded package was refused before it
  reached the spool. ``reason`` is one of ``key_missing``, ``signature``,
  ``manifest``, ``hash``, ``too_large``, ``version_not_newer``,
  ``incompatible``, ``duplicate``, ``disk``, ``spool``; a run of ``signature`` or
  ``hash`` refusals from one account is worth a look. Fields: ``reason``,
  ``version`` (as the manifest declared it, when readable), ``actor_id``.
- ``maintenance.package_removed`` — a superuser removed an uploaded package.
  Fields: ``sha256``, ``version``, ``actor_id``.
- ``throttle.rate_limited`` — an API request exceeded the global
  per-identity request-rate ceiling and was rejected with 429. Fields:
  ``scope`` (the throttle scope the path mapped to), ``identity_kind``
  (``user`` / ``token`` / ``session`` / ``ip``), ``limit``, ``count``,
  ``path``. The raw identity (user PK, hashed token, session key, IP)
  is deliberately not logged here — only its kind — so the stream
  carries no per-subject identifier.
- ``upload.anonymous_refused`` — a caller with no session sent a multipart
  body over ``DATA_UPLOAD_MAX_MEMORY_SIZE`` and was answered 401 before it
  was read. Field: ``declared_bytes``. A signed-in user whose session
  expired mid-work causes one; a run of them from one address is somebody
  trying to fill the disk.

- ``system.heartbeat`` — periodic liveness signal, emitted by
  ``epicurrents.tasks.emit_security_heartbeat`` on a schedule. Alone among
  these it reports that nothing is wrong, and it exists because an
  off-host log sink can only alert on *absence*: a stream carrying
  security events alone is silent on a healthy system, which is
  indistinguishable from a stream that has been cut. Its absence is the
  alarm. What it proves is the whole path — beat scheduler, worker,
  logging configuration, shipper, network — not merely that a host is
  powered on; what it does not prove is that the ``web`` container is
  serving, which is an uptime check's job. Fields: ``interval_seconds``,
  so a receiver can derive its own alerting window rather than having one
  hard-coded on both sides. Carries no identifier of any kind.

Add new event types by extending this docstring and using the helper —
do not log security events through ad-hoc ``logger.warning`` calls so the
downstream rule set stays maintainable.
"""

import ipaddress
import logging
import socket
import time
from typing import Any, NamedTuple

logger = logging.getLogger("epicurrents.security")


def log_security_event(event_type: str, **fields: Any) -> None:
    """Emit a structured WARNING for a security-relevant event.

    ``event_type`` must come from the well-known set documented in the module
    docstring. ``fields`` may include any of: ``actor_id``, ``ip``, ``path``,
    ``method``, ``permission``, ``reason``, ``object_type``, ``peer_url``,
    ``peer_id``. Unknown fields are accepted and emitted as-is.

    **Caller responsibility — no raw PII in the log stream.** Per AGENTS.md
    → *Log security-related activity*, callers must hash usernames, email
    addresses, and other personal identifiers before passing them in
    ``fields`` (the login + password-reset endpoints in
    ``user/api/v1/ninja.py`` are the canonical pattern).  ``actor_id``
    (an integer FK) is fine; ``username`` / ``email`` are not.  The
    helper does not enforce this; the rule is at the call site.

    The human-readable message is a single line ``security: <event_type>
    actor=... ip=... ...`` so ``grep epicurrents.security`` over a log file
    produces a parseable stream even without a SIEM.
    """
    parts = [f"{key}={value!r}" for key, value in fields.items() if value is not None]
    summary = " ".join(parts) if parts else "-"
    logger.warning(
        "security: %s %s",
        event_type,
        summary,
        extra={"security_event_type": event_type, **fields},
    )


#: Seconds the addresses of a proxy named by host name are remembered, a failed lookup included.
_PROXY_NAME_TTL = 30

#: Seconds since a name last resolved during which a failed lookup leaves its addresses standing. Not for ever: the
#: address of a proxy that is gone can be given to another container.
_PROXY_NAME_KEEP = 300

#: Seconds an answer stands before a caller it does not name may have the name looked up again ahead of time, so a
#: caller that is no proxy costs each process at most one lookup in as long.
_PROXY_NAME_RECHECK = 1


class _ProxyName(NamedTuple):
    """What is remembered of a proxy's host name; the times are monotonic."""

    expires: float
    addresses: frozenset
    found: float
    failed: bool


_proxy_name_cache: dict[str, _ProxyName] = {}


def _parse_address(value: str | None):
    """*value* as an ``ipaddress`` address, an IPv4-mapped one as the IPv4 it carries, or ``None``."""
    try:
        address = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _named_proxy_addresses(name: str, wanted=None) -> frozenset:
    """The addresses the host *name* resolves to, remembered for ``_PROXY_NAME_TTL`` seconds.

    A container's address changes when it is recreated, which is why the name is looked up again rather than once.
    A name that does not resolve keeps the addresses it had for ``_PROXY_NAME_KEEP`` seconds, since without them every
    caller is taken for the proxy; after that, or if it never resolved, it is no address, with a logged warning.

    With *wanted*, an answer that lacks that address is looked up again once it is ``_PROXY_NAME_RECHECK`` seconds old:
    a proxy that has just been recreated calls from an address the last answer does not hold. A lookup that failed is
    left to its full time, since a resolver that is down would otherwise hold up one request after another.
    """
    now = time.monotonic()
    cached = _proxy_name_cache.get(name)
    if cached is not None and cached.expires > now:
        missed = wanted is not None and wanted not in cached.addresses
        if not missed or cached.failed or now - cached.found < _PROXY_NAME_RECHECK:
            return cached.addresses
    try:
        found = {_parse_address(info[4][0]) for info in socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        if cached is not None and cached.addresses and now - cached.found < _PROXY_NAME_KEEP:
            _proxy_name_cache[name] = cached._replace(expires=time.monotonic() + _PROXY_NAME_TTL, failed=True)
            return cached.addresses
        found = None
        logger.warning(
            "Invalid TRUSTED_PROXIES entry %r (not a valid CIDR, and no host of that name resolves); this hop will be "
            "treated as untrusted.",
            name,
        )
    addresses = frozenset(address for address in found or () if address is not None)
    looked_up = time.monotonic()
    _proxy_name_cache[name] = _ProxyName(looked_up + _PROXY_NAME_TTL, addresses, looked_up, failed=found is None)
    return addresses


def _is_trusted_proxy(address, *, connecting: bool = False) -> bool:
    """Whether the parsed *address* belongs to an entry of ``settings.TRUSTED_PROXIES``, a CIDR range or a host name.

    An entry that is neither disables that one hop, with a logged warning, rather than failing the request. Names are
    looked up only once no range has matched.

    *connecting* says that the address is the one the request came from, for which a name's remembered answer is
    refreshed early. An address read from the header is usually the client's, which no name holds, so refreshing for
    it would look names up all the time.
    """
    from django.conf import settings

    names = []
    for entry in getattr(settings, "TRUSTED_PROXIES", []) or []:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except (ValueError, TypeError):
            names.append(str(entry))
            continue
        if address in network:
            return True
    wanted = address if connecting else None
    return any(address in _named_proxy_addresses(name, wanted) for name in names)


def _forwarded_address(entry: str):
    """The address in one ``X-Forwarded-For`` *entry*, without the port some proxies append, or ``None``."""
    entry = entry.strip()
    if entry.startswith("["):
        entry = entry[1:].partition("]")[0]
    elif entry.count(":") == 1:
        entry = entry.partition(":")[0]
    return _parse_address(entry)


def get_client_ip(request) -> str | None:
    """Best-effort extraction of the client IP from a Django request.

    Trust model: ``X-Forwarded-For`` is honoured only when the immediate hop
    (``REMOTE_ADDR``) is one of ``settings.TRUSTED_PROXIES``. Otherwise
    ``REMOTE_ADDR`` is returned and the header is ignored — even if the caller
    supplied one.

    The header is read from the right, since each proxy appends the address it
    was called from: the answer is the first address that is not itself a
    trusted proxy. Whatever stands to the left of it was in the request when it
    reached the outermost proxy, so the caller may have written it. A chain of
    proxies therefore needs every hop listed. An entry that is no address ends
    the walk at the hop that passed it on.

    When ``TRUSTED_PROXIES`` is empty (default), every ``X-Forwarded-For``
    header is treated as caller-supplied and discarded. Operators behind
    nginx / Traefik / Cloudflare must opt in by adding the proxy's source
    network to ``TRUSTED_PROXIES`` (CSV in .env). Until they do,
    security-log IPs will be the proxy's address rather than the original
    client — visible degradation, no spoofing surface.

    Returns ``None`` if no source address is available at all.
    """
    remote_addr = request.META.get("REMOTE_ADDR")
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if not forwarded:
        return remote_addr
    hop = _parse_address(remote_addr)
    if hop is None or not _is_trusted_proxy(hop, connecting=True):
        return remote_addr
    client = remote_addr
    for entry in reversed(forwarded.split(",")):
        if not entry.strip():
            continue
        address = _forwarded_address(entry)
        if address is None:
            break
        client = str(address)
        if not _is_trusted_proxy(address):
            break
    return client
