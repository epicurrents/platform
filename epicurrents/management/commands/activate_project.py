"""Management command: activate_project

Activates a project by ensuring its database tables exist and are in place.
Two activation modes are supported:

``--restore`` (default)
    Rename archived tables (``_archived_<name>_*``) back to their original
    names, then run ``migrate`` to apply any pending migrations.  Use this
    when switching back to a project that was previously deactivated with
    ``deactivate_project``.

``--fresh``
    Leave any archived tables untouched (they remain available for manual
    recovery).  Clear the project's migration history from
    ``django_migrations`` so that ``migrate`` recreates all tables from
    scratch.  Use this when you want a clean slate for the project.

Prerequisites
-------------
``EPICURRENTS_PROJECT`` **must be set to the project name** in the
environment (or ``.env``) before running this command.  The settings loader
uses this variable to add the project app to ``INSTALLED_APPS`` so that
``migrate`` is aware of the project's migrations.

The server must not be running while this command executes.

Under production settings a project switch is refused unless
``--allow-production`` is passed: ``--fresh``, archived project tables in the
database, or migration history for an app that is neither installed nor a
plugin's. The first activation of a deployment, on an empty database too, and
a re-run for the same project, pass.

Examples
--------
::

    EPICURRENTS_PROJECT=clinic_eeg python manage.py activate_project clinic_eeg
    EPICURRENTS_PROJECT=clinic_eeg python manage.py activate_project clinic_eeg --fresh
"""

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from epicurrents.project_loader import (
    _BASE_DIR,
    ARCHIVE_PREFIX,
    add_allow_production_argument,
    get_active_project,
    get_project_state,
    plugin_app_labels,
    refuse_in_production,
    rename_db_table,
    running_production_settings,
    set_project_state,
)


class Command(BaseCommand):
    help = "Activate a project, restoring its archived tables or starting fresh."

    def add_arguments(self, parser):
        parser.add_argument(
            "name",
            help="Project name — must match a directory under projects/ and EPICURRENTS_PROJECT.",
        )
        parser.add_argument(
            "--fresh",
            action="store_true",
            default=False,
            help=(
                "Start with empty tables. Archived tables (if any) are preserved "
                "but a new schema is created from scratch. Cannot be undone without "
                "manually restoring the archived tables."
            ),
        )
        add_allow_production_argument(parser)

    def handle(self, *args, **options):
        name = options["name"]

        # Validate project directory. A project lives in its own repository, so
        # an absent directory usually means it has not been cloned yet rather
        # than that the name is wrong — say both, since the remedy differs.
        project_dir = _BASE_DIR / "projects" / name
        if not project_dir.is_dir():
            raise CommandError(
                f"projects/{name}/ does not exist. Projects live in their own repositories: clone it "
                f"into projects/{name}/ first, or set EPICURRENTS_PROJECT_REPO in .env and let "
                "scripts/bootstrap.sh do it. If you meant a different project, check the spelling "
                "against the directories under projects/."
            )

        # Validate that EPICURRENTS_PROJECT matches so the project app is loaded.
        active = get_active_project()
        if active != name:
            raise CommandError(
                f"EPICURRENTS_PROJECT is set to {active!r}, not {name!r}. "
                f"Set EPICURRENTS_PROJECT={name} in your environment before running this command "
                "so the project app is included in INSTALLED_APPS."
            )

        self._refuse_a_switch_in_production(name, options)

        if options["fresh"]:
            self._activate_fresh(name)
        else:
            self._activate_restore(name)

        # Update state file.
        state = get_project_state()
        state[name] = {"status": "active", "archived_at": None}
        set_project_state(state)
        self.stdout.write(self.style.SUCCESS(f"Project {name!r} is now active."))

    # ── Production guard ──────────────────────────────────────────────────────

    def _refuse_a_switch_in_production(self, name: str, options: dict) -> None:
        """Refuse, under production settings, an activation that is part of a project switch.

        The first activation on a deployment (bootstrap's step, which runs before the first ``migrate`` and so may
        find no tables at all) and a re-run for the same project pass. A switch is recognised by what the database
        holds: archived project tables, which only ``deactivate_project`` writes, or migration history for an app
        that is neither installed nor a plugin's, which is what a project leaves behind when ``.env`` was edited to
        another name without deactivating it first. A disabled plugin keeps its history and is not a switch.
        ``--fresh`` is refused too, because it discards the project's migration history.
        """
        if options["allow_production"] or not running_production_settings():
            return
        if options["fresh"]:
            refuse_in_production(
                "activate_project --fresh", False, "it discards the project's migration history and tables."
            )
        with connection.cursor() as cursor:
            tables = connection.introspection.table_names(cursor)
            archived = [t for t in tables if t.startswith(ARCHIVE_PREFIX)]
            migrated = set()
            if "django_migrations" in tables:
                cursor.execute("SELECT DISTINCT app FROM django_migrations")
                migrated = {row[0] for row in cursor.fetchall()}
        installed = {config.label for config in apps.get_app_configs()}
        strangers = sorted(migrated - installed - plugin_app_labels() - {name})
        if archived:
            refuse_in_production(
                "activate_project",
                False,
                f"the database holds {len(archived)} archived project table(s), so this activation is a project "
                "switch.",
            )
        if strangers:
            refuse_in_production(
                "activate_project",
                False,
                f"the database has migration history for apps that are not installed ({', '.join(strangers)}), so "
                "this activation would leave another project's or plugin's tables live and unknown to Django.",
            )

    # ── Restore mode ──────────────────────────────────────────────────────────

    def _activate_restore(self, name: str) -> None:
        """Rename archived tables back to their original names, then migrate.

        Archive detection assumes the project's tables follow Django's
        default ``<app_label>_<model>`` naming.  A project that overrides
        ``Meta.db_table`` to a name that does NOT start with the project's
        app label will produce archived tables this prefix match misses,
        and the restore will silently leave them archived.  Operators
        using custom ``db_table`` should restore those tables manually
        via SQL ``ALTER TABLE`` before running ``activate_project``.
        """
        with connection.cursor() as cursor:
            all_tables = connection.introspection.table_names(cursor)

        prefix = f"{ARCHIVE_PREFIX}{name}_"
        archived = [t for t in all_tables if t.startswith(prefix)]

        if archived:
            self.stdout.write(f"Restoring {len(archived)} archived table(s) for project {name!r}…")
            with connection.cursor() as cursor:
                for table in archived:
                    # Strip the leading ARCHIVE_PREFIX to get the original name.
                    original = table[len(ARCHIVE_PREFIX) :]
                    rename_db_table(cursor, table, original)
                    self.stdout.write(f"  {table}  →  {original}")
        else:
            state = get_project_state().get(name, {})
            if state.get("status") == "archived":
                self.stderr.write(
                    self.style.WARNING(
                        f"State file says {name!r} is archived but no archived tables were found. "
                        "Running migrate — tables will be created from scratch."
                    )
                )
            else:
                self.stdout.write(
                    f"No archived tables found for {name!r}. Running migrate to create tables (first activation)."
                )

        self.stdout.write("Running migrate…")
        call_command("migrate", verbosity=1)

    # ── Fresh mode ────────────────────────────────────────────────────────────

    def _activate_fresh(self, name: str) -> None:
        """Clear migration history for the project app, then recreate tables."""
        # The app label is the last segment of the dotted app name.
        app_label = name

        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM django_migrations WHERE app = %s", [app_label])
            deleted = cursor.rowcount

        if deleted:
            self.stdout.write(f"Cleared {deleted} migration record(s) for app {app_label!r}.")
        else:
            self.stdout.write(f"No migration records found for {app_label!r} (first activation or already clear).")

        self.stdout.write("Running migrate to create fresh tables…")
        call_command("migrate", verbosity=1)
