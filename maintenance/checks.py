"""Django system checks for the operation registry, the maintenance settings and the closure registry.

The registry takes strings and validates nothing against the running
deployment: a celery-tier operation naming a management command that does not
exist registers fine and fails on first use, from a superuser's browser, with
the job marked failed and nothing to say why. The check resolves each command
at ``manage.py check`` instead, which runs before ``runserver`` and ``migrate``.
Same shape as ``user/checks.py``, and for the same reason: a check runs after
every app's ``ready()``, so it sees the operations a project or plugin added.
"""

from django.apps import apps as django_apps
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register
from django.core.management import get_commands
from django.db import models as db_models

from maintenance import closures
from maintenance.operations import CELERY, forbidden_arg_fields, registered_operations


@register(Tags.compatibility)
def check_operation_registry(app_configs, **kwargs):
    """Every celery-tier operation names a real command; no argument schema smuggles a command in."""
    issues: list = []
    commands = get_commands()
    for operation in registered_operations():
        if operation.executor == CELERY and operation.command not in commands:
            issues.append(
                Error(
                    f"Maintenance operation {operation.key!r} names management command {operation.command!r}, "
                    "which is not installed.",
                    hint="The job would fail at its first request. Name an installed command or drop the registration.",
                    obj=operation.key,
                    id="maintenance.E001",
                )
            )
        forbidden = forbidden_arg_fields(operation.args_schema)
        if forbidden:
            issues.append(
                Error(
                    f"Maintenance operation {operation.key!r} takes argument(s) {sorted(forbidden)}.",
                    hint="An operation's command is a property of its registration, never of the request.",
                    obj=operation.key,
                    id="maintenance.E002",
                )
            )
    return issues


@register(Tags.compatibility)
def check_maintenance_settings(app_configs, **kwargs):
    """The host tier flag without the master flag is a configuration that does nothing."""
    issues: list = []
    if getattr(settings, "REMOTE_UPDATE_ENABLED", False) and not getattr(settings, "REMOTE_MAINTENANCE_ENABLED", False):
        issues.append(
            Warning(
                "REMOTE_UPDATE_ENABLED is on but REMOTE_MAINTENANCE_ENABLED is off, so the maintenance API is not mounted.",
                hint="Set REMOTE_MAINTENANCE_ENABLED=True as well, or turn REMOTE_UPDATE_ENABLED off.",
                id="maintenance.W001",
            )
        )
    return issues


@register(Tags.models)
def check_closure_registrations(app_configs, **kwargs):
    """Every closure names a real model, real fields and real status values, and closes each field as its type allows.

    A wrong one records a closing change as something else or not at all, and nobody learns of it before a restore has
    opened what it was to keep closed. A model said to have nothing to close is real too, and has no closure.
    """
    issues: list = []

    def _wrong(label, problem, call="register_closure"):
        issues.append(
            Error(
                f"{call}({label!r}) {problem}.",
                hint="A database restore would open again what this registration is there to keep closed.",
                obj=label,
                id="maintenance.E003",
            )
        )

    for label, closure in sorted(closures._CLOSURES.items()):
        try:
            model = django_apps.get_model(label)
        except (LookupError, ValueError):
            _wrong(label, "names a model that does not exist")
            continue
        real = {field.attname: field for field in model._meta.concrete_fields}
        for name in sorted({closure.stamp, *closure.fields} - real.keys()):
            _wrong(label, f"names field {name!r}, which the model does not have")
        if closure.stamp in real and not isinstance(real[closure.stamp], db_models.DateTimeField):
            _wrong(label, f"takes {closure.stamp!r} for the row's creation time, which is not a date-time field")
        if closure.file_root is not None and "stored_name" not in real:
            _wrong(label, "has a file_root, but the model has no stored_name")
        members = closure.members.field if closure.members is not None else None
        if members is not None and members not in {field.name for field in model._meta.many_to_many}:
            _wrong(label, f"names membership {members!r}, which the model does not have")
        for name, how in closure.fields.items():
            if not isinstance(how, closures.ClosingValues):
                # Compared one by one here and below: a list given by mistake has no hash to look it up by.
                if not any(how == known for known in closures.CLOSES):
                    _wrong(label, f"closes {name!r} by {how!r}, which is neither a CLOSES_* constant nor closes_at()")
                elif name in real and not _suits(how, real[name]):
                    _wrong(label, f"closes {name!r} by {how!r}, which a {type(real[name]).__name__} like it never does")
                continue
            if name not in real:
                continue
            known = [value for value, _ in real[name].flatchoices]
            for value in how.values:
                if value not in known:
                    _wrong(label, f"closes {name!r} at {value!r}, which is not among the field's choices")
    for label in sorted(closures._NOTHING_TO_CLOSE):
        try:
            django_apps.get_model(label)
        except (LookupError, ValueError):
            _wrong(label, "names a model that does not exist", "register_nothing_to_close")
            continue
        if label in closures._CLOSURES:
            _wrong(label, "names a model that has a closure as well", "register_nothing_to_close")
    return issues


def _suits(how, field) -> bool:
    """Whether *field* can close by the ``CLOSES_*`` constant *how*, going by its type."""
    if how in (closures.CLOSES_WHEN_FALSE, closures.CLOSES_WHEN_TRUE):
        return isinstance(field, db_models.BooleanField)
    if how == closures.CLOSES_WHEN_CLEARED:
        return field.null
    return isinstance(field, db_models.DateTimeField) and (field.null or how == closures.CLOSES_EARLIER)


@register(Tags.models)
def check_closure_coverage(app_configs, **kwargs):
    """A project's and a plugin's models are each registered as closing something, or as having nothing to close.

    Which of the two holds is not visible from the schema: a deleted row can matter as much as a cleared flag. The
    platform's own models are not asked, since their registrations are reviewed with the platform.
    """
    issues: list = []
    known = closures._CLOSURES.keys() | closures._NOTHING_TO_CLOSE.keys()
    for config in django_apps.get_app_configs():
        if not config.name.startswith(("projects.", "plugins.")):
            continue
        models = [model for model in config.get_models() if model._meta.managed and not model._meta.proxy]
        missing = sorted({model._meta.label_lower for model in models} - known)
        if missing:
            issues.append(
                Warning(
                    f"{config.label} does not say what a database restore must close again on: {', '.join(missing)}.",
                    hint=(
                        "From its AppConfig.ready(), call maintenance.closures.register_closure(...) for a model "
                        "whose fields grant access or whose deletion must stand, and "
                        "register_nothing_to_close(..., reason='...') for one a restore may bring back as it was."
                    ),
                    obj=config.name,
                    id="maintenance.W002",
                )
            )
    return issues
