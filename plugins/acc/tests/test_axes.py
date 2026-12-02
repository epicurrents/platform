"""Tests for the axis names the acc plugin registers, run under ``plugins.acc.settings_test``."""

import json
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from plugins.acc import axes
from plugins.acc.axes import AXIS_NAMES, SITES
from recordings.modalities import ensure_names_registered
from recordings.processors.channel_labels import classify_channel, registered_channel_names
from recordings.tests.test_channel_patterns import _by_source, _edf, _processed

# Two wrist sensors as an export spells them and as they are stored, and one channel the shipped vocabulary names.
SOURCE = ["leftwrist_x", "leftwrist_y", "leftwrist_z", "rightwrist_x", "rightwrist_y", "rightwrist_z", "ECG"]
SENSORS = ["s_wrist_x", "s_wrist_y", "s_wrist_z", "d_wrist_x", "d_wrist_y", "d_wrist_z", "ECG"]
MODALITIES = ["", "eeg", "acc", "psg"]


def test_ready_registers_every_axis_name():
    assert registered_channel_names() == AXIS_NAMES
    assert len(AXIS_NAMES) == 3 * len(SITES)


def test_the_modality_can_be_declared():
    ensure_names_registered("acc")


class TestNames:
    @pytest.mark.parametrize("name", sorted(AXIS_NAMES))
    def test_every_name_is_stored_as_itself(self, name):
        assert classify_channel(name) == ("acc", name)

    def test_a_limb_site_stands_alone_and_with_either_side(self):
        for site in ("wrist", "ankle", "thigh", "uparm"):
            assert {site, f"d_{site}", f"s_{site}"} <= set(SITES)
        assert not {"d_chest", "s_head", "d_waist"} & set(SITES)

    def test_every_name_leaves_room_for_a_derived_copy(self):
        assert max(len(name) for name in AXIS_NAMES) + len("_orig") <= 16

    @pytest.mark.parametrize(
        ("label", "stored"),
        [
            ("S_Wrist_X", "s_wrist_x"),
            ("swristx", "s_wrist_x"),
            ("CHEST_Z", "chest_z"),
            ("Wrist Y", "wrist_y"),
            ("leftwrist_x", "s_wrist_x"),
            ("RightWrist_Z", "d_wrist_z"),
            ("left ankle y", "s_ankle_y"),
            ("rightthigh_x", "d_thigh_x"),
            ("upperarm_x", "uparm_x"),
            ("leftupperarm_y", "s_uparm_y"),
            ("rightuparm_z", "d_uparm_z"),
        ],
    )
    def test_a_spelling_is_stored_under_its_name(self, label, stored):
        assert classify_channel(label) == ("acc", stored)

    @pytest.mark.parametrize(
        "label",
        [
            "midwrist_x",
            "leftfinger_x",
            "leftwrist_w",
            "leftwrist",
            "leftwrist_xy",
            "Accel X",
            "MISC_1",
            "x",
            "wrist",
            "leftchest_x",
            "l_wrist_x",
        ],
    )
    def test_a_name_outside_the_list_is_not_an_axis(self, label):
        assert classify_channel(label)[0] != "acc"

    def test_the_spelling_table_is_what_the_names_generate(self):
        table = json.loads((Path(axes.__file__).parent / "channel_rules.json").read_text())
        assert table["rules"] == axes.spelling_rules()
        assert {rule["canonical"] for rule in table["rules"]} <= set(AXIS_NAMES)

    def test_a_derived_copy_of_an_axis_is_not_an_axis(self):
        assert classify_channel("d_wrist_x_orig") == ("misc", "d_wrist_x_orig")

    def test_a_channel_map_decides_before_the_registered_names(self):
        class Map:
            def resolve(self, label, unit, transducer):
                return ("misc", "") if label == "wrist_x" else None

        assert classify_channel("wrist_x", channel_map=Map()) == ("misc", "")
        assert classify_channel("wrist_y", channel_map=Map()) == ("acc", "wrist_y")


class TestPass:
    @pytest.mark.parametrize("modality", MODALITIES)
    def test_a_recording_stores_its_axes_whatever_it_is_declared(self, tmp_path, modality):
        result, _ = _processed(tmp_path, SOURCE, modality, keep_reference=modality == "psg")
        stored = _by_source(result)
        assert [stored[label] for label in SOURCE[:-1]] == [("acc", label) for label in SENSORS[:-1]]
        assert stored["ECG"][0] != "acc"

    def test_two_channels_never_store_one_axis(self, tmp_path):
        result, _ = _processed(tmp_path, ["leftwrist_x", "S_Wrist_X", "leftwrist_y"], "")
        labels = [info.label for info in result.signal_infos]
        assert labels.count("s_wrist_x") == 1
        assert sum(label.startswith("MISC_") for label in labels) == 1

    def test_the_axes_keep_their_source_order(self, tmp_path):
        result, _ = _processed(tmp_path, ["rightwrist_z", "leftwrist_x", "chest_y"], "acc")
        assert [info.label for info in result.signal_infos] == ["d_wrist_z", "s_wrist_x", "chest_y"]

    @pytest.mark.parametrize("modality", MODALITIES)
    def test_the_stored_file_reads_back_as_itself_under_any_declaration(self, tmp_path, modality):
        from federation.middleware import DeidentifyEDFHeader
        from recordings.processors.edf import parse_edf_header

        _, stored = _processed(tmp_path, SOURCE, "acc")
        header = stored[: parse_edf_header(stored).header_record_bytes]
        assert DeidentifyEDFHeader(modality=modality, keep_reference=True).transform_header(header) == header

    def test_a_linked_file_is_read_with_its_axes(self, tmp_path):
        from recordings.linked import read_linked_edf

        path = tmp_path / "linked.edf"
        path.write_bytes(_edf(SOURCE))
        result = read_linked_edf(path, path.read_bytes(), modality="")
        assert [info.label for info in result.signal_infos][:6] == SENSORS[:6]

    def test_a_file_of_axes_votes_itself_accelerometry(self, tmp_path):
        from recordings.tasks import _determine_modality

        result, _ = _processed(tmp_path, SOURCE, "")
        assert _determine_modality(result.signal_infos) == "acc"


@pytest.mark.django_db
class TestRederivation:
    def _recording(self, user, tmp_path):
        from django.test import override_settings

        from recordings.tasks import process_recording
        from recordings.tests.test_deidentification_record import _stage

        recording, staging, uploads = _stage(user, tmp_path, _edf(SOURCE))
        with (
            override_settings(RECORDINGS_STAGING_PATH=str(staging), RECORDINGS_UPLOAD_PATH=str(uploads)),
            patch("notifications.tasks.send_push_to_user.delay"),
        ):
            process_recording(recording.pk)
        recording.refresh_from_db()
        return recording

    def _rows(self, recording):
        from recordings.models import SignalInfo

        return {
            row.label: (row.signal_type, row.canonical_label)
            for row in SignalInfo.objects.filter(meta__object_id=str(recording.pk))
        }

    def test_ingest_stores_the_axes_of_an_undeclared_upload(self, user, tmp_path):
        rows = self._rows(self._recording(user, tmp_path))
        assert rows["s_wrist_x"] == ("acc", "s_wrist_x")
        assert not any(label.startswith("MISC_") for label in rows)

    def test_a_refresh_keeps_the_axes(self, user, tmp_path):
        from recordings.metadata import refresh_signal_metadata
        from recordings.models import SignalInfo

        recording = self._recording(user, tmp_path)
        before = self._rows(recording)
        SignalInfo.objects.filter(meta__object_id=str(recording.pk), label="s_wrist_x").update(physical_unit="mV")
        assert refresh_signal_metadata(recording).changed
        assert self._rows(recording) == before

    def test_the_backfill_leaves_the_axes_named(self, user, tmp_path):
        recording = self._recording(user, tmp_path)
        before = self._rows(recording)
        call_command("backfill_canonical_labels", stdout=StringIO())
        assert self._rows(recording) == before


class TestSettings:
    def test_the_spelling_table_stands_beside_a_deployments_own(self, monkeypatch):
        from epicurrents.plugin_loader import apply_plugin_settings

        monkeypatch.setenv("EPICURRENTS_PLUGINS", "acc")
        globs = {"INSTALLED_APPS": [], "RECORDING_CHANNEL_RULES": ["site/rules.json"]}
        apply_plugin_settings(globs)
        assert globs["RECORDING_CHANNEL_RULES"] == ["site/rules.json", "plugins/acc/channel_rules.json"]
        assert "plugins.acc" in globs["INSTALLED_APPS"]

    def test_the_table_is_one_the_check_accepts(self):
        from recordings.processors.channel_labels import site_rule_paths

        assert [path.name for path in site_rule_paths()] == ["channel_rules.json"]
        assert all(path.is_file() for path in site_rule_paths())
