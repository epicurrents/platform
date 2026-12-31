"""Fixtures for testing the bootstrap shell scripts via mocked binaries.

The ``fakebin`` fixture creates an isolated directory of stub
executables that log every invocation to a call log. Tests then run the
target script with ``PATH=<fakebin>:/usr/bin:/bin`` and assert on the
log: was the right command invoked, with the right flags, in the right
order, for the relevant code branch.

Pattern:

    def test_first_pass_writes_env(fakebin, tmp_path):
        ... # set up the repo skeleton and .env.example
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0
        assert any("docker compose build web" in c for c in fakebin.calls())

The default stub set covers the binaries every bootstrap script touches
(sudo, dnf, apt-get, curl, podman, docker, …). Override or add stubs
with ``fakebin.stub(name, body=...)`` when a test needs custom output
(e.g. a faked ``--version`` string for grep-driven branches).

``sudo`` is special: its default stub strips the sudo prefix and execs
the rest, so ``sudo dnf install ...`` lands at the dnf stub and shows
up in the call log as a clean ``dnf install ...`` line.

``fakebin.remove(name)`` is the inverse, and it rewrites the system half
of that PATH rather than only deleting the stub: see :func:`system_path`
for why a host that has the real binary would otherwise keep answering.

These tests are mocked dry-runs (Tier 2 in the testing plan). Real
container runtime behaviour — image pulls, volume permissions, init
order — is out of scope and requires the Tier 3 container-based
harness.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _frontend_dist_blocker() -> str | None:
    """Say why the packager cannot build a package from this checkout's frontend/dist, or ``None``.

    Some fixture-builder modes (--demo / --dist / archive) bundle the compiled frontend, so
    make-bootstrap-fixture.sh hard-requires frontend/dist and refuses a bundle whose provenance it
    cannot establish or which names something the package does not carry. Each of those refusals is
    a property of the developer's checkout rather than of the code under test, so the tests that
    build a package skip on it: a prompt to rebuild reads as what it is, where a failure reads as a
    broken packager. The refusals themselves are covered against a synthetic repository root in
    test_make_bootstrap_fixture, where the stamp is written by the test.

    The packages these tests build carry no project, and a blank stamp — the base UI — goes into any
    package, so that is what is required here, from a build that loads its plugins at runtime and so
    stamps no plugin list. A test that wants a project-stamped bundle needs a condition of its own.
    """
    if not (REPO_ROOT / "frontend" / "viewer-dist" / "epicurrents-lib.umd.js").exists():
        return "frontend/viewer-dist has no builder edition — run 'manage.py vendor_viewer'"
    dist = REPO_ROOT / "frontend" / "dist"
    if not (dist / "index.html").exists():
        return "frontend/dist not built — run 'npm run build' in frontend/"
    stamp_file = dist / "build-info.json"
    if not stamp_file.exists():
        return "frontend/dist predates build-info.json — rebuild it with 'npm run build'"
    # Anything the stamp cannot be read out of is refused the way a missing one is, and for the same
    # reason the packager gives: an absent project reads as "the base UI", which is the spelling that
    # goes into every package, so a file that cannot be parsed would otherwise pass as the one value
    # it must not be assumed to hold.
    try:
        stamp = json.loads(stamp_file.read_text())
        project = str(stamp["project"] or "")
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return "frontend/dist/build-info.json is unreadable — rebuild with 'npm run build'"
    if "plugins" in stamp:
        return "frontend/dist was built with its plugins compiled in — rebuild it with 'npm run build'"
    if project:
        return (
            f"frontend/dist was built for {project}, which the packages these tests build do not carry "
            "— blank VITE_PROJECT in frontend/.env and rebuild the SPA"
        )
    return None


# Set on every GitHub runner. The packager and release-signing tests skipped there from the day they were written,
# with a green job (review finding B-06), so on a runner they are never skipped: the ``test`` job writes a stub
# frontend for them, and if that goes missing they fail with the packager's own refusal.
_ON_CI = bool(os.environ.get("CI"))

_FRONTEND_DIST_BLOCKER = _frontend_dist_blocker()

requires_built_frontend = pytest.mark.skipif(
    _FRONTEND_DIST_BLOCKER is not None and not _ON_CI,
    reason=_FRONTEND_DIST_BLOCKER or "",
)

# The fixture builder copies with rsync, which the platform image deliberately
# lacks — it is host tooling and never runs in a container. The compose `test`
# services mirror CI on that image, so skip there; the CI runners and any
# developer host have rsync, and the tests run for real.
requires_rsync = pytest.mark.skipif(
    shutil.which("rsync") is None and not _ON_CI,
    reason="rsync not installed — make-bootstrap-fixture.sh needs it",
)


@dataclass
class FakeBin:
    """Isolated fake-binary directory plus a call log file."""

    path: Path
    log: Path
    _stubbed: set[str] = field(default_factory=set)
    _removed: set[str] = field(default_factory=set)

    def stub(self, name: str, body: str = "", exit_code: int = 0) -> None:
        """Install (or replace) a stub binary that logs its invocation.

        ``body`` is shell code that runs *after* the call is logged.
        Use it to fake conditional output (e.g. echo a version string
        so the script's grep matches).
        """
        stub = self.path / name
        log_quoted = shlex.quote(str(self.log))
        stub.write_text(
            "#!/bin/sh\n"
            f'printf "%s" "{name}" >> {log_quoted}\n'
            f'for a in "$@"; do printf " %s" "$a" >> {log_quoted}; done\n'
            f'printf "\\n" >> {log_quoted}\n'
            f"{body}\n"
            f"exit {exit_code}\n"
        )
        stub.chmod(0o755)
        self._stubbed.add(name)
        # Stubbing after a remove puts the name back: the stub directory leads
        # PATH, so the name resolves again and masking the system half is moot.
        self._removed.discard(name)

    def remove(self, name: str) -> None:
        """Make the script's ``command -v <name>`` fail.

        Unlinking the stub is not enough on its own: the fallback system
        directories stay on PATH, so dropping the ``docker`` stub on a host that
        has a real ``/usr/bin/docker`` just hands the script the real binary.
        The name is recorded here and :func:`run_script` masks it out of the
        system half of PATH.
        """
        (self.path / name).unlink(missing_ok=True)
        self._stubbed.discard(name)
        self._removed.add(name)

    @property
    def removed(self) -> set[str]:
        """Names that must not resolve anywhere on the script's PATH."""
        return set(self._removed)

    def calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text().splitlines()

    def has_call(self, substring: str) -> bool:
        return any(substring in line for line in self.calls())


@pytest.fixture
def fakebin(tmp_path: Path) -> FakeBin:
    """Empty fake-binary directory and a fresh call log."""

    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    fb = FakeBin(path=bindir, log=log)

    # sudo: strip its own flags + the user/group args, then exec the rest.
    # Lands the underlying command on the call log as a clean line.
    fb.stub(
        "sudo",
        body=r"""
while [ $# -gt 0 ]; do
    case "$1" in
        -E|-s|-i|-H|-n|-S|-v|-K|-k|-l) shift ;;
        -u|-g|-p|-h|-r|-t|-U) shift 2 ;;
        --user|--group|--prompt|--host|--role|--type|--other-user) shift 2 ;;
        --) shift; break ;;
        -*) shift ;;
        *) break ;;
    esac
done
[ -n "$1" ] && exec "$@"
exit 0
""",
    )

    # Real-ish behaviours for a few commands the scripts rely on.
    fb.stub(
        "id",
        body=r"""
case "${1:-}" in
    -u) echo 1000 ;;
    -g) echo 1000 ;;
    *) echo "uid=1000(testuser) gid=1000(testuser)" ;;
esac
""",
    )
    fb.stub("hostname", body="echo testhost")
    # Whatever the machine running the suite enforces, the scripts see a host that does not.
    fb.stub("getenforce", body="echo Disabled")
    # The bootstrap scripts target Linux hosts; pin the architecture so
    # arch-keyed branches (pinned-checksum binary installs) take the
    # x86_64 path regardless of the developer machine running the tests.
    fb.stub(
        "uname",
        body=r"""
case "${1:-}" in
    -m) echo x86_64 ;;
    *) echo Linux ;;
esac
""",
    )
    fb.stub("chown")  # no-op
    fb.stub("chmod")
    fb.stub("cp")  # avoid writing to /usr/bin etc. in install steps

    # Versioning checks: provide answers that satisfy the script's checks.
    fb.stub(
        "docker",
        body=r"""
case "$1 $2" in
    "version --format")
        echo "25.0.0"
        ;;
    *)
        ;;
esac
""",
    )
    fb.stub(
        "podman",
        body=r"""
case "$1 $2" in
    "version --format")
        echo "5.8.2"
        ;;
    "compose version")
        # Three lines, as the real thing prints them: podman announces the
        # external provider first, so the version is not on line one. A
        # single-line stub let a `head -1` capture pass the suite while dying on
        # a real host, so the shape is part of the fixture, not an accident.
        echo ">>>> Executing external compose provider \"/bin/docker-compose\". <<<<"
        echo
        echo "Docker Compose version v5.1.4"
        ;;
    "--version "*)
        echo "podman version 5.8.2"
        ;;
esac
""",
    )
    fb.stub(
        "docker-compose",
        body=r"""
case "$1" in
    "version") echo "Docker Compose version v5.1.4" ;;
esac
""",
    )

    # The rest are pure no-op loggers — presence is what matters.
    # ``sha256sum`` and ``install`` are stubbed so the checksum-verified
    # binary install in bootstrap-podman.sh dry-runs cleanly: the real
    # sha256sum would reject the fake download, and the real install
    # (with sudo stripped) would write into the host's /usr/local/bin.
    for cmd in (
        "git",
        "dnf",
        "apt-get",
        "curl",
        "systemctl",
        "podman-compose",
        "ssh-keygen",
        "subscription-manager",
        "groupadd",
        "useradd",
        "usermod",
        "getent",
        "tee",
        "nc",
        "gpg",
        "dpkg",
        "install",
    ):
        fb.stub(cmd)
    # Reads the checksum piped into ``sha256sum -c -``. A stub that exits first breaks the pipe under a writer that is
    # late, and the script's ``pipefail`` turns that into a failed verification.
    fb.stub("sha256sum", body='case " $* " in *" - "*) cat >/dev/null ;; esac')

    return fb


def stage_script(script_name: str, cwd: Path) -> Path:
    """Copy ``scripts/<script_name>`` into ``cwd/scripts/`` and return the
    new path.

    Both bootstrap scripts compute ``SCRIPT_DIR`` from their own location
    and ``cd $SCRIPT_DIR/..`` before doing anything else. Running the
    real script from ``cwd=tmp_path`` would still operate on the
    *developer's* repo, defeating the isolation. Staging copies the
    script into the temp dir so its self-discovered repo root is
    ``tmp_path``.
    """
    target_scripts = cwd / "scripts"
    target_scripts.mkdir(exist_ok=True)
    target = target_scripts / script_name
    shutil.copy(SCRIPTS_DIR / script_name, target)
    target.chmod(0o755)
    # The scripts source shared helpers from scripts/lib/ relative to their
    # own staged location, so the lib directory travels with them.
    lib_dir = SCRIPTS_DIR / "lib"
    if lib_dir.is_dir():
        shutil.copytree(lib_dir, target_scripts / "lib", dirs_exist_ok=True)
    # Empty install-dev-tools.sh as a safety net for cases where a test
    # forgets to set SKIP_DEV_TOOLS_INSTALL=1. Skipped when it is itself the
    # script under test, or the safety net would overwrite the subject with the
    # stub and every assertion would run against a script that does nothing.
    if script_name != "install-dev-tools.sh":
        (target_scripts / "install-dev-tools.sh").write_text("#!/bin/sh\nexit 0\n")
        (target_scripts / "install-dev-tools.sh").chmod(0o755)
    # Clones from GitHub. Leaves a line in the call log through the git stub.
    if script_name != "fetch-viewer-packages.sh":
        (target_scripts / "fetch-viewer-packages.sh").write_text("#!/bin/sh\ngit stub-fetch-viewer-packages\n")
    return target


#: The system half of the harness PATH, appended after the fake-binary directory
#: so the scripts still reach real coreutils (sed, grep, tar, …).
SYSTEM_PATH_DIRS = ("/usr/bin", "/bin")


def system_path(base: Path, masked: set[str] | None = None) -> str:
    """Return the system half of the harness PATH, minus the ``masked`` names.

    With nothing masked this is just the real directories. Mask a name and the
    caller gets a directory of symlinks (built under ``base``) to everything
    those directories hold *except* that name, so a script's ``command -v
    <name>`` finds nothing.

    Masking has to work this way because ``command -v`` searches PATH: no file
    the harness places in the fake-binary directory can hide a real binary that
    sits further along it. A host without the binary installed passes either
    way, which is why an absent mask reads as a green suite on macOS and a red
    one on a Linux CI runner that ships ``/usr/bin/docker``.
    """
    masked = masked or set()
    if not masked:
        return ":".join(SYSTEM_PATH_DIRS)
    # The mask is part of the directory name: a second call with a wider mask
    # would otherwise reuse the first mirror and keep the symlink it already
    # made for the newly masked name, masking nothing while reporting success.
    mirror = base / (".sysbin-" + "+".join(sorted(masked)))
    mirror.mkdir(exist_ok=True)
    for directory in SYSTEM_PATH_DIRS:
        source = Path(directory)
        if not source.is_dir():
            continue
        for entry in source.iterdir():
            # First directory wins, as it would in a real PATH search, and only
            # executables are candidates there. lexists, not exists: a link whose
            # target went away still occupies the name.
            if entry.name in masked or os.path.lexists(mirror / entry.name):
                continue
            if entry.is_dir() or not os.access(entry, os.X_OK):
                continue
            (mirror / entry.name).symlink_to(entry)
    return str(mirror)


def web_container_stub(mode: str, *, running: bool = True, runtime: str = "docker") -> str:
    """Return the body of a container-runtime stub whose stack has a web container created with ``DJANGO_MODE=mode``.

    Stopped unless ``running``, so that only ``ps -a`` lists it. Podman announces its compose provider first, as it does.
    """
    listed = '*" ps -q web"|*" ps -a -q web"' if running else '*" ps -a -q web"'
    announced = "echo '>>>> Executing external compose provider';" if runtime == "podman" else ""
    return f"""
case "$*" in
    {listed}) {announced} echo 0123456789abcdef ;;
    "inspect "*" 0123456789abcdef") printf 'SECRET_KEY=hidden\\nDJANGO_MODE={mode}\\nPATH=/bin\\n' ;;
    *"ps --services"*) echo borg ;;
esac
"""


def run_script(
    script_name: str,
    fakebin: FakeBin,
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> subprocess.CompletedProcess:
    """Stage and execute ``script_name`` in ``cwd`` with ``fakebin`` on PATH.

    Defaults SKIP_DEV_TOOLS_INSTALL=1 so the tests don't symlink anything
    into the developer's real .git hooks directory. Override per-test by
    passing ``extra_env={"SKIP_DEV_TOOLS_INSTALL": ""}`` when the test
    is specifically about the install step.
    """
    staged = stage_script(script_name, cwd)
    env = {
        "PATH": f"{fakebin.path}:{system_path(fakebin.path, fakebin.removed)}",
        "HOME": str(cwd),
        "USER": "testuser",
        "LC_ALL": "C",
        "SKIP_DEV_TOOLS_INSTALL": "1",
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(staged), *(args or [])],
        check=False,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


_ENV_DEFAULTS = {
    "DJANGO_MODE": "production",
    "EPICURRENTS_PROJECT": "",
    "HOST_PORT": "8000",
    # Every real .env carries one, from .env.example or init_env, and the borg
    # step now keys on it: an empty value is the documented way to turn repokey
    # backups off, so a stub without the line would skip a step the test expects.
    "BORG_PASSPHRASE": "test-passphrase",
}


def _render_env(overrides: dict[str, str]) -> str:
    merged = {**_ENV_DEFAULTS, **overrides}
    return "\n".join(f"{k}={v}" for k, v in merged.items()) + "\n"


def make_env_example(cwd: Path, **overrides) -> Path:
    """Write a minimal .env.example so the script's `[ ! -f .env ]` branch
    has something to copy from. Overrides extend the baseline defaults.
    """
    example = cwd / ".env.example"
    example.write_text(_render_env(overrides))
    return example


def make_env(cwd: Path, **overrides) -> Path:
    """Write a minimal .env so the script's second-pass branch is taken.
    Overrides extend the baseline defaults (which always include HOST_PORT
    so the script's `set -e -o pipefail` on the final grep does not fire).
    """
    env_file = cwd / ".env"
    env_file.write_text(_render_env(overrides))
    return env_file


def make_os_release(cwd: Path, *, distro_id: str, version: str = "9.4") -> Path:
    """Write a fixture os-release file the bootstrap-podman script can source."""
    f = cwd / "os-release"
    f.write_text(f'ID="{distro_id}"\nVERSION_ID="{version}"\nPRETTY_NAME="Test {distro_id} {version}"\n')
    return f
