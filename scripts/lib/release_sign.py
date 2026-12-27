#!/usr/bin/env python3
"""Release signing for distribution packages: Ed25519 keys, package manifests and detached signatures.

The packager (``scripts/make-bootstrap-fixture.sh --tarball``) calls this for the
steps a shell cannot do portably. Signing is the reason it exists at all: the
system ``openssl`` on the packaging machine is LibreSSL, which cannot sign or
verify Ed25519 through ``pkeyutl``, so the key handling goes through
``cryptography``, which the platform already depends on. Verification on a
deployment host stays with ``openssl pkeyutl`` (OpenSSL 3), because that is
what a minimal host has; ``update.sh`` falls back to this same library through
``python3`` when the host's OpenSSL is too old.

The manifest is written here rather than in the packager so its shape is fixed
in one place: keys sorted, one key per line, lists on one line. ``update.sh``
reads it with ``sed``, and that only works while the shape holds.

Subcommands that touch a key need ``cryptography``; ``manifest`` (without
``--successor-key``), ``version``, ``compatible``, ``vercmp``, ``pin-check``,
``docs-check`` and ``env-additions`` run on any Python 3.
"""

from __future__ import annotations

import argparse
import ast
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import runpy
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
VERSION_MODULE = REPO_ROOT / "epicurrents" / "version.py"
CONFIGURATION_MODULE = REPO_ROOT / "maintenance" / "configuration.py"

#: The manifest format this helper writes and ``update.sh`` understands.
MANIFEST_VERSION = 1

#: Length of the key identifier: the leading hex of the SHA-256 of the raw
#: 32-byte public key. Enough to tell keys apart, short enough to read aloud.
KEY_ID_HEX = 16


def _version_module() -> dict:
    """Load ``epicurrents/version.py`` without importing the ``epicurrents`` package.

    The package's ``__init__`` imports the Celery app, which is exactly what a
    release-time script must not need; ``runpy`` reads the one module, which
    imports nothing but ``re``.
    """
    return runpy.run_path(str(VERSION_MODULE))


def _configuration_module():
    """Load ``maintenance/configuration.py`` by path, without Django.

    The module that reads the settings files for the platform is the one that
    reads them here, so the list a package ships and the registry of the
    release it carries cannot disagree on what a file means. It imports nothing
    outside the standard library, for this caller.
    """
    import importlib.util

    name = "_epicurrents_maintenance_configuration"
    spec = importlib.util.spec_from_file_location(name, CONFIGURATION_MODULE)
    module = importlib.util.module_from_spec(spec)
    # Registered before execution: dataclasses resolve a class's module by name.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _crypto():
    """Import the ``cryptography`` pieces, with a message that says what to install."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    except ImportError:
        sys.exit(
            "release_sign.py needs the 'cryptography' package for key operations. "
            "Run it with the project venv (.venv/bin/python) or install it: pip install cryptography"
        )
    return InvalidSignature, serialization, Ed25519PrivateKey, Ed25519PublicKey


def _load_private(path: Path):
    _, serialization, Ed25519PrivateKey, _ = _crypto()
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        sys.exit(f"{path} is not an Ed25519 private key.")
    return key


def _load_public(path: Path):
    _, serialization, _, Ed25519PublicKey = _crypto()
    key = serialization.load_pem_public_key(path.read_bytes())
    if not isinstance(key, Ed25519PublicKey):
        sys.exit(f"{path} is not an Ed25519 public key.")
    return key


def _public_pem(public_key) -> bytes:
    _, serialization, _, _ = _crypto()
    return public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


def key_id(public_key) -> str:
    """Short identifier of a public key: leading hex of the SHA-256 of its raw bytes."""
    _, serialization, _, _ = _crypto()
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:KEY_ID_HEX]


def cmd_keygen(args: argparse.Namespace) -> None:
    """Write a new private key to ``args.path`` (mode 0600) and its public half to ``<path>.pub``."""
    _, serialization, Ed25519PrivateKey, _ = _crypto()
    private_path = Path(args.path)
    public_path = Path(str(private_path) + ".pub")
    if private_path.exists() and not args.force:
        sys.exit(f"{private_path} exists; pass --force to overwrite it.")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    private_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    os.chmod(private_path, 0o600)
    public_path.write_bytes(_public_pem(key.public_key()))
    print(f"private key: {private_path}")
    print(f"public key:  {public_path}")
    print(f"key id:      {key_id(key.public_key())}")


def cmd_pubkey(args: argparse.Namespace) -> None:
    """Print (or write with ``--out``) the PEM public key of a private key."""
    pem = _public_pem(_load_private(Path(args.key)).public_key())
    if args.out:
        Path(args.out).write_bytes(pem)
    else:
        sys.stdout.write(pem.decode())


def cmd_key_id(args: argparse.Namespace) -> None:
    """Print the key id of a public key file."""
    print(key_id(_load_public(Path(args.public_key))))


def cmd_sign(args: argparse.Namespace) -> None:
    """Sign the bytes of ``args.file`` with ``args.key``; print the raw signature, base64."""
    signature = _load_private(Path(args.key)).sign(Path(args.file).read_bytes())
    print(base64.b64encode(signature).decode())


def cmd_verify(args: argparse.Namespace) -> None:
    """Verify a base64 detached signature over ``args.file``; exit 0 when it holds, 1 otherwise."""
    InvalidSignature, _, _, _ = _crypto()
    try:
        signature = base64.b64decode(Path(args.signature).read_text().strip(), validate=True)
        _load_public(Path(args.public_key)).verify(signature, Path(args.file).read_bytes())
    except (InvalidSignature, ValueError):
        print("signature does NOT verify", file=sys.stderr)
        sys.exit(1)
    print("signature verified")


def cmd_manifest(args: argparse.Namespace) -> None:
    """Write the package manifest: sorted keys, one per line, lists inline.

    ``--successor-key`` embeds a public key the release announces as the next
    signing key. The manifest is signed by the current key, so a deployment
    that verifies it may trust the successor from then on; that is the whole
    rotation mechanism, and why the key travels inside the signed bytes rather
    than beside them.

    ``--converter-sources`` records the revision each bundled converter was
    packaged from, as ``name=revision`` pairs: a commit, a commit followed by
    ``+modified`` for a checkout with uncommitted changes, or ``unversioned``.
    Nothing compares them; they say which converter build a deployment runs.

    ``--carried-plugins`` names every plugin tree the package carries, sorted. Its presence is what tells a
    deployment that the package serves any subset of them, enabled by the deployment's own ``EPICURRENTS_PLUGINS``;
    ``plugins`` is then the set a fresh install enables, and what an updater older than 9 requires the deployment
    to run exactly. Without it the field is left out, as a package that predates it left it out.
    """
    plugins = [p for p in (args.plugins or "").split(",") if p]
    converters = [c for c in (args.converters or "").split(",") if c]
    converter_sources = dict(pair.split("=", 1) for pair in (args.converter_sources or "").split(",") if "=" in pair)
    successor = None
    successor_id = None
    if args.successor_key:
        public = _load_public(Path(args.successor_key))
        successor = _public_pem(public).decode()
        successor_id = key_id(public)
    fields = {
        "built_at": args.built_at or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "agent_version": args.agent_version or None,
        "converter_sources": converter_sources,
        "converters": converters,
        "key_id": args.key_id or None,
        "manifest_version": MANIFEST_VERSION,
        "min_updater_version": args.min_updater_version,
        "package": args.package,
        "platform_compatible": args.platform_compatible,
        "plugins": plugins,
        "project": args.project or "",
        "sha256": args.sha256,
        "size": args.size,
        "successor_key": successor,
        "successor_key_id": successor_id,
        "version": args.version,
    }
    if args.carried_plugins is not None:
        fields["carried_plugins"] = sorted({p for p in args.carried_plugins.split(",") if p})
        # A fresh install enables `plugins`, and the platform refuses to boot with an enabled plugin it cannot find.
        lacking = sorted(set(plugins) - set(fields["carried_plugins"]))
        if lacking:
            sys.exit(f"--plugins names {', '.join(lacking)}, which --carried-plugins does not carry")
    if len(fields["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in fields["sha256"]):
        sys.exit(f"sha256 does not look like a hex digest: {fields['sha256']!r}")
    body = "{\n" + ",\n".join(f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in sorted(fields.items())) + "\n}\n"
    if args.out:
        Path(args.out).write_text(body)
    else:
        sys.stdout.write(body)


def cmd_version(_args: argparse.Namespace) -> None:
    """Print the platform version."""
    print(_version_module()["__version__"])


def cmd_compatible(_args: argparse.Namespace) -> None:
    """Print the range a project built against this platform version pins."""
    module = _version_module()
    print(module["compatible_range"](module["__version__"]))


def cmd_vercmp(args: argparse.Namespace) -> None:
    """Compare two versions with the platform's own parser; print -1, 0 or 1."""
    parse = _version_module()["parse_version"]
    try:
        a, b = parse(args.a), parse(args.b)
    except ValueError as exc:
        sys.exit(str(exc))
    print((a > b) - (a < b))


def _declared_pin(apps_py: Path) -> str | None:
    """The ``requires_platform`` string a class in *apps_py* assigns, read with ``ast`` so Django is never imported."""
    tree = ast.parse(apps_py.read_text(encoding="utf-8"), filename=str(apps_py))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                continue
            if (
                any(isinstance(t, ast.Name) and t.id == "requires_platform" for t in targets)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                return statement.value.value
    return None


def cmd_pin_check(args: argparse.Namespace) -> None:
    """Exit non-zero when a bundled project's or plugin's ``requires_platform`` excludes the platform version.

    A deployment's upload check leaves the pins of what a package carries to this one, so a package whose own
    project would fail ``manage.py check`` after the snapshot is refused here, before it is built. An absent pin
    only warns, as it does at boot.
    """
    module = _version_module()
    version = module["__version__"]
    failed = False
    for path in args.apps:
        pin = _declared_pin(Path(path))
        if pin is None:
            print(f"warning: {path} declares no requires_platform", file=sys.stderr)
            continue
        try:
            ok = module["satisfies"](version, pin)
        except ValueError as exc:
            print(f"{path}: requires_platform {pin!r} cannot be read: {exc}", file=sys.stderr)
            failed = True
            continue
        if not ok:
            print(f"{path}: requires_platform {pin} excludes platform {version}", file=sys.stderr)
            failed = True
    if failed:
        sys.exit(1)


def _ungated_apis(path: Path) -> list[int]:
    """The lines of ``NinjaAPI(...)`` calls in *path* that leave out ``docs_url=`` or ``openapi_url=``."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return []
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name != "NinjaAPI":
            continue
        keywords = {keyword.arg for keyword in node.keywords}
        if None in keywords:
            continue  # **kwargs: the arguments cannot be read here; manage.py check decides it.
        if not {"docs_url", "openapi_url"} <= keywords:
            lines.append(node.lineno)
    return lines


def cmd_docs_check(args: argparse.Namespace) -> None:
    """Exit non-zero when a bundled project or plugin builds a ``NinjaAPI`` without ``docs_url`` and ``openapi_url``.

    Such an API serves its schema in production, which ``manage.py check`` refuses (``epicurrents.E060``); a
    deployment would first meet it at ``migrate``, after the update. Read from the source without importing it, so a
    call that passes ``**kwargs`` is left to the check.
    """
    failed = False
    for directory in args.dirs:
        for path in sorted(Path(directory).rglob("*.py")):
            if "tests" in path.relative_to(directory).parts:
                continue
            for line in _ungated_apis(path):
                print(
                    f"{path}:{line}: NinjaAPI without docs_url=settings.API_DOCS_URL and "
                    "openapi_url=settings.API_OPENAPI_URL serves its schema in production (epicurrents.E060)",
                    file=sys.stderr,
                )
                failed = True
    if failed:
        sys.exit(1)


#: Keys an update never writes into ``.env``, whatever a package declares: credentials the deployment generated or
#: initialised another container with, the keys that shape the stack before any container exists, the gates of
#: remote maintenance itself, and the audit-trail and digest keys with the unkeyed floor. ``update.sh`` carries the
#: same pattern as ``ENV_NEVER_ADD``, and the host agent as ``CONFIG_NEVER_SET``, the keys a configuration change
#: never writes either, and the settings registry as ``NEVER_SET``; tests keep the four equal.
ENV_NEVER_ADD = (
    r"^(SECRET_KEY|DB_[A-Z0-9_]*|REDIS_PASSWORD|CELERY_BROKER_URL|CELERY_RESULT_BACKEND|BORG_PASSPHRASE"
    r"|ADMIN_[A-Z0-9_]*|VAPID_[A-Z0-9_]*"
    r"|FEDERATION_[A-Z0-9_]*KEY[A-Z0-9_]*|[A-Z0-9_]*_PRIVATE_KEY|DJANGO_MODE|DEBUG|EPICURRENTS_PROJECT"
    r"|EPICURRENTS_PLUGINS|EPICURRENTS_NETWORK_NAME|EPICURRENTS_UID|EPICURRENTS_GID|HOST_PORT|PROXY_DOMAIN"
    r"|TS_[A-Z0-9_]*|REMOTE_MAINTENANCE_ENABLED|REMOTE_UPDATE_ENABLED"
    r"|ACTIVITY_HASH_[A-Z0-9_]*|DIGEST_KEY|DICOM_UID_KEY)$"
)
#: Login, mail and the base of every reset link: set from a shell only, so a package may not declare one. The same
#: pattern as ``ENV_SHELL_ONLY`` in ``update.sh`` and ``SHELL_ONLY`` in the settings registry; a test keeps them equal.
ENV_SHELL_ONLY = r"^(OIDC_[A-Z0-9_]*|EMAIL_[A-Z0-9_]*|FRONTEND_URL)$"
_ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ENV_VALUE = re.compile(r"^[A-Za-z0-9_.,:/@+-]{0,200}$")
_ENV_COMMENT = re.compile(r"^[^\x00-\x1f\x7f|]{0,200}$")


def cmd_env_additions(args: argparse.Namespace) -> None:
    """Validate and merge ``env-additions`` files into one, and print ``KEY=value`` for each entry.

    A line is ``since|KEY|value|comment``: the platform version that introduced the setting, the key, the value an
    update appends when ``.env`` lacks it, and one line of explanation written above it. ``#`` lines and blank
    lines are skipped. Refused: a malformed line, a version above the one being packaged, a key declared twice, and
    a key an update must never write or that is set from a shell only. The value's alphabet leaves out whitespace,
    quotes, ``$`` and ``#``, which compose interpolates or a reader misreads.
    """
    module = _version_module()
    version = module["parse_version"](module["__version__"])
    never = re.compile(ENV_NEVER_ADD)
    shell_only = re.compile(ENV_SHELL_ONLY)
    seen: dict[str, str] = {}
    entries: list[str] = []
    errors: list[str] = []
    for source in args.sources:
        for number, raw in enumerate(Path(source).read_text(encoding="utf-8").splitlines(), start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            where = f"{source}:{number}"
            parts = line.split("|", 3)
            if len(parts) != 4:
                errors.append(f"{where}: expected since|KEY|value|comment")
                continue
            since, key, value, comment = (part.strip() for part in parts)
            try:
                introduced = module["parse_version"](since)
            except ValueError:
                errors.append(f"{where}: {since!r} is not a MAJOR.MINOR.PATCH version")
                continue
            if introduced > version:
                errors.append(f"{where}: {key} is introduced in {since}, after the version being packaged")
            if not _ENV_KEY.match(key) or never.match(key):
                errors.append(f"{where}: {key!r} is not a key an update may write")
            elif shell_only.match(key):
                errors.append(f"{where}: {key!r} is set from a shell only; name it in the release notes instead")
            if not _ENV_VALUE.match(value):
                errors.append(f"{where}: the value of {key} uses characters an update does not write")
            if not _ENV_COMMENT.match(comment):
                errors.append(f"{where}: the comment of {key} is longer than 200 characters or has control characters")
            if key in seen:
                errors.append(f"{where}: {key} is already declared in {seen[key]}")
            seen[key] = where
            entries.append(f"{since}|{key}|{value}|{comment}")
            print(f"{key}={value}")
    if errors:
        sys.exit("\n".join(errors))
    if args.out:
        header = "# Settings this release introduces; update.sh appends the ones .env lacks. since|KEY|value|comment\n"
        Path(args.out).write_text(header + "".join(f"{entry}\n" for entry in entries), encoding="utf-8")


def cmd_configurable_keys(args: argparse.Namespace) -> None:
    """Merge ``configurable-settings.json`` files into the host agent's list of configurable settings.

    The sources are the platform's file and those of the project and plugins
    the package carries. The output is ``updater/configurable-keys``: each
    setting's kind and what bounds it, stamped with the version being packaged.
    A file that cannot be read, a malformed entry, a setting declared twice and
    a setting no configuration change may write are refused, with every fault
    named.
    """
    configuration = _configuration_module()
    try:
        settings = configuration.load_settings(args.sources)
        document = configuration.agent_list(settings, _version_module()["__version__"])
    except configuration.InvalidSettings as exc:
        sys.exit(str(exc))
    text = json.dumps(document, sort_keys=True, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(len(document["keys"]))
    else:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("keygen", help="generate an Ed25519 key pair")
    p.add_argument("path", help="private key file to write; the public key goes to <path>.pub")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_keygen)

    p = sub.add_parser("pubkey", help="print the public key of a private key")
    p.add_argument("key")
    p.add_argument("--out")
    p.set_defaults(func=cmd_pubkey)

    p = sub.add_parser("key-id", help="print the id of a public key")
    p.add_argument("public_key")
    p.set_defaults(func=cmd_key_id)

    p = sub.add_parser("sign", help="sign a file, printing the base64 signature")
    p.add_argument("key")
    p.add_argument("file")
    p.set_defaults(func=cmd_sign)

    p = sub.add_parser("verify", help="verify a base64 signature file over a file")
    p.add_argument("public_key")
    p.add_argument("file")
    p.add_argument("signature")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("manifest", help="write a package manifest")
    p.add_argument("--package", required=True, help="tarball file name")
    p.add_argument("--sha256", required=True)
    p.add_argument("--size", required=True, type=int)
    p.add_argument("--version", required=True)
    p.add_argument("--platform-compatible", required=True)
    p.add_argument("--project", default="")
    p.add_argument("--plugins", default="", help="comma-separated: the plugins a fresh install enables")
    p.add_argument(
        "--carried-plugins",
        default=None,
        help="comma-separated: every plugin the package carries; omitted if not given",
    )
    p.add_argument("--converters", default="", help="comma-separated: the bundled converter checkouts")
    p.add_argument("--converter-sources", default="", help="comma-separated name=revision pairs for them")
    p.add_argument("--min-updater-version", required=True, type=int)
    p.add_argument("--agent-version", default=0, type=int, help="the host agent the package ships; 0 for none")
    p.add_argument("--key-id", default="")
    p.add_argument(
        "--successor-key", default="", help="PEM public key of the next signing key, announced by this release"
    )
    p.add_argument("--built-at", default="")
    p.add_argument("--out")
    p.set_defaults(func=cmd_manifest)

    sub.add_parser("version", help="print the platform version").set_defaults(func=cmd_version)
    sub.add_parser("compatible", help="print the compatible range for this version").set_defaults(func=cmd_compatible)

    p = sub.add_parser("vercmp", help="compare two versions: prints -1, 0 or 1")
    p.add_argument("a")
    p.add_argument("b")
    p.set_defaults(func=cmd_vercmp)

    p = sub.add_parser("pin-check", help="check bundled apps.py pins against the platform version")
    p.add_argument("apps", nargs="+")
    p.set_defaults(func=cmd_pin_check)

    p = sub.add_parser("docs-check", help="refuse bundled NinjaAPIs that serve their docs in production")
    p.add_argument("dirs", nargs="+")
    p.set_defaults(func=cmd_docs_check)

    p = sub.add_parser("env-additions", help="validate and merge env-additions files, printing KEY=value")
    p.add_argument("sources", nargs="+")
    p.add_argument("--out")
    p.set_defaults(func=cmd_env_additions)

    p = sub.add_parser("configurable-keys", help="merge configurable-settings.json files into the agent's list")
    p.add_argument("sources", nargs="+")
    p.add_argument("--out")
    p.set_defaults(func=cmd_configurable_keys)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
