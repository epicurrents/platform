"""An annotation is changed only while its target is in the caller's reach, and a sequential key confirms nothing.

The by-hash and code routes follow the rule the listings follow
([annotations/README.md](../README.md), *An annotation on a hidden target is out of reach*).
"""

import json

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from annotations.models import Code, Event
from conftest import patch_json, post_json
from epicurrents.models import AccessRight
from library.models import Collection, Dataset, DatasetItem, DatasetRelease
from media.models import MediaFile
from recordings.models import Recording

EVENTS = "/annotations/api/v1/events/"
CODES = "/annotations/api/v1/codes/"
HASH = "E" * 32

pytestmark = pytest.mark.django_db


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _recording(author, letter="A", **fields):
    fields = {"status": Recording.Status.READY, **fields}
    return Recording.objects.create(
        author=author,
        original_name="a.edf",
        stored_name=letter * 32 + ".edf",
        file_hash=letter * 64,
        file_size=1,
        **fields,
    )


def _share(obj, giver, target, **fields):
    AccessRight.objects.create(
        content_type=_ct(obj),
        object_id=str(obj.pk),
        access_giver=giver,
        access_target=target,
        **{"can_read": True, **fields},
    )


def _event(author, target, object_hash=HASH, **fields):
    return Event.objects.create(
        author=author,
        target_content_type=_ct(target),
        target_object_id=str(target.pk),
        object_hash=object_hash,
        name="spike",
        timestamp=1.0,
        **fields,
    )


def _code(event):
    return Code.objects.create(content_type=_ct(event), object_id=str(event.pk), standard="ICD10", value="G40.9")


def _new_code(parent_key, model=Event):
    content_type = ContentType.objects.get_for_model(model)
    return {"content_type_id": content_type.pk, "object_id": str(parent_key), "standard": "ICD10", "value": "G40.9"}


def _hide(recording, how):
    if how == "failed":
        Recording.objects.filter(pk=recording.pk).update(status=Recording.Status.FAILED)
    else:
        Recording.objects.filter(pk=recording.pk).update(deleted_at=timezone.now())


@pytest.fixture
def rated(client, user, make_user):
    """A recording of *user*'s with an annotation by a rater it is shared with, who is signed in."""
    rater = make_user()
    recording = _recording(user)
    _share(recording, user, rater)
    client.force_login(rater)
    return recording, rater, _event(rater, recording)


@pytest.mark.parametrize("how", ["failed", "trashed"])
class TestTheRatersOwnRowOnAHiddenRecording:
    def test_by_hash(self, client, rated, how):
        recording, _rater, event = rated
        _hide(recording, how)
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "changed"}).status_code == 404
        assert client.delete(f"{EVENTS}{HASH}").status_code == 404
        event.refresh_from_db()
        assert event.name == "spike"

    def test_codes(self, client, rated, how):
        recording, _rater, event = rated
        code = _code(event)
        _hide(recording, how)
        assert post_json(client, CODES, _new_code(event.pk)).status_code == 404
        assert patch_json(client, f"{CODES}{code.pk}", {"value": "G40.1"}).status_code == 404
        assert client.delete(f"{CODES}{code.pk}").status_code == 404
        code.refresh_from_db()
        assert code.value == "G40.9"


class TestAnUnreleasedMember:
    """A rater who does not manage the dataset reaches no row of theirs on a member it has not released."""

    @pytest.fixture
    def gate(self):
        def gate(member, *, released=False):
            dataset = Dataset.objects.create(author=member.author, name="gated", release_gated=True)
            release = (
                DatasetRelease.objects.create(dataset=dataset, released_on=timezone.now().date()) if released else None
            )
            DatasetItem.objects.create(
                dataset=dataset, content_type=_ct(member), object_id=str(member.pk), release=release
            )

        return gate

    @pytest.mark.parametrize("released", [True, False])
    def test_a_recording(self, client, rated, gate, released):
        recording, _rater, _event_ = rated
        gate(recording, released=released)
        expected = 200 if released else 404
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "changed"}).status_code == expected
        assert len(client.get(f"{EVENTS}mine").json()["items"]) == (1 if released else 0)

    def test_a_media_file(self, client, user, make_user, gate):
        rater = make_user()
        media = MediaFile.objects.create(
            author=user, original_name="a.pdf", stored_name="a.pdf", content_hash="C" * 32, file_size=1
        )
        _share(media, user, rater)
        code = _code(_event(rater, media))
        client.force_login(rater)
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "changed"}).status_code == 200
        gate(media)
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "again"}).status_code == 404
        assert client.delete(f"{CODES}{code.pk}").status_code == 404

    @pytest.mark.parametrize("released", [True, False])
    def test_the_listing_and_the_create_on_a_media_file(self, client, user, make_user, gate, released):
        """404 to the rater, as the media API answers, and still open to the file's author."""
        rater = make_user()
        media = MediaFile.objects.create(
            author=user, original_name="a.pdf", stored_name="a.pdf", content_hash="C" * 32, file_size=1
        )
        for reader in (rater, user):
            _share(media, user, reader, can_annotate=True)
        gate(media, released=released)
        named = {"target_content_type_id": _ct(media).pk, "target_object_id": media.content_hash}
        for caller, letter, expected in ((rater, "F", 200 if released else 404), (user, "G", 200)):
            client.force_login(caller)
            assert client.get(EVENTS, named).status_code == expected
            body = {**named, "object_hash": letter * 32, "name": "note", "timestamp": 1.0}
            assert post_json(client, EVENTS, body).status_code == expected
        assert Event.objects.filter(author=rater).exists() is released


class TestReach:
    def test_an_author_annotates_their_own_object_named_by_key(self, client, user, make_user):
        """A collection has no hash, and its author holds no row on it."""
        collection = Collection.objects.create(author=user, name="mine")
        body = {
            "target_content_type_id": _ct(collection).pk,
            "target_object_id": str(collection.pk),
            "object_hash": HASH,
            "name": "note",
            "timestamp": 1.0,
        }
        client.force_login(user)
        assert post_json(client, EVENTS, body).status_code == 200
        client.force_login(make_user())
        assert post_json(client, EVENTS, body).status_code == 404

    def test_a_reader_of_a_target_named_by_key_lists_it_and_needs_the_right_to_add(self, client, user, make_user):
        from django.contrib.auth.models import Group

        group, reader = Group.objects.create(name="annotated"), make_user()
        named = {"target_content_type_id": _ct(group).pk, "target_object_id": str(group.pk)}
        body = {**named, "object_hash": HASH, "name": "note", "timestamp": 1.0}
        client.force_login(reader)
        assert client.get(EVENTS, named).status_code == 404
        _share(group, user, reader)
        assert client.get(EVENTS, named).status_code == 200
        assert post_json(client, EVENTS, body).status_code == 403
        AccessRight.objects.update(can_annotate=True)
        assert post_json(client, EVENTS, body).status_code == 200

    def test_the_recordings_author_reaches_their_failed_recording(self, client, user):
        recording = _recording(user)
        code = _code(_event(user, recording))
        _hide(recording, "failed")
        client.force_login(user)
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "changed"}).status_code == 200
        assert patch_json(client, f"{CODES}{code.pk}", {"value": "G40.1"}).status_code == 200

    def test_a_superuser_reaches_no_code_on_a_trashed_recording(self, superuser_client, user):
        client, _superuser = superuser_client
        recording = _recording(user)
        code = _code(_event(user, recording))
        _hide(recording, "trashed")
        assert client.delete(f"{CODES}{code.pk}").status_code == 404

    @pytest.mark.parametrize("how", ["failed", "trashed"])
    def test_a_hidden_targets_row_does_not_shadow_a_reachable_one(self, client, rated, user, how):
        recording, rater, hidden = rated
        other = _recording(user, "B")
        _share(other, user, rater)
        reachable = _event(rater, other)
        _hide(recording, how)
        assert patch_json(client, f"{EVENTS}{HASH}", {"name": "changed"}).status_code == 200
        reachable.refresh_from_db()
        hidden.refresh_from_db()
        assert (reachable.name, hidden.name) == ("changed", "spike")


class TestCodeKeysConfirmNothing:
    """A code and its parent are named by sequential keys."""

    def test_a_stranger_cannot_tell_a_key_in_use(self, client, rated, make_user):
        _recording_, _rater, event = rated
        code = _code(event)
        client.force_login(make_user())
        for used, unused in ((event.pk, event.pk + 1000), (event.pk, "²"), (event.pk, "9" * 40)):
            taken = post_json(client, CODES, _new_code(used))
            free = post_json(client, CODES, _new_code(unused))
            assert (taken.status_code, taken.json()) == (free.status_code, free.json()) == (404, free.json())
        for method in ("patch", "delete"):
            send = getattr(client, method)
            body = {"data": json.dumps({"value": "G40.1"}), "content_type": "application/json"}
            taken, free = send(f"{CODES}{code.pk}", **body), send(f"{CODES}{code.pk + 1000}", **body)
            assert (taken.status_code, taken.json()) == (free.status_code, free.json()) == (404, free.json())

    def test_a_reader_of_the_target_is_refused(self, client, rated, user):
        recording, _rater, _event_ = rated
        code = _code(_event(user, recording, "D" * 32))
        assert patch_json(client, f"{CODES}{code.pk}", {"value": "G40.1"}).status_code == 403
        assert client.delete(f"{CODES}{code.pk}").status_code == 403
        assert post_json(client, CODES, _new_code(code.object_id)).status_code == 403

    def test_a_code_whose_annotation_is_gone(self, client, rated):
        _recording_, _rater, event = rated
        code = _code(event)
        Code.objects.filter(pk=code.pk).update(object_id=str(event.pk + 1000))
        assert client.delete(f"{CODES}{code.pk}").status_code == 404


class TestTargetKeysConfirmNothing:
    def _list(self, client, model, object_id):
        content_type = ContentType.objects.get_for_model(model)
        query = {"target_content_type_id": content_type.pk, "target_object_id": str(object_id)}
        return client.get(EVENTS, query).status_code

    def test_a_model_with_a_hash_is_not_named_by_key(self, client, user, make_user):
        dataset = Dataset.objects.create(author=user, name="D", object_hash="F" * 32)
        client.force_login(make_user())
        assert self._list(client, Dataset, dataset.pk) == 404
        assert self._list(client, Dataset, dataset.pk + 1000) == 404
        assert self._list(client, Dataset, "F" * 32) == 403
        client.force_login(user)
        _share(dataset, user, user)
        assert self._list(client, Dataset, dataset.pk) == 404
        assert self._list(client, Dataset, "F" * 32) == 200

    def test_a_model_named_by_key_answers_404_to_a_stranger(self, client, user, make_user):
        assert "object_hash" not in {field.name for field in ContentType._meta.get_fields()}
        client.force_login(make_user())
        in_use = ContentType.objects.order_by("pk").first().pk
        assert self._list(client, ContentType, in_use) == 404
        assert self._list(client, ContentType, 10**6) == 404
        for unusable in ("²", "9" * 40, "x"):
            assert self._list(client, ContentType, unusable) == 404
