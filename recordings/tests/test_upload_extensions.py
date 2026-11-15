"""``GET /upload-extensions`` lists what an upload is accepted with: EDF, BDF and every installed converter."""

import pytest
from django.test import override_settings

from activity.models import Activity

URL = "/recordings/api/v1/upload-extensions"


@pytest.mark.django_db
class TestUploadExtensions:
    @override_settings(RECORDING_CONVERTERS={})
    def test_edf_bdf_and_the_built_in_csv(self, auth_client):
        client, _ = auth_client
        response = client.get(URL)
        assert response.status_code == 200
        assert response.json() == [
            {"extension": ".bdf", "modality": None},
            {"extension": ".csv", "modality": None},
            {"extension": ".edf", "modality": None},
        ]

    @override_settings(
        RECORDING_CONVERTERS={
            ".WAV": {"command": ["{python}", "-m", "json.tool"], "requires": "json", "modality": "emg"},
            ".txt": {"command": ["{python}", "-m", "x"], "requires": "no_such_converter_module"},
            ".csv": None,
        }
    )
    def test_an_installed_converter_is_listed_and_an_absent_or_disabled_one_is_not(self, auth_client):
        client, _ = auth_client
        assert client.get(URL).json() == [
            {"extension": ".bdf", "modality": None},
            {"extension": ".edf", "modality": None},
            {"extension": ".wav", "modality": "emg"},
        ]

    @override_settings(RECORDING_CONVERTERS={}, RECORDINGS_DIRECT_UPLOAD=False)
    def test_a_closed_direct_route_lists_the_prepared_formats_only(self, auth_client):
        client, _ = auth_client
        assert client.get(URL).json() == [
            {"extension": ".bdf", "modality": None},
            {"extension": ".edf", "modality": None},
        ]

    def test_the_list_is_not_public(self, client):
        assert client.get(URL).status_code == 401

    @override_settings(RECORDING_CONVERTERS={})
    def test_the_read_is_audited(self, auth_client):
        client, _ = auth_client
        client.get(URL)
        activity = Activity.objects.filter(verb="recordings.upload_extension.list").get()
        assert activity.metadata == {"returned_count": 3}
