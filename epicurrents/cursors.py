"""Opaque cursors for listings paged newest first.

A listing ordered by ``created_at`` and primary key, both descending, is paged by position: a page ends with the
position of its last row, and the next request reads the rows strictly after it. A page then costs its own rows
however deep it lies, and a row written or removed between two requests neither repeats nor hides another, which
``offset`` gives no way to promise.

The position is a row's creation time and primary key, and several listings serve neither: an annotation response
omits both, and a sequential key gives away arrival order. So the cursor is encrypted, under a key derived from
``SECRET_KEY``, and a client holds a token it cannot read. Signing would not do, since ``django.core.signing``
output is readable base64. A token names the listing it was issued for and the caller it was issued to, and is
refused anywhere else, so a listing whose order depends on the caller can issue one too.

A listing calls :func:`resume_newest_first` on its queryset and :func:`cut_page` on the rows it decided to serve,
and answers ``{"items": [...], "next_cursor": ...}``. A null cursor says the listing is exhausted; a page is never
short otherwise.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from datetime import datetime
from functools import lru_cache
from itertools import islice
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db.models import Q, QuerySet

_KEY_INFO = b"epicurrents.listing-cursor.v1"


class InvalidCursor(ValueError):
    """A cursor that cannot be read, or was issued for another listing or to another caller."""


@lru_cache(maxsize=4)
def _fernet(secret: str) -> Fernet:
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_INFO).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def encode_cursor(scope: str, user: Any, position: list) -> str:
    """The token for *position*, a JSON-serialisable list, in the listing *scope* names, issued to *user*."""
    payload = {"s": scope, "u": getattr(user, "pk", None), "p": position}
    return _fernet(settings.SECRET_KEY).encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()


def decode_cursor(scope: str, user: Any, token: str) -> list:
    """The position *token* carries, or :class:`InvalidCursor` when it is not one issued to *user* for *scope*."""
    try:
        payload = json.loads(_fernet(settings.SECRET_KEY).decrypt(token.encode()))
    except (InvalidToken, ValueError, UnicodeError) as error:
        raise InvalidCursor("unreadable cursor") from error
    if not isinstance(payload, dict) or payload.get("s") != scope or payload.get("u") != getattr(user, "pk", None):
        raise InvalidCursor("cursor issued for another listing or caller")
    position = payload.get("p")
    if not isinstance(position, list):
        raise InvalidCursor("cursor without a position")
    return position


def resume_newest_first(queryset: QuerySet, *, scope: str, user: Any, cursor: str | None) -> QuerySet:
    """Order *queryset* by ``created_at`` and primary key, newest first, starting after the row *cursor* names.

    Raises :class:`InvalidCursor`, which an endpoint answers with 400. The primary key breaks ties between rows of
    one instant, so the order is total and no row can swap across a page boundary.
    """
    if not cursor:
        return queryset.order_by("-created_at", "-pk")
    position = decode_cursor(scope, user, cursor)
    try:
        created_at, key = position
        created_at = datetime.fromisoformat(created_at)
    except (TypeError, ValueError) as error:
        raise InvalidCursor("cursor with a malformed position") from error
    return newest_first_after(queryset, created_at, key)


def newest_first_after(queryset: QuerySet, created_at: datetime, key: Any) -> QuerySet:
    """Order *queryset* newest first and keep the rows strictly after the one created at *created_at* with *key*.

    The step :func:`resume_newest_first` takes from a cursor, for a listing that reads its own rows a chunk at a
    time and continues from the last row of each.
    """
    return queryset.order_by("-created_at", "-pk").filter(
        Q(created_at__lt=created_at) | Q(created_at=created_at, pk__lt=key)
    )


def cut_page(rows: Iterable[Any], *, limit: int, scope: str, user: Any) -> tuple[list, str | None]:
    """The first *limit* of *rows* and the cursor for what follows them, ``None`` when nothing does.

    *rows* is the listing from :func:`resume_newest_first`, after any per-row decision, and is read one row past the
    page: that row is what says another page exists, so the last page never hands out a cursor to an empty one.
    """
    rows = list(islice(rows, limit + 1))
    if len(rows) <= limit:
        return rows, None
    page = rows[:limit]
    last = page[-1]
    return page, encode_cursor(scope, user, [last.created_at.isoformat(), last.pk])
