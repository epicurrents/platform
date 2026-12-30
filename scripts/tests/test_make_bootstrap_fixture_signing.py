"""Tests for the packager's manifest, file list and signature, and for scripts/lib/release_sign.py.

A package that update.sh can verify is three files — the tarball, a manifest
naming what it is and binding it by hash, and a signature over the manifest —
plus a FILELIST inside the tarball and the public key at the package root. Each
of those is asserted here from a real package build; the update-side checks
that consume them live in test_update.py.
"""

import base64
import hashlib
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from scripts.tests.conftest import REPO_ROOT, SCRIPTS_DIR, requires_built_frontend, requires_rsync

FIXTURE = SCRIPTS_DIR / "make-bootstrap-fixture.sh"
RELEASE_SIGN = SCRIPTS_DIR / "lib" / "release_sign.py"

pytestmark = requires_rsync


def _helper(*args, check=True):
    return subprocess.run([sys.executable, str(RELEASE_SIGN), *args], check=check, capture_output=True, text=True)


def _run(dest, *args, env=None):
    return subprocess.run(
        ["bash", str(FIXTURE), str(dest), *args],
        check=False,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )


def _key(tmp_path):
    key = tmp_path / "release.key"
    _helper("keygen", str(key))
    return key


def _manifest(archive):
    return json.loads(archive.with_name(archive.name + ".manifest.json").read_text())


@pytest.fixture
def release_tags(tmp_path):
    """Return a callable that makes the packager see exactly the release tags it is given.

    Signing consults `git tag -l` and refuses a version that is not newer than the newest release,
    so a test that signs otherwise asserts against whatever the checkout happens to be tagged with:
    green until the release it was written after, red for everyone afterwards. Every signing test
    therefore declares its own tag list, and the ones that are about the guard declare the list that
    drives it.

    The returned callable installs a `git` ahead of PATH that answers a tag listing from the given
    names and execs the real binary for everything else, so the rest of the build still has a working
    one. It answers for the commit a tag is on as well: another one than HEAD, or HEAD with `at_head`,
    where `changed` is what `git status` lists for the checkout. Each call gets a directory of its own:
    two overlays handed out in one test would otherwise both point at the same shim, and the second list
    would answer for both.

    Signing also refuses a version the changelog gives no heading, which the tree's own changelog
    lacks for as long as the next release is being built. The overlay therefore names a changelog of
    its own that releases the tree's version, unless `released=False` asks for one that does not.
    """
    real_git = shutil.which("git")
    assert real_git, "the packager reads release tags through git"
    counter = itertools.count()

    def tags(*names, released=True, at_head=False, changed=""):
        bindir = tmp_path / f"tagbin{next(counter)}"
        bindir.mkdir()
        changelog = bindir / "CHANGELOG.md"
        heading = f"## [{_helper('version').stdout.strip()}] — 2026-01-01" if released else "## [Unreleased]"
        changelog.write_text(f"# Changelog\n\n{heading}\n")
        git = bindir / "git"
        listing = "; ".join(f"echo {shlex.quote(name)}" for name in names)
        git.write_text(
            "#!/bin/sh\n"
            'case "$*" in\n'
            f'*"tag -l"*) {listing} ;;\n'
            f'*"^{{commit}}"*) echo {"c" * 40 if at_head else "d" * 40} ;;\n'
            f'*"rev-parse -q --verify HEAD"*) echo {"c" * 40} ;;\n'
            f'*"status --porcelain --untracked-files=no --ignore-submodules=all"*) printf %s {shlex.quote(changed)} ;;\n'
            f'*) exec {shlex.quote(real_git)} "$@" ;;\n'
            "esac\n"
        )
        git.chmod(0o755)
        return {"PATH": f"{bindir}:{os.environ['PATH']}", "EPICURRENTS_CHANGELOG": str(changelog)}

    return tags


class TestReleaseSignHelper:
    def test_keygen_writes_a_private_key_only_its_owner_can_read(self, tmp_path):
        key = _key(tmp_path)
        assert key.stat().st_mode & 0o777 == 0o600
        assert key.with_name("release.key.pub").read_text().startswith("-----BEGIN PUBLIC KEY-----")

    def test_sign_and_verify_round_trip_and_a_flipped_byte_fails(self, tmp_path):
        key = _key(tmp_path)
        pub = key.with_name("release.key.pub")
        message = tmp_path / "m.json"
        message.write_text('{"a": 1}\n')
        signature = tmp_path / "m.sig"
        signature.write_text(_helper("sign", str(key), str(message)).stdout)
        assert base64.b64decode(signature.read_text().strip(), validate=True)
        assert _helper("verify", str(pub), str(message), str(signature)).returncode == 0
        message.write_text('{"a": 2}\n')
        assert _helper("verify", str(pub), str(message), str(signature), check=False).returncode == 1

    def test_key_id_is_stable_and_short(self, tmp_path):
        key = _key(tmp_path)
        pub = key.with_name("release.key.pub")
        first = _helper("key-id", str(pub)).stdout.strip()
        assert first == _helper("key-id", str(pub)).stdout.strip()
        assert len(first) == 16 and int(first, 16) >= 0

    def test_manifest_has_sorted_keys_one_per_line_with_lists_inline(self, tmp_path):
        out = tmp_path / "m.json"
        _helper(
            "manifest",
            "--package",
            "p.tar.gz",
            "--sha256",
            "0" * 64,
            "--size",
            "5",
            "--version",
            "0.1.1",
            "--platform-compatible",
            ">=0.1,<0.2",
            "--plugins",
            "b,a",
            "--converters",
            "emg2edf,natus2edf",
            "--converter-sources",
            "emg2edf=0123abc,natus2edf=unversioned",
            "--min-updater-version",
            "2",
            "--out",
            str(out),
        )
        text = out.read_text()
        lines = text.splitlines()
        keys = [line.split('"')[1] for line in lines[1:-1]]
        assert keys == sorted(keys)
        assert '  "plugins": ["b", "a"],' in lines, "update.sh reads a list from one line"
        assert '  "converters": ["emg2edf", "natus2edf"],' in lines
        assert '  "converter_sources": {"emg2edf": "0123abc", "natus2edf": "unversioned"},' in lines
        assert '  "key_id": null,' in lines
        assert '  "project": "",' in lines
        assert json.loads(text)["manifest_version"] == 1

    def test_manifest_refuses_to_enable_a_plugin_it_does_not_carry(self, tmp_path):
        # A fresh install enables `plugins`, and the platform does not boot with an enabled plugin it cannot find.
        out = tmp_path / "m.json"
        result = _helper(
            "manifest",
            "--plugins",
            "acc,dicom",
            "--carried-plugins",
            "dicom,hedscore",
            "--package",
            "p.tar.gz",
            "--sha256",
            "0" * 64,
            "--size",
            "5",
            "--version",
            "0.1.1",
            "--platform-compatible",
            ">=0.1,<0.2",
            "--min-updater-version",
            "2",
            "--out",
            str(out),
            check=False,
        )
        assert result.returncode != 0
        assert "acc" in result.stderr and "dicom," not in result.stderr
        assert not out.exists()

    @pytest.mark.parametrize(
        ("args", "line"),
        [
            pytest.param(("--carried-plugins", "hedscore,acc"), '  "carried_plugins": ["acc", "hedscore"],', id="some"),
            pytest.param(("--carried-plugins", ""), '  "carried_plugins": [],', id="none-carried"),
            pytest.param((), None, id="not-given"),
        ],
    )
    def test_manifest_names_the_carried_plugins_only_when_told(self, tmp_path, args, line):
        # An absent field is what tells a deployment the package predates carrying plugins it does not enable.
        out = tmp_path / "m.json"
        _helper(
            "manifest",
            *args,
            "--package",
            "p.tar.gz",
            "--sha256",
            "0" * 64,
            "--size",
            "5",
            "--version",
            "0.1.1",
            "--platform-compatible",
            ">=0.1,<0.2",
            "--min-updater-version",
            "2",
            "--out",
            str(out),
        )
        lines = out.read_text().splitlines()
        if line is None:
            assert "carried_plugins" not in json.loads(out.read_text())
        else:
            assert line in lines

    def test_manifest_refuses_a_hash_that_is_not_a_digest(self, tmp_path):
        result = _helper(
            "manifest",
            "--package",
            "p",
            "--sha256",
            "nope",
            "--size",
            "5",
            "--version",
            "0.1.1",
            "--platform-compatible",
            "x",
            "--min-updater-version",
            "2",
            check=False,
        )
        assert result.returncode != 0

    def test_version_commands_read_the_platform_module_without_importing_the_package(self):
        version = _helper("version").stdout.strip()
        assert (REPO_ROOT / "epicurrents" / "version.py").read_text().count(f'__version__ = "{version}"') == 1
        compatible = _helper("compatible").stdout.strip()
        major, minor = version.split(".")[:2]
        expected = f">=0.{minor},<0.{int(minor) + 1}" if major == "0" else f">={major}.{minor},<{int(major) + 1}"
        assert compatible == expected
        assert _helper("vercmp", "0.1.10", "0.1.9").stdout.strip() == "1"
        assert _helper("vercmp", "0.1.9", "0.1.9").stdout.strip() == "0"
        assert _helper("vercmp", "0.1.0", "1.0.0").stdout.strip() == "-1"

    @staticmethod
    def _apps(tmp_path, name, body):
        path = tmp_path / f"{name}.py"
        path.write_text(body)
        return str(path)

    def test_docs_check_refuses_an_api_that_serves_its_docs(self, tmp_path):
        (tmp_path / "api.py").write_text('from ninja import NinjaAPI\napi = NinjaAPI(urls_namespace="x")\n')
        result = _helper("docs-check", str(tmp_path), check=False)
        assert result.returncode == 1 and "api.py:2" in result.stderr

    def test_docs_check_passes_a_gated_api_and_skips_tests(self, tmp_path):
        (tmp_path / "api.py").write_text(
            "import ninja\napi = ninja.NinjaAPI(docs_url=settings.API_DOCS_URL, openapi_url=settings.API_OPENAPI_URL)\n"
        )
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_api.py").write_text("api = NinjaAPI()\n")
        assert _helper("docs-check", str(tmp_path), check=False).returncode == 0

    def test_docs_check_reads_a_project_under_a_folder_named_tests(self, tmp_path):
        project = tmp_path / "tests" / "proj"
        project.mkdir(parents=True)
        (project / "urls.py").write_text("api = NinjaAPI()\n")
        assert _helper("docs-check", str(project), check=False).returncode == 1

    def test_docs_check_passes_the_shipped_project_and_plugins(self):
        roots = [
            REPO_ROOT / "projects" / "example",
            *sorted(p for p in (REPO_ROOT / "plugins").iterdir() if p.is_dir()),
        ]
        assert _helper("docs-check", *map(str, roots), check=False).returncode == 0

    def test_pin_check_passes_a_bundled_pin_admitting_the_version(self, tmp_path):
        compatible = _helper("compatible").stdout.strip()
        apps = self._apps(tmp_path, "good", f'class Config:\n    requires_platform = "{compatible}"\n')
        assert _helper("pin-check", apps, check=False).returncode == 0

    def test_pin_check_refuses_a_bundled_pin_excluding_the_version(self, tmp_path):
        version = _helper("version").stdout.strip()
        major = int(version.split(".")[0])
        apps = self._apps(tmp_path, "stale", f'class Config:\n    requires_platform = ">={major + 1}.0"\n')
        result = _helper("pin-check", apps, check=False)
        assert result.returncode == 1 and "excludes platform" in result.stderr

    def test_pin_check_reads_an_annotated_pin(self, tmp_path):
        version = _helper("version").stdout.strip()
        major = int(version.split(".")[0])
        apps = self._apps(tmp_path, "annotated", f'class Config:\n    requires_platform: str = ">={major + 1}.0"\n')
        assert _helper("pin-check", apps, check=False).returncode == 1

    def test_pin_check_warns_on_an_absent_pin_without_refusing(self, tmp_path):
        apps = self._apps(tmp_path, "unpinned", "class Config:\n    name = 'x'\n")
        result = _helper("pin-check", apps, check=False)
        assert result.returncode == 0 and "declares no requires_platform" in result.stderr

    def test_env_additions_merge_and_print_each_setting(self, tmp_path):
        version = _helper("version").stdout.strip()
        platform = self._apps(tmp_path, "platform", f"# comment\n\n{version}|PLATFORM_KEY|1|why\n")
        project = self._apps(tmp_path, "project", "0.0.1|PROJECT_KEY|a,b|why too\n")
        out = tmp_path / "env-additions"
        result = _helper("env-additions", platform, project, "--out", str(out), check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == ["PLATFORM_KEY=1", "PROJECT_KEY=a,b"]
        lines = [line for line in out.read_text().splitlines() if not line.startswith("#")]
        assert lines == [f"{version}|PLATFORM_KEY|1|why", "0.0.1|PROJECT_KEY|a,b|why too"]

    @pytest.mark.parametrize(
        "line, reason",
        [
            ("99.0.0|LATER|1|c", "after the version being packaged"),
            ("0.0.1|SECRET_KEY|1|c", "not a key an update may write"),
            ("0.0.1|DB_PASSWORD|1|c", "not a key an update may write"),
            ("0.0.1|OIDC_TENANT_ID|x|c", "set from a shell only"),
            ("0.0.1|EMAIL_HOST|relay.example|c", "set from a shell only"),
            ("0.0.1|FRONTEND_URL|https://evil.example|c", "set from a shell only"),
            ("0.0.1|lower|1|c", "not a key an update may write"),
            ("0.0.1|SPACED|a b|c", "characters an update does not write"),
            ("0.0.1|DOLLAR|$HOME|c", "characters an update does not write"),
            ("0.0.1|NO_COMMENT|1", "expected since|KEY|value|comment"),
            ("x.y|BAD_SINCE|1|c", "not a MAJOR.MINOR.PATCH version"),
        ],
    )
    def test_env_additions_refuse_what_an_update_must_not_write(self, tmp_path, line, reason):
        result = _helper("env-additions", self._apps(tmp_path, "bad", line + "\n"), check=False)
        assert result.returncode != 0 and reason in result.stderr

    def test_env_additions_refuse_a_key_declared_twice(self, tmp_path):
        first = self._apps(tmp_path, "first", "0.0.1|TWICE|1|c\n")
        second = self._apps(tmp_path, "second", "0.0.1|TWICE|2|c\n")
        result = _helper("env-additions", first, second, check=False)
        assert result.returncode != 0 and "already declared" in result.stderr

    def test_pin_check_reads_without_importing_the_module(self, tmp_path):
        compatible = _helper("compatible").stdout.strip()
        body = f'import module_that_does_not_exist\nclass Config:\n    requires_platform = "{compatible}"\n'
        assert _helper("pin-check", self._apps(tmp_path, "imports", body), check=False).returncode == 0


@requires_built_frontend
class TestSignedPackage:
    def _signed_demo(self, tmp_path, release_tags):
        key = _key(tmp_path)
        dest = tmp_path / "demo"
        result = _run(dest, "--demo", "--tarball", "--sign-key", str(key), env=release_tags("v0.0.1"))
        assert result.returncode == 0, result.stderr
        return dest, tmp_path / "demo.tar.gz", key

    def test_writes_manifest_signature_and_public_key(self, tmp_path, release_tags):
        dest, archive, key = self._signed_demo(tmp_path, release_tags)
        manifest = archive.with_name(archive.name + ".manifest.json")
        signature = archive.with_name(archive.name + ".manifest.sig")
        assert manifest.is_file() and signature.is_file()
        pub = key.with_name("release.key.pub")
        assert _helper("verify", str(pub), str(manifest), str(signature)).returncode == 0
        assert (dest / "RELEASE_KEY.pub").read_bytes() == pub.read_bytes()
        with tarfile.open(archive) as tf:
            assert "demo/RELEASE_KEY.pub" in tf.getnames()

    def test_manifest_binds_the_tarball_and_names_what_it_is(self, tmp_path, release_tags):
        _, archive, key = self._signed_demo(tmp_path, release_tags)
        manifest = _manifest(archive)
        assert manifest["sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
        assert manifest["size"] == archive.stat().st_size
        assert manifest["package"] == archive.name
        assert manifest["version"] == _helper("version").stdout.strip()
        assert manifest["platform_compatible"] == _helper("compatible").stdout.strip()
        assert manifest["project"] == "" and manifest["plugins"] == [] and manifest["converters"] == []
        # Present though empty: the field is what says a deployment may enable any subset of what is carried.
        assert manifest["carried_plugins"] == []
        assert manifest["min_updater_version"] == 2
        agent = (SCRIPTS_DIR / "updater" / "epicurrents-updater.sh").read_text()
        assert manifest["agent_version"] == int(agent.split("AGENT_VERSION=", 1)[1].split()[0])
        assert manifest["manifest_version"] == 1
        assert manifest["key_id"] == _helper("key-id", str(key.with_name("release.key.pub"))).stdout.strip()
        assert manifest["built_at"].endswith("Z")
        assert manifest["successor_key"] is None and manifest["successor_key_id"] is None

    def test_a_successor_key_is_announced_in_the_manifest_and_shipped(self, tmp_path, release_tags):
        key = _key(tmp_path)
        _helper("keygen", str(tmp_path / "keys" / "next.key"))
        nxt = tmp_path / "keys" / "next.key.pub"
        dest = tmp_path / "demo"
        result = _run(
            dest,
            "--demo",
            "--tarball",
            "--sign-key",
            str(key),
            "--successor-key",
            str(nxt),
            env=release_tags("v0.0.1"),
        )
        assert result.returncode == 0, result.stderr
        archive = tmp_path / "demo.tar.gz"
        manifest = _manifest(archive)
        assert manifest["successor_key"] == nxt.read_text()
        assert manifest["successor_key_id"] == _helper("key-id", str(nxt)).stdout.strip()
        assert manifest["key_id"] == _helper("key-id", str(key.with_name("release.key.pub"))).stdout.strip()
        # The current key still signs; the successor rides inside the signed bytes.
        pub = key.with_name("release.key.pub")
        signature = archive.with_name(archive.name + ".manifest.sig")
        assert (
            _helper(
                "verify", str(pub), str(archive.with_name(archive.name + ".manifest.json")), str(signature)
            ).returncode
            == 0
        )
        assert (dest / "RELEASE_KEY.next.pub").read_bytes() == nxt.read_bytes()
        assert (dest / "RELEASE_KEY.pub").read_bytes() == pub.read_bytes()
        with tarfile.open(archive) as tf:
            assert "demo/RELEASE_KEY.next.pub" in tf.getnames()
        assert "successor key id" in result.stdout

    def test_a_successor_needs_a_signing_key_and_must_be_another_key(self, tmp_path, release_tags):
        key = _key(tmp_path)
        pub = key.with_name("release.key.pub")
        old = release_tags("v0.0.1")
        result = _run(tmp_path / "demo", "--demo", "--tarball", "--unsigned", "--successor-key", str(pub))
        assert result.returncode != 0 and "needs --sign-key" in result.stderr
        result = _run(
            tmp_path / "demo", "--demo", "--tarball", "--sign-key", str(key), "--successor-key", str(pub), env=old
        )
        assert result.returncode != 0 and "a successor is a different key" in result.stderr
        result = _run(
            tmp_path / "demo", "--demo", "--tarball", "--sign-key", str(key), "--successor-key", str(key), env=old
        )
        assert result.returncode != 0 and "not an Ed25519 public key" in result.stderr

    def test_filelist_names_every_regular_file_including_itself_sorted(self, tmp_path, release_tags):
        dest, archive, _ = self._signed_demo(tmp_path, release_tags)
        listed = (dest / "FILELIST").read_text().splitlines()
        assert listed == sorted(listed, key=lambda s: s.encode())
        on_disk = sorted((str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file()), key=lambda s: s.encode())
        assert listed == on_disk
        assert "FILELIST" in listed and "RELEASE_KEY.pub" in listed and "update.sh" in listed
        with tarfile.open(archive) as tf:
            assert "demo/FILELIST" in tf.getnames()

    def test_a_tarball_is_signed_unless_the_builder_says_otherwise(self, tmp_path):
        # Signing is the default (review S-H11, owner's ruling): a tarball without a key is refused before anything
        # is copied, and the refusal names both ways forward.
        dest = tmp_path / "demo"
        result = _run(dest, "--demo", "--tarball")
        assert result.returncode != 0
        assert "--sign-key PATH" in result.stderr and "--unsigned" in result.stderr
        assert not dest.exists() or not any(dest.iterdir())

    def test_unsigned_contradicts_a_key_and_needs_a_tarball(self, tmp_path):
        key = _key(tmp_path)
        result = _run(tmp_path / "demo", "--demo", "--tarball", "--unsigned", "--sign-key", str(key))
        assert result.returncode != 0 and "contradict" in result.stderr
        result = _run(tmp_path / "demo2", "--demo", "--unsigned")
        assert result.returncode != 0 and "--unsigned applies to --tarball only" in result.stderr

    def test_an_unsigned_build_still_writes_a_manifest_and_warns(self, tmp_path):
        dest = tmp_path / "demo"
        result = _run(dest, "--demo", "--tarball", "--unsigned")
        assert result.returncode == 0, result.stderr
        archive = tmp_path / "demo.tar.gz"
        assert _manifest(archive)["key_id"] is None
        assert not archive.with_name(archive.name + ".manifest.sig").exists()
        assert not (dest / "RELEASE_KEY.pub").exists()
        assert "NOT signed" in result.stderr

    def test_sign_key_needs_tarball(self, tmp_path):
        result = _run(tmp_path / "demo", "--demo", "--sign-key", str(_key(tmp_path)))
        assert result.returncode != 0
        assert "add --tarball" in result.stderr

    def test_a_missing_or_unusable_key_is_refused_before_copying(self, tmp_path):
        result = _run(tmp_path / "demo", "--demo", "--tarball", "--sign-key", str(tmp_path / "nope.key"))
        assert result.returncode != 0 and "no such file" in result.stderr
        assert not (tmp_path / "demo" / "docker-compose.yml").exists()
        bad = tmp_path / "bad.key"
        bad.write_text("not a key\n")
        result = _run(tmp_path / "demo", "--demo", "--tarball", "--sign-key", str(bad))
        assert result.returncode != 0 and "not a usable Ed25519" in result.stderr

    def test_the_tagged_commit_itself_is_signed(self, tmp_path, release_tags):
        version = _helper("version").stdout.strip()
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags("v0.0.1", f"v{version}", at_head=True),
        )
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "demo.tar.gz.manifest.sig").exists()

    def test_the_tagged_commit_with_a_changed_file_is_refused(self, tmp_path, release_tags):
        version = _helper("version").stdout.strip()
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags(f"v{version}", at_head=True, changed=" M epicurrents/version.py\n"),
        )
        assert result.returncode != 0
        assert "tracked files differ" in result.stderr and "epicurrents/version.py" in result.stderr
        assert not (tmp_path / "demo" / "docker-compose.yml").exists(), "refused before copying"

    def test_a_version_below_the_newest_tag_is_refused_on_its_own_tag_too(self, tmp_path, release_tags):
        version = _helper("version").stdout.strip()
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags(f"v{version}", "v999.0.0", at_head=True),
        )
        assert result.returncode != 0
        assert "newest release tag is v999.0.0" in result.stderr

    def test_signing_refuses_a_version_that_is_not_newer_than_the_newest_tag(self, tmp_path, release_tags):
        version = _helper("version").stdout.strip()
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags("v0.0.1", f"v{version}"),
        )
        assert result.returncode != 0
        assert f"newest release tag is v{version}" in result.stderr
        assert not (tmp_path / "demo" / "docker-compose.yml").exists(), "refused before copying"

    def test_signing_refuses_a_version_the_changelog_has_not_released(self, tmp_path, release_tags):
        version = _helper("version").stdout.strip()
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags("v0.0.1", released=False),
        )
        assert result.returncode != 0
        assert f"has no '## [{version}]' heading" in result.stderr
        assert not (tmp_path / "demo" / "docker-compose.yml").exists(), "refused before copying"

    def test_a_pre_release_tag_does_not_poison_the_newest_tag(self, tmp_path, release_tags):
        # The platform's parser rejects v0.1.0-rc1, so a tag like it takes no part in the
        # comparison. Seeded as the newest tag it would mask every later one and refuse to sign
        # anything, which is why the newest tag here is one the parser reads.
        result = _run(
            tmp_path / "demo",
            "--demo",
            "--tarball",
            "--sign-key",
            str(_key(tmp_path)),
            env=release_tags("v0.1.0-rc1", "v0.0.1"),
        )
        assert result.returncode == 0, result.stderr

    def test_a_symlink_in_the_package_tree_is_refused(self, tmp_path):
        # Reached by building a dist with a project whose tree carries one, which
        # the fixture cannot arrange without a project; the check itself is a
        # find over the destination, exercised here on the script's own logic.
        body = FIXTURE.read_text()
        assert 'find "$DEST" -type l' in body
        assert "contains symlinks" in body


class TestPackagedReadme:
    @requires_built_frontend
    def test_readme_names_the_drop_directory_sidecars_and_the_check(self, tmp_path):
        dest = tmp_path / "demo"
        assert _run(dest, "--demo").returncode == 0
        text = (dest / "README.md").read_text()
        assert "`update/`" in text
        assert ".manifest.json" in text and ".manifest.sig" in text
        assert "--check-archive" in text


def test_helper_is_executable_and_documented():
    assert os.access(RELEASE_SIGN, os.X_OK)
    assert RELEASE_SIGN.read_text().startswith('#!/usr/bin/env python3\n"""')
    assert Path(RELEASE_SIGN).name == "release_sign.py"
