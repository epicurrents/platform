"""Contract tests for ``epicurrents.parsers``: no Ninja mount reads a body a cross-site form could send."""

import ast
import json

import pytest
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory
from django.urls import get_resolver
from ninja import File, Form, NinjaAPI, Schema
from ninja.files import UploadedFile

from epicurrents.checks import _root_routes, check_api_parsers
from epicurrents.parsers import JSONParser

LOGIN = "/api/v1/user/login"
CROSS_SITE = {
    "HTTP_ORIGIN": "https://attacker.example",
    "HTTP_SEC_FETCH_SITE": "cross-site",
    "HTTP_REFERER": "https://attacker.example/",
}


def test_every_mount_uses_the_json_parser():
    mounts = dict(_root_routes(get_resolver().url_patterns))
    assert "api/v1/user/" in mounts
    assert len(mounts) >= 11
    assert [prefix for prefix, api in mounts.items() if not isinstance(api.parser, JSONParser)] == []
    assert check_api_parsers(None) == []


def test_the_check_names_a_mount_without_the_parser(settings):
    settings.ROOT_URLCONF = "epicurrents.tests.ungated_docs_urls"
    warnings = check_api_parsers(None)
    assert {warning.id for warning in warnings} == {"epicurrents.W061"}


@pytest.mark.parametrize("path", ["projects/example/urls.py", "plugins/dicom/urls.py", "plugins/hedscore/urls.py"])
def test_a_bundled_api_that_is_not_mounted_here_passes_the_parser(path):
    tree = ast.parse((settings.BASE_DIR / path).read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "NinjaAPI"]
    assert calls
    for call in calls:
        parser = next(keyword.value for keyword in call.keywords if keyword.arg == "parser")
        assert ast.unparse(parser) == "JSONParser()"


class Details(Schema):
    name: str


def test_fields_beside_a_file_are_form_fields_not_a_schema_body():
    api = NinjaAPI(parser=JSONParser(), urls_namespace="parser-probe")

    @api.post("/form")
    def form(request, name: str = Form(...), file: UploadedFile = File(...)):
        return name

    @api.post("/schema")
    def schema(request, details: Details, file: UploadedFile = File(...)):
        return details.name

    def post(view, **fields):
        request = RequestFactory().post("/", {**fields, "file": SimpleUploadedFile("a.txt", b"a")})
        return view(request)

    form_view, schema_view = (pattern.callback for pattern in api.urls[0] if pattern.name in ("form", "schema"))
    assert post(form_view, name="x").status_code == 200
    refused = post(schema_view, details='{"name": "x"}')
    assert refused.status_code == 400
    assert b"Cannot parse request body" in refused.content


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
    def test_a_body_not_declared_json_opens_no_session(self, browser, content_type, caplog):
        body = '{"username":"page-author","password":"author-pass-123","x":"="}'
        response = browser.generic("POST", LOGIN, body, content_type=content_type, **CROSS_SITE)
        assert response.status_code == 400
        assert "sessionid" not in response.cookies
        assert Session.objects.count() == 0
        events = [getattr(record, "security_event_type", None) for record in caplog.records]
        assert events.count("auth.cross_site_body_refused") == 1

    def test_a_client_that_forgot_the_header_is_not_logged_as_an_attack(self, browser, caplog):
        assert browser.generic("POST", LOGIN, "{}", content_type="text/plain").status_code == 400
        assert not [r for r in caplog.records if hasattr(r, "security_event_type")]

    @pytest.mark.parametrize(
        "content_type", ["application/json", "application/json; charset=utf-8", "Application/JSON"]
    )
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
