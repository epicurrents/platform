"""The configuration endpoints: what the tab is shown, how a change is requested, and where its values go."""

import hashlib
import json
import logging
import os
from datetime import timedelta

import pytest
from django.utils import timezone

from activity.models import Activity
from maintenance import spool
from maintenance.models import MaintenanceJob
from maintenance.tests.conftest import PASSWORD

BASE = "/api/v1/maintenance"
CAPABILITIES = ("platform.update", "platform.backup", "platform.rollback", "platform.configure")
# A value that stands out wherever it lands, of a shape the token kind admits.
PLANTED = "Zx9-planted-relay-password-7Q"


def _post(client, path, data=None):
    return client.post(path, json.dumps(data or {}), content_type="application/json")


def _heartbeat(capabilities=CAPABILITIES):
    spool.write_json_atomic(
        spool.spool_path() / "agent.json",
        {
            "protocol": 1,
            "version": "7",
            "enabled": True,
            "runtime": "docker",
            "last_run": spool.now_iso(),
            "capabilities": list(capabilities),
            "configurable_keys": "0.2.3",
            "snapshots": [],
        },
    )


def _report(keys, *, readable=True):
    spool.write_json_atomic(
        spool.spool_path() / "configuration.json",
        {
            "protocol": 1,
            "list_version": "0.2.3",
            "readable": readable,
            "updated_at": "2026-12-06T10:00:00Z",
            "keys": keys,
        },
    )


def _row(value=None, *, secret=False, duplicated=False, is_set=None):
    row = {"secret": secret, "set": (value is not None) if is_set is None else is_set, "duplicated": duplicated}
    if value is not None and not secret:
        row["value"] = value
    return row


def _configure_job(user, state=MaintenanceJob.State.AWAITING_VERIFICATION, **fields):
    return MaintenanceJob.objects.create(
        operation="platform.configure",
        executor=MaintenanceJob.Executor.HOST,
        requested_by=user,
        state=state,
        in_flight=state in MaintenanceJob.IN_FLIGHT_STATES,
        args={"keys": ["EMAIL_HOST"], "delta_sha256": "a" * 64, "verify_window_minutes": 30},
        **fields,
    )


def _settings(body):
    return {row["key"]: row for row in body["settings"]}


@pytest.mark.django_db
class TestReadConfiguration:
    def test_it_does_not_exist_while_the_feature_is_off(self, spool_dir, superuser_client):
        client, _ = superuser_client
        assert client.get(f"{BASE}/configuration").status_code == 404
        assert _post(client, f"{BASE}/configuration", {"set": {"EMAIL_HOST": "smtp.example.com"}}).status_code == 404

    def test_it_needs_staff(self, enabled, client, user):
        assert client.get(f"{BASE}/configuration").status_code == 401
        client.force_login(user)
        assert client.get(f"{BASE}/configuration").status_code == 403

    def test_staff_read_every_registered_setting_with_its_description(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        response = client.get(f"{BASE}/configuration")
        assert response.status_code == 200, response.content
        body = response.json()
        assert body["available"] is True and body["unavailable_reason"] is None
        rows = _settings(body)
        hosts = rows["ALLOWED_HOSTS"]
        assert hosts["kind"] == "hostname_list" and hosts["require"] == ["localhost", "127.0.0.1"]
        assert hosts["group"] == "Access" and hosts["label"] and hosts["description"].startswith("Every host name")
        assert rows["EMAIL_PORT"]["minimum"] == 1 and rows["EMAIL_PORT"]["maximum"] == 65535
        assert len(rows["EMAIL_BACKEND"]["choices"]) == 2
        assert Activity.objects.filter(verb="maintenance.configuration.read").count() == 1

    @pytest.mark.parametrize(
        "host_tier, heartbeat, reason",
        [
            (False, CAPABILITIES, "host_tier_off"),
            (True, None, "agent_missing"),
            (True, CAPABILITIES[:3], "agent_unable"),
        ],
    )
    def test_it_says_why_a_change_cannot_be_requested(
        self, spool_dir, staff_client, settings, host_tier, heartbeat, reason
    ):
        settings.REMOTE_MAINTENANCE_ENABLED = True
        settings.REMOTE_UPDATE_ENABLED = host_tier
        client, _ = staff_client
        if heartbeat is not None:
            _heartbeat(heartbeat)
        body = client.get(f"{BASE}/configuration").json()
        assert body["available"] is False and body["unavailable_reason"] == reason

    def test_the_file_and_the_running_value_are_shown_side_by_side(self, host_enabled, staff_client, monkeypatch):
        client, _ = staff_client
        _heartbeat()
        _report({"EMAIL_HOST": _row("smtp.new.example.com"), "EMAIL_PORT": _row("587"), "EMAIL_TIMEOUT": _row()})
        monkeypatch.setitem(os.environ, "EMAIL_HOST", "smtp.old.example.com")
        monkeypatch.setitem(os.environ, "EMAIL_PORT", "587")
        monkeypatch.delitem(os.environ, "EMAIL_TIMEOUT", raising=False)
        monkeypatch.delitem(os.environ, "EMAIL_FROM", raising=False)
        body = client.get(f"{BASE}/configuration").json()
        assert body["list_version"] == "0.2.3" and body["file_readable"] is True
        rows = _settings(body)
        host = rows["EMAIL_HOST"]
        assert host["file_value"] == "smtp.new.example.com" and host["running_value"] == "smtp.old.example.com"
        assert host["differs"] is True and host["on_agent"] is True
        assert rows["EMAIL_PORT"]["differs"] is False
        unset = rows["EMAIL_TIMEOUT"]
        assert unset["file_set"] is False and unset["running_set"] is False and unset["differs"] is False
        absent = rows["EMAIL_FROM"]
        assert absent["on_agent"] is False and absent["file_set"] is None and absent["differs"] is None

    def test_a_report_that_could_not_read_the_file_says_nothing_about_it(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        _report({"EMAIL_HOST": _row()}, readable=False)
        body = client.get(f"{BASE}/configuration").json()
        row = _settings(body)["EMAIL_HOST"]
        assert body["file_readable"] is False
        assert row["on_agent"] is True and row["file_set"] is None and row["differs"] is None

    def test_without_a_report_nothing_is_said_about_the_file(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        row = _settings(client.get(f"{BASE}/configuration").json())["EMAIL_HOST"]
        assert row["on_agent"] is None and row["file_set"] is None and row["differs"] is None

    def test_no_value_of_a_secret_is_served_from_either_side(self, host_enabled, superuser_client, monkeypatch):
        client, _ = superuser_client
        _heartbeat()
        # A report that carries a value for a secret anyway, as a tampered spool could.
        _report({"EMAIL_HOST_PASSWORD": {"secret": True, "set": True, "duplicated": False, "value": PLANTED}})
        monkeypatch.setitem(os.environ, "EMAIL_HOST_PASSWORD", PLANTED)
        response = client.get(f"{BASE}/configuration")
        assert PLANTED not in response.content.decode()
        row = _settings(response.json())["EMAIL_HOST_PASSWORD"]
        assert row["secret"] is True and row["file_set"] is True and row["running_set"] is True
        assert row["file_value"] is None and row["running_value"] is None and row["differs"] is False

    def test_a_report_that_marks_a_plain_setting_secret_shows_less_not_more(
        self, host_enabled, staff_client, monkeypatch
    ):
        client, _ = staff_client
        _heartbeat()
        _report({"EMAIL_HOST": {"set": True, "duplicated": False, "value": "smtp.example.com"}})
        monkeypatch.setitem(os.environ, "EMAIL_HOST", "smtp.example.com")
        row = _settings(client.get(f"{BASE}/configuration").json())["EMAIL_HOST"]
        assert row["file_value"] is None and row["file_set"] is True and row["differs"] is False

    def test_the_status_carries_the_release_of_the_agents_list(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        assert client.get(f"{BASE}/status").json()["agent"]["configurable_keys"] == "0.2.3"


@pytest.mark.django_db
class TestRequestConfiguration:
    def _request(self, client, **body):
        body.setdefault("password", PASSWORD)
        return _post(client, f"{BASE}/configuration", body)

    def test_a_change_becomes_a_job_a_values_file_and_a_request(self, host_enabled, superuser_client):
        client, user = superuser_client
        _heartbeat()
        response = self._request(
            client, set={"EMAIL_HOST": "smtp.example.com", "EMAIL_PORT": "465"}, clear=["EMAIL_FROM"]
        )
        assert response.status_code == 202, response.content
        job = MaintenanceJob.objects.get(job_id=response.json()["job_id"])
        assert job.operation == "platform.configure" and job.executor == "host" and job.requested_by == user
        assert job.state == "requested" and job.in_flight
        document = spool.delta_path(job.job_id).read_bytes()
        values = json.loads(document)
        assert len(values.pop("nonce")) == 64
        assert values == {
            "protocol": 1,
            "set": {"EMAIL_HOST": "smtp.example.com", "EMAIL_PORT": "465"},
            "clear": ["EMAIL_FROM"],
        }
        assert job.args == {
            "keys": ["EMAIL_FROM", "EMAIL_HOST", "EMAIL_PORT"],
            "delta_sha256": hashlib.sha256(document).hexdigest(),
            "verify_window_minutes": 30,
        }
        request = json.loads(spool.request_path(job.job_id).read_text())
        assert request["operation"] == "platform.configure" and request["args"] == job.args
        assert (spool.delta_path(job.job_id).stat().st_mode & 0o777) == 0o600
        assert not list(spool.jobs_dir().glob("*.tmp"))

    def test_the_window_can_be_named_and_is_bounded(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        assert self._request(client, set={"EMAIL_PORT": "465"}, verify_window_minutes=2).status_code == 400
        response = self._request(client, set={"EMAIL_PORT": "465"}, verify_window_minutes=10)
        assert response.status_code == 202
        assert MaintenanceJob.objects.get().args["verify_window_minutes"] == 10

    def test_a_value_is_in_the_values_file_and_nowhere_else(self, host_enabled, superuser_client, caplog):
        caplog.set_level(logging.DEBUG)
        client, _ = superuser_client
        _heartbeat()
        response = self._request(client, set={"EMAIL_HOST_PASSWORD": PLANTED})
        assert response.status_code == 202, response.content
        job = MaintenanceJob.objects.get()
        assert PLANTED in spool.delta_path(job.job_id).read_text()
        assert PLANTED not in response.content.decode()
        assert PLANTED not in spool.request_path(job.job_id).read_text()
        row = MaintenanceJob.objects.filter(pk=job.pk).values().get()
        assert PLANTED not in json.dumps(row, default=str)
        for activity in Activity.objects.all():
            assert PLANTED not in json.dumps(activity.metadata, default=str)
        from activity.models import ObjectChangeLog

        for change in ObjectChangeLog.objects.values():
            assert PLANTED not in json.dumps(change, default=str)
        for record in caplog.records:
            assert PLANTED not in record.getMessage()
            assert PLANTED not in json.dumps(record.__dict__, default=str)
        events = [r for r in caplog.records if getattr(r, "security_event_type", "") == "maintenance.job_requested"]
        assert len(events) == 1 and events[0].operation == "platform.configure"
        assert PLANTED not in client.get(f"{BASE}/jobs/{job.job_id}").content.decode()

    def test_the_request_is_audited_as_a_job_with_no_metadata(self, host_enabled, superuser_client):
        client, user = superuser_client
        _heartbeat()
        self._request(client, set={"EMAIL_PORT": "465"})
        row = Activity.objects.filter(verb="maintenance.job.create").get()
        assert row.actor == user and row.metadata == {}
        assert row.target_object_id == str(MaintenanceJob.objects.get().pk)

    @pytest.mark.parametrize(
        "body, says",
        [
            ({}, "names no setting"),
            ({"set": {"NOT_A_SETTING": "1"}}, "NOT_A_SETTING is not a setting"),
            ({"set": {"SECRET_KEY": "abc"}}, "SECRET_KEY is not a setting"),
            ({"set": {"REMOTE_UPDATE_ENABLED": "false"}}, "REMOTE_UPDATE_ENABLED is not a setting"),
            ({"clear": ["DB_PASSWORD"]}, "DB_PASSWORD is not a setting"),
            ({"set": {"lower case": "1"}}, "something that is not a setting"),
            ({"set": {"EMAIL_PORT": "465"}, "clear": ["EMAIL_PORT"]}, "both set and cleared"),
            ({"set": {"EMAIL_PORT": "99999"}}, "EMAIL_PORT: the value is not a whole number from 1 to 65535"),
            ({"set": {"EMAIL_HOST": ""}}, "EMAIL_HOST: an empty value is not written"),
            ({"set": {"ALLOWED_HOSTS": "eeg.example.com"}}, "ALLOWED_HOSTS: the value must keep localhost, 127.0.0.1"),
            ({"set": {"EMAIL_HOST_PASSWORD": "pa$$-" + PLANTED}}, "EMAIL_HOST_PASSWORD: the value carries one of"),
        ],
    )
    def test_a_change_that_cannot_be_made_is_400_and_names_the_setting(
        self, host_enabled, superuser_client, body, says
    ):
        client, _ = superuser_client
        _heartbeat()
        response = self._request(client, **body)
        assert response.status_code == 400, response.content
        assert says in response.json()["detail"]
        assert PLANTED not in response.content.decode()
        assert not MaintenanceJob.objects.exists()
        assert not list(spool.jobs_dir().glob("*")) if spool.jobs_dir().is_dir() else True

    def test_what_the_agents_report_rules_out_is_refused_at_once(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        _report({"EMAIL_HOST": _row("a.example.com", duplicated=True), "EMAIL_PORT": _row("587")})
        response = self._request(client, set={"EMAIL_TIMEOUT": "30"})
        assert response.status_code == 400 and "does not carry EMAIL_TIMEOUT yet" in response.json()["detail"]
        response = self._request(client, set={"EMAIL_HOST": "b.example.com"})
        assert response.status_code == 400 and "more than once" in response.json()["detail"]
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 202

    def test_it_needs_a_superuser(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 403
        assert not MaintenanceJob.objects.exists()

    def test_it_needs_the_step_up(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        response = _post(client, f"{BASE}/configuration", {"set": {"EMAIL_PORT": "465"}, "password": "wrong"})
        assert response.status_code == 400 and response.json()["detail"] == "Confirmation failed."
        assert not MaintenanceJob.objects.exists()

    def test_it_is_403_while_the_host_tier_is_off(self, enabled, superuser_client):
        client, _ = superuser_client
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 403

    def test_it_is_409_while_a_job_is_in_flight_or_the_flag_is_up(self, host_enabled, superuser_client, write_flag):
        client, user = superuser_client
        _heartbeat()
        running = MaintenanceJob.objects.create(operation="tests.x", executor="celery", state="running", in_flight=True)
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 409
        running.mark_finished(state="succeeded")
        flag = write_flag("verifying")
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 409
        flag.unlink()
        from maintenance import lock

        lock.invalidate_cache()
        assert self._request(client, set={"EMAIL_PORT": "465"}).status_code == 202

    def test_the_job_endpoint_refuses_the_operation(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        response = _post(
            client,
            f"{BASE}/jobs",
            {
                "operation": "platform.configure",
                "args": {"keys": ["EMAIL_PORT"], "delta_sha256": "a" * 64},
                "password": PASSWORD,
            },
        )
        assert response.status_code == 400 and "configuration endpoint" in response.json()["detail"]
        assert not MaintenanceJob.objects.exists()

    def test_a_spool_that_takes_no_request_fails_the_job_and_leaves_no_values(
        self, host_enabled, superuser_client, monkeypatch
    ):
        client, _ = superuser_client
        _heartbeat()

        def _refuse(job):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(spool, "write_request", _refuse)
        response = self._request(client, set={"EMAIL_HOST_PASSWORD": PLANTED})
        assert response.status_code == 503
        job = MaintenanceJob.objects.get()
        assert job.state == "failed" and job.reason == "spool_write_failed"
        assert not spool.delta_path(job.job_id).exists()

    def test_a_values_file_that_cannot_be_written_whole_leaves_nothing(self, spool_dir, monkeypatch):
        import uuid

        def _refuse(source, target):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "replace", _refuse)
        job_id = uuid.uuid4()
        with pytest.raises(OSError):
            spool.write_delta(job_id, PLANTED.encode())
        assert not list(spool.jobs_dir().iterdir())

    def test_the_operation_is_listed_and_follows_the_agents_capability(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat(CAPABILITIES[:3])
        listed = {row["key"]: row for row in client.get(f"{BASE}/operations").json()}
        assert listed["platform.configure"]["executor"] == "host" and listed["platform.configure"]["available"] is False
        _heartbeat()
        listed = {row["key"]: row for row in client.get(f"{BASE}/operations").json()}
        assert listed["platform.configure"]["available"] is True


@pytest.mark.django_db
class TestConfigureWindow:
    def test_a_change_is_confirmed_like_an_update(self, host_enabled, superuser_client):
        client, user = superuser_client
        job = _configure_job(user, verify_deadline=timezone.now() + timedelta(minutes=10))
        response = _post(client, f"{BASE}/jobs/{job.job_id}/verify", {"password": PASSWORD})
        assert response.status_code == 200, response.content
        assert spool.marker_path(job.job_id, "verify").exists()
        again = _post(client, f"{BASE}/jobs/{job.job_id}/verify", {"password": PASSWORD})
        assert again.status_code == 409 and "This change has already been confirmed" in again.json()["detail"]

    def test_a_change_is_rolled_back_in_its_window_without_the_erasure_question(
        self, host_enabled, superuser_client, spool_dir
    ):
        client, user = superuser_client
        job = _configure_job(user, started_at=timezone.now() - timedelta(hours=1))
        # An erasure since the job started would hold an update's rollback for
        # an acknowledgement; this rollback restores no database.
        (spool_dir / "erasures.jsonl").write_text(
            json.dumps({"at": spool.now_iso(), "user_id": 999, "date_joined": "2026-01-01T00:00:00Z"}) + "\n"
        )
        response = _post(client, f"{BASE}/jobs/{job.job_id}/rollback", {"password": PASSWORD})
        assert response.status_code == 200, response.content
        assert spool.marker_path(job.job_id, "rollback").exists()
        row = Activity.objects.filter(verb="maintenance.job.rollback").get()
        assert row.metadata == {"restores_database": False, "erasures_acknowledged": 0}

    def test_staff_see_which_settings_changed_and_not_the_digest_of_their_values(
        self, host_enabled, staff_client, superuser
    ):
        client, _ = staff_client
        job = _configure_job(superuser)
        body = client.get(f"{BASE}/jobs/{job.job_id}").json()
        assert body["args"] == {"keys": ["EMAIL_HOST"], "verify_window_minutes": 30}
        assert all("delta_sha256" not in row["args"] for row in client.get(f"{BASE}/jobs").json())
        client.force_login(superuser)
        assert client.get(f"{BASE}/jobs/{job.job_id}").json()["args"]["delta_sha256"] == "a" * 64

    def test_a_confirmed_change_has_no_rollback(self, host_enabled, superuser_client):
        client, user = superuser_client
        job = _configure_job(user, state="succeeded", snapshot="pre-configure-20261206-100000")
        response = _post(client, f"{BASE}/jobs/{job.job_id}/rollback", {"password": PASSWORD})
        assert response.status_code == 409
        assert not spool.marker_path(job.job_id, "rollback").exists()

    def test_a_confirmed_change_closes_the_late_rollback_of_an_earlier_update(self, host_enabled, superuser_client):
        client, user = superuser_client
        update = MaintenanceJob.objects.create(
            operation="platform.update",
            executor="host",
            state="succeeded",
            in_flight=False,
            requested_by=user,
            snapshot="pre-update-20261201-100000",
            migrations_applied=False,
            created_at=timezone.now() - timedelta(days=2),
        )
        _configure_job(user, state="succeeded")
        response = _post(client, f"{BASE}/jobs/{update.job_id}/rollback", {"password": PASSWORD})
        assert response.status_code == 409 and "configuration change has succeeded" in response.json()["detail"]

    def test_cancelling_an_unclaimed_change_removes_its_values(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        created = _post(
            client, f"{BASE}/configuration", {"set": {"EMAIL_HOST_PASSWORD": PLANTED}, "password": PASSWORD}
        )
        job_id = created.json()["job_id"]
        assert spool.delta_path(job_id).exists()
        assert _post(client, f"{BASE}/jobs/{job_id}/cancel").status_code == 200
        assert not spool.delta_path(job_id).exists() and not spool.request_path(job_id).exists()

    def test_a_claimed_change_keeps_its_values_for_the_agent(self, host_enabled, superuser_client):
        client, _ = superuser_client
        _heartbeat()
        created = _post(client, f"{BASE}/configuration", {"set": {"EMAIL_PORT": "465"}, "password": PASSWORD})
        job_id = created.json()["job_id"]
        spool.request_path(job_id).rename(spool.claimed_path(job_id))
        assert _post(client, f"{BASE}/jobs/{job_id}/cancel").status_code == 409
        assert spool.delta_path(job_id).exists()


@pytest.mark.django_db
class TestTheTiersTogether:
    def test_a_celery_job_runs_beside_a_change_that_awaits_verification(
        self, host_enabled, superuser_client, django_capture_on_commit_callbacks
    ):
        client, user = superuser_client
        _configure_job(user)
        with django_capture_on_commit_callbacks(execute=True):
            response = _post(client, f"{BASE}/jobs", {"operation": "activity.verify_audit_integrity"})
        assert response.status_code == 202, response.content
        assert MaintenanceJob.objects.get(job_id=response.json()["job_id"]).state == "succeeded"

    @pytest.mark.parametrize("state", ["requested", "accepted", "running", "rolling_back"])
    def test_a_celery_job_waits_while_a_host_job_is_doing_something(self, host_enabled, superuser_client, state):
        client, user = superuser_client
        _configure_job(user, state=state)
        response = _post(client, f"{BASE}/jobs", {"operation": "activity.verify_audit_integrity"})
        assert response.status_code == 409

    def test_a_host_job_waits_for_any_job_in_flight(self, host_enabled, superuser_client):
        client, user = superuser_client
        _heartbeat()
        _configure_job(user)
        response = _post(client, f"{BASE}/jobs", {"operation": "platform.backup", "password": PASSWORD})
        assert response.status_code == 409

    def test_one_job_per_tier_is_what_the_database_holds_to(self, spool_dir, superuser):
        from django.db import IntegrityError, transaction

        _configure_job(superuser)
        MaintenanceJob.objects.create(operation="tests.x", executor="celery", state="running", in_flight=True)
        for executor in ("celery", "host"):
            with pytest.raises(IntegrityError), transaction.atomic():
                MaintenanceJob.objects.create(operation="tests.y", executor=executor, in_flight=True)

    def test_the_status_names_the_host_job_when_both_tiers_are_busy(self, host_enabled, superuser_client):
        client, user = superuser_client
        MaintenanceJob.objects.create(operation="tests.x", executor="celery", state="running", in_flight=True)
        job = _configure_job(user)
        spool.write_json_atomic(
            spool.status_path(job.job_id),
            {"protocol": 1, "job_id": str(job.job_id), "state": "awaiting_verification", "updated_at": spool.now_iso()},
        )
        assert client.get(f"{BASE}/status").json()["in_flight_job"] == str(job.job_id)


@pytest.mark.django_db
class TestSyncAndTheValuesFile:
    def test_a_rollback_fails_the_celery_job_it_restarted_the_worker_under(
        self, spool_dir, superuser, write_status, no_push, django_capture_on_commit_callbacks
    ):
        job = _configure_job(superuser)
        caught = MaintenanceJob.objects.create(
            operation="mail.send_test",
            executor="celery",
            state="running",
            in_flight=True,
            created_at=timezone.now() - timedelta(minutes=5),
        )
        with django_capture_on_commit_callbacks(execute=True):
            counts = spool.sync(force=True)
            assert counts["interrupted"] == 0
            write_status(
                job.job_id, "rolled_back", updated_at=spool.now_iso(), finished_at=spool.now_iso(), reason="deadline"
            )
            counts = spool.sync(force=True)
        assert counts["interrupted"] == 1
        caught.refresh_from_db()
        assert caught.state == "failed" and caught.reason == "interrupted" and not caught.in_flight
        assert "rollback restarted the worker" in caught.output

    def test_a_celery_job_requested_after_the_rollback_is_left_alone(self, spool_dir, superuser, write_status, no_push):
        job = _configure_job(superuser)
        then = (timezone.now() - timedelta(hours=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        write_status(job.job_id, "rolled_back", updated_at=then, finished_at=then, reason="requested")
        later = MaintenanceJob.objects.create(operation="tests.x", executor="celery", state="running", in_flight=True)
        assert spool.sync(force=True)["interrupted"] == 0
        later.refresh_from_db()
        assert later.state == "running"

    def test_a_confirmation_interrupts_nothing(self, spool_dir, superuser, write_status, no_push):
        job = _configure_job(superuser)
        running = MaintenanceJob.objects.create(
            operation="tests.x",
            executor="celery",
            state="running",
            in_flight=True,
            created_at=timezone.now() - timedelta(minutes=5),
        )
        write_status(job.job_id, "succeeded", updated_at=spool.now_iso(), finished_at=spool.now_iso())
        assert spool.sync(force=True)["interrupted"] == 0
        running.refresh_from_db()
        assert running.state == "running"

    def test_the_values_of_a_settled_job_are_removed(self, spool_dir, superuser, no_push):
        settled = _configure_job(superuser, state="failed")
        waiting = _configure_job(superuser)
        for job in (settled, waiting):
            spool.write_delta(job.job_id, b"{}\n")
            spool.write_json_atomic(
                spool.claimed_path(job.job_id), {"protocol": 1, "job_id": str(job.job_id), "operation": job.operation}
            )
        counts = spool.sync(force=True)
        assert counts["deltas_removed"] == 1
        assert not spool.delta_path(settled.job_id).exists() and spool.delta_path(waiting.job_id).exists()

    def test_values_nothing_refers_to_are_removed_once_they_are_not_fresh(self, spool_dir, no_push):
        import uuid

        fresh, old = uuid.uuid4(), uuid.uuid4()
        spool.write_delta(fresh, b"{}\n")
        spool.write_delta(old, b"{}\n")
        then = (timezone.now() - timedelta(minutes=10)).timestamp()
        os.utime(spool.delta_path(old), (then, then))
        spool.sync(force=True)
        assert spool.delta_path(fresh).exists() and not spool.delta_path(old).exists()

    def test_a_values_file_is_never_read_as_a_request(self, spool_dir, no_push):
        import uuid

        job_id = uuid.uuid4()
        spool.write_delta(job_id, json.dumps({"protocol": 1, "set": {"EMAIL_PORT": "465"}, "clear": []}).encode())
        spool.sync(force=True)
        assert not MaintenanceJob.objects.exists()

    def test_pruning_takes_the_values_file_of_a_long_finished_job(self, spool_dir, superuser):
        from maintenance.tasks import prune_spool

        job = _configure_job(superuser, state="failed", finished_at=timezone.now() - timedelta(days=60))
        spool.write_delta(job.job_id, b"{}\n")
        prune_spool()
        assert not spool.delta_path(job.job_id).exists()


@pytest.mark.django_db
class TestConfigureNotices:
    @pytest.mark.parametrize(
        "state, says",
        [
            ("awaiting_verification", "settings"),
            ("rolling_back", "settings"),
            ("rolled_back", "previous settings"),
            ("rollback_failed", "settings"),
        ],
    )
    def test_a_change_is_never_announced_as_an_update(self, superuser, state, says):
        from maintenance.notify import _message

        title, body = _message(_configure_job(superuser, state=state, reason="deadline"), state)
        assert says in (title + body).lower()
        assert "update" not in (title + body).lower() and "release" not in (title + body).lower()
