"""Tests for chain-head anchoring on the application side.

What the receiver depends on: every chained shard is in the bundle, each shard carries what the chain holds now at the
receiver's last anchored point, the bundle is signed over the exact bytes sent, and the task reports through the
security stream when it cannot publish. The receiver itself is tested in ``test_anchor_receiver.py``.
"""

import base64
import json
import logging
from unittest import mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.contrib.contenttypes.models import ContentType
from django.core.management import CommandError, call_command
from django.utils import timezone

from activity import anchoring
from activity.audit import create_chained_change_log
from activity.models import ObjectChangeLog


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _raw_public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


@pytest.fixture
def keyed_settings(settings):
    settings.ACTIVITY_HASH_KEYS = {1: b"k" * 32}
    settings.ACTIVITY_HASH_KEY_CURRENT = 1
    return settings


@pytest.fixture
def signing_key(tmp_path, settings):
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "anchor-signing-key"
    path.write_text(_b64(key.private_bytes_raw()) + "\n")
    password = tmp_path / "shipper-password"
    password.write_text("secret")
    settings.ACTIVITY_ANCHOR_ENABLED = True
    settings.ACTIVITY_ANCHOR_URL = "http://evidence.example:3100/anchors"
    settings.ACTIVITY_ANCHOR_KEY_FILE = str(path)
    settings.ACTIVITY_ANCHOR_PASSWORD_FILE = str(password)
    return key


def _row(model_label: str, n: int = 1):
    ct = ContentType.objects.get_by_natural_key(*model_label.split("."))
    rows = []
    for i in range(n):
        rows.append(
            create_chained_change_log(
                content_type=ct,
                object_id=str(i + 1),
                action=ObjectChangeLog.ACTION_MODIFY,
                performed_by=None,
                before_state={"x": i},
                changes={"x": {"from": i, "to": i + 1}},
                hash_payload={"x": i + 1},
                timestamp=timezone.now(),
            )
        )
    return rows


def _events(caplog, event_type):
    return [r for r in caplog.records if getattr(r, "security_event_type", None) == event_type]


@pytest.mark.django_db
class TestChainHeads:
    def test_every_chained_shard_appears_with_its_newest_row(self, keyed_settings):
        recordings = _row("recordings.recording", 3)
        media = _row("media.mediafile", 1)

        heads = anchoring.chain_heads()

        assert heads["recordings.recording"] == (3, recordings[-1].after_hash)
        assert heads["media.mediafile"] == (1, media[-1].after_hash)

    def test_a_row_outside_the_chain_is_no_shard(self, settings):
        settings.ACTIVITY_HASH_KEYS = {}
        _row("recordings.recording", 1)

        assert anchoring.chain_heads() == {}

    def test_hash_at_reads_the_row_at_that_sequence_number(self, keyed_settings):
        rows = _row("recordings.recording", 3)

        assert anchoring.hash_at("recordings.recording", 2) == rows[1].after_hash
        assert anchoring.hash_at("recordings.recording", 9) is None
        assert anchoring.hash_at("nosuch.model", 1) is None


@pytest.mark.django_db
class TestBuildBundle:
    def test_a_shard_the_receiver_holds_carries_the_hash_now_at_its_anchored_point(self, keyed_settings):
        rows = _row("recordings.recording", 3)
        receiver = {"recordings.recording": {"sequence_no": 2, "after_hash": rows[1].after_hash}}

        bundle = anchoring.build_bundle(receiver, interval_seconds=300)

        (shard,) = bundle["shards"]
        assert shard == {
            "content_type": "recordings.recording",
            "sequence_no": 3,
            "after_hash": rows[2].after_hash,
            "prior": {"sequence_no": 2, "after_hash": rows[1].after_hash},
        }
        assert bundle["format"] == anchoring.BUNDLE_FORMAT
        assert bundle["interval_seconds"] == 300

    def test_a_new_shard_has_no_prior(self, keyed_settings):
        _row("recordings.recording", 1)

        bundle = anchoring.build_bundle({}, interval_seconds=300)

        assert bundle["shards"][0]["prior"] is None

    def test_a_shard_the_chain_no_longer_has_is_left_for_the_receiver_to_notice(self, keyed_settings):
        _row("recordings.recording", 1)
        receiver = {"media.mediafile": {"sequence_no": 4, "after_hash": "a" * 32}}

        bundle = anchoring.build_bundle(receiver, interval_seconds=300)

        assert [s["content_type"] for s in bundle["shards"]] == ["recordings.recording"]
        assert anchoring.mismatches(receiver, bundle) == [
            {"content_type": "media.mediafile", "anchored_sequence_no": 4, "kind": "shard_missing"}
        ]


@pytest.mark.django_db
class TestMismatches:
    def test_a_rewritten_row_at_the_anchored_point_is_history_rewritten(self, keyed_settings):
        rows = _row("recordings.recording", 2)
        receiver = {"recordings.recording": {"sequence_no": 2, "after_hash": rows[1].after_hash}}
        ObjectChangeLog.objects.filter(pk=rows[1].pk).update(after_hash="f" * 32)

        bundle = anchoring.build_bundle(receiver, interval_seconds=300)

        assert anchoring.mismatches(receiver, bundle) == [
            {"content_type": "recordings.recording", "anchored_sequence_no": 2, "kind": "history_rewritten"}
        ]

    def test_a_chain_shorter_than_the_anchor_is_chain_shortened(self, keyed_settings):
        rows = _row("recordings.recording", 2)
        receiver = {"recordings.recording": {"sequence_no": 5, "after_hash": "a" * 32}}

        bundle = anchoring.build_bundle(receiver, interval_seconds=300)

        assert rows
        assert anchoring.mismatches(receiver, bundle) == [
            {"content_type": "recordings.recording", "anchored_sequence_no": 5, "kind": "chain_shortened"}
        ]

    def test_an_unchanged_chain_has_none(self, keyed_settings):
        rows = _row("recordings.recording", 2)
        receiver = {"recordings.recording": {"sequence_no": 2, "after_hash": rows[1].after_hash}}

        assert anchoring.mismatches(receiver, anchoring.build_bundle(receiver, interval_seconds=300)) == []


class TestSeal:
    def test_the_signature_covers_the_exact_bundle_bytes(self):
        key = Ed25519PrivateKey.generate()
        bundle = {"format": 1, "shards": [], "b": 2, "a": 1}

        envelope = anchoring.seal(bundle, key)

        assert json.loads(envelope["bundle"]) == bundle
        signature = base64.urlsafe_b64decode(envelope["signature"] + "==")
        key.public_key().verify(signature, envelope["bundle"].encode())
        assert envelope["key_id"] == anchoring.key_id(key.public_key())

    def test_the_bundle_is_serialised_canonically(self):
        key = Ed25519PrivateKey.generate()

        envelope = anchoring.seal({"b": 1, "a": 2}, key)

        assert envelope["bundle"] == '{"a":2,"b":1}'


@pytest.mark.django_db
class TestPublish:
    def test_disabled_does_nothing(self, settings):
        settings.ACTIVITY_ANCHOR_ENABLED = False
        with mock.patch.object(anchoring, "_request") as request:
            assert anchoring.publish_anchor() == {"published": False, "reason": "disabled"}
        request.assert_not_called()

    def test_fetches_the_heads_then_posts_a_signed_bundle_with_the_shipper_credential(
        self, keyed_settings, signing_key
    ):
        rows = _row("recordings.recording", 2)
        calls = []

        def fake_request(method, url, *, password, body=None):
            calls.append((method, url, password, body))
            if method == "GET":
                return {
                    "format": 1,
                    "shards": {"recordings.recording": {"sequence_no": 1, "after_hash": rows[0].after_hash}},
                }
            return None

        with mock.patch.object(anchoring, "_request", side_effect=fake_request):
            result = anchoring.publish_anchor()

        assert result == {"published": True, "shards": 1, "mismatches": 0}
        (get, post) = calls
        assert get[:3] == ("GET", "http://evidence.example:3100/anchors/heads", "secret")
        assert post[:3] == ("POST", "http://evidence.example:3100/anchors", "secret")
        envelope = post[3]
        signature = base64.urlsafe_b64decode(envelope["signature"] + "==")
        signing_key.public_key().verify(signature, envelope["bundle"].encode())
        (shard,) = json.loads(envelope["bundle"])["shards"]
        assert shard["prior"] == {"sequence_no": 1, "after_hash": rows[0].after_hash}

    def test_a_local_mismatch_is_logged_and_the_bundle_still_goes_out(self, keyed_settings, signing_key, caplog):
        _row("recordings.recording", 2)
        heads = {"format": 1, "shards": {"recordings.recording": {"sequence_no": 1, "after_hash": "0" * 32}}}

        with (
            caplog.at_level(logging.WARNING, logger="epicurrents.security"),
            mock.patch.object(anchoring, "_request", side_effect=[heads, None]) as request,
        ):
            result = anchoring.publish_anchor()

        assert result["mismatches"] == 1
        assert request.call_count == 2
        (event,) = _events(caplog, "audit.anchor_mismatch")
        assert event.content_type == "recordings.recording"
        assert event.anchored_sequence_no == 1
        assert event.kind == "history_rewritten"

    @pytest.mark.parametrize(
        ("setup", "reason"),
        [
            (lambda s: setattr(s, "ACTIVITY_ANCHOR_KEY_FILE", "/nonexistent/key"), "key_missing"),
            (lambda s: setattr(s, "ACTIVITY_ANCHOR_PASSWORD_FILE", "/nonexistent/pw"), "credential_missing"),
            (lambda s: setattr(s, "ACTIVITY_ANCHOR_URL", ""), "url_missing"),
        ],
    )
    def test_a_missing_input_is_reported_and_nothing_is_sent(self, settings, signing_key, caplog, setup, reason):
        setup(settings)
        with (
            caplog.at_level(logging.WARNING, logger="epicurrents.security"),
            mock.patch.object(anchoring, "_request") as request,
        ):
            result = anchoring.publish_anchor()

        assert result == {"published": False, "reason": reason}
        request.assert_not_called()
        (event,) = _events(caplog, "audit.anchor_publish_failed")
        assert event.reason == reason

    def test_an_unreadable_key_is_reported_as_invalid(self, settings, signing_key, tmp_path, caplog):
        bad = tmp_path / "bad-key"
        bad.write_text("not-a-key")
        settings.ACTIVITY_ANCHOR_KEY_FILE = str(bad)
        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            assert anchoring.publish_anchor() == {"published": False, "reason": "key_invalid"}

    def test_a_receiver_that_cannot_be_reached_is_reported(self, keyed_settings, signing_key, caplog):
        _row("recordings.recording", 1)
        with (
            caplog.at_level(logging.WARNING, logger="epicurrents.security"),
            mock.patch.object(anchoring, "_request", side_effect=anchoring.AnchorError("unreachable")),
        ):
            assert anchoring.publish_anchor() == {"published": False, "reason": "unreachable"}
        (event,) = _events(caplog, "audit.anchor_publish_failed")
        assert event.reason == "unreachable"

    def test_the_failure_event_carries_no_url_or_credential(self, settings, signing_key, caplog):
        settings.ACTIVITY_ANCHOR_PASSWORD_FILE = "/nonexistent/pw"
        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            anchoring.publish_anchor()
        (event,) = _events(caplog, "audit.anchor_publish_failed")
        assert "evidence.example" not in event.getMessage()
        assert "secret" not in event.getMessage()


class TestRequest:
    def test_sends_basic_auth_as_the_shipper_and_parses_json(self):
        response = mock.MagicMock()
        response.read.return_value = b'{"ok": 1}'
        response.__enter__.return_value = response
        with mock.patch("urllib.request.OpenerDirector.open", return_value=response) as opened:
            assert anchoring._request("GET", "http://h/anchors/heads", password="pw") == {"ok": 1}
        request = opened.call_args.args[0]
        expected = "Basic " + base64.b64encode(b"shipper:pw").decode()
        assert request.get_header("Authorization") == expected

    def test_an_http_error_is_refused(self):
        import urllib.error

        error = urllib.error.HTTPError("http://h", 401, "no", {}, None)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
            with pytest.raises(anchoring.AnchorError) as raised:
                anchoring._request("GET", "http://h/anchors/heads", password="pw")
        assert raised.value.reason == "refused"

    def test_a_redirect_is_refused_and_the_password_goes_nowhere(self, httpserver):
        httpserver.expect_request("/elsewhere").respond_with_data("{}")
        httpserver.expect_request("/anchors/heads").respond_with_data(
            "", status=302, headers={"Location": httpserver.url_for("/elsewhere")}
        )
        with pytest.raises(anchoring.AnchorError) as raised:
            anchoring._request("GET", httpserver.url_for("/anchors/heads"), password="pw")
        assert raised.value.reason == "refused"
        assert [request.path for request, _ in httpserver.log] == ["/anchors/heads"]

    def test_a_server_error_is_the_receiver_failing(self):
        import urllib.error

        error = urllib.error.HTTPError("http://h", 502, "bad gateway", {}, None)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=error):
            with pytest.raises(anchoring.AnchorError) as raised:
                anchoring._request("GET", "http://h/anchors/heads", password="pw")
        assert raised.value.reason == "receiver_error"

    def test_a_connection_failure_is_unreachable(self):
        import urllib.error

        with mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.URLError("down")):
            with pytest.raises(anchoring.AnchorError) as raised:
                anchoring._request("GET", "http://h/anchors/heads", password="pw")
        assert raised.value.reason == "unreachable"


@pytest.mark.django_db
class TestVerifyAnchors:
    def _export(self, tmp_path, key, bundles):
        lines = []
        for bundle in bundles:
            lines.append(json.dumps({"received_at": "2026-12-07T10:00:00Z", "envelope": anchoring.seal(bundle, key)}))
        path = tmp_path / "export.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return path

    def test_every_anchored_head_still_on_the_chain_passes(self, keyed_settings, tmp_path):
        key = Ed25519PrivateKey.generate()
        _row("recordings.recording", 2)
        first = anchoring.build_bundle({}, interval_seconds=300)
        _row("recordings.recording", 1)
        second = anchoring.build_bundle({}, interval_seconds=300)

        report = anchoring.verify_export(self._export(tmp_path, key, [first, second]).read_text().splitlines())

        assert report["anchors"] == 2
        assert report["mismatches"] == []

    def test_a_row_rewritten_after_it_was_anchored_is_reported(self, keyed_settings, tmp_path, caplog):
        key = Ed25519PrivateKey.generate()
        rows = _row("recordings.recording", 2)
        bundle = anchoring.build_bundle({}, interval_seconds=300)
        ObjectChangeLog.objects.filter(pk=rows[1].pk).update(after_hash="f" * 32)
        export = self._export(tmp_path, key, [bundle])

        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            report = anchoring.verify_export(export.read_text().splitlines())

        assert report["mismatches"] == [
            {"content_type": "recordings.recording", "anchored_sequence_no": 2, "kind": "history_rewritten"}
        ]
        assert len(_events(caplog, "audit.anchor_mismatch")) == 1

    def test_a_bundle_signed_by_another_key_is_counted_and_not_trusted(self, keyed_settings, tmp_path):
        ours = Ed25519PrivateKey.generate()
        theirs = Ed25519PrivateKey.generate()
        rows = _row("recordings.recording", 1)
        bundle = anchoring.build_bundle({}, interval_seconds=300)
        forged = json.loads(json.dumps(bundle))
        forged["shards"][0]["after_hash"] = "e" * 32
        export = self._export(tmp_path, theirs, [forged])

        report = anchoring.verify_export(export.read_text().splitlines(), public_key=ours.public_key())

        assert rows
        assert report["bad_signatures"] == 1
        assert report["anchors"] == 0
        assert report["mismatches"] == []

    def test_the_command_exits_non_zero_on_a_mismatch(self, keyed_settings, tmp_path):
        key = Ed25519PrivateKey.generate()
        rows = _row("recordings.recording", 1)
        bundle = anchoring.build_bundle({}, interval_seconds=300)
        ObjectChangeLog.objects.filter(pk=rows[0].pk).update(after_hash="f" * 32)
        export = self._export(tmp_path, key, [bundle])

        with pytest.raises(CommandError, match="1 mismatch"):
            call_command("verify_anchors", str(export), f"--public-key={_b64(_raw_public(key))}")

    def test_the_command_passes_a_clean_export(self, keyed_settings, tmp_path, capsys):
        key = Ed25519PrivateKey.generate()
        _row("recordings.recording", 1)
        export = self._export(tmp_path, key, [anchoring.build_bundle({}, interval_seconds=300)])

        call_command("verify_anchors", str(export), f"--public-key={_b64(_raw_public(key))}")

        assert "1 anchored head" in capsys.readouterr().out


class TestKeygen:
    def test_prints_the_private_key_alone_on_stdout_and_the_public_half_on_stderr(self, capsys):
        call_command("anchor_keygen")
        out, err = capsys.readouterr()

        private = anchoring.load_signing_key_text(out)
        public = _b64(_raw_public(private))
        assert out.strip().count("\n") == 0
        assert public in err
        assert anchoring.key_id(private.public_key()) in err


class TestSchedule:
    def test_registered_in_the_beat_schedule_inside_the_receivers_absence_window(self):
        from django.conf import settings

        entry = settings.CELERY_BEAT_SCHEDULE[anchoring.BEAT_ENTRY]
        assert entry["task"] == "activity.tasks.publish_chain_anchor"
        # The evidence host's AuditAnchorMissing rule allows 20 minutes; keep several runs inside it.
        assert entry["schedule"] <= 600
        assert anchoring.interval_seconds() == entry["schedule"]

    def test_a_schedule_that_is_not_a_number_publishes_the_default(self, settings):
        class Crontab:
            pass

        settings.CELERY_BEAT_SCHEDULE = {anchoring.BEAT_ENTRY: {"task": "x", "schedule": Crontab()}}
        assert anchoring.interval_seconds() == anchoring.DEFAULT_INTERVAL_SECONDS

    def test_overlapping_runs_are_refused(self, settings):
        from django.core.cache import cache

        from activity.tasks import publish_chain_anchor

        settings.ACTIVITY_ANCHOR_ENABLED = False
        cache.add("activity:publish-chain-anchor", 1, timeout=60)
        try:
            assert publish_chain_anchor() == {"published": False, "reason": "already_running"}
        finally:
            cache.delete("activity:publish-chain-anchor")
        assert publish_chain_anchor() == {"published": False, "reason": "disabled"}


class TestEvidenceHostRules:
    """The receiver writes its events under its own labels; a rule selecting anything else never fires."""

    @staticmethod
    def _rules():
        from pathlib import Path

        import yaml

        path = Path(__file__).resolve().parents[2] / "examples" / "evidence-host" / "rules.yaml"
        return {r["alert"]: r for g in yaml.safe_load(path.read_text())["groups"] for r in g["rules"] if "alert" in r}

    def test_a_mismatch_pages(self):
        rule = self._rules()["AuditAnchorMismatch"]
        assert '{job="anchor-receiver"}' in rule["expr"]
        assert "audit.anchor_mismatch" in rule["expr"]
        assert rule["labels"]["severity"] == "critical"

    def test_a_mismatch_stays_firing_for_a_day(self):
        # The event is written once. Over a short window the alert would resolve itself minutes later, and the
        # resolved notice would read as an all-clear.
        assert "[24h]" in self._rules()["AuditAnchorMismatch"]["expr"]

    def test_the_application_hosts_own_report_pages_too(self):
        rule = self._rules()["AuditAnchorMismatchReported"]
        assert '{host="epicurrents-app"}' in rule["expr"]
        assert "audit.anchor_mismatch" in rule["expr"]
        assert 'source!="export"' in rule["expr"]
        assert rule["labels"]["severity"] == "critical"

    def test_a_rejected_bundle_warns(self):
        rule = self._rules()["AuditAnchorRejected"]
        assert '{job="anchor-receiver"}' in rule["expr"]
        assert "audit.anchor_rejected" in rule["expr"]

    def test_silence_pages(self):
        rule = self._rules()["AuditAnchorMissing"]
        assert "absent_over_time" in rule["expr"]
        assert '{job="anchor-receiver"}' in rule["expr"]
        assert "audit.anchor_received" in rule["expr"]
        assert "[20m]" in rule["expr"]
        assert rule["labels"]["severity"] == "critical"

    def test_the_receiver_labels_its_lines_as_the_rules_select(self):
        from activity.tests.test_anchor_receiver import receiver

        assert receiver.LOKI_LABELS["job"] == "anchor-receiver"


@pytest.mark.django_db
def test_verify_export_counts_a_bundle_with_a_malformed_shard_as_unreadable(keyed_settings):
    key = Ed25519PrivateKey.generate()
    line = json.dumps({"received_at": "2026-12-07T10:00:00Z", "envelope": anchoring.seal({"shards": [{"x": 1}]}, key)})

    report = anchoring.verify_export([line], public_key=key.public_key())

    assert report["unreadable"] == 1
    assert report["anchors"] == 0
