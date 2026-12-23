"""Django app configuration for the recordings app."""

from django.apps import AppConfig


class RecordingsConfig(AppConfig):
    """Django app configuration for recordings domain."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "recordings"

    def ready(self) -> None:
        """Validate preservation-tier settings + register conversion-hook handlers.

        Settings validation delegates to
        ``recordings.preservation.validate_settings`` so the check is
        testable in isolation. Fails loudly via ``ImproperlyConfigured``
        if ``RECORDINGS_PRESERVE_MODE`` is set to a non-default value
        without a corresponding ``RECORDINGS_ORIGINALS_PATH``.

        The conversion-hook handlers close the Phase 3 ``"failed"``
        preservation gap for converter-bound formats — see
        ``recordings/preservation.py`` for the stash mechanism. The built-in
        sidecar handler is registered the same way and is the worked
        example for plugin authors writing format-specific post_convert
        handlers.
        """
        from activity.derived_state import register_derived_state_digester, register_derived_state_record
        from epicurrents.permissions import register_read_visibility_gate

        # Imported for the @register side effect, as activity.checks is: the
        # event-translation tables are read at `manage.py check`.
        from recordings import checks  # noqa: F401
        from recordings.audit_digests import (
            LEGACY_SIGNAL_INFO_DIGEST_KEY,
            SIGNAL_INFO_DIGEST_KEY,
            compute_legacy_signal_info_digest,
            compute_signal_info_digest,
        )
        from recordings.converters.sidecar import handle_post_convert
        from recordings.deidentification_record import DEIDENTIFICATION_RECORD_KEY
        from recordings.models import Recording
        from recordings.pipelines import (
            register_convert_failed,
            register_post_convert,
            register_pre_convert,
        )
        from recordings.preservation import (
            _on_convert_failed,
            _on_pre_convert,
            validate_settings,
        )

        validate_settings()
        # Patient-side PHI must not persist in audit payloads: the uploaded
        # filename and the processing-error text (paths, traces, quoted header
        # text) are withheld at write time. The live row keeps both for the
        # author-only API surfaces. Withheld rather than masked: a filename is
        # guessable, and a digest of it, keyed or not, is a confirmation for
        # whoever holds the key and a join between rows that share it (0b-05).
        from activity.audit import register_masked_fields

        register_masked_fields("recordings.recording", {"original_name", "processing_error"}, withhold=True)
        # A linked recording's file_path is the operator's own path to the
        # source file, directory and filename included, which in a clinical
        # archive is routinely named after the patient (recordings.linked).
        # Registration is per field, so the path is kept out of every
        # recording's trail; a managed path is a random stored_name the trail
        # gains nothing from. Withheld rather than masked, because a digest of
        # a guessable path is a confirmation oracle. Rollback skips
        # withheld values, so a live row keeps its path; the one restore it
        # cannot complete is of a hard-deleted row, whose managed file every
        # deletion path has already unlinked.
        register_masked_fields("recordings.recording", {"file_path", "pending_scoring"}, withhold=True)
        # Status and ingest time are the pipeline's: a rollback restoring PROCESSING over FAILED would lift the hiding
        # rule for good, and nothing later settles the row (2b-06). Spooled and imported files are rows a creation
        # rollback's cascade would orphan on disk.
        from activity.audit import field_change_guard, register_rollback_delete_barrier, register_rollback_guard

        register_rollback_guard(
            "recordings.recording",
            field_change_guard(
                ("status", "ingested_at"),
                "A recording's processing status is set by its pipeline, never by rollback.",
            ),
        )
        # A recording trashed or purged stays so across a database restore, its restored file included.
        from django.conf import settings

        from maintenance import closures
        from recordings.linked import remove_recording

        closures.register_closure(
            "recordings.recording",
            fields={"deleted_at": closures.CLOSES_WHEN_SET},
            remove=remove_recording,
            file_root=lambda: settings.RECORDINGS_UPLOAD_PATH,
        )
        register_rollback_delete_barrier("recordings.importjobfile")
        register_rollback_delete_barrier("recordings.submissionfile")
        # The bulk-import rows carry the same class of data under different
        # names. `relative_path` is the source filename inside the import tree —
        # `original_name` before a Recording exists — and `source_path` is the
        # operator-supplied directory it came from, which in practice is named
        # after whatever the export was of. `error` is `processing_error`'s
        # counterpart. All three land in the change log on the status write that
        # follows each file, so withholding them is what keeps a bulk import
        # from writing to the permanent trail what a single upload does not
        # (6c-09).
        register_masked_fields("recordings.importjob", {"source_path"}, withhold=True)
        register_masked_fields("recordings.importjobfile", {"relative_path", "error"}, withhold=True)
        # A submission file's declared hash becomes Recording.file_hash at ingest,
        # its size is the recording's size and its sidecar is what the recording's
        # labels are written from, so any of them in the permanent trail joins a
        # recording back to the ledger and its contributor. The live row is deleted
        # once ingested; the trail must not keep what the row gives up. They are
        # withheld rather than masked: the recording's own trail rows carry the
        # hash and the size in the clear, and a mask is a digest recomputable from
        # them. `error` may quote paths, so it is withheld as well.
        # `not_before` is set once for a whole batch of files the server accepts,
        # so in the trail it would group those rows across ledgers and state the
        # deployment's backup horizon; it is withheld with the rest.
        register_masked_fields(
            "recordings.submissionfile",
            {"file_hash", "file_size", "sidecar", "sidecar_hash", "not_before", "error"},
            withhold=True,
        )
        # A channel's labels as the file gave them are what ingest de-identifies
        # away from the stored file and hides from every reader but the author.
        # The rows are bulk-created, so ingest writes no trail of them, but a
        # purge or an erasure deletes them one by one inside an audited scope,
        # and each DELETE row would otherwise keep the values for good (6c-04).
        register_masked_fields(
            "recordings.signalinfo",
            {
                "source_label",
                "source_transducer_type",
                "source_prefiltering",
                "source_physical_unit",
                "source_index",
            },
            withhold=True,
        )
        # Art. 15: a ledger is the contributor's own activity record. It carries
        # the pool and the count; the sidecars and hashes are gone with the
        # file rows, so nothing of another subject is in it.
        from user.export import register_export_relation

        register_export_relation(
            "recordings.submissionledger",
            "contributor",
            fields=("ingested_count", "created_at"),
        )
        # The read-visibility gate is what makes FAILED / trashed hiding hold
        # on surfaces that resolve recordings through the generic permission
        # resolver rather than the recordings API — see recordings/permissions.py.
        from recordings.permissions import recording_hidden_from_reader

        register_read_visibility_gate("recordings.recording", recording_hidden_from_reader)
        register_pre_convert(_on_pre_convert)
        register_convert_failed(_on_convert_failed)
        register_post_convert(handle_post_convert)
        register_derived_state_digester(
            target_model=Recording,
            key=SIGNAL_INFO_DIGEST_KEY,
            digester=compute_signal_info_digest,
        )
        register_derived_state_digester(
            target_model=Recording,
            key=LEGACY_SIGNAL_INFO_DIGEST_KEY,
            digester=compute_legacy_signal_info_digest,
        )
        # The de-identification record on the same row is documentary — it holds
        # the settings in force at ingest, which nothing can recompute — so the
        # verifier is told to count it as sealed rather than unknown.
        register_derived_state_record(target_model=Recording, key=DEIDENTIFICATION_RECORD_KEY)
        # Deleting a submission row, by whichever path, takes its spooled bytes with it; the
        # hourly spool sweep covers bytes a crash left without a row. See recordings/submissions.py.
        from django.db.models.signals import pre_delete

        from recordings.models import SubmissionFile
        from recordings.submissions import unlink_spooled_bytes

        pre_delete.connect(
            unlink_spooled_bytes, sender=SubmissionFile, dispatch_uid="recordings.submissionfile.unlink_spooled_bytes"
        )
