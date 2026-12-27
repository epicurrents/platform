"""A row source that names its recording key is held to the export's recording rules.

No platform model carries both an author and a foreign key to a recording, which is the shape of a
project's rater table, so the tests build one: a model registered for the length of a test, with its
table created inside the test's transaction.
"""

import json

import pytest
from django.apps import apps
from django.conf import settings as django_settings
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models
from django.utils import timezone
from model_bakery import baker

from annotations import export as annotation_export
from annotations.checks import check_export_row_sources
from epicurrents.models import AccessRight
from library.models import Dataset, DatasetItem, DatasetRelease
from recordings.models import Recording, RecordingMeta

EXPORT_URL = "/annotations/api/v1/export"
TYPE = "notes"


@pytest.fixture(autouse=True)
def _staff_export_all_annotators(settings):
    settings.ANNOTATION_EXPORT_ALL_ANNOTATORS_REQUIRES_SUPERUSER = False


@pytest.fixture
def note_model(db):
    """A rater table with an author and a nullable recording key, gone again after the test."""

    class ExportNote(models.Model):
        author = models.ForeignKey(
            django_settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE, related_name="+"
        )
        recording = models.ForeignKey(Recording, null=True, on_delete=models.CASCADE, related_name="+")
        text = models.CharField(max_length=64, default="")
        created_at = models.DateTimeField(auto_now_add=True)

        class Meta:
            app_label = "annotations"

    # The schema editor's context manager is refused inside a transaction on SQLite, so the table statement is run
    # directly. The test's rollback drops the table.
    statement, params = connection.schema_editor().table_sql(ExportNote)
    with connection.cursor() as cursor:
        cursor.execute(statement, params or None)
    try:
        yield ExportNote
    finally:
        del apps.all_models["annotations"]["exportnote"]
        apps.clear_cache()


def _register(monkeypatch, model, **kwargs):
    defaults = {
        "type_name": TYPE,
        "label": "Notes",
        "columns": ("author_id", "recording_hash", "text"),
        "get_queryset": lambda: model.objects.select_related("recording"),
        "serialise": lambda note: {
            "recording_hash": note.recording.content_hash if note.recording_id else None,
            "text": note.text,
        },
        "recording_field": "recording",
    }
    defaults.update(kwargs)
    source = annotation_export.ExportRowSource(**defaults)
    monkeypatch.setattr(annotation_export, "_ROW_SOURCES", {TYPE: source})
    return source


@pytest.fixture
def notes(note_model, monkeypatch):
    _register(monkeypatch, note_model)
    return note_model


def _recording(author, **kwargs):
    defaults = {
        "author": author,
        "status": Recording.Status.READY,
        "deleted_at": None,
        "stored_name": baker.random_gen.gen_string(40),
        "content_hash": baker.random_gen.gen_string(64),
    }
    defaults.update(kwargs)
    return baker.make(Recording, **defaults)


def _recording_ct():
    return ContentType.objects.get_for_model(Recording)


def _grant_read(user, recording):
    return AccessRight.objects.create(
        content_type=_recording_ct(),
        object_id=str(recording.pk),
        access_giver=recording.author,
        access_target=user,
        can_read=True,
    )


def _staff(make_user):
    user = make_user()
    user.is_staff = True
    user.save()
    return user


def _texts(client, query=""):
    response = client.get(f"{EXPORT_URL}?types={TYPE}{query}")
    assert response.status_code == 200
    return [row["text"] for row in json.loads(response.content.decode())[TYPE]]


def _gate(recording, *, released):
    dataset = Dataset.objects.create(author=recording.author, name="gated", release_gated=True)
    release = DatasetRelease.objects.create(dataset=dataset, released_on=timezone.now().date()) if released else None
    DatasetItem.objects.create(
        dataset=dataset, content_type=_recording_ct(), object_id=str(recording.pk), release=release
    )
    return dataset


class TestRowsFollowTheirRecording:
    def test_rows_on_a_live_recording_and_rows_on_none_are_exported(self, client, make_user, notes):
        rater = make_user()
        notes.objects.create(author=rater, recording=_recording(rater), text="live")
        notes.objects.create(author=rater, recording=None, text="no recording")

        client.force_login(_staff(make_user))

        assert _texts(client) == ["live", "no recording"]

    def test_a_row_on_a_trashed_recording_is_left_out(self, client, make_user, notes):
        rater = make_user()
        notes.objects.create(author=rater, recording=_recording(rater, deleted_at=timezone.now()), text="trashed")

        client.force_login(_staff(make_user))

        assert _texts(client) == []

    def test_a_row_on_a_failed_recording_reaches_its_author_only(self, client, make_user, notes):
        rater = make_user()
        failed = _recording(rater, status=Recording.Status.FAILED)
        _grant_read(rater, failed)
        notes.objects.create(author=rater, recording=failed, text="failed")

        client.force_login(_staff(make_user))
        assert _texts(client) == []

        client.force_login(rater)
        assert _texts(client) == ["failed"]

    @pytest.mark.parametrize(("released", "expected"), [(False, []), (True, ["gated"])])
    def test_a_row_on_a_gated_member_waits_for_its_release(self, client, make_user, notes, released, expected):
        owner = make_user()
        rater = make_user()
        recording = _recording(owner)
        _gate(recording, released=released)
        notes.objects.create(author=rater, recording=recording, text="gated")

        client.force_login(_staff(make_user))

        assert _texts(client) == expected

    def test_a_rater_loses_their_row_with_their_read_access(self, client, make_user, notes):
        owner = make_user()
        rater = make_user()
        recording = _recording(owner)
        grant = _grant_read(rater, recording)
        notes.objects.create(author=rater, recording=recording, text="mine")
        notes.objects.create(author=rater, recording=None, text="no recording")

        client.force_login(rater)
        assert _texts(client) == ["mine", "no recording"]

        grant.delete()
        assert _texts(client) == ["no recording"]

    def test_a_source_without_the_field_is_not_checked(self, client, make_user, note_model, monkeypatch):
        _register(monkeypatch, note_model, recording_field=None)
        rater = make_user()
        note_model.objects.create(author=rater, recording=_recording(rater, deleted_at=timezone.now()), text="kept")

        client.force_login(_staff(make_user))

        assert _texts(client) == ["kept"]


class TestTargetFilters:
    def test_the_recording_filter_selects_the_rows_on_it(self, client, make_user, notes):
        rater = make_user()
        wanted = _recording(rater)
        notes.objects.create(author=rater, recording=wanted, text="wanted")
        notes.objects.create(author=rater, recording=_recording(rater), text="other")
        notes.objects.create(author=rater, recording=None, text="no recording")

        client.force_login(_staff(make_user))

        assert _texts(client, f"&recording={wanted.content_hash}") == ["wanted"]

    def test_the_recording_filter_does_not_reveal_a_hidden_recording(self, client, make_user, notes):
        rater = make_user()
        failed = _recording(rater, status=Recording.Status.FAILED)
        notes.objects.create(author=rater, recording=failed, text="failed")

        client.force_login(_staff(make_user))

        assert _texts(client, f"&recording={failed.content_hash}") == []

    def test_the_dataset_filter_selects_the_rows_on_its_members(self, client, make_user, notes):
        rater = make_user()
        member = _recording(rater)
        dataset = Dataset.objects.create(author=rater, name="set")
        DatasetItem.objects.create(dataset=dataset, content_type=_recording_ct(), object_id=str(member.pk))
        notes.objects.create(author=rater, recording=member, text="member")
        notes.objects.create(author=rater, recording=_recording(rater), text="other")

        client.force_login(_staff(make_user))

        assert _texts(client, f"&dataset_id={dataset.pk}") == ["member"]

    def test_a_filter_matching_nothing_exports_nothing(self, client, make_user, notes):
        rater = make_user()
        notes.objects.create(author=rater, recording=_recording(rater), text="other")

        client.force_login(_staff(make_user))

        assert _texts(client, "&recording=" + "0" * 64) == []


def test_the_header_counts_the_pass_versions_of_a_sources_recordings(client, make_user, notes):
    rater = make_user()
    exported = _recording(rater)
    trashed = _recording(rater, deleted_at=timezone.now())
    for recording, version in ((exported, 7), (trashed, 9)):
        baker.make(
            RecordingMeta, content_type=_recording_ct(), object_id=str(recording.pk), deidentification_version=version
        )
        notes.objects.create(author=rater, recording=recording, text="row")

    client.force_login(_staff(make_user))
    body = json.loads(client.get(f"{EXPORT_URL}?types={TYPE}").content.decode())

    assert body["metadata"]["deidentification_versions"]["exported_recordings"] == [7]


class TestSystemCheck:
    def test_a_named_recording_key_passes(self, notes):
        assert check_export_row_sources(None) == []

    def test_an_unnamed_recording_key_warns(self, note_model, monkeypatch):
        _register(monkeypatch, note_model, recording_field=None)

        (message,) = check_export_row_sources(None)

        assert message.id == "annotations.W001"
        assert "recording" in message.msg

    def test_a_field_that_is_no_recording_key_is_an_error(self, note_model, monkeypatch):
        _register(monkeypatch, note_model, recording_field="author")

        (message,) = check_export_row_sources(None)

        assert message.id == "annotations.E001"

    def test_a_second_recording_key_warns(self, note_model, monkeypatch):
        _register(monkeypatch, note_model)
        monkeypatch.setattr("annotations.checks._recording_keys", lambda model: ["recording", "compared_with"])

        (message,) = check_export_row_sources(None)

        assert message.id == "annotations.W002"
        assert "compared_with" in message.msg

    def test_a_key_to_another_column_is_an_error(self, note_model, monkeypatch):
        _register(monkeypatch, note_model)
        monkeypatch.setattr("annotations.checks._targets_primary_key", lambda model, name: False)

        (message,) = check_export_row_sources(None)

        assert message.id == "annotations.E001"

    @pytest.mark.django_db
    def test_a_model_without_a_recording_key_passes(self, monkeypatch):
        from annotations.models import Interruption

        _register(monkeypatch, Interruption, recording_field=None)

        assert check_export_row_sources(None) == []


def test_the_registration_keeps_the_field(monkeypatch):
    monkeypatch.setattr(annotation_export, "_ROW_SOURCES", {})
    monkeypatch.setattr(annotation_export, "_EXPORT_EXTENSIONS", {})

    annotation_export.register_export_row_source(
        "widgets",
        label="Widgets",
        columns=("author_id",),
        get_queryset=lambda: None,
        serialise=lambda obj: {},
        recording_field="recording",
    )

    assert annotation_export._ROW_SOURCES["widgets"].recording_field == "recording"
