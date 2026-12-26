"""Annotations are deleted with what they are on, and the command that removes those left behind before they were."""

import io

import pytest
from django.apps import apps
from django.contrib.contenttypes.fields import GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command

from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity
from annotations.models import Annotation, Code, Event, Interruption, Label
from media.models import MediaFile

TYPES = (Annotation, Event, Interruption, Label)


def _media(author, token="a") -> MediaFile:
    return MediaFile.objects.create(
        author=author,
        media_type=MediaFile.MediaType.VIDEO,
        original_name="clip.mp4",
        stored_name=f"{token * 32}.mp4",
        file_extension=".mp4",
        file_size=4,
        file_path=f"/nonexistent/{token}",
        content_hash=token * 32,
    )


def _annotate(author, target) -> list:
    """One annotation of each type on *target*, the event with a code."""
    on = {
        "author": author,
        "target_content_type": ContentType.objects.get_for_model(target),
        "target_object_id": str(target.pk),
    }
    event = Event.objects.create(**on, name="Jane laughs", timestamp=0, duration=1)
    Code.objects.create(
        content_type=ContentType.objects.get_for_model(Event), object_id=str(event.pk), standard="s", value="v"
    )
    return [
        event,
        Annotation.objects.create(**on, content={}),
        Interruption.objects.create(**on, timestamp=0, duration=1),
        Label.objects.create(**on, name="l", value="v"),
    ]


def _count() -> int:
    return sum(model.objects.count() for model in TYPES)


def test_a_model_that_takes_grants_declares_the_annotation_relations():
    """What can be granted can be read, and what can be read can be annotated."""
    for model in apps.get_models():
        related = {f.related_model for f in model._meta.private_fields if isinstance(f, GenericRelation)}
        if apps.get_model("epicurrents.AccessRight") in related:
            assert related.issuperset(TYPES), f"{model._meta.label} leaves its annotations behind when it is deleted"


@pytest.mark.django_db
class TestMediaCascade:
    def test_annotations_and_their_codes_go_with_the_file(self, user, make_user):
        media, kept = _media(user), _media(user, "b")
        event = _annotate(make_user(), media)[0]
        _annotate(make_user(), kept)
        with with_system_activity("media.purge", interface=Activity.Interface.CELERY):
            media.delete()
        assert _count() == 4
        assert Code.objects.count() == 1
        assert ObjectChangeLog.objects.filter(
            content_type=ContentType.objects.get_for_model(Event),
            object_id=str(event.pk),
            action=ObjectChangeLog.ACTION_DELETE,
        ).exists()

    def test_erasing_the_author_takes_other_peoples_annotations_on_the_file(self, user, make_user):
        _annotate(make_user(), _media(user))
        call_command("erase_user", user.username, "--yes", stdout=io.StringIO())
        assert _count() == 0


@pytest.mark.django_db
class TestCommand:
    @pytest.fixture
    def orphaned(self, user):
        """Four annotations on a file already deleted, four on one that stands, one on a model with no relation."""
        gone, kept = _media(user), _media(user, "b")
        _annotate(user, gone)
        _annotate(user, kept)
        MediaFile.objects.filter(pk=gone.pk)._raw_delete("default")
        Event.objects.create(
            author=user,
            name="kept",
            timestamp=0,
            duration=1,
            target_content_type=ContentType.objects.get_for_model(ContentType),
            target_object_id="999999",
        )

    def test_it_counts_and_removes_nothing(self, orphaned):
        out = io.StringIO()
        call_command("purge_orphaned_annotations", stdout=out)
        assert "1 event(s) on a deleted media.MediaFile" in out.getvalue()
        assert "1 event(s) on a deleted contenttypes.ContentType: never removed here" in out.getvalue()
        assert "4 orphaned" in out.getvalue()
        assert _count() == 9

    def test_delete_removes_them_with_an_audit_row_each(self, orphaned):
        call_command("purge_orphaned_annotations", "--delete", stdout=io.StringIO())
        assert _count() == 5
        assert Code.objects.count() == 1
        activity = Activity.objects.get(verb="annotations.orphans.purge")
        assert activity.metadata["row_count"] == 4
        # The four annotations and the code on one of them.
        assert ObjectChangeLog.objects.filter(activity=activity, action=ObjectChangeLog.ACTION_DELETE).count() == 5

    def test_annotations_on_an_undeclared_model_that_stands_are_not_listed(self, user):
        _annotate(user, ContentType.objects.get_for_model(MediaFile))
        out = io.StringIO()
        call_command("purge_orphaned_annotations", stdout=out)
        assert out.getvalue() == "0 orphaned annotation(s).\n"

    def test_a_target_id_that_is_no_key_is_left_alone(self, user):
        media = _media(user)
        Event.objects.filter(pk=_annotate(user, media)[0].pk).update(target_object_id="not-a-key")
        call_command("purge_orphaned_annotations", "--delete", stdout=io.StringIO())
        assert _count() == 4
