"""The packages a deployment holds and the maintenance jobs run against it.

``MaintenanceJob`` is the audited request plus a projection of what the executor
reported. For the celery tier the row is the whole record; for the host tier the
spool under ``MAINTENANCE_SPOOL_PATH`` is authoritative, because a rollback
restores the database dump and erases every row written after it — the spool
survives, and ``maintenance.spool.sync`` re-creates the rows from it.

State changes go through :meth:`MaintenanceJob.transition`, a compare-and-set
``QuerySet.update`` followed by an explicit audit recorder, because a bulk update
fires no signal and the concurrent writers (the API, the Celery executor, the
spool sync) must not overwrite each other's transitions.
"""

import uuid
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone


class MaintenancePackage(models.Model):
    """A distribution package uploaded through the API and held in the spool.

    ``sha256`` is the identifier: the package directory under the spool is named
    after it and the path is derived, never stored. Rows are written by the
    upload endpoint, which has verified the package, and by the reconciliation,
    which finds a directory with no row and verifies it before a request may
    name it: ``unverified`` until the tarball has been hashed against the
    manifest, ``invalid`` when the signature or the hash does not hold.
    """

    class State(models.TextChoices):
        AVAILABLE = "available", "Available"
        UNVERIFIED = "unverified", "Unverified"
        INVALID = "invalid", "Invalid"
        APPLIED = "applied", "Applied"
        PRUNED = "pruned", "Pruned"

    sha256 = models.CharField(max_length=64, unique=True)
    version = models.CharField(max_length=32)
    project = models.CharField(max_length=64, blank=True)
    plugins = models.JSONField(default=list, blank=True)
    platform_compatible = models.CharField(max_length=64, blank=True)
    built_at = models.DateTimeField(null=True, blank=True)
    size = models.BigIntegerField(default=0)
    key_id = models.CharField(max_length=16, blank=True)
    manifest = models.JSONField(default=dict, blank=True)
    # The key outlives the account (6c-13): the second-superuser rule compares it with the caller, and a key nulled
    # by the uploader's deletion let anyone apply the package. ``uploaded_by`` raises DoesNotExist once it is gone.
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.DO_NOTHING,
        db_constraint=False,
        null=True,
        blank=True,
        related_name="maintenance_packages",
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.AVAILABLE)

    class Meta:
        ordering = ["-uploaded_at"]

    def __str__(self):
        return f"{self.version} ({self.sha256[:12]})"


class MaintenanceJob(models.Model):
    """One requested operation, on either executor tier.

    ``job_id`` is the identifier on the wire and in the spool; the integer
    primary key stays internal. ``in_flight`` mirrors whether ``state`` is one of
    :attr:`IN_FLIGHT_STATES`, and the partial unique constraint allows one such
    row per tier. The rule across the tiers is the request endpoints': a host
    job starts only when nothing is in flight, since it stops the worker under
    a celery-tier job, and a celery-tier job starts beside a host job only
    while that job awaits verification (:meth:`blocking_job`).

    A job in ``awaiting_approval`` is a request one superuser made and another
    has yet to approve. It is not in flight: no executor knows of it, and it
    keeps nothing else from running.
    """

    class Executor(models.TextChoices):
        CELERY = "celery", "Celery"
        HOST = "host", "Host agent"

    class State(models.TextChoices):
        AWAITING_APPROVAL = "awaiting_approval", "Awaiting approval"
        REQUESTED = "requested", "Requested"
        ACCEPTED = "accepted", "Accepted"
        RUNNING = "running", "Running"
        AWAITING_VERIFICATION = "awaiting_verification", "Awaiting verification"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"
        ROLLING_BACK = "rolling_back", "Rolling back"
        ROLLED_BACK = "rolled_back", "Rolled back"
        ROLLBACK_FAILED = "rollback_failed", "Rollback failed"

    IN_FLIGHT_STATES = frozenset(
        {
            State.REQUESTED,
            State.ACCEPTED,
            State.RUNNING,
            State.AWAITING_VERIFICATION,
            State.ROLLING_BACK,
        }
    )

    #: How long a request waits for a second superuser before it lapses.
    APPROVAL_WINDOW = timedelta(hours=24)

    job_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    operation = models.CharField(max_length=100)
    executor = models.CharField(max_length=8, choices=Executor.choices)
    state = models.CharField(max_length=32, choices=State.choices, default=State.REQUESTED)
    reason = models.CharField(max_length=64, blank=True)
    step = models.CharField(max_length=64, blank=True)
    in_flight = models.BooleanField(default=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="maintenance_jobs",
    )
    # The second superuser, for an operation that takes two.
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_maintenance_jobs",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    package = models.ForeignKey(
        MaintenancePackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="jobs",
    )
    # Identifiers and hashes only, never a name or a path: the row targets a
    # job, which no erasure path reaches. See AGENTS.md → Activity metadata.
    args = models.JSONField(default=dict, blank=True)
    # A default rather than auto_now_add, so a row re-created from the spool
    # after a restore keeps the time the request was made.
    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    verify_deadline = models.DateTimeField(null=True, blank=True)
    verify_requested_at = models.DateTimeField(null=True, blank=True)
    rollback_requested_at = models.DateTimeField(null=True, blank=True)
    spool_updated_at = models.DateTimeField(null=True, blank=True)
    # Celery tier only: the command's captured output, tail-bounded by
    # MAINTENANCE_JOB_OUTPUT_LIMIT and masked out of the audit trail.
    output = models.TextField(blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    installed_version_before = models.CharField(max_length=32, blank=True)
    target_version = models.CharField(max_length=32, blank=True)
    running_version = models.CharField(max_length=32, blank=True)
    snapshot = models.CharField(max_length=128, blank=True)
    post_snapshot = models.CharField(max_length=128, blank=True)
    # Whether the update applied a migration; null until the agent has run
    # migrate. False is what lets a rollback keep the database.
    migrations_applied = models.BooleanField(null=True, blank=True)
    last_notified_state = models.CharField(max_length=32, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["executor"],
                condition=models.Q(in_flight=True),
                name="maintenance_one_job_in_flight_per_tier",
            ),
            models.UniqueConstraint(
                fields=["state"],
                condition=models.Q(state="awaiting_approval"),
                name="maintenance_one_job_awaiting_approval",
            ),
        ]

    def __str__(self):
        return f"{self.operation} {self.job_id} ({self.state})"

    @classmethod
    def blocking_job(cls, executor: str):
        """The job in flight that keeps a new job on ``executor`` from starting, or ``None``.

        Any job in flight blocks a host-tier job. A celery-tier job is blocked
        by another celery-tier job and by a host-tier job that is doing
        something; one that awaits verification has finished changing the
        deployment, and the check a superuser makes before confirming is often
        a celery-tier job itself, such as the audit check.
        """
        in_flight = cls.objects.filter(in_flight=True)
        if executor == cls.Executor.CELERY:
            in_flight = in_flight.exclude(executor=cls.Executor.HOST, state=cls.State.AWAITING_VERIFICATION)
        return in_flight.first()

    @property
    def is_terminal(self) -> bool:
        """Whether no executor will write to this job again."""
        return self.state not in self.IN_FLIGHT_STATES and self.state != self.State.AWAITING_APPROVAL

    @property
    def approval_deadline(self):
        """When an unapproved request lapses; ``None`` for a job that is not waiting for approval."""
        if self.state != self.State.AWAITING_APPROVAL:
            return None
        return self.created_at + self.APPROVAL_WINDOW

    def transition(self, *, expect, actor=None, unset=(), **fields) -> bool:
        """Move to a new state only if the row is still in one of ``expect``.

        A compare-and-set ``update`` keyed on the current state, so two writers
        racing for the same row cannot both win, and ``in_flight`` is derived
        from the new state rather than trusted from the caller. ``unset`` names
        fields that must still be null for the update to apply, which is how the
        verify and rollback stamps exclude each other and themselves. Returns
        whether this call made the change. The bulk update fires no signal, so
        the audit row is recorded explicitly, with ``actor`` when a request made
        the change.
        """
        from activity.audit import record_modify_change, serialize_instance

        expect = {str(state) for state in expect}
        if "state" in fields:
            fields["in_flight"] = fields["state"] in self.IN_FLIGHT_STATES
        before = serialize_instance(self)
        guards = {f"{name}__isnull": True for name in unset}
        updated = type(self).objects.filter(pk=self.pk, state__in=expect, **guards).update(**fields)
        if not updated:
            return False
        for name, value in fields.items():
            setattr(self, name, value)
        record_modify_change(actor=actor, obj=self, before_state=before)
        return True

    def mark_finished(self, *, state: str, reason: str = "", actor=None, expect=None, **fields) -> bool:
        """Terminal transition with ``finished_at`` stamped, via :meth:`transition`."""
        return self.transition(
            expect=expect if expect is not None else self.IN_FLIGHT_STATES,
            actor=actor,
            state=state,
            reason=reason,
            finished_at=timezone.now(),
            **fields,
        )
