"""Chain-head anchoring: publishing the audit chain's heads to a receiver the application host cannot rewrite.

A hash chain pins backwards, so one published head fixes every row behind it. An attacker holding
``ACTIVITY_HASH_KEYS`` can rewrite rows and re-seal the chain so that ``verify_chain`` passes, but cannot withdraw a
head already published; the next comparison against it shows the rewrite. The cadence is the security parameter: it
is the window in which a rewrite goes uncontradicted.

Every run of ``publish_anchor`` asks the receiver for the heads it holds, builds a bundle carrying every chained
shard's newest ``(sequence_no, after_hash)`` together with the hash the chain holds now at each anchored point, logs
``audit.anchor_mismatch`` for any disagreement it can already see, signs the bundle with Ed25519 and posts it. The
receiver, ``examples/evidence-host/anchor-receiver/receiver.py``, makes the same comparison on its side and alarms
through the evidence host's own rules. The application keeps no anchoring state, so there is nothing local to edit.

What is anchored is ``after_hash``, which subject erasure leaves untouched, so erasing a person's data never trips an
anchor. Shards are named ``app_label.model`` rather than by content type id, which a database restored elsewhere need
not share.

The signing key is not an HMAC key of the chain: forging rows and forging anchors need two thefts. On one machine
host root holds both; what anchoring then guarantees is that published heads cannot be withdrawn, and a reporter
changed to lie is caught by ``verify_export`` run against the receiver's export from a clean environment.
"""

import base64
import hashlib
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Max, Q

from epicurrents.outbound import RefuseRedirects
from epicurrents.security_log import log_security_event

from .models import ObjectChangeLog

BUNDLE_FORMAT = 1
# The beat entry's name in CELERY_BEAT_SCHEDULE; its schedule is the interval the bundle publishes.
BEAT_ENTRY = "publish-chain-anchor"
DEFAULT_INTERVAL_SECONDS = 300
# The basic-auth user the evidence host's Caddy admits for writes, shared with the log shipper.
SHIPPER_USER = "shipper"
REQUEST_TIMEOUT_SECONDS = 15


class AnchorError(Exception):
    """A run that could not publish. ``reason`` is the token logged as ``audit.anchor_publish_failed``."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def key_id(public_key: Ed25519PublicKey) -> str:
    """Name a key by the first 16 hex digits of the SHA-256 of its raw bytes; the receiver names it alike."""
    return hashlib.sha256(public_key.public_bytes(Encoding.Raw, PublicFormat.Raw)).hexdigest()[:16]


def public_key_text(public_key: Ed25519PublicKey) -> str:
    """The public key as URL-safe base64, the form the receiver's ``ANCHOR_PUBLIC_KEY`` takes."""
    return _b64encode(public_key.public_bytes(Encoding.Raw, PublicFormat.Raw))


def load_public_key_text(text: str) -> Ed25519PublicKey:
    """Read a public key in the form ``public_key_text`` writes; raises ValueError for anything else."""
    return Ed25519PublicKey.from_public_bytes(_b64decode(text.strip()))


def load_signing_key_text(text: str) -> Ed25519PrivateKey:
    """Read a raw Ed25519 private key written as URL-safe base64, the form ``anchor_keygen`` prints."""
    try:
        return Ed25519PrivateKey.from_private_bytes(_b64decode(text.strip()))
    except ValueError:
        raise AnchorError("key_invalid") from None


def load_signing_key(path: str) -> Ed25519PrivateKey:
    """Read the signing key file; a missing or unreadable file is ``key_missing``."""
    try:
        with open(path, encoding="ascii") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        raise AnchorError("key_missing") from None
    return load_signing_key_text(text)


def _read_password(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            password = handle.read().strip()
    except (OSError, UnicodeDecodeError):
        raise AnchorError("credential_missing") from None
    if not password:
        raise AnchorError("credential_missing")
    return password


def chain_heads() -> dict[str, tuple[int, str]]:
    """Map every chained shard to its newest row's ``(sequence_no, after_hash)``.

    Rows outside the chain (``sequence_no`` NULL: v1/v2, or written with no HMAC key) form no shard. Two queries
    whatever the number of shards: the newest sequence number per content type, then those rows.
    """
    tops = (
        ObjectChangeLog.objects.filter(sequence_no__isnull=False)
        .values("content_type_id")
        .annotate(top=Max("sequence_no"))
        .values_list("content_type_id", "top")
    )
    match = Q()
    for content_type_id, top in tops:
        match |= Q(content_type_id=content_type_id, sequence_no=top)
    if not match:
        return {}
    rows = ObjectChangeLog.objects.filter(match).values_list(
        "content_type__app_label", "content_type__model", "sequence_no", "after_hash"
    )
    return {f"{app_label}.{model}": (sequence_no, after_hash) for app_label, model, sequence_no, after_hash in rows}


def hash_at(shard: str, sequence_no: int) -> str | None:
    """The ``after_hash`` the chain holds now at ``sequence_no`` in ``shard``, or None where it has no such row."""
    app_label, _, model = shard.partition(".")
    try:
        content_type = ContentType.objects.get_by_natural_key(app_label, model)
    except ContentType.DoesNotExist:
        return None
    return (
        ObjectChangeLog.objects.filter(content_type=content_type, sequence_no=sequence_no)
        .values_list("after_hash", flat=True)
        .first()
    )


def build_bundle(receiver_heads: dict, *, interval_seconds: int, now: datetime | None = None) -> dict:
    """Build the bundle for one run.

    ``receiver_heads`` maps a shard to the ``sequence_no`` and ``after_hash`` the receiver last anchored. Every
    chained shard goes in, unchanged ones included, so that an absent shard means a deleted one. A shard the
    receiver holds carries ``prior``: the hash the chain holds now at the anchored point, None if it no longer
    reaches it. A shard the chain no longer has is left out for the receiver to report.
    """
    shards = []
    for shard, (sequence_no, after_hash) in sorted(chain_heads().items()):
        anchored = receiver_heads.get(shard)
        prior = None
        if anchored is not None:
            anchored_no = anchored["sequence_no"]
            prior = {"sequence_no": anchored_no, "after_hash": hash_at(shard, anchored_no)}
        shards.append({"content_type": shard, "sequence_no": sequence_no, "after_hash": after_hash, "prior": prior})
    moment = now or datetime.now(UTC)
    return {
        "format": BUNDLE_FORMAT,
        "created_at": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval_seconds": interval_seconds,
        "shards": shards,
    }


def mismatches(receiver_heads: dict, bundle: dict) -> list[dict]:
    """What in ``bundle`` contradicts ``receiver_heads``, one entry per shard.

    The same comparison as ``compare`` in the receiver, kept twice because the receiver imports nothing from the
    platform; ``test_anchor_receiver.py`` holds the two to the same answers. Kinds: ``shard_missing``,
    ``chain_shortened``, ``history_rewritten`` and ``prior_unconfirmed``, described there.
    """
    found = []
    shards = {shard["content_type"]: shard for shard in bundle["shards"]}
    for content_type in sorted(receiver_heads):
        anchored = receiver_heads[content_type]
        anchored_no = anchored["sequence_no"]
        shard = shards.get(content_type)
        kind = None
        if shard is None:
            kind = "shard_missing"
        elif shard["sequence_no"] < anchored_no:
            kind = "chain_shortened"
        elif shard["prior"] is None or shard["prior"]["sequence_no"] != anchored_no:
            kind = "prior_unconfirmed"
        elif shard["prior"]["after_hash"] is None:
            kind = "chain_shortened"
        elif shard["prior"]["after_hash"] != anchored["after_hash"] or (
            shard["sequence_no"] == anchored_no and shard["after_hash"] != anchored["after_hash"]
        ):
            kind = "history_rewritten"
        if kind:
            found.append({"content_type": content_type, "anchored_sequence_no": anchored_no, "kind": kind})
    return found


def seal(bundle: dict, key: Ed25519PrivateKey) -> dict:
    """Sign the canonical JSON of ``bundle`` and wrap it in an envelope.

    The bundle travels as the exact string signed, so the receiver verifies the bytes it stores and no JSON
    canonicalisation has to agree across two codebases.
    """
    text = json.dumps(bundle, sort_keys=True, separators=(",", ":"))
    return {"bundle": text, "signature": _b64encode(key.sign(text.encode())), "key_id": key_id(key.public_key())}


def _request(method: str, url: str, *, password: str, body: dict | None = None):
    """One call to the receiver as the shipper, through ``ACTIVITY_ANCHOR_PROXY_URL`` when one is set.

    An empty proxy map is passed when none is, so a proxy variable in the worker's environment is not picked up.
    A redirect is an error: following it would hand the shipper's password to its target.
    """
    proxy = getattr(settings, "ACTIVITY_ANCHOR_PROXY_URL", "")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}), RefuseRedirects()
    )
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    token = base64.b64encode(f"{SHIPPER_USER}:{password}".encode()).decode()
    request.add_header("Authorization", f"Basic {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            payload = response.read()
    except urllib.error.HTTPError as error:
        # A 5xx is the evidence host failing, its proxy included; anything else is this host turned away.
        raise AnchorError("receiver_error" if error.code >= 500 else "refused") from None
    except (urllib.error.URLError, OSError):
        raise AnchorError("unreachable") from None
    if not payload:
        return None
    try:
        return json.loads(payload)
    except ValueError:
        raise AnchorError("bad_response") from None


def _receiver_heads(document) -> dict:
    shards = document.get("shards") if isinstance(document, dict) else None
    if not isinstance(shards, dict):
        raise AnchorError("bad_response")
    for head in shards.values():
        if not (isinstance(head, dict) and isinstance(head.get("sequence_no"), int) and "after_hash" in head):
            raise AnchorError("bad_response")
    return shards


def interval_seconds() -> int:
    """The beat interval of the anchoring task, published in each bundle so the receiver can derive its window."""
    schedule = settings.CELERY_BEAT_SCHEDULE.get(BEAT_ENTRY, {}).get("schedule", DEFAULT_INTERVAL_SECONDS)
    try:
        return int(getattr(schedule, "total_seconds", lambda: schedule)())
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_SECONDS


def publish_anchor() -> dict:
    """Publish one bundle to ``ACTIVITY_ANCHOR_URL``; log and return the outcome.

    A disagreement seen before sending is logged as ``audit.anchor_mismatch`` and the bundle still goes out, so the
    receiver records it too. Anything that stops the run is logged as ``audit.anchor_publish_failed`` with a reason
    and nothing else: no URL and no credential reach the security stream.
    """
    if not settings.ACTIVITY_ANCHOR_ENABLED:
        return {"published": False, "reason": "disabled"}
    try:
        url = settings.ACTIVITY_ANCHOR_URL.rstrip("/")
        if not url:
            raise AnchorError("url_missing")
        key = load_signing_key(settings.ACTIVITY_ANCHOR_KEY_FILE)
        password = _read_password(settings.ACTIVITY_ANCHOR_PASSWORD_FILE)
        receiver_heads = _receiver_heads(_request("GET", f"{url}/heads", password=password))
        bundle = build_bundle(receiver_heads, interval_seconds=interval_seconds())
        found = mismatches(receiver_heads, bundle)
        for entry in found:
            log_security_event("audit.anchor_mismatch", **entry, key_id=key_id(key.public_key()))
        _request("POST", url, password=password, body=seal(bundle, key))
    except AnchorError as error:
        log_security_event("audit.anchor_publish_failed", reason=error.reason)
        return {"published": False, "reason": error.reason}
    return {"published": True, "shards": len(bundle["shards"]), "mismatches": len(found)}


def verify_export(lines, *, public_key: Ed25519PublicKey | None = None) -> dict:
    """Check every head in a receiver export against the chain as it stands; log each disagreement.

    ``lines`` are the receiver's stored lines. With ``public_key``, a bundle whose signature does not verify is
    counted and skipped, since an anchor nobody can attribute proves nothing. Each distinct anchored
    ``(shard, sequence_no, after_hash)`` is checked once. A head whose row is gone is ``chain_shortened``; one whose
    row now holds another hash is ``history_rewritten``.
    """
    heads, bad_signatures, unreadable = set(), 0, 0
    for line in lines:
        if not line.strip():
            continue
        try:
            envelope = json.loads(line)["envelope"]
            text = envelope["bundle"]
            if public_key is not None:
                public_key.verify(_b64decode(envelope["signature"]), text.encode())
            bundle = json.loads(text)
            found_heads = {
                (shard["content_type"], shard["sequence_no"], shard["after_hash"]) for shard in bundle["shards"]
            }
        except InvalidSignature:
            bad_signatures += 1
            continue
        except (ValueError, KeyError, TypeError):
            unreadable += 1
            continue
        heads |= found_heads
    found = []
    for content_type, sequence_no, after_hash in sorted(heads):
        now_hash = hash_at(content_type, sequence_no)
        kind = "chain_shortened" if now_hash is None else "history_rewritten" if now_hash != after_hash else None
        if kind:
            entry = {"content_type": content_type, "anchored_sequence_no": sequence_no, "kind": kind}
            found.append(entry)
            log_security_event("audit.anchor_mismatch", **entry, source="export")
    return {"anchors": len(heads), "mismatches": found, "bad_signatures": bad_signatures, "unreadable": unreadable}
