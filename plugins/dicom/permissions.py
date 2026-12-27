"""Read-permission extension: an attached study inherits its parent's access.

``can_read_via_attachment`` is registered as a ``can_read_object`` extension
in ``plugins.dicom.apps.DicomConfig.ready()``, mirroring the media app's
extension of the same name. A ``DicomStudy`` attached to a parent object
(typically the ``Recording`` acquired in the same session) is readable by
anyone who can read that parent — from any source: a direct ``AccessRight``
on the parent, dataset share inheritance, or a share token — except where the
parent is read under de-identifying terms and the study is stored as uploaded.
``read_via_attachment_batch`` is the same rule for a page of studies and has to
grant what the extension grants each one.
"""

from epicurrents.permissions import ReadAccessTerms


def study_hidden_from_reader(user, obj, share_token: str | None = None) -> bool:
    """Read-visibility gate: a trashed study resolves as readable for nobody but superusers.

    Registered in ``DicomConfig.ready()``. A field of the row, so it needs no batch form.
    """
    return obj.deleted_at is not None


def can_read_via_attachment(user, obj, share_token: str | None = None):
    """Return a ReadAccessTerms granting read on a DicomStudy via its attachment.

    Called automatically by ``can_read_object`` through the extension
    registry. Applies only to active (non-trashed) ``DicomStudy`` instances
    attached to a parent the caller can read; everything else yields
    ``granted=False`` so other extensions and the default deny still apply.
    Grants on the parent's terms. DICOM bytes never pass through the EDF
    sanitization pipeline, but the flag still decides two things: annotation
    text on the study is withheld from a caller who reads the parent under
    ``apply_middleware`` (``annotations/redaction.py``), and such a caller gets
    nothing from a study stored as uploaded (``deidentification_version`` null,
    which is how ``DICOM_DEIDENTIFY_ON_INGEST`` off stores it), since that study
    would hand them in full the patient details the parent's grant withholds.
    """
    from epicurrents.permissions import get_read_access_result
    from plugins.dicom.models import DicomStudy
    from recordings.models import Recording

    if not isinstance(obj, DicomStudy):
        return ReadAccessTerms(granted=False)
    # A trashed study is never readable, not even through its parent.
    if obj.deleted_at is not None:
        return ReadAccessTerms(granted=False)
    # GenericForeignKey; None when unattached or the target row is gone.
    parent = obj.attachment
    if parent is None:
        return ReadAccessTerms(granted=False)
    # FAILED-recording hiding: a failed upload is visible only to its author
    # and superusers. A grantee can still hold a stale can_read AccessRight on
    # a recording that later failed, which can_read_object below would resolve
    # as readable, so deny here to keep attached studies from becoming a side
    # channel around the hiding rule. Mirrors media.permissions.
    if isinstance(parent, Recording) and parent.status == Recording.Status.FAILED:
        is_author = bool(user and getattr(user, "is_authenticated", False) and parent.author_id == user.pk)
        is_superuser = bool(user and getattr(user, "is_superuser", False))
        if not (is_author or is_superuser):
            return ReadAccessTerms(granted=False)
    terms = get_read_access_result(user, parent, share_token=share_token)
    if not terms.granted:
        return ReadAccessTerms(granted=False)
    if terms.apply_middleware and obj.deidentification_version is None:
        return ReadAccessTerms(granted=False)
    return ReadAccessTerms(granted=True, apply_middleware=terms.apply_middleware)


def can_annotate_via_attachment(user, obj) -> bool:
    """Whether the right to annotate the object a ``DicomStudy`` is attached to reaches the attachment.

    Registered with ``register_annotate_permission_extension``. That the caller reads *obj* is the resolver's own
    check, which goes through :func:`can_read_via_attachment` and keeps its rules.
    """
    from epicurrents.permissions import can_annotate_object
    from plugins.dicom.models import DicomStudy

    if not isinstance(obj, DicomStudy):
        return False
    parent = obj.attachment
    return parent is not None and can_annotate_object(user=user, obj=parent)


def read_via_attachment_batch(caller, objects) -> dict[str, ReadAccessTerms]:
    """The batch form of :func:`can_read_via_attachment`: the parent's terms per id of the studies *caller* reads so.

    Registered beside the extension for ``get_read_access_results``, and held to it by
    ``plugins/dicom/tests/test_batch_read_parity.py``. The parents of the batch are loaded and decided together
    through :func:`epicurrents.attachments.attached_parent_terms`; the trashed-study, FAILED-parent and
    stored-as-uploaded rules are then applied as the per-object form applies them.
    """
    from epicurrents.attachments import attached_parent_terms
    from plugins.dicom.models import DicomStudy
    from recordings.models import Recording

    studies = [obj for obj in objects if isinstance(obj, DicomStudy) and obj.deleted_at is None]
    if not studies:
        return {}
    by_key = {str(study.pk): study for study in studies}
    user = caller.user
    is_superuser = bool(user and getattr(user, "is_superuser", False))
    found = {}
    for key, (parent, terms) in attached_parent_terms(caller, studies).items():
        # A FAILED parent conveys nothing to anyone but its author and superusers, whatever grant is still held on it.
        failed = isinstance(parent, Recording) and parent.status == Recording.Status.FAILED
        if failed and not (is_superuser or (caller.user_id is not None and parent.author_id == caller.user_id)):
            continue
        if terms.apply_middleware and by_key[key].deidentification_version is None:
            continue
        found[key] = ReadAccessTerms(granted=True, apply_middleware=terms.apply_middleware)
    return found


def attachment_read_candidate_ids(user, content_type):
    """The listing's batch answer for :func:`can_read_via_attachment`: studies attached to a parent the user might read.

    Nothing of another model, since the extension grants only a ``DicomStudy``. For studies, the live studies whose
    parent is a candidate of its own type or authored by the user, through
    :func:`epicurrents.attachments.attached_read_candidate_ids`, which keeps every study on a parent type it cannot
    narrow and answers with a queryset. The failed-parent and stored-as-uploaded refusals are left to the per-row
    check, which a candidate still meets.
    """
    from epicurrents.attachments import attached_read_candidate_ids
    from plugins.dicom.models import DicomStudy

    if content_type.model_class() is not DicomStudy:
        return set()
    return attached_read_candidate_ids(user, DicomStudy.objects.filter(deleted_at__isnull=True))
