"""List the active access rights that the delegation cap would refuse today, so an operator can review them.

The cap (``epicurrents.granting``) is asked when a grant is created or renewed, never of the rows already stored, so
a row written before the upgrade that introduced it, or one whose giver has since lost their own rights, stays live.
Each active row given by someone who is neither the object's author nor a superuser is checked again, and rows the
federation surface no longer writes are listed whoever gave them. A row is listed with each reason that applies:

``beyond_giver:<field>``
    The giver's own rows do not cover it: ``can_read``, ``can_write``, ``can_annotate``, ``apply_middleware``
    (raw given by a de-identified giver, finding S-H6) or ``expires_at`` (it outlives the rows it rests on).
``giver_may_not_share``
    The giver no longer holds a standing ``can_share`` row on the object. The row conveys nothing while that holds
    (``epicurrents.permissions.settle_rows``) and comes back if the giver is given the right again; the object's
    author may revoke it for good.
``federated_write_or_share``
    A federated row carrying ``can_write`` or ``can_share``, which no route honours and none writes any more.
``untrusted_peer``
    A federated row on a peer that is not trusted: nothing is served to it now, and it goes live if the peer is trusted.

Each line names the row by id, the object by type and public hash where the model has one (its primary key
otherwise), the giver by account id and the target by kind. No one is named. Reads only; nothing is revoked, and the
run is recorded as an ``Activity`` row with the counts. The check reads the giver's rows once per listed row, which is
an operator's one-off cost, not a request's.

Usage::

    python manage.py overcap_grants
    python manage.py overcap_grants --format json
"""

from __future__ import annotations

import json

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.models import AccessRight
from epicurrents.permissions import is_integer_key


def overcap_rows() -> list[dict]:
    """Every active access right the cap would refuse today, as a row of the report."""
    from epicurrents.granting import confer_refusal, conferrable_rights

    rights = list(
        AccessRight.objects.active().select_related("access_giver", "federated_peer").order_by("content_type_id", "pk")
    )
    keys_of: dict[int, set[str]] = {}
    for right in rights:
        keys_of.setdefault(right.content_type_id, set()).add(str(right.object_id))
    objects: dict[tuple[int, str], object] = {}
    public: dict[int, dict[str, str]] = {}
    for content_type_id, keys in keys_of.items():
        content_type = ContentType.objects.get_for_id(content_type_id)
        public[content_type_id] = _public_ids(content_type, keys)
        model = content_type.model_class()
        if model is None:
            continue
        numeric = model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField")
        wanted = {key for key in keys if is_integer_key(key)} if numeric else keys
        for obj in model._base_manager.filter(pk__in=wanted):
            objects[(content_type_id, str(obj.pk))] = obj

    rows = []
    for right in rights:
        reasons = []
        if right.federated_peer_id is not None:
            if right.can_write or right.can_share:
                reasons.append("federated_write_or_share")
            if not right.federated_peer.is_trusted:
                reasons.append("untrusted_peer")
        obj = objects.get((right.content_type_id, str(right.object_id)))
        giver = right.access_giver
        if obj is not None and giver is not None:
            held = conferrable_rights(giver, obj)
            if not held.unrestricted:
                if not held.can_share:
                    reasons.append("giver_may_not_share")
                refused = confer_refusal(
                    held,
                    can_read=right.can_read,
                    can_write=right.can_write,
                    can_annotate=right.can_annotate,
                    apply_middleware=right.apply_middleware,
                    expires_at=right.expires_at,
                )
                if refused is not None:
                    reasons.append(f"beyond_giver:{refused}")
        if not reasons:
            continue
        content_type = ContentType.objects.get_for_id(right.content_type_id)
        rows.append(
            {
                "right": right.pk,
                "object_type": f"{content_type.app_label}.{content_type.model}",
                "object": public[right.content_type_id].get(str(right.object_id), str(right.object_id)),
                "given_by": right.access_giver_id,
                "target": _target_kind(right),
                "reasons": reasons,
            }
        )
    return rows


def _public_ids(content_type: ContentType, object_ids: set[str]) -> dict[str, str]:
    """The public identifier of each of *object_ids*, for a model that has one: its ``object_hash``, or for a
    recording and a media file its stored name's stem."""
    model = content_type.model_class()
    if model is None:
        return {}
    field_names = {field.name for field in model._meta.concrete_fields}
    keys = [key for key in object_ids if is_integer_key(key)]
    if "object_hash" in field_names:
        return {
            str(pk): value for pk, value in model._base_manager.filter(pk__in=keys).values_list("pk", "object_hash")
        }
    if "stored_name" in field_names:
        rows = model._base_manager.filter(pk__in=keys).values_list("pk", "stored_name")
        return {str(pk): stored_name.split(".", 1)[0] for pk, stored_name in rows}
    return {}


def _target_kind(right: AccessRight) -> str:
    """Whom *right* reaches, by kind only."""
    if right.federated_peer_id is not None:
        return "peer" if right.remote_user_id else "peer (any user)"
    if right.public_share_token:
        return "share token"
    if right.access_target_group_id is not None:
        return "group"
    return "user"


class Command(BaseCommand):
    """List the active access rights the delegation cap would refuse today."""

    help = "List active access rights beyond what their giver may confer today, and federated rows no route writes"

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def handle(self, *args, **options):
        with with_system_activity(
            "epicurrents.access_rights.overcap_report",
            interface=Activity.Interface.COMMAND,
            metadata={"format": options["format"]},
        ) as activity:
            rows = overcap_rows()
            if activity is not None:
                activity.metadata.update({"right_count": len(rows)})
                activity.save(update_fields=["metadata"])
        if options["format"] == "json":
            self.stdout.write(json.dumps(rows, indent=2))
            return
        if not rows:
            self.stdout.write("Every active access right is within what its giver may confer.")
            return
        self.stdout.write(f"{'right':>8} {'object type':<24} {'object':<34} {'given by':>8} {'target':<16} reasons")
        for row in rows:
            giver = "-" if row["given_by"] is None else str(row["given_by"])
            self.stdout.write(
                f"{row['right']:>8} {row['object_type']:<24} {row['object']:<34} {giver:>8} {row['target']:<16} "
                + ", ".join(row["reasons"])
            )
        self.stdout.write(
            f"{len(rows)} access rights need a look. Nothing was revoked: the object's author, the giver or a "
            "superuser revokes what should not stand."
        )
