"""Django app configuration for the maintenance app."""

from django.apps import AppConfig


def refuse_job_rollback(change, existing_obj) -> str:
    """The rollback guard for ``maintenance.maintenancejob``: every rollback is refused."""
    return (
        "A maintenance job moves by what the host agent or the worker reports and through the maintenance "
        "endpoints, which ask for confirmation; its row is never restored by rollback."
    )


def refuse_package_rollback(change, existing_obj) -> str:
    """The rollback guard for ``maintenance.maintenancepackage``: every rollback is refused."""
    return "An update package's row says what the spool holds and is kept in step with it, not restored by rollback."


class MaintenanceConfig(AppConfig):
    """Registers the core operations, the configurable settings and the audit, rollback and export handling."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "maintenance"

    def ready(self):
        """Register the core operations, the export classification of the user links, the output mask and the guards.

        The rows hold ids and hashes, nothing to scrub, so there is no erasure
        registration. ``output`` is a command's captured stdout, which may quote
        whatever the command printed, so it is masked out of the audit trail.
        An activity rollback writes rows past the step-up the endpoints ask for
        and past the spool the rows mirror, so it is refused for both models.
        """
        from django.conf import settings
        from django.db.models.signals import post_save

        from activity.audit import register_masked_fields, register_rollback_guard
        from activity.models import ObjectChangeLog
        from epicurrents.plugin_loader import get_active_plugins
        from epicurrents.project_loader import get_active_project
        from user.export import register_export_relation

        from . import checks  # noqa: F401
        from .closures import record_change
        from .configuration import load_registry, settings_paths
        from .operations import register_core_operations

        register_core_operations()
        # The platform's settings file, then each enabled plugin's and the
        # active project's: the files the packager merges for the same set. A
        # file that cannot be registered raises here, at boot, as a malformed
        # operation does.
        load_registry(settings_paths(settings.BASE_DIR, get_active_project(), get_active_plugins()))
        # A job's output is free text a command printed, so a mask of it could be confirmed against a guess. Rollback
        # of a job is refused anyway, so the trail needs only that it changed.
        # What a database restore would bring back is recorded outside the database, from the audit rows.
        post_save.connect(record_change, sender=ObjectChangeLog, dispatch_uid="maintenance.closures")
        register_masked_fields("maintenance.maintenancejob", {"output"}, withhold=True)
        register_rollback_guard("maintenance.maintenancejob", refuse_job_rollback)
        register_rollback_guard("maintenance.maintenancepackage", refuse_package_rollback)
        register_export_relation(
            "maintenance.maintenancejob",
            "requested_by",
            fields=("job_id", "operation", "state", "created_at"),
            title="Maintenance jobs you requested",
        )
        register_export_relation(
            "maintenance.maintenancejob",
            "approved_by",
            fields=("job_id", "operation", "state", "approved_at"),
            title="Maintenance jobs you approved",
        )
        register_export_relation(
            "maintenance.maintenancepackage",
            "uploaded_by",
            fields=("sha256", "version", "uploaded_at"),
            title="Update packages you uploaded",
        )
