"""The annotation ``content_hash`` is keyed and does not cover the target's primary key (6b-01)."""

import hashlib
import json

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from model_bakery import baker

from annotations.models import Code, Event, Label

STORED = "0123456789ABCDEF0123456789ABCDEF"


def _recording(author, stem=STORED):
    from recordings.models import Recording

    return baker.make(
        Recording,
        author=author,
        file_size=1,
        file_extension=".edf",
        stored_name=f"{stem}.edf",
        status=Recording.Status.READY,
    )


def _event(author, recording, **fields):
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return Event.objects.create(
        author=author,
        target_content_type=ct,
        target_object_id=str(recording.pk),
        timestamp=1.0,
        **fields,
    )


def _legacy_digest(row) -> str:
    """The unkeyed digest over the text and the target's key, as legacy rows hold it."""
    payload = {
        "model": row.__class__.__name__,
        "author_id": row.author_id,
        "target_content_type_id": row.target_content_type_id,
        "target_object_id": str(row.target_object_id or ""),
        "object_hash": (row.object_hash or "").upper(),
        **row._hash_fields(),
        **row._codes_hash_extra(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@pytest.mark.django_db
class TestDigest:
    def test_is_not_the_unkeyed_digest(self, user):
        event = _event(user, _recording(user), name="Seizure onset", object_hash="A" * 32)
        assert event.content_hash != _legacy_digest(event)

    def test_does_not_cover_the_targets_primary_key(self, user):
        first = _event(user, _recording(user), name="same", object_hash="B" * 32)
        second = _event(user, _recording(user, stem="F" * 32), name="same", object_hash="B" * 32)
        assert first.target_object_id != second.target_object_id
        assert first.content_hash == second.content_hash

    def test_still_covers_text_and_codes(self, user):
        recording = _recording(user)
        event = _event(user, recording, name="one", object_hash="C" * 32)
        before = event.content_hash
        event.name = "two"
        event.save()
        assert event.content_hash != before
        before = event.content_hash
        Code.objects.create(
            content_type=ContentType.objects.get_for_model(Event),
            object_id=str(event.pk),
            standard="hed",
            value="Event",
            meta={"note": "x"},
        )
        event.refresh_from_db()
        assert event.content_hash != before


@pytest.mark.django_db
class TestRekeyCommand:
    def test_recomputes_a_legacy_digest(self, user):
        recording = _recording(user)
        event = _event(user, recording, name="Seizure onset", object_hash="D" * 32)
        label = Label.objects.create(
            author=user,
            name="Reviewed",
            value={"grade": 2},
            object_hash="9" * 32,
            target_content_type=event.target_content_type,
            target_object_id=event.target_object_id,
        )
        keyed = {Event: event.content_hash, Label: Label.objects.get(pk=label.pk).content_hash}
        Event.objects.filter(pk=event.pk).update(content_hash=_legacy_digest(event))
        Label.objects.filter(pk=label.pk).update(content_hash="0" * 64)

        call_command("rekey_digests", "--dry-run")
        assert Event.objects.get(pk=event.pk).content_hash == _legacy_digest(event)

        call_command("rekey_digests")
        assert Event.objects.get(pk=event.pk).content_hash == keyed[Event]
        assert Label.objects.get(pk=label.pk).content_hash == keyed[Label]

    def test_a_second_run_changes_nothing(self, user):
        from epicurrents.management.commands.rekey_digests import rekey_annotation_digests

        _event(user, _recording(user), name="x", object_hash="E" * 32)
        rekey_annotation_digests(dry_run=False)
        assert sum(rekey_annotation_digests(dry_run=False).values()) == 0
