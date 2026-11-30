"""The recording listing narrows to its candidates before the per-object read check.

A reader holding a few grants among many recordings must not cost a per-object check of every row, several queries
each, on a listing the home page polls. These tests pin that the narrowed listing
returns what the per-object check grants, that its query count does not grow with the recordings the caller cannot
read, and that an extension with no batch answer still lists what it grants.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from epicurrents import permissions
from epicurrents.models import AccessRight
from epicurrents.permissions import get_read_candidate_ids, register_read_permission_extension
from library.models import Dataset, DatasetItem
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
        expired = _recording(user)
        _right(expired, user, access_target=reader, expires_at=timezone.now() - timedelta(days=1))
        failed = _recording(user, status=Recording.Status.FAILED)
        _right(failed, user, access_target=reader)
        _recording(user)

        client.force_login(reader)
        assert _hashes(client.get(LIST_URL)) == {_hash(r) for r in (own, direct, via_group, via_dataset)}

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
