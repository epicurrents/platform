"""The media listing narrows to its candidates before the per-row read check, and pages over readable rows.

The candidates cover every way a reader reaches a media file: authorship, a direct or group grant, a dataset shared
with them, and a parent they can read that the file is attached to. A page is cut after the check, so an unreadable
row does not shorten it.
"""

from uuid import uuid4

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext

from epicurrents.models import AccessRight
from library.models import Dataset, DatasetItem
from media.models import MediaFile
from recordings.models import Recording

LIST_URL = "/media/api/v1/"


def _recording(author):
    """A recording with the author's own read right, which every upload path creates."""
    recording = Recording.objects.create(
        author=author,
        stored_name=f"{uuid4().hex.upper()}.edf",
        original_name="case.edf",
        file_size=1024,
        status=Recording.Status.READY,
    )
    _right(recording, author, access_target=author)
    return recording


def _media(author, attach_to=None):
    """A media file with the author's own read right, which the upload endpoint creates."""
    name = uuid4().hex
    media = MediaFile.objects.create(
        author=author,
        media_type=MediaFile.MediaType.VIDEO,
        original_name="clip.mp4",
        stored_name=f"{name}.mp4",
        file_extension=".mp4",
        file_size=4,
        file_path=f"/tmp/{name}.mp4",
        file_hash="x" * 64,
        content_hash=name,
    )
    if attach_to is not None:
        media.attachment_content_type = ContentType.objects.get_for_model(attach_to, for_concrete_model=False)
        media.attachment_object_id = str(attach_to.pk)
        media.save(update_fields=["attachment_content_type", "attachment_object_id"])
    _right(media, author, access_target=author)
    return media


def _right(obj, giver, **kwargs):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct, object_id=str(obj.pk), access_giver=giver, can_read=True, **kwargs
    )


def _listed(client, **params):
    response = client.get(LIST_URL, params)
    assert response.status_code == 200
    return [row["content_hash"] for row in response.json()]


@pytest.mark.django_db
class TestNarrowedMediaListing:
    def test_lists_every_grant_source_and_nothing_else(self, client, user, make_user):
        reader = make_user()
        group = Group.objects.create(name="media-readers")
        reader.groups.add(group)
        own = _media(reader)
        direct = _media(user)
        _right(direct, user, access_target=reader)
        via_group = _media(user)
        _right(via_group, user, access_target_group=group)
        via_dataset = _media(user)
        dataset = Dataset.objects.create(author=user, name="shared")
        DatasetItem.objects.create(
            dataset=dataset,
            content_type=ContentType.objects.get_for_model(MediaFile, for_concrete_model=False),
            object_id=str(via_dataset.pk),
        )
        _right(dataset, user, access_target=reader)
        parent = _recording(user)
        _right(parent, user, access_target=reader)
        via_parent = _media(user, attach_to=parent)
        on_own_parent = _media(user, attach_to=_recording(reader))
        _media(user)
        _media(user, attach_to=_recording(user))

        client.force_login(reader)
        expected = {m.content_hash for m in (own, direct, via_group, via_dataset, via_parent, on_own_parent)}
        assert set(_listed(client)) == expected

    def test_a_page_is_full_when_unreadable_rows_sit_between_readable_ones(self, client, user, make_user):
        reader = make_user()
        parent = _recording(user)
        _right(parent, user, access_target=reader)
        # Attached to a parent the reader holds a grant on, so each is a candidate, but the parent is FAILED for the
        # odd ones and the per-row check drops them.
        failed_parent = _recording(user)
        Recording.objects.filter(pk=failed_parent.pk).update(status=Recording.Status.FAILED)
        _right(failed_parent, user, access_target=reader)
        readable = []
        for _ in range(3):
            readable.append(_media(user, attach_to=parent))
            _media(user, attach_to=failed_parent)
        client.force_login(reader)
        assert len(_listed(client, limit=3)) == 3

    def test_query_count_does_not_grow_with_unreadable_media(self, client, user, make_user):
        reader = make_user()
        granted = _media(user)
        _right(granted, user, access_target=reader)
        _media(user, attach_to=_recording(user))
        client.force_login(reader)

        def count():
            with CaptureQueriesContext(connection) as ctx:
                assert _listed(client) == [granted.content_hash]
            return len(ctx.captured_queries)

        count()  # The first request warms per-process caches, such as content types.
        before = count()
        for _ in range(20):
            _media(user)
            _media(user, attach_to=_recording(user))
        assert count() == before

    def test_query_count_does_not_grow_with_readable_media(self, client, user, make_user):
        reader = make_user()
        parent = _recording(user)
        _right(parent, user, access_target=reader)

        def add(count):
            for _ in range(count):
                _right(_media(user), user, access_target=reader)
                _media(user, attach_to=parent)

        def count(expected):
            with CaptureQueriesContext(connection) as ctx:
                assert len(_listed(client, limit=200)) == expected
            return len(ctx.captured_queries)

        add(2)
        client.force_login(reader)
        count(4)  # The first request warms per-process caches, such as content types.
        before = count(4)
        add(20)
        assert count(44) == before

    def test_media_on_another_attachment_stays_a_candidate_and_the_rest_is_narrowed(self, user, make_user):
        from epicurrents.permissions import get_read_candidate_ids

        reader = make_user()
        granted = _media(user)
        _right(granted, user, access_target=reader)
        nested = _media(user, attach_to=_media(user))
        _media(user, attach_to=_recording(user))
        _media(user)
        media_ct = ContentType.objects.get_for_model(MediaFile, for_concrete_model=False)
        assert get_read_candidate_ids(reader, media_ct) == {str(granted.pk), str(nested.pk)}

    def test_authorship_alone_lists_nothing_as_it_grants_nothing_per_object(self, client, user):
        from epicurrents.permissions import can_read_object

        media = _media(user)
        AccessRight.objects.all().delete()
        client.force_login(user)
        assert can_read_object(user, media) is False
        assert _listed(client) == []

    def test_a_file_with_a_parent_type_and_no_parent_id_is_listed_as_detached(self, client, user):
        media = _media(user)
        MediaFile.objects.filter(pk=media.pk).update(
            attachment_content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
            attachment_object_id="",
        )
        client.force_login(user)
        response = client.get(LIST_URL)
        assert response.status_code == 200
        assert [row["attached_to"] for row in response.json()] == [None]
