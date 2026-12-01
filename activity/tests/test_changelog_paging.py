"""Tests for the change-log listing's paging and for the batch form of the rollback rule it decides a page by.

Two contracts. A walk by cursor returns every entry the caller may roll back exactly once, newest first, and ends
on a null cursor, at a cost that grows with neither the entries the caller cannot roll back nor those they can.
And ``rollbackable_change_ids`` answers as ``can_rollback_change`` answers each entry, with the listing's
candidates a superset of both.
"""

from datetime import timedelta

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from activity import audit
from activity.audit import can_rollback_change, rollbackable_change_ids
from activity.listing import iter_rollback_candidates, rollback_candidates
from activity.models import ObjectChangeLog
from activity.tests.test_api import CHANGES_URL, _create_change, _grant_write
from conftest import post_json
from epicurrents.cursors import encode_cursor
from epicurrents.models import AccessRight

ACTIONS = (
    ObjectChangeLog.ACTION_CREATE,
    ObjectChangeLog.ACTION_MODIFY,
    ObjectChangeLog.ACTION_DELETE,
    ObjectChangeLog.ACTION_ROLLBACK,
)


def _right(obj, giver, **fields):
    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        access_giver=giver,
        can_read=True,
        **fields,
    )


@pytest.fixture
def world(make_user, make_superuser):
    """A cast of callers and an entry of every action on objects each of them stands differently to."""
    author, grantee, member, lapsed, reader, stranger = (make_user() for _ in range(6))
    group = Group.objects.create(name="changelog-writers")
    member.groups.add(group)

    shared = baker.make("recordings.Recording", author=author)
    _grant_write(author, shared)
    _right(shared, author, access_target=grantee, can_write=True)
    _right(shared, author, access_target_group=group, can_write=True)
    _right(shared, author, access_target=lapsed, can_write=True, expires_at=timezone.now() - timedelta(days=1))
    _right(shared, author, access_target=reader)

    private = baker.make("recordings.Recording", author=author)
    grantees_own = baker.make("media.MediaFile", author=grantee)
    removed = baker.make("recordings.Recording", author=author)
    _grant_write(author, removed)
    authorless = Group.objects.create(name="changelog-target")

    objects = [shared, private, grantees_own, removed, authorless]
    changes = [_create_change(author, obj, action=action) for obj in objects for action in ACTIONS]
    removed.delete()
    return {
        "callers": {
            "author": author,
            "grantee": grantee,
            "member": member,
            "lapsed": lapsed,
            "reader": reader,
            "stranger": stranger,
            "superuser": make_superuser(),
            "anonymous": AnonymousUser(),
        },
        "changes": changes,
        "shared": shared,
        "private": private,
    }


def _entries_on(world, obj):
    content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return [c for c in world["changes"] if c.content_type_id == content_type.pk and c.object_id == str(obj.pk)]


def _per_entry(user, changes):
    return {change.pk for change in changes if can_rollback_change(user, change)}


CALLERS = ("author", "grantee", "member", "lapsed", "reader", "stranger", "superuser", "anonymous")


@pytest.mark.django_db
class TestBatchRule:
    @pytest.mark.parametrize("name", CALLERS)
    def test_the_batch_form_answers_as_the_rule_answers_each_entry(self, world, name):
        user = world["callers"][name]
        assert rollbackable_change_ids(user, world["changes"]) == _per_entry(user, world["changes"])

    def test_the_cast_exercises_both_answers(self, world):
        allowed = {name: _per_entry(user, world["changes"]) for name, user in world["callers"].items()}
        assert allowed["superuser"] == {change.pk for change in world["changes"]}
        assert allowed["stranger"] == allowed["anonymous"] == allowed["lapsed"] == allowed["reader"] == set()
        assert allowed["member"] and allowed["member"] < allowed["author"]
        assert allowed["grantee"] - allowed["member"], "the grantee's own CREATE entry is theirs alone"

    def test_an_author_holding_no_row_rolls_back_every_entry_on_their_object(self, world):
        # Nobody shared the recording, so no access row names its author, and execution allows them all the same.
        author, private = world["callers"]["author"], world["private"]
        entries = _entries_on(world, private)
        assert not AccessRight.objects.for_object(private).exists()
        assert len(entries) == len(ACTIONS)
        assert rollbackable_change_ids(author, entries) == {change.pk for change in entries}
        assert all(can_rollback_change(author, change) for change in entries)

    def test_a_writer_who_is_not_the_author_gains_no_create_entry(self, world):
        created = next(c for c in _entries_on(world, world["shared"]) if c.action == ObjectChangeLog.ACTION_CREATE)
        for name in ("grantee", "member"):
            assert not can_rollback_change(world["callers"][name], created)
            assert created.pk not in rollbackable_change_ids(world["callers"][name], [created])

    @pytest.mark.parametrize("name", CALLERS)
    def test_a_guard_refuses_in_both_forms(self, world, name, monkeypatch):
        seen = []

        def guard(change, existing_obj):
            seen.append(existing_obj)
            return "refused" if change.action == ObjectChangeLog.ACTION_DELETE else None

        monkeypatch.setitem(audit._ROLLBACK_GUARDS, "recordings.recording", [guard])
        user = world["callers"][name]
        per_entry = _per_entry(user, world["changes"])
        per_entry_saw = [obj and obj.pk for obj in seen]
        del seen[:]
        assert rollbackable_change_ids(user, world["changes"]) == per_entry
        if name == "superuser":
            assert [obj and obj.pk for obj in seen] == per_entry_saw
            deletes = {c.pk for c in world["changes"] if c.action == ObjectChangeLog.ACTION_DELETE}
            recordings = {c.pk for c in world["changes"] if c.content_type.model == "recording"}
            assert not per_entry & deletes & recordings

    def test_a_guard_with_a_chunk_form_is_asked_once_for_the_entries_it_covers(self, world, monkeypatch):
        asked = []

        def first(change, existing_obj):
            raise AssertionError("a guard with a chunk form is not asked entry by entry")

        def first_batch(entries):
            asked.append([change.pk for change, _obj in entries])
            return {c.pk: "refused" for c, _obj in entries if c.action == ObjectChangeLog.ACTION_DELETE}

        seen_by_second = []

        def second(change, existing_obj):
            seen_by_second.append(change.pk)
            return "refused" if change.action == ObjectChangeLog.ACTION_ROLLBACK else None

        monkeypatch.setitem(audit._ROLLBACK_GUARDS, "recordings.recording", [first, second])
        monkeypatch.setitem(audit._ROLLBACK_GUARD_BATCHES, first, first_batch)
        superuser = world["callers"]["superuser"]
        recordings = [change for change in world["changes"] if change.content_type.model == "recording"]
        deletes = {change.pk for change in recordings if change.action == ObjectChangeLog.ACTION_DELETE}
        rollbacks = {change.pk for change in recordings if change.action == ObjectChangeLog.ACTION_ROLLBACK}

        kept = rollbackable_change_ids(superuser, world["changes"])
        assert asked == [[change.pk for change in recordings]]
        assert not kept & (deletes | rollbacks)
        assert {change.pk for change in recordings} - deletes - rollbacks <= kept
        assert not set(seen_by_second) & deletes, "an entry one guard refused is not put to the next"

    def test_registering_a_chunk_form_keeps_the_guard_itself_for_a_single_rollback(self, monkeypatch):
        monkeypatch.setattr(audit, "_ROLLBACK_GUARDS", {})
        monkeypatch.setattr(audit, "_ROLLBACK_GUARD_BATCHES", {})

        def guard(change, existing_obj):
            return None

        def batch(entries):
            return {}

        audit.register_rollback_guard("Recordings.Recording", guard, batch=batch)
        audit.register_rollback_guard("recordings.recording", guard)
        assert audit._ROLLBACK_GUARDS == {"recordings.recording": [guard]}
        assert audit._ROLLBACK_GUARD_BATCHES == {guard: batch}

    @pytest.mark.parametrize("name", [name for name in CALLERS if name not in ("superuser", "anonymous")])
    def test_the_candidates_hold_every_entry_the_rule_allows(self, world, name):
        user = world["callers"][name]
        candidates = set(rollback_candidates(user, ObjectChangeLog.objects.all()).values_list("pk", flat=True))
        assert _per_entry(user, world["changes"]) <= candidates

    def test_the_candidates_leave_out_what_the_caller_has_no_claim_on(self, world):
        stranger = world["callers"]["stranger"]
        assert not rollback_candidates(stranger, ObjectChangeLog.objects.all()).exists()

    @pytest.mark.parametrize("name", [name for name in CALLERS if name not in ("superuser", "anonymous")])
    @pytest.mark.parametrize("chunk_size", [1, 3, 200])
    def test_the_candidates_are_read_whole_and_newest_first_whatever_the_chunk(self, world, name, chunk_size):
        user = world["callers"][name]
        # Entries of one instant, so a chunk boundary falls between rows only the primary key tells apart.
        stamp = timezone.now()
        ObjectChangeLog.objects.filter(pk__in=[change.pk for change in world["changes"][::2]]).update(created_at=stamp)
        ordered = ObjectChangeLog.objects.order_by("-created_at", "-pk")
        held = set(rollback_candidates(user, ObjectChangeLog.objects.all()).values_list("pk", flat=True))
        expected = [pk for pk in ordered.values_list("pk", flat=True) if pk in held]
        read = [change.pk for change in iter_rollback_candidates(user, ordered, chunk_size=chunk_size)]
        assert read == expected

    def test_a_chunk_of_candidates_is_one_query(self, world):
        author = world["callers"]["author"]
        ordered = ObjectChangeLog.objects.order_by("-created_at", "-pk")
        list(iter_rollback_candidates(author, ordered))  # content types cached from here on
        held = rollback_candidates(author, ObjectChangeLog.objects.all()).count()
        assert held > 6
        with CaptureQueriesContext(connection) as whole:
            list(iter_rollback_candidates(author, ordered, chunk_size=200))
        with CaptureQueriesContext(connection) as chunked:
            list(iter_rollback_candidates(author, ordered, chunk_size=3))
        assert len(whole) == 2  # the caller's groups, and the chunk
        assert len(chunked) == 2 * (held // 3 + 1)

    def test_the_batch_form_costs_the_same_for_one_entry_as_for_many(self, world):
        # On a model with no guard: a guard is asked for each entry and costs what it costs.
        grantee = world["callers"]["grantee"]
        media = baker.make("media.MediaFile", author=world["callers"]["author"])
        _right(media, world["callers"]["author"], access_target=grantee, can_write=True)
        one_of_each = [_create_change(grantee, media, action=action) for action in ACTIONS]
        with CaptureQueriesContext(connection) as few:
            assert len(rollbackable_change_ids(grantee, one_of_each)) == 3
        more = [_create_change(grantee, media, action=action) for action in ACTIONS for _ in range(10)]
        with CaptureQueriesContext(connection) as many:
            assert len(rollbackable_change_ids(grantee, one_of_each + more)) == 33
        assert len(many) == len(few)


def _walk(client, limit, query=""):
    pages, cursor = [], None
    while True:
        url = f"{CHANGES_URL}?limit={limit}{query}" + (f"&cursor={cursor}" if cursor else "")
        response = client.get(url)
        assert response.status_code == 200, response.content
        body = response.json()
        pages.append([row["id"] for row in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages


def _others_changes(count, make_user):
    """*count* entries on a recording the caller of the test has no claim on."""
    other = make_user()
    recording = baker.make("recordings.Recording", author=other)
    return [_create_change(other, recording) for _ in range(count)]


@pytest.mark.django_db
class TestWalk:
    def test_a_walk_returns_every_entry_the_caller_may_roll_back_once_newest_first(self, auth_client, make_user):
        client, user = auth_client
        recording = baker.make("recordings.Recording", author=user)
        _grant_write(user, recording)
        mine = []
        for _ in range(5):
            mine.append(_create_change(user, recording).pk)
            _others_changes(2, make_user)
        ObjectChangeLog.objects.filter(pk__in=mine[:3]).update(created_at=timezone.now())

        pages = _walk(client, 2)
        expected = list(
            ObjectChangeLog.objects.filter(pk__in=mine).order_by("-created_at", "-pk").values_list("pk", flat=True)
        )
        assert [pk for page in pages for pk in page] == expected
        assert [len(page) for page in pages] == [2, 2, 1]

    def test_an_author_holding_no_row_is_listed_and_passes_the_bulk_pre_flight(self, auth_client, make_user):
        client, user = auth_client
        collection = baker.make("library.Collection", author=user, name="before")
        change = _create_change(user, collection, before_state={"id": collection.pk, "name": "earlier"})
        _others_changes(3, make_user)
        assert _walk(client, 50) == [[change.pk]]
        response = post_json(client, "/api/v1/activity/rollback/bulk", {"change_ids": [change.pk]})
        assert response.status_code == 200, response.content

    def test_a_superuser_walks_every_entry(self, superuser_client, make_user):
        client, _superuser = superuser_client
        _others_changes(7, make_user)
        pages = _walk(client, 3)
        listed = [pk for page in pages for pk in page]
        assert listed == list(ObjectChangeLog.objects.order_by("-created_at", "-pk").values_list("pk", flat=True))
        assert len(listed) == len(set(listed)) >= 7

    def test_filters_hold_across_pages(self, auth_client):
        client, user = auth_client
        recording = baker.make("recordings.Recording", author=user)
        _grant_write(user, recording)
        modifies = [_create_change(user, recording).pk for _ in range(3)]
        for _ in range(3):
            _create_change(user, recording, action=ObjectChangeLog.ACTION_DELETE)
        pages = _walk(client, 2, "&action=modify")
        assert sorted(pk for page in pages for pk in page) == sorted(modifies)

    def test_an_entry_under_any_number_of_others_is_reached(self, auth_client, make_user):
        client, user = auth_client
        recording = baker.make("recordings.Recording", author=user)
        _grant_write(user, recording)
        deep = _create_change(user, recording)
        other = make_user()
        theirs = baker.make("recordings.Recording", author=other)
        template = _create_change(other, theirs)
        fields = [f.attname for f in ObjectChangeLog._meta.concrete_fields if not f.primary_key]
        ObjectChangeLog.objects.bulk_create(
            ObjectChangeLog(**{name: getattr(template, name) for name in fields}) for _ in range(1100)
        )
        assert _walk(client, 50) == [[deep.pk]]

    def test_the_cost_grows_with_neither_kind_of_entry(self, auth_client, make_user):
        # Entries on a model with no rollback guard, since a guard is asked for each entry it covers.
        client, user = auth_client
        media = baker.make("media.MediaFile", author=user)
        _grant_write(user, media)
        for _ in range(3):
            _create_change(user, media)
        _others_changes(5, make_user)
        client.get(CHANGES_URL)  # the content types the narrowing names are cached from here on
        with CaptureQueriesContext(connection) as base:
            assert len(client.get(f"{CHANGES_URL}?limit=200").json()["items"]) == 3

        _others_changes(40, make_user)
        with CaptureQueriesContext(connection) as more_unreadable:
            assert len(client.get(f"{CHANGES_URL}?limit=200").json()["items"]) == 3
        assert len(more_unreadable) == len(base)

        for _ in range(40):
            _create_change(user, media)
        with CaptureQueriesContext(connection) as more_readable:
            assert len(client.get(f"{CHANGES_URL}?limit=200").json()["items"]) == 43
        assert len(more_readable) == len(base)


@pytest.mark.django_db
class TestCursor:
    def _first_cursor(self, client, user):
        recording = baker.make("recordings.Recording", author=user)
        _grant_write(user, recording)
        for _ in range(3):
            _create_change(user, recording)
        cursor = client.get(f"{CHANGES_URL}?limit=1").json()["next_cursor"]
        assert cursor
        return cursor

    def test_the_last_page_carries_a_null_cursor(self, auth_client):
        client, user = auth_client
        assert client.get(CHANGES_URL).json() == {"items": [], "next_cursor": None}

    @pytest.mark.parametrize("cursor", ["x", "0", "2026-12-01T00:00:00:5"])
    def test_a_cursor_that_was_never_issued_answers_400(self, auth_client, cursor):
        client, _user = auth_client
        assert client.get(f"{CHANGES_URL}?cursor={cursor}").status_code == 400

    def test_another_callers_cursor_answers_400(self, auth_client, client, make_user):
        first_client, user = auth_client
        cursor = self._first_cursor(first_client, user)
        client.force_login(make_user())
        assert client.get(f"{CHANGES_URL}?cursor={cursor}").status_code == 400

    def test_another_listings_cursor_answers_400(self, auth_client):
        client, user = auth_client
        cursor = encode_cursor("annotations.event", user, [timezone.now().isoformat(), 1])
        assert client.get(f"{CHANGES_URL}?cursor={cursor}").status_code == 400
