"""Tests for sealed files, from the command that makes one to the host command that applies it.

The maker, ``scripts/lib/seal_secrets.py``, seals with ``cryptography``; the host
agent's ``apply-secrets`` opens with the system's ``openssl``, as a deployment does.
Both real halves run here, against the staged deployment and the container stubs of
``test_updater_agent.py``, so a change of format in one of them fails.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.tests.conftest import SCRIPTS_DIR
from scripts.tests.test_updater_agent import AGENT, _environment, _stage

sys.path.insert(0, str(SCRIPTS_DIR / "lib"))
import seal_secrets

PASSWORD = "tem-secret-Zq9~x_7"
OLD_ENV = "HOST_PORT=8001\nEMAIL_HOST=old.example\nEMAIL_HOST_PASSWORD=old-password\n"

pytestmark = pytest.mark.skipif(
    b"OpenSSL 3" not in subprocess.run(["openssl", "version"], capture_output=True, check=False).stdout,
    reason="the host half opens sealed files with OpenSSL 3",
)


@pytest.fixture(scope="module")
def release_key():
    return Ed25519PrivateKey.generate()


@pytest.fixture(scope="module")
def site_pair(tmp_path_factory):
    """One site key for the module: generating 4096 bits takes seconds."""
    directory = tmp_path_factory.mktemp("site")
    key, pub = directory / "secrets.key", directory / "secrets.pub"
    bits = ["-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:4096"]
    subprocess.run(["openssl", "genpkey", *bits, "-out", str(key)], check=True, capture_output=True)
    subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout", "-out", str(pub)], check=True)
    return key, pub


@pytest.fixture
def site(tmp_path, fakebin, release_key, site_pair):
    staged = _stage(tmp_path, fakebin, enabled=False)
    fakebin.stub("mv", body='exec /bin/mv "$@"')
    (staged.root / ".env").write_text(OLD_ENV)
    (staged.config_dir / "release.pub").write_bytes(seal_secrets.release_sign._public_pem(release_key.public_key()))
    for path in site_pair:
        shutil.copy(path, staged.config_dir)
    (staged.fake_dir / "container-borg").write_text("old-borg")
    return staged


def _sealed(staged, site_pair, release_key, values=None, *, name="file.sealed", issued=None, expires=None) -> Path:
    key, fingerprint = seal_secrets._load_site_key(site_pair[1])
    issued = int(time.time()) if issued is None else issued
    text = seal_secrets.seal(
        key,
        fingerprint,
        release_key,
        {"EMAIL_HOST_PASSWORD": PASSWORD} if values is None else values,
        issued_at=issued,
        expires_at=issued + 3600 if expires is None else expires,
    )
    path = staged.root.parent / name
    path.write_text(text)
    return path


def _agent(staged, *args, **env):
    return subprocess.run(
        ["bash", str(staged.lib_dir / "epicurrents-updater.sh"), *map(str, args)],
        check=False,
        cwd=str(staged.root.parent),
        env=_environment(staged, **{"EPICURRENTS_UPDATER_ALLOW_UNPRIVILEGED": "1", **env}),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _apply(staged, path, *args, **env):
    return _agent(staged, "apply-secrets", path, "--yes", *args, **env)


def _env(staged) -> str:
    return (staged.root / ".env").read_text()


def _refused(staged, result, message):
    assert result.returncode != 0
    assert message in result.stderr and "Nothing was changed" in result.stderr, result.stderr
    assert _env(staged) == OLD_ENV and not (staged.root / ".env.rotated").exists()
    assert not staged.fakebin.has_call("--force-recreate")
    assert not list((staged.state_dir / "work").glob(".sealed.*"))


def test_both_halves_hold_the_same_table():
    table = re.search(r"^SEALABLE_KEYS='(.*?)'$", AGENT.read_text(), re.MULTILINE | re.DOTALL).group(1)
    assert json.loads(table)["keys"] == seal_secrets.SEALABLE


def test_every_sealable_setting_is_one_env_example_shows():
    shown = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]*)=", (SCRIPTS_DIR.parent / ".env.example").read_text(), re.MULTILINE))
    assert set(seal_secrets.SEALABLE) <= shown


class TestApply:
    def test_the_values_are_written_and_the_secret_is_shown_nowhere(self, site, site_pair, release_key):
        path = _sealed(
            site, site_pair, release_key, {"EMAIL_HOST": "smtp.example.org", "EMAIL_HOST_PASSWORD": PASSWORD}
        )
        assert PASSWORD not in path.read_text()
        result = _apply(site, path)
        assert result.returncode == 0, result.stderr
        assert _env(site) == (f"HOST_PORT=8001\nEMAIL_HOST=smtp.example.org\nEMAIL_HOST_PASSWORD={PASSWORD}\n")
        assert "EMAIL_HOST: smtp.example.org (now old.example)" in result.stderr
        assert "EMAIL_HOST_PASSWORD: a new value, not shown" in result.stderr
        logged = result.stdout + result.stderr + "\n".join(site.fakebin.calls())
        assert PASSWORD not in logged and "old-password" not in logged
        holding = [p for p in site.root.parent.rglob("*") if p.is_file() and PASSWORD in p.read_text(errors="ignore")]
        assert holding == [site.root / ".env"]
        assert site.fakebin.has_call("up -d --no-build --force-recreate web celery celery-beat")
        assert not site.fakebin.has_call("celery-beat borg")

    def test_the_settings_and_the_time_are_noted_for_a_rollback(self, site, site_pair, release_key):
        (site.root / ".env.rotated").write_text("OIDC_ENTRA_CLIENT_SECRET\t20260101-000000\n")
        _apply(site, _sealed(site, site_pair, release_key))
        lines = (site.root / ".env.rotated").read_text().splitlines()
        assert re.fullmatch(r"EMAIL_HOST_PASSWORD\t\d{8}-\d{6}", lines[0])
        assert lines[1:] == ["OIDC_ENTRA_CLIENT_SECRET\t20260101-000000"]

    def test_the_monitor_url_recreates_the_backup_container_alone(self, site, site_pair, release_key):
        path = _sealed(site, site_pair, release_key, {"BORG_MONITOR_URL": "https://hc.example/abc"})
        result = _apply(site, path)
        assert result.returncode == 0, result.stderr
        assert site.fakebin.has_call("--force-recreate borg")
        assert not site.fakebin.has_call("--force-recreate web")
        assert "hc.example" not in result.stderr

    def test_a_running_backup_is_not_cut_off(self, site, site_pair, release_key):
        stub = (site.fakebin.path / "docker").read_text()
        (site.fakebin.path / "docker").write_text(
            stub.replace(
                'case "$*" in\n', 'case "$*" in\n*"exec -T borg ps"*) echo "9 borgmatic --config /run/x" ;;\n', 1
            )
        )
        path = _sealed(site, site_pair, release_key, {"BORG_MONITOR_URL": "https://hc.example/abc"})
        _refused(site, _apply(site, path), "a backup is running")

    def test_a_platform_that_does_not_come_back_gets_its_old_env(self, site, site_pair, release_key):
        (site.fake_dir / "http-code").write_text("503")
        path = _sealed(site, site_pair, release_key)
        result = _apply(site, path)
        assert result.returncode != 0 and "restoring the previous .env" in result.stderr
        assert _env(site) == OLD_ENV and not (site.root / ".env.rotated").exists()
        # Not recorded as applied, so the same file can be tried again.
        (site.fake_dir / "http-code").write_text("200")
        for service in ("web", "celery", "celery-beat"):
            (site.fake_dir / f"container-{service}").write_text("restored")
        assert _apply(site, path).returncode == 0

    def test_a_recreate_that_fails_puts_the_old_env_back(self, site, site_pair, release_key):
        site.mark("recreate-fail")
        result = _apply(site, _sealed(site, site_pair, release_key))
        assert result.returncode != 0 and _env(site) == OLD_ENV

    def test_nothing_is_applied_without_a_terminal_or_yes(self, site, site_pair, release_key):
        result = _agent(site, "apply-secrets", _sealed(site, site_pair, release_key))
        _refused(site, result, "nobody is at a terminal")

    def test_a_job_in_its_window_is_settled_first(self, site, site_pair, release_key):
        site.put_status("0" * 8 + "-0000-0000-0000-" + "0" * 12, {"state": "awaiting_verification"})
        _refused(site, _apply(site, _sealed(site, site_pair, release_key)), "settle it first")

    def test_a_running_update_sh_is_waited_out(self, site, site_pair, release_key):
        lock = site.root / "backups" / ".update.lock"
        lock.parent.mkdir()
        lock.touch()
        (site.fake_dir / "proc-locks").write_text(f"1: FLOCK ADVISORY WRITE 1 00:1:{lock.stat().st_ino} 0 EOF\n")
        _refused(site, _apply(site, _sealed(site, site_pair, release_key)), "update.sh is running")


class TestRefusals:
    def test_a_file_another_key_signed(self, site, site_pair):
        path = _sealed(site, site_pair, Ed25519PrivateKey.generate())
        _refused(site, _apply(site, path), "not signed by a release key")

    def test_a_signature_made_without_the_prefix(self, site, site_pair, release_key):
        document = json.loads(_sealed(site, site_pair, release_key).read_text())
        signature = release_key.sign(base64.b64decode(document["body"]))
        document["signature"] = base64.b64encode(signature).decode()
        path = site.root.parent / "bare.sealed"
        path.write_text(json.dumps(document))
        _refused(site, _apply(site, path), "not signed by a release key")

    def test_a_changed_body(self, site, site_pair, release_key):
        path = _sealed(site, site_pair, release_key)
        document = json.loads(path.read_text())
        body = json.loads(base64.b64decode(document["body"]))
        body["expires_at"] += 1
        document["body"] = base64.b64encode(json.dumps(body, sort_keys=True).encode()).decode()
        path.write_text(json.dumps(document))
        _refused(site, _apply(site, path), "not signed by a release key")

    def test_a_file_for_another_site(self, site, site_pair, release_key):
        key, _ = seal_secrets._load_site_key(site_pair[1])
        now = int(time.time())
        path = site.root.parent / "other.sealed"
        path.write_text(
            seal_secrets.seal(key, "0" * 64, release_key, {"EMAIL_PORT": "25"}, issued_at=now, expires_at=now + 60)
        )
        _refused(site, _apply(site, path), "made for another site")

    def test_an_expired_file_and_one_from_the_future(self, site, site_pair, release_key):
        now = int(time.time())
        _refused(site, _apply(site, _sealed(site, site_pair, release_key, expires=now - 1)), "expired on")
        _refused(site, _apply(site, _sealed(site, site_pair, release_key, issued=now + 200000)), "in the future")

    def test_a_setting_outside_the_table(self, site, site_pair, release_key):
        path = _sealed(site, site_pair, release_key, {"SECRET_KEY": "x" * 50})
        _refused(site, _apply(site, path), "SECRET_KEY is not a setting this agent takes")

    def test_a_value_the_host_cannot_write_is_not_quoted(self, site, site_pair, release_key):
        path = _sealed(site, site_pair, release_key, {"EMAIL_HOST_PASSWORD": "abc\nSECRET_KEY=mine"})
        result = _apply(site, path)
        _refused(site, result, "EMAIL_HOST_PASSWORD: the value carries a control character")
        assert "mine" not in result.stderr

    def test_an_older_file_after_a_newer_one(self, site, site_pair, release_key):
        now = int(time.time())
        older = _sealed(site, site_pair, release_key, {"EMAIL_HOST_PASSWORD": "older"}, name="a", issued=now - 60)
        newer = _sealed(site, site_pair, release_key, name="b", issued=now - 30)
        assert _apply(site, newer).returncode == 0
        for path in (older, newer):
            result = _apply(site, path)
            assert result.returncode != 0 and "already applied" in result.stderr
        assert f"EMAIL_HOST_PASSWORD={PASSWORD}\n" in _env(site)

    def test_a_newer_file_applied_while_this_one_waited(self, site, site_pair, release_key):
        now = int(time.time())
        path = _sealed(site, site_pair, release_key, issued=now - 60)
        record = json.dumps({"issued_at": now - 30})
        site.fakebin.stub("flock", body=f"printf '%s' '{record}' > '{site.state_dir}/secrets.json'")
        _refused(site, _apply(site, path), "already applied")

    def test_what_a_killed_run_left_is_removed_by_the_timer(self, site):
        work = site.state_dir / "work"
        for name, age in ((".sealed.old", 7200), (".sealed.waiting", 60)):
            (work / name).mkdir(parents=True)
            (work / name / "values").write_text(PASSWORD)
            os.utime(work / name, (time.time() - age,) * 2)
        result = _agent(site)
        assert result.returncode == 0, result.stderr
        assert [entry.name for entry in work.glob(".sealed.*")] == [".sealed.waiting"]

    def test_a_damaged_record_does_not_let_an_old_file_through(self, site, site_pair, release_key):
        site.state_dir.mkdir(exist_ok=True)
        (site.state_dir / "secrets.json").write_text("{}")
        _refused(site, _apply(site, _sealed(site, site_pair, release_key)), "is damaged")

    @pytest.mark.parametrize("content", ["", "not json", "[]", "{}", '{"format": "epicurrents-sealed-secrets"}'])
    def test_what_is_no_sealed_file(self, site, content):
        path = site.root.parent / "junk"
        path.write_text(content)
        _refused(site, _apply(site, path), "refused: ")

    def test_an_account_other_than_root(self, site, site_pair, release_key):
        if os.geteuid() == 0:
            site.fakebin.stub("id", body="echo 1000")
        path = _sealed(site, site_pair, release_key)
        result = _apply(site, path, EPICURRENTS_UPDATER_ALLOW_UNPRIVILEGED="")
        assert result.returncode != 0 and "run this as root" in result.stderr and _env(site) == OLD_ENV


class TestSiteKey:
    def test_the_key_is_made_once_and_replaced_on_request(self, site, site_pair):
        first = _agent(site, "secrets-key")
        assert first.returncode == 0, first.stderr
        assert first.stdout == site_pair[1].read_text(), "stdout is the public key and nothing else"
        _, fingerprint = seal_secrets._load_site_key(site_pair[1])
        assert re.sub(r"(.{4})", r"\1 ", fingerprint[:32]).strip() in first.stderr
        replaced = _agent(site, "secrets-key", "--replace")
        assert replaced.returncode == 0 and replaced.stdout != first.stdout
        assert (site.config_dir / "secrets.key").stat().st_mode & 0o777 == 0o600
        assert "PRIVATE" not in replaced.stdout + replaced.stderr

    def test_the_heartbeat_carries_the_public_key_once_there_is_one(self, site, site_pair):
        assert _agent(site).returncode == 0
        assert site.heartbeat()["secrets_key"] == site_pair[1].read_text().strip()
        (site.config_dir / "secrets.pub").unlink()
        assert _agent(site).returncode == 0
        assert site.heartbeat()["secrets_key"] is None

    def test_an_unknown_command_does_not_run_the_agent(self, site):
        result = _agent(site, "aply-secrets", "x")
        assert result.returncode != 0 and "Unknown command" in result.stderr and site.heartbeat() is None


class TestMaker:
    @pytest.fixture
    def maker(self, tmp_path, release_key, site_pair, monkeypatch):
        key = tmp_path / "release.key"
        key.write_bytes(
            release_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        monkeypatch.chdir(tmp_path)
        answers = []
        monkeypatch.setattr("builtins.input", lambda prompt="": answers.pop(0))
        monkeypatch.setattr("getpass.getpass", lambda prompt="": answers.pop(0))

        def run(command, *args, typed=()):
            answers[:] = typed
            options = ["--key", str(key)] if command == "seal" else []
            seal_secrets.main(["--sites", str(tmp_path / "sites"), command, *args, *options])

        return run

    def _trust(self, maker, site_pair):
        _, fingerprint = seal_secrets._load_site_key(site_pair[1])
        maker("trust", "north", str(site_pair[1]), typed=[f"{fingerprint[:16]} {fingerprint[16:32].upper()}"])

    def test_a_file_made_at_the_prompt_is_applied(self, maker, site, site_pair, capsys):
        self._trust(maker, site_pair)
        maker("seal", "north", "EMAIL_PORT=2525", "EMAIL_HOST_PASSWORD", "--out", "out.sealed", typed=[PASSWORD])
        assert PASSWORD not in capsys.readouterr().out
        result = _apply(site, Path("out.sealed").resolve())
        assert result.returncode == 0, result.stderr
        assert f"EMAIL_HOST_PASSWORD={PASSWORD}\n" in _env(site) and "EMAIL_PORT=2525\n" in _env(site)

    def test_a_key_with_another_fingerprint_is_not_stored(self, maker, site_pair, tmp_path):
        for typed in ("0" * 32, "", seal_secrets._load_site_key(site_pair[1])[1][:16]):
            with pytest.raises(SystemExit, match="not this key's fingerprint"):
                maker("trust", "north", str(site_pair[1]), typed=[typed])
        assert not (tmp_path / "sites").exists()

    def test_a_key_as_the_maintenance_tab_hands_it_out_needs_no_fingerprint(
        self, maker, site, site_pair, settings, tmp_path, capsys
    ):
        from maintenance import spool

        assert _agent(site).returncode == 0
        settings.MAINTENANCE_SPOOL_PATH = str(site.root / "update")
        (tmp_path / "north.pub").write_text(spool.agent_summary()["secrets_key"])
        maker("trust", "north", "north.pub", "--downloaded")
        assert "replaces another key" not in capsys.readouterr().out
        maker("seal", "north", "EMAIL_PORT=2525", "--out", "out.sealed")
        assert _apply(site, tmp_path / "out.sealed").returncode == 0

    def test_replacing_a_stored_key_is_said(self, maker, site_pair, tmp_path, capsys):
        self._trust(maker, site_pair)
        other = rsa.generate_private_key(public_exponent=65537, key_size=4096).public_key()
        (tmp_path / "other.pub").write_bytes(
            other.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        )
        maker("trust", "north", "other.pub", "--downloaded")
        assert "replaces another key" in capsys.readouterr().out

    def test_a_secret_on_the_command_line_is_refused(self, maker, site_pair):
        self._trust(maker, site_pair)
        with pytest.raises(SystemExit, match="shell's history"):
            maker("seal", "north", f"EMAIL_HOST_PASSWORD={PASSWORD}")

    def test_what_the_host_would_refuse_is_refused_here(self, maker, site_pair):
        self._trust(maker, site_pair)
        for argument, typed, message in (
            ("SECRET_KEY", [], "cannot be sealed"),
            ("EMAIL_PORT=0", [], "whole number"),
            ("EMAIL_HOST_PASSWORD", ["with$dollar"], "cannot hold safely"),
            ("BORG_MONITOR_URL", ["https://hc.example/" + "a" * 440], "longer than 446 bytes"),
        ):
            with pytest.raises(SystemExit, match=message):
                maker("seal", "north", argument, typed=typed)

    def test_an_unknown_site_is_refused(self, maker):
        with pytest.raises(SystemExit, match="No key is stored"):
            maker("seal", "south", "EMAIL_PORT=25")
