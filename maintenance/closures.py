"""The closure record: what was deleted, trashed or revoked, written where a database restore cannot reach it.

A restore puts the database back to an earlier moment, and with it every grant revoked, account deactivated, item
trashed and recording purged since: access somebody closed is open again and data somebody erased is back, with
nothing in the restored database to say so. ``maintenance.erasures`` covers erased accounts; this module covers the
rest. An app names the fields that close something with :func:`register_closure`, and each audited change to one
appends a line to ``closures.jsonl`` in the spool, which snapshots and restores leave alone:

    {"at": …, "change": <change-log pk>, "hash": <its after_hash>, "model": "epicurrents.accessright", "id": "12",
     "stamp": <the row's creation time>, "state": {"can_read": true, …}}

``state`` is what the watched fields hold after the change, ``null`` when the row was deleted. Identifiers, times, flags
and status values only, per AGENTS.md → *Activity metadata carries identifiers, never names*: ``file`` is the random
stored name of a deleted row's file, and a changed credential is recorded as having changed, never as a value.

:func:`reapply` runs after a restore. A line whose change-log row is missing from the database is a change the restore
undid, and the last line for its row says how the row stood. The replay only ever closes: it clears a permission, sets a
closing status or a trash date, brings an expiry forward, removes a membership or deletes a row, and never opens what
the restored database has closed. ``stamp`` guards against a reused primary key. Changes made outside an audited scope,
a raw shell's for one, are not recorded and so not replayed.
"""

import json
import logging
import os
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from django.apps import apps
from django.db import transaction
from django.utils import timezone

from maintenance.lock import parse_timestamp, spool_path

logger = logging.getLogger(__name__)

RECORD_NAME = "closures.jsonl"
_LINE_LIMIT = 16384
_CHUNK = 500

# How a watched field closes: a permission that is taken away, a restriction that is put on, a date that is set, a
# date that is brought forward, where no date means never, and a reference that is cleared or pointed elsewhere.
CLOSES_WHEN_FALSE = "false"
CLOSES_WHEN_TRUE = "true"
CLOSES_WHEN_SET = "set"
CLOSES_EARLIER = "earlier"
CLOSES_WHEN_CLEARED = "cleared"
CLOSES = frozenset({CLOSES_WHEN_FALSE, CLOSES_WHEN_TRUE, CLOSES_WHEN_SET, CLOSES_EARLIER, CLOSES_WHEN_CLEARED})


@dataclass(frozen=True)
class ClosingValues:
    """The values of a status field that close the row; made by :func:`closes_at`."""

    values: tuple[str, ...]


def closes_at(*values: str) -> ClosingValues:
    """How a status field closes: by holding one of *values*, a session's ``"closed"`` for one.

    A replay sets the value recorded, and leaves a row that already holds one of *values* alone. The value goes on
    the record's line when it is one of the field's ``choices``, which the check asks for, and ``null`` otherwise:
    nothing enforces choices when a row is saved, and typed text has no place on the record.
    """
    if not values:
        raise ValueError("Name at least one value that closes the field.")
    return ClosingValues(values)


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
    fields: dict[str, str | ClosingValues] = field(default_factory=dict)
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
_NOTHING_TO_CLOSE: dict[str, str] = {}


def register_closure(
    model_label: str,
    *,
    stamp: str = "created_at",
    fields: dict[str, str | ClosingValues] | None = None,
    members: Members | None = None,
    deletion_closes: bool = False,
    remove: Callable | None = None,
    file_root: Callable[[], str] | None = None,
) -> None:
    """Have a restore re-apply the closing changes made to *model_label* (lowercase ``app_label.model``) since.

    *stamp* names the row's creation time, which tells it from another row given the same key. *fields* maps each field
    that closes something to how it does (a ``CLOSES_*`` constant, or :func:`closes_at` for a status), and *members*
    names a membership whose removal closes something. The replay saves only the fields it closes, so one that moves
    with another, a closing time beside a status, is named as well. A deleted row is deleted again, by *remove* where
    deleting it takes more than ``delete()``; with *deletion_closes* its fields are closed instead, for a model whose
    deletion has a sanctioned path of its own. *file_root* returns the directory holding the row's ``stored_name``, so
    that a file restored without its row is removed as well.
    """
    _CLOSURES[model_label.lower()] = Closure(stamp, fields or {}, members, deletion_closes, remove, file_root)


def register_nothing_to_close(model_label: str, *, reason: str) -> None:
    """State that a restore may bring back any row of *model_label* as the backup holds it, and why.

    ``manage.py check`` warns about a project's or plugin's model that has neither this nor a closure. It holds for the
    model's many-to-many fields too: one that grants something needs a closure with ``members``.
    """
    if not reason.strip():
        raise ValueError(f"{model_label}: say why nothing about it needs closing again.")
    _NOTHING_TO_CLOSE[model_label.lower()] = reason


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
    key = change.content_type.model_class()._meta.pk.attname
    return before, after if after.get(key) is not None else {}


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
        line["state"] = {name: _recorded(label, name, how, after.get(name)) for name, how in closure.fields.items()}
        if membership:
            row = apps.get_model(label)._base_manager.filter(pk=change.object_id).first()
            if row is not None:
                members = getattr(row, closure.members.field)
                line["members"] = sorted(members.values_list("pk", flat=True))
    elif closure.file_root is not None and before.get("stored_name"):
        line["file"] = before["stored_name"]
    return line


def _recorded(label: str, name: str, how: str | ClosingValues, value):
    """*value* as a line holds it: a status outside the field's choices is ``None``, which closes nothing."""
    if not isinstance(how, ClosingValues):
        return value
    choices = apps.get_model(label)._meta.get_field(name).flatchoices
    return value if any(value == known for known, _ in choices) else None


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


def _write(text: str) -> None:
    """Append *text* in one ``write``, never through a symlink. The spool root is not created: see ``erasures``."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(record_path(), flags, 0o640)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def _append(text: str) -> None:
    """:func:`_write` for a change already committed: a failure is logged, never raised."""
    global _unwritable_reported
    try:
        _write(text)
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


def discard_after(moment: datetime) -> None:
    """Have every later replay leave alone what was closed after *moment*, for a restore meant to undo it.

    A changed credential is still reported: it was never going to be put back, and the earlier one works again.
    A line rather than an edit: the record stays append-only, and a copy of it carries the decision. Raises
    ``OSError`` when it cannot be written, since the replay that follows would then close what was to stay open.
    """
    _write(json.dumps({"at": timezone.now().isoformat(), "discard_after": moment.isoformat()}) + "\n")


def mark_credentials_reported() -> None:
    """Record that the accounts :func:`reapply` named were reported, so that the next replay does not name them."""
    _append(json.dumps({"at": timezone.now().isoformat(), "credentials_reported": True}) + "\n")


def read_records() -> list[dict]:
    """Every well-formed line still in force, oldest first; one that does not parse is skipped with a warning."""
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
        if isinstance(data, dict) and data.get("credentials_reported") is True:
            records = [record for record in records if "credentials" not in record]
            continue
        cut = parse_timestamp(data.get("discard_after")) if isinstance(data, dict) else None
        if cut is not None:
            records = [r for r in records if "credentials" in r or parse_timestamp(r["at"]) <= cut]
            continue
        if not _well_formed(data):
            logger.warning("Line %d of the closure record is not a record; skipped", number)
            continue
        records.append(data)
    return records


def _well_formed(data) -> bool:
    if not isinstance(data, dict) or parse_timestamp(data.get("stamp")) is None:
        return False
    if parse_timestamp(data.get("at")) is None:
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


def end_sessions() -> int:
    """End every session, and return how many there were.

    A restore brings back the ones a sign-out, a changed password or a deactivation had ended, and nothing records
    which those are.
    """
    from django.contrib.sessions.models import Session

    return Session.objects.all().delete()[0]


# ── Replaying ────────────────────────────────────────────────────────────────


@contextmanager
def replaying():
    """Keep the replay's own writes out of the record, whose last lines already say what they restore."""
    token = _replaying.set(True)
    try:
        yield
    finally:
        _replaying.reset(token)


def reapply(*, interface: str, dry_run: bool = False) -> dict:
    """Close again what a restore opened, and report the accounts whose earlier credentials came back.

    Returns ``{"closed": {model: count}, "files": n, "failed": n, "credentials": [user pk, …]}``; with *dry_run* what
    it would do, having done nothing. Nothing undone means nothing done, so a call after no restore changes nothing,
    and a second call finds everything closed. A row that fails is logged, trashed where it can be, and the rest
    still go; the next call tries it again.
    """
    counts = {"closed": {}, "files": 0, "failed": 0, "credentials": []}
    records = read_records()
    undone = _undone(records)
    counts["credentials"] = _returned_credentials(records, undone)
    last = _last_states(records, {(record["change"], record["hash"]) for record in undone})
    affected = [last[key] for key in dict.fromkeys(_key(record) for record in undone if "model" in record)]
    if dry_run:
        for record in affected:
            if _plan(record):
                counts["closed"][record["model"]] = counts["closed"].get(record["model"], 0) + 1
    elif affected:
        _close_all(affected, counts, interface=interface)
    # Every deleted row's file, not only the undone ones': files can be restored without the database.
    _remove_files(last.values(), counts, dry_run=dry_run)
    if not dry_run and (counts["closed"] or counts["files"] or counts["failed"]):
        logger.warning(
            "Closures re-applied after a database restore: %s closed again, %d file(s) removed, %d failed",
            counts["closed"],
            counts["files"],
            counts["failed"],
        )
    return counts


def _last_states(records: list[dict], undone: set[tuple]) -> dict[tuple, dict]:
    """The last record of each row, by :func:`_key`.

    Its ``members`` are those of the last change of membership, and only when that change is among the *undone*. One
    the database still holds needs no replay, and going by it would remove a membership added since without an audit
    row, which nobody took away.

    A row recreated under its key by an activity rollback gets a new creation time, while the restored one has the
    old. What happens to either is therefore recorded for both.
    """
    last: dict[tuple, dict] = {}
    aliases: dict[tuple, set] = {}
    newest: dict[tuple, tuple] = {}
    for record in records:
        if "model" not in record:
            continue
        key, row = _key(record), (record["model"], record["id"])
        if record.get("recreated") and row in newest:
            aliases[key] = aliases[newest[row]]
        names = aliases.setdefault(key, set())
        names.add(key)
        newest[row] = key
        for name in names:
            # A membership is on the line only when it changed, so the latest one is carried forward.
            members = last.get(name, {}).get("members")
            if "members" in record:
                members = record["members"] if (record["change"], record["hash"]) in undone else None
            last[name] = record | {"stamp": name[2], "members": members}
    return last


def _key(record: dict) -> tuple[str, str, str]:
    return record["model"], record["id"], record["stamp"]


def _close_all(affected: list[dict], counts: dict, *, interface: str) -> None:
    from activity.system_activity import with_system_activity

    with (
        replaying(),
        with_system_activity("maintenance.closures.reapply", interface=interface, metadata={"rows": len(affected)}),
    ):
        for record in affected:
            label = record["model"]
            try:
                with transaction.atomic():
                    plan = _plan(record)
                    if not plan:
                        continue
                    _apply(plan)
            except Exception:
                logger.exception("Closing %s %s again after a restore failed", label, record["id"])
                counts["failed"] += 1
                try:
                    with transaction.atomic():
                        _trash(record)
                except Exception:
                    logger.exception("%s %s could not be moved to the trash either", label, record["id"])
                continue
            counts["closed"][label] = counts["closed"].get(label, 0) + 1


@dataclass(frozen=True)
class _Plan:
    """What closing one row again takes."""

    row: object
    closure: Closure
    delete: bool = False
    fields: dict = field(default_factory=dict)
    members: list = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.delete or self.fields or self.members)


def _plan(record: dict) -> _Plan | None:
    """What closes the record's row as it last stood, or ``None`` when the row is not there."""
    closure = _CLOSURES.get(record["model"])
    if closure is None:
        # A plugin or a project that is no longer active; its tables are not served either.
        return None
    row = apps.get_model(record["model"])._base_manager.filter(pk=record["id"]).first()
    if row is None or getattr(row, closure.stamp) != parse_timestamp(record["stamp"]):
        return None
    state = record["state"]
    if state is None and not closure.deletion_closes:
        return _Plan(row, closure, delete=True)
    fields = {}
    for name, how in closure.fields.items():
        closes, value = _closed_value(how, getattr(row, name), state, name)
        if closes:
            fields[name] = value
    members = []
    if closure.members is not None and record["members"] is not None:
        members = list(getattr(row, closure.members.field).exclude(pk__in=record["members"]))
    return _Plan(row, closure, fields=fields, members=members)


def _closed_value(how: str | ClosingValues, current, state: dict | None, name: str) -> tuple[bool, object]:
    """Whether the recorded state had the field closed, or closed further than *current*, and the value it held."""
    if isinstance(how, ClosingValues):
        value = how.values[0] if state is None else state.get(name)
        return value in how.values and current not in how.values, value
    if how in (CLOSES_WHEN_FALSE, CLOSES_WHEN_TRUE):
        closed = how == CLOSES_WHEN_TRUE
        return current is not closed and (state is None or state.get(name) is closed), closed
    if how == CLOSES_WHEN_CLEARED:
        # The key may be absent from a line written before the field was registered.
        return current is not None and (state is None or state.get(name, current) != current), None
    moment = parse_timestamp((state or {}).get(name))
    if moment is None or (current is not None and (how == CLOSES_WHEN_SET or current <= moment)):
        return False, None
    return True, moment


def _apply(plan: _Plan) -> None:
    row, closure = plan.row, plan.closure
    if plan.delete:
        (closure.remove or _delete)(row)
        return
    if plan.fields:
        for name, value in plan.fields.items():
            setattr(row, name, value)
        row.save(update_fields=list(plan.fields))
    if plan.members:
        from activity.audit import record_modify_change, serialize_instance

        before_state = serialize_instance(row)
        getattr(row, closure.members.field).remove(*plan.members)
        digest = {closure.members.key: closure.members.digest(row)}
        record_modify_change(actor=None, obj=row, before_state=before_state, extra_payload=digest)


def _delete(row) -> None:
    row.delete()


def _trash(record: dict) -> None:
    """Put a row that could not be deleted again in the trash, so that nobody reads it and the purge retries it."""
    plan = _plan(record)
    if plan is None:
        return
    dates = [name for name, how in plan.closure.fields.items() if how == CLOSES_WHEN_SET]
    fields = {name: timezone.now() for name in dates if getattr(plan.row, name) is None}
    if plan.delete and fields:
        _apply(_Plan(plan.row, plan.closure, fields=fields))


def _remove_files(records, counts: dict, *, dry_run: bool) -> None:
    """Unlink each deleted row's file that a restore of the files put back without its row."""
    names = set()
    for record in records:
        closure = _CLOSURES.get(record["model"])
        name = record.get("file")
        if closure is None or closure.file_root is None or not name or Path(name).name != name or name in names:
            continue
        names.add(name)
        path = Path(closure.file_root()) / name
        try:
            if not path.is_file() or apps.get_model(record["model"])._base_manager.filter(stored_name=name).exists():
                continue
            if not dry_run:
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


def reapply_all(*, interface: str, dry_run: bool = False) -> dict:
    """Everything a restore undid: accounts erased again first, then the closures. Returns both counts."""
    from maintenance import erasures

    if dry_run:
        erased = {"erased": len(erasures.resurrected()), "scrubbed": 0, "failed": 0}
        return {"erasures": erased, "closures": reapply(interface=interface, dry_run=True)}
    with replaying():
        erased = erasures.reapply()
    return {"erasures": erased, "closures": reapply(interface=interface)}
