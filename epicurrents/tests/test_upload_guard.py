"""Tests for ``epicurrents.upload_guard``: a large anonymous upload is refused before a byte of it is stored."""

import pytest
from django.conf import settings as django_settings
from django.core.files import uploadhandler
from django.core.files.uploadedfile import SimpleUploadedFile

GUARD = "epicurrents.upload_guard.AnonymousUploadMiddleware"
LIMIT = 3 * 1024 * 1024
# Every multipart route the platform mounts, one that is not an API at all, and one that does not exist.
PATHS = [
    "/recordings/api/v1/upload",
    "/media/api/v1/upload",
    "/api/v1/maintenance/packages",
    "/recordings/api/v1/submissions/pools/ABC/files/",
    "/project/api/v1/anything",
    "/",
]


@pytest.fixture
def spooled(monkeypatch):
    """The names of the parts Django started to receive."""
    names = []
    original = uploadhandler.TemporaryFileUploadHandler.new_file

    def new_file(self, field_name, file_name, *args, **kwargs):
        names.append(file_name)
        return original(self, field_name, file_name, *args, **kwargs)

    monkeypatch.setattr(uploadhandler.TemporaryFileUploadHandler, "new_file", new_file)
    return names


@pytest.fixture(autouse=True)
def limit(settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = LIMIT


def _file(size):
    return SimpleUploadedFile("big.edf", b"\0" * size, content_type="application/octet-stream")


@pytest.mark.django_db
@pytest.mark.parametrize("path", PATHS)
def test_a_large_anonymous_upload_is_refused_unread(client, spooled, path):
    response = client.post(path, {"file": _file(LIMIT + 1)})
    assert response.status_code == 401
    assert spooled == []


@pytest.mark.django_db
def test_a_small_anonymous_upload_reaches_the_route(client, spooled):
    # Above FILE_UPLOAD_MAX_MEMORY_SIZE, so the temporary-file handler is the one that takes it.
    response = client.post("/recordings/api/v1/upload", {"file": _file(LIMIT - 100_000)})
    assert response.status_code == 401
    assert spooled == ["big.edf"]


@pytest.mark.django_db
def test_a_signed_in_upload_is_not_held_to_the_limit(auth_client, spooled):
    client, _ = auth_client
    response = client.post("/recordings/api/v1/upload", {"file": _file(LIMIT + 1)})
    assert response.status_code != 401
    assert spooled == ["big.edf"]


@pytest.mark.django_db
def test_a_project_that_lifts_the_form_field_cap_still_holds_the_anonymous_caller(client, settings):
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = None
    assert client.post("/", {"file": _file(1000)}).status_code != 401
    assert client.post("/", {"file": _file(10 * 1024 * 1024)}).status_code == 401


@pytest.mark.django_db
def test_an_unreadable_length_stores_nothing(client, spooled):
    # Django reads such a body as empty, which is why the guard may let it pass; this fails if that ever changes.
    client.post("/recordings/api/v1/upload", {"file": _file(LIMIT + 1)}, CONTENT_LENGTH="many")
    assert spooled == []


def test_the_guard_runs_after_authentication_and_before_whatever_reads_the_body():
    order = list(django_settings.MIDDLEWARE)
    guard = order.index(GUARD)
    assert order.index("django.contrib.auth.middleware.AuthenticationMiddleware") < guard
    assert order.index("epicurrents.middleware.ApiThrottleMiddleware") < guard
    for later in (
        "user.agreement.AgreementGateMiddleware",
        "user.confinement.ConfinedAccountMiddleware",
        "epicurrents.middleware.ApiActivityLoggingMiddleware",
        "recordings.upload_handlers.SubmissionUploadMiddleware",
        "recordings.direct_upload.PreparedUploadMiddleware",
    ):
        assert guard < order.index(later)
