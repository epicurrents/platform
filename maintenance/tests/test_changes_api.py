"""The change token the maintenance pages poll: what moves it, what does not, who may ask, and that asking is not audited."""

import pytest
from django.conf import settings
from django.core.cache import cache
from django.test import override_settings

from activity.models import Activity
from maintenance import spool
from maintenance.models import MaintenanceJob, MaintenancePackage
from maintenance.tests.conftest import place_package_files

BASE = "/api/v1/maintenance"
CHANGES = f"{BASE}/changes"


def _token(client, job=None):
    # Every maintenance read syncs under a five-second cache lock; a test reads faster than that.
    cache.delete(spool.SYNC_LOCK_KEY)
    response = client.get(CHANGES, {"job": str(job)} if job is not None else {})
    assert response.status_code == 200, response.content
    token = response.json()["token"]
    assert isinstance(token, str) and token
    return token


def _heartbeat(last_run=None, **extra):
    data = {
        "protocol": 1,
        "version": "8",
        "enabled": True,
        "runtime": "docker",
        "last_run": last_run or spool.now_iso(),
        "capabilities": ["platform.update", "platform.backup", "platform.rollback"],
        "snapshots": [],
    }
    data.update(extra)
    spool.write_json_atomic(spool.spool_path() / "agent.json", data)


def _write_log(job, text, mode="w"):
    path = spool.log_path(job.job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as handle:
        handle.write(text)


def _host_job(user, state=MaintenanceJob.State.RUNNING, **fields):
    return MaintenanceJob.objects.create(
        operation="platform.update",
        executor=MaintenanceJob.Executor.HOST,
        requested_by=user,
        state=state,
        in_flight=state in MaintenanceJob.IN_FLIGHT_STATES,
        **fields,
    )


@pytest.mark.django_db
class TestAccess:
    def test_is_404_while_the_feature_is_off(self, spool_dir, staff_client):
        client, _ = staff_client
        with override_settings(REMOTE_MAINTENANCE_ENABLED=False):
            assert client.get(CHANGES).status_code == 404

    def test_an_anonymous_caller_is_401(self, enabled, client):
        assert client.get(CHANGES).status_code == 401

    def test_a_signed_in_user_without_staff_is_403(self, enabled, client, make_user):
        client.force_login(make_user())
        assert client.get(CHANGES).status_code == 403

    def test_staff_may_ask(self, enabled, staff_client):
        client, _ = staff_client
        assert _token(client)

    def test_an_unknown_job_is_404(self, enabled, staff_client):
        client, _ = staff_client
        assert client.get(CHANGES, {"job": "00000000-0000-0000-0000-000000000000"}).status_code == 404
        assert client.get(CHANGES, {"job": "not-a-uuid"}).status_code == 404


@pytest.mark.django_db
class TestNotAudited:
    def test_the_path_is_on_the_skip_list(self):
        assert CHANGES in settings.ACTIVITY_PATH_SKIP_LIST and CHANGES + "/" in settings.ACTIVITY_PATH_SKIP_LIST

    def test_an_idle_poll_writes_no_activity_row(self, host_enabled, superuser_client):
        client, user = superuser_client
        _heartbeat()
        job = _host_job(user, state=MaintenanceJob.State.SUCCEEDED)
        _token(client)
        before = Activity.objects.count()
        for _ in range(3):
            _token(client)
            _token(client, job.job_id)
        assert Activity.objects.count() == before

    def test_a_sync_the_poll_runs_is_still_audited(self, host_enabled, superuser_client, write_status):
        client, user = superuser_client
        job = _host_job(user, state=MaintenanceJob.State.REQUESTED)
        spool.write_request(job)
        write_status(job.job_id, "running", step="backup")
        _token(client)
        job.refresh_from_db()
        assert job.state == "running"
        assert Activity.objects.filter(verb="maintenance.job.sync").count() == 1


@pytest.mark.django_db
class TestWhatMovesTheToken:
    def test_nothing_changed_gives_the_same_token(self, host_enabled, staff_client):
        client, user = staff_client
        _heartbeat()
        _host_job(user, state=MaintenanceJob.State.SUCCEEDED)
        assert _token(client) == _token(client)

    def test_a_job_moving_on_changes_it(self, host_enabled, staff_client, write_status):
        client, user = staff_client
        job = _host_job(user, state=MaintenanceJob.State.REQUESTED)
        spool.write_request(job)
        first = _token(client)
        write_status(job.job_id, "running", step="backup")
        second = _token(client)
        assert second != first
        write_status(job.job_id, "running", step="migrate", updated_at="2026-09-20T10:06:00Z")
        assert _token(client) != second

    def test_a_new_job_changes_it(self, enabled, staff_client):
        client, user = staff_client
        first = _token(client)
        _host_job(user, state=MaintenanceJob.State.SUCCEEDED)
        assert _token(client) != first

    def test_a_package_changes_it(self, enabled, staff_client):
        client, _ = staff_client
        first = _token(client)
        place_package_files("c" * 64)
        MaintenancePackage.objects.create(sha256="c" * 64, version="0.9.9")
        second = _token(client)
        assert second != first
        MaintenancePackage.objects.filter(sha256="c" * 64).update(state=MaintenancePackage.State.INVALID)
        assert _token(client) != second

    def test_the_maintenance_flag_changes_it(self, enabled, staff_client, write_flag):
        client, _ = staff_client
        first = _token(client)
        write_flag(phase="verifying")
        assert _token(client) != first

    def test_the_spool_turning_unwritable_changes_it(self, host_enabled, staff_client, monkeypatch):
        client, _ = staff_client
        first = _token(client)
        monkeypatch.setattr(spool, "is_writable", lambda: False)
        assert _token(client) != first

    def test_a_heartbeat_that_only_refreshes_its_time_does_not(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat(last_run="2099-01-01T00:00:00Z")
        first = _token(client)
        _heartbeat(last_run="2099-01-01T00:00:30Z")
        assert _token(client) == first

    def test_an_agent_going_stale_changes_it(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        first = _token(client)
        _heartbeat(last_run="2020-01-01T00:00:00Z")
        assert _token(client) != first

    def test_a_new_snapshot_changes_it(self, host_enabled, staff_client):
        client, _ = staff_client
        _heartbeat()
        first = _token(client)
        _heartbeat(snapshots=[{"name": "pre-update-20261207-101500", "taken_at": "2026-12-07T10:15:00Z"}])
        assert _token(client) != first


@pytest.mark.django_db
class TestOneJob:
    def test_the_log_growing_changes_the_token_for_a_superuser(self, host_enabled, superuser_client):
        client, user = superuser_client
        job = _host_job(user)
        _write_log(job, "one\n")
        first = _token(client, job.job_id)
        _write_log(job, "two\n", mode="a")
        assert _token(client, job.job_id) != first

    def test_staff_who_cannot_read_the_log_do_not_see_it_grow(self, host_enabled, staff_client):
        client, user = staff_client
        job = _host_job(user)
        _write_log(job, "one\n")
        first = _token(client, job.job_id)
        _write_log(job, "two\n", mode="a")
        assert _token(client, job.job_id) == first

    def test_a_celery_jobs_output_changes_it(self, enabled, superuser_client):
        client, user = superuser_client
        job = MaintenanceJob.objects.create(
            operation="activity.verify_audit_integrity",
            executor=MaintenanceJob.Executor.CELERY,
            requested_by=user,
            state=MaintenanceJob.State.RUNNING,
            in_flight=True,
        )
        first = _token(client, job.job_id)
        MaintenanceJob.objects.filter(pk=job.pk).update(output="checked 1 chain\n")
        assert _token(client, job.job_id) != first

    def test_a_job_beyond_the_listing_is_still_followed(self, enabled, staff_client):
        from maintenance.api.v1.ninja import JOB_LIST_LIMIT

        client, user = staff_client
        old = _host_job(user, state=MaintenanceJob.State.AWAITING_VERIFICATION)
        for _ in range(JOB_LIST_LIMIT):
            _host_job(user, state=MaintenanceJob.State.SUCCEEDED)
        first = _token(client, old.job_id)
        MaintenanceJob.objects.filter(pk=old.pk).update(state=MaintenanceJob.State.SUCCEEDED, in_flight=False)
        assert _token(client, old.job_id) != first

    def test_the_token_is_opaque(self, host_enabled, superuser_client):
        client, user = superuser_client
        job = _host_job(user, step="backup")
        cache.delete(spool.SYNC_LOCK_KEY)
        body = client.get(CHANGES, {"job": str(job.job_id)}).json()
        assert set(body) == {"token"}
        assert str(job.job_id) not in body["token"] and "backup" not in body["token"]
