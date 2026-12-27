"""A request under a script prefix is classified by the path that routes it.

With ``SCRIPT_NAME`` or ``FORCE_SCRIPT_NAME`` set, ``request.path`` carries the prefix and the URL resolver ignores it.
A middleware that decides by ``request.path`` then lets the endpoint answer outside the audit trail, the throttle, the
agreement gate, a confinement or the maintenance lock.
"""

import pytest
from django.core.cache import cache
from django.test import override_settings

from activity.models import Activity
from maintenance.lock import invalidate_cache, lock_path
from user import agreement, confinement

PATH = "/api/v1/library/tags"
PREFIXES = ["/a", "/a/b"]


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_audit_trail_records_the_request(auth_client, prefix):
    client, user = auth_client
    client.get(PATH, SCRIPT_NAME=prefix)
    row = Activity.objects.get(actor=user)
    assert row.path == PATH


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_throttle_counts_the_request(auth_client, prefix):
    client, _user = auth_client
    with override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_RATES={"default": 1}):
        assert client.get(PATH, SCRIPT_NAME=prefix).status_code != 429
        assert client.get(PATH, SCRIPT_NAME=prefix).status_code == 429


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_agreement_gate_holds_the_request(auth_client, prefix):
    client, _user = auth_client
    agreement.publish("v1", "# Terms", reaccept=True)
    cache.delete(agreement.BINDING_CACHE_KEY)
    response = client.get(PATH, SCRIPT_NAME=prefix)
    assert response.status_code == 403
    assert response.json()["code"] == agreement.AGREEMENT_REQUIRED


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_confinement_holds_the_request(auth_client, prefix, monkeypatch):
    client, _user = auth_client
    monkeypatch.setattr(confinement, "_CONFINEMENTS", {})
    confinement.register_confinement("test.session", lambda account: True, [])
    response = client.get(PATH, SCRIPT_NAME=prefix)
    assert response.status_code == 403
    assert response.json()["code"] == confinement.ACCOUNT_CONFINED


@pytest.mark.django_db
@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_maintenance_lock_refuses_the_request(auth_client, prefix, settings, tmp_path):
    client, _user = auth_client
    settings.MAINTENANCE_SPOOL_PATH = str(tmp_path)
    lock_path().parent.mkdir(parents=True, exist_ok=True)
    lock_path().write_text('{"phase": "updating"}')
    invalidate_cache()
    try:
        assert client.get(PATH, SCRIPT_NAME=prefix).status_code == 503
    finally:
        invalidate_cache()
