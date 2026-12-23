"""Settings overrides for the *example* project.

This file is optional.  When present, its public names are merged into the
active Django settings module according to these rules:

List settings (INSTALLED_APPS, MIDDLEWARE, AUTH_PASSWORD_VALIDATORS,
AUTHENTICATION_BACKENDS, PASSWORD_HASHERS):
    The project's list is *appended* to the base list.  Duplicates are
    skipped.  The project app itself (``projects.example``) is always added
    to INSTALLED_APPS by the loader before this file is processed, so you
    only need to list *extra* third-party apps here.

Dict settings (CELERY_BEAT_SCHEDULE):
    The project's dict is *merged* into the base dict.  Project keys win on
    conflict.

Everything else:
    The project value *replaces* the base value.

Caution: overriding security-sensitive scalars (e.g. DEBUG, SECRET_KEY,
SECURE_SSL_REDIRECT) from a project settings file is rarely intentional.
Prefer environment variables for deployment-level concerns; reserve this file
for feature flags and project-specific application settings.
"""

# ── Example: project-specific application settings ────────────────────────────
# These are arbitrary settings consumed by project code (models, middleware,
# views).  Use a distinctive prefix to avoid collision with core settings.

# Name of the clinical institution, stamped into EDF recording-identification
# fields by InstitutionWatermarkMiddleware.
EXAMPLE_INSTITUTION_NAME = "Example Clinic"

# Maximum number of characters allowed in a RecordingNote.notes field
# (enforced at the API level, not in the DB schema).
EXAMPLE_NOTE_MAX_LENGTH = 2000


# ── Example: override a core scalar setting ────────────────────────────────────
# A scalar replaces the platform's value. Left commented out: a shorter trash
# window means the purge deletes a recording and its file for good sooner, so
# a project sets it only as a decision of its own.
# RECORDINGS_TRASH_RETENTION_DAYS = 7


# ── Example: add a Django web middleware ───────────────────────────────────────
# The list settings the loader names are *appended* to the base list,
# skipping entries it already has, so a middleware here runs after the
# platform's. A project cannot remove or reorder a base entry: a full list here
# is appended as well, not put in the base list's place.
MIDDLEWARE = [
    # A hypothetical project-specific request logger.
    # "projects.example.http_middleware.ExampleRequestLogger",
]


# ── Example: add an extra third-party Django app ──────────────────────────────
# The project app itself is already added by the loader; only list additional
# apps here.
INSTALLED_APPS = [
    # "django_extensions",  # example extra app
]
