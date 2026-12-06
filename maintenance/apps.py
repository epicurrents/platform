"""Django app configuration for the maintenance app."""

from django.apps import AppConfig


class MaintenanceConfig(AppConfig):
    """Registers the core operations, the configurable settings and the audit and export handling of the job rows."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "maintenance"

    def ready(self):
        """Register the core operations, the export classification of the user links, and the output mask.

        The rows hold ids and hashes, nothing to scrub, so there is no erasure
        registration. ``output`` is a command's captured stdout, which may quote
        whatever the command printed, so it is masked out of the audit trail.
        """
        from django.conf import settings

        from activity.audit import register_masked_fields
        from epicurrents.plugin_loader import get_active_plugins
        from epicurrents.project_loader import get_active_project
        from user.export import register_export_relation

        from . import checks  # noqa: F401
        from .configuration import load_registry, settings_paths
        from .operations import register_core_operations

        register_core_operations()
        # The platform's settings file, then each enabled plugin's and the
        # active project's: the files the packager merges for the same set. A
        # file that cannot be registered raises here, at boot, as a malformed
        # operation does.
        load_registry(settings_paths(settings.BASE_DIR, get_active_project(), get_active_plugins()))
        register_masked_fields("maintenance.maintenancejob", {"output"})
        register_export_relation(
            "maintenance.maintenancejob",
            "requested_by",
            fields=("job_id", "operation", "state", "created_at"),
            title="Maintenance jobs you requested",
        )
        register_export_relation(
            "maintenance.maintenancepackage",
            "uploaded_by",
            fields=("sha256", "version", "uploaded_at"),
            title="Update packages you uploaded",
        )
