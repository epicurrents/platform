"""Dry-run behavioural tests for scripts/update.sh.

These exercise update.sh's own control flow with the ``fakebin`` harness:
binaries (docker, git, rsync, tar, curl) are stubbed and log every call in
order, so a test can assert which commands ran, with which flags, in which
order, for a given mode / flag combination. They catch regressions in the
*script*; the companion test_update_targets.py catches drift in the *targets*
the script depends on.

No real container, database, or archive is involved — this is a Tier 2 mocked
dry-run, like the bootstrap-script tests.
"""

import gzip as gzlib
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from scripts.tests.conftest import SCRIPTS_DIR, make_env, run_script

RELEASE_SIGN = SCRIPTS_DIR / "lib" / "release_sign.py"

# A docker stub that reports the db / borg containers as running (so
# ensure_db_up does not take the "start it" branch) and succeeds otherwise.
# The `exec` branch drains stdin the way `docker compose exec -T` does: the
# rollback path streams the dump in with `gunzip -c db.sql.gz | … exec -T … psql`,
# and a stub that exits without reading would leave gunzip writing to a closed
# pipe (SIGPIPE, exit 141), failing the pipeline under `set -o pipefail`.
DOCKER_PS_RUNNING = r"""
case "$*" in
    *" ps "*) echo running ;;
    *" exec "*) cat >/dev/null 2>&1 || true ;;
esac
"""

# Re-exec the real cp so backup / .env-restore copies actually happen; the
# conftest default stubs cp to a no-op to protect the host during bootstrap.
REAL_CP = 'exec /bin/cp "$@"'


def _index_of(calls, substring):
    for i, line in enumerate(calls):
        if substring in line:
            return i
    return -1


def _docker_stub(*extra_cases):
    """A DOCKER_PS_RUNNING-shaped stub with extra ``case`` arms ahead of the defaults.

    Each arm is a complete ``pattern) body ;;`` string. Placed first so a test can
    make one compose call misbehave — a service that is not running, a step that
    fails — while everything else keeps the running-stack answers.
    """
    return (
        '\ncase "$*" in\n'
        + "\n".join(extra_cases)
        + r"""
    *" ps "*) echo running ;;
    *" exec "*) cat >/dev/null 2>&1 || true ;;
esac
"""
    )


#: Real hashing behind the harness's no-op sha256sum stub, so a package's hash
#: check runs for real: the coreutils binary where there is one, Perl's shasum
#: elsewhere (macOS).
REAL_SHA256SUM = 'if [ -x /usr/bin/sha256sum ]; then exec /usr/bin/sha256sum "$@"; fi\nexec shasum -a 256 "$@"'

#: Real tar behind a logging stub, so the call log shows what was extracted.
REAL_TAR = 'exec /usr/bin/tar "$@"'

#: An openssl that answers as OpenSSL 3 and verifies every signature.
OPENSSL_VERIFIES = 'case "$1" in version) echo "OpenSSL 3.0.13 30 Jan 2024" ;; esac'

#: An openssl that answers as OpenSSL 3 and rejects every signature.
OPENSSL_REJECTS = 'case "$1" in version) echo "OpenSSL 3.0.13 30 Jan 2024"; exit 0 ;; esac\nexit 1'

#: The system openssl of a Mac, or of an old distribution: no Ed25519.
OPENSSL_TOO_OLD = 'case "$1" in version) echo "LibreSSL 3.3.6" ;; esac'


_DEFAULT_KEYS: list[Path] = []


def _default_key():
    """The release key pair every deployment in this module trusts unless a test says otherwise.

    update.sh applies only packages whose signature verifies, so the harness signs by default, the way the packager
    does. One pair per test process: key generation is a subprocess, and nothing here depends on the key being fresh.
    Returns (private, public) paths.
    """
    if not _DEFAULT_KEYS:
        key = Path(tempfile.mkdtemp(prefix="update-test-key-")) / "release.key"
        _helper("keygen", str(key))
        _DEFAULT_KEYS.extend([key, key.with_name("release.key.pub")])
    return _DEFAULT_KEYS[0], _DEFAULT_KEYS[1]


#: Sentinel for ``_build_package``: sign with the module's default key.
DEFAULT_KEY = object()


def _deploy(fakebin, tmp_path, *, installed_version="0.1.0", release_key=True, **env):
    """Set up a fake deployment root: a .env plus running-container stubs.

    With ``release_key`` (the default) the deployment trusts the module's default key as ``RELEASE_KEY.pub``, and
    openssl is the machine's own OpenSSL 3 when it has one, or a stub that verifies everything when it does not
    (macOS ships LibreSSL, which cannot check Ed25519). The tests of real verification name their own binary.
    """
    make_env(tmp_path, **env)
    # update.sh refuses a tree uid 1000 cannot write, and pytest's tmp_path belongs
    # to whoever runs the suite. World-writable satisfies the check without needing
    # a uid the test cannot have — the same escape a real deployment gets.
    tmp_path.chmod(0o777)
    fakebin.stub("docker", body=DOCKER_PS_RUNNING)
    fakebin.stub("cp", body=REAL_CP)
    fakebin.stub("sha256sum", body=REAL_SHA256SUM)
    fakebin.stub("tar", body=REAL_TAR)
    if installed_version:
        (tmp_path / "epicurrents").mkdir(exist_ok=True)
        (tmp_path / "epicurrents" / "version.py").write_text(f'__version__ = "{installed_version}"\n')
    if release_key:
        shutil.copy(_default_key()[1], tmp_path / "RELEASE_KEY.pub")
    openssl = _real_openssl3()
    fakebin.stub("openssl", body=f'exec {openssl} "$@"' if openssl else OPENSSL_VERIFIES)


def _helper(*args):
    """Run scripts/lib/release_sign.py with the suite's own interpreter, which has cryptography."""
    return subprocess.run([sys.executable, str(RELEASE_SIGN), *args], check=True, capture_output=True, text=True).stdout


def _sign_key(tmp_path):
    """Generate a release key pair; returns (private, public) paths."""
    key = tmp_path / "keys" / "release.key"
    _helper("keygen", str(key))
    return key, key.with_name("release.key.pub")


def _build_package(
    tmp_path,
    *,
    name="epicurrents-test",
    top="epicurrents-test",
    version="0.2.0",
    files=None,
    filelist=True,
    manifest=True,
    project="",
    plugins="",
    carried_plugins=None,
    sign_key=DEFAULT_KEY,
    min_updater_version=2,
    tar_args=(),
):
    """Build a real distribution-shaped tarball under update/ plus its sidecars.

    The tree holds a compose file and a version module, plus ``files`` (relative
    path → content), wrapped in one top-level directory the way the packager
    wraps a package. Returns the archive path; the manifest and signature sit
    beside it under the names update.sh looks for. Signed with the module's
    default key unless ``sign_key`` names another or is None.
    """
    if sign_key is DEFAULT_KEY:
        sign_key = _default_key()[0]
    tree = tmp_path / "pkg-tree" / top
    tree.mkdir(parents=True)
    (tree / "docker-compose.yml").write_text("services: {}\n")
    (tree / "epicurrents").mkdir()
    (tree / "epicurrents" / "version.py").write_text(f'__version__ = "{version}"\n')
    for rel, content in (files or {}).items():
        path = tree / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    if filelist:
        (tree / "FILELIST").write_text("")
        names = sorted(str(p.relative_to(tree)) for p in tree.rglob("*") if p.is_file())
        (tree / "FILELIST").write_text("\n".join(names) + "\n")
    (tmp_path / "update").mkdir(exist_ok=True)
    archive = tmp_path / "update" / f"{name}.tar.gz"
    subprocess.run(
        ["/usr/bin/tar", "-czf", str(archive), *tar_args, "-C", str(tmp_path / "pkg-tree"), top],
        check=True,
        env={**os.environ, "COPYFILE_DISABLE": "1"},
    )
    if manifest:
        _write_manifest(
            archive,
            version=version,
            project=project,
            plugins=plugins,
            carried_plugins=carried_plugins,
            min_updater_version=min_updater_version,
            sign_key=sign_key,
        )
    return archive


def _write_manifest(
    archive,
    *,
    version,
    project="",
    plugins="",
    carried_plugins=None,
    min_updater_version=2,
    sign_key=None,
    sha256=None,
):
    digest = sha256 or hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = archive.with_name(archive.name + ".manifest.json")
    carried = () if carried_plugins is None else ("--carried-plugins", carried_plugins)
    _helper(
        "manifest",
        *carried,
        "--package",
        archive.name,
        "--sha256",
        digest,
        "--size",
        str(archive.stat().st_size),
        "--version",
        version,
        "--platform-compatible",
        ">=0.1,<0.2",
        "--project",
        project,
        "--plugins",
        plugins,
        "--min-updater-version",
        str(min_updater_version),
        "--out",
        str(manifest),
    )
    if sign_key is not None:
        signature = manifest.with_name(archive.name + ".manifest.sig")
        signature.write_text(_helper("sign", str(sign_key), str(manifest)))
    return manifest


def _sign(archive, *, version="0.2.0"):
    """Write a manifest signed with the default key beside an archive a test built by hand.

    The content screen must hold for a signed package too: a signature says who built it, not what is in it.
    """
    _write_manifest(archive, version=version, sign_key=_default_key()[0])
    return archive


def _outside_spool(tmp_path, archive):
    """Move ``archive`` and its sidecars to a directory the containers cannot write, and return its new path.

    Where an operator keeps a package that ``--allow-unsigned`` may apply.
    """
    dest = tmp_path / "incoming"
    dest.mkdir(exist_ok=True)
    for path in archive.parent.glob(archive.name + "*"):
        shutil.move(str(path), dest / path.name)
    return dest / archive.name


def _progress(result):
    """The ``::`` lines of a run, in order, without the prefix."""
    return [line[2:] for line in result.stdout.splitlines() if line.startswith("::")]


def _extracted_to_disk(fakebin):
    """Whether any tar call unpacked an archive into a directory (as opposed to listing or streaming one)."""
    return any(c.startswith("tar") and " -x" in c and " -C " in c for c in fakebin.calls())


def _nothing_touched(fakebin, root):
    """The assertions every refusal shares: no extraction, no overlay, no snapshot, no flag."""
    assert not _extracted_to_disk(fakebin), "the archive was extracted"
    assert not fakebin.has_call("rsync"), "the tree was overlaid"
    assert not list((root / "backups").glob("*-*-*")) if (root / "backups").exists() else True, "a snapshot was taken"
    assert not (root / "update" / "maintenance.json").exists(), "the maintenance flag went up"
    assert not fakebin.has_call("stop web"), "the stack was stopped"


def _read_flag(root):
    flag = root / "update" / "maintenance.json"
    assert flag.is_file(), "no maintenance flag at update/maintenance.json"
    return json.loads(flag.read_text())


#: The preflight reads ownership with `stat -c`, which is GNU-only — the guard is a
#: no-op on macOS by design, so its tests are too.
requires_gnu_stat = pytest.mark.skipif(
    subprocess.run(["stat", "-c", "%u", "."], capture_output=True, check=False).returncode != 0,
    reason="the ownership preflight is Linux-only (stat -c)",
)


def _mv_has_no_target_option():
    with tempfile.TemporaryDirectory() as scratch:
        (Path(scratch) / "a").touch()
        return subprocess.run(["mv", "-T", "a", "b"], cwd=scratch, capture_output=True, check=False).returncode != 0


#: Without `mv -T` a link at a marker's name is refused rather than replaced.
requires_gnu_mv = pytest.mark.skipif(_mv_has_no_target_option(), reason="mv has no -T here")


class TestOwnershipPreflight:
    """A tree uid 1000 cannot write is a deployment that fails on its first write.

    It arrives that way from an archive built elsewhere: tar records the builder's
    uid and an update applied as root preserves it. Refusing up front turns a
    permission error hours later into one sentence before anything is touched.
    """

    @requires_gnu_stat
    def test_archive_mode_refuses_a_tree_the_container_user_cannot_write(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        tmp_path.chmod(0o700)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "not writable by uid 1000" in result.stderr
        assert "chown -R 1000:1000" in result.stderr

    @requires_gnu_stat
    def test_repo_mode_warns_but_proceeds(self, fakebin, tmp_path):
        # A checkout owned by a developer's own uid is a legitimate arrangement the
        # check cannot tell from a broken deployment, so it says so and continues.
        _deploy(fakebin, tmp_path)
        tmp_path.chmod(0o700)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        # warn() writes to stdout, unlike die().
        assert "not writable by uid 1000" in result.stdout

    @requires_gnu_stat
    def test_a_writable_tree_passes(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert "not writable by uid 1000" not in result.stdout + result.stderr


class TestDeploymentAccount:
    """The account the preflight checks the tree against is EPICURRENTS_UID / EPICURRENTS_GID in .env.

    ``stat`` is stubbed, so these run where GNU stat is absent too: the subject is which
    uid the tree is compared with, not how ownership is read.
    """

    @staticmethod
    def _stat(fakebin, uid, gid, mode):
        fakebin.stub("stat", body=f'case "$2" in %a) echo {mode} ;; %u) echo {uid} ;; %g) echo {gid} ;; esac')

    def test_the_tree_is_checked_against_the_account_in_env(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_UID="1234", EPICURRENTS_GID="1235")
        self._stat(fakebin, 1000, 1000, 755)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "not writable by uid 1234" in result.stderr
        assert "chown -R 1234:1235" in result.stderr

    def test_a_tree_owned_by_the_account_in_env_passes(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_UID="1234", EPICURRENTS_GID="1235")
        self._stat(fakebin, 1234, 1235, 755)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert "not writable" not in result.stdout + result.stderr

    def test_a_deployment_naming_no_account_is_checked_as_1000(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._stat(fakebin, 0, 0, 755)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "not writable by uid 1000" in result.stderr
        assert "chown -R 1000:1000" in result.stderr


#: A podman stub shaped like DOCKER_PS_RUNNING, plus the `--version` string that
#: identifies the runtime. Detection reads that name rather than trusting the command
#: name, because podman-docker installs a `docker` that is this same binary.
PODMAN_PS_RUNNING = r"""
case "$1" in
    --version) echo "podman version 5.8.2"; exit 0 ;;
esac
case "$*" in
    *" ps "*) echo running ;;
    *" exec "*) cat >/dev/null 2>&1 || true ;;
esac
"""


class TestStartAfterAHostRestart:
    """Podman has no daemon to bring the stack back, so an update says when nothing will."""

    WARNING = "will not start by itself after this host restarts"

    def _update(self, fakebin, tmp_path, *, unit_filter, enabled, runtime="podman"):
        _deploy(fakebin, tmp_path)
        if runtime == "podman":
            fakebin.remove("docker")
            fakebin.stub("podman", body=PODMAN_PS_RUNNING)
        fakebin.stub(
            "systemctl",
            body=f"""
case "$1" in
    cat) echo "ExecStart=podman start --all --filter {unit_filter}" ;;
    is-enabled) exit {0 if enabled else 1} ;;
esac
""",
        )
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        return result.stdout

    @requires_gnu_stat
    def test_a_disabled_service_is_named(self, fakebin, tmp_path):
        out = self._update(fakebin, tmp_path, unit_filter="should-start-on-boot=true", enabled=False)
        assert self.WARNING in out
        assert "sudo systemctl enable podman-restart.service" in out
        assert "unless-stopped.conf" not in out

    @requires_gnu_stat
    def test_a_service_that_passes_over_our_policy_needs_the_dropin(self, fakebin, tmp_path):
        out = self._update(fakebin, tmp_path, unit_filter="restart-policy=always", enabled=True)
        assert self.WARNING in out
        assert r"printf '[Service]\nExecStart=/usr/bin/podman start --all" in out

    @requires_gnu_stat
    @pytest.mark.parametrize("unit_filter", ["should-start-on-boot=true", "restart-policy=unless-stopped"])
    def test_nothing_is_said_when_the_service_is_set_up(self, fakebin, tmp_path, unit_filter):
        assert self.WARNING not in self._update(fakebin, tmp_path, unit_filter=unit_filter, enabled=True)

    @requires_gnu_stat
    def test_a_docker_host_is_not_asked(self, fakebin, tmp_path):
        out = self._update(fakebin, tmp_path, unit_filter="restart-policy=always", enabled=False, runtime="docker")
        assert self.WARNING not in out

    def test_the_package_start_script_carries_the_same_function(self):
        def function(path):
            text = (SCRIPTS_DIR / path).read_text()
            start = text.index("warn_unless_started_on_boot() {")
            return text[start : text.index("\n}\n", start)]

        assert function("update.sh") == function("make-bootstrap-fixture.sh")


class TestRuntimeDetection:
    """An update has to drive the same runtime start.sh brought the stack up on.

    Picking the other one does not fail loudly — compose would talk to a daemon that
    knows nothing of these containers and cheerfully create a second, empty stack.
    """

    @requires_gnu_stat
    def test_a_docker_host_drives_docker_compose(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("docker compose -f docker-compose.yml")
        assert not fakebin.has_call("podman compose")

    @requires_gnu_stat
    def test_a_podman_host_drives_podman_compose_through_sudo(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.remove("docker")
        fakebin.stub("podman", body=PODMAN_PS_RUNNING)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        # The conftest sudo stub strips sudo's flags and execs the rest, so a call
        # logged as `podman compose …` is one that arrived through sudo.
        assert fakebin.has_call("podman compose -f docker-compose.yml")
        assert fakebin.has_call("sudo -E podman compose")

    @requires_gnu_stat
    def test_podman_wearing_the_docker_name_is_not_taken_for_docker(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=PODMAN_PS_RUNNING)
        fakebin.stub("podman", body=PODMAN_PS_RUNNING)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("sudo -E podman compose")

    def test_no_runtime_at_all_aborts(self, fakebin, tmp_path):
        # Both, deliberately: the shared fixture stubs podman for the
        # bootstrap-podman.sh tests, so removing only docker leaves a host that
        # still has a runtime and this would pass without testing anything.
        _deploy(fakebin, tmp_path)
        fakebin.remove("docker")
        fakebin.remove("podman")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert "No container runtime found" in result.stderr


class TestGuards:
    def test_missing_env_aborts(self, fakebin, tmp_path):
        # No .env written → the deployment is uninitialized.
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "No .env" in result.stderr

    def test_unknown_argument_aborts(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--bogus"])
        assert result.returncode != 0
        assert "Unknown argument" in result.stderr

    def test_value_flag_without_value_aborts(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from"])
        assert result.returncode != 0
        assert "requires a value" in result.stderr

    def test_bad_mode_aborts(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "sideways"])
        assert result.returncode != 0
        assert "Unknown --from mode" in result.stderr


class TestSharedTail:
    """The back-up → build → migrate → recreate sequence, via repo mode."""

    def test_backup_runs_before_migrations(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        dump_i = _index_of(calls, "pg_dump")
        stop_i = _index_of(calls, "stop web celery celery-beat")
        migrate_i = _index_of(calls, "manage.py migrate")
        recreate_i = _index_of(calls, "--force-recreate web celery celery-beat")
        assert -1 < dump_i < stop_i < migrate_i < recreate_i, (
            f"expected backup → stop → migrate → recreate order, got "
            f"dump={dump_i} stop={stop_i} migrate={migrate_i} recreate={recreate_i}"
        )

    def test_migrate_runs_every_update(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert fakebin.has_call("manage.py migrate")
        assert fakebin.has_call("manage.py collectstatic")

    def test_vendored_assets_are_produced_after_migrations(self, fakebin, tmp_path):
        # Both halves of frontend/vendor. Nothing else regenerates the tree — it is
        # excluded from this script's rsync — so a deployment that loses it (a fresh
        # host, a restored snapshot) gets it back only here. Both generators read the
        # migrated schema, which fixes their position after step 5.
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        migrate_i = _index_of(calls, "manage.py migrate")
        pyodide_i = _index_of(calls, "manage.py vendor_pyodide")
        leadfield_i = _index_of(calls, "manage.py generate_compute_static")
        assert -1 < migrate_i < pyodide_i, "the Pyodide check must follow migrations"
        assert -1 < migrate_i < leadfield_i, "lead-field generation must follow migrations"

    def test_the_pyodide_tree_is_only_vendored_when_the_check_fails(self, fakebin, tmp_path):
        # The check is a local hash sweep and the vendoring is a 47 MiB download, so an
        # update that finds a good tree must not re-fetch it.
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        vendoring = [call for call in fakebin.calls() if "vendor_pyodide" in call and "--check" not in call]
        assert not vendoring, f"expected no re-vendoring when --check passes, got {vendoring}"

    def test_the_snapshot_leaves_the_submission_spool_rows_out(self, fakebin, tmp_path):
        # A spool row joins a contributor's ledger to content the pooled member
        # repeats, and a snapshot is kept for as long as KEEP_BACKUPS allows.
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        dumps = [call for call in fakebin.calls() if "pg_dump" in call]
        assert dumps
        assert all("--exclude-table-data=recordings_submissionfile" in call for call in dumps), dumps

    def test_no_backup_skips_the_dump(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--from", "repo", "--no-pull", "--no-backup"],
        )
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("pg_dump")
        assert fakebin.has_call("manage.py migrate")

    def test_force_recreate_is_scoped_to_app_services(self, fakebin, tmp_path):
        # The DB must never be bounced — recreate names only the app services.
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        recreate = [c for c in fakebin.calls() if "--force-recreate" in c]
        assert recreate, "expected a force-recreate call"
        assert all("web celery celery-beat" in c for c in recreate), recreate

    def test_health_check_polls_the_endpoint(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("curl")
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert fakebin.has_call("/api/v1/health")


class TestRepoMode:
    def test_pull_is_fast_forward_only_and_never_remaps_origin(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("pull --ff-only")
        # --repo was removed; an update must never rewrite the remote URL.
        assert not fakebin.has_call("remote set-url")

    def test_builds_frontend_in_repo_mode(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert fakebin.has_call("--profile build run --rm frontend-build")

    def test_the_viewer_packages_follow_the_submodule_before_the_build(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        calls = fakebin.calls()
        submodules = _index_of(calls, "git submodule update --init --recursive")
        packages = _index_of(calls, "git stub-fetch-viewer-packages")
        build = _index_of(calls, "--profile build run --rm frontend-build")
        assert 0 <= submodules < packages < build

    def test_the_active_project_is_pulled_before_anything_is_built_from_it(self, fakebin, tmp_path):
        """The project is a separate clone, not a submodule, so neither the
        platform pull nor `submodule update` reaches it. Left un-pulled it stays
        at whatever bootstrap cloned, and both builds below bake that stale tree
        in — the image its dependencies and Python source, the bundle its Vue
        plugin — without either build failing.
        """
        _deploy(fakebin, tmp_path, EPICURRENTS_PROJECT="thing")
        (tmp_path / "projects" / "thing" / ".git").mkdir(parents=True)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        pull = _index_of(calls, "-C projects/thing pull")
        frontend = _index_of(calls, "--profile build run --rm frontend-build")
        # The image build is the bare `compose build`; matched on the trailing
        # word so it cannot resolve to the frontend service's `--profile build`,
        # which would make this assertion about the wrong call.
        image = next((i for i, c in enumerate(calls) if c.rstrip().endswith(" build")), -1)
        assert pull >= 0, "the active project was never pulled"
        assert frontend >= 0 and image >= 0, "the builds this orders against did not run"
        assert pull < frontend, "the frontend bundle is built from a stale project checkout"
        assert pull < image, "the image is built from a stale project checkout"

    def test_a_pinned_project_is_left_alone(self, fakebin, tmp_path):
        """Pinning a project to a tag or a commit is a manual operation, and a
        detached checkout has no upstream to fast-forward. Pulling anyway would
        silently undo the pin, which is the one thing an operator who set it
        would not expect an update to do.
        """
        _deploy(fakebin, tmp_path, EPICURRENTS_PROJECT="thing")
        (tmp_path / "projects" / "thing" / ".git").mkdir(parents=True)
        fakebin.stub("git", body='case "$*" in *symbolic-full-name*) exit 1 ;; esac')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("-C projects/thing pull"), "a pinned project must not be moved"
        assert "pinned" in result.stdout, "the operator is not told the project was skipped"

    def test_a_project_that_is_not_a_checkout_is_reported_rather_than_skipped(self, fakebin, tmp_path):
        """A directory that was copied rather than cloned cannot be pulled, and
        looks identical to an up-to-date one from the build's side. Saying so is
        the difference between an operator knowing to update it by hand and
        finding out from a stale deployment.
        """
        _deploy(fakebin, tmp_path, EPICURRENTS_PROJECT="thing")
        (tmp_path / "projects" / "thing").mkdir(parents=True)
        fakebin.stub("git", body='case "$*" in *--git-dir*) exit 1 ;; esac')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("-C projects/thing pull")
        assert "not a git checkout" in result.stdout

    def test_no_project_pull_when_none_is_configured(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_PROJECT="")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("-C projects/")


class TestArchiveMode:
    def _seed_archive(self, fakebin, tmp_path):
        # A real, unsigned package: the manifest is checked for consistency and
        # the missing signature is a warning on the manual path.
        _build_package(tmp_path)
        fakebin.stub("rsync")

    def test_overlay_sync_never_deletes_and_preserves_operator_state(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_archive(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        rsync = [c for c in fakebin.calls() if c.startswith("rsync -a")]
        assert rsync, "archive mode must rsync the new tree"
        line = rsync[0]
        # The data-loss footgun guard: overlay-only, never --delete at the root.
        assert "--delete" not in line, line
        for excl in ("--exclude=/.env", "--exclude=/backups/", "--exclude=/update/"):
            assert excl in line, f"missing {excl} in: {line}"

    def test_a_package_deployment_backs_up_through_its_running_borg_container(self, fakebin, tmp_path):
        """A package has no scripts/backup.sh, and the update used to skip the full backup without a word.

        The backup.sh at its root is not run: the host agent runs this script as root, and the tree is not root's.
        """
        _deploy(fakebin, tmp_path)
        self._seed_archive(fakebin, tmp_path)
        planted = tmp_path / "backup.sh"
        planted.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran-from-the-tree\n")
        planted.chmod(0o755)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        create_i = _index_of(calls, "exec -T borg borgmatic --config /run/borgmatic-active create")
        overlay_i = _index_of(calls, "rsync -a")
        assert -1 < create_i < overlay_i, calls
        assert not (tmp_path / "ran-from-the-tree").exists()

    def test_a_failed_full_backup_is_reported_and_does_not_stop_the_update(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_archive(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"borgmatic-active create"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "Borg backup reported an error" in result.stdout + result.stderr

    def test_discovers_newest_archive_in_update_dir(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_archive(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path)
        assert fakebin.has_call("epicurrents-test.tar.gz")

    def test_the_private_working_directory_is_gone_when_the_run_ends(self, fakebin, tmp_path):
        # Seen on a host: every run left its copy of the package under backups/, because the directory was
        # made in a command substitution and the exit trap never learned its name.
        _deploy(fakebin, tmp_path)
        self._seed_archive(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert list((tmp_path / "backups").glob("pre-update-*")), "the run took no snapshot, so it proves nothing"
        assert not list((tmp_path / "backups").glob(".update-private.*"))

    def test_a_refused_run_leaves_no_private_working_directory(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, installed_version="9.9.9")
        self._seed_archive(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-newer"])
        assert result.returncode != 0
        assert not list((tmp_path / "backups").glob(".update-private.*"))

    def test_missing_archive_aborts(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / "update").mkdir()  # empty: nothing matching to apply
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "No archive" in result.stderr


class TestRollback:
    def _seed_snapshot(self, tmp_path, *, with_db=True, with_env=True, with_code=False):
        snap = tmp_path / "backups" / "pre-update-20200101-000000"
        snap.mkdir(parents=True)
        if with_db:
            with gzlib.open(snap / "db.sql.gz", "wt") as fh:
                fh.write("-- dump\nSELECT 1;\n")
        if with_env:
            (snap / ".env").write_text("DJANGO_MODE=production\nHOST_PORT=8000\n")
        if with_code:
            # A real, readable archive: the script lists it before restoring.
            tree = tmp_path / "snapshot-tree"
            tree.mkdir()
            (tree / "docker-compose.yml").write_text("services: {}\n")
            subprocess.run(["tar", "-czf", str(snap / "code.tar.gz"), "-C", str(tree), "."], check=True)
        (snap / "MANIFEST").write_text("mode=archive\n")
        return snap

    def test_restores_in_order_with_single_transaction(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        stop_i = _index_of(calls, "stop web celery celery-beat")
        restore_i = _index_of(calls, "psql -v ON_ERROR_STOP=1 -U")
        recreate_i = _index_of(calls, "--force-recreate web celery celery-beat")
        assert -1 < stop_i < restore_i < recreate_i, f"stop={stop_i} restore={restore_i} recreate={recreate_i}"
        # The restore must be atomic — ON_ERROR_STOP makes a failure roll back.
        assert fakebin.has_call("ON_ERROR_STOP=1")

    def test_no_snapshot_aborts(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode != 0
        assert "pre-update snapshot" in result.stderr

    def test_incomplete_snapshot_is_refused_before_touching_anything(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path, with_db=False)  # missing db.sql.gz
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode != 0
        assert "incomplete" in result.stderr
        # All-or-nothing: a refused rollback must not have restored or recreated.
        assert not fakebin.has_call("psql -v ON_ERROR_STOP=1 -U")
        assert not fakebin.has_call("--force-recreate")

    def test_the_restore_replaces_the_schema_inside_the_same_transaction(self, fakebin, tmp_path):
        """pg_dump --clean drops only what it dumped, so a table the failed release
        created survives a plain restore while the restored django_migrations says
        its migration never ran; the next migrate dies on "relation already
        exists" and rolls back again, forever. The stream psql receives has to
        drop and recreate the schema *before* the dump, and inside the one
        transaction, so a failed restore still leaves the schema as it was. What
        PostgreSQL then does with that stream is test_update_postgres.py's job.
        """
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        capture = tmp_path / "restore-stdin.sql"
        fakebin.stub("docker", body=_docker_stub(f'*" exec "*psql*) cat > "{capture}" ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        stream = capture.read_text()
        drop = stream.index("DROP SCHEMA IF EXISTS public CASCADE;")
        create = stream.index("CREATE SCHEMA public;")
        dump = stream.index("-- dump")
        assert stream.index("SET lock_timeout") < drop < create < dump, stream
        # One transaction for the preamble and the dump alike — a separate psql
        # call for the drop would commit an empty schema before the restore began.
        restores = [c for c in fakebin.calls() if "psql" in c]
        assert len(restores) == 1 and "ON_ERROR_STOP=1" in restores[0], restores
        # An explicit transaction, committed only once the whole dump was read:
        # psql --single-transaction commits at end of input, truncated or not.
        assert stream.startswith("BEGIN;") and stream.rstrip().endswith("COMMIT;"), stream
        assert "--single-transaction" not in restores[0]

    def test_a_truncated_dump_is_refused_before_anything_is_touched(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed_snapshot(tmp_path)
        data = (snap / "db.sql.gz").read_bytes()
        (snap / "db.sql.gz").write_bytes(data[: len(data) // 2])
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode != 0
        assert "truncated or corrupt" in result.stderr
        assert not fakebin.has_call("psql -v ON_ERROR_STOP=1 -U")
        assert not fakebin.has_call("stop web")

    def test_the_restore_waits_a_bounded_time_for_its_locks(self, fakebin, tmp_path):
        # Anything still holding a share lock — a backup dumping the database —
        # blocks the schema drop; without a bound the rollback hangs instead of
        # failing. The bound is overridable so the real-database test can make it
        # short, and nothing else should ever set it.
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        capture = tmp_path / "restore-stdin.sql"
        fakebin.stub("docker", body=_docker_stub(f'*" exec "*psql*) cat > "{capture}" ;;'))
        run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--rollback", "--yes"],
            extra_env={"UPDATE_RESTORE_LOCK_TIMEOUT": "7s"},
        )
        assert "SET lock_timeout = '7s';" in capture.read_text()

    def test_rollback_reruns_the_post_build_steps_and_checks_health(self, fakebin, tmp_path):
        """A rollback used to rebuild the images and recreate the stack, and stop
        there. The failed release's vendored assets stayed under the restored
        code, its collected static files stayed in the volume, and nothing
        checked the result was serving — the one run where that check matters
        most. After the rebuild a rollback runs the same tail an update does.
        """
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path, with_code=True)
        # Stubbed: the real rsync --delete would sweep the harness out of tmp_path.
        fakebin.stub("rsync")
        fakebin.stub("curl")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        restore_i = _index_of(calls, "psql -v ON_ERROR_STOP=1 -U")
        build_i = _index_of(calls, "--profile vendor build")
        static_i = _index_of(calls, "manage.py collectstatic")
        viewer_i = _index_of(calls, "vendor_viewer --check")
        pyodide_i = _index_of(calls, "vendor_pyodide --check")
        leadfield_i = _index_of(calls, "generate_compute_static")
        recreate_i = _index_of(calls, "--force-recreate web celery celery-beat")
        health_i = _index_of(calls, "/api/v1/health")
        order = [restore_i, build_i, static_i, viewer_i, pyodide_i, leadfield_i, recreate_i, health_i]
        assert all(i > -1 for i in order), f"a rollback step is missing: {order}"
        assert order == sorted(order), f"expected restore → build → static → vendor → recreate → health, got {order}"

    def _add_replay(self, tmp_path):
        command = tmp_path / "maintenance" / "management" / "commands" / "reapply_closures.py"
        command.parent.mkdir(parents=True)
        command.write_text("")

    def test_a_rollback_closes_again_what_the_restore_opened(self, fakebin, tmp_path):
        """The restored database holds every grant revoked and recording purged since the snapshot, so nothing may
        serve it until they are applied again."""
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        self._add_replay(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        restore_i = _index_of(calls, "psql -v ON_ERROR_STOP=1 -U")
        replay_i = _index_of(calls, "manage.py reapply_closures --end-sessions --notify")
        recreate_i = _index_of(calls, "--force-recreate web")
        assert -1 < restore_i < replay_i < recreate_i

    @pytest.mark.parametrize(("status", "message"), [(3, "could be applied again"), (1, "did not finish")])
    def test_a_failed_replay_is_reported_and_the_rollback_completes(self, fakebin, tmp_path, status, message):
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        self._add_replay(tmp_path)
        fakebin.stub("docker", body=_docker_stub(f"*reapply_closures*) exit {status} ;;"))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert message in result.stdout + result.stderr

    def test_a_release_without_the_replay_still_erases_accounts_again(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path)
        (tmp_path / "maintenance").mkdir()
        (tmp_path / "maintenance" / "erasures.py").write_text("")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("manage.py reapply_closures")
        assert fakebin.has_call("from maintenance.erasures import reapply")
        assert "Review those by hand" in result.stdout + result.stderr

    def test_rollback_builds_the_vendor_profile_too(self, fakebin, tmp_path):
        # The vendoring steps run from the `vendor` service's image, which a bare
        # `build` skips; they would then build it themselves, from the restored
        # code, which happens to be right but reads as a vendoring failure when
        # it is not.
        _deploy(fakebin, tmp_path)
        self._seed_snapshot(tmp_path, with_code=True)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        builds = [c for c in fakebin.calls() if c.rstrip().endswith(" build")]
        assert builds and all("--profile vendor" in c for c in builds), builds


#: The real rsync behind the harness's logging stub. A test that runs it keeps the
#: deployment in a directory of its own, away from the harness's files.
REAL_RSYNC = f'exec {shutil.which("rsync") or "/usr/bin/rsync"} "$@"'

#: The tests that restore a tree need the real rsync, which the test image does not carry.
needs_rsync = pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync on the host running the suite")


def _deploy_apart(fakebin, tmp_path, **kwargs):
    """A deployment under ``tmp_path/dep`` with a real rsync, addressed with ``--root``."""
    root = tmp_path / "dep"
    root.mkdir()
    _deploy(fakebin, root, **kwargs)
    (root / "docker-compose.yml").write_text("services: {}\n")
    fakebin.stub("rsync", body=REAL_RSYNC)
    fakebin.stub("curl")
    return root


def _run_apart(fakebin, tmp_path, root, *args):
    # The script unpacks with the current time on every file, and rsync takes two files of one size and one second
    # for the same. Runs are minutes apart on a host and can share a second here, so the tree is made older first.
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            stamp = path.stat().st_mtime - 60
            os.utime(path, (stamp, stamp))
    return run_script("update.sh", fakebin, cwd=tmp_path, args=["--root", str(root), *args])


def _restorable(snapshot):
    """Give ``snapshot`` a dump a rollback will read; the stubbed pg_dump wrote nothing."""
    snapshot.mkdir(parents=True, exist_ok=True)
    with gzlib.open(snapshot / "db.sql.gz", "wt") as fh:
        fh.write("-- dump\nSELECT 1;\n")
    return snapshot


@needs_rsync
class TestRollbackKeepsWhatIsNotTheReleases:
    """A rollback puts the snapshot's files back and removes what a package added
    since. A file no package listed is the deployment's, as it is to an update:
    the linked recordings, an override file, a certificate. Replacing the tree
    with the snapshot deleted every one of them added since it was taken, and
    turned the rest back to what they held then.
    """

    def test_the_linked_recordings_are_neither_snapshotted_nor_restored(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path)
        (root / "linked").mkdir()
        (root / "linked" / "old.edf").write_text("as linked")
        result = _run_apart(fakebin, tmp_path, root, "--snapshot", "backup")
        assert result.returncode == 0, result.stdout + result.stderr
        snap = _restorable(next((root / "backups").glob("backup-*")))
        listing = subprocess.run(
            ["/usr/bin/tar", "-tzf", str(snap / "code.tar.gz")], capture_output=True, text=True, check=True
        ).stdout
        assert "linked/old.edf" not in listing, "the snapshot carries a copy of the linked archive"
        (root / "linked" / "old.edf").write_text("amended on the archive")
        (root / "linked" / "new.edf").write_text("linked after the snapshot")
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "linked" / "new.edf").read_text() == "linked after the snapshot"
        assert (root / "linked" / "old.edf").read_text() == "amended on the archive"

    def test_an_older_snapshot_that_carries_them_does_not_put_them_back(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path)
        snap = _restorable(root / "backups" / "pre-update-20200101-000000")
        tree = tmp_path / "snapshot-tree"
        for rel in ("linked/old.edf", "local/notes.md", "testdata/test.edf"):
            (tree / rel).parent.mkdir(parents=True, exist_ok=True)
            (tree / rel).write_text("as snapshotted")
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("as it is now")
        (tree / "docker-compose.yml").write_text("services: {}\n")
        subprocess.run(["/usr/bin/tar", "-czf", str(snap / "code.tar.gz"), "-C", str(tree), "."], check=True)
        (snap / ".env").write_text((root / ".env").read_text())
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        for rel in ("linked/old.edf", "local/notes.md", "testdata/test.edf"):
            assert (root / rel).read_text() == "as it is now", f"{rel} was turned back"

    def test_a_linked_tree_named_in_env_is_left_alone_too(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path, RECORDINGS_LINKED_HOST_PATH="./archive/eeg")
        (root / "archive" / "eeg").mkdir(parents=True)
        (root / "archive" / "eeg" / "old.edf").write_text("as linked")
        result = _run_apart(fakebin, tmp_path, root, "--snapshot", "backup")
        assert result.returncode == 0, result.stdout + result.stderr
        snap = _restorable(next((root / "backups").glob("backup-*")))
        listing = subprocess.run(
            ["/usr/bin/tar", "-tzf", str(snap / "code.tar.gz")], capture_output=True, text=True, check=True
        ).stdout
        assert "archive/eeg/old.edf" not in listing
        (root / "archive" / "eeg" / "old.edf").write_text("amended on the archive")
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "archive" / "eeg" / "old.edf").read_text() == "amended on the archive"

    def test_what_the_update_added_goes_and_what_the_operator_added_stays(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path)
        (root / ".epicurrents-files").write_text("docker-compose.yml\nepicurrents/version.py\n")
        _build_package(root, files={"recordings/migrations/0002_added.py": "", "RELEASE_KEY.next.pub": "next"})
        result = _run_apart(fakebin, tmp_path, root)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "recordings" / "migrations" / "0002_added.py").exists()
        assert "0.2.0" in (root / "epicurrents" / "version.py").read_text()
        snap = _restorable(next((root / "backups").glob("pre-update-*")))
        (root / "docker-compose.override.yml").write_text("operator")
        (root / "certs").mkdir()
        (root / "certs" / "site.pem").write_text("operator")
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (root / "recordings").exists(), "a migration the update added outlived the rollback"
        assert "0.1.0" in (root / "epicurrents" / "version.py").read_text()
        assert (root / "docker-compose.override.yml").read_text() == "operator"
        assert (root / "certs" / "site.pem").read_text() == "operator"
        # The successor key a package installs is not undone with the package.
        assert (root / "RELEASE_KEY.next.pub").exists()
        assert (root / ".epicurrents-files").read_text() == "docker-compose.yml\nepicurrents/version.py\n"

    def test_a_file_the_release_made_a_directory_is_a_file_again(self, fakebin, tmp_path):
        # The snapshot holds a file where the tree now holds a directory, which
        # an overlay cannot make way for while the release's files are in it:
        # they go first.
        root = _deploy_apart(fakebin, tmp_path)
        (root / "epicurrents" / "NOTICE").write_text("as snapshotted")
        (root / ".epicurrents-files").write_text("epicurrents/NOTICE\nepicurrents/version.py\n")
        _build_package(root, files={"epicurrents/NOTICE/first.txt": "", "epicurrents/NOTICE/second.txt": ""})
        snapshot = _run_apart(fakebin, tmp_path, root, "--snapshot", "pre-update")
        assert snapshot.returncode == 0, snapshot.stdout + snapshot.stderr
        snap = _restorable(next((root / "backups").glob("pre-update-*")))
        (root / "epicurrents" / "NOTICE").unlink()
        result = _run_apart(fakebin, tmp_path, root, "--no-backup")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "epicurrents" / "NOTICE" / "second.txt").exists()
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "epicurrents" / "NOTICE").read_text() == "as snapshotted"

    def test_a_linked_tree_that_is_the_deployment_itself_excludes_nothing(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path, RECORDINGS_LINKED_HOST_PATH=".")
        result = _run_apart(fakebin, tmp_path, root, "--snapshot", "backup")
        assert result.returncode == 0, result.stdout + result.stderr
        snap = next((root / "backups").glob("backup-*"))
        listing = subprocess.run(
            ["/usr/bin/tar", "-tzf", str(snap / "code.tar.gz")], capture_output=True, text=True, check=True
        ).stdout
        assert "epicurrents/version.py" in listing

    def test_an_overlay_that_died_half_way_is_still_undone(self, fakebin, tmp_path):
        # The installed list is replaced after the overlay, so a run that dies in
        # it leaves the previous release's list in the tree; the package's own,
        # kept beside the snapshot before the first file lands, is what names
        # the files to take out again.
        root = _deploy_apart(fakebin, tmp_path)
        (root / ".epicurrents-files").write_text("docker-compose.yml\nepicurrents/version.py\n")
        _build_package(root, files={"recordings/migrations/0002_added.py": ""})
        fakebin.stub("rsync", body=REAL_RSYNC.replace("exec ", "") + '\ncase "$1" in -a) exit 23 ;; esac')
        result = _run_apart(fakebin, tmp_path, root)
        assert result.returncode != 0
        assert (root / "recordings" / "migrations" / "0002_added.py").exists()
        assert "0002_added" not in (root / ".epicurrents-files").read_text()
        fakebin.stub("rsync", body=REAL_RSYNC)
        snap = _restorable(next((root / "backups").glob("pre-update-*")))
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (root / "recordings").exists()

    def test_a_checkout_loses_the_tracked_files_the_snapshot_lacks(self, fakebin, tmp_path):
        # Repo mode has no file list; what git tracks is what the pull brought.
        root = _deploy_apart(fakebin, tmp_path)
        result = _run_apart(fakebin, tmp_path, root, "--snapshot", "backup")
        assert result.returncode == 0, result.stdout + result.stderr
        snap = _restorable(next((root / "backups").glob("backup-*")))
        (root / "recordings" / "migrations").mkdir(parents=True)
        (root / "recordings" / "migrations" / "0002_pulled.py").write_text("")
        (root / "notes.txt").write_text("untracked")
        fakebin.stub(
            "git",
            body=(
                'case "$*" in *ls-files*) printf "%s\\n" docker-compose.yml recordings/migrations/0002_pulled.py ;;'
                " esac"
            ),
        )
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (root / "recordings").exists()
        assert (root / "notes.txt").read_text() == "untracked"
        assert (root / "docker-compose.yml").exists()

    def test_with_nothing_to_tell_them_apart_no_file_is_removed_and_the_run_says_so(self, fakebin, tmp_path):
        root = _deploy_apart(fakebin, tmp_path)
        result = _run_apart(fakebin, tmp_path, root, "--snapshot", "backup")
        assert result.returncode == 0, result.stdout + result.stderr
        snap = _restorable(next((root / "backups").glob("backup-*")))
        (root / "added.py").write_text("")
        fakebin.stub("git", body="exit 128")
        result = _run_apart(fakebin, tmp_path, root, "--rollback", "--snapshot", snap.name, "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (root / "added.py").exists()
        assert "no file list" in result.stdout + result.stderr


class TestKeysEnvDoesNotCarry:
    """A key that .env does not hold reads as empty. Read under ``pipefail``, the
    lookup failed instead, and ended the run without a word at the first
    assignment that had no ``|| true``: after the stack was back up, in the
    health step of an update and of the rollback that followed it.
    """

    def test_a_rollback_checks_health_on_the_default_port(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / ".env").write_text("DJANGO_MODE=production\n")
        snap = TestRollback()._seed_snapshot(tmp_path)
        (snap / ".env").write_text("DJANGO_MODE=production\n")
        fakebin.stub("curl")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert fakebin.has_call("localhost:8000/api/v1/health")
        assert "done" in _progress(result)

    def test_a_package_is_checked_for_a_deployment_that_names_no_project(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / ".env").write_text("DJANGO_MODE=production\nHOST_PORT=8000\n")
        archive = _build_package(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stdout + result.stderr
        assert "version=0.2.0" in _progress(result)


class TestRecordedMode:
    """start.sh records the local stack in a package's .env; this script turns the deployment into a production one."""

    @pytest.mark.parametrize(("checkout", "mode"), [(False, "production"), (True, "development")])
    def test_a_package_that_becomes_production_says_so(self, fakebin, tmp_path, checkout, mode):
        _deploy(fakebin, tmp_path, DJANGO_MODE="development", LAST="1")
        if checkout:
            (tmp_path / ".git").mkdir()
        env = tmp_path / ".env"
        before = env.stat().st_ino
        (TestRollback()._seed_snapshot(tmp_path) / ".env").write_text(env.read_text())
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        written = env.read_text()
        assert f"DJANGO_MODE={mode}\n" in written and written.count("DJANGO_MODE") == 1 and written.endswith("LAST=1\n")
        assert env.stat().st_ino == before

    def test_a_full_disk_leaves_env_as_it_was(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, DJANGO_MODE="development", LAST="1")
        env = tmp_path / ".env"
        content = env.read_text()
        (TestRollback()._seed_snapshot(tmp_path) / ".env").write_text(content)
        real = shutil.which("sed")
        fakebin.stub("sed", body=f'case "$1" in *DJANGO_MODE=production*) exit 4 ;; esac\nexec {real} "$@"')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert env.read_text() == content
        assert "Could not record DJANGO_MODE=production" in result.stdout + result.stderr


class TestBorgPause:
    """borg dumps the database on its own clock, inside the container, and a dump
    in progress holds share locks on every table. A migration's ALTER TABLE queues
    behind it; the rollback's schema drop waits on it for good. The container is
    stopped for the span of either operation and started again only if it was
    running before.
    """

    def test_an_update_stops_borg_before_migrating_and_restarts_it_after(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        stop_i = _index_of(calls, "stop web celery celery-beat borg")
        migrate_i = _index_of(calls, "manage.py migrate")
        recreate_i = _index_of(calls, "--force-recreate web celery")
        start_i = _index_of(calls, "up -d borg")
        assert -1 < stop_i < migrate_i < recreate_i < start_i, (
            f"stop={stop_i} migrate={migrate_i} recreate={recreate_i} start={start_i}"
        )

    def test_a_rollback_stops_borg_before_the_restore(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        stop_i = _index_of(calls, "stop web celery celery-beat borg")
        restore_i = _index_of(calls, "psql -v ON_ERROR_STOP=1 -U")
        start_i = _index_of(calls, "up -d borg")
        assert -1 < stop_i < restore_i < start_i, f"stop={stop_i} restore={restore_i} start={start_i}"

    def test_a_run_that_stopped_borg_and_died_is_repaired_by_the_next(self, fakebin, tmp_path):
        """Observed on a deployment: a rollback stopped borg, died at a later step,
        and the next run found borg stopped — indistinguishable from a deployment
        that never ran it — so backups stayed off until someone noticed. The
        stop leaves a marker that the next run honours and the restart clears.
        """
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"manage.py migrate"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        marker = tmp_path / "backups" / ".borg-was-running"
        assert marker.is_file(), "the stop must record that borg was running"

        # The failed run changed the tree, so it left the flag up and the
        # update marked unfinished; the operator repairs the deployment and
        # clears both before running again.
        (tmp_path / "backups" / ".update-unfinished").unlink()
        (tmp_path / "update" / "maintenance.json").unlink()
        fakebin.log.write_text("")
        fakebin.stub("docker", body=_docker_stub('*" ps borg") ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("up -d borg"), "borg was left down after the repair run"
        assert not marker.exists(), "a successful restart must clear the marker"

    def test_the_marker_is_kept_when_borg_fails_to_start(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"up -d borg"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert "borg did not start" in result.stdout
        assert (tmp_path / "backups" / ".borg-was-running").is_file()

    def test_borg_is_not_started_on_a_deployment_that_did_not_run_it(self, fakebin, tmp_path):
        # A deployment with backups turned off has the service defined and never
        # started; an update must not be what starts it.
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*" ps borg") ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("stop web celery celery-beat borg")
        assert not fakebin.has_call("up -d borg")
        assert not fakebin.has_call("--entrypoint borg")


class TestBorgRepositories:
    """borgmatic fails on every run while its repository is missing, and a package that became a
    production stack through update.sh, without a domain, was never given one.
    """

    NO_REPOSITORY = '*"borg info"*) exit 2 ;;'

    def _update(self, fakebin, tmp_path, *stub_cases, **env):
        _deploy(fakebin, tmp_path)
        env_file = tmp_path / ".env"
        kept = [line for line in env_file.read_text().splitlines() if line.split("=")[0] not in env]
        env_file.write_text("\n".join(kept + [f"{key}={value}" for key, value in env.items()]) + "\n")
        fakebin.stub("docker", body=_docker_stub(*stub_cases))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        return result

    def test_missing_repositories_are_made_before_borg_starts(self, fakebin, tmp_path):
        remote = "ssh://borg@example.org/./repo"
        result = self._update(
            fakebin, tmp_path, self.NO_REPOSITORY, BORG_PASSPHRASE="synthetic", BORG_REMOTE_REPO=remote
        )
        calls = fakebin.calls()
        local_i = _index_of(calls, "borg init --encryption repokey /backup")
        remote_i = _index_of(calls, f"borg init --encryption repokey {remote}")
        assert -1 < local_i < remote_i < _index_of(calls, "up -d borg")
        assert "holds no earlier backups" in result.stdout

    def test_a_repository_that_is_there_is_left_alone(self, fakebin, tmp_path):
        self._update(fakebin, tmp_path, BORG_PASSPHRASE="synthetic")
        assert fakebin.has_call("borg info /backup")
        assert not fakebin.has_call("borg init")

    @pytest.mark.parametrize(
        "env", [{"BORG_PASSPHRASE": ""}, {"BORG_PASSPHRASE": "synthetic", "BACKUP_LOCAL_ENABLED": "False"}]
    )
    def test_a_tier_switched_off_gets_no_repository(self, fakebin, tmp_path, env):
        self._update(fakebin, tmp_path, self.NO_REPOSITORY, **env)
        assert not fakebin.has_call("borg init")

    def test_a_failure_is_reported_and_does_not_fail_the_update(self, fakebin, tmp_path):
        result = self._update(
            fakebin, tmp_path, self.NO_REPOSITORY, '*"borg init"*) exit 2 ;;', BORG_PASSPHRASE="synthetic"
        )
        assert "The Borg repository at /backup cannot be read and could not be made" in result.stdout
        assert fakebin.has_call("up -d borg")


class TestSkipBeat:
    """The database scheduler fires every periodic task that came due while beat
    was down the moment it starts, so a purge that fell due during the build
    unlinks files seconds after the recreate — files a rollback restores the rows
    for and cannot bring back. --skip-beat leaves beat stopped for whoever is
    verifying the update to start.
    """

    def test_beat_is_recreated_by_default(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert fakebin.has_call("--force-recreate web celery celery-beat")

    def test_skip_beat_leaves_it_stopped_and_says_so(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--skip-beat"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("stop web celery celery-beat"), "beat must still be stopped with the rest"
        started = [c for c in fakebin.calls() if " up " in c and "celery-beat" in c]
        assert not started, f"--skip-beat must not start celery-beat: {started}"
        assert fakebin.has_call("--force-recreate web celery")
        assert "up -d celery-beat" in result.stdout, "the operator is not told how to start beat"

    def test_skip_beat_applies_to_a_rollback(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--skip-beat"])
        assert result.returncode == 0, result.stderr
        started = [c for c in fakebin.calls() if " up " in c and "celery-beat" in c]
        assert not started, started


class TestSnapshotOwnership:
    @requires_gnu_stat
    def test_a_snapshot_taken_by_root_is_handed_to_the_tree_owner(self, fakebin, tmp_path):
        # Observed on a deployment: a root-run update left backups/pre-update-*
        # owned by root, which the deploy account can neither prune nor restore.
        _deploy(fakebin, tmp_path)
        fakebin.stub("id", body="echo 0")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        chowns = [i for i, c in enumerate(calls) if "chown -R" in c and "pre-update-" in c]
        assert chowns, calls
        # Once after the code archive and again after the dump: the dump lands
        # minutes later, and a single chown after the archive left it root-owned.
        dump_i = _index_of(calls, "pg_dump")
        assert dump_i > -1 and chowns[-1] > dump_i, f"no chown after the dump: chowns={chowns} dump={dump_i}"

    @requires_gnu_stat
    def test_a_named_snapshot_taken_by_root_is_handed_over_whole(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("id", body="echo 0")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--snapshot", "post-update"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        assert _index_of(calls, "pg_dump") < max(
            i for i, c in enumerate(calls) if "chown -R" in c and "post-update-" in c
        )

    def test_an_unprivileged_run_does_not_chown(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert not any("chown" in c and "pre-update-" in c for c in fakebin.calls())

    @requires_gnu_stat
    def test_the_installed_file_list_written_by_root_is_handed_to_the_tree_owner(self, fakebin, tmp_path):
        # Observed on a deployment: a root-run update left .epicurrents-files
        # owned by root, and a later run as the deployment account would die on
        # replacing it — after the overlay, the worst place to stop.
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        fakebin.stub("id", body="echo 0")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert any("chown" in c and ".epicurrents-files" in c for c in fakebin.calls()), fakebin.calls()

    @requires_gnu_stat
    @pytest.mark.skipif(shutil.which("flock") is None, reason="the lock needs flock")
    def test_what_a_root_run_leaves_in_backups_is_handed_to_the_tree_owner(self, fakebin, tmp_path):
        # The host agent runs as root under umask 077: the lock it created shut the deployment account out of every
        # later run, a rollback included.
        _deploy(fakebin, tmp_path)
        fakebin.stub("id", body="echo 0")
        (tmp_path / "backups").mkdir(exist_ok=True)
        (tmp_path / "backups" / ".borg-was-running").touch()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "backups" / ".update.lock").exists()
        for name in (".update.lock", ".borg-was-running", ".update-unfinished"):
            assert any(c.startswith("chown") and c.endswith(f"backups/{name}") for c in fakebin.calls()), name

    @pytest.mark.skipif(shutil.which("flock") is None, reason="the lock needs flock")
    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write any file")
    def test_a_lock_of_another_account_is_refused_with_the_way_out(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / "backups").mkdir(exist_ok=True)
        lock = tmp_path / "backups" / ".update.lock"
        lock.touch()
        lock.chmod(0o400)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert "sudo chown" in result.stderr and "backups/.update.lock" in result.stderr


class TestLinksUnderBackups:
    """backups/ belongs to the deployment account and the host agent runs
    update.sh as root, so a link that account left at any name in it must
    neither be written through nor read."""

    STAMP = "20300101-000000"

    def _deploy_with(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("id", body="echo 0")
        (tmp_path / "backups").mkdir(exist_ok=True)
        victim = tmp_path / "victim"
        victim.write_text("precious\n")
        return victim

    def _update(self, fakebin, tmp_path):
        return run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])

    @pytest.mark.skipif(shutil.which("flock") is None, reason="the lock needs flock")
    @pytest.mark.parametrize("dangling", [False, True])
    def test_a_linked_lock_is_refused(self, fakebin, tmp_path, dangling):
        victim = self._deploy_with(fakebin, tmp_path)
        target = tmp_path / "absent" if dangling else victim
        (tmp_path / "backups" / ".update.lock").symlink_to(target)
        result = self._update(fakebin, tmp_path)
        assert result.returncode != 0
        assert ".update.lock is not a plain file" in result.stderr
        assert victim.read_text() == "precious\n"
        assert not (tmp_path / "absent").exists()

    @pytest.mark.skipif(shutil.which("flock") is None, reason="the lock needs flock")
    def test_a_hard_linked_lock_is_refused(self, fakebin, tmp_path):
        # Opened, it would be handed to the deployment account, and the file it names with it.
        victim = self._deploy_with(fakebin, tmp_path)
        os.link(victim, tmp_path / "backups" / ".update.lock")
        result = self._update(fakebin, tmp_path)
        assert result.returncode != 0
        assert ".update.lock is a hard link" in result.stderr
        assert victim.read_text() == "precious\n"
        assert not any(c.startswith("chown") and c.endswith(".update.lock") for c in fakebin.calls())

    @requires_gnu_mv
    def test_a_link_at_the_borg_marker_is_replaced(self, fakebin, tmp_path):
        victim = self._deploy_with(fakebin, tmp_path)
        marker = tmp_path / "backups" / ".borg-was-running"
        marker.symlink_to(victim)
        fakebin.stub("docker", body=_docker_stub('*"manage.py migrate"*) exit 1 ;;'))
        self._update(fakebin, tmp_path)
        assert victim.read_text() == "precious\n"
        assert marker.is_file() and not marker.is_symlink()

    @requires_gnu_mv
    def test_a_link_at_the_unfinished_marker_is_replaced(self, fakebin, tmp_path):
        self._deploy_with(fakebin, tmp_path)
        marker = tmp_path / "backups" / ".update-unfinished"
        marker.symlink_to(tmp_path / "absent")
        fakebin.stub("docker", body=_docker_stub('*"--profile vendor build"*) exit 1 ;;'))
        self._update(fakebin, tmp_path)
        assert not (tmp_path / "absent").exists()
        assert not marker.is_symlink()
        assert marker.read_text().startswith("pre-update-")

    def test_a_linked_unfinished_marker_is_not_read_into_the_message(self, fakebin, tmp_path):
        victim = self._deploy_with(fakebin, tmp_path)
        (tmp_path / "backups" / ".update-unfinished").symlink_to(victim)
        result = self._update(fakebin, tmp_path)
        assert "refused=unfinished" in _progress(result)
        assert "precious" not in result.stdout + result.stderr

    def test_a_link_waiting_at_the_snapshot_name_stops_the_run(self, fakebin, tmp_path):
        self._deploy_with(fakebin, tmp_path)
        outside = tmp_path / "outside"
        outside.mkdir()
        fakebin.stub("date", body=f'case "$*" in *%H%M%S*) echo {self.STAMP} ;; *) /bin/date "$@" ;; esac')
        (tmp_path / "backups" / f"pre-update-{self.STAMP}").symlink_to(outside)
        result = self._update(fakebin, tmp_path)
        assert result.returncode != 0
        assert "Could not make the snapshot directory" in result.stderr
        assert list(outside.iterdir()) == []

    @requires_gnu_stat
    def test_a_snapshot_stays_roots_until_the_database_is_in_it(self, fakebin, tmp_path):
        # Handed over after the code archive, it let its new owner put a link at db.sql.gz while the dump was made.
        self._deploy_with(fakebin, tmp_path)
        assert self._update(fakebin, tmp_path).returncode == 0
        calls = fakebin.calls()
        chowns = [i for i, c in enumerate(calls) if c.startswith("chown") and "pre-update-" in c]
        assert chowns and chowns[0] > _index_of(calls, "pg_dump")

    @requires_gnu_stat
    def test_a_snapshot_whose_dump_was_interrupted_is_handed_over(self, fakebin, tmp_path):
        self._deploy_with(fakebin, tmp_path)
        fakebin.stub("cp", body='case "$1" in .env) exit 1 ;; esac; exec /bin/cp "$@"')
        result = self._update(fakebin, tmp_path)
        assert result.returncode != 0
        assert any(c.startswith("chown") and "pre-update-" in c for c in fakebin.calls())

    def test_a_link_at_the_manifest_is_not_appended_to(self, fakebin, tmp_path):
        victim = self._deploy_with(fakebin, tmp_path)
        plant = f'for d in backups/pre-update-*; do ln -sf "{victim}" "$d/MANIFEST"; done'
        fakebin.stub("docker", body=_docker_stub(f'*"manage.py migrate"*) {plant} ;;'))
        assert self._update(fakebin, tmp_path).returncode == 0
        assert victim.read_text() == "precious\n"

    @pytest.mark.parametrize("name", [".env", "db.sql.gz", "MANIFEST"])
    @pytest.mark.parametrize("named", [False, True])
    def test_a_snapshot_holding_a_link_is_not_restored(self, fakebin, tmp_path, name, named):
        self._deploy_with(fakebin, tmp_path)
        snap = TestRollback()._seed_snapshot(tmp_path)
        before = (tmp_path / ".env").read_text()
        secret = tmp_path / "secret"
        # Valid content, so that only the link is what is wrong with it.
        (snap / name).rename(secret)
        (snap / name).symlink_to(secret)
        args = ["--rollback", "--yes", *(["--snapshot", snap.name] if named else [])]
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
        assert result.returncode != 0
        assert "is a link" in result.stderr
        assert (tmp_path / ".env").read_text() == before
        assert not fakebin.has_call("stop web celery")

    @pytest.mark.parametrize(
        ("link_owner", "target_owner", "followed"), [(1000, 4242, False), (1000, 1000, True), (0, 4242, True)]
    )
    def test_a_linked_backups_directory(self, fakebin, tmp_path, link_owner, target_owner, followed):
        # A site may keep its snapshots on another disk. The link stands when root made it, or when it leads to a
        # directory the deployment account owns.
        self._deploy_with(fakebin, tmp_path)
        (tmp_path / "backups").rmdir()
        disk = tmp_path / "disk"
        disk.mkdir(mode=0o755)
        (tmp_path / "backups").symlink_to(disk)
        fakebin.stub(
            "stat",
            body=(
                'case "$*" in\n'
                f'  "-L -c %u ./backups") echo {target_owner} ;;\n'
                f'  "-c %u ./backups") echo {link_owner} ;;\n'
                '  "-c %u .") echo 1000 ;;\n'
                '  *) exec /usr/bin/stat "$@" ;;\n'
                "esac"
            ),
        )
        result = self._update(fakebin, tmp_path)
        if followed:
            assert result.returncode == 0, result.stderr
            assert list(disk.glob("pre-update-*"))
        else:
            assert result.returncode != 0
            assert "does not follow it" in result.stderr
            assert list(disk.iterdir()) == []
            assert disk.stat().st_mode & 0o777 == 0o755


class TestBackupsOutOfReach:
    """What a run finds out about backups/ before it stops anything."""

    #: rsync under the host agent, kept by SELinux from a backups/ without the deployment's label.
    DENIED = 'echo "rsync: send_files failed to open: Permission denied (13)" >&2; exit 23'

    def _refused_before_anything(self, fakebin, tmp_path, args):
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
        assert result.returncode != 0
        assert "rsync cannot read under ./backups" in result.stderr
        pattern = str((tmp_path / "backups").resolve()).replace(".", r"\.")
        assert f"container_file_t '{pattern}(/.*)?'" in result.stderr
        assert not any(" stop " in c for c in fakebin.calls())
        assert not (tmp_path / "update" / "maintenance.json").exists()

    def test_an_update_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync", body=self.DENIED)
        disk = tmp_path / "disk.v1"
        disk.mkdir()
        (tmp_path / "backups").symlink_to(disk)
        self._refused_before_anything(fakebin, tmp_path, ["--from", "repo", "--no-pull"])
        assert not list(disk.glob("pre-update-*"))

    def test_a_rollback_that_restores_code_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync", body=self.DENIED)
        TestRollback()._seed_snapshot(tmp_path, with_code=True)
        before = (tmp_path / ".env").read_text()
        self._refused_before_anything(fakebin, tmp_path, ["--rollback", "--yes"])
        assert (tmp_path / ".env").read_text() == before
        assert not fakebin.has_call("psql -v ON_ERROR_STOP=1 -U")

    def test_a_rollback_without_code_needs_no_rsync(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync", body=self.DENIED)
        TestRollback()._seed_snapshot(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read any directory")
    def test_a_rollback_by_an_account_that_cannot_read_backups_says_so(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        (tmp_path / "backups").chmod(0)
        try:
            result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        finally:
            (tmp_path / "backups").chmod(0o700)
        assert result.returncode != 0
        assert "cannot read ./backups" in result.stderr


class TestRootFlag:
    """The script derives its root from its own location, which is wrong for a
    copy run from outside the deployment: it resolves to the copy's parent and
    snapshots, syncs and locks the wrong tree. --root names the deployment.
    """

    def _deployment(self, tmp_path):
        deploy = tmp_path / "deploy"
        deploy.mkdir()
        deploy.chmod(0o777)
        make_env(deploy)
        (deploy / "docker-compose.yml").write_text("services: {}\n")
        return deploy

    def test_root_points_every_step_at_the_named_deployment(self, fakebin, tmp_path):
        deploy = self._deployment(tmp_path)
        agent = tmp_path / "agent"
        agent.mkdir()
        fakebin.stub("docker", body=DOCKER_PS_RUNNING)
        fakebin.stub("cp", body=REAL_CP)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=agent,
            args=["--root", str(deploy), "--from", "repo", "--no-pull", "--keep-lock"],
        )
        assert result.returncode == 0, result.stderr
        snapshots = list((deploy / "backups").glob("pre-update-*"))
        assert len(snapshots) == 1 and (snapshots[0] / "db.sql.gz").is_file(), snapshots
        assert (deploy / "update" / "maintenance.json").is_file()
        assert not (agent / "backups").exists(), "the snapshot landed beside the script instead of in the deployment"
        assert not (agent / "update").exists()

    def test_root_without_a_compose_file_is_refused(self, fakebin, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        make_env(elsewhere)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--root", str(elsewhere)])
        assert result.returncode != 0
        assert "does not look like a deployment" in result.stderr

    def test_root_that_does_not_exist_is_refused(self, fakebin, tmp_path):
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--root", str(tmp_path / "nope")])
        assert result.returncode != 0
        assert "no such directory" in result.stderr


class TestMaintenanceFlag:
    """update/maintenance.json is up for the whole run, so the platform can
    decline writes that a rollback would lose — the dump is taken in step 2 and
    the services keep running through the image build. A file rather than a row,
    because the rollback restores the database and would erase a row mid-way.
    """

    def test_the_flag_is_present_during_the_run_and_gone_after(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        seen = tmp_path / "flag-during-migrate.json"
        # The stub runs with the deployment as its working directory, so it can
        # copy the flag out while the script is between steps.
        fakebin.stub("docker", body=_docker_stub(f'*"manage.py migrate"*) /bin/cp update/maintenance.json "{seen}" ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        flag = json.loads(seen.read_text())
        assert flag["phase"] == "updating"
        assert flag["protocol"] == 1
        assert flag["job_id"] is None and flag["expected_until"] is None
        assert flag["since"].endswith("Z") and "T" in flag["since"]
        assert flag["message"]
        assert not (tmp_path / "update" / "maintenance.json").exists(), "the flag outlived a successful run"

    def test_the_flag_goes_up_before_the_code_snapshot(self, fakebin, tmp_path):
        # Step 0 is the first thing that touches the tree; the flag precedes it.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        assert body.index("write_maintenance_flag updating") < body.index('snap="$BACKUP_DIR/pre-update-$stamp"')

    def test_a_rollback_announces_itself_as_rolling_back(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--keep-lock"])
        assert result.returncode == 0, result.stderr
        assert _read_flag(tmp_path)["phase"] == "rolling_back"

    def test_keep_lock_leaves_the_flag_after_success(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--keep-lock"])
        assert result.returncode == 0, result.stderr
        assert _read_flag(tmp_path)["phase"] == "updating"

    def test_keep_lock_never_overwrites_a_flag_the_caller_wrote(self, fakebin, tmp_path):
        # A caller that manages the flag carries its own fields in it (a job id,
        # an expected end); the script's own flag would erase them.
        _deploy(fakebin, tmp_path)
        (tmp_path / "update").mkdir()
        theirs = '{"protocol": 1, "phase": "updating", "job_id": "abc", "since": "x", "expected_until": null, "message": "m"}\n'
        (tmp_path / "update" / "maintenance.json").write_text(theirs)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--keep-lock"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "update" / "maintenance.json").read_text() == theirs

    def test_a_flag_this_run_did_not_raise_is_a_refusal_without_keep_lock(self, fakebin, tmp_path):
        # It belongs to the host agent mid-job, or to a run that left the stack
        # stopped; either way a manual run must not go ahead over it.
        _deploy(fakebin, tmp_path)
        (tmp_path / "update").mkdir()
        flag = tmp_path / "update" / "maintenance.json"
        flag.write_text('{"phase": "rolling_back", "job_id": "old"}\n')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert "refused=locked" in _progress(result)
        assert json.loads(flag.read_text())["job_id"] == "old"
        assert not fakebin.has_call("stop -t 60 celery")

    def test_a_link_at_the_flag_name_is_replaced_not_written_through(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / "update").mkdir()
        victim = tmp_path / "victim"
        victim.write_text("precious\n")
        seen = tmp_path / "flag-during-migrate.json"
        fakebin.stub("docker", body=_docker_stub(f'*"manage.py migrate"*) /bin/cp update/maintenance.json "{seen}" ;;'))
        (tmp_path / "update" / "maintenance.json").symlink_to(victim)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--keep-lock"])
        # --keep-lock leaves a present flag alone; without it the link is a
        # foreign flag and refused. Either way the target is never written.
        assert victim.read_text() == "precious\n"
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert victim.read_text() == "precious\n"

    def test_a_failure_before_the_tree_changes_removes_the_flag(self, fakebin, tmp_path):
        # Nothing changed and the platform is still serving, so the flag would
        # only lock everyone out of a working deployment; the workers stopped
        # for the dump come back.
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"pg_dump"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert not fakebin.has_call("stop web celery")
        assert not (tmp_path / "update" / "maintenance.json").exists()
        assert fakebin.has_call("up -d celery celery-beat")
        assert not (tmp_path / "backups" / ".update-unfinished").exists()

    def test_a_rollback_takes_over_a_flag_a_failed_update_left(self, fakebin, tmp_path):
        # The failed update's own message sends the operator to --rollback; a
        # rollback refusing the flag that update left would strand them.
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        (tmp_path / "update").mkdir()
        (tmp_path / "update" / "maintenance.json").write_text('{"protocol": 1, "phase": "updating"}\n')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert "takes it over" in result.stdout
        assert not (tmp_path / "update" / "maintenance.json").exists()

    def test_a_failure_after_the_tree_changed_keeps_the_flag_and_blocks_a_retry(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"--profile vendor build"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert (tmp_path / "update" / "maintenance.json").exists()
        assert "--rollback --snapshot pre-update-" in result.stdout
        unfinished = (tmp_path / "backups" / ".update-unfinished").read_text().strip()
        assert unfinished.startswith("pre-update-")
        (tmp_path / "update" / "maintenance.json").unlink()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0 and "refused=unfinished" in _progress(result)

    def test_a_failure_after_the_stack_is_stopped_leaves_the_flag_and_says_so(self, fakebin, tmp_path):
        # The stack is down and not coming back on its own; the flag is what
        # tells anyone who reaches the platform why.
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"manage.py migrate"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        assert fakebin.has_call("stop web celery")
        assert _read_flag(tmp_path)["phase"] == "updating"
        assert "Leaving the maintenance flag in place" in result.stdout

    def test_a_failed_restore_leaves_the_flag(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"psql -v ON_ERROR_STOP=1 -U"*) cat >/dev/null; exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode != 0
        assert "restore FAILED" in result.stderr
        assert _read_flag(tmp_path)["phase"] == "rolling_back"

    def test_the_flag_directory_survives_both_directions(self):
        # The update overlay and the rollback replace both exclude update/, and
        # the code snapshot leaves it out, so neither direction can touch the flag.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        assert body.count("--exclude='/update/'") == 1, "archive overlay no longer excludes update/"
        assert body.count('--exclude="/update/"') == 1, "rollback replace no longer excludes update/"
        assert body.count('--exclude="./update"') == 1, "code snapshot no longer excludes update/"


class TestUpdateShProxyOverlay:
    """update.sh must select the same compose overlays bootstrap.sh brought the stack up with.

    If it does not, `up -d` sees the running caddy container as an orphan and the
    deployment loses its TLS terminator partway through an update.
    """

    def test_overlay_selected_when_proxy_domain_is_set(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, PROXY_DOMAIN="eeg.example.com")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--no-backup"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("docker-compose.proxy.yml")

    def test_overlay_omitted_when_proxy_domain_is_empty(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, PROXY_DOMAIN="")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", "--no-backup"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("docker-compose.proxy.yml")


class TestProxyAssetContinuity:
    """An archive update must not take the SPA offline while Django looks healthy.

    The bundles are served off bind mounts by caddy, and a running container
    holds the mount it started with. Replacing frontend/dist wholesale gives the
    new tree a new inode, leaves caddy pointed at the old one, and every asset
    404s — invisible to anyone with a warm cache, because the hashed bundles are
    served `immutable`. It shipped that way and the outage went a day unnoticed.
    """

    def test_dist_directories_are_emptied_not_replaced(self, fakebin, tmp_path):
        # The inode has to survive, or a caddy that is not restarted serves 404s.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        assert "-mindepth 1 -delete" in body
        replace = body.index("for d in frontend/dist frontend/viewer-dist; do")
        window = body[replace : replace + 700]
        assert "find" in window, "the dist directories are still being removed wholesale"

    def test_caddy_is_recreated_when_the_proxy_is_in_use(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, PROXY_DOMAIN="example.test")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("--force-recreate caddy")

    def test_caddy_is_not_touched_without_the_proxy_overlay(self, fakebin, tmp_path):
        # A deployment terminating TLS elsewhere has no caddy service, and
        # naming one would fail the step on an otherwise healthy update.
        _deploy(fakebin, tmp_path, PROXY_DOMAIN="")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("caddy")

    def test_the_database_is_still_never_recreated(self, fakebin, tmp_path):
        # Adding caddy to the recreate set widened it for the first time; the
        # property that actually matters is that db and redis stay untouched.
        _deploy(fakebin, tmp_path, PROXY_DOMAIN="example.test")
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        for call in [c for c in fakebin.calls() if "--force-recreate" in c]:
            assert " db" not in call and " redis" not in call, call

    def test_an_asset_is_verified_not_just_the_health_endpoint(self, fakebin, tmp_path):
        # /api/v1/health returns 200 from a deployment whose SPA cannot load at
        # all, so passing it is not evidence the update worked.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        assert "/assets/" in body
        health_at = body.index("api/v1/health")
        asset_at = body.index("Verifying the SPA bundle is servable")
        assert health_at < asset_at, "the asset check must follow the health check, not replace it"


class TestUpdateShViewerEdition:
    """The pinned viewer edition is checked every update and fetched only on drift."""

    def test_the_edition_is_checked_after_the_image_is_rebuilt(self, fakebin, tmp_path):
        # Production gives `vendor` no /code bind, so it reads the pin baked into the
        # image. Checking before the rebuild would install the edition the *previous*
        # pin named and never revisit it, which a pull that moves the pin makes routine.
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        check = _index_of(calls, "vendor_viewer --check")
        build = _index_of(calls, "--profile vendor build")
        assert check > -1, "the viewer pin must be checked on every update"
        assert -1 < build < check, f"expected the image build at {build} before the check at {check}"

    def test_the_edition_is_only_fetched_when_the_check_fails(self, fakebin, tmp_path):
        # The check is a local stamp comparison and the fetch is a multi-megabyte
        # download, so an update that finds a matching tree must not re-fetch it.
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        fetches = [call for call in fakebin.calls() if "vendor_viewer" in call and "--check" not in call]
        assert not fetches, f"expected no re-fetch when --check passes, got {fetches}"

    def test_the_edition_is_installed_unprivileged(self, fakebin, tmp_path):
        # viewer-dist is inside the code snapshot a rollback restores with rsync as the
        # deploy user, so root-owned files here would leave a tree it cannot overwrite.
        _deploy(fakebin, tmp_path)
        run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        call = next(c for c in fakebin.calls() if "vendor_viewer" in c)
        assert "--user 1000:1000" in call, call


class TestVendoringIsNotFatal:
    """The vendoring steps run after the services are stopped. A failure that
    aborted there left the stack down over an asset tree — observed on a
    deployment whose project names no Pyodide asset path — so each step now
    reports and the run goes on to recreate the stack and check its health.
    """

    def test_a_pyodide_failure_still_recreates_the_stack(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"vendor_pyodide"*) exit 1 ;;'))
        fakebin.stub("curl")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("--force-recreate web celery")
        assert fakebin.has_call("/api/v1/health")
        assert "Pyodide runtime was not vendored" in result.stdout
        assert "vendoring step(s) failed" in result.stdout, "the summary must repeat the failure"
        assert not (tmp_path / "update" / "maintenance.json").exists()

    def test_every_vendoring_step_is_attempted_after_one_fails(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"vendor_viewer"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("vendor_pyodide --check")
        assert fakebin.has_call("generate_compute_static")
        assert "viewer edition was not installed" in result.stdout

    def test_a_rollback_survives_a_vendoring_failure(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path, with_code=True)
        fakebin.stub("rsync")
        fakebin.stub("docker", body=_docker_stub('*"generate_compute_static"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("--force-recreate web celery")
        assert "Rollback complete" in result.stdout
        assert "lead fields were not generated" in result.stdout


def _real_openssl3():
    """Path of an OpenSSL 3 binary on this machine, or None.

    The harness PATH ends in the system directories, and macOS ships LibreSSL
    there, so the one test that exercises real Ed25519 verification looks for a
    Homebrew or distribution OpenSSL 3 explicitly.
    """
    candidates = ["/opt/homebrew/bin/openssl", "/usr/local/bin/openssl", shutil.which("openssl"), "/usr/bin/openssl"]
    for candidate in candidates:
        if not candidate or not os.access(candidate, os.X_OK):
            continue
        version = subprocess.run([candidate, "version"], capture_output=True, text=True, check=False).stdout
        if version.startswith("OpenSSL 3"):
            return candidate
    return None


class TestArchiveVerification:
    """A package is checked before a byte of it is extracted, and a refused one
    leaves no trace: no snapshot, no flag, no overlay. The signature binds the
    manifest, the manifest binds the tarball by hash, and the manifest says
    what the package is — version, project, plugins — so a package for the
    wrong deployment is refused before the snapshot rather than discovered
    from a broken stack.
    """

    def _signed(self, fakebin, tmp_path, **kwargs):
        _deploy(
            fakebin,
            tmp_path,
            **{k: v for k, v in kwargs.items() if k in ("EPICURRENTS_PROJECT", "EPICURRENTS_PLUGINS")},
        )
        key, pub = _sign_key(tmp_path)
        shutil.copy(pub, tmp_path / "RELEASE_KEY.pub")
        build = {k: v for k, v in kwargs.items() if k not in ("EPICURRENTS_PROJECT", "EPICURRENTS_PLUGINS")}
        archive = _build_package(tmp_path, sign_key=key, **build)
        fakebin.stub("rsync")
        fakebin.stub("openssl", body=OPENSSL_VERIFIES)
        return archive, key

    def test_a_signed_package_verifies_and_applies(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-signature", "--require-newer"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("pkeyutl -verify")
        assert "signature=verified" in _progress(result)
        assert "version=0.2.0" in _progress(result) and "installed=0.1.0" in _progress(result)
        assert fakebin.has_call("rsync")

    def test_the_signature_is_checked_before_anything_is_extracted(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path)
        calls = []
        run_script("update.sh", fakebin, cwd=tmp_path)
        calls = fakebin.calls()
        verify_i = _index_of(calls, "pkeyutl -verify")
        extract_i = next((i for i, c in enumerate(calls) if c.startswith("tar") and " -x" in c and " -C " in c), -1)
        assert -1 < verify_i < extract_i, f"verify={verify_i} extract={extract_i}"

    def test_a_refusal_names_its_reason_before_the_failure_line(self, fakebin, tmp_path):
        # The host agent keys on the token; the free text after ::failed= is for people.
        archive, _ = self._signed(fakebin, tmp_path)
        fakebin.stub("openssl", body=OPENSSL_REJECTS)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode != 0
        lines = _progress(result)
        assert "refused=signature" in lines
        assert lines.index("refused=signature") < next(i for i, l in enumerate(lines) if l.startswith("failed="))
        assert not _extracted_to_disk(fakebin)

    def test_a_package_that_is_not_newer_is_refused_by_name(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, installed_version="0.2.0")
        archive = _build_package(tmp_path)
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive), "--require-newer"]
        )
        assert result.returncode != 0
        assert "refused=version_not_newer" in _progress(result)

    def test_a_bad_signature_is_refused_and_nothing_is_touched(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path)
        fakebin.stub("openssl", body=OPENSSL_REJECTS)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "does NOT verify" in result.stderr
        assert any(line.startswith("failed=") for line in _progress(result))
        _nothing_touched(fakebin, tmp_path)

    def test_a_real_ed25519_signature_verifies_through_openssl(self, fakebin, tmp_path):
        # The stubs above answer for openssl; this one lets the real binary check
        # a signature the Python helper made, which is the pairing a deployment
        # host runs: cryptography signs on the packaging machine, OpenSSL 3
        # verifies on the host.
        openssl = _real_openssl3()
        if openssl is None:
            pytest.skip("no OpenSSL 3 on this machine")
        archive, _ = self._signed(fakebin, tmp_path)
        fakebin.stub("openssl", body=f'exec {openssl} "$@"')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stderr
        assert "signature=verified" in _progress(result)
        # And a flipped byte in the manifest is what a bad signature looks like.
        manifest = archive.with_name(archive.name + ".manifest.json")
        manifest.write_text(manifest.read_text().replace('"version": "0.2.0"', '"version": "0.2.1"'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode != 0
        assert "does NOT verify" in result.stderr

    def test_a_tampered_archive_fails_the_hash_check(self, fakebin, tmp_path):
        archive, _ = self._signed(fakebin, tmp_path)
        with archive.open("ab") as fh:
            fh.write(b"\0")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "does not match its manifest" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_an_unsigned_package_is_refused_when_a_signature_is_required(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, sign_key=None)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-signature"])
        assert result.returncode != 0
        assert "not signed" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_an_unsigned_package_is_refused_by_default(self, fakebin, tmp_path):
        # Signing is the default (review S-H11, owner's ruling): no flag, no key, no unsigned package.
        for release_key in (True, False):
            _deploy(fakebin, tmp_path, release_key=release_key)
            if not release_key:
                (tmp_path / "RELEASE_KEY.pub").unlink()
            archive = _build_package(tmp_path, sign_key=None)
            fakebin.stub("rsync")
            for args in ([], ["--archive", str(archive)]):
                result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
                assert result.returncode != 0
                assert "not signed" in result.stderr
                assert "refused=signature" in _progress(result)
                _nothing_touched(fakebin, tmp_path)
            shutil.rmtree(tmp_path / "update")
            shutil.rmtree(tmp_path / "pkg-tree")

    def test_an_unsigned_package_applies_with_a_warning_only_when_named_outside_the_spool(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _outside_spool(tmp_path, _build_package(tmp_path, sign_key=None))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert "not signed" in result.stdout
        assert "signature=unsigned" in _progress(result)

    def test_a_package_with_no_manifest_applies_only_on_the_explicit_waiver(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _build_package(tmp_path, manifest=False)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "No manifest" in result.stderr
        archive = _outside_spool(tmp_path, archive)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert "No manifest" in result.stdout
        assert "manifest=none" in _progress(result)
        # The version still comes out of the tarball itself.
        assert "version=0.2.0" in _progress(result)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--archive", str(archive), "--allow-unsigned", "--require-signature"],
        )
        assert result.returncode != 0
        assert "No manifest" in result.stderr

    def test_a_signed_package_without_a_key_on_the_host_is_refused_unless_waived(self, fakebin, tmp_path):
        archive, _ = self._signed(fakebin, tmp_path)
        (tmp_path / "RELEASE_KEY.pub").unlink()
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "no release key" in result.stderr
        # The refusal says how a closed site without a key gets one.
        assert "RELEASE_KEY.pub (see docs/operations.md)" in result.stderr
        archive = _outside_spool(tmp_path, archive)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert "no release key" in result.stdout
        assert "signature=unverifiable" in _progress(result)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--archive", str(archive), "--allow-unsigned", "--require-signature"],
        )
        assert result.returncode != 0
        assert "no release key" in result.stderr

    def test_release_key_names_the_key_to_verify_against(self, fakebin, tmp_path):
        _, key = self._signed(fakebin, tmp_path)
        (tmp_path / "RELEASE_KEY.pub").unlink()
        elsewhere = tmp_path / "keys" / "release.key.pub"
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--require-signature", "--release-key", str(elsewhere)]
        )
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"-inkey {elsewhere}")

    def test_a_host_that_cannot_verify_says_so(self, fakebin, tmp_path):
        # LibreSSL cannot do Ed25519 and neither can a python3 without
        # cryptography: the signature is reported as unverifiable. With a
        # release key present that is a refusal; --allow-unsigned applies the
        # package regardless, with the warning.
        archive, _ = self._signed(fakebin, tmp_path)
        fakebin.stub("openssl", body=OPENSSL_TOO_OLD)
        fakebin.stub("python3", exit_code=1)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "nothing on this host can check" in result.stderr
        assert "refused=signature" in _progress(result)
        archive = _outside_spool(tmp_path, archive)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert "nothing on this host can check" in result.stdout
        assert "signature=unverifiable" in _progress(result)

    def test_a_package_for_another_project_is_refused(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, EPICURRENTS_PROJECT="example", project="research")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "built for project 'research'" in result.stderr and "runs 'example'" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_a_base_package_over_a_project_deployment_is_refused(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, EPICURRENTS_PROJECT="example", project="")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "built for project '<none>'" in result.stderr

    def test_a_different_plugin_set_is_refused_and_order_does_not_matter(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, EPICURRENTS_PLUGINS="dicom,other", plugins="other,dicom")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        shutil.rmtree(tmp_path / "pkg-tree")
        _write_manifest(
            tmp_path / "update" / "epicurrents-test.tar.gz",
            version="0.2.0",
            plugins="dicom",
            sign_key=tmp_path / "keys" / "release.key",
        )
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "carries plugins 'dicom'" in result.stderr

    def test_a_package_needing_a_newer_updater_is_refused(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, min_updater_version=99)
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "needs update.sh version 99" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_require_newer_refuses_the_same_version_and_a_downgrade(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, version="0.1.0")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-newer"])
        assert result.returncode != 0
        assert "the same as the installed release" in result.stderr
        _nothing_touched(fakebin, tmp_path)
        shutil.rmtree(tmp_path / "pkg-tree")
        _write_manifest(
            tmp_path / "update" / "epicurrents-test.tar.gz", version="0.0.9", sign_key=tmp_path / "keys" / "release.key"
        )
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-newer"])
        assert result.returncode != 0
        assert "OLDER" in result.stderr

    def test_without_require_newer_the_same_version_is_a_warning(self, fakebin, tmp_path):
        self._signed(fakebin, tmp_path, version="0.1.0")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "the same as the installed release" in result.stdout

    def test_a_ten_sorts_after_a_nine(self, fakebin, tmp_path):
        # Numeric per component, not lexical: 0.1.10 is newer than 0.1.9.
        _deploy(fakebin, tmp_path, installed_version="0.1.9")
        _build_package(tmp_path, version="0.1.10")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-newer"])
        assert result.returncode == 0, result.stderr


class TestArchiveContents:
    """The member list is read before extraction and anything an overlay must
    not receive is refused: paths that escape the tree, links, a second
    top-level entry, and the files that belong to the deployment.
    """

    def test_a_symlink_member_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        tree = tmp_path / "pkg-tree" / "epicurrents-test"
        tree.mkdir(parents=True)
        (tree / "docker-compose.yml").write_text("services: {}\n")
        os.symlink("/etc/passwd", tree / "link")
        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir()
        subprocess.run(["/usr/bin/tar", "-czf", str(archive), "-C", str(tree.parent), tree.name], check=True)
        _sign(archive)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "symbolic or hard links" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_a_parent_reference_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        # GNU tar strips a leading ../ on its own; a hand-crafted archive does
        # not, so the member is written with Python's tarfile.
        import tarfile

        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir()
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo("epicurrents-test/docker-compose.yml")
            info.size = 0
            tf.addfile(info)
            info = tarfile.TarInfo("epicurrents-test/../escape")
            info.size = 0
            tf.addfile(info)
        _sign(archive)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "'..' component" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_two_top_level_entries_are_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        import tarfile

        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir()
        with tarfile.open(archive, "w:gz") as tf:
            for name in ("epicurrents-test/docker-compose.yml", "other/thing"):
                info = tarfile.TarInfo(name)
                info.size = 0
                tf.addfile(info)
        _sign(archive)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "exactly one top-level directory" in result.stderr

    def test_appledouble_members_are_named_as_the_cause(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        import tarfile

        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir()
        with tarfile.open(archive, "w:gz") as tf:
            for name in ("epicurrents-test/docker-compose.yml", "._epicurrents-test"):
                info = tarfile.TarInfo(name)
                info.size = 0
                tf.addfile(info)
        _sign(archive)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "COPYFILE_DISABLE" in result.stderr

    def test_deployment_owned_files_in_a_package_are_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, files={".env": "SECRET=1\n"})
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert ".env, .git/, backups/, update/ or .epicurrents-files" in result.stderr

    def test_a_package_packed_with_a_dot_prefix_is_accepted(self, fakebin, tmp_path):
        # `tar -C dir .` writes ./epicurrents-test/…; the one-directory rule
        # looks past the prefix.
        _deploy(fakebin, tmp_path)
        tree = tmp_path / "pkg-tree" / "epicurrents-test"
        tree.mkdir(parents=True)
        (tree / "docker-compose.yml").write_text("services: {}\n")
        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir()
        subprocess.run(["/usr/bin/tar", "-czf", str(archive), "-C", str(tree.parent), "."], check=True)
        _sign(archive)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr


class TestCheckArchive:
    """--check-archive runs every check an update runs and stops: it drives no
    container, extracts nothing and writes nothing, and reports what it found
    on ``::`` lines a caller can read.
    """

    def test_makes_no_state_change_and_needs_no_runtime(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _build_package(tmp_path)
        fakebin.remove("docker")
        fakebin.remove("podman")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stderr
        _nothing_touched(fakebin, tmp_path)
        assert not any(c.startswith(("docker", "podman")) for c in fakebin.calls())
        lines = _progress(result)
        assert "check=ok" in lines and "version=0.2.0" in lines and "installed=0.1.0" in lines
        assert f"archive={archive}" in lines
        assert "done" not in lines, "check mode is not an update; ::done belongs to one"

    def test_reports_what_the_tree_holds_that_the_package_does_not(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _build_package(tmp_path, files={"epicurrents/keep.py": ""})
        # In the tree under a directory the package populates, not in the package.
        (tmp_path / "epicurrents" / "stale.py").write_text("")
        # Protected, so not a candidate even though the package lacks it.
        (tmp_path / "static").mkdir()
        (tmp_path / "static" / "old.css").write_text("")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stderr
        assert "orphan_candidates=1" in _progress(result)
        assert "epicurrents/stale.py" in result.stdout
        assert "old.css" not in result.stdout

    def test_reports_an_unlisted_migration_as_one_the_update_removes(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _build_package(tmp_path, files={"maintenance/migrations/0002_new.py": ""})
        (tmp_path / "maintenance" / "migrations").mkdir(parents=True)
        (tmp_path / "maintenance" / "migrations" / "0002_stray.py").write_text("")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stderr
        assert "orphan_migrations=1" in _progress(result)
        assert (tmp_path / "maintenance" / "migrations" / "0002_stray.py").exists()

    def test_a_refusal_exits_nonzero_with_the_reason(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        archive = _build_package(tmp_path, version="0.1.0")
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive), "--require-newer"]
        )
        assert result.returncode != 0
        assert "same as the installed release" in result.stderr
        assert "check=ok" not in _progress(result)


class TestBundledConverters:
    """A package may add a converter but never drop one the deployment's image installs.

    The image installs every directory under bundled-converters/, so a package without
    one of them rebuilds an image that has lost a format: uploads of it fail and nothing
    names the cause. The package's set is read from the archive itself rather than its
    manifest, so an unsigned package with no manifest is held to the same rule.
    """

    CONVERTER = {"bundled-converters/converter-emg2edf/pyproject.toml": "[project]\nname = 'emg2edf'\n"}

    def _installed(self, tmp_path, name="converter-emg2edf"):
        checkout = tmp_path / "bundled-converters" / name
        checkout.mkdir(parents=True)
        (checkout / "pyproject.toml").write_text("[project]\n")

    def test_a_package_that_drops_a_converter_is_refused_before_anything_moves(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result)
        assert "converter-emg2edf" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_a_package_without_a_manifest_is_held_to_the_same_rule(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path)
        archive = _outside_spool(tmp_path, _build_package(tmp_path, manifest=False))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode != 0
        assert "converter-emg2edf" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_check_archive_reports_the_refusal(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path)
        archive = _build_package(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result)

    def test_a_package_that_keeps_the_converter_passes(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path)
        _build_package(tmp_path, files=self.CONVERTER)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_package_may_add_a_converter(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, files=self.CONVERTER)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_file_beside_the_checkouts_is_not_a_converter(self, fakebin, tmp_path):
        # The marker README every package ships sits in the same directory.
        _deploy(fakebin, tmp_path)
        (tmp_path / "bundled-converters").mkdir()
        (tmp_path / "bundled-converters" / "README.md").write_text("marker\n")
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr


def _plugin_files(*names):
    """Package files that make each named plugin present in the tree."""
    return {f"plugins/{name}/apps.py": "# app\n" for name in names}


def _env_plugins(env_file):
    """Every EPICURRENTS_PLUGINS line of an env file, in order."""
    return [line for line in env_file.read_text().splitlines() if "EPICURRENTS_PLUGINS=" in line]


class TestAdoptPlugins:
    """--adopt-plugins applies a package built with another plugin set and makes its list the deployment's.

    The plugin set is otherwise fixed: a package must carry exactly the plugins .env enables, so enabling one on
    a distribution has no other route. The new list is written to .env after the snapshot, which keeps the old
    one, so a rollback restores the plugin set together with the code that matches it.
    """

    def _apply(
        self,
        fakebin,
        tmp_path,
        *,
        deployed="dicom",
        packaged="hedscore,dicom",
        args=("--adopt-plugins",),
        files=None,
        env=None,
        **build,
    ):
        _deploy(
            fakebin,
            tmp_path,
            installed_version=build.pop("installed_version", "0.1.0"),
            EPICURRENTS_PLUGINS=deployed,
            **(env or {}),
        )
        archive = _build_package(
            tmp_path, plugins=packaged, files=_plugin_files(*packaged.split(",")) if files is None else files, **build
        )
        fakebin.stub("rsync")
        return archive, run_script("update.sh", fakebin, cwd=tmp_path, args=list(args))

    def test_without_the_flag_another_plugin_set_is_refused_and_the_message_names_it(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, args=())
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result)
        assert "--adopt-plugins" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_the_packages_list_replaces_the_deployments_in_its_own_order(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=hedscore,dicom"]
        assert "plugins_set=hedscore,dicom" in _progress(result)
        snapshot = next((tmp_path / "backups").glob("pre-update-*"))
        assert _env_plugins(snapshot / ".env") == ["EPICURRENTS_PLUGINS=dicom"], "the snapshot must hold the old list"

    def test_adopting_dicom_generates_the_uid_key_it_cannot_work_without(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, deployed="hedscore")
        assert result.returncode == 0, result.stderr
        keys = [line for line in (tmp_path / ".env").read_text().splitlines() if line.startswith("DICOM_UID_KEY=")]
        assert len(keys) == 1 and re.fullmatch(r"DICOM_UID_KEY=[A-Za-z0-9_-]{43}", keys[0])
        assert "DICOM_UID_KEY generated" in result.stdout + result.stderr
        # The key is a secret: the run says that it was made, never what it is.
        assert keys[0].split("=", 1)[1] not in result.stdout + result.stderr

    def test_a_uid_key_the_deployment_has_is_never_replaced(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, deployed="hedscore", env={"DICOM_UID_KEY": "the-key-in-use"})
        assert result.returncode == 0, result.stderr
        assert "DICOM_UID_KEY=the-key-in-use" in (tmp_path / ".env").read_text().splitlines()
        assert (tmp_path / ".env").read_text().count("DICOM_UID_KEY=") == 1
        assert "DICOM_UID_KEY generated" not in result.stdout + result.stderr

    def test_an_empty_uid_key_line_is_replaced_not_joined_by_a_second(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, deployed="hedscore", env={"DICOM_UID_KEY": ""})
        assert result.returncode == 0, result.stderr
        keys = [line for line in (tmp_path / ".env").read_text().splitlines() if line.startswith("DICOM_UID_KEY=")]
        assert len(keys) == 1 and len(keys[0]) > len("DICOM_UID_KEY=")

    def test_no_uid_key_is_generated_without_dicom(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, deployed="hedscore", packaged="hedscore,emg")
        assert result.returncode == 0, result.stderr
        assert "DICOM_UID_KEY" not in (tmp_path / ".env").read_text()

    def test_the_list_is_in_env_before_the_migrations_run(self, fakebin, tmp_path):
        # The migrate container reads .env, and the new plugin's tables come from its migrations.
        capture = tmp_path / "env-at-migrate"
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS="dicom")
        fakebin.stub("docker", body=_docker_stub(f'*"manage.py migrate"*) /bin/cp .env "{capture}" ;;'))
        _build_package(tmp_path, plugins="hedscore,dicom", files=_plugin_files("hedscore", "dicom"))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--adopt-plugins"])
        assert result.returncode == 0, result.stderr
        assert _env_plugins(capture) == ["EPICURRENTS_PLUGINS=hedscore,dicom"]

    def test_a_plugin_may_be_dropped_and_its_tables_are_said_to_stay(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, deployed="dicom,hedscore", packaged="dicom")
        assert result.returncode == 0, result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=dicom"]
        assert "hedscore" in result.stdout and "tables" in result.stdout

    def test_the_same_version_is_accepted_for_a_plugin_change(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, installed_version="0.2.0", version="0.2.0")
        assert result.returncode == 0, result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=hedscore,dicom"]

    def test_a_missing_key_is_appended_and_duplicates_collapse_to_one_line(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        env = tmp_path / ".env"
        env.write_text(env.read_text().replace("EPICURRENTS_PLUGINS=\n", "") + "KEEP=1")
        _build_package(tmp_path, plugins="dicom", files=_plugin_files("dicom"))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--adopt-plugins"])
        assert result.returncode == 0, result.stderr
        assert _env_plugins(env) == ["EPICURRENTS_PLUGINS=dicom"]
        assert "KEEP=1\n" in env.read_text()

        shutil.rmtree(tmp_path / "pkg-tree")
        shutil.rmtree(tmp_path / "update")
        shutil.rmtree(tmp_path / "backups")
        env.write_text(env.read_text() + "export EPICURRENTS_PLUGINS=dicom\n")
        _build_package(tmp_path, version="0.3.0", plugins="hedscore", files=_plugin_files("hedscore"))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--adopt-plugins"])
        assert result.returncode == 0, result.stderr
        assert _env_plugins(env) == ["EPICURRENTS_PLUGINS=hedscore"]

    def test_env_keeps_its_mode(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS="dicom")
        (tmp_path / ".env").chmod(0o600)
        _build_package(tmp_path, plugins="hedscore,dicom", files=_plugin_files("hedscore", "dicom"))
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--adopt-plugins"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600

    def test_a_package_without_a_manifest_cannot_name_its_plugins(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, manifest=False)
        assert result.returncode != 0
        assert "refused=manifest" in _progress(result)
        _nothing_touched(fakebin, tmp_path)

    def test_a_plugin_the_archive_does_not_carry_is_refused(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, files=_plugin_files("dicom"))
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result) and "hedscore" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_a_name_env_cannot_hold_is_refused(self, fakebin, tmp_path):
        _, result = self._apply(fakebin, tmp_path, packaged="dicom,no-such.plugin", files=_plugin_files("dicom"))
        assert result.returncode != 0
        assert "refused=manifest" in _progress(result)
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=dicom"]
        _nothing_touched(fakebin, tmp_path)

    def test_check_archive_reports_the_change_and_touches_nothing(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS="dicom")
        archive = _build_package(tmp_path, plugins="hedscore,dicom", files=_plugin_files("hedscore", "dicom"))
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive), "--adopt-plugins"]
        )
        assert result.returncode == 0, result.stderr
        assert "plugins_set=hedscore,dicom" in _progress(result)
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=dicom"]

    def test_repo_mode_has_its_own_route(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--adopt-plugins"])
        assert result.returncode != 0 and "enable_plugin.sh" in result.stderr


class TestCarriedPlugins:
    """A package naming the plugins it carries applies over any deployment enabling some of them.

    The deployment's EPICURRENTS_PLUGINS decides which run and is never written; an enabled plugin the package
    lacks is refused, whether the manifest or the archive is what lacks it.
    """

    def _apply(self, fakebin, tmp_path, *, deployed, carried, files=None, args=()):
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS=deployed)
        _build_package(
            tmp_path,
            carried_plugins=carried,
            files=_plugin_files(*[name for name in carried.split(",") if name]) if files is None else files,
        )
        fakebin.stub("rsync")
        return run_script("update.sh", fakebin, cwd=tmp_path, args=list(args))

    def test_a_package_carrying_more_than_the_deployment_enables_applies_and_leaves_env_alone(self, fakebin, tmp_path):
        result = self._apply(fakebin, tmp_path, deployed="dicom", carried="acc,dicom,hedscore")
        assert result.returncode == 0, result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=dicom"]
        assert not any(line.startswith("plugins_set=") for line in _progress(result))

    def test_a_deployment_enabling_none_takes_a_package_that_carries_some(self, fakebin, tmp_path):
        result = self._apply(fakebin, tmp_path, deployed="", carried="acc,dicom")
        assert result.returncode == 0, result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS="]

    def test_an_enabled_plugin_the_manifest_does_not_name_is_refused_by_name(self, fakebin, tmp_path):
        result = self._apply(fakebin, tmp_path, deployed="dicom,hedscore", carried="acc,dicom")
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result)
        assert "hedscore" in result.stderr and "EPICURRENTS_PLUGINS" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_an_enabled_plugin_the_archive_lacks_is_refused_though_the_manifest_names_it(self, fakebin, tmp_path):
        result = self._apply(
            fakebin, tmp_path, deployed="dicom,hedscore", carried="dicom,hedscore", files=_plugin_files("dicom")
        )
        assert result.returncode != 0
        assert "refused=incompatible" in _progress(result) and "hedscore" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_adopt_plugins_is_refused_since_env_decides(self, fakebin, tmp_path):
        result = self._apply(fakebin, tmp_path, deployed="dicom", carried="dicom,hedscore", args=["--adopt-plugins"])
        assert result.returncode != 0
        assert "refused=manifest" in _progress(result) and "EPICURRENTS_PLUGINS" in result.stderr
        assert _env_plugins(tmp_path / ".env") == ["EPICURRENTS_PLUGINS=dicom"]
        _nothing_touched(fakebin, tmp_path)


class TestRollbackLeavesNoMissingPlugin:
    """A rollback is refused when the .env it leaves in force enables a plugin the code it leaves lacks.

    The platform refuses to boot with a plugin directory it cannot find, so such a rollback ends in a stack that
    does not start. A full rollback is checked against the snapshot's .env and code, --code-only against the
    current .env and the snapshot's code, --config-only against the snapshot's .env and the current tree.
    """

    def _snapshot(self, tmp_path, *, env_plugins, code_plugins=None, name="pre-update-20200101-000000"):
        snap = tmp_path / "backups" / name
        snap.mkdir(parents=True)
        with gzlib.open(snap / "db.sql.gz", "wt") as fh:
            fh.write("-- dump\nSELECT 1;\n")
        (snap / ".env").write_text(f"HOST_PORT=8000\nEPICURRENTS_PLUGINS={env_plugins}\n")
        (snap / "migrations.txt").write_text("")
        if code_plugins is not None:
            tree = tmp_path / f"{name}-tree"
            tree.mkdir()
            (tree / "docker-compose.yml").write_text("services: {}\n")
            for plugin in code_plugins:
                (tree / "plugins" / plugin).mkdir(parents=True)
                (tree / "plugins" / plugin / "apps.py").write_text("# app\n")
            # A same-named directory deeper in the tree is not the plugin.
            (tree / "frontend" / "src" / "plugins" / "hedscore").mkdir(parents=True)
            (tree / "frontend" / "src" / "plugins" / "hedscore" / "index.ts").write_text("//\n")
            subprocess.run(["/usr/bin/tar", "-czf", str(snap / "code.tar.gz"), "-C", str(tree), "."], check=True)
        return snap

    def _refused_untouched(self, fakebin, tmp_path, result, env_before):
        assert result.returncode != 0
        assert "hedscore" in result.stderr
        assert not fakebin.has_call("psql -v ON_ERROR_STOP=1 -U") and not fakebin.has_call("--force-recreate")
        assert not fakebin.has_call("stop web")
        assert not (tmp_path / "update" / "maintenance.json").exists()
        assert (tmp_path / ".env").read_text() == env_before

    def test_a_full_rollback_to_a_snapshot_whose_env_outruns_its_code_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS="dicom,hedscore")
        fakebin.stub("rsync")
        self._snapshot(tmp_path, env_plugins="dicom,hedscore", code_plugins=["dicom"])
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        self._refused_untouched(fakebin, tmp_path, result, before)

    def test_a_full_rollback_whose_snapshot_carries_the_plugins_proceeds(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync")
        self._snapshot(tmp_path, env_plugins="dicom,hedscore", code_plugins=["dicom", "hedscore"])
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr

    def test_a_snapshot_without_code_is_checked_against_the_tree(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._snapshot(tmp_path, env_plugins="hedscore")
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        self._refused_untouched(fakebin, tmp_path, result, before)
        (tmp_path / "plugins" / "hedscore").mkdir(parents=True)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr

    def test_code_only_checks_the_current_env_against_the_snapshots_code(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, EPICURRENTS_PLUGINS="hedscore")
        fakebin.stub("rsync")
        self._snapshot(tmp_path, env_plugins="", code_plugins=[])
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        self._refused_untouched(fakebin, tmp_path, result, before)
        assert "without --code-only" in result.stderr

    def test_a_name_in_env_is_never_globbed(self, fakebin, tmp_path):
        # An unquoted expansion of '*' would match plugins/ itself in the working directory and pass the check.
        _deploy(fakebin, tmp_path)
        (tmp_path / "plugins").mkdir()
        self._snapshot(tmp_path, env_plugins="*")
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode != 0 and "enabling *" in result.stderr
        assert (tmp_path / ".env").read_text() == before

    def test_config_only_checks_the_snapshots_env_against_the_tree(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._snapshot(tmp_path, env_plugins="hedscore", name="pre-configure-20200101-000000")
        before = (tmp_path / ".env").read_text()
        args = ["--rollback", "--yes", "--config-only", "--snapshot", snap.name]
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
        self._refused_untouched(fakebin, tmp_path, result, before)
        (tmp_path / "plugins" / "hedscore").mkdir(parents=True)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=args)
        assert result.returncode == 0, result.stderr


class TestEnvAdditions:
    """A package's env-additions name the settings its release introduces. Applying it appends to .env each
    one introduced after the release being replaced that .env lacks, after the snapshot that keeps the old
    file, and never touches a value .env holds or a key an update must not write.
    """

    @staticmethod
    def _apply(fakebin, tmp_path, additions, *, args=()):
        archive = _build_package(tmp_path, files={"env-additions": additions})
        fakebin.stub("rsync")
        return archive, run_script("update.sh", fakebin, cwd=tmp_path, args=list(args))

    def test_a_setting_introduced_after_the_installed_release_is_appended_with_its_comment(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _, result = self._apply(fakebin, tmp_path, "# header\n0.2.0|NEW_LIMIT_DAYS|30|Why the release needs it.\n")
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert "# Why the release needs it.\nNEW_LIMIT_DAYS=30\n" in env
        assert "# Added by the update to 0.2.0" in env
        assert "env_added=NEW_LIMIT_DAYS" in _progress(result)
        snapshot = next((tmp_path / "backups").glob("pre-update-*"))
        assert "NEW_LIMIT_DAYS" not in (snapshot / ".env").read_text(), "the snapshot must hold the .env before it"

    def test_a_value_env_already_holds_is_left_alone(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, NEW_LIMIT_DAYS="7")
        _, result = self._apply(fakebin, tmp_path, "0.2.0|NEW_LIMIT_DAYS|30|c\n")
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert "NEW_LIMIT_DAYS=7" in env and "NEW_LIMIT_DAYS=30" not in env

    def test_a_value_written_with_spaces_is_left_alone(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        with (tmp_path / ".env").open("a") as env:
            env.write("NEW_LIMIT_DAYS = 7\n")
        _, result = self._apply(fakebin, tmp_path, "0.2.0|NEW_LIMIT_DAYS|30|c\n")
        assert result.returncode == 0, result.stderr
        assert "NEW_LIMIT_DAYS=30" not in (tmp_path / ".env").read_text()

    def test_an_empty_value_is_written_empty(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _, result = self._apply(fakebin, tmp_path, "0.2.0|NEW_LIMIT_DAYS||Why.\n")
        assert result.returncode == 0, result.stderr
        assert "# Why.\nNEW_LIMIT_DAYS=\n" in (tmp_path / ".env").read_text()

    def test_a_commented_out_key_counts_as_absent(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        with (tmp_path / ".env").open("a") as env:
            env.write("# NEW_LIMIT_DAYS=\n")
        _, result = self._apply(fakebin, tmp_path, "0.2.0|NEW_LIMIT_DAYS|30|c\n")
        assert result.returncode == 0, result.stderr
        assert "\nNEW_LIMIT_DAYS=30\n" in (tmp_path / ".env").read_text()

    def test_a_setting_introduced_by_the_installed_release_or_earlier_is_not_added(self, fakebin, tmp_path):
        # Its absence is the operator's doing: the installed release already shipped it.
        _deploy(fakebin, tmp_path, installed_version="0.2.0")
        archive = _build_package(tmp_path, version="0.3.0", files={"env-additions": "0.2.0|OLD_SETTING|1|c\n"})
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert archive.exists() and "OLD_SETTING" not in (tmp_path / ".env").read_text()

    def test_keys_an_update_never_writes_and_unreadable_entries_are_skipped(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        additions = "0.2.0|SECRET_KEY|x|c\n0.2.0|PROXY_DOMAIN|evil.example|c\n0.2.0|SPACED|a b|c\n0.2.0|GOOD|1|c\n"
        _, result = self._apply(fakebin, tmp_path, additions)
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert "GOOD=1" in env
        assert "SECRET_KEY=x" not in env and "evil.example" not in env and "SPACED" not in env
        assert "an update never writes that key" in result.stdout + result.stderr

    @pytest.mark.parametrize("key", ["OIDC_ENABLED", "EMAIL_HOST", "FRONTEND_URL"])
    def test_a_shell_only_key_env_lacks_is_not_added(self, fakebin, tmp_path, key):
        _deploy(fakebin, tmp_path)
        assert f"{key}=" not in (tmp_path / ".env").read_text()
        _, result = self._apply(fakebin, tmp_path, f"0.2.0|{key}|planted|c\n0.2.0|GOOD|1|c\n")
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert "GOOD=1" in env and key not in env
        assert f"Ignoring {key} in env-additions: it is set from a shell only" in result.stdout + result.stderr
        assert "env_added=GOOD" in _progress(result)

    def test_a_key_declared_twice_is_written_once(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _, result = self._apply(fakebin, tmp_path, "0.2.0|TWICE|1|c\n0.2.0|TWICE|2|c\n")
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").read_text().count("TWICE=") == 1

    def test_an_env_without_a_final_newline_keeps_its_last_line(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        env_file = tmp_path / ".env"
        env_file.write_text(env_file.read_text().rstrip("\n") + "\nLAST_LINE=kept")
        _, result = self._apply(fakebin, tmp_path, "0.2.0|NEW_LIMIT_DAYS|30|c\n")
        assert result.returncode == 0, result.stderr
        assert "LAST_LINE=kept\n" in env_file.read_text()

    def test_the_archive_check_reports_the_additions_and_writes_nothing(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        before = (tmp_path / ".env").read_text()
        archive = _build_package(tmp_path, files={"env-additions": "0.2.0|NEW_LIMIT_DAYS|30|c\n"})
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--check-archive", str(archive)])
        assert result.returncode == 0, result.stderr
        assert "env_adds=NEW_LIMIT_DAYS" in _progress(result)
        assert (tmp_path / ".env").read_text() == before

    def test_the_never_written_pattern_is_the_packagers(self):
        script = (SCRIPTS_DIR / "update.sh").read_text()
        declared = re.search(r"^ENV_NEVER_ADD='([^']*)'$", script, re.MULTILINE).group(1)
        namespace = runpy.run_path(str(RELEASE_SIGN))
        assert declared == namespace["ENV_NEVER_ADD"]


class TestOrphanPruning:
    """After the overlay, what the previous package shipped and the new one does
    not is removed — and only that. The first update with a file list records
    it and deletes nothing, because there is no previous list to subtract from.
    """

    def _installed(self, tmp_path, *files):
        for rel in files:
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("old")
        (tmp_path / ".epicurrents-files").write_text("\n".join(sorted(files)) + "\n")

    def test_the_first_update_records_the_list_and_deletes_nothing(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / "epicurrents" / "gone.py").write_text("old")
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "epicurrents" / "gone.py").exists()
        assert "starts with the next update" in result.stdout
        recorded = (tmp_path / ".epicurrents-files").read_text().splitlines()
        assert "FILELIST" in recorded and "epicurrents/version.py" in recorded

    def test_the_next_update_prunes_old_minus_new_only(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(
            tmp_path,
            "epicurrents/version.py",
            "epicurrents/dropped/__init__.py",
            "epicurrents/dropped/tasks.py",
            "recordings/migrations/0009_removed.py",
            "docker-compose.yml",
        )
        (tmp_path / "docker-compose.override.yml").write_text("operator")  # never listed
        (tmp_path / "epicurrents" / "generated.bin").write_text("runtime")  # never listed
        _build_package(tmp_path, files={"recordings/migrations/0009_replacement.py": ""})
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "epicurrents" / "dropped").exists(), "the emptied package directory was not removed"
        assert not (tmp_path / "recordings" / "migrations" / "0009_removed.py").exists()
        assert (tmp_path / "epicurrents" / "version.py").exists()
        assert (tmp_path / "docker-compose.override.yml").exists(), "an operator file was pruned"
        assert (tmp_path / "epicurrents" / "generated.bin").exists(), "an unlisted file was pruned"
        assert "Pruned 3 file(s)" in result.stdout
        assert (tmp_path / ".epicurrents-files").read_text().splitlines() == sorted(
            ["FILELIST", "docker-compose.yml", "epicurrents/version.py", "recordings/migrations/0009_replacement.py"]
        )

    def test_protected_paths_are_never_pruned_even_when_listed(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(
            tmp_path,
            "epicurrents/version.py",
            "static/old.css",
            "frontend/vendor/pyodide/x.wasm",
            "recordings/converters/vendored/bin",
            "projects/mine/models.py",
            "update/README.md",
            "local/notes.md",
        )
        (tmp_path / "projects" / "mine" / ".git").mkdir()
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        for rel in (
            "static/old.css",
            "frontend/vendor/pyodide/x.wasm",
            "recordings/converters/vendored/bin",
            "projects/mine/models.py",
            "update/README.md",
            "local/notes.md",
        ):
            assert (tmp_path / rel).exists(), f"{rel} was pruned"
        assert "Pruned 0 file(s)" in result.stdout

    def test_a_copied_project_is_the_packages_and_is_pruned(self, fakebin, tmp_path):
        # Without a .git the project tree came from a package, so a file the new
        # package dropped goes.
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path, "epicurrents/version.py", "projects/mine/old.py")
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "projects" / "mine" / "old.py").exists()

    def test_a_package_without_a_list_prunes_nothing_and_says_so(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._installed(tmp_path, "epicurrents/version.py", "epicurrents/dropped.py")
        _build_package(tmp_path, filelist=False)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "epicurrents" / "dropped.py").exists()
        assert "no FILELIST" in result.stdout

    def test_an_unlisted_migration_is_removed_even_on_the_first_listed_update(self, fakebin, tmp_path):
        # Left by a build from before file lists, so no list names it; Django would
        # load it beside the package's own and refuse to migrate with two leaves.
        _deploy(fakebin, tmp_path)
        migrations = tmp_path / "maintenance" / "migrations"
        migrations.mkdir(parents=True)
        (migrations / "0002_stray.py").write_text("old")
        (migrations / "notes.txt").write_text("not a module")
        (tmp_path / "projects" / "mine" / "migrations").mkdir(parents=True)
        (tmp_path / "projects" / "mine" / "migrations" / "0001_local.py").write_text("not shipped into")
        _build_package(
            tmp_path,
            files={"maintenance/migrations/__init__.py": "", "maintenance/migrations/0002_new.py": ""},
        )
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (migrations / "0002_stray.py").exists()
        assert (migrations / "notes.txt").exists()
        assert (tmp_path / "projects" / "mine" / "migrations" / "0001_local.py").exists()
        assert "maintenance/migrations/0002_stray.py" in result.stdout
        assert "migrations_pruned=1" in _progress(result)

    def test_the_migration_prune_follows_the_snapshot(self):
        # The snapshot keeps the tree as it was, so a rollback puts the old
        # release back with what it ran beside.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        update = body.split('snap="$BACKUP_DIR/pre-update-$stamp"', 1)[1]
        assert update.index('prune_unlisted_migrations "$src/FILELIST"') > update.index('emit "step=backup"')

    def test_the_installed_list_travels_with_the_code_snapshot(self):
        # A root file, so the snapshot's `tar -C . .` carries it and a rollback
        # restores it with the code it describes; the excludes must not name it.
        body = (SCRIPTS_DIR / "update.sh").read_text()
        assert 'INSTALLED_FILELIST="./.epicurrents-files"' in body
        assert ".epicurrents-files" not in body.split("snapshot_code()")[1].split("}")[0]


class TestProgressLines:
    """A caller that tees the output follows the ``::`` lines: which step is
    running, when the snapshot is complete (the point past which a rollback
    is well defined), whether the health check passed, and how the run ended.
    """

    def test_an_update_reports_its_steps_in_order_and_ends_with_done(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        fakebin.stub("curl")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        lines = _progress(result)
        steps = [line for line in lines if line.startswith("step=")]
        assert steps == [
            "step=check",
            "step=snapshot",
            "step=backup",
            "step=acquire",
            "step=build",
            "step=stop",
            "step=migrate",
            "step=static",
            "step=vendor",
            "step=recreate",
            "step=health",
        ], steps
        snapshot = next(line for line in lines if line.startswith("snapshot="))
        assert snapshot.startswith("snapshot=./backups/pre-update-")
        # The snapshot is complete before the tree is touched: a failure from
        # step=acquire on always has one to roll back to.
        assert lines.index(snapshot) > lines.index("step=backup")
        assert lines.index(snapshot) < lines.index("step=acquire")
        assert "health=ok" in lines
        assert lines[-1] == "done"

    def test_a_failed_health_check_is_reported_on_a_line(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("curl", exit_code=1)
        # The script polls for two minutes before it gives up; the waiting is not under test.
        fakebin.stub("sleep")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        # A failed health check is a failed run: a caller that keys on the exit
        # status must not read it as success.
        assert result.returncode != 0
        assert "health=failed" in _progress(result)
        assert "done" not in _progress(result)

    def test_a_failure_before_the_snapshot_completes_reports_no_snapshot(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub('*"pg_dump"*) exit 1 ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode != 0
        lines = _progress(result)
        assert not any(line.startswith("snapshot=") for line in lines)
        assert any(line.startswith("failed=") for line in lines)
        assert "done" not in lines

    def test_a_rollback_reports_its_steps(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path, with_code=True)
        fakebin.stub("rsync")
        fakebin.stub("curl")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        steps = [line for line in _progress(result) if line.startswith("step=")]
        assert steps == [
            "step=stop",
            "step=restore-db",
            "step=restore-env",
            "step=restore-code",
            "step=build",
            "step=static",
            "step=vendor",
            "step=recreate",
            "step=health",
        ], steps
        assert _progress(result)[-1] == "done"


class TestNamedSnapshots:
    """--snapshot LABEL takes a snapshot and exits; --rollback --snapshot NAME
    restores that one. A snapshot named for its purpose is what a caller takes
    before rolling back, and the name is what keeps --rollback from picking it
    in place of the pre-update one.
    """

    def test_snapshot_mode_writes_a_complete_snapshot_and_changes_nothing_else(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--snapshot", "post-update"])
        assert result.returncode == 0, result.stderr
        snaps = list((tmp_path / "backups").glob("post-update-*"))
        assert len(snaps) == 1, snaps
        snap = snaps[0]
        assert (snap / "code.tar.gz").is_file() and (snap / "db.sql.gz").is_file() and (snap / ".env").is_file()
        manifest = (snap / "MANIFEST").read_text()
        assert "mode=snapshot" in manifest and "label=post-update" in manifest and "version=0.1.0" in manifest
        lines = _progress(result)
        assert f"snapshot=./backups/{snap.name}" in lines and lines[-1] == "done"
        assert not fakebin.has_call("stop web"), "a snapshot stops nothing"
        assert not fakebin.has_call("--force-recreate")
        assert not (tmp_path / "update" / "maintenance.json").exists()
        assert f"--rollback --snapshot {snap.name}" in result.stdout

    def test_a_label_is_validated(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--snapshot", "../escape"])
        assert result.returncode != 0
        assert "a label is letters" in result.stderr
        assert not (tmp_path / "backups").exists()

    def test_snapshot_does_not_combine_with_an_update_source(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--snapshot", "x", "--from", "repo"])
        assert result.returncode != 0
        assert "does not combine" in result.stderr

    def test_rollback_ignores_named_snapshots_by_default(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        newer = tmp_path / "backups" / "post-update-20990101-000000"
        newer.mkdir()
        with gzlib.open(newer / "db.sql.gz", "wt") as fh:
            fh.write("-- post\n")
        (newer / ".env").write_text("DJANGO_MODE=production\nHOST_PORT=8000\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        assert "Rolling back to pre-update-20200101-000000" in result.stdout

    def test_rollback_restores_the_named_snapshot(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        TestRollback()._seed_snapshot(tmp_path)
        named = tmp_path / "backups" / "post-update-20990101-000000"
        named.mkdir()
        with gzlib.open(named / "db.sql.gz", "wt") as fh:
            fh.write("-- the named one\n")
        (named / ".env").write_text("DJANGO_MODE=production\nHOST_PORT=8000\nNAMED=1\n")
        capture = tmp_path / "restore-stdin.sql"
        fakebin.stub("docker", body=_docker_stub(f'*" exec "*psql*) cat > "{capture}" ;;'))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--snapshot", named.name])
        assert result.returncode == 0, result.stderr
        assert "-- the named one" in capture.read_text()
        assert "NAMED=1" in (tmp_path / ".env").read_text()

    def test_a_missing_or_incomplete_named_snapshot_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--snapshot", "nope"])
        assert result.returncode != 0
        assert "No snapshot named nope" in result.stderr
        half = tmp_path / "backups" / "post-update-1"
        half.mkdir(parents=True)
        (half / ".env").write_text("HOST_PORT=8000\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--snapshot", half.name])
        assert result.returncode != 0
        assert "incomplete" in result.stderr
        assert not fakebin.has_call("psql")

    def test_a_snapshot_name_is_a_bare_directory_name(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--snapshot", "../x"])
        assert result.returncode != 0
        assert "names a directory under" in result.stderr


class TestCodeOnlyRollback:
    """--rollback --code-only restores the code and rebuilds, keeping the
    database and .env, and only while the migrations the database records as
    applied are the ones the snapshot recorded — checked before anything is
    touched, and refused by name so a caller can key on it.
    """

    def _seed(self, tmp_path, *, migrations="", with_code=True, record=True):
        snap = TestRollback()._seed_snapshot(tmp_path, with_code=with_code)
        if record:
            (snap / "migrations.txt").write_text(migrations)
        return snap

    def _psql_answers(self, lines: str):
        """A docker stub whose `exec … psql` prints ``lines`` (the applied migrations)."""
        return _docker_stub(f"*\" psql \"*) cat >/dev/null 2>&1; printf '{lines}' ;;")

    def test_restores_the_code_and_leaves_the_database_and_env_alone(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=self._psql_answers("a.0001\\n"))
        fakebin.stub("rsync")
        self._seed(tmp_path, migrations="a.0001\n")
        env_before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        assert result.returncode == 0, result.stderr
        lines = _progress(result)
        assert "step=restore-code" in lines and "step=build" in lines and "restored=0.1.0" in lines
        assert "step=restore-db" not in lines and "step=restore-env" not in lines
        assert not any("psql -v ON_ERROR_STOP=1 -U" in c for c in fakebin.calls())
        assert (tmp_path / ".env").read_text() == env_before
        assert "the database and .env were kept" in result.stdout
        assert lines[-1] == "done"

    def test_refuses_when_a_migration_was_applied_since_the_snapshot(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=self._psql_answers("a.0001\\na.0002\\n"))
        self._seed(tmp_path, migrations="a.0001\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        assert result.returncode != 0
        lines = _progress(result)
        assert "refused=code_only" in lines and lines.index("refused=code_only") < lines.index(
            next(l for l in lines if l.startswith("failed="))
        )
        assert "Migrations were applied since" in result.stderr
        assert not fakebin.has_call("stop web") and not fakebin.has_call("--force-recreate")
        assert not (tmp_path / "update" / "maintenance.json").exists()

    def test_the_record_is_compared_as_a_set_not_as_text(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=self._psql_answers("b.0001\\na.0001\\n"))
        fakebin.stub("rsync")
        self._seed(tmp_path, migrations="b.0001\na.0001\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        assert result.returncode == 0, result.stderr

    def test_refuses_a_snapshot_without_a_migration_record(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed(tmp_path, record=False)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        assert result.returncode != 0
        assert "refused=code_only" in _progress(result) and "predates migration records" in result.stderr

    def test_needs_a_snapshot_with_code(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed(tmp_path, with_code=False)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--code-only"])
        assert result.returncode != 0 and "needs a snapshot with a code archive" in result.stderr

    def test_code_only_belongs_to_rollback(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--code-only"])
        assert result.returncode != 0 and "applies to --rollback only" in result.stderr

    def test_a_full_rollback_still_restores_the_database_and_reports_the_version(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync")
        TestRollback()._seed_snapshot(tmp_path, with_code=True)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes"])
        assert result.returncode == 0, result.stderr
        lines = _progress(result)
        assert "step=restore-db" in lines and "restored=0.1.0" in lines


class TestConfigOnlyRollback:
    """--rollback --config-only restores .env from a named snapshot and recreates
    the application containers to read it. The database, the code and the images
    are left alone, so the snapshot needs nothing but its .env.
    """

    ARGS = ["--rollback", "--yes", "--config-only", "--snapshot"]

    def _seed(self, tmp_path, name="pre-configure-20260101-000000", *, env="HOST_PORT=8000\nEMAIL_HOST=old.example\n"):
        snap = tmp_path / "backups" / name
        snap.mkdir(parents=True)
        if env is not None:
            (snap / ".env").write_text(env)
        return snap

    def test_restores_env_and_recreates_without_touching_database_or_code(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("rsync")
        snap = self._seed(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").read_text() == "HOST_PORT=8000\nEMAIL_HOST=old.example\n"
        lines = _progress(result)
        assert lines[:2] == ["step=restore-env", "restored=0.1.0"] and lines[-1] == "done"
        assert "step=recreate" in lines and "step=health" in lines
        for absent in ("step=restore-db", "step=restore-code", "step=build", "step=stop"):
            assert absent not in lines
        assert fakebin.has_call("up -d --force-recreate web celery celery-beat")
        calls = fakebin.calls()
        assert not any(" build" in c or "psql" in c or " stop " in c for c in calls if c.startswith("docker"))
        assert not fakebin.has_call("rsync")
        assert not (tmp_path / "update" / "maintenance.json").exists()
        assert "the database and the code were kept" in result.stdout

    def test_a_setting_sealed_since_the_snapshot_keeps_its_value(self, fakebin, tmp_path):
        """A rollback must not bring back a credential that was revoked after its rotation."""
        _deploy(fakebin, tmp_path)
        before = "export EMAIL_HOST_PASSWORD=old\nOIDC_ENTRA_CLIENT_SECRET=newer\nEMAIL_HOST=a.example\n"
        snap = self._seed(tmp_path, env=f"HOST_PORT=8000\n# mail\n{before}")
        current = "EMAIL_HOST_PASSWORD=a&b\\1|c\nOIDC_ENTRA_CLIENT_SECRET=older\nEMAIL_HOST=b.example\nEMAIL_PORT=25\n"
        (tmp_path / ".env").write_text((tmp_path / ".env").read_text() + current)
        (tmp_path / ".env.rotated").write_text(
            "EMAIL_HOST_PASSWORD\t20260101-000001\n"
            "EMAIL_PORT\t20260102-000000\n"
            "OIDC_ENTRA_CLIENT_SECRET\t20251231-235959\n"
        )
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").read_text() == (
            "HOST_PORT=8000\n# mail\nEMAIL_HOST_PASSWORD=a&b\\1|c\n"
            "OIDC_ENTRA_CLIENT_SECRET=newer\nEMAIL_HOST=a.example\nEMAIL_PORT=25\n"
        )
        assert "EMAIL_HOST_PASSWORD keeps its current value" in result.stdout
        assert "a&b" not in result.stdout + result.stderr

    def test_a_snapshot_from_after_the_change_is_restored_as_it_is(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed(tmp_path)
        (tmp_path / ".env.rotated").write_text("EMAIL_HOST\t20251231-000000\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").read_text() == (snap / ".env").read_text()

    def test_a_snapshot_with_nothing_but_env_is_enough(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed(tmp_path)
        assert [p.name for p in snap.iterdir()] == [".env"]
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name])
        assert result.returncode == 0, result.stderr

    def test_the_snapshot_is_always_named(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._seed(tmp_path)
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--yes", "--config-only"])
        assert result.returncode != 0 and "needs --snapshot NAME" in result.stderr
        assert (tmp_path / ".env").read_text() == before and not fakebin.has_call("--force-recreate")

    def test_refuses_a_snapshot_without_env_and_changes_nothing(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed(tmp_path, env=None)
        before = (tmp_path / ".env").read_text()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name])
        assert result.returncode != 0 and "holds no .env" in result.stderr
        assert (tmp_path / ".env").read_text() == before and not fakebin.has_call("--force-recreate")

    def test_refuses_a_name_that_leaves_the_backups_directory(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, "../elsewhere"])
        assert result.returncode != 0 and "names a directory under" in result.stderr

    def test_config_only_belongs_to_rollback_and_excludes_code_only(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--config-only"])
        assert result.returncode != 0 and "applies to --rollback only" in result.stderr
        result = run_script(
            "update.sh", fakebin, cwd=tmp_path, args=["--rollback", "--config-only", "--code-only", "--snapshot", "x"]
        )
        assert result.returncode != 0 and "pick one" in result.stderr

    def test_skip_beat_leaves_the_scheduler_out_of_the_recreate(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed(tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name, "--skip-beat"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("up -d --force-recreate web celery") and not fakebin.has_call("celery-beat")

    def test_a_callers_flag_is_left_in_place(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        snap = self._seed(tmp_path)
        (tmp_path / "update").mkdir(exist_ok=True)
        (tmp_path / "update" / "maintenance.json").write_text('{"phase": "rolling_back", "job_id": "x"}')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=[*self.ARGS, snap.name, "--keep-lock"])
        assert result.returncode == 0, result.stderr
        assert json.loads((tmp_path / "update" / "maintenance.json").read_text())["job_id"] == "x"


class TestMigrationRecords:
    """Every snapshot records the migrations the database had applied, and an
    update reports whether it applied any, which is what decides a code-only
    rollback later.
    """

    def _counting_psql(self, tmp_path, *, changes_at: int):
        """A docker stub whose psql answers grow by one migration from its ``changes_at``-th call on."""
        counter = tmp_path / "psql-calls"
        return _docker_stub(
            f'*" psql "*) cat >/dev/null 2>&1; n=$(cat "{counter}" 2>/dev/null || echo 0); n=$((n + 1)); '
            f'echo "$n" > "{counter}"; if [ "$n" -ge {changes_at} ]; then printf \'a.0001\\na.0002\\n\'; '
            f"else printf 'a.0001\\n'; fi ;;"
        )

    def test_a_named_snapshot_records_the_applied_migrations_sorted(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("docker", body=_docker_stub("*\" psql \"*) cat >/dev/null 2>&1; printf 'b.0001\\na.0001\\n' ;;"))
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--snapshot", "post-update"])
        assert result.returncode == 0, result.stderr
        snap = next((tmp_path / "backups").glob("post-update-*"))
        assert (snap / "migrations.txt").read_text() == "a.0001\nb.0001\n"
        assert any("django_migrations" in c for c in fakebin.calls())

    def test_an_update_that_migrates_says_so_in_its_snapshot(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        fakebin.stub("curl")
        # The snapshot reads once, the migrate step reads before and after:
        # the third answer is the one that grew.
        fakebin.stub("docker", body=self._counting_psql(tmp_path, changes_at=3))
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        lines = _progress(result)
        assert "migrations=applied" in lines
        assert lines.index("migrations=applied") > lines.index("step=migrate")
        snap = next((tmp_path / "backups").glob("pre-update-*"))
        manifest = (snap / "MANIFEST").read_text()
        assert "migrations=applied" in manifest and "version=0.1.0" in manifest
        assert (snap / "migrations.txt").read_text() == "a.0001\n"

    def test_an_update_that_applies_nothing_says_none(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        fakebin.stub("curl")
        fakebin.stub("docker", body=self._counting_psql(tmp_path, changes_at=99))
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "migrations=none" in _progress(result)
        snap = next((tmp_path / "backups").glob("pre-update-*"))
        assert "migrations=none" in (snap / "MANIFEST").read_text()
        assert "can be rolled back with --code-only" in result.stdout


class TestSeveralReleaseKeys:
    """--release-key is repeatable and the first key that verifies wins; by
    default the key at the root and the successor beside it are both tried.
    A successor a release announced is what lets the next release, signed with
    it, verify on a deployment that never saw the new key by hand.
    """

    def _real_verification(self, fakebin):
        # No usable openssl, so the check goes through python3 with cryptography
        # — the suite's own interpreter — and a wrong key really fails.
        fakebin.stub("openssl", body=OPENSSL_TOO_OLD)
        fakebin.stub("python3", body=f'exec {sys.executable} "$@"')

    def _other_key(self, tmp_path):
        other = tmp_path / "keys" / "other.key"
        _helper("keygen", str(other))
        return other.with_name("other.key.pub")

    def test_the_first_key_that_verifies_is_named(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        key, pub = _sign_key(tmp_path)
        wrong = self._other_key(tmp_path)
        _build_package(tmp_path, sign_key=key)
        fakebin.stub("rsync")
        self._real_verification(fakebin)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--require-signature", "--release-key", str(wrong), "--release-key", str(pub)],
        )
        assert result.returncode == 0, result.stderr
        lines = _progress(result)
        assert "signature=verified" in lines and f"key={pub}" in lines

    def test_the_successor_beside_the_root_key_is_tried_by_default(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        key, pub = _sign_key(tmp_path)
        shutil.copy(self._other_key(tmp_path), tmp_path / "RELEASE_KEY.pub")
        shutil.copy(pub, tmp_path / "RELEASE_KEY.next.pub")
        _build_package(tmp_path, sign_key=key)
        fakebin.stub("rsync")
        self._real_verification(fakebin)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-signature"])
        assert result.returncode == 0, result.stderr
        assert f"key={tmp_path}/RELEASE_KEY.next.pub" in _progress(result)

    def test_no_key_verifying_is_refused_by_name(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        key, _ = _sign_key(tmp_path)
        shutil.copy(self._other_key(tmp_path), tmp_path / "RELEASE_KEY.pub")
        _build_package(tmp_path, sign_key=key)
        self._real_verification(fakebin)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--require-signature"])
        assert result.returncode != 0
        assert "refused=signature" in _progress(result) and "does NOT verify against" in result.stderr
        assert not list((tmp_path / "backups").glob("pre-update-*"))

    def test_a_missing_key_among_several_is_skipped(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        key, pub = _sign_key(tmp_path)
        _build_package(tmp_path, sign_key=key)
        fakebin.stub("rsync")
        self._real_verification(fakebin)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--require-signature", "--release-key", str(tmp_path / "nope.pub"), "--release-key", str(pub)],
        )
        assert result.returncode == 0, result.stderr
        assert f"key={pub}" in _progress(result)


class TestPodmanAsRoot:
    @requires_gnu_stat
    def test_a_root_run_drives_podman_without_sudo(self, fakebin, tmp_path):
        # A root-owned updater's host may have no sudo at all; root needs none.
        _deploy(fakebin, tmp_path)
        fakebin.remove("docker")
        fakebin.stub("podman", body=PODMAN_PS_RUNNING)
        fakebin.stub("id", body='case "${1:-}" in -u|-g) echo 0 ;; *) echo "uid=0(root) gid=0(root)" ;; esac')
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("podman compose -f docker-compose.yml")
        assert not fakebin.has_call("sudo")


class TestPruningStaysInsideTheTree:
    """The installed file list is written by whoever can write the tree, which
    on a host with an updater is not who runs this script. An entry that
    escapes the tree, by `..` or through a symlinked directory, must not turn
    the prune into a deletion elsewhere.
    """

    def _lists(self, tmp_path, *old):
        (tmp_path / ".epicurrents-files").write_text("\n".join(old) + "\n")
        _build_package(tmp_path)

    def test_a_parent_reference_in_the_old_list_is_not_followed(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir()
        victim = outside / "victim"
        victim.write_text("keep")
        self._lists(tmp_path, "epicurrents/version.py", f"../{outside.name}/victim", "/etc/passwd")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert victim.exists(), "a .. entry in the old list deleted outside the tree"
        assert "Not pruning" in result.stdout

    def test_a_symlinked_directory_in_the_old_list_is_not_followed(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir()
        (outside / "hosts").write_text("keep")
        os.symlink(outside, tmp_path / "evil")
        self._lists(tmp_path, "epicurrents/version.py", "evil/hosts")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert (outside / "hosts").exists(), "a symlinked directory was followed out of the tree"
        assert outside.exists()

    def test_a_symlinked_directory_inside_the_tree_is_fine(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        (tmp_path / "real").mkdir()
        (tmp_path / "real" / "old.py").write_text("")
        os.symlink(tmp_path / "real", tmp_path / "alias")
        self._lists(tmp_path, "epicurrents/version.py", "alias/old.py")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "real" / "old.py").exists()

    def test_the_release_key_is_never_pruned(self, fakebin, tmp_path):
        # A later unsigned package lists no key; pruning it would leave every
        # --require-signature run refusing.
        _deploy(fakebin, tmp_path)
        (tmp_path / "RELEASE_KEY.pub").write_text("key")
        self._lists(tmp_path, "epicurrents/version.py", "RELEASE_KEY.pub")
        (tmp_path / "update" / "epicurrents-test.tar.gz.manifest.sig").unlink()
        archive = _outside_spool(tmp_path, tmp_path / "update" / "epicurrents-test.tar.gz")
        fakebin.stub("rsync")
        # The package is unsigned; the operator's waiver, for a file named outside update/, is what lets it
        # through.
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--archive", str(archive), "--allow-unsigned"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "RELEASE_KEY.pub").exists()


class TestListingHardeningEdges:
    def _archive(self, tmp_path, members):
        import tarfile

        archive = tmp_path / "update" / "epicurrents-test.tar.gz"
        archive.parent.mkdir(exist_ok=True)
        with tarfile.open(archive, "w:gz") as tf:
            for name, kind in members:
                info = tarfile.TarInfo(name)
                if kind == "dir":
                    info.type = tarfile.DIRTYPE
                elif kind == "chr":
                    info.type = tarfile.CHRTYPE
                    info.devmajor, info.devminor = 1, 3
                elif kind == "setuid":
                    info.mode = 0o4755
                info.size = 0
                tf.addfile(info)
        return _sign(archive)

    def test_a_wrapper_name_with_a_regex_metacharacter_is_accepted(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, top="epicurrents+dist(1)")
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_dot_component_does_not_hide_a_forbidden_member(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._archive(tmp_path, [("top/docker-compose.yml", "file"), ("top/./.env", "file")])
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert ".env, .git/, backups/, update/ or .epicurrents-files" in result.stderr
        self._archive(tmp_path, [("top/docker-compose.yml", "file"), ("top//backups/x", "file")])
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert ".env, .git/, backups/, update/ or .epicurrents-files" in result.stderr

    def test_a_device_node_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._archive(tmp_path, [("top/docker-compose.yml", "file"), ("top/null", "chr")])
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "device node" in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_a_setuid_file_is_refused(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        self._archive(tmp_path, [("top/docker-compose.yml", "file"), ("top/bin/escalate", "setuid")])
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "setuid or setgid" in result.stderr

    def test_help_exits_zero(self, fakebin, tmp_path):
        # sed piped into a sed that quits early returned 141 under pipefail.
        _deploy(fakebin, tmp_path)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--help"])
        assert result.returncode == 0, result.stderr
        assert "--check-archive" in result.stdout

    def test_a_relative_archive_path_is_taken_from_where_the_command_ran(self, fakebin, tmp_path):
        # --root from another directory: the archive named on the command line
        # is relative to that directory, not to the deployment.
        deployment = tmp_path / "deployment"
        deployment.mkdir()
        (deployment / "docker-compose.yml").write_text("services: {}\n")
        _deploy(fakebin, deployment)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        _build_package(elsewhere)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=elsewhere,
            args=["--root", str(deployment), "--check-archive", "update/epicurrents-test.tar.gz"],
        )
        assert result.returncode == 0, result.stderr
        assert "check=ok" in _progress(result)


class TestSnapshotAgeLimit:
    """BACKUP_SNAPSHOT_MAX_AGE_DAYS bounds every snapshot under backups/ by age.

    The backup horizon (epicurrents/backup_horizon.py) counts on no snapshot outliving the limit,
    so the prune covers every label, and --prune-snapshots applies it without an update for the
    host agent to run daily.
    """

    @staticmethod
    def _stamp(days_ago):
        from datetime import datetime, timedelta, timezone

        return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y%m%d-%H%M%S")

    def _snapshot(self, tmp_path, label, days_ago):
        snap = tmp_path / "backups" / f"{label}-{self._stamp(days_ago)}"
        snap.mkdir(parents=True)
        with gzlib.open(snap / "db.sql.gz", "wt") as fh:
            fh.write("-- dump\n")
        (snap / ".env").write_text("DJANGO_MODE=production\n")
        return snap

    def test_prune_only_removes_every_label_past_the_limit_and_keeps_the_rest(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS="30")
        old = [self._snapshot(tmp_path, label, 40) for label in ("pre-update", "backup", "post-update", "before-x")]
        young = [self._snapshot(tmp_path, label, 2) for label in ("pre-update", "backup")]
        unstamped = tmp_path / "backups" / "operator-notes"
        unstamped.mkdir()
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots"])
        assert result.returncode == 0, result.stderr
        assert not any(path.exists() for path in old)
        assert all(path.exists() for path in young) and unstamped.exists()
        assert sorted(line for line in _progress(result) if line.startswith("pruned=")) == sorted(
            f"pruned={path.name}" for path in old
        )

    def test_prune_only_keeps_the_snapshot_an_unfinished_update_waits_on(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS="30")
        waiting = self._snapshot(tmp_path, "pre-update", 40)
        (tmp_path / "backups" / ".update-unfinished").write_text(f"{waiting.name}\n")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots"])
        assert result.returncode == 0, result.stderr
        assert waiting.exists()

    def test_prune_only_needs_no_container_runtime(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS="30")
        fakebin.remove("docker")
        fakebin.remove("podman")
        old = self._snapshot(tmp_path, "pre-update", 40)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots"])
        assert result.returncode == 0, result.stderr
        assert not old.exists()

    def test_without_a_limit_nothing_is_pruned_by_age(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        old = self._snapshot(tmp_path, "pre-update", 400)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots"])
        assert result.returncode == 0, result.stderr
        assert old.exists()

    @pytest.mark.parametrize("value", ["0", "thirty", "-5", "07"])
    def test_a_limit_that_is_not_a_whole_number_above_zero_is_refused(self, fakebin, tmp_path, value):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS=value)
        old = self._snapshot(tmp_path, "pre-update", 400)
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots"])
        assert result.returncode != 0
        assert old.exists()

    def test_prune_only_does_not_combine_with_a_rollback(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS="30")
        result = run_script("update.sh", fakebin, cwd=tmp_path, args=["--prune-snapshots", "--rollback"])
        assert result.returncode != 0
        assert "does not combine" in result.stderr

    def test_an_update_applies_the_limit_when_it_prunes(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path, BACKUP_SNAPSHOT_MAX_AGE_DAYS="30")
        _build_package(tmp_path)
        fakebin.stub("rsync")
        old = [self._snapshot(tmp_path, "pre-update", 40), self._snapshot(tmp_path, "backup", 40)]
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not any(path.exists() for path in old)
        assert list((tmp_path / "backups").glob(f"pre-update-{self._stamp(0)[:8]}-*"))
