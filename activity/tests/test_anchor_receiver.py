"""Tests for the evidence host's anchor receiver.

The receiver runs on another machine from a clone of this repository and imports nothing from the platform, so it is
loaded here by path. These tests hold the comparison it makes, the store it keeps and the HTTP surface Caddy fronts; the
application half, and the agreement between the two comparisons, is in ``test_anchoring.py`` and below.
"""

import base64
import http.client
import importlib.util
import json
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


class _Sink:
    def __init__(self):
        self.events = []

    def __call__(self, event_type, **fields):
        self.events.append((event_type, fields))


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
        assert (
            "audit.anchor_mismatch",
            {
                "content_type": "a.b",
                "anchored_sequence_no": 3,
                "kind": "history_rewritten",
                "key_id": anchoring_key_id(key),
            },
        ) in sink.events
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
