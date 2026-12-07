"""Generate the Ed25519 key that signs audit-chain anchors.

Prints the private key alone on stdout, so it can be redirected straight into the file the anchoring overlay mounts
into the celery container, and the public key and its id on stderr, for the evidence host's ``ANCHOR_PUBLIC_KEY``.
Writes nothing itself: the shell's redirect decides where the secret goes. See examples/evidence-host/README.md.
"""

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from django.core.management.base import BaseCommand

from activity import anchoring


class Command(BaseCommand):
    help = "Print a new anchor signing key on stdout and its public half on stderr."

    def handle(self, *args, **options):
        key = Ed25519PrivateKey.generate()
        self.stdout.write(anchoring._b64encode(key.private_bytes_raw()))
        self.stderr.write(f"ANCHOR_PUBLIC_KEY={anchoring.public_key_text(key.public_key())}")
        self.stderr.write(f"key id {anchoring.key_id(key.public_key())}")
