"""Adding an object to a dataset shares it: finding S-C1 (2d-01) of the December 2026 security review.

A membership conveys read only while the account that added it may still share the member, on terms no better than
that account's own, decided at read time. The proofs of concept of threads 2d, 3a and V1 are the regressions here: a
de-identified grantee who may not share could put the recording in a dataset of their own, grant that dataset raw to
anyone, a share token or a peer included, and keep it reachable after the owner revoked them.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.utils import timezone

from conftest import post_json
from epicurrents import granting
from epicurrents.models import AccessRight
from epicurrents.permissions import get_federated_read_access_result, get_read_access_result
from library.models import Collection, CollectionItem, Dataset, DatasetItem
from library.permissions import lapsed_member_ids
from library.tests.test_release import HASHES, _grant, _recording
from recordings.models import Recording, RecordingMeta

pytestmark = pytest.mark.django_db

DATASETS = "/api/v1/library/datasets"
DOWNLOAD = "/recordings/api/v1/{hash}/file"
RAW = {"granted": True, "apply_middleware": False}
DEIDENTIFIED = {"granted": True, "apply_middleware": True}
# The cast's recording. Not ``HASHES[0]``: an all-digit identifier is taken for a primary key, which is 1 only where
# the database restarts its sequences per test.
MEMBER = "A" * 32


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _client(user):
    from django.test import Client

    client = Client()
    client.force_login(user)
    return client


def _terms(result) -> dict:
    if not result:
        return {"granted": False}
    return {"granted": result.granted, "apply_middleware": result.apply_middleware}


def _member(dataset, obj, adder):
    return DatasetItem.objects.create(dataset=dataset, content_type=_ct(obj), object_id=str(obj.pk), added_by=adder)


def _let_share(cast, *, apply_middleware=True):
    """Give the grantee ``can_share`` on their row on the recording, reading it on *apply_middleware*."""
    row = AccessRight.objects.get(access_target=cast["grantee"], object_id=str(cast["recording"].pk))
    row.can_share = True
    row.apply_middleware = apply_middleware
    row.save()
    return row


def _laundering_dataset(grantee, recording, **grant):
    """The 2d-01 shape written straight to the database, as a row from before the fix would be: the grantee's own
    dataset holding a recording they only read, granted onward as *grant* says."""
    dataset = Dataset.objects.create(author=grantee, name="mine")
    _member(dataset, recording, grantee)
    _grant(dataset, grantee, **grant)
    return dataset


@pytest.fixture
def cast(make_user):
    """An owner's recording, a de-identified grantee who may not share it, and an accomplice of the grantee's."""
    owner, grantee, accomplice = make_user(), make_user(), make_user()
    recording = _recording(owner, stored_name=f"{MEMBER}.edf")
    _grant(recording, owner, target=grantee, apply_middleware=True)
    return {"owner": owner, "grantee": grantee, "accomplice": accomplice, "recording": recording}


class TestTheAddRoutesAskForShare:
    """The three routes that create a membership refuse what the caller may only read."""

    def test_creating_a_dataset_with_the_recording_is_refused(self, cast):
        response = post_json(_client(cast["grantee"]), f"{DATASETS}/", {"name": "mine", "recording_hashes": [MEMBER]})
        assert response.status_code == 403, response.content
        assert not Dataset.objects.filter(name="mine").exists()

    def test_adding_the_recording_to_a_dataset_is_refused(self, cast):
        client = _client(cast["grantee"])
        mine = post_json(client, f"{DATASETS}/", {"name": "mine"}).json()["object_hash"]
        item = {"content_type_id": _ct(cast["recording"]).pk, "object_id": MEMBER}
        assert post_json(client, f"{DATASETS}/{mine}/items/", item).status_code == 403
        assert not DatasetItem.objects.exists()

    def test_a_reader_of_the_owners_dataset_is_refused_too(self, cast, make_user):
        """2d's second PoC: read through the owner's de-identified dataset, no row on the recording."""
        reader = make_user()
        owners = Dataset.objects.create(author=cast["owner"], name="owner's")
        _member(owners, cast["recording"], cast["owner"])
        _grant(owners, cast["owner"], target=reader, apply_middleware=True)
        assert get_read_access_result(reader, cast["recording"]).granted
        client = _client(reader)
        mine = post_json(client, f"{DATASETS}/", {"name": "mine"}).json()["object_hash"]
        item = {"content_type_id": _ct(cast["recording"]).pk, "object_id": MEMBER}
        assert post_json(client, f"{DATASETS}/{mine}/items/", item).status_code == 403

    def test_a_write_grantee_of_a_shared_dataset_is_refused_what_they_only_read(self, cast, make_user):
        """A curator's additions reach every reader of the dataset, so they are sharing too."""
        curator_set = Dataset.objects.create(author=cast["accomplice"], name="shared")
        _grant(curator_set, cast["accomplice"], target=cast["grantee"], can_write=True)
        item = {"content_type_id": _ct(cast["recording"]).pk, "object_id": MEMBER}
        response = post_json(_client(cast["grantee"]), f"{DATASETS}/{curator_set.object_hash}/items/", item)
        assert response.status_code == 403

    def test_a_share_holder_adds_and_is_recorded_as_the_adder(self, cast):
        _let_share(cast)
        client = _client(cast["grantee"])
        mine = post_json(client, f"{DATASETS}/", {"name": "mine", "recording_hashes": [MEMBER]})
        assert mine.status_code == 201, mine.content
        assert DatasetItem.objects.get().added_by == cast["grantee"]

    def test_the_collection_export_skips_what_the_caller_may_only_read(self, cast):
        grantee = cast["grantee"]
        own = _recording(grantee, index=1)
        collection = Collection.objects.create(author=grantee, name="mine")
        for obj in (cast["recording"], own):
            CollectionItem.objects.create(collection=collection, content_type=_ct(obj), object_id=str(obj.pk))
        response = post_json(_client(grantee), f"/api/v1/library/collections/{collection.pk}/export/", {})
        assert response.status_code == 201, response.content
        assert (response.json()["exported_count"], response.json()["skipped_count"]) == (1, 1)
        assert list(DatasetItem.objects.values_list("object_id", "added_by")) == [(str(own.pk), grantee.pk)]


class TestAMembershipConveysWhatItsAdderMayShare:
    def test_a_membership_its_adder_may_not_share_conveys_nothing(self, cast):
        """The 2d-01 PoC: raw to a second account and a raw share token, from a de-identified grantee."""
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=False)
        _laundering_dataset(cast["grantee"], cast["recording"], token="raw-link-0001", apply_middleware=False)
        assert not get_read_access_result(cast["accomplice"], cast["recording"])
        assert not get_read_access_result(None, cast["recording"], share_token="raw-link-0001")
        # The grantee keeps their own de-identified read.
        assert _terms(get_read_access_result(cast["grantee"], cast["recording"])) == DEIDENTIFIED

    def test_a_de_identified_sharer_conveys_de_identified_whatever_the_dataset_says(self, cast):
        _let_share(cast)
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=False)
        assert _terms(get_read_access_result(cast["accomplice"], cast["recording"])) == DEIDENTIFIED

    def test_a_raw_sharer_conveys_the_datasets_terms(self, cast):
        AccessRight.objects.filter(access_target=cast["grantee"]).update(apply_middleware=False, can_share=True)
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=False)
        assert _terms(get_read_access_result(cast["accomplice"], cast["recording"])) == RAW

    def test_the_owners_revocation_reaches_the_datasets_readers(self, cast):
        share = _let_share(cast)
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=True)
        assert get_read_access_result(cast["accomplice"], cast["recording"])
        share.delete()
        assert not get_read_access_result(cast["accomplice"], cast["recording"])

    def test_the_adders_expiry_reaches_the_datasets_readers(self, cast):
        share = _let_share(cast)
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=True)
        AccessRight.objects.filter(pk=share.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        assert not get_read_access_result(cast["accomplice"], cast["recording"])

    def test_a_share_row_through_a_group_counts(self, cast):
        from django.contrib.auth.models import Group

        group = Group.objects.create(name="sharers")
        cast["grantee"].groups.add(group)
        _grant(cast["recording"], cast["owner"], group=group, can_share=True, apply_middleware=True)
        _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"], apply_middleware=False)
        assert _terms(get_read_access_result(cast["accomplice"], cast["recording"])) == DEIDENTIFIED

    def test_a_membership_whose_adder_is_erased_conveys_nothing(self, cast, make_user):
        curator = make_user()
        _grant(cast["recording"], cast["owner"], target=curator, can_share=True)
        dataset = Dataset.objects.create(author=cast["owner"], name="owner's")
        _member(dataset, cast["recording"], curator)
        _grant(dataset, cast["owner"], target=cast["accomplice"])
        assert get_read_access_result(cast["accomplice"], cast["recording"])
        curator.delete()
        assert DatasetItem.objects.get().added_by is None
        assert not get_read_access_result(cast["accomplice"], cast["recording"])

    def test_the_author_adding_their_own_recording_conveys_raw(self, cast):
        dataset = Dataset.objects.create(author=cast["owner"], name="owner's")
        _member(dataset, cast["recording"], cast["owner"])
        _grant(dataset, cast["owner"], target=cast["accomplice"], apply_middleware=False)
        assert _terms(get_read_access_result(cast["accomplice"], cast["recording"])) == RAW

    def test_a_row_saved_without_an_adder_takes_the_datasets_author(self, cast):
        dataset = Dataset.objects.create(author=cast["grantee"], name="mine")
        item = DatasetItem.objects.create(dataset=dataset, content_type=_ct(cast["recording"]), object_id="1")
        assert item.added_by == cast["grantee"]


class TestShareGuardsAtReadTime:
    """V1 on commit 3b6ffe9's fix 3: a guard checked only at the add left a member already in a dataset conveyed."""

    @pytest.fixture
    def held(self, cast):
        guard = lambda obj: "Held by a workflow" if obj.display_name == "held" else None
        granting.register_share_guard("recordings.recording", guard)
        try:
            yield cast
        finally:
            granting._SHARE_GUARDS["recordings.recording"].remove(guard)

    def test_a_member_a_workflow_takes_hold_of_stops_conveying(self, held):
        dataset = Dataset.objects.create(author=held["owner"], name="owner's")
        _member(dataset, held["recording"], held["owner"])
        _grant(dataset, held["owner"], token="open-link")
        assert get_read_access_result(None, held["recording"], share_token="open-link")
        Recording.objects.filter(pk=held["recording"].pk).update(display_name="held")
        held["recording"].refresh_from_db()
        assert not get_read_access_result(None, held["recording"], share_token="open-link")


class TestPeers:
    """2d NV-1 and 3a-02: the laundering dataset granted to a peer."""

    def test_a_peer_is_not_reached_through_a_membership_its_adder_may_not_share(self, cast):
        from recordings.tests.test_federation import _make_peer

        peer = _make_peer(cast["owner"])
        dataset = Dataset.objects.create(author=cast["grantee"], name="mine")
        _member(dataset, cast["recording"], cast["grantee"])
        AccessRight.objects.create(
            content_type=_ct(dataset),
            object_id=str(dataset.pk),
            access_giver=cast["grantee"],
            federated_peer=peer,
            remote_user_id="",
            can_read=True,
            apply_middleware=False,
        )
        assert not get_federated_read_access_result(peer, "u1", cast["recording"])
        _let_share(cast)
        assert _terms(get_federated_read_access_result(peer, "u1", cast["recording"])) == DEIDENTIFIED


class TestListings:
    def _items(self, client, dataset, **query):
        response = client.get(f"{DATASETS}/{dataset.object_hash}/items/", query)
        assert response.status_code == 200, response.content
        return [row["object_hash"] for row in response.json()]

    def test_a_lapsed_member_is_listed_to_the_datasets_author_and_not_to_its_readers(self, cast):
        dataset = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        assert lapsed_member_ids(dataset, _ct(cast["recording"])) == {str(cast["recording"].pk)}
        assert self._items(_client(cast["grantee"]), dataset) == [MEMBER]
        assert self._items(_client(cast["accomplice"]), dataset) == []

    def test_a_reader_with_their_own_grant_keeps_a_lapsed_member_listed(self, cast):
        dataset = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        _grant(cast["recording"], cast["owner"], target=cast["accomplice"])
        assert self._items(_client(cast["accomplice"]), dataset) == [MEMBER]

    def test_a_nested_dataset_lists_no_member_its_reader_cannot_read(self, cast, make_user):
        """2d-05: a token on the outer dataset listed the inner dataset's members."""
        from django.test import Client

        inner = Dataset.objects.create(author=cast["owner"], name="inner")
        _member(inner, cast["recording"], cast["owner"])
        outer = Dataset.objects.create(author=cast["owner"], name="outer")
        _member(outer, inner, cast["owner"])
        _grant(outer, cast["owner"], token="outer-link")
        assert get_read_access_result(None, inner, share_token="outer-link")
        assert self._items(Client(), inner, share_token="outer-link") == []
        assert self._items(_client(cast["owner"]), inner) == [MEMBER]


class TestReport:
    def test_the_report_names_the_lapsed_memberships_by_hash(self, cast, capsys):
        dataset = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        call_command("lapsed_dataset_members")
        out = capsys.readouterr().out
        assert dataset.object_hash in out and MEMBER in out and "1 memberships in 1 datasets" in out

    def test_an_honest_deployment_reports_nothing(self, cast, capsys):
        dataset = Dataset.objects.create(author=cast["owner"], name="owner's")
        _member(dataset, cast["recording"], cast["owner"])
        call_command("lapsed_dataset_members")
        assert "Every dataset membership conveys read." in capsys.readouterr().out


def test_the_download_of_the_2d01_poc_is_refused(cast, tmp_path):
    """End to end, the bytes: the accomplice of the 2d-01 PoC downloaded the original header."""
    from recordings.tests.test_edf_processor import _make_edf_data, _make_edf_header

    signals = [{"label": "EEG Ch0", "sample_count": 16}]
    content = _make_edf_header(signals=signals, patient="X 01-JAN-1970 John_Doe_PHI") + _make_edf_data(
        signals, n_records=1
    )
    path = tmp_path / "poc.edf"
    path.write_bytes(content)
    recording = cast["recording"]
    Recording.objects.filter(pk=recording.pk).update(file_path=str(path), file_size=len(content))
    RecordingMeta.objects.create(
        content_type=_ct(recording),
        object_id=str(recording.pk),
        format="EDF",
        duration=1.0,
        data_record_count=1,
        data_record_duration=1.0,
        signal_count=1,
        discontinuous=False,
    )
    _laundering_dataset(cast["grantee"], recording, target=cast["accomplice"], apply_middleware=False)
    response = _client(cast["accomplice"]).get(DOWNLOAD.format(hash=MEMBER))
    assert response.status_code in (403, 404)


class TestBackfill:
    """Migration 0008's data step, run against the current models: the owner's ruling on existing memberships."""

    def test_existing_members_take_the_datasets_author_and_a_pools_recordings_the_system_user(self, cast):
        from importlib import import_module

        from django.apps import apps

        from epicurrents.system_user import get_system_user

        backfill = import_module("library.migrations.0008_datasetitem_added_by").backfill_added_by
        system = get_system_user()
        laundering = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        pool = Dataset.objects.create(author=cast["owner"], name="pool", release_gated=True)
        Dataset.objects.filter(pk=pool.pk).update(submission_profile="test.pool")
        pooled = _recording(system, index=1)
        _member(pool, pooled, system)
        own = Dataset.objects.create(author=cast["owner"], name="owner's")
        _member(own, cast["recording"], cast["owner"])
        DatasetItem.objects.update(added_by=None)

        backfill(apps, None)

        adders = {item.dataset_id: item.added_by_id for item in DatasetItem.objects.all()}
        assert adders == {laundering.pk: cast["grantee"].pk, pool.pk: system.pk, own.pk: cast["owner"].pk}
        # The laundering dataset's member lapses; the others convey.
        assert not get_read_access_result(cast["accomplice"], cast["recording"])
        assert lapsed_member_ids(pool, _ct(pooled)) == set()


def _many_recordings(author, count, *, start=10):
    """*count* ready recordings of *author*, with stored names clear of ``HASHES``."""
    from model_bakery import baker

    return [
        baker.make(
            Recording,
            author=author,
            stored_name=f"{start + index:032X}.edf",
            file_extension=".edf",
            file_size=1,
            status=Recording.Status.READY,
            display_name="",
        )
        for index in range(count)
    ]


class TestReReview:
    """The owner's re-review of the fix (PR 40): what a superuser adder hides, what the snapshot and the managers'
    listing still named, the rollback path, erasure and demotion, and the cost of the read-time check."""

    def test_the_report_lists_members_conveyed_only_by_a_superuser_adder(self, cast, make_superuser, capsys):
        """The backfill names a superuser-authored dataset's author as the adder, so its members always convey."""
        admin = make_superuser()
        dataset = Dataset.objects.create(author=admin, name="admin's")
        _member(dataset, cast["recording"], admin)
        own = _recording(admin, index=1)
        _member(dataset, own, admin)
        call_command("lapsed_dataset_members")
        out = capsys.readouterr().out
        assert "1 memberships in 1 datasets convey only because their adder is a superuser" in out
        assert MEMBER in out and HASHES[1] not in out

    def test_a_demoted_superuser_adders_memberships_lapse(self, cast, make_superuser):
        admin = make_superuser()
        dataset = Dataset.objects.create(author=admin, name="admin's")
        _member(dataset, cast["recording"], admin)
        _grant(dataset, admin, target=cast["accomplice"])
        assert get_read_access_result(cast["accomplice"], cast["recording"]).granted
        admin.is_superuser = False
        admin.save()
        assert not get_read_access_result(cast["accomplice"], cast["recording"])
        assert lapsed_member_ids(dataset, _ct(cast["recording"])) == {str(cast["recording"].pk)}

    def test_a_deactivated_adder_keeps_conveying(self, cast):
        _let_share(cast, apply_middleware=False)
        dataset = Dataset.objects.create(author=cast["grantee"], name="mine")
        _member(dataset, cast["recording"], cast["grantee"])
        _grant(dataset, cast["grantee"], target=cast["accomplice"])
        cast["grantee"].is_active = False
        cast["grantee"].save()
        assert get_read_access_result(cast["accomplice"], cast["recording"]).granted

    def test_the_snapshot_manifest_leaves_out_a_lapsed_member(self, cast):
        dataset = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        own = _recording(cast["grantee"], index=1)
        _member(dataset, own, cast["grantee"])
        response = post_json(_client(cast["grantee"]), f"{DATASETS}/{dataset.object_hash}/snapshots/", {"label": "x"})
        assert response.status_code == 201, response.content
        assert [entry["identity"] for entry in response.json()["manifest"]] == [own.content_hash]

    def test_a_manager_who_does_not_read_a_lapsed_member_sees_only_the_item(self, cast):
        dataset = _laundering_dataset(cast["grantee"], cast["recording"], target=cast["accomplice"])
        AccessRight.objects.filter(access_target=cast["grantee"], object_id=str(cast["recording"].pk)).delete()
        response = _client(cast["grantee"]).get(f"{DATASETS}/{dataset.object_hash}/items/")
        assert response.status_code == 200, response.content
        (row,) = response.json()
        assert row["object_hash"] is None and row["object_name"] is None
        assert row["id"] == DatasetItem.objects.get().pk
        # The recording's author, as a superuser would, still sees it named.
        dataset.author = cast["owner"]
        dataset.save()
        (row,) = _client(cast["owner"]).get(f"{DATASETS}/{dataset.object_hash}/items/").json()
        assert row["object_hash"] == MEMBER

    def test_the_database_and_python_forms_of_conveyance_agree(self, cast, make_user, make_superuser):
        from django.contrib.auth.models import Group

        from library.permissions import _conveyed_memberships, conveying_memberships

        admin, group_sharer = make_superuser(), make_user()
        group = Group.objects.create(name="sharers")
        group_sharer.groups.add(group)
        _grant(cast["recording"], cast["owner"], group=group, can_share=True)
        expired = make_user()
        _grant(
            cast["recording"],
            cast["owner"],
            target=expired,
            can_share=True,
            expires_at=timezone.now() - timedelta(days=1),
        )
        share_only = make_user()
        AccessRight.objects.create(
            content_type=_ct(cast["recording"]),
            object_id=str(cast["recording"].pk),
            access_giver=cast["owner"],
            access_target=share_only,
            can_read=False,
            can_share=True,
        )
        dataset = Dataset.objects.create(author=cast["owner"], name="all")
        for adder in (cast["owner"], cast["grantee"], admin, group_sharer, expired, share_only):
            other = Dataset.objects.create(author=adder, name=f"by {adder.pk}")
            _member(other, cast["recording"], adder)
        _member(dataset, cast["recording"], cast["owner"])
        memberships = DatasetItem.objects.all()
        in_db = set(conveying_memberships(memberships).values_list("object_id", "dataset_id"))
        in_python = {
            key
            for key in (
                (item.object_id, item.dataset_id)
                for item in memberships
                if (item.object_id, item.dataset_id)
                in _conveyed_memberships(_ct(cast["recording"]), [(item.object_id, item.dataset_id, item.added_by_id)])
            )
        }
        assert in_db == in_python
        adders = set(
            DatasetItem.objects.filter(dataset_id__in={d for _, d in in_db}).values_list("added_by", flat=True)
        )
        assert adders == {cast["owner"].pk, admin.pk, group_sharer.pk}

    @pytest.mark.parametrize("lapsed", [True, False])
    def test_a_readers_listing_costs_the_same_queries_whatever_the_datasets_size(self, cast, lapsed):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        adder = cast["grantee"] if lapsed else cast["owner"]
        counts = []
        for size, start in ((3, 10), (60, 20)):
            dataset = Dataset.objects.create(author=adder, name=f"{size}")
            for recording in _many_recordings(cast["owner"], size, start=start):
                _member(dataset, recording, adder)
            _grant(dataset, adder, target=cast["accomplice"])
            client = _client(cast["accomplice"])
            # Warm the per-process caches (content types, the session) so only the listing's own queries count.
            client.get(f"{DATASETS}/{dataset.object_hash}/items/", {"limit": 2})
            with CaptureQueriesContext(connection) as queries:
                response = client.get(f"{DATASETS}/{dataset.object_hash}/items/", {"limit": 2})
            assert response.status_code == 200, response.content
            assert len(response.json()) == (0 if lapsed else 2)
            counts.append(len(queries))
        assert counts[0] == counts[1], counts


class TestRollbackOfAMembership:
    """The rollback guard holds a restored membership to the add route's rule."""

    def _removed(self, cast):
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        _let_share(cast)
        dataset = Dataset.objects.create(author=cast["grantee"], name="mine")
        with with_system_activity("tests.setup", interface=Activity.Interface.COMMAND):
            item = _member(dataset, cast["recording"], cast["grantee"])
            pk = item.pk
            item.delete()
        return ObjectChangeLog.objects.get(
            content_type=ContentType.objects.get_for_model(DatasetItem),
            object_id=str(pk),
            action=ObjectChangeLog.ACTION_DELETE,
        )

    def test_restoring_a_membership_its_adder_may_still_share_is_allowed(self, cast):
        from activity.audit import rollback_refusal

        assert rollback_refusal(self._removed(cast)) is None

    def test_restoring_a_membership_its_adder_may_no_longer_share_is_refused(self, cast):
        from activity.audit import rollback_refusal

        change = self._removed(cast)
        AccessRight.objects.filter(access_target=cast["grantee"]).update(can_share=False)
        assert "may no longer share" in rollback_refusal(change)

    def test_restoring_a_membership_recorded_without_its_adder_is_refused(self, cast):
        from activity.audit import rollback_refusal

        change = self._removed(cast)
        state = dict(change.before_state)
        state["added_by_id"] = None
        change.before_state = state
        assert "without its adder" in rollback_refusal(change)

    def test_changing_a_memberships_adder_is_refused(self, cast):
        from types import SimpleNamespace

        from activity.models import ObjectChangeLog
        from library.rollback_guards import dataset_item_guard

        dataset = Dataset.objects.create(author=cast["owner"], name="owner's")
        item = _member(dataset, cast["recording"], cast["owner"])
        change = SimpleNamespace(
            action=ObjectChangeLog.ACTION_MODIFY,
            before_state={"dataset_id": dataset.pk, "added_by_id": cast["grantee"].pk},
            # A rollback writes the fields its entry changed.
            changes={"added_by_id": {"from": cast["grantee"].pk, "to": cast["owner"].pk}},
        )
        assert "Who added a member" in dataset_item_guard(change, item)
        change.before_state = {"dataset_id": dataset.pk, "object_id": "999999"}
        change.changes = {"object_id": {"from": "999999", "to": str(item.object_id)}}
        assert "member is not changed" in dataset_item_guard(change, item)


def test_the_erasure_preview_names_the_memberships_that_will_lapse(cast, capsys):
    _let_share(cast)
    owners = Dataset.objects.create(author=cast["owner"], name="owner's")
    _member(owners, cast["recording"], cast["grantee"])
    mine = Dataset.objects.create(author=cast["grantee"], name="mine")
    _member(mine, cast["recording"], cast["grantee"])
    call_command("erase_user", cast["grantee"].username)
    out = capsys.readouterr().out
    assert "1 dataset membership(s)" in out and f"dataset id={owners.pk}: 1" in out
