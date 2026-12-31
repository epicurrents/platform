"""Management command — populate ``.env`` with generated secrets.

Creates ``.env`` from ``.env.example`` if absent; otherwise updates in
place, filling only keys whose current value is empty (or still equals
the example placeholder).  ``--force`` regenerates every secret regardless
— destructive, no backup is taken.
"""

import os
import secrets
import string
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.core.management.utils import get_random_secret_key
from py_vapid import Vapid01, b64urlencode


def _write_private(path: Path, text: str) -> bool:
    """Write ``text`` to ``path`` readable and writable by its owner only.

    The file holds every secret the deployment has. A new file is created 0600 whatever the umask, and an existing
    one, which ``cp .env.example .env`` leaves at the template's 0644, is narrowed to 0600 before it is rewritten.
    Returns False when the mode could not be narrowed (a file this account can write but does not own).
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as fh:
        # Narrowed before the old contents are cut, so a refusal (a file this account does not own) loses nothing.
        try:
            os.fchmod(fh.fileno(), 0o600)
            narrowed = True
        except PermissionError:
            narrowed = False
        fh.truncate()
        fh.write(text)
    return narrowed


def _random_passphrase(words: int = 5) -> str:
    """Return a random diceware-style passphrase using printable ASCII words."""
    alphabet = string.ascii_lowercase + string.digits
    return "-".join("".join(secrets.choice(alphabet) for _ in range(8)) for _ in range(words))


# Two characters are kept out of every value this command writes. They look
# like one rule in the file and are not the same rule underneath.
#
# ``$`` is the one that corrupts. docker compose interpolates the .env it loads,
# and the copy it hands a container through ``env_file`` goes through the same
# pass, so a ``$`` in a generated secret is read as a variable reference and
# replaced — with nothing, since the name it accidentally forms is unset. The
# container receives a value the file does not contain.
#
# Being mangled *consistently* is not the same as being harmless. db and web
# agree, because both arrive through compose; what breaks is every reader that
# does not. The ADMIN_PASSWORD in the file does not log in. ``psql`` with the
# value from .env is refused. A SECRET_KEY restored from that file invalidates
# every session and password-reset token it previously signed.
#
# Regenerating rather than escaping (``$$``) keeps the file true for all of
# those readers at the cost of a couple of bits of entropy. Escaping would only
# move the discrepancy to whoever reads .env without compose in front of them.
#
# ``#`` is the one that misleads. It opens a comment in the .env format, but
# only where whitespace precedes it — compose hands ``k=ab#cd`` over whole, and
# so does every reader in this repository — so a generated secret, being one
# unbroken token, is never truncated by it. It is excluded for what it costs a
# person instead: .env is the file an operator copies a credential out of by
# eye, and a value that appears to end where it in fact continues is a support
# ticket in a file whose whole purpose is to be transcribed accurately. The
# price is about 0.4 bits of the 146 in a 24-character password.
#
# The line drawn is the destination's own syntax — these are the two characters
# with meaning in a .env file. Nothing here rejects a character merely because
# some shell elsewhere would want it quoted, or the set would not stop growing.
_ENV_FILE_METACHARACTERS = "$#"

# Enough draws that exhausting them is not a thing that happens. Django's
# alphabet carries both characters, so only ~13% of its 50-character keys come
# out clean and the loop needs ~8 draws on average; at this budget the chance of
# giving up is around 1e-61, where the 100 that covered ``$`` alone would now
# leave it near 1e-6.
_GENERATION_ATTEMPTS = 1000


def _env_file_safe(generate):
    """Wrap a secret generator so it cannot return a value carrying a .env metacharacter.

    Applied at the registry rather than inside each generator because the rule
    belongs to the destination — anything written into .env — and not to any one
    source. ``get_random_secret_key`` is Django's, with an alphabet this command
    does not control and which yields a ``$`` about three times in five and a
    ``#`` as often. Drawing again keeps Django authoritative over what a
    SECRET_KEY is; filtering its alphabet here would move that decision into
    this file and leave it to drift.
    """

    def wrapped() -> str:
        for _ in range(_GENERATION_ATTEMPTS):
            value = generate()
            if not any(char in value for char in _ENV_FILE_METACHARACTERS):
                return value
        # A loud failure beats writing a value that will not survive the trip to
        # the container, or one an operator will read the wrong end off.
        raise CommandError(
            f"could not generate a secret free of {_ENV_FILE_METACHARACTERS!r} after {_GENERATION_ATTEMPTS} attempts"
        )

    return wrapped


def _random_password(length: int = 24) -> str:
    # `$` and `#` are absent by construction rather than filtered by
    # _env_file_safe: there is no reason to draw from a character this command
    # would then reject. `%` is absent because the compose files put
    # REDIS_PASSWORD into a redis:// URL as it stands: the client decodes the
    # URL, so `%4a` reaches Redis as `J` and the login is refused.
    alphabet = string.ascii_letters + string.digits + "!@^&*"
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _generate_vapid_keypair() -> tuple[str, str]:
    """Return (public_key, private_key) as URL-safe base64 strings."""
    vapid = Vapid01()
    vapid.generate_keys()
    public_raw = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    private_raw = vapid.private_key.private_numbers().private_value.to_bytes(32, "big")
    return b64urlencode(public_raw), b64urlencode(private_raw)


def _generate_federation_keypair() -> tuple[str, str]:
    """Return (public_key, private_key) as URL-safe base64url strings (Ed25519, 43 chars each)."""
    from federation.auth import generate_keypair

    return generate_keypair()


def _random_hmac_key() -> str:
    """Return 32 random bytes encoded as URL-safe base64 (no padding) — the
    on-disk shape for ACTIVITY_HASH_KEY_V{N} entries in .env."""
    return b64urlencode(secrets.token_bytes(32))


# Keys replaced with a single generated value. DB_PASSWORD is here because the
# database is part of the stack (the compose `db` service is seeded from the
# same value Django connects with), not an external service with a pre-existing
# password — so the platform owns it and generates it like the other secrets.
# Every entry is wrapped so no generated value can carry a character that means
# something in a .env file — see _env_file_safe for what each of the two costs a
# deployment when it slips through.
_UNKEYED_FLOOR = "ACTIVITY_HASH_UNKEYED_THROUGH"

_KEY_REPLACEMENTS: dict[str, callable] = {
    "SECRET_KEY": _env_file_safe(get_random_secret_key),
    "BORG_PASSPHRASE": _env_file_safe(_random_passphrase),
    "ADMIN_PASSWORD": _env_file_safe(_random_password),
    "DB_PASSWORD": _env_file_safe(_random_password),
    "REDIS_PASSWORD": _env_file_safe(_random_password),
    "ACTIVITY_HASH_KEY_V1": _env_file_safe(_random_hmac_key),
    # The dicom plugin's UID-replacement key. Generated on every deployment so
    # enabling the plugin later needs no edit; unused until it is enabled.
    "DICOM_UID_KEY": _env_file_safe(_random_hmac_key),
    # The highest audit row id that may be unkeyed. A deployment init_env creates has ACTIVITY_HASH_KEY_V1 before
    # its first row, so none may be. Filled only in a new .env (see _FRESH_ONLY): an existing deployment may hold
    # unkeyed rows and sets it from audit_unkeyed_floor.
    _UNKEYED_FLOOR: lambda: "0",
    # The keyed-digest key (epicurrents.digests).
    "DIGEST_KEY": _env_file_safe(_random_hmac_key),
}

# Values right for a new deployment only. Writing them into an existing .env, --force included, would assert something
# about history init_env cannot see.
_FRESH_ONLY = frozenset({_UNKEYED_FLOOR})

_VAPID_PUBLIC_KEY = "WEBPUSH_VAPID_PUBLIC_KEY"
_VAPID_PRIVATE_KEY = "WEBPUSH_VAPID_PRIVATE_KEY"
_FED_PUBLIC_KEY = "FEDERATION_PUBLIC_KEY"
_FED_PRIVATE_KEY = "FEDERATION_PRIVATE_KEY"


class Command(BaseCommand):
    help = (
        "Populate a .env file with generated secrets.\n\n"
        "If .env does not exist it is created from .env.example.\n"
        "If .env already exists it is updated IN PLACE — only keys whose "
        "current value is empty are filled in; all other values are left "
        "untouched.  Use --force to regenerate every secret regardless."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--force",
            action="store_true",
            help="Regenerate all secrets even if they are already set.",
        )
        parser.add_argument(
            "--output",
            default=None,
            help="Path to write the .env file (default: <project root>/.env).",
        )

    def handle(self, *args, **options):
        example_path = settings.BASE_DIR / ".env.example"
        output_path = Path(options["output"]) if options["output"] else settings.BASE_DIR / ".env"
        force = options["force"]

        # ── Choose source ─────────────────────────────────────────────────────
        if output_path.exists():
            source_path = output_path
            self.stdout.write(
                f"Updating {output_path} ({'regenerating all secrets' if force else 'filling empty values only'})"
            )
        else:
            if not example_path.exists():
                self.stderr.write(self.style.ERROR(f".env.example not found at {example_path}"))
                return
            source_path = example_path
            self.stdout.write(f"Creating {output_path} from {example_path}")

        lines = source_path.read_text().splitlines(keepends=True)

        # Compose needs a .env before it runs this command, so bootstrap.sh and a distribution's start.sh copy the
        # example there first. A file that still is the example belongs to a deployment that has not started.
        fresh = source_path == example_path or (
            example_path.exists() and output_path.read_bytes() == example_path.read_bytes()
        )

        # ── Load example placeholders for comparison ──────────────────────────
        # When updating an existing .env, a value is treated as "unset" if it
        # is empty OR still equals the placeholder from .env.example (e.g.
        # SECRET_KEY=change-me).  This lets init_env be run before manual edits
        # without clobbering values the operator has already customised.
        example_placeholders: dict[str, str] = {}
        if example_path.exists():
            for line in example_path.read_text().splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, _, v = stripped.partition("=")
                example_placeholders[k.strip()] = v.strip()

        def _needs_fill(key: str, value: str) -> bool:
            """True when the value should be replaced with a generated secret."""
            if force:
                return True
            if not value:
                return True
            # Still matches the example placeholder — operator hasn't edited it yet.
            return value == example_placeholders.get(key, object())

        # ── First pass: collect existing values ───────────────────────────────
        existing: dict[str, str] = {}
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, val = stripped.partition("=")
            existing[key.strip()] = val.strip()

        # ── Decide whether to generate each keypair ───────────────────────────
        # A keypair is regenerated if EITHER key needs filling, so both keys
        # always come from the same underlying material.
        gen_vapid = _needs_fill(_VAPID_PUBLIC_KEY, existing.get(_VAPID_PUBLIC_KEY, "")) or _needs_fill(
            _VAPID_PRIVATE_KEY, existing.get(_VAPID_PRIVATE_KEY, "")
        )
        gen_fed = _needs_fill(_FED_PUBLIC_KEY, existing.get(_FED_PUBLIC_KEY, "")) or _needs_fill(
            _FED_PRIVATE_KEY, existing.get(_FED_PRIVATE_KEY, "")
        )

        vapid_pub, vapid_priv = _generate_vapid_keypair() if gen_vapid else ("", "")
        fed_pub, fed_priv = _generate_federation_keypair() if gen_fed else ("", "")

        # ── Second pass: build output lines ──────────────────────────────────
        generated: list[str] = []
        out_lines: list[str] = []

        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                out_lines.append(line)
                continue

            key, _, value = stripped.partition("=")
            key = key.strip()
            value = value.strip()
            indent = line[: len(line) - len(line.lstrip())]

            # Leave the line untouched if the value is already customised.
            if not _needs_fill(key, value) or (key in _FRESH_ONLY and not fresh):
                out_lines.append(line)
                continue

            if key == _VAPID_PUBLIC_KEY and gen_vapid:
                generated.append(key)
                out_lines.append(f"{indent}{key}={vapid_pub}\n")
            elif key == _VAPID_PRIVATE_KEY and gen_vapid:
                generated.append(key)
                out_lines.append(f"{indent}{key}={vapid_priv}\n")
            elif key == _FED_PUBLIC_KEY and gen_fed:
                generated.append(key)
                out_lines.append(f"{indent}{key}={fed_pub}\n")
            elif key == _FED_PRIVATE_KEY and gen_fed:
                generated.append(key)
                out_lines.append(f"{indent}{key}={fed_priv}\n")
            elif key in _KEY_REPLACEMENTS:
                new_value = _KEY_REPLACEMENTS[key]()
                generated.append(key)
                out_lines.append(f"{indent}{key}={new_value}\n")
            else:
                out_lines.append(line)

        narrowed = _write_private(output_path, "".join(out_lines))

        self.stdout.write(self.style.SUCCESS(f"\nWritten to {output_path}"))
        if not narrowed:
            self.stdout.write(self.style.WARNING(f"Could not make {output_path} private; run: chmod 600 {output_path}"))
        if generated:
            # Names only. A first run is often captured (tee, nohup, CI, the bootstrap script's own log), and the file
            # just written is the one place that is readable by its owner alone.
            self.stdout.write("\nGenerated secrets (the values are in the file above and are not shown):")
            for key in generated:
                self.stdout.write(f"  {key}")
            self.stdout.write(
                "\n"
                + self.style.WARNING(
                    "Keep a copy of the file somewhere safe outside this host: without its BORG_PASSPHRASE no backup "
                    "can be restored. The first sign-in uses the ADMIN_PASSWORD in it."
                )
            )
        else:
            self.stdout.write("\nNo empty secrets found — nothing was generated.")
        self.stdout.write(
            "\n"
            + self.style.WARNING(
                "Review the file and fill in any remaining placeholders "
                "(ALLOWED_HOSTS, email settings, etc.) before starting services."
            )
        )
