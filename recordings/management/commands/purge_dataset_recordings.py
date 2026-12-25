"""Purge pooled recordings by the hash of the bytes they were submitted as.

The withdrawal path for a submission pool: a contributor asks for a recording to go, naming it by
the SHA-256 of the file it submitted, and the operator runs this command with those hashes. For each
hash it finds the matching pooled recordings (``Recording.file_hash``, the digest of the upload as
received), unlinks each file, deletes each row so the audit signal records the
deletion, and reports per hash whether it was ``purged`` or ``not found``. That report, handed back
to the contributor, is the only confirmation of withdrawal the platform gives and its only answer to
whether a hash exists; no endpoint answers that question to any role. It is also the dataset's
Art. 17 path, since a pool's recordings belong to no platform user and account erasure never
reaches them.

A file still in a pool's spool, waiting for the pooling delay or for the pool's contributors, is
matched by the same hash (``SubmissionFile.file_hash``) and purged the same way, so a withdrawal
works whenever it arrives; the report does not say which stage a file was at. Spool rows are
deleted first, under the row lock the pooled ingest takes before it creates a recording, so a
withdrawal racing an ingest run either removes the file before it becomes a recording or finds the
recording it became.

Scope is pooled recordings only: recordings the system user owns, which only the pooled ingest
creates, that are members of a dataset configured as a submission pool, trashed ones included. A
centre's withdrawal therefore cannot remove a platform user's own recording that happens to share
the bytes, whatever dataset it was placed in, gated or not; a match outside the scope is reported as
not found. The originals preservation volume is never touched, as nowhere in the platform reads it
back; a release-gated deployment refuses to configure one.

Audited as ``recordings.purge_dataset`` with counts in the metadata; each deletion is recorded under
it.

Usage::

    python manage.py purge_dataset_recordings <sha256> [<sha256> ...]
    python manage.py purge_dataset_recordings --hashes-file withdrawal.txt --dry-run
    python manage.py purge_dataset_recordings --dataset <dataset-hash> <sha256> --format json
"""

from __future__ import annotations

import json
from pathlib import Path

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.permissions import is_integer_key
from library.models import Dataset, DatasetItem
from recordings.linked import unlink_recording_file
from recordings.models import Recording, SubmissionFile

STATUS_PURGED = "purged"
STATUS_NOT_FOUND = "not found"
STATUS_INVALID = "invalid"
STATUS_ERROR = "error"

_HEX = set("0123456789abcdef")


def _normalise(value: str) -> str | None:
    """A lower-case 64-character hex digest, or None when the value is not one."""
    candidate = value.strip().lower()
    if len(candidate) != 64 or any(c not in _HEX for c in candidate):
        return None
    return candidate


def _member_pks(dataset: Dataset | None) -> set[int]:
    """Primary keys of the system-authored recordings that are members of a submission pool, or of *dataset*."""
    from library.release import system_user_id

    system_id = system_user_id()
    if system_id is None:
        return set()
    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    items = DatasetItem.objects.filter(content_type=recording_ct).exclude(dataset__submission_profile="")
    if dataset is not None:
        items = items.filter(dataset=dataset)
    pks = {int(pk) for pk in items.values_list("object_id", flat=True) if is_integer_key(pk)}
    return set(Recording.objects.filter(pk__in=pks, author_id=system_id).values_list("pk", flat=True))


class Command(BaseCommand):
    """Purge pooled recordings by submitted-file hash and report per hash."""

    help = "Purge pooled recordings by the SHA-256 of the submitted file"

    def add_arguments(self, parser):
        parser.add_argument("hashes", nargs="*", help="SHA-256 digests of the submitted files")
        parser.add_argument("--hashes-file", help="File with one digest per line; blank lines ignored")
        parser.add_argument("--dataset", help="Restrict to members of this dataset (hash or primary key)")
        parser.add_argument("--dry-run", action="store_true", help="Report matches without deleting anything")
        parser.add_argument("--format", choices=("text", "json"), default="text")

    def handle(self, *args, **options):
        submitted = list(options["hashes"])
        if options.get("hashes_file"):
            path = Path(options["hashes_file"])
            if not path.is_file():
                raise CommandError(f"No such file: {path}")
            submitted += [line for line in path.read_text().splitlines() if line.strip()]
        if not submitted:
            raise CommandError("Give at least one hash, or --hashes-file")

        dataset = None
        if options.get("dataset"):
            from library.management.commands.release_dataset import _resolve_dataset

            dataset = _resolve_dataset(options["dataset"])
            if not dataset.submission_profile:
                raise CommandError(f"Dataset {dataset.object_hash} is not a submission pool")

        scope = _member_pks(dataset)
        self._dataset = dataset
        rows: list[dict] = []
        if options["dry_run"]:
            for value in submitted:
                rows.append(self._examine(value, scope))
        else:
            with with_system_activity(
                "recordings.purge_dataset",
                interface=Activity.Interface.COMMAND,
                target=dataset,
                metadata={"submitted_count": len(submitted)},
            ):
                for value in submitted:
                    rows.append(self._purge(value))

        counts: dict[str, int] = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        if options["format"] == "json":
            self.stdout.write(json.dumps({"dry_run": options["dry_run"], "counts": counts, "hashes": rows}, indent=2))
        else:
            for row in rows:
                suffix = f" ({row['count']})" if row.get("count", 0) > 1 else ""
                self.stdout.write(f"{row['status']:<10} {row['hash']}{suffix}")
            summary = ", ".join(f"{status}: {n}" for status, n in sorted(counts.items()))
            self.stdout.write(("Dry run. " if options["dry_run"] else "") + summary)
        if counts.get(STATUS_ERROR):
            raise CommandError(f"{counts[STATUS_ERROR]} hash(es) could not be purged; see above")

    @staticmethod
    def _matches(digest: str, scope: set[int]) -> list[Recording]:
        return list(Recording.objects.filter(file_hash__iexact=digest, pk__in=scope).order_by("pk"))

    def _spooled(self, digest: str):
        """Spool rows of submission pools (or of the given dataset) submitted as *digest*."""
        rows = SubmissionFile.objects.filter(file_hash__iexact=digest).exclude(ledger__dataset__submission_profile="")
        if self._dataset is not None:
            rows = rows.filter(ledger__dataset=self._dataset)
        return rows

    def _examine(self, value: str, scope: set[int]) -> dict:
        digest = _normalise(value)
        if digest is None:
            return {"hash": value.strip(), "status": STATUS_INVALID, "count": 0}
        count = len(self._matches(digest, scope)) + self._spooled(digest).count()
        status = STATUS_PURGED if count else STATUS_NOT_FOUND
        return {"hash": digest, "status": status, "count": count}

    def _purge_spooled(self, digest: str) -> tuple[int, int]:
        """Unlink and delete the spool rows matching *digest*; returns (found, purged)."""
        found = purged = 0
        with transaction.atomic():
            for item in self._spooled(digest).select_for_update().order_by("pk"):
                found += 1
                try:
                    Path(item.file_path).unlink(missing_ok=True)
                except OSError as exc:
                    self.stderr.write(f"Could not unlink spooled submission {item.pk}: {exc}")
                    continue
                item.delete()
                purged += 1
        return found, purged

    def _purge(self, value: str) -> dict:
        digest = _normalise(value)
        if digest is None:
            return {"hash": value.strip(), "status": STATUS_INVALID, "count": 0}
        # The spool first: its lock is what an ingest run holding this file waits behind or finds gone. The
        # membership is read after it, so a recording an ingest run committed meanwhile is in scope.
        spooled_found, spooled_purged = self._purge_spooled(digest)
        matches = self._matches(digest, _member_pks(self._dataset))
        if not matches and not spooled_found:
            return {"hash": digest, "status": STATUS_NOT_FOUND, "count": 0}
        purged = spooled_purged
        for recording in matches:
            try:
                # A linked recording's file is the operator's and stays; withdrawing it removes the rows.
                if recording.file_path:
                    unlink_recording_file(recording, missing_ok=True)
            except OSError as exc:
                # The row stays so the next run can retry: deleting it now would
                # leave the file on disk with nothing remembering it.
                self.stderr.write(f"Could not unlink the file of recording {recording.pk}: {exc}")
                continue
            recording.delete()
            purged += 1
        if purged < len(matches) + spooled_found:
            return {"hash": digest, "status": STATUS_ERROR, "count": purged}
        return {"hash": digest, "status": STATUS_PURGED, "count": purged}
