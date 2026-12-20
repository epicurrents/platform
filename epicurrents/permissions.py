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

Below them sits a narrower restrictive rule, terms refusals registered via
:func:`register_terms_refusal`: once a grant is found, an object its model
declares unable to honour ``apply_middleware`` is denied to a caller whose
terms carry it. The dicom plugin declares a study stored without its pass.

A listing decides a page of objects at once through
:func:`get_read_access_results`, the batch form of the same resolution. The
per-object resolver is the reference and the batch form has to agree with it,
which ``epicurrents/tests/test_batch_read_parity.py`` asserts.

The README (``epicurrents/README.md`` → *Permissions*) is the long-form
description of grants, resolution order, and the ``apply_middleware``
metadata flag; this docstring just sets the orientation for code readers.
"""

from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Q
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
    """Return *terms*, or a denial when a registered terms refusal applies to them."""
    if not (terms.granted and terms.apply_middleware):
        return terms
    meta = getattr(obj, "_meta", None)
    if meta is None:
        return terms
    # A proxy or multi-table subclass of a registered model holds the same content, so the rules of its concrete
    # model and of every model it inherits from apply to it; matching the instance's own label alone lets it through.
    # ``concrete_model`` answers for a proxy, the parent list for multi-table inheritance.
    models = [meta.model, meta.concrete_model, *meta.get_parent_list()]
    labels = dict.fromkeys(model._meta.label_lower for model in models if model is not None)
    rules = [rule for label in labels for rule in _TERMS_REFUSALS.get(label, ())]
    if not rules:
        return terms
    if user is not None and getattr(user, "is_authenticated", False) and getattr(obj, "author_id", None) == user.pk:
        return terms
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

    rows = (
        permission_model.objects.filter(
            content_type=content_type,
            object_id__in=sorted(wanted),
            can_read=True,
            federated_peer=peer,
            **_federated_media_filter(content_type),
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id))
        # The per-object query's own ordering, so the first row per object is the one it picks: the
        # exact-user row before the peer-wide wildcard. Stated rather than left to the database, whose
        # natural order happens to agree on some backends and would hide a regression there.
        .order_by("-remote_user_id")
        .values_list("object_id", "apply_middleware")
    )
    terms: dict = {}
    for object_id, apply_middleware in rows:
        terms.setdefault(object_id, ReadAccessTerms(granted=True, apply_middleware=apply_middleware))
    for object_id, object_terms in get_federated_visible_terms(peer, remote_user_id, content_type).items():
        if object_id in wanted and object_id not in terms:
            terms[object_id] = object_terms
    return terms


def _federated_media_filter(content_type: Any) -> dict:
    """The extra row filter a federated grant on *content_type* has to meet: ``include_media`` for a media model."""
    return {"include_media": True} if is_federated_media(content_type) else {}


def _resolve_read_permission_model():
    """Resolve configured read-permission model class lazily."""

    try:
        return apps.get_model(READ_PERMISSION_MODEL_APP_LABEL, READ_PERMISSION_MODEL_NAME)
    except LookupError:
        return None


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
    3. Direct ``AccessRight`` query (user, group, or share-token target).
       Returns metadata from the first matching row.
    4. Registered extension checkers (e.g. Dataset membership).
       Extensions are only consulted when no direct ``AccessRight`` matched.
       One that returns ``ReadAccessTerms`` carries the terms of the row it
       inherited from, ``apply_middleware`` included; a plain ``True`` grants
       de-identified read.
    5. Terms refusals registered for the object's model
       (:func:`register_terms_refusal`), applied to the grant 3 or 4 found:
       an object that cannot honour ``apply_middleware`` is denied to a caller
       whose terms carry it, the object's author excepted.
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
            right = (
                base_qs.filter(target_filter)
                .order_by(F("access_target_id").asc(nulls_last=True), "-apply_middleware")
                .only("apply_middleware")
                .first()
            )
            if right is not None:
                return _refused_under_terms(
                    user, obj, ReadAccessTerms(granted=True, apply_middleware=right.apply_middleware)
                )

    # Extension fallback — only reached when no direct AccessRight matched.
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


def get_direct_read_terms(
    user: Any, content_type: Any, object_ids, share_token: str | None = None
) -> dict[str, ReadAccessTerms]:
    """The terms of the direct ``AccessRight`` row this caller reads each of *object_ids* by, keyed by object id.

    The batch form of step 3 of :func:`get_read_access_result`, for a listing that has to agree with the per-object
    answer without a query per row: the same targets (the user, their groups, a presented share token), the same
    expiry rule and the same ranking, the caller's own row first and the de-identifying row among the rest. An object
    with no direct row is absent, which is where the per-object check goes on to extensions. Gates, extensions and
    terms refusals are not consulted, and a superuser gets what their rows say rather than the fast path.
    """
    keys = [str(object_id) for object_id in object_ids]
    if not keys:
        return {}
    return _direct_read_terms(_read_caller(user, share_token), content_type, keys)


def _direct_read_terms(caller: ReadCaller, content_type: Any, keys: list) -> dict[str, ReadAccessTerms]:
    """The direct-row terms of *caller* on the objects of *content_type* named by *keys*, in one query."""
    permission_model = _resolve_read_permission_model()
    if permission_model is None or not keys:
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
    rows = (
        permission_model.objects.filter(content_type=content_type, object_id__in=keys, can_read=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
        .filter(target_filter)
        .order_by(F("access_target_id").asc(nulls_last=True), "-apply_middleware")
        .values_list("object_id", "apply_middleware")
    )
    found: dict[str, ReadAccessTerms] = {}
    for object_id, apply_middleware in rows:
        # The first row of an object in this order is the one the per-object check takes.
        found.setdefault(object_id, ReadAccessTerms(granted=True, apply_middleware=apply_middleware))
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
    for key, terms in _direct_read_terms(caller, content_type, list(pending)).items():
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
    fast-path: federated peers are always governed by explicit grants.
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

    right = (
        permission_model.objects.filter(
            content_type=content_type,
            object_id=str(object_pk),
            can_read=True,
            federated_peer=peer,
            **_federated_media_filter(content_type),
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(Q(remote_user_id="") | Q(remote_user_id=remote_user_id))
        # A wildcard row (remote_user_id="") and an exact-user row may both
        # match; uniqueness guarantees at most one of each. Descending order
        # puts the exact row first, so the specific grant's terms win over the
        # peer-wide default.
        .order_by("-remote_user_id")
        .only("apply_middleware")
        .first()
    )

    if right is not None:
        # A peer has no local identity, so the terms refusals see no author: an object that cannot honour
        # apply_middleware is refused to a peer whose grant carries it.
        return _refused_under_terms(None, obj, ReadAccessTerms(granted=True, apply_middleware=right.apply_middleware))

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


def can_write_object(user: Any, obj: Any) -> bool:
    """Return True when user may write the object.

    Grants access to superusers and the object author (via can_modify_object),
    and also to any user or group that holds an active (non-expired) can_write
    AccessRight for the object.
    """

    if can_modify_object(user=user, obj=obj):
        return True

    permission_model = _resolve_read_permission_model()
    if permission_model is None:
        return False

    manager = getattr(permission_model, "objects", None)
    if manager is None:
        return False

    object_pk = getattr(obj, "pk", None)
    if object_pk is None:
        return False

    user_id = getattr(user, "pk", None)
    if user_id is None or not getattr(user, "is_authenticated", False):
        return False

    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    now = timezone.now()

    target_filter = Q(access_target_id=user_id)
    group_ids = list(user.groups.values_list("id", flat=True))
    if group_ids:
        target_filter |= Q(access_target_group_id__in=group_ids)

    return (
        manager.filter(
            content_type=content_type,
            object_id=str(object_pk),
            can_write=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(target_filter)
        .exists()
    )


def can_annotate_object(
    user: Any,
    obj: Any,
    share_token: str | None = None,
    annotator: str | None = None,
) -> bool:
    """Return True when user may add personal annotations to obj.

    Lower bar than write access: object authorship or any read right suffices.
    Superusers and object authors are always granted (via can_modify_object).

    Share-token access additionally requires a non-empty *annotator* identifier
    so that annotations can be attributed to a named person rather than the
    anonymous token holder.  If a share_token is supplied but annotator is
    absent or blank the function returns False.

    No annotation endpoint accepts ``share_token`` today, so the token branch
    is currently unreachable from the live API; the validation stays in place
    as the contract for the eventual share-token annotation flow.  See
    ROADMAP — *Annotations — wire share-token attribution end-to-end*.
    """
    if share_token and not (annotator or "").strip():
        return False
    return can_modify_object(user=user, obj=obj) or can_read_object(user=user, obj=obj, share_token=share_token)


def ensure_can_annotate_object(
    user: Any,
    obj: Any,
    share_token: str | None = None,
    annotator: str | None = None,
) -> None:
    """Raise HttpError(400/403) if user may not annotate obj.

    400 when a share_token is provided without an annotator identifier.
    403 when access is simply not granted.
    """
    if share_token and not (annotator or "").strip():
        raise HttpError(
            400,
            "An annotator identifier is required when accessing via a share token",
        )
    if not can_annotate_object(user=user, obj=obj, share_token=share_token, annotator=annotator):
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
