"""Dry-run tests for scripts/make-bootstrap-fixture.sh.

The fixture builder copies real files (rsync / cp) rather than invoking
binaries, so these run the script for real against a tmp destination and
assert on the assembled tree — no fakebin needed. The full --with-frontend
copy (~200 MB) is deliberately not exercised here; the frontend exclude
behaviour is covered by asserting the excludes on the cheaper default copy.
"""

import itertools
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from scripts.tests.conftest import (
    REPO_ROOT,
    SCRIPTS_DIR,
    requires_built_frontend,
    requires_rsync,
    system_path,
)

FIXTURE = SCRIPTS_DIR / "make-bootstrap-fixture.sh"

pytestmark = requires_rsync

PLATFORM_APPS = [
    "user",
    "activity",
    "annotations",
    "compute",
    "epicurrents",
    "recordings",
    "media",
    "notifications",
    "library",
    "federation",
    "maintenance",
]


def _installed_platform_apps() -> list[str]:
    """The platform's own apps as INSTALLED_APPS names them: every ``<app>.apps.<Config>`` whose tree is in the repo."""
    source = (REPO_ROOT / "epicurrents" / "settings" / "common.py").read_text()
    names = re.findall(r'^\s*"([a-z_]+)\.apps\.[A-Za-z]+Config",', source, flags=re.MULTILINE)
    return [name for name in names if (REPO_ROOT / name / "apps.py").is_file()]


def _packaged_platform_dirs() -> list[str]:
    match = re.search(r"^PLATFORM_DIRS=\(\n(.*?)^\)", FIXTURE.read_text(), flags=re.MULTILINE | re.DOTALL)
    assert match, "PLATFORM_DIRS not found in the packager"
    return match.group(1).split()


class TestEveryInstalledAppShips:
    """A platform app missing from the packager's list is an image that dies at django.setup().

    Found by the first remote-update run against a real host: the maintenance app
    had been installed for a day and every package built since could not boot.
    Nothing in the mocked suites imports the package's settings, so the list is
    checked against the settings module directly.
    """

    def test_the_packager_copies_every_app_the_settings_install(self):
        installed = _installed_platform_apps()
        assert installed, "the settings scan found no platform apps; the regex has drifted"
        missing = sorted(set(installed) - set(_packaged_platform_dirs()))
        assert not missing, f"apps in INSTALLED_APPS that make-bootstrap-fixture.sh does not ship: {missing}"

    def test_the_expected_list_here_matches_the_settings(self):
        assert sorted(PLATFORM_APPS) == sorted(_installed_platform_apps())


def _run(dest, *args):
    return subprocess.run(
        ["bash", str(FIXTURE), str(dest), *args],
        check=False,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )


def _copied_projects(dest):
    """Return the project trees under a package's projects/, ignoring the package marker.

    projects/ always exists in an assembled package, so "no project was copied"
    is a statement about its contents rather than its presence.
    """
    root = dest / "projects"
    if not root.is_dir():
        return []
    return sorted(child.name for child in root.iterdir() if child.is_dir())


def _stub_path(tmp_path, **stubs):
    """Build a directory of stub executables and return a PATH that finds them first.

    The generated start.sh probes the host before it builds anything, so a test aimed
    at a later check has to answer those probes rather than inherit whatever the
    machine running the suite happens to have installed. A container runtime the
    test does not stub is masked out of the system directories: a Linux CI runner
    ships a working /usr/bin/docker, which a Podman test would otherwise drive.
    """
    bindir = tmp_path / "stubbin"
    bindir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        stub = bindir / name
        stub.write_text("#!/bin/sh\n" + body + "\n")
        stub.chmod(0o755)
    return f"{bindir}:{system_path(bindir, {'docker', 'podman'} - set(stubs))}"


# Answers the two docker probes and fails anything else with a marker, so a test can
# tell "reached the build" from "stopped at a check" without a daemon anywhere.
_DOCKER_STUB = """
case "$1 $2" in
    "compose version") echo "Docker Compose version v2.29.0"; exit 0 ;;
esac
case "$1" in
    --version) echo "Docker version 28.1.1, build abcdefg"; exit 0 ;;
    version) echo "28.1.1"; exit 0 ;;
esac
echo "STUB-DOCKER $*" >&2
exit 9
"""


# The Podman counterpart, with the same "anything else is the build" marker. Its
# `--version` string is what the runtime detection reads: podman-docker installs a
# `docker` that answers every probe by execing podman, so the name in that string is
# the only thing separating the two runtimes.
def _podman_stub(version="5.8.2", provider="Docker Compose version v5.1.4", dns="/usr/libexec/podman/aardvark-dns"):
    # `compose version` answers in three lines, as the real thing does: podman
    # announces the external provider before the version, so the version is not on
    # line one. A single-line stub let a first-line capture pass the suite while
    # failing on a real host, so the shape belongs in the fixture.
    #
    # ``dns`` is what `podman info` reports for the network backend's resolver: a
    # path where aardvark-dns is installed, "" where it is not (the field exists
    # and is empty), and None for a podman too old to carry the field, where the
    # template fails instead of answering. The three are different answers, and
    # the preflight acts on only one of them.
    if dns is None:
        dns_branch = """
case "$1 $2" in
    "info --format") echo "Error: template: :1:7: executing at <.Host.NetworkBackendInfo>" >&2; exit 125 ;;
esac"""
    else:
        dns_branch = f"""
case "$1 $2" in
    "info --format") echo "{dns}"; exit 0 ;;
esac"""
    return f"""
case "$1 $2" in
    "compose version")
        echo ">>>> Executing external compose provider \\"/bin/compose-provider\\". <<<<"
        echo
        echo "{provider}"
        exit 0 ;;
esac
{dns_branch}
case "$1" in
    --version) echo "podman version {version}"; exit 0 ;;
    version) echo "{version}"; exit 0 ;;
esac
echo "STUB-PODMAN $*" >&2
exit 9
"""


#: podman-docker's shim: a `docker` that is Podman wearing the other name.
_PODMAN_DOCKER_SHIM = _podman_stub()

#: sudo, as the Podman path invokes it — strip sudo's own flags, run the rest.
_SUDO_STUB = """
while [ "${1#-}" != "$1" ]; do shift; done
exec "$@"
"""


# The account start.sh runs as decides which uid the containers get, so a test that
# stubs the tree's ownership states the invoking account too rather than inheriting
# the uid of whoever runs the suite.
def _id_stub(uid, gid):
    return f'case "$1" in -u) echo {uid} ;; -g) echo {gid} ;; *) echo "uid={uid}(deploy) gid={gid}(deploy)" ;; esac'


_ID_1000 = _id_stub(1000, 1000)


# Docker that builds and runs one-off containers successfully and fails at the
# first other compose call, so start.sh gets as far as generating and editing .env
# and then stops. The build reports the uid compose would interpolate.
_DOCKER_BUILDS_STUB = """
case "$1 $2" in
    "compose version") echo "Docker Compose version v2.29.0"; exit 0 ;;
esac
case "$1" in
    --version) echo "Docker version 28.1.1, build abcdefg"; exit 0 ;;
    version) echo "28.1.1"; exit 0 ;;
esac
for arg in "$@"; do
    case "$arg" in
        build) echo "BUILD-UID ${EPICURRENTS_UID:-unset}:${EPICURRENTS_GID:-unset}" >&2; exit 0 ;;
        run) exit 0 ;;
    esac
done
echo "STUB-DOCKER $*" >&2
exit 9
"""


def _stat_stub(uid, gid, mode):
    return f"""
case "$2" in
    %a) echo {mode} ;;
    %u) echo {uid} ;;
    %g) echo {gid} ;;
esac
exit 0
"""


def _activated_plugins(runner_body):
    """Return the plugin names a generated runner writes into EPICURRENTS_PLUGINS.

    Parsed out of the runner's ``ACTIVE_PLUGINS="a,b"`` header rather than matched
    as a literal, so a test can assert that a specific plugin is activated without
    pinning the whole set — plugins compose, and the repo will grow more of them.
    """
    for line in runner_body.splitlines():
        if line.startswith("ACTIVE_PLUGINS="):
            value = line.split("=", 1)[1].strip().strip('"')
            return [p for p in value.split(",") if p]
    raise AssertionError("the generated runner does not declare ACTIVE_PLUGINS")


class TestDefaultFixture:
    """No flags → backend platform parts only, no frontend, no projects."""

    def test_assembles_core_tree(self, tmp_path):
        dest = tmp_path / "fx"
        result = _run(dest)
        assert result.returncode == 0, result.stderr
        for f in (
            "Dockerfile",
            "docker-compose.yml",
            "docker-compose.prod.yml",
            "entrypoint.sh",
            "manage.py",
            ".env.example",
            "requirements.txt",
        ):
            assert (dest / f).is_file(), f"missing {f}"
        for app in PLATFORM_APPS:
            assert (dest / app).is_dir(), f"missing app {app}"
            assert list((dest / app / "migrations").glob("0*.py")), f"{app} migrations"

    def test_excludes_frontend_projects_plugins_and_caches(self, tmp_path):
        dest = tmp_path / "fx"
        assert _run(dest).returncode == 0
        assert not (dest / "frontend").exists()
        assert _copied_projects(dest) == []
        assert not (dest / "plugins").exists()
        assert not list(dest.rglob("__pycache__"))
        assert not list(dest.rglob("*.pyc"))
        assert not list(dest.rglob(".git"))

    def test_generates_runner_and_readme(self, tmp_path):
        dest = tmp_path / "fx"
        assert _run(dest).returncode == 0
        runner = dest / "bootstrap-smoke.sh"
        assert runner.is_file()
        body = runner.read_text()
        assert 'ACTIVE_PROJECT=""' in body
        assert _activated_plugins(body) == []
        assert "WITH_FRONTEND=false" in body
        assert (dest / "FIXTURE_README.md").is_file()

    def test_runner_runs_the_containers_as_the_owner_of_the_private_env(self, tmp_path):
        # .env is 0600 to the account that writes it, and the dev compose reads it
        # through the `.:/code` bind mount as EPICURRENTS_UID. A runner that left the
        # default 1000 in place broke on any CI runner whose uid differs (migrate
        # exited 1 reading .env), so the ids are exported before the first compose
        # call and recorded in .env after init_env writes it.
        dest = tmp_path / "fx"
        assert _run(dest).returncode == 0
        body = (dest / "bootstrap-smoke.sh").read_text()
        export = body.index("export EPICURRENTS_UID EPICURRENTS_GID")
        assert export < body.index("$COMPOSE build web")
        record = body.index("printf 'EPICURRENTS_UID=%s\\nEPICURRENTS_GID=%s\\n'")
        assert body.index("manage.py init_env") < record < body.index("$COMPOSE up")


class TestProjectsPackageMarker:
    """projects/ ships in every package, because the bundled Dockerfile copies it."""

    def test_marker_ships_without_a_project(self, tmp_path):
        dest = tmp_path / "fx"
        assert _run(dest).returncode == 0
        assert (dest / "projects" / "__init__.py").is_file()
        assert _copied_projects(dest) == []

    def test_every_dockerfile_copy_source_is_in_the_package(self, tmp_path):
        # The general form of the bug the marker fixes: BuildKit rejects a COPY whose
        # source is absent from the context, reporting it as a checksum error naming
        # an internal ref, so the assembled tree looks correct right up until an
        # operator's first build. Asserted on the default mode because --demo and
        # --dist only add to it, and every COPY source here is a backend path.
        dest = tmp_path / "fx"
        assert _run(dest).returncode == 0
        missing = []
        for line in (dest / "Dockerfile").read_text().splitlines():
            stripped = line.strip()
            if not stripped.startswith("COPY "):
                continue
            words = stripped.split()[1:]
            if any(w.startswith("--from=") for w in words):
                # Sourced from an earlier build stage, not from the package.
                continue
            sources = [w for w in words[:-1] if not w.startswith("--")]
            missing += [src for src in sources if src != "." and not (dest / src).exists()]
        assert not missing, f"Dockerfile copies paths the package does not ship: {missing}"


class TestWithProject:
    """--with-project copies the project tree and the runner activates it."""

    def test_single_project_is_activated(self, tmp_path):
        dest = tmp_path / "fx"
        result = _run(dest, "--with-project", "example")
        assert result.returncode == 0, result.stderr
        assert (dest / "projects" / "example" / "apps.py").is_file()
        assert (dest / "projects" / "__init__.py").is_file()
        assert 'ACTIVE_PROJECT="example"' in (dest / "bootstrap-smoke.sh").read_text()

    def test_unknown_project_fails(self, tmp_path):
        result = _run(tmp_path / "fx", "--with-project", "does-not-exist")
        assert result.returncode != 0


def _repo_plugins():
    """The plugin trees of this repository, by name."""
    return sorted(p.name for p in (REPO_ROOT / "plugins").iterdir() if p.is_dir() and p.name != "__pycache__")


class TestWithPlugin:
    """--with-plugin copies a plugin tree and the runner activates all of them.

    Plugins are the other add-on kind: several can be enabled at once, so the
    runner sets the comma-separated EPICURRENTS_PLUGINS rather than picking one.
    DICOM is the plugin these tests use because it is where the ohif-viewer
    submodule lives — it moved here from projects/dicom, which is what made the
    exclusion test below fail against a path that no longer existed.
    """

    def test_single_plugin_is_activated(self, tmp_path):
        dest = tmp_path / "fx"
        result = _run(dest, "--with-plugin", "dicom")
        assert result.returncode == 0, result.stderr
        copied = dest / "plugins" / "dicom"
        assert copied.is_dir()
        # Assert a real copy happened without naming a file inside the plugin:
        # its internal layout is the plugin's business, and pinning one here is
        # exactly the coupling that broke this suite when DICOM moved.
        assert list(copied.rglob("*.py")), "plugin copied but contains no Python"
        runner = (dest / "bootstrap-smoke.sh").read_text()
        assert _activated_plugins(runner) == ["dicom"]

    def test_ohif_submodule_never_copied(self, tmp_path):
        # A large DICOM viewer submodule gated behind its own build, irrelevant to
        # the backend migrations this fixture exists to exercise.
        dest = tmp_path / "fx"
        assert _run(dest, "--with-plugin", "dicom").returncode == 0
        assert not (dest / "plugins" / "dicom" / "ohif-viewer").exists()
        assert not list(dest.rglob("node_modules"))

    def test_with_plugins_activates_everything_copied(self, tmp_path):
        # --with-plugins expands to every plugins/* tree; whatever it copies must
        # also be activated, or the fixture would ship migrations it never applies.
        dest = tmp_path / "fx"
        assert _run(dest, "--with-plugins").returncode == 0
        copied = sorted(p.name for p in (dest / "plugins").iterdir() if p.is_dir())
        assert copied, "no plugins copied"
        assert _activated_plugins((dest / "bootstrap-smoke.sh").read_text()) == copied

    def test_unknown_plugin_fails(self, tmp_path):
        result = _run(tmp_path / "fx", "--with-plugin", "does-not-exist")
        assert result.returncode != 0

    def test_project_and_plugin_compose(self, tmp_path):
        dest = tmp_path / "fx"
        result = _run(dest, "--with-project", "example", "--with-plugin", "dicom")
        assert result.returncode == 0, result.stderr
        body = (dest / "bootstrap-smoke.sh").read_text()
        assert 'ACTIVE_PROJECT="example"' in body
        assert _activated_plugins(body) == ["dicom"]


_CONVERTER_COUNTER = itertools.count()


@pytest.fixture
def converter_checkout():
    """A converter checkout under recordings/converters/, where a developer clones one.

    Made in the repository itself because that is the only place the packager takes
    converters from; git ignores the directory, and it is removed afterwards. The name
    is unique per test so parallel runs never share one.
    """
    name = f"zz-test-converter-{os.getpid()}-{next(_CONVERTER_COUNTER)}"
    checkout = REPO_ROOT / "recordings" / "converters" / name
    (checkout / "src" / "zzconv").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text('[project]\nname = "zzconv"\nlicense = "GPL-3.0-only"\n')
    (checkout / "src" / "zzconv" / "__init__.py").write_text('"""A test converter."""\n')
    # What a local `pip install` leaves behind, and nothing a package should carry.
    (checkout / "build" / "lib").mkdir(parents=True)
    (checkout / "build" / "lib" / "stale.py").write_text("")
    (checkout / "src" / "zzconv.egg-info").mkdir()
    (checkout / "src" / "zzconv.egg-info" / "PKG-INFO").write_text("")
    try:
        yield name
    finally:
        shutil.rmtree(checkout, ignore_errors=True)


class TestWithConverter:
    """A package carries the converter checkouts it names and no others.

    A checkout on the build machine may be copyleft, and a package distributes what it
    carries, so one ships only when named; a named one goes where the image installs it.
    """

    def test_an_unnamed_checkout_is_left_behind(self, tmp_path, converter_checkout):
        dest = tmp_path / "fx"
        result = _run(dest)
        assert result.returncode == 0, result.stderr
        assert not list(dest.rglob(converter_checkout)), "a checkout nobody named was packaged"
        # The platform's own converter modules still ship.
        assert (dest / "recordings" / "converters" / "csv2edf.py").is_file()
        # The marker ships either way, because the Dockerfile copies the directory.
        assert (dest / "bundled-converters" / "README.md").is_file()
        assert not [p for p in (dest / "bundled-converters").iterdir() if p.is_dir()]

    def test_a_named_checkout_ships_where_the_image_installs_from(self, tmp_path, converter_checkout):
        dest = tmp_path / "fx"
        result = _run(dest, "--with-converter", converter_checkout)
        assert result.returncode == 0, result.stderr
        shipped = dest / "bundled-converters" / converter_checkout
        assert (shipped / "pyproject.toml").is_file()
        assert (shipped / "src" / "zzconv" / "__init__.py").is_file()
        assert not (shipped / "build").exists(), "a local build directory was packaged"
        assert not list(shipped.rglob("*.egg-info")), "install metadata was packaged"
        assert not (dest / "recordings" / "converters" / converter_checkout).exists()

    def test_the_licence_of_a_shipped_converter_is_said_out_loud(self, tmp_path, converter_checkout):
        result = _run(tmp_path / "fx", "--with-converter", converter_checkout)
        assert result.returncode == 0, result.stderr
        assert "GPL-3.0-only" in result.stdout

    def test_an_unknown_converter_is_refused(self, tmp_path):
        result = _run(tmp_path / "fx", "--with-converter", "does-not-exist")
        assert result.returncode != 0
        assert "does-not-exist" in result.stderr

    @pytest.mark.parametrize("name", ["../recordings", "a/b", ".hidden", "__pycache__"])
    def test_a_name_that_is_not_a_checkout_name_is_refused(self, tmp_path, name):
        result = _run(tmp_path / "fx", "--with-converter", name)
        assert result.returncode != 0

    def test_a_directory_pip_cannot_install_is_refused(self, tmp_path, converter_checkout):
        (REPO_ROOT / "recordings" / "converters" / converter_checkout / "pyproject.toml").unlink()
        result = _run(tmp_path / "fx", "--with-converter", converter_checkout)
        assert result.returncode != 0
        assert "pyproject.toml" in result.stderr

    def test_the_manifest_names_the_shipped_converters(self, tmp_path, converter_checkout):
        dest = tmp_path / "fx"
        result = _run(dest, "--with-converter", converter_checkout, "--tarball", "--unsigned")
        assert result.returncode == 0, result.stderr
        manifest = json.loads((tmp_path / "fx.tar.gz.manifest.json").read_text())
        assert manifest["converters"] == [converter_checkout]
        # The fixture's checkout is a plain directory, with no revision to name.
        assert manifest["converter_sources"] == {converter_checkout: "unversioned"}

    def test_the_manifest_records_the_commit_a_converter_was_packaged_from(self, tmp_path, converter_checkout):
        checkout = REPO_ROOT / "recordings" / "converters" / converter_checkout
        git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.test"]
        git += ["-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "init", "-q"], check=True)
        (checkout / ".gitignore").write_text("build/\n*.egg-info/\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "a converter"], check=True)
        commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        result = _run(tmp_path / "clean", "--with-converter", converter_checkout, "--tarball", "--unsigned")
        assert result.returncode == 0, result.stderr
        manifest = json.loads((tmp_path / "clean.tar.gz.manifest.json").read_text())
        assert manifest["converter_sources"] == {converter_checkout: commit}
        # An edit nobody committed ships too, so the commit alone would misname what was packaged.
        (checkout / "src" / "zzconv" / "__init__.py").write_text('"""Edited."""\n')
        (checkout / "prod.env").write_text("TOKEN=from-the-builders-working-tree\n")
        result = _run(tmp_path / "edited", "--with-converter", converter_checkout, "--tarball", "--unsigned")
        assert result.returncode == 0, result.stderr
        manifest = json.loads((tmp_path / "edited.tar.gz.manifest.json").read_text())
        assert manifest["converter_sources"] == {converter_checkout: f"{commit}+modified"}
        assert "uncommitted changes" in result.stdout + result.stderr
        # What git does not track stays behind, and the edit ships.
        shipped = tmp_path / "edited" / "bundled-converters" / converter_checkout
        assert (shipped / "src" / "zzconv" / "__init__.py").read_text() == '"""Edited."""\n'
        assert not (shipped / "prod.env").exists()
        assert "    prod.env\n" in result.stderr

    def test_a_converter_versioned_from_git_is_refused(self, tmp_path, converter_checkout):
        pyproject = REPO_ROOT / "recordings" / "converters" / converter_checkout / "pyproject.toml"
        pyproject.write_text(pyproject.read_text() + '\n[build-system]\nrequires = ["setuptools", "setuptools_scm"]\n')
        result = _run(tmp_path / "fx", "--with-converter", converter_checkout)
        assert result.returncode != 0
        assert "takes its version from git" in result.stderr
        assert not (tmp_path / "fx" / "docker-compose.yml").exists(), "refused before copying"


@requires_built_frontend
class TestDemoPackage:
    """--demo bundles the compiled dist and human run artifacts, no viewer-dist."""

    def test_bundles_dist_and_runner(self, tmp_path):
        dest = tmp_path / "demo"
        result = _run(dest, "--demo")
        assert result.returncode == 0, result.stderr
        assert (dest / "frontend" / "dist" / "index.html").is_file()
        assert (dest / "frontend" / "viewer-pin.json").is_file()
        runner = dest / "start.sh"
        assert runner.is_file()
        assert os.access(runner, os.X_OK)
        assert (dest / "README.md").is_file()

    def test_bundles_update_sh_but_no_drop_dir(self, tmp_path):
        # Archive-mode self-update (scripts/update.sh) needs the updater bundled
        # at the deployment root, executable, and a root docker-compose.yml —
        # update.sh's root marker. The ./update drop dir is the deployment's:
        # start.sh creates it, and update.sh refuses an archive that carries it.
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        updater = dest / "update.sh"
        assert updater.is_file()
        assert os.access(updater, os.X_OK)
        assert not (dest / "update").exists()
        assert (dest / "docker-compose.yml").is_file()

    def test_omits_viewer_dist_source_and_ci_artifacts(self, tmp_path):
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        assert not (dest / "frontend" / "viewer-dist").exists()
        assert not (dest / "frontend" / "src").exists()
        assert not (dest / "bootstrap-smoke.sh").exists()
        assert not (dest / "FIXTURE_README.md").exists()
        assert _copied_projects(dest) == []
        assert not (dest / "plugins").exists()

    def test_incompatible_with_frontend_project_and_plugin_flags(self, tmp_path):
        assert _run(tmp_path / "a", "--demo", "--with-frontend").returncode != 0
        assert _run(tmp_path / "b", "--demo", "--with-project", "example").returncode != 0
        assert _run(tmp_path / "c", "--demo", "--with-plugin", "dicom").returncode != 0


@requires_built_frontend
class TestDistPackage:
    """--dist bundles dist + viewer-dist and activates a project."""

    def test_bundles_dist_viewer_dist_and_project(self, tmp_path):
        dest = tmp_path / "dist"
        result = _run(dest, "--dist", "--with-project", "example")
        assert result.returncode == 0, result.stderr
        assert (dest / "frontend" / "dist" / "index.html").is_file()
        assert (dest / "frontend" / "viewer-dist" / "epicurrents-lib.umd.js").is_file()
        # update.sh runs vendor_viewer on every update, and it refuses a tree
        # without the pin; a package that leaves it out fails its first update.
        assert (dest / "frontend" / "viewer-pin.json").is_file()
        assert (dest / "projects" / "example" / "apps.py").is_file()
        runner = (dest / "start.sh").read_text()
        assert 'ACTIVE_PROJECT="example"' in runner
        assert "# Epicurrents — distribution package" in (dest / "README.md").read_text()
        assert not (dest / "bootstrap-smoke.sh").exists()

    def test_without_project_bundles_viewer_dist_no_project(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        assert (dest / "frontend" / "viewer-dist" / "epicurrents-lib.umd.js").is_file()
        assert _copied_projects(dest) == []
        assert 'ACTIVE_PROJECT=""' in (dest / "start.sh").read_text()

    def test_carries_every_plugin_and_enables_none_unless_named(self, tmp_path):
        # One package serves every plugin set: the deployment's EPICURRENTS_PLUGINS decides which run.
        dest = tmp_path / "dist"
        result = _run(dest, "--dist")
        assert result.returncode == 0, result.stderr
        carried = sorted(p.name for p in (dest / "plugins").iterdir() if p.is_dir())
        assert carried == _repo_plugins()
        assert _activated_plugins((dest / "start.sh").read_text()) == []

    def test_bundles_and_activates_a_plugin(self, tmp_path):
        # Unlike --demo, a distribution may carry plugins: it is the shape an
        # actual deployment runs, and a plugin's API and migrations are part of it.
        dest = tmp_path / "dist"
        result = _run(dest, "--dist", "--with-plugin", "dicom")
        assert result.returncode == 0, result.stderr
        assert (dest / "plugins" / "dicom").is_dir()
        assert not (dest / "plugins" / "dicom" / "ohif-viewer").exists()
        assert _activated_plugins((dest / "start.sh").read_text()) == ["dicom"]
        # The others ride along, inactive, for the deployment to enable later.
        assert sorted(p.name for p in (dest / "plugins").iterdir() if p.is_dir()) == _repo_plugins()

    def test_start_sh_vendors_the_browser_assets_through_the_writer(self, tmp_path):
        # A distribution deployment never runs bootstrap.sh — start.sh is its only
        # bring-up path, so the vendored tree is populated here or not at all. The
        # writer is the `vendor` service because production mounts that tree into
        # web read-only.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        runner = (dest / "start.sh").read_text()
        assert "VIEWER_BUNDLED=true" in runner
        for command in ("vendor_pyodide", "generate_compute_static"):
            assert f"python manage.py {command}" in runner
            assert f"web python manage.py {command}" not in runner
        assert runner.count("--profile vendor run --rm --no-deps -T vendor") == 2

    def test_vendoring_waits_for_the_stack(self, tmp_path):
        # The lead-field generator reads and writes LeadFieldCache, so it needs the
        # schema the stack's migrate service applies on the way up.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        lines = (dest / "start.sh").read_text().splitlines()
        ready = next(i for i, line in enumerate(lines) if "Waiting for the platform to become ready" in line)
        vendoring = next(i for i, line in enumerate(lines) if "manage.py generate_compute_static" in line)
        assert ready < vendoring, "lead fields cannot be generated before the database is up"

    def test_demo_package_does_not_vendor(self, tmp_path):
        # No viewer in a demo, so nothing would load the interpreter those ~47 MiB
        # buy, and a naive first run should not spend the download on it.
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        assert "VIEWER_BUNDLED=false" in (dest / "start.sh").read_text()

    def test_tarball_is_owned_by_the_deployment_account(self, tmp_path):
        # tar records the builder's uid. Applied to a deployment as root, that uid
        # travels with the files, and the account the containers run as is locked
        # out of its own tree — with the failure surfacing much later, as a write
        # error from a container.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist", "--tarball", "--unsigned").returncode == 0
        archive = tmp_path / "dist.tar.gz"
        assert archive.is_file()
        with tarfile.open(archive) as tf:
            owners = {(m.uid, m.gid) for m in tf.getmembers()}
        assert owners == {(1000, 1000)}, f"archive carries foreign ownership: {owners}"

    def test_tarball_carries_no_appledouble_members(self, tmp_path):
        # macOS stores extended attributes as ._* members that GNU tar materialises
        # as real files on the target, which update.sh then cannot recognise.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist", "--tarball", "--unsigned").returncode == 0
        with tarfile.open(tmp_path / "dist.tar.gz") as tf:
            assert not [n for n in tf.getnames() if Path(n).name.startswith("._")]

    @pytest.mark.parametrize(
        ("version", "expected"),
        [("bsdtar 3.5.3 - libarchive 3.7.4", "--no-xattrs --no-mac-metadata"), ("tar (GNU tar) 1.35", "")],
    )
    def test_bsdtar_is_told_to_leave_extended_attributes_out(self, tmp_path, version, expected):
        # bsdtar records extended attributes as pax headers even with COPYFILE_DISABLE,
        # and GNU tar warns once per member on extraction — hundreds of lines on a
        # tree that macOS has stamped with com.apple.provenance. Tested on the helper,
        # because whether a test's own tree carries attributes depends on the host.
        stubs = tmp_path / "bin"
        stubs.mkdir()
        (stubs / "tar").write_text(f"#!/bin/sh\necho '{version}'\n")
        (stubs / "tar").chmod(0o755)
        helper = re.search(r"^tar_metadata_flags\(\) \{.*?^\}", FIXTURE.read_text(), re.DOTALL | re.MULTILINE).group(0)
        result = subprocess.run(
            ["bash", "-c", f"{helper}\ntar_metadata_flags"],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"},
        )
        assert result.stdout == expected

    def test_demo_and_dist_mutually_exclusive(self, tmp_path):
        assert _run(tmp_path / "x", "--demo", "--dist").returncode != 0

    def test_dist_incompatible_with_frontend_source(self, tmp_path):
        assert _run(tmp_path / "y", "--dist", "--with-frontend").returncode != 0


@requires_built_frontend
class TestDistTailnet:
    """A distribution can put itself on a tailnet and ship its security log."""

    def test_bundles_both_tailnet_scripts_executable(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for name in ("tailscale-join.sh", "tailscale-serve.sh"):
            script = dest / name
            assert script.is_file()
            assert os.access(script, os.X_OK)

    def test_bundles_the_plugin_scripts_with_their_helper(self, tmp_path):
        # The package carries every plugin and .env decides which run, so enabling one is done on the
        # deployment, with the scripts beside its compose files and the helper they source in lib/.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for name in ("enable_plugin.sh", "disable_plugin.sh"):
            script = dest / name
            assert script.is_file() and os.access(script, os.X_OK)
            body = script.read_text()
            assert 'if [[ -f "$SCRIPT_DIR/docker-compose.yml" ]]' in body
            assert '. "$SCRIPT_DIR/lib/compose.sh"' in body
        assert (dest / "lib" / "compose.sh").read_text() == (REPO_ROOT / "scripts" / "lib" / "compose.sh").read_text()

    def test_bundles_the_backup_and_restore_scripts_with_what_they_source(self, tmp_path):
        # start.sh starts the backup service, so without these a package deployment made backups that nothing it
        # held could restore.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for name in ("backup.sh", "restore.sh"):
            script = dest / name
            assert script.is_file() and os.access(script, os.X_OK)
            for helper in re.findall(r'^\s*\. "\$SCRIPT_DIR/(lib/[\w.]+)"', script.read_text(), re.MULTILINE):
                assert (dest / helper).read_text() == (REPO_ROOT / "scripts" / helper).read_text()
            assert (dest / "lib" / "borg_repo.sh").is_file()
            assert f"./{name}" in (dest / "README.md").read_text()

    def test_bundles_the_management_command_runner(self, tmp_path):
        # The application's own refusals name it: superusers are managed from a shell on the host.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        assert (dest / "manage.sh").read_text() == (SCRIPTS_DIR / "manage.sh").read_text()
        assert os.access(dest / "manage.sh", os.X_OK)
        assert "./manage.sh superuser --help" in (dest / "README.md").read_text()

    def test_bundles_the_host_agent_verbatim_and_executable(self, tmp_path):
        # The root-owned half of a remote update ships with every distribution,
        # so the operator installs it from the package they already hold.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for name in (
            "epicurrents-updater.sh",
            "install-updater.sh",
            "epicurrents-updater.service",
            "epicurrents-updater.timer",
            "epicurrents-updater.cil",
            "README.md",
        ):
            shipped = dest / "updater" / name
            assert shipped.is_file(), name
            assert shipped.read_bytes() == (SCRIPTS_DIR / "updater" / name).read_bytes(), name
        for name in ("epicurrents-updater.sh", "install-updater.sh"):
            assert os.access(dest / "updater" / name, os.X_OK), name
        assert "## Apply later releases from the web UI" in (dest / "README.md").read_text()

    def test_a_distribution_ships_the_list_of_configurable_settings(self, tmp_path):
        # The agent's own allowlist, inside the archive the signature covers:
        # every setting the platform declares, bounded as it declares it, and
        # stamped with the release, so the agent can say which list it holds.
        from maintenance import configuration

        dest = tmp_path / "dist"
        result = _run(dest, "--dist")
        assert result.returncode == 0, result.stderr
        shipped = json.loads((dest / "updater" / "configurable-keys").read_text())
        platform = configuration.load_settings([configuration.core_settings_path()])
        expected = configuration.agent_list(platform, shipped["version"])
        assert shipped["protocol"] == 1
        assert re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", shipped["version"])
        for key, entry in expected["keys"].items():
            assert shipped["keys"][key] == entry, key
        assert "updater/configurable-keys" in result.stdout

    def test_a_demo_carries_no_host_agent(self, tmp_path):
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        assert not (dest / "updater").exists()

    def test_tailnet_scripts_find_the_root_from_the_deployment_level(self, tmp_path):
        # In the repo they sit in scripts/ and walk up one level; bundled here they
        # sit at the root itself. Both resolve by the compose file beside them, so
        # a copy that kept the unconditional `cd ..` would operate on the parent
        # directory — outside the deployment, where there is no .env to refuse on.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for name in ("tailscale-join.sh", "tailscale-serve.sh"):
            body = (dest / name).read_text()
            assert 'if [ -f "$SCRIPT_DIR/docker-compose.yml" ]' in body

    def test_bundles_tailscale_serve_config(self, tmp_path):
        # docker-compose.yml bind-mounts this file into the tailnet service. Docker
        # materialises a missing source as an empty directory rather than failing,
        # so its absence surfaces as a node that serves nothing.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        assert (dest / "tailscale" / "serve.json").is_file()

    def test_bundles_the_shipper_half_only(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        shipped = dest / "examples" / "evidence-host"
        assert (shipped / "docker-compose.shipper.yml").is_file()
        assert (shipped / "promtail-remote.yaml").is_file()
        assert (shipped / "docker-compose.anchor.yml").is_file()
        assert (shipped / "README.md").is_file()
        # The sink belongs on a different machine, built from a checkout.
        assert not (shipped / "docker-compose.evidence.yml").exists()
        assert not (shipped / "loki-config.yaml").exists()
        assert not (shipped / "alertmanager.yml").exists()
        assert not (shipped / "rules.yaml").exists()
        assert not (shipped / "anchor-receiver").exists()

    def test_packages_no_examples_file_that_was_not_named(self, tmp_path):
        # examples/ accumulates deployment secrets that are gitignored but sitting
        # on the packager's disk — shipper-password, watchdog-url, smtp-password,
        # per-host .env files. A tarball is handed to someone else, so a sweep of
        # that tree would hand them over too. The allowlist is what prevents it;
        # this asserts nothing has since been added around it.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        packaged = {str(p.relative_to(dest)) for p in (dest / "examples").rglob("*") if p.is_file()}
        assert packaged == {
            "examples/evidence-host/README.md",
            "examples/evidence-host/docker-compose.anchor.yml",
            "examples/evidence-host/docker-compose.shipper.yml",
            "examples/evidence-host/promtail-remote.yaml",
        }

    def test_demo_carries_neither(self, tmp_path):
        # A demo is a laptop package. Evidence shipping and host-level VPN
        # installs are deployment concerns and would only be noise there.
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        assert not (dest / "tailscale-join.sh").exists()
        assert not (dest / "tailscale-serve.sh").exists()
        assert not (dest / "examples").exists()

    def test_production_initialises_the_backup_repository_before_starting(self, tmp_path):
        # borgmatic does not create a missing repository, it fails — so without
        # this a distribution deployment runs a backup container that fails
        # every cycle from the day it is installed, reporting only into a log
        # nobody reads until a restore is attempted. Found on a live deployment
        # whose /backup volume was empty months after install. Ordering is the
        # real property: initialising after `up` leaves the first cycles failing.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        body = (dest / "start.sh").read_text()
        init_at = body.find("borg init --encryption repokey /backup")
        up_at = body.find('"${COMPOSE[@]}" up -d --build\n')
        assert init_at != -1, "start.sh never initialises the backup repository"
        assert up_at != -1, "the production bring-up line moved; this test needs updating"
        assert init_at < up_at, "the repository must be initialised before the stack starts"
        # Idempotent, so re-running start.sh on a live deployment is safe.
        assert "borg info /backup" in body

    def test_summary_never_presents_env_as_the_password_of_an_existing_account(self, tmp_path):
        # ADMIN_PASSWORD is read once, when createadmin creates the account, and
        # is a no-op on every later run. The summary used to name the file anyway,
        # which sends an operator who has lost the password to edit a value that
        # changes nothing: the restart reports success and the login is refused in
        # the same words as a wrong password. Verified on a live deployment — the
        # edited value returned 401 while the original still returned 200.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        body = (dest / "start.sh").read_text()
        assert "password is ADMIN_PASSWORD in .env" not in body
        assert "manage.py changepassword" in body

    def test_generated_start_sh_parses_and_documents_the_flags(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        runner = dest / "start.sh"
        syntax = subprocess.run(["bash", "-n", str(runner)], check=False, capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr
        helped = subprocess.run(
            ["bash", str(runner), "--help"], check=False, cwd=str(dest), capture_output=True, text=True
        )
        assert helped.returncode == 0, helped.stderr
        assert "--tailscale-authkey" in helped.stdout
        assert "--tailscale-mode" in helped.stdout

    def test_start_sh_rejects_an_unknown_tailnet_mode_before_building(self, tmp_path):
        # Argument validation runs ahead of the image build so a typo costs a
        # second rather than ten minutes and a half-spent auth key.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        result = subprocess.run(
            ["bash", str(dest / "start.sh"), "--tailscale-authkey", "tskey-x", "--tailscale-mode", "sevre"],
            check=False,
            cwd=str(dest),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "join" in result.stderr

    def test_demo_start_sh_refuses_a_tailnet_key_it_cannot_honour(self, tmp_path):
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        result = subprocess.run(
            ["bash", str(dest / "start.sh"), "--tailscale-authkey", "tskey-x"],
            check=False,
            cwd=str(dest),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "tailscale-join.sh" in result.stderr


@requires_built_frontend
class TestStartShPreflight:
    """start.sh checks the host before it builds; each of these fails late otherwise."""

    def _start(self, dest, path, extra_env=None):
        env = {"PATH": path, "HOME": str(dest)}
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", str(dest / "start.sh")],
            check=False,
            cwd=str(dest),
            capture_output=True,
            text=True,
            env=env,
        )

    def test_refuses_when_no_container_runtime_is_present(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        empty = tmp_path / "emptybin"
        empty.mkdir()
        # An empty stub directory does not make a host runtime-less: the system
        # directories after it on PATH still answer, and a Linux CI runner ships
        # /usr/bin/docker. Mask both runtimes out of that half.
        result = self._start(dest, f"{empty}:{system_path(empty, {'docker', 'podman'})}")
        assert result.returncode != 0
        assert "No container runtime found" in result.stderr

    def test_accepts_a_podman_host_and_drives_compose_rootful(self, tmp_path):
        # Podman is a supported runtime, not a degraded one: the compose files were
        # moved off `volume.subpath:` precisely so it works. It runs rootful because
        # every service declares user 1000:1000 against a bind mount, and only a
        # rootful runtime maps that uid to the tree's owner — so the marker has to
        # show compose reached the build *through sudo*.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(),
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "No container runtime found" not in result.stderr
        assert "STUB-PODMAN" in result.stderr, "preflight stopped before the build"
        assert "compose -f docker-compose.yml build web" in result.stderr

    @pytest.mark.parametrize(
        ("label", "env", "refused"),
        [
            ("user_home_t", None, True),
            ("user_home_t", ".env.example", True),
            ("container_file_t", None, False),
            ("user_home_t", "SECRET_KEY=x\nREDIS_PASSWORD=x\n", False),
        ],
    )
    def test_an_unlabelled_package_on_an_enforcing_podman_host(self, tmp_path, label, env, refused):
        # Without the check the first container dies on /code/manage.py after the image is built. A deployment that
        # has its .env runs already, whatever its host is set up like, and is not second-guessed. An unfilled copy of
        # the example is no such .env.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        if env:
            (dest / ".env").write_text((dest / env).read_text() if env == ".env.example" else env)
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(),
            sudo=_SUDO_STUB,
            getent="exit 0",
            getenforce="echo Enforcing",
            stat=f'[ "$2" = %C ] && echo "u:object_r:{label}:s0" && exit 0\n'
            + _stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert ("semanage fcontext -a -t container_file_t" in result.stderr) is refused
        assert ("STUB-PODMAN" in result.stderr) is not refused

    @pytest.mark.parametrize(
        ("name", "printed"),
        [("pkg-0.4+b", r"pkg-0\.4\+b(/.*)?'"), ("my package", "path without spaces")],
    )
    def test_the_printed_selinux_rule_fits_the_path(self, tmp_path, name, printed):
        # semanage reads a regular expression and takes no path with a space.
        dest = tmp_path / name
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(),
            sudo=_SUDO_STUB,
            getent="exit 0",
            getenforce="echo Enforcing",
            stat='[ "$2" = %C ] && echo "u:object_r:user_home_t:s0" && exit 0\n'
            + _stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert result.returncode == 1
        assert printed in result.stderr
        assert ("semanage" in result.stderr) is (" " not in name)

    @pytest.mark.parametrize("edited", [False, True])
    def test_a_first_run_that_was_cut_short_is_made_again(self, tmp_path, edited):
        # Compose needs a .env before init_env can run, so the copy of the example is there when a run stops between
        # the two, and the next one died on the REDIS_PASSWORD it does not hold.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        example = (dest / ".env.example").read_text()
        (dest / ".env").write_text(example + ("ALLOWED_HOSTS=eeg.example\n" if edited else ""))
        stub = _podman_stub().replace(
            'case "$1 $2" in',
            'case "$*" in *"build web") exit 0 ;; *init_env) echo RAN-INIT >&2; exit 2 ;; esac\ncase "$1 $2" in',
            1,
        )
        path = _stub_path(
            tmp_path,
            podman=stub,
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        assert ("RAN-INIT" in self._start(dest, path).stderr) is not edited

    def test_podman_wearing_the_docker_name_is_not_taken_for_docker(self, tmp_path):
        # podman-docker answers `docker version` with Podman's own number, which the
        # Docker floor of 25 then rejects — a host that is perfectly able to run this
        # refused for looking like an ancient Docker. Detection reads the name, so
        # the shim resolves to the Podman path and its floor instead.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_PODMAN_DOCKER_SHIM,
            podman=_podman_stub(),
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "Docker Engine 25+" not in result.stderr
        assert "STUB-PODMAN" in result.stderr

    def test_refuses_podman_compose_as_the_provider(self, tmp_path):
        # podman-compose silently ignores parts of the spec these files rely on, so
        # it is refused at the door rather than midway through a bring-up.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(provider="podman-compose version 1.0.6"),
            sudo=_SUDO_STUB,
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "not backed by docker-compose v2" in result.stderr
        assert "STUB-PODMAN" not in result.stderr, "the build started on the wrong provider"

    def test_refuses_a_podman_without_container_dns(self, tmp_path):
        # aardvark-dns is what resolves `db` inside the stack, and Ubuntu packages
        # it as a recommendation of netavark rather than a dependency — so a host
        # installed with --no-install-recommends runs a Podman that resolves no
        # service name. Reproduced on Ubuntu 24.04: migrate waits at Up with empty
        # logs, compose shows the services behind it as Waiting, and db and redis
        # report healthy the whole time, because their probes run inside their own
        # containers. Nothing says "stalled", so it has to be caught before the build.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(dns=""),
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "aardvark-dns" in result.stderr
        assert "STUB-PODMAN" not in result.stderr, "the build started without container DNS"
        # Installing the package is not the whole fix: a network keeps the DNS
        # setting it was created with, so the message has to ask for a recreate.
        assert "keeps the DNS setting" in result.stderr

    def test_a_podman_too_old_to_answer_about_dns_is_allowed_through(self, tmp_path):
        # The check acts on a positive answer only. A podman whose `info` has no
        # such field fails the template rather than reporting an absence, and a
        # preflight for one packaging gap must not refuse every host it cannot
        # interrogate — the floor check below already covers versions too old to run.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(dns=None),
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "aardvark-dns" not in result.stderr
        assert "STUB-PODMAN" in result.stderr, "preflight stopped on an inconclusive probe"

    def test_refuses_a_podman_below_the_floor(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            podman=_podman_stub(version="3.4.7"),
            sudo=_SUDO_STUB,
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "Podman 4+ is required" in result.stderr

    def test_a_real_docker_wins_over_a_podman_beside_it(self, tmp_path):
        # Both installed is ordinary on a developer machine. The Docker path is the
        # one that needs no sudo, so it should be chosen when it is genuinely there.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            podman=_podman_stub(),
            sudo=_SUDO_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "STUB-DOCKER" in result.stderr
        assert "STUB-PODMAN" not in result.stderr

    def test_refuses_a_package_without_the_projects_directory(self, tmp_path):
        # The image build copies projects/ whether or not a project is active, and
        # BuildKit reports a missing COPY source as a checksum error naming an
        # internal ref — a message with nothing in it to act on, arriving after the
        # operator has already installed Docker and started a build.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        shutil.rmtree(dest / "projects")
        result = self._start(dest, _stub_path(tmp_path, docker=_DOCKER_STUB))
        assert result.returncode != 0
        assert "no projects/ directory" in result.stderr
        assert "STUB-DOCKER" not in result.stderr, "the build started despite the incomplete package"

    def test_refuses_a_tree_the_container_user_cannot_write(self, tmp_path):
        # Every service runs as 1000:1000 against a bind mount of the deployment, so
        # a root-owned tree — what extracting a package as root produces — brings the
        # stack up and then fails on its first write, far from the cause. stat and
        # getent are stubbed so the decision is exercised on any host; getent's
        # presence is what the script uses to mean "Linux".
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=0, gid=0, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "not writable by uid 1000" in result.stderr
        assert "chown -R 1000:1000" in result.stderr
        assert "STUB-DOCKER" not in result.stderr, "the build started on an unwritable tree"

    def test_accepts_a_tree_owned_by_the_container_user(self, tmp_path):
        # The negative case above passes vacuously if the check refuses everything.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "not writable by uid 1000" not in result.stderr
        assert "STUB-DOCKER" in result.stderr, "preflight stopped before the build"

    def test_refuses_to_run_as_root(self, tmp_path):
        # A tree already handed to uid 1000 is writable by uid 1000, so the
        # ownership check passes for root too — root can write anywhere. The .env
        # this would then generate belongs to root, inside a tree the deployment
        # account and the containers both need to write. id is stubbed because the
        # suite does not run as root.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id='case "$1" in -u) echo 0 ;; -g) echo 0 ;; *) echo "uid=0(root)" ;; esac',
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "Do not run this as root" in result.stderr
        assert "prepare-host.sh" in result.stderr
        assert "STUB-DOCKER" not in result.stderr, "the build started under root"

    def test_creates_the_spool_directories_before_the_stack_comes_up(self, tmp_path):
        # A bind-mount source the runtime creates itself belongs to root, and the
        # web tier could then never write a request into it; start.sh makes them
        # as the account that runs the stack, before any compose call.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        assert not (dest / "update" / "jobs").exists()
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=0, gid=0, mode=777),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "STUB-DOCKER" in result.stderr, result.stderr
        assert (dest / "update" / "packages").is_dir() and (dest / "update" / "jobs").is_dir()

    def test_accepts_a_world_writable_tree_it_does_not_own(self, tmp_path):
        # Ownership is a proxy; writability is the property. A tree owned by root but
        # world-writable is one uid 1000 can write, and refusing it would be wrong.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=0, gid=0, mode=777),
            id=_ID_1000,
        )
        result = self._start(dest, path)
        assert "not writable by uid 1000" not in result.stderr
        assert "STUB-DOCKER" in result.stderr

    # ── The deployment account ───────────────────────────────────────────────
    # The containers run as EPICURRENTS_UID / EPICURRENTS_GID. A first run takes the
    # account running start.sh and records it; a later run reads it back.

    def test_records_the_account_running_it_on_the_first_run(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_BUILDS_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1234, gid=1235, mode=755),
            id=_id_stub(1234, 1235),
        )
        result = self._start(dest, path)
        env = (dest / ".env").read_text().splitlines()
        assert "EPICURRENTS_UID=1234" in env, result.stderr
        assert "EPICURRENTS_GID=1235" in env, result.stderr
        # Before .env exists the ids reach compose from the environment, so even the
        # first image build carries the account rather than the default.
        assert "BUILD-UID 1234:1235" in result.stderr, result.stderr

    def test_an_account_recorded_in_env_wins_over_the_invoking_one(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        env_file = dest / ".env"
        env_file.write_text((dest / ".env.example").read_text() + "EPICURRENTS_UID=2000\nEPICURRENTS_GID=2001\n")
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_BUILDS_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=2000, gid=2001, mode=755),
            id=_id_stub(1234, 1235),
        )
        result = self._start(dest, path)
        assert "not writable" not in result.stderr, result.stderr
        assert "BUILD-UID 2000:2001" in result.stderr, result.stderr
        env = env_file.read_text().splitlines()
        assert env.count("EPICURRENTS_UID=2000") == 1 and "EPICURRENTS_UID=1234" not in env

    def test_a_tree_the_account_cannot_write_is_refused_by_its_own_uid(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        path = _stub_path(
            tmp_path,
            docker=_DOCKER_BUILDS_STUB,
            getent="exit 0",
            stat=_stat_stub(uid=1000, gid=1000, mode=755),
            id=_id_stub(1234, 1235),
        )
        result = self._start(dest, path)
        assert result.returncode != 0
        assert "not writable by uid 1234" in result.stderr
        assert "chown -R 1234:1235" in result.stderr
        assert "BUILD-UID" not in result.stderr, "the build started on a tree the account cannot write"

    def test_refuses_a_docker_engine_below_the_compose_floor(self, tmp_path):
        # 24 accepts the volume subpath syntax in these compose files and mounts the
        # wrong thing, so the floor is a refusal rather than a warning.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        old_docker = _DOCKER_STUB.replace('echo "28.1.1"', 'echo "24.0.7"')
        result = self._start(dest, _stub_path(tmp_path, docker=old_docker))
        assert result.returncode != 0
        assert "Docker Engine 25+" in result.stderr


@requires_built_frontend
class TestPrepareHost:
    """The root-run half of a deployment, which start.sh deliberately cannot do."""

    def test_bundles_the_script_and_the_shared_installer(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        prepare = dest / "prepare-host.sh"
        assert prepare.is_file()
        assert os.access(prepare, os.X_OK), "prepare-host.sh must be executable"
        assert (dest / "lib" / "install-docker.sh").is_file()

    def test_installer_is_the_repository_copy_verbatim(self, tmp_path):
        # The point of bundling rather than generating is that a packaged
        # deployment and a cloned one install the same engine from the same
        # repository with the same version floor. A copy that has drifted from the
        # one bootstrap.sh sources gives that up while still looking bundled.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        bundled = (dest / "lib" / "install-docker.sh").read_bytes()
        assert bundled == (SCRIPTS_DIR / "lib" / "install-docker.sh").read_bytes()

    def test_bootstrap_sources_the_same_installer(self, tmp_path):
        # The other half of that property, and the direction that rots quietly:
        # bootstrap.sh could grow its own inline install again and every test here
        # would still pass.
        body = (SCRIPTS_DIR / "bootstrap.sh").read_text()
        assert 'lib/install-docker.sh"' in body
        assert "install_docker_engine" in body
        assert "docker-ce docker-ce-cli" not in body, "bootstrap.sh has re-inlined the package list"

    def test_prepare_host_sources_the_bundled_installer(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        body = (dest / "prepare-host.sh").read_text()
        assert ". ./lib/install-docker.sh" in body
        assert "docker-ce docker-ce-cli" not in body

    @pytest.mark.skipif(os.geteuid() == 0, reason="running as root, so the refusal is not reachable")
    def test_refuses_to_run_unprivileged(self, tmp_path):
        # The branch an operator hits by forgetting sudo.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        result = subprocess.run(
            ["bash", str(dest / "prepare-host.sh")],
            check=False,
            cwd=str(dest),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "Run this as root" in result.stderr
        assert "start.sh" in result.stderr, "the refusal should say which script is the unprivileged one"

    def test_a_flag_without_its_value_says_so(self, tmp_path):
        # `shift 2` past the end of the argument list fails under set -e, so the
        # script exited on the shift with nothing printed — indistinguishable from
        # a crash, for a typo.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        for script, flag in (("prepare-host.sh", "--user"), ("start.sh", "--tailscale-mode")):
            result = subprocess.run(
                ["bash", str(dest / script), flag],
                check=False,
                cwd=str(dest),
                capture_output=True,
                text=True,
            )
            assert result.returncode != 0
            assert f"{flag} needs a value" in result.stderr, f"{script} {flag} failed silently"

    def test_documents_its_flags(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        helped = subprocess.run(
            ["bash", str(dest / "prepare-host.sh"), "--help"],
            check=False,
            cwd=str(dest),
            capture_output=True,
            text=True,
        )
        assert helped.returncode == 0, helped.stderr
        assert "--user" in helped.stdout
        assert "--no-sudoers" in helped.stdout

    # ── The privileged path ──────────────────────────────────────────────────
    # Everything above tests what the script refuses to do, because the suite is
    # not root and the real run creates accounts. These stub the privileged
    # binaries and log the calls instead, which is the only way to reach the two
    # things the script exists for: the account resolution, and the ordering that
    # decides whether a partial run leaves the tree owned by root.

    def _root_env(self, fakebin, uid_1000_owner=None, groups="sudo", existing=()):
        """Make prepare-host.sh believe it is root on a Debian server.

        ``uid_1000_owner`` is the account ``getent passwd 1000`` reports, or None
        for an image where the uid is still free. ``existing`` names the accounts
        that already exist by name; the uid-1000 holder is one of them. ``groups``
        is what the deployment account already belongs to, which is what decides
        whether usermod is called. An account looked up by name answers uid 1001
        unless it is the uid-1000 holder.
        """
        known = set(existing) | ({uid_1000_owner} if uid_1000_owner else set())
        created = fakebin.path / "created-accounts"
        fakebin.stub(
            "id",
            body=f"""
case "${{1:-}}" in
    -u) if [ -n "${{2:-}}" ]; then [ "$2" = "{uid_1000_owner or ""}" ] && echo 1000 || echo 1001; else echo 0; fi ;;
    -g) if [ -n "${{2:-}}" ]; then [ "$2" = "{uid_1000_owner or ""}" ] && echo 1000 || echo 1001; else echo 0; fi ;;
    -nG) echo "{groups}" ;;
    *) echo "uid=0(root) gid=0(root)" ;;
esac
""",
        )
        owner = f'echo "{uid_1000_owner}:x:1000:1000::/home/{uid_1000_owner}:/bin/bash"' if uid_1000_owner else "exit 2"
        named = " | ".join(f'"passwd {name}"' for name in sorted(known)) or '"passwd -none-"'
        fakebin.stub(
            "getent",
            body=f"""
case "$1 $2" in
    "passwd 1000") {owner} ;;
    "group docker") echo "docker:x:999:" ;;
    {named}) echo "$2:x:1001:1001::/home/$2:/bin/bash" ;;
    passwd*) grep -qx "$2" "{created}" 2>/dev/null && echo "$2:x:1001:1001::/home/$2:/bin/bash" || exit 2 ;;
    *) exit 2 ;;
esac
""",
        )
        # An account adduser created exists from then on, as the real one would.
        fakebin.stub("adduser", body=f'for name; do :; done; echo "$name" >> "{created}"')

    def _prepare(self, dest, fakebin, *args):
        return subprocess.run(
            ["bash", str(dest / "prepare-host.sh"), *args],
            check=False,
            cwd=str(dest),
            env={"PATH": f"{fakebin.path}:/usr/bin:/bin", "HOME": str(dest), "LC_ALL": "C"},
            capture_output=True,
            text=True,
        )

    def test_an_existing_uid_1000_account_is_never_adopted(self, tmp_path, fakebin):
        # On a server uid 1000 is as likely to be a service's account (a log
        # forwarder) as a person's, and adopting it would make the deployment's
        # files that service's. The deployment gets an account of its own, at
        # whatever uid is free, which start.sh then records for the containers.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        self._root_env(fakebin, uid_1000_owner="splunkfwd")

        result = self._prepare(dest, fakebin, "--user", "epicurrents", "--no-sudoers")

        assert result.returncode == 0, result.stderr
        created = [c for c in fakebin.calls() if c.startswith("adduser")]
        assert len(created) == 1 and created[0].endswith("epicurrents"), fakebin.calls()
        assert "--uid" not in created[0], "asked for a uid that is taken"
        assert fakebin.has_call("chown -R epicurrents: ."), fakebin.calls()
        assert not fakebin.has_call("splunkfwd"), "touched the account already holding uid 1000"
        assert "uid 1000 belongs to 'splunkfwd'" in result.stdout, result.stdout
        assert "(uid 1001, docker group)" in result.stdout, result.stdout

    def test_an_existing_account_of_the_requested_name_is_used(self, tmp_path, fakebin):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        self._root_env(fakebin, uid_1000_owner="ubuntu", existing=("deployer",))

        result = self._prepare(dest, fakebin, "--user", "deployer", "--no-sudoers")

        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("adduser"), fakebin.calls()
        assert fakebin.has_call("chown -R deployer: ."), fakebin.calls()

    def test_with_updater_installs_the_agent_after_the_handover(self, tmp_path, fakebin):
        # The installer creates spool directories owned by whoever owns the tree,
        # so it has to run after the chown, never before it.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        log = tmp_path / "installer.log"
        (dest / "updater" / "install-updater.sh").write_text(
            "#!/bin/sh\nprintf 'installer %s\\n' \"$*\" >> " + repr(str(log)) + "\n"
        )
        self._root_env(fakebin, uid_1000_owner="ubuntu")

        result = self._prepare(dest, fakebin, "--with-updater", "--no-sudoers")

        assert result.returncode == 0, result.stderr
        assert log.read_text().strip() == f"installer --root {dest}"
        assert "Remote-maintenance agent" in result.stdout
        # Ordering: the chown is logged by the fake, the installer by its own log;
        # the summary line for the installer comes after the handover line.
        assert result.stdout.index("is now owned by") < result.stdout.index("Remote-maintenance agent")
        assert "install-updater.sh" not in result.stdout.split("Host prepared")[1], (
            "told to install what was just installed"
        )

    def test_without_the_flag_the_summary_points_at_the_installer(self, tmp_path, fakebin):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        self._root_env(fakebin, uid_1000_owner="ubuntu")
        result = self._prepare(dest, fakebin, "--no-sudoers")
        assert result.returncode == 0, result.stderr
        assert "sudo ./updater/install-updater.sh" in result.stdout
        helped = subprocess.run(
            ["bash", str(dest / "prepare-host.sh"), "--help"],
            check=False,
            capture_output=True,
            text=True,
            env={"PATH": f"{fakebin.path}:/usr/bin:/bin", "HOME": str(dest)},
        )
        assert "--with-updater" in helped.stdout
        assert "set -euo" not in helped.stdout, "the help range runs past the header"

    def test_creates_the_deployment_account_at_uid_1000_when_the_uid_is_free(self, tmp_path, fakebin):
        # The other half of the same decision: on an image with no uid-1000 account
        # the uid is requested explicitly rather than left to the next free one.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        self._root_env(fakebin, uid_1000_owner=None)

        result = self._prepare(dest, fakebin, "--user", "deployer", "--no-sudoers")

        assert result.returncode == 0, result.stderr
        created = [c for c in fakebin.calls() if c.startswith("adduser")]
        assert len(created) == 1, fakebin.calls()
        assert "--uid 1000" in created[0], created[0]
        assert created[0].endswith("deployer"), created[0]
        assert fakebin.has_call("chown -R deployer: ."), fakebin.calls()

    def test_hands_the_tree_over_before_the_steps_that_can_fail(self, tmp_path, fakebin):
        # Handing the package to the deployment account is the half start.sh cannot
        # do for itself, so it must not sit behind steps that legitimately fail on a
        # given image: a host with no /etc/sudoers.d, or none of the SSH keys the
        # next step wants to copy, still has to end up with the tree handed over
        # rather than owned by root. Asserted twice — the chown lands with the sudo
        # step switched off, and it precedes both later sections in the script,
        # which is where a reordering would show up.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        self._root_env(fakebin, uid_1000_owner="ubuntu", groups="ubuntu docker", existing=("ubuntu",))

        result = self._prepare(dest, fakebin, "--user", "ubuntu", "--no-sudoers")

        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("chown -R ubuntu: ."), fakebin.calls()
        assert not fakebin.has_call("usermod"), "re-added an account already in the docker group"

        # Anchored on the code rather than on the section headings: the comment
        # recording the original fix names /etc/sudoers.d too, and matching that
        # would compare the wrong two positions.
        body = (dest / "prepare-host.sh").read_text()
        assert body.index("chown -R") < body.index('echo "==> SSH access') < body.index("[ ! -d /etc/sudoers.d ]")


class TestNetworkName:
    """Every package gets its own Docker network unless one is asked for by name."""

    @staticmethod
    def _network(dest):
        for line in (dest / ".env.example").read_text().splitlines():
            if line.startswith("EPICURRENTS_NETWORK_NAME="):
                return line.split("=", 1)[1]
        return None

    def test_default_is_derived_from_the_destination(self, tmp_path):
        dest = tmp_path / "pkg-alpha"
        assert _run(dest).returncode == 0
        assert self._network(dest) == "pkg-alpha"

    def test_two_packages_do_not_share_a_network(self, tmp_path):
        # The property the default exists for. The compose file names its network
        # rather than letting compose scope it per project, so a shared name means a
        # shared `db` alias: a package reaches whichever database answers, and only
        # a password mismatch stops it migrating one it does not own.
        first, second = tmp_path / "alpha", tmp_path / "beta"
        assert _run(first).returncode == 0
        assert _run(second).returncode == 0
        assert self._network(first) != self._network(second)

    def test_an_explicit_name_wins(self, tmp_path):
        dest = tmp_path / "pkg"
        assert _run(dest, "--network-name", "shared-net").returncode == 0
        assert self._network(dest) == "shared-net"

    def test_a_destination_docker_would_reject_is_sanitised(self, tmp_path):
        # Docker network names take letters, digits and _ . - only, so a directory
        # name that is fine on a filesystem can produce one compose cannot create.
        dest = tmp_path / "demo pkg (2)"
        assert _run(dest).returncode == 0
        name = self._network(dest)
        assert name is not None
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name), name

    def test_a_destination_that_sanitises_away_is_refused(self, tmp_path):
        # Fail closed rather than falling back to the shared default, which would
        # hand the package the one network the derivation exists to keep it off,
        # and say nothing about it.
        dest = tmp_path / "..."
        result = _run(dest)
        assert result.returncode != 0
        assert "--network-name" in result.stderr

    def test_an_invalid_explicit_name_is_refused(self, tmp_path):
        # Refused rather than sanitised: a name that came from a person is a request,
        # and quietly joining a different network than the one asked for is the same
        # class of surprise this default exists to prevent.
        dest = tmp_path / "pkg"
        result = _run(dest, "--network-name", "bad name!")
        assert result.returncode != 0
        assert "--network-name" in result.stderr

    def test_the_key_keeps_its_documentation(self, tmp_path):
        # The rewrite substitutes in place rather than dropping and appending the
        # key, which would separate it from the comment block explaining it.
        dest = tmp_path / "pkg"
        assert _run(dest).returncode == 0
        lines = (dest / ".env.example").read_text().splitlines()
        index = next(i for i, l in enumerate(lines) if l.startswith("EPICURRENTS_NETWORK_NAME="))
        assert any("Docker network" in l for l in lines[max(0, index - 4) : index])


@requires_built_frontend
class TestDeploymentDomain:
    """One domain reaches four keys, and a recipient has no way of knowing that."""

    @staticmethod
    def _env(dest):
        values = {}
        for line in (dest / ".env.example").read_text().splitlines():
            match = re.match(r"^([A-Z_]+)=(.*)$", line)
            if match:
                values[match.group(1)] = match.group(2)
        return values

    def _demo(self, dest, *args):
        return _run(dest, "--demo", *args)

    def test_a_domain_reaches_every_key_that_needs_it(self, tmp_path):
        dest = tmp_path / "pkg"
        result = self._demo(dest, "--proxy-domain", "eeg.example.com", "--acme-email", "ops@example.com")
        assert result.returncode == 0, result.stderr
        env = self._env(dest)
        assert env["PROXY_DOMAIN"] == "eeg.example.com"
        assert env["PROXY_ACME_EMAIL"] == "ops@example.com"
        assert env["FRONTEND_URL"] == "https://eeg.example.com"

    def test_the_host_allowlist_is_appended_to_not_replaced(self, tmp_path):
        # The web container health-checks itself over loopback, so a list without
        # 127.0.0.1 turns every probe into a 400 DisallowedHost and the container
        # reports unhealthy while serving traffic normally.
        dest = tmp_path / "pkg"
        assert self._demo(dest, "--proxy-domain", "eeg.example.com", "--acme-email", "o@e.com").returncode == 0
        hosts = self._env(dest)["ALLOWED_HOSTS"].split(",")
        assert "eeg.example.com" in hosts
        assert "127.0.0.1" in hosts
        assert "localhost" in hosts

    def test_federation_stays_off_unless_asked_for(self, tmp_path):
        # init_env generates the keypair, so the instance URL is the piece that
        # completes the trio. Naming a domain must not be what turns an
        # inter-instance auth surface on.
        dest = tmp_path / "pkg"
        assert self._demo(dest, "--proxy-domain", "eeg.example.com", "--acme-email", "o@e.com").returncode == 0
        assert self._env(dest)["FEDERATION_INSTANCE_URL"] == ""

    def test_federation_sets_the_instance_url_from_the_domain(self, tmp_path):
        dest = tmp_path / "pkg"
        result = self._demo(dest, "--proxy-domain", "eeg.example.com", "--acme-email", "o@e.com", "--federation")
        assert result.returncode == 0, result.stderr
        assert self._env(dest)["FEDERATION_INSTANCE_URL"] == "https://eeg.example.com"

    def test_a_package_without_the_flag_ships_the_defaults(self, tmp_path):
        dest = tmp_path / "pkg"
        assert self._demo(dest).returncode == 0
        env = self._env(dest)
        assert "PROXY_DOMAIN" not in env, "the proxy pair should stay commented out"
        assert env["FRONTEND_URL"] == "http://localhost:5173"
        assert env["FEDERATION_INSTANCE_URL"] == ""

    def test_a_domain_without_a_certificate_contact_is_refused(self, tmp_path):
        # The stack refuses to start with a domain and no ACME contact, so a
        # package assembled that way cannot boot at all. Better caught here than
        # on the server it was carried to.
        result = self._demo(tmp_path / "pkg", "--proxy-domain", "eeg.example.com")
        assert result.returncode != 0
        assert "--acme-email" in result.stderr

    def test_a_url_where_a_hostname_belongs_is_refused(self, tmp_path):
        # FRONTEND_URL is built as https://<domain>, so a scheme here doubles up.
        result = self._demo(tmp_path / "pkg", "--proxy-domain", "https://eeg.example.com", "--acme-email", "o@e.com")
        assert result.returncode != 0
        assert "bare hostname" in result.stderr

    def test_federation_without_a_domain_is_refused(self, tmp_path):
        result = self._demo(tmp_path / "pkg", "--federation")
        assert result.returncode != 0
        assert "--proxy-domain" in result.stderr

    def test_the_flags_are_refused_where_nothing_would_act_on_them(self, tmp_path):
        # The default fixture ships bootstrap-smoke.sh, which brings the stack up
        # locally and never consults PROXY_DOMAIN. Accepting the flag there would
        # write keys no runner reads.
        result = _run(tmp_path / "pkg", "--proxy-domain", "eeg.example.com", "--acme-email", "o@e.com")
        assert result.returncode != 0
        assert "--demo" in result.stderr


class TestGuards:
    """Argument and destination guards."""

    def test_missing_destination_fails(self):
        result = subprocess.run(
            ["bash", str(FIXTURE)],
            check=False,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0

    def test_nonempty_dest_requires_force(self, tmp_path):
        dest = tmp_path / "fx"
        dest.mkdir()
        (dest / "leftover.txt").write_text("x")
        assert _run(dest).returncode != 0
        assert _run(dest, "--force").returncode == 0
        assert not (dest / "leftover.txt").exists()


class TestBundleProvenance:
    """A package must not ship a UI built for a project it does not carry.

    The builder reads the stamp out of the repository's own frontend/dist, which a
    test cannot rearrange, so the refusals run against a synthetic repository root:
    the script resolves REPO_ROOT from its own location, and the provenance check
    sits above every copy, so a scripts/ + frontend/dist/ pair is the whole tree it
    needs to reach a verdict.
    """

    @staticmethod
    def _fake_repo(tmp_path, project="", plugins=None):
        root = tmp_path / "repo"
        (root / "scripts").mkdir(parents=True)
        shutil.copy2(FIXTURE, root / "scripts" / FIXTURE.name)
        dist = root / "frontend" / "dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<!doctype html>")
        if project is not None:
            stamp = {"project": project} if plugins is None else {"project": project, "plugins": list(plugins)}
            (dist / "build-info.json").write_text(json.dumps(stamp, indent=4) + "\n")
        return root

    @staticmethod
    def _build(root, dest, *args):
        return subprocess.run(
            ["bash", str(root / "scripts" / FIXTURE.name), str(dest), *args],
            check=False,
            cwd=str(root),
            capture_output=True,
            text=True,
        )

    def test_a_project_bundle_is_refused_by_a_package_that_carries_none(self, tmp_path):
        # The reported bug: a base distribution assembled on a checkout with a
        # project active shipped that project's whole UI — routes, nav links, its
        # name — in front of a backend configured to run none of it, silently.
        root = self._fake_repo(tmp_path, project="somecourse")
        result = self._build(root, tmp_path / "pkg", "--demo")
        assert result.returncode != 0
        assert "somecourse" in result.stderr
        assert "--with-project somecourse" in result.stderr

    def test_a_project_bundle_is_accepted_by_the_package_that_carries_it(self, tmp_path):
        root = self._fake_repo(tmp_path, project="example")
        # Reached the copy stage, which the synthetic tree cannot satisfy — the
        # point is that it got past the provenance check rather than stopping on it.
        result = self._build(root, tmp_path / "pkg", "--dist", "--with-project", "example")
        assert "was built for the project" not in result.stderr

    def test_a_project_name_is_matched_whole(self, tmp_path):
        # A prefix match would let a package carrying one project ship the UI of
        # another whose name merely starts the same way.
        root = self._fake_repo(tmp_path, project="course")
        result = self._build(root, tmp_path / "pkg", "--dist", "--with-project", "coursework")
        assert result.returncode != 0
        assert "was built for the project 'course'" in result.stderr

    def test_a_base_bundle_is_accepted_anywhere(self, tmp_path):
        # The base UI carries no project, so every package can serve it. A project
        # package built this way is merely missing that project's frontend, which
        # a project is entitled not to have.
        root = self._fake_repo(tmp_path, project="")
        result = self._build(root, tmp_path / "pkg", "--dist", "--with-project", "example")
        assert "was built for the project" not in result.stderr

    @pytest.mark.parametrize("plugins", [(), ("someplugin",)], ids=["none-compiled-in", "one-compiled-in"])
    def test_a_bundle_that_compiled_its_plugins_in_is_refused(self, tmp_path, plugins):
        # Only a build from before the SPA loaded plugins at runtime stamps a list, and that build serves exactly
        # its list: a deployment enabling another carried plugin would get its backend without its frontend.
        root = self._fake_repo(tmp_path, project="", plugins=plugins)
        result = self._build(root, tmp_path / "pkg", "--demo")
        assert result.returncode != 0
        assert "compiled" in result.stderr and "npm run build" in result.stderr

    def test_an_unstamped_bundle_is_refused(self, tmp_path):
        # Provenance that cannot be established is not provenance. The remedy is
        # one command, and the alternative is shipping whatever was lying around.
        root = self._fake_repo(tmp_path, project=None)
        result = self._build(root, tmp_path / "pkg", "--demo")
        assert result.returncode != 0
        assert "build-info.json" in result.stderr
        assert "npm run build" in result.stderr

    def test_an_unreadable_stamp_is_refused_rather_than_read_as_base(self, tmp_path):
        # A truncated file yields an empty project, which is the spelling of "the
        # base UI" and goes into any package — so reading the value alone would
        # pass on exactly the stamp that could not be read.
        root = self._fake_repo(tmp_path, project=None)
        (root / "frontend" / "dist" / "build-info.json").write_text('{ "proj')
        result = self._build(root, tmp_path / "pkg", "--demo")
        assert result.returncode != 0
        assert "build-info.json" in result.stderr

    def test_the_builders_own_frontend_env_is_excluded(self):
        # frontend/.env names the builder's active project, their backend URL and
        # the hostnames their dev server answers to; the runner writes the
        # package's own from .env.example at bootstrap. Asserted against the
        # exclude list rather than by running --with-frontend, which this module
        # declines to exercise for the size of the copy — so the assertion is on
        # the rule rather than on a tree, and it fails if the rule is dropped.
        body = FIXTURE.read_text()
        excludes = body.split("FRONTEND_EXCLUDES=(", 1)[1].split(")", 1)[0]
        assert "--exclude '.env'" in excludes


@requires_built_frontend
class TestPackageStatesItsOwnProject:
    """The package says what it runs instead of inheriting the builder's tree."""

    @staticmethod
    def _env_value(dest, key):
        for line in (dest / ".env.example").read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1]
        raise AssertionError(f"{key} missing from the package's .env.example")

    def test_a_base_package_blanks_both_project_keys(self, tmp_path):
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        assert self._env_value(dest, "EPICURRENTS_PROJECT") == ""
        assert self._env_value(dest, "EPICURRENTS_PLUGINS") == ""

    def test_a_project_package_names_it(self, tmp_path):
        dest = tmp_path / "dist"
        assert _run(dest, "--dist", "--with-project", "example").returncode == 0
        assert self._env_value(dest, "EPICURRENTS_PROJECT") == "example"

    def test_a_base_package_ships_no_project_viewer_segment(self, tmp_path):
        # viewer-dist/<project>/ is named after the project it was built for, so a
        # sibling segment left over from another build would name it in a package
        # that carries nothing of it. Asserted as "no segment named after a project
        # the package lacks" rather than against a fixed list, because the rest of
        # that tree belongs to vendor_viewer and its layout is the pin's to decide.
        dest = tmp_path / "dist"
        assert _run(dest, "--dist").returncode == 0
        projects = {d.name for d in (REPO_ROOT / "projects").iterdir() if d.is_dir() and d.name != "__pycache__"}
        segments = {d.name for d in (dest / "frontend" / "viewer-dist").iterdir() if d.is_dir()}
        assert not segments & projects

    def test_the_builders_own_frontend_env_is_excluded(self):
        # frontend/.env names the builder's active project, their backend URL and
        # the hostnames their dev server answers to; the runner writes the
        # package's own from .env.example at bootstrap. Asserted against the
        # exclude list rather than by running --with-frontend, which this module
        # declines to exercise for the size of the copy — so the assertion is on
        # the rule rather than on a tree, and it fails if the rule is dropped.
        body = FIXTURE.read_text()
        excludes = body.split("FRONTEND_EXCLUDES=(", 1)[1].split(")", 1)[0]
        assert "--exclude '.env'" in excludes
