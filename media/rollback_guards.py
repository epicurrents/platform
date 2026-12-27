"""The rollback guard for attachments: no rollback attaches one to a recording, since attaching it is sharing it."""

from activity.audit import rollback_changed_fields, rollback_target_state

_PARENT_FIELDS = ("attachment_content_type_id", "attachment_object_id")


def refuse_reattachment(change, existing_obj) -> str | None:
    """Refuse a rollback that would attach a media file or DICOM study to a parent it does not have now.

    Attaching asks for more than write on the attachment, and a rollback asks for write alone, so a write grantee could
    undo the owner's detach. A guard is not told who asks, so it refuses everyone; a rollback that detaches is allowed.
    """
    if not rollback_changed_fields(change, existing_obj, _PARENT_FIELDS):
        return None
    if not (rollback_target_state(change, existing_obj) or {}).get("attachment_object_id"):
        return None
    return "A rollback does not attach anything to a recording, since that shares it with the recording's readers."
