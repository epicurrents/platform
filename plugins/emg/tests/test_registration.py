"""Tests for what the emg plugin registers, run under ``plugins.emg.settings_test``."""

import sys
import types

from plugins.emg.converter import EMG2EDF
from recordings.checks import check_recording_converters
from recordings.converters import csv2edf
from recordings.pipelines import converter_extensions, converter_modality


def test_the_export_extensions_are_registered_as_emg():
    assert {".csv", ".txt", ".wav"} <= converter_extensions()
    assert converter_modality(".txt") == "emg"
    assert converter_modality(".wav") == "emg"


def test_a_csv_no_built_in_format_reads_has_a_fallback():
    assert csv2edf._fallback_configured()


def test_the_registration_is_one_the_check_accepts():
    assert check_recording_converters(None) == []


def test_a_project_drops_a_format_by_mapping_it_to_none(settings):
    settings.RECORDING_CONVERTERS = {**settings.RECORDING_CONVERTERS, ".wav": None}
    assert ".wav" not in converter_extensions()
    assert ".txt" in converter_extensions()


class TestSettings:
    def _loaded(self, monkeypatch, globs):
        from epicurrents.plugin_loader import apply_plugin_settings

        monkeypatch.setenv("EPICURRENTS_PLUGINS", "emg")
        apply_plugin_settings(globs)
        return globs

    def test_the_registration_stands_beside_another_plugins(self, monkeypatch):
        other = {"command": ["vendor2edf", "{input}", "{output}"]}
        globs = self._loaded(monkeypatch, {"INSTALLED_APPS": [], "RECORDING_CONVERTERS": {".vnd": other}})
        assert globs["RECORDING_CONVERTERS"] == {".vnd": other, ".txt": EMG2EDF, ".wav": EMG2EDF}
        assert globs["RECORDING_CSV_FALLBACK"] == EMG2EDF
        assert "plugins.emg" in globs["INSTALLED_APPS"]

    def test_the_spec_itself_is_no_setting(self, monkeypatch):
        globs = self._loaded(monkeypatch, {"INSTALLED_APPS": []})
        assert sorted(key for key in globs if key != "INSTALLED_APPS") == [
            "RECORDING_CONVERTERS",
            "RECORDING_CSV_FALLBACK",
        ]

    def test_a_project_setting_drops_one_format_and_keeps_the_rest(self, monkeypatch):
        from epicurrents.project_loader import apply_project_settings

        project = types.ModuleType("projects.example.settings")
        project.RECORDING_CONVERTERS = {".wav": None}
        project.RECORDING_CSV_FALLBACK = None
        monkeypatch.setitem(sys.modules, "projects.example.settings", project)
        monkeypatch.setenv("EPICURRENTS_PROJECT", "example")
        globs = self._loaded(monkeypatch, {"INSTALLED_APPS": []})
        apply_project_settings(globs)
        assert globs["RECORDING_CONVERTERS"] == {".txt": EMG2EDF, ".wav": None}
        assert globs["RECORDING_CSV_FALLBACK"] is None
