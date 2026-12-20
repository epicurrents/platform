"""Delegation capping for object-level access grants.

The granting right (``can_share``) is a delegation, and a delegation must not
amplify: a grant created by anyone but the object's author or a superuser may
confer only rights the grantor actually holds on that object. Without this cap
a share-only grantee could mint write access they do not hold, or — the severe
variant — grant *themselves* a row with ``apply_middleware=False`` and read raw
bytes their own de-identified grant was scoped to withhold.

Every endpoint that creates or deletes ``AccessRight`` rows on an existing
object routes through the helpers here, so the rule has one construction site
(the lesson of the serving-pipeline parity contract). Author-issued grants made
at object creation (e.g. the recordings upload endpoint) are outside this
module's scope: their grantor is the author, whose rights are unrestricted.

Adding an object to a dataset shares it too, with whoever the dataset is
granted to, and the dataset's author is unrestricted on the dataset. So the
membership is held to the same rule at read time rather than at the add:
:func:`standing_delegations` answers, for many objects and their adders at once,
which of them the adder may still share and on what terms, and the dataset
resolvers in ``library/permissions.py`` convey a member only while it holds.

The module also holds two registries a workflow fills: share guards, which
refuse any further sharing of an object the workflow holds, and held grants,
rows the workflow issued and revokes itself, kept off the platform's grant
surfaces. See ``register_share_guard`` and ``register_held_grants``.

Contract tests: ``library/tests/test_grant_capping.py``, and for the
standing delegations ``library/tests/test_membership_sharing.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from ninja.errors import HttpError

from epicurrents.models import AccessRight
from epicurrents.permissions import can_modify_object
from epicurrents.security_log import get_client_ip, log_security_event


@dataclass(frozen=True)
class ConferrableRights:
    """The ceiling of rights one user may confer on one object.

    ``unrestricted`` marks the author / superuser case; every flag below it is
    then irrelevant. ``can_read`` through ``raw_access``
    record what the grantor's own active rows hold; ``raw_access`` marks whether
    their read access includes the raw bytes (some active row with ``can_read=True`` and
    ``apply_middleware=False``), which is what entitles them to confer
    ``apply_middleware=False`` onward. ``share_until`` is the latest expiry
    among the grantor's active ``can_share`` rows — ``None`` means unbounded —
    and caps the expiry of any grant they create.
    """

    unrestricted: bool = False
    can_read: bool = False
    can_write: bool = False
    can_share: bool = False
    raw_access: bool = False
    share_until: datetime | None = None


def conferrable_rights(user: Any, obj: Any) -> ConferrableRights:
    """Resolve the rights *user* may confer on *obj*.

    Authors and superusers are unrestricted. Everyone else is folded over
    their *active* direct rows (user- or group-targeted, unexpired) — expired
    share rows confer nothing.
    Extension-derived read access (dataset membership) never carries
    ``can_share`` and therefore never reaches this fold, which is also why a
    dataset membership conveys only what its adder may share
    (:func:`standing_delegations`): the dataset's own rows say nothing of it.
    """

    if can_modify_object(user=user, obj=obj):
        return ConferrableRights(unrestricted=True, can_read=True, can_write=True, can_share=True, raw_access=True)

    can_read = False
    can_write = False
    can_share = False
    raw_access = False
    share_until: datetime | None = None
    share_unbounded = False
    for row in AccessRight.objects.for_object(obj).for_target(user).active():
        can_read = can_read or row.can_read
        can_write = can_write or row.can_write
        if row.can_read and not row.apply_middleware:
            raw_access = True
        if row.can_share:
            can_share = True
            if row.expires_at is None:
                share_unbounded = True
            elif share_until is None or row.expires_at > share_until:
                share_until = row.expires_at

    return ConferrableRights(
        unrestricted=False,
        can_read=can_read,
        can_write=can_write,
        can_share=can_share,
        raw_access=raw_access,
        share_until=None if share_unbounded else share_until,
    )


def ensure_can_manage_access(user: Any, obj: Any, *, object_label: str, action: str) -> ConferrableRights:
    """Require author / superuser / active share rights on *obj*, or raise 403.

    Returns the resolved :class:`ConferrableRights` so the caller can pass it
    on to :func:`ensure_can_confer` without a second query. ``action`` selects
    the endpoint's established message ("share" for grant creation, "manage
    access for" for listing and revocation).
    """

    rights = conferrable_rights(user, obj)
    if not (rights.unrestricted or rights.can_share):
        raise HttpError(403, f"You do not have permission to {action} this {object_label}")
    return rights


def ensure_can_confer(
    request: Any,
    user: Any,
    obj: Any,
    rights: ConferrableRights,
    *,
    can_read: bool,
    can_write: bool,
    can_share: bool,
    apply_middleware: bool,
    expires_at: datetime | None,
    share_token: bool = False,
) -> None:
    """Refuse a grant that would amplify the grantor's rights.

    Assumes :func:`ensure_can_manage_access` already qualified the caller.
    Share-token rows are refused ``can_write`` / ``can_share`` outright — for
    every grantor, authors included — per the platform invariant that token
    rows never carry them; refusal beats silent downgrade so a miswired client
    finds out. Each amplification refusal is security-logged with identifiers
    only, since a grant exceeding the grantor's rights is what a privilege
    escalation attempt looks like.
    """

    if share_token and (can_write or can_share):
        raise HttpError(400, "Share-token grants cannot carry write or share permissions")

    if rights.unrestricted:
        return

    # Clients are not obliged to send timezone-aware expiries; a naive one is
    # interpreted in the server's current timezone rather than crashing the
    # comparison against the grantor's (aware) share expiry.
    if expires_at is not None and timezone.is_naive(expires_at):
        expires_at = timezone.make_aware(expires_at)

    if can_read and not rights.can_read:
        refused = "can_read"
    elif can_write and not rights.can_write:
        refused = "can_write"
    elif not apply_middleware and not rights.raw_access:
        refused = "apply_middleware"
    elif rights.share_until is not None and (expires_at is None or expires_at > rights.share_until):
        refused = "expires_at"
    else:
        return

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    log_security_event(
        "permission.grant_amplification_refused",
        actor_id=user.pk,
        ip=get_client_ip(request),
        object_type=f"{content_type.app_label}.{content_type.model}",
        object_id=str(obj.pk),
        reason=refused,
    )
    raise HttpError(403, "You cannot confer rights beyond those you hold on this object")


def ensure_can_revoke(
    request: Any,
    user: Any,
    obj: Any,
    right: AccessRight,
    rights: ConferrableRights,
) -> None:
    """Refuse revocation of the author's own access-right row by a delegate.

    A share-holder revoking arbitrary rows is the intended management surface,
    but the author's own row is load-bearing — several read paths resolve the
    author's access through it — so deleting it is a lockout, not management.
    Only the author or a superuser may remove it.
    """

    if rights.unrestricted:
        return
    author_id = getattr(obj, "author_id", None)
    if author_id is not None and right.access_target_id == author_id:
        content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
        log_security_event(
            "permission.author_grant_revoke_refused",
            actor_id=user.pk,
            ip=get_client_ip(request),
            object_type=f"{content_type.app_label}.{content_type.model}",
            object_id=str(obj.pk),
        )
        raise HttpError(403, "Only the author or a superuser may revoke the author's own access right")


# ---------------------------------------------------------------------------
# Standing delegations
# ---------------------------------------------------------------------------
#
# A dataset member is shared by whoever put it in the dataset, for as long as that
# person may share it. The resolvers decide that at read time, for many members and
# their adders at once, so the rule is asked here in a batch form that takes no
# request: a revocation, an expiry or a demotion of the adder reaches every reader
# of the dataset at their next request.


def standing_delegations(content_type: Any, object_ids, grantor_ids) -> dict[tuple[str, int], bool]:
    """The objects each grantor may share onward now, with whether only de-identified, keyed by (object id, grantor id).

    A pair is present when the grantor may share the object: they are its author or a superuser, or they hold an
    active ``can_share`` row on it and an active ``can_read`` row, targeting them or one of their groups. The value is
    the ``apply_middleware`` the grantor reads the object on, which caps what they pass on: ``False`` for an author or
    a superuser, otherwise the terms of the row the direct resolver picks for them (their own user row, then the
    de-identifying group row). Rows only: a grantor's read through a dataset or another extension carries no
    ``can_share`` and conveys nothing onward. Expired rows count for nothing, so the answer is the one for now.

    Four queries whatever the size: the superusers among the grantors, the authors of the objects, the grantors'
    groups and the rows. *object_ids* are of *content_type*; an id the model cannot take is left out.
    """
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    keys = {str(object_id) for object_id in object_ids}
    grantors = {int(grantor_id) for grantor_id in grantor_ids if grantor_id is not None}
    if not keys or not grantors:
        return {}

    user_model = get_user_model()
    superusers = set(user_model._base_manager.filter(pk__in=grantors, is_superuser=True).values_list("pk", flat=True))

    authors: dict[str, int] = {}
    model = content_type.model_class()
    if model is not None and any(field.attname == "author_id" for field in model._meta.concrete_fields):
        valid = keys
        if model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField"):
            valid = {key for key in keys if key.isdigit()}
        if valid:
            for pk, author_id in model._base_manager.filter(pk__in=valid).values_list("pk", "author_id"):
                if author_id is not None:
                    authors[str(pk)] = author_id

    members_of: dict[int, set[int]] = {}
    for user_id, group_id in user_model.groups.through.objects.filter(user_id__in=grantors).values_list(
        "user_id", "group_id"
    ):
        members_of.setdefault(group_id, set()).add(user_id)

    target_filter = Q(access_target_id__in=grantors)
    if members_of:
        target_filter |= Q(access_target_group_id__in=list(members_of))
    rows = (
        AccessRight.objects.active()
        .filter(content_type=content_type, object_id__in=keys)
        .filter(target_filter)
        .values_list(
            "object_id", "access_target_id", "access_target_group_id", "can_read", "can_share", "apply_middleware"
        )
    )
    # Per (object, grantor): whether a share row reaches them, their own read row's terms, and their group read rows'.
    shares: set[tuple[str, int]] = set()
    own_read: dict[tuple[str, int], bool] = {}
    group_read: dict[tuple[str, int], bool] = {}
    for object_id, target_id, group_id, can_read, can_share, apply_middleware in rows:
        reached = {target_id} if target_id in grantors else members_of.get(group_id, set())
        for grantor in reached:
            pair = (str(object_id), grantor)
            if can_share:
                shares.add(pair)
            if not can_read:
                continue
            if target_id is not None:
                own_read[pair] = apply_middleware
            else:
                # Among group rows the de-identifying one wins, as in the direct resolver.
                group_read[pair] = group_read.get(pair, False) or apply_middleware

    found: dict[tuple[str, int], bool] = {}
    for key in keys:
        for grantor in grantors:
            pair = (key, grantor)
            if grantor in superusers or authors.get(key) == grantor:
                found[pair] = False
            elif pair in shares and (pair in own_read or pair in group_read):
                found[pair] = own_read[pair] if pair in own_read else group_read[pair]
    return found


def may_share_onward(user: Any, obj: Any) -> bool:
    """Whether *user* may share *obj* onward now: the per-object form of :func:`standing_delegations`."""
    user_id = getattr(user, "pk", None)
    if user_id is None or not getattr(user, "is_authenticated", False) or getattr(obj, "pk", None) is None:
        return False
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return (str(obj.pk), user_id) in standing_delegations(content_type, [obj.pk], [user_id])


def share_refused_ids(content_type: Any, object_ids) -> set[str]:
    """The ids among *object_ids*, of *content_type*, that a registered share guard holds now.

    The batch form of :func:`share_refusal` for the read-time dataset resolvers. No query when no guard is registered
    for the model, which is the platform's own case; otherwise the objects are loaded and each guard asked of each.
    """
    label = f"{content_type.app_label}.{content_type.model}"
    if not _SHARE_GUARDS.get(label):
        return set()
    model = content_type.model_class()
    keys = {str(object_id) for object_id in object_ids}
    if model is None or not keys:
        return set()
    if model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField"):
        keys = {key for key in keys if key.isdigit()}
    return {str(obj.pk) for obj in model._base_manager.filter(pk__in=keys) if share_refusal(obj)}


# ---------------------------------------------------------------------------
# Share guards and held grants
# ---------------------------------------------------------------------------
#
# Two registries a workflow fills from its ``AppConfig.ready()``. A share guard
# says an object may not be shared any further for as long as the workflow
# holds it: no new grant, no share token, no dataset membership, whoever asks.
# A held grant is a row the workflow issued and revokes itself, so the
# platform's grant surfaces neither list it nor let anyone touch it; what the
# row would tell the object's author (the grantee's username) is the
# workflow's to withhold.

_SHARE_GUARDS: dict[str, list] = {}
_HELD_GRANT_SOURCES: list = []


def _model_label(obj: Any) -> str:
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return f"{content_type.app_label}.{content_type.model}"


def register_share_guard(model_label: str, guard) -> None:
    """Register ``guard(obj) -> str | None`` for ``model_label`` (``"app.model"``).

    The guard returns the reason *obj* may not be shared onward, or ``None``. Every
    endpoint that creates a grant on an existing object, or adds it to a dataset,
    calls :func:`share_refusal` first. Several guards per model are consulted in
    registration order; the first reason wins.
    """
    _SHARE_GUARDS.setdefault(model_label, []).append(guard)


def share_refusal(obj: Any) -> str | None:
    """Why *obj* may not be shared onward right now, or ``None`` when it may."""
    for guard in _SHARE_GUARDS.get(_model_label(obj), ()):
        reason = guard(obj)
        if reason:
            return reason
    return None


def register_held_grants(source) -> None:
    """Register ``source(rights) -> set[int]``: the ids among *rights* that a workflow holds.

    Called with the rows a grant listing is about to serve, or the one row a
    management endpoint is about to touch; a held id is left out of the listing
    and answers 404 to assessment and revocation, since the workflow revokes it
    itself when its own state says so.
    """
    _HELD_GRANT_SOURCES.append(source)


def held_grant_ids(rights) -> set[int]:
    """The ids among *rights* that some registered workflow holds."""
    rows = list(rights)
    held: set[int] = set()
    for source in _HELD_GRANT_SOURCES:
        held |= set(source(rows))
    return held
