"""A delegate's revocation never widens the terms the delegate is served, whichever row it removes.

Look-back finding on PR 41, which PR 44 opened: the check resolved the delegate's rows without the row being removed,
but let the rows that lapse with it stand, so a de-identified row the delegate had given a group of their own stood in
for the author's, and the delete left them reading raw. The check now settles what remains.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import Client
from django.utils import timezone

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.models import AccessRight
from epicurrents.permissions import get_read_access_result, terms_by_rows
from epicurrents.tasks import purge_expired_access_rights
from library.models import Dataset, DatasetItem
from library.tests.test_release import _grant, _recording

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

    def test_a_middle_expiry_is_asked_about(self, world):
        """The stand-in lapses first, a raw stand-in outlives it, and the last row to expire withholds again."""
        now = timezone.now()
        stand_in = _grant(world["dataset"], world["author"], group=_group(world["delegate"], name="stand-in"))
        AccessRight.objects.filter(pk=stand_in.pk).update(expires_at=now + timedelta(days=1))
        AccessRight.objects.filter(pk=world["raw"].pk).update(expires_at=now + timedelta(days=2))
        AccessRight.objects.filter(pk=world["own"].pk).update(expires_at=now + timedelta(days=3))
        share = _grant(world["dataset"], world["author"], group=_group(world["delegate"], name="share"))
        AccessRight.objects.filter(pk=share.pk).update(can_share=True, can_read=False)
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 403

    def test_a_delegate_who_reads_raw_now_keeps_what_withholds_later(self, world):
        """Their own raw row wins until it expires; then only the group's row keeps them de-identified."""
        AccessRight.objects.filter(pk=world["own"].pk).update(
            apply_middleware=False, expires_at=timezone.now() + timedelta(days=1)
        )
        withholds = _grant(world["dataset"], world["author"], group=_group(world["delegate"], name="withholds"))
        assert _raw(world["delegate"], world["dataset"])
        assert _revoke(world["delegate"], world["dataset"], withholds) == 403


class TestNobodyElseIsWidened:
    """What a giver, an adder or the row's own target reads caps or is somebody's read as well."""

    @pytest.fixture
    def giver(self, world, make_user):
        """Another delegate, served de-identified by their own row and raw by a group's."""
        giver = make_user()
        giver.groups.add(world["raw_group"])
        world["giver_row"] = _grant(world["dataset"], world["author"], target=giver, can_share=True)
        return giver

    def test_two_delegates_cannot_revoke_each_others_rows(self, world, giver):
        assert _revoke(world["delegate"], world["dataset"], world["giver_row"]) == 403
        assert not _raw(giver, world["dataset"])

    def test_a_reader_with_nothing_raw_left_is_theirs_to_revoke(self, world, giver):
        giver.groups.clear()
        assert _revoke(world["delegate"], world["dataset"], world["giver_row"]) == 200

    def test_a_member_of_the_rows_group_is_not_widened(self, world, make_user):
        member = make_user()
        member.groups.add(world["raw_group"])
        row = _grant(world["dataset"], world["author"], group=_group(member, name="withheld"))
        assert _revoke(world["delegate"], world["dataset"], row) == 403

    def test_a_share_link_does_not_turn_raw(self, world, giver):
        token = "T" * 43
        AccessRight.objects.filter(pk=world["raw"].pk).update(can_share=True)
        _grant(world["dataset"], giver, token=token, apply_middleware=False)
        assert _revoke(world["delegate"], world["dataset"], world["giver_row"]) == 403
        assert get_read_access_result(None, world["dataset"], share_token=token).apply_middleware is True

    def test_a_dataset_member_does_not_turn_raw(self, make_user):
        """The adder's terms cap the delegate's read through a dataset, whose own row on the recording has no read."""
        author, adder, delegate = make_user(), make_user(), make_user()
        recording = _recording(author)
        capping = _grant(recording, author, target=adder, can_share=True)
        _grant(recording, author, group=_group(adder, name="raw"), can_share=True, apply_middleware=False)
        dataset = Dataset.objects.create(author=adder, name="set")
        DatasetItem.objects.create(
            dataset=dataset,
            content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
            object_id=str(recording.pk),
            added_by=adder,
        )
        _grant(dataset, adder, target=delegate, apply_middleware=False)
        own = _grant(recording, author, target=delegate, can_share=True)
        AccessRight.objects.filter(pk=own.pk).update(expires_at=timezone.now() + timedelta(days=1))
        client = Client()
        client.force_login(delegate)
        url = f"/recordings/api/v1/{recording.stored_name.split('.')[0]}/access/{capping.pk}/"
        assert client.delete(url).status_code == 403

    def test_a_delegate_does_not_turn_raw_whom_their_own_gift_withholds_from(self, world, make_user):
        """Two steps: the first is allowed because the other delegate's row stands in, and that row lapses with the
        second, whose caller, target and givers are none of them the one who would read raw."""
        second = make_user()
        theirs = _grant(world["dataset"], world["author"], target=second, can_share=True, apply_middleware=False)
        _grant(world["dataset"], second, group=_group(world["delegate"], name="stand-in"))
        assert _revoke(world["delegate"], world["dataset"], world["own"]) == 200
        assert not _raw(world["delegate"], world["dataset"])
        assert _revoke(second, world["dataset"], theirs) == 403
        assert not _raw(world["delegate"], world["dataset"])

    @pytest.mark.parametrize("through", [0, 1])
    def test_a_plain_reader_of_a_row_that_lapses_does_not_turn_raw(self, make_user, through):
        """The row to the reader is given by the caller, or by somebody the caller gave the right to share."""
        author, caller, middle, reader = (make_user() for _ in range(4))
        dataset = Dataset.objects.create(author=author, name="set")
        own = _grant(dataset, author, target=caller, can_share=True, apply_middleware=False)
        giver = caller
        if through:
            _grant(dataset, caller, target=middle, can_share=True, apply_middleware=False)
            giver = middle
        withheld = _grant(dataset, giver, target=reader)
        _grant(dataset, author, group=_group(reader, name="raw"), apply_middleware=False)
        assert _revoke(caller, dataset, withheld) == 403
        assert _revoke(caller, dataset, own) == 403
        assert not _raw(reader, dataset)

    @pytest.mark.parametrize("raw", [True, False])
    def test_a_reader_left_to_a_dataset_does_not_turn_raw(self, make_user, raw):
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author)
        _grant(recording, author, target=delegate, can_share=True)
        withheld = _grant(recording, author, target=reader)
        dataset = Dataset.objects.create(author=author, name="set")
        DatasetItem.objects.create(
            dataset=dataset, content_type=withheld.content_type, object_id=str(recording.pk), added_by=author
        )
        _grant(dataset, author, target=reader, apply_middleware=not raw)
        client = Client()
        client.force_login(delegate)
        url = f"/recordings/api/v1/{recording.stored_name.split('.')[0]}/access/{withheld.pk}/"
        assert client.delete(url).status_code == (403 if raw else 200)
        assert not _raw(reader, recording)

    def test_the_author_is_raw_whatever_the_row_so_none_of_them_is_kept_for_the_author(self, world):
        """The author gives the object's rows, and reads it raw with a de-identified group row or without it."""
        withheld = _grant(world["dataset"], world["author"], group=_group(world["author"], name="author-withheld"))
        _grant(
            world["dataset"], world["author"], group=_group(world["author"], name="author-raw"), apply_middleware=False
        )
        assert _raw(world["author"], world["dataset"])
        assert _revoke(world["delegate"], world["dataset"], withheld) == 200

    def test_many_readers_are_each_asked_about_on_their_own_rows(self, world, make_user):
        """The rows a delegate gave each expire at a time of their own, and none decides another reader's terms."""
        AccessRight.objects.filter(pk=world["own"].pk).update(apply_middleware=False)
        readers = [make_user() for _ in range(60)]
        for index, reader in enumerate(readers):
            row = _grant(world["dataset"], world["delegate"], target=reader)
            AccessRight.objects.filter(pk=row.pk).update(expires_at=timezone.now() + timedelta(days=1, seconds=index))
        settled = []

        def counting(people, rows, *args):
            settled.append(len(rows))
            return terms_by_rows(people, rows, *args)

        with mock.patch("epicurrents.granting.terms_by_rows", counting):
            assert _revoke(world["delegate"], world["dataset"], world["own"]) == 200
        assert max(settled) <= 3
        assert len(settled) <= 8 * (len(readers) + 1)

    def test_plain_links_cost_nothing_more(self, world):
        """Each link has its own expiry, and none reaches anybody the question is asked of."""
        now = timezone.now()
        links = [
            AccessRight(
                content_type=world["own"].content_type,
                object_id=str(world["dataset"].pk),
                access_giver=world["author"],
                public_share_token=f"{index:043}",
                expires_at=now + timedelta(days=1, seconds=index),
            )
            for index in range(300)
        ]
        AccessRight.objects.bulk_create(links)
        link = AccessRight.objects.get(public_share_token=f"{0:043}")
        with mock.patch("epicurrents.granting.terms_by_rows", wraps=terms_by_rows) as settled:
            assert _revoke(world["delegate"], world["dataset"], link) == 200
        assert settled.call_count == 4


def _set(author, *members, adder=None):
    """A dataset *author* wrote, holding *members*, each added by *adder* or its author."""
    dataset = Dataset.objects.create(author=author, name="set")
    for member in members:
        DatasetItem.objects.create(
            dataset=dataset,
            content_type=ContentType.objects.get_for_model(member, for_concrete_model=False),
            object_id=str(member.pk),
            added_by=adder or author,
        )
    return dataset


def _revoke_on(user, recording, right) -> int:
    client = Client()
    client.force_login(user)
    return client.delete(f"/recordings/api/v1/{recording.stored_name.split('.')[0]}/access/{right.pk}/").status_code


def _expires(right, days) -> None:
    AccessRight.objects.filter(pk=right.pk).update(expires_at=timezone.now() + timedelta(days=days))


class TestADatasetsMembers:
    """A row on a dataset holds the terms its readers have on the members, which another dataset may give raw."""

    @pytest.fixture
    def shared(self, make_user):
        """A recording in two datasets, *withheld* de-identified to the reader and *raw* raw, with a delegate on the
        first."""
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author)
        withheld, raw = _set(author, recording), _set(author, recording)
        _grant(withheld, author, target=delegate, can_share=True)
        return {
            "author": author,
            "delegate": delegate,
            "reader": reader,
            "recording": recording,
            "withheld": withheld,
            "raw": raw,
            "row": _grant(withheld, author, target=reader),
            "raw_row": _grant(raw, author, target=reader, apply_middleware=False),
        }

    def test_a_reader_does_not_turn_raw_on_a_member(self, shared):
        assert not _raw(shared["reader"], shared["recording"])
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 403
        assert not _raw(shared["reader"], shared["recording"])

    def test_the_author_may_still_revoke_it(self, shared):
        assert _revoke(shared["author"], shared["withheld"], shared["row"]) == 200

    def test_a_reader_with_nothing_raw_elsewhere_is_revoked(self, shared):
        shared["raw_row"].delete()
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200

    def test_the_datasets_author_does_not_turn_raw_on_what_others_wrote(self, shared, make_user):
        """The author reads the dataset raw whatever its rows say, and a member somebody else wrote on those rows."""
        curator = shared["reader"]
        dataset = _set(curator, shared["recording"], adder=shared["author"])
        _grant(dataset, curator, target=shared["delegate"], can_share=True)
        withheld = _grant(dataset, curator, group=_group(curator, name="withheld"))
        _grant(dataset, curator, group=_group(curator, name="raw"), apply_middleware=False)
        shared["row"].delete()
        shared["raw_row"].delete()
        assert not _raw(curator, shared["recording"])
        assert _revoke(shared["delegate"], dataset, withheld) == 403
        assert not _raw(curator, shared["recording"])

    def test_a_raw_dataset_without_the_member_is_no_reason(self, shared):
        shared["raw"].items.all().delete()
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200

    def test_nor_is_one_in_the_trash(self, shared):
        Dataset.objects.filter(pk=shared["raw"].pk).update(deleted_at=timezone.now())
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200

    def test_nor_is_a_member_its_reader_wrote(self, shared):
        type(shared["recording"]).objects.filter(pk=shared["recording"].pk).update(author=shared["reader"])
        DatasetItem.objects.update(added_by=shared["reader"])
        shared["recording"].refresh_from_db()
        assert _raw(shared["reader"], shared["recording"])
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200

    def test_nor_is_one_a_row_of_its_own_decides(self, shared):
        _grant(shared["recording"], shared["author"], target=shared["reader"])
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200
        assert not _raw(shared["reader"], shared["recording"])

    def test_a_row_of_its_own_that_expires_does_not_decide_it_for_good(self, shared):
        _expires(_grant(shared["recording"], shared["author"], target=shared["reader"]), 1)
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 403

    @pytest.mark.parametrize(("days", "status"), [(None, 200), (1, 403)])
    def test_a_third_dataset_stands_in_while_its_row_lasts(self, shared, days, status):
        third = _set(shared["author"], shared["recording"])
        row = _grant(third, shared["author"], target=shared["reader"])
        if days:
            _expires(row, days)
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == status
        assert not _raw(shared["reader"], shared["recording"])

    def test_a_dataset_the_delegate_shares_does_not_stand_in(self, shared):
        """The delegate could take that row away right after, as its giver."""
        third = _set(shared["author"], shared["recording"])
        _grant(third, shared["author"], target=shared["delegate"], can_share=True)
        _grant(third, shared["delegate"], target=shared["reader"])
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 403

    def test_a_raw_row_that_starts_to_count_later_is_asked_about(self, shared):
        """The reader's own row on the raw dataset outranks the group's withheld one, which decides once it ends."""
        shared["row"].delete()
        group_row = _grant(shared["withheld"], shared["author"], group=_group(shared["reader"], name="withheld"))
        _expires(shared["raw_row"], 1)
        _grant(shared["raw"], shared["author"], group=_group(shared["reader"], name="raw"), apply_middleware=False)
        assert _raw(shared["reader"], shared["recording"])
        assert _revoke(shared["delegate"], shared["withheld"], group_row) == 403

    def test_a_row_that_lapses_with_another_is_asked_about(self, shared, make_user):
        """The reader's row is one delegate's gift, and another removes the row that gift rests on."""
        AccessRight.objects.filter(pk=shared["row"].pk).update(access_giver=shared["delegate"])
        delegates = AccessRight.objects.get(access_target=shared["delegate"])
        second = make_user()
        _grant(shared["withheld"], shared["author"], target=second, can_share=True)
        assert _revoke(second, shared["withheld"], delegates) == 403

    def test_a_member_among_many_is_found(self, shared):
        """Members the two sets share on other terms do not stand for the one that would turn raw."""
        author, reader = shared["author"], shared["reader"]
        for index in range(1, 6):
            other = _recording(author, index=index)
            _grant(other, author, target=reader)
            for dataset in (shared["withheld"], shared["raw"]):
                _set_add(dataset, other)
        assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 403

    def test_the_cost_does_not_grow_with_the_members(self, shared, django_assert_max_num_queries):
        from recordings.models import Recording

        Recording.objects.bulk_create(
            Recording(author=shared["author"], stored_name=f"{index:064}.edf", file_size=1, status="ready")
            for index in range(300)
        )
        for recording in Recording.objects.exclude(pk=shared["recording"].pk):
            for dataset in (shared["withheld"], shared["raw"]):
                _set_add(dataset, recording)
        third = _set(shared["author"], *Recording.objects.all())
        _grant(third, shared["author"], target=shared["reader"])
        with django_assert_max_num_queries(90):
            assert _revoke(shared["delegate"], shared["withheld"], shared["row"]) == 200


def _set_add(dataset, member):
    DatasetItem.objects.create(
        dataset=dataset,
        content_type=ContentType.objects.get_for_model(member, for_concrete_model=False),
        object_id=str(member.pk),
        added_by_id=member.author_id,
    )


class TestADatasetLeftToAReader:
    """What a dataset leaves a reader of a recording whose own row is removed, now and once its rows expire."""

    @pytest.fixture
    def left(self, make_user):
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author)
        _grant(recording, author, target=delegate, can_share=True)
        _grant(_set(author, recording), author, target=reader, apply_middleware=False)
        return {
            "author": author,
            "delegate": delegate,
            "reader": reader,
            "recording": recording,
            "row": _grant(recording, author, target=reader),
        }

    @pytest.mark.parametrize(("days", "status"), [(None, 200), (1, 403)])
    def test_a_withheld_dataset_row_stands_in_while_it_lasts(self, left, days, status):
        withheld = _grant(_set(left["author"], left["recording"]), left["author"], target=left["reader"])
        if days:
            _expires(withheld, days)
        assert _revoke_on(left["delegate"], left["recording"], left["row"]) == status
        assert not _raw(left["reader"], left["recording"])

    def test_a_right_that_ends_before_the_withheld_dataset_does_is_theirs_to_remove(self, left):
        """The reader turns raw at the dataset row's end with the right or without it."""
        withheld = _grant(_set(left["author"], left["recording"]), left["author"], target=left["reader"])
        _expires(withheld, 2)
        _expires(left["row"], 1)
        assert _revoke_on(left["delegate"], left["recording"], left["row"]) == 200

    def test_a_membership_that_lapses_with_the_row_is_asked_about(self, left, make_user):
        """The withheld dataset conveys on its adder's right, so removing that leaves the reader the raw one."""
        left["row"].delete()
        adder = make_user()
        adders = _grant(left["recording"], left["author"], target=adder, can_share=True)
        withheld = _set(left["author"], left["recording"], adder=adder)
        _grant(withheld, left["author"], target=left["reader"])
        assert not _raw(left["reader"], left["recording"])
        assert _revoke_on(left["delegate"], left["recording"], adders) == 403
        assert not _raw(left["reader"], left["recording"])

    def test_an_adders_terms_that_widen_later_are_asked_about(self, left, make_user):
        """The other membership is withheld by its adder's own row, which expires before the group's raw one."""
        adder = make_user()
        own = _grant(left["recording"], left["author"], target=adder, can_share=True)
        _expires(own, 1)
        _grant(
            left["recording"],
            left["author"],
            group=_group(adder, name="adders"),
            can_share=True,
            apply_middleware=False,
        )
        DatasetItem.objects.update(added_by=adder)
        assert _revoke_on(left["delegate"], left["recording"], left["row"]) == 403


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

    @pytest.mark.skipif(connection.vendor != "postgresql", reason="SQLite takes no row locks")
    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("other", ["grant", "purge"])
    def test_a_revocation_and_another_delete_do_not_deadlock(self, world, other):
        """The other delete holds its row and the audit chain while the revocation asks for the object's rows."""
        from django.db.models.signals import pre_delete
        from model_bakery import baker

        from federation.models import FederatedPeer
        from federation.services import revoke_grant

        dataset, author = world["dataset"], world["author"]
        held = AccessRight.objects.create(
            content_type=world["own"].content_type,
            object_id=str(dataset.pk),
            access_giver=author,
            federated_peer=baker.make(FederatedPeer, url="https://peer.example.org"),
            expires_at=timezone.now() - timedelta(hours=1) if other == "purge" else None,
        )
        victim = _grant(dataset, author, group=_group(name="victim"))
        deleting, answers = threading.Event(), {}

        def linger(sender, instance, **kwargs):
            if instance.pk == held.pk:
                deleting.set()
                time.sleep(1)

        def delete_other():
            try:
                if other == "purge":
                    purge_expired_access_rights()
                else:
                    with with_system_activity("federation.grant.revoke", interface=Activity.Interface.COMMAND):
                        revoke_grant(grant=held, actor=author)
                answers["other"] = "done"
            except Exception as error:
                answers["other"] = repr(error)
            finally:
                connection.close()

        def revoke():
            try:
                deleting.wait(20)
                answers["revoke"] = _revoke(author, dataset, victim)
            except Exception as error:
                answers["revoke"] = repr(error)
            finally:
                connection.close()

        pre_delete.connect(linger, sender=AccessRight, weak=False)
        try:
            threads = [threading.Thread(target=target) for target in (delete_other, revoke)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(40)
        finally:
            pre_delete.disconnect(linger, sender=AccessRight)
        assert answers == {"other": "done", "revoke": 200}
