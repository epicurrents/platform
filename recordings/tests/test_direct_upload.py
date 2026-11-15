"""The direct upload route's switch: what the upload endpoint takes with ``RECORDINGS_DIRECT_UPLOAD`` off.

Covers ``recordings.direct_upload``: the prepared-file check sharing the submission gate's file checks, the upload
handler refusing a part before anything is written and passing a prepared one on, the endpoint answering a refusal
with every violation and writing no row and no file, the audit row carrying codes and never a message, the work on
the platform the closed route refuses (a converter, a channel map, a hypnogram, preserved annotations), the check the
view runs when no handler did, and the policy endpoint. That the route is untouched with the setting on is the rest
of the suite.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from activity.models import Activity
from recordings import direct_upload
from recordings.direct_upload import (
    VERDICT_ATTRIBUTE,
    PreparedUploadHandler,
    header_length,
    prepared_violations,
    upload_violations,
)
from recordings.models import Recording
from recordings.submissions import IngestProfile, Violation, validate_file
from recordings.tests.test_submissions import SIGNALS, _as_container, _client, _codes, _edf

pytestmark = pytest.mark.django_db

UPLOAD_URL = "/recordings/api/v1/upload"
POLICY_URL = "/recordings/api/v1/upload-policy"

FOOTER = {"version": "1.0", "events": [], "interruptions": []}
ANNOTATED = [*SIGNALS, {"label": "EDF Annotations", "unit": "", "sample_count": 60}]


@pytest.fixture
def closed(settings, tmp_path):
    """The direct route closed, with every place an upload could land under *tmp_path*."""
    settings.RECORDINGS_DIRECT_UPLOAD = False
    settings.RECORDINGS_STAGING_PATH = str(tmp_path / "staging")
    settings.RECORDINGS_UPLOAD_PATH = str(tmp_path / "uploads")
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path / "tmp")
    (tmp_path / "tmp").mkdir()
    return tmp_path


@pytest.fixture
def temp_files(monkeypatch):
    """Every temporary upload file opened during the test, by this module's handler or by Django's own, so a refusal
    that opens none shows that no handler wrote the part anywhere."""
    from django.core.files.uploadedfile import TemporaryUploadedFile

    opened = []
    real = TemporaryUploadedFile.__init__

    def spy(self, *args, **kwargs):
        opened.append(args)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(TemporaryUploadedFile, "__init__", spy)
    return opened


@pytest.fixture(autouse=True)
def _allowances():
    direct_upload.reset_direct_upload_allowances()
    yield
    direct_upload.reset_direct_upload_allowances()


@pytest.fixture
def composite(monkeypatch):
    """A second stored format, registered as a module adding one would: four magic bytes, then a length byte."""
    monkeypatch.setattr(direct_upload, "_FORMATS", dict(direct_upload._FORMATS))
    seen = []

    def check(head, size):
        seen.append((head, size))
        return [] if size is None or size == len(head) + 3 else [Violation("truncated", "wrong length")]

    direct_upload.register_prepared_check(
        ".ECC",
        check,
        header_length=lambda first: 5 + first[4] if first[:4] == b"ECC1" else None,
        first_bytes=5,
    )
    return seen


def _upload(user, data: bytes, *, name="recording.edf", query="", **parts):
    upload = SimpleUploadedFile(name, data, content_type="application/octet-stream")
    return _client(user).post(UPLOAD_URL + query, {"file": upload, **parts})


def _written(root) -> list:
    return [path for path in root.rglob("*") if path.is_file()]


class TestPreparedCheck:
    """``prepared_violations``: the gate's file checks, on a header and a size."""

    def test_a_prepared_file_passes(self):
        data = _edf()
        head = data[: header_length(data)]
        assert prepared_violations(".edf", head, None) == []
        assert prepared_violations(".edf", head, len(data)) == []

    def test_it_is_the_gate_under_a_profile_with_no_values(self):
        """Every file check of the submission gate applies, so a new one there closes this route too."""
        bare = IngestProfile(key="bare")
        for data in (
            _edf(patient="Jane Doe"),
            _edf(recording="Startdate 01-JAN-2024 A B C"),
            _edf(startdate="01.01.24"),
            _edf(signals=ANNOTATED),
            _edf(rec_duration=2.0),
        ):
            expected = _codes(validate_file(bare, data))
            assert expected, "the fixture no longer fails the gate"
            assert _codes(prepared_violations(".edf", data[: header_length(data)], len(data))) == expected

    def test_the_length_is_checked_once_known(self):
        data = _edf(n_records=4)
        head = data[: header_length(data)]
        assert prepared_violations(".edf", head, None) == []
        assert _codes(prepared_violations(".edf", head, len(data) - 1)) == {"truncated"}
        assert _codes(prepared_violations(".edf", head, len(data) + 1024)) == {"truncated"}

    def test_a_container_is_measured_by_its_marker(self):
        data = _as_container(_edf(), FOOTER)
        head = data[: header_length(data)]
        assert prepared_violations(".edf", head, len(data)) == []
        assert _codes(prepared_violations(".edf", head, len(data) - 1)) == {"container"}

    def test_a_container_whose_marker_misstates_the_edf_is_refused(self):
        edf = _edf(n_records=2)
        data = _as_container(edf, FOOTER)
        marker = f"EDF EC:{len(edf) - 512}:1".ljust(44).encode("ascii")
        data = data[:192] + marker + data[236:]
        assert _codes(prepared_violations(".edf", data[: header_length(data)], len(data))) == {"container"}

    @pytest.mark.parametrize("extension", [".csv", ".e", ".eeg", ""])
    def test_a_format_needing_conversion_is_refused(self, extension):
        assert _codes(prepared_violations(extension, b"", None)) == {"direct_upload"}

    def test_a_registered_format_is_asked(self, composite):
        assert prepared_violations(".ecc", b"head", 7) == []
        assert composite == [(b"head", 7)]
        assert ".ecc" in direct_upload.prepared_extensions()

    def test_a_signals_reserved_field_must_be_blank(self):
        signals = [{**SIGNALS[0], "reserved": "Jane Doe"}, SIGNALS[1]]
        data = _edf(signals=signals)
        assert _codes(prepared_violations(".edf", data[: header_length(data)], len(data))) == {"signal_reserved"}

    @pytest.mark.parametrize("reserved", ["Jane Doe 010170-1234", "EDF+C Jane", "EDF EC:x:1"])
    def test_the_headers_reserved_field_holds_a_marker_or_nothing(self, reserved):
        data = _edf(reserved=reserved)
        assert _codes(prepared_violations(".edf", data[: header_length(data)], None)) == {"header_reserved"}

    @pytest.mark.parametrize("reserved", ["", "EDF+C", "EDF+D"])
    def test_a_format_marker_passes(self, reserved):
        data = _edf(reserved=reserved)
        assert prepared_violations(".edf", data[: header_length(data)], len(data)) == []

    def test_a_file_declaring_no_signals_is_refused(self):
        data = _edf(signals=[])
        assert _codes(prepared_violations(".edf", data[: header_length(data)], None)) == {"format"}

    @pytest.mark.parametrize("first", [b"", b"0" * 255, b"x" * 256, b"0" * 252 + b"  -1"])
    def test_an_unreadable_fixed_header_has_no_length(self, first):
        assert header_length(first) is None


class TestHandler:
    """``PreparedUploadHandler``: nothing is written until the header has passed."""

    @staticmethod
    def _feed(data: bytes, *, name="recording.edf", field="file", step=100):
        request = SimpleNamespace()
        handler = PreparedUploadHandler(request)
        handler.new_file(field, name, "application/octet-stream", len(data), None, None)
        for start in range(0, len(data), step):
            assert handler.receive_data_chunk(data[start : start + step], start) is None
        return request, handler.file_complete(len(data))

    def test_a_prepared_file_is_passed_on_whole(self, closed, temp_files):
        data = _edf(n_records=3)
        request, received = self._feed(data)
        assert getattr(request, VERDICT_ATTRIBUTE) == {"file": []}
        assert len(temp_files) == 1
        assert received.size == len(data)
        assert received.read() == data
        received.close()

    @pytest.mark.parametrize("step", [1, 100, 256, 4096])
    def test_a_refused_file_is_never_written(self, closed, temp_files, step):
        data = _edf(n_records=3, patient="Jane Doe")
        request, received = self._feed(data, step=step)
        assert _codes(getattr(request, VERDICT_ATTRIBUTE)["file"]) == {"identification"}
        assert temp_files == []
        assert received.size == 0 and received.read() == b""
        assert _written(closed) == []

    def test_a_file_that_ends_inside_its_header_is_refused(self, closed, temp_files):
        request, _received = self._feed(_edf()[:300])
        assert _codes(getattr(request, VERDICT_ATTRIBUTE)["file"]) == {"format"}
        assert temp_files == []

    def test_a_format_needing_conversion_is_refused_by_its_name(self, closed, temp_files):
        request, _received = self._feed(_edf(), name="recording.csv")
        assert _codes(getattr(request, VERDICT_ATTRIBUTE)["file"]) == {"direct_upload"}
        assert temp_files == []

    def test_any_other_file_part_is_discarded(self, closed, temp_files):
        request, received = self._feed(_edf(), field="hypnogram")
        assert _codes(getattr(request, VERDICT_ATTRIBUTE)["hypnogram"]) == {"direct_upload"}
        assert temp_files == [] and received.size == 0


class TestEndpoint:
    """``POST /upload`` with the direct route closed."""

    def test_a_prepared_file_is_accepted(self, user, closed, temp_files, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            response = _upload(user, _edf(n_records=4))
        assert response.status_code == 202, response.content
        # The handler is on the request's path: the part reached the view through the file it opened.
        assert len(temp_files) == 1
        recording = Recording.objects.get(stored_name=response.json()["stored_name"])
        assert recording.status == Recording.Status.READY, recording.processing_error

    def test_the_viewers_container_is_accepted(self, user, closed, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            response = _upload(user, _as_container(_edf(n_records=4), FOOTER))
        assert response.status_code == 202, response.content
        recording = Recording.objects.get(stored_name=response.json()["stored_name"])
        assert recording.status == Recording.Status.READY, recording.processing_error

    def test_an_unprepared_file_is_refused_and_nothing_is_written(self, user, closed, temp_files):
        # Larger than FILE_UPLOAD_MAX_MEMORY_SIZE, the size past which Django's own handlers write a temporary file.
        signals = [{**signal, "sample_count": 20000} for signal in SIGNALS]
        data = _edf(n_records=40, signals=signals, patient="Jane Doe")
        assert len(data) > 3 * 1024 * 1024
        response = _upload(user, data)
        assert response.status_code == 422, response.content
        body = response.json()
        assert body["accepted"] is False
        assert {v["code"] for v in body["violations"]} == {"identification"}
        assert Recording.objects.count() == 0
        assert temp_files == []
        assert _written(closed) == []

    def test_the_refusal_is_audited_by_code_and_names_nothing(self, user, closed):
        response = _upload(user, _edf(patient="Jane Doe", signals=ANNOTATED))
        assert response.status_code == 422
        activity = Activity.objects.filter(verb="recordings.upload.reject").latest("pk")
        assert activity.target_content_type is None and not activity.target_object_id
        assert set(activity.metadata["violation_codes"]) == {"identification", "annotations"}
        assert activity.metadata["violation_count"] == len(response.json()["violations"])
        # Codes and a count, and no message: a message may quote the file.
        assert set(activity.metadata) == {"violation_count", "violation_codes"}
        assert not Activity.objects.filter(verb="recordings.upload").exists()

    def test_a_truncated_file_is_refused_before_staging(self, user, closed):
        response = _upload(user, _edf(n_records=4)[:-10])
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"truncated"}
        assert Recording.objects.count() == 0
        assert _written(closed / "staging") == []

    def test_a_format_needing_a_converter_is_refused(self, user, closed, temp_files):
        response = _upload(user, b"time,Fp1\n0,1\n", name="recording.csv")
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"direct_upload"}
        assert Recording.objects.count() == 0 and temp_files == []

    @pytest.mark.parametrize("query", ["?channel_map=somewhere", "?preserve_annotations=true"])
    def test_work_on_the_platform_is_refused(self, user, closed, query):
        response = _upload(user, _edf(), query=query)
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"direct_upload"}
        assert Recording.objects.count() == 0

    def test_a_hypnogram_is_refused(self, user, closed, temp_files):
        hypnogram = SimpleUploadedFile("stages.edf", _edf(), content_type="application/octet-stream")
        response = _upload(user, _edf(), query="?modality=psg", hypnogram=hypnogram)
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"direct_upload"}
        assert Recording.objects.count() == 0

    def test_an_anonymous_caller_is_refused_as_before(self, closed, client):
        upload = SimpleUploadedFile("recording.edf", _edf(patient="Jane Doe"))
        assert client.post(UPLOAD_URL, {"file": upload}).status_code == 401
        assert _written(closed) == []

    def test_the_open_route_takes_what_the_closed_one_refuses(
        self, user, closed, settings, django_capture_on_commit_callbacks
    ):
        settings.RECORDINGS_DIRECT_UPLOAD = True
        with django_capture_on_commit_callbacks(execute=True):
            response = _upload(user, _edf(n_records=4, patient="Jane Doe"))
        assert response.status_code == 202, response.content


class TestViewWithoutTheHandler:
    """``upload_violations`` reads the header itself when the request carries no verdict."""

    @staticmethod
    def _violations(data: bytes, *, name="recording.edf", **flags):
        flags = {"hypnogram_given": False, "channel_map": None, "preserve_annotations": False, **flags}
        return upload_violations(SimpleNamespace(), SimpleUploadedFile(name, data), **flags)

    def test_a_prepared_file_passes(self):
        assert self._violations(_edf()) == []
        assert self._violations(_as_container(_edf(), FOOTER)) == []

    def test_an_unprepared_file_is_refused(self):
        assert _codes(self._violations(_edf(patient="Jane Doe"))) == {"identification"}
        assert _codes(self._violations(_edf()[:-1])) == {"truncated"}
        assert _codes(self._violations(b"short")) == {"format"}
        assert _codes(self._violations(_edf(), name="recording.csv")) == {"direct_upload"}

    def test_the_file_is_left_at_its_start(self):
        upload = SimpleUploadedFile("recording.edf", _edf())
        upload_violations(
            SimpleNamespace(), upload, hypnogram_given=False, channel_map=None, preserve_annotations=False
        )
        assert upload.tell() == 0

    def test_the_handlers_verdict_is_not_overruled(self):
        """An empty part with a refusal on the request stays refused, whatever the empty part looks like."""
        request = SimpleNamespace(**{VERDICT_ATTRIBUTE: {"file": [Violation("identification", "x")]}})
        violations = upload_violations(
            request,
            SimpleUploadedFile("recording.edf", b""),
            hypnogram_given=False,
            channel_map=None,
            preserve_annotations=False,
        )
        assert _codes(violations) == {"identification"}


class TestPolicy:
    """``GET /upload-policy``."""

    def test_the_open_route_lists_what_ingest_takes(self, user):
        body = _client(user).get(POLICY_URL).json()
        assert body["direct_upload"] is True
        assert {".edf", ".bdf"} <= set(body["extensions"])

    def test_the_closed_route_lists_the_prepared_formats(self, user, closed):
        assert _client(user).get(POLICY_URL).json() == {"direct_upload": False, "extensions": [".bdf", ".edf"]}

    def test_it_needs_an_account(self, client):
        assert client.get(POLICY_URL).status_code == 401


class TestContainerFooter:
    """A container's footer is read once the file has arrived, before it is staged."""

    @pytest.mark.parametrize("footer", [b"Jane Doe 010170-1234", b"[1, 2]", b'{"events": 3}'])
    def test_a_footer_that_is_not_the_viewers_sidecar_is_refused(self, user, closed, footer):
        edf = _edf(n_records=4)
        marker = f"EDF EC:{len(edf)}:1".ljust(44).encode("ascii")
        data = edf[:192] + marker + edf[236:] + footer.ljust(1024, b"\x00")
        response = _upload(user, data)
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"container"}
        assert Recording.objects.count() == 0
        assert _written(closed / "staging") == []


class TestRegisteredFormat:
    """A format registered by a module is sized and checked the same way by the handler and by the view."""

    DATA = b"ECC1" + bytes([3]) + b"abc" + b"xyz"

    def test_the_handler_passes_it_on(self, closed, composite, temp_files):
        request, received = TestHandler._feed(self.DATA, name="study.ecc", step=2)
        assert getattr(request, VERDICT_ATTRIBUTE) == {"file": []}
        assert composite == [(b"ECC1\x03abc", None)]
        assert received.read() == self.DATA
        received.close()

    def test_the_handler_refuses_what_does_not_begin_as_the_format_does(self, closed, composite, temp_files):
        request, _received = TestHandler._feed(b"NOPE" + self.DATA[4:], name="study.ecc")
        assert _codes(getattr(request, VERDICT_ATTRIBUTE)["file"]) == {"format"}
        assert temp_files == []

    def test_the_view_agrees_with_the_handler(self, composite):
        flags = {"hypnogram_given": False, "channel_map": None, "preserve_annotations": False}
        passing = SimpleUploadedFile("study.ecc", self.DATA)
        assert upload_violations(SimpleNamespace(), passing, **flags) == []
        short = SimpleUploadedFile("study.ecc", self.DATA[:-1])
        assert _codes(upload_violations(SimpleNamespace(), short, **flags)) == {"truncated"}
        foreign = SimpleUploadedFile("study.ecc", b"NOPE" + self.DATA[4:])
        assert _codes(upload_violations(SimpleNamespace(), foreign, **flags)) == {"format"}


class TestAllowance:
    """``register_direct_upload_allowance``: named accounts keep the direct route on a deployment that closes it."""

    def test_nobody_is_allowed_by_default(self, user, superuser, closed):
        assert direct_upload.direct_upload_allowed(user) is False
        assert direct_upload.direct_upload_allowed(superuser) is False
        assert direct_upload.direct_upload_allowed(None) is False

    def test_everybody_is_allowed_with_the_route_open(self, user, settings):
        settings.RECORDINGS_DIRECT_UPLOAD = True
        assert direct_upload.direct_upload_allowed(user) is True

    def test_an_anonymous_caller_is_never_asked_about(self, closed):
        from django.contrib.auth.models import AnonymousUser

        direct_upload.register_direct_upload_allowance(lambda user: True)
        assert direct_upload.direct_upload_allowed(AnonymousUser()) is False

    def test_an_allowance_that_raises_allows_nobody(self, user, closed):
        def broken(user):
            raise RuntimeError(user.username)

        direct_upload.register_direct_upload_allowance(broken)
        assert direct_upload.direct_upload_allowed(user) is False

    def test_an_allowed_account_uploads_as_on_an_open_route_and_the_row_says_so(
        self, user, make_user, closed, temp_files, django_capture_on_commit_callbacks
    ):
        direct_upload.register_direct_upload_allowance(lambda candidate: candidate.pk == user.pk)
        with django_capture_on_commit_callbacks(execute=True):
            response = _upload(user, _edf(n_records=4, patient="Jane Doe"))
        assert response.status_code == 202, response.content
        activity = Activity.objects.filter(verb="recordings.upload").latest("pk")
        assert activity.metadata["direct_upload_allowance"] is True

        other = make_user()
        refused = _upload(other, _edf(n_records=4, patient="Jane Doe"))
        assert refused.status_code == 422, refused.content
        assert Recording.objects.filter(author=other).count() == 0

    def test_an_open_routes_upload_carries_no_mark(self, user, closed, settings, django_capture_on_commit_callbacks):
        settings.RECORDINGS_DIRECT_UPLOAD = True
        with django_capture_on_commit_callbacks(execute=True):
            assert _upload(user, _edf(n_records=4)).status_code == 202
        assert "direct_upload_allowance" not in Activity.objects.filter(verb="recordings.upload").latest("pk").metadata

    def test_the_handlers_verdict_stands_for_an_allowed_account(self, user, closed):
        """A request the handler judged is held to its verdict, so an emptied part is never staged."""
        from django.test import RequestFactory

        from recordings.direct_upload import held_to_prepared_files

        direct_upload.register_direct_upload_allowance(lambda candidate: True)
        request = RequestFactory().post(UPLOAD_URL)
        assert held_to_prepared_files(request, user) is False
        setattr(request, VERDICT_ATTRIBUTE, {})
        assert held_to_prepared_files(request, user) is True

    def test_the_policy_is_the_callers_own(self, user, make_user, closed):
        direct_upload.register_direct_upload_allowance(lambda candidate: candidate.pk == user.pk)
        assert _client(user).get(POLICY_URL).json()["direct_upload"] is True
        assert _client(make_user()).get(POLICY_URL).json()["direct_upload"] is False


class TestLabels:
    """The closed route has no profile to pin the channel set, so a label is one the platform stores, or its placeholder."""

    @staticmethod
    def _violations(*labels):
        data = _edf(signals=[{**SIGNALS[0], "label": label} for label in labels])
        return prepared_violations(".edf", data[: header_length(data)], len(data))

    @pytest.mark.parametrize("label", ["Jane Doe L arm", "Kanal 7", "pt 010170", "x", "MISC_", "MISC_1 Jane", "misc_1"])
    def test_a_label_the_platform_does_not_store_is_refused(self, label):
        assert _codes(self._violations("EEG Fp1", label)) == {"label"}

    def test_stored_names_their_source_spellings_and_the_placeholder_pass(self):
        assert self._violations("Fp1", "EEG Fp2-A1", "ECG", "DC1", "Photic", "MISC_1", "MISC_12") == []

    def test_the_refusal_does_not_quote_the_label(self):
        (violation,) = self._violations("Jane Doe L arm")
        assert "Jane" not in violation.message
