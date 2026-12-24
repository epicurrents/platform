"""Shared federation domain operations for the REST API and management commands.

The Ninja endpoints and the federation management commands both call these
functions, so the SSRF guard, the trust gate, the object-level share check, and
the audited writes have a single implementation instead of drifting between an
API copy and a CLI copy. Request-layer concerns stay with the caller: the API
keeps session-CSRF and superuser gating in its endpoints, and the CLI assumes
operator authority (shell access). Each function raises
:class:`FederationServiceError` on a domain failure — the API maps it to
``HttpError``, the CLI to ``CommandError`` — and annotates the current audited
scope via :func:`activity.audit.log_activity`, which no-ops when there is none.
"""

import base64
import hashlib
import logging
from datetime import UTC

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from activity.audit import log_activity
from epicurrents.assessment import normalise_assessment
from epicurrents.granting import (
    confer_refusal,
    conferrable_rights,
    lock_object_rows,
    log_amplification_refused,
    share_refusal,
)
from epicurrents.models import AccessRight
from epicurrents.permissions import is_federated_media, is_integer_key
from federation.auth import fetch_peer_public_key
from federation.models import FederatedPeer

logger = logging.getLogger(__name__)


class FederationServiceError(Exception):
    """Domain-level failure carrying an HTTP-style status code and a message.

    The code lets the API layer raise a matching ``HttpError`` while the CLI
    layer surfaces the message as a ``CommandError``; neither layer has to know
    the other's error convention.
    """

    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def key_fingerprint(public_key_b64: str) -> str:
    """SHA-256 hex fingerprint of an Ed25519 public key given as URL-safe base64url.

    The fingerprint is what a peer administrator reads out-of-band to confirm a
    key before it is trusted; comparing full keys would work too, but a hash is
    shorter to transcribe and matches the TOFU-verification workflow.
    """
    padded = public_key_b64 + "=" * (-len(public_key_b64) % 4)
    raw = base64.urlsafe_b64decode(padded.encode())
    return hashlib.sha256(raw).hexdigest()


def _normalize_fingerprint(fp: str) -> str:
    return fp.strip().lower().replace(":", "").replace(" ", "")


def get_peer_by_ref(ref: str) -> FederatedPeer:
    """Resolve a peer by numeric id or exact URL. Raises if none matches."""
    ref = ref.strip()
    peer = None
    if is_integer_key(ref):
        peer = FederatedPeer.objects.filter(pk=int(ref)).first()
    if peer is None:
        peer = FederatedPeer.objects.filter(url=ref.rstrip("/")).first()
    if peer is None:
        raise FederationServiceError(404, f"Federated peer not found: {ref}")
    return peer


def register_peer(*, url: str, display_name: str = "", added_by=None) -> FederatedPeer:
    """Register a peer by URL, fetching its public key. Created untrusted.

    The key fetch runs through the SSRF guard and strict-TLS context in
    ``fetch_peer_public_key``, so a URL that resolves to a private / special-use
    address is refused here. Trust is a separate, explicit step
    (:func:`set_peer_trust`).
    """
    url = url.strip().rstrip("/")
    if not url.startswith("https://"):
        raise FederationServiceError(400, "Peer URL must use HTTPS.")
    if FederatedPeer.objects.filter(url=url).exists():
        raise FederationServiceError(409, "A peer with this URL already exists.")

    try:
        key_b64, next_key_b64 = fetch_peer_public_key(url)
    except ValueError as exc:
        raise FederationServiceError(502, str(exc))

    with transaction.atomic():
        peer = FederatedPeer.objects.create(
            url=url,
            display_name=display_name,
            public_key=key_b64,
            public_key_next=next_key_b64,
            public_key_fetched_at=timezone.now(),
            is_trusted=False,
            added_by=added_by,
        )
        log_activity(verb="federation.peer.create", target=peer)
    return peer


def set_peer_trust(peer: FederatedPeer, *, trusted: bool, expected_fingerprint: str | None = None) -> FederatedPeer:
    """Set a peer's trust flag. When trusting, an ``expected_fingerprint`` is verified first.

    Passing the fingerprint the peer administrator confirmed out-of-band turns
    the TOFU verification from a documented manual step into an enforced one —
    the trust flip fails if the stored key does not match.
    """
    if trusted and expected_fingerprint:
        actual = key_fingerprint(peer.public_key)
        if _normalize_fingerprint(expected_fingerprint) != actual:
            raise FederationServiceError(
                400,
                f"Fingerprint mismatch: peer key fingerprint is {actual}. Refusing to trust.",
            )
    peer.is_trusted = trusted
    with transaction.atomic():
        peer.save()
        log_activity(
            verb="federation.peer.update",
            target=peer,
            metadata={"fields_updated": ["is_trusted"]},
        )
    return peer


def set_peer_display_name(peer: FederatedPeer, display_name: str) -> FederatedPeer:
    """Update a peer's human label."""
    peer.display_name = display_name
    with transaction.atomic():
        peer.save()
        log_activity(
            verb="federation.peer.update",
            target=peer,
            metadata={"fields_updated": ["display_name"]},
        )
    return peer


def refresh_peer_key(peer: FederatedPeer) -> tuple[FederatedPeer, bool]:
    """Re-fetch the peer's public key. Returns ``(peer, key_changed)``.

    A changed key is the normal outcome of a peer rotation, but it is also how a
    man-in-the-middle would manifest, so a change is logged at WARNING with both
    fingerprints regardless of whether we proceed with the overwrite.
    """
    try:
        key_b64, next_key_b64 = fetch_peer_public_key(peer.url)
    except ValueError as exc:
        raise FederationServiceError(502, str(exc))

    key_changed = bool(peer.public_key) and key_b64 != peer.public_key
    if key_changed:
        logger.warning(
            "Federation peer key changed on refresh: peer=%s (id=%d) old=%s... new=%s...",
            peer.url,
            peer.pk,
            peer.public_key[:12],
            key_b64[:12],
        )
    if next_key_b64 != peer.public_key_next:
        logger.info(
            "Federation peer next-key updated: peer=%s (id=%d) value=%s",
            peer.url,
            peer.pk,
            next_key_b64[:12] + "..." if next_key_b64 else "(cleared)",
        )

    peer.public_key = key_b64
    peer.public_key_next = next_key_b64
    peer.public_key_fetched_at = timezone.now()
    with transaction.atomic():
        peer.save()
        log_activity(
            verb="federation.peer.refresh_key",
            target=peer,
            metadata={"key_changed": key_changed},
        )
    return peer, key_changed


def delete_peer(peer: FederatedPeer) -> None:
    """Remove a peer, cascading to every grant that targets it."""
    with transaction.atomic():
        log_activity(verb="federation.peer.delete", target=peer)
        peer.delete()


def _resolve_object(content_type, object_id, *, every: bool = False):
    """The object a grant names, or ``None`` when it does not exist or the key cannot name one.

    A trashed object (``deleted_at`` set) counts as missing, since no grant on it would convey anything, unless
    *every*: a grant already given stays the author's to manage whatever became of its object.
    """
    model_class = content_type.model_class()
    if model_class is None:
        return None
    try:
        obj = model_class._base_manager.filter(pk=object_id).first()
    except (TypeError, ValueError, ValidationError):
        # A key of the wrong shape for the model names no object; answered as a missing one, not a 500.
        return None
    if obj is not None and not every and getattr(obj, "deleted_at", None) is not None:
        return None
    return obj


#: One answer for an object that does not exist and one the giver may not share, so the grant endpoint is no
#: existence test for every model addressed by key.
_NO_OBJECT = "Object not found."


def create_grant(
    *,
    giver,
    peer: FederatedPeer,
    content_type,
    object_id,
    remote_user_id: str = "",
    can_read: bool = True,
    can_write: bool = False,
    can_share: bool = False,
    apply_middleware: bool | None = None,
    include_media: bool = False,
    expires_at=None,
    assessment_reference: str = "",
    assessment_date=None,
    ip: str | None = None,
) -> AccessRight:
    """Create a federation grant on an object for a peer (optionally a specific remote user).

    The same delegation cap as every local grant surface (:mod:`epicurrents.granting`): ``giver`` must be the
    object's author, a superuser, or hold an active ``can_share`` row on it, and a delegate confers no more than
    they hold. Raw bytes (``apply_middleware=False``) only from a giver served the object raw, and no expiry beyond
    the rows the grant rests on. A registered share guard refuses the grant (409). A missing object and one the
    giver may not share are answered alike (404).

    A federated grant carries read and nothing else: no federated route honours write or share, and a row holding
    them would go live the day one did, so both are refused (400). The peer must be trusted (409): a grant waiting
    on an untrusted peer would go live the moment someone trusted it, for a reason that had nothing to do with it.

    ``apply_middleware`` left as ``None`` applies the fail-safe default for cross-instance sharing: ``True``, so
    EDF/BDF bytes served under the grant pass through the de-identification pipeline. ``include_media`` is the
    giver's acknowledgement that media files go to the peer unchanged, since no pass applies to them: a direct
    grant on a media file requires it (400), and a grant on a dataset conveys its media members only with it. An
    empty ``remote_user_id`` is the wildcard "any authenticated user from that peer". ``assessment_reference`` and
    ``assessment_date`` record the giver's contextual assessment where one exists, both or neither; see
    :mod:`epicurrents.assessment`. ``ip`` goes to the security log with a refusal.
    """
    if can_write or can_share:
        raise FederationServiceError(400, "A federated grant carries read only; write and share are not honoured.")
    if not can_read:
        raise FederationServiceError(400, "At least one permission flag must be set.")
    if not peer.is_trusted:
        raise FederationServiceError(409, "The peer is not trusted. Trust it before granting it access.")

    obj = _resolve_object(content_type, object_id)
    if obj is None:
        raise FederationServiceError(404, _NO_OBJECT)
    rights = conferrable_rights(giver, obj)
    if not (rights.unrestricted or rights.can_share):
        raise FederationServiceError(404, _NO_OBJECT)
    refusal = share_refusal(obj)
    if refusal:
        raise FederationServiceError(409, refusal)
    if is_federated_media(content_type) and not include_media:
        raise FederationServiceError(
            400, "A media file reaches the peer unchanged. Set include_media to acknowledge that and grant it."
        )

    expires_at = _aware(expires_at)
    assessment_reference, assessment_date = _assessment_values(assessment_reference, assessment_date)
    # A federated grant crosses to another controller, so de-identification is
    # on unless explicitly declined. The model default agrees; the explicit
    # resolution stays so that a None from the API means "the safe choice"
    # here rather than "whatever the model says".
    apply_middleware = True if apply_middleware is None else apply_middleware
    refused = confer_refusal(
        rights, can_read=True, can_write=False, apply_middleware=apply_middleware, expires_at=expires_at
    )
    if refused is not None:
        log_amplification_refused(giver, obj, refused, ip=ip)
        raise FederationServiceError(403, "You cannot confer rights beyond those you hold on this object.")

    fields = {
        "content_type": content_type,
        "object_id": str(obj.pk),
        "access_giver": giver,
        "federated_peer": peer,
        "remote_user_id": remote_user_id,
        "can_read": True,
        "can_write": False,
        "can_share": False,
        "apply_middleware": apply_middleware,
        "include_media": include_media,
        "expires_at": expires_at,
        "assessment_reference": assessment_reference,
        "assessment_date": assessment_date,
    }

    if AccessRight.objects.filter(
        content_type=content_type,
        object_id=str(obj.pk),
        federated_peer=peer,
        remote_user_id=remote_user_id,
    ).exists():
        raise FederationServiceError(
            409, "A grant for this peer and remote user already exists on the object. Revoke it first."
        )

    try:
        with transaction.atomic():
            grant = AccessRight.objects.create(**fields)
            log_activity(verb="federation.grant.create", target=grant)
    except IntegrityError as exc:
        # Race backstop: the per-target uniqueness constraint catches a
        # concurrent duplicate the pre-check above ran too early to see.
        raise FederationServiceError(
            409, "A grant for this peer and remote user already exists on the object. Revoke it first."
        ) from exc
    return grant


def _assessment_values(reference, assessment_date):
    try:
        return normalise_assessment(reference, assessment_date)
    except ValueError as exc:
        raise FederationServiceError(400, str(exc)) from exc


def get_grant(grant_id: int) -> AccessRight:
    """Resolve a federation grant (an AccessRight with a peer target) by id."""
    grant = AccessRight.objects.filter(pk=grant_id, federated_peer__isnull=False).first()
    if grant is None:
        raise FederationServiceError(404, "Grant not found.")
    return grant


def _granted_object(grant: AccessRight):
    """The object *grant* is on, or ``None`` when it no longer exists."""
    return _resolve_object(grant.content_type, grant.object_id, every=True)


def _require_grant_control(grant: AccessRight, actor):
    """Require *actor* to be the grant's giver, the author of its object or a superuser; return the object.

    The author decides who reads their object, so a grant a delegate gave on it is theirs to revoke or change too,
    not only the delegate's. ``actor=None`` is a trusted system/operator caller (a management command run with shell
    access); the authority check applies only to request-layer users.
    """
    obj = _granted_object(grant)
    if actor is None or getattr(actor, "is_superuser", False) or grant.access_giver_id == actor.pk:
        return obj
    if obj is not None and getattr(obj, "author_id", None) == actor.pk:
        return obj
    raise FederationServiceError(403, "You do not have permission to modify this grant.")


def grants_visible_to(user):
    """The federation grants *user* gave, and those on objects *user* authored, newest first.

    The author sees every grant reaching a peer from their object, whoever gave it, which is what lets them revoke
    one. Grants are few next to objects, so the authorship is resolved per content type over the grants' objects.
    """
    grants = list(
        AccessRight.objects.filter(federated_peer__isnull=False)
        .select_related("content_type")
        .order_by("-created_at", "-pk")
    )
    others: dict = {}
    for grant in grants:
        if grant.access_giver_id != user.pk:
            others.setdefault(grant.content_type, set()).add(grant.object_id)
    authored: set = set()
    for content_type, object_ids in others.items():
        model = content_type.model_class()
        if model is None or not any(field.attname == "author_id" for field in model._meta.concrete_fields):
            continue
        keys = object_ids
        if model._meta.pk.get_internal_type() in ("AutoField", "BigAutoField", "IntegerField", "BigIntegerField"):
            keys = {key for key in object_ids if is_integer_key(key)}
        for pk in model._base_manager.filter(pk__in=keys, author_id=user.pk).values_list("pk", flat=True):
            authored.add((content_type.pk, str(pk)))
    return [
        grant
        for grant in grants
        if grant.access_giver_id == user.pk or (grant.content_type_id, grant.object_id) in authored
    ]


def revoke_grant(*, grant: AccessRight, actor) -> None:
    """Revoke a grant. The original giver, the object's author or a superuser may."""
    _require_grant_control(grant, actor)
    with transaction.atomic():
        if grant.pk not in lock_object_rows(grant.content_type_id, grant.object_id):
            raise FederationServiceError(404, "Grant not found.")
        log_activity(verb="federation.grant.revoke", target=grant)
        grant.delete()


def _aware(expires_at):
    """*expires_at* with a time zone, the server's where the client sent none; ``None`` stays ``None``.

    A time at the edge of the calendar has no counterpart in UTC, which is what is stored, and is refused (400).
    """
    if expires_at is None:
        return None
    try:
        if timezone.is_naive(expires_at):
            expires_at = timezone.make_aware(expires_at)
        expires_at.astimezone(UTC)
    except OverflowError as error:
        raise FederationServiceError(400, "The expiry is out of range.") from error
    return expires_at


def renew_grant(*, grant: AccessRight, actor, expires_at, ip: str | None = None) -> AccessRight:
    """Set a grant's expiry. The original giver, the object's author or a superuser may.

    ``expires_at=None`` makes the grant non-expiring. This is the only update path for ``AccessRight.expires_at``
    on the federation surface. Bringing the expiry forward narrows the grant and is always allowed, an over-cap grant
    from before the cap included, so its giver can shorten what they cannot revoke for a reason of their own.
    Anything else extends the grant, which shares the object again, so it is held to what creation asks: the peer
    must be trusted (409), no share guard may hold the object (409), and a giver who is neither the author nor a
    superuser must still hold share authority on it with the new expiry inside the rows the grant rests on now (403).
    A delegate whose own right was revoked or has run out cannot keep extending the grants they gave, and an object in
    the trash is a missing one (404), as it is to creation. A naive *expires_at* is read in the server's time zone.
    """
    obj = _require_grant_control(grant, actor)
    expires_at = _aware(expires_at)
    narrows = expires_at is not None and (grant.expires_at is None or expires_at <= grant.expires_at)
    if not narrows:
        if obj is None or getattr(obj, "deleted_at", None) is not None:
            raise FederationServiceError(404, _NO_OBJECT)
        peer = grant.federated_peer
        if peer is not None and not peer.is_trusted:
            raise FederationServiceError(409, "The peer is not trusted. Trust it before renewing its access.")
        refusal = share_refusal(obj)
        if refusal:
            raise FederationServiceError(409, refusal)
    if actor is not None and not narrows:
        rights = conferrable_rights(actor, obj)
        if not (rights.unrestricted or rights.can_share):
            raise FederationServiceError(403, "You may no longer share this object, so you cannot renew its grant.")
        refused = confer_refusal(
            rights,
            can_read=grant.can_read,
            can_write=grant.can_write,
            apply_middleware=grant.apply_middleware,
            expires_at=expires_at,
        )
        if refused is not None:
            log_amplification_refused(actor, obj, refused, ip=ip)
            raise FederationServiceError(403, "You cannot confer rights beyond those you hold on this object.")
    grant.expires_at = expires_at
    with transaction.atomic():
        grant.save(update_fields=["expires_at"])
        # No metadata: AccessRight is tracked, so this save records the
        # expires_at from/to in the linked ObjectChangeLog already.
        log_activity(verb="federation.grant.renew", target=grant)
    return grant


def record_assessment(*, grant: AccessRight, actor, reference: str, assessment_date) -> AccessRight:
    """Record, update or clear the giver's contextual assessment on a grant.

    The original giver, the object's author or a superuser may. Both values or neither: an empty
    reference with no date clears the record.
    """
    _require_grant_control(grant, actor)
    grant.assessment_reference, grant.assessment_date = _assessment_values(reference, assessment_date)
    with transaction.atomic():
        grant.save(update_fields=["assessment_reference", "assessment_date", "modified_at"])
        log_activity(
            verb="federation.grant.assess", target=grant, metadata={"assessed": bool(grant.assessment_reference)}
        )
    return grant
