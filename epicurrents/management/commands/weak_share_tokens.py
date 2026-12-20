"""List the active share tokens shorter than a generated one, so their owners can replace them.

Share tokens were typed by whoever made the grant until generation was enforced (``epicurrents.share_tokens``): a
typed token is short enough to guess, and a guessed token reads its object with no account (findings 2d-03, 2a-10).
Generated tokens are :data:`~epicurrents.share_tokens.GENERATED_TOKEN_LENGTH` characters; every active token row
shorter than that was typed, and is listed.

Each line names the row by id, the object by type and public hash where the model has one, the giver by account id,
the token's length and whether it reads raw. The token's value is never printed: the report is one more place it
would be copied to. Reads only; nothing is revoked, and the run is recorded as an ``Activity`` row with the count. A
listed link keeps working until its object's author, its giver or a superuser revokes it and makes a new one, which
also changes the link everyone it was sent to holds.

Usage::

    python manage.py weak_share_tokens
    python manage.py weak_share_tokens --format json
"""

from __future__ import annotations

import json

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db.models.functions import Length

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.management.commands.overcap_grants import _public_ids
from epicurrents.models import AccessRight
from epicurrents.share_tokens import GENERATED_TOKEN_LENGTH


def weak_token_rows() -> list[dict]:
    """Every active share-token row whose token is shorter than a generated one, as a row of the report."""
    rights = list(
        AccessRight.objects.active()
        .filter(public_share_token__isnull=False)
        .annotate(token_length=Length("public_share_token"))
        .filter(token_length__lt=GENERATED_TOKEN_LENGTH)
        .order_by("content_type_id", "pk")
    )
    keys_of: dict[int, set[str]] = {}
    for right in rights:
        keys_of.setdefault(right.content_type_id, set()).add(str(right.object_id))
    public = {
        content_type_id: _public_ids(ContentType.objects.get_for_id(content_type_id), keys)
        for content_type_id, keys in keys_of.items()
    }
    rows = []
    for right in rights:
        content_type = ContentType.objects.get_for_id(right.content_type_id)
        rows.append(
            {
                "right": right.pk,
                "object_type": f"{content_type.app_label}.{content_type.model}",
                "object": public[right.content_type_id].get(str(right.object_id), str(right.object_id)),
                "given_by": right.access_giver_id,
                "token_length": right.token_length,
                "raw": not right.apply_middleware,
            }
        )
    return rows


class Command(BaseCommand):
    """List the active share tokens that were typed rather than generated."""

    help = "List active share tokens shorter than a generated one, which were typed and may be guessable"

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def handle(self, *args, **options):
        with with_system_activity(
            "epicurrents.access_rights.weak_token_report",
            interface=Activity.Interface.COMMAND,
            metadata={"format": options["format"]},
        ) as activity:
            rows = weak_token_rows()
            if activity is not None:
                activity.metadata.update({"right_count": len(rows)})
                activity.save(update_fields=["metadata"])
        if options["format"] == "json":
            self.stdout.write(json.dumps(rows, indent=2))
            return
        if not rows:
            self.stdout.write("Every active share token was generated.")
            return
        self.stdout.write(f"{'right':>8} {'object type':<24} {'object':<34} {'given by':>8} {'length':>6} terms")
        for row in rows:
            giver = "-" if row["given_by"] is None else str(row["given_by"])
            terms = "raw" if row["raw"] else "de-identified"
            self.stdout.write(
                f"{row['right']:>8} {row['object_type']:<24} {row['object']:<34} {giver:>8} {row['token_length']:>6} "
                + terms
            )
        self.stdout.write(
            f"{len(rows)} share tokens were typed and may be guessable. Nothing was revoked: revoke each and create a "
            "new link, which changes the link for everyone it was sent to."
        )
