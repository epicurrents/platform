"""The recording listing narrows to its candidates and decides the rows that remain a chunk at a time.

A reader holding a few grants among many recordings must not cost a check of every row on a listing the home page
polls, and a reader holding many must not cost several queries for each. These tests pin that the listing returns
what the per-object check grants, page by page, that its query count grows neither with the recordings the caller
cannot read nor with those they can, and that an extension with no batch answer still lists what it grants.
"""

from datetime import date, timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from epicurrents import permissions
from epicurrents.listings import READ_PAGE_CHUNK
from epicurrents.models import AccessRight
from epicurrents.permissions import can_read_object, get_read_candidate_ids, register_read_permission_extension
from library.models import Dataset, DatasetItem, DatasetRelease
from recordings.api.v1.ninja import _with_listing_order
from recordings.models import Recording

LIST_URL = "/recordings/api/v1/"


def _recording(author, **kwargs):
    name = uuid4().hex.upper()
    defaults = {
        "author": author,
        "original_name": "test.edf",
        "stored_name": f"{name}.edf",
        "file_extension": ".edf",
        "file_size": 1024,
        "file_path": f"/tmp/{name}.edf",
        "file_hash": "a" * 64,
        "content_hash": "b" * 64,
        "status": Recording.Status.READY,
    }
    defaults.update(kwargs)
    return Recording.objects.create(**defaults)


def _right(obj, giver, **kwargs):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct, object_id=str(obj.pk), access_giver=giver, can_read=True, **kwargs
    )


def _hashes(response):
    assert response.status_code == 200
    return {row["hash"] for row in response.json()}


def _hash(recording):
    return recording.stored_name.split(".")[0]


@pytest.mark.django_db
class TestNarrowedListing:
    def test_lists_every_grant_source_and_nothing_else(self, client, user, make_user):
        reader = make_user()
        group = Group.objects.create(name="readers")
        reader.groups.add(group)
        own = _recording(reader)
        direct = _recording(user)
        _right(direct, user, access_target=reader)
        via_group = _recording(user)
        _right(via_group, user, access_target_group=group)
        via_dataset = _recording(user)
        dataset = Dataset.objects.create(author=user, name="shared")
        DatasetItem.objects.create(
            dataset=dataset,
            content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
            object_id=str(via_dataset.pk),
        )
        _right(dataset, user, access_target=reader)
        via_group_dataset = _recording(user)
        group_dataset = Dataset.objects.create(author=user, name="shared with the group")
        DatasetItem.objects.create(
            dataset=group_dataset,
            content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
            object_id=str(via_group_dataset.pk),
        )
        _right(group_dataset, user, access_target_group=group)
        expired = _recording(user)
        _right(expired, user, access_target=reader, expires_at=timezone.now() - timedelta(days=1))
        failed = _recording(user, status=Recording.Status.FAILED)
        _right(failed, user, access_target=reader)
        _recording(user)

        client.force_login(reader)
        listed = (own, direct, via_group, via_dataset, via_group_dataset)
        assert _hashes(client.get(LIST_URL)) == {_hash(r) for r in listed}

    def test_query_count_does_not_grow_with_unreadable_recordings(self, client, user, make_user):
        reader = make_user()
        granted = _recording(user)
        _right(granted, user, access_target=reader)
        client.force_login(reader)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                assert _hashes(client.get(LIST_URL)) == {_hash(granted)}
            return len(ctx.captured_queries)

        count()  # The first request warms per-process caches, such as content types.
        before = count()
        for _ in range(30):
            _recording(user)
        assert count() == before

    def test_query_count_does_not_grow_with_readable_recordings(self, client, user, make_user):
        reader = make_user()
        dataset = Dataset.objects.create(author=user, name="shared")
        _right(dataset, user, access_target=reader)
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)

        def add(count):
            for _ in range(count):
                _right(_recording(user), user, access_target=reader)
                DatasetItem.objects.create(
                    dataset=dataset, content_type=recording_ct, object_id=str(_recording(user).pk)
                )

        def count(expected):
            with CaptureQueriesContext(connection) as ctx:
                assert len(_hashes(client.get(LIST_URL, {"limit": 200}))) == expected
            return len(ctx.captured_queries)

        add(2)
        client.force_login(reader)
        count(4)  # The first request warms per-process caches, such as content types.
        before = count(4)
        add(30)
        assert count(64) == before

    def test_query_count_does_not_grow_with_unreleased_members_of_a_set_the_reader_holds(self, client, user, make_user):
        reader = make_user()
        dataset = Dataset.objects.create(author=user, name="pool", release_gated=True)
        _right(dataset, user, access_target=reader)
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        released = _recording(user)
        item = DatasetItem.objects.create(dataset=dataset, content_type=recording_ct, object_id=str(released.pk))
        item.release = DatasetRelease.objects.create(dataset=dataset, released_on=date(2026, 10, 1), member_count=1)
        item.save(update_fields=["release"])

        def add_unreleased(count):
            for _ in range(count):
                DatasetItem.objects.create(
                    dataset=dataset, content_type=recording_ct, object_id=str(_recording(user).pk)
                )

        add_unreleased(1)
        client.force_login(reader)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                assert _hashes(client.get(LIST_URL)) == {_hash(released)}
            return len(ctx.captured_queries)

        count()  # The first request warms per-process caches, such as content types.
        before = count()
        add_unreleased(30)
        assert count() == before

    def test_pages_past_one_chunk_are_cut_from_the_rows_the_per_object_check_grants(self, client, user, make_user):
        reader = make_user()
        dataset = Dataset.objects.create(author=user, name="pool", release_gated=True)
        _right(dataset, user, access_target=reader)
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        release = DatasetRelease.objects.create(dataset=dataset, released_on=date(2026, 10, 1), member_count=0)
        recordings = [_recording(user) for _ in range(READ_PAGE_CHUNK + 40)]
        DatasetItem.objects.bulk_create(
            DatasetItem(
                dataset=dataset,
                content_type=recording_ct,
                object_id=str(recording.pk),
                release=release if index % 3 == 0 else None,
                # bulk_create skips save(), which would take the dataset's author as the adder.
                added_by=user,
            )
            for index, recording in enumerate(recordings)
        )
        client.force_login(reader)

        listed = _with_listing_order(Recording.objects.filter(pk__in=[r.pk for r in recordings]))
        expected = [_hash(r) for r in listed if can_read_object(reader, r)]
        assert len(expected) == len(recordings[::3])

        def page(offset, limit):
            response = client.get(LIST_URL, {"offset": offset, "limit": limit})
            assert response.status_code == 200
            return [row["hash"] for row in response.json()]

        assert page(0, 200) == expected
        assert page(60, 15) == expected[60:75]
        assert page(len(expected) - 2, 10) == expected[-2:]

    def test_extension_without_a_batch_answer_falls_back_to_the_full_check(self, client, user, make_user):
        reader = make_user()
        target = _recording(user)

        def grant_target(user, obj, share_token=None):
            return obj.pk == target.pk

        register_read_permission_extension(grant_target)
        try:
            assert get_read_candidate_ids(reader, ContentType.objects.get_for_model(Recording)) is None
            client.force_login(reader)
            assert _hashes(client.get(LIST_URL)) == {_hash(target)}
        finally:
            permissions._READ_PERMISSION_EXTENSIONS.remove(grant_target)


@pytest.mark.django_db
class TestReadCandidateIds:
    def test_anonymous_caller_has_no_candidates(self):
        from django.contrib.auth.models import AnonymousUser

        assert get_read_candidate_ids(AnonymousUser(), ContentType.objects.get_for_model(Recording)) == set()

    def test_batch_answer_is_merged_with_direct_rows(self, user, make_user):
        reader = make_user()
        direct = _recording(user)
        _right(direct, user, access_target=reader)

        def grant_nothing(user, obj, share_token=None):
            return False

        register_read_permission_extension(grant_nothing, candidate_ids=lambda user, content_type: {"999999"})
        try:
            found = get_read_candidate_ids(reader, ContentType.objects.get_for_model(Recording))
            assert found == {str(direct.pk), "999999"}
        finally:
            permissions._READ_PERMISSION_EXTENSIONS.remove(grant_nothing)
            permissions._READ_CANDIDATE_SOURCES.pop(grant_nothing)
