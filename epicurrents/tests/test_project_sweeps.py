"""Tests of the sweeps a project runs over its own routes, on an API written for them.

The platform's own routes are held to the login sweep in test_api_auth_sweep.py.
"""

from __future__ import annotations

from functools import lru_cache, partial
from typing import TYPE_CHECKING, Annotated

import pytest
from django.contrib import auth
from django.contrib.auth import login
from django.test import Client
from django.urls import path
from ninja import File, Header, NinjaAPI, Schema
from ninja.files import UploadedFile
from pydantic import AliasChoices, BaseModel, Field

from annotations.models import Event
from epicurrents.auth import enforce_session_csrf
from epicurrents.parsers import JSONParser
from epicurrents.permissions import can_read_object, get_read_access_result
from epicurrents.tests import auth_sweep
from epicurrents.tests.auth_sweep import Credential, iter_operations

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

strict = NinjaAPI(urls_namespace="sweeps-strict", docs_url=None, openapi_url=None, parser=JSONParser())
lax = NinjaAPI(urls_namespace="sweeps-lax", docs_url=None, openapi_url=None)


class JoinIn(Schema):
    """A body that carries a credential."""

    session_code: str = ""
    name: str = ""


class Inner(BaseModel):
    """A credential one level down."""

    joinCode: str = ""


class Outer(BaseModel):
    """A body that is no Ninja schema."""

    inner: list[Inner] = []


class Renamed(Schema):
    """A credential whose field has another name in Python."""

    given: str = Field("", alias="accessToken")


class RenamedOnInput(Schema):
    """The same through one of several names it is read by."""

    given: str = Field("", validation_alias=AliasChoices("entry", "join_code"))


def _sign_in(request):
    login(request, request.user)


def _events_of(recording):
    return list(Event.objects.filter(object_id=recording))


@strict.post("/join-json")
def join_json(request, payload: JoinIn):
    """Signs in on a JSON body."""
    _sign_in(request)


@strict.post("/join-maybe")
def join_maybe(request, payload: JoinIn | None = None):
    """Signs in with or without a body."""
    _sign_in(request)


@strict.post("/join-path/{code}")
def join_path(request, code: str):
    """Signs in on a code in the path, with no body to refuse."""
    auth.login(request, request.user)


@strict.post("/join-checked/{code}")
def join_checked(request, code: str):
    """Signs in after the CSRF check."""
    enforce_session_csrf(request)
    _sign_in(request)


@strict.get("/join-link/{code}")
def join_link(request, code: str):
    """Signs in on a link, where the CSRF check does nothing."""
    enforce_session_csrf(request)
    _sign_in(request)


@strict.post("/join-upload")
def join_upload(request, badge: UploadedFile = File(...)):
    """Signs in on a file, which a form can send."""
    _sign_in(request)


@lax.post("/join-lax")
def join_lax(request, payload: JoinIn):
    """Signs in on a body of any content type."""
    _sign_in(request)


@strict.get("/events/{recording}")
def events_after_a_read_check(request, recording: str):
    """Asks whether, but not on which terms."""
    if can_read_object(user=request.user, obj=recording):
        return _events_of(recording)


@strict.get("/events-terms/{recording}")
def events_on_terms(request, recording: str):
    """Asks for the terms."""
    if get_read_access_result(request.user, recording):
        return _events_of(recording)


@strict.get("/labels-local/{recording}")
def labels_by_local_import(request, recording: str):
    """Reaches a model through an import in its own body."""
    from annotations import models
    from annotations.models import Label as Tag

    return [Tag, models.Annotation]


@strict.get("/plain/{share_token}")
def plain(request, share_token: str):
    """Reaches neither a login nor an annotation; an Event is named here only in words."""
    return "Event"


@lru_cache
def _events_of_cached(recording):
    return _events_of(recording)


_events_of_one = partial(_events_of_cached, "one")


@strict.get("/events-wrapped")
def events_through_wrappers(request) -> HttpResponse:
    """Reaches a model through a partial of a cached helper, past an import that fails."""
    try:
        import no_such_library
    except ImportError:
        no_such_library = None
    return _events_of_one() if no_such_library is None else None


@strict.post("/join-async/{passcode}")
async def join_async(request, passcode: str):
    """Signs in asynchronously."""
    await auth.alogin(request, request.user)


@strict.post("/nested")
def nested_code(request, payload: Outer):
    """Takes a credential inside a nested model."""


@strict.get("/header")
def header_token(request: HttpRequest, given: str = Header("", alias="X-Join-Token")):
    """Takes a credential in a header."""


@strict.get("/header-annotated")
def header_annotated(request, given: Annotated[str, Header(alias="X-Join-Token")] = ""):
    """Takes a credential in a header declared in the annotation."""


@strict.post("/renamed")
def renamed_field(request, payload: Renamed):
    """Takes a credential under a field's alias."""


@strict.post("/renamed-input")
def renamed_on_input(request, payload: RenamedOnInput):
    """Takes a credential under a field's validation alias."""


@strict.get("/events-of-absent-app")
def events_past_an_absent_app(request):
    """Imports a model of an app that is not installed, then reaches an annotation model."""
    from projects.example.models import RecordingNote

    return RecordingNote, _events_of("one")


urlpatterns = [path("strict/", strict.urls), path("lax/", lax.urls)]

TAKE_A_CODE = {
    "header_annotated",
    "header_token",
    "join_async",
    "join_checked",
    "join_json",
    "join_lax",
    "join_link",
    "join_maybe",
    "join_path",
    "nested_code",
    "renamed_field",
    "renamed_on_input",
}


@pytest.fixture(autouse=True)
def mounted(settings):
    settings.ROOT_URLCONF = __name__


def _operations():
    operations = list(iter_operations())
    assert len(operations) == 19
    return operations


def _views(lines):
    return {line.split(" -> ")[1].split()[0].rpartition(".")[2] for line in lines}


def _entries(names, entry):
    return {(__name__, name): entry for name in names}


class TestLogins:
    def test_only_a_json_body_or_the_csrf_check_covers_a_login(self):
        found = _views(auth_sweep.logins_open_to_forms(_operations(), {}))
        assert found == {"join_maybe", "join_path", "join_upload", "join_lax", "join_link", "join_async"}

    def test_an_answered_login_is_left_out(self):
        answered = _entries({"join_path"}, "the code is entered by hand")
        assert "join_path" not in _views(auth_sweep.logins_open_to_forms(_operations(), answered))

    @pytest.mark.django_db
    @pytest.mark.parametrize(("route", "reached"), [("json", False), ("maybe", True)])
    def test_the_parser_stops_what_the_sweep_says_it_stops(self, monkeypatch, route, reached):
        """A form on another site can send an empty body, which the parser never sees."""
        calls = []
        monkeypatch.setitem(globals(), "_sign_in", calls.append)
        empty, form = (
            Client().post(f"/strict/join-{route}", body, content_type="text/plain") for body in ("", '{"name": "x"}')
        )
        assert form.status_code == 400
        assert (empty.status_code == 200, len(calls)) == (reached, int(reached))


class TestAnnotationText:
    def test_a_view_that_never_asks_for_the_terms_is_a_question(self):
        lines = auth_sweep.annotation_text_questions(_operations(), {})
        assert _views(lines) == {
            "events_after_a_read_check",
            "events_past_an_absent_app",
            "events_through_wrappers",
            "labels_by_local_import",
        }
        assert any(line.endswith("reads Event") for line in lines)
        assert any(line.endswith("reads Annotation, Label") for line in lines)

    def test_an_answered_question_is_left_out(self):
        answered = _entries({"events_after_a_read_check", "labels_by_local_import"}, "writes only")
        assert _views(auth_sweep.annotation_text_questions(_operations(), answered)) == {
            "events_past_an_absent_app",
            "events_through_wrappers",
        }


class TestCredentials:
    def test_a_sentence_is_not_enough_for_a_route_that_takes_a_credential(self):
        entries = _entries({*TAKE_A_CODE, "plain"}, "the code is the credential")
        assert _views(auth_sweep.credentials_unstated(_operations(), entries)) == TAKE_A_CODE

    def test_a_stated_credential_passes_and_a_blank_answer_does_not(self):
        stated = {"strength": "40 random bits", "expires": "90 days", "opens": "one session", "revoked": "closing it"}
        entries = _entries(TAKE_A_CODE, Credential(**stated))
        assert auth_sweep.credentials_unstated(_operations(), entries) == []
        entries |= _entries({"join_path"}, Credential(**{**stated, "expires": " "}))
        (line,) = auth_sweep.credentials_unstated(_operations(), entries)
        assert line.endswith("join_path (expires)")

    def test_a_name_that_only_looks_like_one_can_be_named(self):
        entries = _entries({"join_path"}, "a diagnosis code")
        assert auth_sweep.credentials_unstated(_operations(), entries, not_credentials=("code",)) == []
