"""Object-level permission resolution for the platform.

⚠️ LOAD-BEARING — object-level access control.
Every endpoint that touches a user-owned object calls into the
``can_*_object`` / ``ensure_*_object`` functions here.  Changing the
resolution order, the return shape, or the extension-registry semantics
changes security behaviour repo-wide.  See AGENTS.md → *Load-bearing
files* before modifying; the contract test is
``epicurrents/tests/test_permissions.py``.

Every other app calls into the four ``can_*_object`` functions (and their
``ensure_*`` raise-on-deny counterparts) defined here.  Behind them sits a
three-layer model:

1. ``AccessRight`` rows in ``epicurrents_accessright`` — the canonical
   per-object grants (one row per user/group/token/peer × object).
2. The permission functions in this file, which read those rows together
   with author / superuser fast paths.
3. Permission extensions registered via
   :func:`register_read_permission_extension`, consulted only when no
   direct ``AccessRight`` row matches.  Library uses this to grant read
   access via Dataset membership.

Above all three sits the restrictive counterpart: read-visibility gates
registered via :func:`register_read_visibility_gate`. A gate hides an
object from grant resolution entirely — consulted after the superuser
fast-path but before rows and extensions, so no grant of any kind can
surface an object its model's gate hides. Recordings register a gate
that hides FAILED recordings from everyone but the author and hides
trashed recordings from every caller.

A row conveys only while it stands: one given by anyone but the object's
author or a superuser lasts only while its giver may still share the object,
and conveys no more than the giver holds now (:func:`settle_rows`). Every
resolver here, and every other place that reads rows to decide access,
settles them first.

Below them sits a narrower restrictive rule, terms refusals registered via
:func:`register_terms_refusal`: once a grant is found, an object its model
declares unable to honour ``apply_middleware`` is denied to a caller whose
terms carry it. The dicom plugin declares a study stored without its pass.

A listing decides a page of objects at once through
:func:`get_read_access_results`, the batch form of the same resolution. The
per-object resolver is the reference and the batch form has to agree with it,
which ``epicurrents/tests/test_batch_read_parity.py`` asserts.

Annotating is a right of its own, ``AccessRight.can_annotate``, asked beside
reading and never implied by it. The routes that carry it past a direct row
are registered via :func:`register_annotate_permission_extension`.

The README (``epicurrents/README.md`` → *Permissions*) is the long-form
description of grants, resolution order, and the ``apply_middleware``
metadata flag; this docstring just sets the orientation for code readers.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone
from ninja.errors import HttpError

from epicurrents.security_log import log_security_event


def _log_permission_denied(permission: str, user: Any, obj: Any) -> None:
    """Emit a structured ``permission.denied`` security log entry.

    Centralised so every ``ensure_*`` helper logs the same shape — extending
    the security event taxonomy or adding fields lifts every call site at
    once.
    """
    log_security_event(
        "permission.denied",
        permission=permission,
        actor_id=getattr(user, "pk", None) if user is not None else None,
        object_type=type(obj).__name__ if obj is not None else None,
        object_id=str(getattr(obj, "pk", "")) or None,
    )


READ_PERMISSION_MODEL_APP_LABEL = "epicurrents"
READ_PERMISSION_MODEL_NAME = "AccessRight"

# Registry of extra read-permission checkers.  Each callable receives
# (user, obj, share_token) and returns bool.  Register from app.ready()
# via register_read_permission_extension() to avoid circular imports.
_READ_PERMISSION_EXTENSIONS: list = []

# Each extension's batch answer for a listing, keyed by its checker: a callable
# (user, content_type) returning the ids it may grant, or None when it cannot say.
# An extension registered without one is absent, which reads as None.
_READ_CANDIDATE_SOURCES: dict = {}

# Each extension's batch form, keyed by its checker: a callable (caller, objects)
# returning the terms it grants, keyed by object id. An extension registered
# without one is asked through its checker, once for each object.
_READ_EXTENSION_BATCH_FORMS: dict = {}

# Registry of extra annotate-permission checkers. Each callable receives (user, obj)
# and returns bool. Register from app.ready() via register_annotate_permission_extension().
_ANNOTATE_PERMISSION_EXTENSIONS: list = []

# Registry of federated read extensions: pairs of callables that answer the same
# question for one object and for a listing. Separate from the registry above
# because the caller shape differs — a peer holds no local user, no groups and no
# share token, so a local checker cannot answer for one. Register from app.ready()
# via register_federated_read_extension() to avoid circular imports.
_FEDERATED_READ_EXTENSIONS: list = []

# Registry of read-visibility gates, keyed by model label ("app.model").
# Each gate receives (user, obj, share_token) and returns True when the
# object must be treated as invisible to that caller. Register from
# app.ready() via register_read_visibility_gate() to avoid circular imports.
_READ_VISIBILITY_GATES: dict = {}

# Each gate's batch form, keyed by the gate: a callable (caller, objects)
# returning the ids it hides. A gate registered without one is asked once for
# each object.
_READ_GATE_BATCH_FORMS: dict = {}

# Models whose objects a federated grant serves only when the row says
# include_media: content no pass de-identifies, so a peer gets it only where the
# giver acknowledged that on the grant. Register from app.ready() via
# register_federated_media_model().
_FEDERATED_MEDIA_MODELS: set = set()

# Registry of terms refusals, keyed by model label ("app.model"). Each rule
# receives the object and returns True when it cannot be served under terms
# carrying apply_middleware. Register from app.ready() via
# register_terms_refusal().
_TERMS_REFUSALS: dict = {}


@dataclass(frozen=True)
class ReadAccessTerms:
    """Result of a read-permission check, carrying access-right metadata.

    ``granted`` is always set.  Additional fields reflect properties of the
    matching ``AccessRight`` row and can be used by callers to customise how
    they serve the object — e.g. ``apply_middleware`` signals that EDF file
    content should be piped through the configured middleware pipeline before
    being sent to the recipient.

    Extension-granted access carries the terms of the row the grant came from:
    Dataset membership resolves the ``AccessRight`` on the dataset and returns
    its ``apply_middleware``, and an attachment returns the terms its parent is
    read on, so a sharer's choice to de-identify survives being inherited.

    A grant states ``apply_middleware``: ``ReadAccessTerms(granted=True)`` raises
    ``TypeError``. Terms that reach a caller without a stated flag are how an
    attachment's grant used to come out raw, so there is no default to fall back
    on. A denial may leave it out and then carries ``True``, the reading that
    withholds, should anything consult it.
    """

    granted: bool
    apply_middleware: bool | None = None

    def __post_init__(self) -> None:
        if self.apply_middleware is None:
            if self.granted:
                raise TypeError(
                    "ReadAccessTerms granting read must state apply_middleware: True to de-identify, False for raw."
                )
            object.__setattr__(self, "apply_middleware", True)

    def __bool__(self) -> bool:
        return self.granted


@dataclass(frozen=True)
class ReadCaller:
    """Who is asking about a batch of objects, resolved once: the user, their group ids and the share token presented.

    A batch form registered with :func:`register_read_visibility_gate` or :func:`register_read_permission_extension`
    receives this where the per-object form receives ``user`` and ``share_token``. ``user`` is ``None`` or an
    unauthenticated user for a caller without an account, and ``group_ids`` is then empty. ``share_token`` is the value
    as presented, ``None`` when there is none.
    """

    user: Any
    group_ids: tuple = ()
    share_token: str | None = None

    @property
    def user_id(self) -> Any:
        """The primary key of a signed-in caller, ``None`` for any other."""
        if self.user is None or not getattr(self.user, "is_authenticated", False):
            return None
        return getattr(self.user, "pk", None)


def _read_caller(user: Any, share_token: str | None = None) -> ReadCaller:
    """The :class:`ReadCaller` for *user* and *share_token*, reading the user's groups once."""
    caller = ReadCaller(user=user, share_token=share_token)
    if caller.user_id is None:
        return caller
    return ReadCaller(user=user, group_ids=tuple(user.groups.values_list("id", flat=True)), share_token=share_token)


def register_read_visibility_gate(model_label: str, gate, *, hidden_ids=None) -> None:
    """Register a restrictive read-visibility gate for one model.

    Signature: ``gate(user, obj, share_token=None) -> bool`` — return True when
    *obj* must be treated as invisible to this caller, in which case grant
    resolution stops and the read is denied regardless of any ``AccessRight``
    row or extension grant. ``model_label`` is the lower-case Django label
    (``"recordings.recording"``); gates are only consulted for instances of
    that model.

    A gate must treat ``user=None`` as a fully unprivileged caller: the
    federated resolver consults gates with ``user=None`` because peer callers
    hold no local identity. Superusers never reach gates — the resolver's
    fast-path precedes them. Idempotent — registering the same callable twice
    has no effect.

    ``hidden_ids(caller, objects) -> set[str]`` is the gate's batch form for :func:`get_read_access_results`: the ids
    of *objects*, all of the registered model, that the gate hides from the :class:`ReadCaller`. It has to answer as
    the gate answers each object. A gate that runs no query needs none, since the batch resolver asks a gate without
    one for each object.
    """
    gates = _READ_VISIBILITY_GATES.setdefault(model_label.lower(), [])
    if gate not in gates:
        gates.append(gate)
    if hidden_ids is not None:
        _READ_GATE_BATCH_FORMS[gate] = hidden_ids


def _hidden_by_visibility_gate(user: Any, obj: Any, share_token: str | None = None) -> bool:
    """Return True when a registered gate hides *obj* from this caller."""
    label = getattr(getattr(obj, "_meta", None), "label_lower", None)
    if label is None:
        return False
    for gate in _READ_VISIBILITY_GATES.get(label, ()):
        if gate(user=user, obj=obj, share_token=share_token):
            return True
    return False


def register_terms_refusal(model_label: str, refuses) -> None:
    """Register a rule refusing objects of one model to a caller whose read terms carry ``apply_middleware``.

    Signature: ``refuses(obj) -> bool`` — return True when *obj* holds what the
    de-identifying pipeline exists to withhold and no pipeline applies to it,
    so a de-identifying grant on it, direct or inherited, must convey nothing.
    The dicom plugin registers a study stored without its header pass.
    Consulted by :func:`get_read_access_result` once a grant has been found;
    the object's author is exempt, as ``apply_middleware`` has no effect for
    the author, and superusers never reach it. The per-object federated
    resolver consults it too, with no user, so a peer is refused such an
    object under any de-identifying grant; the federated batch form does not,
    so a model that registers one must still not be listed to peers.
    Idempotent.
    """
    rules = _TERMS_REFUSALS.setdefault(model_label.lower(), [])
    if refuses not in rules:
        rules.append(refuses)


def register_federated_media_model(model_label: str) -> None:
    """Register a model whose objects reach a peer only through a federated grant with ``include_media`` set.

    For content no pass de-identifies, served to a peer as stored whatever ``apply_middleware`` says. A direct
    federated row on such an object conveys it only with the flag, and so does a federated grant on a dataset it is a
    member of: sharing a dataset of recordings with a peer does not hand over the documents in it unless the giver
    said so. The media app registers ``media.mediafile``. Idempotent.
    """
    _FEDERATED_MEDIA_MODELS.add(model_label.lower())


def is_federated_media(content_type: Any) -> bool:
    """Whether objects of *content_type* need ``include_media`` on a federated grant to reach a peer.

    A proxy or multi-table subclass of a registered model holds the same files, so it needs the flag too, as
    ``_refused_under_terms`` walks the same models for the terms refusals.
    """
    if content_type is None:
        return False
    if f"{content_type.app_label}.{content_type.model}" in _FEDERATED_MEDIA_MODELS:
        return True
    model = content_type.model_class()
    if model is None:
        return False
    meta = model._meta
    return any(
        related._meta.label_lower in _FEDERATED_MEDIA_MODELS
        for related in (meta.concrete_model, *meta.get_parent_list())
    )


def _extension_terms(answer: Any) -> ReadAccessTerms:
    """The terms an extension's answer grants: its own ``ReadAccessTerms``, or de-identified read for a plain truthy one.

    The one reading of an extension's answer for the per-object resolver and its batch form, so the two cannot treat a
    bare ``True`` differently.
    """
    if isinstance(answer, ReadAccessTerms):
        return answer
    if answer:
        return ReadAccessTerms(granted=True, apply_middleware=True)
    return ReadAccessTerms(granted=False)


def _refused_under_terms(user: Any, obj: Any, terms: ReadAccessTerms) -> ReadAccessTerms:
    """Return *terms* as *user* is served them: raw for the object's own author, a denial when a registered terms
    refusal applies, and otherwise unchanged.

    ``apply_middleware`` withholds an object from the people its author shares it with, and has no effect on the
    author. Decided here because the row an upload writes its author states no terms and so takes the model's
    de-identifying default. The author still needs a grant to read at all.
    """
    if not (terms.granted and terms.apply_middleware):
        return terms
    if user is not None and getattr(user, "is_authenticated", False) and getattr(obj, "author_id", None) == user.pk:
        return ReadAccessTerms(granted=True, apply_middleware=False)
    meta = getattr(obj, "_meta", None)
    if meta is None:
        return terms
    # A proxy or multi-table subclass of a registered model holds the same content, so the rules of its concrete
    # model and of every model it inherits from apply to it; matching the instance's own label alone lets it through.
    # ``concrete_model`` answers for a proxy, the parent list for multi-table inheritance.
    models = [meta.model, meta.concrete_model, *meta.get_parent_list()]
    labels = dict.fromkeys(model._meta.label_lower for model in models if model is not None)
    rules = [rule for label in labels for rule in _TERMS_REFUSALS.get(label, ())]
    if any(rule(obj) for rule in rules):
        return ReadAccessTerms(granted=False)
    return terms


def register_read_permission_extension(checker, *, candidate_ids=None, batch=None) -> None:
    """Register an extra callable for can_read_object fallback checks.

    Signature: ``checker(user, obj, share_token=None) -> ReadAccessTerms | bool``

    Checkers are called in registration order after the standard
    AccessRight lookup fails.  Idempotent — registering the same
    callable twice has no effect. A checker is asked about objects of every
    model, so one that grants a single model tests for it first.

    A checker answers with :class:`ReadAccessTerms` stating the terms it grants
    on, ``apply_middleware`` included. A plain ``True`` grants de-identified
    read, never raw: an extension conveys raw only by saying so.

    ``candidate_ids(user, content_type) -> set[str] | QuerySet | None`` is the listing's batch answer: the ids of
    *content_type* the checker could grant this user, a superset being fine, or ``None`` when it cannot say. A
    queryset of the ids as text, one column, is used as a subquery by :func:`read_candidate_filter` and is the form
    to return when the ids can number in the thousands. An extension registered without one makes every listing that
    asks :func:`get_read_candidate_ids` check each object.

    ``batch(caller, objects) -> Mapping[str, ReadAccessTerms]`` is the checker's batch form for
    :func:`get_read_access_results`: the terms it grants the :class:`ReadCaller` on *objects*, all of one model, keyed
    by object id, an object it does not grant being absent. It has to answer as the checker answers each object. An
    extension registered without one is asked through the checker for each object, which is correct and costs the
    checker's queries a row.
    """
    if checker not in _READ_PERMISSION_EXTENSIONS:
        _READ_PERMISSION_EXTENSIONS.append(checker)
    if candidate_ids is not None:
        _READ_CANDIDATE_SOURCES[checker] = candidate_ids
    if batch is not None:
        _READ_EXTENSION_BATCH_FORMS[checker] = batch


def register_annotate_permission_extension(checker) -> None:
    """Register an extra route by which the right to annotate reaches an object.

    Signature: ``checker(user, obj) -> bool``, True when the right the user holds elsewhere (on a dataset, on the
    object this one is attached to) reaches *obj*. The answer is about the right alone: :func:`can_annotate_object`
    has already required that the user reads *obj*. An app whose read extension conveys reading conveys no
    annotating until it registers one of these as well. Idempotent.
    """
    if checker not in _ANNOTATE_PERMISSION_EXTENSIONS:
        _ANNOTATE_PERMISSION_EXTENSIONS.append(checker)


def read_extensions_without_candidates() -> list:
    """The registered read extensions that have no ``candidate_ids``, in registration order.

    One such extension is enough to make :func:`get_read_candidate_ids` answer ``None`` for every model, whichever
    model the extension grants, so the system check in ``epicurrents/checks.py`` names each of them.
    """
    return [checker for checker in _READ_PERMISSION_EXTENSIONS if checker not in _READ_CANDIDATE_SOURCES]


def read_extensions_without_batch() -> list:
    """The registered read extensions that have no ``batch`` form, in registration order.

    :func:`get_read_access_results` asks such an extension through its per-object form for every object a direct row
    did not decide, which is correct and costs that form's queries a row. The system check in
    ``epicurrents/checks.py`` names each of them. Gates are not listed: one that reads fields of the object alone
    needs no batch form, and nothing here can tell that from one that runs a query.
    """
    return [checker for checker in _READ_PERMISSION_EXTENSIONS if checker not in _READ_EXTENSION_BATCH_FORMS]


@dataclass(frozen=True)
class _FederatedReadExtension:
    """One extension's two answers: for a single object, and for a listing."""

    check: Any
    visible_terms: Any


def register_federated_read_extension(*, check, visible_terms) -> None:
    """Register a path by which a peer reaches objects it holds no direct grant on.

    Local read extensions cannot serve here. They take ``(user, obj, share_token)``,
    and a federated caller has none of those — it is a peer plus an opaque remote
    user id — so dataset membership and anything like it is invisible to a peer
    unless something answers in these terms.

    The two callables are registered together because a listing that disagrees with
    the per-object check is the failure this shape exists to prevent: one grants
    access nobody can discover, the other advertises objects that then 404.

    ``check(peer, remote_user_id, obj) -> ReadAccessTerms | None``
        Terms for one object, or ``None`` when this extension does not grant it.
        Carry ``apply_middleware`` from the row the grant came from — a federated
        grant de-identifies by default, and dropping the flag while inheriting it
        serves raw PHI to a peer nobody granted that to.

    ``visible_terms(peer, remote_user_id, content_type) -> Mapping[object id, ReadAccessTerms]``
        Every object of that content type the peer reaches this way, with the terms
        it reaches each one on. Listing endpoints resolve many objects at once and
        cannot afford a per-row ``check``; returning terms rather than bare ids
        means a caller that needs ``apply_middleware`` — the download-size
        computation does — gets it from the same query.

    Idempotent — registering the same pair twice has no effect.
    """
    extension = _FederatedReadExtension(check=check, visible_terms=visible_terms)
    if extension not in _FEDERATED_READ_EXTENSIONS:
        _FEDERATED_READ_EXTENSIONS.append(extension)


def get_federated_visible_terms(peer, remote_user_id: str, content_type) -> dict:
    """Terms on which a peer reaches each *content_type* object, through extensions.

    The listing counterpart to the extension consultation in
    :func:`get_federated_read_access_result`. Keys are strings, matching the
    ``AccessRight.object_id`` column the direct-grant query reads.

    Where two extensions reach the same object, the de-identifying terms win. That
    matches how the direct-row resolver breaks a tie, and errs the safe way: the
    cost of applying the middleware to a caller who could have had raw bytes is a
    transformation nobody needed, and the cost of the reverse is PHI.

    Callers still apply their own visibility rules to the rows they resolve — this
    answers which objects an extension reaches, not whether they may be shown. It is
    not the terms an object is served on where a direct row also reaches it; a caller
    needing those takes them from :func:`get_federated_access_terms`.
    """
    terms: dict = {}
    if peer is None:
        return terms
    for extension in _FEDERATED_READ_EXTENSIONS:
        for object_id, answer in extension.visible_terms(peer, remote_user_id, content_type).items():
            object_terms = _extension_terms(answer)
            if not object_terms.granted:
                continue
            key = str(object_id)
            existing = terms.get(key)
            if existing is None or (object_terms.apply_middleware and not existing.apply_middleware):
                terms[key] = object_terms
    return terms


def get_federated_visible_ids(peer, remote_user_id: str, content_type) -> set[str]:
    """Ids of *content_type* objects a peer reaches through registered extensions."""
    return set(get_federated_visible_terms(peer, remote_user_id, content_type))


def get_federated_access_terms(peer, remote_user_id: str, content_type, object_ids) -> dict:
    """Terms on which a peer reads each of *object_ids*, resolved as the per-object check resolves them.

    The batch counterpart of :func:`get_federated_read_access_result`, for a listing that needs
    ``apply_middleware`` for many objects at once — the federated recording listing sizes each
    download by it. The precedence is the per-object one, not a looser fold: a grant naming the
    remote user outranks the peer-wide wildcard, a direct row outranks every extension, expired rows
    count for nothing, and extensions answer only for objects no direct row reaches. Collecting every
    de-identifying grant instead looks like the safe direction and still disagrees with what the
    per-object check serves, so a listing advertises a transformed size for bytes that ship raw.

    Keys are strings; objects the peer does not reach are absent. Read-visibility gates and terms refusals are not
    consulted — they take an object, and the caller has already resolved the objects it lists. A direct row on a
    media model counts only with ``include_media``, as in the per-object check.
    """
    permission_model = _resolve_read_permission_model()
    wanted = {str(object_id) for object_id in object_ids}
    if permission_model is None or peer is None or not wanted:
        return {}

    rows = list(
        permission_model.objects.filter(
            content_type=content_type,
            object_id__in=sorted(wanted),
            can_read=True,
            federated_peer=peer,
            **_federated_media_filter(content_type),
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id))
        .values(*ROW_FIELDS, "remote_user_id")
    )
    # The per-object check's own pick on the same effects: the exact-user row before the peer-wide wildcard, among
    # the rows that stand.
    effects = settle_rows(content_type, rows)
    rows_of: dict[str, list[dict]] = {}
    for row in rows:
        rows_of.setdefault(str(row["object_id"]), []).append(row)
    terms: dict = {}
    for object_id, object_rows in rows_of.items():
        ranked = _rank_federated_rows(object_rows, effects)
        if ranked is not None:
            terms[object_id] = ReadAccessTerms(granted=True, apply_middleware=ranked)
    for object_id, object_terms in get_federated_visible_terms(peer, remote_user_id, content_type).items():
        if object_id in wanted and object_id not in terms:
            terms[object_id] = object_terms
    return terms


def _rank_federated_rows(rows: list[dict], effects: dict) -> bool | None:
    """The ``apply_middleware`` of the federated row the resolver picks among one object's *rows*, or ``None`` when none
    stands: the exact-user row before the peer-wide wildcard."""
    best = None
    for row in rows:
        effect = effects.get(row["pk"])
        if effect is None or not effect.can_read:
            continue
        rank = (row["remote_user_id"] == "", not effect.apply_middleware)
        if best is None or rank < best:
            best = rank
    return None if best is None else not best[1]


def _federated_media_filter(content_type: Any) -> dict:
    """The extra row filter a federated grant on *content_type* has to meet: ``include_media`` for a media model."""
    return {"include_media": True} if is_federated_media(content_type) else {}


def _resolve_read_permission_model():
    """Resolve configured read-permission model class lazily."""

    try:
        return apps.get_model(READ_PERMISSION_MODEL_APP_LABEL, READ_PERMISSION_MODEL_NAME)
    except LookupError:
        return None


# ---------------------------------------------------------------------------
# Standing rows
# ---------------------------------------------------------------------------
#
# A row is the decision of whoever gave it. One given by the object's author or a
# superuser stands for as long as it is active. One given by a delegate, an account
# that may share the object only through rows of its own, stands only while those
# rows let the delegate share it: an active, standing ``can_share`` row and an
# active, standing ``can_read`` row reaching them, by user or group. A row that
# does not stand conveys nothing, so revoking a delegate's right, or the right of
# whoever delegated to them, ends what they gave, at the next request. What a
# standing delegated row conveys is capped by its giver now: its read is served
# de-identified where the giver reads the object de-identified, and its write and
# its right to annotate each hold only while the giver holds a standing row with
# the same flag. A dataset membership follows the same rule
# (``epicurrents.granting.standing_delegations``).

# The row fields the standing computation reads, as ``values()`` names them.
ROW_FIELDS = (
    "pk",
    "object_id",
    "access_giver_id",
    "access_giver__is_superuser",
    "access_target_id",
    "access_target_group_id",
    "can_read",
    "can_write",
    "can_share",
    "can_annotate",
    "apply_middleware",
)


@dataclass(frozen=True)
class RowView:
    """Which access rows a resolution counts: those active *at* a moment, now by default, *without* some of them by id.

    For a caller asking what a change to the rows, or an expiry to come, would serve. Every resolver takes the default,
    the rows as they are; nothing that decides a request passes another.
    """

    at: datetime | None = None
    without: frozenset[int] = frozenset()

    def rows(self):
        """The ``AccessRight`` rows this view counts, as a queryset."""
        rows = _resolve_read_permission_model().objects.active(self.at)
        return rows.exclude(pk__in=self.without) if self.without else rows


#: The rows as they are now.
CURRENT_ROWS = RowView()


@dataclass(frozen=True)
class RowEffect:
    """What one standing ``AccessRight`` row conveys now.

    ``can_read`` and ``can_share`` are the row's own flags. ``can_write`` and ``can_annotate`` are the row's flags, each
    held at ``False`` unless its giver holds a standing row with the same flag. ``apply_middleware`` is the row's flag
    held at ``True`` where its giver reads the object de-identified. A row given by the object's author or a
    superuser conveys its own flags.
    """

    can_read: bool
    can_write: bool
    can_share: bool
    can_annotate: bool
    apply_middleware: bool


def _own_effect(row: dict) -> RowEffect:
    """The effect of a row whose giver is unrestricted on its object: the row's own flags."""
    return RowEffect(
        can_read=bool(row["can_read"]),
        can_write=bool(row["can_write"]),
        can_share=bool(row["can_share"]),
        can_annotate=bool(row["can_annotate"]),
        apply_middleware=bool(row["apply_middleware"]),
    )


def _authored(content_type: Any) -> bool:
    """Whether *content_type*'s model names its author in an ``author_id`` field, which the delegation rule needs.

    A model with no such field has no author to tell a delegate from, so :func:`settle_rows` and
    :func:`standing_row_effects` let each of its rows convey its own flags, as every row did before the rule.
    """
    model = content_type.model_class()
    return model is not None and any(field.attname == "author_id" for field in model._meta.concrete_fields)


#: A primary key as ``str(pk)`` writes it, within a bigint: ASCII digits with no leading zero.
_INTEGER_KEY = re.compile(r"0|[1-9][0-9]{0,17}")


def is_integer_key(value: Any) -> bool:
    """Whether *value* is the text of an integer primary key, as an ``object_id`` column stores one.

    Such a column is free text, and ``str.isdigit`` also accepts text that ``int`` refuses, a superscript for one, so a
    single malformed row would fail every query that names it.
    """
    return _INTEGER_KEY.fullmatch(str(value)) is not None


def object_authors(content_type: Any, object_ids) -> dict[str, Any]:
    """The ``author_id`` of each of *object_ids* of *content_type*, keyed by id as text.

    Empty for a model with no ``author_id`` field; an id the model's key cannot take is left out. One query.
    """
    model = content_type.model_class()
    if model is None or not any(field.attname == "author_id" for field in model._meta.concrete_fields):
        return {}
    keys = {str(object_id) for object_id in object_ids}
    if model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField"):
        keys = {key for key in keys if is_integer_key(key)}
    if not keys:
        return {}
    return {
        str(pk): author_id
        for pk, author_id in model._base_manager.filter(pk__in=keys).values_list("pk", "author_id")
        if author_id is not None
    }


def _authors_of(obj: Any) -> dict[str, Any]:
    """The author map of one loaded object for :func:`settle_rows`: empty when its model has no author field."""
    if not any(field.attname == "author_id" for field in obj._meta.concrete_fields):
        return {}
    if "author_id" in obj.get_deferred_fields():
        # Loading it here would cost a query per object; settle_rows reads the missing authors in one.
        return {}
    author_id = getattr(obj, "author_id", None)
    return {str(obj.pk): author_id} if author_id is not None else {}


def _given_unrestricted(row: dict, authors: dict[str, Any]) -> bool:
    """Whether *row*'s giver is unrestricted on its object: a superuser or the object's author."""
    if row["access_giver__is_superuser"]:
        return True
    giver_id = row["access_giver_id"]
    return giver_id is not None and authors.get(str(row["object_id"])) == giver_id


def settle_rows(
    content_type: Any, rows, authors: dict[str, Any] | None = None, view: RowView = CURRENT_ROWS
) -> dict[int, RowEffect]:
    """The effect of each of *rows* that stands, keyed by row id; a row that does not stand is absent.

    *rows* are active rows on objects of *content_type*, as dicts carrying :data:`ROW_FIELDS`, typically the rows a
    resolver found for one caller. A row given by the object's author or a superuser conveys its own flags with no
    further query. The others are decided by :func:`standing_row_effects` over every active row of their objects, so a
    caller whose rows all come from the author pays nothing for the rule. *authors* maps object id to author id where
    the caller has the objects loaded; the authors of objects it leaves out are read in one query when a row needs
    them, so a caller that passes none pays that query. On a model with no ``author_id`` field every row conveys its
    own flags (:func:`_authored`). *view* is the one *rows* were read with.
    """
    rows = list(rows)
    if not rows:
        return {}
    if not _authored(content_type):
        return {row["pk"]: _own_effect(row) for row in rows}
    # Read the authors the map does not hold: a partial map would take an author's own grants for a delegate's.
    authors = dict(authors or {})
    needing = {
        str(row["object_id"])
        for row in rows
        if not row["access_giver__is_superuser"] and str(row["object_id"]) not in authors
    }
    if needing:
        authors.update(object_authors(content_type, needing))
    effects: dict[int, RowEffect] = {}
    delegated: set[str] = set()
    for row in rows:
        if _given_unrestricted(row, authors):
            effects[row["pk"]] = _own_effect(row)
        else:
            delegated.add(str(row["object_id"]))
    if delegated:
        standing = standing_row_effects(content_type, delegated, authors=authors, view=view)
        for row in rows:
            if row["pk"] not in effects and row["pk"] in standing:
                effects[row["pk"]] = standing[row["pk"]]
    return effects


def standing_row_effects(
    content_type: Any, object_ids, authors: dict[str, Any] | None = None, view: RowView = CURRENT_ROWS
) -> dict[int, RowEffect]:
    """Every active row on *object_ids* of *content_type* that stands now, with what it conveys, keyed by row id.

    A row stands when its giver is the object's author or a superuser, or when the giver is reached by a standing
    ``can_share`` row and a standing ``can_read`` row on the same object, their own or a group's. The least set closed
    under that rule is taken, so a chain of delegations stands only back to an unrestricted giver, and two delegates
    who granted each other keep nothing once the rows that reached them from outside are gone. A standing delegated
    row's write needs a standing write reaching its giver, and its right to annotate a standing one, by the
    same least closure, and its terms are held de-identified where its giver reads the object de-identified: their
    own user row's effect where they have one, else de-identified where any group read row reaching them is, as the
    read resolver ranks rows.

    Three queries whatever the number of objects: the rows, the authors (unless *authors* is given) and the givers'
    groups. Expired rows count for nothing, and neither does a row *view* leaves out.
    """
    keys = {str(object_id) for object_id in object_ids}
    if _resolve_read_permission_model() is None or not keys:
        return {}
    rows = list(view.rows().filter(content_type=content_type, object_id__in=sorted(keys)).values(*ROW_FIELDS))
    if not rows:
        return {}
    if not _authored(content_type):
        return {row["pk"]: _own_effect(row) for row in rows}
    if authors is None:
        authors = object_authors(content_type, keys)

    givers = {row["access_giver_id"] for row in rows if not _given_unrestricted(row, authors)}
    members_of = _groups_reaching(givers)

    by_object: dict[str, list[dict]] = {}
    for row in rows:
        by_object.setdefault(str(row["object_id"]), []).append(row)
    effects: dict[int, RowEffect] = {}
    for object_rows in by_object.values():
        effects.update(_settle_object(object_rows, authors, members_of))
    return effects


def _groups_reaching(user_ids) -> dict[int, set[int]]:
    """The groups any of *user_ids* belongs to, each with the ones among them it holds. No query for no users."""
    if not user_ids:
        return {}
    from django.contrib.auth import get_user_model

    members_of: dict[int, set[int]] = {}
    through = get_user_model().groups.through
    for user_id, group_id in through.objects.filter(user_id__in=user_ids).values_list("user_id", "group_id"):
        members_of.setdefault(group_id, set()).add(user_id)
    return members_of


def terms_by_rows(user_ids, rows: list[dict], content_type: Any, authors: dict[str, Any], members_of: dict) -> dict:
    """The ``apply_middleware`` each of *user_ids* would read one object on were *rows* all of its active rows; a user
    none of them would grant read is absent.

    Step 3 of :func:`get_read_access_result` over loaded rows, for a caller asking what a change to the rows would
    serve: the rows are settled among themselves, so a row left without its giver's right counts for nothing.
    *rows* carry :data:`ROW_FIELDS`; *members_of* maps each group to its members among *user_ids* and the rows' givers.
    """
    if _authored(content_type):
        effects = _settle_object(rows, authors, members_of)
    else:
        effects = {row["pk"]: _own_effect(row) for row in rows}
    reaching: dict[Any, list[dict]] = {}
    for row in rows:
        reached = {row["access_target_id"]} | members_of.get(row["access_target_group_id"], set())
        for user_id in reached & user_ids:
            reaching.setdefault(user_id, []).append(row)
    ranked = {user_id: _rank_read_rows(found, effects) for user_id, found in reaching.items()}
    return {user_id: terms for user_id, terms in ranked.items() if terms is not None}


def _settle_object(rows: list[dict], authors: dict[str, Any], members_of: dict[int, set[int]]) -> dict[int, RowEffect]:
    """The standing rows among *rows*, all on one object, with their effects: the closure :func:`standing_row_effects`
    describes."""

    def reached(row: dict) -> set:
        """The givers *row* reaches: its target user, or the givers in its target group."""
        if row["access_target_id"] is not None:
            return {row["access_target_id"]}
        if row["access_target_group_id"] is not None:
            return members_of.get(row["access_target_group_id"], set())
        return set()

    standing: dict[int, dict] = {}
    pending: list[dict] = []
    for row in rows:
        if _given_unrestricted(row, authors):
            standing[row["pk"]] = row
        else:
            pending.append(row)

    # Whether a standing share row and a standing read row reach each giver.
    shares: set = set()
    reads: set = set()

    def credit(row: dict) -> None:
        for giver in reached(row):
            if row["can_share"]:
                shares.add(giver)
            if row["can_read"]:
                reads.add(giver)

    for row in standing.values():
        credit(row)
    progress = True
    while progress and pending:
        progress = False
        for row in list(pending):
            giver = row["access_giver_id"]
            if giver in shares and giver in reads:
                standing[row["pk"]] = row
                pending.remove(row)
                credit(row)
                progress = True

    delegated = [row for row in standing.values() if not _given_unrestricted(row, authors)]
    if not delegated:
        return {pk: _own_effect(row) for pk, row in standing.items()}

    # The read rows reaching each giver of a delegated row: their own user row, then the group rows.
    own_read: dict[Any, int] = {}
    group_reads: dict[Any, list[int]] = {}
    delegate_ids = {row["access_giver_id"] for row in delegated}
    for pk, row in standing.items():
        if not row["can_read"]:
            continue
        if row["access_target_id"] is not None:
            if row["access_target_id"] in delegate_ids:
                own_read[row["access_target_id"]] = pk
        else:
            for giver in reached(row) & delegate_ids:
                group_reads.setdefault(giver, []).append(pk)

    # De-identified terms only spread along the delegations, so the flags only turn on; the loop ends.
    withheld = {pk: bool(row["apply_middleware"]) for pk, row in standing.items()}

    def reads_deidentified(giver: Any) -> bool:
        if giver in own_read:
            return withheld[own_read[giver]]
        return any(withheld[pk] for pk in group_reads.get(giver, ()))

    changed = True
    while changed:
        changed = False
        for row in delegated:
            if not withheld[row["pk"]] and reads_deidentified(row["access_giver_id"]):
                withheld[row["pk"]] = True
                changed = True

    def carried(flag: str) -> dict[int, bool]:
        """Whether each standing row conveys *flag*: back to an unrestricted giver only, by the same least closure as
        standing."""
        carries = {pk: bool(row[flag]) for pk, row in standing.items() if _given_unrestricted(row, authors)}
        holders: set = set()
        for pk, carries_now in carries.items():
            if carries_now:
                holders |= reached(standing[pk])
        changed = True
        while changed:
            changed = False
            for row in delegated:
                if row[flag] and not carries.get(row["pk"]) and row["access_giver_id"] in holders:
                    carries[row["pk"]] = True
                    holders |= reached(row)
                    changed = True
        return carries

    writes = carried("can_write")
    annotates = carried("can_annotate")

    return {
        pk: RowEffect(
            can_read=bool(row["can_read"]),
            can_write=writes.get(pk, False),
            can_share=bool(row["can_share"]),
            can_annotate=annotates.get(pk, False),
            apply_middleware=withheld[pk],
        )
        for pk, row in standing.items()
    }


def can_modify_object(user: Any, obj: Any, author_field: str = "author") -> bool:
    """Return True when user is superuser or object author for writes."""

    if not user or not getattr(user, "is_authenticated", False):
        return False

    if getattr(user, "is_superuser", False):
        return True

    author = getattr(obj, author_field, None)
    if author is None:
        return False

    author_id = getattr(obj, f"{author_field}_id", None)
    if author_id is not None:
        return author_id == user.pk

    return author == user


def get_read_access_result(user: Any, obj: Any, share_token: str | None = None) -> ReadAccessTerms:
    """Return a ReadAccessTerms describing whether user/token may read *obj*.

    Carries access-right metadata from the matching ``AccessRight`` row so
    callers can act on it (e.g. ``apply_middleware``) without a second query.

    Checks in order:
    1. Superuser → granted raw.
    2. Read-visibility gates for the object's model — a gate that hides the
       object ends resolution with a denial before any grant is consulted.
    3. Direct ``AccessRight`` query (user, group, or share-token target),
       among the rows that stand (:func:`settle_rows`). Returns the terms of
       the row ranked first, capped by its giver's.
    4. Registered extension checkers (e.g. Dataset membership).
       Extensions are only consulted when no direct ``AccessRight`` matched.
       One that returns ``ReadAccessTerms`` carries the terms of the row it
       inherited from, ``apply_middleware`` included; a plain ``True`` grants
       de-identified read.
    5. Terms refusals registered for the object's model
       (:func:`register_terms_refusal`), applied to the grant 3 or 4 found:
       an object that cannot honour ``apply_middleware`` is denied to a caller
       whose terms carry it. The object's author is granted raw whatever
       the row or extension says, so no refusal reaches them.
    """

    if user and getattr(user, "is_superuser", False):
        return ReadAccessTerms(granted=True, apply_middleware=False)

    if _hidden_by_visibility_gate(user=user, obj=obj, share_token=share_token):
        return ReadAccessTerms(granted=False)

    permission_model = _resolve_read_permission_model()
    if permission_model is None:
        return ReadAccessTerms(granted=False)

    token_value = (share_token or "").strip()
    object_pk = getattr(obj, "pk", None)

    if object_pk is not None:
        content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
        now = timezone.now()
        base_qs = permission_model.objects.filter(
            content_type=content_type,
            object_id=str(object_pk),
            can_read=True,
        ).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))

        target_filter = Q()
        user_id = getattr(user, "pk", None)
        if user_id is not None and getattr(user, "is_authenticated", False):
            target_filter |= Q(access_target_id=user_id)
            group_ids = list(user.groups.values_list("id", flat=True))
            if group_ids:
                target_filter |= Q(access_target_group_id__in=group_ids)
        if token_value:
            target_filter |= Q(public_share_token=token_value)

        # An empty Q() (anonymous caller, no groups, no token) is falsy via
        # Django's tree.Node.__bool__; the guard skips the query in that case
        # so we never accidentally match rows on the can_read=True filter alone.
        if target_filter:
            # Per-target uniqueness (AccessRight.Meta.constraints) means at most
            # one row per target can match, but a caller can still match
            # through several targets at once — their own user row plus group
            # rows, or a group row plus a presented share token. The ordering
            # makes which row wins deterministic, in two tiers. The caller's
            # direct user row wins outright, whatever its apply_middleware —
            # the same explicit-grants-win rule that already lets a direct row
            # beat a more-sanitizing extension grant (see the README gotcha).
            # That precedence can serve raw where a group row would sanitize,
            # and it is bounded by the grant capping in epicurrents/granting.py:
            # only a grantor whose own read access is already raw (author,
            # superuser, raw-holding sharer) can create a raw direct row.
            # Among the remaining group and token rows, the de-identifying row
            # (apply_middleware=True) wins, so within that tier an ambiguous
            # overlap never serves raw bytes a stricter grant would have
            # sanitized.
            #
            # Only a row that stands takes part (settle_rows): one whose giver may no longer share the object conveys
            # nothing, and its terms are the capped ones, so the rank is taken on what each row conveys now.
            rows = list(base_qs.filter(target_filter).values(*ROW_FIELDS))
            effects = settle_rows(content_type, rows, authors=_authors_of(obj))
            ranked = _rank_read_rows(rows, effects)
            if ranked is not None:
                return _refused_under_terms(user, obj, ReadAccessTerms(granted=True, apply_middleware=ranked))

    return _extension_read_terms(user, obj, share_token)


def _extension_read_terms(user: Any, obj: Any, share_token: str | None = None) -> ReadAccessTerms:
    """The terms *user* reads *obj* on through a registered extension, a dataset for one: what is left to a caller no
    direct row grants read. Steps 4 and 5 of :func:`get_read_access_result`; the visibility gates are the caller's."""
    # Extensions may return either a plain bool or a ReadAccessTerms. A bool True
    # carries no terms, so it grants on the withholding ones: an extension that
    # means raw says so in the terms it returns. Either way the terms refusals
    # apply to what it grants.
    for checker in _READ_PERMISSION_EXTENSIONS:
        result = checker(user=user, obj=obj, share_token=share_token)
        terms = _extension_terms(result)
        if terms.granted:
            return _refused_under_terms(user, obj, terms)

    return ReadAccessTerms(granted=False)


def reads_raw_without_rows(user: Any, obj: Any) -> bool:
    """Whether *user* would read *obj* raw if none of its access rows reached them: through a dataset, for one."""
    if _hidden_by_visibility_gate(user=user, obj=obj, share_token=None):
        return False
    terms = _extension_read_terms(user, obj)
    return terms.granted and not terms.apply_middleware


def _rank_read_rows(rows: list[dict], effects: dict[int, RowEffect]) -> bool | None:
    """The ``apply_middleware`` of the row the read resolver picks among one object's *rows*, or ``None`` when none of
    them stands and reads: the caller's own user row first, then the de-identifying terms, ranked on the effects."""
    best = None
    for row in rows:
        effect = effects.get(row["pk"])
        if effect is None or not effect.can_read:
            continue
        target = row["access_target_id"]
        rank = (target is None, target or 0, not effect.apply_middleware)
        if best is None or rank < best:
            best = rank
    return None if best is None else not best[2]


def get_direct_read_terms(
    user: Any, content_type: Any, object_ids, share_token: str | None = None, authors: dict[str, Any] | None = None
) -> dict[str, ReadAccessTerms]:
    """The terms of the direct ``AccessRight`` row this caller reads each of *object_ids* by, keyed by object id.

    The batch form of step 3 of :func:`get_read_access_result`, for a listing that has to agree with the per-object
    answer without a query per row: the same targets (the user, their groups, a presented share token), the same
    expiry rule and the same ranking, the caller's own row first and the de-identifying row among the rest. An object
    with no direct row is absent, which is where the per-object check goes on to extensions. Gates, extensions and
    terms refusals are not consulted, and a superuser gets what their rows say rather than the fast path. Only rows
    that stand count, on their capped terms (:func:`settle_rows`); *authors*, the author id of each object where the
    caller has them, saves the query that reads them.
    """
    keys = [str(object_id) for object_id in object_ids]
    if not keys:
        return {}
    return _direct_read_terms(_read_caller(user, share_token), content_type, keys, authors=authors)


def _direct_read_terms(
    caller: ReadCaller,
    content_type: Any,
    keys: list,
    authors: dict[str, Any] | None = None,
    view: RowView = CURRENT_ROWS,
) -> dict[str, ReadAccessTerms]:
    """The direct-row terms of *caller* on the objects of *content_type* named by *keys*.

    One query for the rows, then :func:`settle_rows` on them, which asks nothing more where every row comes from the
    object's author or a superuser. *authors* maps object id to author id where the caller has the objects loaded.
    *view* names the rows that count.
    """
    if _resolve_read_permission_model() is None or not keys:
        return {}
    target_filter = Q()
    if caller.user_id is not None:
        target_filter |= Q(access_target_id=caller.user_id)
        if caller.group_ids:
            target_filter |= Q(access_target_group_id__in=caller.group_ids)
    token_value = (caller.share_token or "").strip()
    if token_value:
        target_filter |= Q(public_share_token=token_value)
    # An empty filter would match every readable row, as in the per-object resolver.
    if not target_filter:
        return {}
    rows = list(
        view.rows()
        .filter(content_type=content_type, object_id__in=keys, can_read=True)
        .filter(target_filter)
        .values(*ROW_FIELDS)
    )
    effects = settle_rows(content_type, rows, authors=authors, view=view)
    rows_of: dict[str, list[dict]] = {}
    for row in rows:
        rows_of.setdefault(str(row["object_id"]), []).append(row)
    found: dict[str, ReadAccessTerms] = {}
    for object_id, object_rows in rows_of.items():
        # The row the per-object check takes, ranked the same way on the same effects.
        ranked = _rank_read_rows(object_rows, effects)
        if ranked is not None:
            found[object_id] = ReadAccessTerms(granted=True, apply_middleware=ranked)
    return found


def _not_hidden(caller: ReadCaller, pending: dict) -> dict:
    """The objects of *pending*, keyed by id, that no gate of their model hides from *caller*."""
    label = getattr(getattr(next(iter(pending.values())), "_meta", None), "label_lower", None)
    for gate in _READ_VISIBILITY_GATES.get(label, ()):
        if not pending:
            break
        hidden_ids = _READ_GATE_BATCH_FORMS.get(gate)
        if hidden_ids is not None:
            hidden = {str(object_id) for object_id in hidden_ids(caller, list(pending.values()))}
        else:
            hidden = {
                key for key, obj in pending.items() if gate(user=caller.user, obj=obj, share_token=caller.share_token)
            }
        if hidden:
            pending = {key: obj for key, obj in pending.items() if key not in hidden}
    return pending


def get_read_access_results(user: Any, objects, share_token: str | None = None) -> dict[str, ReadAccessTerms]:
    """The terms this caller reads each of *objects* on, keyed by object id, an object they do not read being absent.

    The batch form of :func:`get_read_access_result`, for a listing that decides a page of loaded objects without
    the per-object queries for each. It runs that function's five steps in its order, each over the objects the step
    before left undecided, and has to return for every object what that function returns for it:
    ``epicurrents/tests/test_batch_read_parity.py`` asserts the two agree. A change to either resolver's order, row
    ranking or handling of an extension's answer is a change to both.

    *objects* are saved instances of one model, loaded with the fields that model's gates and terms refusals read;
    instances of two models raise ``ValueError``, since their ids are not distinct, and so does an unsaved instance,
    which has no id to answer under and which the per-object resolver can still grant. A gate or extension
    registered with a batch form is asked once for the batch, one registered without is asked for each object.
    Authorship is the caller's to add, as with :func:`can_read_object`.
    """
    objects = list(objects)
    if not objects:
        return {}
    if len({type(obj) for obj in objects}) > 1:
        raise ValueError("get_read_access_results takes objects of one model.")
    if any(getattr(obj, "pk", None) is None for obj in objects):
        raise ValueError("get_read_access_results takes saved objects.")
    pending = {str(obj.pk): obj for obj in objects}

    if user and getattr(user, "is_superuser", False):
        return {key: ReadAccessTerms(granted=True, apply_middleware=False) for key in pending}

    caller = _read_caller(user, share_token)
    pending = _not_hidden(caller, pending)
    if not pending or _resolve_read_permission_model() is None:
        return {}

    results: dict[str, ReadAccessTerms] = {}

    def decide(key: str, answer: Any) -> None:
        """Take an object a row or an extension grants out of *pending*, keeping it unless its terms are refused."""
        obj = pending.pop(key)
        terms = _refused_under_terms(user, obj, _extension_terms(answer))
        if terms.granted:
            results[key] = terms

    content_type = ContentType.objects.get_for_model(next(iter(pending.values())), for_concrete_model=False)
    authors: dict[str, Any] = {}
    for key, obj in pending.items():
        authors.update(_authors_of(obj))
    for key, terms in _direct_read_terms(caller, content_type, list(pending), authors=authors).items():
        decide(key, terms)

    # An object a direct row grants never reaches an extension, including one whose terms were then refused, and
    # the first extension to grant an object is the last one asked about it.
    for checker in _READ_PERMISSION_EXTENSIONS:
        if not pending:
            break
        batch = _READ_EXTENSION_BATCH_FORMS.get(checker)
        if batch is not None:
            answers = {str(object_id): answer for object_id, answer in batch(caller, list(pending.values())).items()}
        else:
            answers = {key: checker(user=user, obj=obj, share_token=share_token) for key, obj in list(pending.items())}
        for key, answer in answers.items():
            if key in pending and _extension_terms(answer).granted:
                decide(key, answer)

    return results


def get_read_candidate_parts(user: Any, content_type: Any) -> list | None:
    """The parts whose union is :func:`get_read_candidate_ids`, unevaluated, or ``None`` when a listing must check all.

    Each part is a set of id strings or a queryset of them, as its source answered: the direct rows targeting the user
    or their groups are a queryset, and an extension's ``candidate_ids`` is whichever it returned. A listing filters by
    them through :func:`read_candidate_filter`, so a queryset part stays a subquery and no id list crosses to Python
    and back. Empty for a caller who is not signed in.
    """
    if getattr(user, "pk", None) is None or not getattr(user, "is_authenticated", False):
        return []
    sources = []
    for checker in _READ_PERMISSION_EXTENSIONS:
        source = _READ_CANDIDATE_SOURCES.get(checker)
        if source is None:
            return None
        sources.append(source)
    parts: list = []
    for source in sources:
        found = source(user, content_type)
        if found is None:
            return None
        parts.append(found)
    permission_model = _resolve_read_permission_model()
    if permission_model is None:
        return parts
    parts.append(
        permission_model.objects.filter(content_type=content_type, can_read=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .filter(Q(access_target_id=user.pk) | Q(access_target_group_id__in=user.groups.values("id")))
        .values_list("object_id", flat=True)
    )
    return parts


def get_read_candidate_ids(user: Any, content_type: Any) -> set[str] | None:
    """The ids of *content_type* this user might read through a grant, or ``None`` when a listing must check all.

    A prefilter for a listing, never a decision: every id returned still goes through :func:`get_read_access_result`,
    which applies the gates and terms refusals this leaves out, so the set may hold more than the user reads but never
    less. It is the direct rows targeting the user or their groups, plus each extension's ``candidate_ids``; an
    extension that has none, or answers ``None``, leaves the listing on a per-object check of every row. Authorship and
    the superuser fast path are the caller's to add, and a share token is not considered. This form evaluates every
    part; a listing that only filters by the candidates uses :func:`read_candidate_filter`.
    """
    parts = get_read_candidate_parts(user, content_type)
    if parts is None:
        return None
    candidates: set[str] = set()
    for part in parts:
        candidates |= {str(object_id) for object_id in part}
    return candidates


def read_candidate_filter(user: Any, content_type: Any, field: str) -> Q | None:
    """A filter keeping the rows whose text *field* names a read candidate of *content_type*, or ``None`` for all rows.

    The queryset form of :func:`get_read_candidate_ids`, with the same meaning and the same ``None``. *field* holds an
    object id as text: a generic key's ``object_id``, or an alias casting a model's primary key. The candidates are
    compared as text because that is how a grant row stores them.
    """
    parts = get_read_candidate_parts(user, content_type)
    if parts is None:
        return None
    kept = Q(pk__in=[])
    for part in parts:
        if isinstance(part, (set, frozenset, list, tuple)):
            if not part:
                continue
            part = [str(object_id) for object_id in part]
        kept |= Q(**{f"{field}__in": part})
    return kept


def get_federated_read_access_result(peer, remote_user_id: str, obj) -> ReadAccessTerms:
    """Return a ReadAccessTerms for a federated peer's user accessing *obj*.

    Matches ``AccessRight`` rows where ``federated_peer`` equals *peer* and
    ``remote_user_id`` is blank (wildcard — grants access to any authenticated
    user from that peer) or exactly matches *remote_user_id*.

    Returns ``ReadAccessTerms`` with ``apply_middleware`` from the matching row, or
    ``granted=False`` when no matching row exists.  Expired grants are excluded.

    Unlike :func:`get_read_access_result`, there is no superuser or author
    fast-path: federated peers are always governed by explicit grants. Only a
    row that stands counts (:func:`settle_rows`), on its capped terms.
    Read-visibility gates apply here too, consulted with ``user=None``, and so
    do terms refusals, applied to the grant found. A row on an object of a
    model registered with :func:`register_federated_media_model` counts only
    with ``include_media`` set.
    """
    permission_model = _resolve_read_permission_model()
    if permission_model is None or peer is None:
        return ReadAccessTerms(granted=False)

    object_pk = getattr(obj, "pk", None)
    if object_pk is None:
        return ReadAccessTerms(granted=False)

    # Peer callers hold no local identity, so gates see the fully
    # unprivileged caller shape.
    if _hidden_by_visibility_gate(user=None, obj=obj):
        return ReadAccessTerms(granted=False)

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()

    rows = list(
        permission_model.objects.filter(
            content_type=content_type,
            object_id=str(object_pk),
            can_read=True,
            federated_peer=peer,
            **_federated_media_filter(content_type),
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id))
        .values(*ROW_FIELDS, "remote_user_id")
    )
    # A wildcard row (remote_user_id="") and an exact-user row may both match; uniqueness guarantees at most one of
    # each. The exact row wins over the peer-wide default when it stands; a row whose giver may no longer share the
    # object conveys nothing (settle_rows), and its terms are the capped ones.
    right = _rank_federated_rows(rows, settle_rows(content_type, rows, authors=_authors_of(obj)))

    if right is not None:
        # A peer has no local identity, so the terms refusals see no author: an object that cannot honour
        # apply_middleware is refused to a peer whose grant carries it.
        return _refused_under_terms(None, obj, ReadAccessTerms(granted=True, apply_middleware=right))

    # Extensions last, and only on a miss, mirroring the local resolver: a direct
    # row is the sharer's specific decision about this object and outranks anything
    # inherited. Without this loop a peer reaches only objects granted one by one,
    # which is why sharing a dataset with a peer conveyed nothing at all.
    #
    # Every extension is consulted rather than the first grant returned, because
    # two of them reaching the same object is a tie, and the de-identifying terms
    # win it — the same rule get_federated_visible_terms applies to the listing
    # beside this. Returning early would decide the tie by registration order,
    # which is the order AppConfig.ready() happened to run in, and would let the
    # listing advertise a de-identified object this path then serves raw.
    granted = None
    for extension in _FEDERATED_READ_EXTENSIONS:
        # One reading of an extension's answer for every resolver: a bare True is de-identified read.
        terms = _extension_terms(extension.check(peer, remote_user_id, obj))
        if not terms.granted:
            continue
        if granted is None or (terms.apply_middleware and not granted.apply_middleware):
            granted = terms
    return _refused_under_terms(None, obj, granted) if granted is not None else ReadAccessTerms(granted=False)


def can_read_object(user: Any, obj: Any, share_token: str | None = None) -> bool:
    """Return True when object read permission exists for user/group/token target.

    Thin wrapper around :func:`get_read_access_result` for callers that only
    need a boolean answer.  Use ``get_read_access_result`` directly when
    access-right metadata (e.g. ``apply_middleware``) is also needed.
    """
    return get_read_access_result(user=user, obj=obj, share_token=share_token).granted


def _direct_effects(user: Any, obj: Any, flag: str) -> list[RowEffect]:
    """What the active rows on *obj* that set *flag* and target *user* or one of their groups convey now
    (:func:`settle_rows`)."""

    permission_model = _resolve_read_permission_model()
    if permission_model is None:
        return []

    manager = getattr(permission_model, "objects", None)
    if manager is None:
        return []

    object_pk = getattr(obj, "pk", None)
    if object_pk is None:
        return []

    user_id = getattr(user, "pk", None)
    if user_id is None or not getattr(user, "is_authenticated", False):
        return []

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()

    target_filter = Q(access_target_id=user_id)
    group_ids = list(user.groups.values_list("id", flat=True))
    if group_ids:
        target_filter |= Q(access_target_group_id__in=group_ids)

    rows = list(
        manager.filter(
            content_type=content_type,
            object_id=str(object_pk),
            **{flag: True},
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(target_filter)
        .values(*ROW_FIELDS)
    )
    return list(settle_rows(content_type, rows, authors=_authors_of(obj)).values())


def can_write_object(user: Any, obj: Any) -> bool:
    """Return True when user may write the object.

    Grants access to superusers and the object author (via can_modify_object),
    and also to any user or group that holds an active (non-expired) can_write
    AccessRight for the object that stands (:func:`settle_rows`): one given by
    a delegate conveys write only while the delegate may still share the
    object and holds a standing write on it.
    """

    if can_modify_object(user=user, obj=obj):
        return True
    return any(effect.can_write for effect in _direct_effects(user, obj, "can_write"))


def can_annotate_object(user: Any, obj: Any) -> bool:
    """Return True when *user* may add annotations of their own to *obj*.

    Superusers and the object's author always may. Anyone else has to be able to
    read the object and hold the right to annotate it: a standing ``can_annotate``
    or ``can_write`` row on it, theirs or a group's, or the right reaching it by a
    registered extension (:func:`register_annotate_permission_extension`).
    Reading alone is not enough, and neither is the right on an object the user
    does not read.

    The caller is always an account, since an annotation is attributed to one, so
    no share token is taken. Changing or deleting an annotation asks
    :func:`can_modify_object` of the annotation instead.
    """
    if can_modify_object(user=user, obj=obj):
        return True
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if not can_read_object(user=user, obj=obj):
        return False
    if any(effect.can_annotate for effect in _direct_effects(user, obj, "can_annotate")):
        return True
    if can_write_object(user=user, obj=obj):
        return True
    return any(checker(user=user, obj=obj) for checker in _ANNOTATE_PERMISSION_EXTENSIONS)


def ensure_can_annotate_object(user: Any, obj: Any) -> None:
    """Raise 403 if user may not annotate the object."""

    if not can_annotate_object(user=user, obj=obj):
        _log_permission_denied("annotate", user, obj)
        raise HttpError(403, "You do not have permission to annotate this object")


def ensure_can_modify_object(user: Any, obj: Any, author_field: str = "author") -> None:
    """Raise 403 if user is not allowed to modify the object."""

    if not can_modify_object(user=user, obj=obj, author_field=author_field):
        _log_permission_denied("modify", user, obj)
        raise HttpError(403, "You do not have permission to modify this object")


def ensure_can_write_object(user: Any, obj: Any) -> None:
    """Raise 403 if user does not have write access to the object."""

    if not can_write_object(user=user, obj=obj):
        _log_permission_denied("write", user, obj)
        raise HttpError(403, "You do not have permission to modify this object")


def ensure_can_read_object(user: Any, obj: Any, share_token: str | None = None) -> None:
    """Raise 403 if user/token target is not allowed to read the object."""

    if not can_read_object(user=user, obj=obj, share_token=share_token):
        _log_permission_denied("read", user, obj)
        raise HttpError(403, "You do not have permission to view this object")
