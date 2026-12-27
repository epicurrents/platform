"""Django system checks: the platform pin, the text-hygiene patterns, the anonymisation assessment's age, the backup
horizon, the read extensions a listing cannot narrow by, the digest key and the API docs on every mounted Ninja API.

A project lives in its own repository now, and nothing keeps it in step with the
platform it is checked out beside. The failure that follows is rarely a clean
ImportError: a renamed keyword argument, a changed return shape, a permission
helper that grew a parameter — these surface as wrong behaviour somewhere
downstream, on a deployment carrying clinical data.

So a project states the platform range it was built against, as
``requires_platform`` on its ``AppConfig``:

    class MyprojectConfig(AppConfig):
        name = "projects.myproject"
        label = "myproject"
        requires_platform = ">=0.1,<0.2"

The AppConfig rather than ``settings.py`` because plugins need the same thing,
and several of them can be enabled at once: a settings key would have each
loaded plugin silently overwrite the last one's value, since the loader replaces
scalars rather than merging them. Every app config is its own declaration, and
this check reads all of them.

Registered here rather than tested, for the reason ``activity/checks.py`` gives:
a check runs after every app's ``ready()``, so it sees the project and plugins
the deployment actually has, which no test under the platform test settings can.
It also runs on ``manage.py check``, which Django performs before ``runserver``
and before ``migrate`` — so a mismatched pair stops the stack coming up rather
than being discovered by whatever it corrupts first.

An unsatisfied pin is an Error and stops the deployment. A missing one is a
Warning: it is what every project written before this existed looks like, and
refusing to boot over an absent declaration would be a worse failure than the
drift it is guarding against.
"""

import re

from django.apps import apps as django_apps
from django.conf import settings
from django.core.checks import Error, Tags, Warning, register

from epicurrents.assessment import assessment_currency
from epicurrents.backup_horizon import BackupHorizonUnknown, backup_horizon
from epicurrents.permissions import read_extensions_without_batch, read_extensions_without_candidates
from epicurrents.version import InvalidVersion, __version__, compatible_range, satisfies

# Apps that are the platform itself, and so cannot be pinned to it. Everything
# under `projects.` or `plugins.` is a candidate; core apps are skipped without
# comment, since asking Django's own `auth` app to declare a pin is nonsense.
_OWNER_PREFIXES = ("projects.", "plugins.")


def _pinnable_configs():
    """App configs belonging to a project or plugin, which may declare a pin."""
    return [config for config in django_apps.get_app_configs() if config.name.startswith(_OWNER_PREFIXES)]


@register(Tags.compatibility)
def check_platform_version_requirements(app_configs, **kwargs):
    """Verify every project's and plugin's ``requires_platform`` against this platform."""
    issues = []
    for config in _pinnable_configs():
        specifier = getattr(config, "requires_platform", None)
        if specifier is None:
            issues.append(
                Warning(
                    f"{config.label} does not declare which platform versions it supports.",
                    hint=(
                        "Set requires_platform on its AppConfig, e.g. "
                        f'requires_platform = "{compatible_range(__version__)}". '
                        "Without it, nothing detects the project drifting out of step "
                        "with the platform it is checked out beside."
                    ),
                    obj=config.name,
                    id="epicurrents.W001",
                )
            )
            continue
        try:
            satisfied = satisfies(__version__, specifier)
        except InvalidVersion as exc:
            issues.append(
                Error(
                    f"{config.label} declares requires_platform = {specifier!r}, which cannot be read: {exc}",
                    hint=f'Use comma-separated clauses, as in "{compatible_range(__version__)}".',
                    obj=config.name,
                    id="epicurrents.E002",
                )
            )
            continue
        if not satisfied:
            issues.append(
                Error(
                    f"{config.label} requires platform {specifier}, but this platform is {__version__}.",
                    hint=(
                        "Check out a platform release inside that range, or update the "
                        f"project for {__version__} and widen its requires_platform. "
                        "Do not downgrade a platform a deployment has already migrated: "
                        "migrations are forward-only and the audit chain is versioned."
                    ),
                    obj=config.name,
                    id="epicurrents.E001",
                )
            )
    return issues


@register(Tags.security)
def check_text_hygiene_patterns(app_configs, **kwargs):
    """Verify ``TEXT_HYGIENE_PATTERNS`` is a mapping of kind to a regular expression that compiles.

    The patterns run on every rename and upload that carries a label, so one
    that does not compile would fail those requests rather than the boot.
    """
    configured = getattr(settings, "TEXT_HYGIENE_PATTERNS", {})
    if not isinstance(configured, dict):
        return [
            Error(
                "TEXT_HYGIENE_PATTERNS must be a dict of kind -> regular expression.",
                id="epicurrents.E010",
            )
        ]
    issues = []
    for kind, pattern in configured.items():
        if not isinstance(kind, str) or not kind or not isinstance(pattern, str):
            issues.append(
                Error(
                    f"TEXT_HYGIENE_PATTERNS entry {kind!r} must map a non-empty string kind to a string pattern.",
                    id="epicurrents.E011",
                )
            )
            continue
        try:
            re.compile(pattern)
        except re.error as exc:
            issues.append(
                Error(
                    f"TEXT_HYGIENE_PATTERNS[{kind!r}] does not compile: {exc}",
                    id="epicurrents.E012",
                )
            )
    return issues


@register(Tags.security)
def check_assessment_currency(app_configs, **kwargs):
    """Warn when the anonymisation assessment is past its review date.

    A warning rather than an error: an overdue review is a document to re-read, not a reason to
    keep a deployment from booting, and the pressure it applies is that every ``manage.py check``
    and every deploy repeats it until ``ASSESSMENT_REVIEWED_ON`` moves. The date moves in
    ``epicurrents/assessment.py`` and in the document's Currency block together.
    """
    currency = assessment_currency()
    if not currency["overdue"]:
        return []
    return [
        Warning(
            f"The anonymisation assessment was last reviewed on {currency['reviewed_on'].isoformat()} and its "
            f"review was due on {currency['review_by'].isoformat()}, {-currency['days_remaining']} day(s) ago.",
            hint=(
                "Re-read docs/anonymisation-compliance.md against the current serving surfaces and the current "
                f"version of the {currency['guidelines']} (the assessment cites version "
                f"{currency['guidelines_version']}, {currency['guidelines_status']}), then move reviewed_on in "
                "its Currency block and ASSESSMENT_REVIEWED_ON in epicurrents/assessment.py in the same commit."
            ),
            id="epicurrents.W020",
        )
    ]


@register(Tags.security)
def check_backup_horizon(app_configs, **kwargs):
    """Refuse a deployment that needs the backup horizon and cannot compute it; warn on an uncompacted remote.

    The error applies only where ``BACKUP_HORIZON_REQUIRED`` is set, by a project that dates pooled
    files by the horizon: there a guessed figure would release a file while a backup still holds
    the copy it was made from. Everywhere else the one term worth a warning is the remote, because
    an append-only repository nobody compacts keeps erased data indefinitely and makes the retention
    the deployment states untrue, whether or not anything is pooled.
    """
    try:
        backup_horizon()
    except BackupHorizonUnknown as unknown:
        reasons = unknown.reasons
    else:
        return []
    if getattr(settings, "BACKUP_HORIZON_REQUIRED", False):
        return [
            Error(
                "The backup horizon cannot be computed: " + "; ".join(reasons) + ".",
                hint=(
                    "This deployment dates pooled files by the horizon. Set BACKUP_SNAPSHOT_MAX_AGE_DAYS, and with "
                    "BORG_REMOTE_REPO set, BACKUP_REMOTE_COMPACTION_DAYS to the interval the remote's administrator "
                    "compacts it at. See docs/operations.md, The backup horizon."
                ),
                id="epicurrents.E030",
            )
        ]
    remote = [reason for reason in reasons if "BACKUP_REMOTE_COMPACTION_DAYS" in reason]
    if not remote:
        return []
    return [
        Warning(
            remote[0] + ".",
            hint=(
                "The host's prune only marks archives as deleted on an append-only remote. Arrange compaction on the "
                "remote side and record its interval in BACKUP_REMOTE_COMPACTION_DAYS. See docs/operations.md, Expire "
                "the remote repository."
            ),
            id="epicurrents.W030",
        )
    ]


@register(Tags.compatibility)
def check_read_extension_candidates(app_configs, **kwargs):
    """Warn for each read extension registered without ``candidate_ids``.

    Listings narrow their rows to the caller's read candidates before the per-object check, and one extension that
    cannot name its candidates turns that off for every model, not only the one it grants: each listing then checks
    every row in the deployment, several queries apiece. Nothing fails while the tables are small, which is why this
    is reported at ``manage.py check`` instead of being left to a slow home page. A warning, since the listings stay
    correct and an extension written before the argument existed must still boot.
    """
    return [
        Warning(
            f"The read extension {checker.__module__}.{getattr(checker, '__qualname__', repr(checker))} is "
            "registered without candidate_ids, so no listing can narrow its rows before the per-object read check.",
            hint=(
                "Pass candidate_ids=(user, content_type) -> set of ids or None to "
                "register_read_permission_extension. See epicurrents/README.md, Permission extensions."
            ),
            id="epicurrents.W040",
        )
        for checker in read_extensions_without_candidates()
    ]


@register(Tags.compatibility)
def check_read_extension_batch_forms(app_configs, **kwargs):
    """Warn for each read extension registered without a ``batch`` form.

    A listing decides a page of rows through ``get_read_access_results``, which asks an extension once for the page
    where it registered a batch form and once for each row where it did not. The answers are the same either way, so
    this is a warning about cost: the extension's queries are paid for every row no direct grant decided, on every
    listing of every model, since an extension is asked before it can say the object is not its kind.
    """
    return [
        Warning(
            f"The read extension {checker.__module__}.{getattr(checker, '__qualname__', repr(checker))} is "
            "registered without a batch form, so a listing asks it once for each row instead of once for the page.",
            hint=(
                "Pass batch=(caller, objects) -> mapping of object id to ReadAccessTerms to "
                "register_read_permission_extension, and assert it against the checker with "
                "epicurrents.tests.read_parity.assert_batch_read_parity. See epicurrents/README.md, Permission "
                "extensions."
            ),
            id="epicurrents.W041",
        )
        for checker in read_extensions_without_batch()
    ]


@register(Tags.security)
def check_digest_key(app_configs, **kwargs):
    """Error on a malformed or short ``DIGEST_KEY``; warn when it is empty and digests run on the fallback.

    The fallback is derived from ``SECRET_KEY``, so rotating that to end sessions would also change every keyed
    digest computed afterwards. A deployment updated from a release before ``epicurrents.digests`` has no line for
    the key, and refusing the boot over it would fail the update's health check; the warning names the fix instead.
    """
    from django.core.exceptions import ImproperlyConfigured

    from epicurrents.digests import digest_key, digest_key_configured

    try:
        digest_key()
    except ImproperlyConfigured as exc:
        return [Error(str(exc), hint="Generate one with `python manage.py init_env`.", id="epicurrents.E050")]
    if not digest_key_configured():
        return [
            Warning(
                "DIGEST_KEY is empty, so keyed digests use a key derived from SECRET_KEY.",
                hint=(
                    "Set DIGEST_KEY in .env (docs/operations.md, Keyed digests), recreate the containers and run "
                    "`python manage.py rekey_digests`. Rotating SECRET_KEY changes digests while this lasts."
                ),
                id="epicurrents.W050",
            )
        ]
    return []


#: The names Ninja gives the schema and the interactive docs routes of a ``NinjaAPI`` mount.
_NINJA_DOCS_ROUTES = frozenset({"openapi-json", "openapi-view"})


def _docs_routes(patterns, prefix=""):
    """Yield ``(route, api title)`` for every Ninja docs or schema route under *patterns*."""
    from django.urls import URLPattern, URLResolver

    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _docs_routes(entry.url_patterns, prefix + str(entry.pattern))
        elif isinstance(entry, URLPattern) and entry.name in _NINJA_DOCS_ROUTES:
            api = getattr(entry.callback, "keywords", {}).get("api")
            yield prefix + str(entry.pattern), getattr(api, "title", "a Ninja API")


@register(Tags.security, Tags.urls)
def check_api_docs_mounts(app_configs, **kwargs):
    """Refuse a mounted ``NinjaAPI`` that serves its schema or interactive docs with ``DEBUG`` off.

    The schema lists every route and field of an API to an anonymous caller. The platform's mounts pass
    ``docs_url=settings.API_DOCS_URL`` and ``openapi_url=settings.API_OPENAPI_URL``, which are ``None`` outside
    ``DEBUG``. A project's or plugin's API must take them too (review findings 0a-07, 5e-08, 5d-07), and the
    route-authentication sweep cannot see the docs routes, since they are plain URL patterns, so this check does.
    """
    if settings.DEBUG:
        return []
    from django.urls import get_resolver

    return [
        Error(
            f"{title} serves its schema or docs at /{route} with DEBUG off.",
            hint="Build the NinjaAPI with docs_url=settings.API_DOCS_URL and openapi_url=settings.API_OPENAPI_URL.",
            id="epicurrents.E060",
        )
        for route, title in _docs_routes(get_resolver().url_patterns)
    ]


def _root_routes(patterns, prefix=""):
    """Yield ``(prefix, api)`` for every mounted ``NinjaAPI``, through the root route Ninja always registers."""
    from django.urls import URLPattern, URLResolver

    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _root_routes(entry.url_patterns, prefix + str(entry.pattern))
        elif isinstance(entry, URLPattern) and entry.name == "api-root":
            api = getattr(entry.callback, "keywords", {}).get("api")
            if api is not None:
                yield prefix, api


@register(Tags.security, Tags.urls)
def check_api_parsers(app_configs, **kwargs):
    """Warn about a mounted ``NinjaAPI`` whose parser reads a body a form on another site could send.

    A warning, not an error: an API whose every write goes through a session helper is covered by the CSRF token,
    and ``migrate`` runs the errors.
    """
    from django.urls import get_resolver

    from epicurrents.parsers import JSONParser

    return [
        Warning(
            f"{getattr(api, 'title', 'A Ninja API')} at /{prefix} reads a request body whatever its Content-Type.",
            hint="Build the NinjaAPI with parser=JSONParser() from epicurrents.parsers. It matters most for a route "
            "that signs a browser in: no session helper has checked a CSRF token there.",
            id="epicurrents.W061",
        )
        for prefix, api in _root_routes(get_resolver().url_patterns)
        if not isinstance(api.parser, JSONParser)
    ]
