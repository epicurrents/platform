"""Tests for the listing cursor: what a token carries, who may use it, and that a walk meets every row once."""

import base64
from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from model_bakery import baker

from activity.models import ObjectChangeLog
from epicurrents.cursors import InvalidCursor, cut_page, decode_cursor, encode_cursor, resume_newest_first

SCOPE = "tests.listing"


class _Caller:
    def __init__(self, pk):
        self.pk = pk


class TestToken:
    def test_a_position_survives_the_round_trip(self):
        caller = _Caller(7)
        token = encode_cursor(SCOPE, caller, ["2026-12-01T10:00:00+00:00", 41])
        assert decode_cursor(SCOPE, caller, token) == ["2026-12-01T10:00:00+00:00", 41]

    def test_the_position_cannot_be_read_from_the_token(self):
        token = encode_cursor(SCOPE, _Caller(7), ["2026-12-01T10:00:00+00:00", 987654321])
        raw = base64.urlsafe_b64decode(token.encode())
        for readable in (b"987654321", b"2026-12-01", SCOPE.encode()):
            assert readable not in raw
            assert readable not in token.encode()

    def test_another_callers_token_is_refused(self):
        token = encode_cursor(SCOPE, _Caller(7), ["2026-12-01T10:00:00+00:00", 41])
        with pytest.raises(InvalidCursor):
            decode_cursor(SCOPE, _Caller(8), token)

    def test_another_listings_token_is_refused(self):
        caller = _Caller(7)
        token = encode_cursor(SCOPE, caller, ["2026-12-01T10:00:00+00:00", 41])
        with pytest.raises(InvalidCursor):
            decode_cursor("tests.other", caller, token)

    @pytest.mark.parametrize("token", ["", "x", "not-a-token", "gAAAAAB" + "A" * 80, "é"])
    def test_anything_else_is_refused(self, token):
        with pytest.raises(InvalidCursor):
            decode_cursor(SCOPE, _Caller(7), token)

    def test_a_token_under_another_secret_is_refused(self, settings):
        caller = _Caller(7)
        token = encode_cursor(SCOPE, caller, ["2026-12-01T10:00:00+00:00", 41])
        settings.SECRET_KEY = "another-secret"
        with pytest.raises(InvalidCursor):
            decode_cursor(SCOPE, caller, token)

    def test_a_malformed_position_is_refused(self, db):
        caller = _Caller(7)
        for position in (["not-a-time", 1], [5, 1], ["2026-12-01T10:00:00+00:00"], []):
            with pytest.raises(InvalidCursor):
                resume_newest_first(
                    ObjectChangeLog.objects.all(),
                    scope=SCOPE,
                    user=caller,
                    cursor=encode_cursor(SCOPE, caller, position),
                )


def _rows(count, *, same_instant=0):
    """Change-log rows a second apart, the first *same_instant* of them sharing one creation time."""
    content_type = ContentType.objects.get_for_model(ObjectChangeLog)
    start = timezone.now()
    return [
        baker.make(
            ObjectChangeLog,
            content_type=content_type,
            created_at=start if index < same_instant else start + timedelta(seconds=index),
        )
        for index in range(count)
    ]


def _walk(queryset, caller, limit):
    pages, cursor = [], None
    while True:
        rows = resume_newest_first(queryset, scope=SCOPE, user=caller, cursor=cursor)
        page, cursor = cut_page(rows, limit=limit, scope=SCOPE, user=caller)
        pages.append([row.pk for row in page])
        if cursor is None:
            return pages


@pytest.mark.django_db
class TestWalk:
    @pytest.mark.parametrize("limit", [1, 2, 3, 7, 50])
    def test_a_walk_meets_every_row_once_newest_first(self, limit):
        rows = _rows(7, same_instant=4)
        expected = [row.pk for row in sorted(rows, key=lambda row: (row.created_at, row.pk), reverse=True)]
        pages = _walk(ObjectChangeLog.objects.all(), _Caller(1), limit)
        assert [pk for page in pages for pk in page] == expected
        assert all(len(page) == limit for page in pages[:-1])

    def test_a_listing_that_ends_on_a_full_page_hands_out_no_cursor_to_an_empty_one(self):
        _rows(6)
        pages = _walk(ObjectChangeLog.objects.all(), _Caller(1), 3)
        assert [len(page) for page in pages] == [3, 3]

    def test_an_empty_listing_is_one_empty_page(self):
        assert _walk(ObjectChangeLog.objects.all(), _Caller(1), 5) == [[]]

    def test_a_row_written_between_two_pages_neither_repeats_nor_hides_another(self):
        keys = [row.pk for row in _rows(4)]
        caller = _Caller(1)
        queryset = ObjectChangeLog.objects.all()
        first, cursor = cut_page(
            resume_newest_first(queryset, scope=SCOPE, user=caller, cursor=None), limit=2, scope=SCOPE, user=caller
        )
        assert [row.pk for row in first] == [keys[3], keys[2]]
        baker.make(
            ObjectChangeLog,
            content_type=ContentType.objects.get_for_model(ObjectChangeLog),
            created_at=timezone.now() + timedelta(hours=1),
        )
        ObjectChangeLog.objects.filter(pk=keys[3]).delete()
        second, cursor = cut_page(
            resume_newest_first(queryset, scope=SCOPE, user=caller, cursor=cursor), limit=2, scope=SCOPE, user=caller
        )
        assert [row.pk for row in second] == [keys[1], keys[0]]
        assert cursor is None
