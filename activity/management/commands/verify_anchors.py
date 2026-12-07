"""Check an export of the anchor receiver against the audit chain as it stands.

The auditor's half of chain-head anchoring. The live comparison trusts the application host to report what its chain
holds; an attacker who changed that reporting can keep it quiet, but cannot change what the receiver stored. Run this
against ``GET /anchors/export`` from the evidence host, ideally on a database restored somewhere the attacker never
reached, and every head the chain no longer agrees with is reported. Exits non-zero on any mismatch or bad signature.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from activity import anchoring


class Command(BaseCommand):
    help = "Check every head in an anchor receiver export against the audit chain; non-zero exit on any mismatch."

    def add_arguments(self, parser):
        parser.add_argument("export", help="The receiver's export: one stored line per bundle (JSON Lines).")
        parser.add_argument(
            "--public-key",
            default="",
            help="The anchoring public key (URL-safe base64). Default: derived from ACTIVITY_ANCHOR_KEY_FILE.",
        )

    def _public_key(self, text: str):
        if text:
            try:
                return anchoring.load_public_key_text(text)
            except ValueError:
                raise CommandError("--public-key is not an Ed25519 public key") from None
        try:
            return anchoring.load_signing_key(settings.ACTIVITY_ANCHOR_KEY_FILE).public_key()
        except anchoring.AnchorError:
            self.stderr.write("No public key given and no signing key readable: signatures are not checked.")
            return None

    def handle(self, *args, **options):
        public_key = self._public_key(options["public_key"])
        try:
            with open(options["export"], encoding="utf-8") as handle:
                report = anchoring.verify_export(handle, public_key=public_key)
        except OSError as error:
            raise CommandError(f"Cannot read {options['export']}: {error.strerror}") from None

        for entry in report["mismatches"]:
            self.stdout.write(f"{entry['kind']}: {entry['content_type']} at sequence {entry['anchored_sequence_no']}")
        summary = (
            f"{report['anchors']} anchored head(s) checked, {len(report['mismatches'])} mismatch(es), "
            f"{report['bad_signatures']} bad signature(s), {report['unreadable']} unreadable line(s)."
        )
        if report["mismatches"] or report["bad_signatures"]:
            raise CommandError(summary)
        self.stdout.write(summary)
