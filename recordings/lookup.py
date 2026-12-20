"""Finding a recording by its public hash, and deciding whether it is hidden from a caller.

Every route that names a recording goes through here. A recording is addressed by its 32-character hash, the stem of
``stored_name``, and never by primary key on a public route: a key is sequential, so answers to it gave away how many
recordings exist, in what order, and which failed (6a-01, 2c-07). The lookup is :func:`find_recording`;
:func:`recording_hidden_from` is the one hiding predicate; :func:`resolve_recording` puts the two together and answers
a hidden recording with the same 404 as a missing one, so no answer confirms a hash the caller may not see.

A recording is hidden from a caller when it is FAILED and the caller is neither its author nor a superuser, or when it
is an unreleased member of a release-gated dataset the caller does not manage (``library.release``). Both rules also
run inside the permission resolver as read-visibility gates; the resolver's denial reads as 403, and a 403 confirms
that the hash exists. The write routes ask the same predicate, since ``can_write_object`` consults no gate.

The code-health pass of the December 2026 review counted about 22 inline copies of the lookup and four hiding
predicates with three answers (404, 422, 403); this module replaces them.
"""

from __future__ import annotations

from typing import Any

from ninja.errors import HttpError

from recordings.models import Recording

HASH_LENGTH = 32


def normalise_recording_hash(value: Any) -> str | None:
    """*value* as a recording hash (upper-case, 32 alphanumeric characters), or ``None`` when it is not one."""
    normalised = str(value or "").strip().upper()
    if len(normalised) != HASH_LENGTH or not normalised.isalnum():
        return None
    return normalised


def find_recording(value: Any, *, queryset=None) -> Recording | None:
    """The live recording whose hash is *value*, or ``None``; *queryset* narrows the candidates.

    A recording is found by its stored name's stem, newest first; a stored name without an extension is matched whole.
    Trashed recordings are never found. A value that is not a hash finds nothing, a primary key included.
    """
    normalised = normalise_recording_hash(value)
    if normalised is None:
        return None
    candidates = (Recording.objects.all() if queryset is None else queryset).filter(deleted_at__isnull=True)
    recording = candidates.filter(stored_name__startswith=f"{normalised}.").order_by("-created_at").first()
    if recording is None:
        recording = candidates.filter(stored_name=normalised).order_by("-created_at").first()
    return recording


def failed_hidden_from(recording: Recording, user: Any, fed: Any = None) -> bool:
    """True when *recording* is FAILED and the caller is not its author or a superuser.

    A peer (*fed* set) and an anonymous caller never see a FAILED recording.
    """
    if recording.status != Recording.Status.FAILED:
        return False
    if fed is not None:
        return True
    if user is None or not getattr(user, "is_authenticated", False):
        return True
    if getattr(user, "is_superuser", False):
        return False
    return recording.author_id != user.pk


def recording_hidden_from(recording: Recording, user: Any, fed: Any = None, share_token: str | None = None) -> bool:
    """True when *recording* must answer 404 to this caller: FAILED-hidden, or a gated member it may not see.

    The second rule is the release gate in ``library.release``: an unreleased member of a release-gated dataset is
    hidden from everyone but the dataset's managers and the recording's author, and any member is hidden from a
    request carrying a share token.
    """
    if failed_hidden_from(recording, user, fed):
        return True
    if user is not None and getattr(user, "is_superuser", False):
        return False
    from library.release import member_hidden_from_reader

    return member_hidden_from_reader(user, recording, share_token)


def resolve_recording(
    value: Any,
    user: Any,
    *,
    fed: Any = None,
    share_token: str | None = None,
    queryset=None,
    invalid_status: int = 400,
) -> Recording:
    """The live recording whose hash is *value*, unless it is hidden from the caller; raise otherwise.

    A value that is not a hash answers *invalid_status* (400, or 404 where a route answers every unusable identifier
    alike). A missing, trashed or hidden recording answers the same 404.
    """
    if normalise_recording_hash(value) is None:
        if invalid_status == 404:
            raise HttpError(404, "Recording not found")
        raise HttpError(invalid_status, "Invalid recording hash. Use 32 alphanumeric characters.")
    recording = find_recording(value, queryset=queryset)
    if recording is None or recording_hidden_from(recording, user, fed, share_token):
        raise HttpError(404, "Recording not found")
    return recording
