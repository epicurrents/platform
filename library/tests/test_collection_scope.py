"""Filing an object in a collection is private to the collection's author (review finding 2d-04)."""

import json
from importlib import import_module

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone
from model_bakery import baker

from conftest import recording_hash
from epicurrents.models import AccessRight
from library.models import Collection, CollectionItem
from recordings.models import Recording

BASE = "/api/v1/library/collections/"
RECORDINGS = "/recordings/api/v1/"

pytestmark = pytest.mark.django_db


def _ct():
    return ContentType.objects.get_for_model(Recording, for_concrete_model=False)


def _client(user):
    client = Client()
    client.force_login(user)
    return client


def _add(client, collection, recording):
    return client.post(
        f"{BASE}{collection.pk}/items/",
        json.dumps({"content_type_id": _ct().pk, "object_id": recording_hash(recording)}),
        content_type="application/json",
    )


def _root(client):
    response = client.get(f"{RECORDINGS}?uncollected=true")
    assert response.status_code == 200
    return {row["hash"] for row in response.json()}


@pytest.fixture
def shared(make_user):
    """A recording its owner shared, a grantee, and a collection of each."""
    owner, grantee = make_user(), make_user()
    recording = baker.make(Recording, author=owner, original_name="a.edf", status=Recording.Status.READY)
    for target in (owner, grantee):
        AccessRight.objects.create(
            content_type=_ct(),
            object_id=str(recording.pk),
            access_giver=owner,
            access_target=target,
            can_read=True,
        )
    return {
        "owner": owner,
        "grantee": grantee,
        "recording": recording,
        "owners": baker.make(Collection, author=owner),
        "grantees": baker.make(Collection, author=grantee),
    }


class TestFilingIsPrivate:
    def test_a_grantees_filing_leaves_the_owners_tree_alone(self, shared):
        recording = shared["recording"]
        assert _add(_client(shared["grantee"]), shared["grantees"], recording).status_code == 201

        owner = _client(shared["owner"])
        assert recording_hash(recording) in _root(owner)
        assert _add(owner, shared["owners"], recording).status_code == 201
        assert recording_hash(recording) not in _root(owner)

    def test_an_owners_filing_is_not_told_to_a_grantee(self, shared):
        recording = shared["recording"]
        assert _add(_client(shared["owner"]), shared["owners"], recording).status_code == 201

        grantee = _client(shared["grantee"])
        assert recording_hash(recording) in _root(grantee)
        assert _add(grantee, shared["grantees"], recording).status_code == 201

    def test_a_superusers_root_leaves_out_what_anyone_filed(self, shared, make_superuser):
        superuser = _client(make_superuser())
        assert recording_hash(shared["recording"]) in _root(superuser)
        _add(_client(shared["grantee"]), shared["grantees"], shared["recording"])
        assert recording_hash(shared["recording"]) not in _root(superuser)

    def test_a_restore_is_not_held_back_by_another_users_filing(self, shared):
        owner = _client(shared["owner"])
        _add(owner, shared["owners"], shared["recording"])
        assert owner.delete(f"{BASE}{shared['owners'].pk}/").status_code == 200
        _add(_client(shared["grantee"]), shared["grantees"], shared["recording"])

        restored = owner.post(f"{BASE}{shared['owners'].pk}/restore")
        assert restored.json()["items_restored"] == 1


class TestOwner:
    def test_two_live_filings_by_one_author_are_refused_by_the_database(self, shared):
        other = baker.make(Collection, author=shared["owner"])
        object_id = str(shared["recording"].pk)
        CollectionItem.objects.create(collection=shared["owners"], content_type=_ct(), object_id=object_id)
        with pytest.raises(IntegrityError), transaction.atomic():
            CollectionItem.objects.create(collection=other, content_type=_ct(), object_id=object_id)

    def test_a_superusers_move_takes_the_target_authors_name(self, shared, make_superuser):
        item = CollectionItem.objects.create(
            collection=shared["owners"], content_type=_ct(), object_id=str(shared["recording"].pk)
        )
        response = _client(make_superuser()).post(
            f"{BASE}{shared['owners'].pk}/items/{item.pk}/move",
            json.dumps({"target_collection_id": shared["grantees"].pk}),
            content_type="application/json",
        )
        assert response.status_code == 200
        item.refresh_from_db()
        assert item.owner == shared["grantee"]

    def test_a_move_onto_an_object_the_target_author_filed_answers_409(self, shared, make_superuser):
        object_id = str(shared["recording"].pk)
        item = CollectionItem.objects.create(collection=shared["owners"], content_type=_ct(), object_id=object_id)
        CollectionItem.objects.create(collection=shared["grantees"], content_type=_ct(), object_id=object_id)
        response = _client(make_superuser()).post(
            f"{BASE}{shared['owners'].pk}/items/{item.pk}/move",
            json.dumps({"target_collection_id": shared["grantees"].pk}),
            content_type="application/json",
        )
        assert response.status_code == 409
        item.refresh_from_db()
        assert (item.collection, item.owner) == (shared["owners"], shared["owner"])


def test_the_migration_names_every_items_owner(shared):
    """Migration 0009's data step against the current models, whose column is already required."""
    items = [
        CollectionItem.objects.create(
            collection=shared["owners"], content_type=_ct(), object_id="1", deleted_at=timezone.now()
        ),
        CollectionItem.objects.create(collection=shared["grantees"], content_type=_ct(), object_id="1"),
    ]

    class Unset:
        """The item manager with every row read as unfilled."""

        def filter(self, **kwargs):
            assert kwargs == {"owner__isnull": True}
            return CollectionItem.objects.all()

    class HistoricalItem:
        objects = Unset()

    class Historical:
        @staticmethod
        def get_model(app, name):
            return HistoricalItem if name == "CollectionItem" else apps.get_model(app, name)

    CollectionItem.objects.update(owner=shared["recording"].author)
    import_module("library.migrations.0009_collectionitem_owner").backfill_owner(Historical, None)
    for item in items:
        item.refresh_from_db()
        assert item.owner_id == item.collection.author_id


@pytest.mark.parametrize("name", ["collection", "collection_id"])
def test_a_partial_save_of_the_collection_takes_the_owner_along(shared, name):
    item = CollectionItem.objects.create(collection=shared["owners"], content_type=_ct(), object_id="1")
    item.collection = shared["grantees"]
    item.save(update_fields=[name])
    item.refresh_from_db()
    assert item.owner_id == shared["grantees"].author_id
