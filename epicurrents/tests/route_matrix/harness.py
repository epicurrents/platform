"""Walker of the route matrix: enumerate operations, fill their paths from the world, send each as each caller.

Operations come from the URL resolver, the same walk :func:`epicurrents.tests.auth_sweep.iter_operations` does, so a
route nobody listed is still sent. Path parameters are filled from the world by name; an operation whose parameters the
world cannot fill must be named in :data:`UNFILLED` with the reason, or the contract test fails.

Each cell is sent inside a savepoint that is rolled back, so every cell sees the same world. Writes send the smallest
body the operation's schema accepts, or the hand-written one in :func:`requests_for` where that body would only reach
validation.
"""

import enum
import json
import re
import types
import typing
from collections.abc import Iterator
from dataclasses import dataclass
from urllib.parse import urlencode

from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client
from django.urls import get_resolver
from ninja.operation import PathView
from pydantic import BaseModel

from .world import CALLERS, TOKENS, World, _ct, restore_files

# Operations the world cannot address, by view function, with the reason. A new operation that cannot be filled must be
# added here deliberately; an entry whose operation is gone fails as stale.
UNFILLED: dict[tuple[str, str], str] = {}

# Tables a GET may write: the request's own audit row and the session machinery.
_GET_WRITE_ALLOWED = ("activity_", "django_session", "django_cache")
_WRITE_RE = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\s+(?:INTO\s+|FROM\s+)?\"?(\w+)", re.IGNORECASE)


@dataclass(frozen=True)
class Operation:
    """One mounted Ninja operation: its resolver pattern, its methods and the Ninja operation object."""

    path: str
    methods: tuple[str, ...]
    op: object

    @property
    def view_key(self) -> tuple[str, str]:
        """(module, function name) of the view, the key ``UNFILLED`` uses."""
        return (self.op.view_func.__module__, self.op.view_func.__name__)


@dataclass(frozen=True)
class Cell:
    """What one caller got from one request: status, and the needles found in a non-streaming body."""

    status: int | str
    leaks: tuple[str, ...] = ()

    def render(self) -> str:
        """The cell as the tables write it: ``403``, or ``200 rhash,mhash``."""
        return f"{self.status} {','.join(self.leaks)}" if self.leaks else str(self.status)


def iter_operations() -> Iterator[Operation]:
    """Every mounted Ninja operation, deduplicated, in resolver order."""

    def walk(patterns, prefix, out):
        for pattern in patterns:
            if hasattr(pattern, "url_patterns"):
                walk(pattern.url_patterns, prefix + str(pattern.pattern), out)
            else:
                out.append((prefix + str(pattern.pattern), pattern.callback))

    leaves: list = []
    walk(get_resolver().url_patterns, "", leaves)
    seen: set[int] = set()
    for path, callback in leaves:
        for closure_cell in getattr(callback, "__closure__", None) or []:
            candidate = closure_cell.cell_contents
            if isinstance(candidate, PathView):
                for op in candidate.operations:
                    if id(op) in seen:
                        continue
                    seen.add(id(op))
                    yield Operation(path=path, methods=tuple(sorted(op.methods)), op=op)


def route_label(path: str) -> str:
    """The resolver pattern as the tables show it: rooted, without regex anchors."""
    return "/" + path.replace("^", "").replace("$", "").lstrip("/")


def fill_path(path: str, w: World) -> str | None:
    """Substitute a resolver pattern's parameters with the world's identifiers, or return None when one is unknown."""
    p = route_label(path)

    def value(name: str) -> str | None:
        if name in ("hash", "recording_hash"):
            return w.rec_hash
        if name == "content_hash":
            return w.media.content_hash if "/media/" in p else None
        if name == "dataset_id":
            return w.dataset.object_hash
        if name == "collection_id":
            return str(w.coll.pk)
        if name == "tag_id":
            return str(w.tag.pk)
        if name == "item_id":
            if "/collections/" in p:
                return str(w.c_item.pk)
            if "/tags/" in p:
                return str(w.t_item.pk)
            return str(w.d_item.pk)
        if name == "folder_id":
            return str(w.folder.pk)
        if name == "right_id":
            return str(w.rights["D" if "/datasets/" in p else "R", "rd"].pk)
        if name == "object_hash":
            for segment, obj in (
                ("/annotations/api/v1/annotations/", w.annotation),
                ("/events/", w.event),
                ("/labels/", w.label),
                ("/interruptions/", w.interruption),
            ):
                if segment in p:
                    return obj.object_hash
            return None
        if name == "code_id":
            return str(w.code.pk)
        if name == "change_id":
            return "1"
        if name == "ct_id":
            return str(_ct(w.rec).pk)
        if name == "object_id":
            return str(w.rec.pk)
        if name == "montage_name":
            return "standard_1020"
        if name == "version_id":
            return "0" * 64
        if name == "account_id":
            return str(w.callers["unr"].pk)
        if name == "group_id":
            return str(w.group.pk)
        if name == "dataset_hash":
            return w.dataset.object_hash
        # Objects the world does not build. The cells then pin the tier check that runs before the lookup (401, 403
        # or the lookup's 404); the objects' own access rules are covered by their apps' tests.
        absent = {
            "provider": "matrix-provider",
            "snapshot_hash": "0" * 32,
            "peer_id": "999999",
            "grant_id": "999999",
            "job_id": "00000000-0000-0000-0000-000000000000",
            "sha256": "0" * 64,
        }
        return absent.get(name)

    for name in re.findall(r"<(?:\w+:)?(\w+)>", p):
        filled = value(name)
        if filled is None:
            return None
        p = re.sub(r"<(?:\w+:)?" + name + r">", filled, p, count=1)
    return p


def _sample(annotation, depth: int):
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        return _sample(non_none[0], depth) if non_none else None
    if origin is typing.Literal:
        return args[0]
    if origin in (list, tuple, set, frozenset):
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _sample_model(annotation, depth + 1)
    if annotation is bool:
        return False
    if annotation is int:
        return 1
    if annotation is float:
        return 1.0
    if annotation is str:
        return "x-matrix"
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return next(iter(annotation)).value
    return None


def _sample_model(model, depth: int = 0) -> dict:
    if depth > 3:
        return {}
    return {
        field.alias or name: _sample(field.annotation, depth)
        for name, field in model.model_fields.items()
        if field.is_required()
    }


def _default_body(op) -> object:
    """The smallest JSON body the operation's body parameter accepts, from its required fields."""
    for model in getattr(op, "models", []):
        if getattr(model, "__ninja_param_source__", None) == "body":
            data = _sample_model(model)
            # Ninja unwraps a single body parameter.
            if len(data) == 1:
                return next(iter(data.values()))
            return data
    return None


def requests_for(method: str, url: str, op, w: World) -> list[tuple[str, dict, object]]:
    """(variant label, query, body) for each request the cell sends. The base request has the empty label.

    The annotation listings and creates are sent a second time with the attachment M as the target, labelled
    ``target M``, because the terms a reader holds on an attachment come through its parent.
    """
    body = _default_body(op)
    rec_target = {"target_content_type_id": _ct(w.rec).pk, "target_object_id": str(w.rec.pk)}
    media_target = {"target_content_type_id": _ct(w.media).pk, "target_object_id": str(w.media.pk)}
    last = url.rstrip("/").split("/")[-1]
    on_annotations = url.startswith("/annotations/api/v1/")

    if method == "GET" and on_annotations and last in ("annotations", "events", "interruptions", "labels"):
        return [("", rec_target, None), ("target M", media_target, None)]
    if method == "POST" and on_annotations:
        if last == "codes":
            code = {"content_type_id": _ct(w.event).pk, "object_id": str(w.event.pk), "standard": "x", "value": "v"}
            return [("", {}, code)]
        extra = {
            "annotations": {"content": {"t": "new"}},
            "events": {"name": "new", "timestamp": 0.2},
            "labels": {"name": "new"},
            "interruptions": {"timestamp": 0.2, "duration": 0.1},
        }.get(last)
        if extra is not None:
            return [
                ("", {}, dict(rec_target, object_hash="N" * 32, **extra)),
                ("target M", {}, dict(media_target, object_hash="N" * 32, **extra)),
            ]

    query: dict = {}
    if method == "POST" and url.endswith("/items/") and "/library/" in url:
        body = {"content_type_id": _ct(w.rec).pk, "object_id": w.rec_hash}
    elif method == "DELETE" and "/tags/" in url and url.endswith("/items/"):
        query = {"content_type_id": _ct(w.rec).pk, "object_id": str(w.rec.pk)}
    elif url.endswith("/recording-tags/"):
        query = {"hash": w.rec_hash}
    elif url.endswith("/attachments/"):
        query = {"recordings": w.rec_hash}
    elif url.endswith("/subject-schema/") and method == "PUT":
        body = {"fields": []}
    elif "/subject/" in url and method == "PATCH":
        body = {"values": {}}
    elif url.endswith("/user/search"):
        query = {"q": "matrix_"}
    elif "/versions/" in url and url.endswith("/signal"):
        query = {"channels": "0"}
    elif url.endswith("/access/") and method == "POST":
        body = {"access_target_id": w.callers["unr"].pk, "can_read": True, "apply_middleware": False}
    elif "/collections/" in url and url.endswith("/move"):
        body = {"target_collection_id": w.coll.pk}
    return [("", query, body)]


def _token_for(url: str) -> str:
    if url.startswith("/media/"):
        return TOKENS["M"]
    if "/library/" in url:
        return TOKENS["D"]
    return TOKENS["R"]


@dataclass
class StateResult:
    """Everything one state's run produced."""

    rows: dict[tuple[str, str], dict[str, Cell]]
    unfilled: list[Operation]
    get_writes: list[str]


def run_state(w: World) -> StateResult:
    """Send every filled operation as every caller against the world; return the cells keyed by (method, route)."""
    rows: dict[tuple[str, str], dict[str, Cell]] = {}
    unfilled: list[Operation] = []
    get_writes: list[str] = []
    writes: list[str] = []
    needles = w.needles()

    def record_writes(execute, sql, params, many, context):
        match = _WRITE_RE.match(sql)
        if match and not match.group(2).lower().startswith(_GET_WRITE_ALLOWED):
            writes.append(f"{match.group(1).upper()} {match.group(2)}")
        return execute(sql, params, many, context)

    for operation in iter_operations():
        url = fill_path(operation.path, w)
        if url is None:
            unfilled.append(operation)
            continue
        for method in operation.methods:
            for variant, query, body in requests_for(method, url, operation.op, w):
                route = route_label(operation.path) + (f" [{variant}]" if variant else "")
                cells: dict[str, Cell] = {}
                for caller in CALLERS:
                    client = Client()
                    if caller not in ("anon", "tok"):
                        client.force_login(w.callers[caller])
                    params = dict(query)
                    if caller == "tok":
                        params["share_token"] = _token_for(url)
                    writes.clear()
                    savepoint = transaction.savepoint()
                    try:
                        send = getattr(client, method.lower())
                        if method == "GET":
                            with connection.execute_wrapper(record_writes):
                                response = send(url, params)
                        else:
                            target = url + (f"?{urlencode(params)}" if params else "")
                            payload = json.dumps(body if body is not None else {})
                            response = send(target, data=payload, content_type="application/json")
                        status: int | str = response.status_code
                        leaks: tuple[str, ...] = ()
                        if not getattr(response, "streaming", False):
                            raw = response.content
                            leaks = tuple(label for label, needle in needles if needle in raw)
                    except Exception as exc:
                        # An unhandled exception is a 500 in production: a cell value the table pins, not a test error.
                        status, leaks = f"EXC:{type(exc).__name__}", ()
                    finally:
                        transaction.savepoint_rollback(savepoint)
                        # Throttle and rate-limit counters live in the cache; without this a cell's answer would
                        # depend on how many callers went before it.
                        cache.clear()
                    restore_files(w)
                    if method == "GET" and writes:
                        get_writes.extend(f"GET {route} as {caller}: {write}" for write in sorted(set(writes)))
                    cells[caller] = Cell(status, leaks)
                if (method, route) in rows:
                    raise AssertionError(f"two operations render as {method} {route}; the table could hold only one")
                rows[method, route] = cells
    return StateResult(rows=rows, unfilled=unfilled, get_writes=get_writes)


# --------------------------------------------------------------------------- #
# Expected tables                                                             #
# --------------------------------------------------------------------------- #

_TABLE_HEAD = "| Method | Route | " + " | ".join(CALLERS) + " |"
_TABLE_RULE = "|---|---|" + "---|" * len(CALLERS)


def render_table(state: str, rows: dict[tuple[str, str], dict[str, str]]) -> str:
    """The expected table for one state as Markdown, one line per (method, route), in resolver order."""
    lines = [
        f"# Route matrix: {state}",
        "",
        (
            "Expected answer per route and caller in this state; generated by `epicurrents/tests/test_route_matrix.py` "
            "with `ROUTE_MATRIX_UPDATE=1` and reviewed by hand. A cell is the status code, then the planted strings "
            "the body carried. See `epicurrents/tests/route_matrix/README.md`."
        ),
        "",
        _TABLE_HEAD,
        _TABLE_RULE,
    ]
    for (method, route), cells in rows.items():
        lines.append(f"| {method} | `{route}` | " + " | ".join(cells[c] for c in CALLERS) + " |")
    return "\n".join(lines) + "\n"


def parse_table(text: str) -> dict[tuple[str, str], dict[str, str]]:
    """Read an expected table back into {(method, route): {caller: cell}}."""
    rows: dict[tuple[str, str], dict[str, str]] = {}
    header_seen = False
    for line in text.splitlines():
        if line == _TABLE_HEAD:
            header_seen = True
            continue
        if not header_seen or not line.startswith("| ") or line == _TABLE_RULE:
            continue
        parts = [part.strip() for part in line.strip().strip("|").split("|")]
        method, route, values = parts[0], parts[1].strip("`"), parts[2:]
        if len(values) != len(CALLERS):
            raise ValueError(f"row {method} {route} has {len(values)} cells, expected {len(CALLERS)}")
        if (method, route) in rows:
            raise ValueError(f"row {method} {route} appears twice")
        rows[method, route] = dict(zip(CALLERS, values, strict=True))
    if not header_seen:
        raise ValueError("expected table has no header row naming the caller columns")
    return rows
