"""Contract tests for the serving-pipeline parity rule.

These back the ⚠️ LOAD-BEARING contract on ``_build_serve_pipeline`` in
recordings/api/v1/ninja.py: every endpoint that streams recording bytes
to an ``apply_middleware=True`` caller must serve through the one shared
pipeline, and no serving path may construct its own non-empty
``MiddlewarePipeline``. A path that quietly diverges serves de-identified
headers while leaking clinical annotation text — the exact failure mode
these tests pin down.
"""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import Client

from epicurrents.models import AccessRight
from epicurrents.tests.source_scan import in_converter_checkout
from recordings.models import Recording, RecordingMeta
from recordings.processors.edf import _parse_tal_record, parse_edf_header
from recordings.tests.test_edf_processor import (
    _make_anno_record,
    _make_edf_header,
    _make_tal,
)

_ANNO_SAMPLE_COUNT = 60
_SIGNALS = [
    {"label": "EEG Fp1", "sample_count": 8},
    {"label": "EDF Annotations", "sample_count": _ANNO_SAMPLE_COUNT},
]


def _build_annotated_edf():
    """Return (header_bytes, eeg_data, content) for a 1-record EDF+C file.

    The annotation channel carries a timekeeping TAL and a text TAL whose
    payload ("spike") stands in for clinical free text.
    """
    header_bytes = _make_edf_header(reserved="EDF+C", signals=_SIGNALS, n_records=1)
    eeg_data = b"\x01\x02" * 8
    anno_bytes = _make_anno_record(
        onset=0.0,
        tals=[_make_tal(0.5, "spike")],
        total_bytes=_ANNO_SAMPLE_COUNT * 2,
    )
    return header_bytes, eeg_data, header_bytes + eeg_data + anno_bytes


def _make_recording_with_meta(user, tmp_path):
    header_bytes, eeg_data, content = _build_annotated_edf()
    edf_path = tmp_path / "parity.edf"
    edf_path.write_bytes(content)

    recording = Recording.objects.create(
        author=user,
        original_name="parity.edf",
        stored_name="PRTY1111PRTY1111PRTY1111PRTY1111.edf",
        file_extension=".edf",
        file_size=len(content),
        file_path=str(edf_path),
        file_hash="a" * 64,
        content_hash="b" * 64,
        status=Recording.Status.READY,
    )
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    RecordingMeta.objects.create(
        content_type=ct,
        object_id=str(recording.pk),
        format="edf",
        duration=1.0,
        data_record_count=1,
        data_record_duration=1.0,
        signal_count=len(_SIGNALS),
        discontinuous=False,
    )
    return recording, header_bytes, eeg_data, content


def _grant_with_middleware(giver, reader, recording):
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct,
        object_id=str(recording.pk),
        access_giver=giver,
        access_target=reader,
        can_read=True,
        apply_middleware=True,
    )


def _request_body(client, recording, shape, file_size):
    """Issue the byte-serving request *shape* and return (status, body)."""
    hash_part = recording.stored_name.split(".")[0]
    # Bytes are served from the ``/file`` sub-resource; ``/{hash}`` itself is metadata.
    base = f"/recordings/api/v1/{hash_part}/file"
    if shape == "download":
        resp = client.get(base)
    elif shape == "download_range":
        resp = client.get(base, HTTP_RANGE=f"bytes=0-{file_size - 1}")
    elif shape == "slice":
        resp = client.get(f"{base}/slice")
    elif shape == "download_version":
        # A reconstructed version, served from the artifact cache rather than the stored file. The stand-in version
        # holds the stored file's bytes, so every assertion about the stored file holds for it too.
        stored = Path(recording.file_path)
        built = stored.with_name("version-" + stored.name)
        built.write_bytes(stored.read_bytes())
        # Named as ``default``: a reader the stored digest is withheld from, as for a linked recording, may not name
        # a version id, which is that digest in another form (2b-08).
        with (
            patch("recordings.lifecycle.version_file", return_value=built),
            patch("recordings.lifecycle.versions", return_value={"default_version": _VERSION_ID}),
        ):
            resp = client.get(base, {"version": "default"})
    elif shape == "download_version_id":
        # The same version named by its id, as a caller the stored digest is not withheld from may still do.
        stored = Path(recording.file_path)
        built = stored.with_name("version-" + stored.name)
        built.write_bytes(stored.read_bytes())
        with (
            patch("recordings.lifecycle.version_file", return_value=built),
            patch("recordings.lifecycle.versions", return_value={"default_version": _VERSION_ID}),
        ):
            resp = client.get(base, {"version": _VERSION_ID})
    else:
        raise AssertionError(f"unknown request shape {shape!r}")
    return resp.status_code, b"".join(resp.streaming_content)


_VERSION_ID = "c" * 64

# Every byte-serving request shape the recordings API exposes. A new
# byte-serving endpoint must be added here (the phi-exposure reviewer's
# C8 check points at this list).
_SERVING_SHAPES = ["download", "download_range", "slice", "download_version"]


@pytest.mark.django_db
class TestServePipelineParity:
    """All byte-serving paths apply identical sanitization for middleware callers."""

    @pytest.mark.parametrize("shape", _SERVING_SHAPES)
    def test_middleware_caller_gets_sanitised_bytes(self, user, make_user, tmp_path, shape):
        recording, header_bytes, eeg_data, content = _make_recording_with_meta(user, tmp_path)
        reader = make_user()
        _grant_with_middleware(user, reader, recording)
        client = Client()
        client.force_login(reader)

        status, body = _request_body(client, recording, shape, len(content))
        assert status in (200, 206)

        # Size-invariant transform.
        assert len(body) == len(content)

        # Header de-identified.
        hdr = parse_edf_header(body)
        assert hdr.patient_id == "X X X X"

        # EEG channel bytes untouched.
        header_size = len(header_bytes)
        assert body[header_size : header_size + 16] == eeg_data

        # Annotation channel: timekeeping TAL kept, text TAL removed.
        anno_out = body[header_size + 16 : header_size + 16 + _ANNO_SAMPLE_COUNT * 2]
        record_onset, annotations = _parse_tal_record(anno_out)
        assert record_onset == pytest.approx(0.0)
        assert annotations == []

    def test_a_version_named_by_id_is_sanitised_too(self, user, make_user, tmp_path):
        """A middleware reader may name a version id where the stored digest is not withheld from them, as on a
        managed recording whose annotation text ingest stripped; that path serves through the same pipeline."""
        recording, header_bytes, eeg_data, content = _make_recording_with_meta(user, tmp_path)
        reader = make_user()
        _grant_with_middleware(user, reader, recording)
        client = Client()
        client.force_login(reader)

        with (
            patch("recordings.api.v1.ninja._annotation_text_preserved", return_value=False),
            patch("recordings.api.v1.ninja._stored_digest_withheld", return_value=False),
        ):
            status, body = _request_body(client, recording, "download_version_id", len(content))
        assert status == 200
        assert len(body) == len(content)
        assert parse_edf_header(body).patient_id == "X X X X"
        header_size = len(header_bytes)
        assert body[header_size : header_size + 16] == eeg_data
        anno_out = body[header_size + 16 : header_size + 16 + _ANNO_SAMPLE_COUNT * 2]
        _onset, annotations = _parse_tal_record(anno_out)
        assert annotations == []

    @pytest.mark.parametrize("shape", [*_SERVING_SHAPES, "download_version_id"])
    def test_author_gets_raw_bytes(self, user, tmp_path, shape):
        recording, _, _, content = _make_recording_with_meta(user, tmp_path)
        client = Client()
        client.force_login(user)

        status, body = _request_body(client, recording, shape, len(content))
        assert status in (200, 206)
        assert body == content


# Annotation-signal layouts the wire pass must clear as it clears the plain one (S-H2): text in a second annotation
# signal, which carries no timekeeping; a first signal whose timekeeping does not parse; and a signal labelled
# otherwise than the format's exact label, whose stored row predates the one predicate. Each holds _SECRET.
_SECRET = b"John Doe 010170-123A tonic seizure"
_FAIL_CLOSED_LAYOUTS = ["second_signal", "unparsable_timekeeping", "bare_label"]


def _fail_closed_content(layout: str) -> bytes:
    eeg = b"\x01\x02" * 8
    width = _ANNO_SAMPLE_COUNT * 2
    text = _make_tal(0.5, _SECRET.decode())
    if layout == "second_signal":
        signals = [*_SIGNALS, {"label": "EDF Annotations", "sample_count": _ANNO_SAMPLE_COUNT}]
        body = eeg + _make_anno_record(onset=0.0, tals=[], total_bytes=width) + text.ljust(width, b"\x00")
    elif layout == "unparsable_timekeeping":
        signals = _SIGNALS
        body = eeg + (b"+0,0\x14\x14\x00" + text).ljust(width, b"\x00")
    else:
        signals = [_SIGNALS[0], {"label": "Annotations", "sample_count": _ANNO_SAMPLE_COUNT}]
        body = eeg + _make_anno_record(onset=0.0, tals=[text], total_bytes=width)
    return _make_edf_header(reserved="EDF+C", signals=signals, n_records=1) + body


@pytest.mark.django_db
class TestFailClosedLayouts:
    """Every serving shape withholds annotation text the wire pass cannot parse or did not recognise."""

    @pytest.mark.parametrize("shape", _SERVING_SHAPES)
    @pytest.mark.parametrize("layout", _FAIL_CLOSED_LAYOUTS)
    def test_no_text_reaches_a_middleware_caller(self, user, make_user, tmp_path, shape, layout):
        recording, *_ = _make_recording_with_meta(user, tmp_path)
        content = _fail_closed_content(layout)
        Path(recording.file_path).write_bytes(content)
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        RecordingMeta.objects.filter(content_type=ct, object_id=str(recording.pk)).update(
            signal_count=parse_edf_header(content).signal_count
        )
        Recording.objects.filter(pk=recording.pk).update(file_size=len(content))
        recording.refresh_from_db()
        reader = make_user()
        _grant_with_middleware(user, reader, recording)
        client = Client()
        client.force_login(reader)

        status, body = _request_body(client, recording, shape, len(content))
        assert status in (200, 206)
        assert len(body) == len(content)
        assert _SECRET not in body
        assert b"tonic" not in body


@pytest.mark.django_db
class TestStudyDerivationsSurviveServing:
    """The header pass re-runs on the way out, and a path not told the file is a study renames ``C4-M1``."""

    def _study(self, user, make_user, tmp_path, *, modality):
        reader = make_user()
        recording, *_ = _make_recording_with_meta(user, tmp_path)
        path = Path(recording.file_path)
        content = bytearray(path.read_bytes())
        content[256:272] = b"C4-M1".ljust(16)
        path.write_bytes(bytes(content))
        Recording.objects.filter(pk=recording.pk).update(modality=modality)
        recording.refresh_from_db()
        _grant_with_middleware(user, reader, recording)
        client = Client()
        client.force_login(reader)
        return client, recording, len(content)

    @pytest.mark.parametrize("shape", _SERVING_SHAPES)
    def test_a_study_is_served_as_recorded(self, user, make_user, tmp_path, shape):
        client, recording, file_size = self._study(user, make_user, tmp_path, modality="psg")
        status, body = _request_body(client, recording, shape, file_size)
        assert status in (200, 206)
        assert body[256:272].rstrip() == b"C4-M1"

    @pytest.mark.parametrize("shape", _SERVING_SHAPES)
    def test_a_study_declared_something_else_afterwards_still_is_what_the_file_holds(
        self, user, make_user, tmp_path, shape
    ):
        # The rows and the author's bytes still say C4-M1, and a reader given C4 subtracts M1 a second time.
        client, recording, file_size = self._study(user, make_user, tmp_path, modality="eeg")
        status, body = _request_body(client, recording, shape, file_size)
        assert status in (200, 206)
        assert body[256:272].rstrip() == b"C4-M1"

    @pytest.mark.parametrize("shape", _SERVING_SHAPES)
    def test_a_linked_eeg_is_still_stripped_as_its_rows_are(self, user, make_user, tmp_path, shape):
        client, recording, file_size = self._study(user, make_user, tmp_path, modality="eeg")
        Recording.objects.filter(pk=recording.pk).update(storage=Recording.Storage.LINKED)
        recording.refresh_from_db()
        with patch("recordings.linked.linked_file_change", return_value=None):
            status, body = _request_body(client, recording, shape, file_size)
        assert status in (200, 206)
        assert body[256:272].rstrip() == b"C4"


class TestSinglePipelineSource:
    """No serving path may construct its own non-empty MiddlewarePipeline."""

    def test_only_build_serve_pipeline_constructs_a_pipeline(self):
        """Scan recordings/ sources for MiddlewarePipeline construction sites.

        Allowed: any construction inside _build_serve_pipeline, and the
        bare empty pipeline ``MiddlewarePipeline([])`` (the documented
        raw-bytes path for apply_middleware=False callers). Anything else
        is a parity hazard: a serving path with its own pipeline drifts
        from the shared one without any test failing locally.
        """
        app_root = Path(__file__).resolve().parents[1]
        offenders = []
        for py_file in app_root.rglob("*.py"):
            if "tests" in py_file.relative_to(app_root).parts or in_converter_checkout(py_file):
                continue
            tree = ast.parse(py_file.read_text())
            builder_spans = [
                (node.lineno, node.end_lineno)
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == "_build_serve_pipeline"
            ]
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = getattr(func, "id", getattr(func, "attr", None))
                if name != "MiddlewarePipeline":
                    continue
                if any(start <= node.lineno <= end for start, end in builder_spans):
                    continue
                args = node.args
                if len(args) == 1 and isinstance(args[0], ast.List) and not args[0].elts:
                    continue
                offenders.append(f"{py_file.relative_to(app_root)}:{node.lineno}")
        assert offenders == [], (
            "Non-empty MiddlewarePipeline constructed outside "
            f"_build_serve_pipeline: {offenders}. Route the serving path "
            "through _build_serve_pipeline instead."
        )


@pytest.mark.django_db
class TestVersionWithItsOwnLayout:
    """A version can carry channels the stored metadata does not describe (a stage keeping the uncorrected signal
    beside the corrected one). Served under middleware it is cut by its own header, so the annotation channel is found
    where the version has it and its text is stripped, and the header is de-identified like the stored file's."""

    def test_middleware_caller_gets_a_sanitised_version_with_an_extra_channel(self, user, make_user, tmp_path):
        recording, *_ = _make_recording_with_meta(user, tmp_path)
        signals = [
            {"label": "EEG Fp1", "sample_count": 8},
            {"label": "MISC_1", "sample_count": 8},
            {"label": "EDF Annotations", "sample_count": _ANNO_SAMPLE_COUNT},
        ]
        header = _make_edf_header(reserved="EDF+C", signals=signals, n_records=1)
        eeg = b"\x01\x02" * 8 + b"\x03\x04" * 8
        anno = _make_anno_record(onset=0.0, tals=[_make_tal(0.5, "spike")], total_bytes=_ANNO_SAMPLE_COUNT * 2)
        built = tmp_path / "version.edf"
        built.write_bytes(header + eeg + anno)
        reader = make_user()
        _grant_with_middleware(user, reader, recording)
        client = Client()
        client.force_login(reader)

        hash_part = recording.stored_name.split(".")[0]
        with patch("recordings.lifecycle.version_file", return_value=built):
            resp = client.get(f"/recordings/api/v1/{hash_part}/file", {"version": _VERSION_ID})
        body = b"".join(resp.streaming_content)

        assert resp.status_code == 200
        assert len(body) == len(header + eeg + anno)
        assert parse_edf_header(body).patient_id == "X X X X"
        assert body[len(header) : len(header) + len(eeg)] == eeg
        _onset, annotations = _parse_tal_record(body[len(header) + len(eeg) :])
        assert annotations == []
