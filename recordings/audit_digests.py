"""Derived-state digesters for the recordings app.

`process_recording` writes the final READY audit row with a digest of all
``SignalInfo`` rows attached to the recording, embedded in
``extra_payload``. Tampering with any header-derived ``SignalInfo`` field
after processing changes the recomputed digest, which the audit row's stored
value no longer matches — surfaced by
``activity.derived_state.verify_derived_state``.

``canonical_label`` is **deliberately excluded** from the digest (see
``_DIGEST_EXCLUDED_SIGNAL_FIELDS``): it is a deterministic, derived view of
``label`` (which *is* in the digest), so it adds no tamper-detection value, and
excluding it means introducing the field — and backfilling it on recordings that
were baselined before it existed — cannot raise a false tamper alarm.

The ``source_*`` fields (the channel's labels as the file gave them) are withheld from the audit trail, so
``serialize_instance`` writes them as a constant and the digest covers only whether each is set, not its value.
Their values are author-private and change nothing a reader is served; a digest of them would be a guessable
fingerprint of what de-identification removed, kept for good on the row after the recording is purged. The key
the digest is stored under is therefore ``signal_info_digest_v2``. Rows written before the fields were withheld
carry ``signal_info_digest``, computed over the raw values; ``compute_legacy_signal_info_digest`` recomputes that
form so those baselines keep verifying instead of raising a false tamper alarm. Rows written before
``source_physical_unit`` existed (``recordings.0009``) hashed no such field, so where it is empty on every channel
the legacy form is also accepted without it.

The digest is also mixed into the row's ``after_hash``, so an attacker
who tampers with ``SignalInfo`` and then edits the row's stored digest
to match still breaks chain verification (the row's recomputed
``after_hash`` no longer matches its stored value).
"""

import hashlib
import json

from django.contrib.contenttypes.models import ContentType

from activity.audit import _WITHHELD_FIELDS, _json_safe, serialize_instance

SIGNAL_INFO_DIGEST_KEY = "signal_info_digest_v2"
LEGACY_SIGNAL_INFO_DIGEST_KEY = "signal_info_digest"

# Derived ``SignalInfo`` fields kept OUT of the digest. ``canonical_label`` is a
# deterministic function of ``label`` (already covered), so including it would add
# no tamper-detection value while invalidating every digest baselined before the
# field existed. Excluding it keeps the digest a function of the header-parsed
# descriptor only, stable across the field's introduction and its backfill.
_DIGEST_EXCLUDED_SIGNAL_FIELDS = ("canonical_label",)


def _serialize_signal_for_digest(row) -> dict:
    data = serialize_instance(row)
    for field_name in _DIGEST_EXCLUDED_SIGNAL_FIELDS:
        data.pop(field_name, None)
    return data


def _serialize_signal_raw(row) -> dict:
    """The legacy form: withheld fields at their raw value, as rows were serialised before they were withheld."""
    data = _serialize_signal_for_digest(row)
    for field_name in _WITHHELD_FIELDS.get("recordings.signalinfo", frozenset()):
        data[field_name] = _json_safe(getattr(row, field_name))
    return data


def _signal_rows(recording) -> list | None:
    from recordings.models import RecordingMeta, SignalInfo

    recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    meta = RecordingMeta.objects.filter(content_type=recording_ct, object_id=str(recording.pk)).first()
    if meta is None:
        return None
    return list(SignalInfo.objects.filter(meta=meta).order_by("index"))


# SignalInfo fields added after a legacy baseline could have been written, with the value they were backfilled
# to. A legacy digest may predate each of them; any newer field is in the current digest only.
_LEGACY_LATER_FIELDS = (("source_physical_unit", ""),)


def compute_legacy_signal_info_digest(recording) -> tuple[str, ...]:
    """The forms ``signal_info_digest`` took before the ``source_*`` fields were withheld.

    One with every field, and one without the fields in ``_LEGACY_LATER_FIELDS`` where every channel still holds
    their backfill value, as a baseline from before those fields existed hashed it.
    """
    items = [_serialize_signal_raw(row) for row in _signal_rows(recording) or []]
    forms = [_digest(items)]
    later = [name for name, backfill in _LEGACY_LATER_FIELDS if all(item.get(name) == backfill for item in items)]
    if later and items:
        forms.append(_digest([{k: v for k, v in item.items() if k not in later} for item in items]))
    return tuple(forms)


def compute_signal_info_digest(recording) -> str:
    """Return a deterministic sha256 hex digest over the recording's signals.

    Walks ``RecordingMeta`` → ``SignalInfo`` for the given recording,
    serialises each ``SignalInfo`` row through ``serialize_instance``,
    sorts by channel ``index`` to keep the order stable across DB
    backends, and hashes the canonical JSON.

    Returns ``sha256(b"[]").hexdigest()`` — the deterministic hash of an
    empty JSON array — when the recording has no ``SignalInfo`` rows
    yet (e.g. the row is still PENDING). Same hash for "no rows" vs
    "tampered to remove all rows" — the latter is caught by the parent
    recording's other state diff (signal_count).
    """
    rows = _signal_rows(recording)
    return _digest([_serialize_signal_for_digest(row) for row in rows or []])


def _digest(items: list[dict]) -> str:
    encoded = json.dumps(items, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
