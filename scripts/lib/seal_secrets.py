#!/usr/bin/env python3
"""Seal a site's login, mail and backup-monitor settings into a file only that site can open.

Run where packages are signed, never on a deployment. The file is encrypted to a
key whose private half only root on the site's host can read, and signed with the
release key, so it can travel by ordinary mail: whoever reads it on the way learns
which settings it changes and nothing of their values, and nobody without the
release key can make one the site accepts. The site's operator applies it with
``epicurrents-updater.sh apply-secrets``; the format is described in
``scripts/updater/README.md``.

``trust`` stores a site's public key. One downloaded from the site's own
Maintenance tab is taken as it is, since HTTPS and the sign-in say which site it came
from; one that came any other way is compared with the fingerprint the operator reads
out over the telephone. That is what stands between the secrets and a key somebody
swapped on the way, so ``seal`` uses stored keys only.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import release_sign

FORMAT = "epicurrents-sealed-secrets"
PREFIX = b"epicurrents sealed secrets v1\n"
PROTOCOL = 1
#: How much of the fingerprint two people compare: 128 bits, in groups of four.
FINGERPRINT_HEX = 32
#: What one RSA-4096 block holds under OAEP with SHA-256.
VALUE_BYTES = 446
SMTP = "django.core.mail.backends.smtp.EmailBackend"
CONSOLE = "django.core.mail.backends.console.EmailBackend"

#: The settings a sealed file may set. The host agent holds the same table as
#: ``SEALABLE_KEYS`` and decides by its own; a test keeps the two equal. A secret
#: is never shown, here or on the host. The others are, because a mail server or
#: a tenant decides where mail goes and who signs in, and somebody should look.
SEALABLE: dict[str, dict] = {
    "BORG_MONITOR_URL": {"kind": "url", "secret": True},
    "EMAIL_BACKEND": {"kind": "choice", "secret": False, "choices": [SMTP, CONSOLE]},
    "EMAIL_FROM": {"kind": "email", "secret": False},
    "EMAIL_HOST": {"kind": "hostname", "secret": False},
    "EMAIL_HOST_PASSWORD": {"kind": "token", "secret": True},
    "EMAIL_HOST_USER": {"kind": "token", "secret": False},
    "EMAIL_PORT": {"kind": "integer", "secret": False, "min": 1, "max": 65535},
    "EMAIL_TIMEOUT": {"kind": "integer", "secret": False, "min": 1, "max": 300},
    "EMAIL_USE_SSL": {"kind": "boolean", "secret": False},
    "EMAIL_USE_TLS": {"kind": "boolean", "secret": False},
    "OIDC_AUTO_CREATE_USERS": {"kind": "boolean", "secret": False},
    "OIDC_ENABLED": {"kind": "boolean", "secret": False},
    "OIDC_ENTRA_ALLOWED_DOMAINS": {"kind": "hostname_list", "secret": False},
    "OIDC_ENTRA_CLIENT_ID": {"kind": "token", "secret": False},
    "OIDC_ENTRA_CLIENT_SECRET": {"kind": "token", "secret": True},
    "OIDC_ENTRA_TENANT_ID": {"kind": "token", "secret": False},
    "OIDC_LINK_BY_VERIFIED_EMAIL": {"kind": "boolean", "secret": False},
    "OIDC_REDIRECT_URI": {"kind": "url", "secret": False},
}


def _load_site_key(path: Path):
    """The RSA public key in ``path`` and its full fingerprint."""
    release_sign._crypto()
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

    try:
        key = serialization.load_pem_public_key(path.read_bytes())
    except (OSError, ValueError) as exc:
        sys.exit(f"{path} cannot be read as a public key ({type(exc).__name__}).")
    if not isinstance(key, RSAPublicKey) or key.key_size != 4096:
        sys.exit(f"{path} is not a site key: that is an RSA key of 4096 bits, made by secrets-key on the host.")
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, hashlib.sha256(der).hexdigest()


def _sites_dir(args: argparse.Namespace) -> Path:
    return Path(args.sites).expanduser()


def _site_path(args: argparse.Namespace) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args.site):
        sys.exit("A site's name is letters, digits, '.', '-' and '_'.")
    return _sites_dir(args) / f"{args.site}.pub"


def value_problem(key: str, value: str) -> str | None:
    """Why ``value`` cannot be sealed for ``key``, by the rules the host applies, or ``None``; never quotes it."""
    configuration = release_sign._configuration_module()
    spec = SEALABLE[key]
    setting = configuration.Setting(
        key=key,
        kind=spec["kind"],
        group="Sealed",
        label=key,
        description=key,
        secret=spec["secret"],
        minimum=spec.get("min"),
        maximum=spec.get("max"),
        choices=tuple(spec.get("choices", ())),
    )
    problem = configuration.value_problem(setting, value)
    if problem is None and len(value.encode()) > VALUE_BYTES:
        problem = f"the value is longer than {VALUE_BYTES} bytes"
    return problem


def seal(site_key, site: str, release_key, values: dict[str, str], *, issued_at: int, expires_at: int) -> str:
    """The text of a sealed file that sets ``values`` at the site whose key has the fingerprint ``site``."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    body = json.dumps(
        {
            "protocol": PROTOCOL,
            "site": site,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "values": {
                key: base64.b64encode(site_key.encrypt(value.encode(), oaep)).decode() for key, value in values.items()
            },
        },
        sort_keys=True,
    ).encode()
    document = {
        "format": FORMAT,
        "body": base64.b64encode(body).decode(),
        "signature": base64.b64encode(release_key.sign(PREFIX + body)).decode(),
    }
    return json.dumps(document, indent=2) + "\n"


def cmd_trust(args: argparse.Namespace) -> None:
    """Store a site's public key: as downloaded from the site, or once the typed fingerprint matches it."""
    target = _site_path(args)
    source = Path(args.public_key)
    _, fingerprint = _load_site_key(source)
    if not args.downloaded:
        print("Ask the site's operator, over the telephone, for the fingerprint secrets-key printed on their host.")
        typed = re.sub(r"[^0-9a-f]", "", input("Fingerprint they read out: ").lower())
        if typed != fingerprint[:FINGERPRINT_HEX]:
            sys.exit(
                "That is not this key's fingerprint. Nothing was stored. If it was typed as read out, "
                "the key was replaced on its way here: do not use it."
            )
    if target.is_file() and _load_site_key(target)[1] != fingerprint:
        print(
            f"This replaces another key stored for {args.site}. A site's key changes only with secrets-key --replace."
        )
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_bytes(source.read_bytes())
    print(f"Stored as {target}")


def cmd_seal(args: argparse.Namespace) -> None:
    """Ask for each setting's value and write the sealed file."""
    path = _site_path(args)
    if not path.is_file():
        sys.exit(f"No key is stored for {args.site}. Run: seal_secrets.py trust {args.site} PUBLIC_KEY_FILE")
    site_key, site = _load_site_key(path)
    release_key = release_sign._load_private(Path(args.key).expanduser())
    values: dict[str, str] = {}
    for argument in args.settings:
        key, given, value = argument.partition("=")
        if key not in SEALABLE:
            sys.exit(f"{key} cannot be sealed. These can: {', '.join(SEALABLE)}")
        if key in values:
            sys.exit(f"{key} is named twice.")
        secret = SEALABLE[key]["secret"]
        if given and secret:
            sys.exit(f"{key} is secret and would stay in the shell's history. Name it without a value to be asked.")
        if not given:
            value = getpass.getpass(f"{key} (not shown): ") if secret else input(f"{key}: ")
        problem = value_problem(key, value)
        if problem:
            sys.exit(f"{key}: {problem}")
        if secret:
            print(f"{key}: {len(value)} characters read")
        values[key] = value
    issued_at = int(time.time())
    text = seal(site_key, site, release_key, values, issued_at=issued_at, expires_at=issued_at + args.days * 86400)
    out = Path(args.out or f"{args.site}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime(issued_at))}.sealed")
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        sys.exit(f"{out} exists; name another file with --out.")
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(text)
    print(f"Wrote {out} for {args.site}: {', '.join(values)}. It can be sent by mail and works for {args.days} days.")
    print("The operator applies it with:")
    print(f"  sudo /usr/local/lib/epicurrents-updater/epicurrents-updater.sh apply-secrets {out.name}")
    print("Revoke the old credential only after they report that the new one works.")


def _days(text: str) -> int:
    days = int(text)
    if not 1 <= days <= 90:
        raise argparse.ArgumentTypeError("from 1 to 90")
    return days


def main(argv: list[str] | None = None) -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", maxsplit=1)[0])
    parser.add_argument("--sites", default="~/.epicurrents/sites", help="where trusted site keys are kept")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("trust", help="store a site's public key")
    p.add_argument("site", help="a name of your own for the site")
    p.add_argument("public_key", help="the file downloaded from the site, or sent by its operator")
    p.add_argument(
        "--downloaded",
        action="store_true",
        help="you downloaded the file yourself from the site's Maintenance tab; no fingerprint is asked for",
    )
    p.set_defaults(func=cmd_trust)

    p = sub.add_parser("seal", help="make a sealed file for a site")
    p.add_argument("site")
    p.add_argument("settings", nargs="+", metavar="KEY[=VALUE]", help="a setting; a secret is always asked for")
    p.add_argument("--key", default="~/.epicurrents/release.key", help="the release signing key")
    p.add_argument("--days", type=_days, default=14, help="how long the file can be applied, 14 by default")
    p.add_argument("--out")
    p.set_defaults(func=cmd_seal)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
