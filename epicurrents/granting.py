"""Delegation capping for object-level access grants.

The granting right (``can_share``) is a delegation, and a delegation must not
amplify: a grant created by anyone but the object's author or a superuser may
confer only rights the grantor actually holds on that object. Without this cap
a share-only grantee could mint write access they do not hold, or — the severe
variant — grant *themselves* a row with ``apply_middleware=False`` and read raw
bytes their own de-identified grant was scoped to withhold.

Every endpoint that creates or deletes ``AccessRight`` rows on an existing
object routes through the helpers here, so the rule has one construction site
(the lesson of the serving-pipeline parity contract). The federation service
and its management command have no request, so they ask the request-free core,
:func:`confer_refusal`, and map its answer themselves. The cap is the terms the
grantor is served, as the read resolver picks them, not a fold over every row
that reaches them, and a conferred expiry is bounded by every row the grant
rests on. Author-issued grants made at object creation (e.g. the recordings
upload endpoint) are outside this module's scope: their grantor is the author,
whose rights are unrestricted.

Adding an object to a dataset shares it too, with whoever the dataset is
granted to, and the dataset's author is unrestricted on the dataset. So the
membership is held to the same rule at read time rather than at the add:
:func:`standing_delegations` answers, for many objects and their adders at once,
which of them the adder may still share and on what terms, and the dataset
resolvers in ``library/permissions.py`` convey a member only while it holds.

Code that writes a grant itself, a project's workflow, calls :func:`give_access`:
it applies the same cap and raises :class:`GrantRefused` where a row written
directly would convey nothing or less than it says.

A grant outlives nothing it rests on: a row given by a delegate stands only
while the delegate may still share the object, decided at read time
(``epicurrents.permissions.settle_rows``), so :func:`conferrable_rights` and
:func:`standing_delegations` count the rows that stand, on what they convey
now, and a delegate whose right lapsed confers nothing.

The module also holds two registries a workflow fills: share guards, which
refuse any further sharing of an object the workflow holds, and held grants,
rows the workflow issued and revokes itself, kept off the platform's grant
surfaces. See ``register_share_guard`` and ``register_held_grants``.

Contract tests: ``library/tests/test_grant_capping.py``, for peers
``federation/tests/test_grant_capping.py``, for grants written by code
``epicurrents/tests/test_give_access.py``, for the standing delegations
``library/tests/test_membership_sharing.py``, and for delegated rows lapsing
with their giver ``epicurrents/tests/test_delegated_grant_lapse.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils import timezone
from ninja.errors import HttpError

from epicurrents.models import AccessRight
from epicurrents.permissions import (
    CURRENT_ROWS,
    ROW_FIELDS,
    RowView,
    _authors_of,
    _groups_reaching,
    can_modify_object,
    is_integer_key,
    object_authors,
    reads_raw_without_rows,
    settle_rows,
    terms_by_rows,
)
from epicurrents.security_log import get_client_ip, log_security_event


@dataclass(frozen=True)
class ConferrableRights:
    """The ceiling of rights one user may confer on one object.

    ``unrestricted`` marks the author / superuser case; every flag below it is then irrelevant. ``can_read``,
    ``can_write``, ``can_share`` and ``can_annotate`` say whether some active row targeting the grantor or one of their
    groups holds the flag. ``can_annotate`` does not follow from ``can_write``, though a writer may annotate: write on a
    dataset reaches none of its members, where the right to annotate reaches them all. ``raw_access`` is whether the
    grantor is served the object raw: the terms of the row the direct resolver picks for them (their own user row, else
    the de-identifying group row), not whether some row somewhere is raw. Only that entitles them to confer
    ``apply_middleware=False`` onward.

    The ``*_until`` fields bound the expiry of what they confer, ``None`` meaning unbounded: ``share_until`` is the
    latest expiry among their ``can_share`` rows and bounds every grant they make; ``read_until``,
    ``write_until`` and ``annotate_until`` the latest among their rows with that flag, bounding a grant that confers
    it; ``raw_until`` the expiry of the rows their raw terms rest on, bounding a conferred raw grant. A grant
    outliving the rows it was derived from would keep a right the grantor no longer has.
    """

    unrestricted: bool = False
    can_read: bool = False
    can_write: bool = False
    can_share: bool = False
    can_annotate: bool = False
    raw_access: bool = False
    share_until: datetime | None = None
    read_until: datetime | None = None
    write_until: datetime | None = None
    annotate_until: datetime | None = None
    raw_until: datetime | None = None


class _Latest:
    """The latest expiry among some rows, where a row with no expiry makes it unbounded."""

    def __init__(self) -> None:
        self.found = False
        self.unbounded = False
        self.latest: datetime | None = None

    def add(self, expires_at: datetime | None) -> None:
        self.found = True
        if expires_at is None:
            self.unbounded = True
        elif self.latest is None or expires_at > self.latest:
            self.latest = expires_at

    @property
    def until(self) -> datetime | None:
        return None if self.unbounded else self.latest


def conferrable_rights(user: Any, obj: Any) -> ConferrableRights:
    """Resolve the rights *user* may confer on *obj*.

    Authors and superusers are unrestricted. Everyone else is resolved from their *active* direct rows (user- or
    group-targeted, unexpired) that stand, on what each conveys now (``epicurrents.permissions.settle_rows``); expired
    rows, and rows whose giver may no longer share the object, confer nothing. Whether they may confer raw access is decided as the
    direct resolver decides what they are served (``get_read_access_result``, step 3): their own user row wins
    outright, and among group rows a de-identifying one wins. A sharer whose own row is de-identified reads
    de-identified, and confers de-identified, whatever a group of theirs holds.

    Extension-derived read access (dataset membership) never carries ``can_share`` and therefore never reaches this
    resolution, which is also why a dataset membership conveys only what its adder may share
    (:func:`standing_delegations`): the dataset's own rows say nothing of it.
    """

    if can_modify_object(user=user, obj=obj):
        return ConferrableRights(
            unrestricted=True, can_read=True, can_write=True, can_share=True, can_annotate=True, raw_access=True
        )

    share, read, write, annotate = _Latest(), _Latest(), _Latest(), _Latest()
    own_read: tuple[bool, datetime | None] | None = None
    group_raw, group_deidentified = _Latest(), False
    rows = list(AccessRight.objects.for_object(obj).for_target(user).active().values(*ROW_FIELDS, "expires_at"))
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    # Only the rows that stand count, on what they convey now: a row from a delegate who may no longer share the
    # object gives nothing to confer onward (epicurrents.permissions.settle_rows).
    effects = settle_rows(content_type, rows, authors=_authors_of(obj))
    for row in rows:
        effect = effects.get(row["pk"])
        if effect is None:
            continue
        expires_at = row["expires_at"]
        if effect.can_share:
            share.add(expires_at)
        if effect.can_write:
            write.add(expires_at)
        if effect.can_annotate:
            annotate.add(expires_at)
        if not effect.can_read:
            continue
        read.add(expires_at)
        if row["access_target_id"] is not None:
            own_read = (effect.apply_middleware, expires_at)
        elif effect.apply_middleware:
            group_deidentified = True
        else:
            group_raw.add(expires_at)

    raw_until: datetime | None = None
    if own_read is not None:
        raw_access = not own_read[0]
        raw_until = own_read[1]
    else:
        raw_access = group_raw.found and not group_deidentified
        raw_until = group_raw.until

    return ConferrableRights(
        unrestricted=False,
        can_read=read.found,
        can_write=write.found,
        can_share=share.found,
        can_annotate=annotate.found,
        raw_access=raw_access,
        share_until=share.until,
        read_until=read.until,
        write_until=write.until,
        annotate_until=annotate.until,
        raw_until=raw_until if raw_access else None,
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


def aware_expiry(expires_at: datetime | None) -> datetime | None:
    """*expires_at* with a time zone, the server's where the client sent none; ``None`` stays ``None``.

    A time at the edge of the calendar has no counterpart in UTC, which is what is stored, and raises ``ValueError``.
    """
    if expires_at is None:
        return None
    try:
        if timezone.is_naive(expires_at):
            expires_at = timezone.make_aware(expires_at)
        expires_at.astimezone(UTC)
    except OverflowError as error:
        raise ValueError("The expiry is out of range.") from error
    return expires_at


def expiry_or_400(expires_at: datetime | None) -> datetime | None:
    """:func:`aware_expiry` for an endpoint: an expiry that cannot be stored answers 400."""
    try:
        return aware_expiry(expires_at)
    except ValueError as error:
        raise HttpError(400, str(error)) from error


def confer_refusal(
    rights: ConferrableRights,
    *,
    can_read: bool,
    can_write: bool,
    can_annotate: bool,
    apply_middleware: bool,
    expires_at: datetime | None,
) -> str | None:
    """The flag a grant would amplify the grantor's rights by, or ``None`` when it does not.

    The request-free core of :func:`ensure_can_confer`, for callers with no request to log against or no
    ``HttpError`` to raise: the federation service and its management command. Each caller maps a refusal to its own
    error and logs it. The answer is the first of ``can_read``, ``can_write``, ``can_annotate``,
    ``apply_middleware`` (raw asked of a grantor served de-identified) and ``expires_at`` (a grant that would outlive
    a row it depends on, no expiry included) that fails.
    """

    if rights.unrestricted:
        return None

    # Clients are not obliged to send timezone-aware expiries; a naive one is
    # interpreted in the server's current timezone rather than crashing the
    # comparison against the grantor's (aware) expiries.
    if expires_at is not None and timezone.is_naive(expires_at):
        expires_at = timezone.make_aware(expires_at)

    if can_read and not rights.can_read:
        return "can_read"
    if can_write and not rights.can_write:
        return "can_write"
    if can_annotate and not rights.can_annotate:
        return "can_annotate"
    raw = not apply_middleware
    if raw and not rights.raw_access:
        return "apply_middleware"
    bounds = [rights.share_until]
    if can_read:
        bounds.append(rights.read_until)
    if can_write:
        bounds.append(rights.write_until)
    if can_annotate:
        bounds.append(rights.annotate_until)
    if raw:
        bounds.append(rights.raw_until)
    for bound in bounds:
        if bound is not None and (expires_at is None or expires_at > bound):
            return "expires_at"
    return None


def ensure_can_confer(
    request: Any,
    user: Any,
    obj: Any,
    rights: ConferrableRights,
    *,
    can_read: bool,
    can_write: bool,
    can_share: bool,
    can_annotate: bool,
    apply_middleware: bool,
    expires_at: datetime | None,
    share_token: bool = False,
) -> None:
    """Refuse a grant that would amplify the grantor's rights.

    Assumes :func:`ensure_can_manage_access` already qualified the caller.
    Share-token rows are refused ``can_write`` / ``can_share`` / ``can_annotate`` outright — for
    every grantor, authors included — per the platform invariant that token
    rows never carry them; refusal beats silent downgrade so a miswired client
    finds out. The amplification rule itself is :func:`confer_refusal`. Each
    refusal is security-logged with identifiers only, since a grant exceeding
    the grantor's rights is what a privilege escalation attempt looks like.
    """

    if share_token and (can_write or can_share or can_annotate):
        raise HttpError(400, "Share-token grants cannot carry write, share or annotate permissions")

    refused = confer_refusal(
        rights,
        can_read=can_read,
        can_write=can_write,
        can_annotate=can_annotate,
        apply_middleware=apply_middleware,
        expires_at=expires_at,
    )
    if refused is None:
        return

    log_amplification_refused(user, obj, refused, ip=get_client_ip(request))
    raise HttpError(403, "You cannot confer rights beyond those you hold on this object")


def log_amplification_refused(user: Any, obj: Any, reason: str, *, ip: str | None = None) -> None:
    """Security-log a grant refused by :func:`confer_refusal`, with identifiers only."""
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    log_security_event(
        "permission.grant_amplification_refused",
        actor_id=getattr(user, "pk", None),
        ip=ip,
        object_type=f"{content_type.app_label}.{content_type.model}",
        object_id=str(obj.pk),
        reason=reason,
    )


class GrantRefused(Exception):
    """A grant :func:`give_access` did not write. ``reason`` is one word for the caller to map to its own answer."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def give_access(
    giver: Any,
    obj: Any,
    *,
    target: Any = None,
    group: Any = None,
    apply_middleware: bool,
    expires_at: datetime | None,
    can_write: bool = False,
    can_share: bool = False,
    can_annotate: bool = False,
    replacing: AccessRight | None = None,
    held_by_caller: bool = False,
) -> AccessRight:
    """Give *target* or *group* read access to *obj* on *giver*'s behalf, or raise :class:`GrantRefused`.

    For code that writes a grant with no grant endpoint in front of it, such as a project's workflow. A row written
    with ``AccessRight.objects.create`` is accepted whoever its giver is, and conveys nothing when that giver may not
    share the object, or less than it says when they hold less. This writes only a row its giver may give, on these
    terms, at the time of the call. It lapses like any other when the giver later loses the right to share, and what
    keeps the object itself from its readers, a failed ingest or a release gate for instance, is not looked at.

    The grant always reads. *apply_middleware* and *expires_at* have no default because each is a decision: raw or
    de-identified, and until when, ``None`` being no end.

    *replacing* is a row given earlier to the same target, which takes these terms in full: a flag left out is taken
    away. A contextual assessment recorded on it stays while its giver and *apply_middleware* do, since it is that
    giver's finding about those terms. The author's own row takes no end, as they may read the object through it alone.
    A delegate is held to what they could do by revoking it: they replace only a row they gave, and neither cut short
    nor turn raw one that keeps somebody's access de-identified where revoking it would leave them reading raw.
    Without *replacing* a target that holds a row, expired or lapsed ones included, is refused, since that row may be
    somebody else's decision. *held_by_caller* passes the share guards (:func:`register_share_guard`) and lets
    *replacing* be a held grant (:func:`register_held_grants`), for the workflow that registered them and is letting in
    the people it holds the object for.

    ``GrantRefused.reason`` is one of:

    - ``trashed``: the object is in the trash.
    - ``held``: a share guard holds it, or *replacing* is a grant some workflow holds.
    - ``giver_may_not_share``: the giver is not its author or a superuser and holds no standing right to share it.
    - ``can_read``, ``can_write``, ``can_annotate``, ``apply_middleware``, ``expires_at``: the giver may share it, but
      not on these terms (:func:`confer_refusal`).
    - ``expired``: *expires_at* has passed.
    - ``dedicated_group``: the group belongs to a feature and grants nothing.
    - ``already_granted``: the target holds a row on the object.
    - ``not_found``: *replacing* is gone, or is a row on another object or for another target.
    - ``given_by_another``: *replacing* was given by somebody else, and the giver is a delegate.
    - ``would_widen``: the giver is a delegate, and ending *replacing* sooner, taking ``can_share`` from it or turning
      it raw could give somebody raw access that revoking it is refused for.
    - ``authors_row``: *replacing* is the author's own row, and *expires_at* would end it.

    The messages name nobody. The row is recorded in the change log of the activity in scope; the verb is the caller's
    to log, and so is a refusal that answers a person's request (:func:`log_amplification_refused`). On a model with no
    ``author_id`` only a superuser, or someone a row lets share the object, can be the giver.
    """
    if (target is None) == (group is None):
        raise ValueError("Give access to either a target or a group.")
    if obj.pk is None:
        raise ValueError("Save the object before giving access to it.")
    expires_at = aware_expiry(expires_at)
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    where = {"content_type": content_type, "object_id": str(obj.pk)}
    where |= {"access_target": target} if group is None else {"access_target_group": group}
    terms = {
        "access_giver": giver,
        "can_read": True,
        "can_write": can_write,
        "can_share": can_share,
        "can_annotate": can_annotate,
        "apply_middleware": apply_middleware,
        "expires_at": expires_at,
    }

    if getattr(obj, "deleted_at", None) is not None:
        raise GrantRefused("trashed", "The object is in the trash.")
    held = None if held_by_caller else share_refusal(obj)
    if held:
        raise GrantRefused("held", held)
    if group is not None:
        from user.dedicated_groups import dedicated_group

        if dedicated_group(group.pk) is not None:
            raise GrantRefused("dedicated_group", "This group exists for one purpose and grants nothing.")

    with transaction.atomic():
        if replacing is not None:
            # As a revocation does: what the giver may do is decided on rows nobody else is changing.
            lock_object_rows(content_type.pk, obj.pk)
        rights = conferrable_rights(giver, obj)
        _ensure_giver_may_give(rights, can_write, can_annotate, apply_middleware, expires_at)
        if replacing is not None:
            # Read again: saving the caller's copy of a row revoked meanwhile would insert it anew.
            right = AccessRight.objects.filter(pk=replacing.pk, **where).first()
            if right is None:
                raise GrantRefused("not_found", "There is no such grant to replace.")
            if not held_by_caller and held_grant_ids([right]):
                raise GrantRefused("held", "A workflow holds this grant and changes it itself.")
            author_id = getattr(obj, "author_id", None)
            if expires_at is not None and author_id is not None and right.access_target_id == author_id:
                raise GrantRefused("authors_row", "The author's own access right does not end.")
            if not rights.unrestricted:
                if right.access_giver_id != giver.pk:
                    raise GrantRefused("given_by_another", "Only the author or a superuser may replace this grant.")
                sooner = expires_at is not None and (right.expires_at is None or expires_at < right.expires_at)
                less_sharing = right.can_share and not can_share
                turned_raw = right.apply_middleware and not apply_middleware
                if (sooner or less_sharing or turned_raw) and _widens_without(right, giver, obj, content_type):
                    raise GrantRefused(
                        "would_widen", "Only the author or a superuser may end a right that keeps access de-identified."
                    )
            if right.access_giver_id != giver.pk or right.apply_middleware != apply_middleware:
                terms |= {"assessment_reference": "", "assessment_date": None}
            for field, value in terms.items():
                setattr(right, field, value)
            right.save()
            return right

        already = GrantRefused("already_granted", "The target already holds an access right on the object.")
        if AccessRight.objects.filter(**where).exists():
            raise already
        try:
            with transaction.atomic():
                return AccessRight.objects.create(**where, **terms)
        except IntegrityError as error:
            # Two grants at once both pass the check above, and the uniqueness constraint rejects the second.
            if AccessRight.objects.filter(**where).exists():
                raise already from error
            raise


def _ensure_giver_may_give(
    rights: ConferrableRights, can_write: bool, can_annotate: bool, apply_middleware: bool, expires_at: datetime | None
) -> None:
    """Raise :class:`GrantRefused` unless a read grant on these terms by the holder of *rights* would stand."""
    if not (rights.unrestricted or rights.can_share):
        raise GrantRefused("giver_may_not_share", "The giver may not share the object, so the grant would not stand.")
    refused = confer_refusal(
        rights,
        can_read=True,
        can_write=can_write,
        can_annotate=can_annotate,
        apply_middleware=apply_middleware,
        expires_at=expires_at,
    )
    if refused is not None:
        raise GrantRefused(refused, f"The giver may share the object, but not on these terms ({refused}).")
    if expires_at is not None and expires_at <= timezone.now():
        raise GrantRefused("expired", "The grant would already have expired.")


def ensure_can_revoke(
    request: Any,
    user: Any,
    obj: Any,
    right: AccessRight,
    rights: ConferrableRights,
) -> None:
    """Refuse a delegate's revocation of the author's own row, or of a row that keeps a reader de-identified.

    A share-holder revoking arbitrary rows is the intended management surface, but two kinds of row are not theirs to
    remove. The author's own row is load-bearing (several read paths resolve the author's access through it), so
    deleting it is a lockout, not management. And a row whose removal would end somebody's de-identified terms and
    leave them reading (:func:`_widens_without`), whichever row that is: their own, a group's, or the row their giver's
    right rests on. Any other row is theirs to remove. Only the author or a superuser may remove a refused one.

    Call it in the transaction that deletes the row. It locks the object's rows until that transaction ends, for every
    caller, so that two revocations at once are decided one after the other; a row another revocation removed first
    answers 404, and a delegate it left without ``can_share`` 403.
    """

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    if right.pk not in lock_object_rows(content_type.pk, obj.pk):
        raise HttpError(404, "Access right not found")
    if rights.unrestricted:
        return
    if not conferrable_rights(user, obj).can_share:
        raise HttpError(403, "You do not have permission to manage access for this object")
    author_id = getattr(obj, "author_id", None)
    if author_id is not None and right.access_target_id == author_id:
        log_security_event("permission.author_grant_revoke_refused", **_revoke_fields(request, user, obj))
        raise HttpError(403, "Only the author or a superuser may revoke the author's own access right")
    if _widens_without(right, user, obj, content_type):
        log_security_event("permission.own_grant_revoke_refused", **_revoke_fields(request, user, obj))
        raise HttpError(
            403, "Only the author or a superuser may revoke a right that keeps somebody's access de-identified"
        )


def lock_object_rows(content_type_id: int, object_id: Any) -> list[int]:
    """Lock every access row on one object until the transaction ends, and return their ids.

    Taken in id order and before any audit write: the audit chain is locked by the first one, so a delete that takes
    the chain first and its row second would wait on one that holds the row.
    """
    rows = AccessRight.objects.filter(content_type_id=content_type_id, object_id=str(object_id))
    return list(rows.select_for_update().order_by("pk").values_list("pk", flat=True))


def _widens_without(right: AccessRight, user: Any, obj: Any, content_type: Any) -> bool:
    """Whether removing *right* could widen somebody's read terms on *obj*, now or when another row expires.

    Asked of *user*, of everyone whose own terms cap what others read (the givers of the object's rows and the accounts
    that added it to a dataset), and of everyone a row reaches that could change with *right*: *right* itself, the rows
    given by anyone it reaches, the rows given by anyone those reach, and so on. It widens where the rows serve one of
    them de-identified with *right*, and without it either serve them raw or leave them none, and they then read raw
    some other way (``epicurrents.permissions.reads_raw_without_rows``). Losing the read altogether is what a
    revocation is for, except for *user*, for whom having no row left always counts: what else reaches them may change.
    Both sides are settled on what the rows convey (``epicurrents.permissions.settle_rows``), so a row given raw by
    someone who now reads de-identified counts as de-identified, and a row that would lapse with *right* for nothing.

    The question is asked twice more than for the rows as they are now. At each later expiry, because a row that would
    stand in for *right* may expire before it. And without the rows *user* gave, because a delegate can always give a
    group of theirs a de-identified row to stand in for the author's; it would last only until it was removed or lapsed.

    What the datasets then serve, of *obj* or of its members where it is one, is a question of its own
    (``library.revocation.turns_raw_through_datasets``), asked in the same two ways. What reaches a reader through any
    other extension is taken as it is now, and of *obj* alone.
    """
    from library.revocation import turns_raw_through_datasets

    rows = list(AccessRight.objects.for_object(obj).active().values(*ROW_FIELDS, "expires_at"))
    # An empty map would read the author's own grants as a delegate's; *obj* may have come without its author loaded.
    authors = _authors_of(obj) or object_authors(content_type, [obj.pk])
    capping = {user.pk, *(row["access_giver_id"] for row in rows), *_adders_of(content_type, obj)} - {None}
    capping_groups = _groups_reaching(capping)
    # A row that reaches none of them, a share link or a plain reader's, changes nobody's standing, and an object can
    # hold thousands, each with an expiry of its own. A plain reader is asked about on these rows and their own.
    core = [row for row in rows if _reached(row, capping_groups) & capping]
    changed = _changed_readers(right, rows, capping_groups)
    readers = changed - capping
    reader_groups = _groups_reaching(readers)
    members_of = {
        group_id: capping_groups.get(group_id, set()) | reader_groups.get(group_id, set())
        for group_id in capping_groups.keys() | reader_groups.keys()
    }
    rows_of: dict[int, set[int]] = {reader: set() for reader in readers}
    for row in rows:
        for reader in _reached(row, reader_groups) & readers:
            rows_of[reader].add(row["pk"])
    # Readers the same rows reach read alike, as the members of a group do.
    alike: dict[frozenset, set[int]] = {}
    for reader, pks in rows_of.items():
        alike.setdefault(frozenset(pks), set()).add(reader)
    asked = [(capping, core)]
    core_pks = {row["pk"] for row in core}
    for pks, group in alike.items():
        asked.append((group, [row for row in rows if row["pk"] in core_pks or row["pk"] in pks]))

    # The author reads raw on any row, so none can widen what they read.
    author_id = authors.get(str(obj.pk))
    left_without: set[int] = set()
    for people, relevant in asked:
        for deidentified, raw in _terms_with_and_without(
            right, user, people - {author_id}, relevant, content_type, authors, members_of
        ):
            if any(raw.get(person) for person in deidentified):
                return True
            left_without |= deidentified - raw.keys()
    if user.pk in left_without:
        return True
    if turns_raw_through_datasets(right, user, obj, content_type, changed):
        return True
    others = get_user_model().objects.filter(pk__in=left_without)
    return any(reads_raw_without_rows(person, obj) for person in others)


def _reached(row: dict, members_of: dict[int, set[int]]) -> set[int]:
    """The accounts *row* targets: its user, or those *members_of* names in its group."""
    if row["access_target_id"] is not None:
        return {row["access_target_id"]}
    return members_of.get(row["access_target_group_id"], set())


def _changed_readers(right: AccessRight, rows: list[dict], members_of: dict[int, set[int]]) -> set[int]:
    """Everyone reached by *right* or by a row whose standing or terms could change with it: one given by an account
    such a row reaches, whatever else that account holds. *members_of* names the givers of *rows* in each group."""
    given_by: dict[Any, list[dict]] = {}
    for row in rows:
        given_by.setdefault(row["access_giver_id"], []).append(row)
    pending = [row for row in rows if row["pk"] == right.pk]
    changed: dict[int, dict] = {}
    while pending:
        row = pending.pop()
        if row["pk"] in changed:
            continue
        changed[row["pk"]] = row
        for giver in _reached(row, members_of):
            pending.extend(given_by.get(giver, ()))
    groups = {row["access_target_group_id"] for row in changed.values()} - {None}
    through = get_user_model().groups.through
    readers = {row["access_target_id"] for row in changed.values()} - {None}
    if groups:
        readers.update(through.objects.filter(group_id__in=groups).values_list("user_id", flat=True))
    return readers


def _terms_with_and_without(right, user, people, rows, content_type, authors, members_of):
    """For *rows*, and for those *user* did not give, at each moment from now on when one of them expires: the ones
    among *people* they serve de-identified, and the terms (``apply_middleware`` negated) each reads on without *right*.
    """
    moments = sorted({timezone.now(), *(row["expires_at"] for row in rows if row["expires_at"] is not None)})
    for candidates in (rows, [row for row in rows if row["access_giver_id"] != user.pk]):
        for moment in moments:
            active = [row for row in candidates if row["expires_at"] is None or row["expires_at"] > moment]
            before = terms_by_rows(people, active, content_type, authors, members_of)
            deidentified = {person for person, withheld in before.items() if withheld}
            if not deidentified:
                continue
            without = [row for row in active if row["pk"] != right.pk]
            after = terms_by_rows(people, without, content_type, authors, members_of)
            yield deidentified, {person: not withheld for person, withheld in after.items()}


def _adders_of(content_type: Any, obj: Any) -> set[int]:
    """The accounts that added *obj* to a dataset: a membership conveys on terms no better than its adder's."""
    from library.models import DatasetItem

    items = DatasetItem.objects.filter(content_type=content_type, object_id=str(obj.pk), added_by__isnull=False)
    return set(items.order_by().values_list("added_by_id", flat=True).distinct())


def _revoke_fields(request: Any, user: Any, obj: Any) -> dict:
    """The identifiers a refused revocation is security-logged with."""
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return {
        "actor_id": user.pk,
        "ip": get_client_ip(request),
        "object_type": f"{content_type.app_label}.{content_type.model}",
        "object_id": str(obj.pk),
    }


# ---------------------------------------------------------------------------
# Standing delegations
# ---------------------------------------------------------------------------
#
# A dataset member is shared by whoever put it in the dataset, for as long as that
# person may share it. The resolvers decide that at read time, for many members and
# their adders at once, so the rule is asked here in a batch form that takes no
# request: a revocation, an expiry or a demotion of the adder reaches every reader
# of the dataset at their next request.


def standing_delegations(
    content_type: Any, object_ids, grantor_ids, view: RowView | None = None
) -> dict[tuple[str, int], bool]:
    """The objects each grantor may share onward now, with whether only de-identified, keyed by (object id, grantor id).

    A pair is present when the grantor may share the object: they are its author or a superuser, or they hold a
    standing ``can_share`` row on it and a standing ``can_read`` row, targeting them or one of their groups. A row
    stands while its own giver may share the object (``epicurrents.permissions.settle_rows``), so a delegate whose
    right came from another delegate loses it with theirs. The value is the ``apply_middleware`` the grantor reads the
    object on, which caps what they pass on: ``False`` for an author or a superuser, otherwise the capped terms of the
    row the direct resolver picks for them (their own user row, then the de-identifying group row). Rows only: a
    grantor's read through a dataset or another extension carries no ``can_share`` and conveys nothing onward. Expired
    rows count for nothing, so the answer is the one for now, or the one for the rows *view* names where it is given.

    A fixed number of queries whatever the size: the superusers among the grantors, the authors of the objects, the
    grantors' groups and the rows, plus the standing computation's three where a row comes from a delegate.
    *object_ids* are of *content_type*; an id the model cannot take is left out.
    """
    from django.db.models import Q

    keys = {str(object_id) for object_id in object_ids}
    grantors = {int(grantor_id) for grantor_id in grantor_ids if grantor_id is not None}
    if not keys or not grantors:
        return {}

    view = view or CURRENT_ROWS
    user_model = get_user_model()
    superusers = set(user_model._base_manager.filter(pk__in=grantors, is_superuser=True).values_list("pk", flat=True))
    authors = object_authors(content_type, keys)

    members_of: dict[int, set[int]] = {}
    for user_id, group_id in user_model.groups.through.objects.filter(user_id__in=grantors).values_list(
        "user_id", "group_id"
    ):
        members_of.setdefault(group_id, set()).add(user_id)

    target_filter = Q(access_target_id__in=grantors)
    if members_of:
        target_filter |= Q(access_target_group_id__in=list(members_of))
    rows = list(
        view.rows().filter(content_type=content_type, object_id__in=keys).filter(target_filter).values(*ROW_FIELDS)
    )
    effects = settle_rows(content_type, rows, authors=authors, view=view)
    # Per (object, grantor): whether a standing share row reaches them, their own read row's terms, and their group
    # read rows'.
    shares: set[tuple[str, int]] = set()
    own_read: dict[tuple[str, int], bool] = {}
    group_read: dict[tuple[str, int], bool] = {}
    for row in rows:
        effect = effects.get(row["pk"])
        if effect is None:
            continue
        target_id, group_id = row["access_target_id"], row["access_target_group_id"]
        reached = {target_id} if target_id in grantors else members_of.get(group_id, set())
        for grantor in reached:
            pair = (str(row["object_id"]), grantor)
            if effect.can_share:
                shares.add(pair)
            if not effect.can_read:
                continue
            if target_id is not None:
                own_read[pair] = effect.apply_middleware
            else:
                # Among group rows the de-identifying one wins, as in the direct resolver.
                group_read[pair] = group_read.get(pair, False) or effect.apply_middleware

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
        keys = {key for key in keys if is_integer_key(key)}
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
