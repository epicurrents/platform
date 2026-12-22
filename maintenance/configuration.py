"""The settings registry: which ``.env`` values a superuser may change from the Maintenance tab.

A setting is declared in a ``configurable-settings.json`` file: the platform's
beside this module, a project's and a plugin's at the root of its own directory.
The file is the allowlist, the form schema and the help text in one. Three
readers take it: this registry, which the API validates a request against and
serves to the tab; the packager, which merges the files of what a package
carries into ``updater/configurable-keys``, the host agent's own copy of the
allowlist; and the test that holds each description equal to the comment above
the setting in ``.env.example``.

A file rather than a registration call, so that the packager reads the same
declaration without a Django process, for a project and plugin set that need not
be the checkout's. For the same reason this module imports nothing outside the
standard library at import time: ``scripts/lib/release_sign.py`` loads it by
path.

Every kind bounds its value and none takes free text. The host agent checks a
value again against its own list with its own copy of these rules
(``scripts/updater/epicurrents-updater.sh``); ``scripts/tests`` runs the two
against the same table.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

PROTOCOL = 1
FILE_NAME = "configurable-settings.json"

#: Keys no configuration change writes, whatever a file declares: credentials
#: the deployment generated or initialised another container with, the keys
#: that shape the stack before any container exists, the gates of remote
#: maintenance itself, and the audit-trail and digest keys with the unkeyed
#: floor, which the web tier could otherwise change to hide forged rows. The
#: host agent carries the same pattern as ``CONFIG_NEVER_SET``, ``update.sh``
#: and the packager as ``ENV_NEVER_ADD``; tests keep the four equal.
NEVER_SET = (
    r"^(SECRET_KEY|DB_[A-Z0-9_]*|REDIS_PASSWORD|CELERY_BROKER_URL|CELERY_RESULT_BACKEND|BORG_PASSPHRASE"
    r"|ADMIN_[A-Z0-9_]*|VAPID_[A-Z0-9_]*"
    r"|FEDERATION_[A-Z0-9_]*KEY[A-Z0-9_]*|[A-Z0-9_]*_PRIVATE_KEY|DJANGO_MODE|DEBUG|EPICURRENTS_PROJECT"
    r"|EPICURRENTS_PLUGINS|EPICURRENTS_NETWORK_NAME|EPICURRENTS_UID|EPICURRENTS_GID|HOST_PORT|PROXY_DOMAIN"
    r"|TS_[A-Z0-9_]*|REMOTE_MAINTENANCE_ENABLED|REMOTE_UPDATE_ENABLED"
    r"|ACTIVITY_HASH_[A-Z0-9_]*|DIGEST_KEY|DICOM_UID_KEY)$"
)

#: Login and mail settings, which no settings file may declare, the platform's,
#: a plugin's or a project's (review finding 3b-02, ruled 2026-12-19). Whoever
#: sets them decides who may sign in and where password-reset links are sent,
#: so they are set from a shell on the host, never through the spool.
#: FRONTEND_URL is the base of every reset and invitation link and of the
#: default OIDC redirect, so it is one of them: pointed elsewhere, a reset
#: requested for another superuser hands its token to that host. The
#: packager builds the agent's list from the same files, so the agent never
#: holds them either.
SHELL_ONLY = r"^(OIDC_[A-Z0-9_]*|EMAIL_[A-Z0-9_]*|FRONTEND_URL)$"

BOOLEAN = "boolean"
INTEGER = "integer"
CHOICE = "choice"
HOSTNAME = "hostname"
HOSTNAME_LIST = "hostname_list"
EMAIL = "email"
URL = "url"
TOKEN = "token"
KINDS = (BOOLEAN, INTEGER, CHOICE, HOSTNAME, HOSTNAME_LIST, EMAIL, URL, TOKEN)

VALUE_CAP = 500
FORBIDDEN_CHARACTERS = frozenset("$#\\'\"`")
BOOLEANS = frozenset({"true", "false", "yes", "no", "on", "off", "1", "0"})

_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST = rf"{_LABEL}(?:\.{_LABEL})*"
_HOSTNAME = re.compile(_HOST)
_HOST_ENTRY = re.compile(rf"\.?{_HOST}")
_EMAIL = re.compile(rf"[A-Za-z0-9._%+-]{{1,64}}@{_HOST}")
_URL = re.compile(rf"https?://{_HOST}(?::[0-9]{{1,5}})?(?:/[A-Za-z0-9._~%+,;=:@/?&-]*)?")
_TOKEN = re.compile(r"[!-~]{1,200}")
_INTEGER = re.compile(r"-?[0-9]{1,12}")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_TEXT = re.compile(r"[^\x00-\x1f\x7f]+")

_FIELDS = frozenset({"kind", "secret", "group", "label", "description", "min", "max", "choices", "require"})
#: What the agent's list carries of a setting: the kind and what bounds it,
#: nothing the tab alone needs.
_AGENT_FIELDS = ("kind", "secret", "min", "max", "choices", "require")


class InvalidSettings(ValueError):
    """A ``configurable-settings.json`` that cannot be registered; the message names every problem found."""


@dataclass(frozen=True)
class Setting:
    """One configurable setting.

    ``kind`` is one of :data:`KINDS`; ``minimum`` and ``maximum`` bound an
    integer, ``choices`` enumerate a choice and ``require`` names the entries a
    hostname list must keep. A ``secret`` value is never served back, by the
    API or by the agent's report. ``description`` is the text the tab shows on
    request and the comment above the key in ``.env.example``. ``source`` is
    the file that declared it.
    """

    key: str
    kind: str
    group: str
    label: str
    description: str
    secret: bool = False
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] = ()
    require: tuple[str, ...] = ()
    source: str = field(default="", compare=False)

    def agent_entry(self) -> dict:
        """The setting as the agent's list carries it."""
        entry: dict = {"kind": self.kind, "secret": self.secret}
        if self.kind == INTEGER:
            entry["min"], entry["max"] = self.minimum, self.maximum
        if self.kind == CHOICE:
            entry["choices"] = list(self.choices)
        if self.kind == HOSTNAME_LIST and self.require:
            entry["require"] = list(self.require)
        return entry


def _whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _strings(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def _setting_problems(key, spec) -> list[str]:
    """What is wrong with one entry of a settings file, as sentences without the file name."""
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return [f"{key!r} is not a setting name"]
    if re.match(NEVER_SET, key):
        return [f"{key} is a setting no configuration change may write"]
    if re.match(SHELL_ONLY, key):
        return [f"{key} is a login or mail setting, which is set from a shell on the host"]
    if not isinstance(spec, dict):
        return [f"{key} is not an object"]
    problems = []
    unknown = sorted(set(spec) - _FIELDS)
    if unknown:
        problems.append(f"{key} carries unknown field(s) {', '.join(unknown)}")
    kind = spec.get("kind")
    if kind not in KINDS:
        problems.append(f"{key} has kind {kind!r}; use one of {', '.join(KINDS)}")
    if not isinstance(spec.get("secret", False), bool):
        problems.append(f"{key}: secret is not true or false")
    for name, cap in (("group", 64), ("label", 120), ("description", 1000)):
        text = spec.get(name)
        if (
            not isinstance(text, str)
            or not text
            or len(text) > cap
            or not _TEXT.fullmatch(text)
            or text != text.strip()
        ):
            problems.append(f"{key}: {name} must be one line of 1 to {cap} characters")
    low, high = spec.get("min"), spec.get("max")
    if kind == INTEGER:
        if not _whole(low) or not _whole(high) or low > high:
            problems.append(f"{key}: an integer needs whole numbers min and max, min not above max")
    elif "min" in spec or "max" in spec:
        problems.append(f"{key}: min and max bound an integer only")
    choices = spec.get("choices")
    if kind == CHOICE:
        if not _strings(choices) or not choices:
            problems.append(f"{key}: a choice needs a non-empty list of choices")
        elif any(universal_problem(item) for item in choices):
            problems.append(f"{key}: a choice is a value no .env line may carry")
    elif "choices" in spec:
        problems.append(f"{key}: choices belong to a choice only")
    require = spec.get("require", [])
    if kind == HOSTNAME_LIST:
        if not _strings(require) or not all(_HOST_ENTRY.fullmatch(item) for item in require):
            problems.append(f"{key}: require must be a list of hostnames")
    elif "require" in spec:
        problems.append(f"{key}: require belongs to a hostname list only")
    return problems


def parse_settings(data, source: str = "") -> list[Setting]:
    """The settings a parsed file declares, in the file's order; raises :class:`InvalidSettings` naming every fault."""
    where = f"{source}: " if source else ""
    if not isinstance(data, dict) or data.get("protocol") != PROTOCOL or not isinstance(data.get("settings"), dict):
        raise InvalidSettings(f'{where}expected {{"protocol": {PROTOCOL}, "settings": {{KEY: {{...}}}}}}')
    problems = [
        f"{where}{problem}" for key, spec in data["settings"].items() for problem in _setting_problems(key, spec)
    ]
    if problems:
        raise InvalidSettings("\n".join(problems))
    return [
        Setting(
            key=key,
            kind=spec["kind"],
            group=spec["group"],
            label=spec["label"],
            description=spec["description"],
            secret=spec.get("secret", False),
            minimum=spec.get("min"),
            maximum=spec.get("max"),
            choices=tuple(spec.get("choices", ())),
            require=tuple(spec.get("require", ())),
            source=source,
        )
        for key, spec in data["settings"].items()
    ]


def load_settings(paths) -> list[Setting]:
    """Read and merge settings files, in order; a key declared by two files is refused."""
    merged: dict[str, Setting] = {}
    problems: list[str] = []
    for path in paths:
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"{path}: cannot be read as JSON ({type(exc).__name__})")
            continue
        try:
            settings = parse_settings(data, str(path))
        except InvalidSettings as exc:
            problems.append(str(exc))
            continue
        for setting in settings:
            if setting.key in merged:
                problems.append(f"{path}: {setting.key} is already declared in {merged[setting.key].source}")
            else:
                merged[setting.key] = setting
    if problems:
        raise InvalidSettings("\n".join(problems))
    return list(merged.values())


def agent_list(settings, version: str) -> dict:
    """The document a package ships as ``updater/configurable-keys``."""
    if not _VERSION.fullmatch(version):
        raise InvalidSettings(f"{version!r} is not a MAJOR.MINOR.PATCH version")
    return {
        "protocol": PROTOCOL,
        "version": version,
        "keys": {setting.key: setting.agent_entry() for setting in sorted(settings, key=lambda item: item.key)},
    }


def universal_problem(value) -> str | None:
    """Why no setting may take ``value``, whatever its kind, or ``None``."""
    if not isinstance(value, str) or not value:
        return "an empty value is not written; clear the setting instead"
    if len(value) > VALUE_CAP:
        return f"the value is longer than {VALUE_CAP} characters"
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or value != value.strip():
        return "the value carries a control character, or whitespace at an end"
    if FORBIDDEN_CHARACTERS & set(value):
        return "the value carries one of $ # \\ ' \" `, which a .env line cannot hold safely"
    return None


def value_problem(setting: Setting, value) -> str | None:
    """Why ``value`` cannot be written for ``setting``, or ``None``. The text never quotes the value."""
    problem = universal_problem(value)
    if problem:
        return problem
    kind = setting.kind
    if kind == BOOLEAN:
        ok = value.lower() in BOOLEANS
    elif kind == INTEGER:
        ok = bool(_INTEGER.fullmatch(value)) and setting.minimum <= int(value) <= setting.maximum
        if not ok:
            return f"the value is not a whole number from {setting.minimum} to {setting.maximum}"
    elif kind == CHOICE:
        ok = value in setting.choices
    elif kind == HOSTNAME:
        ok = bool(_HOSTNAME.fullmatch(value)) and len(value) <= 253
    elif kind == HOSTNAME_LIST:
        entries = value.split(",")
        ok = all(_HOST_ENTRY.fullmatch(entry) and len(entry) <= 254 for entry in entries)
        missing = [name for name in setting.require if name not in entries]
        if ok and missing:
            return "the value must keep " + ", ".join(missing)
    elif kind == EMAIL:
        ok = bool(_EMAIL.fullmatch(value)) and len(value) <= 254
    elif kind == URL:
        ok = bool(_URL.fullmatch(value))
    elif kind == TOKEN:
        ok = bool(_TOKEN.fullmatch(value))
    else:
        ok = False
    return None if ok else f"the value is not a valid {kind.replace('_', ' ')}"


def delta_document(to_set: dict[str, str], to_clear) -> bytes:
    """The bytes of a job's ``configuration.json``: the values a request carries, and nothing else that does.

    The nonce is random and has no reader. The request names this document by
    its digest, which is kept in the job row, the change log and every dump
    long after the document is gone; without it, the digest of a change to one
    secret would be a way to test guesses at that secret offline.
    """
    document = {
        "protocol": PROTOCOL,
        "set": dict(to_set),
        "clear": sorted(to_clear),
        "nonce": secrets.token_hex(32),
    }
    return (json.dumps(document, sort_keys=True, indent=2) + "\n").encode("utf-8")


def delta_digest(document: bytes) -> str:
    """The sha256 a request names for its ``configuration.json``."""
    return hashlib.sha256(document).hexdigest()


# ── The registry ─────────────────────────────────────────────────────────────

_REGISTRY: dict[str, Setting] = {}


def core_settings_path() -> Path:
    """The platform's own settings file."""
    return Path(__file__).resolve().parent / FILE_NAME


def settings_paths(base_dir, project: str = "", plugins=()) -> list[Path]:
    """The settings files of the platform, the named plugins and the named project, those that exist.

    The same three places, in the same order, as the packager reads for the
    package it builds.
    """
    base_dir = Path(base_dir)
    candidates = [base_dir / "maintenance" / FILE_NAME]
    candidates += [base_dir / "plugins" / name / FILE_NAME for name in plugins if name]
    if project:
        candidates.append(base_dir / "projects" / project / FILE_NAME)
    return [path for path in candidates if path.is_file()]


def load_registry(paths) -> None:
    """Replace the registry with the settings of ``paths``; raises :class:`InvalidSettings` and leaves it empty."""
    _REGISTRY.clear()
    for setting in load_settings(paths):
        _REGISTRY[setting.key] = setting


def get_setting(key: str) -> Setting | None:
    """The registered setting for ``key``, or ``None``."""
    return _REGISTRY.get(key)


def registered_settings() -> list[Setting]:
    """Every registered setting, in declaration order: the platform's, then each plugin's, then the project's."""
    return list(_REGISTRY.values())
