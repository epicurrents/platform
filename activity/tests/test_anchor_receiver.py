"""Tests for the evidence host's anchor receiver.

The receiver runs on another machine from a clone of this repository and imports nothing from the platform, so it is
loaded here by path. These tests hold the comparison it makes, the store it keeps and the HTTP surface Caddy fronts; the
application half, and the agreement between the two comparisons, is in ``test_anchoring.py`` and below.
"""

import base64
import http.client
import importlib.util
import json
import re
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from activity import anchoring

RECEIVER_PATH = Path(__file__).resolve().parents[2] / "examples" / "evidence-host" / "anchor-receiver" / "receiver.py"


def _load_receiver():
    spec = importlib.util.spec_from_file_location("anchor_receiver", RECEIVER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


receiver = _load_receiver()

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _public_b64(key: Ed25519PrivateKey) -> str:
    return _b64(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))


def _shard(ct, seq, h, prior=None):
    return {"content_type": ct, "sequence_no": seq, "after_hash": h, "prior": prior}


def _bundle(*shards):
    return {"format": 1, "created_at": "2026-12-07T10:00:00Z", "interval_seconds": 300, "shards": list(shards)}


def _raw(bundle, tag="") -> str:
    """A stored envelope without a signature: the store reads the bundle back and never checks one."""
    return json.dumps({"bundle": json.dumps(bundle), "n": tag})


def _envelope_bytes(bundle, key) -> bytes:
    return json.dumps(anchoring.seal(bundle, key)).encode()


class TestOpenEnvelope:
    def test_a_correctly_signed_bundle_opens(self):
        key = Ed25519PrivateKey.generate()
        bundle = _bundle(_shard("a.b", 1, "1" * 32))

        envelope, opened = receiver.open_envelope(
            _envelope_bytes(bundle, key), receiver.load_public_key(_public_b64(key))
        )

        assert opened == bundle
        assert envelope["signature"]

    def test_another_key_is_refused(self):
        ours = Ed25519PrivateKey.generate()
        theirs = Ed25519PrivateKey.generate()

        with pytest.raises(receiver.Rejected) as raised:
            receiver.open_envelope(_envelope_bytes(_bundle(), theirs), receiver.load_public_key(_public_b64(ours)))
        assert raised.value.reason == "signature"

    def test_a_bundle_edited_after_signing_is_refused(self):
        key = Ed25519PrivateKey.generate()
        envelope = anchoring.seal(_bundle(_shard("a.b", 1, "1" * 32)), key)
        envelope["bundle"] = envelope["bundle"].replace("1" * 32, "2" * 32)

        with pytest.raises(receiver.Rejected) as raised:
            receiver.open_envelope(json.dumps(envelope).encode(), receiver.load_public_key(_public_b64(key)))
        assert raised.value.reason == "signature"

    @pytest.mark.parametrize(
        "bundle",
        [
            {"format": 2, "shards": []},
            {"format": 1, "shards": [{"content_type": "a.b", "sequence_no": 0, "after_hash": "x", "prior": None}]},
            {"format": 1, "shards": [{"content_type": "a.b", "sequence_no": 1, "after_hash": 5, "prior": None}]},
            {"format": 1, "shards": [_shard("a.b", 1, "x"), _shard("a.b", 2, "y")]},
            {"format": 1, "shards": [_shard("a.b", 1, "x", prior={"sequence_no": "1", "after_hash": "x"})]},
            {"format": 1},
        ],
    )
    def test_a_malformed_bundle_is_refused(self, bundle):
        key = Ed25519PrivateKey.generate()

        with pytest.raises(receiver.Rejected) as raised:
            receiver.open_envelope(_envelope_bytes(bundle, key), receiver.load_public_key(_public_b64(key)))
        assert raised.value.reason == "malformed"

    def test_bytes_that_are_not_an_envelope_are_refused(self):
        key = Ed25519PrivateKey.generate()

        with pytest.raises(receiver.Rejected) as raised:
            receiver.open_envelope(b"not json", receiver.load_public_key(_public_b64(key)))
        assert raised.value.reason == "malformed"


class TestCompare:
    HEADS = {"a.b": {"sequence_no": 5, "after_hash": "5" * 32}}

    def test_a_chain_grown_from_the_anchor_passes(self):
        bundle = _bundle(_shard("a.b", 7, "7" * 32, prior={"sequence_no": 5, "after_hash": "5" * 32}))
        assert receiver.compare(self.HEADS, bundle) == []

    def test_a_different_hash_at_the_anchored_point_is_history_rewritten(self):
        bundle = _bundle(_shard("a.b", 7, "7" * 32, prior={"sequence_no": 5, "after_hash": "x" * 32}))
        assert receiver.compare(self.HEADS, bundle) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "history_rewritten"}
        ]

    def test_a_chain_that_no_longer_reaches_the_anchor_is_chain_shortened(self):
        bundle = _bundle(_shard("a.b", 3, "3" * 32, prior={"sequence_no": 5, "after_hash": None}))
        assert receiver.compare(self.HEADS, bundle) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "chain_shortened"}
        ]

    def test_a_head_below_the_anchor_is_chain_shortened_whatever_the_prior_says(self):
        bundle = _bundle(_shard("a.b", 3, "3" * 32, prior={"sequence_no": 5, "after_hash": "5" * 32}))
        assert receiver.compare(self.HEADS, bundle) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "chain_shortened"}
        ]

    def test_the_same_head_with_another_hash_is_history_rewritten(self):
        bundle = _bundle(_shard("a.b", 5, "x" * 32, prior={"sequence_no": 5, "after_hash": "5" * 32}))
        assert receiver.compare(self.HEADS, bundle) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "history_rewritten"}
        ]

    def test_a_missing_shard_is_shard_missing(self):
        assert receiver.compare(self.HEADS, _bundle()) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "shard_missing"}
        ]

    @pytest.mark.parametrize("prior", [None, {"sequence_no": 4, "after_hash": "4" * 32}])
    def test_a_prior_that_does_not_answer_the_anchor_is_prior_unconfirmed(self, prior):
        bundle = _bundle(_shard("a.b", 7, "7" * 32, prior=prior))
        assert receiver.compare(self.HEADS, bundle) == [
            {"content_type": "a.b", "anchored_sequence_no": 5, "kind": "prior_unconfirmed"}
        ]

    def test_a_new_shard_passes(self):
        bundle = _bundle(
            _shard("a.b", 6, "6" * 32, prior={"sequence_no": 5, "after_hash": "5" * 32}), _shard("c.d", 1, "1" * 32)
        )
        assert receiver.compare(self.HEADS, bundle) == []

    def test_an_empty_store_accepts_anything(self):
        assert receiver.compare({}, _bundle(_shard("a.b", 1, "1" * 32))) == []


@pytest.mark.django_db
class TestBothSidesAgree:
    """The application logs what it sees before sending; the receiver alarms on what it receives. Both must agree on a
    bundle the application built honestly, or one of them pages for a chain the other calls clean."""

    def test_on_a_rewritten_and_a_missing_shard(self, settings):
        from django.contrib.contenttypes.models import ContentType
        from django.utils import timezone

        from activity.audit import create_chained_change_log
        from activity.models import ObjectChangeLog

        settings.ACTIVITY_HASH_KEYS = {1: b"k" * 32}
        settings.ACTIVITY_HASH_KEY_CURRENT = 1
        ct = ContentType.objects.get_by_natural_key("recordings", "recording")
        rows = [
            create_chained_change_log(
                content_type=ct,
                object_id="1",
                action=ObjectChangeLog.ACTION_MODIFY,
                performed_by=None,
                before_state={"x": i},
                changes={"x": {"from": i, "to": i + 1}},
                hash_payload={"x": i + 1},
                timestamp=timezone.now(),
            )
            for i in range(3)
        ]
        heads = {
            "recordings.recording": {"sequence_no": 2, "after_hash": "0" * 32},
            "media.mediafile": {"sequence_no": 1, "after_hash": "1" * 32},
        }

        bundle = anchoring.build_bundle(heads, interval_seconds=300)

        assert rows
        assert anchoring.mismatches(heads, bundle) == receiver.compare(heads, bundle)
        assert {m["kind"] for m in receiver.compare(heads, bundle)} == {"history_rewritten", "shard_missing"}


class TestStore:
    def test_the_heads_are_the_last_bundle_and_survive_a_restart(self, tmp_path):
        store = receiver.Store(tmp_path)
        first, second = _bundle(_shard("a.b", 1, "1" * 32)), _bundle(_shard("a.b", 2, "2" * 32))
        store.append(_raw(first), first, [], now=datetime(2026, 12, 7, tzinfo=UTC))
        store.append(_raw(second), second, [], now=datetime(2026, 12, 7, tzinfo=UTC))

        reopened = receiver.Store(tmp_path)

        assert reopened.heads == {"a.b": {"sequence_no": 2, "after_hash": "2" * 32}}

    def test_an_empty_store_has_no_heads(self, tmp_path):
        assert receiver.Store(tmp_path).heads == {}

    def test_the_stored_line_keeps_the_envelope_as_received(self, tmp_path):
        store = receiver.Store(tmp_path)
        raw = '{"bundle": "{\\"format\\":1}", "signature": "abc"}'
        store.append(raw, _bundle(), [{"kind": "x"}], now=datetime(2026, 12, 7, tzinfo=UTC))

        (line,) = list(store.export())
        record = json.loads(line)
        assert record["envelope"] == json.loads(raw)
        assert record["mismatches"] == [{"kind": "x"}]
        assert record["received_at"] == "2026-12-07T00:00:00Z"

    def test_thinning_keeps_recent_bundles_one_per_older_day_every_mismatch_and_the_last(self, tmp_path):
        store = receiver.Store(tmp_path, keep_days=30)
        now = datetime(2026, 12, 31, 12, tzinfo=UTC)
        old_day = now - timedelta(days=40)
        for minute in range(3):
            store.append(_raw(_bundle(), f"old{minute}"), _bundle(), [], now=old_day + timedelta(minutes=minute))
        store.append(_raw(_bundle(), "oldmismatch"), _bundle(), [{"kind": "x"}], now=old_day + timedelta(hours=1))
        newest = _bundle(_shard("a.b", 9, "9" * 32))
        for minute in range(2):
            store.append(_raw(newest, f"new{minute}"), newest, [], now=now - timedelta(minutes=minute))

        removed = store.thin(now=now)

        kept = [json.loads(line)["envelope"]["n"] for line in store.export()]
        assert kept == ["old0", "oldmismatch", "new0", "new1"]
        assert removed == 2
        assert receiver.Store(tmp_path).heads == {"a.b": {"sequence_no": 9, "after_hash": "9" * 32}}


class TestDamagedStore:
    """A crash or a full disk mid-append leaves a line that does not parse; the receiver must still start."""

    def _damaged(self, tmp_path):
        store = receiver.Store(tmp_path)
        store.append(_raw(_bundle(_shard("a.b", 3, "3" * 32))), _bundle(_shard("a.b", 3, "3" * 32)), [], now=NOW)
        with store.path.open("a") as handle:
            handle.write('{"received_at":"2026-12-07T10:05:00Z","envelope":{"bund')
        return receiver.Store(tmp_path)

    def test_the_heads_come_from_the_newest_line_that_parses(self, tmp_path):
        store = self._damaged(tmp_path)
        assert store.heads == {"a.b": {"sequence_no": 3, "after_hash": "3" * 32}}
        assert store.unreadable == 1

    def test_the_next_bundle_lands_on_a_line_of_its_own(self, tmp_path):
        store = self._damaged(tmp_path)
        store.append(_raw(_bundle(_shard("a.b", 4, "4" * 32))), _bundle(_shard("a.b", 4, "4" * 32)), [], now=NOW)
        lines = list(store.export())
        assert len(lines) == 3
        assert json.loads(lines[2])["envelope"]
        assert receiver.Store(tmp_path).heads == {"a.b": {"sequence_no": 4, "after_hash": "4" * 32}}

    def test_thinning_keeps_a_line_it_cannot_read(self, tmp_path):
        store = self._damaged(tmp_path)
        for seq in (4, 5, 6):
            bundle = _bundle(_shard("a.b", seq, str(seq) * 32))
            store.append(_raw(bundle), bundle, [], now=NOW)
        store.thin(now=NOW + timedelta(days=90))
        assert any("bund" in line and not line.endswith("}") for line in store.export())

    def test_the_damage_is_reported_once_at_start(self, tmp_path):
        sink = _Sink()
        key = Ed25519PrivateKey.generate()
        app = receiver.Receiver(
            store=self._damaged(tmp_path), public_key=receiver.load_public_key(_public_b64(key)), emit=sink
        )
        app.report_damage()
        assert sink.events == [("audit.anchor_rejected", {"reason": "store_truncated", "lines": 1})]

    def test_a_sound_store_reports_nothing(self, tmp_path):
        sink = _Sink()
        key = Ed25519PrivateKey.generate()
        app = receiver.Receiver(
            store=receiver.Store(tmp_path), public_key=receiver.load_public_key(_public_b64(key)), emit=sink
        )
        app.report_damage()
        assert sink.events == []


class _Sink:
    def __init__(self):
        self.events = []
        self.refuse = set()

    def __call__(self, event_type, **fields):
        if event_type in self.refuse:
            return False
        self.events.append((event_type, fields))
        return True


class TestMismatchOutbox:
    """A mismatch alarms once, so it is kept until Loki takes it."""

    REWRITTEN = _bundle(_shard("a.b", 4, "4" * 32, prior={"sequence_no": 3, "after_hash": "x" * 32}))

    def _app(self, tmp_path, key, sink):
        return receiver.Receiver(
            store=receiver.Store(tmp_path), public_key=receiver.load_public_key(_public_b64(key)), emit=sink
        )

    def _mismatch(self, tmp_path):
        key, sink = Ed25519PrivateKey.generate(), _Sink()
        app = self._app(tmp_path, key, sink)
        app.receive(_envelope_bytes(_bundle(_shard("a.b", 3, "3" * 32)), key))
        sink.events.clear()
        sink.refuse = {"audit.anchor_mismatch"}
        app.receive(_envelope_bytes(self.REWRITTEN, key))
        return key, sink, app

    def test_a_mismatch_loki_did_not_take_stays_queued(self, tmp_path):
        _key, sink, app = self._mismatch(tmp_path)
        assert [event_type for event_type, _ in sink.events] == ["audit.anchor_received"]
        (queued,) = app.store.queued()
        assert queued["event"] == "audit.anchor_mismatch" and queued["kind"] == "history_rewritten"

    def test_it_is_delivered_by_a_later_flush_and_only_once(self, tmp_path):
        _key, sink, app = self._mismatch(tmp_path)
        sink.refuse = set()
        assert app.flush() == 0
        assert app.flush() == 0
        assert [event_type for event_type, _ in sink.events].count("audit.anchor_mismatch") == 1
        assert not app.store.outbox_path.exists()

    def test_it_survives_a_restart(self, tmp_path):
        key, _sink, _app = self._mismatch(tmp_path)
        sink = _Sink()
        self._app(tmp_path, key, sink).flush()
        (event,) = sink.events
        assert event[0] == "audit.anchor_mismatch" and event[1]["anchored_sequence_no"] == 3

    def test_the_next_bundle_delivers_it(self, tmp_path):
        key, sink, app = self._mismatch(tmp_path)
        sink.refuse = set()
        grown = _bundle(_shard("a.b", 5, "5" * 32, prior={"sequence_no": 4, "after_hash": "4" * 32}))
        app.receive(_envelope_bytes(grown, key))
        assert [event_type for event_type, _ in sink.events] == [
            "audit.anchor_received",
            "audit.anchor_mismatch",
            "audit.anchor_received",
        ]

    def test_it_is_queued_before_the_bundle_is_stored(self, tmp_path, monkeypatch):
        key, sink = Ed25519PrivateKey.generate(), _Sink()
        app = self._app(tmp_path, key, sink)
        app.receive(_envelope_bytes(_bundle(_shard("a.b", 3, "3" * 32)), key))

        def fail(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(app.store, "append", fail)
        with pytest.raises(OSError):
            app.receive(_envelope_bytes(self.REWRITTEN, key))
        assert [event["kind"] for event in app.store.queued()] == ["history_rewritten"]

    def test_a_mismatch_arriving_during_a_flush_is_not_settled_away(self, tmp_path):
        key, sink, app = self._mismatch(tmp_path)
        later = _bundle(_shard("a.b", 5, "5" * 32, prior={"sequence_no": 4, "after_hash": "y" * 32}))
        entered, release = threading.Event(), threading.Event()

        def slow(event_type, **fields):
            if event_type == "audit.anchor_mismatch" and not release.is_set():
                entered.set()
                release.wait(5)
            sink.events.append((event_type, fields))
            return True

        app.emit = slow
        flushing = threading.Thread(target=app.flush)
        flushing.start()
        assert entered.wait(5)
        receiving = threading.Thread(target=app.receive, args=(_envelope_bytes(later, key),))
        receiving.start()
        release.set()
        flushing.join(5)
        receiving.join(5)
        mismatches = [fields["anchored_sequence_no"] for kind, fields in sink.events if kind == "audit.anchor_mismatch"]
        assert sorted(mismatches) == [3, 4]
        assert app.store.queued() == []

    def test_an_outbox_line_cut_short_does_not_swallow_the_next_event(self, tmp_path):
        store = receiver.Store(tmp_path)
        store.outbox_path.write_text('{"event":"audit.anchor_mism')
        store = receiver.Store(tmp_path)
        store.queue([{"event": "audit.anchor_mismatch", "kind": "shard_missing"}])
        assert store.queued() == [{"event": "audit.anchor_mismatch", "kind": "shard_missing"}]

    def test_the_retry_thread_flushes_without_a_bundle_arriving(self, tmp_path):
        _key, sink, app = self._mismatch(tmp_path)
        sink.refuse = set()
        stop = threading.Event()
        thread = app.retry_forever(0.05, stop)
        try:
            for _ in range(100):
                if not app.store.queued():
                    break
                threading.Event().wait(0.05)
        finally:
            stop.set()
            thread.join(timeout=2)
        assert app.store.queued() == []
        assert "audit.anchor_mismatch" in [event_type for event_type, _ in sink.events]


@pytest.fixture
def server(tmp_path):
    key = Ed25519PrivateKey.generate()
    sink = _Sink()
    app = receiver.Receiver(
        store=receiver.Store(tmp_path), public_key=receiver.load_public_key(_public_b64(key)), emit=sink
    )
    httpd = receiver.make_server(app, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, key, sink, app
    httpd.shutdown()


def _call(method, url, body=None):
    request = urllib.request.Request(url, data=body, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class TestHttp:
    def test_post_then_heads_round_trip(self, server):
        base, key, sink, _app = server
        status, _ = _call("POST", base + "/anchors", _envelope_bytes(_bundle(_shard("a.b", 3, "3" * 32)), key))
        assert status == 204

        status, body = _call("GET", base + "/anchors/heads")
        assert status == 200
        assert json.loads(body) == {"format": 1, "shards": {"a.b": {"sequence_no": 3, "after_hash": "3" * 32}}}
        assert sink.events == [("audit.anchor_received", {"shards": 1, "key_id": anchoring_key_id(key)})]

    def test_a_mismatch_is_stored_and_emitted_per_shard(self, server):
        base, key, sink, app = server
        _call("POST", base + "/anchors", _envelope_bytes(_bundle(_shard("a.b", 3, "3" * 32)), key))
        sink.events.clear()

        rewritten = _bundle(_shard("a.b", 4, "4" * 32, prior={"sequence_no": 3, "after_hash": "x" * 32}))
        status, _ = _call("POST", base + "/anchors", _envelope_bytes(rewritten, key))

        assert status == 204
        (fields,) = [fields for event_type, fields in sink.events if event_type == "audit.anchor_mismatch"]
        assert fields.pop("detected_at").endswith("Z")
        assert fields == {
            "content_type": "a.b",
            "anchored_sequence_no": 3,
            "kind": "history_rewritten",
            "key_id": anchoring_key_id(key),
        }
        assert app.store.heads == {"a.b": {"sequence_no": 4, "after_hash": "4" * 32}}

    def test_a_bad_signature_is_refused_stored_nowhere_and_emitted(self, server):
        base, _key, sink, app = server
        other = Ed25519PrivateKey.generate()

        status, _ = _call("POST", base + "/anchors", _envelope_bytes(_bundle(_shard("a.b", 1, "1" * 32)), other))

        assert status == 403
        assert list(app.store.export()) == []
        assert sink.events == [("audit.anchor_rejected", {"reason": "signature"})]

    def test_a_body_over_the_limit_is_refused(self, server):
        base, _key, sink, _app = server
        host, port = base.removeprefix("http://").split(":")
        connection = http.client.HTTPConnection(host, int(port), timeout=5)
        connection.putrequest("POST", "/anchors")
        connection.putheader("Content-Length", str(receiver.MAX_BODY_BYTES + 1))
        connection.endheaders()
        status = connection.getresponse().status
        connection.close()
        assert status == 413
        assert sink.events == [("audit.anchor_rejected", {"reason": "too_large"})]

    def test_export_streams_every_stored_line(self, server):
        base, key, _sink, _app = server
        for seq in (1, 2):
            _call("POST", base + "/anchors", _envelope_bytes(_bundle(_shard("a.b", seq, str(seq) * 32)), key))

        status, body = _call("GET", base + "/anchors/export")

        assert status == 200
        lines = body.decode().splitlines()
        assert len(lines) == 2
        assert body == _app.store.path.read_bytes()

    def test_an_empty_store_exports_nothing(self, server):
        base, _key, _sink, _app = server
        assert _call("GET", base + "/anchors/export") == (200, b"")

    def test_a_request_that_stops_sending_is_dropped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(receiver, "SOCKET_TIMEOUT_SECONDS", 0.3)
        key, sink = Ed25519PrivateKey.generate(), _Sink()
        app = receiver.Receiver(
            store=receiver.Store(tmp_path), public_key=receiver.load_public_key(_public_b64(key)), emit=sink
        )
        httpd = receiver.make_server(app, "127.0.0.1", 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            connection.putrequest("POST", "/anchors")
            connection.putheader("Content-Length", "100")
            connection.endheaders()
            with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
                connection.getresponse()
            connection.close()
        finally:
            httpd.shutdown()
        assert sink.events == []

    def test_an_unknown_path_is_not_found(self, server):
        base, _key, _sink, _app = server
        assert _call("GET", base + "/anchors/other")[0] == 404
        assert _call("DELETE", base + "/anchors")[0] == 405


def anchoring_key_id(key):
    return anchoring.key_id(key.public_key())


class TestLokiLine:
    def test_the_line_carries_the_event_type_under_the_field_the_rules_match(self):
        payload = receiver.loki_payload(
            "audit.anchor_mismatch", {"content_type": "a.b"}, now=datetime(2026, 12, 7, tzinfo=UTC)
        )

        (stream,) = payload["streams"]
        assert stream["stream"] == {"host": "epicurrents-evidence", "job": "anchor-receiver"}
        ((ns, line),) = stream["values"]
        assert ns == str(int(datetime(2026, 12, 7, tzinfo=UTC).timestamp() * 1e9))
        assert json.loads(line) == {"security_event_type": "audit.anchor_mismatch", "content_type": "a.b"}


class TestKeyId:
    def test_the_receiver_and_the_platform_name_a_key_alike(self):
        key = Ed25519PrivateKey.generate()
        assert receiver.key_id(receiver.load_public_key(_public_b64(key))) == anchoring.key_id(key.public_key())


def test_a_content_length_that_is_not_a_number_is_a_bad_request(server):
    base, _key, _sink, _app = server
    host, port = base.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=5)
    connection.putrequest("POST", "/anchors")
    connection.putheader("Content-Length", "many")
    connection.endheaders()
    status = connection.getresponse().status
    connection.close()
    assert status == 400


def test_the_image_pins_the_cryptography_the_platform_locks():
    """The receiver's Dockerfile says its pin is the platform's, so the two check a signature with one library."""
    repo = RECEIVER_PATH.parents[3]
    locked = re.search(r"^cryptography==(\S+)", (repo / "requirements.lock").read_text(), re.MULTILINE).group(1)
    pinned = re.search(r"cryptography==(\S+)", (RECEIVER_PATH.parent / "Dockerfile").read_text()).group(1)
    assert pinned == locked
