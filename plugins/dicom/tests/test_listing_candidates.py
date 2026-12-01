"""A listing of studies narrows to the caller's candidates before the per-object read check.

The attachment extension names the studies a caller might read through a parent: those attached to a parent among the
parent type's own candidates or authored by the caller. A tag or dataset holding many studies the caller cannot open
then costs queries in proportion to what the caller holds, not to the studies listed under it.
"""

from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from epicurrents.models import AccessRight
from epicurrents.permissions import can_read_object, get_read_candidate_ids
from library.models import Dataset, DatasetItem, Tag, TaggedItem
from plugins.dicom.models import DicomStudy
from recordings.models import Recording


def _ct(model):
    return ContentType.objects.get_for_model(model, for_concrete_model=False)


def _grant(obj, giver, target):
    AccessRight.objects.create(
        content_type=_ct(obj), object_id=str(obj.pk), access_giver=giver, access_target=target, can_read=True
    )


def _recording(author, **fields):
    recording = baker.make(Recording, author=author, status=Recording.Status.READY, **fields)
    _grant(recording, author, author)
    return recording


def _attach(study, parent):
    study.attachment_content_type = _ct(parent)
    study.attachment_object_id = str(parent.pk)
    study.save(update_fields=["attachment_content_type", "attachment_object_id"])
    return study


@pytest.mark.django_db
class TestStudyCandidates:
    def test_names_every_grant_source_and_nothing_else(self, make_user, make_study, user):
        reader = make_user()
        direct = make_study(user)
        _grant(direct, user, reader)
        via_dataset = make_study(user)
        dataset = Dataset.objects.create(author=user, name="shared")
        DatasetItem.objects.create(dataset=dataset, content_type=_ct(DicomStudy), object_id=str(via_dataset.pk))
        _grant(dataset, user, reader)
        shared_parent = _recording(user)
        _grant(shared_parent, user, reader)
        via_parent = _attach(make_study(user), shared_parent)
        on_own_parent = _attach(make_study(user), _recording(reader))
        _attach(make_study(user), _recording(user))
        make_study(user)
        _attach(make_study(user, deleted_at=timezone.now() - timedelta(days=1)), shared_parent)

        found = get_read_candidate_ids(reader, _ct(DicomStudy))
        assert found == {str(s.pk) for s in (direct, via_dataset, via_parent, on_own_parent)}

    def test_a_candidate_is_still_refused_by_the_per_object_check(self, make_user, make_study, user):
        reader = make_user()
        failed_parent = _recording(user)
        _grant(failed_parent, user, reader)
        Recording.objects.filter(pk=failed_parent.pk).update(status=Recording.Status.FAILED)
        study = _attach(make_study(user), failed_parent)
        assert str(study.pk) in get_read_candidate_ids(reader, _ct(DicomStudy))
        assert can_read_object(reader, study) is False

    def test_a_study_on_another_attachment_stays_a_candidate_and_the_rest_is_narrowed(
        self, make_user, make_study, user
    ):
        reader = make_user()
        nested = _attach(make_study(user), make_study(user))
        _attach(make_study(user), _recording(user))
        make_study(user)
        assert get_read_candidate_ids(reader, _ct(DicomStudy)) == {str(nested.pk)}


@pytest.mark.django_db
class TestTaggedStudies:
    def test_query_count_does_not_grow_with_unreadable_studies(self, client, make_user, make_study, user):
        reader = make_user()
        tag = Tag.objects.create(author=user, name="normal", curated=True)
        parent = _recording(user)
        _grant(parent, user, reader)

        def tagged(study):
            TaggedItem.objects.create(tag=tag, content_type=_ct(DicomStudy), object_id=str(study.pk))

        tagged(_attach(make_study(user), parent))
        tagged(_attach(make_study(user), _recording(user)))
        client.force_login(reader)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                response = client.get(f"/api/v1/library/tags/{tag.pk}/items/")
                assert response.status_code == 200, response.content
                assert len(response.json()) == 1
            return len(ctx.captured_queries)

        count()  # The first request warms per-process caches, such as content types.
        before = count()
        for _ in range(10):
            tagged(make_study(user))
            tagged(_attach(make_study(user), _recording(user)))
        assert count() == before
