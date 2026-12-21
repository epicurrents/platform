"""Celery tasks for the federation app — audit-log retention pruning."""

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


@shared_task
def prune_federation_audit_log():
    """Delete ``FederationAuditLog`` rows older than the retention window.

    The retention window comes from ``FEDERATION_AUDIT_RETENTION_DAYS``
    (default 2200 days ≈ 6 years, matching the HIPAA-style regulatory
    minimum documented on the model). Operators with a lower regulatory
    floor tune the setting down; setting it to ``0`` disables pruning
    entirely for deployments that must keep the log indefinitely.

    Rows carry ``remote_user_id`` — a remote data subject's pseudonymous
    identifier — so unbounded retention conflicts with storage limitation
    (GDPR Art. 5(1)(e)); this task is the storage limit. Bulk deletion is
    deliberate: audit rows about *federation access* are not user-data
    mutations, and the rows must not generate ``ObjectChangeLog`` entries
    of their own (this task runs outside an audited scope).
    """
    from federation.models import FederationAuditLog

    retention_days = getattr(settings, "FEDERATION_AUDIT_RETENTION_DAYS", 2200)
    if not retention_days:
        return {"pruned": 0, "disabled": True}

    cutoff = timezone.now() - timedelta(days=retention_days)
    pruned, _ = FederationAuditLog.objects.filter(created_at__lt=cutoff).delete()
    scrubbed = _scrub_change_log_copies(cutoff)
    logger.info(
        "prune_federation_audit_log: pruned=%d scrubbed=%d cutoff=%s retention_days=%d",
        pruned,
        scrubbed,
        cutoff.isoformat(),
        retention_days,
    )
    return {"pruned": pruned, "scrubbed": scrubbed, "disabled": False}


# The fields of a copy that name the peer, the remote user and what they read.
_COPY_FIELDS = frozenset({"peer_url", "remote_user_id", "target_object_id"})


def _scrub_change_log_copies(cutoff) -> int:
    """Scrub the change-log copies of audit rows written before *cutoff*, and return how many rows were scrubbed.

    The log is no longer change-tracked (``activity.signals.EXCLUDED_LABELS``), but rows written before that were
    copied into the change log, where the prune did not reach them (3a-04). Each run scrubs the copies past the
    retention window, so the prune is again the storage limit for ``remote_user_id``. The copies are tombstoned and
    sealed, not deleted, so the chain keeps verifying.
    """
    from django.contrib.contenttypes.models import ContentType

    from activity.erasure import RowScrub, scrub_rows
    from activity.models import ObjectChangeLog
    from federation.models import FederationAuditLog

    content_type = ContentType.objects.get_for_model(FederationAuditLog, for_concrete_model=False)
    object_ids = list(
        ObjectChangeLog.objects.filter(content_type=content_type, created_at__lt=cutoff, erased_at__isnull=True)
        .exclude(action=ObjectChangeLog.ACTION_ERASE)
        .values_list("object_id", flat=True)
        .distinct()
    )
    if not object_ids:
        return 0
    summary = scrub_rows(
        [RowScrub("federation.federationauditlog", object_ids, _COPY_FIELDS)], reason="federation_audit_retention"
    )
    return sum(summary.values())
