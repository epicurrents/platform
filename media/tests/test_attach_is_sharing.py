"""Attaching a media file gives it to every reader of the parent, so it takes the right to share the file."""

from datetime import timedelta

import pytest
from django.utils import timezone

from conftest import patch_json, recording_hash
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
