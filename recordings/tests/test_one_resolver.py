"""Regression tests for the one recording resolver in recordings/lookup.py.

Each class reproduces a finding's proof of concept against the fixed code: a recording is named by its hash alone on
every public route, and a recording hidden from the caller (FAILED and not theirs, or an unreleased gated member they
do not manage) answers as a missing one on every route that names it, writes included. The route matrix
(``epicurrents/tests/test_route_matrix.py``) holds the same answers per caller; these tests hold the mechanism.
"""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from model_bakery import baker

from activity.models import ObjectChangeLog
from activity.system_activity import with_system_activity
from annotations.models import Event
from conftest import patch_json, post_json
from epicurrents.models import AccessRight
from library.models import Collection, CollectionItem, Dataset, DatasetItem
from media.models import MediaFile
from recordings.lookup import find_recording, find_recordings, recording_hidden_from, resolve_recording
from recordings.models import Recording

pytestmark = pytest.mark.django_db

READY_HASH = "A1" * 16
FAILED_HASH = "F0" * 16
MEDIA_HASH = "ED" * 16


def _client(user) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _ct(model):
    return ContentType.objects.get_for_model(model, for_concrete_model=False)


def _recording(author, stored_hash: str, status=Recording.Status.READY) -> Recording:
    return baker.make(
        Recording,
        author=author,
        stored_name=f"{stored_hash}.edf",
        file_extension=".edf",
        file_size=1,
        status=status,
        display_name="",
    )


def _grant(obj, giver, target, **flags) -> AccessRight:
    flags.setdefault("can_read", True)
    return AccessRight.objects.create(
        content_type=_ct(type(obj)), object_id=str(obj.pk), access_giver=giver, access_target=target, **flags
    )


@pytest.fixture
def people(make_user):
    author, grantee, stranger = make_user(), make_user(), make_user()
    return author, grantee, stranger


@pytest.fixture
def failed(people):
    """A FAILED recording of the author's, on which the grantee holds read and write."""
    author, grantee, _stranger = people
    recording = _recording(author, FAILED_HASH, Recording.Status.FAILED)
    _grant(recording, author, author, can_write=True, can_share=True)
    _grant(recording, author, grantee, can_write=True)
    return recording


class TestTheLookup:
    def test_a_hash_finds_the_live_recording_and_a_key_finds_nothing(self, people):
        author, _grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        assert find_recording(READY_HASH.lower()) == recording
        assert find_recording(str(recording.pk)) is None
        Recording.objects.filter(pk=recording.pk).update(deleted_at=recording.created_at)
        assert find_recording(READY_HASH) is None

    def test_a_failed_recording_is_hidden_from_all_but_its_author_and_superusers(self, people, failed, superuser):
        author, grantee, _stranger = people
        assert not recording_hidden_from(failed, author)
        assert not recording_hidden_from(failed, superuser)
        assert recording_hidden_from(failed, grantee)

    def test_hidden_and_missing_answer_the_same_404(self, people, failed):
        _author, grantee, _stranger = people
        answers = []
        for value in (FAILED_HASH, "0" * 32):
            with pytest.raises(Exception) as caught:
                resolve_recording(value, grantee)
            answers.append((caught.value.status_code, str(caught.value)))
        assert answers[0] == answers[1] == (404, "Recording not found")


class TestOneResolver:
    """Re-review of PR 43: the batch lookups built their own prefix match, so the claim of one resolver could regress."""

    def test_the_batch_lookup_answers_as_the_single_one(self, people):
        author, _grantee, _stranger = people
        older = _recording(author, READY_HASH)
        newer = baker.make(
            Recording, author=author, stored_name=f"{READY_HASH}.bdf", file_extension=".bdf", file_size=1
        )
        bare = baker.make(Recording, author=author, stored_name="B2" * 16, file_extension="", file_size=1)
        found = find_recordings([READY_HASH.lower(), "B2" * 16, str(older.pk), "not a hash", "0" * 32])
        assert found == {READY_HASH: find_recording(READY_HASH), "B2" * 16: bare}
        assert found[READY_HASH] == newer

    def test_no_module_outside_the_resolver_matches_recordings_by_stored_name_prefix(self):
        from pathlib import Path

        from epicurrents.tests.source_scan import in_converter_checkout

        root = Path(__file__).resolve().parents[2]
        allowed = {Path("recordings/lookup.py"), Path("recordings/models.py")}
        offenders = []
        for path in root.rglob("*.py"):
            relative = path.relative_to(root)
            parts = relative.parts
            if "tests" in parts or "migrations" in parts or parts[0] in {"node_modules", "frontend", "docs", ".venv"}:
                continue
            if relative in allowed or relative.name == "conftest.py" or in_converter_checkout(path):
                continue
            if "stored_name__startswith" in path.read_text(encoding="utf-8", errors="ignore"):
                offenders.append(str(relative))
        assert offenders == []

    def test_the_removed_helpers_answer_for_one_release(self, people, failed):
        from recordings.api.v1 import ninja

        author, grantee, _stranger = people
        assert ninja._failed_hidden_for_caller(failed, grantee, None) is True
        assert ninja._hidden_for_caller(failed, author, None) is False
        assert ninja._resolve_recording_by_hash(FAILED_HASH.lower()) == failed


class TestWritesOnAHiddenRecording:
    """2a-03, 2b-03, 6a-02: PATCH and DELETE reached a FAILED recording through a write grant."""

    def test_a_write_grantee_cannot_patch_or_trash_a_failed_recording(self, people, failed):
        _author, grantee, _stranger = people
        client = _client(grantee)
        patched = patch_json(client, f"/recordings/api/v1/{FAILED_HASH}", {"display_name": "renamed"})
        trashed = client.delete(f"/recordings/api/v1/{FAILED_HASH}")
        assert (patched.status_code, trashed.status_code) == (404, 404)
        failed.refresh_from_db()
        assert failed.display_name == "" and failed.deleted_at is None

    def test_the_author_still_patches_their_failed_recording(self, people, failed):
        author, _grantee, _stranger = people
        response = patch_json(_client(author), f"/recordings/api/v1/{FAILED_HASH}", {"display_name": "mine"})
        assert response.status_code == 200


class TestLibraryItems:
    """6a-01 and 2c-07: an add answered 403, 404 or 422 by key; rm-02 and rm-03 on the listings and moves."""

    def test_unreadable_failed_and_missing_recordings_answer_alike(self, people, failed):
        author, _grantee, stranger = people
        readable_elsewhere = _recording(author, READY_HASH)
        collection = baker.make(Collection, author=stranger)
        url = f"/api/v1/library/collections/{collection.pk}/items/"
        client = _client(stranger)
        answers = {
            value: post_json(client, url, {"content_type_id": _ct(Recording).pk, "object_id": value})
            for value in (READY_HASH, FAILED_HASH, "0" * 32)
        }
        assert {(r.status_code, r.content) for r in answers.values()} == {(404, b'{"detail": "Recording not found"}')}
        key = post_json(client, url, {"content_type_id": _ct(Recording).pk, "object_id": str(readable_elsewhere.pk)})
        assert key.status_code == 400
        assert not CollectionItem.objects.exists()

    def test_the_author_sees_and_moves_a_failed_member(self, people, failed):
        author, _grantee, _stranger = people
        source = baker.make(Collection, author=author)
        target = baker.make(Collection, author=author)
        item = CollectionItem.objects.create(collection=source, content_type=_ct(Recording), object_id=str(failed.pk))
        client = _client(author)
        listed = client.get(f"/api/v1/library/collections/{source.pk}/items/").json()
        assert [row["object_hash"] for row in listed] == [FAILED_HASH]
        moved = post_json(
            client, f"/api/v1/library/collections/{source.pk}/items/{item.pk}/move", {"target_collection_id": target.pk}
        )
        assert moved.status_code == 200
        assert moved.json()["object_hash"] == FAILED_HASH

    def test_a_trashed_member_is_not_moved(self, people):
        author, _grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        source = baker.make(Collection, author=author)
        target = baker.make(Collection, author=author)
        item = CollectionItem.objects.create(
            collection=source, content_type=_ct(Recording), object_id=str(recording.pk)
        )
        Recording.objects.filter(pk=recording.pk).update(deleted_at=recording.created_at)
        moved = post_json(
            _client(author),
            f"/api/v1/library/collections/{source.pk}/items/{item.pk}/move",
            {"target_collection_id": target.pk},
        )
        assert moved.status_code == 404
        item.refresh_from_db()
        assert item.collection_id == source.pk

    def test_a_dataset_write_grantee_does_not_move_a_failed_member(self, people, failed):
        author, grantee, _stranger = people
        dataset = Dataset.objects.create(author=author, name="ds")
        _grant(dataset, author, grantee, can_write=True)
        folder = dataset.folders.create(name="f")
        item = DatasetItem.objects.create(dataset=dataset, content_type=_ct(Recording), object_id=str(failed.pk))
        moved = post_json(
            _client(grantee),
            f"/api/v1/library/datasets/{dataset.object_hash}/items/{item.pk}/move",
            {"folder_id": folder.pk},
        )
        assert moved.status_code == 404
        item.refresh_from_db()
        assert item.folder_id is None


class TestGatedDatasetsKeepTheirGate:
    """2d-06: a write grantee ended the gate by trashing the dataset or removing an unreleased member."""

    @pytest.fixture
    def gated(self, people):
        author, grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        dataset = Dataset.objects.create(author=author, name="gated", release_gated=True)
        item = DatasetItem.objects.create(dataset=dataset, content_type=_ct(Recording), object_id=str(recording.pk))
        _grant(dataset, author, grantee, can_write=True)
        return dataset, item

    def test_a_write_grantee_cannot_trash_it_or_remove_an_unreleased_member(self, people, gated):
        _author, grantee, _stranger = people
        dataset, item = gated
        client = _client(grantee)
        removed = client.delete(f"/api/v1/library/datasets/{dataset.object_hash}/items/{item.pk}/")
        trashed = client.delete(f"/api/v1/library/datasets/{dataset.object_hash}/")
        assert (removed.status_code, trashed.status_code) == (403, 403)
        dataset.refresh_from_db()
        assert dataset.deleted_at is None and DatasetItem.objects.filter(pk=item.pk).exists()

    def test_a_media_member_is_released_like_a_recording_and_can_then_be_removed(self, people, gated):
        from datetime import timedelta

        from django.utils import timezone

        from library.models import DatasetRelease
        from library.release import eligible_items

        author, grantee, _stranger = people
        dataset, _item = gated
        media = baker.make(MediaFile, author=author, content_hash=MEDIA_HASH)
        item = DatasetItem.objects.create(dataset=dataset, content_type=_ct(MediaFile), object_id=str(media.pk))
        DatasetItem.objects.filter(pk=item.pk).update(added_at=item.added_at - timedelta(days=120))
        client = _client(grantee)
        url = f"/api/v1/library/datasets/{dataset.object_hash}/items/{item.pk}/"

        today = timezone.localdate()
        assert client.delete(url).status_code == 403
        # A media member is dated by when it was added and released by the same run as a recording, so the refusal
        # lasts only until the release that publishes it.
        assert item.pk in {eligible.pk for eligible in eligible_items(dataset, as_of=today)}
        release = DatasetRelease.objects.create(dataset=dataset, released_on=today, member_count=1)
        DatasetItem.objects.filter(pk=item.pk).update(release=release)
        assert client.delete(url).status_code == 200

    def test_the_author_can(self, people, gated):
        author, _grantee, _stranger = people
        dataset, item = gated
        client = _client(author)
        assert client.delete(f"/api/v1/library/datasets/{dataset.object_hash}/items/{item.pk}/").status_code == 200
        assert client.delete(f"/api/v1/library/datasets/{dataset.object_hash}/").status_code == 200


class TestMediaParents:
    """2c-10 and 2c-11: the media API confirmed and named a FAILED parent; annotations named media by stored name."""

    @pytest.fixture
    def media(self, people, failed):
        author, grantee, _stranger = people
        media = baker.make(
            MediaFile,
            author=author,
            content_hash=MEDIA_HASH,
            attachment_content_type=_ct(Recording),
            attachment_object_id=str(failed.pk),
        )
        _grant(media, author, author, can_write=True)
        _grant(media, author, grantee)
        return media

    def test_a_reader_of_the_media_is_not_told_its_failed_parent(self, people, media):
        author, grantee, _stranger = people
        assert _client(grantee).get(f"/media/api/v1/{MEDIA_HASH}").json()["attached_to"] is None
        listed = _client(grantee).get("/media/api/v1/").json()
        assert [row["attached_to"] for row in listed] == [None]
        assert _client(author).get(f"/media/api/v1/{MEDIA_HASH}").json()["attached_to"] == {
            "type": "recording",
            "id": FAILED_HASH,
        }

    def test_attaching_to_a_hidden_recording_answers_as_a_missing_one(self, people, failed):
        _author, grantee, _stranger = people
        own = baker.make(MediaFile, author=grantee, content_hash="BE" * 16)
        _grant(own, grantee, grantee, can_write=True)
        client = _client(grantee)
        answers = [
            patch_json(client, f"/media/api/v1/{own.content_hash}", {"attached_to": {"type": "recording", "id": h}})
            for h in (FAILED_HASH, "0" * 32)
        ]
        assert [(r.status_code, r.json()) for r in answers] == [
            (400, {"detail": "Recording to attach to not found"})
        ] * 2

    def test_an_annotation_on_media_names_it_by_content_hash(self, people, media):
        author, _grantee, _stranger = people
        Event.objects.create(
            author=author,
            target_content_type=_ct(MediaFile),
            target_object_id=str(media.pk),
            object_hash="E" * 32,
            name="on media",
            timestamp=0.1,
        )
        rows = _client(author).get("/annotations/api/v1/events/mine").json()["items"]
        assert [row["target_hash"] for row in rows] == [MEDIA_HASH]


class TestAnnotationTargets:
    """2c-07: a recording's primary key named a target; rm-05: ``/mine`` named a FAILED recording."""

    def test_a_recordings_key_is_no_target(self, people):
        author, _grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        _grant(recording, author, author, can_write=True)
        client = _client(author)
        query = {"target_content_type_id": _ct(Recording).pk}
        by_key = client.get("/annotations/api/v1/events/", {**query, "target_object_id": str(recording.pk)})
        by_hash = client.get("/annotations/api/v1/events/", {**query, "target_object_id": READY_HASH})
        assert (by_key.status_code, by_hash.status_code) == (404, 200)

    def test_mine_leaves_out_an_annotation_on_a_failed_recording_of_someone_elses(self, people, failed):
        author, grantee, _stranger = people
        for user, object_hash in ((grantee, "G" * 32), (author, "H" * 32)):
            Event.objects.create(
                author=user,
                target_content_type=_ct(Recording),
                target_object_id=str(failed.pk),
                object_hash=object_hash,
                name="spike",
                timestamp=0.1,
            )
        assert _client(grantee).get("/annotations/api/v1/events/mine").json()["items"] == []
        rows = _client(author).get("/annotations/api/v1/events/mine").json()["items"]
        assert [row["target_hash"] for row in rows] == [FAILED_HASH]


def _rename(recording) -> None:
    """Change *recording* inside an audited scope, so the signals write its change entry."""
    with with_system_activity("recordings.recording.update", interface="command"):
        recording.display_name = "changed"
        recording.save(update_fields=["display_name"])


class TestChangeListing:
    """0b-07: the change listing served a FAILED recording's entries, by key and to the millisecond, to a grantee."""

    def test_a_write_grantee_is_listed_no_entry_of_a_failed_recording(self, people, failed):
        _author, grantee, _stranger = people
        _rename(failed)
        assert ObjectChangeLog.objects.filter(content_type=_ct(Recording), object_id=str(failed.pk)).exists()
        items = _client(grantee).get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert items == []

    def test_a_visible_recordings_entries_are_named_by_hash_and_dated_to_the_month(self, people):
        author, grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        _grant(recording, author, grantee, can_write=True)
        _rename(recording)
        items = _client(grantee).get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert items
        assert {item["object_id"] for item in items} == {READY_HASH}
        assert all(item["created_at"].startswith(items[0]["created_at"][:8] + "01T00:00:00") for item in items)


class TestReviewFollowUps:
    """Two gaps the review of this change found: a collection move named an unreleased gated member, and the change
    listing judged a purged recording by nothing."""

    def test_a_collection_move_does_not_name_a_gated_member_the_caller_cannot_see(self, people):
        author, _grantee, stranger = people
        recording = _recording(author, READY_HASH)
        _grant(recording, author, stranger)
        source = baker.make(Collection, author=stranger)
        target = baker.make(Collection, author=stranger)
        item = CollectionItem.objects.create(
            collection=source, content_type=_ct(Recording), object_id=str(recording.pk)
        )
        gated = Dataset.objects.create(author=author, name="gated", release_gated=True)
        DatasetItem.objects.create(dataset=gated, content_type=_ct(Recording), object_id=str(recording.pk))
        moved = post_json(
            _client(stranger),
            f"/api/v1/library/collections/{source.pk}/items/{item.pk}/move",
            {"target_collection_id": target.pk},
        )
        assert moved.status_code == 404
        assert READY_HASH not in moved.content.decode()

    def test_a_purged_failed_recordings_entries_stay_hidden(self, people, failed):
        _author, grantee, _stranger = people
        _rename(failed)
        Recording._base_manager.filter(pk=failed.pk).delete()
        assert ObjectChangeLog.objects.filter(content_type=_ct(Recording), object_id=str(failed.pk)).exists()
        items = _client(grantee).get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert FAILED_HASH not in {item["object_id"] for item in items}


TRASHED_HASH = "7A" * 16


def _trash(recording) -> None:
    from django.utils import timezone

    with with_system_activity("recordings.recording.delete", interface="command"):
        recording.deleted_at = timezone.now()
        recording.save(update_fields=["deleted_at"])


class TestChangeLogTrashAndGone:
    """R1-07: the change log served and rolled back a trashed recording's entries for a write grantee. R1-06: an
    entry on a recording that is gone answered 500, reading a column the change log does not have."""

    def _trashed(self, people):
        author, grantee, _stranger = people
        recording = _recording(author, TRASHED_HASH)
        _grant(recording, author, author, can_write=True, can_share=True)
        _grant(recording, author, grantee, can_write=True)
        _rename(recording)
        _trash(recording)
        return recording

    def test_a_write_grantee_neither_lists_nor_rolls_back_a_trashed_recordings_entries(self, people):
        _author, grantee, _stranger = people
        recording = self._trashed(people)
        rename = ObjectChangeLog.objects.get(
            content_type=_ct(Recording), object_id=str(recording.pk), changes__has_key="display_name"
        )
        client = _client(grantee)
        items = client.get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert TRASHED_HASH not in {item["object_id"] for item in items}
        assert post_json(client, f"/api/v1/activity/rollback/{rename.pk}", {}).status_code == 404
        recording.refresh_from_db()
        assert recording.display_name == "changed"

    def test_the_author_still_lists_a_trashed_recordings_entries(self, people):
        author, _grantee, _stranger = people
        self._trashed(people)
        items = _client(author).get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert TRASHED_HASH in {item["object_id"] for item in items}

    def test_an_entry_on_a_recording_that_is_gone_is_refused_not_a_500(self, people, make_user):
        author, _grantee, _stranger = people
        recording = _recording(author, READY_HASH)
        key = recording.pk
        with with_system_activity("recordings.recording.purge", interface="command"):
            recording.delete()
        entry = ObjectChangeLog.objects.filter(content_type=_ct(Recording), object_id=str(key)).order_by("pk").first()
        client = _client(make_user())
        client.raise_request_exception = False
        assert post_json(client, f"/api/v1/activity/rollback/{entry.pk}", {}).status_code in (403, 404)

    def test_a_gone_trashed_recordings_entries_stay_hidden(self, people):
        _author, grantee, _stranger = people
        recording = self._trashed(people)
        key = recording.pk
        with with_system_activity("recordings.recording.purge", interface="command"):
            recording.delete()
        client = _client(grantee)
        items = client.get("/api/v1/activity/changes/", {"model": "recording"}).json()["items"]
        assert TRASHED_HASH not in {item["object_id"] for item in items}
        deletion = ObjectChangeLog.objects.get(content_type=_ct(Recording), object_id=str(key), action="delete")
        assert post_json(client, f"/api/v1/activity/rollback/{deletion.pk}", {}).status_code == 404

    def test_every_entry_of_a_purged_trashed_recording_answers_alike(self, people, make_user):
        recording = self._trashed(people)
        key = recording.pk
        with with_system_activity("recordings.recording.purge", interface="command"):
            recording.delete()
        entries = ObjectChangeLog.objects.filter(content_type=_ct(Recording), object_id=str(key))
        for caller in (people[1], make_user()):
            client = _client(caller)
            answers = {post_json(client, f"/api/v1/activity/rollback/{entry.pk}", {}).status_code for entry in entries}
            assert answers == {404}

    def test_a_bulk_rollback_of_a_trashed_recordings_entry_is_refused(self, people):
        _author, grantee, _stranger = people
        recording = self._trashed(people)
        rename = ObjectChangeLog.objects.get(
            content_type=_ct(Recording), object_id=str(recording.pk), changes__has_key="display_name"
        )
        response = post_json(_client(grantee), "/api/v1/activity/rollback/bulk", {"change_ids": [rename.pk]})
        assert response.status_code in (403, 404)
        recording.refresh_from_db()
        assert recording.display_name == "changed"


class TestChangeLogAnnotationsOnATrashedRecording:
    """An entry on an annotation is judged by its target: the change log listed a write grantee's own event on a
    trashed recording and rolled it back, where every annotation route answers 404."""

    def _event_on_trashed(self, people):
        author, grantee, _stranger = people
        recording = _recording(author, TRASHED_HASH)
        _grant(recording, author, author, can_write=True, can_share=True)
        _grant(recording, author, grantee, can_write=True)
        with with_system_activity("annotations.event.create", interface="command"):
            event = Event.objects.create(
                author=grantee,
                target_content_type=_ct(Recording),
                target_object_id=str(recording.pk),
                object_hash="F" * 32,
                name="mine",
                timestamp=0.1,
            )
        with with_system_activity("annotations.event.update", interface="command"):
            event.name = "edited"
            event.save(update_fields=["name"])
        _trash(recording)
        return recording, event

    def _entries(self, event):
        return ObjectChangeLog.objects.filter(content_type=_ct(Event), object_id=str(event.pk))

    def test_the_grantee_neither_lists_nor_rolls_back_their_event(self, people):
        _author, grantee, _stranger = people
        _recording_row, event = self._event_on_trashed(people)
        client = _client(grantee)
        listed = {item["id"] for item in client.get("/api/v1/activity/changes/").json()["items"]}
        assert not listed & set(self._entries(event).values_list("pk", flat=True))
        edit = self._entries(event).get(changes__has_key="name")
        assert post_json(client, f"/api/v1/activity/rollback/{edit.pk}", {}).status_code == 404
        bulk = post_json(client, "/api/v1/activity/rollback/bulk", {"change_ids": [edit.pk]})
        assert bulk.status_code in (403, 404)
        event.refresh_from_db()
        assert event.name == "edited"

    def test_a_deleted_event_on_a_trashed_recording_stays_hidden(self, people):
        _author, grantee, _stranger = people
        _recording_row, event = self._event_on_trashed(people)
        key = event.pk
        with with_system_activity("annotations.event.delete", interface="command"):
            event.delete()
        deletion = ObjectChangeLog.objects.get(content_type=_ct(Event), object_id=str(key), action="delete")
        assert post_json(_client(grantee), f"/api/v1/activity/rollback/{deletion.pk}", {}).status_code == 404
        assert not Event.objects.filter(pk=key).exists()

    def test_the_event_is_listed_again_once_the_recording_is_restored(self, people):
        _author, grantee, _stranger = people
        recording, event = self._event_on_trashed(people)
        with with_system_activity("recordings.recording.restore", interface="command"):
            recording.deleted_at = None
            recording.save(update_fields=["deleted_at"])
        listed = {item["id"] for item in _client(grantee).get("/api/v1/activity/changes/").json()["items"]}
        assert set(self._entries(event).values_list("pk", flat=True)) <= listed
