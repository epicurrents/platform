"""The keyed-digest helper and its system check (S-H3)."""

import base64
import hashlib

import pytest
from django.core.exceptions import ImproperlyConfigured

from epicurrents.checks import check_digest_key
from epicurrents.digests import digest_key, digest_key_configured, keyed_digest


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class TestKeyedDigest:
    def test_is_not_the_plain_hash_of_its_input(self):
        assert keyed_digest("x.test", "value") != hashlib.sha256(b"value").hexdigest()

    def test_is_stable_for_one_key_and_purpose(self):
        assert keyed_digest("x.test", "value") == keyed_digest("x.test", b"value")
        assert len(keyed_digest("x.test", "value")) == 64

    def test_purposes_are_separated(self):
        assert keyed_digest("x.one", "value") != keyed_digest("x.two", "value")

    def test_depends_on_the_key(self, settings):
        before = keyed_digest("x.test", "value")
        settings.DIGEST_KEY = _b64(b"e" * 32)
        assert keyed_digest("x.test", "value") != before

    def test_a_purpose_with_a_nul_is_refused(self):
        with pytest.raises(ValueError):
            keyed_digest("x\x00y", "value")


class TestKeyConfiguration:
    def test_a_short_key_is_refused(self, settings):
        settings.DIGEST_KEY = _b64(b"k" * 16)
        with pytest.raises(ImproperlyConfigured):
            digest_key()
        assert [message.id for message in check_digest_key(None)] == ["epicurrents.E050"]

    def test_a_malformed_key_is_refused(self, settings):
        settings.DIGEST_KEY = "not base64 at all!"
        with pytest.raises(ImproperlyConfigured):
            digest_key()

    def test_a_stray_character_or_the_standard_alphabet_is_refused(self, settings):
        good = _b64(b"k" * 32)
        for raw in (good[:10] + "." + good[10:], good[:10] + "+" + good[11:], good[:10] + "/" + good[11:]):
            settings.DIGEST_KEY = raw
            with pytest.raises(ImproperlyConfigured):
                digest_key()

    def test_padding_is_accepted(self, settings):
        settings.DIGEST_KEY = base64.urlsafe_b64encode(b"k" * 32).decode()
        assert digest_key() == b"k" * 32

    def test_the_web_tier_refuses_to_boot_with_a_bad_key(self, settings, monkeypatch):
        from django.apps import apps

        monkeypatch.setattr("sys.argv", ["gunicorn"])
        config = apps.get_app_config("epicurrents")
        settings.DIGEST_KEY = _b64(b"k" * 16)
        with pytest.raises(ImproperlyConfigured):
            config._guard_digest_key()
        settings.DIGEST_KEY = ""
        config._guard_digest_key()  # the fallback boots; W050 reports it

    def test_an_empty_key_falls_back_to_one_derived_from_the_secret_key_and_warns(self, settings):
        settings.DIGEST_KEY = ""
        assert not digest_key_configured()
        fallback = digest_key()
        assert len(fallback) == 32
        assert [message.id for message in check_digest_key(None)] == ["epicurrents.W050"]
        settings.SECRET_KEY = "another-secret-key-for-the-fallback-test"
        assert digest_key() != fallback

    def test_a_configured_key_is_silent(self):
        assert digest_key_configured()
        assert check_digest_key(None) == []


@pytest.mark.django_db
class TestRecordingContentDigest:
    """2b-14, 6b-08: a recording's ``content_hash`` is served to every reader and digests its ``file_hash``."""

    def test_is_keyed(self, user):
        import json

        from model_bakery import baker

        from activity.audit import serialize_instance
        from recordings.tasks import recording_content_digest

        recording = baker.make("recordings.Recording", author=user, file_hash="f" * 64)
        plain = hashlib.sha256()
        plain.update(recording.file_hash.encode("utf-8"))
        plain.update(json.dumps(serialize_instance(recording), sort_keys=True).encode("utf-8"))

        digest = recording_content_digest(recording)
        assert len(digest) == 64
        assert digest != plain.hexdigest()
