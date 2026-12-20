"""The study attachment extension's batch form grants what its per-object form grants.

``read_via_attachment_batch`` is what ``get_read_access_results`` asks in place of ``can_read_via_attachment`` when a
listing decides a page of studies. These cases run both resolvers over studies that each meet one rule: a parent
read raw or under de-identifying terms, from a row, a group, a dataset or a token; a FAILED or trashed parent; a
trashed study; and a study stored as uploaded, which a de-identifying reader of its parent does not receive.
"""

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from epicurrents import permissions
from epicurrents.models import AccessRight
from epicurrents.permissions import ReadAccessTerms, get_read_access_results
from epicurrents.tests.read_parity import assert_batch_read_parity
from library.models import Dataset, DatasetItem
from plugins.dicom.permissions import can_read_via_attachment, read_via_attachment_batch
from recordings.models import Recording

pytestmark = pytest.mark.django_db

RAW = ReadAccessTerms(granted=True, apply_middleware=False)
DEIDENTIFIED = ReadAccessTerms(granted=True, apply_middleware=True)
# The terms each caller reads the parents on, which a study inherits.
PARENT_TERMS = {
    "author": RAW,
    "raw_reader": RAW,
    "deidentified_reader": DEIDENTIFIED,
    "group_reader": DEIDENTIFIED,
    "dataset_reader": DEIDENTIFIED,
    "nobody": DEIDENTIFIED,
}
CALLERS = ["author", "raw_reader", "deidentified_reader", "group_reader", "dataset_reader", "outsider", "superuser"]
CALLERS += ["anonymous", "nobody"]
TOKEN = "parity-study-parent-token"
TOKENS = [None, TOKEN, "not-a-token"]
TOKEN_IDS = ["no-token", "token", "wrong-token"]


def _right(obj, giver, **kwargs):
    kwargs.setdefault("apply_middleware", False)
    return AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        access_giver=giver,
        can_read=True,
        **kwargs,
    )


def _attach(study, parent):
    study.attachment_content_type = ContentType.objects.get_for_model(parent, for_concrete_model=False)
    study.attachment_object_id = str(parent.pk)
    study.save(update_fields=["attachment_content_type", "attachment_object_id"])
    return study


@pytest.fixture
def world(make_user, make_superuser, make_study):
    """Studies attached to parents that each meet one rule, and the callers who read those parents or do not."""
    names = ("author", "raw_reader", "deidentified_reader", "group_reader", "dataset_reader", "outsider")
    callers = {name: make_user() for name in names}
    callers["superuser"] = make_superuser()
    callers["anonymous"] = AnonymousUser()
    callers["nobody"] = None
    author = callers["author"]
    group = Group.objects.create(name="parity-study-readers")
    callers["group_reader"].groups.add(group)
    shared = Dataset.objects.create(author=author, name="parity-study-set")
    _right(shared, author, access_target=callers["dataset_reader"], apply_middleware=True)

    def parent(**kwargs):
        """A recording the author holds a row on, read raw by one reader and under de-identifying terms by the rest."""
        recording = baker.make(Recording, author=author, status=Recording.Status.READY, **kwargs)
        _right(recording, author, access_target=author)
        _right(recording, author, access_target=callers["raw_reader"])
        _right(recording, author, access_target=callers["deidentified_reader"], apply_middleware=True)
        _right(recording, author, access_target_group=group, apply_middleware=True)
        DatasetItem.objects.create(
            dataset=shared,
            content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
            object_id=str(recording.pk),
        )
        return recording

    studies = {}
    ready = parent()
    _right(ready, author, public_share_token=TOKEN, apply_middleware=True)
    studies["ready"] = _attach(make_study(author), ready)
    studies["second_on_one_parent"] = _attach(make_study(author), ready)
    studies["as_uploaded"] = _attach(make_study(author, deidentification_version=None), ready)
    studies["trashed_study"] = _attach(make_study(author, deleted_at=timezone.now()), ready)
    failed = parent()
    Recording.objects.filter(pk=failed.pk).update(status=Recording.Status.FAILED)
    studies["failed_parent"] = _attach(make_study(author), failed)
    trashed = parent()
    Recording.objects.filter(pk=trashed.pk).update(deleted_at=timezone.now())
    studies["trashed_parent"] = _attach(make_study(author), trashed)
    studies["ungranted_parent"] = _attach(
        make_study(author), baker.make(Recording, author=author, status=Recording.Status.READY)
    )
    studies["unattached"] = make_study(author)
    gone = parent()
    studies["gone_parent"] = _attach(make_study(author), gone)
    gone.delete()
    # A study stored as uploaded with a direct row of its own: the terms refusal decides it, before any extension.
    studies["as_uploaded_own_rows"] = _attach(make_study(author, deidentification_version=None), ready)
    _right(studies["as_uploaded_own_rows"], author, access_target=callers["raw_reader"])
    _right(studies["as_uploaded_own_rows"], author, access_target=callers["deidentified_reader"], apply_middleware=True)
    return {"callers": callers, "studies": studies}


class TestParityOverTheCast:
    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_studies(self, world, caller, token):
        assert_batch_read_parity(world["callers"][caller], world["studies"].values(), share_token=token)

    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", [name for name in CALLERS if name != "superuser"])
    def test_the_batch_form_against_the_extension_alone(self, world, caller, token):
        user = world["callers"][caller]
        studies = list(world["studies"].values())
        answers = {str(s.pk): can_read_via_attachment(user, s, share_token=token) for s in studies}
        expected = {key: terms for key, terms in answers.items() if terms.granted}
        assert read_via_attachment_batch(permissions._read_caller(user, token), studies) == expected

    def _read_by(self, world, caller, token=None):
        names = {str(study.pk): name for name, study in world["studies"].items()}
        found = assert_batch_read_parity(world["callers"][caller], world["studies"].values(), share_token=token)
        assert all(terms == PARENT_TERMS[caller] for terms in found.values())
        return {names[key] for key in found}

    def test_a_raw_reader_of_the_parent_reads_a_study_stored_as_uploaded(self, world):
        assert self._read_by(world, "raw_reader") == {
            "ready",
            "second_on_one_parent",
            "as_uploaded",
            "as_uploaded_own_rows",
        }

    @pytest.mark.parametrize("caller", ["deidentified_reader", "group_reader", "dataset_reader"])
    def test_a_deidentifying_reader_of_the_parent_does_not(self, world, caller):
        assert self._read_by(world, caller) == {"ready", "second_on_one_parent"}

    def test_a_deidentifying_token_reads_the_studies_that_passed(self, world):
        assert self._read_by(world, "nobody", TOKEN) == {"ready", "second_on_one_parent"}

    def test_author_reads_studies_on_a_failed_parent(self, world):
        read = self._read_by(world, "author")
        assert "failed_parent" in read
        assert not read & {"trashed_study", "trashed_parent", "unattached", "gone_parent", "ungranted_parent"}

    def test_the_failed_parent_rule_holds_without_the_recording_gate(self, world, monkeypatch):
        """The rule is the extension's own, for the day the gate's registration regresses, in both forms."""
        monkeypatch.setattr(permissions, "_READ_VISIBILITY_GATES", {})
        failed = world["studies"]["failed_parent"]
        assert assert_batch_read_parity(world["callers"]["author"], [failed]) == {str(failed.pk): RAW}
        for caller in ("raw_reader", "deidentified_reader", "group_reader", "dataset_reader"):
            assert assert_batch_read_parity(world["callers"][caller], [failed]) == {}

    def test_registered_beside_the_per_object_form(self):
        assert permissions._READ_EXTENSION_BATCH_FORMS[can_read_via_attachment] is read_via_attachment_batch


class TestQueryCount:
    def test_a_page_of_attached_studies_costs_what_one_study_costs(self, world, make_study):
        author, reader = world["callers"]["author"], world["callers"]["raw_reader"]

        def count(studies):
            with CaptureQueriesContext(connection) as ctx:
                found = get_read_access_results(reader, studies)
            return len(ctx.captured_queries), found

        few = [world["studies"]["ready"]]
        count(few)  # The first resolution warms per-process caches, such as content types.
        before, _ = count(few)

        many = list(few)
        for _ in range(20):
            recording = baker.make(Recording, author=author, status=Recording.Status.READY)
            _right(recording, author, access_target=reader)
            many.append(_attach(make_study(author), recording))
        after, found = count(many)
        assert len(found) == 21
        assert after == before
