"""The annotation sets of a recording, ``GET /annotations/api/v1/recordings/{hash}/annotation-sets/``.

What a set holds, whose rows it is read from, and who is served it.
"""

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.utils import timezone
from model_bakery import baker

from activity.models import Activity
from annotations.annotation_sets import ANNOTATION_SET_STANDARD
from annotations.models import Code, Event, Label
from annotations.vocabularies import register_vocabulary, unregister_vocabulary
from epicurrents.models import AccessRight
from epicurrents.system_user import get_system_user
from library.models import Dataset, DatasetItem
from recordings.models import Recording

pytestmark = pytest.mark.django_db

HASH = "5E75" * 8
TOKEN = "annotation-set-reader-token"
FINDING = "test.finding"


@pytest.fixture(autouse=True)
def finding_vocabulary():
    """A confined vocabulary of one term, as a plugin would register for its findings."""

    def validate(value, meta):
        if value != "X":
            raise ValueError("not a term")

    register_vocabulary(FINDING, label="Finding", validator=validate, confined=True)
    yield
    unregister_vocabulary(FINDING)


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _recording(author, **kwargs):
    fields = {"stored_name": f"{HASH}.edf", "file_size": 1, "status": Recording.Status.READY, **kwargs}
    return baker.make(Recording, author=author, **fields)


def _grant(recording, **fields):
    AccessRight.objects.create(
        content_type=_ct(recording),
        object_id=str(recording.pk),
        access_giver=recording.author,
        can_read=True,
        **fields,
    )


def _dataset_of(recording):
    dataset = Dataset.objects.create(name="Read", author=recording.author)
    DatasetItem.objects.create(dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk))
    return dataset


def _row(model, recording, author, codes, **fields):
    """A row with *codes*; a finding's code carries a ``meta``, which the set's own vocabulary refuses."""
    row = baker.make(
        model, author=author, target_content_type=_ct(recording), target_object_id=str(recording.pk), **fields
    )
    for standard, value in codes.items():
        baker.make(
            Code,
            content_type=_ct(row),
            object_id=str(row.pk),
            standard=standard,
            value=value,
            meta=None if standard == ANNOTATION_SET_STANDARD else {"note": "secret note"},
        )
    return row


def _get(user=None, recording_hash=HASH, **params):
    client = Client()
    if user is not None:
        client.force_login(user)
    return client.get(f"/annotations/api/v1/recordings/{recording_hash}/annotation-sets/", params)


@pytest.fixture
def read(make_user):
    """A recording with two raters' sets, the second empty, and events out of time order."""
    owner = make_user()
    recording = _recording(owner)
    _grant(recording, access_target=owner)
    system = get_system_user()
    a, b = ({ANNOTATION_SET_STANDARD: f"rater-{letter}"} for letter in "ab")
    _row(Label, recording, system, b, name="Rater B")
    _row(Label, recording, system, a, name="Rater A")
    _row(Event, recording, system, {**a, FINDING: "X"}, name="secret name", timestamp=30.0, duration=5.0)
    _row(Event, recording, system, {**a, FINDING: "X"}, name="secret name", timestamp=2.0, duration=None)
    return {"owner": owner, "recording": recording, "system": system}


EXPECTED = [
    {
        "set": "rater-a",
        "name": "Rater A",
        "events": [
            {"timestamp": 2.0, "duration": None, "codes": {FINDING: "X"}},
            {"timestamp": 30.0, "duration": 5.0, "codes": {FINDING: "X"}},
        ],
    },
    {"set": "rater-b", "name": "Rater B", "events": []},
]


class TestSets:
    def test_each_set_with_its_events_in_time_order(self, read):
        response = _get(read["owner"])
        assert response.status_code == 200, response.content
        assert response.json() == EXPECTED

    def test_a_recording_without_sets(self, make_user):
        owner = make_user()
        _grant(_recording(owner), access_target=owner)
        response = _get(owner)
        assert response.status_code == 200
        assert response.json() == []

    def test_a_row_a_user_coded_is_not_read_as_the_raters(self, read):
        codes = {ANNOTATION_SET_STANDARD: "rater-a", "hed": "FORGED"}
        _row(Event, read["recording"], read["owner"], codes, timestamp=1.0)
        _row(Label, read["recording"], read["owner"], {ANNOTATION_SET_STANDARD: "rater-c"}, name="Rater C")
        assert _get(read["owner"]).json() == EXPECTED

    def test_other_system_rows_are_left_out(self, read):
        _row(Event, read["recording"], read["system"], {FINDING: "X"}, timestamp=1.0)
        # Of a set no label declares.
        _row(Event, read["recording"], read["system"], {ANNOTATION_SET_STANDARD: "rater-d"}, timestamp=1.0)
        assert _get(read["owner"]).json() == EXPECTED

    def test_a_code_no_confined_vocabulary_accepts_is_left_out(self, read):
        a = {ANNOTATION_SET_STANDARD: "rater-a"}
        _row(Event, read["recording"], read["system"], {**a, "made.up": "typed text"}, timestamp=40.0)
        _row(Event, read["recording"], read["system"], {**a, FINDING: "typed text"}, timestamp=50.0)
        response = _get(read["owner"])
        assert [event["codes"] for event in response.json()[0]["events"][2:]] == [{}, {}]
        assert b"typed text" not in response.content

    def test_a_set_code_carrying_a_meta_declares_no_set(self, read):
        label = _row(Label, read["recording"], read["system"], {ANNOTATION_SET_STANDARD: "rater-c"}, name="Rater C")
        Code.objects.filter(object_id=str(label.pk), content_type=_ct(label)).update(meta={"note": "secret note"})
        assert _get(read["owner"]).json() == EXPECTED

    def test_the_activity_row_carries_counts(self, read):
        _get(read["owner"])
        activity = Activity.objects.filter(verb="annotations.annotation_set.list").get()
        assert activity.metadata == {"set_count": 2, "event_count": 2, "share_token_used": False}


class TestAccess:
    def test_a_de_identified_reader_is_served_the_sets_without_text(self, read, make_user):
        reader = make_user()
        _grant(read["recording"], access_target=reader, apply_middleware=True)
        response = _get(reader)
        assert response.json() == EXPECTED
        assert b"secret" not in response.content

    def test_a_share_token_reads_them(self, read):
        _grant(read["recording"], public_share_token=TOKEN, apply_middleware=True)
        assert _get(share_token=TOKEN).json() == EXPECTED

    def test_a_share_token_reads_them_for_a_signed_in_user_without_a_grant(self, read, make_user):
        _grant(read["recording"], public_share_token=TOKEN, apply_middleware=True)
        assert _get(make_user(), share_token=TOKEN).json() == EXPECTED

    def test_no_session_and_no_token(self, read):
        assert _get().status_code == 401
        assert _get(share_token=" ").status_code == 401

    def test_the_author_needs_no_grant(self, read):
        AccessRight.objects.all().delete()
        assert _get(read["owner"]).json() == EXPECTED

    def test_a_reader_without_a_grant(self, read, make_user):
        assert _get(make_user()).status_code == 403
        assert _get(share_token="another-token").status_code == 403

    def test_a_failed_recording_is_hidden_from_a_grantee(self, read, make_user):
        reader = make_user()
        _grant(read["recording"], access_target=reader)
        _grant(read["recording"], public_share_token=TOKEN)
        Recording.objects.filter(pk=read["recording"].pk).update(status=Recording.Status.FAILED)
        assert _get(reader).status_code == 404
        assert _get(share_token=TOKEN).status_code == 404

    def test_a_trashed_recording_is_hidden_from_everyone(self, read):
        _grant(read["recording"], public_share_token=TOKEN)
        Recording.objects.filter(pk=read["recording"].pk).update(deleted_at=timezone.now())
        assert _get(read["owner"]).status_code == 404
        assert _get(share_token=TOKEN).status_code == 404

    def test_a_dataset_grant_reads_the_sets_of_its_members(self, read, make_user):
        reader = make_user()
        dataset = _dataset_of(read["recording"])
        _grant(dataset, access_target=reader, apply_middleware=True)
        _grant(dataset, public_share_token=TOKEN, apply_middleware=True)
        assert _get(reader).json() == EXPECTED
        assert _get(share_token=TOKEN).json() == EXPECTED
        activity = Activity.objects.filter(verb="annotations.annotation_set.list", actor=None).get()
        assert activity.metadata == {"set_count": 2, "event_count": 2, "share_token_used": True}

    def test_an_unreleased_gated_member_is_hidden_from_a_dataset_grantee(self, read, make_user):
        from library.tests.test_release import _gated_dataset

        reader = make_user()
        dataset, _ = _gated_dataset(read["owner"], read["recording"])
        _grant(dataset, access_target=reader)
        _grant(dataset, public_share_token=TOKEN)
        assert _get(reader).status_code == 404
        assert _get(share_token=TOKEN).status_code == 404

    def test_a_primary_key_is_not_a_name(self, read):
        assert _get(read["owner"], recording_hash=str(read["recording"].pk)).status_code == 404
