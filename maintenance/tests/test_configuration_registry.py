"""The settings registry: what a file may declare, what a value must be, and that ``.env.example`` says the same."""

import json
import re
from pathlib import Path

import pytest
from django.conf import settings as django_settings

from maintenance import configuration
from maintenance.tests.env_example import parse_env_example, unsynced_settings

ENV_EXAMPLE = Path(django_settings.BASE_DIR) / ".env.example"

# Keys .env.example shows that the tab does not offer, each for a reason. A key
# added to .env.example lands in exactly one place: the settings file, the
# never-set pattern, or here.
SHELL_ONLY = {
    # Read before any container exists, by compose, the proxy or a script; a
    # wrong value is not undone by recreating the application containers.
    "EPICURRENTS_PROJECT_REPO",
    "TAILNET_PROXY_URL",
    "PROXY_ACME_EMAIL",
    "PROXY_ACME_CA",
    "PROXY_MAX_BODY_SIZE",
    "PROXY_HTTP_PORT",
    "PROXY_HTTPS_PORT",
    "PROXY_FILE_OFFLOAD_ENABLED",
    "LOG_MAX_SIZE",
    "LOG_MAX_FILE",
    "CELERY_MEM_LIMIT",
    "CELERY_CPUS",
    "GUNICORN_TIMEOUT",
    "NODE_CA_BUNDLE_PATH",
    "NPM_CONFIG_STRICT_SSL",
    # Paths and mounts, which mean something only together with the compose files.
    "RECORDINGS_UPLOAD_PATH",
    "RECORDINGS_STAGING_PATH",
    "MEDIA_UPLOAD_PATH",
    "MEDIA_STAGING_PATH",
    # The backup container's, which a configuration change does not recreate.
    "BORG_REMOTE_REPO",
    "BORG_MONITOR_URL",
    "BORG_MONITOR_SEND_LOGS",
    "BORG_SSH_KEY_PATH",
    "BORG_SSH_KNOWN_HOSTS_PATH",
    "BORG_RSH",
    "BORG_ARCHIVE_PREFIX",
    "BACKUP_LOCAL_ENABLED",
    "BACKUP_INTERVAL",
    "BACKUP_KEEP_DAILY",
    "BACKUP_KEEP_WEEKLY",
    "BACKUP_KEEP_MONTHLY",
    "BACKUP_REMOTE_COMPACTION_DAYS",
    "BACKUP_SNAPSHOT_MAX_AGE_DAYS",
    # Login and mail (review finding 3b-02, ruled 2026-12-19): whoever sets them
    # decides who signs in and where password-reset links go, so a compromised
    # web tier must not be able to request a change through the spool.
    # FRONTEND_URL is the base of every reset link, so it is one of them.
    "FRONTEND_URL",
    "OIDC_ENABLED",
    "OIDC_ENTRA_TENANT_ID",
    "OIDC_ENTRA_CLIENT_ID",
    "OIDC_ENTRA_CLIENT_SECRET",
    "OIDC_ENTRA_ALLOWED_DOMAINS",
    "OIDC_REDIRECT_URI",
    "OIDC_AUTO_CREATE_USERS",
    "OIDC_LINK_BY_VERIFIED_EMAIL",
    "EMAIL_BACKEND",
    "EMAIL_HOST",
    "EMAIL_PORT",
    "EMAIL_USE_TLS",
    "EMAIL_USE_SSL",
    "EMAIL_HOST_USER",
    "EMAIL_HOST_PASSWORD",
    "EMAIL_FROM",
    "EMAIL_TIMEOUT",
    "WEBPUSH_VAPID_PUBLIC_KEY",
    "WEBPUSH_VAPID_SUBJECT",
    # Transport security and the proxy relationship: a wrong value can make the
    # tab unreachable in a way the loopback health probe does not see, or
    # cannot be recalled from the browsers that saw it.
    "SECURE_HSTS_SECONDS",
    "SECURE_HSTS_INCLUDE_SUBDOMAINS",
    "SECURE_HSTS_PRELOAD",
    "SECURE_SSL_REDIRECT",
    "SECURE_REFERRER_POLICY",
    "USE_X_FORWARDED_PROTO",
    "CSRF_COOKIE_SECURE",
    "SESSION_COOKIE_SECURE",
    "TRUSTED_PROXIES",
    "ENABLE_CROSS_ORIGIN_ISOLATION",
    "CONTENT_SECURITY_POLICY",
    "CSP_REPORT_ONLY",
    "PERMISSIONS_POLICY",
    # Values no kind bounds: free text, CIDR lists, extension lists, byte counts
    # tied to the proxy's own limit.
    "FEDERATION_INSTANCE_URL",
    "FEDERATION_ALLOWED_PEER_CIDRS",
    "MEDIA_ALLOWED_UPLOAD_EXTENSIONS",
    "MEDIA_MAX_UPLOAD_SIZE",
    "DATA_UPLOAD_MAX_MEMORY_SIZE",
    # Declarations an operator makes on the deployment's behalf, deliberately
    # by hand.
    "EPICURRENTS_NONCOMMERCIAL_USE",
    "LIBRARY_PUBLIC_DATASET_LISTING",
    "EMAIL_DISABLED",
    # A rule that an update takes two superusers, which one superuser could
    # otherwise turn off from the tab.
    "REMOTE_UPDATE_SECOND_SUPERUSER",
}


def _file(tmp_path, settings, name="configurable-settings.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"protocol": 1, "settings": settings}))
    return path


def _entry(**overrides):
    entry = {"kind": "boolean", "group": "Tests", "label": "A switch", "description": "Turns the thing on."}
    entry.update(overrides)
    return entry


class TestSettingsFile:
    def test_the_platform_file_loads_and_is_what_the_app_registered(self):
        loaded = configuration.load_settings([configuration.core_settings_path()])
        assert loaded, "the platform declares settings"
        registered = {setting.key: setting for setting in configuration.registered_settings()}
        assert {setting.key for setting in loaded} <= set(registered)
        assert all(registered[setting.key] == setting for setting in loaded)

    def test_every_setting_has_a_known_kind_and_what_bounds_it(self):
        for setting in configuration.registered_settings():
            assert setting.kind in configuration.KINDS, setting.key
            if setting.kind == configuration.INTEGER:
                assert setting.minimum is not None and setting.maximum is not None, setting.key
            if setting.kind == configuration.CHOICE:
                assert setting.choices, setting.key

    def test_there_is_no_free_text_kind(self):
        # Every kind refuses a sentence; a kind that took one would let a
        # request write whatever it liked into a line of .env.
        for kind in configuration.KINDS:
            setting = configuration.Setting(
                key="X", kind=kind, group="g", label="l", description="d", minimum=0, maximum=9, choices=("a",)
            )
            assert configuration.value_problem(setting, "two words"), kind

    @pytest.mark.parametrize(
        "key",
        [
            "SECRET_KEY",
            "DB_PASSWORD",
            "REDIS_PASSWORD",
            "CELERY_BROKER_URL",
            "BORG_PASSPHRASE",
            "ADMIN_PASSWORD",
            "FEDERATION_PRIVATE_KEY",
            "WEBPUSH_VAPID_PRIVATE_KEY",
            "DJANGO_MODE",
            "DEBUG",
            "EPICURRENTS_PROJECT",
            "EPICURRENTS_PLUGINS",
            "HOST_PORT",
            "PROXY_DOMAIN",
            "TS_HOSTNAME",
            "REMOTE_MAINTENANCE_ENABLED",
            "REMOTE_UPDATE_ENABLED",
            "ACTIVITY_HASH_KEY_V1",
            "ACTIVITY_HASH_KEY_CURRENT",
            "ACTIVITY_HASH_UNKEYED_THROUGH",
            "DIGEST_KEY",
            "DICOM_UID_KEY",
        ],
    )
    def test_a_key_no_change_may_write_is_refused(self, tmp_path, key):
        with pytest.raises(configuration.InvalidSettings, match="no configuration change may write"):
            configuration.load_settings([_file(tmp_path, {key: _entry()})])

    @pytest.mark.parametrize(
        "key", ["OIDC_ENABLED", "OIDC_ENTRA_CLIENT_SECRET", "EMAIL_HOST", "EMAIL_HOST_PASSWORD", "FRONTEND_URL"]
    )
    def test_a_login_or_mail_setting_is_refused_from_any_file(self, tmp_path, key):
        with pytest.raises(configuration.InvalidSettings, match="set from a shell on the host"):
            configuration.load_settings([_file(tmp_path, {key: _entry()}, name="plugin-settings.json")])

    @pytest.mark.parametrize(
        "entry, fault",
        [
            (_entry(kind="text"), "has kind"),
            (_entry(kind="integer"), "whole numbers min and max"),
            (_entry(kind="integer", min=5, max=1), "whole numbers min and max"),
            (_entry(kind="integer", min=True, max=3), "whole numbers min and max"),
            (_entry(kind="choice"), "non-empty list of choices"),
            (_entry(kind="choice", choices=["has$dollar"]), "no .env line may carry"),
            (_entry(min=1, max=2), "bound an integer only"),
            (_entry(choices=["a"]), "belong to a choice only"),
            (_entry(require=["localhost"]), "belongs to a hostname list only"),
            (_entry(kind="hostname_list", require=["not a host"]), "list of hostnames"),
            (_entry(secret="yes"), "secret is not true or false"),
            (_entry(description=""), "description must be one line"),
            (_entry(description="two\nlines"), "description must be one line"),
            (_entry(label=" padded "), "label must be one line"),
            (_entry(command="rm"), "unknown field"),
        ],
    )
    def test_a_malformed_entry_is_refused_by_name(self, tmp_path, entry, fault):
        with pytest.raises(configuration.InvalidSettings, match=fault) as raised:
            configuration.load_settings([_file(tmp_path, {"SOME_SETTING": entry})])
        assert "SOME_SETTING" in str(raised.value)

    def test_a_setting_two_files_declare_is_refused(self, tmp_path):
        first = _file(tmp_path, {"SOME_SETTING": _entry()}, "first.json")
        second = _file(tmp_path, {"SOME_SETTING": _entry()}, "second.json")
        with pytest.raises(configuration.InvalidSettings, match="already declared in .*first.json"):
            configuration.load_settings([first, second])

    def test_a_file_of_another_shape_is_refused(self, tmp_path):
        path = tmp_path / "configurable-settings.json"
        path.write_text(json.dumps({"protocol": 2, "settings": {}}))
        with pytest.raises(configuration.InvalidSettings, match="expected"):
            configuration.load_settings([path])
        path.write_text("{")
        with pytest.raises(configuration.InvalidSettings, match="cannot be read as JSON"):
            configuration.load_settings([path])

    def test_a_failed_load_leaves_the_registry_empty_and_a_good_one_restores_it(self, tmp_path):
        paths = configuration.settings_paths(django_settings.BASE_DIR)
        try:
            with pytest.raises(configuration.InvalidSettings):
                configuration.load_registry([_file(tmp_path, {"DEBUG": _entry()})])
            assert configuration.registered_settings() == []
        finally:
            configuration.load_registry(paths)
        assert configuration.get_setting("ALLOWED_HOSTS") is not None

    def test_the_paths_are_the_platform_then_plugins_then_the_project(self, tmp_path):
        for relative in ("maintenance", "plugins/alpha", "plugins/beta", "projects/thing"):
            (tmp_path / relative).mkdir(parents=True)
        for relative in ("maintenance", "plugins/beta", "projects/thing"):
            (tmp_path / relative / configuration.FILE_NAME).write_text("{}")
        found = configuration.settings_paths(tmp_path, "thing", ["alpha", "beta"])
        assert [str(path.relative_to(tmp_path).parent) for path in found] == [
            "maintenance",
            "plugins/beta",
            "projects/thing",
        ]


class TestAgentList:
    def test_the_list_carries_the_kind_and_its_bounds_and_nothing_for_the_tab(self):
        document = configuration.agent_list(configuration.registered_settings(), "1.2.3")
        assert document["protocol"] == 1 and document["version"] == "1.2.3"
        assert list(document["keys"]) == sorted(document["keys"])
        hosts = document["keys"]["ALLOWED_HOSTS"]
        assert hosts == {"kind": "hostname_list", "secret": False, "require": ["localhost", "127.0.0.1"]}
        assert document["keys"]["RELAY_PORT"] == {"kind": "integer", "secret": False, "min": 1, "max": 65535}
        assert document["keys"]["RELAY_HOST_PASSWORD"] == {"kind": "token", "secret": True}
        for entry in document["keys"].values():
            assert not {"label", "description", "group"} & set(entry)

    def test_a_version_that_is_not_a_release_is_refused(self):
        with pytest.raises(configuration.InvalidSettings):
            configuration.agent_list([], "next")


class TestValues:
    def _setting(self, key):
        setting = configuration.get_setting(key)
        assert setting is not None, key
        return setting

    @pytest.mark.parametrize(
        "key, value",
        [
            ("TWO_FACTOR_REQUIRED_FOR_STAFF", "true"),
            ("TWO_FACTOR_REQUIRED_FOR_STAFF", "Off"),
            ("RELAY_PORT", "465"),
            ("RELAY_BACKEND", "django.core.mail.backends.smtp.EmailBackend"),
            ("RELAY_HOST", "smtp.example.com"),
            ("ALLOWED_HOSTS", "localhost,127.0.0.1,eeg.example.com,.example.org"),
            ("RELAY_FROM", "noreply@example.com"),
            ("RELAY_URL", "https://eeg.example.com"),
            ("RELAY_HOST_PASSWORD", "abcd-efgh_ijkl!1234"),
        ],
    )
    def test_a_value_of_its_kind_is_accepted(self, key, value):
        assert configuration.value_problem(self._setting(key), value) is None

    @pytest.mark.parametrize(
        "key, value",
        [
            ("TWO_FACTOR_REQUIRED_FOR_STAFF", "maybe"),
            ("RELAY_PORT", "0"),
            ("RELAY_PORT", "70000"),
            ("RELAY_PORT", "5 87"),
            ("RELAY_BACKEND", "django.core.mail.backends.locmem.EmailBackend"),
            ("RELAY_HOST", "smtp_example"),
            ("RELAY_HOST", "smtp.example.com:587"),
            ("ALLOWED_HOSTS", "eeg.example.com"),
            ("ALLOWED_HOSTS", "localhost, 127.0.0.1"),
            ("RELAY_FROM", "Sender <noreply@example.com>"),
            ("RELAY_URL", "ftp://example.com"),
            ("RELAY_HOST_PASSWORD", "two words"),
            ("RELAY_HOST_PASSWORD", "pa$$word"),
            ("RELAY_HOST_PASSWORD", "pass#word"),
            ("RELAY_HOST_PASSWORD", 'pass"word'),
            ("RELAY_HOST_PASSWORD", "pass\\word"),
            ("RELAY_HOST_PASSWORD", "pass`word"),
            ("RELAY_HOST_PASSWORD", " padded"),
            ("RELAY_HOST_PASSWORD", "line\nbreak"),
            ("RELAY_HOST_PASSWORD", ""),
            ("RELAY_HOST_PASSWORD", "x" * 501),
        ],
    )
    def test_a_value_outside_its_kind_is_refused_without_being_quoted(self, key, value):
        problem = configuration.value_problem(self._setting(key), value)
        assert problem
        if len(value) > 3:
            assert value not in problem

    def test_a_host_list_names_what_it_must_keep(self):
        problem = configuration.value_problem(self._setting("ALLOWED_HOSTS"), "localhost,eeg.example.com")
        assert problem == "the value must keep 127.0.0.1"

    def test_the_delta_is_canonical_and_its_digest_is_of_its_bytes(self):
        import hashlib

        first = json.loads(configuration.delta_document({"B": "2", "A": "1"}, ["Z", "Y"]))
        second = json.loads(configuration.delta_document({"A": "1", "B": "2"}, ["Y", "Z"]))
        assert list(first["set"]) == ["A", "B"] and first["clear"] == ["Y", "Z"]
        first.pop("nonce"), second.pop("nonce")
        assert first == second == {"protocol": 1, "set": {"A": "1", "B": "2"}, "clear": ["Y", "Z"]}
        document = configuration.delta_document({"A": "1"}, [])
        assert document.endswith(b"\n")
        assert configuration.delta_digest(document) == hashlib.sha256(document).hexdigest()

    def test_the_digest_of_a_change_cannot_be_guessed_from_its_values(self):
        # The digest is kept in the job row, the change log and every dump. Over
        # a document that holds nothing but one secret, it would let anyone who
        # reads a dump test guesses at the secret offline.
        first = configuration.delta_document({"EMAIL_HOST_PASSWORD": "hunter2"}, [])
        second = configuration.delta_document({"EMAIL_HOST_PASSWORD": "hunter2"}, [])
        assert configuration.delta_digest(first) != configuration.delta_digest(second)
        nonce = json.loads(first)["nonce"]
        assert len(nonce) == 64 and int(nonce, 16) >= 0


class TestEnvExampleSaysTheSame:
    def test_every_configurable_setting_is_shown_with_its_description_as_the_comment(self):
        faults = unsynced_settings(configuration.core_settings_path(), ENV_EXAMPLE)
        assert not faults, "\n".join(faults)

    def test_every_key_the_file_shows_is_configurable_or_named_as_not(self):
        shown = set(parse_env_example(ENV_EXAMPLE.read_text(encoding="utf-8")))
        configurable = {setting.key for setting in configuration.load_settings([configuration.core_settings_path()])}
        never = {key for key in shown if re.match(configuration.NEVER_SET, key)}
        undecided = shown - configurable - never - SHELL_ONLY
        assert not undecided, (
            f"{sorted(undecided)} in .env.example: declare each in maintenance/configurable-settings.json, "
            "or name it in SHELL_ONLY with the reason the tab does not offer it"
        )

    def test_the_exclusions_are_current(self):
        shown = set(parse_env_example(ENV_EXAMPLE.read_text(encoding="utf-8")))
        configurable = {setting.key for setting in configuration.load_settings([configuration.core_settings_path()])}
        assert not SHELL_ONLY - shown, f"{sorted(SHELL_ONLY - shown)} left .env.example; drop them here"
        assert not SHELL_ONLY & configurable, f"{sorted(SHELL_ONLY & configurable)} became configurable"
        assert not {key for key in SHELL_ONLY if re.match(configuration.NEVER_SET, key)}

    def test_the_comment_of_a_key_is_the_paragraph_directly_above_it(self):
        text = (
            "# A heading about the group.\n"
            "#\n"
            "# The first, wrapped\n"
            "# over two lines.\n"
            "FIRST=1\n"
            "# The second.\n"
            "# SECOND=2\n"
            "\n"
            "THIRD=3\n"
            "# Not the first line of FIRST.\n"
            "# FIRST=other\n"
        )
        assert parse_env_example(text) == {
            "FIRST": "The first, wrapped over two lines.",
            "SECOND": "The second.",
            "THIRD": "",
        }
