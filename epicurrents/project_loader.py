"""Project loader — activates a project on top of the base settings.

Called from ``epicurrents/settings/common.py`` at module load time via
``apply_project_settings(globals())``.  The active project is identified by
the ``EPICURRENTS_PROJECT`` environment variable.

A *project* is a self-contained customisation layer that lives under
``projects/<name>/`` in the repository root.  It may provide:

- ``settings.py``  — additional or overriding Django settings
- ``models.py`` / ``migrations/`` — extra database models with FKs to base models
- ``middleware.py`` — :class:`~federation.middleware.EDFHeaderMiddleware` /
  :class:`~federation.middleware.EDFSignalMiddleware` subclasses
- ``urls.py`` — Ninja API or Django endpoints (mounted at ``/project/api/v1/``)
- ``apps.py`` — :class:`~django.apps.AppConfig` (required)

Only one project can be active at a time.  The active project is determined
exclusively by the ``EPICURRENTS_PROJECT`` environment variable; the variable
must be set *before* the Django process starts (e.g. in ``.env``).

Lifecycle management (table archiving, restoration, removal) is handled by the
management commands ``activate_project``, ``deactivate_project``, and
``remove_project_data``.
"""

from __future__ import annotations

import importlib
import json
import os
import re
from pathlib import Path
from types import ModuleType

from django.core.exceptions import ImproperlyConfigured

# Absolute path to the repository root (parent of this file's package dir).
_BASE_DIR = Path(__file__).resolve().parent.parent

# Path to the project lifecycle state registry.
STATE_FILE = _BASE_DIR / "projects" / ".state.json"

# Table-name prefix used by deactivate_project to archive project tables.
# Which archived table is whose is answered by archived_project_tables(), not
# by the prefix alone.  Defined once here so the three commands cannot drift
# apart.
ARCHIVE_PREFIX = "_archived_"

# ── Settings merge strategy ───────────────────────────────────────────────────
#
# List-typed settings: project entries are *appended* (duplicates skipped).
# Dict-typed settings: project dict is *merged* into the base dict (project
#   wins on key conflicts).
# All other settings: project value *replaces* the base value.
#
_LIST_KEYS: frozenset[str] = frozenset(
    {
        "INSTALLED_APPS",
        "MIDDLEWARE",
        "AUTH_PASSWORD_VALIDATORS",
        "AUTHENTICATION_BACKENDS",
        "PASSWORD_HASHERS",
        # A plugin ships the spellings of the names it registers as a table of its own, beside the deployment's.
        "RECORDING_CHANNEL_RULES",
    }
)
_DICT_KEYS: frozenset[str] = frozenset(
    {
        "CELERY_BEAT_SCHEDULE",
        # Each plugin registers the formats of its own converter; a project drops one by mapping it to None.
        "RECORDING_CONVERTERS",
        "TEXT_HYGIENE_PATTERNS",
    }
)


def get_active_project() -> str:
    """Return the active project name from ``EPICURRENTS_PROJECT``, or ``""``."""
    return os.getenv("EPICURRENTS_PROJECT", "").strip()


def import_optional_module(dotted_path: str) -> ModuleType | None:
    """Import *dotted_path*, or return ``None`` when the module itself does not exist.

    A project or plugin may leave out its ``settings.py``, ``urls.py`` or ``public_urls.py``. An import that fails
    *inside* a module that is there propagates: read as absence, a missing dependency booted the process without the
    project's settings or its API, and said nothing (review finding 5e-04).
    """
    try:
        return importlib.import_module(dotted_path)
    except ModuleNotFoundError as error:
        if error.name != dotted_path:
            raise
        return None


def apply_project_settings(globs: dict) -> None:
    """Merge the active project's settings into *globs*.

    *globs* should be ``globals()`` from a Django settings module (e.g.
    ``epicurrents/settings/common.py``).  The function:

    1. Validates that ``projects/<name>/`` exists.
    2. Appends ``"projects.<name>"`` to ``INSTALLED_APPS``.
    3. Imports ``projects.<name>.settings`` (if present; an import that fails
       inside it propagates) and merges its public
       names into *globs* using the list / dict / scalar strategy described at
       the top of this module.

    Calling this with no ``EPICURRENTS_PROJECT`` set is a no-op.
    """
    name = get_active_project()
    if not name:
        return

    project_dir = _BASE_DIR / "projects" / name
    if not project_dir.is_dir():
        raise ImproperlyConfigured(f"EPICURRENTS_PROJECT={name!r} is set but projects/{name}/ does not exist.")
    if not (project_dir / "apps.py").exists():
        raise ImproperlyConfigured(f"projects/{name}/apps.py is missing — every project must define an AppConfig.")

    # Register the project as a Django app before merging its settings so that
    # if the project's settings.py itself extends INSTALLED_APPS with extra
    # third-party apps, those appear after the project app in the list.
    installed: list = globs.setdefault("INSTALLED_APPS", [])
    project_app = f"projects.{name}"
    if project_app not in installed:
        installed.append(project_app)

    # Merge project settings (optional — projects without a settings.py are valid).
    proj_mod = import_optional_module(f"projects.{name}.settings")
    if proj_mod is None:
        return

    for key, value in vars(proj_mod).items():
        if key.startswith("_"):
            continue
        if key in _LIST_KEYS and key in globs and isinstance(globs[key], list):
            # Extend, preserving order and skipping duplicates.
            existing: list = globs[key]
            globs[key] = existing + [v for v in value if v not in existing]
        elif key in _DICT_KEYS and key in globs and isinstance(globs[key], dict):
            globs[key] = {**globs[key], **value}
        else:
            globs[key] = value


# ── State file helpers ────────────────────────────────────────────────────────
#
# These are used exclusively by the management commands (activate_project,
# deactivate_project, remove_project_data).  The Django server itself does not
# read the state file.
#
# State entry schema:
#   {
#     "<project_name>": {
#       "status": "archived" | "active",
#       "archived_at": "<ISO-8601 timestamp> | null",
#       "tables": {"<archived table>": "<original table>"}   (absent when none is archived)
#     }
#   }


def get_project_state() -> dict:
    """Return the contents of ``projects/.state.json``, or ``{}`` if absent.

    A missing file is treated as "no projects have been lifecycle-managed
    yet" and returns an empty dict.  A malformed file (truncated write,
    manual edit that broke JSON) is *not* swallowed — the
    ``json.JSONDecodeError`` propagates so the operator sees corruption
    loudly rather than silently losing the archive registry.
    """
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return {}


def set_project_state(state: dict) -> None:
    """Write *state* to ``projects/.state.json``."""
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str) + "\n")


def archived_project_tables(name: str) -> tuple[dict[str, str], list[str]]:
    """Return project *name*'s archived tables as ``{archived: original}``, and the tables that only look like them.

    ``deactivate_project`` records the tables it renames in the state file, and a record that names a table still in
    the database is the answer. Without one (an archive older than the record, or a lost state file) the tables are
    found by their prefix. That prefix also matches the tables of every project whose name begins ``<name>_``
    (review finding 5e-06), so a table another project's record names, or that carries the prefix of a longer app
    label in the migration history or the state file, is left out and returned in the second value instead.
    So is a table that references ``_archived_<name>``: that table can only be the ``Demo`` model of ``clinic``
    when *name* is ``clinic_demo``, and what references it is most likely the model's many-to-many table.

    A table found by its prefix must follow Django's ``<app_label>_<model>`` naming. One with a custom
    ``Meta.db_table`` is found through the record only.
    """
    from django.db import connection

    with connection.cursor() as cursor:
        existing = set(connection.introspection.table_names(cursor))
        labels = set()
        if "django_migrations" in existing:
            cursor.execute("SELECT DISTINCT app FROM django_migrations")
            labels = {row[0] for row in cursor.fetchall()}
    state = get_project_state()

    recorded = {
        archived: original
        for archived, original in state.get(name, {}).get("tables", {}).items()
        if archived in existing
    }
    if recorded:
        return recorded, []

    model_table = f"{ARCHIVE_PREFIX}{name}"
    referencing = set()
    if model_table in existing:
        with connection.cursor() as cursor:
            for table in existing:
                if table.startswith(f"{model_table}_"):
                    relations = connection.introspection.get_relations(cursor, table)
                    if any(target[1] == model_table for target in relations.values()):
                        referencing.add(table)

    claimed = referencing | {
        table for other, entry in state.items() if other != name for table in entry.get("tables", {})
    }
    longer = tuple(f"{ARCHIVE_PREFIX}{label}_" for label in labels | set(state) if label.startswith(f"{name}_"))
    found, left_out = {}, []
    for table in sorted(existing):
        if not table.startswith(f"{ARCHIVE_PREFIX}{name}_"):
            continue
        if table in claimed or table.startswith(longer):
            left_out.append(table)
        else:
            found[table] = table.removeprefix(ARCHIVE_PREFIX)
    return found, left_out


def left_out_notice(name: str, tables: list[str]) -> str:
    """The warning for archived tables that match *name*'s prefix and were taken for another project's."""
    return (
        f"{len(tables)} archived table(s) match the name {name!r} but look like another project's, and were left "
        "alone:\n" + "\n".join(f"  {table}" for table in tables)
    )


#: The option that lets a project lifecycle command run under production settings.
ALLOW_PRODUCTION_OPTION = "--allow-production"


def add_allow_production_argument(parser) -> None:
    """Register ``--allow-production`` on a project lifecycle command's parser."""
    parser.add_argument(
        ALLOW_PRODUCTION_OPTION,
        action="store_true",
        default=False,
        dest="allow_production",
        help=(
            "Run under production settings. A deployment keeps one project for its whole life: tables a project "
            "leaves behind keep their foreign keys into core tables and block the retention purge and account "
            "erasure. Use only to repair a deployment, with a backup taken first."
        ),
    )


def running_production_settings() -> bool:
    """Whether the loaded settings module is the production one, the test ``refuse_in_production`` applies."""
    from django.conf import settings

    return getattr(settings, "SETTINGS_MODULE", "").endswith(".production")


def plugin_app_labels() -> set[str]:
    """The app labels of the plugins in the checkout, installed or not.

    A disabled plugin keeps its tables and its migration history (``scripts/disable_plugin.sh`` leaves the data), so
    its label in ``django_migrations`` says nothing about a project switch. Read from each plugin's ``apps.py``
    rather than imported, so a plugin whose dependencies are not installed is still named.
    """
    labels = set()
    for apps_py in (_BASE_DIR / "plugins").glob("*/apps.py"):
        found = re.search(r"""^\s*label\s*=\s*["'](\w+)["']""", apps_py.read_text(), re.MULTILINE)
        labels.add(found.group(1) if found else apps_py.parent.name)
    return labels


def refuse_in_production(command: str, allowed: bool, reason: str) -> None:
    """Raise ``CommandError`` when *command* runs under production settings without ``--allow-production``.

    Project switching is a development feature (review finding 5e-01): a switched deployment carries archived tables
    whose foreign keys into core tables Django no longer knows about, so ``recording.delete()`` and
    ``user.delete()`` fail at the database. *reason* names the specific hazard of *command*. The test is the
    settings module that is actually loaded, not ``DJANGO_MODE``, because that is what decides which database and
    which guards are in force.
    """
    from django.core.management.base import CommandError

    if allowed or not running_production_settings():
        return
    raise CommandError(
        f"{command} refuses to run under production settings: {reason} Project switching is for development "
        f"stacks. If this deployment needs repairing, take a backup and rerun with {ALLOW_PRODUCTION_OPTION}."
    )


def rename_db_table(cursor, old: str, new: str) -> None:
    """Rename a database table using a vendor-appropriate DDL statement.

    Supports PostgreSQL and SQLite (both use ``ALTER TABLE … RENAME TO``).
    Used by the ``activate_project`` and ``deactivate_project`` management
    commands when archiving or restoring project tables.

    Identifier quoting goes through ``connection.ops.quote_name`` rather
    than a manual f-string so the vendor-correct quoting style is used
    and any pathological characters in *old* / *new* (a ``"`` inside a
    project name, for example) cannot break out of the identifier and
    inject SQL.  Current call sites only ever pass Django-introspected
    table names + a fixed ``_archived_`` prefix, but the function is a
    public utility and should defend the contract regardless.

    Raises ``django.core.management.base.CommandError`` for unsupported vendors.
    """
    from django.core.management.base import CommandError
    from django.db import connection

    vendor = connection.vendor
    if vendor in {"postgresql", "sqlite"}:
        quote = connection.ops.quote_name
        cursor.execute(f"ALTER TABLE {quote(old)} RENAME TO {quote(new)}")
    else:
        raise CommandError(f"Unsupported database vendor {vendor!r}. Manual table rename required.")
