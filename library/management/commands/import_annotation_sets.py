"""Import raters' annotation sets onto the recordings of a dataset.

Reads the JSON file ``library.annotation_set_import`` describes and writes each set as a label and its events, authored
by the system user and told apart by their ``epicurrents.annotation_set`` code. A run that finds the same set already
there leaves it; one that finds a different set writes nothing at all unless ``--replace`` is given.

Audited as ``library.dataset.annotation_sets.import`` against the dataset with the counts in the metadata. Output is
counts and positions in the file; it never names a recording.

Usage::

    python manage.py import_annotation_sets <dataset-hash> sets.json --dry-run
    python manage.py import_annotation_sets <dataset-hash> sets.json
    python manage.py import_annotation_sets <dataset-hash> sets.json --replace
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from activity.models import Activity
from activity.system_activity import with_system_activity
from library.annotation_set_import import ImportRefused, apply_plan, load_sets, plan_import
from library.models import Dataset
from library.pools import is_pool
from library.release import resolve_dataset


def _unique_keys(pairs):
    """Refuse a repeated key, which JSON otherwise resolves by dropping all but the last."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ImportRefused("The file names the same recording, set or field twice in one object.")
    return result


class Command(BaseCommand):
    """Write raters' readings onto a dataset's recordings as coded annotation sets."""

    help = "Import raters' annotation sets onto the recordings of a dataset"

    def add_arguments(self, parser):
        parser.add_argument("dataset", help="Dataset hash or primary key")
        parser.add_argument("file", help="The JSON file holding the sets")
        parser.add_argument("--replace", action="store_true", help="Replace a stored set that differs from the file's")
        parser.add_argument("--dry-run", action="store_true", help="Report what would be written and write nothing")
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def handle(self, *args, **options):
        dataset = resolve_dataset(options["dataset"])
        if dataset is None:
            raise CommandError(f"No active dataset matches {options['dataset']!r}")
        if is_pool(dataset):
            raise CommandError(
                f"Dataset {dataset.object_hash} is a submission pool; its annotations arrive with submissions"
            )
        try:
            sets = load_sets(
                json.loads(Path(options["file"]).read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
            )
        except OSError as exc:
            raise CommandError(f"Cannot read the file: {exc.strerror}") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CommandError("The file is not UTF-8 JSON") from exc
        except ImportRefused as exc:
            raise CommandError(str(exc)) from exc

        plan = plan_import(dataset, sets, replace=options["replace"])
        if options["dry_run"]:
            self._emit(dataset, plan.report(), options["format"], dry_run=True)
            return
        self._refuse_conflicts(plan)
        with (
            with_system_activity(
                "library.dataset.annotation_sets.import", interface=Activity.Interface.COMMAND, target=dataset
            ) as activity,
            transaction.atomic(),
        ):
            # Planned again under the lock, so two runs cannot both find a set missing and write it.
            locked = Dataset.objects.select_for_update().get(pk=dataset.pk)
            plan = plan_import(locked, sets, replace=options["replace"])
            self._refuse_conflicts(plan)
            apply_plan(plan)
            if activity is not None:
                activity.metadata = plan.report()
                activity.save(update_fields=["metadata"])
        self._emit(dataset, plan.report(), options["format"], dry_run=False)

    @staticmethod
    def _refuse_conflicts(plan):
        if plan.conflicts:
            raise CommandError(
                f"{plan.conflicts} stored sets differ from the file's; nothing was written. "
                "Use --replace to replace them."
            )

    def _emit(self, dataset, report: dict, fmt: str, *, dry_run: bool) -> None:
        if fmt == "json":
            self.stdout.write(json.dumps({"dataset": dataset.object_hash, **report, "dry_run": dry_run}, indent=2))
            return
        verb = "Would write" if dry_run else "Wrote"
        self.stdout.write(
            f"{verb} {report['sets_written']} annotation sets on dataset {dataset.object_hash}, "
            f"{report['sets_replaced']} of them replacing a stored one; {report['sets_unchanged']} already there"
        )
        self.stdout.write(
            f"  recordings in the file: {report['recordings']}, matched {report['matched']}, "
            f"unmatched {report['unmatched']}, ambiguous {report['ambiguous']}, "
            f"in a release or a pool and left as they are {report['fixed']}"
        )
        for code, counts in report["sets"].items():
            self.stdout.write(
                f"  {code}: {counts['events']} events on {counts['recordings']} recordings, {counts['empty']} of them empty"
            )
        if report["sets_conflicting"]:
            self.stdout.write(f"  stored sets that differ and need --replace: {report['sets_conflicting']}")
        if report["members_not_controlled"]:
            self.stdout.write(f"  recording members by another author, not paired: {report['members_not_controlled']}")
        if report["events_past_end"]:
            self.stdout.write(f"  events running past the end of their recording: {report['events_past_end']}")
