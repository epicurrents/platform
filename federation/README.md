# federation

Inter-instance data sharing between Epicurrents installations. One instance can grant another instance read access to specific recordings (or any other object); the granting instance retains authority over what's shared and how. The mounting instance receives the data either via the standard HTTP download API or as ordinary local files through an optional FUSE virtual filesystem.

Two transport surfaces, one access model:

- **HTTP** — federated peers call the normal `/recordings/api/v1/{hash}` endpoint with `Authorization: FederatedBearer <jwt>` instead of a session cookie. The platform's permission layer treats them as another grant target.
- **FUSE** — local user runs `mount_federation_fs` to expose all remote recordings they have access to as files under a mountpoint. Each `read(path, size, offset)` is translated into an HTTP `Range:` request against the owning peer.

EDF/BDF content can be transformed on the wire by a configurable middleware pipeline — channel dropping, downsampling, header / annotation de-identification — without ever modifying the stored file. The same middleware classes serve both the HTTP API and the FUSE filesystem.

The wire contract itself — token claims, binding canonicalisation, the verification order, what the owning instance decides and records, and the protocol's security goals and open issues — is specified in [docs/federation-protocol.md](../docs/federation-protocol.md), written for a reviewer or a reimplementation. This README is the architecture and operator view of the same system.

## Identity and trust

Each instance has an Ed25519 key pair, stored in `FEDERATION_PUBLIC_KEY` / `FEDERATION_PRIVATE_KEY` env vars as URL-safe base64url strings (43 chars each, no padding — same format as VAPID). The public key is published at:

```
GET /.well-known/epicurrents-federation.json
→ {"federation_public_key": "<base64url>"}
```

Outbound HTTP requests carry a JWT signed with this instance's private key:

```
Authorization: FederatedBearer <jwt>
```

JWT claims (EdDSA-signed):

| Claim | Meaning |
|---|---|
| `iss` | Issuing instance URL (from `FEDERATION_INSTANCE_URL`). |
| `aud` | Intended recipient instance URL. |
| `sub` | Remote user identifier (string PK on the issuing instance). |
| `iat` / `exp` | Issued-at / expiry in Unix seconds, as JSON integers; a float, numeric string, boolean or non-finite value is refused. A token lives `DEFAULT_JWT_TTL` seconds (60), the same span a receiver accepts. |
| `jti` | Random UUID4 hex per token. Receiver uses it for replay detection (see below). Mandatory. |
| `htm` | HTTP method the token authorises, upper-case. |
| `htp` | Decoded request path the token authorises. |
| `bnd` | Digest over the remaining bound request context — today the `Range` header. |

Inbound requests are verified by fetching and caching the peer's public key from its well-known URL. The `exp` and `iat` checks tolerate `DEFAULT_JWT_LEEWAY` seconds (30) of clock skew between peers — without it, a brand-new token from a peer whose clock is one second ahead of this instance's would be rejected as already expired. Set leeway to 0 in tests for strict comparison; the production default is conservative enough to absorb normal NTP-managed skew while staying well below the typical 60 s TTL.

`iat` is the second axis of replay defense: `exp` bounds the validity window the issuer claims, `iat` bounds the window the verifier accepts. `DEFAULT_MAX_JWT_AGE` (60 s) caps how old an inbound token's `iat` can be — a token whose issuer chose a 1-hour TTL is rejected here even though its `exp` claims it should still be valid. Verifier-side bound, not issuer-side trust.

**Replay detection via `jti`.** Each outbound token carries a random `jti`; on receipt, the verifier checks Django's cache for that `jti`, accepts the token if absent, rejects it as a replay if present. A remembered `jti` is kept until the token itself would stop verifying — the earlier of `exp + leeway` and `iat + max_age + leeway` — plus `JTI_CACHE_MARGIN`. The lifetime is read from the token rather than counted from arrival: a receiver whose clock lags the sender's sees a fresh token before its own `iat`, and a lifetime counted from arrival would expire while that token still verifies. The check is atomic via `cache.add`, which works correctly across gunicorn workers when backed by Redis.

**A token without `jti` is refused.** This was once accepted with a `WARNING`, as backwards-compat for peers predating the claim. The window protected only pre-release installations — `create_jwt` has emitted `jti` since the initial release commit, so no token this codebase ever minted needed it — while leaving the *sender* to decide whether replay protection ran at all, which an attacker replaying a captured token would decide by stripping the claim.

## Request binding

A token authorises **one request**, not a peer-user pair for a window. `htm`, `htp` and `bnd` are covered by the signature and checked against the request actually received.

Without them a token is an interchangeable bearer credential: anyone who obtains one before it is spent can point it at a different operation on a different object — a full-file download in place of a metadata read — because nothing in the signature says what was asked for. Under TLS that needs an active adversary in the path, which is precisely the assumption the layering elsewhere in this app refuses to make: the network hardens the wire, it is never the authority.

`bnd` covers request context that is in neither the method nor the path but still changes what is served. Today that is the `Range` header, which decides *which bytes* a download returns. It is a digest rather than the values themselves so the claim set stays fixed-size as more context is bound.

Two things are deliberately **not** bound:

- **The absolute URI.** `aud` is already matched literally against the receiver's `FEDERATION_INSTANCE_URL`, so scheme and host are covered without asking the receiving side to reconstruct them from forwarded headers behind the proxy overlay — a reconstruction that fails opaquely (every federated request 401s) when the proxy configuration drifts.
- **The query string**, for the reason [DPoP](https://www.rfc-editor.org/rfc/rfc9449) omits it: intermediaries rewrite it. Anything in a query that changes what is served belongs in `bnd` instead.

`create_jwt` and `verify_jwt` both take the binding inputs as **required** keyword arguments, following `offload_file_response` in [epicurrents/offload.py](../epicurrents/offload.py): a new call site cannot acquire an unbound token by not thinking about it, because there is no default to fall back to.

**Mint one token per request.** A token is spent by its first use, so reusing one across two requests earns a 200 and then an opaque 401. On the outbound side [fuse_fs.py](fuse_fs.py) mints inside `_http_range`, the single place a federated byte request is issued, which makes the rule structural rather than something each caller must remember.

Mutual trust must be established before federation works in either direction:

1. Local superuser registers the remote peer via `POST /api/v1/federation/peers/` — this fetches the remote's public key automatically.
2. Local superuser sets `is_trusted=True` on the peer (the API creates rows with `is_trusted=False`; explicit promotion is required).
3. The remote instance must do the same for this one.

All federation crypto and inbound-auth parsing live in [auth.py](auth.py). `parse_federation_auth(request)` is the single entry point used by both the federation API ([federation/api/v1/ninja.py](api/v1/ninja.py)) and the recordings API ([recordings/api/v1/ninja.py](../recordings/api/v1/ninja.py)); hook here when adding new endpoints that accept federated peers.

**Startup consistency check.** `FederationConfig.ready()` runs `assert_local_keys_consistent()` ([auth.py](auth.py)) at app load — if `FEDERATION_PUBLIC_KEY` does not match the public key derived from `FEDERATION_PRIVATE_KEY`, the process refuses to start with `ImproperlyConfigured`. This catches half-completed key rotations (env edited, service not restarted, or the reverse) at the deploy that introduced them rather than at the next peer interaction. No-op when federation is not configured.

**Peer key change is logged.** `POST /peers/{id}/refresh-key/` writes a `WARNING` log line via `federation.api.v1.ninja` whenever the fetched key differs from the stored one, with both fingerprints truncated to 12 chars. Normal rotation produces one such line per peer refresh; an unexpected change is also how a MITM would manifest, so the audit value is preserved either way.

## Outbound URL safety (SSRF guard)

The only outbound HTTP call from the federation app is `fetch_peer_public_key` — used during peer registration and on every `POST /peers/{id}/refresh-key/`.  Without a guard, a compromised superuser could register a peer URL pointing at internal services (RDS, the cloud metadata endpoint at `169.254.169.254`, localhost on the web container, etc.) and use the well-known fetch to probe them.

`_check_url_is_safe` ([auth.py](auth.py)) resolves the URL's hostname via `socket.getaddrinfo` and rejects any non-globally-routable address before the urllib call.  Blocked categories: RFC 1918 private (10/8, 172.16/12, 192.168/16), loopback (127/8, ::1), link-local (169.254/16, fe80::/10), multicast, and reserved ranges.

**Override for dev.** Local-to-local federation testing (e.g. two Django dev instances on the same host) needs `http://localhost:...` to work.  Set `FEDERATION_ALLOW_PRIVATE_PEER_URLS=True` in `.env` to disable the guard.  **Never enable in production** — that re-opens the SSRF vector against a compromised superuser account.

**Carve-out for a private overlay.** A deployment whose peers are reachable only over a network it is itself on — a tailnet, a site-to-site VPN — is in a different position from a dev box: the addresses are not public, but they are also not arbitrary. `FEDERATION_ALLOWED_PEER_CIDRS` takes a comma-separated list of networks whose addresses the guard admits, leaving every other non-public address refused. `100.64.0.0/10,fd7a:115c:a1e0::/48` is the pair a Tailscale tailnet resolves into. Entries must be network addresses (`100.64.0.0/10`, not `100.64.0.1/10`), and a default route is refused outright — listing one disables the guard rather than narrowing it, which is what the boolean above is for. Malformed entries raise `ImproperlyConfigured` at the first peer fetch rather than silently admitting or refusing anything.

The two settings compose the way their names suggest: the boolean short-circuits the guard entirely and the CIDR list only widens what counts as acceptable. NAT64 translation prefixes are rejected under both, since a prefix that maps onto arbitrary IPv4 targets is never a network anyone owns.

One thing the name understates: `check_url_is_safe` is the shared entry point for outbound URLs anywhere in the platform, so a carve-out made for federation applies to every caller of it, not only to peer fetches.

**A URL two parsers can read differently is refused.** The guard reads the host with `urllib.parse`, and the client that connects reads it again; one with userinfo, a backslash, a space, a non-ASCII character or a percent-encoded host is refused before it is resolved. An internationalised host is given in its `xn--` form.

**Redirects are not followed.** The guard checks the address a peer was registered under, so a followed redirect would reach an address it never saw, with the `Authorization` token copied along. Every outbound request goes through `federation.auth.open_url`, which answers a 3xx as an error: registration and `federation_check_peer` report it, and a mount skips the peer. A peer behind a redirecting host is registered under the address it answers on. Use `open_url` for any new outbound call.

**Known limitation.** The guard does not defend against DNS rebinding (TOCTOU between the resolution here and the connection made by `federation.auth.open_url`, or by the push task). Closing that gap requires pinning the resolved IP for the urllib call, which is non-trivial — see [Future enhancements](#future-enhancements).

## Peer deletion

`DELETE /api/v1/federation/peers/{id}/` removes a peer and **cascades to every `AccessRight` row that targeted it** — there is no peer-less federation grant.  The cascade is the only sensible policy: orphaning the grants would violate the `CheckConstraint` on `AccessRight` (exactly one of `access_target` / `access_target_group` / `public_share_token` / `federated_peer` must be set), and forcing operators to revoke grants explicitly before deletion would make peer cleanup gratuitously fiddly for a common operation.

The audit trail of cascaded grants is preserved by the activity app: the `pre_delete` signal fires for cascaded objects too, so each removed `AccessRight` produces an `ObjectChangeLog` row with the deleting user, the timestamp, and the full `before_state`.  Reconstructing "who had access at time T" after a peer is gone is therefore an `ObjectChangeLog` query, not a `FederationAuditLog` one.

**Caveat:** the activity signal only fires within an API request context (`is_api_request_context()` check).  Deleting a peer via the Django admin or `shell` bypasses this — the cascade still happens but no `ObjectChangeLog` row is written.  Always use the API endpoint when audit retention matters.

## Rate limiting and quotas

The federated download paths (`download_recording`, `slice_recording`) enforce two per-peer limits to bound how much a single compromised peer can exfiltrate before anyone notices.  Local users and non-federation API consumers are unaffected — the limits only fire when the request is authenticated via a `FederatedBearer` JWT.

| Limit | Setting | Default | What it bounds |
|---|---|---|---|
| Daily byte budget | `FEDERATION_PEER_DAILY_BYTE_LIMIT` | 1 TiB | Total bytes served to one peer in a UTC day. Even at maximum throughput the peer cannot exceed this. |
| Per-minute download request rate | `FEDERATION_PEER_DOWNLOAD_RATE_LIMIT` | 60 / min | Burst protection on download paths — catches "1000 requests/minute" abuse patterns where each request is individually small. |
| Per-minute inbound check rate | `FEDERATION_PEER_INBOUND_RATE_LIMIT` | 600 / min | Throttles `inbound_check_object` to slow object-id enumeration. Distinct counter from the download rate so routine checks don't share state with the exfil bound. |

Set either setting to `0` to disable that limit.  Both default to values that an honest peer will not bump into during normal use; they exist to cap a compromised peer, not throttle the happy path.

**Charging model.** Both limits charge the *full file size* against the daily budget when a download is requested, even if the request is a partial Range or a time slice.  This is intentional: bounding by actual bytes served would let a peer fetch the whole file as 1000 small slices and bypass the daily budget entirely.  The bias is conservative in the direction of safety.

**Response code.** Limit exceeded → `429 Too Many Requests`.  The peer's federation client is expected to back off; the per-minute counter resets on minute boundaries (UTC) and the byte budget resets at the next UTC day boundary.

**Cache backend.** The limit counters use Django's cache, same as the replay-protection nonce cache (see "Identity and trust").  Production must use a process-shared backend (Redis); the included `production.py` does.  `LocMemCache` is fine for single-worker dev / test.

**Audit trail.** A request rejected by either limit is logged to `FederationAuditLog` with `status_code=429` and a `WARNING` line in `federation.limits`.  Operators investigating "why is peer X getting 429s" should look at that audit table first.

## Key rotation

Rotating this instance's signing key is a two-phase operation by default, using an *overlap window* that lets peers refresh their cache before this instance starts signing with the new key. The one-step rotation that was previously the only option is preserved as an emergency lever (`--apply`) but should not be the routine choice — it forces every peer offline until they refresh.

**Phase 1 — Announce.** Generate a new pair and write it to the `FEDERATION_*_KEY_NEXT` env vars. The current signing key is untouched. The well-known endpoint now publishes both keys; peers calling `POST /peers/{id}/refresh-key/` populate both `public_key` and `public_key_next` on their `FederatedPeer` row, so they can verify tokens signed with either.

```bash
scripts/manage.sh rotate_federation_keys --announce
# Recreate web to start publishing the NEXT key at /.well-known/; a restart keeps the old .env values.
# On production, set COMPOSE_FILE first (docs/operations.md, "Dev vs production compose").
docker compose up -d
# Ask each peer admin to refresh: POST /api/v1/federation/peers/{id}/refresh-key/
```

**Phase 2 — Promote.** Move the NEXT pair into the current slots and clear NEXT. Outbound signing switches to the new key when the containers are recreated; peers that refreshed during phase 1 verify successfully via their cached `public_key_next`. Peers that haven't refreshed will fail (and need to refresh, or the rotation isn't complete).

```bash
scripts/manage.sh rotate_federation_keys --promote
docker compose up -d
```

**Emergency one-step rotation.** Use this only when the current key is suspected to be compromised — the overlap flow is otherwise strictly better.

```bash
scripts/manage.sh rotate_federation_keys --apply  # immediate replace; expect a brief outage
```

Implementation details:

- The well-known endpoint emits `federation_public_key_next` only when set, so old peers (not aware of the overlap field) silently ignore it and continue to work via `federation_public_key`.
- `parse_federation_auth` tries `peer.public_key` first; if signature verification fails *and* `peer.public_key_next` is set, retries with that. Non-signature failures (expired, wrong audience, malformed) do not trigger the retry — those are not rotation symptoms and bypassing them would weaken the time / audience checks.
- The startup consistency check ([auth.py](auth.py)) also validates the NEXT pair when set: both halves must be present together, and the public half must derive from the private half. Half-completed NEXT configurations refuse to start with `ImproperlyConfigured`, matching the existing current-pair check.

## Models

### `FederatedPeer`

One row per remote instance this platform exchanges data with.

| Field | Notes |
|---|---|
| `url` | Canonical HTTPS base URL of the peer. Acts as the unique identity — same value used in `iss` / `aud` JWT claims. `unique=True`. |
| `display_name` | Optional human label for admin UIs. |
| `public_key` | Ed25519 public key as URL-safe base64url, fetched from the peer's well-known URL. |
| `public_key_fetched_at` | Last successful fetch time. |
| `is_trusted` | **Must be set to `True` by a superuser** before any inbound request from this peer is accepted. Auto-discovered peers start as `False`. |
| `added_by` | Superuser who registered the peer. `SET_NULL` on user delete. |

### `FederationAuditLog`

One row per inbound federation request that reached the access-decision stage — both successful accesses and access denials.  Answers the compliance question "which peer, acting on whose behalf, accessed which object on this instance when, with what outcome".

| Field | Notes |
|---|---|
| `peer` | FK to `FederatedPeer`, `SET_NULL` on peer deletion. |
| `peer_url` | Denormalised peer URL — survives peer deletion so the audit row remains attributable. |
| `remote_user_id` | JWT `sub` claim (the actual end user on the remote peer). Always populated for rows that reached the access decision. Distinct from `AccessRight.remote_user_id`, which may be `""` to denote a wildcard grant. |
| `action` | Endpoint name (e.g. `inbound_check_object`, `download_recording`). |
| `target_content_type` / `target_object_id` | Generic FK to the resource accessed. `target` resolves the model instance via Django's `GenericForeignKey`. May be unset for `list_recordings` (summary row) or for probes of non-existent objects (where the path params are preserved instead — see "indistinguishability" below). |
| `status_code` | HTTP status returned to the peer. |
| `created_at` | `auto_now_add`, indexed for time-based queries. |

**Operational policy** (enforced by convention, not by DB constraints):

- **Append-only.** Application code never updates or deletes rows. The retention pruning job is the only intentional deletion path. The table is kept out of the activity change log (`EXCLUDED_LABELS` in [activity/signals.py](../activity/signals.py)), and a rollback guard refuses every rollback of a copy written before that (3a-04).
- **Retention.** The deployment's regulatory minimum — for HIPAA-style deployments, at least 6 years. Lower thresholds are configuration choices, not code choices. `prune_federation_audit_log` also scrubs `peer_url`, `remote_user_id` and `target_object_id` from the change-log copies older than the window, tombstoned and sealed with `scrub_rows` under the reason `federation_audit_retention`, so the prune stays the storage limit for `remote_user_id` on rows tracked before the exclusion. The scrub needs no operator step: the first run after upgrading reaches every old copy.

A peer's `public_key`, `public_key_next` and `is_trusted` are not changed by rollback; the key fetch and the superuser's trust step set them.
- **Export.** Until a dedicated management command lands (see [Future enhancements](#future-enhancements)), query via the Django shell or admin.

**Scope choices worth knowing:**

- **Auth failures are *not* audited here.** Bad-token / untrusted-peer attempts surface in Django's `WARNING` log via `federation.api.v1.ninja` and `recordings.api.v1.ninja`. The compliance question is "what did authenticated peers access", and the audit log is scoped to that.
- **`list_recordings` writes one summary row per call, not one per recording listed.** This keeps the audit table compact on routine listings; reconstructing the exact recording set listed at a given moment is possible by querying the `AccessRight` table at that timestamp.
- **Indistinguishability invariant for `inbound_check_object` is preserved at the response layer, not the audit layer.** The peer-facing 404 is identical regardless of whether the object was missing or the grant was absent — but the audit row records the actual outcome with the resolved target (when one existed) or the path-param identifier (when the probe was for a non-existent object). Forensics can therefore distinguish "peer probing IDs" from "peer keeps hitting revoked grants" even though the peer cannot.

The audit-log helper `log_federation_access` ([federation/audit.py](audit.py)) is the single write path; call sites in [federation/api/v1/ninja.py](api/v1/ninja.py) and [recordings/api/v1/ninja.py](../recordings/api/v1/ninja.py) invoke it after the access decision.

### Federation grants

Federation grants are not a separate model — they're rows in the core `AccessRight` table ([epicurrents/models.py](../epicurrents/models.py)) with `federated_peer` set instead of `access_target` / `access_target_group` / `public_share_token`. The four-target `CheckConstraint` on `AccessRight` enforces that exactly one target is set per row.

| Field | Federation-grant meaning |
|---|---|
| `federated_peer` | The peer this grant applies to. |
| `remote_user_id` | The remote user (their PK on the peer) this grant is for. **Empty string is a wildcard** — grants apply to any authenticated user from that peer. |
| `can_read` / `can_write` / `can_share` / `can_annotate` | Read only. No federated route honours write, share or annotate, and a row holding one would go live the day a route did, so the grant surfaces refuse all three (400). |
| `apply_middleware` | When `True`, served EDF/BDF content passes through the configured middleware pipeline before transmission. |
| `include_media` | The giver's acknowledgement that media files reach the peer unchanged, since no pass applies to them. A direct grant on a media file requires it, and a grant on a dataset conveys its media members only with it; where several dataset grants reach the peer, the one that wins by the usual ranking (exact user, then de-identifying) decides, and among equals the one without the flag. A proxy or subclass of a registered media model needs it too. Local rows ignore it. |
| `expires_at` | Optional, same as regular grants. |

**A federated grant is capped like a local one.** [`services.create_grant`](services.py) resolves the giver's `conferrable_rights` and asks `confer_refusal` from [epicurrents/granting.py](../epicurrents/granting.py), the same core the dataset and DICOM grant routes use: a delegate who reads de-identified cannot give a peer raw bytes, and no grant outlives the rows it rests on. A registered share guard refuses the grant (409), a peer that is not trusted gets none (409), and an object the giver may not share answers the same 404 as a missing one. Bringing an expiry forward is always allowed, so a giver can shorten an over-cap grant from before the cap; extending one shares the object again and is held to what creation asks (a trusted peer, no share guard, the cap), so a delegate whose right was revoked or has run out cannot keep extending what they gave. A delegated grant does not lapse with its giver's right as a dataset membership does: the object's author revokes it, and `manage.py overcap_grants` lists the ones whose giver may no longer share.


**Container grants cross too.** A `can_read` grant on a Dataset reaches every member the dataset holds whose adder may still share it, for the peer it names (media members only with `include_media`) — the federated counterpart of local dataset inheritance, registered by library through `register_federated_read_extension`. Direct rows still win: a per-object grant on a recording carries its own terms, and only a miss falls through to the dataset. Placement within the dataset is not carried; the peer sees a flat list.

Before that registration existed the federated resolver read direct rows only, so a dataset grant was created, reported, and conveyed nothing — an empty listing for the peer and a refusal per object. Datasets being the platform's only sharing unit, that was the whole container-sharing surface.
## API

Mounted at `/api/v1/federation/`. Full request/response detail in [api/v1/ninja.py](api/v1/ninja.py).

### Peer management (superuser only)

| Method | Path | Notes |
|---|---|---|
| `GET` | `/peers/` | List all known peers. |
| `POST` | `/peers/` | Register a peer. Fetches the public key from the peer's well-known URL automatically. Creates the row with `is_trusted=False`. |
| `GET` | `/peers/{id}/` | Detail. |
| `PATCH` | `/peers/{id}/` | Update `display_name` / `is_trusted`. **Trusting a peer is a superuser action that must be done explicitly.** |
| `DELETE` | `/peers/{id}/` | Remove. Cascades to all grants targeting this peer. |
| `POST` | `/peers/{id}/refresh-key/` | Re-fetch the peer's public key. Use after the peer rotates keys. |

### Grants (any authenticated user)

Symmetric to local grants — the caller must hold `can_share=True` on the target object, or be its author, or be a superuser, and a delegate confers no more than they hold (see Federation grants under [Models](#models)).

| Method | Path | Notes |
|---|---|---|
| `GET` | `/grants/` | List federation grants the caller has issued, and those on objects the caller authored. |
| `POST` | `/grants/` | Create a read grant for a trusted peer. Payload: `federated_peer_id`, `content_type_id`, `object_id`, `remote_user_id` (empty for wildcard), `apply_middleware` (default `true`), `include_media`, optional `expires_at`, and optionally the giver's contextual assessment as `assessment_reference` + `assessment_date` (both or neither). Returns 409 when a grant for the same `(peer, remote_user_id)` already exists on the object — revoke it first. |
| `PATCH` | `/grants/{id}/` | Update the grant's expiry, its assessment, or both. `expires_at` replaces the expiry with the value sent, or `null` for non-expiring, and is applied only when sent; an empty body is a 400, so no grant loses its expiry by omission. A value without a time zone is read in the server's. Extending a grant on an object in the trash is a 404, as creating one is; shortening it is not. `assessment_reference` + `assessment_date` are applied only when sent, so a body carrying just the pair leaves the expiry alone. The original `access_giver`, the object's author or a superuser; a delegate's renewal is capped as a new grant is. Responses carry the pair, `null` when none is recorded. |
| `DELETE` | `/grants/{id}/` | Revoke. The original `access_giver`, the object's author or a superuser. |

The peer and grant endpoints share their implementation with the [management commands](#management-commands) through [`services.py`](services.py) — one copy of the SSRF guard, the trust gate, the object-level share check, and the audited writes. The endpoints keep the request-layer concerns (session-CSRF, superuser gating); the services carry the domain logic.

### Inbound (called by remote instances)

| Method | Path | Notes |
|---|---|---|
| `GET` | `/inbound/objects/{ct_id}/{object_id}/` | Check whether the calling peer's user may read the specified object. Authenticated via `FederatedBearer` JWT. Used by the remote instance when one of its local users requests an object that lives here. |

This endpoint is model-agnostic — it resolves the target via `ContentType.model_class().objects.filter(pk=…)`, so any model that participates in the `AccessRight` GenericFK surface is reachable. Access is decided by `get_federated_read_access_result`, the resolver the serving endpoints use, so the probe and the download agree about a trashed recording and about one the peer reaches only through a shared dataset. `Recording` and [`media.MediaFile`](../media/README.md) both qualify; new federatable models slot in by declaring the same reverse `GenericRelation` for `AccessRight`.

In addition to the dedicated check endpoint, the recordings API (`/recordings/api/v1/{hash}` and `/{hash}/detail`) and the media API ([`/media/api/v1/{hash}` and `/{hash}/file`](../media/README.md#read-auth--three-modes)) accept `FederatedBearer` JWT directly on their read paths. The two surfaces serve different purposes — the inbound check is the "may I" probe a peer's frontend uses before requesting bytes; the per-resource endpoints serve those bytes once the probe has cleared.

The well-known endpoint is mounted separately at `/.well-known/epicurrents-federation.json` (not under `/api/v1/`) so it follows the RFC 8615 convention. Returns `404` if `FEDERATION_PUBLIC_KEY` is unset.

## Middleware pipeline

EDF/BDF content can be transformed on the wire by a `MiddlewarePipeline` (a list of middleware instances) before being served. The same pipeline machinery serves both the HTTP API and the FUSE filesystem, scoped by the `targets` attribute on each middleware.

### Three middleware ABCs

| Class | Constraint | Use for |
|---|---|---|
| `EDFHeaderMiddleware` | Output header length **must equal** input header length (isometric). | Field rewrites in the fixed EDF header (patient ID, recording ID, etc.). |
| `EDFSignalMiddleware` | Transforms header and each data record independently. `output_record_size` must equal the byte length of `transform_record`'s output. `size_invariant=True` opts out of size bookkeeping when bytes per record don't change. | Per-record transforms — channel dropping, downsampling, annotation TAL stripping. Range-aware: only the overlapping records are read for any HTTP range request. |
| `EDFFullFileMiddleware` | May return header and signal bytes of arbitrary lengths. Must implement `compute_output_size` for FUSE `stat()`. | Anything that needs the whole file as one unit. Buffers the entire transformed file in memory once accessed — use sparingly. |

Execution order in a pipeline: all `EDFHeaderMiddleware` first, then `EDFSignalMiddleware`, then `EDFFullFileMiddleware` (each group in list order).

### Scope targeting

Each middleware sets `targets` to control where it applies:

```python
targets = frozenset({"fuse"})  # FUSE only
targets = frozenset({"api"})  # HTTP download only
targets = frozenset({"fuse", "api"})  # both (default)
```

The pipeline filters by scope when servicing a request — same middleware list, two viewpoints.

### Built-in middleware

| Class | Type | Effect |
|---|---|---|
| `DeidentifyEDFHeader` | Header | Removes patient and recording identifiers from the fixed header, and applies the ingest channel-block de-identification (canonical / `MISC_<n>` labels, blanked transducers, reconstructed prefiltering) as defense in depth — a no-op for files this platform ingested, since the stored bytes already carry both transforms and the channel pass reads its own output back as itself (pinned by `test_stored_header_reads_back_byte_identical` in [recordings/tests/test_channel_deidentification.py](../recordings/tests/test_channel_deidentification.py)). |
| `DropChannelsMiddleware` | Signal | Removes the named channels from every data record, rewrites the header. |
| `DropAnnotationChannelsMiddleware` | Signal | Variant of `DropChannelsMiddleware` targeting EDF+/BDF+ annotation channels only. |
| `DownsampleMiddleware` | Signal | Integer-factor decimation of the named channels. Updates `samples_per_record` in the header. |
| `StripAnnotationTextMiddleware` | Signal (`size_invariant=True`) | Replaces annotation TAL text with the mandatory timekeeping records only. Each record stays the same byte length so the pipeline is size-preserving. |

### Pipeline size properties

| Property | Meaning |
|---|---|
| `is_empty` | No middleware in the list. |
| `is_isometric` | Only `EDFHeaderMiddleware` entries — no record transforms, total file size unchanged. FUSE can stream signal bytes directly without buffering. |
| `is_size_preserving` | Total output size equals input size. Includes isometric pipelines *and* signal pipelines whose every `EDFSignalMiddleware` has `size_invariant=True`. Use for `download_size` calculation. |
| `has_signal_middleware` | At least one `EDFSignalMiddleware` is present. Affects serving strategy selection. |

### `SignalPipelineContext`

Precomputed layout returned by `MiddlewarePipeline.build_signal_context(raw_header, n_records)`. Holds the transformed header, input/output record sizes, total record count, and output file size — everything needed to serve arbitrary byte ranges without buffering the file. Cached per-recording in FUSE (`FederationOperations._signal_contexts`) so range requests don't recompute the layout.

`build_signal_context_from_infos(signal_infos, bps, n_records, header_size, raw_header=None)` is the alternate constructor: builds the context from structured signal metadata (DB rows or catalogue dicts) without parsing raw EDF bytes. Each signal info element must expose `label`, `sample_count`, `is_annotation_channel` (duck-typed; both `recordings.models.SignalInfo` rows and the `_SignalInfoLike` NamedTuple satisfy the interface). `raw_header=None` produces a context suitable for size computation only — the header bytes can be fetched lazily when actually needed.

Each `EDFSignalMiddleware` must implement `transform_signal_infos(signal_infos) -> list` (default: identity) so the pipeline can propagate channel-layout changes through structured metadata without bytes.

## Serving pipelines

### Server-side (HTTP API)

The recordings download endpoint always applies `_build_serve_pipeline(recording)` from [recordings/api/v1/ninja.py](../recordings/api/v1/ninja.py), which is hardcoded to:

```python
MiddlewarePipeline(
    [
        DeidentifyEDFHeader(modality=recording.modality, keep_reference=...),
        StripAnnotationTextMiddleware(),
    ]
).for_scope("api")
```

The modality is what a stored stereo-EEG contact is read back under; without it the contacts would be renamed `MISC_<n>` on the way out. The FUSE default constructs the pass without one, and reads none.

This pipeline runs for any caller other than the recording author or a superuser, provided the matching `AccessRight` has `apply_middleware=True`. See [recordings/README.md](../recordings/README.md#serving-and-the-middleware-pipeline).

### Mounting-side (FUSE) — Layer 2

The FUSE mount can additionally apply its own pipeline for analysis convenience — drop irrelevant channels, downsample, etc. This is **purely local post-processing**; it carries no privacy guarantee because the mounting instance controls it. Privacy is enforced upstream by the serving instance's `apply_middleware` setting.

Mount-time pipeline configuration is currently programmatic (pass a `MiddlewarePipeline` to `FederationOperations`); the management command exposes only the unmodified default of an empty pipeline. Extending the command to accept a pipeline spec is on the roadmap.

## Federated FUSE filesystem

`federation/fuse_fs.py` implements a `fusepy` `Operations` subclass (`FederationOperations`) that exposes federated recordings as a read-only directory tree.

Layout:

```
<mountpoint>/
    <peer-slug>/          one directory per trusted peer
        <filename>        one file per accessible recording
```

`peer-slug` is the peer URL with non-alphanumeric characters replaced by underscores (`https://neuro.example.com` → `neuro.example.com`).

Lifecycle:

1. `load_catalogue()` runs once at mount time. For each trusted peer it issues `GET /recordings/api/v1/?status=ready` (authenticated with a fresh JWT), receives the recording list including the `signals` array, and builds an in-memory catalogue. For EDF recordings under a signal pipeline it also constructs the `SignalPipelineContext` from the catalogue data — zero extra network requests.
2. `getattr(path)` / `readdir(path)` are served from the in-memory catalogue. `st_size` reflects the post-pipeline byte count.
3. `read(path, size, offset)` maps the output byte range to overlapping input records, issues a single HTTP range request to fetch those records, and (if a local pipeline is active) transforms them before returning.

Non-EDF files are proxied verbatim. EDF/BDF content goes through the layered pipeline described above.

### Running it

```bash
docker compose run --rm \
    --cap-add SYS_ADMIN \
    --device /dev/fuse \
    web python manage.py mount_federation_fs /mnt/epicurrents-fed --user-id 1 --foreground
```

Requirements: `fusepy` (in [requirements.txt](../requirements.txt)) plus `libfuse2` (in the [Dockerfile](../Dockerfile)). The `SYS_ADMIN` capability and `/dev/fuse` device are mandatory for FUSE inside a container.

Flags: `--foreground` keeps the process in the foreground (default: daemonize); `--debug` enables FUSE kernel-level logging; `--no-threads` runs single-threaded.

## Management commands

| Command | Purpose |
|---|---|
| `mount_federation_fs <mountpoint> --user-id <id>` | Mount the federated FUSE filesystem. See above. |
| `rotate_federation_keys [--announce \| --apply \| --promote] [--env PATH]` | Generate a new Ed25519 keypair and update `.env`. Prefer `--announce` followed by `--promote` for the two-phase [overlap rotation](#key-rotation); use `--apply` only for emergency one-step replacement. Bare invocation prints to stdout for review without touching anything. |

The peer and grant operators below are CLI equivalents of the [API](#api), sharing [`services.py`](services.py). They are the operator surface for tailnet setup (register / trust / grant while SSH'd into the instance); each write opens an audited `COMMAND`-interface scope. `--peer` accepts a numeric id or the peer URL.

| Command | Purpose |
|---|---|
| `federation_add_peer --url <url> [--display-name] [--user]` | Register a peer, fetch its key (untrusted), and print the SHA-256 key fingerprint for out-of-band verification. |
| `federation_trust_peer --peer <ref> [--fingerprint <fp>] [--untrust]` | Set the trust flag. With `--fingerprint`, the flip fails unless the stored key matches — turning the documented TOFU check into an enforced one. |
| `federation_refresh_peer_key --peer <ref>` | Re-fetch the peer's key after a rotation; warns on an unexpected change. |
| `federation_list_peers` | List peers with trust state and key fingerprints. |
| `federation_grant --peer <ref> --giver <user> (--recording <hash> \| --content-type <app.model> --object-id <id>) [--remote-user] [--no-apply-middleware] [--include-media] [--expires <iso>]` | Grant a peer (optionally a specific remote user) read access to an object, capped by what `--giver` holds on it, as through the API. `--recording` takes the 32-character hash a recording's URL carries, or its full `content_hash`. |
| `federation_renew_grant --grant-id <id> (--expires <iso> \| --no-expiry) [--actor]` | Set or clear a grant's expiry — the CLI side of `PATCH /grants/{id}/`. |
| `federation_assess_grant --grant-id <id> (--reference <ref> --date <YYYY-MM-DD> \| --clear) [--actor]` | Record, update or clear the giver's contextual assessment on a grant — the other half of `PATCH /grants/{id}/`. `federation_grant` takes the same pair as `--assessment-reference` / `--assessment-date` at creation. |
| `federation_revoke_grant --grant-id <id> [--actor]` | Revoke a grant. |
| `federation_list_grants [--giver <user>]` | List federation grants (peer, remote user, target, permissions, expiry). |
| `federation_check_peer (--peer <ref> \| --url <url>) [--no-probe]` | Diagnose the peer handshake: reachability, TLS, and key (Level 1), then a signed round-trip to the peer's inbound endpoint that distinguishes "peer trusts us" (404) from "peer rejects us" (401) (Level 2). The single best command for debugging an opaque federation 401. |

`init_env` ([../epicurrents/management/commands/init_env.py](../epicurrents/management/commands/init_env.py)) generates the initial keypair on first deployment, so manual rotation is only needed for key compromise or scheduled rotation.

## Settings consumed

| Variable | Default | Purpose |
|---|---|---|
| `FEDERATION_PUBLIC_KEY` | `""` | Ed25519 public key, URL-safe base64url. Published at the well-known URL. |
| `FEDERATION_PRIVATE_KEY` | `""` | Ed25519 private key, URL-safe base64url. Never expose. |
| `FEDERATION_PUBLIC_KEY_NEXT` | `""` | Announced next public key during a [rotation overlap](#key-rotation). Empty when no rotation is in progress. |
| `FEDERATION_PRIVATE_KEY_NEXT` | `""` | Private key corresponding to `FEDERATION_PUBLIC_KEY_NEXT`. Must be set together with the public half. |
| `FEDERATION_INSTANCE_URL` | `""` | Canonical HTTPS base URL of this instance. Used as the JWT `iss` claim and must match the value remote instances have registered for this peer. No trailing slash. |
| `FEDERATION_KEY_FETCH_TIMEOUT` | `10` | Seconds to wait when fetching a peer's public key from its well-known URL. |
| `FEDERATION_PEER_DAILY_BYTE_LIMIT` | `1099511627776` (1 TiB) | Maximum bytes served per peer per UTC day. Set to `0` to disable. See [Rate limiting and quotas](#rate-limiting-and-quotas). |
| `FEDERATION_PEER_DOWNLOAD_RATE_LIMIT` | `60` | Maximum federated download requests per peer per minute. Set to `0` to disable. |
| `FEDERATION_PEER_INBOUND_RATE_LIMIT` | `600` | Maximum `inbound_check_object` requests per peer per minute. Set to `0` to disable. |
| `FEDERATION_ALLOW_PRIVATE_PEER_URLS` | `False` | Dev-only escape hatch — when `True`, the SSRF guard does not reject peer URLs resolving to private IPs. **Never enable in production.** |
| `FEDERATION_ALLOWED_PEER_CIDRS` | `""` | Comma-separated networks the SSRF guard admits despite not being globally routable — the carve-out a deployment federating over a tailnet or VPN uses instead of the boolean above. See [Outbound URL safety](#outbound-url-safety-ssrf-guard). |

Leave all three of `FEDERATION_PUBLIC_KEY`, `FEDERATION_PRIVATE_KEY`, `FEDERATION_INSTANCE_URL` blank to disable federation entirely. The well-known endpoint returns `404` in that case.

## Project plugin extension points

| Hook | How |
|---|---|
| Custom EDF middleware | Subclass `EDFHeaderMiddleware` / `EDFSignalMiddleware` / `EDFFullFileMiddleware` from this module. Implement the required methods and set `targets` to the scopes it should run in. |
| Add middleware to the server-side serve pipeline | Currently the serve pipeline is hardcoded in `_build_serve_pipeline()` in [recordings/api/v1/ninja.py](../recordings/api/v1/ninja.py). Extending it to read from a settings hook is on the roadmap; today, override the function in a fork. |
| Add middleware to the FUSE mount pipeline | Pass a `MiddlewarePipeline` instance to `FederationOperations(pipeline=...)`. The management command doesn't expose this yet — a project plugin can subclass the command and wire it through. |

## Tests

```bash
pytest federation/tests/
# Excludes the FUSE test by default — it needs libfuse2 in the env.
pytest federation/tests/ --ignore=federation/tests/test_fuse_fs.py
```

The default platform CI run excludes `federation/tests/test_fuse_fs.py` because libfuse2 isn't available in every CI environment. Add it back in environments where it is.

## A design rule that should not be relaxed

**Do not add federated group targets** — i.e. don't add an `access_target_group`-style field that points to a group on a remote instance. Federation grants stay scoped to a specific peer + (optional) specific remote user. Granting "to a group on the remote side" would delegate the access decision to a group administrator on that remote installation, who is outside your trust boundary; by the design of this system, only the local data owner decides who gets access to local data. If you need to share with many users on a remote instance, use the wildcard `remote_user_id=""` form, which is a deliberate, visible "any authenticated user from that peer".

## Gotchas

- **Request binding and `jti` are both mandatory, so upgrading is a coordinated operation.** A peer running a release older than the one that introduced [request binding](#request-binding) is refused with a message naming the cause. Upgrade both sides; there is no compatibility flag, deliberately — opening a second grace window while closing the first one would have repeated the mistake. The break is one-directional: an upgraded instance still reaches an older peer, because the added claims are ignored by a release that does not check them, but it refuses inbound requests from one. So an instance that upgrades first keeps pulling and stops serving, which is the shape to expect while the other side catches up.
- **`is_trusted=False` until promoted.** The `POST /peers/` endpoint creates rows with `is_trusted=False`. Inbound requests from a peer are rejected until a superuser flips the flag. This is the trust gate — registering a peer is not the same as trusting it.
- **`apply_middleware` reaches annotation rows too, not only bytes.** A peer reading under a de-identifying grant receives each event's timing without its name or value, from the recordings time-slice endpoint as from anywhere else — the rows carry the same text the pipeline strips out of the signal file. [annotations/redaction.py](../annotations/redaction.py) decides; AGENTS.md → *Annotation text follows `apply_middleware`* is the rule.
- **`apply_middleware` is the privacy switch, not the pipeline definition.** A federation grant with `apply_middleware=True` makes the server run its configured pipeline. The grant doesn't pick which middleware runs — that's the server's `_build_serve_pipeline()` config. Different recipients of the same recording get the same de-identification, by design.
- **FUSE serving strategy depends on pipeline shape.** Header-only pipelines stream signal bytes raw and substitute the new header per-read. Signal pipelines map output ranges back to input records and fetch only those. Full-file pipelines buffer the entire transformed file on first access. Choose the right middleware type for the transform you need; misclassifying as `EDFFullFileMiddleware` when an `EDFSignalMiddleware` would work explodes memory usage on large recordings.
- **Layer 2 (FUSE-side pipeline) carries no privacy guarantee.** It runs on the mounting instance, which is the recipient of already-served bytes. Any privacy decision belongs in Layer 1 (server-side `apply_middleware`). Use Layer 2 for analysis convenience, not security.
- **Key rotation is a two-step operation.** `rotate_federation_keys --apply` rewrites this instance's `.env`. Until each remote instance refreshes its cached copy of this peer's public key (via the remote's `POST /peers/{id}/refresh-key/`), tokens this instance issues will be rejected. Plan rotations during low-traffic windows or warn peers in advance.
- **TOFU at peer registration — verify the fingerprint out-of-band before trusting.** `POST /peers/` auto-fetches the public key from the peer's well-known URL and stores it with `is_trusted=False`. Before flipping `is_trusted=True`, ask the peer admin out-of-band (phone, IRL, signed email) for the fingerprint of their public key and compare. The auto-fetch is convenient but it's first-use trust — anyone in the network path could have answered with a key of their choice. The trust gate is the explicit `is_trusted=True` flip, not the registration.
- **No in-flight JWT revocation.** Standard JWT trade-off: once a token is issued, it's valid until `exp`. There is no way to revoke a single in-flight token. The 60-second lifetime (`DEFAULT_JWT_TTL` in [auth.py](auth.py), the same value a receiver accepts as the maximum age) is what bounds the damage window if a private key is compromised. If you suspect compromise, rotate (`rotate_federation_keys --apply`) and accept the few seconds of grace where in-flight tokens still verify.
- **JWT `aud` is matched literally; `iss` is normalised.** The `aud` claim must match the receiving instance's `FEDERATION_INSTANCE_URL` exactly (including scheme, host, no trailing slash). The `iss` claim is normalised with `.strip().rstrip("/")` before peer lookup, so trailing-slash variants on the sending peer's `FEDERATION_INSTANCE_URL` resolve to the right DB row. Mis-configured `FEDERATION_INSTANCE_URL` on the receiving side produces opaque 401s.
- **`fetch_peer_public_key` rejects URLs that resolve to private IPs.** A peer registered with a `localhost` or `10.x.y.z` URL fails with "non-public address ... refusing to fetch". Set `FEDERATION_ALLOW_PRIVATE_PEER_URLS=True` in dev environments that need it; never in production. See [Outbound URL safety](#outbound-url-safety-ssrf-guard).
- **Federated downloads charge the full file size against `FEDERATION_PEER_DAILY_BYTE_LIMIT`, even for Range / slice requests.** A peer issuing many small slices does not bypass the budget. Disable per-setting with `0` if your deployment has different exfil-defense controls. See [Rate limiting and quotas](#rate-limiting-and-quotas).
- **`peer.delete()` CASCADEs to every federation grant for that peer.** Audit trail is captured by the activity app when the deletion goes through the API (`pre_delete` signal logs each cascaded `AccessRight`). Shell / admin deletions skip the audit hook. See [Peer deletion](#peer-deletion).
- **Replay protection requires a cross-process cache in production.** The `jti` nonce check uses Django's default cache. `LocMemCache` (dev/test) is per-process, so a multi-worker production deployment would only protect replays within one worker. Production settings (`epicurrents/settings/production.py`) configure `RedisCache` on Redis DB 2 by default; if you customise the cache backend, ensure it is process-shared (Redis, Memcached) or replay protection silently degrades.
- **`/inbound/objects/{ct_id}/{object_id}/` returns 404 for both "missing" and "unauthorized".** A remote peer must not be able to probe object IDs to learn which ones exist on this instance. The endpoint deliberately collapses missing-object, missing-content-type, and no-grant outcomes into the same `404 "Object not found or access denied"` response. Auth failures (bad token, untrusted peer) keep their distinct 401 — those signal peer-side credential problems, not object-existence questions. If a peer reports 404 on something they believe they have a grant for, check the grant via `/api/v1/federation/grants/` on this instance rather than assuming the object is gone.
- **FUSE catalogue is loaded once at mount time.** `mount_federation_fs` calls `load_catalogue()` at startup and serves all subsequent `getattr` / `readdir` calls from that in-memory snapshot. Recordings added, removed, or re-trusted on the peer after mount are invisible until remount. Long-running mounts should be remounted periodically; a `refresh-catalogue` IOCTL or scheduled reload would help but is not implemented.

## Future enhancements

These items were intentionally scoped out of the federation hardening initiative and are tracked here so they don't get lost — each is a hardening improvement, not a blocker for production deployment.

- **CSV export of `FederationAuditLog`.** A management command for SAR / breach response — `export_federation_audit --since <ts> --until <ts> --peer <id>` writing a flat CSV. Until it lands, query via the Django shell. Referenced from [`FederationAuditLog`](#federationauditlog) and from [docs/operations.md](../docs/operations.md#query-the-federation-audit-log).
- **Automate the announce → promote handoff in `rotate_federation_keys`.** Today the operator runs `--announce`, waits an arbitrary period, then runs `--promote`. Detecting "all peers have refreshed" automatically would let the command self-pace — e.g. by polling each peer's `/.well-known/` for the new key, or by surfacing a per-peer "has refreshed since announce" flag via a status endpoint. Referenced from [Key rotation](#key-rotation).
- **True concurrent-connection limit on download paths.** The current per-peer download limits (daily byte budget + per-minute request rate) bound total exfil regardless of concurrency. A separate concurrent-connections cap would slow sustained bulk pulls more aggressively, but requires reliable stream-cleanup handling in WSGI (decrement the counter on response completion / abort). The byte budget alone is sufficient for the stated threat model; this is defense-in-depth. Referenced from [Rate limiting and quotas](#rate-limiting-and-quotas).
- **DNS rebinding defense for `fetch_peer_public_key`.** The SSRF guard resolves the URL's hostname and rejects private IPs, but `federation.auth.open_url` does its own DNS resolution at connect time — a hostile peer could return a public IP on the first lookup and a private IP on the second. Closing the gap requires pinning the resolved IP for the urllib call, e.g. by passing a custom `HTTPAdapter` / `URLOpener` that bypasses DNS. Referenced from [Outbound URL safety](#outbound-url-safety-ssrf-guard).
- **Circuit breaker on outbound FUSE reads.** A flaky or unreachable peer can hang FUSE reads for the `urllib` timeout. Wrap the remote calls with a circuit breaker and surface failed peers as inaccessible files (e.g. zero-byte `getattr` with `EIO`) rather than hanging the FUSE process. Touched on in [docs/troubleshooting.md](../docs/troubleshooting.md#mount_federation_fs-fails-with-fuse-not-available-or-fusepy-is-not-installed).
