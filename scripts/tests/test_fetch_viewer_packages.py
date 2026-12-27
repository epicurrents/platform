"""Tests for scripts/fetch-viewer-packages.sh, with real git and repositories on disk in place of GitHub."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from .conftest import REPO_ROOT, stage_script

PINS = REPO_ROOT / "frontend" / "viewer-packages.txt"


def _git(directory: Path, *args: str) -> str:
    identity = {f"GIT_{role}_{key}": "t@example.org" for role in ("AUTHOR", "COMMITTER") for key in ("NAME", "EMAIL")}
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **identity, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"},
    ).stdout.strip()


def _commit(repository: Path, content: str) -> str:
    (repository / "package.json").write_text(content)
    _git(repository, "add", "package.json")
    _git(repository, "commit", "-qm", content)
    return _git(repository, "rev-parse", "HEAD")


class Checkout:
    """A platform checkout whose viewer pins one package, ``epicurrents/core``."""

    def __init__(self, root: Path):
        self.root = root / "platform"
        self.viewer = self.root / "frontend" / "viewer"
        self.viewer.mkdir(parents=True)
        _git(self.viewer, "init", "-q", "-b", "main")
        self.builder = _commit(self.viewer, "builder")
        self.upstream = root / "core"
        self.upstream.mkdir()
        _git(self.upstream, "init", "-q", "-b", "main")
        # GitHub serves any commit by its id; a repository on disk has to be told to.
        _git(self.upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.first = _commit(self.upstream, "first")
        self.second = _commit(self.upstream, "second")
        self.package = self.viewer / "epicurrents" / "core"
        self.pins = self.root / "frontend" / "viewer-packages.txt"
        self.pin(self.first)

    def pin(self, commit: str) -> None:
        self.pins.write_text(f"# comment\nbuilder {self.builder}\nepicurrents/core file://{self.upstream} {commit}\n")

    def run(self, *args: str) -> subprocess.CompletedProcess:
        script = stage_script("fetch-viewer-packages.sh", self.root)
        return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, check=False)

    def head(self) -> str:
        return _git(self.package, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path) -> Checkout:
    return Checkout(tmp_path)


def test_a_missing_package_is_fetched_at_its_pin_and_not_at_the_head(checkout):
    result = checkout.run()
    assert result.returncode == 0, result.stderr
    assert checkout.head() == checkout.first
    assert (checkout.package / "package.json").read_text() == "first"
    assert not (checkout.viewer / "build" / "fetch").exists()


def test_a_package_this_script_put_there_follows_the_pin(checkout):
    checkout.run()
    checkout.pin(checkout.second)
    assert checkout.run().returncode == 0
    assert checkout.head() == checkout.second
    checkout.pin(checkout.first)
    assert checkout.run().returncode == 0
    assert checkout.head() == checkout.first


def test_a_package_on_a_branch_is_left_alone(checkout):
    checkout.run()
    _git(checkout.package, "switch", "-qc", "work")
    checkout.pin(checkout.second)
    result = checkout.run()
    assert result.returncode == 0
    assert checkout.head() == checkout.first
    assert "on branch work" in result.stderr


def test_a_commit_made_on_the_detached_head_is_not_left_behind(checkout):
    checkout.run()
    mine = _commit(checkout.package, "mine")
    checkout.pin(checkout.second)
    result = checkout.run()
    assert result.returncode == 0
    assert checkout.head() == mine
    assert "did not put it" in result.stderr


def test_a_clone_somebody_made_is_neither_moved_nor_made_shallow(checkout):
    checkout.package.parent.mkdir(parents=True)
    _git(checkout.viewer, "clone", "-q", str(checkout.upstream), str(checkout.package))
    _git(checkout.package, "checkout", "-q", "--detach", checkout.second)
    assert checkout.run().returncode == 0
    assert checkout.head() == checkout.second
    assert not (checkout.package / ".git" / "shallow").exists()


def test_a_package_with_changes_is_left_alone(checkout):
    checkout.run()
    (checkout.package / "package.json").write_text("mine")
    checkout.pin(checkout.second)
    result = checkout.run()
    assert result.returncode == 0
    assert (checkout.package / "package.json").read_text() == "mine"
    assert "uncommitted changes" in result.stderr


def test_a_directory_without_its_own_git_is_left_alone(checkout):
    # Asked inside one, git answers for the viewer around it, which must not be moved.
    checkout.package.mkdir(parents=True)
    result = checkout.run()
    assert result.returncode == 0
    assert "not a git checkout" in result.stderr
    assert _git(checkout.viewer, "rev-parse", "HEAD") == checkout.builder


def test_a_failed_fetch_leaves_no_half_package_and_can_be_repeated(checkout):
    checkout.pin("0" * 40)
    assert checkout.run().returncode != 0
    assert not checkout.package.exists()
    checkout.pin(checkout.first)
    assert checkout.run().returncode == 0
    assert checkout.head() == checkout.first


def test_an_empty_submodule_is_named(checkout):
    shutil.rmtree(checkout.viewer)
    result = checkout.run()
    assert result.returncode != 0
    assert "git submodule update" in result.stderr


def test_record_pins_what_is_checked_out(checkout):
    checkout.run()
    checkout.pin(checkout.second)
    before = checkout.pins.read_text()
    assert checkout.run("--record").returncode == 0
    assert checkout.pins.read_text() == before.replace(checkout.second, checkout.first)


def test_record_refuses_uncommitted_changes(checkout):
    checkout.run()
    before = checkout.pins.read_text()
    (checkout.package / "package.json").write_text("mine")
    assert checkout.run("--record").returncode != 0
    assert checkout.pins.read_text() == before


def test_the_pins_were_made_for_the_submodule_that_is_checked_in():
    """Bumping frontend/viewer without a set of packages that builds with it breaks the build of a fresh clone."""
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-s", "frontend/viewer"], capture_output=True, text=True, check=False
    )
    if listed.returncode != 0 or not listed.stdout.startswith("160000"):
        pytest.skip("not a git checkout, so there is no submodule to compare with")
    builder = [line.split()[1] for line in PINS.read_text().splitlines() if line.startswith("builder ")]
    assert builder == [listed.stdout.split()[1]], "run scripts/fetch-viewer-packages.sh --record on a set that builds"
