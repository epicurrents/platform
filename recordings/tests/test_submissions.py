"""The validating submission path: the gate, the pool endpoints, the ledger and the pooled ingest run.

Covers ``recordings.submissions`` (profile registry and every generic check, pinned to what the
de-identifier actually writes), the ``/submissions/...`` endpoints (who may submit, a refusal
writing nothing, an acceptance writing the spool and a row with no client filename on a ledger the
server resolves, the audit rows carrying codes and never a message), ``ingest_pooled_submissions``
(the delay, the system author, the dataset membership, the deleted file row, the profile's ingest
callable, the failure path), and the ``library.release_dataset`` maintenance operation. Configuring
a pool is covered in ``library/tests/test_pools.py``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.utils import timezone

from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity
from epicurrents.models import AccessRight
from epicurrents.permissions import can_read_object
from epicurrents.system_user import get_system_user
from library.models import Dataset, DatasetItem, DatasetItemSubject, DatasetMeta
from maintenance.operations import get_operation
from recordings import tasks
from recordings.models import Recording, SubmissionFile, SubmissionLedger
from recordings.processors.edf import _build_clean_header, parse_edf_header, parse_signal_infos
from recordings.processors.redither import REDITHER_VERSION
from recordings.submissions import (
    ATTESTATION_KEY,
    BLANK_PATIENT,
    BLANK_RECORDING,
    BLANK_START_DATE,
    BLANK_START_TIME,
    DEFAULT_FORBIDDEN_SIDECAR_KEYS,
    SUBJECT_FIELDS_KEY,
    HeldFileCopy,
    IngestProfile,
    PoolUnavailable,
    SubmissionRefused,
    Violation,
    accept_submission,
    attestation,
    can_submit_to_dataset,
    get_ingest_profile,
    months_after,
    parse_sidecar,
    public_profile,
    register_ingest_profile,
    reset_ingest_profiles,
    spool_held_file,
    validate_file,
    validate_sidecar,
    validate_subject_fields,
    validate_submission,
    validate_upload,
)
from recordings.tasks import ingest_pooled_submissions
from recordings.tests.test_edf_processor import _make_edf_data, _make_edf_header

pytestmark = pytest.mark.django_db

POOLS_URL = "/recordings/api/v1/submissions/pools"
PROFILES_URL = "/recordings/api/v1/submissions/profiles"

SIGNALS = [
    {"label": "EEG Fp1", "unit": "uV", "phys_min": -100.0, "phys_max": 100.0, "sample_count": 256},
    {"label": "EEG Fp2", "unit": "uV", "phys_min": -100.0, "phys_max": 100.0, "sample_count": 256},
]


def _profile(**overrides) -> IngestProfile:
    fields = {
        "key": "test.pool",
        "channels": ("Fp1", "Fp2"),
        "sampling_rate": 256.0,
        "physical_unit": "uV",
        "physical_min": -100.0,
        "physical_max": 100.0,
        "digital_min": -32768,
        "digital_max": 32767,
        "durations_seconds": (2.0,),
        "required_sidecar_keys": ("profile_version",),
    }
    fields.update(overrides)
    return IngestProfile(**fields)


def _edf(*, n_records=2, signals=None, **header) -> bytes:
    fields = {
        "patient": BLANK_PATIENT,
        "recording": BLANK_RECORDING,
        "startdate": BLANK_START_DATE,
        "starttime": BLANK_START_TIME,
    }
    fields.update(header)
    signals = SIGNALS if signals is None else signals
    return _make_edf_header(signals=signals, n_records=n_records, **fields) + _make_edf_data(
        signals, n_records=n_records
    )


def _sidecar(data: bytes, **extra) -> dict:
    return {"recording_sha256": hashlib.sha256(data).hexdigest(), "profile_version": "1", **extra}


def _codes(violations: list[Violation]) -> set[str]:
    return {v.code for v in violations}


@pytest.fixture(autouse=True)
def _registry():
    reset_ingest_profiles()
    yield
    reset_ingest_profiles()


@pytest.fixture
def spool(settings, tmp_path):
    settings.RECORDINGS_SUBMISSION_SPOOL_PATH = str(tmp_path / "spool")
    settings.RECORDINGS_STAGING_PATH = str(tmp_path / "staging")
    settings.RECORDINGS_UPLOAD_PATH = str(tmp_path / "uploads")
    return tmp_path / "spool"


@pytest.fixture
def pool(make_user):
    """An open pool whose group holds one contributor; returns (dataset, contributor, group)."""
    author = make_user()
    group = Group.objects.create(name="Contributors")
    dataset = Dataset.objects.create(
        author=author,
        name="Pool",
        release_gated=True,
        submission_profile="test.pool",
        submission_group=group,
        submissions_open=True,
    )
    contributor = make_user()
    contributor.groups.add(group)
    register_ingest_profile(_profile())
    return dataset, contributor, group


def _client(user) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _submit(client, dataset, data: bytes, sidecar, *, filename="prepared.edf"):
    body = sidecar if isinstance(sidecar, bytes) else json.dumps(sidecar).encode()
    return client.post(
        f"{POOLS_URL}/{dataset.object_hash}/files",
        {
            "file": SimpleUploadedFile(filename, data, content_type="application/octet-stream"),
            "sidecar": SimpleUploadedFile("prepared.json", body, content_type="application/json"),
        },
    )


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


class TestGate:
    def test_blank_values_are_what_the_deidentifier_writes(self):
        data = _edf(
            patient="Jane Doe", recording="Startdate 01-JAN-2024 A B C", startdate="01.01.24", starttime="12.00.00"
        )
        header = parse_edf_header(data)
        clean = _build_clean_header(header, parse_signal_infos(data, header))
        assert clean[8:88].decode().strip() == BLANK_PATIENT
        assert clean[88:168].decode().strip() == BLANK_RECORDING
        assert clean[168:176].decode() == BLANK_START_DATE
        assert clean[176:184].decode() == BLANK_START_TIME

    def test_prepared_file_passes(self):
        data = _edf()
        assert validate_submission(_profile(), data, _sidecar(data)) == []

    def test_not_an_edf(self):
        junk = b"not a file at all" * 20
        assert _codes(validate_submission(_profile(), junk, _sidecar(junk))) == {"format"}
        assert _codes(validate_submission(_profile(), b"", _sidecar(b""))) == {"format"}

    @pytest.mark.parametrize(
        "field",
        [
            {"patient": "Jane Doe"},
            {"recording": "Startdate 01-JAN-2024 A B C"},
            {"startdate": "01.01.24"},
            {"starttime": "12.00.00"},
        ],
    )
    def test_identification_must_be_blanked(self, field):
        data = _edf(**field)
        assert "identification" in _codes(validate_submission(_profile(), data, _sidecar(data)))

    def test_annotation_channel_refused(self):
        signals = [*SIGNALS, {"label": "EDF Annotations", "sample_count": 32}]
        data = _edf(signals=signals, reserved="EDF+C")
        assert "annotations" in _codes(validate_submission(_profile(), data, _sidecar(data)))

    def test_truncated_file_refused(self):
        data = _edf()[:-10]
        assert "truncated" in _codes(validate_submission(_profile(), data, _sidecar(data)))

    def test_channel_set_and_order(self):
        data = _edf(signals=list(reversed(SIGNALS)))
        codes = _codes(validate_submission(_profile(), data, _sidecar(data)))
        assert "channels" in codes
        extra = _edf(
            signals=[
                *SIGNALS,
                {"label": "ECG", "unit": "mV", "phys_min": -100.0, "phys_max": 100.0, "sample_count": 256},
            ]
        )
        assert "channels" in _codes(validate_submission(_profile(), extra, _sidecar(extra)))

    def test_rate_unit_and_ranges(self):
        rate = _edf(signals=[{**s, "sample_count": 200} for s in SIGNALS])
        assert "sampling_rate" in _codes(validate_submission(_profile(), rate, _sidecar(rate)))
        unit = _edf(signals=[{**s, "unit": "mV"} for s in SIGNALS])
        assert "unit" in _codes(validate_submission(_profile(), unit, _sidecar(unit)))
        phys = _edf(signals=[{**s, "phys_max": 200.0} for s in SIGNALS])
        assert "range" in _codes(validate_submission(_profile(), phys, _sidecar(phys)))
        dig = _edf(signals=[{**s, "dig_min": -2048, "dig_max": 2047} for s in SIGNALS])
        assert "range" in _codes(validate_submission(_profile(), dig, _sidecar(dig)))

    def test_duration_must_be_one_of_the_fixed_lengths(self):
        data = _edf(n_records=3)
        assert "duration" in _codes(validate_submission(_profile(), data, _sidecar(data)))
        assert "duration" not in _codes(
            validate_submission(_profile(durations_seconds=(2.0, 3.0)), data, _sidecar(data))
        )

    def test_records_must_be_one_second_long_whatever_the_profile(self):
        signals = [{**s, "sample_count": 512} for s in SIGNALS]
        data = _edf(n_records=1, rec_duration=2.0, signals=signals)
        assert "record_duration" in _codes(validate_submission(IngestProfile(key="loose"), data, _sidecar(data)))
        assert "record_duration" not in _codes(
            validate_submission(IngestProfile(key="loose"), _edf(), _sidecar(_edf()))
        )

    def test_unpinned_profile_checks_nothing_about_the_file(self):
        data = _edf(n_records=3, signals=[{**s, "sample_count": 200, "unit": "mV"} for s in SIGNALS])
        assert validate_submission(IngestProfile(key="loose"), data, _sidecar(data)) == []

    def test_sidecar_must_be_an_object(self):
        data = _edf()
        assert _codes(validate_submission(_profile(), data, ["list"])) == {"sidecar_shape"}
        assert _codes(validate_submission(_profile(), data, None)) == {"sidecar_shape"}

    def test_forbidden_keys_refused_anywhere(self):
        data = _edf()
        top = _sidecar(data, annotations=[])
        assert "sidecar_forbidden_key" in _codes(validate_submission(_profile(), data, top))
        nested = _sidecar(data, events=[{"onset_seconds": 1, "code": "x", "text": "a spike"}])
        violations = validate_submission(_profile(), data, nested)
        assert "sidecar_forbidden_key" in _codes(violations)
        assert any("events[0].text" in v.message for v in violations)
        own = _sidecar(data, centre="here")
        assert "sidecar_forbidden_key" in _codes(
            validate_submission(_profile(forbidden_sidecar_keys=("centre",)), data, own)
        )

    def test_server_keys_are_refused_unless_the_server_built_the_sidecar(self):
        data = _edf()
        profile = _profile(server_sidecar_keys=("derived",))
        sidecar = _sidecar(data, derived=[])
        assert _codes(validate_submission(profile, data, sidecar)) == {"sidecar_server_key"}
        assert validate_submission(profile, data, sidecar, server_built=True) == []
        assert validate_submission(profile, data, _sidecar(data)) == []

    def test_a_sidecar_the_pooled_ingest_could_not_read_is_refused(self):
        data = _edf()
        malformed = _sidecar(data, events=[{"class": "event", "duration": 0}])
        violations = validate_submission(_profile(), data, malformed)
        assert _codes(violations) == {"sidecar_shape"}
        assert any("events[0] has no numeric start" in v.message for v in violations)
        viewer = _sidecar(
            data,
            events=[{"class": "event", "start": 1, "duration": 0, "value": "", "codes": {}}],
            interruptions=[[2, 1]],
            labels=[{"class": "label", "value": "", "codes": {}}],
        )
        assert validate_submission(_profile(), data, viewer) == []

    def test_required_keys_and_declared_hash(self):
        data = _edf()
        missing = {"recording_sha256": hashlib.sha256(data).hexdigest()}
        assert "sidecar_missing_key" in _codes(validate_submission(_profile(), data, missing))
        assert "sidecar_missing_key" in _codes(validate_submission(_profile(), data, {"profile_version": "1"}))
        wrong = _sidecar(data)
        wrong["recording_sha256"] = hashlib.sha256(b"other").hexdigest()
        assert "sidecar_hash" in _codes(validate_submission(_profile(), data, wrong))
        upper = _sidecar(data)
        upper["recording_sha256"] = upper["recording_sha256"].upper()
        assert validate_submission(_profile(), data, upper) == []
        not_hex = _sidecar(data)
        not_hex["recording_sha256"] = 12
        assert "sidecar_hash" in _codes(validate_submission(_profile(), data, not_hex))

    def test_a_signal_reserved_field_must_be_blank(self):
        data = bytearray(_edf())
        header = parse_edf_header(bytes(data))
        offset = 256 + header.signal_count * (256 - 32)
        data[offset : offset + 32] = b"SITE LAB 3 PT JD".ljust(32)
        assert _codes(validate_file(_profile(), bytes(data))) == {"signal_reserved"}
        assert validate_file(_profile(), _edf()) == []

    def test_the_deidentifier_blanks_the_signal_reserved_field(self):
        data = bytearray(_edf())
        header = parse_edf_header(bytes(data))
        offset = 256 + header.signal_count * (256 - 32)
        data[offset : offset + 32] = b"SITE LAB 3 PT JD".ljust(32)
        clean = _build_clean_header(header, parse_signal_infos(bytes(data), header))
        assert b"SITE LAB" not in clean
        assert clean[offset : offset + 32 * header.signal_count] == b" " * 32 * header.signal_count

    def test_a_deeply_nested_sidecar_is_a_shape_violation_not_a_crash(self):
        data = _edf()
        deep = 1
        for _ in range(2000):
            deep = {"a": deep}
        sidecar = _sidecar(data, x=deep)
        assert _codes(validate_sidecar(_profile(), sidecar, data)) == {"sidecar_shape"}
        # Past what either the parser or the gate's walk can hold: refused as JSON, or as a shape, never a crash.
        raw = b'{"x":' + b'{"a":' * 50000 + b"1" + b"}" * 50001
        try:
            document = parse_sidecar(raw)
        except ValueError:
            return
        assert _codes(validate_sidecar(_profile(), document, data)) == {"sidecar_shape"}

    @pytest.mark.parametrize("raw", [b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}'])
    def test_non_finite_numbers_are_refused_at_parse(self, raw):
        with pytest.raises(ValueError):
            parse_sidecar(raw)

    @pytest.mark.parametrize("extra", [{"x": float("nan")}, {"x": "a\u0000b"}, {"a\u0000": 1}])
    def test_values_the_store_cannot_hold_are_shape_violations(self, extra):
        data = _edf()
        assert _codes(validate_sidecar(_profile(), _sidecar(data, **extra), data)) == {"sidecar_shape"}

    def test_a_profile_validator_that_raises_is_a_violation(self, caplog):
        def broken(sidecar):
            raise KeyError("Jane Doe")

        data = _edf()
        violations = validate_sidecar(_profile(validate_sidecar=broken), _sidecar(data), data)
        assert _codes(violations) == {"sidecar_profile"}
        assert "Jane" not in caplog.text

    def test_profile_validator_runs_after_shape_checks_pass(self):
        seen = []

        def check(sidecar):
            seen.append(sidecar)
            return [Violation("age_band", "unknown band")] if sidecar.get("age_band") == "?" else []

        data = _edf()
        profile = _profile(validate_sidecar=check)
        assert validate_submission(profile, data, _sidecar(data, age_band="?")) == [
            Violation("age_band", "unknown band")
        ]
        assert validate_submission(profile, data, _sidecar(data, age_band="adult")) == []
        assert "sidecar_hash" in _codes(
            validate_submission(profile, data, {"recording_sha256": "00", "profile_version": "1"})
        )
        assert len(seen) == 2

    def test_registry(self):
        register_ingest_profile(_profile())
        assert get_ingest_profile("test.pool") == _profile()
        register_ingest_profile(_profile(sampling_rate=500.0))
        assert get_ingest_profile("test.pool").sampling_rate == 500.0
        assert get_ingest_profile("missing") is None
        with pytest.raises(ValueError):
            register_ingest_profile(IngestProfile(key="not a key!"))

    @pytest.mark.parametrize(
        "channel", ["Chin", "Fz-Cz", "T3", "EEG Fp1", "Fp1 ", "", "X" * 17, "Kanavaä", "EDF Annotations"]
    )
    def test_registry_refuses_a_channel_the_platform_resolves_elsewhere(self, channel):
        with pytest.raises(ValueError, match="no file can carry"):
            register_ingest_profile(_profile(channels=("Fp1", channel)))
        assert get_ingest_profile("test.pool") is None

    @pytest.mark.parametrize("channel", ["Fp1", "T7", "C3-P3", "EMG/Chin", "LOC", "ECG", "Photic"])
    def test_a_channel_labelled_as_published_passes_the_gate(self, channel):
        profile = _profile(channels=(channel,))
        register_ingest_profile(profile)
        signals = [{**SIGNALS[0], "label": channel}]
        assert validate_file(profile, _edf(signals=signals)) == []


# ---------------------------------------------------------------------------
# Who may submit
# ---------------------------------------------------------------------------


class TestWhoMaySubmit:
    def test_group_member_of_an_open_pool_only(self, pool, make_user, superuser):
        dataset, contributor, group = pool
        assert can_submit_to_dataset(contributor, dataset)
        assert not can_submit_to_dataset(make_user(), dataset)
        assert not can_submit_to_dataset(dataset.author, dataset)
        assert not can_submit_to_dataset(superuser, dataset)
        assert not can_submit_to_dataset(None, dataset)
        dataset.release_gated = False
        assert not can_submit_to_dataset(contributor, dataset)
        dataset.release_gated = True
        dataset.submissions_open = False
        assert not can_submit_to_dataset(contributor, dataset)
        dataset.submissions_open = True
        dataset.submission_profile = ""
        assert not can_submit_to_dataset(contributor, dataset)
        dataset.submission_profile = "test.pool"
        dataset.submission_group = None
        assert not can_submit_to_dataset(contributor, dataset)

    def test_endpoints_refuse_outsiders_as_though_no_pool_existed(self, pool, spool, make_user):
        dataset, contributor, group = pool
        data = _edf()
        assert Client().get(POOLS_URL).status_code == 401
        assert _submit(Client(), dataset, data, _sidecar(data)).status_code == 401
        outsider = _client(make_user())
        assert outsider.get(POOLS_URL).json() == []
        assert _submit(outsider, dataset, data, _sidecar(data)).status_code == 404
        assert _submit(_client(dataset.author), dataset, data, _sidecar(data)).status_code == 404
        other = Dataset.objects.create(author=dataset.author, name="Plain")
        assert _submit(_client(contributor), other, data, _sidecar(data)).status_code == 404
        assert SubmissionLedger.objects.count() == 0
        assert SubmissionFile.objects.count() == 0


# ---------------------------------------------------------------------------
# Pools, the ledger and files
# ---------------------------------------------------------------------------


class TestPoolEndpoints:
    def test_lists_open_pools_with_their_profiles(self, pool, make_user):
        dataset, contributor, group = pool
        client = _client(contributor)
        response = client.get(POOLS_URL)
        assert response.status_code == 200, response.content
        (row,) = response.json()
        assert set(row) == {"dataset_hash", "name", "profile", "subject_fields"}
        assert row["subject_fields"] == []
        assert row["dataset_hash"] == dataset.object_hash
        assert row["name"] == "Pool"
        assert row["profile"] == {
            "key": "test.pool",
            "channels": ["Fp1", "Fp2"],
            "sampling_rate": 256.0,
            "physical_unit": "uV",
            "physical_min": -100.0,
            "physical_max": 100.0,
            "digital_min": -32768,
            "digital_max": 32767,
            "durations_seconds": [2.0],
            "required_sidecar_keys": ["recording_sha256", "profile_version"],
            "forbidden_sidecar_keys": sorted(DEFAULT_FORBIDDEN_SIDECAR_KEYS),
            "min_recording_age_months": None,
            "attestation": None,
        }
        activity = Activity.objects.filter(verb="recordings.submission.pool.list").latest("pk")
        assert activity.metadata == {"returned_count": 1}
        assert activity.target_content_type is None
        assert SubmissionLedger.objects.count() == 0

    def test_listing_leaves_out_closed_unregistered_and_trashed_pools(self, pool):
        dataset, contributor, _group = pool
        client = _client(contributor)
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=False)
        assert client.get(POOLS_URL).json() == []
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=True, deleted_at=timezone.now())
        assert client.get(POOLS_URL).json() == []
        Dataset.objects.filter(pk=dataset.pk).update(deleted_at=None)
        reset_ingest_profiles()
        assert client.get(POOLS_URL).json() == []

    def test_listing_includes_the_profiles_own_forbidden_keys(self, pool):
        _dataset, contributor, _group = pool
        register_ingest_profile(_profile(forbidden_sidecar_keys=("site",)))
        (row,) = _client(contributor).get(POOLS_URL).json()
        assert row["profile"]["forbidden_sidecar_keys"] == sorted({*DEFAULT_FORBIDDEN_SIDECAR_KEYS, "site"})

    def test_registered_profiles_are_listed_for_configuring_a_pool(self, pool, make_user):
        register_ingest_profile(_profile(key="test.other", channels=()))
        client = _client(make_user())
        assert Client().get(PROFILES_URL).status_code == 401
        response = client.get(PROFILES_URL)
        assert [row["key"] for row in response.json()] == ["test.other", "test.pool"]
        assert Activity.objects.filter(verb="recordings.submission.profile.list").exists()

    def test_the_endpoint_refuses_a_server_key(self, pool, spool):
        dataset, contributor, _group = pool
        register_ingest_profile(_profile(server_sidecar_keys=("derived",)))
        data = _edf()
        response = _submit(_client(contributor), dataset, data, _sidecar(data, derived=[]))
        assert response.status_code == 422, response.content
        assert {v["code"] for v in response.json()["violations"]} == {"sidecar_server_key"}
        assert SubmissionFile.objects.count() == 0

    def test_rejected_file_writes_nothing_and_audits_against_the_pool(self, pool, spool):
        dataset, contributor, _group = pool
        client = _client(contributor)
        data = _edf(patient="Jane Doe")
        sidecar = _sidecar(data, annotations=[{"text": "Jane had a seizure"}])
        response = _submit(client, dataset, data, sidecar)
        assert response.status_code == 422, response.content
        body = response.json()
        assert body["accepted"] is False
        codes = {v["code"] for v in body["violations"]}
        assert {"identification", "sidecar_forbidden_key"} <= codes
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0
        assert not spool.exists() or not any(spool.iterdir())
        activity = Activity.objects.filter(verb="recordings.submission.file.reject").latest("pk")
        assert activity.target_content_type == ContentType.objects.get_for_model(Dataset)
        assert activity.target_object_id == str(dataset.pk)
        assert activity.metadata["violation_count"] == len(body["violations"])
        assert set(activity.metadata["violation_codes"]) == codes
        assert "Jane" not in json.dumps(activity.metadata)

    def test_invalid_json_sidecar_is_a_shape_violation(self, pool, spool):
        dataset, contributor, _group = pool
        response = _submit(_client(contributor), dataset, _edf(), b"{not json")
        assert response.status_code == 422
        assert {v["code"] for v in response.json()["violations"]} == {"sidecar_shape"}
        assert SubmissionFile.objects.count() == 0

    def test_accepted_file_waits_in_the_spool_on_a_ledger_the_server_creates(self, pool, spool):
        dataset, contributor, _group = pool
        client = _client(contributor)
        data = _edf()
        response = _submit(client, dataset, data, _sidecar(data), filename="patient-4711.edf")
        assert response.status_code == 202, response.content
        assert response.json() == {"accepted": True}
        ledger = SubmissionLedger.objects.get()
        assert (ledger.dataset, ledger.contributor) == (dataset, contributor)
        row = SubmissionFile.objects.get()
        assert row.ledger == ledger
        assert row.status == SubmissionFile.Status.PENDING
        assert row.file_extension == ".edf"
        assert row.file_hash == hashlib.sha256(data).hexdigest()
        assert row.sidecar["profile_version"] == "1"
        assert "patient-4711" not in row.stored_name
        assert "patient-4711" not in json.dumps(row.sidecar)
        files = list(spool.iterdir())
        assert [p.name for p in files] == [row.stored_name]
        assert files[0].read_bytes() == data
        activity = Activity.objects.filter(verb="recordings.submission.file.accept").latest("pk")
        assert activity.target_content_type == ContentType.objects.get_for_model(SubmissionLedger)
        assert activity.target_object_id == str(ledger.pk)
        assert activity.metadata == {"ledger_created": True}

    def test_one_ledger_per_contributor_per_pool(self, pool, spool, make_user):
        dataset, contributor, group = pool
        client = _client(contributor)
        for _ in range(2):
            data = _edf()
            assert _submit(client, dataset, data, _sidecar(data)).status_code == 202
        assert SubmissionLedger.objects.count() == 1
        assert SubmissionFile.objects.count() == 2
        assert Activity.objects.filter(verb="recordings.submission.file.accept").latest("pk").metadata == {
            "ledger_created": False
        }
        other = make_user()
        other.groups.add(group)
        data = _edf()
        assert _submit(_client(other), dataset, data, _sidecar(data)).status_code == 202
        assert SubmissionLedger.objects.filter(dataset=dataset).count() == 2

    def test_only_edf_or_bdf_and_size_cap(self, pool, spool, settings):
        dataset, contributor, _group = pool
        client = _client(contributor)
        data = _edf()
        assert _submit(client, dataset, data, _sidecar(data), filename="x.csv").status_code == 400
        settings.RECORDINGS_SUBMISSION_MAX_SIZE = 100
        assert _submit(client, dataset, data, _sidecar(data)).status_code == 413
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0

    def test_membership_withdrawn_or_intake_closed_refuses_the_file(self, pool, spool):
        dataset, contributor, group = pool
        client = _client(contributor)
        data = _edf()
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=False)
        assert _submit(client, dataset, data, _sidecar(data)).status_code == 404
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=True)
        contributor.groups.remove(group)
        assert _submit(client, dataset, data, _sidecar(data)).status_code == 404
        assert SubmissionFile.objects.count() == 0

    def test_unregistered_profile_answers_409(self, pool, spool):
        dataset, contributor, _group = pool
        reset_ingest_profiles()
        data = _edf()
        assert _submit(_client(contributor), dataset, data, _sidecar(data)).status_code == 409
        assert SubmissionFile.objects.count() == 0

    def test_erasing_the_contributor_keeps_the_ledger_unlinked(self, pool):
        dataset, contributor, _group = pool
        ledger = SubmissionLedger.objects.create(dataset=dataset, contributor=contributor)
        contributor.delete()
        ledger.refresh_from_db()
        assert ledger.contributor is None


# ---------------------------------------------------------------------------
# The pooled run
# ---------------------------------------------------------------------------


_NAMES = itertools.count(1)


def _spooled(pool_fixture, spool, *, age_hours=48, sidecar_extra=None, ledger=None, data=None, not_before=None):
    dataset, contributor, _group = pool_fixture
    ledger = ledger or SubmissionLedger.objects.get_or_create(dataset=dataset, contributor=contributor)[0]
    data = _edf() if data is None else data
    spool.mkdir(parents=True, exist_ok=True)
    stored_name = f"{next(_NAMES):032X}.edf"
    path = spool / stored_name
    path.write_bytes(data)
    sidecar = _sidecar(data, **(sidecar_extra or {}))
    row = SubmissionFile.objects.create(
        ledger=ledger,
        stored_name=stored_name,
        file_extension=".edf",
        file_path=str(path),
        file_size=len(data),
        file_hash=hashlib.sha256(data).hexdigest(),
        sidecar_hash=hashlib.sha256(json.dumps(sidecar, sort_keys=True).encode()).hexdigest(),
        sidecar=sidecar,
        not_before=not_before,
    )
    SubmissionFile.objects.filter(pk=row.pk).update(received_at=timezone.now() - timedelta(hours=age_hours))
    row.refresh_from_db()
    return row


def _trail_strings(payload) -> set[str]:
    """Every string leaf of an audit payload long enough to identify something."""
    if isinstance(payload, dict):
        return set().union(*(_trail_strings(v) for v in payload.values())) if payload else set()
    if isinstance(payload, list):
        return set().union(*(_trail_strings(v) for v in payload)) if payload else set()
    return {payload} if isinstance(payload, str) and len(payload) >= 12 else set()


class TestPooledIngestTrail:
    """The permanent trail must not join a pooled recording to its ledger.

    Each test runs three files from two ledgers, so a join would have something to pick
    between; with one file per run the run itself is the join, which the compliance
    document records as the operator-level residual.
    """

    @pytest.fixture
    def run(self, pool, spool, make_user, django_capture_on_commit_callbacks):
        dataset, _contributor, group = pool
        other = make_user()
        other.groups.add(group)
        # Accepted under an audited scope, as the endpoint does, so the trail holds each file
        # row's creation as well as its deletion.
        with with_system_activity("tests.submission.accept", interface=Activity.Interface.COMMAND):
            other_ledger = SubmissionLedger.objects.create(dataset=dataset, contributor=other)
            rows = [_spooled(pool, spool), _spooled(pool, spool, ledger=other_ledger), _spooled(pool, spool)]
        with django_capture_on_commit_callbacks(execute=False):
            assert ingest_pooled_submissions() == {"ingested": 3, "failed": 0}
        return rows, Activity.objects.get(verb="recordings.submission.ingest")

    @staticmethod
    def _rows(model: str):
        return ObjectChangeLog.objects.filter(content_type__app_label="recordings", content_type__model=model)

    def test_no_file_or_ledger_row_carries_a_value_of_a_recording(self, run):
        from activity.audit import WITHHELD_SENTINEL, _mask_value

        recording_side = set()
        for change in self._rows("recording"):
            for value in _trail_strings(change.before_state) | _trail_strings(change.changes or {}):
                recording_side |= {value, _mask_value(value)}
        for recording in Recording.objects.all():
            recording_side |= {recording.stored_name, recording.file_path, recording.file_hash}
        ledger_side = set()
        for change in self._rows("submissionfile") | self._rows("submissionledger"):
            ledger_side |= _trail_strings(change.before_state) | _trail_strings(change.changes or {})
        assert ledger_side
        # The withheld sentinel is one constant written in place of every withheld value on every model, so it
        # appearing on both sides joins nothing.
        assert not (recording_side & ledger_side) - {WITHHELD_SENTINEL}

    def test_the_joining_file_fields_are_withheld_not_masked(self, run):
        from activity.audit import WITHHELD_SENTINEL

        rows, _activity = run
        states = [change.before_state for change in self._rows("submissionfile")]
        assert len(states) == 2 * len(rows)
        for state in states:
            for field in ("file_hash", "file_size", "sidecar", "sidecar_hash"):
                assert state[field] == WITHHELD_SENTINEL
            assert state["error"] == ""

    def test_file_and_ledger_rows_follow_every_recording_of_the_run(self, run):
        _rows, activity = run
        models = list(
            ObjectChangeLog.objects.filter(activity=activity)
            .order_by("pk")
            .values_list("content_type__model", flat=True)
        )
        settled = [i for i, model in enumerate(models) if model in ("submissionfile", "submissionledger")]
        recordings = [i for i, model in enumerate(models) if model == "recording"]
        assert len(recordings) == 3
        assert len(settled) == 3 + 2
        assert max(recordings) < min(settled)
        # Key order, not arrival or shuffle order.
        file_ids = [
            int(change.object_id)
            for change in ObjectChangeLog.objects.filter(
                activity=activity, content_type__model="submissionfile"
            ).order_by("pk")
        ]
        assert file_ids == sorted(file_ids)


class TestPooledIngest:
    def test_nothing_waiting(self):
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert not Activity.objects.filter(verb="recordings.submission.ingest").exists()

    def test_respects_the_pooling_delay(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS = 24
        _spooled(pool, spool, age_hours=1)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert SubmissionFile.objects.count() == 1
        assert Recording.objects.count() == 0

    def test_ingests_under_the_system_user_into_the_dataset(
        self, pool, spool, make_user, django_capture_on_commit_callbacks
    ):
        dataset, contributor, _group = pool
        ingested = []
        register_ingest_profile(_profile(ingest=lambda recording, sidecar: ingested.append((recording.pk, sidecar))))
        row = _spooled(pool, spool, sidecar_extra={"age_band": "adult"})
        reader = make_user()
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(Dataset),
            object_id=str(dataset.pk),
            access_giver=dataset.author,
            access_target=reader,
            can_read=True,
        )

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            result = ingest_pooled_submissions()
        assert result == {"ingested": 1, "failed": 0}
        # One processing dispatch; the deleted file row also queues the unlink of its spool path, which the
        # rename has already emptied, so running it must leave the recording's bytes alone.
        processing = [c for c in callbacks if "unlink_spooled_bytes" not in c.__qualname__]
        assert len(processing) == 1
        for callback in callbacks:
            if callback not in processing:
                callback()

        recording = Recording.objects.get()
        assert Path(recording.file_path).exists()
        assert recording.author == get_system_user()
        # A fresh name: the recording names neither the spool file nor the file row.
        assert recording.stored_name != row.stored_name
        assert row.stored_name not in recording.file_path
        assert recording.file_path == str(spool / recording.stored_name)
        assert recording.file_hash == row.file_hash
        assert recording.original_name == recording.stored_name
        assert recording.display_name is None
        assert recording.status == Recording.Status.PENDING
        assert AccessRight.objects.filter(object_id=str(recording.pk), access_target=get_system_user()).exists()
        item = DatasetItem.objects.get(dataset=dataset, object_id=str(recording.pk))
        assert item.release_id is None
        assert not can_read_object(reader, recording)
        assert not can_read_object(contributor, recording)
        assert ingested == [(recording.pk, row.sidecar)]
        assert not SubmissionFile.objects.filter(pk=row.pk).exists()
        assert SubmissionLedger.objects.get().ingested_count == 1
        assert not any(f.name in ("ledger", "batch", "submission") for f in Recording._meta.get_fields())
        activity = Activity.objects.get(verb="recordings.submission.ingest")
        assert activity.metadata == {"file_count": 1, "ledger_count": 1, "redither_version": REDITHER_VERSION}
        assert activity.actor is None
        assert activity.target_content_type is None

    def test_takes_every_ledger_in_one_run(self, pool, spool, make_user, django_capture_on_commit_callbacks):
        dataset, _contributor, group = pool
        other = make_user()
        other.groups.add(group)
        other_ledger = SubmissionLedger.objects.create(dataset=dataset, contributor=other)
        _spooled(pool, spool)
        _spooled(pool, spool, ledger=other_ledger)
        _spooled(pool, spool, ledger=other_ledger)
        with django_capture_on_commit_callbacks(execute=False):
            assert ingest_pooled_submissions() == {"ingested": 3, "failed": 0}
        assert Recording.objects.count() == 3
        assert SubmissionFile.objects.count() == 0
        assert Activity.objects.get(verb="recordings.submission.ingest").metadata["ledger_count"] == 2
        assert sorted(SubmissionLedger.objects.values_list("ingested_count", flat=True)) == [1, 2]

    def test_failure_keeps_the_row_for_the_operator(self, pool, spool):
        register_ingest_profile(_profile(ingest=lambda recording, sidecar: 1 / 0))
        row = _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        row.refresh_from_db()
        assert row.status == SubmissionFile.Status.FAILED
        # The bytes renamed for the recording are put back under the row's own name.
        assert [p.name for p in spool.iterdir()] == [row.stored_name]
        assert "ZeroDivisionError" in row.error
        assert Recording.objects.count() == 0
        assert SubmissionLedger.objects.get().ingested_count == 0

    def test_a_failed_restore_leaves_the_row_pointing_at_the_bytes(self, pool, spool, monkeypatch):
        # Both the ingest and the move back fail: the row must name the file where it lies,
        # or the purge unlinks a path that no longer exists and orphans the bytes.

        register_ingest_profile(_profile(ingest=lambda recording, sidecar: 1 / 0))
        row = _spooled(pool, spool)
        real_replace = tasks.os.replace
        calls = []

        def replace(src, dst):
            calls.append(src)
            if len(calls) > 1:
                raise OSError("restore refused")
            real_replace(src, dst)

        monkeypatch.setattr(tasks.os, "replace", replace)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        monkeypatch.setattr(tasks.os, "replace", real_replace)
        row.refresh_from_db()
        assert row.status == SubmissionFile.Status.FAILED
        assert row.stored_name != f"{1:032X}.edf"
        assert [p.name for p in spool.iterdir()] == [row.stored_name]
        assert row.file_path == str(spool / row.stored_name)

    def test_missing_profile_or_file_fails_that_submission_only(self, pool, spool, django_capture_on_commit_callbacks):
        good = _spooled(pool, spool)
        gone = _spooled(pool, spool)
        (spool / gone.stored_name).unlink()
        with django_capture_on_commit_callbacks(execute=False):
            assert ingest_pooled_submissions() == {"ingested": 1, "failed": 1}
        assert not SubmissionFile.objects.filter(pk=good.pk).exists()
        gone.refresh_from_db()
        assert gone.status == SubmissionFile.Status.FAILED
        reset_ingest_profiles()
        stranded = _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        stranded.refresh_from_db()
        assert "no longer registered" in stranded.error

    def test_failed_rows_are_purged_after_the_retention_window(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_FAILED_RETENTION_DAYS = 30
        register_ingest_profile(_profile(ingest=lambda recording, sidecar: 1 / 0))
        old = _spooled(pool, spool, age_hours=31 * 24)
        recent = _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 2}
        # The window runs from the failure, so the old row is made to have failed 31 days ago.
        SubmissionFile.objects.filter(pk=old.pk).update(failed_at=timezone.now() - timedelta(days=31))
        assert (spool / old.stored_name).exists()
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert not SubmissionFile.objects.filter(pk=old.pk).exists()
        assert not (spool / old.stored_name).exists()
        assert SubmissionFile.objects.filter(pk=recent.pk, status=SubmissionFile.Status.FAILED).exists()
        assert (spool / recent.stored_name).exists()
        purge = Activity.objects.get(verb="recordings.submission.purge")
        assert purge.metadata == {"count": 1, "reason": "failed", "retention_days": 30}
        assert ObjectChangeLog.objects.filter(activity=purge, action=ObjectChangeLog.ACTION_DELETE).count() == 1

    def test_closed_pool_fails_the_submission(self, pool, spool):
        dataset, _contributor, _group = pool
        row = _spooled(pool, spool)
        Dataset.objects.filter(pk=dataset.pk).update(release_gated=False)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        row.refresh_from_db()
        assert row.status == SubmissionFile.Status.FAILED
        assert Recording.objects.count() == 0
        Dataset.objects.filter(pk=dataset.pk).update(release_gated=True, deleted_at=timezone.now())
        trashed = _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        trashed.refresh_from_db()
        assert "no longer a release-gated submission pool" in trashed.error

    def test_closed_intake_still_ingests_what_was_accepted(self, pool, spool, django_capture_on_commit_callbacks):
        dataset, _contributor, _group = pool
        _spooled(pool, spool)
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=False)
        with django_capture_on_commit_callbacks(execute=False):
            assert ingest_pooled_submissions() == {"ingested": 1, "failed": 0}

    def test_the_sidecar_rows_are_written_without_the_file_text_whatever_the_setting(self, pool, spool, settings):
        from annotations.models import Annotation, Code, Event, Interruption, Label

        settings.RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS = False
        _spooled(
            pool,
            spool,
            sidecar_extra={
                "events": [
                    {
                        "class": "activation",
                        "start": 1,
                        "duration": 3,
                        "value": "",
                        "codes": {"epicurrents.eeg": "EEG_ACT_HV"},
                    },
                    {"class": "event", "start": 2, "duration": 0, "value": "vendor marker 17"},
                ],
                "interruptions": [[4, 1]],
                "labels": [
                    {"class": "label", "value": "", "codes": {"epicurrents.biosignal": "BIO_TECH_PAUSE"}},
                    {"class": "label", "value": "uncoded"},
                ],
            },
        )
        assert ingest_pooled_submissions() == {"ingested": 1, "failed": 0}
        target = str(Recording.objects.get().pk)
        (event,) = Event.objects.filter(target_object_id=target)
        assert event.name == "Hyperventilation"
        assert Code.objects.filter(object_id=str(event.pk), standard="epicurrents.eeg").exists()
        assert Interruption.objects.filter(target_object_id=target).count() == 1
        (label,) = Label.objects.filter(target_object_id=target)
        assert label.value == "BIO_TECH_PAUSE"
        assert not Annotation.objects.filter(target_object_id=target).exists()
        stored = json.dumps(list(Event.objects.values("name")) + list(Label.objects.values("name", "value")))
        assert "vendor marker" not in stored and "uncoded" not in stored

    def test_processing_the_ingested_recording(self, pool, spool, django_capture_on_commit_callbacks):
        _spooled(pool, spool)
        with django_capture_on_commit_callbacks(execute=True):
            ingest_pooled_submissions()
        recording = Recording.objects.get()
        assert recording.status == Recording.Status.READY, recording.processing_error
        assert recording.stored_hash


class TestContributorHold:
    """A pool whose profile sets m ingests nothing until m of its ledgers have a file ingested or waiting."""

    @staticmethod
    def _second_ledger(pool_fixture, make_user):
        dataset, _contributor, group = pool_fixture
        other = make_user()
        other.groups.add(group)
        return SubmissionLedger.objects.create(dataset=dataset, contributor=other)

    def test_a_pool_short_of_m_keeps_its_files_in_the_spool(self, pool, spool):
        register_ingest_profile(_profile(m=2))
        row = _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert SubmissionFile.objects.filter(pk=row.pk, status=SubmissionFile.Status.PENDING).exists()
        assert Path(row.file_path).exists()
        assert Recording.objects.count() == 0

    def test_the_mth_contributor_releases_the_hold_for_every_file(self, pool, spool, make_user):
        register_ingest_profile(_profile(m=2))
        _spooled(pool, spool)
        _spooled(pool, spool, ledger=self._second_ledger(pool, make_user))
        assert ingest_pooled_submissions() == {"ingested": 2, "failed": 0}
        assert Recording.objects.count() == 2

    def test_an_ingested_ledger_still_counts(self, pool, spool, make_user):
        dataset, _contributor, _group = pool
        register_ingest_profile(_profile(m=2))
        earlier = self._second_ledger(pool, make_user)
        SubmissionLedger.objects.filter(pk=earlier.pk).update(ingested_count=1)
        _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 1, "failed": 0}

    def test_a_second_contributor_inside_the_delay_does_not_release_the_hold(self, pool, spool, make_user, settings):
        settings.RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS = 24
        register_ingest_profile(_profile(m=2))
        first = [_spooled(pool, spool, age_hours=30) for _ in range(3)]
        _spooled(pool, spool, age_hours=1, ledger=self._second_ledger(pool, make_user))
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert all(Path(row.file_path).exists() for row in first)
        SubmissionFile.objects.update(received_at=timezone.now() - timedelta(hours=30))
        assert ingest_pooled_submissions() == {"ingested": 4, "failed": 0}

    def test_a_ledger_whose_files_all_failed_does_not_count(self, pool, spool, make_user):
        register_ingest_profile(_profile(m=2))
        failed = _spooled(pool, spool, ledger=self._second_ledger(pool, make_user))
        SubmissionFile.objects.filter(pk=failed.pk).update(status=SubmissionFile.Status.FAILED)
        _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}

    def test_a_held_pool_does_not_hold_another(self, pool, spool, make_user):
        register_ingest_profile(_profile(m=2))
        register_ingest_profile(_profile(key="other.pool"))
        other_group = Group.objects.create(name="Other contributors")
        other = Dataset.objects.create(
            author=make_user(),
            name="Other pool",
            release_gated=True,
            submission_profile="other.pool",
            submission_group=other_group,
            submissions_open=True,
        )
        contributor = make_user()
        contributor.groups.add(other_group)
        _spooled(pool, spool)
        _spooled((other, contributor, other_group), spool)
        assert ingest_pooled_submissions() == {"ingested": 1, "failed": 0}
        assert DatasetItem.objects.get().dataset == other

    def test_a_file_waiting_past_the_window_is_retired(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS = 10
        register_ingest_profile(_profile(m=2))
        stale = _spooled(pool, spool, age_hours=11 * 24)
        fresh = _spooled(pool, spool, age_hours=9 * 24)
        ingest_pooled_submissions()
        assert not SubmissionFile.objects.filter(pk=stale.pk).exists()
        assert not Path(stale.file_path).exists()
        assert SubmissionFile.objects.filter(pk=fresh.pk).exists()
        purge = Activity.objects.get(verb="recordings.submission.purge")
        assert purge.metadata == {"count": 1, "reason": "waiting", "retention_days": 10}


class TestNotBefore:
    """A file with a not-before date is neither taken nor counted before it, and waits from it."""

    def test_a_file_before_its_date_stays_in_the_spool(self, pool, spool):
        row = _spooled(pool, spool, not_before=timezone.now() + timedelta(days=1))
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert SubmissionFile.objects.filter(pk=row.pk, status=SubmissionFile.Status.PENDING).exists()
        assert Path(row.file_path).exists()

    def test_a_file_past_its_date_is_taken(self, pool, spool):
        _spooled(pool, spool, not_before=timezone.now() - timedelta(minutes=1))
        assert ingest_pooled_submissions() == {"ingested": 1, "failed": 0}

    def test_the_pooling_delay_still_applies_past_the_date(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS = 24
        _spooled(pool, spool, age_hours=1, not_before=timezone.now() - timedelta(minutes=1))
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}

    def test_a_file_before_its_date_does_not_count_towards_m(self, pool, spool, make_user):
        register_ingest_profile(_profile(m=2))
        _spooled(pool, spool)
        later = _spooled(
            pool,
            spool,
            ledger=TestContributorHold._second_ledger(pool, make_user),
            not_before=timezone.now() + timedelta(days=1),
        )
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        SubmissionFile.objects.filter(pk=later.pk).update(not_before=timezone.now() - timedelta(minutes=1))
        assert ingest_pooled_submissions() == {"ingested": 2, "failed": 0}

    def test_the_waiting_window_runs_from_the_date(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS = 10
        register_ingest_profile(_profile(m=2))
        held_back = _spooled(pool, spool, age_hours=11 * 24, not_before=timezone.now() - timedelta(days=9))
        overdue = _spooled(pool, spool, age_hours=30 * 24, not_before=timezone.now() - timedelta(days=11))
        ingest_pooled_submissions()
        assert SubmissionFile.objects.filter(pk=held_back.pk).exists()
        assert not SubmissionFile.objects.filter(pk=overdue.pk).exists()

    def test_the_date_is_withheld_from_the_trail(self, pool, spool):
        from activity.audit import WITHHELD_SENTINEL, serialize_instance

        row = _spooled(pool, spool, not_before=timezone.now() + timedelta(days=90))
        assert serialize_instance(row)["not_before"] == WITHHELD_SENTINEL

    def test_an_unheld_pool_never_retires_a_waiting_file(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS = 10
        settings.RECORDINGS_SUBMISSION_POOLING_DELAY_HOURS = 24 * 365
        row = _spooled(pool, spool, age_hours=11 * 24)
        ingest_pooled_submissions()
        assert SubmissionFile.objects.filter(pk=row.pk).exists()


class TestAcceptSubmission:
    """The accept path the endpoint and a server-side hand-over share."""

    @staticmethod
    def _held(tmp_path, data: bytes) -> Path:
        source = tmp_path / "held.edf"
        source.write_bytes(data)
        return source

    def test_received_data_is_spooled_with_its_not_before_date(self, pool, spool):
        dataset, contributor, _group = pool
        data = _edf()
        not_before = timezone.now() + timedelta(days=120)
        accepted = accept_submission(
            dataset, contributor, sidecar=_sidecar(data), data=data, extension=".edf", not_before=not_before
        )
        assert accepted.ledger_created
        row = SubmissionFile.objects.get(ledger=accepted.ledger)
        assert row.not_before == not_before
        assert row.file_hash == hashlib.sha256(data).hexdigest()
        assert Path(row.file_path).read_bytes() == data

    def test_a_held_file_is_re_dithered_into_the_spool_and_the_source_left_alone(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        data = _edf()
        source = self._held(tmp_path, data)
        copy = spool_held_file(source, ".edf")
        assert copy.path.parent == spool
        assert copy.path.read_bytes() != data
        assert source.read_bytes() == data

        accepted = accept_submission(dataset, contributor, sidecar={"profile_version": "1"}, held=copy)
        row = SubmissionFile.objects.get(ledger=accepted.ledger)
        spooled = Path(row.file_path).read_bytes()
        assert Path(row.file_path) == copy.path
        assert row.file_hash == hashlib.sha256(spooled).hexdigest() != hashlib.sha256(data).hexdigest()
        assert row.sidecar["recording_sha256"] == row.file_hash

    def test_a_held_copy_is_checked_without_being_read_into_memory(self, pool, spool, tmp_path, monkeypatch):
        dataset, contributor, _group = pool
        copy = spool_held_file(self._held(tmp_path, _edf()), ".edf")

        def refuse(self):
            raise AssertionError("the held copy was read whole")

        monkeypatch.setattr(Path, "read_bytes", refuse)
        accepted = accept_submission(dataset, contributor, sidecar={"profile_version": "1"}, held=copy)
        monkeypatch.undo()
        row = SubmissionFile.objects.get(ledger=accepted.ledger)
        assert (row.file_hash, row.file_size) == (
            hashlib.sha256(copy.path.read_bytes()).hexdigest(),
            copy.path.stat().st_size,
        )

    def test_an_empty_held_copy_is_refused_by_the_gate(self, pool, spool):
        dataset, contributor, _group = pool
        spool.mkdir(parents=True, exist_ok=True)
        path = spool / "empty.edf"
        path.touch()
        with pytest.raises(SubmissionRefused) as refused:
            accept_submission(
                dataset, contributor, sidecar={"profile_version": "1"}, held=HeldFileCopy(path=path, extension=".edf")
            )
        assert "format" in _codes(refused.value.violations)
        assert not path.exists()

    def test_a_held_file_declares_its_own_digest_over_a_stale_one(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        data = _edf()
        copy = spool_held_file(self._held(tmp_path, data), ".edf")
        accepted = accept_submission(dataset, contributor, sidecar=_sidecar(data), held=copy)
        row = SubmissionFile.objects.get(ledger=accepted.ledger)
        assert row.sidecar["recording_sha256"] == hashlib.sha256(copy.path.read_bytes()).hexdigest()

    def test_a_refused_held_file_writes_nothing_and_unlinks_its_copy(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        copy = spool_held_file(self._held(tmp_path, _edf()), ".edf")
        with pytest.raises(SubmissionRefused) as refused:
            accept_submission(dataset, contributor, sidecar={"profile_version": "1", "annotator": "x"}, held=copy)
        assert "sidecar_forbidden_key" in _codes(refused.value.violations)
        assert not copy.path.exists()
        assert list(spool.iterdir()) == []
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0

    def test_only_a_held_copy_may_carry_a_server_key(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        register_ingest_profile(_profile(server_sidecar_keys=("derived",)))
        data = _edf()
        with pytest.raises(SubmissionRefused) as refused:
            accept_submission(dataset, contributor, sidecar=_sidecar(data, derived=[]), data=data, extension=".edf")
        assert _codes(refused.value.violations) == {"sidecar_server_key"}
        assert SubmissionFile.objects.count() == 0
        copy = spool_held_file(self._held(tmp_path, data), ".edf")
        accepted = accept_submission(dataset, contributor, sidecar={"profile_version": "1", "derived": []}, held=copy)
        assert SubmissionFile.objects.get(ledger=accepted.ledger).sidecar["derived"] == []

    def test_refused_received_data_writes_nothing(self, pool, spool):
        dataset, contributor, _group = pool
        data = _edf(patient="Jane Doe")
        with pytest.raises(SubmissionRefused):
            accept_submission(dataset, contributor, sidecar=_sidecar(data), data=data, extension=".edf")
        assert not spool.exists() or list(spool.iterdir()) == []
        assert SubmissionFile.objects.count() == 0

    @pytest.mark.parametrize("route", ["data", "held"])
    def test_a_pool_closed_under_the_lock_writes_nothing(self, pool, spool, tmp_path, route):
        dataset, contributor, _group = pool
        data = _edf()
        Dataset.objects.filter(pk=dataset.pk).update(submissions_open=False)
        if route == "data":
            kwargs = {"data": data, "extension": ".edf"}
        else:
            kwargs = {"held": spool_held_file(self._held(tmp_path, data), ".edf")}
        # ``dataset`` is the stale, open instance: only the locked re-read sees the closed intake.
        with pytest.raises(PoolUnavailable):
            accept_submission(dataset, contributor, sidecar=_sidecar(data), **kwargs)
        assert list(spool.iterdir()) == []
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0

    def test_data_and_held_are_exclusive(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        data = _edf()
        with pytest.raises(TypeError):
            accept_submission(dataset, contributor, sidecar=_sidecar(data))
        copy = spool_held_file(self._held(tmp_path, data), ".edf")
        with pytest.raises(TypeError):
            accept_submission(dataset, contributor, sidecar=_sidecar(data), data=data, extension=".edf", held=copy)

    def test_a_held_copy_is_accepted_once(self, pool, spool, tmp_path):
        dataset, contributor, _group = pool
        copy = spool_held_file(self._held(tmp_path, _edf()), ".edf")
        accept_submission(dataset, contributor, sidecar={"profile_version": "1"}, held=copy)
        with pytest.raises(ValueError):
            accept_submission(dataset, contributor, sidecar={"profile_version": "1", "annotator": "x"}, held=copy)
        assert copy.path.exists()
        assert SubmissionFile.objects.count() == 1

    def test_a_held_file_enters_only_as_edf_or_bdf(self, spool, tmp_path):
        with pytest.raises(ValueError):
            spool_held_file(self._held(tmp_path, _edf()), ".csv")
        assert not spool.exists() or list(spool.iterdir()) == []

    def test_a_held_file_that_cannot_be_re_dithered_leaves_no_copy(self, spool, tmp_path):
        signals = [*SIGNALS, {"label": "EDF Annotations", "sample_count": 32}]
        source = self._held(tmp_path, _edf(signals=signals, reserved="EDF+C"))
        with pytest.raises(ValueError):
            spool_held_file(source, ".edf")
        assert list(spool.iterdir()) == []


class TestWithdrawalDuringIngest:
    def test_a_row_withdrawn_before_the_transaction_leaves_no_recording_and_no_bytes(self, pool, spool):
        row = _spooled(pool, spool)
        item = SubmissionFile.objects.select_related("ledger", "ledger__dataset").get(pk=row.pk)
        SubmissionFile.objects.filter(pk=row.pk).delete()
        assert tasks._ingest_submission_file(item) == tasks._WITHDRAWN
        assert Recording.objects.count() == 0
        assert not any(spool.iterdir())

    def test_settling_skips_a_row_withdrawn_during_the_run(self, pool, spool):
        ingested = _spooled(pool, spool)
        failed = _spooled(pool, spool)
        SubmissionFile.objects.filter(pk__in=[ingested.pk, failed.pk]).delete()
        tasks._settle_ingested_files([ingested], [(failed, "boom")])
        assert SubmissionLedger.objects.get().ingested_count == 0
        assert not SubmissionFile.objects.exists()


class TestReleaseConditions:
    @pytest.mark.parametrize("value", [0, -1, 1.5, True, "2"])
    def test_a_k_or_m_that_is_not_a_positive_integer_is_refused(self, value):
        with pytest.raises(ValueError, match="positive integer"):
            register_ingest_profile(_profile(k=value))
        with pytest.raises(ValueError, match="positive integer"):
            register_ingest_profile(_profile(m=value))

    def test_k_and_m_are_not_published_to_contributors(self):
        published = public_profile(_profile(k=5, m=2))
        assert "k" not in published and "m" not in published


class TestEmbargo:
    ATTESTED = {"min_recording_age_months": 12, "source_not_on_platform": True}

    def _codes(self, value=ATTESTED, *, server_built=False, omit=False) -> set[str]:
        data = _edf()
        sidecar = _sidecar(data) if omit else _sidecar(data, **{ATTESTATION_KEY: value})
        return _codes(validate_sidecar(_profile(min_recording_age_months=12), sidecar, data, server_built=server_built))

    def test_the_attestation_of_the_profiles_embargo_passes(self):
        assert self._codes() == set()

    def test_a_sidecar_without_it_is_refused(self):
        assert self._codes(omit=True) == {"sidecar_attestation"}

    @pytest.mark.parametrize(
        "value",
        [
            {"min_recording_age_months": 24, "source_not_on_platform": True},
            {"min_recording_age_months": 12, "source_not_on_platform": False},
            {"min_recording_age_months": 12.0, "source_not_on_platform": True},
            {"min_recording_age_months": 12, "source_not_on_platform": 1},
            {"min_recording_age_months": 12},
            {**ATTESTED, "centre": "x"},
            True,
            "12",
        ],
        ids=["longer", "false", "float", "one-for-true", "no-statement", "extra-key", "bool", "string"],
    )
    def test_anything_but_the_exact_value_is_refused(self, value):
        # A value the contributor could vary would mark the files of whoever varies it.
        assert self._codes(value) == {"sidecar_attestation"}

    def test_a_sidecar_the_server_builds_needs_none(self):
        assert self._codes(omit=True, server_built=True) == set()

    def test_a_profile_without_an_embargo_asks_for_none(self):
        data = _edf()
        assert validate_sidecar(_profile(), _sidecar(data), data) == []
        assert attestation(_profile()) is None

    def test_the_published_profile_names_the_key_and_the_value(self):
        published = public_profile(_profile(min_recording_age_months=12))
        assert published["required_sidecar_keys"] == ["recording_sha256", ATTESTATION_KEY, "profile_version"]
        assert published["min_recording_age_months"] == 12
        assert published["attestation"] == self.ATTESTED

    @pytest.mark.parametrize("value", [0, -1, 1.5, True, "12"])
    def test_an_embargo_that_is_not_a_positive_integer_is_refused(self, value):
        with pytest.raises(ValueError, match="positive integer"):
            register_ingest_profile(_profile(min_recording_age_months=value))

    @pytest.mark.parametrize(
        ("moment", "months", "expected"),
        [
            (datetime(2026, 10, 28, 12, tzinfo=UTC), 12, datetime(2027, 10, 28, 12, tzinfo=UTC)),
            (datetime(2026, 1, 31, tzinfo=UTC), 1, datetime(2026, 2, 28, tzinfo=UTC)),
            (datetime(2026, 11, 30, tzinfo=UTC), 3, datetime(2027, 2, 28, tzinfo=UTC)),
            (datetime(2027, 12, 15, tzinfo=UTC), 26, datetime(2030, 2, 15, tzinfo=UTC)),
        ],
    )
    def test_months_are_calendar_months(self, moment, months, expected):
        assert months_after(moment, months) == expected


# ---------------------------------------------------------------------------
# The maintenance operation
# ---------------------------------------------------------------------------


class TestMaintenanceOperation:
    def test_release_dataset_is_registered(self):
        operation = get_operation("library.release_dataset")
        assert operation is not None
        assert operation.command == "release_dataset"
        assert operation.requires_step_up
        # No assessment reference: free text stays out of a job's args, which every staff caller reads.
        assert "assessment_reference" not in operation.args_schema.model_fields
        assert operation.actor_arg == "--actor-id"
        args = operation.args_schema(dataset="0" * 32, as_of="2026-11-01", dry_run=True, k=5, m=2)
        assert operation.command_args(args) == [
            "0" * 32,
            "--format",
            "json",
            "--as-of",
            "2026-11-01",
            "--dry-run",
            "--k",
            "5",
            "--m",
            "2",
        ]
        with pytest.raises(ValueError):
            operation.args_schema(dataset="not-a-hash")


class TestSubmissionBodyStaysInMemory:
    """The multipart parse of a submission writes nothing to disk, before or after the gate."""

    @pytest.fixture
    def no_temp_files(self, monkeypatch, settings):
        # Any part past one byte would spool to a temporary file under the default handlers.
        settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 1
        created = []

        def refuse(*args, **kwargs):
            created.append(args)
            raise AssertionError("a submission part was spooled to a temporary file")

        monkeypatch.setattr("django.core.files.uploadhandler.TemporaryUploadedFile", refuse)
        return created

    def test_an_accepted_file_never_touches_a_temporary_file(self, pool, spool, no_temp_files):
        dataset, contributor, _group = pool
        data = _edf()
        response = _submit(_client(contributor), dataset, data, _sidecar(data))
        assert response.status_code == 202, response.content
        assert no_temp_files == []

    def test_a_refused_file_never_touches_a_temporary_file(self, pool, spool, no_temp_files):
        dataset, contributor, _group = pool
        data = _edf(patient="Jane Doe")
        response = _submit(_client(contributor), dataset, data, _sidecar(data))
        assert response.status_code == 422
        assert no_temp_files == []

    def test_an_outsider_never_makes_the_server_write(self, pool, spool, make_user, no_temp_files):
        dataset, _contributor, _group = pool
        data = _edf()
        assert _submit(_client(make_user()), dataset, data, _sidecar(data)).status_code == 404
        assert _submit(Client(), dataset, data, _sidecar(data)).status_code == 401
        assert no_temp_files == []

    def test_an_oversize_body_is_refused_before_it_is_parsed(self, pool, spool, settings, no_temp_files):
        dataset, contributor, _group = pool
        settings.RECORDINGS_SUBMISSION_MAX_SIZE = 100
        data = _edf() * 200
        response = _submit(_client(contributor), dataset, data, _sidecar(data))
        assert response.status_code == 413
        assert no_temp_files == []
        assert SubmissionFile.objects.count() == 0

    def test_one_oversize_part_inside_the_body_cap_stops_the_parse(self, pool, spool, settings, no_temp_files):
        dataset, contributor, _group = pool
        data = _edf()
        settings.RECORDINGS_SUBMISSION_MAX_SIZE = len(data) - 1
        response = _submit(_client(contributor), dataset, data, _sidecar(data))
        assert response.status_code == 413
        assert no_temp_files == []
        assert SubmissionFile.objects.count() == 0
        assert not spool.exists() or not any(spool.iterdir())

    def test_a_non_finite_sidecar_is_refused_not_stored(self, pool, spool):
        dataset, contributor, _group = pool
        data = _edf()
        body = json.dumps(_sidecar(data)).encode()[:-1] + b', "x": NaN}'
        response = _submit(_client(contributor), dataset, data, body)
        assert response.status_code == 422
        assert {v["code"] for v in response.json()["violations"]} == {"sidecar_shape"}
        assert SubmissionFile.objects.count() == 0

    def test_a_failed_spool_write_leaves_neither_row_nor_bytes(self, pool, spool, monkeypatch):
        dataset, contributor, _group = pool
        data = _edf()

        def fail(self, content):
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_bytes", fail)
        client = Client(raise_request_exception=False)
        client.force_login(contributor)
        response = _submit(client, dataset, data, _sidecar(data))
        assert response.status_code == 500
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0
        assert not spool.exists() or not any(spool.iterdir())


class TestSpoolHousekeeping:
    def test_deleting_a_row_by_cascade_unlinks_its_bytes(self, pool, spool, django_capture_on_commit_callbacks):
        row = _spooled(pool, spool)
        with django_capture_on_commit_callbacks(execute=True):
            row.ledger.delete()
        assert not Path(row.file_path).exists()

    def test_a_rolled_back_deletion_keeps_the_bytes(self, pool, spool):
        from django.db import transaction

        row = _spooled(pool, spool)
        with pytest.raises(RuntimeError), transaction.atomic():
            row.delete()
            raise RuntimeError("roll back")
        assert Path(row.file_path).exists()

    def test_the_receiver_never_unlinks_outside_the_spool(
        self, pool, spool, tmp_path, django_capture_on_commit_callbacks
    ):
        row = _spooled(pool, spool)
        outside = tmp_path / "recording.edf"
        outside.write_bytes(b"x")
        SubmissionFile.objects.filter(pk=row.pk).update(file_path=str(outside))
        row.refresh_from_db()
        with django_capture_on_commit_callbacks(execute=True):
            row.delete()
        assert outside.exists()

    def test_the_run_sweeps_spool_bytes_no_row_accounts_for(self, pool, spool, settings, make_user):
        import os

        settings.RECORDINGS_SUBMISSION_SPOOL_SWEEP_GRACE_HOURS = 24
        row = _spooled(pool, spool, age_hours=1)
        old = (timezone.now() - timedelta(hours=48)).timestamp()
        os.utime(row.file_path, (old, old))
        orphan = spool / "ORPHAN.edf"
        orphan.write_bytes(b"left by a dead worker")
        os.utime(orphan, (old, old))
        fresh_orphan = spool / "FRESH.edf"
        fresh_orphan.write_bytes(b"a write whose commit is still in flight")
        recording_file = spool / "RECORDING.edf"
        recording_file.write_bytes(b"renamed for a recording awaiting processing")
        os.utime(recording_file, (old, old))
        Recording.objects.create(
            author=make_user(),
            original_name="x.edf",
            stored_name="RECORDING.edf",
            file_extension=".edf",
            file_path=str(recording_file),
            file_size=1,
            status=Recording.Status.PENDING,
        )
        assert tasks.sweep_spool() == 1
        assert not orphan.exists()
        assert fresh_orphan.exists()
        assert recording_file.exists()
        assert Path(row.file_path).exists()


class TestFailureRetention:
    def test_a_failed_rows_window_runs_from_its_failure(self, pool, spool, settings):
        settings.RECORDINGS_SUBMISSION_FAILED_RETENTION_DAYS = 30
        register_ingest_profile(_profile(ingest=lambda recording, sidecar: 1 / 0))
        row = _spooled(pool, spool, age_hours=60 * 24)
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        row.refresh_from_db()
        assert row.failed_at is not None
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 0}
        assert SubmissionFile.objects.filter(pk=row.pk).exists(), "retired an hour after failing"
        SubmissionFile.objects.filter(pk=row.pk).update(failed_at=timezone.now() - timedelta(days=31))
        ingest_pooled_submissions()
        assert not SubmissionFile.objects.filter(pk=row.pk).exists()
        assert not Path(row.file_path).exists()


class TestStoredBytesOfACanonicalSubmission:
    """A submission already in the platform's canonical form is not stored as sent.

    The ingest pass rewrites the header into the canonical form and moves channels into canonical order;
    it does not touch samples, so a file already in that form would pass it byte-identical, and the stored
    file's digest would be the contributor's receipt. The re-dither ahead of the pass is what prevents it.
    A reader with byte access hashes what they download, so ``stored_hash`` being withheld is not enough.
    """

    def _ingest(self, pool, spool, data, capture):
        _spooled(pool, spool, data=data)
        with capture(execute=True):
            ingest_pooled_submissions()
        recording = Recording.objects.order_by("-pk").first()
        assert recording.status == Recording.Status.READY, recording.processing_error
        return recording

    def test_a_non_canonical_submission_is_rewritten(self, pool, spool, django_capture_on_commit_callbacks):
        recording = self._ingest(pool, spool, _edf(), django_capture_on_commit_callbacks)
        assert recording.stored_hash != recording.file_hash

    def test_a_canonical_submission_is_not_stored_as_sent(self, pool, spool, django_capture_on_commit_callbacks):
        first = self._ingest(pool, spool, _edf(), django_capture_on_commit_callbacks)
        canonical = Path(first.file_path).read_bytes()
        assert validate_file(_profile(), canonical) == []
        second = self._ingest(pool, spool, canonical, django_capture_on_commit_callbacks)
        stored = Path(second.file_path).read_bytes()
        # The received digest stays on the recording, where withdrawal looks for it.
        assert second.file_hash == hashlib.sha256(canonical).hexdigest()
        assert second.stored_hash != second.file_hash
        assert hashlib.sha256(stored).hexdigest() != second.file_hash
        assert len(stored) == len(canonical)
        assert stored[:256] == canonical[:256]


# ---------------------------------------------------------------------------
# An ordinary upload held to a profile
# ---------------------------------------------------------------------------


def _template_profile() -> IngestProfile:
    """A pool template as a project builds one: the 10-20 electrodes in the platform's canonical order, then ECG."""
    from recordings.processors.channel_labels import CANONICAL_EEG_ORDER

    electrodes = {"Fp1", "Fp2", "F7", "F3", "Fz", "F4", "F8", "T7", "C3", "Cz", "C4", "T8", "P7", "P3", "Pz", "P4"}
    electrodes |= {"P8", "O1", "O2"}
    channels = (*(label for label in CANONICAL_EEG_ORDER if label in electrodes), "ECG")
    return _profile(
        key="test.template",
        channels=channels,
        sampling_rate=200.0,
        physical_min=-3276.8,
        physical_max=3276.7,
        durations_seconds=(10.0,),
    )


def _template_excerpt(profile: IngestProfile) -> bytes:
    """A file prepared against *profile*: its channels labelled as the profile lists them, ten one-second records.

    The transducer is blank and the prefiltering in the de-identifier's form, as the viewer's de-identified export
    writes them and the gate requires.
    """
    signals = [
        {
            "label": channel,
            "unit": "uV",
            "phys_min": -3276.8,
            "phys_max": 3276.7,
            "sample_count": 200,
            "transducer": "",
            "prefiltering": "HP:0.53Hz LP:70Hz N:50Hz",
        }
        for channel in profile.channels
    ]
    return _edf(n_records=10, signals=signals)


def _as_container(edf: bytes, footer: dict) -> bytes:
    """*edf* as the viewer's export sends it: the marker in the reserved field and the footer appended."""
    body = json.dumps(footer).encode("utf-8")
    kib = -(-len(body) // 1024)
    marker = f"EDF EC:{len(edf)}:{kib}".ljust(44).encode("ascii")
    return edf[:192] + marker + edf[236:] + body.ljust(kib * 1024, b"\x00")


class TestUploadAgainstProfile:
    """``validate_upload``: the file checks of the gate, for an upload that carries no gate sidecar."""

    def test_the_template_is_one_a_file_can_carry(self):
        assert register_ingest_profile(_template_profile()) is None

    def test_a_prepared_excerpt_passes(self):
        profile = _template_profile()
        assert validate_upload(profile, _template_excerpt(profile)) == []

    def test_the_file_checks_apply(self):
        profile = _template_profile()
        data = _edf(n_records=3, signals=SIGNALS, patient="Jane Doe")
        assert {"identification", "channels", "sampling_rate", "range", "duration"} <= _codes(
            validate_upload(profile, data)
        )

    def test_no_sidecar_is_asked_for(self):
        profile = _template_profile()
        assert not any(v.code.startswith("sidecar") for v in validate_upload(profile, _template_excerpt(profile)))

    def test_a_container_is_checked_as_the_edf_it_carries(self):
        profile = _template_profile()
        container = _as_container(_template_excerpt(profile), {"version": "1.0", "events": [], "interruptions": []})
        assert validate_file(profile, container) != []
        assert validate_upload(profile, container) == []

    def test_a_container_carrying_a_failing_edf_is_refused(self):
        profile = _template_profile()
        container = _as_container(_edf(n_records=10, signals=SIGNALS), {"version": "1.0"})
        assert "channels" in _codes(validate_upload(profile, container))

    @pytest.mark.parametrize("cut", [1, 1024])
    def test_a_container_shorter_than_its_marker_is_refused(self, cut):
        profile = _template_profile()
        container = _as_container(_template_excerpt(profile), {"version": "1.0"})
        assert _codes(validate_upload(profile, container[:-cut])) == {"container"}

    @pytest.mark.parametrize("discard", [False, True])
    @pytest.mark.parametrize("container", [False, True], ids=["edf", "container"])
    def test_the_stored_file_of_a_passing_upload_still_passes(
        self, discard, container, user, spool, settings, django_capture_on_commit_callbacks
    ):
        settings.RECORDINGS_DISCARD_SOURCE_CHANNEL_METADATA = discard
        settings.RECORDINGS_DISCARD_ORIGINAL_NAME = discard
        settings.RECORDINGS_DISCARD_EMBEDDED_ANNOTATIONS = discard
        profile = _template_profile()
        data = _template_excerpt(profile)
        if container:
            data = _as_container(data, {"version": "1.0", "events": [], "interruptions": []})
        assert validate_upload(profile, data) == []

        upload = SimpleUploadedFile("excerpt.edf", data, content_type="application/octet-stream")
        with django_capture_on_commit_callbacks(execute=True):
            response = _client(user).post("/recordings/api/v1/upload", {"file": upload})
        assert response.status_code == 202, response.content
        recording = Recording.objects.get(stored_name=response.json()["stored_name"])
        assert recording.status == Recording.Status.READY, recording.processing_error

        stored = Path(recording.file_path).read_bytes()
        header_record = 256 * (1 + len(profile.channels))
        # A prepared file's signal block is already what the pass writes, so the pass leaves it as it was sent.
        assert stored[256:header_record] == data[256:header_record]
        assert validate_upload(profile, stored) == []
        assert validate_file(profile, stored) == []
        labels = [s.label.strip() for s in parse_signal_infos(stored, parse_edf_header(stored))]
        assert labels[-1] == "ECG"


# ---------------------------------------------------------------------------
# Subject fields in the sidecar
# ---------------------------------------------------------------------------

AGE = {"key": "age", "label": "Age", "choices": ["0-17", "18-64", "65+"]}
#: Distinctive, so a search of the trail or a message for it cannot match anything else.
AGE_MARKER = "band-seventy-plus"
MARKED_AGE = {**AGE, "choices": [*AGE["choices"], AGE_MARKER]}


def _with_schema(dataset, *fields):
    DatasetMeta.objects.update_or_create(dataset=dataset, defaults={"subject_schema": list(fields)})


class TestSubjectFields:
    def test_a_sidecar_without_the_key_passes(self):
        assert validate_subject_fields([AGE], {}) == []

    @pytest.mark.parametrize(
        "values",
        [["65+"], {"weight": "70"}, {"age": "42"}, {"age": 65}, {"age": None}],
    )
    def test_anything_the_schema_does_not_declare_is_refused(self, values):
        assert _codes(validate_subject_fields([AGE], {SUBJECT_FIELDS_KEY: values})) == {"sidecar_subject_fields"}

    def test_a_pool_without_a_schema_takes_no_values(self):
        assert validate_subject_fields([], {SUBJECT_FIELDS_KEY: {"age": "65+"}})

    def test_the_message_names_the_key_and_never_the_value(self):
        (violation,) = validate_subject_fields([AGE], {SUBJECT_FIELDS_KEY: {"age": AGE_MARKER}})
        assert "age" in violation.message and AGE_MARKER not in violation.message

    def test_undeclared_keys_are_one_violation_and_never_quoted(self):
        keys = {f"{AGE_MARKER}-{i}": "65+" for i in range(1000)}
        (violation,) = validate_subject_fields([AGE], {SUBJECT_FIELDS_KEY: keys})
        assert AGE_MARKER not in violation.message

    def test_the_endpoint_accepts_declared_values(self, pool, spool):
        dataset, contributor, _group = pool
        _with_schema(dataset, AGE)
        data = _edf()
        response = _submit(_client(contributor), dataset, data, _sidecar(data, subject_fields={"age": "65+"}))
        assert response.status_code == 202, response.content
        assert SubmissionFile.objects.get().sidecar[SUBJECT_FIELDS_KEY] == {"age": "65+"}

    def test_the_endpoint_refuses_an_undeclared_value_and_writes_nothing(self, pool, spool):
        dataset, contributor, _group = pool
        _with_schema(dataset, AGE)
        data = _edf()
        response = _submit(_client(contributor), dataset, data, _sidecar(data, subject_fields={"age": "42"}))
        assert response.status_code == 422
        assert [v["code"] for v in response.json()["violations"]] == ["sidecar_subject_fields"]
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0
        assert not spool.exists() or list(spool.iterdir()) == []

    def test_a_schema_changed_before_the_lock_refuses_and_writes_nothing(self, pool, spool, monkeypatch):
        import library.subjects

        dataset, contributor, _group = pool
        answers = iter([[AGE], []])
        monkeypatch.setattr(library.subjects, "schema_of", lambda _dataset: next(answers))
        data = _edf()
        with pytest.raises(SubmissionRefused) as refused:
            accept_submission(
                dataset, contributor, sidecar=_sidecar(data, subject_fields={"age": "65+"}), data=data, extension=".edf"
            )
        assert _codes(refused.value.violations) == {"sidecar_subject_fields"}
        assert SubmissionFile.objects.count() == 0
        assert SubmissionLedger.objects.count() == 0
        assert not spool.exists() or list(spool.iterdir()) == []

    def test_the_listing_publishes_the_schema(self, pool):
        dataset, contributor, _group = pool
        _with_schema(dataset, AGE)
        (row,) = _client(contributor).get(POOLS_URL).json()
        assert row["subject_fields"] == [AGE]

    def test_a_schema_key_the_profile_forbids_is_refused(self, pool):
        dataset, _contributor, _group = pool
        response = _client(dataset.author).put(
            f"/api/v1/library/datasets/{dataset.object_hash}/subject-schema/",
            json.dumps({"fields": [{**AGE, "key": "patient"}]}),
            content_type="application/json",
        )
        assert response.status_code == 400

    def test_the_pooled_ingest_writes_the_values_with_the_member(self, pool, spool):
        dataset, _contributor, _group = pool
        _with_schema(dataset, MARKED_AGE)
        with with_system_activity("tests.submission.accept", interface=Activity.Interface.COMMAND):
            _spooled(pool, spool, sidecar_extra={SUBJECT_FIELDS_KEY: {"age": AGE_MARKER}})
            _spooled(pool, spool)
        assert ingest_pooled_submissions() == {"ingested": 2, "failed": 0}
        (subject,) = DatasetItemSubject.objects.all()
        assert subject.item.dataset == dataset
        assert subject.values == {"age": AGE_MARKER}
        trail = ObjectChangeLog.objects.filter(content_type=ContentType.objects.get_for_model(DatasetItemSubject))
        assert trail.exists()
        assert AGE_MARKER not in json.dumps([[c.before_state, c.changes] for c in trail])

    def test_a_value_the_schema_no_longer_declares_fails_the_file(self, pool, spool):
        dataset, _contributor, _group = pool
        _with_schema(dataset, AGE)
        row = _spooled(pool, spool, sidecar_extra={SUBJECT_FIELDS_KEY: {"age": AGE_MARKER}})
        assert ingest_pooled_submissions() == {"ingested": 0, "failed": 1}
        row.refresh_from_db()
        assert row.status == SubmissionFile.Status.FAILED
        assert Recording.objects.count() == 0
        assert DatasetItemSubject.objects.count() == 0


class TestSignalFieldText:
    """``validate_file``: the per-signal fields that would otherwise carry whatever the source wrote."""

    @staticmethod
    def _with(**fields) -> bytes:
        return _edf(signals=[{**SIGNALS[0], **fields}, SIGNALS[1]])

    def test_the_fixture_passes_untouched(self):
        assert validate_file(_profile(), _edf()) == []

    @pytest.mark.parametrize("transducer", ["AgAgCl cup electrode", "Dr Smith lab 3, pt Jane Doe", "x"])
    def test_a_transducer_must_be_blank(self, transducer):
        assert _codes(validate_file(_profile(), self._with(transducer=transducer))) == {"transducer"}

    @pytest.mark.parametrize(
        "prefiltering",
        ["Patient: Jane Doe, born 1970", "HP:0.5Hz LP:70Hz Jane", "LP:70Hz HP:0.5Hz", "HP:0.5 Hz", "HP:Hz", "N:50"],
    )
    def test_prefiltering_takes_the_de_identifiers_form_only(self, prefiltering):
        assert _codes(validate_file(_profile(), self._with(prefiltering=prefiltering))) == {"prefiltering"}

    @pytest.mark.parametrize("prefiltering", ["", "HP:0.53Hz", "LP:70Hz", "N:50Hz", "HP:0.53Hz LP:70Hz N:50Hz"])
    def test_the_de_identifiers_form_passes(self, prefiltering):
        assert validate_file(_profile(), self._with(prefiltering=prefiltering)) == []

    @pytest.mark.parametrize("values", [(0.53, 70, 50), (0, 35, 0), (1e-05, 1e3, 60), (0.1, 0, 0)])
    def test_what_the_de_identifier_writes_passes(self, values):
        from recordings.processors.edf import format_prefiltering

        assert validate_file(_profile(), self._with(prefiltering=format_prefiltering(*values))) == []

    def test_a_unit_must_be_one_the_platform_reads(self):
        profile = _profile(physical_unit=None)
        assert _codes(validate_file(profile, self._with(unit="JaneDoe"))) == {"unit"}
        assert validate_file(profile, self._with(unit="mV")) == []
        assert validate_file(profile, self._with(unit="")) == []

    def test_the_stored_file_of_the_ingest_pass_passes(self):
        """What the de-identifier writes into the signal block is what the gate accepts."""
        from recordings.processors.edf import deidentify_signal_infos, parse_edf_header, parse_signal_infos

        data = _edf(signals=[{**s, "transducer": "AgAgCl", "prefiltering": "HP:0.5Hz LP:70Hz"} for s in SIGNALS])
        header = parse_edf_header(data)
        infos = parse_signal_infos(data, header)
        deidentify_signal_infos(infos, modality="")
        assert all(info.transducer_type == "" for info in infos)
        rewritten = _edf(
            signals=[
                {**s, "transducer": i.transducer_type, "prefiltering": i.prefiltering} for s, i in zip(SIGNALS, infos)
            ]
        )
        assert validate_file(_profile(), rewritten) == []
