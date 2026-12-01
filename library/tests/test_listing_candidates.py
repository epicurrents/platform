"""The dataset listing and the catalogue narrow to their candidates before the per-object read check.

A reader's listing costs queries in proportion to the datasets they authored or hold a grant on, not to every dataset in
the deployment. Which datasets each listing returns is pinned beside its other tests; these pin the grant sources and
the query count.
"""

from datetime import date

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext

from library.models import Dataset
from library.tests.test_browse_facets import _member, _recording
from library.tests.test_release import _grant, _release

pytestmark = pytest.mark.django_db

DATASETS = "/api/v1/library/datasets/"
CATALOGUE = "/api/v1/library/catalogue/"


def _names(client, url):
    response = client.get(url)
    assert response.status_code == 200, response.content
    return [row["name"] for row in response.json()]


def _query_count(client, url, expected):
    with CaptureQueriesContext(connection) as ctx:
        assert _names(client, url) == expected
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
