"""Anchor receiver for the evidence host: stores signed audit-chain heads and alarms when the chain contradicts them.

The application host publishes a bundle every few minutes holding, for every shard of its audit hash chain, the
newest ``(sequence_no, after_hash)`` and the hash its chain holds now at the point this receiver last anchored. This
service checks the bundle's Ed25519 signature, appends it to a log the application host cannot rewrite, and compares
it with the heads it already holds. Any disagreement is written to the evidence host's Loki as
``audit.anchor_mismatch``, where a rule pages; every accepted bundle is written as ``audit.anchor_received``, whose
absence is the other alarm. A mismatch is reported once, so it is queued on disk before the bundle is stored and
pushed until Loki takes it.

It imports nothing from the platform. It runs from a clone on another machine, and the comparison is short enough to
keep in one file that can be read in full before it is trusted. ``activity/anchoring.py`` in the platform holds the
sending half and the same comparison, and a test holds the two to the same answers.

Endpoints, all behind the evidence host's Caddy, which decides who may call each:

- ``GET /anchors/heads``: the newest head per shard, for the sender to answer against.
- ``POST /anchors``: one signed envelope, ``{"bundle": "<json>", "signature": "<base64url>", "key_id": "..."}``.
- ``GET /anchors/export``: every stored line, for ``manage.py verify_anchors``.

Configuration is by environment: ``ANCHOR_PUBLIC_KEY`` (required; the line ``manage.py anchor_keygen`` prints),
``ANCHOR_DATA_DIR`` (default ``/data``), ``ANCHOR_KEEP_DAYS`` (default 30), ``LOKI_PUSH_URL`` (default
``http://loki:3100/loki/api/v1/push``), ``ANCHOR_LISTEN_PORT`` (default 8080) and ``ANCHOR_RETRY_SECONDS`` (default
60; how often queued mismatches are pushed again).
"""

import base64
import hashlib
import json
import os
import shutil
import sys
import threading
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

BUNDLE_FORMAT = 1
# A bundle of a few hundred shards is tens of kilobytes; anything near this is not a bundle.
MAX_BODY_BYTES = 1024 * 1024
LOKI_LABELS = {"host": "epicurrents-evidence", "job": "anchor-receiver"}
# A request that stops sending is dropped after this long, so it cannot hold a thread for good.
SOCKET_TIMEOUT_SECONDS = 30


class Rejected(Exception):
    """A posted envelope that is not stored. ``reason`` is the token written to Loki."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def load_public_key(text: str) -> Ed25519PublicKey:
    """Read a raw Ed25519 public key written as URL-safe base64, the form ``anchor_keygen`` prints."""
    return Ed25519PublicKey.from_public_bytes(_b64decode(text.strip()))


def key_id(public_key: Ed25519PublicKey) -> str:
    """Name a key by the first 16 hex digits of the SHA-256 of its raw bytes, as the platform does."""
    return hashlib.sha256(public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)).hexdigest()[:16]


def _valid_prior(prior) -> bool:
    if prior is None:
        return True
    return (
        isinstance(prior, dict)
        and isinstance(prior.get("sequence_no"), int)
        and (prior.get("after_hash") is None or isinstance(prior.get("after_hash"), str))
    )


def _validate(bundle) -> None:
    if (
        not isinstance(bundle, dict)
        or bundle.get("format") != BUNDLE_FORMAT
        or not isinstance(bundle.get("shards"), list)
    ):
        raise Rejected("malformed")
    seen = set()
    for shard in bundle["shards"]:
        if not (
            isinstance(shard, dict)
            and isinstance(shard.get("content_type"), str)
            and isinstance(shard.get("sequence_no"), int)
            and not isinstance(shard.get("sequence_no"), bool)
            and shard["sequence_no"] >= 1
            and isinstance(shard.get("after_hash"), str)
            and _valid_prior(shard.get("prior"))
        ):
            raise Rejected("malformed")
        if shard["content_type"] in seen:
            raise Rejected("malformed")
        seen.add(shard["content_type"])


def open_envelope(raw: bytes, public_key: Ed25519PublicKey) -> tuple[dict, dict]:
    """Check an envelope's signature over its exact bundle bytes and return ``(envelope, bundle)``.

    The signature is checked before the bundle is parsed, so nothing from an unsigned body reaches the comparison.
    """
    try:
        envelope = json.loads(raw)
        bundle_text = envelope["bundle"]
        signature = _b64decode(envelope["signature"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Rejected("malformed") from None
    if not isinstance(bundle_text, str):
        raise Rejected("malformed")
    try:
        public_key.verify(signature, bundle_text.encode())
    except InvalidSignature:
        raise Rejected("signature") from None
    try:
        bundle = json.loads(bundle_text)
    except ValueError:
        raise Rejected("malformed") from None
    _validate(bundle)
    return envelope, bundle


def compare(heads: dict, bundle: dict) -> list[dict]:
    """Return what in ``bundle`` contradicts the anchored ``heads``, one entry per shard.

    ``heads`` maps a shard to the ``sequence_no`` and ``after_hash`` last anchored for it. The kinds:

    - ``shard_missing``: an anchored shard is absent, which is how deleting a shard's rows reads.
    - ``chain_shortened``: the chain no longer reaches the anchored row; rows were deleted, or a database restored.
    - ``history_rewritten``: the chain holds another hash at the anchored row, so a row at or before it changed.
    - ``prior_unconfirmed``: the sender did not report its hash at the anchored row, so nothing confirms it.
    """
    found = []
    shards = {shard["content_type"]: shard for shard in bundle["shards"]}
    for content_type in sorted(heads):
        anchored = heads[content_type]
        anchored_no = anchored["sequence_no"]

        def mismatch(kind, content_type=content_type, anchored_no=anchored_no):
            found.append({"content_type": content_type, "anchored_sequence_no": anchored_no, "kind": kind})

        shard = shards.get(content_type)
        if shard is None:
            mismatch("shard_missing")
            continue
        prior = shard.get("prior")
        if shard["sequence_no"] < anchored_no:
            mismatch("chain_shortened")
        elif prior is None or prior["sequence_no"] != anchored_no:
            mismatch("prior_unconfirmed")
        elif prior["after_hash"] is None:
            mismatch("chain_shortened")
        elif prior["after_hash"] != anchored["after_hash"] or (
            shard["sequence_no"] == anchored_no and shard["after_hash"] != anchored["after_hash"]
        ):
            mismatch("history_rewritten")
    return found


def heads_of(bundle: dict) -> dict:
    """The heads a stored bundle leaves anchored: every shard it carries, at its newest row."""
    return {
        s["content_type"]: {"sequence_no": s["sequence_no"], "after_hash": s["after_hash"]} for s in bundle["shards"]
    }


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


class Store:
    """An append-only JSON Lines log of every accepted envelope, and the heads the newest one leaves.

    Each line is ``{"received_at", "envelope", "mismatches"}``, with the envelope exactly as posted so its signature
    still verifies. The heads need no file of their own: every bundle carries every shard, so the last line holds
    them. ``thin`` is the only writer that removes anything, and the application host has no route to it.

    A line that does not parse is what a crash or a full disk leaves mid-append. It is never dropped: the heads come
    from the newest line that does parse, ``unreadable`` counts the rest, and ``thin`` and the export carry them
    along. ``pending.jsonl`` beside the log is the outbox of mismatch events Loki has not taken yet.
    """

    def __init__(self, directory, *, keep_days: int = 30):
        self.path = Path(directory) / "bundles.jsonl"
        self.outbox_path = Path(directory) / "pending.jsonl"
        self.keep_days = keep_days
        self.unreadable = 0
        self._end_last_line(self.path)
        self._end_last_line(self.outbox_path)
        self.heads = self._load_heads()
        self._thinned_on = None

    @staticmethod
    def _end_last_line(path: Path) -> None:
        """Close a final line left without its newline, so the next append does not run on from it."""
        if not path.exists() or path.stat().st_size == 0:
            return
        with path.open("rb+") as handle:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())

    def _last_line(self) -> str | None:
        if not self.path.exists() or self.path.stat().st_size == 0:
            return None
        with self.path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            block = b""
            while position > 0:
                step = min(4096, position)
                position -= step
                handle.seek(position)
                block = handle.read(step) + block
                lines = block.rstrip(b"\n").split(b"\n")
                if len(lines) > 1 or position == 0:
                    return lines[-1].decode()
        return None

    @staticmethod
    def _heads_in(line: str) -> dict | None:
        try:
            return heads_of(json.loads(json.loads(line)["envelope"]["bundle"]))
        except (ValueError, KeyError, TypeError):
            return None

    def _load_heads(self) -> dict:
        line = self._last_line()
        if line is None:
            return {}
        heads = self._heads_in(line)
        if heads is not None:
            return heads
        # The newest line is damaged: read the whole log for the newest one that is not.
        heads = {}
        for stored in self.export():
            found = self._heads_in(stored)
            if found is None:
                self.unreadable += 1
            else:
                heads = found
        return heads

    def append(self, raw: str, bundle: dict, mismatches: list[dict], *, now: datetime) -> None:
        """Append one accepted envelope and make its shards the anchored heads."""
        record = {"received_at": _stamp(now), "envelope": json.loads(raw), "mismatches": mismatches}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.heads = heads_of(bundle)

    def export(self) -> Iterator[str]:
        """Every stored line, oldest first."""
        if not self.path.exists():
            return
        with self.path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    yield line.rstrip("\n")

    def queue(self, events: list[dict]) -> None:
        """Add events to the outbox, on disk before this returns."""
        if not events:
            return
        self.outbox_path.parent.mkdir(parents=True, exist_ok=True)
        with self.outbox_path.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events))
            handle.flush()
            os.fsync(handle.fileno())

    def queued(self) -> list[dict]:
        """The outbox, oldest first. A line that does not parse is skipped: it was never a whole event."""
        try:
            text = self.outbox_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            # Checked by opening, not by exists(): a flush on another thread can settle the outbox in between.
            return []
        events = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return events

    def settle(self, remaining: list[dict]) -> None:
        """Replace the outbox with ``remaining``."""
        if not remaining:
            self.outbox_path.unlink(missing_ok=True)
            return
        temporary = self.outbox_path.with_suffix(".jsonl.tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(event, separators=(",", ":")) + "\n" for event in remaining))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.outbox_path)

    def thin(self, *, now: datetime) -> int:
        """Keep every bundle from the last ``keep_days``, the first of each older day, every one that recorded a
        mismatch and the newest; drop the rest and return how many went.

        Nothing a later head pins is lost: every head fixes all rows behind it, so a rewrite between two kept bundles
        still contradicts the later one. What thinning gives up is how precisely an old rewrite can be dated.
        """
        if not self.path.exists():
            return 0
        cutoff = now - timedelta(days=self.keep_days)
        lines = list(self.export())
        kept, days_seen = [], set()
        for index, line in enumerate(lines):
            try:
                record = json.loads(line)
                received = _parse_stamp(record["received_at"])
            except (ValueError, KeyError, TypeError):
                kept.append(line)
                continue
            day = received.date()
            if received >= cutoff or record.get("mismatches") or index == len(lines) - 1 or day not in days_seen:
                kept.append(line)
            days_seen.add(day)
        removed = len(lines) - len(kept)
        if removed:
            temporary = self.path.with_suffix(".jsonl.tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write("".join(line + "\n" for line in kept))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        return removed

    def thin_daily(self, *, now: datetime) -> None:
        """Thin at most once per UTC day, from the request path, so the service needs no scheduler."""
        if self._thinned_on != now.date():
            self._thinned_on = now.date()
            self.thin(now=now)


def loki_payload(event_type: str, fields: dict, *, now: datetime) -> dict:
    """One push request carrying one line, labelled so the evidence host's rules can tell it from shipped lines."""
    line = json.dumps({"security_event_type": event_type, **fields}, separators=(",", ":"))
    return {"streams": [{"stream": dict(LOKI_LABELS), "values": [[str(int(now.timestamp() * 1e9)), line]]}]}


def loki_emitter(push_url: str) -> Callable[..., bool]:
    """Return an emitter that writes each event to stdout, pushes it to Loki and returns whether Loki took it.

    The emitter itself does not retry, which would hold the sender's connection open. ``Receiver`` retries the one
    event that is reported once, the mismatch, from its outbox; the absence rule covers the others.
    """

    def emit(event_type: str, **fields) -> bool:
        payload = loki_payload(event_type, fields, now=datetime.now(UTC))
        print(payload["streams"][0]["values"][0][1], flush=True)
        request = urllib.request.Request(
            push_url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=5):
                pass
        except OSError as error:
            print(f"anchor-receiver: Loki push failed: {error}", file=sys.stderr, flush=True)
            return False
        return True

    return emit


class Receiver:
    """The request-independent half: what a POST does, and what the heads are."""

    def __init__(self, *, store: Store, public_key: Ed25519PublicKey, emit: Callable[..., None]):
        self.store = store
        self.public_key = public_key
        self.key_id = key_id(public_key)
        self.emit = emit
        self._lock = threading.Lock()
        self._outbox_lock = threading.Lock()

    def receive(self, raw: bytes) -> list[dict]:
        """Open, compare and store one envelope; emit a mismatch per shard and one ``audit.anchor_received``.

        A bundle with mismatches is still stored and becomes the new heads, so each divergence alarms once rather
        than on every bundle after it; the stored line records what was found. Because it alarms once, each mismatch
        is queued before the bundle is stored: a crash between the two repeats the alarm at the next bundle, where
        the other order would lose it.
        """
        _envelope, bundle = open_envelope(raw, self.public_key)
        try:
            text = raw.decode()
        except UnicodeDecodeError:
            raise Rejected("malformed") from None
        now = datetime.now(UTC)
        with self._lock:
            found = compare(self.store.heads, bundle)
            # Under the outbox lock: a flush that read the outbox before this write would otherwise settle it
            # without the new events.
            with self._outbox_lock:
                self.store.queue(
                    [
                        {"event": "audit.anchor_mismatch", **entry, "key_id": self.key_id, "detected_at": _stamp(now)}
                        for entry in found
                    ]
                )
            self.store.append(text, bundle, found, now=now)
            self.store.thin_daily(now=now)
        self.flush()
        self.emit("audit.anchor_received", shards=len(bundle["shards"]), key_id=self.key_id)
        return found

    def flush(self) -> int:
        """Push the queued events in order, stopping at the first Loki does not take; return how many remain.

        An emitter that returns nothing is taken to have delivered; only ``False`` keeps an event queued.
        """
        with self._outbox_lock:
            events = self.store.queued()
            sent = 0
            for event in events:
                fields = {name: value for name, value in event.items() if name != "event"}
                if self.emit(event["event"], **fields) is False:
                    break
                sent += 1
            if sent:
                self.store.settle(events[sent:])
            return len(events) - sent

    def report_damage(self) -> None:
        """Say once, at start, that the log holds lines that do not parse: a bundle that arrived and was not kept."""
        if self.store.unreadable:
            self.emit("audit.anchor_rejected", reason="store_truncated", lines=self.store.unreadable)

    def retry_forever(self, interval_seconds: float, stop: threading.Event | None = None) -> threading.Thread:
        """Start a daemon thread that flushes the outbox every ``interval_seconds``, bundles arriving or not."""
        stop = stop or threading.Event()

        def run():
            while not stop.wait(interval_seconds):
                try:
                    self.flush()
                except OSError as error:
                    print(f"anchor-receiver: outbox retry failed: {error}", file=sys.stderr, flush=True)

        thread = threading.Thread(target=run, name="anchor-outbox", daemon=True)
        thread.start()
        return thread


class _Bounded:
    """A reader that stops after ``size`` bytes of ``handle``."""

    def __init__(self, handle, size: int):
        self.handle = handle
        self.left = size

    def read(self, count: int = -1) -> bytes:
        if self.left <= 0:
            return b""
        block = self.handle.read(self.left if count < 0 else min(count, self.left))
        self.left -= len(block)
        return block


def make_server(app: Receiver, host: str, port: int) -> ThreadingHTTPServer:
    """An HTTP server for ``app``. Authentication is Caddy's; this serves whoever reaches it."""

    class Handler(BaseHTTPRequestHandler):
        timeout = SOCKET_TIMEOUT_SECONDS

        def _send(self, status: int, body: bytes = b"", content_type: str = "application/json") -> None:
            self.send_response(status)
            if body:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self):
            if self.path == "/anchors/heads":
                body = json.dumps({"format": BUNDLE_FORMAT, "shards": app.store.heads}).encode()
                self._send(200, body)
            elif self.path == "/anchors/export":
                self._send_export()
            else:
                self._send(404)

        def _send_export(self):
            """Stream the log as it stands now. The size is fixed first, so a bundle appended meanwhile is left
            for the next export, and thinning replaces the file without touching the one open here.
            """
            try:
                handle = app.store.path.open("rb")
            except FileNotFoundError:
                self._send(200, b"", "application/x-ndjson")
                return
            with handle:
                size = os.fstat(handle.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                shutil.copyfileobj(_Bounded(handle, size), self.wfile)

        def do_POST(self):
            if self.path != "/anchors":
                self._send(404)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0:
                app.emit("audit.anchor_rejected", reason="malformed")
                self._send(400)
                self.close_connection = True
                return
            if length > MAX_BODY_BYTES:
                app.emit("audit.anchor_rejected", reason="too_large")
                self._send(413)
                self.close_connection = True
                return
            try:
                app.receive(self.rfile.read(length))
            except TimeoutError:
                self.close_connection = True
                return
            except Rejected as rejected:
                app.emit("audit.anchor_rejected", reason=rejected.reason)
                self._send(403 if rejected.reason == "signature" else 400)
                return
            self._send(204)

        def _refuse(self):
            self._send(405)

        do_PUT = do_DELETE = do_PATCH = _refuse

        def log_message(self, format, *args):
            print(f"anchor-receiver: {self.command} {self.path} -> {args[1] if len(args) > 1 else '-'}", flush=True)

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    """Run the receiver from its environment."""
    public_key_text = os.environ.get("ANCHOR_PUBLIC_KEY", "").strip()
    if not public_key_text:
        sys.exit("anchor-receiver: ANCHOR_PUBLIC_KEY is not set; it is the public line manage.py anchor_keygen prints")
    app = Receiver(
        store=Store(
            os.environ.get("ANCHOR_DATA_DIR", "/data"), keep_days=int(os.environ.get("ANCHOR_KEEP_DAYS", "30"))
        ),
        public_key=load_public_key(public_key_text),
        emit=loki_emitter(os.environ.get("LOKI_PUSH_URL", "http://loki:3100/loki/api/v1/push")),
    )
    port = int(os.environ.get("ANCHOR_LISTEN_PORT", "8080"))
    print(f"anchor-receiver: listening on {port}, key {app.key_id}, {len(app.store.heads)} anchored shards", flush=True)
    app.report_damage()
    app.retry_forever(float(os.environ.get("ANCHOR_RETRY_SECONDS", "60")))
    make_server(app, "0.0.0.0", port).serve_forever()


if __name__ == "__main__":
    main()
