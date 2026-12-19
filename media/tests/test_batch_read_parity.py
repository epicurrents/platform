"""The media attachment extension's batch form grants what its per-object form grants.

``read_via_attachment_batch`` is what ``get_read_access_results`` asks in place of ``can_read_via_attachment`` when a
listing decides a page of media. These cases run both resolvers over media whose parents each meet one rule, a
parent read from each source, a FAILED, trashed or unreleased parent, a parent that is gone, and assert the same
answer through the assertion every app shares.
"""

from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from epicurrents import permissions
from epicurrents.models import AccessRight
from epicurrents.permissions import ReadAccessTerms, get_read_access_results
from epicurrents.tests.read_parity import assert_batch_read_parity
from library.models import Dataset, DatasetItem, DatasetRelease
from media.models import MediaFile
from media.permissions import can_read_via_attachment, read_via_attachment_batch
from recordings.models import Recording

pytestmark = pytest.mark.django_db

RAW = ReadAccessTerms(granted=True, apply_middleware=False)
DEIDENTIFIED = ReadAccessTerms(granted=True, apply_middleware=True)
CALLERS = ["author", "grantee", "group_reader", "dataset_reader", "outsider", "superuser", "anonymous", "nobody"]
TOKEN = "parity-media-parent-token"
TOKENS = [None, TOKEN, "not-a-token"]
TOKEN_IDS = ["no-token", "token", "wrong-token"]


def _recording(author, **kwargs):
    name = uuid4().hex.upper()
    defaults = {
        "author": author,
        "stored_name": f"{name}.edf",
        "original_name": "case.edf",
        "file_size": 1024,
        "status": Recording.Status.READY,
    }
    defaults.update(kwargs)
    return Recording.objects.create(**defaults)


def _media(author, attach_to=None, **kwargs):
    name = uuid4().hex.upper()
    if attach_to is not None:
        kwargs.setdefault("attachment_content_type", ContentType.objects.get_for_model(attach_to, False))
        kwargs.setdefault("attachment_object_id", str(attach_to.pk))
    return MediaFile.objects.create(
        author=author,
        media_type=MediaFile.MediaType.VIDEO,
        original_name="clip.mp4",
        stored_name=f"{name}.mp4",
        file_extension=".mp4",
        file_size=4,
        file_path=f"/tmp/{name}.mp4",
        file_hash="x" * 64,
        content_hash=name.lower(),
        **kwargs,
    )


def _right(obj, giver, **kwargs):
    kwargs.setdefault("apply_middleware", False)
    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        access_giver=giver,
        can_read=True,
        **kwargs,
    )


def _in_dataset(obj, dataset, **kwargs):
    return DatasetItem.objects.create(
        dataset=dataset,
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        **kwargs,
    )


@pytest.fixture
def world(make_user, make_superuser):
    """Media attached to parents that each meet one rule, and the callers who read those parents or do not."""
    callers = {name: make_user() for name in ("author", "grantee", "group_reader", "dataset_reader", "outsider")}
    callers["superuser"] = make_superuser()
    callers["anonymous"] = AnonymousUser()
    callers["nobody"] = None
    author, grantee = callers["author"], callers["grantee"]
    group = Group.objects.create(name="parity-media-readers")
    callers["group_reader"].groups.add(group)
    shared = Dataset.objects.create(author=author, name="parity-media-set")
    _right(shared, author, access_target=callers["dataset_reader"], apply_middleware=True)

    def parent(**kwargs):
        """A recording the author holds a row on, as an upload leaves one, read by each source the cast stands for."""
        recording = _recording(author, **kwargs)
        _right(recording, author, access_target=author)
        _right(recording, author, access_target=grantee, apply_middleware=True)
        _right(recording, author, access_target_group=group)
        _in_dataset(recording, shared)
        return recording

    media: dict[str, MediaFile] = {}
    ready = parent()
    _right(ready, author, public_share_token=TOKEN)
    media["ready"] = _media(author, attach_to=ready)
    media["second_on_one_parent"] = _media(author, attach_to=ready)
    # The same parent under another spelling of its key, which the generic foreign key reads as the same row.
    media["padded_parent_id"] = _media(
        author,
        attachment_content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
        attachment_object_id=f"00{ready.pk}",
    )
    media["failed_parent"] = _media(author, attach_to=parent(status=Recording.Status.FAILED))
    media["trashed_parent"] = _media(author, attach_to=parent(deleted_at=timezone.now()))
    media["processing_parent"] = _media(author, attach_to=parent(status=Recording.Status.PROCESSING))
    media["ungranted_parent"] = _media(author, attach_to=_recording(author))
    media["unattached"] = _media(author)

    # A parent that is an unreleased, then a released, member of its author's gated dataset.
    gated = Dataset.objects.create(author=author, name="parity-media-gated", release_gated=True)
    unreleased, released = parent(), parent()
    _in_dataset(unreleased, gated)
    release = DatasetRelease.objects.create(dataset=gated, released_on=timezone.now().date(), member_count=1)
    _in_dataset(released, gated, release=release)
    media["unreleased_parent"] = _media(author, attach_to=unreleased)
    media["released_parent"] = _media(author, attach_to=released)

    # A parent row that is gone, an id no row of the parent type could have, and a parent of another model.
    gone = parent()
    media["gone_parent"] = _media(author, attach_to=gone)
    gone.delete()
    media["unreadable_parent_id"] = _media(
        author,
        attachment_content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
        attachment_object_id="not-a-number",
    )
    media["dataset_parent"] = _media(author, attach_to=shared)
    # Media on media: the parent inherits from its own parent, so the child does too.
    media["media_parent"] = _media(author, attach_to=media["ready"])
    # A trashed file attached to a readable parent conveys nothing through it.
    media["trashed_file"] = _media(author, attach_to=ready, deleted_at=timezone.now())
    # A media file with a direct row of its own, which is taken before the extension.
    media["own_row"] = _media(author, attach_to=_recording(author))
    _right(media["own_row"], author, access_target=grantee, apply_middleware=True)
    return {"callers": callers, "media": media}


class TestParityOverTheCast:
    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_media(self, world, caller, token):
        media = {name: obj for name, obj in world["media"].items() if name != "unreadable_parent_id"}
        assert_batch_read_parity(world["callers"][caller], media.values(), share_token=token)

    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", [name for name in CALLERS if name != "superuser"])
    def test_the_batch_form_against_the_extension_alone(self, world, caller, token):
        user = world["callers"][caller]
        media = [obj for name, obj in world["media"].items() if name != "unreadable_parent_id"]
        answers = {str(obj.pk): can_read_via_attachment(user, obj, share_token=token) for obj in media}
        expected = {key: terms for key, terms in answers.items() if terms.granted}
        assert read_via_attachment_batch(permissions._read_caller(user, token), media) == expected

    def test_grantee_reads_media_on_the_parents_they_read_on_the_parents_terms(self, world):
        names = {str(obj.pk): name for name, obj in world["media"].items()}
        media = [obj for name, obj in world["media"].items() if name != "unreadable_parent_id"]
        found = assert_batch_read_parity(world["callers"]["grantee"], media)
        assert {names[key]: terms for key, terms in found.items()} == {
            "ready": DEIDENTIFIED,
            "second_on_one_parent": DEIDENTIFIED,
            "padded_parent_id": DEIDENTIFIED,
            "processing_parent": DEIDENTIFIED,
            "released_parent": DEIDENTIFIED,
            "media_parent": DEIDENTIFIED,
            "own_row": DEIDENTIFIED,
        }

    def test_author_reads_media_on_a_failed_parent_and_nobody_else_does(self, world):
        failed = world["media"]["failed_parent"]
        assert assert_batch_read_parity(world["callers"]["author"], [failed]) == {str(failed.pk): RAW}
        for caller in ("grantee", "group_reader", "dataset_reader"):
            assert assert_batch_read_parity(world["callers"][caller], [failed]) == {}

    def test_the_failed_parent_rule_holds_without_the_recording_gate(self, world, monkeypatch):
        """The rule is the extension's own, for the day the gate's registration regresses, in both forms."""
        monkeypatch.setattr(permissions, "_READ_VISIBILITY_GATES", {})
        failed = world["media"]["failed_parent"]
        assert assert_batch_read_parity(world["callers"]["author"], [failed]) == {str(failed.pk): RAW}
        for caller in ("grantee", "group_reader", "dataset_reader"):
            assert assert_batch_read_parity(world["callers"][caller], [failed]) == {}

    def test_a_token_on_the_parent_reads_its_media(self, world):
        names = {str(obj.pk): name for name, obj in world["media"].items()}
        media = [obj for name, obj in world["media"].items() if name != "unreadable_parent_id"]
        found = assert_batch_read_parity(None, media, share_token=TOKEN)
        assert {names[key] for key in found} == {
            "ready",
            "second_on_one_parent",
            "padded_parent_id",
            "media_parent",
        }

    def test_a_parent_id_of_the_wrong_shape_grants_nothing(self, world):
        """The per-object form raises on such a row; the batch form leaves it out and still answers for the rest."""
        media = [world["media"]["unreadable_parent_id"], world["media"]["ready"]]
        found = get_read_access_results(world["callers"]["grantee"], media)
        assert found == {str(world["media"]["ready"].pk): DEIDENTIFIED}

    def test_registered_beside_the_per_object_form(self):
        assert permissions._READ_EXTENSION_BATCH_FORMS[can_read_via_attachment] is read_via_attachment_batch

    def test_other_models_cost_no_query(self, world):
        caller = permissions._read_caller(world["callers"]["grantee"])
        recording = _recording(world["callers"]["author"])
        with CaptureQueriesContext(connection) as ctx:
            assert read_via_attachment_batch(caller, [recording]) == {}
        assert len(ctx.captured_queries) == 0


class TestQueryCount:
    def test_a_page_of_attached_media_costs_what_one_file_costs(self, world):
        author, grantee = world["callers"]["author"], world["callers"]["grantee"]

        def count(media):
            with CaptureQueriesContext(connection) as ctx:
                found = get_read_access_results(grantee, media)
            return len(ctx.captured_queries), found

        few = [world["media"]["ready"]]
        count(few)  # The first resolution warms per-process caches, such as content types.
        before, _ = count(few)

        many = list(few)
        for _ in range(20):
            recording = _recording(author)
            _right(recording, author, access_target=grantee)
            many.append(_media(author, attach_to=recording))
        after, found = count(many)
        assert len(found) == 21
        assert after == before
