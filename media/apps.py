"""Django app configuration for the media app."""

from pathlib import Path

from django.apps import AppConfig


class MediaConfig(AppConfig):
    """Django app configuration for the non-signal media domain."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "media"

    def ready(self):
        """Register the attachment read-permission extension.

        Attached media inherits the read access of its parent object, so a
        grantee who can read a recording can also read media attached to it.
        """
        from epicurrents.permissions import (
            register_annotate_permission_extension,
            register_federated_media_model,
            register_read_permission_extension,
            register_read_visibility_gate,
        )
        from media.permissions import (
            attachment_read_candidate_ids,
            can_annotate_via_attachment,
            can_read_via_attachment,
            media_hidden_from_reader,
            read_via_attachment_batch,
        )

        # A trashed file is readable by no grant of any kind; superusers reach it through the resolver's fast path.
        register_read_visibility_gate("media.mediafile", media_hidden_from_reader)
        register_read_permission_extension(
            can_read_via_attachment, candidate_ids=attachment_read_candidate_ids, batch=read_via_attachment_batch
        )
        register_annotate_permission_extension(can_annotate_via_attachment)
        # No pass applies to a media file, so a peer gets one only where a grant says include_media.
        register_federated_media_model("media.mediafile")

        # Attached media is listed with every other attachment of a recording. The platform applies no pass to
        # media content: what a file shows is its submitter's to answer for.
        from epicurrents.attachments import PASS_NONE, AttachmentType, register_attachment_type
        from media.attachments import describe_media

        register_attachment_type(
            AttachmentType(
                key="mediafile",
                model_label="media.mediafile",
                describe=describe_media,
                platform_pass=lambda _media: PASS_NONE,
                live=lambda qs: qs.filter(deleted_at__isnull=True),
            )
        )

        # The uploaded filename is author-private and can embed subject
        # identifiers; withhold it from audit payloads at write time.
        from activity.audit import register_masked_fields, register_rollback_guard
        from media.rollback_guards import refuse_reattachment

        register_rollback_guard("media.mediafile", refuse_reattachment)
        register_masked_fields("media.mediafile", {"original_name"}, withhold=True)

        # A file trashed or purged stays so across a database restore, its restored bytes included.
        from django.conf import settings

        from maintenance import closures

        closures.register_closure(
            "media.mediafile",
            fields={"deleted_at": closures.CLOSES_WHEN_SET},
            remove=_remove_media,
            file_root=lambda: settings.MEDIA_UPLOAD_PATH,
        )


def _remove_media(media) -> None:
    """Delete a media file's bytes, then its row; a failed unlink raises and keeps the row."""
    Path(media.file_path).unlink(missing_ok=True)
    media.delete()
