"""Contract tests for the annotation-text rule.

A read grant carrying ``apply_middleware`` de-identifies the bytes a caller
receives: the EDF header loses its patient identification and the annotation text
inside the signal file is replaced by timekeeping records. These rows hold the same
text, so they follow the same decision. See AGENTS.md → *Annotation text follows
``apply_middleware``* and [annotations/redaction.py](../redaction.py).

Every case asserts on a response body rather than on resolved state: the defect
this closes was a serialiser ignoring terms the resolver had already produced
correctly, which a test of the resolver alone cannot see.

The recordings time-slice endpoint is covered here rather than with the recordings
tests because it serves the same rows under the same rule, and the load-bearing
registry names one contract test for it. The federated half of that endpoint is in
[recordings/tests/test_federation.py](../../recordings/tests/test_federation.py),
where the peer-impersonation helpers live.
"""

import ast
from pathlib import Path

import pytest
from django.contrib.contenttypes.models import ContentType
from model_bakery import baker

from annotations.models import Annotation, Code, Event, Interruption, Label
from annotations.redaction import textless_code_value
from annotations.vocabularies import register_vocabulary, unregister_vocabulary
from conftest import media_hash, recording_hash
from epicurrents.models import AccessRight
from recordings.models import Recording

ANNOTATIONS_URL = "/annotations/api/v1/annotations/"
EVENTS_URL = "/annotations/api/v1/events/"
INTERRUPTIONS_URL = "/annotations/api/v1/interruptions/"
LABELS_URL = "/annotations/api/v1/labels/"
CODES_URL = "/annotations/api/v1/codes/"
DETAIL_SLICE_URL = "/recordings/api/v1/{hash}/slice"
RECORDING_BUNDLES_URL = "/recordings/api/v1/{hash}/annotations"

NINJA_MODULE = Path(__file__).resolve().parents[1] / "api" / "v1" / "ninja.py"
TEXT_SERIALISERS = {"_serialize_annotation", "_serialize_event", "_serialize_label"}


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


#: The recordings endpoints address a recording by the 32-character prefix of its
#: stored name, so the fixture supplies one of that shape rather than letting baker
#: generate a random string the URL cannot carry.
STORED_HASH = "0123456789ABCDEF0123456789ABCDEF"


def _recording(author):
    from recordings.models import Recording

    return baker.make(
        Recording,
        author=author,
        file_size=1,
        file_extension=".edf",
        stored_name=f"{STORED_HASH}.edf",
        status=Recording.Status.READY,
    )


def _grant(recording, giver, target, *, apply_middleware):
    return AccessRight.objects.create(
        content_type=_ct(recording),
        object_id=str(recording.pk),
        access_giver=giver,
        access_target=target,
        can_read=True,
        apply_middleware=apply_middleware,
    )


def _list(client, url, target):
    ct = _ct(target)
    public_id = recording_hash(target) if isinstance(target, Recording) else media_hash(target)
    return client.get(f"{url}?target_content_type_id={ct.pk}&target_object_id={public_id}")


def _row(payload, object_hash):
    """Return the serialised row with *object_hash*, so order never decides a test."""
    match = [row for row in payload if row["object_hash"] == object_hash]
    assert match, f"no row with object_hash {object_hash} in {payload}"
    return match[0]


@pytest.fixture(autouse=True)
def hed_vocabulary():
    """A confined ``hed``, which a deployment registers through a plugin: only a checked value outlives withholding."""

    def validator(value, meta):
        if value not in {"Artifact", "Event/Seizure"}:
            raise ValueError(f"{value!r} is not a term")

    register_vocabulary("hed", label="HED", validator=validator, confined=True)
    yield
    unregister_vocabulary("hed")


@pytest.fixture
def scene(make_user):
    """An owner's recording carrying rows from the owner, the grantee and a machine."""
    from compute.models import RunAnnotation

    owner = make_user(username="text-owner")
    grantee = make_user(username="text-grantee")
    recording = _recording(owner)
    ct = _ct(recording)
    common = {"target_content_type": ct, "target_object_id": str(recording.pk)}

    event = baker.make(
        Event, author=owner, name="Seizure onset", value={"note": "left temporal"}, timestamp=1.0, **common
    )
    label = baker.make(Label, author=owner, name="Reviewed", value={"grade": 2}, **common)
    bundle = baker.make(Annotation, author=owner, content={"text": "clinical summary"}, **common)
    interruption = baker.make(Interruption, author=owner, timestamp=3.0, duration=1.0, **common)
    baker.make(
        Code,
        content_type=_ct(interruption),
        object_id=str(interruption.pk),
        standard="hed",
        value="Artifact",
        meta={"note": "electrode replaced mid-study"},
    )
    baker.make(
        Code,
        content_type=_ct(event),
        object_id=str(event.pk),
        standard="hed",
        value="Event/Seizure",
        meta={"note": "left temporal"},
    )
    own_event = baker.make(Event, author=grantee, name="My own marker", timestamp=2.0, **common)
    machine_event = baker.make(Event, author=owner, name="spike", value={"confidence": 0.9}, timestamp=4.0, **common)
    baker.make(RunAnnotation, event=machine_event)

    return {
        "owner": owner,
        "grantee": grantee,
        "recording": recording,
        "event": event,
        "label": label,
        "bundle": bundle,
        "interruption": interruption,
        "own_event": own_event,
        "machine_event": machine_event,
    }


@pytest.mark.django_db
class TestListsUnderASanitisingGrant:
    def test_another_authors_event_text_is_withheld(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["event"].object_hash)

        assert row["name"] == ""
        assert row["value"] is None
        assert row["text_withheld"] is True
        assert row["timestamp"] == 1.0

    def test_label_and_bundle_text_is_withheld(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        label = _row(_list(client, LABELS_URL, scene["recording"]).json()["items"], scene["label"].object_hash)
        bundle = _row(_list(client, ANNOTATIONS_URL, scene["recording"]).json()["items"], scene["bundle"].object_hash)

        assert label["name"] == ""
        assert label["value"] is None
        assert bundle["text_withheld"] is True
        assert "text" not in bundle

    def test_the_callers_own_rows_keep_their_text(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["own_event"].object_hash)

        assert row["name"] == "My own marker"
        assert row["text_withheld"] is False

    def test_machine_produced_findings_keep_their_text(self, client, scene):
        """A run's findings are computed from the de-identified signal, not copied from it."""
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["machine_event"].object_hash)

        assert row["name"] == "spike"
        assert row["value"] == {"confidence": 0.9}
        assert row["text_withheld"] is False

    def test_a_code_keeps_its_vocabulary_value_but_not_its_free_meta(self, client, scene):
        """A code's value names a concept from a registered vocabulary; its meta names nothing."""
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["event"].object_hash)

        assert len(row["codes"]) == 1
        assert row["codes"][0]["standard"] == "hed"
        assert row["codes"][0]["value"] == "Event/Seizure"
        assert row["codes"][0]["meta"] is None

    def test_an_interruptions_timing_survives_but_its_code_meta_does_not(self, client, scene):
        """An interruption holds no text of its own; the codes hanging off it can."""
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(
            _list(client, INTERRUPTIONS_URL, scene["recording"]).json()["items"], scene["interruption"].object_hash
        )

        assert row["timestamp"] == 3.0
        assert row["duration"] == 1.0
        assert "name" not in row
        assert row["codes"][0]["value"] == "Artifact"
        assert row["codes"][0]["meta"] is None


TYPED = "Jane Roe, MRN 12345"


@pytest.mark.django_db
class TestUncheckedCodes:
    """2c-05: a code outlives withholding only as a term of a registered, confined vocabulary."""

    @pytest.fixture
    def unchecked(self, scene):
        """Codes nobody checked on another author's event and interruption, and one on the grantee's own event."""
        register_vocabulary("test-open", label="Open", validator=lambda value, meta: None)
        for row, standard, value in (
            (scene["event"], "project.note", TYPED),
            (scene["event"], TYPED, "x"),
            (scene["event"], "test-open", TYPED),
            (scene["interruption"], "project.note", TYPED),
            (scene["own_event"], "project.note", "my own code"),
            (scene["machine_event"], "project.detector", "run output"),
        ):
            baker.make(Code, content_type=_ct(row), object_id=str(row.pk), standard=standard, value=value)
        # Written before the vocabulary was registered, so stored unchecked under its name.
        stale = Code.objects.get(content_type=_ct(scene["interruption"]), standard="hed")
        Code.objects.filter(pk=stale.pk).update(value=TYPED)
        yield scene
        unregister_vocabulary("test-open")

    @pytest.mark.parametrize("url", [EVENTS_URL, INTERRUPTIONS_URL])
    def test_left_out_of_the_listings(self, client, unchecked, url):
        _grant(unchecked["recording"], unchecked["owner"], unchecked["grantee"], apply_middleware=True)
        client.force_login(unchecked["grantee"])

        response = _list(client, url, unchecked["recording"])

        assert TYPED not in response.content.decode()
        codes = {row["object_hash"]: [code["value"] for code in row["codes"]] for row in response.json()["items"]}
        if url == EVENTS_URL:
            assert codes == {
                unchecked["event"].object_hash: ["Event/Seizure"],
                unchecked["own_event"].object_hash: ["my own code"],
                unchecked["machine_event"].object_hash: ["run output"],
            }
        else:
            assert codes == {unchecked["interruption"].object_hash: []}

    @pytest.mark.parametrize("raw", [False, True])
    def test_the_summary_answers_as_the_listings_do(self, client, unchecked, raw):
        _grant(unchecked["recording"], unchecked["owner"], unchecked["grantee"], apply_middleware=not raw)
        client.force_login(unchecked["grantee"])

        response = client.get(f"/annotations/api/v1/recordings/{recording_hash(unchecked['recording'])}/codes/")

        assert response.status_code == 200, response.content
        assert (TYPED in response.content.decode()) is raw
        if not raw:
            assert {group["standard"]: [code["value"] for code in group["codes"]] for group in response.json()} == {
                "hed": ["Event/Seizure"],
                "project.detector": ["run output"],
                "project.note": ["my own code"],
            }

    def test_left_out_of_a_withholding_export(self, client, unchecked, make_superuser):
        client.force_login(make_superuser())
        response = client.get("/annotations/api/v1/export?withhold_text=true")
        body = b"".join(response.streaming_content) if response.streaming else response.content
        assert b"Event/Seizure" in body
        assert TYPED.encode() not in body

    def test_a_spelling_of_the_value_is_not_served_as_typed(self):
        register_vocabulary(
            "test-spaced", label="Spaced", validator=lambda value, meta: None, confined=True, canonicalise=str.strip
        )
        try:
            assert textless_code_value("test-spaced", "  Spike ", None) == "Spike"
        finally:
            unregister_vocabulary("test-spaced")

    def test_an_earlier_release_stamp_does_not_withhold_the_code(self):
        def validator(value, meta):
            if meta != {"release": 2}:
                raise ValueError("meta must be the pin")

        register_vocabulary(
            "test-pinned", label="Pinned", validator=validator, confined=True, write_meta=lambda: {"release": 2}
        )
        try:
            assert textless_code_value("test-pinned", "Spike", {"release": 1}) == "Spike"
        finally:
            unregister_vocabulary("test-pinned")


@pytest.mark.django_db
class TestWithheldRowsCarryNoDigest:
    """6b-01: ``content_hash`` digests the row's text, so a row served without its text is served without it."""

    @pytest.mark.parametrize(
        ("url", "key"),
        [
            (EVENTS_URL, "event"),
            (LABELS_URL, "label"),
            (ANNOTATIONS_URL, "bundle"),
            (INTERRUPTIONS_URL, "interruption"),
        ],
    )
    def test_null_on_a_withheld_row(self, client, scene, url, key):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, url, scene["recording"]).json()["items"], scene[key].object_hash)

        assert row["content_hash"] is None

    def test_served_on_the_callers_own_row(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["own_event"].object_hash)

        assert row["content_hash"] == Event.objects.get(pk=scene["own_event"].pk).content_hash

    def test_served_under_a_raw_grant(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=False)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["event"].object_hash)

        assert row["content_hash"] == Event.objects.get(pk=scene["event"].pk).content_hash

    def test_null_on_the_recording_bundle_route(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])
        stored_hash = scene["recording"].stored_name.split(".")[0]

        row = _row(client.get(RECORDING_BUNDLES_URL.format(hash=stored_hash)).json(), scene["bundle"].object_hash)

        assert row["content_hash"] is None


@pytest.mark.django_db
class TestCallersWhoSeeEverything:
    def test_a_raw_grant_serves_the_text(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=False)
        client.force_login(scene["grantee"])

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["event"].object_hash)

        assert row["name"] == "Seizure onset"
        assert row["value"] == {"note": "left temporal"}
        assert row["text_withheld"] is False

    def test_a_superuser_sees_the_text(self, client, scene, make_superuser):
        """The resolver's superuser path carries no de-identification, and nothing adds one."""
        client.force_login(make_superuser(username="text-super"))

        row = _row(_list(client, EVENTS_URL, scene["recording"]).json()["items"], scene["event"].object_hash)

        assert row["name"] == "Seizure onset"
        assert row["text_withheld"] is False


@pytest.mark.django_db
class TestTimeSliceEndpoint:
    """The same rows reach a caller through the recordings time-slice endpoint."""

    def _meta(self, recording):
        from recordings.models import RecordingMeta

        return baker.make(
            RecordingMeta,
            content_type=_ct(recording),
            object_id=str(recording.pk),
            data_record_count=10,
            data_record_duration=1.0,
        )

    def _slice(self, client, recording):
        self._meta(recording)
        stored_hash = recording.stored_name.split(".")[0]
        return client.get(f"{DETAIL_SLICE_URL.format(hash=stored_hash)}?t_start=0&t_end=5")

    def test_event_text_is_withheld_under_a_sanitising_grant(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        resp = self._slice(client, scene["recording"])

        assert resp.status_code == 200
        row = _row(resp.json()["events"], scene["event"].object_hash)
        assert row["name"] == ""
        assert row["value"] is None
        assert row["text_withheld"] is True

    def test_event_text_is_served_under_a_raw_grant(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=False)
        client.force_login(scene["grantee"])

        resp = self._slice(client, scene["recording"])

        assert resp.status_code == 200
        row = _row(resp.json()["events"], scene["event"].object_hash)
        assert row["name"] == "Seizure onset"
        assert row["text_withheld"] is False


@pytest.mark.django_db
class TestRecordingBundleEndpoint:
    """`GET /recordings/api/v1/{hash}/annotations` serves the same bundles from its own serialiser."""

    def _bundles(self, client, recording):
        stored_hash = recording.stored_name.split(".")[0]
        return client.get(RECORDING_BUNDLES_URL.format(hash=stored_hash))

    def test_bundle_content_is_withheld_under_a_sanitising_grant(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=True)
        client.force_login(scene["grantee"])

        resp = self._bundles(client, scene["recording"])

        assert resp.status_code == 200
        row = _row(resp.json(), scene["bundle"].object_hash)
        assert row["text_withheld"] is True
        assert row["value"] is None
        assert "text" not in row

    def test_bundle_content_is_served_under_a_raw_grant(self, client, scene):
        _grant(scene["recording"], scene["owner"], scene["grantee"], apply_middleware=False)
        client.force_login(scene["grantee"])

        resp = self._bundles(client, scene["recording"])

        assert resp.status_code == 200
        row = _row(resp.json(), scene["bundle"].object_hash)
        assert row["text_withheld"] is False
        assert row["text"] == "clinical summary"

    def test_the_author_reads_their_own_recordings_bundles(self, client, scene):
        client.force_login(scene["owner"])

        resp = self._bundles(client, scene["recording"])

        assert resp.status_code == 200
        row = _row(resp.json(), scene["bundle"].object_hash)
        assert row["text"] == "clinical summary"


@pytest.fixture
def attached(make_user):
    """An owner's recording with a media file attached, each carrying an event of the owner's with the same text.

    The grantee holds a row on the recording only, so the media file is read through the attachment extension, on
    whatever terms the recording is read on.
    """
    from media.models import MediaFile

    owner = make_user(username="attach-owner")
    grantee = make_user(username="attach-grantee")
    recording = _recording(owner)
    media = baker.make(
        MediaFile,
        author=owner,
        attachment_content_type=_ct(recording),
        attachment_object_id=str(recording.pk),
        deleted_at=None,
    )
    for target in (recording, media):
        common = {"target_content_type": _ct(target), "target_object_id": str(target.pk)}
        baker.make(
            Event, author=owner, name="John Doe seizes", value={"note": "left temporal"}, timestamp=1.0, **common
        )
        baker.make(Label, author=owner, name="John Doe reviewed", **common)
        baker.make(Annotation, author=owner, content={"text": "John Doe summary"}, **common)
    return {"owner": owner, "grantee": grantee, "recording": recording, "media": media}


@pytest.mark.django_db
class TestAttachmentsAreReadOnTheParentsTerms:
    """Review findings 0a-01 and 2c-01: text on an attached media file reached a de-identified reader of its parent.

    The attachment extension decided the parent with its terms and then granted the attachment on bare terms, which
    read as raw, so the listings served the text on the media file that they withheld on the recording.
    """

    @pytest.mark.parametrize("url", [EVENTS_URL, LABELS_URL, ANNOTATIONS_URL])
    def test_a_de_identified_reader_of_the_parent_gets_no_text_on_the_attachment(self, client, attached, url):
        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=True)
        client.force_login(attached["grantee"])
        for target in (attached["recording"], attached["media"]):
            resp = _list(client, url, target)
            assert resp.status_code == 200
            assert "John Doe" not in resp.content.decode(), f"text served on {type(target).__name__}"

    @pytest.mark.parametrize("url", [EVENTS_URL, LABELS_URL, ANNOTATIONS_URL])
    def test_a_raw_reader_of_the_parent_gets_the_text_on_the_attachment(self, client, attached, url):
        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=False)
        client.force_login(attached["grantee"])
        resp = _list(client, url, attached["media"])
        assert resp.status_code == 200
        assert "John Doe" in resp.content.decode()

    def test_a_media_file_in_a_de_identifying_dataset_is_withheld_too(self, client, attached):
        """The dataset path already carried its terms; it and the attachment path now agree."""
        from library.models import Dataset, DatasetItem

        dataset = Dataset.objects.create(author=attached["owner"], name="attach-set")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(attached["media"]), object_id=str(attached["media"].pk)
        )
        AccessRight.objects.create(
            content_type=_ct(dataset),
            object_id=str(dataset.pk),
            access_giver=attached["owner"],
            access_target=attached["grantee"],
            can_read=True,
            apply_middleware=True,
        )
        client.force_login(attached["grantee"])
        resp = _list(client, EVENTS_URL, attached["media"])
        assert resp.status_code == 200
        assert "John Doe" not in resp.content.decode()

    def test_a_raw_dataset_grant_on_the_file_outranks_the_parents_de_identified_terms(self, client, attached):
        """The documented order: the first extension to grant decides, and ``library`` is asked before ``media``."""
        from library.models import Dataset, DatasetItem

        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=True)
        dataset = Dataset.objects.create(author=attached["owner"], name="raw-set")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(attached["media"]), object_id=str(attached["media"].pk)
        )
        AccessRight.objects.create(
            content_type=_ct(dataset),
            object_id=str(dataset.pk),
            access_giver=attached["owner"],
            access_target=attached["grantee"],
            can_read=True,
            apply_middleware=False,
        )
        client.force_login(attached["grantee"])
        assert "John Doe" in _list(client, EVENTS_URL, attached["media"]).content.decode()
        assert "John Doe" not in _list(client, EVENTS_URL, attached["recording"]).content.decode()

    def test_the_parents_author_keeps_the_text(self, client, attached):
        # The row an upload writes for its author: it states no terms, so it takes the model's default.
        AccessRight.objects.create(
            content_type=_ct(attached["recording"]),
            object_id=str(attached["recording"].pk),
            access_giver=attached["owner"],
            access_target=attached["owner"],
            can_read=True,
            can_write=True,
            can_share=True,
        )
        client.force_login(attached["owner"])
        for target in (attached["recording"], attached["media"]):
            resp = _list(client, EVENTS_URL, target)
            assert resp.status_code == 200
            assert "John Doe" in resp.content.decode()

    @pytest.mark.parametrize("url", [EVENTS_URL, LABELS_URL, ANNOTATIONS_URL])
    def test_a_grantee_reads_the_text_on_their_own_attachment_and_not_on_the_recording(self, client, attached, url):
        """Being the file's author says nothing about the recording it is attached to, whichever route serves it."""
        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=True)
        type(attached["media"]).objects.filter(pk=attached["media"].pk).update(author=attached["grantee"])
        client.force_login(attached["grantee"])
        assert "John Doe" in _list(client, url, attached["media"]).content.decode()
        on_recording = _list(client, url, attached["recording"])
        bundles = client.get(RECORDING_BUNDLES_URL.format(hash=attached["recording"].stored_name.split(".")[0]))
        for resp in (on_recording, bundles):
            assert resp.status_code == 200
            assert "John Doe" not in resp.content.decode()


@pytest.mark.django_db
class TestATrashedAttachmentIsNoTarget:
    """Review finding 2c-04: a trashed media file answered 404 on the media API and stayed an annotation target."""

    def _trash(self, media):
        from django.utils import timezone

        type(media).objects.filter(pk=media.pk).update(deleted_at=timezone.now())

    @pytest.mark.parametrize("raw", [True, False])
    def test_listing_answers_404_to_every_reader(self, client, attached, make_superuser, raw):
        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=not raw)
        self._trash(attached["media"])
        for caller in (attached["grantee"], attached["owner"], make_superuser()):
            client.force_login(caller)
            assert _list(client, EVENTS_URL, attached["media"]).status_code == 404

    def test_create_answers_404(self, client, attached):
        import json

        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=False)
        self._trash(attached["media"])
        client.force_login(attached["grantee"])
        payload = {
            "target_content_type_id": _ct(attached["media"]).pk,
            "target_object_id": str(attached["media"].pk),
            "object_hash": "N" * 32,
            "name": "new",
            "timestamp": 0.5,
        }
        resp = client.post(EVENTS_URL, json.dumps(payload), content_type="application/json")
        assert resp.status_code == 404

    def test_the_extension_conveys_nothing_for_a_trashed_file(self, attached):
        from epicurrents.permissions import get_read_access_result

        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=False)
        self._trash(attached["media"])
        attached["media"].refresh_from_db()
        assert get_read_access_result(attached["grantee"], attached["media"]).granted is False

    def test_no_grant_reaches_a_trashed_file(self, attached, make_superuser):
        """The visibility gate: a direct row on the file, a parent grant and the batch form all stop at the trash."""
        from epicurrents.permissions import get_read_access_result, get_read_access_results

        _grant(attached["recording"], attached["owner"], attached["grantee"], apply_middleware=False)
        AccessRight.objects.create(
            content_type=_ct(attached["media"]),
            object_id=str(attached["media"].pk),
            access_giver=attached["owner"],
            access_target=attached["grantee"],
            can_read=True,
            apply_middleware=False,
        )
        self._trash(attached["media"])
        attached["media"].refresh_from_db()
        assert get_read_access_result(attached["grantee"], attached["media"]).granted is False
        assert get_read_access_results(attached["grantee"], [attached["media"]]) == {}
        assert get_read_access_result(make_superuser(), attached["media"]).granted is True

    def test_by_hash_routes_and_mine_leave_annotations_on_a_trashed_file_alone(self, client, attached):
        """Owner's ruling: an annotation on a trashed target is out of reach until the target is restored."""
        import json

        mine = Event.objects.get(target_content_type=_ct(attached["media"]), target_object_id=str(attached["media"].pk))
        self._trash(attached["media"])
        client.force_login(attached["owner"])
        url = f"{EVENTS_URL}{mine.object_hash}"
        assert client.patch(url, json.dumps({"name": "x"}), content_type="application/json").status_code == 404
        assert client.delete(url).status_code == 404
        listed = client.get(f"{EVENTS_URL}mine").json()["items"]
        assert [row["object_hash"] for row in listed] == [
            Event.objects.get(target_content_type=_ct(attached["recording"])).object_hash
        ]
        code = {"content_type_id": _ct(mine).pk, "object_id": str(mine.pk), "standard": "x", "value": "v"}
        assert client.post(CODES_URL, json.dumps(code), content_type="application/json").status_code == 404


class TestEverySerialiserCallDecides:
    """No call may serialise annotation text without saying whose text it is.

    The three text-bearing serialisers take ``withhold_text`` as a required keyword
    argument, so an omission is a TypeError rather than a silent disclosure. This
    scan is what keeps that true for call sites a behavioural test never reaches —
    a new endpoint, or one added by a project.
    """

    def test_text_serialiser_calls_pass_withhold_text(self):
        tree = ast.parse(NINJA_MODULE.read_text(encoding="utf-8"))
        offenders = [
            f"{node.func.id} at line {node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in TEXT_SERIALISERS
            and not any(keyword.arg == "withhold_text" for keyword in node.keywords)
        ]

        assert not offenders, f"serialiser calls without an explicit decision: {offenders}"
