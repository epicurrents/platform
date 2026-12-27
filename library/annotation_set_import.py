"""Raters' readings of a dataset, written onto its recordings as coded annotation sets.

The source is a JSON file a person prepares from the readings a published dataset ships::

    {
      "recordings": {
        "eeg1.edf": {
          "rater-a": [{"start": 12, "duration": 30, "codes": {"hed": "Electroencephalographic-seizure"}}],
          "rater-b": []
        }
      }
    }

A recording is named by its original file name and paired with the dataset author's own members only. A set is one of
``annotations.annotation_sets``; an empty list is a rater who read the recording and marked nothing, and a set left out
is one who did not read it. An event is a start and an optional duration in seconds and at least one code, each from a
registered confined vocabulary. The file has no field for text, so none is written: the names of the rows are the
vocabularies' own.

Each set becomes a label and its events, authored by the system user and carrying the set's code. A set already on a
recording is left alone when it is the same and refused when it differs, unless the caller asks for replacement.
A recording that any dataset has released, or that is in a submission pool, is never written to: its codes may be part
of what its release was sized on. A set belongs to its recording, whichever dataset it was imported through.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from annotations.annotation_sets import ANNOTATION_SET_STANDARD, ANNOTATION_SETS


class ImportRefused(Exception):
    """The file cannot be imported. The message names positions, never a recording or a value."""


@dataclass(frozen=True)
class SetEvent:
    """One event of a set, its codes validated: ``(standard, value)`` pairs in a stable order."""

    start: float
    duration: float | None
    codes: tuple[tuple[str, str], ...]


@dataclass
class SetWrite:
    """One set to write on one recording, and the rows of the set it replaces."""

    recording: Any
    set_code: str
    events: list[SetEvent]
    replaced: list = field(default_factory=list)


@dataclass
class ImportPlan:
    """What an import would do.

    ``conflicts`` counts sets that differ from the stored one and were not to be replaced, ``fixed`` the matched
    recordings a release or a pool holds, which are left as they are.
    """

    recordings: int = 0
    matched: int = 0
    unmatched: int = 0
    ambiguous: int = 0
    fixed: int = 0
    members_not_controlled: int = 0
    unchanged: int = 0
    conflicts: int = 0
    past_end: int = 0
    writes: list[SetWrite] = field(default_factory=list)

    def report(self) -> dict:
        """The counts, per set where they differ by set. Nothing in it names a recording."""
        return {
            "recordings": self.recordings,
            "matched": self.matched,
            "unmatched": self.unmatched,
            "ambiguous": self.ambiguous,
            "fixed": self.fixed,
            "members_not_controlled": self.members_not_controlled,
            "sets_written": len(self.writes),
            "sets_replaced": sum(1 for write in self.writes if write.replaced),
            "sets_unchanged": self.unchanged,
            "sets_conflicting": self.conflicts,
            "events_past_end": self.past_end,
            "sets": {
                code: {
                    "recordings": sum(1 for write in self.writes if write.set_code == code),
                    "empty": sum(1 for write in self.writes if write.set_code == code and not write.events),
                    "events": sum(len(write.events) for write in self.writes if write.set_code == code),
                }
                for code in sorted({write.set_code for write in self.writes})
            },
        }


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _load_codes(raw: Any, where: str) -> tuple[tuple[str, str], ...]:
    """The event's codes, validated and in canonical spelling."""
    from annotations.vocabularies import get_vocabulary, validate_code

    if not isinstance(raw, dict) or not raw:
        raise ImportRefused(f"{where}: an event needs at least one code.")
    codes = []
    for standard, value in raw.items():
        if standard == ANNOTATION_SET_STANDARD:
            raise ImportRefused(f"{where}: the set is named by the key the event is listed under, not by a code.")
        vocabulary = get_vocabulary(standard)
        if vocabulary is None or not vocabulary.confined:
            raise ImportRefused(
                f"{where}: a code's standard is not a confined vocabulary registered here; "
                "the plugin that provides it may not be enabled."
            )
        if not isinstance(value, str):
            raise ImportRefused(f"{where}: a code is not text.")
        try:
            codes.append((standard, validate_code(standard, value, _stamped_meta(standard))))
        except ValueError:
            raise ImportRefused(f"{where}: a code is not in its vocabulary.") from None
    return tuple(sorted(codes))


def _stamped_meta(standard: str) -> Any:
    """The ``meta`` a server-side writer stores with a code of *standard*."""
    from annotations.vocabularies import get_vocabulary

    vocabulary = get_vocabulary(standard)
    return vocabulary.write_meta() if vocabulary is not None and vocabulary.write_meta is not None else None


def load_sets(raw: Any) -> dict[str, dict[str, list[SetEvent]]]:
    """The file's sets per recording name, or :class:`ImportRefused` with the first thing wrong with it."""
    if not isinstance(raw, dict) or set(raw) != {"recordings"} or not isinstance(raw["recordings"], dict):
        raise ImportRefused('The file must be an object holding only "recordings", an object keyed by file name.')
    loaded: dict[str, dict[str, list[SetEvent]]] = {}
    for position, (name, sets) in enumerate(raw["recordings"].items(), start=1):
        if not name or not isinstance(sets, dict) or not sets:
            raise ImportRefused(f"Recording {position}: it needs a name and at least one set.")
        loaded[name] = {}
        for set_code, events in sets.items():
            if set_code not in ANNOTATION_SETS:
                raise ImportRefused(f"Recording {position}: a set is not in the {ANNOTATION_SET_STANDARD} vocabulary.")
            if not isinstance(events, list):
                raise ImportRefused(f"Recording {position}, {set_code}: the events must be a list.")
            parsed = []
            for index, event in enumerate(events, start=1):
                where = f"Recording {position}, {set_code}, event {index}"
                if not isinstance(event, dict) or not {"start", "codes"} <= set(event) <= {
                    "start",
                    "duration",
                    "codes",
                }:
                    raise ImportRefused(f"{where}: an event holds a start, codes and an optional duration.")
                duration = event.get("duration")
                if not _number(event["start"]) or (duration is not None and not _number(duration)):
                    raise ImportRefused(f"{where}: the start and the duration must be non-negative numbers.")
                parsed.append(
                    SetEvent(
                        start=float(event["start"]),
                        duration=float(duration) if duration else None,
                        codes=_load_codes(event["codes"], where),
                    )
                )
            if len(set(parsed)) != len(parsed):
                raise ImportRefused(f"Recording {position}, {set_code}: the same event is listed twice.")
            loaded[name][set_code] = sorted(parsed, key=lambda e: (e.start, e.duration or 0.0, e.codes))
    return loaded


def _stored_sets(recording) -> dict[str, tuple[list, list]]:
    """The system user's annotation sets on *recording*: the labels and the events of each, by set."""
    from annotations.models import Event, Label
    from library.release import system_user_id

    stored: dict[str, tuple[list, list]] = {}
    for index, model in enumerate((Label, Event)):
        rows = getattr(recording, f"{model.__name__.lower()}s").filter(
            author_id=system_user_id(), codes__standard=ANNOTATION_SET_STANDARD
        )
        for row in rows.prefetch_related("codes"):
            code = next(code.value for code in row.codes.all() if code.standard == ANNOTATION_SET_STANDARD)
            stored.setdefault(code, ([], []))[index].append(row)
    return stored


def _same(stored: tuple[list, list], events: list[SetEvent]) -> bool:
    """Whether the stored set has its label and exactly *events*."""
    labels, rows = stored
    held = Counter(
        SetEvent(
            start=row.timestamp,
            duration=row.duration,
            codes=tuple(
                sorted((c.standard, c.value) for c in row.codes.all() if c.standard != ANNOTATION_SET_STANDARD)
            ),
        )
        for row in rows
    )
    return len(labels) == 1 and held == Counter(events)


def _end(recording) -> float | None:
    """Where the recording ends on its own clock, the gaps of a discontinuous one included; ``None`` when unknown."""
    meta = recording.recording_metas.first()
    if meta is None:
        return None
    return meta.duration + sum(recording.interruptions.values_list("duration", flat=True))


def plan_import(dataset: Any, sets: dict[str, dict[str, list[SetEvent]]], *, replace: bool = False) -> ImportPlan:
    """Pair the file's recordings with the dataset's members and work out which sets to write.

    A name matching several members is ambiguous and written to none of them. Only the dataset author's own recordings
    are paired: another author's original name is theirs, and a match would disclose it.
    """
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Q

    from library.models import DatasetItem
    from recordings.models import Recording

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    items = DatasetItem.objects.filter(content_type=recording_ct)
    members = [int(pk) for pk in items.filter(dataset=dataset).values_list("object_id", flat=True) if pk.isdigit()]
    # Through any dataset, not only this one: the same recording can be a member of several.
    fixed = set(
        items.filter(object_id__in=[str(pk) for pk in members])
        .filter(Q(release__isnull=False) | ~Q(dataset__submission_profile=""))
        .values_list("object_id", flat=True)
    )
    live = Recording.objects.filter(pk__in=members, deleted_at__isnull=True, status=Recording.Status.READY)
    by_name: dict[str, list] = {}
    for recording in live.filter(author_id=dataset.author_id):
        by_name.setdefault(recording.original_name, []).append(recording)

    plan = ImportPlan(recordings=len(sets))
    plan.members_not_controlled = live.exclude(author_id=dataset.author_id).count()
    for name, by_set in sets.items():
        named = by_name.get(name, [])
        if len(named) != 1:
            plan.ambiguous += bool(named)
            plan.unmatched += not named
            continue
        recording = named[0]
        plan.matched += 1
        if str(recording.pk) in fixed:
            plan.fixed += 1
            continue
        stored = _stored_sets(recording)
        end = _end(recording)
        for set_code, events in by_set.items():
            if end is not None:
                plan.past_end += sum(1 for event in events if event.start + (event.duration or 0.0) > end)
            held = stored.get(set_code)
            if held is not None and _same(held, events):
                plan.unchanged += 1
            elif held is not None and not replace:
                plan.conflicts += 1
            else:
                replaced = [*held[0], *held[1]] if held is not None else []
                plan.writes.append(SetWrite(recording, set_code, events, replaced))
    return plan


def apply_plan(plan: ImportPlan) -> None:
    """Write the plan's sets, row by row so each reaches the audit trail. Call inside a transaction."""
    from django.contrib.contenttypes.models import ContentType

    from annotations.codes import replace_codes
    from annotations.models import Event, Label
    from annotations.vocabularies import get_vocabulary
    from epicurrents.system_user import get_system_user
    from recordings.event_translation import annotation_hash
    from recordings.models import Recording

    author = get_system_user()
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    for write in plan.writes:
        for row in write.replaced:
            row.delete()
        target = {
            "author": author,
            "target_content_type": recording_ct,
            "target_object_id": str(write.recording.pk),
        }
        suffix = f"annotation-set:{write.set_code}"
        set_code = {ANNOTATION_SET_STANDARD: (write.set_code, None)}
        label = Label.objects.create(
            **target,
            object_hash=annotation_hash(write.recording, suffix),
            name=ANNOTATION_SETS[write.set_code],
        )
        replace_codes(label, set_code)
        for index, item in enumerate(write.events):
            standard, value = item.codes[0]
            term_name = get_vocabulary(standard).term_name
            event = Event.objects.create(
                **target,
                object_hash=annotation_hash(write.recording, f"{suffix}:{index}"),
                name=((term_name(value) if term_name else None) or value)[:255],
                timestamp=item.start,
                duration=item.duration,
            )
            replace_codes(
                event, {**{standard: (value, _stamped_meta(standard)) for standard, value in item.codes}, **set_code}
            )
