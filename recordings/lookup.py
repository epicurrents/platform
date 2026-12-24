"""Finding a recording by its public hash, and deciding whether it is hidden from a caller.

⚠️ LOAD-BEARING: the hiding rule for every route that names a recording, writes included. A lookup or predicate that
lets a hidden recording through serves a FAILED upload or an unreleased gated member to someone who may not see it,
with no test failing elsewhere. Contract test: recordings/tests/test_one_resolver.py. See
docs/agent-rules/load-bearing-files.md before editing.

Every route that names a recording goes through here. A recording is addressed by its 32-character hash, the stem of
``stored_name``, and never by primary key on a public route: a key is sequential, so answers to it gave away how many
recordings exist, in what order, and which failed (6a-01, 2c-07). The lookup is :func:`find_recording`;
:func:`recording_hidden_from` is the one hiding predicate; :func:`resolve_recording` puts the two together and answers
a hidden recording with the same 404 as a missing one. :func:`find_recordings` is the batch lookup.

A hidden recording answers as a missing one. A visible recording the caller holds no grant on answers 403 where a
missing one answers 404 or 400, on read and write routes alike and when attaching media; hashes are random, so that
confirms only a hash the caller already holds.

A recording is hidden from a caller when it is FAILED and the caller is neither its author nor a superuser, or when it
is an unreleased member of a release-gated dataset the caller does not manage (``library.release``). Both rules also
run inside the permission resolver as read-visibility gates; the resolver's denial reads as 403, and a 403 confirms
that the hash exists. The write routes ask the same predicate, since ``can_write_object`` consults no gate.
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


def find_recordings(values: Any, *, queryset=None) -> dict[str, Recording]:
    """The live recordings whose hashes are among *values*, by hash; the batch form of :func:`find_recording`.

    Values that are not hashes are dropped. Where two live recordings share a hash the newest answers, as it does for
    one. One query, a prefix match per hash, so it uses the index on ``stored_name``.
    """
    from django.db.models import Q

    wanted = {normalised for value in values if (normalised := normalise_recording_hash(value)) is not None}
    if not wanted:
        return {}
    names = Q(stored_name__in=wanted)
    for value in wanted:
        names |= Q(stored_name__startswith=f"{value}.")
    candidates = (Recording.objects.all() if queryset is None else queryset).filter(names, deleted_at__isnull=True)
    found: dict[str, Recording] = {}
    with_extension: set[str] = set()
    for recording in candidates.order_by("created_at", "pk"):
        stem = recording.stored_name.split(".", 1)[0]
        if stem not in wanted:
            continue
        has_extension = "." in recording.stored_name
        # find_recording prefers a match with an extension over an extension-less one, newest first within each.
        if has_extension or stem not in with_extension:
            found[stem] = recording
        if has_extension:
            with_extension.add(stem)
    return found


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
