"""Serialization, hashing, recording, permission, and rollback helpers
for the activity audit trail.

⚠️ LOAD-BEARING — audit-trail integrity hash.
``compute_audit_hash`` is the versioned dispatcher that produces
``ObjectChangeLog`` row integrity hashes. ``_compute_audit_hash_v1`` is
the legacy SHA-256 fingerprint kept for already-written rows;
``_compute_audit_hash_v2`` is HMAC-SHA256 against a server-side key from
``settings.ACTIVITY_HASH_KEYS[hash_key_version]``;
``_compute_audit_hash_v3`` adds a per-content_type chain pointer
(``prev_hash``) into the HMAC payload; ``_compute_audit_hash_v4`` also
seals the state a rollback restores (``before_state`` and ``changes``),
``activity_id`` and ``project`` (0b-01). ``create_chained_change_log`` is
the single write entry point — every signal handler and explicit
recorder calls it. ``compute_erased_hash`` is the subject-erasure
counterpart: it re-seals a scrubbed row's payload while the original
``after_hash`` stays in place to keep chain links verifiable
(see ``activity/erasure.py``).

Changing any algorithm, the chain link payload shape, the erased-hash
payload shape, or the genesis-sentinel format invalidates every row
written under it — old rows will compute mismatching hashes on next
read and silently appear tampered. See AGENTS.md → *Load-bearing files*
before modifying; the contract tests are
``activity/tests/test_audit.py`` (``TestComputeAuditHash``,
``TestHashTamperDetection``, ``TestVerifyChangeHash``,
``TestChainWrites``, ``TestChainVerification``) and
``activity/tests/test_erasure.py`` for the erasure tombstones, and
``activity/tests/test_audit_v4.py`` for v4, the v3 erased seal and the
unkeyed-row floor.

``rollbackable_change_ids`` is the batch form of ``can_rollback_change``
that the change listing decides a page by. The two answer alike for every
entry, guards included, and ``activity/tests/test_changelog_paging.py``
(``TestBatchRule``) holds them to it.

The module hosts four concerns (serialization, recording, permission,
rollback) in one file; the split is tracked in ROADMAP under *Activity —
split `audit.py` into focused submodules*.
"""

import contextvars
import copy
import hashlib
import hmac
import json
import math
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, models, transaction
from django.forms.models import model_to_dict
from django.utils import timezone

from .models import Activity, ObjectChangeLog
from .request_context import (
    get_current_activity,
    reset_change_logging_suppressed,
    set_change_logging_suppressed,
)


def _json_safe(value):
    """Convert Python values into JSON-serializable forms.

    Unlike ``DjangoJSONEncoder`` (which only applies at ``json.dumps`` time),
    this returns a canonical Python dict so diffing and hashing stay stable
    across the JSONField write/read round-trip.

    ``bytes`` / ``memoryview`` from ``BinaryField`` columns are captured as a
    length sentinel string (``"<bytes:len=N>"``) rather than encoded inline.
    The actual blob can be megabytes (e.g. ``compute.LeadFieldCache.lead_field``),
    and storing it verbatim in every audit row would bloat the log without
    meaningful benefit — the cache is regenerable, rollback of binary payloads
    isn't a supported use case, and the length sentinel still detects size
    changes for tamper detection and diff display.
    """

    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<bytes:len={len(bytes(value))}>"
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    return value


# Credential fields that must never reach the audit trail in the clear.
# Keyed by "app_label.model_name"; each set holds field attnames whose
# values are replaced by a keyed masked digest at serialization time. Owning
# apps register their own fields from AppConfig.ready() — see
# user/apps.py and notifications/apps.py for the core registrations.
_MASKED_FIELDS: dict[str, frozenset[str]] = {}
# Fields replaced by one constant rather than a digest of their value. Personal
# data goes here: a digest, keyed or not, still links every row that holds the
# same value, and anyone holding the digest key can test a guess against it.
_WITHHELD_FIELDS: dict[str, frozenset[str]] = {}


def _json_key(key):
    return key if isinstance(key, str) else json.dumps(key)


def _canonical_numbers(value):
    """*value* with every integral float written as an int and ``-0.0`` as ``0``, recursively.

    PostgreSQL's ``jsonb`` keeps a number's value, not its spelling: it hands back ``1e16`` as ``10000000000000000`` and
    ``-0.0`` as ``0.0``, so a hash over the state as written would not match the same state read back, and the row
    would read as tampered for good. The v4 hash and the v3 erased seal are computed over this form, which both
    sides of a round trip share.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return value
        # The decimal spelling jsonb keeps, not the float's binary value: int(1e23) is 99999999999999991611392.
        return int(Decimal(repr(value))) if value.is_integer() else value
    if isinstance(value, dict):
        # Keys as JSON writes them, so the order sort_keys gives is the stored one: {10: .., 2: ..} sorts 2 first
        # as ints and "10" first once stored.
        return {_json_key(key): _canonical_numbers(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_canonical_numbers(item) for item in value]
    return value


MASK_PREFIX = "<masked:"
WITHHELD_SENTINEL = f"{MASK_PREFIX}withheld>"


def register_masked_fields(model_label: str, fields, *, withhold: bool = False) -> None:
    """Register fields of *model_label* to be masked or withheld in the audit trail.

    ``model_label`` is the lowercase ``app_label.model_name`` pair. Masking
    replaces the value with an opaque digest sentinel before the state
    reaches ``before_state`` / ``changes`` / the integrity hash, so secrets
    (password hashes, push-encryption keys) never persist in the audit trail
    while unequal secrets still produce a visible diff. The digest is keyed
    (``epicurrents.digests``) and truncated, so it is fit only for values that
    are high-entropy already: a guessable value is recovered by whoever holds
    the key, and equal values mask alike, linking the rows that hold them.

    With ``withhold`` the fields are written as the constant
    ``WITHHELD_SENTINEL`` instead. Withhold personal data (filenames, paths,
    demographics, free text, source labels) and any value that is also
    recorded under another row that must not be joinable to this one. A
    change to a withheld field leaves no diff. A field registered both ways is
    withheld.

    Registrations accumulate: a second call for a label adds its fields to the
    first, so a project or plugin adding a field to a core model cannot unmask
    one the core registered (0b-11).
    """
    registry = _WITHHELD_FIELDS if withhold else _MASKED_FIELDS
    registry[model_label] = registry.get(model_label, frozenset()) | frozenset(fields)


def registered_masked_fields(model_label: str) -> frozenset[str]:
    """The credential fields registered for *model_label*, or an empty set.

    Public because the registry answers a question beyond the audit trail: these
    are the fields of this model that must never leave the system in the clear,
    whichever surface is doing the leaving. ``user.export`` reads it to keep
    credentials out of an Art. 15 subject access export, so one declaration
    covers both — a project registering a new credential field is excluded from
    the export without having to know the export exists.

    Withheld fields are included, since they are the same class of field.

    Read-only; registration stays with :func:`register_masked_fields`.
    """
    return _MASKED_FIELDS.get(model_label, frozenset()) | _WITHHELD_FIELDS.get(model_label, frozenset())


def _mask_value(value) -> str:
    """Return the masked sentinel for a credential value.

    The digest is a keyed HMAC over the stored value itself, so it cannot be
    tested against a guess without ``DIGEST_KEY`` (0b-05). Equal values mask
    to equal sentinels, keeping ``diff_states`` quiet when a secret did not
    change and producing a visible — but opaque — diff when it did.
    """
    from epicurrents.digests import keyed_digest

    digest = keyed_digest("audit.mask", str(value))[:12]
    return f"{MASK_PREFIX}{digest}>"


def serialize_instance(instance) -> dict:
    """Serialize concrete model fields to a dict suitable for audit storage.

    Fields registered via ``register_masked_fields`` are replaced by a masked
    digest sentinel, or by ``WITHHELD_SENTINEL`` where registered with
    ``withhold``; empty values (``None``, ``""``) pass through unmasked
    because they carry no secret material.
    """

    label = f"{instance._meta.app_label}.{instance._meta.model_name}"
    masked = _MASKED_FIELDS.get(label, frozenset())
    withheld = _WITHHELD_FIELDS.get(label, frozenset())
    data = {}
    for field in instance._meta.concrete_fields:
        value = getattr(instance, field.attname)
        if field.attname in withheld and value not in (None, ""):
            data[field.attname] = WITHHELD_SENTINEL
        elif field.attname in masked and value:
            data[field.attname] = _mask_value(value)
        else:
            data[field.attname] = _json_safe(value)
    return data


class ActivityHashKeyMissing(ImproperlyConfigured):
    """Raised when a v2+ row's ``hash_key_version`` is not present in
    ``settings.ACTIVITY_HASH_KEYS``.

    Happens when the operator removed a key from ``.env`` while rows under
    that key version still exist in the audit trail, or when production
    booted with no HMAC key at all and is now reading a v2 row written
    against a now-absent key. Distinct from ``ChangeHashMismatch``: this is
    a configuration problem, not a tamper signal — surfacing it as a
    different exception lets the rollback path emit a different security
    event and lets the operator notice the misconfig.
    """


def compute_audit_hash(
    after_state: dict,
    *,
    performed_by_id,
    content_type_id,
    object_id: str,
    action: str,
    timestamp: str,
    algorithm: str = "v1",
    hash_key_version: int | None = None,
    prev_hash: str | None = None,
    extra_payload: dict | None = None,
    before_state: dict | None = None,
    changes: dict | None = None,
    activity_id: int | None = None,
    project: str = "",
) -> str:
    """Versioned audit-hash dispatcher — the single entry point for computing
    ``ObjectChangeLog`` row integrity hashes.

    The ``algorithm`` kwarg selects the version:

    - ``"v1"`` — plain ``sha256(payload)[:32]`` with no server-side secret.
      Kept for rows written under it.
    - ``"v2"`` — HMAC-SHA256 against a key looked up by ``hash_key_version``
      in ``settings.ACTIVITY_HASH_KEYS``.
    - ``"v3"`` — v2 plus a per-content_type chain pointer. ``prev_hash``
      mixes into the payload; tampering with row N invalidates row N+1
      because N+1's hash was computed against N's now-stale value.
    - ``"v4"`` — v3 plus the row's ``before_state``, ``changes``,
      ``activity_id`` and ``project``. Through v3 these were outside the
      hash, so a database writer could rewrite a DELETE row's snapshot or a
      MODIFY row's "from" values, which are exactly what a rollback
      restores, and both checks still passed (0b-01). ``before_state``,
      ``changes``, ``activity_id`` and ``project`` are ignored by v1 to v3.

    ``extra_payload`` carries caller-supplied derived-state digests that are
    mixed into the payload only when non-empty. Empty / ``None`` produces
    the same hash a row written before this field existed — existing rows
    keep verifying. Used for high-fanout derived rows (e.g. SignalInfo
    under Recording) that the writer hashes via ``verify_derived_state``
    rather than per-row chain entries.

    For recomputation against an existing row, pass the ``algorithm``,
    ``hash_key_version``, (for v3) ``prev_hash``, and the row's stored
    ``extra_payload``. The write-time helper ``current_write_hash_version``
    reads ``settings.ACTIVITY_HASH_KEY_CURRENT`` to decide which version a
    new row is written under.
    """
    if algorithm == "v1":
        return _compute_audit_hash_v1(
            after_state,
            performed_by_id=performed_by_id,
            content_type_id=content_type_id,
            object_id=object_id,
            action=action,
            timestamp=timestamp,
            extra_payload=extra_payload,
        )
    if algorithm == "v2":
        if hash_key_version is None:
            raise ValueError("hash_key_version is required for algorithm='v2' (the v2 algorithm is HMAC-keyed).")
        return _compute_audit_hash_v2(
            after_state,
            performed_by_id=performed_by_id,
            content_type_id=content_type_id,
            object_id=object_id,
            action=action,
            timestamp=timestamp,
            hash_key_version=hash_key_version,
            extra_payload=extra_payload,
        )
    if algorithm == "v3":
        if hash_key_version is None:
            raise ValueError("hash_key_version is required for algorithm='v3' (the v3 algorithm is HMAC-keyed).")
        if prev_hash is None:
            raise ValueError(
                "prev_hash is required for algorithm='v3' (the v3 algorithm chains each row to the previous one)."
            )
        return _compute_audit_hash_v3(
            after_state,
            performed_by_id=performed_by_id,
            content_type_id=content_type_id,
            object_id=object_id,
            action=action,
            timestamp=timestamp,
            hash_key_version=hash_key_version,
            prev_hash=prev_hash,
            extra_payload=extra_payload,
        )
    if algorithm == "v4":
        if hash_key_version is None:
            raise ValueError("hash_key_version is required for algorithm='v4' (the v4 algorithm is HMAC-keyed).")
        if prev_hash is None:
            raise ValueError(
                "prev_hash is required for algorithm='v4' (the v4 algorithm chains each row to the previous one)."
            )
        return _compute_audit_hash_v4(
            after_state,
            performed_by_id=performed_by_id,
            content_type_id=content_type_id,
            object_id=object_id,
            action=action,
            timestamp=timestamp,
            hash_key_version=hash_key_version,
            prev_hash=prev_hash,
            extra_payload=extra_payload,
            before_state=before_state,
            changes=changes,
            activity_id=activity_id,
            project=project,
        )
    raise ValueError(f"Unknown audit-hash algorithm: {algorithm!r}")


def _augment_payload(payload: dict, extra_payload: dict | None) -> dict:
    """Return *payload* unchanged when *extra_payload* is empty / None;
    otherwise add an ``"extra_payload"`` key carrying the JSON-safe copy.

    Conditional inclusion keeps the hash of rows written without
    ``extra_payload`` byte-identical to their pre-Phase-2 form, so the
    schema addition doesn't invalidate any existing audit row.
    """
    if not extra_payload:
        return payload
    return {**payload, "extra_payload": _json_safe(extra_payload)}


def _load_activity_hash_key(hash_key_version: int) -> bytes:
    """Return ``settings.ACTIVITY_HASH_KEYS[hash_key_version]`` or raise."""
    from django.conf import settings

    keys = getattr(settings, "ACTIVITY_HASH_KEYS", {})
    key = keys.get(hash_key_version)
    if key is None:
        raise ActivityHashKeyMissing(
            f"ACTIVITY_HASH_KEY_V{hash_key_version} is not configured. "
            "An audit row references this key version; restore the key "
            "to .env before the row can be verified."
        )
    return key


def current_write_hash_version() -> tuple[str, int | None]:
    """Return ``(algorithm, hash_key_version)`` for new audit-trail rows.

    Reads ``settings.ACTIVITY_HASH_KEYS`` and ``ACTIVITY_HASH_KEY_CURRENT``.
    When a current key is present, returns ``("v4", current_version)`` —
    HMAC + per-content_type chain over the whole row. When no keys are configured (dev mode
    without ``init_env``, or production misconfig — the ``apps.py`` boot
    guard catches the latter), falls back to ``("v1", None)`` so the audit
    trail keeps recording rather than blocking writes.

    Tests and callsites that need a specific version override the result
    with explicit ``algorithm`` / ``hash_key_version`` kwargs on the
    ``compute_audit_hash`` call. Older versions (v1, v2) remain available
    for recomputation against existing rows.
    """
    from django.conf import settings

    keys = getattr(settings, "ACTIVITY_HASH_KEYS", {})
    current = getattr(settings, "ACTIVITY_HASH_KEY_CURRENT", None)
    if not keys or current is None or current not in keys:
        return "v1", None
    return "v4", current


#: Algorithms whose rows carry ``prev_hash`` and ``sequence_no``.
CHAINED_ALGORITHMS = frozenset({"v3", "v4"})


def _compute_audit_hash_v1(
    after_state: dict,
    *,
    performed_by_id,
    content_type_id,
    object_id: str,
    action: str,
    timestamp: str,
    extra_payload: dict | None = None,
) -> str:
    """v1 algorithm: ``sha256(canonical_json(payload))[:32]``.

    No server-side secret, no chain to the previous row. Detects accidental
    corruption and naive tampering; does **not** withstand an attacker with
    code-level access who re-runs this function against an edited payload.
    See ``activity/README.md`` → *Threat model* for the attacker matrix.

    Kept indefinitely so legacy rows written under this algorithm can still
    verify after later phases (v2, v3) become the default for new writes.
    """
    payload = _augment_payload(
        {
            "after_state": _json_safe(after_state),
            "performed_by_id": performed_by_id,
            "content_type_id": content_type_id,
            "object_id": object_id,
            "action": action,
            "timestamp": timestamp,
        },
        extra_payload,
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def _compute_audit_hash_v2(
    after_state: dict,
    *,
    performed_by_id,
    content_type_id,
    object_id: str,
    action: str,
    timestamp: str,
    hash_key_version: int,
    extra_payload: dict | None = None,
) -> str:
    """v2 algorithm: ``hmac_sha256(key, canonical_json(payload))[:32]``.

    Loads the HMAC key from ``settings.ACTIVITY_HASH_KEYS[hash_key_version]``;
    raises ``ActivityHashKeyMissing`` when the version is absent. The payload
    shape is identical to v1 so the canonical-JSON bytes are stable across
    algorithm changes — only the keyed hash differs.

    Forgery resistance: an attacker without the key cannot produce a matching
    hash, even with full source-code visibility. The key is the only piece
    not in the repo.
    """
    key = _load_activity_hash_key(hash_key_version)
    payload = _augment_payload(
        {
            "after_state": _json_safe(after_state),
            "performed_by_id": performed_by_id,
            "content_type_id": content_type_id,
            "object_id": object_id,
            "action": action,
            "timestamp": timestamp,
        },
        extra_payload,
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hmac.new(key, encoded, hashlib.sha256).hexdigest()[:32]


def _compute_audit_hash_v3(
    after_state: dict,
    *,
    performed_by_id,
    content_type_id,
    object_id: str,
    action: str,
    timestamp: str,
    hash_key_version: int,
    prev_hash: str,
    extra_payload: dict | None = None,
) -> str:
    """v3 algorithm: HMAC over (v2 payload + previous row's after_hash).

    Same key lookup and HMAC primitive as v2, but the payload additionally
    carries ``prev_hash`` — the ``after_hash`` of the previous row in the
    same per-content_type shard, or the per-shard genesis sentinel for the
    first row. Tampering with row N's contents changes its ``after_hash``,
    which means row N+1's verification recomputes against the new (wrong)
    value and the chain break is detected at N+1.

    Ordering / replay resistance: reordering, deleting middle rows, or
    replaying an old row's contents with a new sequence position all
    invalidate the chain because the prev_hash relationship no longer
    holds.
    """
    key = _load_activity_hash_key(hash_key_version)
    payload = _augment_payload(
        {
            "after_state": _json_safe(after_state),
            "performed_by_id": performed_by_id,
            "content_type_id": content_type_id,
            "object_id": object_id,
            "action": action,
            "timestamp": timestamp,
            "prev_hash": prev_hash,
        },
        extra_payload,
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hmac.new(key, encoded, hashlib.sha256).hexdigest()[:32]


def _compute_audit_hash_v4(
    after_state: dict,
    *,
    performed_by_id,
    content_type_id,
    object_id: str,
    action: str,
    timestamp: str,
    hash_key_version: int,
    prev_hash: str,
    extra_payload: dict | None,
    before_state: dict | None,
    changes: dict | None,
    activity_id: int | None,
    project: str,
) -> str:
    """v4 algorithm: HMAC over the whole row, chained as v3 is.

    Adds what v3 left outside the hash: ``before_state`` (a DELETE row's whole
    snapshot, a MODIFY row's prior values), ``changes`` with its "from" values,
    ``activity_id`` and ``project``. Those are what a rollback restores and what
    attributes a change to a request, so a writer without the key can no longer
    rewrite them (0b-01). ``extra_payload`` is always present, as ``{}`` when
    empty, and the payload names its version so it can never equal another
    version's bytes.
    """
    key = _load_activity_hash_key(hash_key_version)
    payload = {
        "v": 4,
        "after_state": _json_safe(after_state),
        "before_state": _json_safe(before_state or {}),
        "changes": _json_safe(changes or {}),
        "performed_by_id": performed_by_id,
        "content_type_id": content_type_id,
        "object_id": object_id,
        "action": action,
        "timestamp": timestamp,
        "prev_hash": prev_hash,
        "activity_id": activity_id,
        "project": project or "",
        "extra_payload": _json_safe(extra_payload or {}),
    }
    encoded = json.dumps(_canonical_numbers(payload), sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(key, encoded.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def current_erased_hash_version() -> tuple[str, int | None]:
    """Return ``(algorithm, hash_key_version)`` for sealing erased rows.

    The erased hash has no chain semantics of its own (the original
    ``after_hash`` keeps the row's chain position), so the version space is
    ``"v1"`` (unkeyed SHA-256), ``"v2"`` (HMAC-SHA256) or ``"v3"`` (HMAC over
    the scrubbed payload and every other field the original hash covered).
    Follows the deployment's current write configuration: a keyed deployment
    seals erasures under v3, an unkeyed one falls back to the fingerprint.
    """
    algorithm, key_version = current_write_hash_version()
    if algorithm == "v1":
        return "v1", None
    return "v3", key_version


def compute_erased_hash(
    *,
    before_state: dict,
    changes: dict | None,
    after_hash: str,
    content_type_id,
    object_id: str,
    action: str,
    erased_at: str,
    algorithm: str,
    hash_key_version: int | None,
    performed_by_id=None,
    timestamp: str | None = None,
    activity_id: int | None = None,
    project: str = "",
    extra_payload: dict | None = None,
) -> str:
    """Seal an erased row's scrubbed payload.

    Computed at erasure time over the post-scrub ``before_state`` /
    ``changes`` plus the row's original ``after_hash``, which binds the seal
    to the row's chain position — a scrubbed payload lifted onto another row
    fails verification. ``erased_at`` must be the ISO timestamp stored on
    the row. Verification recomputes under the stored
    ``erased_hash_algorithm`` / ``erased_hash_key_version``.

    Once a row is erased its ``after_hash`` is never recomputed, so through v2
    the seal was all that protected it, and it left out ``performed_by_id``,
    ``created_at``, ``activity_id``, ``project`` and ``extra_payload``: on an
    erased row those could be edited with no cryptography at all (0b-02). v3
    seals them too; *timestamp* is the row's ``created_at`` in ISO form.
    """
    payload = {
        "before_state": _json_safe(before_state),
        "changes": _json_safe(changes),
        "after_hash": after_hash,
        "content_type_id": content_type_id,
        "object_id": object_id,
        "action": action,
        "erased_at": erased_at,
    }
    if algorithm == "v3":
        payload = {
            **payload,
            "v": 3,
            "performed_by_id": performed_by_id,
            "timestamp": timestamp,
            "activity_id": activity_id,
            "project": project or "",
            "extra_payload": _json_safe(extra_payload or {}),
        }
        payload = _canonical_numbers(payload)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    if algorithm == "v1":
        return hashlib.sha256(encoded).hexdigest()[:32]
    if algorithm in ("v2", "v3"):
        if hash_key_version is None:
            raise ValueError(f"hash_key_version is required for erased-hash algorithm={algorithm!r}.")
        key = _load_activity_hash_key(hash_key_version)
        return hmac.new(key, encoded, hashlib.sha256).hexdigest()[:32]
    raise ValueError(f"Unknown erased-hash algorithm: {algorithm!r}")


def genesis_sentinel(content_type_id: int) -> str:
    """Return the per-shard ``prev_hash`` sentinel for the first row in a
    content_type's chain.

    Encodes the shard so a v3 row lifted from one chain to another fails
    verification — the moved row's stored ``prev_hash`` references the
    source shard's sentinel, which doesn't match the target shard's. 32
    characters wide to match the ``prev_hash`` field length.
    """
    return f"genesis:{content_type_id}".ljust(32, "0")[:32]


# Advisory-lock namespace for the per-content_type chain lock. Arbitrary
# 32-bit integer; just needs to be stable across processes so an unrelated
# advisory-lock user in the same database doesn't collide with the audit
# chain. PG advisory locks are namespaced by (key1, key2) — content_type_id
# is the second key, this constant is the first.
_CHAIN_LOCK_NAMESPACE = 47119


def acquire_chain_lock(content_type_id: int) -> None:
    """Acquire the per-content_type chain lock for the current transaction.

    Postgres uses ``pg_advisory_xact_lock`` so the lock is automatically
    released at transaction commit or rollback. SQLite is a no-op — SQLite
    serializes all writes at the database level, so the chain's read-tail-
    then-insert sequence is already atomic within a transaction without
    additional locking.

    The caller MUST already be inside ``transaction.atomic()``; the lock
    has no effect outside one, and the chain-write sequence (read tail,
    compute prev_hash + sequence_no, insert row) must commit or rollback
    atomically to avoid skipped sequence slots.
    """
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)",
            [_CHAIN_LOCK_NAMESPACE, content_type_id],
        )


def chain_tail(content_type) -> "ObjectChangeLog | None":
    """Return the most recent chained row (highest ``sequence_no``) in the
    content_type's shard, or ``None`` when the chain is empty.

    Skips pre-chain rows (v1/v2 with ``sequence_no IS NULL``) because they
    are not part of the linked sequence even though they share the same
    content_type.
    """
    return (
        ObjectChangeLog.objects.filter(
            content_type=content_type,
            sequence_no__isnull=False,
        )
        .order_by("-sequence_no")
        .first()
    )


class ChangeHashMismatch(Exception):
    """Raised when a stored ``ObjectChangeLog.after_hash`` does not match the
    hash recomputed from the row's contents.

    Within the threat model in activity/README.md, this either means accidental
    corruption (partial write, bit flip, schema-migration drift) or naive
    tampering by an actor who edited the row without recomputing the hash. The
    rollback path refuses to apply ``before_state`` from a row that fails
    verification — a tampered row that successfully rolls back would silently
    restore the attacker's chosen state.
    """


def hash_payload_state(action: str, before_state: dict | None, changes: dict | None) -> dict:
    """Return the state dict the audit hash is computed over for a given action.

    The hash payload differs by action — see ``activity/signals.py`` and
    ``rollback_change`` for the write-side shapes:

    - CREATE: hash is over the initial object state, which equals the row's
      stored ``before_state`` (created_state and before_state are the same
      dict at write time).
    - ERASE: hash is over the stored ``before_state``, which carries the
      erasure summary (row counts per model) rather than object state.
    - DELETE: hash is over an empty dict ``{}`` (the action carries no state
      worth hashing beyond the surrounding metadata).
    - MODIFY / ROLLBACK: hash is over the post-change state, which the row
      stores implicitly as ``before_state`` plus the ``changes`` diff. Apply
      each ``{"from": …, "to": new}`` entry to recover the post-state.

    Single source of truth for both write-time hash computation and
    read-time verification. Test helpers building synthetic change-log rows
    should also call this so their stored ``after_hash`` matches what
    ``verify_change_hash`` will recompute.
    """
    if action in (ObjectChangeLog.ACTION_CREATE, ObjectChangeLog.ACTION_ERASE):
        return before_state or {}
    if action == ObjectChangeLog.ACTION_DELETE:
        return {}
    after = dict(before_state or {})
    for field, delta in (changes or {}).items():
        after[field] = delta.get("to")
    return after


#: Algorithms whose hash covers the state a rollback restores.
STATE_SEALING_ALGORITHMS = frozenset({"v4"})

#: Erased-seal algorithms that leave out the performer, timestamp, request and project (0b-02). Below the floor such a
#: row verifies only with a legacy seal, which covers every column (R1-03).
LEGACY_ERASED_ALGORITHMS = frozenset({"v1", "v2"})


def compute_legacy_seal(change, *, hash_key_version: int) -> str:
    """A keyed seal over a row written before v4, as the database holds it now.

    Covers every column a v4 hash covers plus the row's own id, its original hash fields and its erasure fields, so
    the seal cannot be lifted onto another row and the row cannot be relabelled or marked erased. ``seal_audit_history``
    writes it once at upgrade; it trusts the rows as they stand then, as the unkeyed floor does.
    """
    key = _load_activity_hash_key(hash_key_version)
    payload = {
        "v": "legacy-1",
        "id": change.pk,
        "content_type_id": change.content_type_id,
        "object_id": change.object_id,
        "action": change.action,
        "performed_by_id": change.performed_by_id,
        "timestamp": change.created_at.isoformat(),
        "before_state": _json_safe(change.before_state or {}),
        "changes": _json_safe(change.changes or {}),
        "activity_id": change.activity_id,
        "project": change.project or "",
        "extra_payload": _json_safe(change.extra_payload or {}),
        "after_hash": change.after_hash,
        "hash_algorithm": change.hash_algorithm,
        "hash_key_version": change.hash_key_version,
        "prev_hash": change.prev_hash,
        "sequence_no": change.sequence_no,
        "erased_at": change.erased_at.isoformat() if change.erased_at else None,
        "erased_hash": change.erased_hash or "",
        "erased_hash_algorithm": change.erased_hash_algorithm or "",
        "erased_hash_key_version": change.erased_hash_key_version,
    }
    encoded = json.dumps(_canonical_numbers(payload), sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(key, encoded.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def unsealed_state_refusal(change) -> str | None:
    """Why *change* may not be rolled back for want of a keyed seal over its state, or ``None``.

    Once the unkeyed floor is set (see `unkeyed_floor`), a row rolls back only if a keyed hash covers what the
    rollback applies: a v4 row, or an older one ``seal_audit_history`` sealed. Through v3 the restored state was
    outside the hash, and v1 needs no key, so an unsealed older row, or one a database writer inserted, would restore
    whatever the writer chose. The refusal follows the floor rather than the key alone because setting the floor is
    the step that closes the history: an upgraded deployment seals its history and then sets the floor, and
    ``init_env`` writes ``0`` for a new one. Without a floor, or without a key, older rows keep rolling back as before.
    """
    if unkeyed_floor() is None:
        return None
    if change.hash_algorithm in STATE_SEALING_ALGORITHMS or change.legacy_seal:
        return None
    return (
        "This change log entry predates the sealed audit hash and was never sealed, so what it would restore is not "
        "protected. Run `manage.py seal_audit_history` once to seal the history as it stands."
    )


def unkeyed_floor() -> int | None:
    """The highest change-log id an unkeyed (v1) hash or seal may carry, or None when no floor is set.

    A v1 hash or erased seal is a bare SHA-256, which anyone who has read the code can compute over any payload. A
    database writer could therefore rewrite a whole shard as v1 rows, or reseal any row as erased under v1, and every
    check passed (0b-02). ``ACTIVITY_HASH_UNKEYED_THROUGH`` pins the cutover from outside the database: rows with a
    larger id must be keyed. ``0`` accepts no unkeyed row at all, which is right for any deployment that had a key
    from its first row; ``manage.py audit_unkeyed_floor`` prints the value for one that did not. Unset keeps the
    behaviour from before the setting existed and is reported by system check ``activity.W001``. The floor applies
    only while a key is configured, since without one every new row is v1.
    """
    from django.conf import settings

    if not getattr(settings, "ACTIVITY_HASH_KEYS", {}):
        return None
    return getattr(settings, "ACTIVITY_HASH_UNKEYED_THROUGH", None)


def _unkeyed_refused(change, algorithm: str) -> bool:
    if algorithm != "v1":
        return False
    floor = unkeyed_floor()
    return floor is not None and (change.pk is None or change.pk > floor)


def verify_change_hash(change, *, seal_required: bool = True) -> bool:
    """Recompute the integrity hash for *change* and compare to the stored value.

    Returns ``True`` when the row's stored ``after_hash`` matches a fresh
    recomputation under the row's algorithm; ``False`` otherwise. Pure: no
    side effects, no logging. Callers decide whether a mismatch is an alert
    (rollback path: yes, raise + emit ``log_security_event``) or a soft
    annotation (changelog read API: surface a per-row ``verified`` flag).

    Reconstruction of the hash payload is delegated to ``hash_payload_state``.
    The row's stored ``hash_algorithm``, ``hash_key_version``, and (for v3)
    ``prev_hash`` are passed through so each row verifies under the
    algorithm it was written with. ``ActivityHashKeyMissing`` propagates
    when a v2+ row references a key version no longer in settings — the
    caller decides whether that's a tamper signal or a configuration error.

    Erased rows (non-null ``erased_at``) verify against
    ``erased_hash`` instead: the original ``after_hash`` no longer matches
    the scrubbed payload by design, but the erasure routine sealed the
    scrubbed content, so post-erasure tampering is still detectable. The
    ``after_hash`` itself stays authoritative for chain-link checks in
    ``verify_chain``.

    A row or seal under an unknown algorithm, or an unkeyed one past
    :func:`unkeyed_floor`, does not verify. Raising instead would stop the
    integrity check for every shard after it and make each listing page that
    holds the row answer 500.

    ``seal_required=False`` checks the row's own hash or erased seal and skips the legacy-seal requirement the unkeyed
    floor adds. Only ``restore_performer_keys`` passes it, to recognise which deleted account a row names; a row that
    passes only that way still fails verification.
    """
    try:
        return _verify_change_hash(change, seal_required=seal_required)
    except (ValueError, TypeError, AttributeError):
        # A malformed algorithm name, or a state column that is not the dict or diff it must be: tampering, which
        # must read as a failed row rather than an error that stops a listing or a shard walk.
        return False


def _same_hash(expected: str, stored) -> bool:
    """Constant-time comparison that answers False, never raises, for a stored value of any content."""
    return hmac.compare_digest(expected.encode("utf-8"), str(stored or "").encode("utf-8"))


def _legacy_seal_holds(change) -> bool:
    """Whether *change* carries a legacy seal that recomputes. Raises ActivityHashKeyMissing as a row hash does."""
    if not change.legacy_seal or change.legacy_seal_key_version is None:
        # seal_audit_history writes both together; a seal without its key version was not written by it.
        return False
    return _same_hash(compute_legacy_seal(change, hash_key_version=change.legacy_seal_key_version), change.legacy_seal)


def _verify_change_hash(change, *, seal_required: bool = True) -> bool:
    if change.hash_algorithm in CHAINED_ALGORITHMS and change.sequence_no is None:
        # Written with a chain position by construction; without one it was copied or cut out of its chain.
        return False
    # Once the floor is set the history was sealed (seal_audit_history runs first), so an older row with no seal had
    # its seal stripped or was inserted since. Failing here, not only at rollback, is what lets the integrity check
    # see it and keeps a later seal run from sealing it.
    closed = seal_required and unkeyed_floor() is not None
    if change.erased_at is not None:
        if _unkeyed_refused(change, change.erased_hash_algorithm):
            return False
        if closed and change.erased_hash_algorithm in LEGACY_ERASED_ALGORITHMS and not _legacy_seal_holds(change):
            # A v1 erased seal below the floor needs no key, so a sealed row rewritten as erased would verify, and a v2
            # seal leaves out the performer, timestamp, request and project, so those could be rewritten (R1-03). Only
            # an erasure from before the upgrade carries either, and seal_audit_history sealed it as erased.
            return False
        expected = compute_erased_hash(
            before_state=change.before_state,
            changes=change.changes,
            after_hash=change.after_hash,
            content_type_id=change.content_type_id,
            object_id=change.object_id,
            action=change.action,
            erased_at=change.erased_at.isoformat(),
            algorithm=change.erased_hash_algorithm,
            hash_key_version=change.erased_hash_key_version,
            performed_by_id=change.performed_by_id,
            timestamp=change.created_at.isoformat(),
            activity_id=change.activity_id,
            project=change.project,
            extra_payload=change.extra_payload,
        )
        return _same_hash(expected, change.erased_hash)
    if _unkeyed_refused(change, change.hash_algorithm):
        return False
    needs_seal = seal_required and (
        bool(change.legacy_seal) or (closed and change.hash_algorithm not in STATE_SEALING_ALGORITHMS)
    )
    if needs_seal and not _legacy_seal_holds(change):
        return False
    for payload in _hash_payloads(change):
        expected = compute_audit_hash(
            payload,
            performed_by_id=change.performed_by_id,
            content_type_id=change.content_type_id,
            object_id=change.object_id,
            action=change.action,
            timestamp=change.created_at.isoformat(),
            algorithm=change.hash_algorithm,
            hash_key_version=change.hash_key_version,
            prev_hash=change.prev_hash if change.hash_algorithm in CHAINED_ALGORITHMS else None,
            extra_payload=change.extra_payload or None,
            before_state=change.before_state,
            changes=change.changes,
            activity_id=change.activity_id,
            project=change.project,
        )
        if _same_hash(expected, change.after_hash):
            return True
    return False


def _hash_payloads(change):
    """The payloads *change*'s hash may have been computed over: the canonical one, then a ROLLBACK row's old shapes.

    Until fix PR 11 a rollback that deleted a row hashed ``{}`` and one that recreated a row hashed the whole row,
    where verification rebuilds the payload from ``before_state`` and ``changes``, which leave out the null values; so
    every such row failed verification and broke its shard's chain. Both shapes are functions of the row's own columns
    (and, for a recreation, of the model's fields), so accepting them gives a writer no choice the canonical shape does
    not: a v4 row's hash covers ``before_state`` and ``changes`` themselves. Rows written since hash the canonical
    shape. A recreation whose model has gained a column since still fails.
    """
    yield hash_payload_state(change.action, change.before_state, change.changes)
    if change.action != ObjectChangeLog.ACTION_ROLLBACK:
        return
    changes = change.changes or {}
    if change.before_state and all(delta.get("to") is None for delta in changes.values()):
        yield {}
    if not change.before_state:
        model_class = change.content_type.model_class()
        if model_class is not None:
            restored = {field.attname: None for field in model_class._meta.concrete_fields}
            restored.update({key: delta.get("to") for key, delta in changes.items()})
            yield restored


class ChainVerificationResult:
    """Outcome of a per-content_type chain walk.

    Attributes:

    - ``content_type_id`` — the shard walked.
    - ``rows_checked`` — number of chained (v3) rows verified.
    - ``first_break_sequence_no`` — ``sequence_no`` of the first row whose
      hash recomputation failed, or ``None`` when the whole chain verified.
      The verification continues past the break to count downstream
      failures, since every row N+k after a break has a stale
      ``prev_hash`` reference too.
    - ``downstream_break_count`` — number of rows after the first break that
      also fail recomputation. Useful for SIEM alerting: a chain with a
      single bad row + healthy tail looks very different from a chain that
      was retroactively rewritten end-to-end.
    - ``gap_sequence_nos`` — list of missing ``sequence_no`` values between
      the first row and the last row in the chain. A non-empty list means
      rows were deleted; the chain itself may still verify for the rows
      that remain.
    - ``key_missing_rows`` — rows whose ``hash_key_version`` names a key that
      is not configured. Each is also counted as a break, and the walk goes on.
    - ``genesis_ok`` — ``True`` when the first row's ``prev_hash`` matches
      ``genesis_sentinel(content_type_id)``. A False here means either the
      chain was lifted from another shard or the first row's prev_hash was
      tampered with.

    ``ok`` is the headline bool — True only when there is no break, no
    gap, and the genesis sentinel matches.
    """

    def __init__(
        self,
        content_type_id: int,
        rows_checked: int,
        first_break_sequence_no: int | None,
        downstream_break_count: int,
        gap_sequence_nos: list[int],
        genesis_ok: bool,
        key_missing_rows: int = 0,
    ):
        self.key_missing_rows = key_missing_rows
        self.content_type_id = content_type_id
        self.rows_checked = rows_checked
        self.first_break_sequence_no = first_break_sequence_no
        self.downstream_break_count = downstream_break_count
        self.gap_sequence_nos = gap_sequence_nos
        self.genesis_ok = genesis_ok

    @property
    def ok(self) -> bool:
        return self.first_break_sequence_no is None and not self.gap_sequence_nos and self.genesis_ok

    def __repr__(self) -> str:
        return (
            f"ChainVerificationResult(content_type_id={self.content_type_id}, "
            f"rows_checked={self.rows_checked}, "
            f"first_break_sequence_no={self.first_break_sequence_no}, "
            f"downstream_break_count={self.downstream_break_count}, "
            f"gap_sequence_nos={self.gap_sequence_nos}, "
            f"genesis_ok={self.genesis_ok}, ok={self.ok})"
        )


def verify_chain(content_type) -> ChainVerificationResult:
    """Walk the chained (v3 and v4) rows for *content_type* in ``sequence_no``
    order and report on chain integrity.

    Pre-chain rows (``sequence_no IS NULL``) are excluded — they verify
    individually via ``verify_change_hash`` under their own algorithm but
    are not part of the linked sequence.

    The walk does not stop at the first break — every row past a break
    has a stale ``prev_hash`` reference, so reporting the downstream count
    distinguishes "one tampered row in an otherwise healthy chain" from
    "retroactive end-to-end rewrite." The caller (typically the periodic
    integrity-check task) decides what to do with each finding.

    Rows are streamed in chunks, so memory does not grow with the shard (0b-17).
    """
    rows = (
        ObjectChangeLog.objects.filter(
            content_type=content_type,
            sequence_no__isnull=False,
        )
        .order_by("sequence_no")
        .iterator(chunk_size=_CHAIN_CHUNK)
    )

    # Two break classes:
    # - Content: the row's own ``after_hash`` does not recompute to the
    #   stored value (verify_change_hash returns False).
    # - Link: ``row[N+1].prev_hash`` does not match ``row[N].after_hash``.
    #   Catches the "tamper + recompute that row's hash to cover the
    #   single-row check" attack — the attacker would have to also
    #   recompute every subsequent row's hash to keep the links intact,
    #   which forces full-tail rewriting.
    rows_checked = 0
    key_missing_rows = 0
    genesis_ok = True
    gaps: list[int] = []
    first_break = None
    additional_breaks = 0
    prev_seq = None
    prev_after_hash = None
    for row in rows:
        if rows_checked == 0:
            # Genesis: the first row's prev_hash must be the per-shard sentinel.
            genesis_ok = row.prev_hash == genesis_sentinel(content_type.pk)
        elif row.sequence_no > prev_seq + 1:
            # Gap: missing sequence_no values within the observed range.
            gaps.extend(range(prev_seq + 1, row.sequence_no))
        rows_checked += 1
        try:
            broken = not verify_change_hash(row)
        except ActivityHashKeyMissing:
            # Counted against the row, so one row naming an absent key version cannot hide the rest of the shard.
            broken = True
            key_missing_rows += 1
        if prev_after_hash is not None and row.prev_hash != prev_after_hash:
            broken = True
        if broken:
            if first_break is None:
                first_break = row.sequence_no
            else:
                additional_breaks += 1
        prev_seq = row.sequence_no
        prev_after_hash = row.after_hash

    return ChainVerificationResult(
        content_type_id=content_type.pk,
        rows_checked=rows_checked,
        first_break_sequence_no=first_break,
        downstream_break_count=additional_breaks,
        gap_sequence_nos=gaps,
        genesis_ok=genesis_ok,
        key_missing_rows=key_missing_rows,
    )


def verify_unchained(content_type) -> tuple[int, int]:
    """Verify each row of *content_type* outside the chain (``sequence_no IS NULL``); ``(checked, failed)``.

    These are rows written before a key existed (v1) or under v2, which the chain walk skips. A whole shard
    rewritten as such rows leaves the chain walk with nothing to check, so the integrity check verifies them here.
    """
    checked = failed = 0
    rows = ObjectChangeLog.objects.filter(content_type=content_type, sequence_no__isnull=True).order_by("pk")
    for row in rows.iterator(chunk_size=_CHAIN_CHUNK):
        checked += 1
        # A chained algorithm is always written with a position; one without has been copied or cut out of its
        # chain, which the chain walk would otherwise never see because ``sequence_no`` is in no hash.
        if row.hash_algorithm in CHAINED_ALGORITHMS:
            failed += 1
            continue
        try:
            if not verify_change_hash(row):
                failed += 1
        except ActivityHashKeyMissing:
            failed += 1
    return checked, failed


_CHAIN_CHUNK = 2000


def diff_states(before_state: dict, after_state: dict) -> dict:
    """Return field-level delta between two serialized states."""

    all_keys = set(before_state.keys()) | set(after_state.keys())
    changes = {}
    for key in all_keys:
        before_value = before_state.get(key)
        after_value = after_state.get(key)
        if before_value != after_value:
            changes[key] = {
                "from": before_value,
                "to": after_value,
            }
    return changes


def record_api_activity(
    request,
    verb: str,
    *,
    status_code: int | None = None,
    target_obj=None,
    target_identifier: str | None = None,
    metadata: dict | None = None,
):
    """Create an Activity row for a request-level event."""

    # Only log actor for logged-in users.
    actor = getattr(request, "user", None)
    if actor and not getattr(actor, "is_authenticated", False):
        actor = None

    method = getattr(request, "method", "") or ""
    path = getattr(request, "path", "") or ""

    target_content_type = None
    target_object_id = ""
    if target_obj is not None:
        target_content_type = ContentType.objects.get_for_model(target_obj, for_concrete_model=False)
        target_object_id = str(getattr(target_obj, "pk", ""))

    activity = Activity.objects.create(
        actor=actor,
        verb=verb,
        method=method,
        path=path,
        status_code=status_code,
        target_content_type=target_content_type,
        target_object_id=target_object_id,
        target_identifier=target_identifier or path,
        metadata=metadata or {},
    )
    return activity


def log_activity(
    verb: str,
    *,
    target=None,
    metadata: dict | None = None,
) -> None:
    """Annotate the current request's ``Activity`` row with semantic context.

    Intended call site: after the endpoint resolves its work but before
    returning the response.

    The middleware created the ``Activity`` row at request entry with the
    default verb (lowercased HTTP method) and no target. This helper
    overrides those defaults with the operation-specific semantics:

    - ``verb`` — required. Which verb to use is settled by
      ``activity/README.md`` → *Verb taxonomy*, which names the base
      actions and the distinctions the platform draws between them; the
      verbs already in use are listed per app in the *Verb registry*
      after it, which a new verb joins in the commit that introduces it.
    - ``target`` — optional model instance the request operated on. When
      passed, ``target_content_type`` and ``target_object_id`` are filled
      in from the instance. Listing endpoints and bulk actions without a
      single target row pass ``None``.
    - ``metadata`` — optional dict merged into ``activity.metadata``.
      Existing keys on the live activity are preserved; new keys override
      colliding entries. Used only for context that is NOT already
      recoverable from ``target`` or its linked ``ObjectChangeLog`` row:

      - counts, filter parameters, queries (list/search/probe endpoints
        that produce no ``ObjectChangeLog`` row);
      - derived insights — ``fields_updated``, ``key_changed``,
        ``rolled_back_count``, comparison results;
      - bulk-operation identifiers when ``target_*`` only fits one row
        (e.g. ``change_ids`` for ``activity.rollback.bulk``).

      Do NOT duplicate fields already present in the target's snapshot
      (``peer_url`` on a peer create / delete, ``endpoint`` on a
      subscription create) — the linked CL row is joinable via
      ``activity_id`` and is the source of truth for the snapshot.

    No-op when there is no request-scoped Activity (signals fired outside
    an API request — Celery tasks, management commands, the shell).

    Only the fields actually mutated by this call are passed to
    ``save(update_fields=...)`` so concurrent writes to other Activity
    fields (e.g. the middleware's exit-time ``status_code``) are
    preserved.

    Example::

        log_activity(
            verb="notifications.subscription.create",
            target=subscription,
            metadata={"upserted": not created},
        )

    For destructive operations, call ``log_activity`` BEFORE the delete
    inside a ``transaction.atomic()`` block so ``target.pk`` is still
    populated when the audit row is updated and the two writes commit
    or roll back together::

        with transaction.atomic():
            log_activity(verb="federation.peer.delete", target=peer)
            peer.delete()
    """
    activity = get_current_activity()
    if activity is None:
        return

    update_fields = ["verb"]
    activity.verb = verb

    if target is not None:
        # ``target.pk`` may be None for an in-memory instance that was
        # never persisted (e.g. a model created in a failed transaction)
        # — in that case we still set the content type so the row's app /
        # model is queryable, but skip the object_id. This is rare;
        # typical callers pass a saved instance.
        pk = getattr(target, "pk", None)
        activity.target_content_type = ContentType.objects.get_for_model(target, for_concrete_model=False)
        update_fields.append("target_content_type")
        if pk is not None:
            activity.target_object_id = str(pk)
            update_fields.append("target_object_id")

    if metadata:
        activity.metadata = {**(activity.metadata or {}), **metadata}
        update_fields.append("metadata")

    activity.save(update_fields=update_fields)


def create_chained_change_log(
    *,
    content_type,
    object_id: str,
    action: str,
    performed_by,
    before_state: dict,
    changes: dict | None,
    hash_payload: dict,
    timestamp,
    activity=None,
    project: str = "",
    extra_payload: dict | None = None,
):
    """Create an ``ObjectChangeLog`` row, chaining it under v4 when a key is
    configured and writing standalone (v1) otherwise.

    Single source of truth for ``ObjectChangeLog`` writes from production
    code — every signal handler and explicit recorder funnels through here
    so the chain-lock + tail-read + sequence-no allocation logic lives in
    exactly one place. Callers pass the pre-computed ``hash_payload`` (what
    the hash is computed over for the given action; see
    ``hash_payload_state``) so the function does not have to re-derive it
    from before_state / changes / action again.

    ``extra_payload`` is stored verbatim on the row and mixed into the
    audit hash. Used for derived-state digests (see ``verify_derived_state``
    and AGENTS.md → *Bulk ORM operations bypass the audit signal*). Pass
    ``None`` or empty dict for ordinary writes so the hash stays
    byte-identical to its pre-extra_payload form.

    When ``activity`` is omitted (or explicitly ``None``), falls back to
    ``get_current_activity()`` so callers inside an audited scope attach
    to the surrounding parent without threading it through every call
    site. The signal-driven path always passes its resolved activity
    value explicitly; the fallback only triggers for callers that don't
    bother (or for tests that want default behaviour). An omitted
    ``project`` is taken from the activity in the same way, so a bulk write
    recorded on a project's request carries the project's name as a
    signalled one does.

    On PostgreSQL a chained row is written just before the outermost
    transaction commits, so that its chain locks are taken together, in one
    order, and held briefly (see ``_append_to_chains``). Until then the
    returned row has no primary key and no hash, and a query does not find
    it; ``write_waiting_changes`` is for the callers that need it sooner.
    The row still commits or rolls back with the change it records.
    """
    if activity is None:
        activity = get_current_activity()
    project = project or getattr(activity, "project", "")
    algorithm, key_version = current_write_hash_version()
    stored_extra = dict(extra_payload) if extra_payload else {}

    activity_id = getattr(activity, "pk", None)
    if algorithm not in CHAINED_ALGORITHMS:
        return ObjectChangeLog.objects.create(
            activity=activity,
            project=project,
            content_type=content_type,
            object_id=object_id,
            action=action,
            performed_by=performed_by,
            before_state=before_state,
            changes=changes,
            extra_payload=stored_extra,
            hash_algorithm=algorithm,
            hash_key_version=key_version,
            after_hash=compute_audit_hash(
                hash_payload,
                performed_by_id=getattr(performed_by, "pk", None),
                content_type_id=content_type.pk,
                object_id=object_id,
                action=action,
                timestamp=timestamp.isoformat(),
                algorithm=algorithm,
                hash_key_version=key_version,
                extra_payload=extra_payload or None,
                before_state=before_state,
                changes=changes,
                activity_id=activity_id,
                project=project,
            ),
            created_at=timestamp,
        )

    # By key, because the performer may be deleted, and its instance lose its key, before the row is written.
    row = ObjectChangeLog(
        activity_id=activity_id,
        project=project,
        content_type=content_type,
        object_id=object_id,
        action=action,
        performed_by_id=getattr(performed_by, "pk", None),
        # Copies: the row may be written later than this, and records the state as it is now.
        before_state=copy.deepcopy(before_state),
        changes=copy.deepcopy(changes),
        extra_payload=copy.deepcopy(stored_extra),
        hash_algorithm=algorithm,
        hash_key_version=key_version,
        created_at=timestamp,
    )
    pending = (row, copy.deepcopy(hash_payload), contextvars.copy_context())
    with transaction.atomic():
        if _defers_chain_writes(connection):
            connection.before_commit(_append_to_chains, pending)
        else:
            _append_to_chains([pending])
    return row


def _defers_chain_writes(connection) -> bool:
    """Whether a chained row waits for its transaction to commit.

    It does on the platform's PostgreSQL backend. Elsewhere it is written at once: SQLite takes no chain lock, and
    another backend offers no moment before the commit. A test's own transaction never commits.
    """
    return hasattr(connection, "before_commit") and not any(
        getattr(block, "_from_testcase", False) for block in connection.atomic_blocks
    )


def write_waiting_changes() -> None:
    """Write the open transaction's waiting change-log rows now, for a caller about to read or scrub the log.

    Its chain locks are then held until the transaction ends, so nothing else should call this.
    """
    if connection.in_atomic_block and _defers_chain_writes(connection):
        connection.run_before_commit()


def _append_to_chains(pending: list) -> None:
    """Link and insert *pending* rows, in the order they were recorded.

    Every shard's lock is taken first and in one order, so that two transactions never each hold the lock the other
    waits for. Insertion order is kept because a bulk rollback undoes changes newest first.
    """
    with transaction.atomic():
        for content_type_id in sorted({row.content_type_id for row, _payload, _context in pending}):
            acquire_chain_lock(content_type_id)
        for row, hash_payload, context in pending:
            # Receivers of the row's post_save see the context the change was made in.
            context.run(_append_to_chain, row, hash_payload)


def _append_to_chain(row, hash_payload: dict) -> None:
    tail = chain_tail(row.content_type)
    row.prev_hash = genesis_sentinel(row.content_type_id) if tail is None else tail.after_hash
    row.sequence_no = 1 if tail is None else tail.sequence_no + 1
    row.after_hash = compute_audit_hash(
        hash_payload,
        performed_by_id=row.performed_by_id,
        content_type_id=row.content_type_id,
        object_id=row.object_id,
        action=row.action,
        timestamp=row.created_at.isoformat(),
        algorithm=row.hash_algorithm,
        hash_key_version=row.hash_key_version,
        prev_hash=row.prev_hash,
        extra_payload=row.extra_payload or None,
        before_state=row.before_state,
        changes=row.changes,
        activity_id=row.activity_id,
        project=row.project,
    )
    row.save(force_insert=True)


def record_create_change(
    *,
    actor,
    obj,
    activity: Activity | None = None,
    project: str = "",
    extra_payload: dict | None = None,
):
    """Create a create change-log entry for a newly created object.

    ``before_state`` stores the initial field values of the created object
    (analogous to how ``record_delete_change`` stores the final state before
    deletion). Rolling back a create entry deletes the object; the rollback
    log entry captures the deleted state so the deletion is itself undoable.

    The ``activity`` parameter is forwarded to ``create_chained_change_log``;
    leaving it ``None`` defers to that helper's current-activity fallback.
    """
    created_state = serialize_instance(obj)
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()
    return create_chained_change_log(
        content_type=content_type,
        object_id=str(obj.pk),
        action=ObjectChangeLog.ACTION_CREATE,
        performed_by=actor,
        before_state=created_state,
        changes=None,
        hash_payload=created_state,
        timestamp=now,
        activity=activity,
        project=project,
        extra_payload=extra_payload,
    )


def record_modify_change(
    *,
    actor,
    obj,
    before_state: dict,
    activity: Activity | None = None,
    project: str = "",
    extra_payload: dict | None = None,
):
    """Create a modify change-log entry for an updated object.

    ``extra_payload`` rides on the audit hash and gets stored on the row.
    Used to cover derived state that bulk-creates / bulk-updates wouldn't
    otherwise audit — pass a dict whose keys match digester registrations
    in ``activity.derived_state.register_derived_state_digester``.
    """

    after_state = serialize_instance(obj)
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()
    return create_chained_change_log(
        content_type=content_type,
        object_id=str(obj.pk),
        action=ObjectChangeLog.ACTION_MODIFY,
        performed_by=actor,
        before_state=before_state,
        changes=diff_states(before_state, after_state),
        hash_payload=after_state,
        timestamp=now,
        activity=activity,
        project=project,
        extra_payload=extra_payload,
    )


def record_delete_change(
    *,
    actor,
    obj,
    before_state: dict,
    activity: Activity | None = None,
    project: str = "",
    extra_payload: dict | None = None,
):
    """Create a delete change-log entry for a deleted object."""

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()
    return create_chained_change_log(
        content_type=content_type,
        object_id=str(obj.pk),
        action=ObjectChangeLog.ACTION_DELETE,
        performed_by=actor,
        before_state=before_state,
        changes=None,
        hash_payload={},
        timestamp=now,
        activity=activity,
        project=project,
        extra_payload=extra_payload,
    )


def _has_write_access_for_ref(user, change: ObjectChangeLog) -> bool:
    """Check AccessRight write permission using content_type + object_id reference."""

    from epicurrents.models import AccessRight

    return AccessRight.objects.has_permission_for_ref(
        user=user,
        content_type=change.content_type,
        object_id=change.object_id,
        permission_field="can_write",
    )


class RollbackRefused(ValueError):
    """A registered rollback guard refused the rollback: restoring the state would bypass a rule of the owning app."""


# model label (lowercase ``app_label.model_name``) -> guards; see register_rollback_guard.
_ROLLBACK_GUARDS: dict[str, list] = {}

# guard -> its form for a chunk of entries; see register_rollback_guard.
_ROLLBACK_GUARD_BATCHES: dict = {}


def register_rollback_guard(model_label: str, guard, *, batch=None) -> None:
    """Register a guard consulted before any rollback of a change on *model_label*.

    Signature: ``guard(change, existing_obj) -> str | None``; return a reason to refuse, or
    ``None`` to allow. ``existing_obj`` is the live row or ``None`` when it is gone. A rollback
    writes rows directly, past every endpoint rule, so an app whose rows carry rules the
    endpoints enforce (a pool's configuration, a release record) registers a guard from its
    ``AppConfig.ready()`` refusing the rollbacks that would break them. Guards apply to
    superusers too: they protect invariants, not access. Idempotent per callable.

    *batch* is the guard for a chunk of the change listing: ``batch(entries) -> Mapping``, with
    *entries* a list of ``(change, existing_obj)`` pairs, returning a reason by ``change.pk`` for
    each entry the guard would refuse. A guard that runs a query registers one, so a page of the
    listing pays for the query once; a guard without one is asked for each entry, which is slow
    and never wrong. The single and bulk rollback paths always ask the guard itself.
    """
    guards = _ROLLBACK_GUARDS.setdefault(model_label.lower(), [])
    if guard not in guards:
        guards.append(guard)
    if batch is not None:
        _ROLLBACK_GUARD_BATCHES[guard] = batch


def rollback_refusal(change: ObjectChangeLog, existing_obj=None) -> str | None:
    """The first reason a registered guard gives for refusing to roll back *change*, or ``None``.

    ``existing_obj`` is fetched when not supplied, so a pre-flight check and the execution path
    decide on the same row.
    """
    unsealed = unsealed_state_refusal(change)
    if unsealed:
        return unsealed
    guards = _guards_for(change)
    if not guards:
        return None
    if existing_obj is None:
        existing_obj = _live_object(change)
    return _first_refusal(guards, change, existing_obj)


def _guards_for(change: ObjectChangeLog) -> list:
    """The guards registered for the model *change* was recorded on."""
    return _ROLLBACK_GUARDS.get(f"{change.content_type.app_label}.{change.content_type.model}".lower(), [])


def _first_refusal(guards, change: ObjectChangeLog, existing_obj) -> str | None:
    """The first reason one of *guards* gives against *change*, with *existing_obj* the live row or ``None``."""
    for guard in guards:
        reason = guard(change, existing_obj)
        if reason:
            return reason
    return None


def can_rollback_change(user, change: ObjectChangeLog, existing_obj=None, *, check_references: bool = True) -> bool:
    """Return True when user may rollback the given change log entry and no registered guard refuses it.

    The access half is :func:`_may_rollback_by_access`; a guard refusal (:func:`rollback_refusal`)
    makes the answer False for every caller, superusers included, so a listing of rollbackable
    changes and a bulk pre-flight never offer what execution would refuse.

    ``check_references=False`` leaves out the check that the rows the entry's foreign keys would name exist. The bulk
    path passes it: a parent its own batch restores does not exist yet at the pre-flight, and the batch checks the
    references once after its last entry instead (:func:`dangling_reference_refusal`).
    """
    if existing_obj is None:
        existing_obj = _live_object(change)
    if not _may_rollback_by_access(user, change, existing_obj):
        return False
    return (
        rollback_refusal(change, existing_obj) is None
        and _trash_refusal(user, change, existing_obj) is None
        and (not check_references or _missing_reference_refusal(change, existing_obj) is None)
    )


def _live_object(change: ObjectChangeLog):
    """The row *change* was recorded on as it stands now, ``None`` when it or its model is gone."""
    model_class = change.content_type.model_class()
    if model_class is None:
        return None
    return model_class._default_manager.filter(pk=change.object_id).first()


def rollbackable_change_ids(user, changes) -> set:
    """The primary keys among *changes* that :func:`can_rollback_change` answers True for, decided together.

    The form a listing uses: it asks what ``can_rollback_change(user, change)`` asks of each entry, with no
    ``existing_obj`` supplied, in a fixed number of queries for each model among *changes* where the per-entry form
    costs up to three an entry. The live rows authorship and a guard read are loaded once for each model, and the
    write rows of every entry but a CREATE in one query. A guard is asked through the batch form it
    registered, or for each entry where it registered none. A change to either form's rule is a change to both;
    the listing would otherwise offer a rollback that execution refuses, or hide one it allows.
    """
    from epicurrents.models import AccessRight
    from epicurrents.permissions import can_modify_object

    changes = list(changes)
    superuser = bool(user and getattr(user, "is_superuser", False))

    guards = {change.pk: _guards_for(change) for change in changes}
    live_refs: dict[int, set[str]] = {}
    write_refs: dict[int, set[str]] = {}
    for change in changes:
        # Loaded for every caller: what a rollback writes, which the guards and the reference check read, depends on
        # whether the row is live.
        live_refs.setdefault(change.content_type_id, set()).add(change.object_id)
        if not superuser and not rollback_deletes(change):
            write_refs.setdefault(change.content_type_id, set()).add(change.object_id)

    live: dict[tuple[int, str], object] = {}
    for content_type_id, object_ids in live_refs.items():
        model_class = ContentType.objects.get_for_id(content_type_id).model_class()
        if model_class is None:
            continue
        for obj in model_class._default_manager.filter(pk__in=object_ids):
            live[(content_type_id, str(obj.pk))] = obj

    written: set[tuple[int, str]] = set()
    if write_refs:
        targets = models.Q()
        for content_type_id, object_ids in write_refs.items():
            targets |= models.Q(content_type_id=content_type_id, object_id__in=object_ids)
        from epicurrents.permissions import ROW_FIELDS, settle_rows

        rows_of: dict[int, list[dict]] = {}
        for row in (
            AccessRight.objects.active()
            .for_target(user)
            .filter(targets, can_write=True)
            .values(*ROW_FIELDS, "content_type_id")
        ):
            rows_of.setdefault(row["content_type_id"], []).append(row)
        # A write row from a delegate who may no longer share the object or write it conveys nothing, as in
        # can_write_object.
        for content_type_id, rows in rows_of.items():
            effects = settle_rows(ContentType.objects.get_for_id(content_type_id), rows)
            written |= {
                (content_type_id, row["object_id"])
                for row in rows
                if row["pk"] in effects and effects[row["pk"]].can_write
            }

    allowed = []
    for change in changes:
        ref = (change.content_type_id, change.object_id)
        existing_obj = live.get(ref)
        by_access = (
            superuser
            or (existing_obj is not None and can_modify_object(user=user, obj=existing_obj))
            or (not rollback_deletes(change) and ref in written)
        )
        if by_access:
            allowed.append((change, existing_obj))
    unsealed = {change.pk for change, _obj in allowed if unsealed_state_refusal(change)}
    # Asked for each entry: only an entry that would trash or untrash its object costs the author check.
    trash = {change.pk for change, obj in allowed if _trash_refusal(user, change, obj)}
    # Asked for each entry too: only an entry that repoints a foreign key costs a query.
    dangling = {change.pk for change, obj in allowed if _missing_reference_refusal(change, obj)}
    return {change.pk for change, _obj in allowed} - unsealed - trash - dangling - _refused_change_ids(allowed, guards)


def _refused_change_ids(entries: list, guards: dict) -> set:
    """The primary keys among *entries*, ``(change, existing_obj)`` pairs, that a guard refuses.

    *guards* maps a change's primary key to the guards of its model. Each guard is asked once for the entries it
    covers through its batch form, or for each of them where it has none, and an entry an earlier guard refused is
    not put to a later one, as :func:`_first_refusal` stops at the first reason.
    """
    covered: dict = {}
    for change, existing_obj in entries:
        for guard in guards[change.pk]:
            covered.setdefault(guard, []).append((change, existing_obj))
    refused: set = set()
    for guard, guarded in covered.items():
        guarded = [entry for entry in guarded if entry[0].pk not in refused]
        if not guarded:
            continue
        batch = _ROLLBACK_GUARD_BATCHES.get(guard)
        if batch is not None:
            refused |= {pk for pk, reason in batch(guarded).items() if reason}
        else:
            refused |= {change.pk for change, existing_obj in guarded if guard(change, existing_obj)}
    return refused


def _may_rollback_by_access(user, change: ObjectChangeLog, existing_obj=None) -> bool:
    """Return True when user holds the access to rollback the given change log entry.

    Checks (in order):
    1. Superuser — always allowed.
    2. Entries whose rollback deletes the object (:func:`rollback_deletes`) — authorship only (``can_modify_object``).
       Rolling back a creation destroys the object, and a ``can_write``
       grant is a collaboration permission, not a deletion permission: a
       grantee who could roll back the CREATE entry of a shared object
       would hold a destruction path its owner never delegated. The
       object is fetched here when ``existing_obj`` is not supplied, so
       API pre-flight checks resolve authorship the same way the
       execution path does.
    3. Object authorship — the user is the author of the object as it
       stands (via ``can_modify_object``).
    4. Write access right — an active ``AccessRight`` with ``can_write=True``
       on the target object.

    ``existing_obj`` is the live row, which ``rollback_change`` has already
    fetched; without one it is fetched here, so a pre-flight check and a
    listing answer as execution does. An author holds no access row on an
    object nobody shared, so step 3 is what allows them their own.
    """

    from epicurrents.permissions import can_modify_object

    if user and getattr(user, "is_superuser", False):
        return True

    if existing_obj is None:
        existing_obj = _live_object(change)
    if existing_obj is not None and can_modify_object(user=user, obj=existing_obj):
        return True
    if rollback_deletes(change):
        return False

    return _has_write_access_for_ref(user=user, change=change)


def rollback_deletes(change: ObjectChangeLog) -> bool:
    """True when rolling back *change* deletes its object: a CREATE entry, or a ROLLBACK entry that recreated the row.

    A rollback that recreated a deleted row recorded an empty ``before_state``, the row not existing before it, so
    undoing it is the deletion a creation rollback is, with the same access rule and the same checks.
    """
    if change.action == ObjectChangeLog.ACTION_CREATE:
        return True
    return change.action == ObjectChangeLog.ACTION_ROLLBACK and not change.before_state


def rollback_target_state(change: ObjectChangeLog, existing_obj=None) -> dict | None:
    """The fields a rollback of *change* writes and the value it writes to each, or ``None`` for a creation rollback.

    A rollback restores the diff, not the snapshot (0b-10): for a MODIFY or ROLLBACK entry on a live row only the
    fields the entry changed are written back, so rolling back an old entry leaves every later change to other fields
    standing, a later trash or untrash included. A row that is gone is recreated from the whole snapshot. An entry
    with no recorded changes, which no writer in the tree produces, falls back to the whole snapshot. A guard decides
    on this, not on ``before_state``, so it refuses what the rollback would write and nothing else.
    """
    if rollback_deletes(change):
        return None
    state = change.before_state or {}
    if existing_obj is None or change.action not in (ObjectChangeLog.ACTION_MODIFY, ObjectChangeLog.ACTION_ROLLBACK):
        return dict(state)
    if not change.changes:
        return dict(state)
    return {key: state[key] for key in change.changes if key in state}


def rollback_changed_fields(change: ObjectChangeLog, existing_obj, fields) -> set[str]:
    """Which of *fields* (serialized attnames) a rollback of *change* would set to another value than they hold now.

    The value now is the live row's, or the model's default when the row is gone and the rollback would recreate it.
    A creation rollback changes no field; it deletes the row, which a guard refuses on its own terms.
    """
    target = rollback_target_state(change, existing_obj)
    named = [field for field in fields if field in (target or {})]
    if not named:
        return set()
    current = _current_state(change, existing_obj)
    return {field for field in named if target[field] != current.get(field)}


def field_change_guard(fields, reason: str):
    """A rollback guard refusing, with *reason*, every rollback that would change one of *fields* (attnames).

    For a field an endpoint gates behind a rule the trail cannot replay (step-up, a pipeline's own state, a key
    exchange). A creation rollback changes no field and is left to the model's other guards.
    """
    fields = tuple(fields)

    def guard(change: ObjectChangeLog, existing_obj) -> str | None:
        return reason if rollback_changed_fields(change, existing_obj, fields) else None

    return guard


def _current_state(change: ObjectChangeLog, existing_obj) -> dict:
    """The live row's serialized state, or a fresh instance's when the row is gone."""
    if existing_obj is not None:
        return serialize_instance(existing_obj)
    model_class = change.content_type.model_class()
    return serialize_instance(model_class()) if model_class is not None else {}


# Model labels whose rows a creation rollback may not delete by cascade; see register_rollback_delete_barrier.
_DELETE_BARRIERS: set[str] = set()


def register_rollback_delete_barrier(model_label: str) -> None:
    """Refuse a creation rollback whose delete would cascade to a row of *model_label*.

    A foreign-key cascade deletes rows and never their files, and it skips a model's trash and retention, so a
    rollback reaching a row that owns a file on disk would leave the file with no row, no purge and no erasure path
    (0b-04). Soft-deletable models (a ``deleted_at`` field), models with a ``FileField`` and the many-to-many tables
    Django creates, whose rows go without a delete signal, are barriers without registering; an app registers a model that holds a path to a file in a plain field from ``AppConfig.ready()``.
    """
    _DELETE_BARRIERS.add(model_label.lower())


def _is_delete_barrier(model) -> bool:
    """True when a creation rollback may not delete a row of *model* by cascade."""
    if model._meta.label_lower in _DELETE_BARRIERS:
        return True
    # A many-to-many table Django creates sends no delete signal, so its rows would go with no entry.
    if model._meta.auto_created:
        return True
    for field in model._meta.concrete_fields:
        if field.attname == "deleted_at" or isinstance(field, models.FileField):
            return True
    return False


def _creation_rollback_collector(existing_obj):
    """Collect what deleting *existing_obj* would delete, and refuse when the cascade reaches a barrier model."""
    from django.db import router
    from django.db.models.deletion import Collector

    collector = Collector(using=router.db_for_write(existing_obj.__class__, instance=existing_obj))
    collector.collect([existing_obj])
    reached = {model for model, instances in collector.data.items() if instances}
    reached |= {queryset.model for queryset in collector.fast_deletes if queryset.exists()}
    # The object itself counts: it is not soft-deletable here, so one holding a file would orphan it as a cascade does.
    barriers = sorted(model._meta.label_lower for model in reached if _is_delete_barrier(model))
    if barriers:
        raise RollbackRefused(
            "Rolling back this creation would delete "
            + ", ".join(barriers)
            + " rows, which a rollback does not delete: a row owning a file or kept by a trash and purge, or a "
            "membership the trail does not record. Delete the object through its own endpoint."
        )
    return collector


def _missing_reference_refusal(change: ObjectChangeLog, existing_obj) -> str | None:
    """Refuse a rollback that would point a foreign key at a row that no longer exists.

    A delete records each row whose pointer it nulled (0b-06), and rolling one back while the deleted row is still gone
    would fail on the database's constraint when the transaction commits. The refusal says which row to restore first.
    Only pointers the rollback changes are asked, so an ordinary entry costs no query.
    """
    target = rollback_target_state(change, existing_obj)
    if not target:
        return None
    model_class = change.content_type.model_class()
    if model_class is None:
        return None
    for field in model_class._meta.concrete_fields:
        if not field.is_relation or not getattr(field, "db_constraint", False) or field.attname not in target:
            continue
        value = target[field.attname]
        if value is None or (existing_obj is not None and str(getattr(existing_obj, field.attname)) == str(value)):
            continue
        related = field.related_model._base_manager.filter(**{field.target_field.attname: value})
        if not related.exists():
            return (
                f"This rollback would point {field.name} at a {field.related_model._meta.label_lower} row that no "
                "longer exists; restore that row first."
            )
    return None


def dangling_reference_refusal(instance) -> str | None:
    """Refuse when a foreign key of *instance*, as it now stands, names a row that does not exist.

    The bulk rollback asks it of each restored row after its last entry, inside its transaction, so a batch may
    restore a cascade's parent and its children in any order, as it could before the per-entry check existed.
    """
    if instance is None:
        return None
    for field in instance._meta.concrete_fields:
        if not field.is_relation or not getattr(field, "db_constraint", False):
            continue
        value = getattr(instance, field.attname)
        if value is None:
            continue
        if not field.related_model._base_manager.filter(**{field.target_field.attname: value}).exists():
            return (
                f"A rollback in this batch would point {field.name} at a {field.related_model._meta.label_lower} row "
                "that no longer exists; add the entry that restores it."
            )
    return None


def _trash_refusal(user, change: ObjectChangeLog, existing_obj) -> str | None:
    """Refuse a rollback that trashes or untrashes an object for anyone but its author and superusers.

    Trashing is the author's (decisions.md, 2a-14), and the purge that follows is a recording subject's erasure path,
    so a write grantee rolling back the author's trash would hold the object out of the purge for as long as they
    watched for it (6c-05).
    """
    from epicurrents.permissions import can_modify_object

    if user is not None and getattr(user, "is_superuser", False):
        return None
    if not rollback_changed_fields(change, existing_obj, ("deleted_at",)):
        return None
    if existing_obj is not None and can_modify_object(user=user, obj=existing_obj):
        return None
    return "Only the author or a superuser trashes or restores an object; a rollback cannot do it for them."


def _restore_object_state(model_class, state: dict, *, object_pk, existing_obj=None):
    """Write *state*, the fields :func:`rollback_target_state` names, into the row *object_pk*.

    The target is *object_pk*, the change row's ``object_id``, which is what the
    caller's permission was checked against. A snapshot naming another primary
    key is refused: through v3 the snapshot was outside the hash, and an edited
    DELETE row could point a superuser's restore at a different live row (0b-01).

    A live row is saved with only the restored fields, so a field the entry did not touch keeps its value. A row
    that is gone is recreated from *state*.

    Masked credential sentinels (see ``register_masked_fields``) are skipped —
    the audit trail deliberately never stored the real value, so restoring
    the sentinel would clobber a live secret with an opaque digest string.
    The field keeps whatever value the live row (or the model default) has.

    The caller suppresses the change-log signals: the ROLLBACK row records the write.
    """

    pk_field = model_class._meta.pk.attname
    if pk_field in state and str(state[pk_field]) != str(object_pk):
        raise RollbackRefused("The change log entry's state names another object; refusing to restore it.")
    instance = existing_obj
    if instance is None:
        instance = model_class()
        setattr(instance, pk_field, model_class._meta.pk.to_python(object_pk))

    concrete_fields_by_name = {field.attname: field for field in model_class._meta.concrete_fields}
    written = []
    for key, value in state.items():
        field = concrete_fields_by_name.get(key)
        if field is None or field.primary_key:
            continue
        if isinstance(field, models.BinaryField):
            continue
        if isinstance(value, str) and value.startswith(MASK_PREFIX):
            continue
        setattr(instance, key, value)
        written.append(key)

    if existing_obj is None:
        instance.save(force_insert=True)
    elif written:
        instance.save(update_fields=written)
    return instance


def _create_rollback_activity(*, user, change: ObjectChangeLog):
    """Create a dedicated Activity record describing rollback execution."""

    current_activity = get_current_activity()
    path = current_activity.path if current_activity is not None else "rollback"
    method = current_activity.method if current_activity is not None else "INTERNAL"

    return Activity.objects.create(
        actor=user if user and getattr(user, "is_authenticated", False) else None,
        verb="rollback",
        method=method,
        path=path,
        status_code=200,
        target_content_type=change.content_type,
        target_object_id=change.object_id,
        target_identifier=f"{change.content_type.app_label}.{change.content_type.model}:{change.object_id}",
        metadata={"source_change_id": change.pk},
        project=change.project,
    )


def rollback_change(*, user, change_id: int, check_references: bool = True):
    """Rollback an object to the state saved in a change log entry.

    For ACTION_CREATE entries the rollback is a deletion — soft (via
    ``deleted_at``, preserving the model's trash / retention pipeline) when
    the model supports it, hard otherwise. Returns None in that case
    (rather than a restored instance). The rollback is itself logged as
    ACTION_ROLLBACK with ``before_state`` capturing the deleted object's
    fields, so the deletion can be undone by rolling back the rollback
    entry. A hard delete is refused when its cascade would reach a row that
    owns a file (:func:`register_rollback_delete_barrier`), and every row the
    cascade deletes or repoints is recorded under the rollback's activity
    (0b-04): logging is suppressed for the object itself only.

    For all other actions the fields :func:`rollback_target_state` names are
    restored and the restored instance is returned. An entry whose object was
    deleted recreates it; a DELETE entry whose object exists again is refused.

    Everything happens in one transaction (0b-08): the restore, the rollback
    ``Activity`` and the chained ROLLBACK row are written together or not at all.
    """
    from .request_context import (
        current_activity,
        current_is_audited_context,
        current_user,
    )

    change = ObjectChangeLog.objects.select_related("content_type").get(pk=change_id)
    if change.action == ObjectChangeLog.ACTION_ERASE:
        raise ValueError("Erasure records cannot be rolled back — they carry no object state.")
    if change.erased_at is not None:
        raise ValueError(
            "This change log entry was erased, by a GDPR Art. 17 subject erasure or a row scrub; "
            "its state payload no longer exists and cannot be restored."
        )
    model_class = change.content_type.model_class()
    if model_class is None:
        raise ValueError("Target model for change log no longer exists")

    with transaction.atomic():
        existing_obj = model_class._default_manager.select_for_update().filter(pk=change.object_id).first()
        if not _may_rollback_by_access(user, change, existing_obj):
            raise PermissionError("You do not have permission to rollback this object state")
        refusal = (
            rollback_refusal(change, existing_obj)
            or _trash_refusal(user, change, existing_obj)
            or (_missing_reference_refusal(change, existing_obj) if check_references else None)
        )
        if refusal:
            raise RollbackRefused(refusal)

        # Refuse to apply before_state from a row whose integrity hash no longer
        # matches its contents. A tampered row that silently rolls back would
        # restore the attacker's chosen state; refusing here turns that into a
        # visible, alertable failure.
        if not verify_change_hash(change):
            from epicurrents.security_log import log_security_event

            log_security_event(
                "audit.hash_verification_failed",
                change_id=change.pk,
                content_type=f"{change.content_type.app_label}.{change.content_type.model}",
                object_id=change.object_id,
                action=change.action,
                actor_id=getattr(user, "pk", None),
            )
            raise ChangeHashMismatch(f"Integrity hash mismatch on change log entry {change.pk}; refusing to rollback.")

        deletes = rollback_deletes(change)
        if deletes and existing_obj is None:
            raise ValueError("The object no longer exists; there is nothing for this rollback to delete.")
        pk_field = model_class._meta.pk.attname
        recorded_pk = (change.before_state or {}).get(pk_field)
        # Checked on the whole snapshot, though only the diff is written: a snapshot naming another row is an edited
        # entry (0b-01).
        if not deletes and recorded_pk is not None and str(recorded_pk) != str(change.object_id):
            raise RollbackRefused("The change log entry's state names another object; refusing to restore it.")
        if change.action == ObjectChangeLog.ACTION_DELETE and existing_obj is not None:
            raise ValueError("The deleted object exists again; roll back the entry that recreated it instead.")
        soft = deletes and hasattr(existing_obj, "deleted_at")
        collector = None
        if deletes and not soft:
            collector = _creation_rollback_collector(existing_obj)

        # Capture state before we apply the rollback — this is stored on the
        # ACTION_ROLLBACK log entry so the rollback itself is undoable.
        rollback_before_state = serialize_instance(existing_obj) if existing_obj is not None else {}
        rollback_activity = _create_rollback_activity(user=user, change=change)

        # The rollback's own write is recorded by the ROLLBACK row below, so the signals stay quiet for it. Every
        # other row it touches, a cascade's deletes and repointed foreign keys, is recorded by the signals under the
        # rollback's activity and user, in an audited scope whatever the caller's.
        context = (
            current_user.set(user if user and getattr(user, "is_authenticated", False) else None),
            current_activity.set(rollback_activity),
            current_is_audited_context.set(True),
        )
        try:
            if deletes:
                if soft:
                    # Soft-deletable models go through their own trash /
                    # retention pipeline instead of being hard-deleted —
                    # a rollback must not bypass the purge window that
                    # the normal delete endpoints enforce.
                    token = set_change_logging_suppressed(True)
                    try:
                        existing_obj.deleted_at = timezone.now()
                        existing_obj.save(update_fields=["deleted_at"])
                    finally:
                        reset_change_logging_suppressed(token)
                    restored_state = serialize_instance(existing_obj)
                else:
                    existing_obj._audit_recorded_by_rollback = True
                    collector.delete()
                    restored_state = {}
                restored = None
            else:
                token = set_change_logging_suppressed(True)
                try:
                    restored = _restore_object_state(
                        model_class=model_class,
                        state=rollback_target_state(change, existing_obj),
                        object_pk=change.object_id,
                        existing_obj=existing_obj,
                    )
                finally:
                    reset_change_logging_suppressed(token)
                restored_state = serialize_instance(restored)
        finally:
            current_is_audited_context.reset(context[2])
            current_activity.reset(context[1])
            current_user.reset(context[0])

        performed_by = user if user and getattr(user, "is_authenticated", False) else None
        rollback_changes = diff_states(rollback_before_state, restored_state)
        create_chained_change_log(
            content_type=change.content_type,
            object_id=change.object_id,
            action=ObjectChangeLog.ACTION_ROLLBACK,
            performed_by=performed_by,
            before_state=rollback_before_state,
            changes=rollback_changes,
            # The payload verification rebuilds: ``restored_state`` itself differs from it wherever a value is null on
            # one side only, which every delete and every recreation of a row with a null column has.
            hash_payload=hash_payload_state(ObjectChangeLog.ACTION_ROLLBACK, rollback_before_state, rollback_changes),
            timestamp=timezone.now(),
            activity=rollback_activity,
            project=change.project,  # inherit project scope from the original change
        )

    return restored


def snapshot_instance(instance):
    """Return a model snapshot including primary key for ad-hoc auditing."""

    return model_to_dict(
        instance,
        fields=[f.name for f in instance._meta.concrete_fields if f.name != "id"],
    ) | {instance._meta.pk.attname: getattr(instance, instance._meta.pk.attname)}
