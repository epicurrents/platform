"""A delegate's revocation never widens the terms the delegate is served, whichever row it removes.

Look-back finding on PR 41, which PR 44 opened: the check resolved the delegate's rows without the row being removed,
but let the rows that lapse with it stand, so a de-identified row the delegate had given a group of their own stood in
for the author's, and the delete left them reading raw. The check now settles what remains.
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test import Client
from django.utils import timezone

from epicurrents.models import AccessRight
from epicurrents.permissions import get_read_access_result
from library.models import Dataset
from library.tests.test_release import _grant

pytestmark = pytest.mark.django_db


def _group(*users, name):
    group = Group.objects.create(name=name)
    for user in users:
        user.groups.add(group)
    return group


def _revoke(user, dataset, right) -> int:
    client = Client()
    client.force_login(user)
    return client.delete(f"/api/v1/library/datasets/{dataset.object_hash}/access/{right.pk}/").status_code


def _raw(user, dataset) -> bool:
    terms = get_read_access_result(user, dataset)
    return terms.granted and not terms.apply_middleware


@pytest.fixture
def world(make_user):
    """A dataset its author gave *delegate* de-identified with share, and raw to a group the delegate is in."""
    author, delegate = make_user(), make_user()
    dataset = Dataset.objects.create(author=author, name="set")
    raw_group = _group(delegate, name="raw")
    return {
        "author": author,
        "delegate": delegate,
        "dataset": dataset,
        "own": _grant(dataset, author, target=delegate, can_share=True, apply_middleware=True),
        "raw_group": raw_group,
        "raw": _grant(dataset, author, group=raw_group, apply_middleware=False),
    }


class TestWhatIsLeftIsSettled:
    def test_a_row_the_delegate_gave_their_own_group_does_not_stand_in(self, world):
        """The reproduced case: the group row rests on the row being removed, so it lapses with it."""
        client = Client()
        client.force_login(world["delegate"])
        second = _group(world["delegate"], name="second")
        url = f"/api/v1/library/datasets/{world['dataset'].object_hash}/access/"
        given = client.post(url, {"access_target_group_id": second.pk}, content_type="application/json")
        assert given.status_code == 201
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 403
        assert not _raw(world["delegate"], world["dataset"])

    def test_nor_does_it_when_it_rests_on_another_share_row(self, world):
        """The delegate's gift would stand on the group's share, until anybody removed it."""
        AccessRight.objects.filter(pk=world["raw"].pk).update(can_share=True)
        second = _group(world["delegate"], name="second")
        _grant(world["dataset"], world["delegate"], group=second, apply_middleware=True)
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 403

    def test_a_row_that_expires_first_does_not_stand_in(self, world):
        second = _group(world["delegate"], name="second")
        soon = _grant(world["dataset"], world["author"], group=second, apply_middleware=True)
        AccessRight.objects.filter(pk=soon.pk).update(expires_at=timezone.now() + timedelta(minutes=1))
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 403

    def test_a_row_the_author_gave_a_group_does(self, world):
        second = _group(world["delegate"], name="second")
        _grant(world["dataset"], world["author"], group=second, can_share=True, apply_middleware=True)
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 200
        assert not _raw(world["delegate"], world["dataset"])

    def test_a_row_given_raw_and_served_de_identified_counts_as_served(self, make_user):
        """Stored raw by a giver who has since been de-identified: the row's own flag says raw, its holder reads not."""
        author, giver, delegate = make_user(), make_user(), make_user()
        dataset = Dataset.objects.create(author=author, name="set")
        givers = _grant(dataset, author, target=giver, can_share=True, apply_middleware=False)
        own = _grant(dataset, giver, target=delegate, can_share=True, apply_middleware=False)
        _grant(dataset, author, group=_group(delegate, name="raw"), apply_middleware=False)
        AccessRight.objects.filter(pk=givers.pk).update(apply_middleware=True)
        assert not _raw(delegate, dataset)
        assert _revoke(delegate, dataset, own) == 403
        assert not _raw(delegate, dataset)

    @pytest.mark.parametrize("by_group", [False, True])
    def test_the_row_the_givers_right_rests_on_is_refused(self, make_user, by_group):
        author, giver, delegate = make_user(), make_user(), make_user()
        dataset = Dataset.objects.create(author=author, name="set")
        target = {"group": _group(giver, name="givers")} if by_group else {"target": giver}
        upstream = _grant(dataset, author, can_share=True, apply_middleware=True, **target)
        _grant(dataset, giver, target=delegate, can_share=True, apply_middleware=True)
        _grant(dataset, author, group=_group(delegate, name="raw"), apply_middleware=False)
        assert _revoke(delegate, dataset, upstream) == 403
        assert not _raw(delegate, dataset)

    def test_a_row_that_leaves_the_terms_alone_is_the_delegates_to_remove(self, world, make_user):
        third = _grant(world["dataset"], world["author"], target=make_user(), apply_middleware=True)
        assert _revoke(world["delegate"], world["dataset"], third) == 200
        given = _grant(world["dataset"], world["delegate"], target=make_user(), apply_middleware=True)
        assert _revoke(world["delegate"], world["dataset"], given) == 200


class TestTheRowsAreLocked:
    def test_a_row_removed_since_it_was_looked_up_is_404(self, world, monkeypatch):
        """The endpoint finds the row, waits for the lock, and finds the other revocation has taken it."""
        from library.api.v1 import ninja as api

        check = api.ensure_can_revoke

        def removed_first(request, user, obj, right, rights):
            AccessRight.objects.filter(pk=right.pk).delete()
            return check(request, user, obj, right, rights)

        monkeypatch.setattr(api, "ensure_can_revoke", removed_first)
        assert _revoke(world["author"], world["dataset"], world["raw"]) == 404

    @pytest.mark.skipif(connection.vendor != "postgresql", reason="SQLite takes no row locks")
    @pytest.mark.django_db(transaction=True)
    def test_two_revocations_at_once_do_not_both_pass(self, world):
        """Each alone leaves the other row withholding; both together would leave the raw one."""
        second = _grant(
            world["dataset"],
            world["author"],
            group=_group(world["delegate"], name="second"),
            can_share=True,
            apply_middleware=True,
        )
        barrier, answers = threading.Barrier(2), []

        def revoke(right):
            try:
                barrier.wait()
                answers.append(_revoke(world["delegate"], world["dataset"], right))
            finally:
                connection.close()

        threads = [threading.Thread(target=revoke, args=(right,)) for right in (world["own"], second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert sorted(answers) == [200, 403]
        assert not _raw(world["delegate"], world["dataset"])
