"""The routes that name a member by its item id answer for the members the caller's listing shows, and no others.

Look-back findings on PRs 40 and 43: a write grantee could remove a FAILED recording's membership their listing left
out, and so confirm it, since item ids are sequential; and a move that changed nothing named a lapsed member whose hash
and name the listing withheld.
"""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.utils import timezone

from conftest import post_json
from epicurrents.models import AccessRight
from library.models import Collection, CollectionItem, Dataset, DatasetItem
from library.tests.test_release import _grant, _recording
from recordings.models import Recording

pytestmark = pytest.mark.django_db

MISSING = 987654
HIDDEN, SEEN = "A" * 32, "B" * 32


def _client(user) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _item(dataset, recording, adder):
    ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    return DatasetItem.objects.create(dataset=dataset, content_type=ct, object_id=str(recording.pk), added_by=adder)


@pytest.fixture
def world(make_user):
    """A dataset with a FAILED and a READY member, and a manager by write grant."""
    author, manager = make_user(), make_user()
    dataset = Dataset.objects.create(author=author, name="set")
    _grant(dataset, author, target=manager, can_write=True)
    hidden = _recording(author, stored_name=f"{HIDDEN}.edf")
    seen = _recording(author, stored_name=f"{SEEN}.edf")
    Recording.objects.filter(pk=hidden.pk).update(status=Recording.Status.FAILED)
    return {
        "author": author,
        "manager": manager,
        "dataset": dataset,
        "hidden": hidden,
        "hidden_item": _item(dataset, hidden, author),
        "seen_item": _item(dataset, seen, author),
    }


def _url(dataset, item_id, action="") -> str:
    return f"/api/v1/library/datasets/{dataset.object_hash}/items/{item_id}/{action}"


def _answers(client, dataset, item_id) -> dict:
    """The status and body of each route that takes an item id."""
    replies = {
        "remove": client.delete(_url(dataset, item_id)),
        "move": post_json(client, _url(dataset, item_id, "move"), {"folder_id": None}),
        "order": post_json(client, _url(dataset, item_id, "order"), {"action": "top"}),
    }
    return {name: (reply.status_code, reply.json()) for name, reply in replies.items()}


class TestADatasetMemberTheListingLeavesOut:
    def test_a_hidden_member_answers_as_a_missing_one(self, world):
        client = _client(world["manager"])
        listed = client.get(f"/api/v1/library/datasets/{world['dataset'].object_hash}/items/").json()
        assert [row["id"] for row in listed] == [world["seen_item"].pk]
        hidden = _answers(client, world["dataset"], world["hidden_item"].pk)
        assert hidden == _answers(client, world["dataset"], MISSING)
        assert {status for status, _ in hidden.values()} == {404}
        row = DatasetItem.objects.get(pk=world["hidden_item"].pk)
        assert row.position is None

    def test_a_trashed_member_answers_as_a_missing_one(self, world):
        Recording.objects.filter(pk=world["hidden"].pk).update(status=Recording.Status.READY, deleted_at=timezone.now())
        for caller in (world["manager"], world["author"]):
            client = _client(caller)
            assert {status for status, _ in _answers(client, world["dataset"], world["hidden_item"].pk).values()} == {
                404
            }

    def test_the_recordings_author_still_removes_their_failed_member(self, world):
        assert _client(world["author"]).delete(_url(world["dataset"], world["hidden_item"].pk)).status_code == 200

    def test_a_listed_member_is_removed(self, world):
        assert _client(world["manager"]).delete(_url(world["dataset"], world["seen_item"].pk)).status_code == 200


class TestAMemberGatedElsewhere:
    """Unreleased in another dataset the manager does not manage, so the recording routes answer them 404."""

    @pytest.fixture
    def gated(self, world):
        other = Dataset.objects.create(author=world["author"], name="other", release_gated=True)
        recording = _recording(world["author"], stored_name=f"{'D' * 32}.edf")
        _item(other, recording, world["author"])
        return _item(world["dataset"], recording, world["author"])

    def test_the_item_routes_answer_as_for_a_missing_one(self, world, gated):
        client = _client(world["manager"])
        assert _answers(client, world["dataset"], gated.pk) == _answers(client, world["dataset"], MISSING)
        assert DatasetItem.objects.filter(pk=gated.pk).exists()

    def test_it_is_a_missing_one_before_it_is_unreleased(self, world, gated):
        """In a gated dataset the manager is refused an unreleased member with 403, which would confirm this one."""
        Dataset.objects.filter(pk=world["dataset"].pk).update(release_gated=True)
        client = _client(world["manager"])
        assert client.delete(_url(world["dataset"], gated.pk)).status_code == 404
        assert client.delete(_url(world["dataset"], world["seen_item"].pk)).status_code == 403

    def test_the_reviews_leave_it_out(self, world, gated):
        Dataset.objects.filter(pk=world["dataset"].pk).update(release_gated=True)
        url = f"/api/v1/library/datasets/{world['dataset'].object_hash}/reviews/"
        reviews = _client(world["manager"]).get(url).json()
        assert [member["hash"] for member in reviews["members"]] == [SEEN]


class TestALapsedMemberIsNotNamed:
    @pytest.fixture
    def lapsed(self, world, make_user):
        """A member a delegate added, who may share it no longer; the manager holds nothing on it."""
        owner, delegate = make_user(), make_user()
        recording = _recording(owner, stored_name=f"{'C' * 32}.edf")
        right = _grant(recording, owner, target=delegate, can_share=True)
        item = _item(world["dataset"], recording, delegate)
        AccessRight.objects.filter(pk=right.pk).delete()
        return item

    def test_the_move_answers_the_row_the_listing_gives(self, world, lapsed):
        client = _client(world["manager"])
        rows = client.get(f"/api/v1/library/datasets/{world['dataset'].object_hash}/items/").json()
        listed = next(row for row in rows if row["id"] == lapsed.pk)
        moved = post_json(client, _url(world["dataset"], lapsed.pk, "move"), {"folder_id": None})
        assert moved.status_code == 200
        assert moved.json() == listed
        assert moved.json()["object_hash"] is None and moved.json()["object_name"] is None

    def test_the_manager_still_removes_it(self, world, lapsed):
        assert _client(world["manager"]).delete(_url(world["dataset"], lapsed.pk)).status_code == 200

    def test_the_reviews_leave_it_out(self, world, lapsed):
        Dataset.objects.filter(pk=world["dataset"].pk).update(release_gated=True)
        client = _client(world["manager"])
        base = f"/api/v1/library/datasets/{world['dataset'].object_hash}"
        reviews = client.get(f"{base}/reviews/").json()
        assert [member["hash"] for member in reviews["members"]] == [SEEN]
        # Whoever holds the hash already may still veto the recording for what it shows.
        veto = post_json(client, f"{base}/reviews/{'C' * 32}/veto", {"reason": "device"})
        assert veto.status_code == 204

    def test_a_superuser_is_named_every_member(self, world, lapsed, make_superuser):
        moved = post_json(_client(make_superuser()), _url(world["dataset"], lapsed.pk, "move"), {"folder_id": None})
        assert moved.json()["object_hash"] == "C" * 32


class TestACollectionItemTheListingLeavesOut:
    @pytest.fixture
    def filed(self, world, make_user):
        """A collection whose writer filed a recording they read, FAILED or no longer shared with them since."""
        writer = make_user()
        collection = Collection.objects.create(author=writer, name="mine")
        ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        item = CollectionItem.objects.create(collection=collection, content_type=ct, object_id=str(world["hidden"].pk))
        return writer, collection, item

    @pytest.mark.parametrize("failed", [True, False])
    def test_an_item_the_writer_does_not_read_answers_as_a_missing_one(self, world, filed, failed):
        writer, collection, item = filed
        if failed:
            _grant(world["hidden"], world["author"], target=writer)
        else:
            Recording.objects.filter(pk=world["hidden"].pk).update(status=Recording.Status.READY)
        client = _client(writer)
        base = f"/api/v1/library/collections/{collection.pk}/items"
        assert client.get(f"{base}/").json() == []
        for item_id in (item.pk, MISSING):
            assert client.delete(f"{base}/{item_id}/").status_code == 404
            moved = post_json(client, f"{base}/{item_id}/move", {"target_collection_id": collection.pk})
            assert moved.status_code == 404
        assert CollectionItem.objects.filter(pk=item.pk).exists()

    def test_an_item_the_writer_reads_is_removed(self, world, filed):
        writer, collection, item = filed
        Recording.objects.filter(pk=world["hidden"].pk).update(status=Recording.Status.READY)
        _grant(world["hidden"], world["author"], target=writer)
        client = _client(writer)
        assert client.delete(f"/api/v1/library/collections/{collection.pk}/items/{item.pk}/").status_code == 200
