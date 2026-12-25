"""The one world every cell of the route matrix is sent against: the objects, the caller classes and the states.

A recording R (EDF with meta and one channel row), a media file M attached to R, a dataset D holding both, a collection, a
tag, one of each annotation type on R and on M, an event on R written by the write grantee, a code and one audited change
row. Every other object is authored by one user. A grantee class holds the same row on
R, M and D, except ``dsr`` and ``rcr``, which hold a row on D or R alone, so a cell differs between those callers only
through the role, and between states only through the state.

The strings :meth:`World.needles` returns are read back from the world's own rows, so a needle cannot drift from what
was planted, and a body naming one of them is recorded against the cell. A needle in a cell is a disclosure the table
pins: a de-identified reader's cell must never gain annotation text, and nobody but a manager's cell may gain a share
token. The contract test checks that every needle is served to somebody, or is named in :data:`NEVER_SERVED` and served
to nobody, so a needle that can no longer fire fails rather than passing in silence.
"""

from dataclasses import dataclass, field

from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from epicurrents.models import AccessRight

# Column order of the expected tables. Each caller's grant shape is in ``build_world``.
CALLERS: tuple[str, ...] = (
    "anon",  # no session
    "unr",  # signed in, no grant
    "stf",  # staff, no grant
    "rd",  # de-identifying direct row on R, M and D
    "raw",  # raw direct rows
    "grp",  # de-identifying group row
    "dsr",  # de-identifying read on D only
    "rcr",  # de-identifying read on R only
    "wr",  # read + write rows (de-identifying)
    "wo",  # write rows without read
    "shr",  # read + share rows (de-identifying)
    "tok",  # share token: R's, M's or D's by route
    "xtok",  # another object's share token: D's on R's and M's routes, R's on M's and D's
    # A share token that conveys nothing on the route: M's on R's and D's routes, an empty dataset's on M's and the
    # annotations'.
    "ntok",
    "auth",  # author of everything
    "su",  # superuser
)

STATES: tuple[str, ...] = ("ready", "failed", "trashed", "gated", "media_trashed", "ds_trashed", "lapsed")

TOKENS = {"R": "tok-rec-matrix-0123456789", "M": "tok-med-matrix-0123456789", "D": "tok-ds-matrix-0123456789"}
#: The token of a dataset that holds nothing, so that it conveys nothing whatever it is presented for.
EMPTY_TOKEN = "tok-empty-matrix-0123456789"
MEDIA_BYTES = b"%PDF-1.4 route-matrix"
AUTHOR_EMAIL = "author-email@matrix.test"

# Needles nobody may be served, with the reason. Every other needle must be served to somebody in ``ready``; one in
# this list must be served to nobody in any state.
NEVER_SERVED: dict[str, str] = {
    "fhash": "file_hash is served to nobody (de-identification rule)",
    "m_fhash": "file_hash is served to nobody (de-identification rule)",
    "path": "a stored file's path on disk is served to nobody",
    "anname": "Annotation.name is not serialised; a body carrying it would be a new disclosure",
    "m_anname": "Annotation.name is not serialised; a body carrying it would be a new disclosure",
    "tok_m": "no route lists a media file's access rights; M's token is only ever presented",
}
# ``file_hash`` is served to nobody; unique values make it a needle.
REC_FILE_HASH = "f1" * 32
MEDIA_FILE_HASH = "f2" * 32


def _ct(obj) -> ContentType:
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _grant(obj, giver, *, target=None, group=None, token=None, read=True, write=False, share=False, mw=True):
    return AccessRight.objects.create(
        content_type=_ct(obj),
        object_id=str(obj.pk),
        access_giver=giver,
        access_target=target,
        access_target_group=group,
        public_share_token=token,
        can_read=read,
        can_write=write,
        can_share=share,
        apply_middleware=mw,
    )


@dataclass
class World:
    """Handles to the world's objects, for filling path parameters and request bodies."""

    rec: object
    content: bytes
    media: object
    dataset: object
    folder: object
    d_item: object
    coll: object
    other_coll: object
    c_item: object
    tag: object
    other_tag: object
    t_item: object
    event: object
    label: object
    annotation: object
    interruption: object
    grantee_event: object
    change_id: int
    code: object
    group: object
    tmp_path: object = None
    callers: dict = field(default_factory=dict)
    rights: dict = field(default_factory=dict)

    @property
    def rec_hash(self) -> str:
        """R's public hash, the identifier its routes take."""
        return self.rec.stored_name.split(".")[0]

    def needles(self) -> tuple[tuple[str, bytes], ...]:
        """(label, bytes) pairs whose presence in a body is recorded against the cell, read from the world's rows."""
        from activity.models import ObjectChangeLog
        from annotations.models import Annotation, Event, Label
        from recordings.models import Recording, SignalInfo

        rec = Recording.objects.get(pk=self.rec.pk)
        channel = SignalInfo.objects.get(meta__object_id=str(rec.pk), index=0)
        author = self.callers["auth"]

        def on(model, target, **filters):
            return model.objects.get(
                target_content_type=_ct(target), target_object_id=str(target.pk), author=author, **filters
            )

        pairs = (
            ("rhash", self.rec_hash),
            ("mhash", self.media.content_hash),
            ("orig", rec.original_name),
            ("morig", self.media.original_name.rsplit(".", 1)[0]),
            ("perr", rec.processing_error),
            ("src", channel.source_label),
            ("src_tt", channel.source_transducer_type),
            ("src_pf", channel.source_prefiltering),
            ("src_pu", channel.source_physical_unit),
            ("evname", self.event.name),
            ("lbname", self.label.name),
            ("anname", self.annotation.name),
            ("antext", self.annotation.content["text"]),
            ("m_evname", on(Event, self.media).name),
            ("m_lbname", on(Label, self.media).name),
            ("m_anname", on(Annotation, self.media).name),
            ("m_antext", on(Annotation, self.media).content["text"]),
            ("g_evname", self.grantee_event.name),
            ("chg", ObjectChangeLog.objects.get(pk=self.change_id).after_hash),
            ("fhash", rec.file_hash),
            ("m_fhash", self.media.file_hash),
            ("path", str(self.tmp_path)),
            ("ds", self.dataset.object_hash),
            ("dsname", self.dataset.name),
            ("folder", self.folder.name),
            ("coll", self.coll.name),
            ("tag", self.tag.name),
            ("uname", author.username),
            ("email", author.email),
            ("tok_r", TOKENS["R"]),
            ("tok_m", TOKENS["M"]),
            ("tok_d", TOKENS["D"]),
        )
        return tuple((label, value.encode()) for label, value in pairs)


def build_world(make_user, make_superuser, tmp_path, state: str) -> World:
    """Create the world in ``state``. Every object is fresh; the caller's transaction owns them."""
    from activity.models import Activity, ObjectChangeLog
    from activity.system_activity import with_system_activity
    from annotations.models import Annotation, Code, Event, Interruption, Label
    from library.models import Collection, CollectionItem, Dataset, DatasetFolder, DatasetItem, Tag, TaggedItem
    from media.models import MediaFile
    from recordings.metadata import refresh_signal_metadata
    from recordings.models import Recording, SignalInfo
    from recordings.tests.test_serve_pipeline_parity import _make_recording_with_meta

    if state not in STATES:
        raise ValueError(f"unknown state {state!r}")

    author = make_user(username="matrix_author", email=AUTHOR_EMAIL)
    rec, _header, _data, content = _make_recording_with_meta(author, tmp_path)
    Recording.objects.filter(pk=rec.pk).update(
        file_hash=REC_FILE_HASH, original_name="original-name-matrix.edf", processing_error="processing-error-text"
    )
    rec.refresh_from_db()
    refresh_signal_metadata(rec)
    SignalInfo.objects.filter(meta__object_id=str(rec.pk), index=0).update(
        source_label="source-label-text",
        source_transducer_type="source-transducer-text",
        source_prefiltering="source-prefilter-text",
        source_physical_unit="srcunit",
    )
    _grant(rec, author, target=author, write=True, share=True, mw=False)

    media_path = tmp_path / "clip.pdf"
    media_path.write_bytes(MEDIA_BYTES)
    media = MediaFile.objects.create(
        author=author,
        media_type=MediaFile.MediaType.DOCUMENT,
        original_name="secret-name.pdf",
        stored_name="MEDIAMATRIXMEDIAMATRIXMEDIAMATR.pdf",
        file_extension=".pdf",
        file_size=len(MEDIA_BYTES),
        file_path=str(media_path),
        file_hash=MEDIA_FILE_HASH,
        content_hash="MEDIAMATRIXMEDIAMATRIXMEDIAMATR",
        attachment_content_type=_ct(rec),
        attachment_object_id=str(rec.pk),
    )
    _grant(media, author, target=author, write=True, share=True, mw=False)

    dataset = Dataset.objects.create(author=author, name="dataset-name-matrix")
    _grant(dataset, author, target=author, write=True, share=True, mw=False)
    folder = DatasetFolder.objects.create(dataset=dataset, name="folder-name-matrix")
    d_item = DatasetItem.objects.create(dataset=dataset, content_type=_ct(rec), object_id=str(rec.pk), folder=folder)
    DatasetItem.objects.create(dataset=dataset, content_type=_ct(media), object_id=str(media.pk))

    coll = Collection.objects.create(author=author, name="collection-name-matrix")
    # An empty one, so that moving R's item to it writes a row.
    other_coll = Collection.objects.create(author=author, name="elsewhere-matrix")
    c_item = CollectionItem.objects.create(collection=coll, content_type=_ct(rec), object_id=str(rec.pk))
    tag = Tag.objects.create(author=author, name="tag-name-matrix")
    t_item = TaggedItem.objects.create(tag=tag, content_type=_ct(rec), object_id=str(rec.pk))

    # A second tag, on M alone: whoever reads M sees it and R does not carry it, so tagging R with it writes a row.
    other_tag = Tag.objects.create(author=author, name="other-label-matrix")
    TaggedItem.objects.create(tag=other_tag, content_type=_ct(media), object_id=str(media.pk))
    _grant(Dataset.objects.create(author=author, name="nothing-inside"), author, token=EMPTY_TOKEN)

    on_rec = {"author": author, "target_content_type": _ct(rec), "target_object_id": str(rec.pk)}
    event = Event.objects.create(
        name="changelog-before-text", timestamp=0.1, duration=0.1, object_hash="E" * 32, **on_rec
    )
    # One audited change, so the changelog lists a row and the rollback routes address one. Its ``after_hash`` is a
    # needle: a cell carrying it was listed the change.
    with with_system_activity("matrix.seed", interface=Activity.Interface.COMMAND, actor=author):
        event.name = "ev-secret"
        event.save()
    change_id = ObjectChangeLog.objects.filter(object_id=str(event.pk)).latest("pk").pk
    label = Label.objects.create(name="lab-secret", object_hash="L" * 32, **on_rec)
    annotation = Annotation.objects.create(
        name="ann-secret", content={"text": "rec-annotation-body"}, object_hash="A" * 32, **on_rec
    )
    interruption = Interruption.objects.create(timestamp=0.1, duration=0.1, object_hash="I" * 32, **on_rec)
    code = Code.objects.create(content_type=_ct(event), object_id=str(event.pk), standard="custom", value="v")

    # The same annotation types on the attachment: an attachment is read on its parent's terms, so a reader whose
    # grant withholds text on R must not read it on M either.
    on_media = {"author": author, "target_content_type": _ct(media), "target_object_id": str(media.pk)}
    Event.objects.create(name="media-event-text", timestamp=0.1, duration=0.1, object_hash="F" * 32, **on_media)
    Label.objects.create(name="media-label-text", object_hash="M" * 32, **on_media)
    Annotation.objects.create(
        name="media-annotation-text", content={"text": "media-annotation-body"}, object_hash="B" * 32, **on_media
    )

    callers = {"auth": author}
    for name in ("unr", "rd", "raw", "grp", "dsr", "rcr", "wr", "wo", "shr"):
        callers[name] = make_user(username=f"matrix_{name}")
    # An event the write grantee wrote on R: a non-author's own annotation, for the by-hash routes' ``[grantee's]``
    # rows and for what other readers see of it.
    grantee_event = Event.objects.create(
        name="grantee-event-text",
        timestamp=0.3,
        duration=0.1,
        object_hash="G" * 32,
        author=callers["wr"],
        target_content_type=_ct(rec),
        target_object_id=str(rec.pk),
    )
    staff = make_user(username="matrix_stf")
    staff.is_staff = True
    staff.save(update_fields=["is_staff"])
    callers["stf"] = staff
    callers["su"] = make_superuser(username="matrix_su")
    group = Group.objects.create(name="matrix-group")
    callers["grp"].groups.add(group)

    rights = {}
    for key, obj in (("R", rec), ("M", media), ("D", dataset)):
        rights[key, "rd"] = _grant(obj, author, target=callers["rd"])
        _grant(obj, author, target=callers["raw"], mw=False)
        _grant(obj, author, group=group)
        _grant(obj, author, target=callers["wr"], write=True)
        _grant(obj, author, target=callers["wo"], read=False, write=True)
        _grant(obj, author, target=callers["shr"], share=True)
        _grant(obj, author, token=TOKENS[key])
    _grant(dataset, author, target=callers["dsr"])
    _grant(rec, author, target=callers["rcr"])

    now = timezone.now()
    if state == "failed":
        Recording.objects.filter(pk=rec.pk).update(status=Recording.Status.FAILED)
    elif state == "trashed":
        Recording.objects.filter(pk=rec.pk).update(deleted_at=now)
    elif state == "media_trashed":
        MediaFile.objects.filter(pk=media.pk).update(deleted_at=now)
    elif state == "ds_trashed":
        Dataset.objects.filter(pk=dataset.pk).update(deleted_at=now)
    elif state == "gated":
        Dataset.objects.filter(pk=dataset.pk).update(release_gated=True)
    elif state == "lapsed":
        # D's members were added by a reader who may not share them, so D conveys neither to anyone (S-C1).
        DatasetItem.objects.filter(dataset=dataset).update(added_by=callers["rd"])
    for obj in (rec, media, dataset):
        obj.refresh_from_db()

    return World(
        rec=rec,
        content=content,
        media=media,
        dataset=dataset,
        folder=folder,
        d_item=d_item,
        coll=coll,
        other_coll=other_coll,
        c_item=c_item,
        tag=tag,
        other_tag=other_tag,
        t_item=t_item,
        event=event,
        label=label,
        annotation=annotation,
        interruption=interruption,
        grantee_event=grantee_event,
        change_id=change_id,
        code=code,
        group=group,
        tmp_path=tmp_path,
        callers=callers,
        rights=rights,
    )


def restore_files(world: World) -> None:
    """Put back a file a rolled-back DELETE unlinked, so the next cell sees the same world on disk."""
    from pathlib import Path

    rec_path = Path(world.rec.file_path)
    if not rec_path.exists():
        rec_path.write_bytes(world.content)
    media_path = Path(world.media.file_path)
    if not media_path.exists():
        media_path.write_bytes(MEDIA_BYTES)
