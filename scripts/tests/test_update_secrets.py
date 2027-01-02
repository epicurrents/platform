"""A site's secret files never travel in a package, and the host scripts keep them private (S-H14 and B-02).

Review finding 5e-03 (S-H14): the packager copied a project's or plugin's working tree, ``.env``, ``.env.*`` and key
files included, and ``update.sh`` refused ``.env`` only at the top of a package, so applying a package replaced the
target deployment's own ``projects/<name>/.env``, signed or not, without a word. V2 confirmed it with a real rsync.
These tests are those runs, inverted, and the guard that keeps the packager's list and update.sh's list equal.

Review finding B-02: ``.env`` and the update snapshots (a full database dump and a copy of ``.env``) were written at
the caller's umask, so any local account on the host could read them.
"""

import re
import shutil
import subprocess
import uuid

import pytest

from scripts.tests.conftest import REPO_ROOT, SCRIPTS_DIR, requires_rsync, run_script
from scripts.tests.test_update import (
    _build_package,
    _deploy,
    _deploy_apart,
    _nothing_touched,
    _progress,
    _restorable,
    _run_apart,
    needs_rsync,
)

UPDATE_SH = SCRIPTS_DIR / "update.sh"
PACKAGER = SCRIPTS_DIR / "make-bootstrap-fixture.sh"

#: The harness stubs chmod to protect the host; these tests are about the modes, so they need the real one.
REAL_CHMOD = 'exec /bin/chmod "$@"'

BUILDER = "PROJECT_SECRET=from-the-builders-working-tree\n"
TARGET = "PROJECT_SECRET=the-target-deployments-own\nSITE_ONLY_KEY=kept-by-the-operator\n"

#: One file per name the two lists carry, at the depths a project or plugin puts them.
SECRET_MEMBERS = [
    "projects/clinic/.env",
    "projects/clinic/.env.production",
    "projects/clinic/signing.pem",
    "projects/clinic/keys/oidc.key",
    "projects/clinic/keys/client.p12",
    "plugins/dicom/certs/store.pfx",
    "projects/clinic/deploy/id_ed25519",
    "projects/clinic/deploy/id_rsa",
    "id_ecdsa",
    "plugins/dicom/.env",
    "examples/evidence-host/shipper-password",
    "anchor-signing-key",
    "smtp-password",
    "watchdog-url",
]


def _update_sh_names():
    match = re.search(r"^SECRET_FILE_NAMES=\((.*?)\)$", UPDATE_SH.read_text(), flags=re.MULTILINE)
    assert match, "SECRET_FILE_NAMES not found in update.sh"
    return [name.strip("'\"") for name in match.group(1).split()]


def _packager_names():
    match = re.search(r"^SECRET_EXCLUDES=\(\n(.*?)^\)", PACKAGER.read_text(), flags=re.MULTILINE | re.DOTALL)
    assert match, "SECRET_EXCLUDES not found in the packager"
    pairs = re.findall(r"--(include|exclude) '([^']+)'", match.group(1))
    return pairs


class TestTheListsAgree:
    def test_the_packager_excludes_what_update_sh_refuses(self):
        pairs = _packager_names()
        assert pairs[0] == ("include", ".env.example"), "the template must be let through before the patterns"
        assert [name for kind, name in pairs if kind == "exclude"] == _update_sh_names()

    def test_update_sh_matches_its_names_the_same_way_in_all_three_places(self):
        # The regular expression (content screen), the case pattern (prune) and the array (overlay) are three
        # spellings of one list. A name in one and not the others is a gap.
        body = UPDATE_SH.read_text()
        regex = re.search(r"^SECRET_FILE_RE='(.*)'$", body, flags=re.MULTILINE).group(1)
        case = re.search(r"^        (\.env\|\.env\.\*\|.*)\) return 0 ;;$", body, flags=re.MULTILINE).group(1)
        names = _update_sh_names()
        assert case.split("|") == names
        compiled = re.compile(regex)
        for name in names:
            sample = name.replace("*", "x")
            assert compiled.search(f"projects/p/{sample}"), name
            assert compiled.search(sample), name
        assert compiled.search("projects/p/.env.example"), "the regex matches the template; the caller drops it"


class TestUpdateRefusesAPackageCarryingASecret:
    @pytest.mark.parametrize("member", SECRET_MEMBERS)
    def test_signed_or_not_it_is_refused(self, fakebin, tmp_path, member):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, files={member: BUILDER})
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert "refused=contents" in _progress(result)
        assert "hold a site's secrets" in result.stderr and member in result.stderr
        _nothing_touched(fakebin, tmp_path)

    def test_the_env_template_at_any_depth_still_ships(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path, files={".env.example": "A=\n", "projects/clinic/.env.example": "B=\n"})
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_the_overlay_never_writes_a_secret_name(self, fakebin, tmp_path):
        # Behind the content screen, for a package that reached the overlay some other way.
        _deploy(fakebin, tmp_path)
        _build_package(tmp_path)
        fakebin.stub("rsync")
        result = run_script("update.sh", fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        line = next(c for c in fakebin.calls() if c.startswith("rsync -a"))
        assert "--include=.env.example" in line
        for name in _update_sh_names():
            assert f"--exclude={name}" in line, name
        assert line.index("--include=.env.example") < line.index("--exclude=.env.*")


@needs_rsync
class TestTheTargetsOwnFileSurvives:
    """V2's ``Test5eNV2``, inverted, with a real rsync and tar."""

    def _target_project(self, root, *, git=False):
        proj = root / "projects" / "clinic"
        proj.mkdir(parents=True)
        (proj / ".env").write_text(TARGET)
        (proj / "settings.py").write_text("# old\n")
        if git:
            (proj / ".git").mkdir()
        return proj

    @pytest.mark.parametrize("git", [False, True])
    def test_a_package_carrying_the_projects_env_is_refused_and_changes_nothing(self, fakebin, tmp_path, git):
        root = _deploy_apart(fakebin, tmp_path, EPICURRENTS_PROJECT="clinic")
        proj = self._target_project(root, git=git)
        archive = _build_package(
            tmp_path,
            files={"projects/clinic/.env": BUILDER, "projects/clinic/settings.py": "# new and longer\n"},
            project="clinic",
        )
        result = _run_apart(fakebin, tmp_path, root, "--archive", str(archive))
        assert result.returncode != 0
        assert "projects/clinic/.env" in result.stderr
        assert (proj / ".env").read_text() == TARGET
        assert (proj / "settings.py").read_text() == "# old\n"

    def test_a_later_package_does_not_prune_a_project_env_an_earlier_one_shipped(self, fakebin, tmp_path):
        # A deployment that applied a package from before the fix has projects/clinic/.env in its installed file
        # list. The next package does not ship it, and the prune must not take the file the project now reads.
        root = _deploy_apart(fakebin, tmp_path, EPICURRENTS_PROJECT="clinic")
        proj = self._target_project(root)
        (root / ".epicurrents-files").write_text(
            "epicurrents/version.py\nprojects/clinic/.env\nprojects/clinic/settings.py\n"
        )
        archive = _build_package(
            tmp_path, files={"projects/clinic/settings.py": "# new and longer\n"}, project="clinic"
        )
        result = _run_apart(fakebin, tmp_path, root, "--archive", str(archive))
        assert result.returncode == 0, result.stderr
        assert (proj / ".env").read_text() == TARGET
        assert (proj / "settings.py").read_text() == "# new and longer\n"


@requires_rsync
class TestThePackagerLeavesSecretsBehind:
    """5e-03's run, inverted: a project working tree with secret files beside its code."""

    @pytest.fixture
    def project_with_secrets(self):
        name = f"zz_secrets_{uuid.uuid4().hex[:8]}"
        tree = REPO_ROOT / "projects" / name
        shutil.copytree(REPO_ROOT / "projects" / "example", tree, ignore=shutil.ignore_patterns("__pycache__"))
        for rel in (".env", ".env.production", "signing.pem", "keys/oidc.key", ".coverage", "smtp-password"):
            path = tree / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(BUILDER)
        (tree / ".env.example").write_text("PROJECT_SECRET=\n")
        # Everything is tracked at this point: the names are the check that holds for a secret somebody committed.
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
        subprocess.run(["git", "-C", str(tree), "add", "-A", "-f"], check=True)
        try:
            yield name
        finally:
            shutil.rmtree(tree)

    def _package(self, tmp_path, project, *args):
        return subprocess.run(
            ["bash", str(PACKAGER), str(tmp_path / "pkg"), "--with-project", project, *args],
            check=False,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )

    def test_what_git_does_not_track_is_left_out_and_named(self, tmp_path, project_with_secrets):
        tree = REPO_ROOT / "projects" / project_with_secrets
        (tree / ".gitignore").write_text("*.netrc\n")
        (tree / "prod.env").write_text(BUILDER)
        (tree / "my.netrc").write_text(BUILDER)
        (tree / "deleted.py").write_text("")
        subprocess.run(["git", "-C", str(tree), "add", "deleted.py"], check=True)
        (tree / "deleted.py").unlink()
        result = self._package(tmp_path, project_with_secrets)
        assert result.returncode == 0, result.stderr
        shipped = tmp_path / "pkg" / "projects" / project_with_secrets
        assert (shipped / "apps.py").is_file()
        assert (shipped / "migrations" / "__init__.py").is_file()
        for rel in ("prod.env", "my.netrc", ".git"):
            assert not (shipped / rel).exists(), rel
        left_out = result.stderr.split("Left out of", 1)[1]
        assert "prod.env" in left_out and "my.netrc" in left_out

    def test_a_nested_repository_ships_what_it_tracks_and_names_the_rest(self, tmp_path, project_with_secrets):
        # git lists a repository inside another one as a single entry, so the packager asks it separately.
        tree = REPO_ROOT / "projects" / project_with_secrets
        nested = tree / "vendored"
        nested.mkdir()
        (nested / "code.py").write_text("")
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false"]
        git += ["-c", "core.hooksPath=/dev/null", "-C"]
        subprocess.run([*git, str(nested), "init", "-q"], check=True)
        subprocess.run([*git, str(nested), "add", "code.py"], check=True)
        subprocess.run([*git, str(nested), "commit", "-q", "-m", "code"], check=True)
        subprocess.run([*git, str(tree), "add", "vendored"], check=True, capture_output=True)
        (nested / "prod.env").write_text(BUILDER)
        result = self._package(tmp_path, project_with_secrets)
        assert result.returncode == 0, result.stderr
        shipped = tmp_path / "pkg" / "projects" / project_with_secrets / "vendored"
        assert (shipped / "code.py").is_file()
        assert not (shipped / "prod.env").exists()
        assert not (shipped / ".git").exists()
        assert "    vendored/prod.env\n" in result.stderr

    def test_a_nested_repository_that_is_not_checked_out_is_named(self, tmp_path, project_with_secrets):
        tree = REPO_ROOT / "projects" / project_with_secrets
        entry = f"160000,{'1' * 40},vendored"
        subprocess.run(["git", "-C", str(tree), "update-index", "--add", "--cacheinfo", entry], check=True)
        (tree / "vendored").mkdir()
        result = self._package(tmp_path, project_with_secrets)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "pkg" / "projects" / project_with_secrets / "vendored").exists()
        assert f"Nothing of projects/{project_with_secrets}/vendored ships" in result.stderr

    def test_untracked_files_ship_on_request_and_the_names_still_hold(self, tmp_path, project_with_secrets):
        (REPO_ROOT / "projects" / project_with_secrets / "model.onnx").write_text("weights")
        result = self._package(tmp_path, project_with_secrets, "--with-untracked")
        assert result.returncode == 0, result.stderr
        shipped = tmp_path / "pkg" / "projects" / project_with_secrets
        assert (shipped / "model.onnx").is_file()
        assert not (shipped / ".env").exists()

    def test_a_project_git_does_not_know_is_refused(self, tmp_path, project_with_secrets):
        shutil.rmtree(REPO_ROOT / "projects" / project_with_secrets / ".git")
        result = self._package(tmp_path, project_with_secrets)
        assert result.returncode != 0
        assert "git tracks no file in" in result.stderr and "--with-untracked" in result.stderr

    def test_only_the_template_ships(self, tmp_path, project_with_secrets):
        result = self._package(tmp_path, project_with_secrets)
        assert result.returncode == 0, result.stderr
        shipped = tmp_path / "pkg" / "projects" / project_with_secrets
        assert (shipped / "apps.py").is_file()
        assert (shipped / ".env.example").is_file()
        for rel in (".env", ".env.production", "signing.pem", "keys/oidc.key", ".coverage", "smtp-password"):
            assert not (shipped / rel).exists(), rel


class TestFileModes:
    """B-02: the deployment's secrets are the owner's alone whatever the umask the operator's shell has."""

    def _update(self, fakebin, tmp_path, *args):
        _deploy(fakebin, tmp_path)
        (tmp_path / ".env").chmod(0o644)
        fakebin.stub("chmod", body=REAL_CHMOD)
        return run_script("update.sh", fakebin, cwd=tmp_path, args=["--from", "repo", "--no-pull", *args])

    def test_an_update_leaves_env_and_its_snapshot_private(self, fakebin, tmp_path):
        result = self._update(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
        backups = tmp_path / "backups"
        assert backups.stat().st_mode & 0o777 == 0o700
        snap = next(backups.glob("pre-update-*"))
        assert snap.stat().st_mode & 0o777 == 0o700
        for name in ("code.tar.gz", "db.sql.gz", ".env", "MANIFEST"):
            assert (snap / name).stat().st_mode & 0o077 == 0, name

    def test_a_backups_directory_an_earlier_version_left_open_is_closed(self, fakebin, tmp_path):
        (tmp_path / "backups").mkdir(mode=0o755)
        (tmp_path / "backups").chmod(0o755)
        result = self._update(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "backups").stat().st_mode & 0o777 == 0o700

    def test_a_restored_env_is_private_even_from_an_old_snapshot(self, fakebin, tmp_path):
        _deploy(fakebin, tmp_path)
        fakebin.stub("chmod", body=REAL_CHMOD)
        snap = _restorable(tmp_path / "backups" / "pre-configure-20260101-000000")
        (snap / ".env").write_text((tmp_path / ".env").read_text())
        (snap / ".env").chmod(0o644)
        (tmp_path / ".env").chmod(0o644)
        result = run_script(
            "update.sh",
            fakebin,
            cwd=tmp_path,
            args=["--rollback", "--config-only", "--snapshot", snap.name, "--yes"],
        )
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


class TestEnvIsCreatedPrivate:
    """The bootstrap and the packaged runners seed .env from the template; nothing they write is world-readable."""

    @pytest.mark.parametrize("script", ["make-bootstrap-fixture.sh", "lib/bootstrap_steps.sh"])
    def test_no_env_write_outside_a_private_umask(self, script):
        body = (SCRIPTS_DIR / script).read_text()
        assert not re.search(r"^\s*cp \.env\.example \.env\s*$", body, flags=re.MULTILINE)
        for line in re.findall(r"^.*> \.env\.tmp.*$", body, flags=re.MULTILINE):
            assert "umask 077" in line, line
