"""The library's batch forms answer as their per-object forms do: the release gate and dataset membership.

``members_hidden_from_caller`` and ``read_via_dataset_batch`` are what ``get_read_access_results`` asks in place of
``member_hidden_from_reader`` and ``can_read_via_dataset`` when a listing decides a page. Each is a second writing
of a load-bearing rule, so these cases run both resolvers over members that each meet one clause of the rules
and assert the same answer, terms included, through the assertion every app shares.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from epicurrents import permissions
from epicurrents.permissions import ReadAccessTerms, can_read_object, get_read_access_results
from epicurrents.system_user import get_system_user
from epicurrents.tests.read_parity import assert_batch_read_parity
from library.browse import readable_ids
from library.item_access import readable_item_refs, user_can_read_item
from library.models import Dataset, DatasetItem
from library.permissions import can_read_via_dataset, read_via_dataset_batch
from library.release import (
    is_dataset_manager,
    managed_dataset_ids,
    member_hidden_from_reader,
    members_hidden_from_caller,
)
from library.tests.test_release import _add, _gated_dataset, _grant, _release
from media.models import MediaFile
from recordings.models import Recording

pytestmark = pytest.mark.django_db

RAW = ReadAccessTerms(granted=True, apply_middleware=False)
DEIDENTIFIED = ReadAccessTerms(granted=True, apply_middleware=True)

CALLERS = ["author", "reader", "manager", "direct", "owner", "meddler", "outsider", "staff", "superuser"]
CALLERS += ["anonymous", "nobody"]
OPEN_TOKEN = "parity-open-set-token"
GATED_TOKEN = "parity-gated-set-token"
DIRECT_TOKEN = "parity-direct-token"
TOKENS = [None, OPEN_TOKEN, f" {OPEN_TOKEN} ", GATED_TOKEN, DIRECT_TOKEN, "not-a-token"]
TOKEN_IDS = ["no-token", "open-set-token", "padded-token", "gated-set-token", "direct-token", "wrong-token"]


def _recording(author, **kwargs):
    defaults = {
        "author": author,
        "stored_name": f"{uuid4().hex.upper()}.edf",
        "file_extension": ".edf",
        "file_size": 1,
        "status": Recording.Status.READY,
        "display_name": "",
    }
    defaults.update(kwargs)
    return baker.make(Recording, **defaults)


def _media(author):
    name = uuid4().hex.upper()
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
    )


@pytest.fixture
def world(make_user, make_superuser):
    """A gated dataset, a pool and ungated datasets around a cast, with members that each meet one clause."""
    callers = {name: make_user() for name in ("author", "reader", "manager", "direct", "owner", "meddler", "outsider")}
    callers["staff"] = make_user(is_staff=True)
    callers["superuser"] = make_superuser()
    callers["anonymous"] = AnonymousUser()
    callers["nobody"] = None
    author, reader, manager, direct = (callers[name] for name in ("author", "reader", "manager", "direct"))
    owner, meddler = callers["owner"], callers["meddler"]
    group = Group.objects.create(name="parity-set-readers")
    reader.groups.add(group)
    system = get_system_user()

    recordings: dict[str, Recording] = {}
    media: dict[str, MediaFile] = {}

    # A gated dataset of its author's own members: the reader holds a read row on it, the manager a write row.
    for name in ("unreleased", "released", "unreleased_direct", "gated_and_open"):
        recordings[name] = _recording(author)
    media["unreleased"], media["released"] = _media(author), _media(author)
    members = [*recordings.values(), *media.values()]
    gated, items = _gated_dataset(author, *members)
    item_of = {id(member): item for member, item in zip(members, items, strict=True)}
    _release(
        gated, *(item_of[id(m)] for m in (recordings["released"], recordings["gated_and_open"], media["released"]))
    )
    _grant(gated, author, target=reader, apply_middleware=True)
    _grant(gated, author, target=manager, can_write=True, apply_middleware=False)
    _grant(gated, author, token=GATED_TOKEN, apply_middleware=True)
    # A direct row does not reach past the gate, and decides the terms once the member is released.
    for name in ("unreleased_direct", "released"):
        _grant(recordings[name], author, target=direct, apply_middleware=False)
    _grant(recordings["released"], author, token=DIRECT_TOKEN, apply_middleware=False)

    # A pool: system-authored recordings the curator's gate controls.
    recordings["pooled_unreleased"], recordings["pooled_released"] = _recording(system), _recording(system)
    pool, pool_items = _gated_dataset(author, recordings["pooled_unreleased"], recordings["pooled_released"])
    Dataset.objects.filter(pk=pool.pk).update(submission_profile="test.pool")
    _release(pool, pool_items[1])
    _grant(pool, author, group=group, apply_middleware=True)

    # A third party's gated dataset controls nothing of someone else's recording.
    recordings["third_party"] = _recording(owner)
    _gated_dataset(meddler, recordings["third_party"])
    _grant(recordings["third_party"], owner, target=reader, apply_middleware=False)

    # A trashed gated dataset hides nothing and conveys nothing.
    recordings["trashed_gate"] = _recording(author)
    trashed, _ = _gated_dataset(author, recordings["trashed_gate"])
    _grant(trashed, author, target=reader, apply_middleware=False)
    Dataset.objects.filter(pk=trashed.pk).update(deleted_at=timezone.now())

    # Ungated datasets: one read through a token, and the rankings between the rows of several datasets.
    open_set = Dataset.objects.create(author=owner, name="parity-open")
    _grant(open_set, owner, token=OPEN_TOKEN, apply_middleware=True)
    _grant(open_set, owner, target=manager, apply_middleware=True)
    recordings["open"] = _recording(owner)
    media["open"] = _media(owner)
    for member in (recordings["open"], media["open"], recordings["gated_and_open"]):
        _add(open_set, member)

    user_set = Dataset.objects.create(author=owner, name="parity-user-row")
    _grant(user_set, owner, target=reader, apply_middleware=False)
    group_set = Dataset.objects.create(author=owner, name="parity-group-row")
    _grant(group_set, owner, group=group, apply_middleware=True)
    raw_group_set = Dataset.objects.create(author=owner, name="parity-raw-group-row")
    raw_group = Group.objects.create(name="parity-raw-readers")
    reader.groups.add(raw_group)
    _grant(raw_group_set, owner, group=raw_group, apply_middleware=False)
    expired_set = Dataset.objects.create(author=owner, name="parity-expired")
    _grant(expired_set, owner, target=reader, apply_middleware=False, expires_at=timezone.now() - timedelta(days=1))

    recordings["user_row_over_group_row"] = _recording(owner)
    for dataset in (user_set, group_set):
        _add(dataset, recordings["user_row_over_group_row"])
    recordings["deidentifying_among_group_rows"] = _recording(owner)
    for dataset in (raw_group_set, group_set):
        _add(dataset, recordings["deidentifying_among_group_rows"])
    recordings["group_row_and_token_row"] = _recording(owner)
    for dataset in (raw_group_set, open_set):
        _add(dataset, recordings["group_row_and_token_row"])
    # Both kinds of row on one dataset: the user row decides, as it does across two.
    both_set = Dataset.objects.create(author=owner, name="parity-both-rows")
    _grant(both_set, owner, target=reader, apply_middleware=False)
    _grant(both_set, owner, group=group, apply_middleware=True)
    recordings["user_and_group_row_on_one_set"] = _recording(owner)
    _add(both_set, recordings["user_and_group_row_on_one_set"])
    recordings["expired"] = _recording(owner)
    _add(expired_set, recordings["expired"])
    recordings["nowhere"] = _recording(owner)

    # Membership is sharing (S-C1). An adder who only reads the member conveys nothing through the reader's raw row;
    # an adder who may share it but reads it de-identified conveys it de-identified; a share row that has expired
    # conveys nothing, and neither does a membership whose adder is gone.
    def _added_by(dataset, member, adder):
        item = _add(dataset, member)
        DatasetItem.objects.filter(pk=item.pk).update(added_by=adder)

    recordings["added_by_a_reader"] = _recording(owner)
    _grant(recordings["added_by_a_reader"], owner, target=meddler, apply_middleware=False)
    _added_by(user_set, recordings["added_by_a_reader"], meddler)
    recordings["added_by_a_de_identified_sharer"] = _recording(owner)
    _grant(recordings["added_by_a_de_identified_sharer"], owner, target=meddler, can_share=True, apply_middleware=True)
    _added_by(user_set, recordings["added_by_a_de_identified_sharer"], meddler)
    recordings["added_by_a_lapsed_sharer"] = _recording(owner)
    _grant(
        recordings["added_by_a_lapsed_sharer"],
        owner,
        target=meddler,
        can_share=True,
        apply_middleware=False,
        expires_at=timezone.now() - timedelta(days=1),
    )
    _added_by(user_set, recordings["added_by_a_lapsed_sharer"], meddler)
    recordings["added_by_nobody"] = _recording(owner)
    _added_by(open_set, recordings["added_by_nobody"], None)

    datasets = [gated, pool, trashed, open_set, user_set, group_set, raw_group_set, expired_set, both_set]
    for dataset in datasets:
        dataset.refresh_from_db()
    return {"callers": callers, "recordings": recordings, "media": media, "datasets": datasets, "gated": gated}


class TestParityOverTheCast:
    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_recordings(self, world, caller, token):
        assert_batch_read_parity(world["callers"][caller], world["recordings"].values(), share_token=token)

    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_media_members(self, world, caller, token):
        assert_batch_read_parity(world["callers"][caller], world["media"].values(), share_token=token)

    @pytest.mark.parametrize("token", [None, OPEN_TOKEN, GATED_TOKEN], ids=["no-token", "open-set-token", "gated"])
    @pytest.mark.parametrize("caller", CALLERS)
    def test_datasets(self, world, caller, token):
        assert_batch_read_parity(world["callers"][caller], world["datasets"], share_token=token)

    def test_reader_gets_each_member_on_the_terms_its_rule_gives(self, world):
        names = {str(recording.pk): name for name, recording in world["recordings"].items()}
        found = assert_batch_read_parity(world["callers"]["reader"], world["recordings"].values())
        assert {names[key]: terms for key, terms in found.items()} == {
            "released": DEIDENTIFIED,
            "gated_and_open": DEIDENTIFIED,
            "pooled_released": DEIDENTIFIED,
            "third_party": RAW,
            "user_row_over_group_row": RAW,
            "user_and_group_row_on_one_set": RAW,
            "deidentifying_among_group_rows": DEIDENTIFIED,
            "group_row_and_token_row": RAW,
            "added_by_a_de_identified_sharer": DEIDENTIFIED,
        }

    def test_manager_reads_unreleased_members_and_a_direct_grantee_does_not(self, world):
        recordings = world["recordings"]
        gated_members = [recordings[name] for name in ("unreleased", "released", "unreleased_direct")]
        manager = assert_batch_read_parity(world["callers"]["manager"], gated_members)
        assert manager == {str(recording.pk): RAW for recording in gated_members}
        direct = assert_batch_read_parity(world["callers"]["direct"], gated_members)
        assert direct == {str(recordings["released"].pk): RAW}

    def test_a_token_reads_an_open_set_and_no_member_of_a_gated_one(self, world):
        names = {str(recording.pk): name for name, recording in world["recordings"].items()}
        found = assert_batch_read_parity(None, world["recordings"].values(), share_token=OPEN_TOKEN)
        assert {names[key]: terms for key, terms in found.items()} == {
            "open": DEIDENTIFIED,
            "group_row_and_token_row": DEIDENTIFIED,
        }
        for token in (GATED_TOKEN, DIRECT_TOKEN):
            assert assert_batch_read_parity(None, world["recordings"].values(), share_token=token) == {}

    def test_a_token_ranks_beside_a_group_row_for_a_signed_in_reader(self, world):
        recording = world["recordings"]["group_row_and_token_row"]
        found = assert_batch_read_parity(world["callers"]["reader"], [recording], share_token=OPEN_TOKEN)
        assert found == {str(recording.pk): DEIDENTIFIED}

    def test_media_members_follow_the_gate(self, world):
        media = world["media"]
        found = assert_batch_read_parity(world["callers"]["reader"], media.values())
        assert found == {str(media["released"].pk): DEIDENTIFIED}
        token = assert_batch_read_parity(None, media.values(), share_token=OPEN_TOKEN)
        assert token == {str(media["open"].pk): DEIDENTIFIED}


class TestBatchFormsAlone:
    """Each batch form against its own per-object form, with nothing else of the resolver in between."""

    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_gate(self, world, caller, token):
        user = world["callers"][caller]
        for objects in (list(world["recordings"].values()), list(world["media"].values())):
            expected = {str(obj.pk) for obj in objects if member_hidden_from_reader(user, obj, token)}
            assert members_hidden_from_caller(permissions._read_caller(user, token), objects) == expected

    @pytest.mark.parametrize("token", TOKENS, ids=TOKEN_IDS)
    @pytest.mark.parametrize("caller", CALLERS)
    def test_dataset_membership(self, world, caller, token):
        user = world["callers"][caller]
        for objects in (list(world["recordings"].values()), list(world["media"].values())):
            expected = {}
            for obj in objects:
                terms = can_read_via_dataset(user, obj, share_token=token)
                if terms.granted:
                    expected[str(obj.pk)] = terms
            assert read_via_dataset_batch(permissions._read_caller(user, token), objects) == expected

    def test_both_are_registered_beside_their_per_object_forms(self):
        assert permissions._READ_GATE_BATCH_FORMS[member_hidden_from_reader] is members_hidden_from_caller
        assert permissions._READ_EXTENSION_BATCH_FORMS[can_read_via_dataset] is read_via_dataset_batch
        for label in ("recordings.recording", "media.mediafile"):
            assert member_hidden_from_reader in permissions._READ_VISIBILITY_GATES[label]

    def test_no_objects_cost_no_query(self, world):
        caller = permissions._read_caller(world["callers"]["reader"])
        with CaptureQueriesContext(connection) as ctx:
            assert members_hidden_from_caller(caller, []) == set()
            assert read_via_dataset_batch(caller, []) == {}
        assert len(ctx.captured_queries) == 0


class TestQueryCount:
    def test_a_page_of_gated_members_costs_what_one_member_costs(self, world):
        """The count does not grow with the members of a batch, released or not."""
        author, reader, gated = world["callers"]["author"], world["callers"]["reader"], world["gated"]

        def count(recordings):
            with CaptureQueriesContext(connection) as ctx:
                found = get_read_access_results(reader, recordings)
            return len(ctx.captured_queries), found

        few = [world["recordings"]["unreleased"], world["recordings"]["released"]]
        count(few)  # The first resolution warms per-process caches, such as content types.
        before, found = count(few)
        assert found == {str(world["recordings"]["released"].pk): DEIDENTIFIED}

        many = list(few)
        for index in range(30):
            recording = _recording(author)
            item = _add(gated, recording)
            if index % 2:
                _release(gated, item)
            many.append(recording)
        after, found = count(many)
        assert len(found) == 16
        assert after == before


SIGNED_IN = [caller for caller in CALLERS if caller not in ("anonymous", "nobody")]


class TestItemRefs:
    """``readable_item_refs`` against ``user_can_read_item``, the same decision for one item."""

    @pytest.mark.parametrize("caller", SIGNED_IN)
    def test_matches_the_per_item_check(self, world, caller):
        user = world["callers"][caller]
        trashed = _recording(world["callers"]["reader"], deleted_at=timezone.now())
        refs = set()
        for objects in (world["recordings"].values(), world["media"].values(), world["datasets"], [trashed]):
            for obj in objects:
                ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
                refs.add((ct.pk, str(obj.pk)))
                refs.add((ct.pk, f"00{obj.pk}"))
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        refs.add((recording_ct.pk, "999999999"))
        modelless = ContentType.objects.create(app_label="gone", model="gone")
        refs.add((modelless.pk, "1"))

        expected = {
            (ct_id, object_id)
            for ct_id, object_id in refs
            if user_can_read_item(user, ContentType.objects.get_for_id(ct_id), object_id)
        }
        assert readable_item_refs(user, refs) == expected

    def test_an_id_no_row_could_have_is_unreadable(self, world):
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        refs = {(recording_ct.pk, "not-a-key"), (recording_ct.pk, "")}
        assert readable_item_refs(world["callers"]["reader"], refs) == set()

    def test_the_count_does_not_grow_with_the_objects_of_a_type(self, world):
        reader, owner = world["callers"]["reader"], world["callers"]["owner"]
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)

        def count(recordings):
            refs = {(recording_ct.pk, str(recording.pk)) for recording in recordings}
            with CaptureQueriesContext(connection) as ctx:
                found = readable_item_refs(reader, refs)
            return len(ctx.captured_queries), len(found)

        few = list(world["recordings"].values())
        count(few)  # The first call warms per-process caches, such as content types.
        before, readable = count(few)
        many = list(few)
        for _ in range(30):
            recording = _recording(owner)
            _grant(recording, owner, target=reader)
            many.append(recording)
        assert count(many) == (before, readable + 30)


class TestManagedDatasets:
    """``managed_dataset_ids`` against ``is_dataset_manager``, the same answer for one dataset."""

    @pytest.mark.parametrize("caller", CALLERS)
    def test_matches_the_per_dataset_answer(self, world, caller):
        user = world["callers"][caller]
        datasets = world["datasets"]
        group = Group.objects.create(name="parity-set-writers")
        for member in ("reader", "direct"):
            world["callers"][member].groups.add(group)
        _grant(datasets[3], world["callers"]["owner"], group=group, can_write=True)
        _grant(
            datasets[4],
            world["callers"]["owner"],
            target=world["callers"]["direct"],
            can_write=True,
            expires_at=timezone.now() - timedelta(days=1),
        )
        expected = {dataset.pk for dataset in datasets if is_dataset_manager(user, dataset)}
        assert managed_dataset_ids(user, datasets) == expected

    def test_one_query_whatever_the_number_of_datasets(self, world):
        reader = world["callers"]["reader"]
        with CaptureQueriesContext(connection) as ctx:
            managed_dataset_ids(reader, world["datasets"])
        assert len(ctx.captured_queries) == 1


class TestBrowserMembers:
    """``readable_ids`` against ``can_read_object``, for the members a dataset's browser is handed.

    The browser decides a whole membership at once: by the dataset's own grant where that conveys the read, in one
    query, and through the batch resolver otherwise. Its rows are the live members no gate hides, so the cases take
    each dataset's recordings, set aside the ones a gate hides from the caller, and ask both.
    """

    @pytest.mark.parametrize("token", [None, OPEN_TOKEN, GATED_TOKEN], ids=["no-token", "open-set-token", "gated"])
    @pytest.mark.parametrize("caller", CALLERS)
    def test_matches_the_per_object_check(self, world, caller, token):
        user = world["callers"][caller]
        user_pk = getattr(user, "pk", None)
        recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
        superuser = bool(getattr(user, "is_superuser", False))
        decided = 0
        for dataset in world["datasets"]:
            keys = DatasetItem.objects.filter(dataset=dataset, content_type=recording_ct).values_list("object_id")
            members = [
                recording
                for recording in Recording.objects.filter(pk__in=[int(key) for (key,) in keys])
                if not permissions._hidden_by_visibility_gate(user=user, obj=recording, share_token=token)
            ]
            expected = {
                recording.pk
                for recording in members
                if superuser
                or (user_pk is not None and recording.author_id == user_pk)
                or can_read_object(user=user, obj=recording, share_token=token)
            }
            rows = [(recording.pk, recording.author_id) for recording in members]
            assert readable_ids(rows, dataset=dataset, user=user, share_token=token) == expected, dataset.name
            decided += len(rows)
        assert decided

    def test_the_count_does_not_grow_with_the_members_read_one_by_one(self, world):
        """A caller the dataset conveys nothing to reads its members by their own rows, in chunks."""
        direct, owner = world["callers"]["direct"], world["callers"]["owner"]
        dataset = Dataset.objects.create(author=owner, name="parity-browsed")

        def member():
            recording = _recording(owner)
            _add(dataset, recording)
            _grant(recording, owner, target=direct)
            return (recording.pk, recording.author_id)

        def count(rows):
            with CaptureQueriesContext(connection) as ctx:
                found = readable_ids(rows, dataset=dataset, user=direct)
            return len(ctx.captured_queries), len(found)

        few = [member() for _ in range(2)]
        count(few)  # The first call warms per-process caches, such as content types.
        before, readable = count(few)
        many = few + [member() for _ in range(30)]
        assert count(many) == (before, readable + 30)
