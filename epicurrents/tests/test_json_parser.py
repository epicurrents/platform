"""Contract tests for ``epicurrents.parsers``: no Ninja mount reads a body a cross-site form could send."""

import json

import pytest
from django.contrib.sessions.models import Session
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver

from epicurrents.parsers import JSONParser

LOGIN = "/api/v1/user/login"
CROSS_SITE = {
    "HTTP_ORIGIN": "https://attacker.example",
    "HTTP_SEC_FETCH_SITE": "cross-site",
    "HTTP_REFERER": "https://attacker.example/",
}


def _mounted_apis(patterns, prefix=""):
    """Yield ``(prefix, NinjaAPI)`` for every mount, through the root route Ninja always registers."""
    for entry in patterns:
        if isinstance(entry, URLResolver):
            yield from _mounted_apis(entry.url_patterns, prefix + str(entry.pattern))
        elif isinstance(entry, URLPattern) and entry.name == "api-root":
            yield prefix, entry.callback.keywords["api"]


def test_every_mount_uses_the_json_parser():
    mounts = dict(_mounted_apis(get_resolver().url_patterns))
    assert "api/v1/user/" in mounts
    assert len(mounts) >= 11
    assert [prefix for prefix, api in mounts.items() if not isinstance(api.parser, JSONParser)] == []


@pytest.mark.django_db
class TestCrossSiteLogin:
    @pytest.fixture
    def browser(self, make_user):
        make_user(username="page-author", password="author-pass-123")
        return Client(enforce_csrf_checks=True)

    # What a browser sends to another site without a preflight: the three form encodings, and a fetch body with no type.
    @pytest.mark.parametrize(
        "content_type",
        [
            "text/plain",
            "text/plain;charset=UTF-8",
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=x",
            "",
        ],
    )
    def test_a_body_not_declared_json_opens_no_session(self, browser, content_type):
        body = '{"username":"page-author","password":"author-pass-123","x":"="}'
        response = browser.generic("POST", LOGIN, body, content_type=content_type, **CROSS_SITE)
        assert response.status_code == 400
        assert "sessionid" not in response.cookies
        assert Session.objects.count() == 0

    @pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=utf-8", "Application/JSON"])
    def test_a_json_login_still_works(self, browser, content_type):
        body = json.dumps({"username": "page-author", "password": "author-pass-123"})
        response = browser.generic("POST", LOGIN, body, content_type=content_type)
        assert response.status_code == 200
        assert response.json()["authenticated"] is True


@pytest.mark.django_db
class TestLogoutCsrf:
    def test_a_forged_logout_leaves_the_session(self, make_user, settings):
        settings.SESSION_CSRF_ENFORCED = True
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(make_user())
        assert browser.post("/api/v1/user/logout", **CROSS_SITE).status_code == 403
        assert browser.get("/api/v1/user/me").json()["authenticated"] is True

    def test_a_logout_with_the_token_ends_the_session(self, make_user, settings):
        settings.SESSION_CSRF_ENFORCED = True
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(make_user())
        browser.cookies["csrftoken"] = token = "a" * 32
        assert browser.post("/api/v1/user/logout", HTTP_X_CSRFTOKEN=token).status_code == 200
        assert browser.get("/api/v1/user/me").json()["authenticated"] is False

    def test_a_logout_without_a_session_needs_no_token(self, settings):
        settings.SESSION_CSRF_ENFORCED = True
        assert Client(enforce_csrf_checks=True).post("/api/v1/user/logout").status_code == 200
