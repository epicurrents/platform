"""The batch read resolver returns what the per-object resolver returns, for every caller and object.

``get_read_access_results`` decides a page of objects at once and exists beside ``get_read_access_result``, which
stays the reference. Nothing but these tests keeps the two from drifting, and a drift is silent in both directions:
a listing that shows a row the detail endpoint refuses, or hides one it serves, or advertises raw terms on a
de-identifying grant. The first class runs the access-matrix cast against a set of recordings covering each rule the
per-object resolver applies; the second pins the steps where the batch form could differ by construction.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from epicurrents import permissions
from epicurrents.models import AccessRight
from epicurrents.permissions import (
    ReadAccessTerms,
    ReadCaller,
    get_read_access_results,
    register_read_permission_extension,
    register_read_visibility_gate,
    register_terms_refusal,
)
from epicurrents.tests.read_parity import assert_batch_read_parity
from epicurrents.tests.test_access_matrix import TOKEN, matrix  # noqa: F401
from library.models import Dataset, DatasetItem
from recordings.models import Recording

RAW = ReadAccessTerms(granted=True, apply_middleware=False)
DEIDENTIFIED = ReadAccessTerms(granted=True, apply_middleware=True)

CALLERS = [
    "author",
    "grantee",
    "raw_grantee",
    "default_grantee",
    "dataset_grantee",
    "unrelated",
    "staff",
    "superuser",
    "anonymous",
    "nobody",
]
# A share token names one row, so the recording a group also reaches has a token of its own.
GROUP_TOKEN = "parity-group-token"
TOKENS = [None, TOKEN, f"  {TOKEN} ", GROUP_TOKEN, "not-a-token", ""]


def _recording(author, **kwargs):
    name = uuid4().hex.upper()
    defaults = {
        "author": author,
        "original_name": "test.edf",
        "stored_name": f"{name}.edf",
        "file_extension": ".edf",
        "file_size": 1024,
        "file_path": f"/tmp/{name}.edf",
        "file_hash": "a" * 64,
        "content_hash": "b" * 64,
        "status": Recording.Status.READY,
    }
    defaults.update(kwargs)
    return Recording.objects.create(**defaults)


def _right(obj, giver, *, apply_middleware=False, **kwargs):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct,
        object_id=str(obj.pk),
        access_giver=giver,
        can_read=True,
        apply_middleware=apply_middleware,
        **kwargs,
    )


def _in_dataset(recording, dataset):
    return DatasetItem.objects.create(
        dataset=dataset,
        content_type=ContentType.objects.get_for_model(Recording, for_concrete_model=False),
        object_id=str(recording.pk),
    )


@pytest.fixture
def world(matrix):  # noqa: F811
    """The access-matrix cast, and recordings around it that each meet one rule of the per-object resolver."""
    callers = dict(matrix["callers"])
    author, grantee, dataset_grantee = callers["author"], callers["grantee"], callers["dataset_grantee"]
    callers["anonymous"] = AnonymousUser()
    callers["nobody"] = None
    group = Group.objects.create(name="parity-readers")
    grantee.groups.add(group)

    recordings = {"matrix": matrix["recording"], "ungranted": _recording(author)}

    recordings["expired"] = _recording(author)
    _right(recordings["expired"], author, access_target=grantee, expires_at=timezone.now() - timedelta(days=1))

    # The caller's own row wins over a group row, whatever the two say.
    recordings["user_row_over_group"] = _recording(author)
    _right(recordings["user_row_over_group"], author, access_target=grantee, apply_middleware=False)
    _right(recordings["user_row_over_group"], author, access_target_group=group, apply_middleware=True)

    # Between a group row and a presented token, the de-identifying row wins.
    recordings["group_and_token"] = _recording(author)
    _right(recordings["group_and_token"], author, access_target_group=group, apply_middleware=False)
    _right(recordings["group_and_token"], author, public_share_token=GROUP_TOKEN, apply_middleware=True)

    # A direct row is taken before dataset membership, on its own terms.
    recordings["row_over_dataset"] = _recording(author)
    _right(recordings["row_over_dataset"], author, access_target=dataset_grantee, apply_middleware=True)

    recordings["two_datasets"] = _recording(author)
    raw_set = Dataset.objects.create(author=author, name="parity-raw")
    _right(raw_set, author, access_target=dataset_grantee, apply_middleware=False)
    deidentifying_set = Dataset.objects.create(author=author, name="parity-deidentifying")
    _right(deidentifying_set, author, access_target=dataset_grantee, apply_middleware=True)
    for dataset in (raw_set, deidentifying_set):
        _in_dataset(recordings["two_datasets"], dataset)
    _in_dataset(recordings["row_over_dataset"], raw_set)

    trashed_set = Dataset.objects.create(author=author, name="parity-trashed", deleted_at=timezone.now())
    _right(trashed_set, author, access_target=dataset_grantee)
    recordings["trashed_dataset"] = _recording(author)
    _in_dataset(recordings["trashed_dataset"], trashed_set)

    recordings["failed"] = _recording(author, status=Recording.Status.FAILED)
    recordings["trashed"] = _recording(author, deleted_at=timezone.now())
    recordings["processing"] = _recording(author, status=Recording.Status.PROCESSING)
    for name in ("failed", "trashed", "processing"):
        _right(recordings[name], author, access_target=author)
        _right(recordings[name], author, access_target=grantee)
        _right(recordings[name], author, public_share_token=f"{name}-token")
        _in_dataset(recordings[name], raw_set)

    return {"callers": callers, "recordings": recordings, "datasets": [raw_set, deidentifying_set, trashed_set]}


@pytest.fixture
def registries(monkeypatch):
    """Copies of the permission registries, so a test's registrations end with it."""
    for name in ("_READ_PERMISSION_EXTENSIONS", "_READ_VISIBILITY_GATES", "_TERMS_REFUSALS"):
        original = getattr(permissions, name)
        copy = {key: list(value) for key, value in original.items()} if isinstance(original, dict) else list(original)
        monkeypatch.setattr(permissions, name, copy)
    for name in ("_READ_CANDIDATE_SOURCES", "_READ_EXTENSION_BATCH_FORMS", "_READ_GATE_BATCH_FORMS"):
        monkeypatch.setattr(permissions, name, dict(getattr(permissions, name)))


@pytest.fixture
def bare_registries(monkeypatch):
    """No gate, extension or terms refusal registered, for a test of the resolver's own steps."""
    for name in ("_READ_VISIBILITY_GATES", "_TERMS_REFUSALS", "_READ_EXTENSION_BATCH_FORMS", "_READ_GATE_BATCH_FORMS"):
        monkeypatch.setattr(permissions, name, {})
    monkeypatch.setattr(permissions, "_READ_PERMISSION_EXTENSIONS", [])


@pytest.mark.django_db
class TestParityOverTheCast:
    @pytest.mark.parametrize(
        "token", TOKENS, ids=["no-token", "token", "padded-token", "group-token", "wrong-token", "empty-token"]
    )
    @pytest.mark.parametrize("caller", CALLERS)
    def test_recordings(self, world, caller, token):
        assert_batch_read_parity(world["callers"][caller], world["recordings"].values(), share_token=token)

    @pytest.mark.parametrize("token", [None, TOKEN], ids=["no-token", "token"])
    @pytest.mark.parametrize("caller", CALLERS)
    def test_datasets(self, world, caller, token):
        datasets = [*world["datasets"], Dataset.objects.get(name="matrix-set")]
        assert_batch_read_parity(world["callers"][caller], datasets, share_token=token)

    def test_grantee_reads_what_each_rule_leaves(self, world):
        names = {str(recording.pk): name for name, recording in world["recordings"].items()}
        found = assert_batch_read_parity(world["callers"]["grantee"], world["recordings"].values())
        assert {names[key]: terms for key, terms in found.items()} == {
            "matrix": DEIDENTIFIED,
            "user_row_over_group": RAW,
            "group_and_token": RAW,
            "processing": RAW,
        }

    def test_token_changes_the_terms_of_a_group_reader(self, world):
        recording = world["recordings"]["group_and_token"]
        found = assert_batch_read_parity(world["callers"]["grantee"], [recording], share_token=GROUP_TOKEN)
        assert found == {str(recording.pk): DEIDENTIFIED}

    def test_dataset_reader_gets_each_grant_source_on_its_terms(self, world):
        names = {str(recording.pk): name for name, recording in world["recordings"].items()}
        found = assert_batch_read_parity(world["callers"]["dataset_grantee"], world["recordings"].values())
        assert {names[key]: terms for key, terms in found.items()} == {
            "matrix": DEIDENTIFIED,
            "row_over_dataset": DEIDENTIFIED,
            "two_datasets": DEIDENTIFIED,
            "processing": RAW,
        }

    def test_superuser_reads_everything_with_no_query(self, world):
        recordings = list(world["recordings"].values())
        with CaptureQueriesContext(connection) as ctx:
            found = get_read_access_results(world["callers"]["superuser"], recordings)
        assert len(ctx.captured_queries) == 0
        assert found == {str(recording.pk): RAW for recording in recordings}


@pytest.mark.django_db
class TestResolverSteps:
    def test_no_objects_no_answer(self, user):
        assert get_read_access_results(user, []) == {}

    def test_objects_of_two_models_are_refused(self, user):
        with pytest.raises(ValueError, match="one model"):
            get_read_access_results(user, [_recording(user), Dataset.objects.create(author=user, name="set")])

    def test_an_unsaved_object_is_refused_for_every_caller(self, user, superuser):
        for caller in (user, superuser):
            with pytest.raises(ValueError, match="saved objects"):
                get_read_access_results(caller, [Recording(author=user), _recording(user)])

    def test_an_object_given_twice_is_answered_once(self, user, make_user):
        reader = make_user()
        saved = _recording(user)
        _right(saved, user, access_target=reader)
        assert get_read_access_results(reader, [saved, saved]) == {str(saved.pk): RAW}

    def test_direct_rows_cost_one_query_whatever_the_batch(self, bare_registries, user, make_user):
        reader = make_user()
        reader.groups.add(Group.objects.create(name="readers"))
        recordings = [_recording(user) for _ in range(20)]
        for recording in recordings[::2]:
            _right(recording, user, access_target=reader)
        ContentType.objects.get_for_model(Recording, for_concrete_model=False)

        def count(batch):
            with CaptureQueriesContext(connection) as ctx:
                found = get_read_access_results(reader, batch)
            assert len(found) == len(batch[::2])
            return len(ctx.captured_queries)

        # The caller's groups, then the rows.
        assert count(recordings[:2]) == count(recordings) == 2

    def test_refused_direct_row_does_not_fall_through_to_an_extension(self, registries, user, make_user):
        reader = make_user()
        recording = _recording(user)
        _right(recording, user, access_target=reader, apply_middleware=True)
        register_terms_refusal("recordings.recording", lambda obj: True)
        register_read_permission_extension(lambda user, obj, share_token=None: True)

        assert assert_batch_read_parity(reader, [recording]) == {}

    def test_terms_refusal_applies_to_an_extension_grant_and_exempts_the_author(self, registries, user, make_user):
        reader = make_user()
        recording = _recording(user)
        register_terms_refusal("recordings.recording", lambda obj: True)
        register_read_permission_extension(lambda user, obj, share_token=None: DEIDENTIFIED)

        assert assert_batch_read_parity(reader, [recording]) == {}
        assert assert_batch_read_parity(user, [recording]) == {str(recording.pk): DEIDENTIFIED}

    def test_first_granting_extension_decides(self, registries, user, make_user):
        reader = make_user()
        first, second, neither = _recording(user), _recording(user), _recording(user)
        asked_second = []

        def grants_first(user, obj, share_token=None):
            return ReadAccessTerms(granted=obj.pk == first.pk, apply_middleware=True)

        def grants_both(user, obj, share_token=None):
            asked_second.append(obj.pk)
            return obj.pk in (first.pk, second.pk)

        register_read_permission_extension(grants_first)
        register_read_permission_extension(grants_both)

        found = get_read_access_results(reader, [first, second, neither])
        # A plain True from the second grants on the withholding terms, as the per-object resolver reads it.
        assert found == {str(first.pk): DEIDENTIFIED, str(second.pk): DEIDENTIFIED}
        assert asked_second == [second.pk, neither.pk]
        assert_batch_read_parity(reader, [first, second, neither])

    def test_batch_form_answers_in_place_of_the_checker(self, registries, user, make_user):
        reader = make_user()
        direct, granted, denied = _recording(user), _recording(user), _recording(user)
        _right(direct, user, access_target=reader)
        asked = []

        def checker(user, obj, share_token=None):
            return ReadAccessTerms(granted=obj.pk == granted.pk, apply_middleware=True)

        def batch(caller, objects):
            asked.append((caller, [obj.pk for obj in objects]))
            # An integer key, a refusal and an object nobody asked about are each tolerated.
            return {granted.pk: DEIDENTIFIED, str(denied.pk): ReadAccessTerms(granted=False), "0": RAW}

        register_read_permission_extension(checker)
        expected = assert_batch_read_parity(reader, [direct, granted, denied])
        register_read_permission_extension(checker, batch=batch)

        def unreachable(user, obj, share_token=None):
            raise AssertionError("the checker of an extension with a batch form is not called by the batch resolver")

        permissions._READ_EXTENSION_BATCH_FORMS[unreachable] = permissions._READ_EXTENSION_BATCH_FORMS.pop(checker)
        permissions._READ_PERMISSION_EXTENSIONS[permissions._READ_PERMISSION_EXTENSIONS.index(checker)] = unreachable

        found = get_read_access_results(reader, [direct, granted, denied], share_token="presented")
        assert found == expected == {str(direct.pk): RAW, str(granted.pk): DEIDENTIFIED}
        # Asked once, about the objects the direct rows left, as the caller resolved for the batch.
        (caller, pks), *rest = [entry for entry in asked if granted.pk in entry[1]]
        assert rest == []
        assert pks == [granted.pk, denied.pk]
        assert caller == ReadCaller(user=reader, group_ids=(), share_token="presented")

    def test_gate_batch_form_hides_in_place_of_the_gate(self, registries, user, make_user):
        reader = make_user()
        reader.groups.add(group := Group.objects.create(name="readers"))
        shown, hidden = _recording(user), _recording(user)
        for recording in (shown, hidden):
            _right(recording, user, access_target=reader)
        asked = []

        def gate(user, obj, share_token=None):
            return obj.pk == hidden.pk

        register_read_visibility_gate("recordings.recording", gate)
        expected = assert_batch_read_parity(reader, [shown, hidden])

        def hidden_ids(caller, objects):
            asked.append(caller)
            return {hidden.pk}

        def unreachable(user, obj, share_token=None):
            raise AssertionError("a gate with a batch form is not called by the batch resolver")

        gates = permissions._READ_VISIBILITY_GATES["recordings.recording"]
        gates[gates.index(gate)] = unreachable
        register_read_visibility_gate("recordings.recording", unreachable, hidden_ids=hidden_ids)

        assert get_read_access_results(reader, [shown, hidden]) == expected == {str(shown.pk): RAW}
        assert asked == [ReadCaller(user=reader, group_ids=(group.pk,), share_token=None)]

    def test_a_hidden_object_reaches_no_extension(self, registries, user, make_user):
        reader = make_user()
        trashed = _recording(user, deleted_at=timezone.now())
        register_read_permission_extension(lambda user, obj, share_token=None: True)
        register_read_permission_extension(lambda user, obj, share_token=None: True, batch=lambda caller, objects: {})

        assert assert_batch_read_parity(reader, [trashed]) == {}
