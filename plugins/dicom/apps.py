"""PluginConfig for the *dicom* plugin.

Registers the app and wires up extension points once Django is ready. The
app ``label`` stays ``dicom`` (unchanged from when DICOM was a project), so no
database table or migration-history rename is needed by the plugin migration —
only the Python module ``name`` moved from ``projects.dicom`` to
``plugins.dicom``.
"""

from epicurrents.plugins import PluginConfig


class DicomConfig(PluginConfig):
    # Required on every concrete plugin config: the PluginConfig import above
    # makes this module ambiguous to Django's app-config auto-detection, and
    # without an explicit default Django silently falls back to the bare
    # AppConfig — ready() never runs. See epicurrents/plugins.py.
    default = True
    default_auto_field = "django.db.models.BigAutoField"
    name = "plugins.dicom"
    label = "dicom"
    requires_platform = ">=0.4,<0.5"

    # DICOM composes with any active project; it depends only on core apps that
    # are always loaded (recordings' access model, activity's audit trail), so
    # no plugin-to-plugin requirement is declared.
    requires: list[str] = []

    def ready(self):
        """Wire the plugin's extension points.

        - The ``DICOM_UID_KEY`` system check (``checks.py``).
        - File-unlink ``pre_delete`` receiver, so every hard-delete path
          (purge, study delete, account-erasure cascade) cleans the
          filesystem.
        - ``can_read_via_attachment`` read-permission extension, so a study
          attached to a recording inherits the recording's read access.
        - Audit masking for patient demographics: the patient is not a
          platform ``User``, so the subject-erasure registry cannot key on
          them — write-time masking is the only lever that keeps their
          identity out of the permanent audit trail, whether or not the
          study passed the header pass at ingest. The as-uploaded digest is
          withheld outright.
        """
        import plugins.dicom.checks
        import plugins.dicom.signals  # noqa: F401
        from activity.audit import register_masked_fields
        from epicurrents.permissions import register_annotate_permission_extension, register_read_permission_extension
        from plugins.dicom.permissions import (
            attachment_read_candidate_ids,
            can_annotate_via_attachment,
            can_read_via_attachment,
            read_via_attachment_batch,
        )

        register_read_permission_extension(
            can_read_via_attachment, candidate_ids=attachment_read_candidate_ids, batch=read_via_attachment_batch
        )
        register_annotate_permission_extension(can_annotate_via_attachment)

        # A trashed study is readable by no grant of any kind, as a trashed recording or media file is.
        from epicurrents.permissions import register_read_visibility_gate
        from plugins.dicom.permissions import study_hidden_from_reader

        register_read_visibility_gate("dicom.dicomstudy", study_hidden_from_reader)

        # A study stored without the header pass holds the patient details a de-identifying grant exists to
        # withhold, and no pipeline applies to DICOM bytes, so any grant carrying apply_middleware conveys nothing
        # of it, however the grant is reached: a dataset, an attachment or a direct row.
        from epicurrents.permissions import register_terms_refusal

        register_terms_refusal("dicom.dicomstudy", lambda study: study.deidentification_version is None)
        # The refusal reads the study's aggregate, so a rollback may not put an older one back over a raw file that
        # joined since (5d-02), nor change what an instance says about its own file. An instance owns its file, which
        # a creation rollback's cascade would orphan.
        from activity.audit import field_change_guard, register_rollback_delete_barrier, register_rollback_guard

        register_rollback_guard(
            "dicom.dicomstudy",
            field_change_guard(
                ("deidentification_version",),
                "A study's de-identification state follows its files and is never set by rollback.",
            ),
        )
        # Attaching a study gives it to the recording's readers, so no rollback undoes a detach.
        from media.rollback_guards import refuse_reattachment

        register_rollback_guard("dicom.dicomstudy", refuse_reattachment)
        register_rollback_guard(
            "dicom.dicominstance",
            field_change_guard(
                ("deidentification_version", "status", "file_hash", "source_hash", "stored_name"),
                "An instance's file state is set at ingest, never by rollback.",
            ),
        )
        register_rollback_delete_barrier("dicom.dicominstance")

        # A study can be a dataset, collection or tag member, listed by its hash. The release gate has no gate for
        # studies, so a release-gated dataset takes none; under a de-identifying dataset grant a study stored
        # without the pass is left out of the listing, as the terms refusal above leaves it out of every read. The
        # row names the pass applied to the stored files, as the attachments listing does: what was done, which a
        # client marks a study stored as uploaded by, and no assurance about a study the pass did run on.
        from epicurrents.attachments import PASS_NONE
        from library.item_types import ItemType, register_item_type

        def _study_pass(study) -> str:
            return "dicom-header" if study.deidentification_version is not None else PASS_NONE

        register_item_type(
            ItemType(
                object_type="dicomstudy",
                model_label="dicom.dicomstudy",
                hash_field="content_hash",
                display_name=_study_label,
                live=lambda qs: qs.filter(deleted_at__isnull=True),
                normalise_hash=lambda value: value.strip().lower(),
                serves_share_tokens=False,
                withheld_under_middleware=lambda qs: qs.filter(deidentification_version__isnull=True),
                platform_pass=_study_pass,
            )
        )

        # An attached study is listed with every other attachment of a recording. Its header pass is defence in
        # depth, recorded as what was done; the submitter answers for the study. The study endpoints authenticate
        # by session only, so a share-token reader is not listed a study it could not open.
        from epicurrents.attachments import AttachmentType, register_attachment_type

        register_attachment_type(
            AttachmentType(
                key="dicomstudy",
                model_label="dicom.dicomstudy",
                describe=_describe_study,
                platform_pass=_study_pass,
                live=lambda qs: qs.filter(deleted_at__isnull=True),
                serves_share_tokens=False,
            )
        )

        # Header-derived values stay out of the permanent trail, which neither
        # the purge nor an erasure reaches. Withheld, not masked: demographics
        # are guessable, and a digest of a birth date is recovered by trying
        # every date (0b-05). With de-identification off the dates, times and
        # UIDs are the source's own, and the descriptions are kept by the pass
        # even when it is on (5d-05); the UIDs are withheld either way, since
        # the replacements are pseudonyms of the source UIDs.
        register_masked_fields(
            "dicom.dicomstudy",
            {
                "patient_name",
                "patient_id",
                "patient_birth_date",
                "patient_sex",
                "patient_age",
                "accession_number",
                "study_instance_uid",
                "study_date",
                "study_time",
                "study_description",
            },
            withhold=True,
        )
        register_masked_fields(
            "dicom.dicomseries",
            {"series_instance_uid", "series_description", "series_date"},
            withhold=True,
        )
        register_masked_fields(
            "dicom.dicominstance",
            {"sop_instance_uid", "frame_of_reference_uid"},
            withhold=True,
        )

        # The as-uploaded digest links a stored file to the original held by
        # whoever acquired it; a masking digest of it could be recomputed from
        # that original, so it is withheld.
        register_masked_fields("dicom.dicominstance", {"source_hash"}, withhold=True)

        # A study trashed or purged stays so across a database restore; deleting an instance unlinks its file.
        from django.conf import settings

        from maintenance import closures

        closures.register_closure("dicom.dicomstudy", fields={"deleted_at": closures.CLOSES_WHEN_SET})
        closures.register_closure("dicom.dicominstance", file_root=lambda: settings.DICOM_UPLOAD_PATH)
        closures.register_nothing_to_close(
            "dicom.dicomseries", reason="Deleted only with its study, whose own closure deletes it again."
        )

        # Account erasure lists a DICOM author's preserved originals for the
        # operator. A file the pass refused, or whose instance was purged, has
        # no row; its manifest names the author_id, and the listing ends with a
        # line telling the operator to search the manifests for it.
        from recordings.preservation import register_plugin_originals

        register_plugin_originals("dicom", _preserved_original_keys)

        # Subject-access export. AGENTS.md's rule says projects *and plugins*
        # register their own; the plugin half was missed when the rule landed, and
        # manage.py check refuses to boot a dicom deployment until it is here.
        from user.export import register_export_relation

        register_export_relation(
            "dicom.dicomstudy",
            "author",
            fields=("created_at",),
            title="DICOM studies you imported",
        )


def _study_label(study) -> str:
    """The label a study is listed under to every reader: its description, else a prefix of its public hash."""
    return study.study_description or study.content_hash[:8].upper()


def _describe_study(study) -> dict:
    """The public hash, grantee-visible name and opening details of an attached study.

    Named by its description, the label every reader of the study is shown; the patient fields are never part of it,
    since a study stored as uploaded still carries them.
    """
    return {
        "hash": study.content_hash,
        "name": _study_label(study),
        "details": {"modalities": study.modalities},
    }


def _preserved_original_keys(user) -> list[str]:
    """The originals-volume entries ``erase_user`` prints for *user*'s DICOM uploads, under ``plugins/dicom/``.

    The stored-name prefix of each rewritten file that still has an instance row, then one line for what no row
    leads to: an original preserved for a file the pass refused, or for an instance since purged, is tied to its
    uploader only by ``author_id`` in its ``manifest.json``. The platform never reads the volume, so that line
    tells the operator what to search the manifests for.
    """
    from plugins.dicom.models import DicomInstance

    names = DicomInstance.objects.filter(
        series__study__author=user, deidentification_version__isnull=False
    ).values_list("stored_name", flat=True)
    manifests = (
        f'*/manifest.json  (also search every manifest here for "author_id": {user.pk}: originals of files the '
        "de-identification pass refused, or whose study has since been purged, are named by no row)"
    )
    return [*(name.split(".", 1)[0] for name in names), manifests]
