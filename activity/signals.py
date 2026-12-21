"""Auto-attribution layer for the audit trail.

⚠️ LOAD-BEARING — audit-trail auto-attribution.
``_track_sender`` is the gate that decides which ORM ``post_save`` /
``pre_delete`` signals produce ``ObjectChangeLog`` rows.  Any narrowing
here silently strips audit coverage from whatever model class falls out
of the gate; the failure mode mirrors the path-recognition bug in
``epicurrents/middleware.py``.  See AGENTS.md → *Load-bearing files*
before modifying; the contract test is ``activity/tests/test_audit.py``
(see also ``epicurrents/tests/test_middleware_audit_trail.py`` for the
end-to-end coverage path).
"""

from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.db import models
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .audit import (
    create_chained_change_log,
    diff_states,
    serialize_instance,
)
from .models import Activity, ObjectChangeLog
from .request_context import (
    get_current_activity,
    get_current_user,
    is_audited_context,
    is_change_logging_suppressed,
)

# Session rows are excluded because auditing them writes the session_key —
# a live bearer credential — into the permanent audit trail, turning every
# login into a session-hijack vector for anyone with audit-table or backup
# read access. Session lifecycle is infrastructure state, not user-data
# mutation; login events are already recorded via the `user.login` Activity
# verb. Contract test: activity/tests/test_erasure.py::TestSessionExclusion.
EXCLUDED_MODELS = {Activity, ObjectChangeLog, Session}

# Append-only logs of their own, named by label so this module imports no other app. A copy in the change log would
# outlive the log's retention (``prune_federation_audit_log``) and give rollback a way to delete or rewrite an entry
# of a log no endpoint edits (3a-04). Contract test: activity/tests/test_rollback_hardening.py.
EXCLUDED_LABELS = {"federation.federationauditlog", "compute.pipelinerunaudit"}


def _track_sender(sender) -> bool:
    """Return True when sender should be audited for destructive changes."""

    return (
        is_audited_context()
        and not is_change_logging_suppressed()
        and sender not in EXCLUDED_MODELS
        and sender._meta.label_lower not in EXCLUDED_LABELS
    )


@receiver(pre_save)
def capture_previous_state(sender, instance, **kwargs):
    """Capture pre-save object state for later modify diff logging."""

    if not _track_sender(sender):
        return
    if not getattr(instance, "pk", None):
        return

    previous = sender._default_manager.filter(pk=instance.pk).first()
    if previous is None:
        return

    instance._audit_before_state = serialize_instance(previous)


@receiver(post_save)
def log_create_change(sender, instance, created, **kwargs):
    """Write ObjectChangeLog entries for API-driven object creations.

    Complements ``log_modify_change`` and ``log_delete_change`` so the full
    create/modify/delete lifecycle is covered by the auto-signal layer.
    Rolling back a create entry deletes the created object; ``rollback_change``
    in ``activity/audit.py`` handles this case.
    """

    if not _track_sender(sender):
        return
    if not created:
        return

    created_state = serialize_instance(instance)
    content_type = ContentType.objects.get_for_model(instance, for_concrete_model=False)
    performed_by = get_current_user()
    current_act = get_current_activity()
    now = timezone.now()
    create_chained_change_log(
        content_type=content_type,
        object_id=str(instance.pk),
        action=ObjectChangeLog.ACTION_CREATE,
        performed_by=performed_by,
        before_state=created_state,
        changes=None,
        hash_payload=created_state,
        timestamp=now,
        activity=current_act,
        project=current_act.project if current_act is not None else "",
    )


@receiver(post_save)
def log_modify_change(sender, instance, created, **kwargs):
    """Write ObjectChangeLog entries for API-driven object modifications."""

    if not _track_sender(sender):
        return
    if created:
        return

    # Check that pre_save managed to capture a previous state to diff against.
    before_state = getattr(instance, "_audit_before_state", None)
    if not before_state:
        return

    after_state = serialize_instance(instance)
    changes = diff_states(before_state, after_state)
    if not changes:
        return

    content_type = ContentType.objects.get_for_model(instance, for_concrete_model=False)
    performed_by = get_current_user()
    current_act = get_current_activity()
    now = timezone.now()
    create_chained_change_log(
        content_type=content_type,
        object_id=str(instance.pk),
        action=ObjectChangeLog.ACTION_MODIFY,
        performed_by=performed_by,
        before_state=before_state,
        changes=changes,
        hash_payload=after_state,
        timestamp=now,
        activity=current_act,
        project=current_act.project if current_act is not None else "",
    )


@receiver(pre_delete)
def log_delete_change(sender, instance, **kwargs):
    """Write ObjectChangeLog entries for API-driven object deletions."""

    if not _track_sender(sender):
        return

    performed_by = get_current_user()
    current_act = get_current_activity()
    now = timezone.now()
    project = current_act.project if current_act is not None else ""
    _log_pointer_changes(instance, performed_by=performed_by, activity=current_act, project=project)
    # A rollback deleting the object it rolls back records that delete in its own ROLLBACK row.
    if getattr(instance, "_audit_recorded_by_rollback", False):
        return

    before_state = serialize_instance(instance)
    content_type = ContentType.objects.get_for_model(instance, for_concrete_model=False)
    create_chained_change_log(
        content_type=content_type,
        object_id=str(instance.pk),
        action=ObjectChangeLog.ACTION_DELETE,
        performed_by=performed_by,
        before_state=before_state,
        changes=None,
        hash_payload={},
        timestamp=now,
        activity=current_act,
        project=project,
    )


_NO_POINTER_UPDATE = object()


def _pointer_value(field, on_delete):
    """The value a delete writes into *field* of a row pointing at the deleted one, or ``_NO_POINTER_UPDATE``."""
    if on_delete is models.SET_NULL or on_delete is getattr(models, "DB_SET_NULL", None):
        return None
    if on_delete is models.SET_DEFAULT or on_delete is getattr(models, "DB_SET_DEFAULT", None):
        return field.get_default()
    deconstruct = getattr(on_delete, "deconstruct", None)
    if deconstruct is not None:
        path, args, _kwargs = deconstruct()
        if path == "django.db.models.SET":
            return args[0]() if callable(args[0]) else args[0]
    return _NO_POINTER_UPDATE


def _log_pointer_changes(instance, *, performed_by, activity, project) -> None:
    """Write a MODIFY row for each tracked row whose foreign key the delete of *instance* repoints (0b-06).

    Django applies ``SET_NULL``, ``SET_DEFAULT`` and ``SET()`` as a field update that fires no save signal, so
    without this a rollback of the delete restored the parent and left its children's pointers null. Each row is
    recorded as it will stand after the delete, and its own rollback puts the pointer back.
    """
    # Hidden relations (``related_name="+"``) included, as Django's collector applies their on_delete too.
    for relation in instance._meta.get_fields(include_hidden=True):
        if not (relation.auto_created and not relation.concrete and (relation.one_to_many or relation.one_to_one)):
            continue
        value = _pointer_value(relation.field, relation.on_delete)
        if value is _NO_POINTER_UPDATE or not _track_sender(relation.related_model):
            continue
        children = relation.related_model._base_manager.filter(**{relation.field.name: instance})
        for child in children.iterator():
            before_state = serialize_instance(child)
            field = relation.field
            setattr(child, field.name if isinstance(value, models.Model) else field.attname, value)
            after_state = serialize_instance(child)
            changes = diff_states(before_state, after_state)
            if not changes:
                continue
            create_chained_change_log(
                content_type=ContentType.objects.get_for_model(child, for_concrete_model=False),
                object_id=str(child.pk),
                action=ObjectChangeLog.ACTION_MODIFY,
                performed_by=performed_by,
                before_state=before_state,
                changes=changes,
                hash_payload=after_state,
                timestamp=timezone.now(),
                activity=activity,
                project=project,
            )
