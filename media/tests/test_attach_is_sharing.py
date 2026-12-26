"""Attaching a media file gives it to every reader of the parent, so it takes the right to share the file."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from activity.audit import rollback_refusal
from activity.models import ObjectChangeLog
from conftest import patch_json, post_json, recording_hash
from epicurrents import granting
from library.tests.test_release import _grant, _recording
from media.models import MediaFile

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(client, user, make_user):
    """A file of *user*'s, and a signed-in delegate with a recording of their own."""
    delegate = make_user()
    media = MediaFile.objects.create(
        author=user, original_name="a.pdf", stored_name="a.pdf", content_hash="C" * 32, file_size=1
    )
    recording = _recording(delegate)
    client.force_login(delegate)
    return media, recording, delegate


def _attach(client, media, recording):
    body = {"attached_to": {"type": "recording", "id": recording_hash(recording)}}
    response = patch_json(client, f"/media/api/v1/{media.content_hash}", body)
    media.refresh_from_db()
    return response.status_code, media.attachment_object_id == str(recording.pk)


@pytest.mark.parametrize(
    "terms",
    [
        {"can_share": False, "apply_middleware": False},
        {"can_share": True, "apply_middleware": True},
        {"can_share": True, "apply_middleware": False, "expires_at": timezone.now() + timedelta(days=3650)},
    ],
    ids=["no share", "de-identified", "expiring"],
)
def test_a_delegate_who_could_not_grant_it_is_refused(client, user, world, terms):
    media, recording, delegate = world
    _grant(media, user, target=delegate, can_write=True, **terms)
    assert _attach(client, media, recording) == (403, False)


def test_a_delegate_who_could_grant_it_attaches_it(client, user, world):
    media, recording, delegate = world
    _grant(media, user, target=delegate, can_write=True, can_share=True, apply_middleware=False)
    assert _attach(client, media, recording) == (200, True)


def test_the_author_attaches_their_file(client, user, world):
    media, _recording_, _delegate = world
    client.force_login(user)
    assert _attach(client, media, _recording(user, stored_name=f"{'B' * 32}.edf")) == (200, True)


def test_a_held_file_is_not_attached(client, user, world, monkeypatch):
    media, _recording_, _delegate = world
    monkeypatch.setitem(granting._SHARE_GUARDS, "media.mediafile", [lambda obj: "held"])
    client.force_login(user)
    assert _attach(client, media, _recording(user, stored_name=f"{'B' * 32}.edf")) == (409, False)


def test_a_write_grantee_still_edits_and_detaches(client, user, world):
    media, recording, delegate = world
    _grant(media, user, target=delegate, can_write=True)
    client.force_login(user)
    parent = _recording(user, stored_name=f"{'B' * 32}.edf")
    assert _attach(client, media, parent) == (200, True)
    _grant(parent, user, target=delegate, can_write=True)
    client.force_login(delegate)
    assert _attach(client, media, parent) == (200, True)
    url = f"/media/api/v1/{media.content_hash}"
    assert patch_json(client, url, {"display_name": "x", "attached_to": {"type": "", "id": ""}}).status_code == 200


def test_a_file_already_attached_is_not_moved_without_share(client, user, world):
    media, recording, delegate = world
    parent = _recording(user, stored_name=f"{'B' * 32}.edf")
    client.force_login(user)
    assert _attach(client, media, parent) == (200, True)
    _grant(media, user, target=delegate, can_write=True)
    client.force_login(delegate)
    assert _attach(client, media, recording) == (403, False)


def test_a_share_right_through_a_group_counts(client, user, world):
    media, recording, delegate = world
    group = Group.objects.create(name="sharers")
    delegate.groups.add(group)
    _grant(media, user, group=group, can_write=True, can_share=True, apply_middleware=False)
    assert _attach(client, media, recording) == (200, True)


def test_a_rollback_does_not_undo_a_detach(client, user, world):
    media, recording, delegate = world
    _grant(recording, delegate, target=user, can_write=True)
    _grant(media, user, target=delegate, can_write=True)
    client.force_login(user)
    assert _attach(client, media, recording) == (200, True)
    url = f"/media/api/v1/{media.content_hash}"
    assert patch_json(client, url, {"attached_to": {"type": "", "id": ""}}).status_code == 200

    attach, detach = ObjectChangeLog.objects.filter(
        content_type__model="mediafile", object_id=str(media.pk), action=ObjectChangeLog.ACTION_MODIFY
    ).order_by("pk")
    client.force_login(delegate)
    assert post_json(client, f"/api/v1/activity/rollback/{detach.pk}", {}).status_code != 200
    assert post_json(client, "/api/v1/activity/rollback/bulk", {"change_ids": [detach.pk]}).status_code == 403
    media.refresh_from_db()
    assert media.attachment_object_id == ""
    media.attachment_content_type, media.attachment_object_id = attach.content_type, "1"
    assert rollback_refusal(attach, media) is None


@pytest.mark.skipif(not connection.features.has_select_for_update, reason="needs row locks")
def test_an_edit_locks_the_file_so_that_it_writes_back_no_attachment_taken_off(client, user, world):
    media, _recording_, _delegate = world
    client.force_login(user)
    with CaptureQueriesContext(connection) as queries:
        assert patch_json(client, f"/media/api/v1/{media.content_hash}", {"display_name": "x"}).status_code == 200
    assert any("FOR UPDATE" in q["sql"] and "media_mediafile" in q["sql"] for q in queries)


class TestTheParentsOwnerDetaches:
    """A recording's writer takes off a file somebody else attached, and does nothing else to it (2c-06)."""

    @pytest.fixture
    def attached(self, client, user, world):
        media, recording, delegate = world
        _grant(recording, delegate, target=user, can_write=True)
        client.force_login(user)
        assert _attach(client, media, recording) == (200, True)
        client.force_login(delegate)
        return media, recording, delegate

    DETACH = {"attached_to": {"type": "", "id": ""}}

    def _patch(self, client, media, body):
        status = patch_json(client, f"/media/api/v1/{media.content_hash}", body).status_code
        media.refresh_from_db()
        return status

    def test_the_recordings_author_detaches(self, client, attached):
        media, _recording_, _delegate = attached
        assert self._patch(client, media, self.DETACH) == 200
        assert media.attachment_object_id == ""

    @pytest.mark.parametrize(
        "extra",
        [{"display_name": "x"}, {"time_offset": None}, {"media_type": "video"}],
        ids=lambda body: next(iter(body)),
    )
    def test_and_changes_nothing_else(self, client, attached, extra):
        media, recording, _delegate = attached
        assert self._patch(client, media, self.DETACH | extra) == 403
        assert self._patch(client, media, extra) == 403
        assert media.attachment_object_id == str(recording.pk)

    def test_nor_moves_or_trashes_it(self, client, attached):
        media, recording, delegate = attached
        other = _recording(delegate, stored_name=f"{'D' * 32}.edf")
        assert _attach(client, media, other) == (403, False)
        assert client.delete(f"/media/api/v1/{media.content_hash}").status_code == 403
        media.refresh_from_db()
        assert (media.attachment_object_id, media.deleted_at) == (str(recording.pk), None)

    def test_a_reader_of_the_recording_does_not(self, client, attached, make_user):
        media, recording, delegate = attached
        reader = make_user()
        _grant(recording, delegate, target=reader)
        client.force_login(reader)
        assert self._patch(client, media, self.DETACH) == 403

    def test_a_writer_the_recording_is_hidden_from_does_not(self, client, user, attached, make_user):
        media, recording, delegate = attached
        writer = make_user()
        _grant(recording, delegate, target=writer, can_write=True)
        type(recording).objects.filter(pk=recording.pk).update(status="failed")
        client.force_login(writer)
        assert self._patch(client, media, self.DETACH) == 403


def test_a_write_grantee_does_not_trash_a_file(client, user, world):
    media, _recording_, delegate = world
    _grant(media, user, target=delegate, can_write=True)
    assert client.delete(f"/media/api/v1/{media.content_hash}").status_code == 403
    media.refresh_from_db()
    assert media.deleted_at is None
