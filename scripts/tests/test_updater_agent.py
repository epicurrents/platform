"""Dry-run tests for scripts/updater/epicurrents-updater.sh, the remote-maintenance host agent.

The agent is driven against a staged deployment with the fakebin harness: the
container runtime, which answers the status queries asked inside the web
container, the uptime monitor's ``curl`` and ``chown`` are stubs that log their
calls, and ``update.sh`` is a stand-in that speaks the ``::`` protocol the real
one does, with its behaviour keyed by marker files so a test can make a check
refuse, an update fail before or after its snapshot, or a rollback fail. What
the tests assert is the agent's own contract: which state each situation ends
in, what it wrote into the spool, what it ran and in which order, and what it
never touched. Nothing here runs a container.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.tests.conftest import SCRIPTS_DIR, FakeBin, system_path

AGENT = SCRIPTS_DIR / "updater" / "epicurrents-updater.sh"
INSTALLER = SCRIPTS_DIR / "updater" / "install-updater.sh"

# A stand-in for update.sh. It records every invocation, one per line, in
# $FAKE_DIR/calls, and speaks the :: lines the agent follows. Marker files in
# $FAKE_DIR change its behaviour: refuse-<token> makes --check-archive refuse
# with that token, fail-before and fail-after make an update exit non-zero
# before or after its snapshot, no-migrations makes the update report that it
# applied none, snapshot-fail fails --snapshot, rollback-fail fails --rollback,
# decline-code-only makes --rollback --code-only refuse by name,
# config-rollback-fail fails --rollback --config-only, which otherwise puts the
# snapshot's .env back and gives every service a new container,
# verified-by-next reports the second --release-key as the one that verified,
# prune-fail fails --prune-snapshots, which otherwise reports one pruned
# snapshot, slow-snapshot makes --snapshot take three seconds or as many as
# $FAKE_DIR/slow-seconds says, long-crash ends
# an update at its migrate step under more output than a report holds, and
# crash-migrate ends an update at its migrate step the way a failed command
# under errexit does: coloured output and no ::failed= line.
# Versions come from $FAKE_DIR/installed and /package.
FAKE_UPDATE_SH = r"""#!/bin/sh
UPDATER_SCRIPT_VERSION=3
printf '%s\n' "$*" >> "$FAKE_DIR/calls"
ROOT=""
MODE=update
LABEL=""
ROLLBACK=0
CODE_ONLY=0
CONFIG_ONLY=0
KEYS=""
while [ $# -gt 0 ]; do
    case "$1" in
        --root) ROOT="$2"; shift 2 ;;
        --check-archive) MODE=check; shift 2 ;;
        --snapshot) LABEL="$2"; shift 2 ;;
        --rollback) ROLLBACK=1; shift ;;
        --code-only) CODE_ONLY=1; shift ;;
        --config-only) CONFIG_ONLY=1; shift ;;
        --prune-snapshots) MODE=prune; shift ;;
        --archive) shift 2 ;;
        --release-key) KEYS="$KEYS $2"; shift 2 ;;
        *) shift ;;
    esac
done
[ -n "$ROOT" ] || { echo "::failed=no --root"; exit 2; }
cd "$ROOT" || exit 2
installed="$(cat "$FAKE_DIR/installed")"
package="$(cat "$FAKE_DIR/package")"
if [ "$MODE" = prune ]; then
    if [ -e "$FAKE_DIR/prune-fail" ]; then
        echo "::refused=locked"
        echo "::failed=another run holds the lock (stand-in)"
        exit 1
    fi
    echo "::pruned=pre-update-20200101-000000"
    echo "::done"
    exit 0
fi
if [ "$MODE" = check ]; then
    for marker in "$FAKE_DIR"/refuse-*; do
        [ -e "$marker" ] || continue
        token="${marker##*/refuse-}"
        echo "::refused=$token"
        echo "::failed=refused ($token) by the stand-in"
        exit 1
    done
    if [ -e "$FAKE_DIR/check-fail-unnamed" ]; then
        echo "::failed=the stand-in refused without a reason"
        exit 1
    fi
    echo "::installed=$installed"
    echo "::version=$package"
    if [ -e "$FAKE_DIR/verified-by-next" ]; then
        echo "::key=$(printf '%s\n' $KEYS | sed -n 2p)"
    else
        echo "::key=$(printf '%s\n' $KEYS | sed -n 1p)"
    fi
    echo "::check=ok"
    exit 0
fi
if [ "$ROLLBACK" = 1 ] && [ "$CONFIG_ONLY" = 1 ]; then
    if [ -e "$FAKE_DIR/config-rollback-fail" ]; then
        echo "::failed=the stand-in could not restore .env"
        exit 1
    fi
    echo "::step=restore-env"
    cp "backups/$LABEL/.env" .env
    echo "::restored=$installed"
    echo "::step=recreate"
    for service in web celery celery-beat; do
        printf 'restored-%s' "$service" > "$FAKE_DIR/container-$service"
    done
    echo "::step=health"
    echo "::health=ok"
    echo "::done"
    exit 0
fi
if [ "$ROLLBACK" = 1 ]; then
    if [ "$CODE_ONLY" = 1 ] && [ -e "$FAKE_DIR/decline-code-only" ]; then
        echo "::refused=code_only"
        echo "::failed=migrations were applied since the snapshot (stand-in)"
        exit 1
    fi
    echo "::step=stop"
    if [ "$CODE_ONLY" != 1 ]; then
        echo "::step=restore-db"
        if [ -e "$FAKE_DIR/rollback-fail" ]; then
            echo "::failed=the stand-in could not restore"
            exit 1
        fi
    fi
    echo "::step=restore-code"
    echo "::step=build"
    echo "::restored=$installed"
    echo "::step=recreate"
    echo "::step=health"
    echo "::health=ok"
    printf '%s' "$installed" > "$FAKE_DIR/running-version"
    echo "::done"
    exit 0
fi
if [ -n "$LABEL" ]; then
    if [ -e "$FAKE_DIR/snapshot-fail" ]; then
        echo "::failed=the stand-in could not snapshot"
        exit 1
    fi
    [ ! -e "$FAKE_DIR/slow-snapshot" ] || sleep "$(cat "$FAKE_DIR/slow-seconds" 2>/dev/null || echo 3)"
    case "$LABEL" in
        post-update) stamp=20260920-120000 ;;
        pre-rollback) stamp=20260920-130000 ;;
        *) stamp="$(cat "$FAKE_DIR/snapshot-stamp" 2>/dev/null || echo 20260920-140000)" ;;
    esac
    mkdir -p "backups/$LABEL-$stamp"
    cp .env "backups/$LABEL-$stamp/.env"
    echo "::step=snapshot"
    echo "::snapshot=./backups/$LABEL-$stamp"
    echo "::done"
    exit 0
fi
echo "::step=check"
echo "::step=snapshot"
echo "::step=acquire"
if [ -e "$FAKE_DIR/fail-before" ]; then
    echo "::failed=the stand-in failed before the snapshot"
    exit 1
fi
echo "::step=backup"
mkdir -p "backups/pre-update-20260920-100000"
echo "::snapshot=./backups/pre-update-20260920-100000"
echo "::step=build"
if [ -e "$FAKE_DIR/fail-after" ]; then
    echo "::failed=the stand-in failed after the snapshot"
    exit 1
fi
if [ -e "$FAKE_DIR/chatty" ]; then
    i=0
    while [ $i -lt 400 ]; do
        echo "build output line $i padding padding padding padding padding padding padding"
        i=$((i + 1))
    done
fi
echo "::step=migrate"
if [ -e "$FAKE_DIR/long-crash" ]; then
    i=0
    while [ "$i" -lt 14 ]; do
        printf '%0900d\n' 0
        i=$((i + 1))
    done
    echo "the line that says why"
    exit 1
fi
if [ -e "$FAKE_DIR/crash-migrate" ]; then
    printf '\033[1;34m==> Applying database migrations\033[0m\n'
    echo "CommandError: Conflicting migrations detected; multiple leaf nodes in the migration graph"
    echo "(0002_maintenancejob_migrations_applied, 0002_new in maintenance)."
    exit 1
fi
if [ -e "$FAKE_DIR/no-migrations" ]; then
    echo "::migrations=none"
else
    echo "::migrations=applied"
fi
echo "::step=recreate"
echo "::step=health"
echo "::health=ok"
printf '%s' "$package" > "$FAKE_DIR/running-version"
echo "::done"
exit 0
"""

# The web container's answers to the agent's status queries: the readiness
# code from $FAKE_DIR/http-code, the version from /running-version, and no
# answer at all while $FAKE_DIR/web-down exists. `ps -q SERVICE` answers the
# container id in $FAKE_DIR/container-SERVICE, and a --force-recreate gives each
# service it names a new one, except the service $FAKE_DIR/recreate-skips names,
# and fails outright while $FAKE_DIR/recreate-fail exists.
DOCKER_STUB = r"""
case "$*" in
    *"--version"*) echo "Docker version 25.0.0, build abc" ;;
    *"exec -T web python -c"*)
        while [ $# -gt 0 ] && [ "$1" != "-c" ]; do shift; done
        shift 2
        [ ! -e "$FAKE_DIR/web-down" ] || exit 1
        for query in "$@"; do
            case "$query" in
                ready) printf 'ready=%s\n' "$(cat "$FAKE_DIR/http-code")" ;;
                version) printf 'version=%s\n' "$(cat "$FAKE_DIR/running-version")" ;;
            esac
        done
        ;;
    *"inspect active"*) cat "$FAKE_DIR/inspect-active" 2>/dev/null || echo "{}" ;;
    *" ps -q "*)
        for service in "$@"; do :; done
        cat "$FAKE_DIR/container-$service" 2>/dev/null || true
        ;;
    *"--force-recreate"*)
        [ ! -e "$FAKE_DIR/recreate-fail" ] || exit 1
        while [ $# -gt 0 ] && [ "$1" != "--force-recreate" ]; do shift; done
        shift
        for service in "$@"; do
            [ "$service" != "$(cat "$FAKE_DIR/recreate-skips" 2>/dev/null)" ] || continue
            printf 'new-%s' "$service" > "$FAKE_DIR/container-$service"
        done
        ;;
esac
"""

# The uptime monitor; unreachable while $FAKE_DIR/monitor-down exists.
CURL_STUB = '[ ! -e "$FAKE_DIR/monitor-down" ] || exit 7'
AGENT_VERSION = re.search(r"^AGENT_VERSION=(\d+)$", AGENT.read_text(), re.MULTILINE).group(1)
# Behind the harness stub the real tool must be named absolutely, or the stub finds itself.
REAL_SHA256SUM = 'if [ -x /usr/bin/sha256sum ]; then exec /usr/bin/sha256sum "$@"; fi\nexec /usr/bin/shasum -a 256 "$@"'


@dataclass
class Staged:
    """A staged deployment plus the agent's own directories."""

    root: Path
    config_dir: Path
    lib_dir: Path
    state_dir: Path
    fake_dir: Path
    boot_id: Path
    fakebin: FakeBin

    @property
    def spool(self) -> Path:
        return self.root / "update"

    @property
    def jobs(self) -> Path:
        return self.spool / "jobs"

    @property
    def packages(self) -> Path:
        return self.spool / "packages"

    def status(self, job_id: str) -> dict:
        """The status as the platform sees it: the copy published into the spool."""
        return json.loads((self.jobs / f"{job_id}.status.json").read_text())

    def state_status(self, job_id: str) -> dict:
        """The agent's status of record."""
        return json.loads((self.state_dir / "jobs" / f"{job_id}.status.json").read_text())

    def log(self, job_id: str) -> str:
        path = self.jobs / f"{job_id}.log"
        return path.read_text() if path.exists() else ""

    def flag(self) -> dict | None:
        path = self.spool / "maintenance.json"
        return json.loads(path.read_text()) if path.exists() else None

    def heartbeat(self) -> dict | None:
        path = self.spool / "agent.json"
        return json.loads(path.read_text()) if path.exists() else None

    @property
    def state_jobs(self) -> Path:
        return self.state_dir / "jobs"

    @property
    def active_lock(self) -> Path:
        return self.state_dir / "active.lock"

    def put_status(self, job_id: str, status: dict, *, log: str | None = None) -> None:
        """Stand in for an earlier tick: the status of record, as the agent keeps it, and its claim of the request."""
        self.state_jobs.mkdir(parents=True, exist_ok=True)
        (self.state_jobs / f"{job_id}.status.json").write_text(json.dumps(status))
        request = self.jobs / f"{job_id}.json"
        if request.exists():
            (self.state_jobs / f"{job_id}.request.json").write_text(request.read_text())
            request.rename(self.jobs / f"{job_id}.claimed.json")
        if log is not None:
            (self.state_jobs / f"{job_id}.log").write_text(log)

    def put_lock(self, job_id: str, *, pid: int = 4000000, boot: str = "boot-gone") -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.active_lock.write_text(json.dumps({"protocol": 1, "pid": pid, "boot_id": boot, "job_id": job_id}))

    def update_sh_calls(self) -> list[str]:
        path = self.fake_dir / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def job_calls(self) -> list[str]:
        """The update.sh calls made for a job, without the daily snapshot prune the agent runs between jobs."""
        return [call for call in self.update_sh_calls() if not call.endswith("--prune-snapshots")]

    def mark(self, name: str) -> None:
        (self.fake_dir / name).write_text("")

    def config(self, **values) -> None:
        current = {}
        for line in (self.config_dir / "config").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                current[key] = value.strip('"')
        current.update({k: str(v) for k, v in values.items()})
        (self.config_dir / "config").write_text("".join(f'{k}="{v}"\n' for k, v in current.items()))


def _stage(tmp_path, fakebin, *, enabled=True, installed="0.1.0", package="0.2.0", **config) -> Staged:
    root = tmp_path / "deploy"
    (root / "update" / "jobs").mkdir(parents=True)
    (root / "update" / "packages").mkdir()
    (root / "epicurrents").mkdir()
    (root / "docker-compose.yml").write_text("services: {}\n")
    (root / "docker-compose.prod.yml").write_text("services: {}\n")
    (root / ".env").write_text("HOST_PORT=8001\n")
    (root / "epicurrents" / "version.py").write_text(f'__version__ = "{installed}"\n')

    config_dir = tmp_path / "etc"
    config_dir.mkdir()
    (config_dir / "release.pub").write_text(
        "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAtest\n-----END PUBLIC KEY-----\n"
    )
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    shutil.copy(AGENT, lib_dir / "epicurrents-updater.sh")
    (lib_dir / "update.sh").write_text(FAKE_UPDATE_SH)
    (lib_dir / "update.sh").chmod(0o755)
    state_dir = tmp_path / "state"
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    (fake_dir / "installed").write_text(installed)
    (fake_dir / "package").write_text(package)
    (fake_dir / "running-version").write_text(installed)
    (fake_dir / "http-code").write_text("200")
    for service in ("web", "celery", "celery-beat"):
        (fake_dir / f"container-{service}").write_text(f"old-{service}")
    boot_id = tmp_path / "boot_id"
    boot_id.write_text("boot-one\n")

    fakebin.stub("docker", body=DOCKER_STUB)
    fakebin.stub("curl", body=CURL_STUB)
    fakebin.stub("sha256sum", body=REAL_SHA256SUM)
    # The harness stubs cp to a no-op to protect the host during bootstrap; the
    # agent copies the package out of the spool, so it needs the real one.
    fakebin.stub("cp", body='exec /bin/cp "$@"')
    fakebin.stub("chmod", body='exec /bin/chmod "$@"')
    fakebin.stub("logger")

    staged = Staged(root, config_dir, lib_dir, state_dir, fake_dir, boot_id, fakebin)
    values = {
        "DEPLOY_ROOT": str(root),
        "ENABLED": "1" if enabled else "0",
        "ALLOW_CHECKOUT": "0",
        "MIN_FREE_BYTES": "1024",
        "HEALTH_TIMEOUT": "1",
        "DRAIN_TIMEOUT": "1",
        "VERIFY_WINDOW_MINUTES": "30",
    }
    values.update({k: str(v) for k, v in config.items()})
    (config_dir / "config").write_text("".join(f'{k}="{v}"\n' for k, v in values.items()))
    return staged


def _package(staged: Staged, content: bytes = b"not really a tarball", *, sha: str | None = None) -> str:
    digest = sha or hashlib.sha256(content).hexdigest()
    pkgdir = staged.packages / digest
    pkgdir.mkdir(parents=True)
    (pkgdir / "package.tar.gz").write_bytes(content)
    (pkgdir / "manifest.json").write_text(f'{{\n  "sha256": "{digest}"\n}}\n')
    (pkgdir / "manifest.sig").write_text("c2lnbmF0dXJl\n")
    return digest


def _request(staged: Staged, sha: str, *, job_id=None, operation="platform.update", protocol=1, window=None, args=None):
    job_id = job_id or str(uuid.uuid4())
    body = {
        "protocol": protocol,
        "job_id": job_id,
        "operation": operation,
        "requested_by_id": 1,
        "requested_at": "2026-09-20T10:00:00Z",
        "args": args if args is not None else {"package_sha256": sha},
    }
    if window is not None:
        body["args"]["verify_window_minutes"] = window
    (staged.jobs / f"{job_id}.json").write_text(json.dumps(body))
    return job_id


def _environment(staged: Staged, **env) -> dict[str, str]:
    return {
        "PATH": f"{staged.fakebin.path}:{system_path(staged.fakebin.path, staged.fakebin.removed)}",
        "HOME": str(staged.root.parent),
        "LC_ALL": "C",
        "FAKE_DIR": str(staged.fake_dir),
        "EPICURRENTS_UPDATER_CONFIG_DIR": str(staged.config_dir),
        "EPICURRENTS_UPDATER_LIB_DIR": str(staged.lib_dir),
        "EPICURRENTS_UPDATER_STATE_DIR": str(staged.state_dir),
        "EPICURRENTS_UPDATER_LOCK_FILE": str(staged.root.parent / "run.lock"),
        "EPICURRENTS_UPDATER_BOOT_ID_FILE": str(staged.boot_id),
        "EPICURRENTS_UPDATER_POLL_SECONDS": "0",
        "EPICURRENTS_UPDATER_PROC_LOCKS": str(staged.fake_dir / "proc-locks"),
        **env,
    }


def _run(staged: Staged, **env) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(staged.lib_dir / "epicurrents-updater.sh")],
        check=False,
        cwd=str(staged.root.parent),
        env=_environment(staged, **env),
        capture_output=True,
        text=True,
    )


def _to_window(staged: Staged) -> str:
    """Stage a package and a request and run one tick: the job reaches its window."""
    sha = _package(staged)
    job_id = _request(staged, sha)
    result = _run(staged)
    assert result.returncode == 0, result.stderr
    assert staged.status(job_id)["state"] == "awaiting_verification", staged.log(job_id)
    return job_id


STATUS_FIELDS = {
    "protocol",
    "job_id",
    "operation",
    "state",
    "reason",
    "step",
    "updated_at",
    "started_at",
    "finished_at",
    "verify_deadline",
    "snapshot",
    "post_snapshot",
    "migrations_applied",
    "agent_version",
    "installed_version_before",
    "target_version",
    "running_version",
    "retries",
    "failure",
}


class TestHeartbeatAndConfig:
    def test_no_config_does_nothing_and_exits_zero(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.config_dir / "config").unlink()
        result = _run(staged)
        assert result.returncode == 0
        assert staged.heartbeat() is None
        assert not fakebin.has_call("docker")

    def test_a_disabled_agent_reports_itself_and_refuses_requests(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, enabled=False)
        sha = _package(staged)
        job_id = _request(staged, sha)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        beat = staged.heartbeat()
        assert beat["protocol"] == 1 and beat["enabled"] is False and beat["version"] == AGENT_VERSION
        assert beat["runtime"] == "docker" and beat["last_run"].endswith("Z")
        assert beat["capabilities"] == ["platform.update", "platform.backup", "platform.rollback"]
        assert beat["self_update"] is False and beat["snapshots"] == []
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "refused_disabled"
        assert staged.update_sh_calls() == []
        assert staged.flag() is None

    def test_an_enabled_agent_reports_the_updater_script_version_it_carries(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.lib_dir / "update.sh").write_text(
            "#!/bin/sh\nUPDATER_SCRIPT_VERSION=7\n" + FAKE_UPDATE_SH[len("#!/bin/sh\n") :]
        )
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.heartbeat()["enabled"] is True
        assert staged.heartbeat()["updater_script"] == "7"

    def test_a_missing_runtime_is_reported_in_the_heartbeat_and_fails_the_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        fakebin.remove("docker")
        fakebin.remove("podman")
        result = _run(staged)
        assert result.returncode != 0
        assert staged.heartbeat()["runtime"] is None
        assert "no container runtime" in result.stderr

    def test_a_podman_host_drives_podman_compose(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        fakebin.remove("docker")
        fakebin.stub("podman", body=DOCKER_STUB.replace("Docker version 25.0.0, build abc", "podman version 5.8.2"))
        _to_window(staged)
        assert staged.heartbeat()["runtime"] == "podman"
        assert fakebin.has_call("podman compose -f docker-compose.yml -f docker-compose.prod.yml stop celery-beat")

    def test_the_proxy_overlay_is_added_when_env_names_a_domain(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / ".env").write_text("HOST_PORT=8001\nPROXY_DOMAIN=example.test\n")
        _to_window(staged)
        assert fakebin.has_call("-f docker-compose.proxy.yml stop celery-beat")


class TestAcceptance:
    def test_a_good_request_is_applied_to_its_verification_window(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        sha = _package(staged)
        job_id = _request(staged, sha, window=45)
        result = _run(staged)
        assert result.returncode == 0, result.stderr

        status = staged.status(job_id)
        assert set(status) == STATUS_FIELDS
        assert status["state"] == "awaiting_verification" and status["reason"] == ""
        assert status["installed_version_before"] == "0.1.0" and status["target_version"] == "0.2.0"
        assert status["running_version"] == "0.2.0"
        assert status["snapshot"] == "pre-update-20260920-100000"
        assert status["started_at"].endswith("Z") and status["finished_at"] is None
        assert status["verify_deadline"].endswith("Z") and status["agent_version"] == AGENT_VERSION
        assert status["operation"] == "platform.update" and status["migrations_applied"] is True

        calls = staged.update_sh_calls()
        assert len(calls) == 2
        check, update = calls
        assert check.startswith(f"--root {staged.root} --check-archive {staged.state_dir}/work/{job_id}/package.tar.gz")
        assert "--require-signature" in check and f"--release-key {staged.config_dir}/release.pub" in check
        assert "--require-newer" in check
        assert update.startswith(f"--root {staged.root} --archive {staged.state_dir}/work/{job_id}/package.tar.gz")
        for flag in ("--require-signature", "--require-newer", "--skip-beat", "--keep-lock", "--yes"):
            assert flag in update, update

        flag = staged.flag()
        assert flag["phase"] == "verifying" and flag["job_id"] == job_id
        assert flag["expected_until"] == status["verify_deadline"] and flag["protocol"] == 1
        assert not staged.active_lock.exists(), "the active-run lock outlives the run"
        log = staged.log(job_id)
        assert "::snapshot=" in log and "awaiting verification" in log

    def test_the_window_defaults_to_the_config_and_is_clamped(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, VERIFY_WINDOW_MINUTES=10)
        sha = _package(staged)
        job_id = _request(staged, sha, window=99999)
        _run(staged)
        deadline = staged.status(job_id)["verify_deadline"]
        # 1440 minutes: the deadline lies a day out, not 99999 minutes.
        from datetime import datetime, timedelta, timezone

        parsed = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        assert timedelta(hours=23) < parsed - datetime.now(timezone.utc) <= timedelta(hours=24)

    def test_beat_is_stopped_and_the_worker_drained_before_the_update(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _to_window(staged)
        calls = fakebin.calls()
        stop = next(i for i, c in enumerate(calls) if "stop celery-beat" in c)
        drain = next(i for i, c in enumerate(calls) if "inspect active" in c)
        assert stop < drain
        # beat stays down through the window: no `up -d celery-beat` yet.
        assert not fakebin.has_call("up -d celery-beat")

    def test_a_busy_worker_is_waited_for_and_then_proceeded_past(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.fake_dir / "inspect-active").write_text('{"celery@host": [{"id": "t1"}]}')
        job_id = _to_window(staged)
        assert "still busy" in staged.log(job_id)

    def test_published_files_are_plain_readable_copies_of_the_state_of_record(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        for path in (
            staged.jobs / f"{job_id}.status.json",
            staged.spool / "agent.json",
            staged.spool / "maintenance.json",
        ):
            info = path.lstat()
            assert stat.S_ISREG(info.st_mode) and info.st_mode & 0o777 == 0o644, path
        assert staged.status(job_id) == json.loads((staged.state_jobs / f"{job_id}.status.json").read_text())
        assert not [p.name for p in staged.jobs.iterdir() if p.name.endswith(".tmp")]
        assert not [p.name for p in staged.spool.iterdir() if p.name.endswith(".tmp")]
        assert (staged.jobs / f"{job_id}.claimed.json").exists() and not (staged.jobs / f"{job_id}.json").exists()

    def test_the_agents_update_sh_is_refreshed_from_a_package_that_applied(self, fakebin, tmp_path):
        import tarfile

        staged = _stage(tmp_path, fakebin)
        tree = tmp_path / "pkg" / "epicurrents-0.2.0"
        tree.mkdir(parents=True)
        (tree / "update.sh").write_text("#!/usr/bin/env bash\nUPDATER_SCRIPT_VERSION=3\necho from-the-package\n")
        archive = tmp_path / "pkg.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(tree, arcname="epicurrents-0.2.0")
        sha = _package(staged, archive.read_bytes())
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert "from-the-package" in (staged.lib_dir / "update.sh").read_text()
        assert os.access(staged.lib_dir / "update.sh", os.X_OK)

    def test_a_package_without_an_update_sh_leaves_the_agents_copy(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        assert (staged.lib_dir / "update.sh").read_text() == FAKE_UPDATE_SH
        assert "keeps its copy" in staged.log(job_id)

    def test_a_second_request_waits_while_a_job_is_in_flight(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        first = _to_window(staged)
        second = _request(staged, _package(staged, b"another package"))
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert not (staged.jobs / f"{second}.status.json").exists()
        assert staged.status(first)["state"] == "awaiting_verification"
        assert len(staged.update_sh_calls()) == 2

    def test_a_request_whose_body_names_another_job_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        sha = _package(staged)
        job_id = _request(staged, sha)
        body = json.loads((staged.jobs / f"{job_id}.json").read_text())
        body["job_id"] = str(uuid.uuid4())
        (staged.jobs / f"{job_id}.json").write_text(json.dumps(body))
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_request"
        assert staged.update_sh_calls() == []


class TestRefusals:
    """Every refusal is a failed status naming the reason, with nothing else touched."""

    def _refused(self, staged: Staged, job_id: str, reason: str) -> None:
        status = staged.status(job_id)
        assert status["state"] == "failed", staged.log(job_id)
        assert status["reason"] == f"refused_{reason}"
        assert status["finished_at"] is not None and status["started_at"] is None
        assert staged.flag() is None
        assert not staged.active_lock.exists()
        assert not any("--archive" in c for c in staged.update_sh_calls()), "the update ran"
        assert not (staged.state_dir / "work" / job_id).exists(), "the work copy was left behind"
        assert not staged.fakebin.has_call("stop celery-beat")

    def test_protocol(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged), protocol=2)
        _run(staged)
        self._refused(staged, job_id, "protocol")

    def test_operation(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged), operation="platform.reboot")
        _run(staged)
        self._refused(staged, job_id, "operation")

    def test_a_request_with_a_command_in_its_arguments_is_still_only_a_hash(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, "", args={"command": "rm -rf /", "package_sha256": "nope"})
        _run(staged)
        self._refused(staged, job_id, "hash")

    def test_a_hash_that_names_no_package(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, "a" * 64)
        _run(staged)
        self._refused(staged, job_id, "hash")
        assert "no uploaded package" in staged.log(job_id)

    def test_a_package_whose_bytes_do_not_match_the_request(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        sha = _package(staged, b"these bytes", sha="b" * 64)
        job_id = _request(staged, sha)
        _run(staged)
        self._refused(staged, job_id, "hash")
        assert "sha256 is" in staged.log(job_id)

    def test_a_git_checkout(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / ".git").mkdir()
        job_id = _request(staged, _package(staged))
        _run(staged)
        self._refused(staged, job_id, "checkout")

    def test_a_git_checkout_when_allowed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, ALLOW_CHECKOUT=1)
        (staged.root / ".git").mkdir()
        job_id = _request(staged, _package(staged))
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_too_little_disk(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, MIN_FREE_BYTES=10**18)
        job_id = _request(staged, _package(staged))
        _run(staged)
        self._refused(staged, job_id, "disk")

    @pytest.mark.parametrize(
        "token", ["signature", "hash", "manifest", "updater_too_old", "incompatible", "version_not_newer"]
    )
    def test_what_update_sh_refuses_by_name(self, fakebin, tmp_path, token):
        staged = _stage(tmp_path, fakebin)
        staged.mark(f"refuse-{token}")
        job_id = _request(staged, _package(staged))
        _run(staged)
        self._refused(staged, job_id, token)
        assert "refused by the stand-in" in staged.log(job_id) or "stand-in" in staged.log(job_id)

    def test_an_unnamed_refusal_by_update_sh(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("check-fail-unnamed")
        job_id = _request(staged, _package(staged))
        _run(staged)
        self._refused(staged, job_id, "check")


class TestTheWindow:
    def test_a_verify_marker_settles_the_job_and_lifts_the_lock(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text('{"protocol": 1, "at": "2026-09-20T10:30:00Z", "by_user_id": 1}')
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "succeeded" and status["finished_at"] is not None
        assert status["snapshot"] == "pre-update-20260920-100000", "the snapshot survives for a late rollback"
        assert staged.flag() is None
        assert fakebin.has_call("up -d celery-beat")
        assert not (staged.state_dir / "work" / job_id).exists()
        assert len(staged.update_sh_calls()) == 2

    def test_a_rollback_marker_rolls_back_with_a_post_update_snapshot_first(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.rollback").write_text(
            '{"protocol": 1, "at": "2026-09-20T10:30:00Z", "by_user_id": 1}'
        )
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "requested"
        assert status["post_snapshot"] == "post-update-20260920-120000"
        assert status["running_version"] == "0.1.0"
        calls = staged.update_sh_calls()[2:]
        assert calls[0].startswith(f"--root {staged.root} --snapshot post-update")
        assert "--keep-lock" in calls[0]
        assert calls[1].startswith(f"--root {staged.root} --rollback --snapshot pre-update-20260920-100000")
        assert "--yes" in calls[1] and "--skip-beat" in calls[1] and "--keep-lock" in calls[1]
        assert staged.flag() is None
        assert fakebin.has_call("up -d celery-beat")
        assert not (staged.jobs / f"{job_id}.rollback").exists()

    def test_the_flag_reads_rolling_back_while_it_happens(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        staged.mark("rollback-fail")
        _run(staged)
        assert staged.status(job_id)["state"] == "rollback_failed"
        assert staged.flag()["phase"] == "rolling_back" and staged.flag()["job_id"] == job_id

    def test_a_closed_window_rolls_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        status = staged.status(job_id)
        status["verify_deadline"] = "2020-01-01T00:00:00Z"
        staged.put_status(job_id, status)
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert staged.status(job_id)["reason"] == "deadline"

    def test_an_open_window_is_left_alone(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        before = staged.status(job_id)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.status(job_id) == before
        assert len(staged.update_sh_calls()) == 2

    def test_a_confirmation_beats_a_rollback_marker_written_after_it(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text('{"protocol": 1, "by_user_id": 1}')
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert staged.status(job_id)["reason"] == "late"

    def test_a_late_rollback_needs_its_snapshot(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        shutil.rmtree(staged.root / "backups")
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        assert not (staged.jobs / f"{job_id}.rollback").exists()
        assert "no longer exists" in staged.log(job_id)
        assert len(staged.update_sh_calls()) == 2

    def test_post_update_snapshots_are_pruned_to_the_newest_two(self, fakebin, tmp_path):
        # update.sh prunes only its own pre-update-* snapshots; the named ones
        # it takes for the agent would otherwise pile up a dump per rollback.
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        backups = staged.root / "backups"
        for stamp in ("20260901-000000", "20260902-000000", "20260903-000000"):
            (backups / f"post-update-{stamp}").mkdir(parents=True)
        (backups / "pre-update-20260101-000000").mkdir()
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        kept = sorted(p.name for p in backups.iterdir())
        assert kept == [
            "post-update-20260903-000000",
            "post-update-20260920-120000",
            "pre-update-20260101-000000",
            "pre-update-20260920-100000",
        ], kept

    def test_a_failed_post_update_snapshot_refuses_to_roll_over_window_data(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        staged.mark("snapshot-fail")
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "rollback_failed"
        assert staged.status(job_id)["reason"] == "requested"
        assert not any("--rollback" in c for c in staged.update_sh_calls())


class TestFailedUpdates:
    def test_a_failure_before_the_snapshot_changes_nothing(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("fail-before")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "update_failed_before_snapshot"
        assert status["snapshot"] == "" and status["step"] == "acquire"
        assert staged.flag() is None
        assert fakebin.has_call("up -d celery-beat")
        assert not staged.active_lock.exists()
        assert not any("--rollback" in c for c in staged.update_sh_calls())

    def test_a_failure_after_the_snapshot_rolls_back_without_a_post_snapshot_requirement(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("fail-after")
        staged.mark("snapshot-fail")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "update_failed"
        assert status["post_snapshot"] == ""
        assert any(
            c.startswith(f"--root {staged.root} --rollback --snapshot pre-update-") for c in staged.update_sh_calls()
        )
        assert staged.flag() is None

    def test_a_crash_without_a_message_reports_the_step_and_its_last_output(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("crash-migrate")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "update_failed"
        failure = status["failure"]
        assert failure.startswith("update.sh failed at step migrate")
        assert "Conflicting migrations detected" in failure and "0002_new in maintenance" in failure
        assert "==> Applying database migrations" in failure and "\x1b" not in failure and "[0m" not in failure
        # What the rollback printed afterwards is not the failure.
        assert "restore-code" not in failure and "::" not in failure

    def test_no_copy_of_the_output_is_left_in_the_work_directory(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("crash-migrate")
        job_id = _request(staged, _package(staged))
        _run(staged)
        assert staged.status(job_id)["failure"]
        assert sorted(p.name for p in (staged.state_dir / "work").glob(".facts.*")) == []

    def test_a_report_over_its_bound_keeps_the_newest_lines(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("long-crash")
        job_id = _request(staged, _package(staged))
        _run(staged)
        failure = staged.status(job_id)["failure"]
        assert len(failure) <= 8000
        assert failure.endswith("the line that says why")
        # The cut falls between lines, never inside one.
        assert all(len(line) in (0, 900) for line in failure.splitlines()[:-1])

    def test_a_named_failure_leads_the_report(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("fail-after")
        job_id = _request(staged, _package(staged))
        _run(staged)
        failure = staged.status(job_id)["failure"]
        assert failure.splitlines()[:2] == [
            "update.sh failed at step build",
            "the stand-in failed after the snapshot",
        ]

    def test_a_failed_rollback_adds_its_own_report(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("fail-after")
        staged.mark("rollback-fail")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rollback_failed"
        failure = status["failure"]
        assert failure.index("update.sh failed at step build") < failure.index(
            "update.sh --rollback failed at step restore-db"
        )
        assert "the stand-in could not restore" in failure

    def test_a_job_that_succeeds_or_is_refused_reports_no_failure(self, fakebin, tmp_path):
        staged = _stage(tmp_path / "applied", fakebin)
        job_id = _to_window(staged)
        assert staged.status(job_id)["failure"] is None
        staged = _stage(tmp_path / "refused", fakebin)
        staged.mark("refuse-signature")
        refused = _request(staged, _package(staged))
        _run(staged)
        assert staged.status(refused)["reason"] == "refused_signature"
        assert staged.status(refused)["failure"] is None

    def test_a_gate_failure_after_a_clean_exit_rolls_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.fake_dir / "http-code").write_text("503")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rollback_failed" or status["state"] == "rolled_back"
        assert status["reason"] == "health_failed"
        assert "did not answer 200" in staged.log(job_id)

    def test_a_version_mismatch_after_a_clean_exit_rolls_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        # The stand-in writes the package version as the running one; pin the
        # container's answer to the old version instead.
        fakebin.stub("docker", body=DOCKER_STUB.replace('cat "$FAKE_DIR/running-version"', "echo 0.1.0"))
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["reason"] == "health_failed"
        assert "serving version 0.1.0, expected 0.2.0" in staged.log(job_id)

    def test_a_failed_rollback_leaves_the_flag_and_names_the_need_for_a_shell(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("fail-after")
        staged.mark("rollback-fail")
        job_id = _request(staged, _package(staged))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rollback_failed" and status["reason"] == "update_failed"
        assert staged.flag()["phase"] == "rolling_back"
        assert not staged.active_lock.exists()
        assert not fakebin.has_call("up -d celery-beat")
        assert "needs a shell" in staged.log(job_id)

    def test_the_log_is_head_capped(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("chatty")
        job_id = _request(staged, _package(staged))
        _run(staged, EPICURRENTS_UPDATER_LOG_CAP="4000")
        log = staged.log(job_id)
        assert "log truncated at 4000 bytes" in log
        assert len(log.encode()) < 6000
        assert staged.status(job_id)["state"] == "awaiting_verification", "the cap must not stop the :: parsing"


class TestJobsAnEarlierAgentStarted:
    """Agent 2 and earlier left every request unclaimed, its status beside it in the spool."""

    def _earlier(self, staged: Staged, state: str, *, operation="platform.update", snapshot="") -> str:
        job_id = _request(staged, _package(staged, f"package for {state}".encode()), operation=operation)
        earlier = {"job_id": job_id, "operation": operation, "state": state, "agent_version": "2", "snapshot": snapshot}
        (staged.jobs / f"{job_id}.status.json").write_text(json.dumps(earlier))
        return job_id

    def _earlier_flag(self, staged: Staged, job_id: str) -> None:
        flag = {"protocol": 1, "phase": "verifying", "job_id": job_id, "since": "2026-11-02T05:49:15Z"}
        (staged.spool / "maintenance.json").write_text(json.dumps(flag))

    def test_a_job_in_its_window_is_closed_without_running_and_its_flag_lifted(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, installed="0.2.0")
        job_id = self._earlier(staged, "awaiting_verification", snapshot="pre-update-20261102-054919")
        (staged.jobs / f"{job_id}.log").write_text("::step=recreate\n::health=ok\n")
        self._earlier_flag(staged, job_id)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.update_sh_calls() == []
        assert not (staged.jobs / f"{job_id}.json").exists()
        assert (staged.jobs / f"{job_id}.claimed.json").exists()
        status = staged.state_status(job_id)
        assert status["state"] == "failed" and status["reason"] == "handover"
        assert staged.status(job_id)["reason"] == "handover"
        assert "version 2" in staged.log(job_id) and "pre-update-20261102-054919" in staged.log(job_id)
        assert staged.log(job_id).startswith("::step=recreate\n::health=ok\n")
        assert staged.flag() is None

    def test_a_finished_job_is_retired_and_its_status_left_as_the_earlier_agent_wrote_it(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        old_rollback = self._earlier(staged, "succeeded", operation="platform.rollback")
        old_update = self._earlier(staged, "rolled_back")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.update_sh_calls() == []
        for job_id, state in ((old_rollback, "succeeded"), (old_update, "rolled_back")):
            assert not (staged.jobs / f"{job_id}.json").exists()
            assert staged.status(job_id)["state"] == state and staged.status(job_id)["agent_version"] == "2"
            assert not (staged.state_jobs / f"{job_id}.status.json").exists()

    def test_a_new_request_behind_retired_ones_runs_in_the_same_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        self._earlier(staged, "succeeded")
        newer = _request(staged, _package(staged, b"the new package"))
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.status(newer)["state"] == "awaiting_verification", staged.log(newer)

    def test_a_flag_naming_another_job_is_left(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._earlier(staged, "running")
        self._earlier_flag(staged, str(uuid.uuid4()))
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.state_status(job_id)["reason"] == "handover"
        assert staged.flag() is not None


class TestStaleLock:
    def _stale(self, staged: Staged, job_id: str, *, boot="boot-gone") -> None:
        staged.put_lock(job_id, boot=boot)

    def _in_state(self, staged: Staged, state: str, *, snapshot: str = "", log: str = "") -> str:
        job_id = str(uuid.uuid4())
        _request(staged, _package(staged), job_id=job_id)
        status = {
            "protocol": 1,
            "job_id": job_id,
            "state": state,
            "reason": "",
            "step": "build",
            "updated_at": "2026-09-20T10:05:00Z",
            "started_at": "2026-09-20T10:01:00Z",
            "finished_at": None,
            "verify_deadline": None,
            "snapshot": snapshot,
            "post_snapshot": "",
            "agent_version": "1",
            "installed_version_before": "0.1.0",
            "target_version": "0.2.0",
            "running_version": "",
            "retries": 0,
        }
        staged.put_status(job_id, status, log=log)
        return job_id

    def test_a_running_job_with_a_snapshot_is_rolled_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / "backups" / "pre-update-20260920-100000").mkdir(parents=True)
        job_id = self._in_state(staged, "running", snapshot="pre-update-20260920-100000")
        self._stale(staged, job_id)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "stale"
        assert status["snapshot"] == "pre-update-20260920-100000"
        assert not staged.active_lock.exists()

    def test_a_running_job_without_a_snapshot_is_failed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._in_state(staged, "running", log="::step=snapshot\n")
        self._stale(staged, job_id)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "stale"
        assert not any("--rollback" in c for c in staged.update_sh_calls())
        assert staged.flag() is None and not staged.active_lock.exists()

    def test_an_interrupted_rollback_is_retried_once(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / "backups" / "pre-update-20260920-100000").mkdir(parents=True)
        job_id = self._in_state(staged, "rolling_back", snapshot="pre-update-20260920-100000")
        status = staged.state_status(job_id)
        status["reason"] = "deadline"
        staged.put_status(job_id, status)
        self._stale(staged, job_id)
        _run(staged)
        after = staged.status(job_id)
        assert after["state"] == "rolled_back" and after["reason"] == "deadline" and after["retries"] == 1

    def test_a_twice_interrupted_rollback_needs_a_shell(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._in_state(staged, "rolling_back", snapshot="pre-update-20260920-100000")
        status = staged.state_status(job_id)
        status["retries"] = 1
        staged.put_status(job_id, status)
        self._stale(staged, job_id)
        _run(staged)
        assert staged.status(job_id)["state"] == "rollback_failed"
        assert staged.update_sh_calls() == []

    def test_a_live_lock_from_this_boot_is_respected(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._in_state(staged, "running")
        staged.put_lock(job_id, pid=os.getpid(), boot="boot-one")
        result = _run(staged)
        assert result.returncode == 0
        assert staged.state_status(job_id)["state"] == "running"
        assert staged.active_lock.exists()

    def test_a_lock_naming_no_job_is_removed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.put_lock("nope")
        _run(staged)
        assert not staged.active_lock.exists()

    def test_a_run_that_died_right_after_its_claim_fails_the_job(self, fakebin, tmp_path):
        # The lock is taken before the claim, so the next tick finds a lock for
        # a job with no status of record and settles it rather than leaving a
        # claimed request nobody owns.
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged))
        (staged.jobs / f"{job_id}.json").rename(staged.jobs / f"{job_id}.claimed.json")
        staged.put_lock(job_id)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "stale"
        assert not staged.active_lock.exists()
        assert staged.update_sh_calls() == []


def _fail_writes(staged: Staged, needle: str) -> None:
    """Make every JSON write carrying ``needle`` fail, as a full disk fails it; the rest go through."""
    staged.fakebin.stub(
        "python3",
        body=f'for a in "$@"; do case "$a" in *{needle}*) exit 1 ;; esac; done\nexec {shutil.which("python3")} "$@"',
    )


def _heal_writes(staged: Staged) -> None:
    staged.fakebin.stub("python3", body=f'exec {shutil.which("python3")} "$@"')


class TestAStatusThatCouldNotBeWritten:
    """The active lock is what the next tick recovers from, so it outlives every
    status that replaces it: a write that fails, or a run killed on the way to
    it, leaves the lock, and the job is picked up again. Released first, the
    lock left a job in flight with nothing looking at it, for good.
    """

    def test_an_update_that_could_not_record_its_window_is_rolled_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged))
        _fail_writes(staged, "state=awaiting_verification")
        _run(staged)
        assert staged.state_status(job_id)["state"] == "running"
        assert staged.active_lock.exists(), "the lock was released before the status that replaces it"
        _heal_writes(staged)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "stale"
        assert staged.flag() is None and not staged.active_lock.exists()
        # Nothing is left in flight, so the next request is taken.
        second = _request(staged, _package(staged, b"another"))
        _run(staged)
        assert (staged.state_jobs / f"{second}.status.json").exists()

    def test_a_settings_change_that_could_not_record_its_window_is_taken_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST_PASSWORD": "a-new-password"})
        _fail_writes(staged, "state=awaiting_verification")
        _run(staged)
        assert staged.active_lock.exists()
        _heal_writes(staged)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "stale"
        assert "a-new-password" not in _env(staged)
        assert _deltas(staged, job_id) == [], "the values outlived the job"
        assert staged.flag() is None and not staged.active_lock.exists()

    def test_a_refusal_that_could_not_be_recorded_is_made_again(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, enabled=False)
        job_id = _request(staged, _package(staged))
        _fail_writes(staged, "state=failed")
        _run(staged)
        assert staged.state_status(job_id)["state"] == "requested"
        assert staged.active_lock.exists()
        _heal_writes(staged)
        _run(staged)
        assert staged.status(job_id)["state"] == "failed"
        assert not staged.active_lock.exists()

    def test_a_late_rollback_that_could_not_start_keeps_its_marker(self, fakebin, tmp_path):
        # The marker is the request. Consumed before the rollback was on
        # record, with the flag already up, a failure there left a confirmed
        # job, a locked platform, and nothing that would ever lift the flag.
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text("{}")
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        (staged.jobs / f"{job_id}.rollback").write_text("{}")
        _fail_writes(staged, "state=rolling_back")
        _run(staged)
        assert staged.state_status(job_id)["state"] == "succeeded"
        assert (staged.jobs / f"{job_id}.rollback").exists(), "the request to roll back was consumed"
        assert staged.flag() is None, "the flag went up for a rollback that never started"
        _heal_writes(staged)
        _run(staged)
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert staged.flag() is None and not staged.active_lock.exists()

    def test_a_failed_write_during_recovery_leaves_the_record_readable(self, fakebin, tmp_path):
        # Recovery runs with errexit off, where a failed write used to go on to
        # rename its empty temporary file over the status of record.
        staged = _stage(tmp_path, fakebin)
        (staged.root / "backups" / "pre-update-20260920-100000").mkdir(parents=True)
        job_id = TestStaleLock()._in_state(staged, "running", snapshot="pre-update-20260920-100000")
        staged.put_lock(job_id)
        _fail_writes(staged, "state=rolled_back")
        _run(staged)
        record = staged.state_status(job_id)
        assert record["state"] == "rolling_back"
        assert staged.active_lock.exists()
        assert not list(staged.state_jobs.glob(".*")), "a temporary file was left behind"
        _heal_writes(staged)
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert not staged.active_lock.exists()


def _tarball(tmp_path, files: dict[str, str], *, top="epicurrents-0.2.0") -> bytes:
    """A real gzipped tarball of ``files`` (path → content) under one top directory."""
    import tarfile

    tree = tmp_path / "pkg-src" / top
    if tree.exists():
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    for rel, content in files.items():
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    archive = tmp_path / "pkg-src" / "pkg.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(tree, arcname=top)
    return archive.read_bytes()


def _snapshot(staged: Staged, name: str, *, manifest: str = "", code: bool = True) -> None:
    """A restorable snapshot directory under the staged deployment's backups/."""
    path = staged.root / "backups" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "db.sql.gz").write_bytes(b"x")
    (path / ".env").write_text("HOST_PORT=8001\n")
    if code:
        (path / "code.tar.gz").write_bytes(b"x")
    if manifest:
        (path / "MANIFEST").write_text(manifest)


class TestCodeOnlyRollback:
    """An update that applied no migration is rolled back with --code-only,
    which keeps the database and everything written since; update.sh may
    still decline, and then the database is restored after all.
    """

    def test_an_update_that_applied_nothing_keeps_the_database_on_rollback(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("no-migrations")
        job_id = _to_window(staged)
        assert staged.status(job_id)["migrations_applied"] is False
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "requested"
        restore = [c for c in staged.update_sh_calls() if "--rollback" in c]
        assert len(restore) == 1 and "--code-only" in restore[0], restore
        assert "keeping the database" in staged.log(job_id)
        assert status["post_snapshot"] == "post-update-20260920-120000", "the safety snapshot is still taken"

    def test_a_declined_code_only_restores_the_database_after_all(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("no-migrations")
        staged.mark("decline-code-only")
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        restore = [c for c in staged.update_sh_calls() if "--rollback" in c]
        assert len(restore) == 2 and "--code-only" in restore[0] and "--code-only" not in restore[1], restore
        assert "declined to keep the database" in staged.log(job_id)

    def test_a_late_rollback_never_falls_back_to_the_database(self, fakebin, tmp_path):
        # One superuser asked for it because it would keep the database; a restore takes two.
        staged = _stage(tmp_path, fakebin)
        staged.mark("no-migrations")
        staged.mark("decline-code-only")
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        status = staged.status(job_id)
        assert (status["state"], status["reason"]) == ("succeeded", "refused_code_only")
        restore = [c for c in staged.update_sh_calls() if "--rollback" in c]
        assert len(restore) == 1 and "--code-only" in restore[0], restore
        assert staged.flag() is None and not staged.active_lock.exists()
        assert not (staged.jobs / f"{job_id}.rollback").exists()

    def test_an_update_that_migrated_restores_the_database(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        assert staged.status(job_id)["migrations_applied"] is True
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert not any("--code-only" in c for c in staged.update_sh_calls())

    def test_an_update_sh_too_old_for_code_only_never_gets_the_flag(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("no-migrations")
        (staged.lib_dir / "update.sh").write_text(
            "#!/bin/sh\nUPDATER_SCRIPT_VERSION=2\n" + FAKE_UPDATE_SH[len("#!/bin/sh\n") :]
        )
        job_id = _to_window(staged)
        (staged.jobs / f"{job_id}.rollback").write_text('{"protocol": 1, "by_user_id": 1}')
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back"
        assert not any("--code-only" in c for c in staged.update_sh_calls())


class TestBackups:
    """platform.backup takes a snapshot without a flag, a stop or a drain."""

    def _backup(self, staged: Staged) -> str:
        job_id = str(uuid.uuid4())
        body = {
            "protocol": 1,
            "job_id": job_id,
            "operation": "platform.backup",
            "requested_by_id": 1,
            "requested_at": "2026-09-20T10:00:00Z",
            "args": {},
        }
        (staged.jobs / f"{job_id}.json").write_text(json.dumps(body))
        return job_id

    def test_a_backup_snapshots_and_touches_nothing_else(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._backup(staged)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "succeeded" and status["operation"] == "platform.backup"
        assert status["snapshot"] == "backup-20260920-140000" and status["installed_version_before"] == "0.1.0"
        assert staged.update_sh_calls() == [f"--root {staged.root} --snapshot backup"]
        assert staged.flag() is None
        assert not fakebin.has_call("stop celery-beat") and not fakebin.has_call("inspect active")
        assert not staged.active_lock.exists()
        assert (staged.root / "backups" / "backup-20260920-140000").is_dir()

    def test_the_heartbeat_stays_fresh_while_a_long_backup_runs(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("slow-snapshot")
        job_id = self._backup(staged)
        result = _run(staged, EPICURRENTS_UPDATER_HEARTBEAT_SECONDS="1")
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "succeeded"
        # A heartbeat written once per tick would carry the tick's start, which
        # precedes the job's; the platform would call the agent stale mid-job.
        assert staged.heartbeat()["last_run"] > status["started_at"]
        assert staged.heartbeat()["version"] == AGENT_VERSION

    def test_the_heartbeat_keeper_does_not_outlive_the_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("slow-snapshot")
        self._backup(staged)
        result = _run(staged, EPICURRENTS_UPDATER_HEARTBEAT_SECONDS="1")
        assert result.returncode == 0, result.stderr
        beat = staged.spool / "agent.json"
        written = beat.stat().st_mtime_ns
        time.sleep(2.5)
        assert beat.stat().st_mtime_ns == written
        assert staged.state_dir.joinpath("agent.json").stat().st_mtime_ns <= written

    def test_the_heartbeat_stops_when_the_agent_is_killed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("slow-snapshot")
        self._backup(staged)
        environment = _environment(staged, EPICURRENTS_UPDATER_HEARTBEAT_SECONDS="1")
        agent = subprocess.Popen(
            ["bash", str(staged.lib_dir / "epicurrents-updater.sh")],
            cwd=str(staged.root.parent),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(1.5)
            agent.kill()
            agent.wait()
            time.sleep(2.5)
            written = (staged.spool / "agent.json").stat().st_mtime_ns
            time.sleep(2)
            assert (staged.spool / "agent.json").stat().st_mtime_ns == written
        finally:
            if agent.poll() is None:
                agent.kill()

    def test_a_run_past_its_ceiling_is_stopped_and_fails_the_job(self, fakebin, tmp_path):
        # A stand-in for a timeout that stopped the run it was given at its ceiling.
        fakebin.stub("timeout", body="sleep 1\nexit 124")
        staged = _stage(tmp_path, fakebin)
        job_id = self._backup(staged)
        result = _run(staged, EPICURRENTS_UPDATER_RUN_TIMEOUT="1", EPICURRENTS_UPDATER_RUN_KILL_SECONDS="3")
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("timeout -k 3 1 ")
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "snapshot_failed"
        assert "the run was stopped after 1 seconds without ending" in status["failure"]
        assert "stopped after 1 seconds" in staged.log(job_id)
        assert not (staged.state_dir / "run-deadline").exists()

    def test_a_run_that_fails_early_with_the_same_status_is_not_called_stopped(self, fakebin, tmp_path):
        # update.sh can end on 124 itself, from a bounded command of its own.
        fakebin.stub("timeout", body="exit 124")
        staged = _stage(tmp_path, fakebin)
        job_id = self._backup(staged)
        _run(staged, EPICURRENTS_UPDATER_RUN_TIMEOUT="600")
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "snapshot_failed"
        assert "stopped after" not in status["failure"] and "stopped after" not in staged.log(job_id)

    def test_no_ceiling_is_set_when_it_is_zero(self, fakebin, tmp_path):
        fakebin.stub("timeout", body="exit 124")
        staged = _stage(tmp_path, fakebin)
        job_id = self._backup(staged)
        _run(staged, EPICURRENTS_UPDATER_RUN_TIMEOUT="0")
        assert staged.status(job_id)["state"] == "succeeded"

    def test_the_heartbeat_stops_for_a_run_that_outlives_its_ceiling(self, fakebin, tmp_path):
        # A run that cannot be stopped: the stand-in for timeout lets it go on.
        fakebin.stub("timeout", body='[ "$1" = -k ] && shift 2\nshift\nexec "$@"')
        staged = _stage(tmp_path, fakebin)
        staged.mark("slow-snapshot")
        (staged.fake_dir / "slow-seconds").write_text("5")
        job_id = self._backup(staged)
        environment = _environment(
            staged,
            EPICURRENTS_UPDATER_HEARTBEAT_SECONDS="1",
            EPICURRENTS_UPDATER_RUN_TIMEOUT="1",
            EPICURRENTS_UPDATER_RUN_KILL_SECONDS="0",
        )
        beat = staged.spool / "agent.json"
        launched = time.monotonic()
        agent = subprocess.Popen(
            ["bash", str(staged.lib_dir / "epicurrents-updater.sh")],
            cwd=str(staged.root.parent),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # The run takes five seconds and its ceiling passes after one. A keeper
        # that went on would write between the third second and the fifth.
        writes: dict[int, float] = {}
        try:
            while agent.poll() is None:
                if beat.exists():
                    writes.setdefault(beat.stat().st_mtime_ns, time.monotonic() - launched)
                time.sleep(0.05)
        finally:
            if agent.poll() is None:
                agent.kill()
        assert agent.returncode == 0
        assert staged.status(job_id)["state"] == "succeeded"
        assert [seen for seen in writes.values() if 2.5 < seen < 5.0] == []

    def test_an_interval_that_is_no_number_falls_back_to_the_default(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("slow-snapshot")
        job_id = self._backup(staged)
        result = _run(staged, EPICURRENTS_UPDATER_HEARTBEAT_SECONDS="0", EPICURRENTS_UPDATER_RUN_TIMEOUT="soon")
        assert result.returncode == 0, result.stderr
        assert "is not a positive number of seconds; using 30" in result.stderr
        assert "is not a number of seconds; using 21600" in result.stderr
        assert staged.status(job_id)["state"] == "succeeded"

    def test_a_failed_snapshot_fails_the_job(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("snapshot-fail")
        job_id = self._backup(staged)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "snapshot_failed"
        assert not staged.active_lock.exists()

    def test_backups_are_pruned_to_the_newest_three(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        for stamp in ("20260901-000000", "20260902-000000", "20260903-000000"):
            (staged.root / "backups" / f"backup-{stamp}").mkdir(parents=True)
        (staged.root / "backups" / "pre-update-20260101-000000").mkdir()
        job_id = self._backup(staged)
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        kept = sorted(p.name for p in (staged.root / "backups").iterdir())
        assert kept == [
            "backup-20260902-000000",
            "backup-20260903-000000",
            "backup-20260920-140000",
            "pre-update-20260101-000000",
        ], kept

    def test_too_little_disk_refuses_a_backup(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, MIN_FREE_BYTES=10**18)
        job_id = self._backup(staged)
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_disk"
        assert staged.update_sh_calls() == []

    def test_a_stale_backup_is_failed_and_the_lock_removed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._backup(staged)
        status = {
            "protocol": 1,
            "job_id": job_id,
            "operation": "platform.backup",
            "state": "running",
            "reason": "",
            "step": "snapshot",
            "updated_at": "2026-09-20T10:05:00Z",
            "retries": 0,
        }
        staged.put_status(job_id, status)
        staged.put_lock(job_id)
        _run(staged)
        after = staged.status(job_id)
        assert after["state"] == "failed" and after["reason"] == "stale"
        assert not staged.active_lock.exists()


class TestStandaloneRollback:
    """platform.rollback restores a snapshot the request names, behind a
    safety snapshot, with the database unless the request keeps it.
    """

    def _rollback(self, staged: Staged, snapshot: str, *, restore_database=None) -> str:
        job_id = str(uuid.uuid4())
        args: dict = {"snapshot": snapshot}
        if restore_database is not None:
            args["restore_database"] = restore_database
        body = {
            "protocol": 1,
            "job_id": job_id,
            "operation": "platform.rollback",
            "requested_by_id": 1,
            "requested_at": "2026-09-20T10:00:00Z",
            "args": args,
        }
        (staged.jobs / f"{job_id}.json").write_text(json.dumps(body))
        return job_id

    def test_restores_the_named_snapshot_behind_a_safety_snapshot(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "backup-20260901-000000")
        job_id = self._rollback(staged, "backup-20260901-000000")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "succeeded" and status["operation"] == "platform.rollback"
        assert status["snapshot"] == "backup-20260901-000000"
        assert status["post_snapshot"] == "pre-rollback-20260920-130000"
        assert status["running_version"] == "0.1.0"
        calls = staged.update_sh_calls()
        assert calls[0].startswith(f"--root {staged.root} --snapshot pre-rollback") and "--keep-lock" in calls[0]
        assert calls[1].startswith(f"--root {staged.root} --rollback --snapshot backup-20260901-000000")
        assert "--yes" in calls[1] and "--skip-beat" in calls[1] and "--keep-lock" in calls[1]
        assert "--code-only" not in calls[1]
        assert staged.flag() is None
        assert fakebin.has_call("stop celery-beat") and fakebin.has_call("up -d celery-beat")
        assert not staged.active_lock.exists()

    def test_a_young_safety_snapshot_outlives_the_newest_two(self, fakebin, tmp_path):
        # They hold the audit trail the restore replaced; a few rollbacks in a row must not rotate it out.
        from datetime import UTC, datetime, timedelta

        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "backup-20260901-000000")
        now = datetime.now(UTC)
        ages = {days: f"pre-rollback-{now - timedelta(days=days):%Y%m%d-%H%M%S}" for days in (1, 2, 13, 20)}
        for name in ages.values():
            _snapshot(staged, name)
        job_id = self._rollback(staged, "backup-20260901-000000")
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        left = {path.name for path in (staged.root / "backups").glob("pre-rollback-*")}
        assert {ages[1], ages[2], ages[13]} <= left and ages[20] not in left

    @pytest.mark.parametrize("broken", ["python3", "rm"])
    def test_a_failed_prune_does_not_leave_the_rollback_unfinished(self, fakebin, tmp_path, broken):
        # The prune runs between the restore and the lifting of the flag.
        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "backup-20260901-000000")
        for day in (1, 2, 3):
            _snapshot(staged, f"pre-rollback-2026080{day}-000000")
        match = "*timedelta*days=*" if broken == "python3" else "*backups/pre-rollback-*"
        # The stub directory leads PATH, so the rest of PATH finds the real one.
        fakebin.stub(broken, f'case "$*" in {match}) exit 1 ;; esac\nPATH="${{PATH#*:}}"\nexec {broken} "$@"')
        job_id = self._rollback(staged, "backup-20260901-000000")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.status(job_id)["state"] == "succeeded"
        assert staged.flag() is None and not staged.active_lock.exists()
        assert ("none was pruned" if broken == "python3" else "could not remove") in staged.log(job_id)
        assert (staged.root / "backups" / "pre-rollback-20260801-000000").exists()

    def test_keeps_the_database_when_asked(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "pre-update-20260901-000000")
        job_id = self._rollback(staged, "pre-update-20260901-000000", restore_database=False)
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        restore = [c for c in staged.update_sh_calls() if "--rollback" in c]
        assert len(restore) == 1 and "--code-only" in restore[0]
        assert "the database is kept" in staged.log(job_id)

    def test_a_declined_code_only_fails_the_job_and_changes_nothing(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("decline-code-only")
        _snapshot(staged, "pre-update-20260901-000000")
        job_id = self._rollback(staged, "pre-update-20260901-000000", restore_database=False)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "refused_code_only"
        restore = [c for c in staged.update_sh_calls() if "--rollback" in c]
        assert len(restore) == 1, "no second, database-restoring attempt without being asked"
        assert staged.flag() is None and fakebin.has_call("up -d celery-beat")
        assert not staged.active_lock.exists()

    def test_a_snapshot_without_code_cannot_keep_the_database(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "backup-20260901-000000", code=False)
        job_id = self._rollback(staged, "backup-20260901-000000", restore_database=False)
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_snapshot"
        assert staged.update_sh_calls() == []

    def test_an_unknown_or_malformed_snapshot_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._rollback(staged, "backup-20260901-000000")
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_snapshot"
        job_id = self._rollback(staged, "../../etc/passwd")
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_snapshot"
        assert staged.update_sh_calls() == []

    def test_a_failed_safety_snapshot_stops_before_the_restore(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("snapshot-fail")
        _snapshot(staged, "backup-20260901-000000")
        job_id = self._rollback(staged, "backup-20260901-000000")
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "snapshot_failed"
        assert not any("--rollback" in c for c in staged.update_sh_calls())
        assert staged.flag() is None and fakebin.has_call("up -d celery-beat")

    def test_a_failed_restore_needs_a_shell(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.mark("rollback-fail")
        _snapshot(staged, "backup-20260901-000000")
        job_id = self._rollback(staged, "backup-20260901-000000")
        _run(staged)
        assert staged.status(job_id)["state"] == "rollback_failed"
        assert staged.flag()["phase"] == "rolling_back"

    def test_a_stale_rollback_is_retried_once_with_its_request(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _snapshot(staged, "backup-20260901-000000")
        job_id = self._rollback(staged, "backup-20260901-000000", restore_database=False)
        status = {
            "protocol": 1,
            "job_id": job_id,
            "operation": "platform.rollback",
            "state": "running",
            "reason": "",
            "step": "restore-code",
            "updated_at": "2026-09-20T10:05:00Z",
            "snapshot": "backup-20260901-000000",
            "post_snapshot": "pre-rollback-20260920-130000",
            "retries": 0,
        }
        (staged.root / "backups" / "pre-rollback-20260920-130000").mkdir(parents=True)
        staged.put_status(job_id, status)
        staged.put_lock(job_id)
        _run(staged)
        after = staged.status(job_id)
        assert after["state"] == "succeeded" and after["retries"] == 1
        calls = staged.update_sh_calls()
        assert len(calls) == 1 and "--rollback" in calls[0] and "--code-only" in calls[0], calls
        assert "keeping the safety snapshot already taken" in staged.log(job_id)
        staged.put_status(job_id, {**status, "retries": 1})
        staged.put_lock(job_id)
        _run(staged)
        assert staged.status(job_id)["state"] == "rollback_failed"


class TestVersionFloor:
    """A rollback does not reopen the way to an old release (review finding 3b-06).

    ``--require-newer`` compares with the installed version, which a rollback lowers, so any signed package between the
    snapshot and the release that ran would install.
    """

    def _install(self, staged: Staged, version: str) -> None:
        """Stand in for what puts a release in place: the agent, a rollback or a shell."""
        (staged.root / "epicurrents" / "version.py").write_text(f'__version__ = "{version}"\n')
        (staged.fake_dir / "installed").write_text(version)
        (staged.fake_dir / "running-version").write_text(version)

    def _floor(self, staged: Staged) -> str:
        path = staged.state_dir / "version-floor"
        return path.read_text().strip() if path.exists() else ""

    def _ask(self, staged: Staged, version: str) -> dict:
        (staged.fake_dir / "package").write_text(version)
        job_id = _request(staged, _package(staged, version.encode()))
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        return {**staged.status(job_id), "log": staged.log(job_id)}

    def _rolled_back(self, tmp_path, fakebin) -> Staged:
        """A deployment that ran 0.10.0 and was rolled back to 0.2.0."""
        staged = _stage(tmp_path, fakebin, installed="0.10.0")
        _run(staged)
        self._install(staged, "0.2.0")
        _run(staged)
        assert self._floor(staged) == "0.10.0"
        return staged

    def test_a_release_older_than_one_that_ran_is_refused(self, fakebin, tmp_path):
        staged = self._rolled_back(tmp_path, fakebin)
        status = self._ask(staged, "0.9.0")
        assert status["state"] == "failed" and status["reason"] == "refused_version_not_newer"
        assert "this deployment has run 0.10.0" in status["log"]
        assert not any("--archive" in call for call in staged.job_calls())
        assert staged.flag() is None

    @pytest.mark.parametrize("version", ["0.10.0", "0.10.1", "1.0.0"])
    def test_the_release_that_ran_and_later_ones_install(self, fakebin, tmp_path, version):
        staged = self._rolled_back(tmp_path, fakebin)
        assert self._ask(staged, version)["state"] == "awaiting_verification"

    def test_a_first_request_after_the_floor_is_introduced_installs(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, installed="0.2.0")
        assert self._ask(staged, "0.3.0")["state"] == "awaiting_verification"
        assert self._floor(staged) == "0.2.0"

    def test_a_release_nobody_confirmed_sets_no_floor(self, fakebin, tmp_path):
        # The release that replaces a rejected one may carry a lower number than it.
        staged = _stage(tmp_path, fakebin, installed="0.2.0")
        assert self._ask(staged, "0.4.0")["state"] == "awaiting_verification"
        self._install(staged, "0.4.0")
        _run(staged)
        assert self._floor(staged) == "0.2.0"

    def test_a_confirmed_release_is_the_floor_before_a_late_rollback(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, installed="0.2.0")
        job_id = self._ask(staged, "0.4.0")["job_id"]
        self._install(staged, "0.4.0")
        (staged.jobs / f"{job_id}.verify").write_text("")
        _run(staged)
        assert staged.status(job_id)["state"] == "succeeded"
        # What the stand-in for update.sh reports as restored.
        (staged.fake_dir / "installed").write_text("0.2.0")
        (staged.jobs / f"{job_id}.rollback").write_text("")
        _run(staged)
        assert staged.status(job_id)["state"] == "rolled_back", staged.log(job_id)
        assert self._floor(staged) == "0.4.0"

    def test_a_disabled_agent_still_records(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, enabled=False, installed="0.10.0")
        _run(staged)
        assert self._floor(staged) == "0.10.0"

    def test_nothing_is_recorded_while_update_sh_runs_from_a_shell(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, installed="0.10.0")
        lock = staged.root / "backups" / ".update.lock"
        lock.parent.mkdir(exist_ok=True)
        lock.write_text("")
        inode = lock.stat().st_ino
        (staged.fake_dir / "proc-locks").write_text(f"1: FLOCK  ADVISORY  WRITE 4242 08:01:{inode} 0 EOF\n")
        _run(staged)
        assert self._floor(staged) == ""

    def test_a_floor_that_is_no_version_refuses_and_is_left(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        staged.state_dir.mkdir(exist_ok=True)
        (staged.state_dir / "version-floor").write_text("latest\n")
        status = self._ask(staged, "0.2.0")
        assert status["reason"] == "refused_version_not_newer"
        assert self._floor(staged) == "latest"

    def test_deleting_the_file_lowers_the_floor(self, fakebin, tmp_path):
        staged = self._rolled_back(tmp_path, fakebin)
        (staged.state_dir / "version-floor").unlink()
        assert self._ask(staged, "0.9.0")["state"] == "awaiting_verification"


class TestKeyRotation:
    """A release may announce its successor key inside the signed manifest;
    the agent installs it beside the current key and promotes it the first
    time a package verifies with it.
    """

    SUCCESSOR = "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAnext\n-----END PUBLIC KEY-----\n"

    def _package_with_manifest(self, staged: Staged, extra: dict) -> str:
        content = b"a package announcing a successor"
        digest = hashlib.sha256(content).hexdigest()
        pkgdir = staged.packages / digest
        pkgdir.mkdir(parents=True)
        (pkgdir / "package.tar.gz").write_bytes(content)
        (pkgdir / "manifest.json").write_text(json.dumps({"sha256": digest, **extra}, indent=2))
        (pkgdir / "manifest.sig").write_text("c2lnbmF0dXJl\n")
        return digest

    def test_a_successor_in_the_manifest_is_installed_beside_the_current_key(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        fakebin.stub("openssl", exit_code=1)
        sha = self._package_with_manifest(staged, {"successor_key": self.SUCCESSOR, "successor_key_id": "abcd"})
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert (staged.config_dir / "release.pub.next").read_text() == self.SUCCESSOR
        assert (staged.config_dir / "release.pub.next").stat().st_mode & 0o777 == 0o600
        assert "successor release key installed" in staged.log(job_id)
        # The current key is what verified; it stays in force.
        assert "test" in (staged.config_dir / "release.pub").read_text()

    def test_both_keys_are_offered_to_update_sh_while_a_successor_is_installed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.config_dir / "release.pub.next").write_text(self.SUCCESSOR)
        _to_window(staged)
        for call in staged.update_sh_calls():
            assert (
                f"--release-key {staged.config_dir}/release.pub --release-key {staged.config_dir}/release.pub.next"
                in call
            )

    def test_a_package_the_successor_verifies_promotes_it(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        fakebin.stub("openssl", exit_code=1)
        (staged.config_dir / "release.pub.next").write_text(self.SUCCESSOR)
        staged.mark("verified-by-next")
        job_id = _to_window(staged)
        assert (staged.config_dir / "release.pub").read_text() == self.SUCCESSOR
        assert not (staged.config_dir / "release.pub.next").exists()
        assert "release key rotated" in staged.log(job_id)
        # The update itself is then verified against the promoted key alone.
        assert "release.pub.next" not in staged.update_sh_calls()[1]

    def test_a_successor_that_is_not_a_pem_key_is_ignored(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        sha = self._package_with_manifest(staged, {"successor_key": "not a key", "successor_key_id": "x"})
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert not (staged.config_dir / "release.pub.next").exists()
        assert "not a PEM public key" in staged.log(job_id)

    def test_the_heartbeat_reports_the_key_ids_the_host_can_read(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.config_dir / "release.pub.next").write_text(self.SUCCESSOR)
        # An openssl whose DER output is 44 bytes of zero: the id is then the
        # SHA-256 of 32 zero bytes, whatever key it was asked about.
        fakebin.stub(
            "openssl",
            body='out=""; while [ $# -gt 0 ]; do case "$1" in -out) out="$2"; shift 2 ;; *) shift ;; esac; done; '
            'head -c 44 /dev/zero > "$out"',
        )
        _run(staged)
        beat = staged.heartbeat()
        assert beat["key_id"] == "66687aadf862bd77" and beat["next_key_id"] == "66687aadf862bd77"

    def test_without_openssl_the_key_ids_are_null(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        fakebin.remove("openssl")
        _run(staged)
        beat = staged.heartbeat()
        assert beat["key_id"] is None and beat["next_key_id"] is None


class TestSelfUpdate:
    """With SELF_UPDATE=1 the agent replaces itself with a newer copy a
    verified package ships; off by default, and never a downgrade."""

    def _agent(self, version: str, *, body: str = 'echo "hello"\n') -> str:
        return f"#!/usr/bin/env bash\nAGENT_VERSION={version}\n{body}"

    def test_off_by_default_the_agent_keeps_itself(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        before = (staged.lib_dir / "epicurrents-updater.sh").read_text()
        sha = _package(staged, _tarball(tmp_path, {"updater/epicurrents-updater.sh": self._agent("99")}))
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert (staged.lib_dir / "epicurrents-updater.sh").read_text() == before

    def test_on_a_newer_agent_replaces_this_one_after_the_gate(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, SELF_UPDATE=1)
        before = (staged.lib_dir / "epicurrents-updater.sh").read_text()
        files = {"updater/epicurrents-updater.sh": self._agent("99"), "updater/README.md": "# new readme\n"}
        sha = _package(staged, _tarball(tmp_path, files))
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert (staged.lib_dir / "epicurrents-updater.sh").read_text() == self._agent("99")
        assert os.access(staged.lib_dir / "epicurrents-updater.sh", os.X_OK)
        assert (staged.lib_dir / "epicurrents-updater.sh.previous").read_text() == before
        assert (staged.lib_dir / "README.md").read_text() == "# new readme\n"
        assert "agent updated to version 99" in staged.log(job_id)
        assert staged.heartbeat()["self_update"] is True

    def test_an_older_or_equal_agent_is_kept(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, SELF_UPDATE=1)
        before = (staged.lib_dir / "epicurrents-updater.sh").read_text()
        sha = _package(staged, _tarball(tmp_path, {"updater/epicurrents-updater.sh": self._agent(AGENT_VERSION)}))
        job_id = _request(staged, sha)
        _run(staged)
        assert (staged.lib_dir / "epicurrents-updater.sh").read_text() == before
        assert f"this is {AGENT_VERSION}; this one stays" in staged.log(job_id)

    def test_an_agent_that_does_not_parse_is_kept(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, SELF_UPDATE=1)
        before = (staged.lib_dir / "epicurrents-updater.sh").read_text()
        broken = self._agent("99", body="if then fi\n")
        sha = _package(staged, _tarball(tmp_path, {"updater/epicurrents-updater.sh": broken}))
        job_id = _request(staged, sha)
        _run(staged)
        assert (staged.lib_dir / "epicurrents-updater.sh").read_text() == before
        assert "does not parse" in staged.log(job_id)


class TestHeartbeatSnapshots:
    def test_the_heartbeat_lists_restorable_snapshots_newest_first(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _snapshot(
            staged,
            "pre-update-20260901-100000",
            manifest="timestamp_utc=20260901-100000\nmode=archive\nversion=0.1.0\nmigrations=none\n",
        )
        _snapshot(staged, "backup-20260902-110000", manifest="mode=snapshot\nlabel=backup\nversion=0.1.1\n", code=False)
        (staged.root / "backups" / "pre-update-20260903-000000").mkdir()  # half-written: no dump
        (staged.root / "backups" / "notes.txt").write_text("")
        _run(staged)
        assert staged.heartbeat()["snapshots"] == [
            {
                "name": "backup-20260902-110000",
                "taken_at": "2026-09-02T11:00:00Z",
                "version": "0.1.1",
                "code": False,
                "migrations": None,
            },
            {
                "name": "pre-update-20260901-100000",
                "taken_at": "2026-09-01T10:00:00Z",
                "version": "0.1.0",
                "code": True,
                "migrations": "none",
            },
        ]


class TestInstaller:
    def _install(self, fakebin, tmp_path, *args, key=True, as_root=True, selinux=False):
        root = tmp_path / "deploy"
        (root / "updater").mkdir(parents=True, exist_ok=True)
        (root / "docker-compose.yml").write_text("services: {}\n")
        (root / "docker-compose.prod.yml").write_text("services: {}\n")
        (root / "update.sh").write_text("#!/usr/bin/env bash\nUPDATER_SCRIPT_VERSION=2\n")
        if key:
            (root / "RELEASE_KEY.pub").write_text(
                "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAtest\n-----END PUBLIC KEY-----\n"
            )
        for name in (
            "epicurrents-updater.sh",
            "install-updater.sh",
            "epicurrents-updater.service",
            "epicurrents-updater.timer",
            "epicurrents-updater.cil",
            "README.md",
        ):
            shutil.copy(SCRIPTS_DIR / "updater" / name, root / "updater" / name)
        # Decided by the test, never by the host running the suite.
        fakebin.stub("selinuxenabled", exit_code=0 if selinux else 1)
        if "semodule" not in fakebin.removed:
            fakebin.stub("semodule")
        if as_root:
            fakebin.stub("id", body='case "${1:-}" in -u) echo 0 ;; *) echo "uid=0(root)" ;; esac')
        else:
            fakebin.stub("id", body="echo 1000")
        # The real install, minus the ownership flags a non-root test cannot honour.
        fakebin.stub(
            "install",
            body=r"""
n=$#; i=0; skip=0
while [ $i -lt $n ]; do
    a="$1"; shift; i=$((i + 1))
    if [ $skip = 1 ]; then skip=0; continue; fi
    case "$a" in -o|-g) skip=1; continue ;; esac
    set -- "$@" "$a"
done
exec /usr/bin/install "$@"
""",
        )
        if "systemctl" not in fakebin.removed:
            fakebin.stub("systemctl")
        fakebin.stub("openssl", exit_code=1)
        fakebin.stub("rsync")
        etc = tmp_path / "etc"
        lib = tmp_path / "lib"
        state = tmp_path / "state"
        units = tmp_path / "units"
        units.mkdir(exist_ok=True)
        env = {
            "PATH": f"{fakebin.path}:{system_path(fakebin.path, fakebin.removed)}",
            "HOME": str(tmp_path),
            "LC_ALL": "C",
            "EPICURRENTS_UPDATER_CONFIG_DIR": str(etc),
            "EPICURRENTS_UPDATER_LIB_DIR": str(lib),
            "EPICURRENTS_UPDATER_STATE_DIR": str(state),
            "EPICURRENTS_UPDATER_UNIT_DIR": str(units),
        }
        result = subprocess.run(
            ["bash", str(root / "updater" / "install-updater.sh"), *args],
            check=False,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
        )
        return result, root, etc, lib, units

    def test_installs_everything_disabled_and_enables_the_timer(self, fakebin, tmp_path):
        result, root, etc, lib, units = self._install(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        config = (etc / "config").read_text()
        assert f'DEPLOY_ROOT="{root}"' in config and "ENABLED=0" in config and "ALLOW_CHECKOUT=0" in config
        assert (etc / "release.pub").read_text() == (root / "RELEASE_KEY.pub").read_text()
        assert (lib / "update.sh").read_text() == (root / "update.sh").read_text()
        assert os.access(lib / "epicurrents-updater.sh", os.X_OK)
        assert (units / "epicurrents-updater.service").is_file() and (units / "epicurrents-updater.timer").is_file()
        assert str(lib) in (units / "epicurrents-updater.service").read_text()
        assert fakebin.has_call("systemctl daemon-reload")
        assert fakebin.has_call("systemctl enable --now epicurrents-updater.timer")
        for sub in ("update", "update/packages", "update/jobs"):
            assert (root / sub).is_dir()
        assert "ENABLED=1 is" in result.stdout

    def test_selinux_enabled_installs_the_policy_module(self, fakebin, tmp_path):
        result, root, _, _, _ = self._install(fakebin, tmp_path, selinux=True)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"semodule -i {root}/updater/epicurrents-updater.cil")
        assert "policy module epicurrents-updater installed" in result.stdout

    def test_selinux_disabled_installs_no_module(self, fakebin, tmp_path):
        result, _, _, _, _ = self._install(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("semodule")

    def test_selinux_enabled_without_semodule_stops_before_the_timer(self, fakebin, tmp_path):
        fakebin.remove("semodule")
        result, _, _, _, _ = self._install(fakebin, tmp_path, selinux=True)
        assert result.returncode != 0 and "semodule is missing" in result.stderr
        assert not fakebin.has_call("systemctl enable")

    def test_the_policy_module_grants_rsync_the_deployment_tree_only(self):
        # The module widens one confined domain, and only towards the label the deployment carries. The home
        # directory a deployment is unpacked in is passed through and nothing more.
        rules = [
            line
            for line in (SCRIPTS_DIR / "updater" / "epicurrents-updater.cil").read_text().splitlines()
            if line.startswith("(")
        ]
        assert rules and all(rule.split()[1] == "rsync_t" for rule in rules)
        allowed = [rule for rule in rules if rule.startswith("(allow")]
        assert {rule.split()[2] for rule in allowed} == {"container_file_t", "self", "user_home_dir_t"}
        home = [rule for rule in allowed if rule.split()[2] == "user_home_dir_t"]
        assert home == ["(allow rsync_t user_home_dir_t (dir (getattr search)))"]

    def test_enable_and_allow_checkout_flags_edit_the_config(self, fakebin, tmp_path):
        result, _, etc, _, _ = self._install(fakebin, tmp_path, "--enable", "--allow-checkout")
        assert result.returncode == 0, result.stderr
        config = (etc / "config").read_text()
        assert "ENABLED=1" in config and "ALLOW_CHECKOUT=1" in config and "SELF_UPDATE=0" in config

    def test_self_update_is_off_unless_asked_for(self, fakebin, tmp_path):
        result, _, etc, _, _ = self._install(fakebin, tmp_path, "--self-update")
        assert result.returncode == 0, result.stderr
        assert "SELF_UPDATE=1" in (etc / "config").read_text()
        # A config from before the setting existed gains the line on a re-run with the flag.
        (etc / "config").write_text(
            "".join(
                line + "\n" for line in (etc / "config").read_text().splitlines() if not line.startswith("SELF_UPDATE")
            )
        )
        result, _, etc, _, _ = self._install(fakebin, tmp_path, "--self-update")
        assert result.returncode == 0, result.stderr
        assert (etc / "config").read_text().count("SELF_UPDATE=1") == 1

    def test_a_rerun_keeps_the_config(self, fakebin, tmp_path):
        result, root, etc, lib, units = self._install(fakebin, tmp_path, "--enable")
        assert result.returncode == 0, result.stderr
        (etc / "config").write_text((etc / "config").read_text() + "HEALTH_TIMEOUT=900\n")
        result = subprocess.run(
            ["bash", str(root / "updater" / "install-updater.sh")],
            check=False,
            cwd=str(root),
            capture_output=True,
            text=True,
            env={
                "PATH": f"{fakebin.path}:{system_path(fakebin.path, fakebin.removed)}",
                "HOME": str(tmp_path),
                "LC_ALL": "C",
                "EPICURRENTS_UPDATER_CONFIG_DIR": str(etc),
                "EPICURRENTS_UPDATER_LIB_DIR": str(lib),
                "EPICURRENTS_UPDATER_STATE_DIR": str(tmp_path / "state"),
                "EPICURRENTS_UPDATER_UNIT_DIR": str(units),
            },
        )
        assert result.returncode == 0, result.stderr
        assert "HEALTH_TIMEOUT=900" in (etc / "config").read_text() and "ENABLED=1" in (etc / "config").read_text()

    def test_refuses_without_root_a_key_or_systemd(self, fakebin, tmp_path):
        result, *_ = self._install(fakebin, tmp_path, key=False)
        assert result.returncode != 0 and "No release key" in result.stderr
        result, *_ = self._install(fakebin, tmp_path, as_root=False)
        assert result.returncode != 0 and "as root" in result.stderr
        fakebin.remove("systemctl")
        result, *_ = self._install(fakebin, tmp_path)
        assert result.returncode != 0 and "no systemd" in result.stderr


class TestOneWaySpool:
    """The web tier can write anything under update/, and the agent is root.
    Nothing it finds there may be followed, written through, or acted on as
    the agent's own record.
    """

    def test_a_symlink_at_a_published_name_is_replaced_not_followed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        victim = tmp_path / "victim"
        victim.write_text("precious\n")
        sha = _package(staged)
        job_id = _request(staged, sha)
        for name in (f"jobs/{job_id}.status.json", f"jobs/{job_id}.log", "agent.json", "maintenance.json"):
            (staged.spool / name).symlink_to(victim)
        _run(staged)
        assert victim.read_text() == "precious\n"
        assert not (staged.jobs / f"{job_id}.status.json").is_symlink()
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_a_symlinked_temporary_name_cannot_be_guessed_into(self, fakebin, tmp_path):
        # The old writer used <target>.tmp; a link planted there was followed.
        staged = _stage(tmp_path, fakebin, enabled=False)
        victim = tmp_path / "victim"
        victim.write_text("precious\n")
        (staged.spool / "agent.json.tmp").symlink_to(victim)
        _run(staged)
        assert victim.read_text() == "precious\n"
        assert staged.heartbeat()["enabled"] is False

    def test_a_jobs_directory_replaced_by_a_link_stops_the_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        shutil.rmtree(staged.jobs)
        staged.jobs.symlink_to(elsewhere)
        result = _run(staged)
        assert result.returncode != 0 and "cannot be used safely" in result.stderr
        assert list(elsewhere.iterdir()) == []

    def test_a_request_that_is_a_link_is_refused_unread(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        secret = tmp_path / "secret.json"
        body = {"protocol": 1, "job_id": "x", "operation": "platform.backup", "args": {}}
        secret.write_text(json.dumps(body))
        job_id = str(uuid.uuid4())
        (staged.jobs / f"{job_id}.json").symlink_to(secret)
        _run(staged)
        # A link is not a request: it is never listed, claimed or run.
        assert staged.update_sh_calls() == []
        assert not (staged.state_jobs / f"{job_id}.status.json").exists()

    def test_a_hard_linked_request_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged))
        os.link(staged.jobs / f"{job_id}.json", tmp_path / "second-link")
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_request"
        assert staged.update_sh_calls() == []

    def test_a_linked_package_file_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        content = b"not really a tarball"
        sha = _package(staged, content)
        real = tmp_path / "outside.tar.gz"
        real.write_bytes(content)
        (staged.packages / sha / "package.tar.gz").unlink()
        (staged.packages / sha / "package.tar.gz").symlink_to(real)
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_hash"
        assert "cannot be read safely" in staged.log(job_id)

    def test_a_status_file_the_agent_did_not_write_is_ignored(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / "backups" / "pre-update-20260920-100000").mkdir(parents=True)
        job_id = str(uuid.uuid4())
        forged = {
            "protocol": 1,
            "job_id": job_id,
            "operation": "platform.update",
            "state": "awaiting_verification",
            "verify_deadline": "2020-01-01T00:00:00Z",
            "snapshot": "pre-update-20260920-100000",
        }
        (staged.jobs / f"{job_id}.status.json").write_text(json.dumps(forged))
        (staged.jobs / f"{job_id}.rollback").write_text("{}")
        _run(staged)
        assert staged.update_sh_calls() == []
        assert not (staged.state_jobs / f"{job_id}.status.json").exists()

    def test_a_lock_file_in_the_spool_does_not_stall_the_agent(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.spool / "lock").write_text(json.dumps({"protocol": 1, "pid": 1, "boot_id": "boot-one", "job_id": "x"}))
        job_id = _request(staged, _package(staged))
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_a_snapshot_name_that_escapes_backups_is_never_used(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = str(uuid.uuid4())
        staged.put_status(
            job_id,
            {
                "protocol": 1,
                "job_id": job_id,
                "operation": "platform.update",
                "state": "running",
                "snapshot": "../../etc",
                "retries": 0,
            },
        )
        staged.put_lock(job_id)
        _run(staged)
        assert staged.status(job_id)["state"] == "failed" and staged.status(job_id)["reason"] == "stale"
        assert not any("--rollback" in c for c in staged.update_sh_calls())

    def test_a_rollback_request_naming_a_traversal_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, "", operation="platform.rollback", args={"snapshot": "../x-20260101-000000"})
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_snapshot"

    def test_markers_that_are_links_are_not_markers(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        target = tmp_path / "anything"
        target.write_text("{}")
        (staged.jobs / f"{job_id}.verify").symlink_to(target)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_markers_are_ignored_while_the_agent_is_disabled(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        staged.config(ENABLED=0)
        (staged.jobs / f"{job_id}.rollback").write_text("{}")
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_a_withdrawn_request_is_not_taken(self, fakebin, tmp_path):
        # The platform's cancel unlinks <id>.json; the agent's claim renames it.
        # Whichever goes first wins, and a claimed request is out of the
        # platform's reach.
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, _package(staged))
        (staged.jobs / f"{job_id}.json").unlink()
        _run(staged)
        assert not (staged.state_jobs / f"{job_id}.status.json").exists()
        assert staged.update_sh_calls() == []

    def test_control_characters_in_a_request_do_not_reach_the_log(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = _request(staged, "", operation="evil\n::snapshot=./backups/pre-update-20260920-100000\x1b[2J")
        _run(staged)
        log = staged.log(job_id)
        assert staged.status(job_id)["reason"] == "refused_operation"
        assert "\n::snapshot=" not in log and "\x1b" not in log

    def test_a_late_rollback_of_a_superseded_update_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        first = _to_window(staged)
        (staged.jobs / f"{first}.verify").write_text("{}")
        _run(staged)
        second = str(uuid.uuid4())
        staged.put_status(
            second,
            {
                "protocol": 1,
                "job_id": second,
                "operation": "platform.update",
                "state": "succeeded",
                "finished_at": "2999-01-01T00:00:00Z",
                "retries": 0,
            },
        )
        (staged.jobs / f"{first}.rollback").write_text("{}")
        _run(staged)
        assert staged.status(first)["state"] == "succeeded"
        assert "a later update, rollback or configuration change has settled" in staged.log(first)


def test_the_agent_and_installer_parse_and_carry_a_version():
    for script in (AGENT, INSTALLER):
        subprocess.run(["bash", "-n", str(script)], check=True)
    body = AGENT.read_text()
    assert "AGENT_VERSION=10" in body
    assert 'OPERATION_UPDATE="platform.update"' in body
    assert 'OPERATION_BACKUP="platform.backup"' in body and 'OPERATION_ROLLBACK="platform.rollback"' in body


class TestStatePrune:
    """The agent's own copies of a finished job's log and request go 90 days on; its status stays, without the
    failure report, which quotes the same output the log held."""

    def _finished(self, staged: Staged, *, days: int) -> str:
        job_id = str(uuid.uuid4())
        staged.put_status(
            job_id,
            {
                "job_id": job_id,
                "operation": "platform.update",
                "state": "rolled_back",
                "reason": "update_failed",
                "snapshot": "pre-update-20260920-100000",
                "failure": "update.sh failed at step migrate\n\nKey (email)=(someone@example.test) already exists.",
            },
            log="the job's output\n",
        )
        (staged.state_jobs / f"{job_id}.request.json").write_text("{}")
        stamp = time.time() - days * 86400
        for name in (f"{job_id}.log", f"{job_id}.request.json"):
            os.utime(staged.state_jobs / name, (stamp, stamp))
        return job_id

    def test_an_old_jobs_log_and_request_go_and_its_status_loses_the_report(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._finished(staged, days=91)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert not (staged.state_jobs / f"{job_id}.log").exists()
        assert not (staged.state_jobs / f"{job_id}.request.json").exists()
        status = staged.state_status(job_id)
        assert status["failure"] is None
        assert status["state"] == "rolled_back" and status["snapshot"] == "pre-update-20260920-100000"

    def test_a_recent_job_keeps_everything(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        job_id = self._finished(staged, days=10)
        _run(staged)
        assert (staged.state_jobs / f"{job_id}.log").exists()
        assert "someone@example.test" in staged.state_status(job_id)["failure"]


class TestSnapshotPrune:
    """Once a day, between jobs, the agent has update.sh apply the snapshot age limit, so a
    deployment that is not updated does not keep a snapshot past it."""

    def _prune_capable(self, staged, version=5):
        (staged.lib_dir / "update.sh").write_text(
            f"#!/bin/sh\nUPDATER_SCRIPT_VERSION={version}\n"
            + FAKE_UPDATE_SH[len("#!/bin/sh\nUPDATER_SCRIPT_VERSION=3\n") :]
        )

    def _prunes(self, staged):
        return [call for call in staged.update_sh_calls() if "--prune-snapshots" in call]

    def test_a_tick_prunes_once_a_day(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        self._prune_capable(staged)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert self._prunes(staged) == [f"--root {staged.root} --prune-snapshots"]
        assert "pruned snapshot pre-update-20200101-000000" in result.stderr
        _run(staged)
        assert len(self._prunes(staged)) == 1
        marker = staged.state_dir / "snapshots-pruned"
        day_ago = time.time() - 24 * 3600
        os.utime(marker, (day_ago, day_ago))
        _run(staged)
        assert len(self._prunes(staged)) == 2

    def test_an_older_update_sh_is_not_asked_to_prune(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        self._prune_capable(staged, version=4)
        _run(staged)
        assert self._prunes(staged) == []

    def test_a_failed_prune_is_logged_and_retried_on_the_next_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        self._prune_capable(staged)
        staged.mark("prune-fail")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert "the snapshot prune failed" in result.stderr
        assert not (staged.state_dir / "snapshots-pruned").exists()
        _run(staged)
        assert len(self._prunes(staged)) == 2


class TestUptimePing:
    """With UPTIME_PING_URL set the agent tells a Healthchecks-compatible
    monitor whether the platform answers ready, enabled or not; nothing is
    sent while planned work changes the stack."""

    URL = "https://hc.example.test/ping/0123"

    def _stage(self, tmp_path, fakebin, **config) -> Staged:
        values = {"UPTIME_PING_URL": self.URL, "UPTIME_PING_INTERVAL": 0, **config}
        return _stage(tmp_path, fakebin, **values)

    @staticmethod
    def _pings(fakebin) -> list[str]:
        return [line.split()[-1] for line in fakebin.calls() if line.startswith("curl ")]

    @staticmethod
    def _probes(fakebin) -> int:
        # The program text spans lines in the call log; its last line ends with the query names.
        return sum(1 for line in fakebin.calls() if line.endswith(" ready"))

    def test_off_without_a_url(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert self._pings(fakebin) == []
        assert not (staged.state_dir / "uptime-ping").exists()

    def test_a_ready_platform_is_reported_up(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert self._pings(fakebin) == [self.URL]
        assert (staged.state_dir / "uptime-ping").read_text().split()[1] == "ok"
        assert "the platform answers ready; reported to the uptime monitor" in result.stderr

    def test_a_disabled_agent_still_pings(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, enabled=False)
        _run(staged)
        assert self._pings(fakebin) == [self.URL]

    def test_a_platform_that_is_not_ready_is_reported_after_three_probes(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        (staged.fake_dir / "http-code").write_text("503")
        result = _run(staged)
        assert self._pings(fakebin) == [f"{self.URL}/fail"]
        assert self._probes(fakebin) == 3
        assert "does not answer ready (last answer: 503)" in result.stderr

    def test_a_web_container_that_does_not_answer_is_reported(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        staged.mark("web-down")
        result = _run(staged)
        assert self._pings(fakebin) == [f"{self.URL}/fail"]
        assert "(last answer: none)" in result.stderr

    def test_one_slow_probe_is_not_a_failure(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        # The first probe finds no container, the second an answer.
        fakebin.stub(
            "docker",
            body='if [ ! -e "$FAKE_DIR/probed" ]; then case "$*" in *"exec -T web"*) '
            ': > "$FAKE_DIR/probed"; exit 1 ;; esac; fi\n' + DOCKER_STUB,
        )
        _run(staged)
        assert self._pings(fakebin) == [self.URL]

    def test_a_trailing_slash_in_the_url_is_not_doubled(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_URL=self.URL + "/")
        (staged.fake_dir / "http-code").write_text("503")
        _run(staged)
        assert self._pings(fakebin) == [f"{self.URL}/fail"]

    def test_the_interval_holds_the_next_ping_back(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_INTERVAL=300)
        _run(staged)
        _run(staged)
        assert len(self._pings(fakebin)) == 1
        state = staged.state_dir / "uptime-ping"
        state.write_text(f"{int(time.time()) - 300} ok\n")
        _run(staged)
        assert len(self._pings(fakebin)) == 2

    def test_a_clock_that_stepped_back_does_not_hold_the_ping_back(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_INTERVAL=300)
        staged.state_dir.mkdir(parents=True, exist_ok=True)
        (staged.state_dir / "uptime-ping").write_text(f"{int(time.time()) + 3600} ok\n")
        _run(staged)
        assert self._pings(fakebin) == [self.URL]

    def test_a_change_is_logged_once(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        (staged.fake_dir / "http-code").write_text("503")
        _run(staged)
        result = _run(staged)
        assert len(self._pings(fakebin)) == 2
        assert "does not answer ready" not in result.stderr
        (staged.fake_dir / "http-code").write_text("200")
        result = _run(staged)
        assert "the platform answers ready" in result.stderr

    def test_an_unreachable_monitor_is_tried_again_on_the_next_tick(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_INTERVAL=300)
        staged.mark("monitor-down")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert "the uptime monitor could not be reached (curl exit 7, answer: none)" in result.stderr
        assert (staged.state_dir / "uptime-ping").read_text() == "0 unreachable\n"
        # Tried again on the next tick, and the journal is not told twice.
        result = _run(staged)
        assert len(self._pings(fakebin)) == 2
        assert "the uptime monitor could not be reached" not in result.stderr
        (staged.fake_dir / "monitor-down").unlink()
        result = _run(staged)
        assert len(self._pings(fakebin)) == 3
        assert (staged.state_dir / "uptime-ping").read_text().split()[1] == "ok"
        assert "the platform answers ready; reported to the uptime monitor" in result.stderr

    def test_an_unreachable_monitor_keeps_the_time_of_the_last_ping(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_INTERVAL=300)
        staged.state_dir.mkdir(parents=True, exist_ok=True)
        (staged.state_dir / "uptime-ping").write_text("1000 ok\n")
        staged.mark("monitor-down")
        _run(staged)
        assert (staged.state_dir / "uptime-ping").read_text() == "1000 unreachable\n"

    def test_a_state_that_cannot_be_written_does_not_stop_the_tick(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        staged.state_dir.mkdir(parents=True, exist_ok=True)
        (staged.state_dir / "uptime-ping").mkdir()
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert self._pings(fakebin) == [self.URL]

    def test_a_url_that_is_not_http_is_not_used(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin, UPTIME_PING_URL="file:///etc/shadow")
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert self._pings(fakebin) == []
        assert "UPTIME_PING_URL is not an http(s) URL" in result.stderr

    def test_nothing_is_sent_while_another_run_executes_a_job(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        staged.put_lock(str(uuid.uuid4()), pid=os.getpid(), boot="boot-one")
        _run(staged)
        assert self._pings(fakebin) == []

    def test_nothing_is_sent_while_an_update_from_a_shell_holds_its_lock(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        lock = staged.root / "backups" / ".update.lock"
        lock.parent.mkdir()
        lock.write_text("")
        inode = lock.stat().st_ino
        (staged.fake_dir / "proc-locks").write_text(f"1: FLOCK  ADVISORY  WRITE 4242 fd:00:{inode} 0 EOF\n")
        _run(staged)
        assert self._pings(fakebin) == []
        (staged.fake_dir / "proc-locks").write_text(f"1: FLOCK  ADVISORY  WRITE 4242 fd:00:{inode + 1} 0 EOF\n")
        _run(staged)
        assert self._pings(fakebin) == [self.URL]

    def test_the_verification_window_is_reported_up(self, fakebin, tmp_path):
        staged = self._stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        before = len(self._pings(fakebin))
        _run(staged)
        assert self._pings(fakebin)[before:] == [self.URL]


class TestStatusQueries:
    """The gate asks the web container, never a published port."""

    def test_the_gate_asks_inside_the_web_container(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        (staged.root / ".env").write_text("HOST_PORT=1\n")
        job_id = _to_window(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert not fakebin.has_call("curl")
        assert "readiness probe answered 200" in staged.log(job_id)

    def test_a_status_query_is_bounded_in_time(self, fakebin, tmp_path):
        # A stand-in for coreutils timeout, which the harness PATH lacks on macOS.
        fakebin.stub("timeout", body='[ "$1" = -k ] && shift 2\nshift\nexec "$@"')
        staged = _stage(tmp_path, fakebin, UPTIME_PING_URL="https://hc.example.test/ping/0123", UPTIME_PING_INTERVAL=0)
        result = _run(staged, EPICURRENTS_UPDATER_STATUS_TIMEOUT="7")
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("timeout -k 5 7 docker compose")
        assert "the platform answers ready" in result.stderr

    def test_the_status_program_answers_only_the_queries_it_knows(self, tmp_path):
        text = AGENT.read_text()
        program = text.split("read -r -d '' STATUS_PY <<'PY' || true\n", 1)[1].split("\nPY\n", 1)[0]
        (tmp_path / "epicurrents").mkdir()
        (tmp_path / "epicurrents" / "__init__.py").write_text("")
        (tmp_path / "epicurrents" / "version.py").write_text('__version__ = "1.2.3 "\n')
        result = subprocess.run(
            ["python3", "-c", program, "version", "unknown"],
            cwd=tmp_path,
            env={"PATH": os.environ["PATH"], "PYTHONPATH": str(tmp_path)},
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.splitlines() == ["version=1.2.3"]


# ── platform.configure ───────────────────────────────────────────────────────

#: A list of configurable settings as a package ships it: one of every kind,
#: keys the agent never writes whatever the list says (a credential, a login
#: and a mail setting), and a kind from a later agent.
KEYS_LIST = {
    "protocol": 1,
    "version": "0.1.0",
    "keys": {
        "RELAY_HOST": {"kind": "hostname", "secret": False},
        "RELAY_PORT": {"kind": "integer", "min": 1, "max": 65535, "secret": False},
        "RELAY_HOST_PASSWORD": {"kind": "token", "secret": True},
        "RELAY_USE_TLS": {"kind": "boolean", "secret": False},
        "ALLOWED_HOSTS": {"kind": "hostname_list", "require": ["localhost", "127.0.0.1"], "secret": False},
        "RELAY_URL": {"kind": "url", "secret": False},
        "DEFAULT_FROM_EMAIL": {"kind": "email", "secret": False},
        "LOG_LEVEL": {"kind": "choice", "choices": ["INFO", "DEBUG"], "secret": False},
        "SECRET_KEY": {"kind": "token", "secret": True},
        "OIDC_ENABLED": {"kind": "boolean", "secret": False},
        "EMAIL_HOST": {"kind": "hostname", "secret": False},
        "FRONTEND_URL": {"kind": "url", "secret": False},
        "FUTURE_SETTING": {"kind": "duration", "secret": False},
    },
}

#: A .env with everything a rewrite must leave alone: comments, a blank line,
#: an `export` prefix, a CRLF line ending and a last line without a newline.
ENV_BEFORE = (
    "# Deployment\n"
    "HOST_PORT=8001\n"
    "\n"
    "# Mail  (RELAY_HOST=commented.example)\n"
    "RELAY_HOST=old.example\n"
    "  export RELAY_PORT=25\r\n"
    "RELAY_HOST_PASSWORD=hunter2\n"
    "LOG_LEVEL=INFO"
)
PRE_CONFIGURE = "pre-configure-20260920-140000"


def _configurable(staged: Staged, *, script_version=7, keys=KEYS_LIST, env=ENV_BEFORE) -> None:
    """Give the agent a list of configurable settings, an update.sh that can restore .env alone, and a .env."""
    if keys is not None:
        (staged.config_dir / "configurable-keys").write_text(json.dumps(keys))
    (staged.lib_dir / "update.sh").write_text(
        f"#!/bin/sh\nUPDATER_SCRIPT_VERSION={script_version}\n" + FAKE_UPDATE_SH[len("#!/bin/sh\n") :]
    )
    (staged.root / ".env").write_bytes(env.encode())


def _configure(staged: Staged, set=None, clear=None, *, keys=None, sha=None, window=None, delta=True, body=None):
    """Write a configuration request and the file of values beside it; returns the job id."""
    set, clear = set or {}, clear or []
    raw = body if body is not None else json.dumps({"protocol": 1, "set": set, "clear": clear}, sort_keys=True).encode()
    job_id = str(uuid.uuid4())
    if delta:
        (staged.jobs / f"{job_id}.configuration.json").write_bytes(raw)
    args = {
        "keys": keys if keys is not None else sorted([*set, *clear]),
        "delta_sha256": sha if sha is not None else hashlib.sha256(raw).hexdigest(),
    }
    return _request(staged, "", job_id=job_id, operation="platform.configure", args=args, window=window)


def _env(staged: Staged) -> str:
    return (staged.root / ".env").read_bytes().decode()


def _deltas(staged: Staged, job_id: str) -> list[Path]:
    """Every copy of a job's values that still exists: the spool's and the agent's."""
    name = f"{job_id}.configuration.json"
    return [path for path in (staged.jobs / name, staged.state_jobs / name) if path.exists()]


def _configured_to_window(staged: Staged, **change) -> str:
    job_id = _configure(staged, **(change or {"set": {"RELAY_HOST": "smtp.example.org"}}))
    result = _run(staged)
    assert result.returncode == 0, result.stderr
    assert staged.status(job_id)["state"] == "awaiting_verification", staged.log(job_id)
    return job_id


class TestConfigure:
    """platform.configure rewrites the named lines of .env, recreates the
    application containers and holds a verification window; its rollback
    restores .env from the pre-configure snapshot and nothing else."""

    def test_a_change_is_applied_to_its_verification_window(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, window=45)
        result = _run(staged)
        assert result.returncode == 0, result.stderr

        status = staged.status(job_id)
        assert set(status) == STATUS_FIELDS
        assert status["state"] == "awaiting_verification" and status["reason"] == ""
        assert status["operation"] == "platform.configure" and status["snapshot"] == PRE_CONFIGURE
        assert status["verify_deadline"].endswith("Z") and status["finished_at"] is None
        assert status["installed_version_before"] == "0.1.0" and status["running_version"] == "0.1.0"
        assert "RELAY_HOST=smtp.example.org\n" in _env(staged)
        assert (staged.root / "backups" / PRE_CONFIGURE / ".env").read_bytes().decode() == ENV_BEFORE

        assert staged.job_calls() == [f"--root {staged.root} --snapshot pre-configure --keep-lock"]
        compose = "docker compose -f docker-compose.yml -f docker-compose.prod.yml"
        assert fakebin.has_call(f"{compose} up -d --no-build --force-recreate web celery celery-beat")
        docker = [call for call in fakebin.calls() if call.startswith("docker")]
        assert not any(" build" in call or " stop " in call or "inspect active" in call for call in docker)
        log = staged.log(job_id)
        assert "set RELAY_HOST" in log and ".env: replaced RELAY_HOST" in log

    def test_the_window_runs_without_a_flag_or_a_lock(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        _configured_to_window(staged)
        assert staged.flag() is None, "a configuration change locks nothing while it awaits confirmation"
        assert not staged.active_lock.exists()

    def test_only_the_named_lines_change(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        _configured_to_window(
            staged,
            set={"RELAY_HOST": "smtp.example.org", "RELAY_PORT": "587", "RELAY_USE_TLS": "true"},
            clear=["LOG_LEVEL", "RELAY_URL"],
        )
        today = time.strftime("%Y-%m-%d", time.gmtime())
        assert _env(staged) == (
            "# Deployment\n"
            "HOST_PORT=8001\n"
            "\n"
            "# Mail  (RELAY_HOST=commented.example)\n"
            "RELAY_HOST=smtp.example.org\n"
            "  export RELAY_PORT=587\r\n"
            "RELAY_HOST_PASSWORD=hunter2\n"
            "\n"
            f"# Set from the Maintenance tab on {today}.\n"
            "RELAY_USE_TLS=true\n"
        )

    def test_the_rewritten_file_keeps_its_mode(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        (staged.root / ".env").chmod(0o640)
        _configured_to_window(staged)
        assert stat.S_IMODE((staged.root / ".env").stat().st_mode) == 0o640
        assert not [p.name for p in staged.root.iterdir() if p.name.startswith(".env.agent-")]

    def test_a_value_reaches_env_and_nothing_else(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        secret = "S3cretRelayPassw0rd"
        job_id = _configure(staged, set={"RELAY_HOST_PASSWORD": secret, "RELAY_HOST": "smtp.example.org"})
        result = _run(staged)
        assert f"RELAY_HOST_PASSWORD={secret}\n" in _env(staged)
        assert secret not in staged.log(job_id) and secret not in result.stderr and secret not in result.stdout
        assert secret not in json.dumps(staged.status(job_id))
        assert secret not in (staged.spool / "configuration.json").read_text()
        assert secret not in (staged.spool / "agent.json").read_text()
        assert not any(secret in call for call in fakebin.calls()), "a value was passed on a command line"
        # hunter2, the value it replaced, is in the snapshot's .env and nowhere the platform reads.
        assert (
            "hunter2" not in staged.log(job_id) and "hunter2" not in (staged.spool / "configuration.json").read_text()
        )

    def test_the_values_are_held_until_the_job_ends(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        assert len(_deltas(staged, job_id)) == 2
        assert stat.S_IMODE((staged.state_jobs / f"{job_id}.configuration.json").stat().st_mode) == 0o600

    def test_a_confirmation_settles_the_job_and_drops_the_values(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        (staged.jobs / f"{job_id}.verify").write_text("")
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "succeeded" and status["finished_at"].endswith("Z")
        assert "RELAY_HOST=smtp.example.org\n" in _env(staged)
        assert _deltas(staged, job_id) == []
        assert len(staged.job_calls()) == 1, "a confirmation runs nothing"

    def test_a_requested_rollback_restores_env_and_nothing_else(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        (staged.jobs / f"{job_id}.rollback").write_text("")
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "requested"
        assert _env(staged) == ENV_BEFORE
        assert staged.job_calls()[-1] == (
            f"--root {staged.root} --rollback --config-only --snapshot {PRE_CONFIGURE} --yes --keep-lock"
        )
        assert not any("--snapshot post-update" in call for call in staged.job_calls())
        assert staged.flag() is None and not staged.active_lock.exists()
        assert not (staged.jobs / f"{job_id}.rollback").exists()
        assert _deltas(staged, job_id) == []

    def test_a_closed_window_rolls_the_change_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        record = staged.state_status(job_id)
        record["verify_deadline"] = "2020-01-01T00:00:00Z"
        (staged.state_jobs / f"{job_id}.status.json").write_text(json.dumps(record))
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "deadline"
        assert _env(staged) == ENV_BEFORE

    def test_a_disabled_agent_still_honours_the_deadline_but_not_a_marker(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        staged.config(ENABLED=0)
        (staged.jobs / f"{job_id}.verify").write_text("")
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"

    def test_a_container_that_survived_the_recreate_fails_the_gate(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        (staged.fake_dir / "recreate-skips").write_text("celery")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "health_failed"
        assert "celery still runs in the container it had before the recreate" in staged.log(job_id)
        assert _env(staged) == ENV_BEFORE and staged.flag() is None

    def test_a_failed_recreate_rolls_the_change_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        staged.mark("recreate-fail")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "recreate_failed"
        assert _env(staged) == ENV_BEFORE and _deltas(staged, job_id) == []

    def test_a_failed_snapshot_changes_nothing(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        staged.mark("snapshot-fail")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "snapshot_failed" and status["snapshot"] == ""
        assert _env(staged) == ENV_BEFORE and not fakebin.has_call("--force-recreate")
        assert staged.flag() is None and not staged.active_lock.exists() and _deltas(staged, job_id) == []

    def test_a_rollback_that_fails_needs_a_shell_and_keeps_the_flag(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        staged.mark("config-rollback-fail")
        (staged.jobs / f"{job_id}.rollback").write_text("")
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rollback_failed" and status["reason"] == "requested"
        assert staged.flag()["phase"] == "rolling_back" and not staged.active_lock.exists()
        assert _deltas(staged, job_id) == []

    def test_only_two_pre_configure_snapshots_are_kept(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        for stamp in ("20260101-000000", "20260102-000000"):
            (staged.root / "backups" / f"pre-configure-{stamp}").mkdir(parents=True)
        _configured_to_window(staged)
        kept = sorted(p.name for p in (staged.root / "backups").iterdir())
        assert kept == ["pre-configure-20260102-000000", PRE_CONFIGURE]

    def test_another_host_request_waits_for_the_window(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        _configured_to_window(staged)
        waiting = _request(staged, "", operation="platform.backup", args={})
        _run(staged)
        assert (staged.jobs / f"{waiting}.json").exists(), "a request was claimed while another job was in flight"

    def test_an_interrupted_change_with_a_snapshot_is_rolled_back(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        record = staged.state_status(job_id) | {"state": "running", "verify_deadline": None}
        (staged.state_jobs / f"{job_id}.status.json").write_text(json.dumps(record))
        staged.put_lock(job_id)
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "rolled_back" and status["reason"] == "stale"
        assert _env(staged) == ENV_BEFORE and not staged.active_lock.exists()

    def test_an_interrupted_change_without_a_snapshot_is_failed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configured_to_window(staged)
        record = staged.state_status(job_id) | {"state": "running", "snapshot": "", "verify_deadline": None}
        (staged.state_jobs / f"{job_id}.status.json").write_text(json.dumps(record))
        staged.put_lock(job_id)
        calls = len(staged.job_calls())
        _run(staged)
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == "stale"
        assert len(staged.job_calls()) == calls and _deltas(staged, job_id) == []

    def test_a_confirmed_change_closes_the_late_rollback_of_an_earlier_update(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        update = _to_window(staged)
        (staged.jobs / f"{update}.verify").write_text("")
        _run(staged)
        assert staged.status(update)["state"] == "succeeded"
        (staged.root / "epicurrents" / "version.py").write_text('__version__ = "0.2.0"\n')
        _configurable(staged)
        change = _configured_to_window(staged)
        (staged.jobs / f"{change}.verify").write_text("")
        _run(staged)
        record = staged.state_status(change) | {"finished_at": "2099-01-01T00:00:00Z"}
        (staged.state_jobs / f"{change}.status.json").write_text(json.dumps(record))
        (staged.jobs / f"{update}.rollback").write_text("")
        calls = len(staged.job_calls())
        _run(staged)
        assert staged.status(update)["state"] == "succeeded"
        assert "configuration change has settled since this job" in staged.log(update)
        assert len(staged.job_calls()) == calls


class TestConfigureRefusals:
    """A request the agent will not carry out changes nothing: .env is as it
    was, nothing ran, and the values are gone from the spool."""

    def _refused(self, staged, job_id, reason):
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        status = staged.status(job_id)
        assert status["state"] == "failed" and status["reason"] == reason, staged.log(job_id)
        assert staged.job_calls() == [] and not fakebin_recreated(staged)
        assert staged.flag() is None and not staged.active_lock.exists()
        assert _deltas(staged, job_id) == []
        return staged.log(job_id)

    def test_without_a_list_nothing_is_configurable(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, keys=None)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        assert "holds no list of configurable settings" in self._refused(staged, job_id, "refused_key")
        assert _env(staged) == ENV_BEFORE

    def test_an_update_sh_that_cannot_restore_env_alone_refuses(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, script_version=6)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        self._refused(staged, job_id, "refused_config_only")

    def test_a_disabled_agent_refuses_and_drops_the_values(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin, enabled=False)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        self._refused(staged, job_id, "refused_disabled")

    def test_a_request_without_its_values_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, delta=False)
        self._refused(staged, job_id, "refused_hash")

    def test_values_that_do_not_match_the_digest_are_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, sha="0" * 64)
        self._refused(staged, job_id, "refused_hash")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, sha="")
        self._refused(staged, job_id, "refused_hash")

    def test_a_link_where_the_values_belong_is_never_followed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        outside = tmp_path / "outside.json"
        outside.write_text('{"protocol": 1, "set": {"RELAY_HOST": "smtp.example.org"}, "clear": []}')
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, delta=False, body=outside.read_bytes())
        (staged.jobs / f"{job_id}.configuration.json").symlink_to(outside)
        result = _run(staged)
        assert result.returncode == 0, result.stderr
        assert staged.status(job_id)["reason"] == "refused_hash"
        assert outside.exists() and _env(staged) == ENV_BEFORE

    @pytest.mark.parametrize(
        "change",
        [
            {"set": {"SOMETHING_ELSE": "1"}},
            {"clear": ["HOST_PORT"]},
            {"set": {"SECRET_KEY": "abcdefgh"}},
            {"clear": ["SECRET_KEY"]},
            {"set": {"OIDC_ENABLED": "true"}},
            {"set": {"EMAIL_HOST": "smtp.example.org"}},
            {"set": {"FRONTEND_URL": "https://elsewhere.example.org"}},
            {"set": {"FUTURE_SETTING": "5m"}},
            {"set": {"email_host": "smtp.example.org"}},
        ],
        ids=[
            "unlisted",
            "unlisted-clear",
            "never-set",
            "never-cleared",
            "login",
            "mail",
            "public-address",
            "unknown-kind",
            "not-a-key",
        ],
    )
    def test_a_setting_outside_the_list_is_refused(self, fakebin, tmp_path, change):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, **change)
        self._refused(staged, job_id, "refused_key")
        assert _env(staged) == ENV_BEFORE

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("RELAY_HOST", ""),
            ("RELAY_HOST", " smtp.example.org"),
            ("RELAY_HOST", "smtp.example.org\nDEBUG=true"),
            ("RELAY_HOST", "smtp example"),
            ("RELAY_HOST", "-smtp.example.org"),
            ("RELAY_HOST_PASSWORD", "pa$$word"),
            ("RELAY_HOST_PASSWORD", "pass#word"),
            ("RELAY_HOST_PASSWORD", "pass\\word"),
            ("RELAY_HOST_PASSWORD", 'pass"word'),
            ("RELAY_HOST_PASSWORD", "pass'word"),
            ("RELAY_HOST_PASSWORD", "pass`word"),
            ("RELAY_HOST_PASSWORD", "pass word"),
            ("RELAY_HOST_PASSWORD", "x" * 201),
            ("RELAY_PORT", "70000"),
            ("RELAY_PORT", "0"),
            ("RELAY_PORT", "smtp"),
            ("RELAY_USE_TLS", "maybe"),
            ("ALLOWED_HOSTS", "example.org"),
            ("ALLOWED_HOSTS", "example.org,localhost"),
            ("ALLOWED_HOSTS", "localhost,127.0.0.1,*"),
            ("RELAY_URL", "ftp://example.org"),
            ("RELAY_URL", "https://example.org/a b"),
            ("DEFAULT_FROM_EMAIL", "nobody"),
            ("LOG_LEVEL", "TRACE"),
        ],
    )
    def test_a_value_outside_its_kind_is_refused(self, fakebin, tmp_path, key, value):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={key: value})
        log = self._refused(staged, job_id, "refused_value")
        assert key in log
        assert _env(staged) == ENV_BEFORE

    def test_a_refusal_names_the_setting_and_never_the_value(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST_PASSWORD": "S3cret#Passw0rd"})
        result = _run(staged)
        assert "RELAY_HOST_PASSWORD" in staged.log(job_id)
        assert "S3cret" not in staged.log(job_id) and "S3cret" not in result.stderr

    def test_every_kind_takes_a_value_that_fits(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        good = {
            "RELAY_HOST": "smtp-1.mail.example.org",
            "RELAY_PORT": "587",
            "RELAY_HOST_PASSWORD": "Aa0!%&()*+,-./:;<=>?@[]^_{|}~",
            "RELAY_USE_TLS": "True",
            "ALLOWED_HOSTS": "localhost,127.0.0.1,.example.org,eeg.example.org",
            "RELAY_URL": "https://eeg.example.org:8443/app",
            "DEFAULT_FROM_EMAIL": "no-reply@example.org",
            "LOG_LEVEL": "DEBUG",
        }
        _configured_to_window(staged, set=good)
        for key, value in good.items():
            assert f"{key}={value}" in _env(staged)

    def test_a_setting_that_stands_in_env_twice_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, env=ENV_BEFORE + "\nRELAY_HOST=second.example\n")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        assert "appears 2 times" in self._refused(staged, job_id, "refused_env")
        job_id = _configure(staged, clear=["RELAY_HOST"])
        self._refused(staged, job_id, "refused_env")

    def test_a_setting_whose_value_runs_over_several_lines_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        env = 'HOST_PORT=8001\nRELAY_HOST="first\nsecond"\nLOG_LEVEL=INFO\n'
        _configurable(staged, env=env)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        assert "does not end on its own line" in self._refused(staged, job_id, "refused_env")
        assert _env(staged) == env

    def test_a_quoted_value_on_one_line_is_replaced(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, env='HOST_PORT=8001\nRELAY_HOST="old.example"\n')
        _configured_to_window(staged)
        assert _env(staged) == "HOST_PORT=8001\nRELAY_HOST=smtp.example.org\n"

    def test_a_duplicate_of_a_setting_the_request_leaves_alone_does_not_matter(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, env=ENV_BEFORE + "\nHOST_PORT=8002\n")
        _configured_to_window(staged)

    def test_an_env_that_is_a_link_is_refused(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        real = tmp_path / "real.env"
        real.write_bytes(ENV_BEFORE.encode())
        (staged.root / ".env").unlink()
        (staged.root / ".env").symlink_to(real)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        self._refused(staged, job_id, "refused_env")
        assert real.read_bytes().decode() == ENV_BEFORE

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            b"[]",
            b'{"protocol": 2, "set": {"RELAY_HOST": "a.example"}, "clear": []}',
            b'{"protocol": 1, "set": {}, "clear": []}',
            b'{"protocol": 1, "set": {"RELAY_HOST": 5}, "clear": []}',
            b'{"protocol": 1, "set": {"RELAY_HOST": "a.example"}, "clear": ["RELAY_HOST"]}',
            b'{"protocol": 1, "set": {"RELAY_HOST": "a.example"}, "clear": [], "run": "id"}',
            b'{"protocol": 1, "set": {"RELAY_HOST": "a.example"}, "clear": [], "nonce": 5}',
            b'{"protocol": 1, "set": {"RELAY_HOST": "a.example"}, "clear": [], "nonce": "$(id)"}',
        ],
        ids=[
            "not-json",
            "not-an-object",
            "protocol",
            "empty",
            "non-string",
            "set-and-clear",
            "extra-field",
            "nonce-not-text",
            "nonce-not-hex",
        ],
    )
    def test_values_in_another_shape_are_refused(self, fakebin, tmp_path, body):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, keys=["RELAY_HOST"], body=body)
        self._refused(staged, job_id, "refused_request")

    def test_the_nonce_the_platform_adds_is_read_past(self, fakebin, tmp_path):
        # It is there to make the digest unguessable, and the agent has no use
        # for it beyond admitting it.
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        body = json.dumps({"protocol": 1, "set": {"RELAY_HOST": "smtp.example.org"}, "clear": [], "nonce": "ab" * 32})
        job_id = _configure(staged, keys=["RELAY_HOST"], body=body.encode())
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification", staged.log(job_id)
        assert "RELAY_HOST=smtp.example.org" in _env(staged)

    def test_the_request_must_name_the_settings_its_values_carry(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org", "RELAY_PORT": "587"}, keys=["RELAY_HOST"])
        self._refused(staged, job_id, "refused_request")
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"}, keys=[])
        self._refused(staged, job_id, "refused_request")


def fakebin_recreated(staged: Staged) -> bool:
    return staged.fakebin.has_call("--force-recreate")


class TestConfigurableKeys:
    """The agent's own list: where it comes from, what the heartbeat says of
    it, and the report of what .env holds for each setting on it."""

    def test_the_capability_needs_a_list_and_an_update_sh_that_can_undo(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _run(staged)
        beat = staged.heartbeat()
        assert "platform.configure" not in beat["capabilities"] and beat["configurable_keys"] is None
        assert not (staged.spool / "configuration.json").exists()

        _configurable(staged, script_version=6)
        _run(staged)
        beat = staged.heartbeat()
        assert "platform.configure" not in beat["capabilities"] and beat["configurable_keys"] == "0.1.0"

        _configurable(staged)
        _run(staged)
        assert staged.heartbeat()["capabilities"][-1] == "platform.configure"

    def test_a_list_the_agent_cannot_read_is_no_list(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, keys={"protocol": 2, "version": "0.1.0", "keys": {}})
        _run(staged)
        assert staged.heartbeat()["configurable_keys"] is None
        job_id = _configure(staged, set={"RELAY_HOST": "smtp.example.org"})
        _run(staged)
        assert staged.status(job_id)["reason"] == "refused_key"

    def test_the_report_shows_values_of_settings_that_are_not_secret(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, env=ENV_BEFORE + '\nRELAY_URL="https://eeg.example.org"\nRELAY_HOST=second.example\n')
        _run(staged)
        report = json.loads((staged.spool / "configuration.json").read_text())
        assert report["protocol"] == 1 and report["list_version"] == "0.1.0" and report["readable"] is True
        keys = report["keys"]
        assert keys["RELAY_HOST"] == {"secret": False, "set": True, "duplicated": True, "value": "old.example"}
        assert keys["RELAY_PORT"]["value"] == "25"
        assert keys["RELAY_URL"]["value"] == "https://eeg.example.org"
        assert keys["RELAY_HOST_PASSWORD"] == {"secret": True, "set": True, "duplicated": False}
        assert keys["RELAY_USE_TLS"] == {"secret": False, "set": False, "duplicated": False}
        assert "SECRET_KEY" not in keys and "HOST_PORT" not in keys
        assert "OIDC_ENABLED" not in keys and "EMAIL_HOST" not in keys and "FRONTEND_URL" not in keys
        assert "hunter2" not in json.dumps(report)

    def test_the_report_follows_a_change_in_the_same_tick(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        _configured_to_window(staged)
        report = json.loads((staged.spool / "configuration.json").read_text())
        assert report["keys"]["RELAY_HOST"]["value"] == "smtp.example.org"

    def test_an_env_that_cannot_be_read_is_reported_as_such(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        (staged.root / ".env").unlink()
        (staged.root / ".env").symlink_to(tmp_path / "elsewhere")
        _run(staged)
        report = json.loads((staged.spool / "configuration.json").read_text())
        assert report["readable"] is False and report["keys"]["RELAY_HOST"]["set"] is False

    def test_the_report_is_withdrawn_with_the_list(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged)
        _run(staged)
        assert (staged.spool / "configuration.json").exists()
        (staged.config_dir / "configurable-keys").unlink()
        _run(staged)
        assert not (staged.spool / "configuration.json").exists()

    def test_an_update_installs_the_list_its_package_ships(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        shipped = json.dumps(KEYS_LIST | {"version": "0.2.0"})
        sha = _package(staged, _tarball(tmp_path, {"updater/configurable-keys": shipped}))
        job_id = _request(staged, sha)
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        installed = staged.config_dir / "configurable-keys"
        assert installed.read_text() == shipped and stat.S_IMODE(installed.stat().st_mode) == 0o600
        assert "list of configurable settings installed from the package (release 0.2.0)" in staged.log(job_id)

    def test_a_list_that_is_not_one_is_not_installed(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, script_version=3)
        sha = _package(staged, _tarball(tmp_path, {"updater/configurable-keys": '{"keys": "all of them"}'}))
        job_id = _request(staged, sha)
        _run(staged)
        assert json.loads((staged.config_dir / "configurable-keys").read_text()) == KEYS_LIST
        assert "is not one this agent reads" in staged.log(job_id)

    def test_a_package_without_a_list_leaves_the_agents_alone(self, fakebin, tmp_path):
        staged = _stage(tmp_path, fakebin)
        _configurable(staged, script_version=3)
        sha = _package(staged, _tarball(tmp_path, {"README.md": "x"}))
        job_id = _request(staged, sha)
        _run(staged)
        assert json.loads((staged.config_dir / "configurable-keys").read_text()) == KEYS_LIST
        assert "carries no list of configurable settings" in staged.log(job_id)

    def test_an_agent_that_replaced_its_predecessor_mid_job_takes_the_list_from_that_job(self, fakebin, tmp_path):
        """An agent from before the list existed copies only the script when it
        updates itself, so the new one starts without a list; the verified
        package of the job it arrived in is still held, and is where it looks."""
        staged = _stage(tmp_path, fakebin)
        job_id = _to_window(staged)
        work = staged.state_dir / "work" / job_id
        assert (work / ".keys-adopted").exists()
        (work / ".keys-adopted").unlink()
        shipped = json.dumps(KEYS_LIST | {"version": "0.2.0"})
        (work / "package.tar.gz").write_bytes(_tarball(tmp_path, {"updater/configurable-keys": shipped}))
        _run(staged)
        assert staged.status(job_id)["state"] == "awaiting_verification"
        assert (staged.config_dir / "configurable-keys").read_text() == shipped
        assert "list of configurable settings installed" in staged.log(job_id)
        # Once per job: reading a package through costs as much as it weighs.
        (staged.config_dir / "configurable-keys").unlink()
        _run(staged)
        assert not (staged.config_dir / "configurable-keys").exists()

    def test_the_installer_installs_the_list_a_package_ships(self, fakebin, tmp_path):
        updater = tmp_path / "deploy" / "updater"
        updater.mkdir(parents=True)
        (updater / "configurable-keys").write_text(json.dumps(KEYS_LIST))
        result, _, etc, _, _ = TestInstaller()._install(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert json.loads((etc / "configurable-keys").read_text()) == KEYS_LIST

    def test_the_installer_goes_without_a_list_the_package_lacks(self, fakebin, tmp_path):
        result, _, etc, _, _ = TestInstaller()._install(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (etc / "configurable-keys").exists()

    def test_the_never_set_pattern_is_the_one_an_update_never_adds(self):
        declared = re.search(r"^CONFIG_NEVER_SET='([^']*)'$", AGENT.read_text(), re.MULTILINE).group(1)
        update_sh = re.search(r"^ENV_NEVER_ADD='([^']*)'$", (SCRIPTS_DIR / "update.sh").read_text(), re.MULTILINE)
        assert declared == update_sh.group(1)
