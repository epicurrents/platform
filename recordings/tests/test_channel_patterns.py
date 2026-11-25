"""Tests for stored channel names registered as a pattern (``channel_patterns.register_channel_patterns``).

The properties pinned here are the ones a contact name needs before the pass may read it: a
pattern is read only under the modality it is registered for, a match reads back as itself, a
collision with a scalp name is decided by the declaration rather than the label, and the
recording's record seals which patterns were in force. The pattern is invented for the tests; the
platform ships none.
"""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.apps import apps
from django.core.management import call_command

from recordings.deidentification_record import DEIDENTIFICATION_RECORD_KEY
from recordings.processors import channel_patterns
from recordings.processors.channel_labels import ChannelRuleError
from recordings.processors.channel_patterns import pattern_name

# Shaft letters, an optional lower-case structure suffix, then the contact number.
CONTACT = r"[A-Z]{1,4}[a-z]{0,2}[0-9]{1,2}"


@pytest.fixture
def register(monkeypatch):
    """Register patterns into copies of the tables, restored after the test, as ``ready()`` would."""
    for attr in ("_REGISTERED_PATTERNS", "_COMPILED_PATTERNS"):
        monkeypatch.setattr(channel_patterns, attr, dict(getattr(channel_patterns, attr)))

    def _register(patterns):
        with patch.object(apps, "ready", False):
            channel_patterns.register_channel_patterns(patterns)

    return _register


@pytest.fixture
def contacts(register):
    register({CONTACT: "seeg"})


@pytest.mark.usefixtures("contacts")
class TestReading:
    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            ("LA1", "LA1"),
            ("RHc12", "RHc12"),
            ("LINM3", "LINM3"),
            ("EEG LA1", "LA1"),
            ("EEG LA1-Ref", "LA1"),
            ("LA1 Ref", "LA1"),
            ("LA1+", "LA1"),
            ("LA1-LA2", "LA1-LA2"),
            ("A1-A2", "A1-A2"),
            ("C3", "C3"),
        ],
    )
    def test_a_contact_resolves_under_the_declared_modality(self, label, expected):
        assert pattern_name(label, "seeg") == ("seeg", expected)

    @pytest.mark.parametrize("modality", ["", "eeg", "psg", "meg"])
    def test_an_undeclared_recording_is_never_read_against_a_pattern(self, modality):
        assert pattern_name("LA1", modality) is None
        assert pattern_name("C3", modality) is None

    @pytest.mark.parametrize("label", ["LA1", "RHc12", "LA1-LA2", "A1-A2"])
    def test_a_stored_contact_reads_back_as_itself(self, label):
        _, stored = pattern_name(label, "seeg")
        assert pattern_name(stored, "seeg") == ("seeg", stored)

    @pytest.mark.parametrize(
        "label",
        [
            "la1",
            "Photic",
            "MISC_1",
            "LA1_orig",
            "LA1-Photic",
            "LA1-LA2-LA3",
            "LINMab12-LINMab13",
        ],
    )
    def test_a_label_no_pattern_admits_as_a_stored_name_is_not_a_contact(self, label):
        assert pattern_name(label, "seeg") is None

    def test_nothing_is_read_without_a_registration(self, monkeypatch):
        monkeypatch.setattr(channel_patterns, "_REGISTERED_PATTERNS", {})
        monkeypatch.setattr(channel_patterns, "_COMPILED_PATTERNS", {})
        assert pattern_name("LA1", "seeg") is None


class TestAdmissibility:
    def test_a_match_too_long_for_the_label_field_with_the_copy_suffix_is_not_stored(self, register):
        register({r"[A-Z]+[0-9]+": "seeg"})
        assert pattern_name("ABCDEFGHIJ1", "seeg") == ("seeg", "ABCDEFGHIJ1")
        assert pattern_name("ABCDEFGHIJK1", "seeg") is None

    def test_a_match_the_parser_would_strip_is_not_stored(self, register):
        register({r"[A-Z]+[0-9]+": "seeg"})
        assert pattern_name("EEG1", "seeg") is None


class TestRegistration:
    @pytest.mark.parametrize(
        ("pattern", "signal_type"),
        [
            ("", "seeg"),
            ("[A-Z", "seeg"),
            (".*", "seeg"),
            (r"\w+", "seeg"),
            (r"[A-Z]+_?[0-9]*", "seeg"),
            ("[A-Za-z]+", "seeg"),
            (CONTACT, "eeg"),
            (CONTACT, "meg"),
            (CONTACT, "misc"),
        ],
    )
    def test_a_pattern_too_wide_or_of_another_type_is_refused(self, register, pattern, signal_type):
        with pytest.raises(ChannelRuleError):
            register({pattern: signal_type})
        assert pattern not in channel_patterns.registered_channel_patterns()

    def test_registering_the_same_pattern_again_is_a_no_op(self, register):
        register({CONTACT: "seeg"})
        register({CONTACT: "seeg"})
        assert channel_patterns.registered_channel_patterns() == {CONTACT: "seeg"}

    def test_registration_after_the_app_registry_is_ready_is_refused(self):
        with pytest.raises(RuntimeError):
            channel_patterns.register_channel_patterns({CONTACT: "seeg"})
        assert channel_patterns.registered_channel_patterns() == {}

    def test_nothing_is_registered_by_default(self):
        assert channel_patterns.registered_channel_patterns() == {}


@pytest.mark.django_db
class TestRecord:
    def test_the_ready_row_seals_the_registered_patterns(self, register, user, tmp_path):
        from recordings.tests.test_deidentification_record import _final_row, _ingest

        register({CONTACT: "seeg"})
        recording = _ingest(user, tmp_path)
        record = _final_row(recording).extra_payload[DEIDENTIFICATION_RECORD_KEY]
        assert record["project_channel_patterns"] == {CONTACT: "seeg"}

    def test_the_report_names_the_patterns_in_force(self, register):
        register({CONTACT: "seeg"})
        out = StringIO()
        call_command("deidentification_report", "--format", "json", stdout=out)
        assert json.loads(out.getvalue())["current"]["project_channel_patterns"] == {CONTACT: "seeg"}
        out = StringIO()
        call_command("deidentification_report", stdout=out)
        assert f"Registered channel patterns now: {CONTACT}=seeg" in out.getvalue()


# The synthetic implant: three shafts, two of them named like scalp electrodes at one contact.
IMPLANT = ["EEG LA1-Ref", "EEG LA2-Ref", "RHc1", "RHc2", "LINM12", "A1", "C3", "ECG"]
CONTACTS = ["LA1", "LA2", "RHc1", "RHc2", "LINM12", "A1", "C3"]


def _edf(labels):
    from recordings.tests.test_edf_processor import _make_edf_data, _make_edf_header
    from recordings.tests.test_registered_channel_names import _signal

    signals = [_signal(label, unit="mV" if label == "ECG" else "uV") for label in labels]
    return _make_edf_header(signals=signals) + _make_edf_data(signals)


def _processed(tmp_path, labels, modality, **kwargs):
    """Run the ingest pass over an EDF of *labels*, returning the result and the stored bytes."""
    from recordings.processors.edf import process_edf_file

    path = tmp_path / "implant.edf"
    path.write_bytes(_edf(labels))
    result = process_edf_file(path, modality=modality, **kwargs)
    return result, path.read_bytes()


def _by_source(result):
    return {info.source_label: (info.signal_type, info.label) for info in result.signal_infos}


@pytest.mark.usefixtures("contacts")
class TestPass:
    def test_a_declared_recording_stores_its_contacts(self, tmp_path):
        result, _ = _processed(tmp_path, IMPLANT, "seeg")
        stored = _by_source(result)
        assert [stored[label] for label in IMPLANT[:-1]] == [("seeg", name) for name in CONTACTS]
        assert stored["ECG"][0] != "seeg"

    def test_an_undeclared_recording_is_read_as_before(self, tmp_path):
        result, _ = _processed(tmp_path, IMPLANT, "")
        stored = _by_source(result)
        assert stored["C3"] == ("eeg", "C3")
        for label in ("EEG LA1-Ref", "RHc1", "LINM12"):
            assert stored[label][1].startswith("MISC_")
        assert not any(kind == "seeg" for kind, _ in stored.values())

    def test_a_declaration_without_a_registration_stores_no_contact(self, tmp_path, monkeypatch):
        monkeypatch.setattr(channel_patterns, "_REGISTERED_PATTERNS", {})
        monkeypatch.setattr(channel_patterns, "_COMPILED_PATTERNS", {})
        result, _ = _processed(tmp_path, IMPLANT, "seeg")
        assert _by_source(result)["RHc1"][1].startswith("MISC_")

    def test_two_channels_never_store_one_contact(self, tmp_path):
        result, _ = _processed(tmp_path, ["LA1", "EEG LA1-Ref", "LA2"], "seeg")
        labels = [info.label for info in result.signal_infos]
        assert labels.count("LA1") == 1
        assert sum(label.startswith("MISC_") for label in labels) == 1

    def test_a_derivation_of_two_contacts_is_kept_with_or_without_keep_reference(self, tmp_path):
        for keep_reference in (False, True):
            result, _ = _processed(tmp_path, ["LA1-LA2", "LA2-LA3"], "seeg", keep_reference=keep_reference)
            assert sorted(info.label for info in result.signal_infos) == ["LA1-LA2", "LA2-LA3"]

    def test_the_stored_file_reads_back_as_itself_under_the_declaration(self, tmp_path):
        from federation.middleware import DeidentifyEDFHeader
        from recordings.processors.edf import parse_edf_header

        _, stored = _processed(tmp_path, IMPLANT, "seeg")
        size = parse_edf_header(stored).header_record_bytes
        header = stored[:size]
        assert DeidentifyEDFHeader(modality="seeg", keep_reference=True).transform_header(header) == header

    def test_read_without_the_declaration_the_contacts_are_renamed(self, tmp_path):
        # Why the serving pipeline passes the recording's modality, and why it cannot change after ingest.
        from federation.middleware import DeidentifyEDFHeader
        from recordings.processors.edf import parse_edf_header, parse_signal_infos

        _, stored = _processed(tmp_path, IMPLANT, "seeg")
        header = stored[: parse_edf_header(stored).header_record_bytes]
        served = DeidentifyEDFHeader(keep_reference=True).transform_header(header)
        labels = [info.label for info in parse_signal_infos(served, parse_edf_header(served))]
        assert "RHc1" not in labels

    def test_a_linked_file_is_read_under_its_declaration(self, tmp_path):
        from recordings.linked import read_linked_edf

        path = tmp_path / "linked.edf"
        path.write_bytes(_edf(IMPLANT))
        result = read_linked_edf(path, path.read_bytes(), modality="seeg")
        assert [info.label for info in result.signal_infos][:-1] == CONTACTS


def _header_pass(pipeline):
    from federation.middleware import DeidentifyEDFHeader

    return next(stage for stage in pipeline._middlewares if isinstance(stage, DeidentifyEDFHeader))


@pytest.mark.django_db
class TestServing:
    @pytest.mark.parametrize("modality", ["seeg", "eeg", ""])
    def test_the_serve_pipeline_reads_under_the_recording_modality(self, user, modality):
        from model_bakery import baker

        from recordings.api.v1.ninja import _build_serve_pipeline
        from recordings.models import Recording

        recording = baker.make(Recording, author=user, modality=modality)
        assert _header_pass(_build_serve_pipeline(recording)).modality == modality

    def test_the_size_computation_reads_under_none(self):
        from recordings.api.v1.ninja import _build_serve_pipeline

        assert _header_pass(_build_serve_pipeline(None)).modality == ""


@pytest.mark.django_db
class TestReport:
    def _seeg_recording(self, user, tmp_path):
        from django.test import override_settings

        from recordings.models import Recording
        from recordings.tasks import process_recording
        from recordings.tests.test_deidentification_record import _stage

        recording, staging, uploads = _stage(user, tmp_path, _edf(IMPLANT))
        Recording.objects.filter(pk=recording.pk).update(modality="seeg")
        with (
            override_settings(RECORDINGS_STAGING_PATH=str(staging), RECORDINGS_UPLOAD_PATH=str(uploads)),
            patch("notifications.tasks.send_push_to_user.delay"),
        ):
            process_recording(recording.pk)
        recording.refresh_from_db()
        return recording

    def _flags(self):
        out = StringIO()
        call_command("deidentification_report", "--format", "json", stdout=out)
        return {row["hash"]: row["registered_names_differ"] for row in json.loads(out.getvalue())["recordings"]}

    def test_a_declared_recording_sealed_under_other_patterns_is_flagged(self, register, user, tmp_path):
        register({CONTACT: "seeg"})
        recording = self._seeg_recording(user, tmp_path)
        stem = recording.stored_name.split(".", 1)[0]
        assert self._flags()[stem] is False
        channel_patterns._REGISTERED_PATTERNS.clear()
        assert self._flags()[stem] is True

    def test_an_undeclared_recording_is_not_flagged_for_patterns(self, register, user, tmp_path):
        from recordings.tests.test_deidentification_record import _ingest

        register({CONTACT: "seeg"})
        recording = _ingest(user, tmp_path)
        channel_patterns._REGISTERED_PATTERNS.clear()
        assert self._flags()[recording.stored_name.split(".", 1)[0]] is False


@pytest.mark.django_db
class TestRederivation:
    def _rows(self, recording):
        from recordings.models import SignalInfo

        return {
            row.label: (row.signal_type, row.canonical_label)
            for row in SignalInfo.objects.filter(meta__object_id=str(recording.pk))
        }

    def test_a_refresh_keeps_the_contacts(self, register, user, tmp_path):
        from recordings.metadata import refresh_signal_metadata
        from recordings.models import SignalInfo

        register({CONTACT: "seeg"})
        recording = TestReport()._seeg_recording(user, tmp_path)
        before = self._rows(recording)
        assert before["RHc1"] == ("seeg", "RHc1")
        # Drift a row so the refresh rewrites them all from the stored file.
        SignalInfo.objects.filter(meta__object_id=str(recording.pk), label="RHc1").update(physical_unit="mV")
        assert refresh_signal_metadata(recording).changed
        assert self._rows(recording) == before

    def test_the_backfill_leaves_the_contacts_named(self, register, user, tmp_path):
        register({CONTACT: "seeg"})
        recording = TestReport()._seeg_recording(user, tmp_path)
        before = self._rows(recording)
        call_command("backfill_canonical_labels", stdout=StringIO())
        assert self._rows(recording) == before


# Contacts out of shaft and number order, with a scalp-like name, a derivation, a lead, an unresolved
# channel and the annotation channel among them. Distinct sample counts exercise the mixed-rate offsets.
SCRAMBLED = [
    {"label": "RHc2", "sample_count": 4},
    {"label": "EEG LA10-Ref", "sample_count": 8},
    {"label": "ECG", "sample_count": 2},
    {"label": "LA2", "sample_count": 6},
    {"label": "EDF Annotations", "sample_count": 32},
    {"label": "LINM12", "sample_count": 8},
    {"label": "xyz", "sample_count": 4},
    {"label": "RHc1", "sample_count": 6},
    {"label": "LA1-LA2", "sample_count": 8},
    {"label": "LA1", "sample_count": 2},
]
SCRAMBLED_STORED = ["LA1", "LA1-LA2", "LA2", "LA10", "LINM12", "RHc1", "RHc2", "ECG", "MISC_1", "EDF Annotations"]


def _scrambled(tmp_path, *, bdf=False):
    from recordings.tests.test_channel_order import _patterned_record
    from recordings.tests.test_edf_processor import _make_edf_header

    signals = [dict(s) for s in SCRAMBLED]
    if bdf:
        signals[4]["label"] = "BDF Annotations"
    header = _make_edf_header(
        version=(bytes([0xFF]) + b"BIOSEMI") if bdf else b"0       ",
        reserved="BDF+C" if bdf else "EDF+C",
        n_records=3,
        signals=signals,
    )
    path = tmp_path / ("implant.bdf" if bdf else "implant.edf")
    path.write_bytes(header + _patterned_record(signals, 3 if bdf else 2) * 3)
    return path


class TestContactOrderRank:
    def test_shafts_alphabetically_then_contacts_by_number(self):
        from recordings.processors.channel_labels import contact_order_rank

        labels = ["RHc2", "LA10", "LINM1", "LA2-LA3", "RHa1", "LA2", "LA1"]
        assert sorted(labels, key=contact_order_rank) == ["LA1", "LA2", "LA2-LA3", "LA10", "LINM1", "RHa1", "RHc2"]

    def test_shafts_differing_in_case_alone_stay_apart(self):
        # Patterns are case-sensitive, so these are two shafts; the order between them is still fixed.
        from recordings.processors.channel_labels import contact_order_rank

        assert sorted(["la1", "LA2", "la2", "LA1"], key=contact_order_rank) == ["LA1", "LA2", "la1", "la2"]


@pytest.mark.usefixtures("contacts")
class TestOrder:
    def test_a_declared_recording_stores_its_contacts_by_shaft_then_number(self, tmp_path):
        from recordings.processors.edf import parse_edf_header, parse_signal_infos, process_edf_file

        path = _scrambled(tmp_path)
        result = process_edf_file(path, modality="seeg")
        stored = path.read_bytes()
        assert [info.label for info in parse_signal_infos(stored, parse_edf_header(stored))] == SCRAMBLED_STORED
        assert [info.label for info in result.signal_infos] == SCRAMBLED_STORED

    @pytest.mark.parametrize("bdf", [False, True])
    def test_samples_move_bit_exactly(self, tmp_path, bdf):
        from recordings.processors.edf import parse_edf_header, parse_signal_infos, process_edf_file
        from recordings.tests.test_channel_order import _channel_bytes

        width = 3 if bdf else 2
        path = _scrambled(tmp_path, bdf=bdf)
        original = path.read_bytes()
        result = process_edf_file(path, modality="seeg")
        stored = path.read_bytes()
        source_header = parse_edf_header(original)
        source_infos = parse_signal_infos(original, source_header)
        source = _channel_bytes(original, source_header, source_infos, width)
        stored_header = parse_edf_header(stored)
        moved = _channel_bytes(stored, stored_header, parse_signal_infos(stored, stored_header), width)
        for info in result.signal_infos:
            assert moved[info.label] == source[source_infos[info.source_index].label], info.label

    def test_the_ordered_file_is_left_alone_when_processed_again(self, tmp_path):
        from recordings.processors.edf import process_edf_file

        path = _scrambled(tmp_path)
        process_edf_file(path, modality="seeg")
        ordered = path.read_bytes()
        result = process_edf_file(path, modality="seeg")
        assert path.read_bytes() == ordered
        assert [info.source_index for info in result.signal_infos] == list(range(len(SCRAMBLED)))

    def test_an_undeclared_recording_keeps_the_names_in_their_source_order(self, tmp_path):
        from recordings.processors.edf import process_edf_file

        result = process_edf_file(_scrambled(tmp_path), modality="")
        unresolved = [info.source_index for info in result.signal_infos if info.label.startswith("MISC_")]
        assert unresolved == sorted(unresolved)
        assert not any(info.signal_type == "seeg" for info in result.signal_infos)
