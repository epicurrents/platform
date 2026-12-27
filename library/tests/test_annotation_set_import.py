"""The annotation-set import: what the file may hold, how recordings pair, what is written, and a second run.

The finding code comes from a vocabulary registered here, since the platform's own sets carry no findings and
HED-SCORE is a plugin the platform suite runs without.
"""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from model_bakery import baker

from activity.models import Activity, ObjectChangeLog
from annotations.annotation_sets import ANNOTATION_SET_STANDARD
from annotations.models import Code, Event, Label
from annotations.vocabularies import register_vocabulary, unregister_vocabulary
from epicurrents.models import AccessRight
from epicurrents.system_user import get_system_user
from library.annotation_set_import import ImportRefused, load_sets
from library.models import Dataset
from library.tests.test_release import _add, _grant, _recording, _release

pytestmark = pytest.mark.django_db

FINDING = "test.finding"
OPEN = "test.open"
FILE_NAME = "zq7-subject.edf"
SEIZURE = {"start": 4, "duration": 3, "codes": {FINDING: "seizure"}}
LATER = {"start": 20, "duration": 5, "codes": {FINDING: "seizure"}}


@pytest.fixture(autouse=True)
def _vocabularies():
    def validate(value, meta):
        if value != "seizure" or meta != {"release": "1"}:
            raise ValueError(f"{value!r} refused")

    register_vocabulary(
        FINDING, label="Finding", validator=validate, confined=True, write_meta=lambda: {"release": "1"}
    )
    register_vocabulary(OPEN, label="Open", validator=lambda value, meta: None)
    yield
    unregister_vocabulary(FINDING)
    unregister_vocabulary(OPEN)


@pytest.fixture
def recording(user):
    return _recording(user, original_name=FILE_NAME)


@pytest.fixture
def dataset(user, recording):
    dataset = Dataset.objects.create(author=user, name="published")
    _add(dataset, recording)
    return dataset


def _run(tmp_path, dataset, recordings, *extra):
    path = tmp_path / "sets.json"
    path.write_text(json.dumps({"recordings": recordings}), encoding="utf-8")
    out = StringIO()
    call_command("import_annotation_sets", dataset.object_hash, str(path), *extra, stdout=out)
    return out.getvalue()


def _report(tmp_path, dataset, recordings, *extra):
    return json.loads(_run(tmp_path, dataset, recordings, "--format", "json", *extra))


def _in_set(model, code):
    return model.objects.filter(codes__standard=ANNOTATION_SET_STANDARD, codes__value=code)


class TestFile:
    @pytest.mark.parametrize(
        "raw",
        [
            [],
            {},
            {"recordings": []},
            {"recordings": {}, "note": "text"},
            {"recordings": {"a.edf": {}}},
            {"recordings": {"": {"rater-a": []}}},
            {"recordings": {"a.edf": {"Dr Smith": []}}},
            {"recordings": {"a.edf": {"rater-a": {}}}},
            {"recordings": {"a.edf": {"rater-a": [{"start": 1}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "name": "typed"}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "start": -1}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "start": True}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "start": float("nan")}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "duration": "3"}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {}}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {FINDING: "other"}}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {FINDING: ["seizure"]}}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {OPEN: "typed text"}}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {"unregistered": "x"}}]}}},
            {"recordings": {"a.edf": {"rater-a": [{**SEIZURE, "codes": {ANNOTATION_SET_STANDARD: "rater-b"}}]}}},
            {"recordings": {"a.edf": {"rater-a": [SEIZURE, SEIZURE]}}},
        ],
    )
    def test_refused(self, raw):
        with pytest.raises(ImportRefused):
            load_sets(raw)

    def test_a_repeated_key_is_refused(self, tmp_path, dataset):
        path = tmp_path / "sets.json"
        path.write_text('{"recordings": {"a.edf": {"rater-a": [], "rater-a": []}}}', encoding="utf-8")
        with pytest.raises(CommandError, match="twice"):
            call_command("import_annotation_sets", dataset.object_hash, str(path))


class TestWriting:
    def test_each_set_is_a_label_and_its_events(self, tmp_path, dataset, recording):
        _run(tmp_path, dataset, {FILE_NAME: {"rater-a": [LATER, SEIZURE], "rater-b": [SEIZURE]}})

        assert _in_set(Label, "rater-a").get().name == "Rater A"
        events = list(_in_set(Event, "rater-a").order_by("timestamp"))
        assert [(e.timestamp, e.duration, e.name) for e in events] == [(4, 3, "seizure"), (20, 5, "seizure")]
        assert {e.author for e in events} == {get_system_user()}
        assert {e.target_object for e in events} == {recording}
        assert events[0].codes.get(standard=FINDING).meta == {"release": "1"}
        assert _in_set(Event, "rater-b").count() == 1

    def test_an_empty_set_is_a_label_alone(self, tmp_path, dataset):
        report = _report(tmp_path, dataset, {FILE_NAME: {"rater-a": []}})
        assert report["sets"] == {"rater-a": {"recordings": 1, "empty": 1, "events": 0}}
        assert _in_set(Label, "rater-a").count() == 1
        assert not Event.objects.exists()

    def test_a_dry_run_writes_nothing(self, tmp_path, dataset):
        assert _report(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE]}}, "--dry-run")["sets_written"] == 1
        assert not Label.objects.exists() and not Event.objects.exists()
        assert not Activity.objects.filter(verb="library.dataset.annotation_sets.import").exists()

    def test_a_deidentified_reader_is_served_the_codes_and_no_name(
        self, tmp_path, dataset, recording, make_user, client
    ):
        _run(tmp_path, dataset, {FILE_NAME: {"rater-b": [SEIZURE]}})
        reader = make_user()
        _grant(recording, recording.author, target=reader, apply_middleware=True)
        client.force_login(reader)
        rows = client.get(
            "/annotations/api/v1/events/",
            {
                "target_content_type_id": AccessRight.objects.get(access_target=reader).content_type_id,
                "target_object_id": recording.stored_name.split(".")[0],
            },
        ).json()
        event = (rows["items"] if isinstance(rows, dict) else rows)[0]
        assert event["name"] == "" and event["text_withheld"] is True
        assert {c["standard"]: c["value"] for c in event["codes"]} == {
            FINDING: "seizure",
            ANNOTATION_SET_STANDARD: "rater-b",
        }

    def test_events_past_the_end_are_counted(self, tmp_path, dataset, recording):
        baker.make("recordings.RecordingMeta", content_object=recording, duration=21.0)
        assert _report(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE, LATER]}})["events_past_end"] == 1


class TestSecondRun:
    def test_the_same_sets_are_left_alone(self, tmp_path, dataset):
        sets = {FILE_NAME: {"rater-a": [SEIZURE, LATER], "rater-b": []}}
        _run(tmp_path, dataset, sets)
        before = set(Event.objects.values_list("pk", flat=True)) | set(Label.objects.values_list("pk", flat=True))
        report = _report(tmp_path, dataset, sets)
        assert (report["sets_written"], report["sets_unchanged"]) == (0, 2)
        assert before == set(Event.objects.values_list("pk", flat=True)) | set(
            Label.objects.values_list("pk", flat=True)
        )

    def test_a_different_set_stops_the_whole_run(self, tmp_path, dataset):
        _run(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE]}})
        with pytest.raises(CommandError, match="--replace"):
            _run(tmp_path, dataset, {FILE_NAME: {"rater-a": [LATER], "rater-b": [LATER]}})
        assert Event.objects.get().timestamp == 4
        assert not _in_set(Label, "rater-b").exists()

    def test_replace_touches_only_the_set_that_differs(self, tmp_path, dataset, recording, user):
        _run(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE], "rater-b": [SEIZURE]}})
        own = baker.make(Event, author=user, target_object=recording, object_hash="F" * 32, timestamp=1)
        Code.objects.create(annotation=own, standard=ANNOTATION_SET_STANDARD, value="rater-a")
        kept = _in_set(Event, "rater-b").get()

        report = _report(tmp_path, dataset, {FILE_NAME: {"rater-a": [LATER], "rater-b": [SEIZURE]}}, "--replace")

        assert (report["sets_written"], report["sets_replaced"], report["sets_unchanged"]) == (1, 1, 1)
        assert _in_set(Event, "rater-a").exclude(author=user).get().timestamp == 20
        assert _in_set(Event, "rater-b").get() == kept
        assert Event.objects.filter(pk=own.pk).exists()
        assert (
            not Code.objects.exclude(object_id__in=[str(pk) for pk in Event.objects.values_list("pk", flat=True)])
            .filter(standard=FINDING)
            .exists()
        )


class TestPairing:
    def test_unmatched_and_ambiguous_names_are_not_written(self, tmp_path, dataset, user):
        for index in (1, 2):
            _add(dataset, _recording(user, index=index, original_name="twice.edf"))
        report = _report(tmp_path, dataset, {"nowhere.edf": {"rater-a": []}, "twice.edf": {"rater-a": []}})
        assert (report["unmatched"], report["ambiguous"], report["sets_written"]) == (1, 1, 0)

    def test_another_authors_recording_is_not_paired(self, tmp_path, dataset, make_user):
        _add(dataset, _recording(make_user(), index=1, original_name="theirs.edf"))
        report = _report(tmp_path, dataset, {"theirs.edf": {"rater-a": []}})
        assert (report["matched"], report["members_not_controlled"]) == (0, 1)

    def test_a_released_member_is_left_alone(self, tmp_path, dataset):
        _release(dataset, dataset.items.get())
        report = _report(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE]}})
        assert (report["fixed"], report["sets_written"]) == (1, 0)
        assert not Label.objects.exists()

    @pytest.mark.parametrize("how", ["released", "pooled"])
    def test_a_member_another_dataset_holds_fixed_is_left_alone(self, tmp_path, dataset, recording, user, how):
        other = Dataset.objects.create(author=user, name="other")
        item = _add(other, recording)
        if how == "released":
            _release(other, item)
        else:
            Dataset.objects.filter(pk=other.pk).update(submission_profile="profile")
        report = _report(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE]}})
        assert (report["fixed"], report["sets_written"]) == (1, 0)
        assert not Label.objects.exists()

    def test_a_pool_is_refused(self, tmp_path, dataset):
        Dataset.objects.filter(pk=dataset.pk).update(submission_profile="profile")
        with pytest.raises(CommandError, match="submission pool"):
            _run(tmp_path, dataset, {FILE_NAME: {"rater-a": []}})


def test_the_trail_records_counts_and_rows_and_nothing_names_the_file(tmp_path, dataset):
    get_system_user()  # created here, so its own row is not among the run's
    output = _run(tmp_path, dataset, {FILE_NAME: {"rater-a": [SEIZURE]}, "nowhere-zq7.edf": {"rater-a": []}})
    activity = Activity.objects.get(verb="library.dataset.annotation_sets.import")
    assert activity.metadata["sets"] == {"rater-a": {"recordings": 1, "empty": 0, "events": 1}}
    # A label, an event, the label's code and the event's two.
    assert ObjectChangeLog.objects.filter(activity=activity).count() == 5
    assert "zq7" not in output + json.dumps(activity.metadata)
