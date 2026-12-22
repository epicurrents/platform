"""Fixtures shared by the maintenance tests: an isolated spool and the feature flags."""

import json
from pathlib import Path

import pytest
from django.test import override_settings

from maintenance import configuration, lock, spool

PASSWORD = "testpass123"


@pytest.fixture
def spool_dir(tmp_path):
    """A temporary spool as ``MAINTENANCE_SPOOL_PATH``, with the lock cache cleared around it."""
    root = tmp_path / "update"
    root.mkdir()
    lock.invalidate_cache()
    with override_settings(MAINTENANCE_SPOOL_PATH=str(root)):
        yield root
    lock.invalidate_cache()


@pytest.fixture
def enabled(spool_dir):
    """The master flag on, the host tier off."""
    with override_settings(REMOTE_MAINTENANCE_ENABLED=True, REMOTE_UPDATE_ENABLED=False):
        yield spool_dir


@pytest.fixture
def host_enabled(spool_dir):
    """Both flags on."""
    with override_settings(REMOTE_MAINTENANCE_ENABLED=True, REMOTE_UPDATE_ENABLED=True):
        yield spool_dir


@pytest.fixture
def write_flag(spool_dir):
    """Write ``maintenance.json`` and drop the read cache; returns the writer."""

    def _write(phase="updating", **extra):
        data = {
            "protocol": 1,
            "phase": phase,
            "job_id": None,
            "since": "2026-09-20T10:00:00Z",
            "expected_until": None,
            "message": "The platform is being updated.",
        }
        data.update(extra)
        lock.lock_path().write_text(json.dumps(data))
        lock.invalidate_cache()
        return lock.lock_path()

    return _write


@pytest.fixture
def write_status(spool_dir):
    """Write a ``jobs/<id>.status.json`` as the agent would; returns the writer."""

    def _write(job_id, state, *, updated_at="2026-09-20T10:05:00Z", **extra):
        data = {"protocol": 1, "job_id": str(job_id), "state": state, "updated_at": updated_at}
        data.update(extra)
        spool.write_json_atomic(spool.status_path(job_id), data)
        return spool.status_path(job_id)

    return _write


@pytest.fixture
def staff(make_user):
    """A staff account that is not a superuser."""
    return make_user(is_staff=True, password=PASSWORD)


@pytest.fixture
def staff_client(client, staff):
    client.force_login(staff)
    return client, staff


@pytest.fixture
def superuser_client(client, make_superuser):
    """A signed-in superuser with the known password."""
    user = make_superuser(password=PASSWORD)
    client.force_login(user)
    return client, user


@pytest.fixture
def no_push(monkeypatch):
    """Capture push dispatches instead of running the task."""
    sent = []

    def _delay(user_id, title, body, data=None):
        sent.append({"user_id": user_id, "title": title, "body": body, "data": data})

    from notifications.tasks import send_push_to_user

    monkeypatch.setattr(send_push_to_user, "delay", _delay)
    return sent


def place_package_files(sha256: str, version: str = "0.9.9") -> None:
    """Write the directory the reconciliation expects for a package row: a manifest naming ``sha256`` and a tarball.

    A row created directly by a test has no files, and the sync marks such a
    row ``pruned`` on its next run, which is the right answer for a deployment
    and the wrong one for a test that only needs a package to refer to.
    """
    from maintenance import packaging

    directory = packaging.package_dir(sha256)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / packaging.TARBALL_NAME).write_bytes(b"not a real tarball")
    (directory / packaging.MANIFEST_NAME).write_text(
        json.dumps({"manifest_version": 1, "sha256": sha256, "size": 18, "version": version, "project": ""})
    )


@pytest.fixture(autouse=True)
def sample_settings():
    """Register a plugin's worth of sample settings beside the platform's, as ``RELAY_*``.

    The platform's own file declares no setting of the secret, choice, host name or address kinds since login and
    mail settings became shell-only, so the tests of those kinds read these.
    """
    booted = dict(configuration._REGISTRY)
    sample = Path(__file__).resolve().parent / "sample-settings.json"
    configuration.load_registry([configuration.core_settings_path(), sample])
    yield
    configuration._REGISTRY.clear()
    configuration._REGISTRY.update(booted)
