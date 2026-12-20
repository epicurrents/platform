"""Tests for the annotation list endpoints' paging: a walk by cursor meets every row once and ends on a null cursor.

The cursor is a position by creation time and primary key, and an annotation response serves neither, so the tests
also hold the token to carrying nothing a client can read.
"""

import base64

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from model_bakery import baker

from annotations.models import Annotation, Event, Interruption, Label
from conftest import recording_hash
from epicurrents.models import AccessRight

BASE = "/annotations/api/v1"

KINDS = {
    "annotations": (Annotation, {"content": {"note": "n"}}),
    "events": (Event, {"name": "e", "timestamp": 1.0}),
    "interruptions": (Interruption, {"timestamp": 1.0, "duration": 2.0}),
    "labels": (Label, {"name": "l"}),
}


def _make(kind, author, recording, count):
    model, fields = KINDS[kind]
    content_type = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return [
        model.objects.create(
            author=author,
            target_content_type=content_type,
            target_object_id=str(recording.pk),
            object_hash=f"{index:032X}",
            **fields,
        )
        for index in range(count)
    ]


def _target_url(kind, recording):
    content_type = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return f"{BASE}/{kind}/?target_content_type_id={content_type.pk}&target_object_id={recording_hash(recording)}"


def _walk(client, url, limit):
    pages, cursors, cursor = [], [], None
    while True:
        response = client.get(
            f"{url}{'&' if '?' in url else '?'}limit={limit}" + (f"&cursor={cursor}" if cursor else "")
        )
        assert response.status_code == 200, response.content
        body = response.json()
        pages.append([row["object_hash"] for row in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages, cursors
        cursors.append(cursor)


def _grant_read(user, recording):
    AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(recording, for_concrete_model=False),
        object_id=str(recording.pk),
        access_giver=user,
        access_target=user,
        can_read=True,
    )


@pytest.fixture
def scene(auth_client):
    client, user = auth_client
    recording = baker.make("recordings.Recording", author=user)
    _grant_read(user, recording)
    return client, user, recording


@pytest.mark.django_db
@pytest.mark.parametrize("kind", KINDS)
class TestWalk:
    @pytest.mark.parametrize("limit", [1, 3, 4, 500])
    def test_a_targets_listing_is_met_once_newest_first(self, scene, kind, limit):
        client, user, recording = scene
        rows = _make(kind, user, recording, 7)
        model = KINDS[kind][0]
        model.objects.filter(pk__in=[row.pk for row in rows[:4]]).update(created_at=timezone.now())
        expected = list(model.objects.order_by("-created_at", "-pk").values_list("object_hash", flat=True))

        pages, _cursors = _walk(client, _target_url(kind, recording), limit)
        assert [object_hash for page in pages for object_hash in page] == expected
        assert all(len(page) == limit for page in pages[:-1])
        assert pages[-1], "the last page is never an empty one"

    def test_the_callers_own_listing_is_met_once(self, scene, kind, make_user):
        client, user, recording = scene
        mine = _make(kind, user, recording, 5)
        _make(kind, make_user(), baker.make("recordings.Recording"), 3)
        pages, _cursors = _walk(client, f"{BASE}/{kind}/mine", 2)
        assert [len(page) for page in pages] == [2, 2, 1]
        assert sorted(object_hash for page in pages for object_hash in page) == sorted(r.object_hash for r in mine)

    def test_an_author_filter_holds_across_pages(self, scene, kind, make_user):
        client, user, recording = scene
        other = make_user()
        _make(kind, user, recording, 3)
        model, fields = KINDS[kind]
        content_type = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        theirs = [
            model.objects.create(
                author=other,
                target_content_type=content_type,
                target_object_id=str(recording.pk),
                object_hash=f"F{index:031X}",
                **fields,
            )
            for index in range(3)
        ]
        pages, _cursors = _walk(client, f"{_target_url(kind, recording)}&author_id={other.pk}", 2)
        assert sorted(h for page in pages for h in page) == sorted(row.object_hash for row in theirs)

    def test_the_cursor_names_no_row_a_client_can_read(self, scene, kind):
        client, user, recording = scene
        rows = _make(kind, user, recording, 3)
        _pages, cursors = _walk(client, _target_url(kind, recording), 1)
        assert len(cursors) == 2
        year = str(timezone.now().year).encode()
        for cursor in cursors:
            raw = base64.urlsafe_b64decode(cursor.encode())
            assert year + b"-" not in raw
            assert all(f'"p":["{row.created_at.isoformat()}"'.encode() not in raw for row in rows)

    def test_another_callers_cursor_answers_400(self, scene, kind, client, make_user):
        first_client, user, recording = scene
        _make(kind, user, recording, 3)
        _pages, cursors = _walk(first_client, f"{BASE}/{kind}/mine", 1)
        client.force_login(make_user())
        assert client.get(f"{BASE}/{kind}/mine?cursor={cursors[0]}").status_code == 400

    def test_another_types_cursor_answers_400(self, scene, kind):
        client, user, recording = scene
        other = next(name for name in KINDS if name != kind)
        _make(other, user, recording, 3)
        _pages, cursors = _walk(client, f"{BASE}/{other}/mine", 1)
        assert client.get(f"{BASE}/{kind}/mine?cursor={cursors[0]}").status_code == 400
        assert client.get(f"{_target_url(kind, recording)}&cursor={cursors[0]}").status_code == 400

    def test_a_cursor_does_not_carry_from_one_listing_to_another(self, scene, kind, make_user):
        client, user, recording = scene
        _make(kind, user, recording, 3)
        other = baker.make("recordings.Recording", author=user)
        _grant_read(user, other)
        assert client.get(_target_url(kind, other)).status_code == 200
        _pages, target_cursors = _walk(client, _target_url(kind, recording), 1)
        _pages, mine_cursors = _walk(client, f"{BASE}/{kind}/mine", 1)
        assert client.get(f"{_target_url(kind, other)}&cursor={target_cursors[0]}").status_code == 400
        assert client.get(f"{_target_url(kind, recording)}&cursor={mine_cursors[0]}").status_code == 400
        assert client.get(f"{BASE}/{kind}/mine?cursor={target_cursors[0]}").status_code == 400

    def test_a_cursor_that_was_never_issued_answers_400(self, scene, kind):
        client, _user, recording = scene
        assert client.get(f"{BASE}/{kind}/mine?cursor=abc").status_code == 400
        assert client.get(f"{_target_url(kind, recording)}&cursor=abc").status_code == 400

    def test_an_empty_listing_is_one_empty_page(self, scene, kind):
        client, _user, recording = scene
        assert client.get(_target_url(kind, recording)).json() == {"items": [], "next_cursor": None}
        assert client.get(f"{BASE}/{kind}/mine").json() == {"items": [], "next_cursor": None}
