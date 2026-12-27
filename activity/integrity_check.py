"""Periodic audit-trail integrity check.

Consumes ``verify_chain`` and ``verify_derived_state`` from a single
entry point — ``run_integrity_check`` — that the
``verify_audit_integrity`` Celery task wraps for the scheduled
invocation. Designed so an operator can also call it ad-hoc from a
shell when investigating a suspected tamper.

Three layers of checks:

1. **Per-content_type chain verification.** Walks every shard that has
   any row and calls ``verify_chain``, then verifies each row outside the
   chain (v1 and v2) on its own. Detects content-hash tampering,
   chain-link breaks, missing ``sequence_no`` values (gaps), and
   genesis-sentinel mismatches. Every shard is walked, not only chained
   ones, so a shard rewritten as unkeyed rows cannot leave the phase
   (0b-02); with ``ACTIVITY_HASH_UNKEYED_THROUGH`` set, such rows fail.

2. **Per-row derived-state recompute.** Walks recent rows that carry a
   non-empty ``extra_payload`` and runs ``verify_derived_state`` on
   each. Detects tampering with the dependent rows the digest covers
   (e.g. ``SignalInfo`` for a ``Recording``). Scoped to a sliding
   window (``ACTIVITY_DERIVED_CHECK_WINDOW_DAYS``, default 7) because
   the per-row cost is dominated by the digester function; chain
   verification covers older rows comprehensively at a lower cost.

3. **Activity digests.** Recomputes every sealed day of ``Activity``
   rows (``activity.digests``) and reports a day that differs from its
   seal, was sealed late or was not sealed.

Each anomaly emits a structured security event via
``epicurrents.security_log.log_security_event``. Clean runs log a
single INFO summary line.

Limitations:

- An unkeyed (v1) row at or below ``ACTIVITY_HASH_UNKEYED_THROUGH``, or
  every such row when the floor is unset, verifies against a hash anyone
  can compute. The run logs a warning while the floor is unset.
- A missing HMAC key for the row's ``hash_key_version`` raises
  ``ActivityHashKeyMissing`` inside the verification path; the check
  catches it per content_type, emits an event, and continues with the
  next shard so a single missing key does not silently skip the rest.
  Any other error in one shard is reported as ``audit.verification_error``
  for that shard and the walk goes on.
"""

import logging
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from epicurrents.security_log import log_security_event

from .audit import ActivityHashKeyMissing, unkeyed_floor, verify_chain, verify_unchained
from .derived_state import verify_derived_state
from .digests import verify_digests
from .models import ObjectChangeLog

logger = logging.getLogger(__name__)


def _user_sequence_check() -> tuple[bool, int]:
    """Whether the user key sequence has fallen behind a key the trail still holds, and how many errors stopped asking.

    The trail keeps a deleted account's key (S-H9). A ``loaddata`` or a restore that moves the sequence back hands that
    key to the next account, with the deleted account's reads and changes attributed to it. A sequence that cannot be
    read, such as one the database role may not select from, is a verification error rather than a pass.
    """
    from django.contrib.auth import get_user_model

    from epicurrents.security_log import log_security_event

    from .user_keys import highest_kept_user_key, user_key_ceiling

    try:
        ceiling = user_key_ceiling(raise_errors=True)
    except Exception as exc:
        log_security_event(
            "audit.verification_error", content_type=get_user_model()._meta.label_lower, error=type(exc).__name__
        )
        return False, 1
    if ceiling is None:
        return False, 0
    highest = highest_kept_user_key()
    if highest <= ceiling:
        return False, 0
    log_security_event("audit.user_sequence_behind", sequence_last=ceiling, highest_kept_key=highest)
    return True, 0


def run_integrity_check(*, derived_window_days: int | None = None) -> dict[str, Any]:
    """Run chain + derived-state integrity checks. Emit security events
    on every anomaly and return a summary dict for the caller.

    Pass ``derived_window_days`` to override the
    ``ACTIVITY_DERIVED_CHECK_WINDOW_DAYS`` setting (default 7). Set to
    ``0`` to skip the derived-state phase entirely.
    """

    if derived_window_days is None:
        derived_window_days = getattr(settings, "ACTIVITY_DERIVED_CHECK_WINDOW_DAYS", 7)

    chain_summary = _run_chain_phase()
    derived_summary = _run_derived_phase(derived_window_days)
    sequence_behind, sequence_errors = _user_sequence_check()
    activity_days = verify_digests()

    summary = {
        "chains_checked": chain_summary["chains_checked"],
        "chain_rows_checked": chain_summary["rows_checked"],
        "chain_breaks": chain_summary["breaks"],
        "chain_gaps": chain_summary["gaps"],
        "genesis_invalid": chain_summary["genesis_invalid"],
        "key_missing": chain_summary["key_missing"],
        "unchained_rows_checked": chain_summary["unchained_checked"],
        "unchained_failures": chain_summary["unchained_failed"],
        "verification_errors": chain_summary["errors"] + sequence_errors,
        "unkeyed_floor_set": chain_summary["floor_set"],
        "derived_rows_checked": derived_summary["rows_checked"],
        "derived_mismatches": derived_summary["mismatches"],
        "derived_no_digester": derived_summary["no_digester"],
        "user_sequence_behind": sequence_behind,
        "activity_days_checked": activity_days["checked"],
        "activity_day_mismatches": activity_days["mismatches"],
        "activity_days_late": activity_days["late"],
        "activity_days_missing": activity_days["missing"],
    }
    anomaly_count = (
        summary["chain_breaks"]
        + len(summary["chain_gaps"])
        + summary["genesis_invalid"]
        + summary["key_missing"]
        + summary["unchained_failures"]
        + summary["verification_errors"]
        + summary["derived_mismatches"]
        + int(sequence_behind)
        + summary["activity_day_mismatches"]
        + summary["activity_days_late"]
        + summary["activity_days_missing"]
    )
    if not summary["unkeyed_floor_set"]:
        logger.warning(
            "verify_audit_integrity: ACTIVITY_HASH_UNKEYED_THROUGH is not set; an unkeyed audit row verifies "
            "against a hash anyone can compute. Run `manage.py audit_unkeyed_floor`."
        )
    if anomaly_count == 0:
        logger.info(
            "verify_audit_integrity: clean chains=%d chain_rows=%d derived_rows=%d (window_days=%d)",
            summary["chains_checked"],
            summary["chain_rows_checked"],
            summary["derived_rows_checked"],
            derived_window_days,
        )
    else:
        logger.warning(
            "verify_audit_integrity: anomalies=%d chains=%d chain_breaks=%d "
            "gaps=%d genesis_invalid=%d key_missing=%d unchained_failures=%d "
            "verification_errors=%d derived_mismatches=%d activity_day_mismatches=%d activity_days_late=%d "
            "activity_days_missing=%d "
            "(window_days=%d)",
            anomaly_count,
            summary["chains_checked"],
            summary["chain_breaks"],
            len(summary["chain_gaps"]),
            summary["genesis_invalid"],
            summary["key_missing"],
            summary["unchained_failures"],
            summary["verification_errors"],
            summary["derived_mismatches"],
            summary["activity_day_mismatches"],
            summary["activity_days_late"],
            summary["activity_days_missing"],
            derived_window_days,
        )
    return summary


def _run_chain_phase() -> dict[str, Any]:
    """Walk every shard that has a row: its chain, then its rows outside the chain. One event per anomaly class."""

    shard_ct_ids = sorted(ObjectChangeLog.objects.values_list("content_type_id", flat=True).distinct())
    chains_checked = 0
    rows_checked = 0
    breaks = 0
    gaps: list[int] = []
    genesis_invalid = 0
    key_missing = 0
    unchained_checked = 0
    unchained_failed = 0
    errors = 0

    for ct_id in shard_ct_ids:
        try:
            ct = ContentType.objects.get_for_id(ct_id)
        except ContentType.DoesNotExist:
            continue
        label = f"{ct.app_label}.{ct.model}"
        try:
            result = verify_chain(ct)
            checked, failed = verify_unchained(ct)
        except ActivityHashKeyMissing as exc:
            key_missing += 1
            log_security_event("audit.hash_key_missing", content_type=label, reason=str(exc))
            continue
        except Exception as exc:  # one shard must not end the walk for the others
            errors += 1
            log_security_event("audit.verification_error", content_type=label, error=type(exc).__name__)
            continue
        chains_checked += 1
        rows_checked += result.rows_checked
        if result.key_missing_rows:
            key_missing += 1
            log_security_event(
                "audit.hash_key_missing",
                content_type=label,
                reason=f"{result.key_missing_rows} row(s) name a key version that is not configured",
            )
        unchained_checked += checked

        if result.first_break_sequence_no is not None:
            breaks += 1 + result.downstream_break_count
            log_security_event(
                "audit.chain_break",
                content_type=label,
                first_break_sequence_no=result.first_break_sequence_no,
                downstream_break_count=result.downstream_break_count,
            )
        if result.gap_sequence_nos:
            gaps.extend(result.gap_sequence_nos)
            log_security_event(
                "audit.chain_gap",
                content_type=label,
                missing_sequence_nos=result.gap_sequence_nos,
            )
        if not result.genesis_ok:
            genesis_invalid += 1
            log_security_event("audit.genesis_invalid", content_type=label)
        if failed:
            unchained_failed += failed
            log_security_event("audit.unchained_row_invalid", content_type=label, failed_count=failed)

    return {
        "chains_checked": chains_checked,
        "rows_checked": rows_checked,
        "breaks": breaks,
        "gaps": gaps,
        "genesis_invalid": genesis_invalid,
        "key_missing": key_missing,
        "unchained_checked": unchained_checked,
        "unchained_failed": unchained_failed,
        "errors": errors,
        "floor_set": unkeyed_floor() is not None or not getattr(settings, "ACTIVITY_HASH_KEYS", {}),
    }


def _run_derived_phase(window_days: int) -> dict[str, Any]:
    """Walk recent rows with extra_payload; emit events on mismatches."""

    if window_days <= 0:
        return {"rows_checked": 0, "mismatches": 0, "no_digester": 0}

    cutoff = timezone.now() - timedelta(days=window_days)
    queryset = ObjectChangeLog.objects.filter(created_at__gte=cutoff)

    rows_checked = 0
    mismatches = 0
    no_digester = 0
    for row in queryset.iterator():
        if not row.extra_payload:
            continue
        rows_checked += 1
        result = verify_derived_state(row)
        for key, verdict in result.digests.items():
            if verdict == "mismatch":
                mismatches += 1
                log_security_event(
                    "audit.derived_state_mismatch",
                    change_id=row.pk,
                    content_type=f"{row.content_type.app_label}.{row.content_type.model}",
                    object_id=row.object_id,
                    digest_key=key,
                )
            elif verdict == "no_digester":
                no_digester += 1
                log_security_event(
                    "audit.derived_state_no_digester",
                    change_id=row.pk,
                    content_type=f"{row.content_type.app_label}.{row.content_type.model}",
                    digest_key=key,
                )

    return {
        "rows_checked": rows_checked,
        "mismatches": mismatches,
        "no_digester": no_digester,
    }
