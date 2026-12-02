"""Tests for registering accelerometer axis names (``channel_labels.register_channel_names`` with type ``acc``).

Core ships no axis name: a deployment registers them, as the acc plugin does, and the names here are invented. The
properties pinned are the ones the type adds to a registered name: two channels never store one axis, the modality is declared at ingest only where a name is registered, and it changes freely after.
"""

import pytest

from recordings.modalities import ModalityError, ensure_names_registered
from recordings.processors.channel_labels import ChannelRuleError, classify_channel
from recordings.tests.test_channel_patterns import _by_source, _processed
from recordings.tests.test_registered_channel_names import register  # noqa: F401

AXES = {"qsite_x": "acc", "qsite_y": "acc"}


@pytest.fixture
def axes(register):  # noqa: F811
    register(AXES)


class TestRegistration:
    def test_no_axis_name_is_shipped(self):
        assert classify_channel("wrist_x")[0] != "acc"
        assert classify_channel("leftwrist_x")[0] != "acc"

    @pytest.mark.usefixtures("axes")
    def test_a_registered_axis_is_typed_acc_and_stored_as_registered(self):
        assert classify_channel("QSite_X") == ("acc", "qsite_x")
        assert classify_channel("qsite_x") == ("acc", "qsite_x")

    @pytest.mark.parametrize("signal_type", ["acc", "eeg", "misc"])
    def test_a_name_of_any_type_leaves_room_for_a_derived_copy(self, register, signal_type):  # noqa: F811
        with pytest.raises(ChannelRuleError, match="_orig"):
            register({"Qsitelongname": signal_type})

    @pytest.mark.usefixtures("axes")
    def test_a_derived_copy_of_an_axis_is_typed_misc(self):
        assert classify_channel("qsite_x_orig") == ("misc", "qsite_x_orig")


@pytest.mark.usefixtures("axes")
class TestPass:
    @pytest.mark.parametrize("modality", ["", "eeg", "acc", "psg"])
    def test_an_axis_is_stored_whatever_the_recording_is_declared(self, tmp_path, modality):
        result, _ = _processed(tmp_path, ["qsite_x", "qsite_y", "ECG"], modality, keep_reference=modality == "psg")
        stored = _by_source(result)
        assert stored["qsite_x"] == ("acc", "qsite_x")
        assert stored["qsite_y"] == ("acc", "qsite_y")

    def test_two_channels_never_store_one_axis(self, tmp_path):
        result, _ = _processed(tmp_path, ["qsite_x", "QSITE_X", "qsite_y"], "")
        labels = [info.label for info in result.signal_infos]
        assert labels.count("qsite_x") == 1
        assert sum(label.startswith("MISC_") for label in labels) == 1

    def test_the_stored_file_reads_back_as_itself(self, tmp_path):
        from federation.middleware import DeidentifyEDFHeader
        from recordings.processors.edf import parse_edf_header

        _, stored = _processed(tmp_path, ["qsite_x", "QSITE_X", "qsite_y", "ECG"], "")
        header = stored[: parse_edf_header(stored).header_record_bytes]
        assert DeidentifyEDFHeader(modality="").transform_header(header) == header


class TestDeclaration:
    def test_the_modality_is_refused_at_ingest_with_no_axis_registered(self):
        with pytest.raises(ModalityError, match="cannot store acc channel names"):
            ensure_names_registered("acc")

    @pytest.mark.usefixtures("axes")
    def test_the_modality_is_declared_once_an_axis_is_registered(self):
        ensure_names_registered("acc")

    def test_a_registered_name_of_another_type_does_not_open_the_modality(self, register):  # noqa: F811
        register({"Zqmark": "trig"})
        with pytest.raises(ModalityError):
            ensure_names_registered("acc")

    @pytest.mark.parametrize("modality", ["", "eeg", "psg", "meg"])
    def test_other_modalities_need_no_registration(self, modality):
        ensure_names_registered(modality)
