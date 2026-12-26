"""Tests for the example project's note endpoints — the URL-slot half of the extension contract.

Beyond exercising the template's own behaviour, two of these are regression tests for defects the
template used to teach: resolution by ``content_hash`` (which is not the public hash, so every
lookup 404'd) and a ``request.user`` read that bypassed the ``enforce_session_csrf`` chokepoint on
a session-authenticated write.
"""

import inspect
import json

import pytest
from django.test import Client

from epicurrents.models import AccessRight
from projects.example.models import RecordingNote


def _put(client, url, data):
    return client.put(url, json.dumps(data), content_type="application/json")


@pytest.mark.django_db
class TestGetNote:
    def test_unauthenticated_returns_401(self, client, note_url):
        assert client.get(note_url).status_code == 401

    def test_no_note_returns_404(self, auth_client, recording, note_url):
        c, _user = auth_client
        assert c.get(note_url).status_code == 404

    def test_author_reads_note(self, auth_client, recording, note_url):
        c, _user = auth_client
        RecordingNote.objects.create(recording=recording, site_id="S-1", notes="baseline study")
        resp = c.get(note_url)
        assert resp.status_code == 200, resp.content
        data = resp.json()
        assert data["site_id"] == "S-1"
        assert data["notes"] == "baseline study"

    def test_non_reader_gets_404_not_403(self, recording, note_url, make_user):
        # Access failure is indistinguishable from absence, matching the core API.
        RecordingNote.objects.create(recording=recording, notes="private")
        other = make_user()
        c = Client()
        c.force_login(other)
        assert c.get(note_url).status_code == 404

    def test_lowercase_hash_resolves(self, auth_client, recording):
        c, _user = auth_client
        RecordingNote.objects.create(recording=recording, notes="x")
        assert c.get(f"/project/api/v1/notes/{'a' * 32}").status_code == 200

    def test_failed_recording_is_hidden_from_grantees(self, recording, note_url, make_user, user):
        # The FAILED-hidden rule: a grantee must not be able to distinguish a
        # failed upload from a recording that does not exist.
        from django.contrib.contenttypes.models import ContentType

        RecordingNote.objects.create(recording=recording, notes="x")
        recording.status = "failed"
        recording.save(update_fields=["status"])
        grantee = make_user()
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
            object_id=str(recording.pk),
            access_giver=user,
            access_target=grantee,
            can_read=True,
        )
        c = Client()
        c.force_login(grantee)
        resp = c.get(note_url)
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Recording not found"

    def test_failed_recording_note_stays_readable_to_the_author(self, auth_client, recording, note_url):
        c, _user = auth_client
        RecordingNote.objects.create(recording=recording, notes="x")
        recording.status = "failed"
        recording.save(update_fields=["status"])
        assert c.get(note_url).status_code == 200

    def test_malformed_hash_returns_404(self, auth_client, recording):
        c, _user = auth_client
        assert c.get("/project/api/v1/notes/tooshort").status_code == 404


@pytest.mark.django_db
class TestUpsertNote:
    def test_unauthenticated_returns_401(self, client, note_url):
        assert _put(client, note_url, {"notes": "x"}).status_code == 401

    def test_author_creates_note(self, auth_client, recording, note_url):
        c, _user = auth_client
        resp = _put(c, note_url, {"site_id": "S-9", "notes": "sleep-deprived EEG"})
        assert resp.status_code == 200, resp.content
        note = RecordingNote.objects.get(recording=recording)
        assert note.site_id == "S-9"
        assert note.notes == "sleep-deprived EEG"

    def test_second_put_updates_in_place(self, auth_client, recording, note_url):
        c, _user = auth_client
        assert _put(c, note_url, {"notes": "first"}).status_code == 200
        assert _put(c, note_url, {"notes": "second"}).status_code == 200
        assert RecordingNote.objects.count() == 1
        assert RecordingNote.objects.get().notes == "second"

    def test_non_writer_gets_403(self, recording, note_url, make_user, user):
        from django.contrib.contenttypes.models import ContentType

        other = make_user()
        # A read grant is not enough to write the note.
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
            object_id=str(recording.pk),
            access_giver=user,
            access_target=other,
            can_read=True,
        )
        c = Client()
        c.force_login(other)
        assert _put(c, note_url, {"notes": "x"}).status_code == 403

    def test_note_length_limit_is_enforced(self, auth_client, recording, note_url, settings):
        settings.EXAMPLE_NOTE_MAX_LENGTH = 10
        c, _user = auth_client
        assert _put(c, note_url, {"notes": "x" * 11}).status_code == 400
        assert not RecordingNote.objects.exists()

    def test_public_hash_is_the_stored_name_prefix_not_content_hash(self, auth_client, recording):
        # Regression: the template used to resolve by content_hash, which no
        # response ever serves as the URL hash — so its own flow always 404'd.
        c, _user = auth_client
        recording.content_hash = "B" * 64
        recording.save(update_fields=["content_hash"])
        assert _put(c, f"/project/api/v1/notes/{'B' * 32}", {"notes": "x"}).status_code == 404
        assert _put(c, f"/project/api/v1/notes/{'A' * 32}", {"notes": "x"}).status_code == 200


class TestCsrfChokepointDiscipline:
    def test_require_auth_calls_the_session_csrf_chokepoint(self):
        # Regression: the template's _require_auth used to skip
        # enforce_session_csrf, teaching a session write outside the chokepoint.
        from projects.example.urls import _require_auth

        assert "enforce_session_csrf(request)" in inspect.getsource(_require_auth)

    def test_no_endpoint_reads_request_user_directly(self):
        # The chokepoint only covers callers resolved through _require_auth*.
        import projects.example.urls as example_urls

        source = inspect.getsource(example_urls)
        endpoint_source = source.split("# Endpoints")[1]
        assert "request.user" not in endpoint_source


def _grant(recording, giver, target, **flags):
    from django.contrib.contenttypes.models import ContentType

    flags.setdefault("can_read", True)
    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
        object_id=str(recording.pk),
        access_giver=giver,
        access_target=target,
        **flags,
    )


@pytest.mark.django_db
class TestDeidentifiedReader:
    """5e-02: a reader whose grant carries apply_middleware gets neither the note's text nor its site identifier, which
    name the recording's subject, nor a user key."""

    def test_the_subjects_details_are_withheld(self, recording, note_url, make_user, user):
        RecordingNote.objects.create(recording=recording, site_id="MRN-123", notes="Patient Jane Doe", reviewed_by=user)
        reader = make_user()
        _grant(recording, user, reader, apply_middleware=True)
        c = Client()
        c.force_login(reader)
        data = c.get(note_url).json()
        assert data["withheld"] is True
        assert data["site_id"] == "" and data["notes"] == ""
        assert data["reviewed"] is True and data["reviewed_by_me"] is False
        assert "reviewed_by_id" not in data and str(user.pk) not in json.dumps(data).replace(data["created_at"], "")

    def test_a_raw_reader_is_served_the_note_dated_to_the_month(self, recording, note_url, make_user, user):
        RecordingNote.objects.create(recording=recording, site_id="S-1", notes="baseline")
        reader = make_user()
        _grant(recording, user, reader, apply_middleware=False)
        c = Client()
        c.force_login(reader)
        data = c.get(note_url).json()
        assert data["withheld"] is False and data["notes"] == "baseline"
        assert data["created_at"][8:19] == "01T00:00:00"

    def test_a_de_identified_writer_gets_the_note_back_withheld(self, recording, note_url, make_user, user):
        writer = make_user()
        _grant(recording, user, writer, can_write=True, apply_middleware=True)
        c = Client()
        c.force_login(writer)
        data = _put(c, note_url, {"reviewed": True}).json()
        assert data["withheld"] is True and data["notes"] == "" and data["reviewed_by_me"] is True

    @pytest.mark.parametrize("body", [{"notes": ""}, {"site_id": ""}, {"notes": "x", "reviewed": True}])
    def test_a_de_identified_writer_cannot_overwrite_text_they_cannot_read(
        self, recording, note_url, make_user, user, body
    ):
        RecordingNote.objects.create(recording=recording, site_id="MRN-123", notes="Patient Jane Doe")
        writer = make_user()
        _grant(recording, user, writer, can_write=True, apply_middleware=True)
        c = Client()
        c.force_login(writer)
        assert _put(c, note_url, body).status_code == 403
        note = RecordingNote.objects.get(recording=recording)
        assert (note.site_id, note.notes, note.reviewed_at) == ("MRN-123", "Patient Jane Doe", None)


@pytest.mark.django_db
class TestWritePath:
    """5e-09: the reviewer is the caller, and a PUT tells a stranger nothing about whether the recording exists."""

    def test_the_reviewer_is_the_caller(self, auth_client, recording, note_url):
        c, user = auth_client
        data = _put(c, note_url, {"reviewed": True}).json()
        assert data["reviewed"] is True and data["reviewed_by_me"] is True
        note = RecordingNote.objects.get(recording=recording)
        assert note.reviewed_by == user and note.reviewed_at is not None

    def test_a_reviewer_id_in_the_body_is_ignored(self, auth_client, recording, note_url, make_user):
        c, user = auth_client
        other = make_user()
        _put(c, note_url, {"reviewed_by_id": other.pk, "reviewed_at": "2020-01-01T00:00:00Z"})
        note = RecordingNote.objects.get(recording=recording)
        assert note.reviewed_by is None and note.reviewed_at is None

    def test_an_omitted_field_keeps_its_value(self, auth_client, recording, note_url):
        c, _user = auth_client
        _put(c, note_url, {"site_id": "S-1", "notes": "first"})
        _put(c, note_url, {"notes": "second"})
        note = RecordingNote.objects.get(recording=recording)
        assert (note.site_id, note.notes) == ("S-1", "second")

    def test_a_stranger_gets_404_not_403(self, recording, note_url, make_user):
        c = Client()
        c.force_login(make_user())
        assert _put(c, note_url, {"notes": "x"}).status_code == 404


@pytest.mark.django_db
def test_the_project_api_serves_no_docs_without_debug(client):
    assert client.get("/project/api/v1/openapi.json").status_code != 200
    assert client.get("/project/api/v1/docs").status_code != 200


@pytest.mark.django_db
class TestAuditStamp:
    """The audit trail names the project that wrote, so it can still say so once the project is archived."""

    @pytest.fixture(autouse=True)
    def active(self, monkeypatch):
        monkeypatch.setenv("EPICURRENTS_PROJECT", "example")

    def test_the_request_and_its_change_name_the_project(self, auth_client, recording, note_url):
        from activity.models import Activity, ObjectChangeLog

        c, _user = auth_client
        assert _put(c, note_url, {"site_id": "S-1", "notes": "x"}).status_code == 200
        assert Activity.objects.get(path=note_url).project == "example"
        note = RecordingNote.objects.get()
        changes = ObjectChangeLog.objects.filter(content_type__app_label="example", object_id=str(note.pk))
        assert {change.project for change in changes} == {"example"}
