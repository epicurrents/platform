"""``/api/v1/plugins`` names the enabled plugins, which the SPA loads before it routes anything."""

import pytest

from activity.models import Activity
from epicurrents.api.v1 import ninja


@pytest.fixture
def enabled(monkeypatch):
    """Report ``names`` as the enabled plugins; the apps themselves are not installed in the platform suite."""

    def enable(*names):
        monkeypatch.setattr(ninja, "get_active_plugins", lambda: list(names))

    return enable


@pytest.mark.django_db
class TestEnabledPluginsEndpoint:
    def test_lists_the_enabled_plugins_in_their_configured_order(self, client, enabled):
        # The order is the merge order the backend uses, and the frontend merges in the same one.
        enabled("hedscore", "dicom")
        response = client.get("/api/v1/plugins")
        assert response.status_code == 200
        assert response.json() == {"plugins": ["hedscore", "dicom"]}

    def test_none_enabled_is_an_empty_list(self, client, enabled):
        enabled()
        assert client.get("/api/v1/plugins").json() == {"plugins": []}

    def test_answers_a_signed_out_caller_without_an_audit_row(self, client, enabled):
        # The login page's routes come from the plugins too, and every page load asks, so it writes no row.
        enabled("dicom")
        assert client.get("/api/v1/plugins").status_code == 200
        assert not Activity.objects.filter(path="/api/v1/plugins").exists()

    def test_is_never_cached(self, client):
        # A plugin enabled or disabled takes effect on the next load, not after a cache expires.
        assert "no-store" in client.get("/api/v1/plugins").headers.get("Cache-Control", "")
