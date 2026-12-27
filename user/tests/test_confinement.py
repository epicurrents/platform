"""Confined accounts: which requests of theirs pass, what a refusal looks like and what it records."""

import json
import logging

import pytest

from activity.models import Activity
from conftest import patch_json, post_json
from user import agreement, confinement
from user.confinement import ACCOUNT_CONFINED, register_confinement

DATASETS = "/api/v1/library/datasets/"
PREFERENCES = "/api/v1/user/preferences"
ME = "/api/v1/user/me"


@pytest.fixture(autouse=True)
def confinements(monkeypatch):
    """An empty registry for each test, whatever the active project registered."""
    registry: dict = {}
    monkeypatch.setattr(confinement, "_CONFINEMENTS", registry)
    return registry


@pytest.fixture
def confined_client(auth_client):
    client, user = auth_client
    register_confinement("test.session", lambda account: account.pk == user.pk, [(DATASETS, ["get"])])
    return client, user


def _refused(response) -> bool:
    return response.status_code == 403 and response.json().get("code") == ACCOUNT_CONFINED


@pytest.mark.django_db
class TestMiddleware:
    def test_inert_without_a_confinement(self, auth_client):
        client, _user = auth_client
        assert client.get(PREFERENCES).status_code == 200

    def test_a_named_route_is_served(self, confined_client):
        client, _user = confined_client
        assert client.get(DATASETS).status_code == 200

    def test_a_named_route_is_refused_for_another_method(self, confined_client):
        client, _user = confined_client
        assert _refused(post_json(client, DATASETS, {"name": "Mine"}))

    @pytest.mark.parametrize(
        "path",
        [
            PREFERENCES,
            "/api/v1/user/search?q=ann",
            "/api/v1/library/collections/",
            f"{DATASETS}1/",
            "/recordings/api/v1/",
            "/media/api/v1/",
            "/annotations/api/v1/bundles/",
            "/compute/api/v1/health",
            "/plugin/other/api/v1/things",
            "/project/api/v1/anything",
            "/api/v1/no-such-route",
        ],
    )
    def test_every_other_api_route_is_refused(self, confined_client, path):
        client, _user = confined_client
        response = client.get(path)
        assert _refused(response)
        assert response["Cache-Control"] == "no-store"

    def test_a_pattern_matches_the_whole_path(self, auth_client):
        client, user = auth_client
        register_confinement("test.session", lambda account: True, [("/api/v1/library/da", ["GET"])])
        assert _refused(client.get(DATASETS))

    def test_an_upload_is_refused(self, confined_client):
        client, _user = confined_client
        assert _refused(client.post("/recordings/api/v1/upload", {}))

    def test_it_reads_its_auth_state_but_cannot_change_the_account(self, confined_client):
        client, user = confined_client
        assert client.get(ME).status_code == 200
        assert _refused(patch_json(client, ME, {"first_name": "Someone"}))
        assert _refused(post_json(client, f"{ME}/change-password", {}))
        user.refresh_from_db()
        assert user.first_name != "Someone"

    def test_it_can_sign_out(self, confined_client):
        client, _user = confined_client
        assert client.post("/api/v1/user/logout").status_code == 200
        assert not client.get(ME).json().get("is_authenticated", False)

    def test_an_operational_path_is_served(self, confined_client):
        client, _user = confined_client
        assert client.get("/api/v1/health").status_code == 200

    def test_the_page_itself_is_not_an_api_request(self, confined_client):
        client, _user = confined_client
        assert not client.get("/some/page").headers["Content-Type"].startswith("application/json")

    def test_other_accounts_are_untouched(self, confined_client, make_user):
        client, _user = confined_client
        client.force_login(make_user())
        assert client.get(PREFERENCES).status_code == 200

    def test_a_request_without_an_account_is_untouched(self, confined_client, client):
        assert not _refused(client.get(PREFERENCES))

    def test_two_confinements_leave_what_both_allow(self, confined_client):
        client, _user = confined_client
        register_confinement("test.other", lambda account: True, [(PREFERENCES, ["GET"])])
        assert _refused(client.get(DATASETS))
        assert _refused(client.get(PREFERENCES))

    def test_an_error_in_the_predicate_does_not_let_the_request_through(self, auth_client):
        client, _user = auth_client

        def broken(account):
            raise RuntimeError("no answer")

        register_confinement("test.session", broken, [])
        client.raise_request_exception = False
        assert client.get(PREFERENCES).status_code == 500

    def test_a_named_route_does_not_ask_who_the_account_is(self, auth_client):
        client, _user = auth_client
        asked = []
        register_confinement("test.session", lambda account: asked.append(account) or False, [(DATASETS, ["GET"])])
        client.get(DATASETS)
        assert asked == []
        client.get(PREFERENCES)
        assert len(asked) == 1


@pytest.mark.django_db
class TestRecord:
    def test_a_refusal_writes_no_activity(self, confined_client):
        client, _user = confined_client
        before = Activity.objects.count()
        client.get(PREFERENCES)
        assert Activity.objects.count() == before

    def test_a_refusal_is_logged_with_the_route_and_not_the_path(self, confined_client, caplog):
        client, user = confined_client
        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            client.get("/api/v1/library/datasets/4711/")
        [record] = [
            r for r in caplog.records if getattr(r, "security_event_type", "") == "permission.confined_account_refused"
        ]
        assert (record.actor_id, record.confinement, record.method) == (user.pk, "test.session", "GET")
        assert record.route.startswith("api/v1/library/datasets/")
        assert "4711" not in record.getMessage()


@pytest.mark.parametrize("methods", ["GET", [], ""])
def test_a_route_lists_its_methods(methods):
    with pytest.raises(ValueError, match="must list its methods"):
        register_confinement("test.session", lambda account: True, [(DATASETS, methods)])


def test_registering_a_name_again_replaces_it(confinements):
    register_confinement("test.session", lambda account: True, [(DATASETS, ["GET"])])
    register_confinement("test.session", lambda account: True, [])
    assert list(confinements) == ["test.session"]
    assert confinements["test.session"].routes == ()


@pytest.mark.django_db
def test_a_route_exempt_from_the_agreement_is_open(confined_client, monkeypatch):
    client, _user = confined_client
    monkeypatch.setattr(agreement, "_EXEMPT_ROUTES", list(agreement._EXEMPT_ROUTES))
    agreement.register_exempt_route(PREFERENCES, methods=["GET"])
    assert client.get(PREFERENCES).status_code == 200
    assert _refused(client.patch(PREFERENCES, json.dumps({}), content_type="application/json"))


def test_middleware_sits_between_authentication_and_audit(settings):
    order = list(settings.MIDDLEWARE)
    gate = order.index("user.confinement.ConfinedAccountMiddleware")
    assert order.index("django.contrib.auth.middleware.AuthenticationMiddleware") < gate
    assert gate < order.index("epicurrents.middleware.ApiActivityLoggingMiddleware")
