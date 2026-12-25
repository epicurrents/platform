"""Tests for the per-recording record of the de-identification applied at ingest.

EDPB Guidelines 02/2026 paragraph 41: the controller documents the anonymisation process per
recording and keeps that documentation. The record is two columns stamped on ``RecordingMeta``, a
documentary payload sealed into the READY audit row, and the ``deidentification_report`` command
that presents them. The first class pins the bump discipline for ``DEIDENTIFICATION_VERSION``: a
digest of the de-identification pass's source — the two entry functions and, from version 3, the
helpers and label resolution they depend on — is recorded against the version, so a behaviour
change fails here until the constant moves with it.
"""

import ast
import hashlib
import inspect
import itertools
import json
import textwrap
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.test import override_settings

from activity.audit import verify_change_hash
from activity.derived_state import verify_derived_state
from activity.models import Activity, ObjectChangeLog
from epicurrents.models import AccessRight
from recordings.deidentification_record import (
    DEIDENTIFICATION_RECORD_KEY,
    INGEST_OVERRIDE_SETTINGS,
    stored_deidentification_record,
)
from recordings.models import ImportJob, Recording, RecordingMeta
from recordings.processors import channel_labels
from recordings.processors.channel_labels import CHANNEL_ORDER_VERSION
from recordings.processors.edf import (
    DEIDENTIFICATION_VERSION,
    _build_clean_header,
    deidentify_signal_infos,
    process_edf_file,
)
from recordings.tasks import _save_edf_results, process_recording
from recordings.tests.test_edf_processor import _make_edfplus_file

# One entry per version the pass has had: the sha256 of the pass's source with docstrings and
# comments removed. A behaviour change changes the digest; add the next version's digest here in the
# commit that bumps DEIDENTIFICATION_VERSION, and never re-pin an existing version to a new digest,
# since recordings stamped with it were written by the old code.
#
# Versions 1 and 2 were pinned over the two entry functions alone, which let a change to a label
# table or the prefiltering format move the pass's output under an unchanged version. From version
# 3 the digest also covers what the two call and what decides the labels they write
# (``_PASS_SCOPE_EDF`` and every resolution-side definition in ``channel_labels``); the older pins
# keep their two-function digest, which is what the scheme recorded when they were written. From
# version 4 the pass numbers ``MISC_<n>`` in stored order, so ``compute_channel_order`` and the MISC
# label definitions are inside it too. From version 5 the auxiliary roles live in
# ``channel_rules.json``, so the digest covers that file's parsed content as well: a table a
# source digest cannot see would move the pass's output under an unchanged version. A rule can ask
# for a unit, so the unit vocabulary in ``processors/units.py`` is inside it too. A channel map is
# inside no digest: it is the deployment's, and each recording's record seals the one that named it.
# From version 8 the pass reads registered channel patterns under a declared modality, so
# ``processors/channel_patterns.py`` is inside it; the patterns themselves are deployment data,
# sealed per recording as a map is. Version 9 moves the within-group order keys out to
# ``channel_labels.channel_order_rank``, outside the pass with the rest of the channel order. Version 10
# lets a name be registered as an accelerometer axis, in ``channel_labels``, already inside the pass, and
# reads nothing from an ``_orig`` suffix, so a registered name may fill the label field. Version 11 fails closed on
# annotation text, canonicalises the unit and caps ECG and EMG lead numbers; its scope adds the entry point, the strip
# and the annotation-signal predicate, so a change to what reaches the stored bytes moves the version too.
PINNED_SOURCE_DIGESTS = {
    1: "0a9d581ddfab1a3f05ffd1f7b024feff1ae13a4a38302c6173b2f3707d67b4a0",
    2: "742540826cb2490ebfb2dbcd4677ccc1223a14c0eb44270b770e013736d5b79c",
    3: "8252d47cc2ad9a6f0709b939fe9757f407eb59cf9bcb778e991e5ba3093e3a6e",
    4: "f18975887e354c24381acc827e4b372671f8114a5cdfe2d927e69690171252bf",
    5: "44cbef20cf3291cff77b5bce85b989194560f319a81fcde2274a82a050b098b9",
    6: "82be1a0df70445928e220b83f249ed31b1416113930ebd932f9458da66fa43f4",
    7: "d218e236128506e561934399abff3664bccb8353b86e43eaec4cab8f545f23a2",
    8: "39ecc141b1ca7cb098b527ec37b1ed5e075a372673e1aa9d4df8c5a289c8b5cb",
    9: "8f8b73b9cc4778b343808f276c223f4f88f5ec03c5323ecf9554fff53e7fe25a",
    10: "67999a2588c2b85e6c481cf2aedb4c4a516d529b1fb42ebd512dbd9dc6dfb157",
    11: "c121acac04c6088a77e245e9b0f817fb1e26f30fa988645b4ca646ff4deb33ec",
    12: "cc6f79d99d7b52a2fad81e221a6dfd3d52c3751cb6efb2f6e41ee83c93e55add",
}
_TWO_FUNCTION_VERSIONS = frozenset({1, 2})

#: Definitions in ``processors/edf.py`` inside the pass from version 3: the two entry points, the
#: helpers they call, and the parse-time label resolution whose ``canonical_label`` they write.
_PASS_SCOPE_EDF = (
    "_build_clean_header",
    "deidentify_signal_infos",
    "_ascii_clean",
    "_pad",
    "_SYMBOL_MAP",
    "format_prefiltering",
    "parse_prefiltering",
    "extract_signal_type",
    "_DEFAULT_TYPE_MATCHERS",
    "compute_channel_order",
    "MISC_LABEL_PREFIX",
    "_MISC_LABEL",
    # From version 11: the entry point, the annotation-signal predicate, the layout refusal, the strip and the
    # read-back that decides annotation_text_preserved.
    "process_edf_file",
    "parse_signal_infos",
    "ANNOTATION_LABELS",
    "is_annotation_label",
    "_TAL_START",
    "_TAL_FIRST_BYTES",
    "_NOT_TAL_TEXT",
    "_TAL_TEXT",
    "looks_like_tal",
    "resolve_unknown_record_count",
    "record_layout_error",
    "_channel_layout",
    "unnamed_annotation_signals",
    "_refuse_unnamed_annotation_signals",
    "_TIMEKEEPING_ONLY",
    "annotation_text_remains",
    "normalise_edf_records",
    "_strip_annotation_text_inplace",
    "_encode_tal_record",
    "_encode_timekeeping_tal",
    "_encode_tal_entry",
    "_format_onset",
    "rewrite_edf_header",
    "reorder_edf_channels",
)
#: Definitions in ``processors/channel_labels.py`` outside the pass: the layout assessment and the
#: channel order, which ``CHANNEL_ORDER_VERSION`` versions. Everything else in the module is inside,
#: so a helper added to the label resolution is covered without anyone remembering to list it.
_OUTSIDE_PASS_CHANNEL_LABELS = frozenset(
    {
        "LAYOUT_REFERENTIAL",
        "LAYOUT_BIPOLAR",
        "LAYOUT_MIXED",
        "LAYOUT_UNKNOWN",
        "assess_channel_layout",
        "CHANNEL_ORDER_VERSION",
        "CANONICAL_EEG_ORDER",
        "_EEG_ORDER_RANK",
        "_UNRANKED",
        "eeg_order_rank",
        "_CONTACT_PARTS",
        "_contact_rank",
        "contact_order_rank",
        "channel_order_rank",
    }
)

SECRET = b"Seizure onset, patient Doe"


def _normalised(source: str) -> str:
    """Return a function's source with its docstring dropped and formatting canonicalised."""
    node = ast.parse(textwrap.dedent(source)).body[0]
    first = node.body[0] if node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        node.body = node.body[1:]
    return ast.unparse(node)


def _source_digest(*sources: str) -> str:
    return hashlib.sha256("\n".join(_normalised(s) for s in sources).encode()).hexdigest()


def _strip_docstrings(node: ast.AST) -> ast.AST:
    for child in ast.walk(node):
        body = getattr(child, "body", None)
        if isinstance(child, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and body:
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                child.body = body[1:] or [ast.Pass()]
    return node


def _defined_names(node: ast.stmt) -> set[str]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return {node.name}
    if isinstance(node, ast.Assign):
        return {t.id for t in node.targets if isinstance(t, ast.Name)}
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return {node.target.id}
    return set()


def _module_definitions(module) -> list[ast.stmt]:
    tree = _strip_docstrings(ast.parse(inspect.getsource(module)))
    return [node for node in tree.body if _defined_names(node)]


def _pass_scope_source() -> str:
    """The canonical source of everything inside the pass from version 3, in a fixed order."""
    from recordings.processors import channel_labels, channel_patterns, edf, units

    by_name = {}
    for node in _module_definitions(edf):
        for name in _defined_names(node):
            by_name[name] = node
    missing = [name for name in _PASS_SCOPE_EDF if name not in by_name]
    assert not missing, f"the pass scope names definitions edf.py no longer has: {missing}"
    parts = [ast.unparse(by_name[name]) for name in _PASS_SCOPE_EDF]
    parts += [
        ast.unparse(node)
        for node in _module_definitions(channel_labels)
        if not _defined_names(node) <= _OUTSIDE_PASS_CHANNEL_LABELS
    ]
    rules = json.loads(channel_labels._CHANNEL_RULES_PATH.read_text(encoding="utf-8"))
    parts.append(json.dumps(rules, sort_keys=True))
    parts += [ast.unparse(node) for node in _module_definitions(units)]
    parts += [ast.unparse(node) for node in _module_definitions(channel_patterns)]
    return "\n".join(parts)


def current_source_digest(version: int = DEIDENTIFICATION_VERSION) -> str:
    if version in _TWO_FUNCTION_VERSIONS:
        return _source_digest(inspect.getsource(_build_clean_header), inspect.getsource(deidentify_signal_infos))
    return hashlib.sha256(_pass_scope_source().encode()).hexdigest()


class TestVersionBumpDiscipline:
    def test_the_version_names_the_current_source(self):
        assert DEIDENTIFICATION_VERSION in PINNED_SOURCE_DIGESTS, (
            f"DEIDENTIFICATION_VERSION is {DEIDENTIFICATION_VERSION} but no source digest is pinned for it; "
            f"add {current_source_digest()!r} under that key"
        )
        assert PINNED_SOURCE_DIGESTS[DEIDENTIFICATION_VERSION] == current_source_digest(), (
            "the de-identification pass (its entry points, their helpers or the label resolution) changed but "
            "DEIDENTIFICATION_VERSION did not; bump the "
            f"constant and pin the new digest {current_source_digest()!r} under the new version"
        )

    def test_the_digest_covers_the_helpers_and_the_label_tables(self):
        scope = _pass_scope_source()
        for name in ("_TEN_TEN_ELECTRODES", "classify_channel", "canonicalise_label_keep_reference", "_ascii_clean"):
            assert name in scope
        for name in ("format_prefiltering", "_SYMBOL_MAP", "_DEFAULT_TYPE_MATCHERS"):
            assert name in scope
        assert "CANONICAL_EEG_ORDER" not in scope
        assert "contact_order_rank" not in scope, "the channel order is versioned by CHANNEL_ORDER_VERSION"
        assert "Resp oronasal" in scope, "the digest must cover the rule table's content"
        assert "cmH2O" in scope, "a rule reads the unit vocabulary, so the digest must cover it"
        assert "pattern_name" in scope, "the pass reads channel patterns, so the digest must cover them"

    def test_versions_are_never_reused(self):
        assert len(set(PINNED_SOURCE_DIGESTS.values())) == len(PINNED_SOURCE_DIGESTS)

    def test_the_digest_ignores_docstrings_and_comments(self):
        a = "def f(x):\n    return x + 1\n"
        b = 'def f(x):\n    """Explain."""\n    # and comment\n    return x + 1  # trailing\n'
        c = "def f(x):\n    return x + 2\n"
        assert _source_digest(a) == _source_digest(b)
        assert _source_digest(a) != _source_digest(c)


_stems = itertools.count(1)


def _stage(user, tmp_path, content: bytes, ext: str = ".edf"):
    stem = f"{next(_stems):032X}"
    staging = tmp_path / "staging"
    uploads = tmp_path / "uploads"
    staging.mkdir(parents=True, exist_ok=True)
    uploads.mkdir(parents=True, exist_ok=True)
    staged = staging / f"{stem}{ext}"
    staged.write_bytes(content)
    recording = Recording.objects.create(
        author=user,
        original_name="patient-doe-export" + ext,
        stored_name=f"{stem}{ext}",
        file_extension=ext,
        file_size=len(content),
        file_path=str(staged),
        file_hash=hashlib.sha256(content).hexdigest(),
        content_hash="",
        status=Recording.Status.PENDING,
    )
    return recording, staging, uploads


def _ingest(user, tmp_path, content: bytes | None = None, ext: str = ".edf", **task_kwargs):
    if content is None:
        content = _make_edfplus_file(tals_per_record=[[b"+0.0\x14" + SECRET + b"\x14\x00"]])
    recording, staging, uploads = _stage(user, tmp_path, content, ext=ext)
    with (
        override_settings(RECORDINGS_STAGING_PATH=str(staging), RECORDINGS_UPLOAD_PATH=str(uploads)),
        patch("notifications.tasks.send_push_to_user.delay"),
    ):
        process_recording(recording.pk, **task_kwargs)
    recording.refresh_from_db()
    return recording


def _meta(recording):
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return RecordingMeta.objects.get(content_type=ct, object_id=str(recording.pk))


def _final_row(recording):
    return (
        ObjectChangeLog.objects.filter(object_id=str(recording.pk), action=ObjectChangeLog.ACTION_MODIFY)
        .order_by("-created_at", "-pk")
        .first()
    )


def _hash(recording):
    return recording.stored_name.split(".", 1)[0]


@pytest.fixture
def channel_map_file(tmp_path):
    path = tmp_path / "source.json"
    path.write_text(json.dumps({"rules": [{"canonical": "Thorax", "label": ["Rinta"]}]}), encoding="utf-8")
    channel_labels._read_channel_map.cache_clear()
    with override_settings(RECORDING_CHANNEL_MAPS={"source": str(path)}):
        yield path
    channel_labels._read_channel_map.cache_clear()


@pytest.mark.django_db
class TestStamping:
    def test_ingest_stamps_the_current_pass_and_the_strip_decision(self, user, tmp_path):
        recording = _ingest(user, tmp_path)
        meta = _meta(recording)
        assert meta.deidentification_version == DEIDENTIFICATION_VERSION
        assert meta.annotation_text_preserved is False

    def test_preserving_annotations_is_stamped(self, user, tmp_path):
        recording = _ingest(user, tmp_path, preserve_annotations=True)
        assert _meta(recording).annotation_text_preserved is True

    @override_settings(RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS=False)
    def test_a_refused_preserve_request_is_stamped_as_stripped(self, user, tmp_path):
        # The stamp records what the pass did, not what the caller asked for.
        recording = _ingest(user, tmp_path, preserve_annotations=True)
        assert _meta(recording).annotation_text_preserved is False

    def test_the_stamp_comes_from_the_result_not_the_caller(self, user, tmp_path):
        # A direct persistence call, as the import command makes, stamps from what the
        # pass reports: no separate flag exists to fall out of step with it.
        path = tmp_path / "direct.edf"
        path.write_bytes(_make_edfplus_file(tals_per_record=[[b"+0.0\x14" + SECRET + b"\x14\x00"]]))
        result = process_edf_file(path, modality="", strip_annotation_text=False)
        assert result.annotation_text_preserved is True
        recording = Recording.objects.create(
            author=user,
            stored_name="E2E2E2E2E2E2E2E2E2E2E2E2E2E2E2E2.edf",
            file_path=str(path),
            file_extension=".edf",
            file_size=path.stat().st_size,
            status=Recording.Status.READY,
        )
        _save_edf_results(recording, result)
        meta = _meta(recording)
        assert meta.annotation_text_preserved is True
        assert meta.deidentification_version == DEIDENTIFICATION_VERSION

    def test_the_import_command_stamps_the_flag(self, user, tmp_path):
        src = tmp_path / "src"
        src.mkdir()
        (src / "rec.edf").write_bytes(_make_edfplus_file(tals_per_record=[[b"+0.0\x14" + SECRET + b"\x14\x00"]]))
        with override_settings(RECORDINGS_UPLOAD_PATH=str(tmp_path / "uploads")):
            call_command(
                "import_recordings",
                str(src),
                "--preserve-annotations",
                username=user.username,
                structure="flat",
                stdout=StringIO(),
                stderr=StringIO(),
            )
        recording = Recording.objects.get(author=user)
        meta = _meta(recording)
        assert meta.deidentification_version == DEIDENTIFICATION_VERSION
        assert meta.annotation_text_preserved is True
        assert stored_deidentification_record(recording)["annotation_text_preserved"] is True

    def test_a_refresh_leaves_both_fields_alone(self, user, tmp_path):
        from recordings.metadata import refresh_signal_metadata

        recording = _ingest(user, tmp_path)
        # An older pass wrote this file, and it kept its text: a refresh reads the
        # header and cannot know either, so it must not overwrite them.
        RecordingMeta.objects.update(deidentification_version=0, annotation_text_preserved=True, signal_count=99)
        result = refresh_signal_metadata(recording)
        assert result.changed
        meta = _meta(recording)
        assert meta.deidentification_version == 0
        assert meta.annotation_text_preserved is True


@pytest.mark.django_db
class TestAuditRecord:
    @override_settings(RECORDINGS_DISCARD_ORIGINAL_NAME=True)
    def test_the_ready_row_carries_the_record(self, user, tmp_path):
        recording = _ingest(user, tmp_path)
        record = _final_row(recording).extra_payload[DEIDENTIFICATION_RECORD_KEY]
        assert record == {
            "deidentification_version": DEIDENTIFICATION_VERSION,
            "annotation_text_preserved": False,
            "channel_order_version": CHANNEL_ORDER_VERSION,
            "site_channel_rules": "",
            "project_channel_names": {},
            "project_channel_patterns": {},
            "channel_map": None,
            "ingest_overrides": {
                "RECORDINGS_DISCARD_ORIGINAL_NAME": True,
                "RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS": False,
                "RECORDINGS_DISCARD_SOURCE_CHANNEL_METADATA": False,
                "RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS": True,
            },
        }
        assert set(record["ingest_overrides"]) == set(INGEST_OVERRIDE_SETTINGS)

    def test_the_record_names_the_map_that_named_the_channels(self, user, tmp_path, channel_map_file):
        recording = _ingest(user, tmp_path, channel_map="source")
        record = stored_deidentification_record(recording)
        assert record["channel_map"] == {
            "key": "source",
            "digest": hashlib.sha256(channel_map_file.read_bytes()).hexdigest(),
        }
        assert verify_derived_state(_final_row(recording)).ok is True

    def test_a_map_that_cannot_be_used_fails_the_recording(self, user, tmp_path):
        recording = _ingest(user, tmp_path, channel_map="absent")
        assert recording.status == Recording.Status.FAILED
        assert "absent" in recording.processing_error

    def test_a_map_leaves_no_trace_on_what_a_reader_receives(self, client, user, tmp_path, channel_map_file):
        recording = _ingest(user, tmp_path, channel_map="source")
        client.force_login(user)
        assert "channel_map" not in json.dumps(client.get(f"/recordings/api/v1/{_hash(recording)}").json())

    def test_the_import_command_seals_the_map(self, user, tmp_path, channel_map_file):
        src = tmp_path / "src"
        src.mkdir()
        (src / "rec.edf").write_bytes(_make_edfplus_file(tals_per_record=[[b"+0.0\x14\x14\x00"]]))
        with override_settings(RECORDINGS_UPLOAD_PATH=str(tmp_path / "uploads")):
            call_command(
                "import_recordings",
                str(src),
                "--channel-map",
                "source",
                username=user.username,
                structure="flat",
                stdout=StringIO(),
                stderr=StringIO(),
            )
        job = ImportJob.objects.get()
        assert job.channel_map == "source"
        assert stored_deidentification_record(Recording.objects.get(author=user))["channel_map"]["key"] == "source"

    def test_the_import_command_refuses_a_map_it_does_not_have(self, user, tmp_path):
        with pytest.raises(CommandError, match="No channel map"):
            call_command("import_recordings", str(tmp_path), "--channel-map", "absent", username=user.username)
        assert not ImportJob.objects.exists()

    def test_a_linked_file_refuses_a_map(self, superuser, tmp_path, channel_map_file):
        with pytest.raises(CommandError, match="--channel-map cannot be used with --link"):
            call_command(
                "import_recordings",
                str(tmp_path),
                "--link",
                "--source-deidentified",
                "--channel-map",
                "source",
                username=superuser.username,
            )

    def test_the_record_is_read_back_from_the_trail(self, user, tmp_path):
        recording = _ingest(user, tmp_path, preserve_annotations=True)
        assert stored_deidentification_record(recording)["annotation_text_preserved"] is True

    def test_a_recording_without_a_record_reads_as_none(self, user):
        from model_bakery import baker

        assert stored_deidentification_record(baker.make("recordings.Recording", author=user)) is None

    def test_the_record_verifies_as_sealed(self, user, tmp_path):
        recording = _ingest(user, tmp_path)
        result = verify_derived_state(_final_row(recording))
        assert result.ok is True
        assert result.digests == {"signal_info_digest_v2": "ok", DEIDENTIFICATION_RECORD_KEY: "record"}

    def test_editing_the_record_breaks_the_row_hash(self, user, tmp_path):
        recording = _ingest(user, tmp_path)
        row = _final_row(recording)
        assert verify_change_hash(row) is True
        row.extra_payload[DEIDENTIFICATION_RECORD_KEY]["annotation_text_preserved"] = True
        row.save(update_fields=["extra_payload"])
        assert verify_change_hash(row) is False

    def test_a_failed_ingest_records_nothing(self, user, tmp_path):
        recording = _ingest(user, tmp_path, content=b"not an edf file at all " * 20)
        assert recording.status == Recording.Status.FAILED
        assert DEIDENTIFICATION_RECORD_KEY not in _final_row(recording).extra_payload
        assert stored_deidentification_record(recording) is None

    def test_a_format_no_pass_reads_is_failed_and_records_nothing(self, user, tmp_path):
        """A file neither EDF nor converted (its converter gone since the upload) is not stored as READY (2a-08)."""
        recording = _ingest(user, tmp_path, content=b"opaque bytes", ext=".bin")
        assert recording.status == Recording.Status.FAILED
        assert "No converter" in recording.processing_error
        assert DEIDENTIFICATION_RECORD_KEY not in _final_row(recording).extra_payload


@pytest.mark.django_db
class TestServed:
    def test_both_fields_reach_a_de_identifying_reader_on_detail_and_slice(self, client, user, make_user, tmp_path):
        recording = _ingest(user, tmp_path, preserve_annotations=True)
        reader = make_user()
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct, object_id=str(recording.pk), access_giver=user, access_target=reader, can_read=True
        )
        client.force_login(reader)
        base = f"/recordings/api/v1/{_hash(recording)}"
        detail = client.get(base).json()["meta"]
        assert detail["deidentification_version"] == DEIDENTIFICATION_VERSION
        assert detail["annotation_text_preserved"] is True
        sliced = client.get(f"{base}/slice?t_start=0&t_end=1").json()["meta"]
        assert sliced["deidentification_version"] == DEIDENTIFICATION_VERSION
        assert sliced["annotation_text_preserved"] is True
        assert sliced["channel_order_version"] == CHANNEL_ORDER_VERSION
        assert sliced["channel_layout"] == detail["channel_layout"]


def _run_report(*args, **kwargs) -> str:
    out = StringIO()
    call_command("deidentification_report", *args, stdout=out, stderr=out, **kwargs)
    return out.getvalue()


@pytest.mark.django_db
class TestReportCommand:
    def test_text_report_lists_every_ready_recording_and_flags_the_behind_ones(self, user, tmp_path):
        current = _ingest(user, tmp_path)
        older = _ingest(user, tmp_path / "b")
        RecordingMeta.objects.filter(object_id=str(older.pk)).update(deidentification_version=0)
        out = _run_report()
        assert _hash(current) in out and _hash(older) in out
        assert f"Current pass: de-identification v{DEIDENTIFICATION_VERSION}" in out
        assert "2 recording(s); 1 behind the current pass; 1 processed before the record existed" in out
        older_line = next(line for line in out.splitlines() if line.startswith(_hash(older)))
        assert "behind" in older_line and "unknown" in older_line
        current_line = next(line for line in out.splitlines() if line.startswith(_hash(current)))
        assert "behind" not in current_line and "stripped" in current_line
        assert "RECORDINGS_DISCARD_ORIGINAL_NAME=F" in current_line

    def test_json_report_shape(self, user, tmp_path):
        recording = _ingest(user, tmp_path, preserve_annotations=True)
        report = json.loads(_run_report("--format", "json"))
        assert report["current"]["deidentification_version"] == DEIDENTIFICATION_VERSION
        assert report["current"]["channel_order_version"] == CHANNEL_ORDER_VERSION
        assert set(report["current"]["ingest_overrides"]) == set(INGEST_OVERRIDE_SETTINGS)
        assert report["behind_count"] == 0
        [row] = report["recordings"]
        assert row["hash"] == _hash(recording)
        assert row["deidentification_version"] == DEIDENTIFICATION_VERSION
        assert row["annotation_text_preserved"] is True
        assert row["behind"] is False
        assert row["audit_record"]["ingest_overrides"]["RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS"] is True

    def test_a_pre_record_row_reports_the_flag_as_unknown(self, user, tmp_path):
        _ingest(user, tmp_path)
        RecordingMeta.objects.update(deidentification_version=0, annotation_text_preserved=True)
        [row] = json.loads(_run_report("--format", "json"))["recordings"]
        assert row["deidentification_version"] == 0
        assert row["annotation_text_preserved"] is None
        assert row["behind"] is True

    def test_a_format_stored_without_a_pass_is_not_behind(self, user, tmp_path):
        # A pass from version 11 fails such a file; one an older version stored is still READY.
        recording = _ingest(user, tmp_path, content=b"opaque bytes", ext=".bin")
        Recording.objects.filter(pk=recording.pk).update(status=Recording.Status.READY)
        report = json.loads(_run_report("--format", "json"))
        [row] = report["recordings"]
        assert row["deidentification_version"] is None
        assert row["behind"] is False
        assert report["behind_count"] == 0
        assert "no pass applies" in _run_report()

    def test_one_recording_by_its_url_hash(self, user, tmp_path):
        wanted = _ingest(user, tmp_path)
        _ingest(user, tmp_path / "b")
        report = json.loads(_run_report("--recording", _hash(wanted).lower(), "--format", "json"))
        assert [row["hash"] for row in report["recordings"]] == [_hash(wanted)]

    def test_an_unknown_hash_is_refused(self, user, tmp_path):
        _ingest(user, tmp_path)
        with pytest.raises(CommandError, match="No ingested recording"):
            _run_report("--recording", "F" * 32)
        with pytest.raises(CommandError, match="32-character"):
            _run_report("--recording", "short")

    def test_failed_and_trashed_recordings_are_left_out(self, user, tmp_path):
        failed = _ingest(user, tmp_path, content=b"not an edf file at all " * 20)
        assert failed.status == Recording.Status.FAILED
        trashed = _ingest(user, tmp_path / "b")
        from django.utils import timezone

        Recording.objects.filter(pk=trashed.pk).update(deleted_at=timezone.now())
        assert json.loads(_run_report("--format", "json"))["recordings"] == []

    def test_the_run_is_audited_as_a_command(self, user, tmp_path):
        _ingest(user, tmp_path)
        _run_report()
        activity = Activity.objects.get(verb="recordings.deidentification_report")
        assert activity.interface == Activity.Interface.COMMAND
        assert activity.metadata == {"format": "text", "recording_count": 1}

    def test_the_report_names_no_uploaded_filename(self, user, tmp_path):
        _ingest(user, tmp_path)
        for out in (_run_report(), _run_report("--format", "json")):
            assert "patient-doe" not in out
            assert SECRET.decode() not in out
