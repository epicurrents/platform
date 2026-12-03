"""The dataset listing, the catalogue and a tag's item listing narrow to their candidates before the per-object check.

A reader's listing costs queries in proportion to the objects they authored or hold a grant on, not to every object in
the deployment or every row under a tag. Which rows each listing returns is pinned beside its other tests; these pin the
grant sources and the query count.
"""

from datetime import date

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext

from epicurrents import permissions
from epicurrents.permissions import register_read_permission_extension
from library.models import Dataset, Tag
from library.tests.test_browse_facets import _member, _recording, _tag
from library.tests.test_release import _grant, _release
from recordings.models import Recording

pytestmark = pytest.mark.django_db

DATASETS = "/api/v1/library/datasets/"
CATALOGUE = "/api/v1/library/catalogue/"
TAGS = "/api/v1/library/tags/"


def _names(client, url, **params):
    response = client.get(url, params)
    assert response.status_code == 200, response.content
    return [row["name"] for row in response.json()]


def _query_count(client, url, expected, **params):
    with CaptureQueriesContext(connection) as ctx:
        assert _names(client, url, **params) == expected
    return len(ctx.captured_queries)


def _released(author, name, index):
    dataset = Dataset.objects.create(author=author, name=name, release_gated=True)
    _release(dataset, _member(dataset, _recording(author, index)), on=date(2026, 10, 14))
    return dataset


class TestDatasetListing:
    def test_lists_own_direct_and_group_datasets_and_nothing_else(self, client, user, make_user):
        reader = make_user()
        group = Group.objects.create(name="dataset-readers")
        reader.groups.add(group)
        Dataset.objects.create(author=reader, name="a own")
        _grant(Dataset.objects.create(author=user, name="b direct"), user, target=reader)
        _grant(Dataset.objects.create(author=user, name="c group"), user, group=group)
        Dataset.objects.create(author=user, name="d unshared")
        client.force_login(reader)
        assert _names(client, DATASETS) == ["a own", "b direct", "c group"]

    def test_query_count_does_not_grow_with_unshared_datasets(self, client, user, make_user):
        reader = make_user()
        _grant(Dataset.objects.create(author=user, name="shared"), user, target=reader)
        client.force_login(reader)
        _query_count(client, DATASETS, ["shared"])  # The first request warms per-process caches.
        before = _query_count(client, DATASETS, ["shared"])
        for index in range(20):
            Dataset.objects.create(author=user, name=f"unshared {index}")
        assert _query_count(client, DATASETS, ["shared"]) == before

    def test_query_count_does_not_grow_with_shared_datasets(self, client, user, make_user):
        reader = make_user()
        names = ["shared 00", "shared 01"]
        for name in names:
            _grant(Dataset.objects.create(author=user, name=name), user, target=reader)
        client.force_login(reader)
        _query_count(client, DATASETS, names)  # The first request warms per-process caches.
        before = _query_count(client, DATASETS, names)
        for index in range(2, 22):
            names.append(f"shared {index:02d}")
            _grant(Dataset.objects.create(author=user, name=names[-1]), user, target=reader)
        assert _query_count(client, DATASETS, names) == before


class TestCatalogue:
    def test_query_count_does_not_grow_with_unshared_released_datasets(self, client, user, make_user):
        reader = make_user()
        _grant(_released(user, "shared", 0), user, target=reader)
        client.force_login(reader)
        _query_count(client, CATALOGUE, ["shared"])  # The first request warms per-process caches.
        before = _query_count(client, CATALOGUE, ["shared"])
        for index in range(1, 11):
            _released(user, f"unshared {index}", index)
        assert _query_count(client, CATALOGUE, ["shared"]) == before


def _tag_items_url(tag):
    return f"/api/v1/library/tags/{tag.pk}/items/"


def _tagged(author, tag, index, **fields):
    recording = _recording(author, index, **fields)
    _tag(recording, tag)
    return recording


class TestTagItems:
    def test_lists_own_direct_group_and_dataset_items_and_nothing_else(self, client, user, make_user):
        reader = make_user()
        group = Group.objects.create(name="tag-readers")
        reader.groups.add(group)
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        own = _tagged(reader, tag, 0)
        direct = _tagged(user, tag, 1)
        _grant(direct, user, target=reader)
        via_group = _tagged(user, tag, 2)
        _grant(via_group, user, group=group)
        via_dataset = _tagged(user, tag, 3)
        dataset = Dataset.objects.create(author=user, name="shared")
        _member(dataset, via_dataset)
        _grant(dataset, user, target=reader)
        _tagged(user, tag, 4)
        failed = _tagged(user, tag, 5, status=Recording.Status.FAILED)
        _grant(failed, user, target=reader)
        client.force_login(reader)
        response = client.get(_tag_items_url(tag))
        assert response.status_code == 200, response.content
        listed = {row["object_hash"] for row in response.json()}
        assert listed == {r.stored_name.split(".")[0] for r in (own, direct, via_group, via_dataset)}

    def test_a_late_page_is_full_and_does_not_walk_the_rows_before_it(self, client, user, make_user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        dataset = Dataset.objects.create(author=user, name="shared")
        _grant(dataset, user, target=reader)
        for index in range(6):
            _member(dataset, _tagged(user, tag, index))
            _tagged(user, tag, 100 + index)
        client.force_login(reader)
        response = client.get(_tag_items_url(tag), {"limit": 2, "offset": 4})
        assert response.status_code == 200, response.content
        assert len(response.json()) == 2

    def test_query_count_does_not_grow_with_unreadable_items(self, client, user, make_user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        _grant(_tagged(user, tag, 0), user, target=reader)
        client.force_login(reader)

        def count(**params):
            with CaptureQueriesContext(connection) as ctx:
                response = client.get(_tag_items_url(tag), params)
                assert response.status_code == 200, response.content
                assert len(response.json()) == (0 if params.get("offset") else 1)
            return len(ctx.captured_queries)

        count()  # The first request warms per-process caches, such as content types.
        before, before_late = count(), count(offset=50)
        for index in range(1, 21):
            _tagged(user, tag, index)
        assert (count(), count(offset=50)) == (before, before_late)

    def test_query_count_does_not_grow_with_readable_items(self, client, user, make_user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        dataset = Dataset.objects.create(author=user, name="shared")
        _grant(dataset, user, target=reader)

        def add(start, stop):
            for index in range(start, stop, 2):
                _grant(_tagged(user, tag, index), user, target=reader)
                _member(dataset, _tagged(user, tag, index + 1))

        def count(expected):
            with CaptureQueriesContext(connection) as ctx:
                response = client.get(_tag_items_url(tag), {"limit": 200})
                assert response.status_code == 200, response.content
                assert len(response.json()) == expected
            return len(ctx.captured_queries)

        add(0, 4)
        client.force_login(reader)
        count(4)  # The first request warms per-process caches, such as content types.
        before = count(4)
        add(4, 44)
        assert count(44) == before

    def test_extension_without_a_batch_answer_keeps_the_full_check(self, client, user, make_user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        target = _tagged(user, tag, 0)
        _tagged(user, tag, 1)

        def grant_target(user, obj, share_token=None):
            return obj.pk == target.pk and isinstance(obj, type(target))

        register_read_permission_extension(grant_target)
        try:
            client.force_login(reader)
            response = client.get(_tag_items_url(tag))
            assert response.status_code == 200, response.content
            assert [row["object_hash"] for row in response.json()] == [target.stored_name.split(".")[0]]
        finally:
            permissions._READ_PERMISSION_EXTENSIONS.remove(grant_target)


class TestTagReach:
    def test_a_tag_is_reached_through_a_shared_dataset_and_not_through_an_unreadable_object(
        self, client, user, make_user
    ):
        reader = make_user()
        shared_tag = Tag.objects.create(author=user, name="shared label")
        hidden_tag = Tag.objects.create(author=user, name="hidden label")
        dataset = Dataset.objects.create(author=user, name="shared")
        _member(dataset, _tagged(user, shared_tag, 0))
        _grant(dataset, user, target=reader)
        _tagged(user, hidden_tag, 1)
        client.force_login(reader)
        assert _names(client, TAGS) == ["shared label"]

    def test_query_count_does_not_grow_with_unreadable_tagged_objects(self, client, user, make_user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="label")
        _grant(_tagged(user, tag, 0), user, target=reader)
        client.force_login(reader)
        _query_count(client, TAGS, ["label"])  # The first request warms per-process caches.
        before = _query_count(client, TAGS, ["label"])
        for index in range(1, 21):
            _tagged(user, tag, index)
        assert _query_count(client, TAGS, ["label"]) == before
