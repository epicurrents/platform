"""The settings a configuration change may touch, as the packager, the platform and the host agent each read them.

Three programs hold the same rules: ``maintenance/configuration.py`` for the
platform and, loaded by path, for the packager, and the agent's embedded copy,
which runs as root on a host with no Django. These tests hold them together:
one pattern of keys never written, one verdict on every value, and a list the
packager writes that the agent reads.
"""

import json
import re
import runpy
import subprocess
import sys
from types import SimpleNamespace

import pytest

from maintenance import configuration
from scripts.tests.conftest import SCRIPTS_DIR

AGENT = SCRIPTS_DIR / "updater" / "epicurrents-updater.sh"
RELEASE_SIGN = SCRIPTS_DIR / "lib" / "release_sign.py"
REPO_ROOT = SCRIPTS_DIR.parent
CORE_FILE = REPO_ROOT / "maintenance" / "configurable-settings.json"


def _helper(*args):
    return subprocess.run([sys.executable, str(RELEASE_SIGN), *args], check=False, capture_output=True, text=True)


def _agent_rules() -> SimpleNamespace:
    """The agent's embedded rules as a namespace, without the command dispatch at their end."""
    source = re.search(
        r"^read -r -d '' CONFIG_PY <<'PY' \|\| true\n(.*?)^PY$", AGENT.read_text(), re.MULTILINE | re.DOTALL
    ).group(1)
    head, marker, _ = source.partition("\nCOMMANDS = {")
    assert marker, "the agent's rules no longer end in the command table this test cuts at"
    namespace: dict = {}
    exec(compile(head, "CONFIG_PY", "exec"), namespace)  # noqa: S102 - the repository's own script
    return SimpleNamespace(**namespace)


def _settings_file(tmp_path, name, settings):
    path = tmp_path / name
    path.write_text(json.dumps({"protocol": 1, "settings": settings}))
    return path


def _entry(**overrides):
    entry = {"kind": "boolean", "group": "Tests", "label": "A switch", "description": "Turns the thing on."}
    entry.update(overrides)
    return entry


class TestOnePattern:
    def test_the_four_copies_of_the_never_written_pattern_are_equal(self):
        agent = re.search(r"^CONFIG_NEVER_SET='([^']*)'$", AGENT.read_text(), re.MULTILINE).group(1)
        update_sh = re.search(r"^ENV_NEVER_ADD='([^']*)'$", (SCRIPTS_DIR / "update.sh").read_text(), re.MULTILINE)
        packager = runpy.run_path(str(RELEASE_SIGN))["ENV_NEVER_ADD"]
        assert configuration.NEVER_SET == agent == update_sh.group(1) == packager

    def test_the_agent_refuses_the_login_and_mail_settings_the_registry_does(self):
        agent = re.search(r"^CONFIG_SHELL_ONLY='([^']*)'$", AGENT.read_text(), re.MULTILINE).group(1)
        update_sh = re.search(
            r"^ENV_SHELL_ONLY='([^']*)'$", (SCRIPTS_DIR / "update.sh").read_text(), re.MULTILINE
        ).group(1)
        packager = runpy.run_path(str(RELEASE_SIGN))["ENV_SHELL_ONLY"]
        assert agent == update_sh == packager == configuration.SHELL_ONLY


VALUES = [
    "true",
    "False",
    "ON",
    "maybe",
    "0",
    "1",
    "587",
    "-3",
    "65536",
    "0587",
    "5 87",
    "1e3",
    "a",
    "b",
    "c",
    "localhost",
    "127.0.0.1",
    "smtp.example.com",
    "smtp_example.com",
    "-bad.example.com",
    "example.com.",
    "x" * 64 + ".example.com",
    "localhost,127.0.0.1",
    "localhost,127.0.0.1,.example.org",
    "localhost, 127.0.0.1",
    "localhost,,127.0.0.1",
    "eeg.example.com",
    "noreply@example.com",
    "Sender <noreply@example.com>",
    "a@b",
    "@example.com",
    "https://eeg.example.com",
    "http://localhost:8000/path?x=1&y=2",
    "https://eeg.example.com:99999999",
    "ftp://example.com",
    "https://",
    "token-with_punctuation!~",
    "two words",
    " padded",
    "padded ",
    "tab\there",
    "line\nbreak",
    "del\x7f",
    "dollar$",
    "hash#",
    "back\\slash",
    "single'quote",
    'double"quote',
    "back`tick",
    "",
    "x" * 200,
    "x" * 201,
    "x" * 501,
    "ünïcode",
]

SPECS = [
    {"kind": "boolean"},
    {"kind": "integer", "min": 0, "max": 65535},
    {"kind": "integer", "min": -5, "max": 5},
    {"kind": "choice", "choices": ["a", "b"]},
    {"kind": "hostname"},
    {"kind": "hostname_list"},
    {"kind": "hostname_list", "require": ["localhost", "127.0.0.1"]},
    {"kind": "email"},
    {"kind": "url"},
    {"kind": "token"},
]


class TestOneVerdict:
    @pytest.mark.parametrize("spec", SPECS, ids=lambda spec: json.dumps(spec, sort_keys=True))
    def test_the_platform_and_the_agent_agree_on_every_value(self, spec):
        agent = _agent_rules()
        setting = configuration.parse_settings(
            {"protocol": 1, "settings": {"SOME_SETTING": {**_entry(), **spec}}}, "test"
        )[0]
        listed = setting.agent_entry()
        for value in VALUES:
            theirs = agent.value_problem(listed, value)
            ours = configuration.value_problem(setting, value)
            assert (theirs is None) == (ours is None), f"{value!r}: agent says {theirs!r}, platform says {ours!r}"
            # A refusal the agent blames on its list would mean the packager
            # wrote an entry the agent cannot read.
            assert theirs is None or theirs[0] == "value", (value, theirs)

    def test_the_agent_knows_every_kind_the_platform_declares(self):
        agent = _agent_rules()
        for kind in configuration.KINDS:
            spec = {"kind": kind, "secret": False, "min": 0, "max": 1, "choices": ["a"]}
            verdict = agent.value_problem(spec, "two words")
            assert verdict is not None and verdict[0] == "value", kind


class TestThePackagersList:
    def test_the_platform_file_becomes_a_list_the_agent_reads(self, tmp_path):
        out = tmp_path / "configurable-keys"
        result = _helper("configurable-keys", "--out", str(out), str(CORE_FILE))
        assert result.returncode == 0, result.stderr
        document = json.loads(out.read_text())
        version = _helper("version").stdout.strip()
        settings = configuration.load_settings([CORE_FILE])
        assert document == configuration.agent_list(settings, version)
        assert result.stdout.strip() == str(len(settings))
        listed = _agent_rules().load_list(str(out))
        assert listed["version"] == version and set(listed["keys"]) == {setting.key for setting in settings}

    def test_without_an_output_file_the_list_is_printed(self):
        result = _helper("configurable-keys", str(CORE_FILE))
        assert result.returncode == 0 and json.loads(result.stdout)["protocol"] == 1

    def test_a_plugin_and_a_project_add_their_settings(self, tmp_path):
        plugin = _settings_file(tmp_path, "plugin.json", {"PLUGIN_SWITCH": _entry()})
        project = _settings_file(
            tmp_path, "project.json", {"PROJECT_LIMIT": _entry(kind="integer", min=1, max=9, secret=True)}
        )
        result = _helper("configurable-keys", str(CORE_FILE), str(plugin), str(project))
        assert result.returncode == 0, result.stderr
        keys = json.loads(result.stdout)["keys"]
        assert keys["PLUGIN_SWITCH"] == {"kind": "boolean", "secret": False}
        assert keys["PROJECT_LIMIT"] == {"kind": "integer", "secret": True, "min": 1, "max": 9}
        assert "ALLOWED_HOSTS" in keys

    @pytest.mark.parametrize(
        "settings, fault",
        [
            ({"SECRET_KEY": _entry()}, "no configuration change may write"),
            ({"REMOTE_UPDATE_ENABLED": _entry()}, "no configuration change may write"),
            ({"FREE_TEXT": _entry(kind="text")}, "has kind"),
            ({"UNBOUNDED": _entry(kind="integer")}, "whole numbers min and max"),
            ({"ALLOWED_HOSTS": _entry()}, "already declared"),
        ],
    )
    def test_a_file_the_registry_would_refuse_stops_the_package(self, tmp_path, settings, fault):
        bad = _settings_file(tmp_path, "bad.json", settings)
        out = tmp_path / "configurable-keys"
        result = _helper("configurable-keys", "--out", str(out), str(CORE_FILE), str(bad))
        assert result.returncode != 0 and fault in result.stderr
        assert not out.exists()

    def test_the_module_loads_without_django(self):
        # The packager runs on a host that may hold no Django at all; an import
        # of it in maintenance/configuration.py would surface only there.
        code = (
            "import sys, importlib.abc\n"
            "class Block(importlib.abc.MetaPathFinder):\n"
            "    def find_spec(self, name, path, target=None):\n"
            "        if name.split('.')[0] in ('django', 'ninja', 'pydantic', 'celery'):\n"
            "            raise ImportError(name)\n"
            "sys.meta_path.insert(0, Block())\n"
            f"sys.argv = ['release_sign.py', 'configurable-keys', {str(CORE_FILE)!r}]\n"
            "import runpy\n"
            f"runpy.run_path({str(RELEASE_SIGN)!r}, run_name='__main__')\n"
        )
        result = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["keys"]
