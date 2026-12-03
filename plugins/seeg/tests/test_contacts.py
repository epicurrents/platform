"""Tests for the contact pattern the seeg plugin registers, run under ``plugins.seeg.settings_test``."""

import pytest

from plugins.seeg.contacts import CONTACT_PATTERN
from recordings.processors.channel_patterns import pattern_name, registered_channel_patterns
from recordings.tests.test_channel_patterns import _by_source, _processed

# A synthetic implant with the auxiliary channels a stereo-EEG file records beside its contacts.
IMPLANT = ["RHc2", "EEG LA10-Ref", "ECG1", "LA2", "SpO2", "LINM12", "DC1", "RHc1", "LA1-LA2", "LA1", "C3"]
STORED_CONTACTS = ["C3", "LA1", "LA1-LA2", "LA2", "LA10", "LINM12", "RHc1", "RHc2"]
AUXILIARY = ["ECG1", "SpO2", "DC1"]


def test_ready_registers_the_contact_pattern():
    assert registered_channel_patterns() == {CONTACT_PATTERN: "seeg"}


class TestPattern:
    @pytest.mark.parametrize(
        "label", ["LA1", "LA10", "RHc12", "LINM3", "A1", "C3", "E1", "ABCDEFGH99", "EEG LA1-Ref", "LA1-LA2"]
    )
    def test_a_contact_is_read_as_one(self, label):
        assert pattern_name(label, "seeg") is not None

    @pytest.mark.parametrize(
        "label",
        ["ECG1", "Ecg1", "EKG2", "EMG1", "EOG1", "DC1", "dc12", "AUX3", "SpO2", "SPO2", "LA1-ECG1", "DC1-DC2"],
    )
    def test_a_numbered_auxiliary_channel_is_not_a_contact(self, label):
        assert pattern_name(label, "seeg") is None

    @pytest.mark.parametrize("label", ["A'1", "LA01", "LA0", "LA100", "la1", "ABCDEFGHI1", "LA", "1"])
    def test_a_name_outside_the_pattern_is_not_a_contact(self, label):
        assert pattern_name(label, "seeg") is None

    @pytest.mark.parametrize("modality", ["", "eeg", "psg"])
    def test_an_undeclared_recording_reads_no_contact(self, modality):
        assert pattern_name("LA1", modality) is None


class TestPass:
    def test_a_declared_recording_stores_its_contacts_in_order(self, tmp_path):
        result, _ = _processed(tmp_path, IMPLANT, "seeg")
        contacts = [info.label for info in result.signal_infos if info.signal_type == "seeg"]
        assert contacts == STORED_CONTACTS

    def test_the_auxiliary_channels_are_not_stored_as_contacts(self, tmp_path):
        result, _ = _processed(tmp_path, IMPLANT, "seeg")
        stored = _by_source(result)
        assert all(stored[label][0] != "seeg" for label in AUXILIARY)

    def test_an_undeclared_recording_stores_no_contact(self, tmp_path):
        result, _ = _processed(tmp_path, IMPLANT, "")
        assert not any(info.signal_type == "seeg" for info in result.signal_infos)
