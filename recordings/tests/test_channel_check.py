"""Tests for the channel check an upload page asks before uploading (``recordings.channel_check``).

The check answers how many of a file's channels the pass would store unnamed under the declared modality, so the
properties pinned are that it reads a label as the pass does, warns only past the share, names a declaration that
would keep the names, and keeps nothing of the labels it was shown.
"""

import pytest

from activity.models import Activity
from conftest import post_json
from recordings.channel_check import MAX_LABEL_LENGTH, MAX_LABELS, UNNAMED_WARNING_SHARE, check_channel_labels
from recordings.tests.test_channel_patterns import _by_source, _processed, contacts, register  # noqa: F401

URL = "/recordings/api/v1/channel-check"
SCALP = ["Fp1", "Fp2", "C3", "C4", "O1", "O2", "EEG Fz-Ref", "ECG"]
IMPLANT = ["LA1", "LA2", "LA3", "RHc1", "RHc2", "RHc3", "LINM1", "LINM2", "LINM3", "ECG"]
VENDOR = ["Qx 77", "Zz-9", "foo", "bar", "baz", "Trace A"]


class TestCheck:
    def test_a_file_of_known_channels_is_not_warned_about(self):
        result = check_channel_labels(SCALP, modality="eeg")
        assert (result.channels, result.unnamed, result.warn) == (8, 0, False)

    def test_a_file_of_unknown_channels_is_warned_about(self):
        result = check_channel_labels(VENDOR, modality="eeg")
        assert (result.channels, result.unnamed, result.warn) == (6, 6, True)
        assert result.suggested_modality is None

    def test_the_warning_starts_past_the_share(self):
        assert UNNAMED_WARNING_SHARE == 0.8
        assert not check_channel_labels(["foo", "bar", "baz", "qux", "Fp1"], modality="eeg").warn
        assert check_channel_labels(["foo", "bar", "baz", "qux", "quux", "Fp1"], modality="eeg").warn

    def test_an_annotation_channel_is_not_counted(self):
        result = check_channel_labels(["Fp1", "EDF Annotations", "BDF Annotations "], modality="eeg")
        assert (result.channels, result.unnamed) == (1, 0)

    def test_a_file_with_no_signal_channel_is_not_warned_about(self):
        assert not check_channel_labels(["EDF Annotations"], modality="eeg").warn
        assert not check_channel_labels([], modality="eeg").warn

    @pytest.mark.usefixtures("contacts")
    def test_contacts_declared_as_an_eeg_are_warned_about_with_the_declaration_that_keeps_them(self):
        result = check_channel_labels(IMPLANT, modality="eeg")
        assert result.warn
        assert result.suggested_modality == "seeg"

    @pytest.mark.usefixtures("contacts")
    def test_contacts_declared_as_such_are_not_warned_about(self):
        result = check_channel_labels(IMPLANT, modality="seeg")
        assert (result.unnamed, result.warn, result.suggested_modality) == (0, False, None)

    @pytest.mark.usefixtures("contacts")
    def test_a_declaration_that_would_keep_no_more_is_not_suggested(self):
        assert check_channel_labels(VENDOR, modality="eeg").suggested_modality is None

    def test_no_declaration_is_suggested_without_a_registered_pattern(self):
        assert check_channel_labels(IMPLANT, modality="eeg").suggested_modality is None

    @pytest.mark.usefixtures("contacts")
    @pytest.mark.parametrize(("labels", "modality"), [(SCALP, "eeg"), (IMPLANT, "eeg"), (IMPLANT, "seeg")])
    def test_the_count_is_what_the_pass_stores(self, tmp_path, labels, modality):
        result, _ = _processed(tmp_path, labels, modality)
        stored_unnamed = sum(label.startswith("MISC_") for _, label in _by_source(result).values())
        assert check_channel_labels(labels, modality=modality).unnamed == stored_unnamed

    def test_a_channel_map_decides_first(self):
        class Map:
            def resolve(self, label, unit, transducer):
                return ("eeg", "Fz") if label == "foo" else None

        assert check_channel_labels(["foo"], modality="eeg").unnamed == 1
        assert check_channel_labels(["foo"], modality="eeg", channel_map=Map()).unnamed == 0


@pytest.mark.django_db
class TestEndpoint:
    def test_it_answers_the_counts(self, auth_client):
        client, _ = auth_client
        response = post_json(client, URL, {"labels": VENDOR + ["EDF Annotations"], "modality": "eeg"})
        assert response.status_code == 200
        assert response.json() == {"channels": 6, "unnamed": 6, "warn": True, "suggested_modality": None}

    def test_an_empty_modality_is_read_as_the_upload_reads_it(self, auth_client):
        client, _ = auth_client
        assert post_json(client, URL, {"labels": SCALP}).json()["warn"] is False

    @pytest.mark.usefixtures("contacts")
    def test_it_suggests_the_declaration(self, auth_client):
        client, _ = auth_client
        assert post_json(client, URL, {"labels": IMPLANT, "modality": "eeg"}).json()["suggested_modality"] == "seeg"

    def test_it_requires_a_signed_in_caller(self, client):
        assert post_json(client, URL, {"labels": SCALP}).status_code == 401

    @pytest.mark.parametrize("modality", ["nonsense", "seeg", "acc"])
    def test_a_modality_the_upload_would_refuse_is_refused(self, auth_client, modality):
        client, _ = auth_client
        assert post_json(client, URL, {"labels": SCALP, "modality": modality}).status_code == 400

    def test_an_unknown_channel_map_is_refused(self, auth_client):
        client, _ = auth_client
        assert post_json(client, URL, {"labels": SCALP, "channel_map": "none-such"}).status_code == 400

    @pytest.mark.parametrize("labels", [["x"] * (MAX_LABELS + 1), ["x" * (MAX_LABEL_LENGTH + 1)]])
    def test_an_oversized_request_is_refused(self, auth_client, labels):
        client, _ = auth_client
        assert post_json(client, URL, {"labels": labels}).status_code == 400

    def test_the_audit_row_counts_and_names_no_label(self, auth_client):
        client, _ = auth_client
        post_json(client, URL, {"labels": VENDOR, "modality": "eeg"})
        row = Activity.objects.filter(verb="recordings.channel.check").latest("pk")
        assert row.metadata == {"modality": "eeg", "channel_count": 6, "unnamed_count": 6}
        assert not any(label in str(row.metadata) for label in VENDOR)
