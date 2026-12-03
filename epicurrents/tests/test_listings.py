"""The parts every listing under per-object access shares: narrowing to candidates and cutting the page.

``read_page`` counts its offset and limit over the rows that pass, decides them a chunk at a time and reads no chunk
it does not need. ``narrow_to_candidates`` filters by the candidates inside the database, and ``readable_keys``
decides a chunk as ``can_read_object`` decides each of its objects.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext

from epicurrents import permissions
from epicurrents.listings import iter_readable, narrow_to_candidates, read_page, readable_keys
from epicurrents.models import AccessRight
from epicurrents.permissions import (
    can_read_object,
    get_read_candidate_ids,
    read_candidate_filter,
    register_read_permission_extension,
)
from recordings.models import Recording


def _rows(count):
    return [SimpleNamespace(pk=index) for index in range(count)]


def _even(calls=None):
    def readable(chunk):
        if calls is not None:
            calls.append([row.pk for row in chunk])
        return {row.pk for row in chunk if row.pk % 2 == 0}

    return readable


class TestReadPage:
    def test_offset_and_limit_count_the_rows_that_pass(self):
        page = read_page(_rows(40), _even(), offset=3, limit=4, chunk_size=5)
        assert [row.pk for row in page] == [6, 8, 10, 12]

    def test_a_page_is_full_across_a_chunk_boundary(self):
        page = read_page(_rows(40), _even(), offset=0, limit=7, chunk_size=4)
        assert [row.pk for row in page] == [0, 2, 4, 6, 8, 10, 12]

    def test_a_short_last_page_ends_with_the_rows(self):
        page = read_page(_rows(9), _even(), offset=3, limit=10, chunk_size=4)
        assert [row.pk for row in page] == [6, 8]

    def test_no_chunk_is_decided_past_the_page(self):
        calls = []
        read_page(_rows(40), _even(calls), offset=0, limit=2, chunk_size=5)
        assert calls == [[0, 1, 2, 3, 4]]

    def test_rows_are_decided_in_chunks_of_the_size_given(self):
        calls = []
        assert len(read_page(_rows(11), _even(calls), offset=0, limit=50, chunk_size=4)) == 6
        assert [len(call) for call in calls] == [4, 4, 3]

    def test_iteration_is_lazy(self):
        calls = []
        rows = iter_readable(_rows(40), _even(calls), chunk_size=5)
        assert calls == []
        assert next(rows).pk == 0
        assert len(calls) == 1


def _recording(author, **kwargs):
    name = uuid4().hex.upper()
    defaults = {"author": author, "stored_name": f"{name}.edf", "file_size": 1, "status": Recording.Status.READY}
    defaults.update(kwargs)
    return Recording.objects.create(**defaults)


def _right(obj, giver, **kwargs):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct, object_id=str(obj.pk), access_giver=giver, can_read=True, **kwargs
    )


@pytest.mark.django_db
class TestNarrowToCandidates:
    def test_keeps_authored_and_granted_rows(self, user, make_user):
        reader = make_user()
        own = _recording(reader)
        granted = _recording(user)
        _right(granted, user, access_target=reader)
        _recording(user)
        assert set(narrow_to_candidates(reader, Recording.objects.all())) == {own, granted}

    def test_the_candidates_stay_in_the_database(self, user, make_user):
        reader = make_user()
        for _ in range(3):
            _right(_recording(user), user, access_target=reader)
        ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        with CaptureQueriesContext(connection) as ctx:
            queryset = narrow_to_candidates(reader, Recording.objects.all())
        assert len(ctx.captured_queries) == 0
        with CaptureQueriesContext(connection) as ctx:
            assert len(queryset) == 3
        assert len(ctx.captured_queries) == 1

    def test_unchanged_when_an_extension_cannot_name_its_candidates(self, user, make_user):
        reader = make_user()
        _recording(user)

        def grant_nothing(user, obj, share_token=None):
            return False

        register_read_permission_extension(grant_nothing)
        try:
            assert narrow_to_candidates(reader, Recording.objects.all()).count() == 1
        finally:
            permissions._READ_PERMISSION_EXTENSIONS.remove(grant_nothing)

    def test_a_source_may_answer_with_a_set_or_a_queryset(self, user, make_user):
        reader = make_user()
        by_set, by_queryset = _recording(user), _recording(user)
        _recording(user)
        ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        _right(by_queryset, user, access_target=user)

        def grant_nothing(user, obj, share_token=None):
            return False

        def other_grant_nothing(user, obj, share_token=None):
            return False

        owner_rows = AccessRight.objects.filter(content_type=ct, access_target=user).values_list("object_id", flat=True)
        register_read_permission_extension(grant_nothing, candidate_ids=lambda user, content_type: {by_set.pk})
        register_read_permission_extension(other_grant_nothing, candidate_ids=lambda user, content_type: owner_rows)
        try:
            assert set(narrow_to_candidates(reader, Recording.objects.all())) == {by_set, by_queryset}
            assert get_read_candidate_ids(reader, ct) == {str(by_set.pk), str(by_queryset.pk)}
        finally:
            for checker in (grant_nothing, other_grant_nothing):
                permissions._READ_PERMISSION_EXTENSIONS.remove(checker)
                permissions._READ_CANDIDATE_SOURCES.pop(checker)

    def test_a_caller_who_is_not_signed_in_has_an_empty_filter(self):
        from django.contrib.auth.models import AnonymousUser

        ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        assert not Recording.objects.filter(read_candidate_filter(AnonymousUser(), ct, "stored_name")).exists()


@pytest.mark.django_db
class TestReadableKeys:
    def test_decides_each_object_as_the_per_object_check_does(self, user, make_user):
        reader = make_user()
        own = _recording(reader)
        granted = _recording(user)
        _right(granted, user, access_target=reader)
        failed = _recording(user, status=Recording.Status.FAILED)
        _right(failed, user, access_target=reader)
        recordings = [own, granted, failed, _recording(user)]

        expected = {r.pk for r in recordings if r.author_id == reader.pk or can_read_object(reader, r)}
        assert readable_keys(reader, recordings) == expected == {own.pk, granted.pk}

    def test_authorship_alone_passes_only_when_asked(self, user):
        own = _recording(user)
        assert readable_keys(user, [own]) == {own.pk}
        assert readable_keys(user, [own], authored=False) == set()

    def test_no_object_without_an_author_passes_for_a_caller_without_an_account(self):
        from django.contrib.auth.models import AnonymousUser, Group

        assert readable_keys(AnonymousUser(), [Group.objects.create(name="authorless")]) == set()
