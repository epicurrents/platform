"""The closure record: what was deleted, trashed or revoked, written where a database restore cannot reach it.

A restore puts the database back to an earlier moment, and with it every grant revoked, account deactivated, item
trashed and recording purged since: access somebody closed is open again and data somebody erased is back, with
nothing in the restored database to say so. ``maintenance.erasures`` covers erased accounts; this module covers the
rest. An app names the fields that close something with :func:`register_closure`, and each audited change to one
appends a line to ``closures.jsonl`` in the spool, which snapshots and restores leave alone:

    {"at": …, "change": <change-log pk>, "hash": <its after_hash>, "model": "epicurrents.accessright", "id": "12",
     "stamp": <the row's creation time>, "state": {"can_read": true, …}}

``state`` is what the watched fields hold after the change, ``null`` when the row was deleted. Identifiers, times and
flags only, per AGENTS.md → *Activity metadata carries identifiers, never names*: ``file`` is the random stored name
of a deleted row's file, and a changed credential is recorded as having changed, never as a value.

:func:`reapply` runs after a restore. A line whose change-log row is missing from the database is a change the restore
undid, and the last line for its row says how the row stood. The replay only ever closes: it clears a permission, sets
a trash date, brings an expiry forward, removes a membership or deletes a row, and never opens what the restored
database has closed. ``stamp`` guards against a reused primary key. Changes made outside an audited scope, a raw
shell's for one, are not recorded and so not replayed.
"""

import json
import logging
import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from maintenance.lock import parse_timestamp, spool_path

logger = logging.getLogger(__name__)

RECORD_NAME = "closures.jsonl"
_LINE_LIMIT = 16384
_CHUNK = 500

# How a watched field closes: a permission that is taken away, a restriction that is put on, a date that is set, and
# a date that is brought forward, where no date means never.
CLOSES_WHEN_FALSE = "false"
CLOSES_WHEN_TRUE = "true"
CLOSES_WHEN_SET = "set"
CLOSES_EARLIER = "earlier"

_replaying: ContextVar[bool] = ContextVar("maintenance_closures_replaying", default=False)
_unwritable_reported = False


@dataclass(frozen=True)
class Members:
    """A many-to-many field that grants something, and how its changes are audited: under *key* of ``extra_payload``,
    as the digest *digest* takes of the row."""

    field: str
    key: str
    digest: Callable


@dataclass(frozen=True)
class Closure:
    """How one model's rows are closed, and how a replay closes them again; see :func:`register_closure`."""

    stamp: str
    fields: dict[str, str] = field(default_factory=dict)
    members: Members | None = None
    deletion_closes: bool = False
    remove: Callable | None = None
    file_root: Callable[[], str] | None = None


@dataclass(frozen=True)
class CredentialSource:
    """Which changes to a model change how an account signs in; see :func:`register_credential_source`."""

    fields: frozenset[str]
    user_field: str


_CLOSURES: dict[str, Closure] = {}
_CREDENTIALS: dict[str, CredentialSource] = {}


def register_closure(
    model_label: str,
    *,
    stamp: str = "created_at",
    fields: dict[str, str] | None = None,
    members: Members | None = None,
    deletion_closes: bool = False,
    remove: Callable | None = None,
    file_root: Callable[[], str] | None = None,
) -> None:
    """Have a restore re-apply the closing changes made to *model_label* (lowercase ``app_label.model``) since.

    *stamp* names the row's creation time, which tells it from another row given the same key. *fields* maps each
    field that closes something to how it does (the ``CLOSES_*`` constants), and *members* names a membership whose
    removal closes something. A deleted row is deleted again, by *remove* where
    deleting it takes more than ``delete()``; with *deletion_closes* its fields are closed instead, for a model whose
    deletion has a sanctioned path of its own. *file_root* returns the directory holding the row's ``stored_name``,
    so that a file restored without its row is removed as well.
    """
    _CLOSURES[model_label.lower()] = Closure(stamp, fields or {}, members, deletion_closes, remove, file_root)


def register_credential_source(model_label: str, *, fields, user_field: str) -> None:
    """Have a restore report the accounts whose sign-in changed since: *fields* of *model_label*, or the row's coming
    and going, change how the account in *user_field* signs in. Not replayed: no credential is written to the record."""
    _CREDENTIALS[model_label.lower()] = CredentialSource(frozenset(fields), user_field)


def record_path() -> Path:
    """The closure record in the spool root."""
    return spool_path() / RECORD_NAME


# ── Recording ────────────────────────────────────────────────────────────────


def record_change(sender, instance, created, **kwargs) -> None:
    """``post_save`` receiver on ``ObjectChangeLog``: record the change once it commits, when it closes or opens.

    Openings are recorded too: the last line decides, so a revocation that was itself undone is not replayed. The
    change log is the source rather than the models' own signals because the bulk writes that fire none are recorded
    there explicitly, and because its row is what tells a replay whether the restore undid the change.
    """
    if not created or kwargs.get("raw") or _replaying.get():
        return
    label = f"{instance.content_type.app_label}.{instance.content_type.model}"
    if label not in _CLOSURES and label not in _CREDENTIALS:
        return
    lines = [line for line in (_closure_line(label, instance), _credential_line(label, instance)) if line]
    if not lines:
        return
    head = {"at": timezone.now().isoformat(), "change": instance.pk, "hash": instance.after_hash}
    text = "".join(json.dumps(head | line, sort_keys=True) + "\n" for line in lines)
    transaction.on_commit(lambda: _append(text), robust=True)


def _states(change) -> tuple[dict, dict]:
    """The row's state before and after *change*; an empty dict where the row did not exist."""
    from activity.models import ObjectChangeLog

    before = change.before_state or {}
    if change.action == ObjectChangeLog.ACTION_CREATE:
        return {}, before
    if change.action == ObjectChangeLog.ACTION_DELETE:
        return before, {}
    after = before | {name: delta.get("to") for name, delta in (change.changes or {}).items()}
    # A rollback that deleted the row leaves every value null, its key included.
    return before, after if after.get("id") is not None else {}


def _closure_line(label: str, change) -> dict | None:
    from activity.models import ObjectChangeLog

    closure = _CLOSURES.get(label)
    if closure is None or change.action in (ObjectChangeLog.ACTION_CREATE, ObjectChangeLog.ACTION_ERASE):
        return None
    before, after = _states(change)
    membership = closure.members is not None and closure.members.key in (change.extra_payload or {})
    if before and after and not membership and all(before.get(name) == after.get(name) for name in closure.fields):
        return None
    line = {"model": label, "id": change.object_id, "stamp": (after or before).get(closure.stamp), "state": None}
    if after:
        if not before:
            line["recreated"] = True
        line["state"] = {name: after.get(name) for name in closure.fields}
        if membership:
            row = apps.get_model(label)._base_manager.filter(pk=change.object_id).first()
            if row is not None:
                members = getattr(row, closure.members.field)
                line["members"] = sorted(members.values_list("pk", flat=True))
    elif closure.file_root is not None and before.get("stored_name"):
        line["file"] = before["stored_name"]
    return line


def _credential_line(label: str, change) -> dict | None:
    from django.contrib.auth import get_user_model

    source = _CREDENTIALS.get(label)
    if source is None:
        return None
    before, after = _states(change)
    user_model = get_user_model()
    own = label == user_model._meta.label_lower
    if before and after:
        if all(before.get(name) == after.get(name) for name in source.fields):
            return None
    elif own:
        return None
    user = user_model._base_manager.filter(pk=(after or before).get(source.user_field)).first()
    if user is None:
        return None
    return {"credentials": user.pk, "stamp": user.date_joined.isoformat()}


def _append(text: str) -> None:
    """Append *text* in one ``write``, never through a symlink. The spool root is not created: see ``erasures``."""
    global _unwritable_reported
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(record_path(), flags, 0o640)
        try:
            os.write(fd, text.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError as exc:
        # Once per process: a deployment without a spool would log it for every grant changed.
        if not _unwritable_reported:
            _unwritable_reported = True
            logger.error(
                "The closure record in the maintenance spool cannot be written (%s); a database restore would bring "
                "back what is revoked, trashed or deleted from now on.",
                exc.strerror or exc,
            )


# ── Reading ──────────────────────────────────────────────────────────────────


def read_records() -> list[dict]:
    """Every well-formed line, oldest first; one that does not parse is skipped with a warning."""
    try:
        with open(record_path(), encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except FileNotFoundError:
        return []
    records = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            data = json.loads(line) if len(line) <= _LINE_LIMIT else None
        except ValueError:
            data = None
        if not _well_formed(data):
            logger.warning("Line %d of the closure record is not a record; skipped", number)
            continue
        records.append(data)
    return records


def _well_formed(data) -> bool:
    if not isinstance(data, dict) or parse_timestamp(data.get("stamp")) is None:
        return False
    if type(data.get("change")) is not int or not isinstance(data.get("hash"), str):
        return False
    if "credentials" in data:
        return type(data["credentials"]) is int
    members = data.get("members", [])
    return (
        isinstance(data.get("model"), str)
        and isinstance(data.get("id"), str)
        and isinstance(data.get("state", 0), dict | None)
        and isinstance(members, list)
        and all(type(member) is int for member in members)
        and isinstance(data.get("file", ""), str)
    )


def _undone(records: list[dict]) -> list[dict]:
    """The records whose change-log row the database does not hold: the changes a restore undid."""
    from activity.models import ObjectChangeLog

    keys = sorted({record["change"] for record in records})
    held = set()
    for start in range(0, len(keys), _CHUNK):
        rows = ObjectChangeLog.objects.filter(pk__in=keys[start : start + _CHUNK])
        held.update(rows.values_list("pk", "after_hash"))
    return [record for record in records if (record["change"], record["hash"]) not in held]


# ── Replaying ────────────────────────────────────────────────────────────────


@contextmanager
def replaying():
    """Keep the replay's own writes out of the record, whose last lines already say what they restore."""
    token = _replaying.set(True)
    try:
        yield
    finally:
        _replaying.reset(token)


def reapply(*, interface: str) -> dict:
    """Close again what a restore opened, and report the accounts whose earlier credentials came back.

    Returns ``{"closed": {model: count}, "files": n, "failed": n, "credentials": [user pk, …]}``. Nothing undone means
    nothing done, so a call after no restore changes nothing, and a second call finds everything closed. A row that
    fails is logged and the rest still go; the next call tries it again.
    """
    counts = {"closed": {}, "files": 0, "failed": 0, "credentials": []}
    records = read_records()
    undone = _undone(records)
    counts["credentials"] = _returned_credentials(records, undone)
    last = _last_states(records)
    affected = {_key(record): last[_key(record)] for record in undone if "model" in record}
    if affected:
        _close_all(affected, counts, interface=interface)
    # Every deleted row's file, not only the undone ones': files can be restored without the database.
    _remove_files(last.values(), counts)
    if counts["closed"] or counts["files"] or counts["failed"]:
        logger.warning(
            "Closures re-applied after a database restore: %s closed again, %d file(s) removed, %d failed",
            counts["closed"],
            counts["files"],
            counts["failed"],
        )
    return counts


def _last_states(records: list[dict]) -> dict[tuple, dict]:
    """The last record of each row, by :func:`_key`."""
    last: dict[tuple, dict] = {}
    earlier: dict[tuple, set] = {}
    for record in records:
        if "model" not in record:
            continue
        stamps = earlier.setdefault((record["model"], record["id"]), set())
        # A row recreated under its key gets a new creation time, while the restored one has the old.
        for stamp in stamps | {record["stamp"]} if record.get("recreated") else {record["stamp"]}:
            key = (record["model"], record["id"], stamp)
            # A membership is on the line only when it changed, so the latest one is carried forward.
            carried = {"members": last[key]["members"]} if "members" in last.get(key, {}) else {}
            last[key] = carried | record | {"stamp": stamp}
        stamps.add(record["stamp"])
    return last


def _key(record: dict) -> tuple[str, str, str]:
    return record["model"], record["id"], record["stamp"]


def _close_all(affected: dict[tuple, dict], counts: dict, *, interface: str) -> None:
    from activity.system_activity import with_system_activity

    with (
        replaying(),
        with_system_activity("maintenance.closures.reapply", interface=interface, metadata={"rows": len(affected)}),
    ):
        for (label, object_id, _stamp), record in affected.items():
            try:
                with transaction.atomic():
                    changed = _close(label, object_id, record)
            except Exception:
                logger.exception("Closing %s %s again after a restore failed", label, object_id)
                counts["failed"] += 1
                continue
            if changed:
                counts["closed"][label] = counts["closed"].get(label, 0) + 1


def _close(label: str, object_id: str, record: dict) -> bool:
    """Close one row as *record* says it stood; whether that changed it."""
    closure = _CLOSURES.get(label)
    if closure is None:
        # A plugin or a project that is no longer active; its tables are not served either.
        return False
    model = apps.get_model(label)
    row = model._base_manager.select_for_update().filter(pk=object_id).first()
    if row is None or getattr(row, closure.stamp) != parse_timestamp(record["stamp"]):
        return False
    state = record["state"]
    if state is None and not closure.deletion_closes:
        (closure.remove or _delete)(row)
        return True
    changed = [name for name, how in closure.fields.items() if _close_field(model, row, name, how, state)]
    if changed:
        row.save(update_fields=changed)
    removed = _remove_members(row, closure, record)
    return bool(changed) or removed


def _delete(row) -> None:
    row.delete()


def _close_field(model, row, name: str, how: str, state: dict | None) -> bool:
    """Close *name* on *row* if the recorded state had it closed, or closed further; whether it changed."""
    current = getattr(row, name)
    recorded = None if state is None else state.get(name)
    if how in (CLOSES_WHEN_FALSE, CLOSES_WHEN_TRUE):
        closed = how == CLOSES_WHEN_TRUE
        if current is closed or (state is not None and recorded is not closed):
            return False
        setattr(row, name, closed)
        return True
    moment = parse_timestamp(recorded)
    if moment is None or (how == CLOSES_WHEN_SET and current is not None):
        return False
    if how == CLOSES_EARLIER and current is not None and current <= moment:
        return False
    setattr(row, name, moment)
    return True


def _remove_members(row, closure: Closure, record: dict) -> bool:
    if closure.members is None or "members" not in record or record["state"] is None:
        return False
    from activity.audit import record_modify_change, serialize_instance

    members = getattr(row, closure.members.field)
    returned = list(members.exclude(pk__in=record["members"]))
    if not returned:
        return False
    before_state = serialize_instance(row)
    members.remove(*returned)
    digest = {closure.members.key: closure.members.digest(row)}
    record_modify_change(actor=None, obj=row, before_state=before_state, extra_payload=digest)
    return True


def _remove_files(records, counts: dict) -> None:
    """Unlink each deleted row's file that a restore of the files put back without its row."""
    for record in records:
        closure = _CLOSURES.get(record["model"])
        name = record.get("file")
        if closure is None or closure.file_root is None or not name or Path(name).name != name:
            continue
        if apps.get_model(record["model"])._base_manager.filter(stored_name=name).exists():
            continue
        path = Path(closure.file_root()) / name
        try:
            if path.is_file():
                path.unlink()
                counts["files"] += 1
        except OSError as exc:
            logger.error("A purged file a restore put back could not be removed: %s: %s", path, exc)
            counts["failed"] += 1


def _returned_credentials(records: list[dict], undone: list[dict]) -> list[int]:
    """The accounts whose latest credential change the restore undid, so that an earlier credential works again."""
    from django.contrib.auth import get_user_model

    latest = {(r["credentials"], r["stamp"]): (r["change"], r["hash"]) for r in records if "credentials" in r}
    lost = {(record["change"], record["hash"]) for record in undone}
    stamps = {pk: parse_timestamp(stamp) for (pk, stamp), change in latest.items() if change in lost}
    users = get_user_model()._base_manager.filter(pk__in=stamps, is_active=True)
    return sorted(user.pk for user in users if user.date_joined == stamps[user.pk])


def reapply_all(*, interface: str) -> dict:
    """Everything a restore undid: accounts erased again first, then the closures. Returns both counts."""
    from maintenance import erasures

    with replaying():
        erased = erasures.reapply()
    return {"erasures": erased, "closures": reapply(interface=interface)}
