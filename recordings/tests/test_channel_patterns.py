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
