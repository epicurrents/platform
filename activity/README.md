# activity

Per-request audit log and field-level change tracking for the entire platform. Every API call writes an `Activity` row; every create / modify / delete on a tracked model writes an `ObjectChangeLog` entry with the before-state and a field-level diff. Both feed the rollback API, which lets authorised users undo individual changes or atomic batches.

## How it's wired

```
HTTP request                               Celery task / management command
    │                                                │
    ▼                                                ▼
ApiActivityLoggingMiddleware                with_system_activity(...)
   ← epicurrents/middleware.py                ← activity/system_activity.py
    • create Activity (interface=api)         • create Activity (interface=celery|command)
    • flip is_audited_context flag            • flip is_audited_context flag
    • store user + Activity in ContextVars    • store actor + Activity in ContextVars
    │                                                │
    └────────────────────┬───────────────────────────┘
                         ▼
              view / task body runs
                  │   model.save() / model.delete()
                  │       │
                  │       ▼
                  │   activity/signals.py    ← pre_save / post_save / pre_delete
                  │       • read current Activity from ContextVar
                  │       • write ObjectChangeLog row (before_state, diff, after_hash)
                         ▼
              entry-point layer cleans up
                  • API: fill status_code + target_object_id
                  • system_activity: nothing to fill
                  • reset ContextVars
```

Two things gate the signal handlers:

1. **`is_audited_context()`** — `True` only inside an audited scope opened by one of the entry points above. Model writes from migrations, ad-hoc shell sessions, and Celery tasks / commands that haven't opened a scope do **not** auto-log. Use the manual helpers in [audit.py](audit.py) (`record_create_change`, `record_modify_change`, `record_delete_change`) when you need audit coverage outside any scope, or — preferred — open a `with_system_activity` scope so signal writes attribute automatically.
2. **`is_change_logging_suppressed()`** — `True` when a code block has called `set_change_logging_suppressed(True)`. Used internally by `_restore_object_state` so rollback writes don't trigger their own MODIFY entries. Project code can use it for bulk operations that shouldn't pollute the audit trail.

## Models

### `Activity`

One row per auditable interaction. Lives in `activity_activity`. The row is created by one of two entry points: `ApiActivityLoggingMiddleware` for HTTP requests, `activity.system_activity.with_system_activity` for Celery tasks and management commands.

| Field | Notes |
|---|---|
| `actor` | FK to user; `null` for anonymous requests and for system-initiated rows. `DO_NOTHING` with no database constraint: the key outlives the account, so the record of who read what keeps its attribution through an erasure (Art. 17(3)(b) and (e)). `actor` raises `DoesNotExist` for a deleted account, and a `select_related` join gives `None`; read `actor_id`. |
| `interface` | `"api"` / `"celery"` / `"command"`. Indexed. Tells audit views which caller-type produced the row. Defaults to `"api"` so existing migrated rows interpret correctly without backfill. |
| `verb` | `<app>.<resource>.<action>` taxonomy string. The middleware seeds it with the lowercased HTTP method; endpoints override via `log_activity`. `with_system_activity` callers pass it explicitly. |
| `method`, `path` | HTTP method and request path. Empty strings for `celery` / `command` rows. |
| `status_code` | Filled in after the view returns. `NULL` for `celery` / `command` rows. |
| `target_content_type`, `target_object_id`, `target_identifier` | Optional pointer to the object the request operated on. The middleware sets `target_object_id` from URL kwargs (`pk`, `id`, or `*_id`) on the way out, and only when the extraction produced a value — endpoints that resolve their target from the request body set the fields themselves via `log_activity(..., target=...)` and the middleware no longer clobbers the explicit value. `with_system_activity` callers pass `target=` directly. |
| `project` | The active project's name when the path is under `/project/api/`, cut to 64 characters. Empty for core API requests, and on project requests recorded before 0.4.0, which `path` still identifies. |
| `metadata` | `JSONField` for endpoint-specific context. **No enforced schema** — callers attach whatever shape is useful (current uses: `{"source_change_id": ...}` on rollback Activity rows). Convention: namespace ad-hoc keys to avoid future collisions (e.g. `{"federation": {"peer_id": ...}}` rather than top-level `peer_id`); never rely on a particular key being present when reading, since older rows may predate it. |
| `created_at` | `auto_now_add`. Set by the database on insert; cannot be supplied by the caller. Contrasts with `ObjectChangeLog.created_at`, which is caller-supplied — see that field's note for the reason. |
| `archived_at` | Set by `archive_old_activity`; `null` while the row is active. |

Two managers:

- `Activity.objects` — default; excludes archived rows.
- `Activity.including_archived` — full history; use for long-range audit queries.

### `ObjectChangeLog`

One row per tracked create / modify / delete / rollback. Lives in `activity_objectchangelog`. **Never archived, never deleted** — this is the permanent audit trail used by rollback.

| Field | Notes |
|---|---|
| `activity` | FK to the parent `Activity`. `SET_NULL` so deleting an old Activity doesn't cascade to its change entries (although in practice we don't delete Activity rows). |
| `content_type`, `object_id`, `content_object` | Generic FK to the affected object. `content_type` cascades on delete (a removed model means the change log can no longer be replayed against it). |
| `action` | `"create"` / `"modify"` / `"delete"` / `"rollback"`. |
| `project` | Mirror of `Activity.project`; explicit so post-archive queries can still filter by project without joining. Not backfilled on rows written before 0.4.0: a v4 row's hash covers it. |
| `performed_by` | FK to user; `DO_NOTHING` with no database constraint. `performed_by_id` is in every hash and erased seal, so it never changes after the write; nulling it on the account's deletion broke verification of every row the account performed (S-H9). Rows nulled before that are repaired by [`restore_performer_keys`](#subject-erasure-gdpr-art-17). |
| `before_state` | `JSONField`. For CREATE entries this stores the initial values (so rollback-of-rollback can recreate). For MODIFY/DELETE/ROLLBACK it stores the state at the start of the change. |
| `changes` | `JSONField` of `{field: {"from": ..., "to": ...}}`. Populated only for MODIFY entries. |
| `after_hash` | 32-char hex prefix computed under `hash_algorithm` over the payload (`after_state` + identity metadata + (for v3 and v4) `prev_hash`; for v4 also `before_state`, `changes`, `activity_id` and `project`). See [Threat model](#threat-model) for the per-version guarantee. |
| `hash_algorithm` | `"v1"` (legacy sha256), `"v2"` (HMAC-sha256), `"v3"` (HMAC + chain), `"v4"` (HMAC + chain over the whole row, written since S-H8). Set at write time from `current_write_hash_version()`; verification dispatches on this field so each row reads under the algorithm it was written with. |
| `hash_key_version` | Integer key version naming which entry in `settings.ACTIVITY_HASH_KEYS` was used. `NULL` for v1; required for v2 to v4. |
| `prev_hash` | For v3 and v4 rows: the previous row's `after_hash` in the same per-content_type shard, or the per-shard genesis sentinel for the first row. Empty string for v1 and v2 rows so they're skipped by chain verification. |
| `sequence_no` | For v3 and v4 rows: monotonic counter scoped to `content_type`. `NULL` for v1 and v2 rows. The composite index `(content_type, sequence_no)` keeps chain walks linear over the shard. |
| `legacy_seal`, `legacy_seal_key_version` | Keyed seal `seal_audit_history` writes over a row from before v4, and the key version it used. Empty on v4 rows. With the floor set, an older row rolls back only when sealed. See [Threat model](#threat-model). |
| `extra_payload` | `JSONField` carrying caller-supplied derived-state digests (see [Derived-row digests](#derived-row-digests)). Empty dict for signal-driven rows. Mixed into `after_hash` so naive tampering with the column breaks chain verification; the live derived state is checked separately by `verify_derived_state`. |
| `created_at` | Set explicitly by the writer (not `auto_now_add`). Required because the same timestamp value is fed into `compute_audit_hash` — if Django generated it server-side at insert time, the hash on the row would never match a recompute. Also lets reconstructed-history imports preserve original timestamps. |

### `ActivityDigest`

One finished UTC day of `Activity` rows: `day`, `row_count` and a SHA-256 `digest` over them. `seal_activity_days` writes one for each day, `accept_activity_days` a further one with `accepted` set. Never changed and never rolled back; see [activity digests](#activity-digests).

## Action types

| Action | When | `before_state` | `changes` | Rollback effect |
|---|---|---|---|---|
| `create` | After `post_save` with `created=True` | Snapshot of the new object | `null` | Deletes the created object — soft (sets `deleted_at`, preserving the model's trash / retention pipeline) when the model supports it, hard otherwise. The deletion is itself recorded as `rollback` so it can be undone. A hard delete is refused when its cascade reaches a row owning a file (see Rollback execution under [API](#api)). |
| `modify` | After `post_save` with `created=False`, when fields actually changed; and in `pre_delete` for each row whose foreign key the delete repoints (`SET_NULL`, `SET_DEFAULT`, `SET()`) | Pre-save snapshot | Field-level diff | Restores the fields named in `changes` to their `before_state` values. |
| `delete` | Before `pre_delete` fires | Final snapshot of the doomed object | `null` | Re-creates the object using `before_state`; refused when the object exists again. |
| `rollback` | After any rollback executes | Object state at the start of the rollback | Diff between that and the restored state | Same shape as `modify`, so rollback-of-rollback is well-defined. A rollback row that recreated a deleted object has an empty `before_state`, and rolling it back deletes the object again, under the creation rollback's rules (`rollback_deletes`). |
| `erase` | Appended by `erase_subject` after a GDPR Art. 17 scrub, and by `scrub_rows` on each shard it scrubbed | Scrub summary (per-model row counts, reason; for a row scrub also the field names) — no object state | `null` | None — erasure records refuse rollback. |

The `before_state → changes → after_hash` triple is enough to (a) reconstruct the object at any historical point and (b) detect *accidental* corruption or *naive* tampering with stored audit rows (see [Threat model](#threat-model) for the precise scope).

## Threat model

`after_hash` is computed under a versioned algorithm — the row's `hash_algorithm` field names which version, and `hash_key_version` names the HMAC key for keyed versions. The attacker matrix differs by row algorithm:

| Attacker capability | v1 (sha256) | v2 (HMAC) | v3 (HMAC + chain) |
|---|---|---|---|
| No code, no DB write access | n/a | n/a | n/a |
| DB write access, no awareness of the hash | ✅ Yes — recomputed hash mismatches | ✅ Yes | ✅ Yes |
| DB write access, aware there's a hash but not the algorithm | ✅ Yes — preimage problem | ✅ Yes | ✅ Yes |
| Code-level access (DBA reading [audit.py](audit.py); SQL injection executing Python; leaked Django shell) **without** the HMAC key | ❌ No — attacker re-runs `compute_audit_hash` and writes the matching hash | ✅ Yes — function needs the key | ✅ Yes — function needs the key |
| Code-level access **with** the HMAC key, tampering one row + recomputing that row's hash | ❌ No | ❌ No — single-row check passes | ✅ Yes — the *next* row's `prev_hash` still references the old `after_hash`; the link check at row N+1 catches the tamper |
| Code-level access **with** the HMAC key, willing to rewrite every row from the tampered point to the chain tail | ❌ No | ❌ No | ❌ No — attacker has everything the legitimate writer has; with [anchoring](#chain-head-anchoring) on, ✅ yes for any row a published head already covers, at the next bundle |
| Reorder or delete middle rows | ❌ No — each row's hash is independent | ❌ No — same | ✅ Yes — gap in `sequence_no` is reported by `verify_chain`; reorder breaks the prev_hash link |
| Lift a row from another content_type's chain into this one | n/a | n/a | ✅ Yes — the per-shard genesis sentinel encodes `content_type_id`; mismatched sentinel on the first row fails the genesis check |
| Replay an old row's contents with a new timestamp | ❌ No | ❌ No | ❌ No — row validates against its own contents |
| Tamper with derived rows covered by a parent's `extra_payload` digest (e.g. `SignalInfo` rows under a `Recording`'s READY audit row) | ❌ No — `verify_derived_state` recompute would catch it, but the stored digest can be edited freely | ❌ No — same; the column is still mutable | ✅ Yes — editing the column breaks `after_hash`; editing the dependent rows alone is caught by `verify_derived_state` (see [Derived-row digests](#derived-row-digests)) |

**v1 rows** exist for backwards compatibility — they pre-date the keyed algorithm and remain valid under their original (unkeyed) verification path. The platform never writes new v1 rows once a key is configured. A v1 hash needs no key, so a writer who has read the code could rewrite any row, or a whole shard, as v1, and the matrix's "without the HMAC key" row did not hold (0b-02). `ACTIVITY_HASH_UNKEYED_THROUGH` closes that: it names the highest row id that may be unkeyed, and a v1 row or erased seal past it fails verification. `0` suits a deployment keyed from its first row; `manage.py audit_unkeyed_floor` prints the value for one that is not. It is a setting rather than a database row because a database writer is the attacker. Unset keeps the old behaviour and is reported by system check `activity.W001` and by every integrity-check run. The floor does not apply while no key is configured, since every new row is then v1.

**Key length.** The current `ACTIVITY_HASH_KEY_V{N}` must decode to at least 32 bytes: production refuses to boot otherwise, and system check `activity.W002` reports it in every mode (0b-12). A warning rather than an error, because an error would stop `rotate_activity_hash_key`, the command that fixes it. Older keys are not checked; they only verify the rows they signed.

**v2 rows** are forgery-resistant against any attacker without the HMAC key. The key lives only in `settings.ACTIVITY_HASH_KEYS` (env-var-loaded), so DB write + source access alone cannot produce a matching hash without separately compromising the operator's secret store.

**v3 rows** add a per-content_type chain. Each row's `prev_hash` references the previous row's `after_hash`; the link is checked when [`verify_chain`](audit.py) walks the shard. An attacker with the HMAC key can still forge a single row, but the next row's stored `prev_hash` references the *old* `after_hash` — to hide the tamper they must also rewrite every subsequent row's `after_hash`, and a chain-walk that finds zero breaks confirms either no tampering or end-to-end rewriting.

**v4 rows** are v3 rows whose hash also covers `before_state`, `changes`, `activity_id` and `project`. Through v3 a DELETE row's hash was over `{}` and a MODIFY row's over the state after the change, so the snapshot a rollback restores, the "from" value of every change and the request a row belonged to were outside the hash and the chain: a database writer could rewrite them, both checks still passed, and the next honest rollback applied the forged values under the honest user's name (0b-01). Every v3 column of the matrix above holds for v4, and the cells it qualifies now cover those fields. Rows written before keep verifying under v3, with those fields as exposed as they were. A rollback also restores by the row's `object_id` and refuses a snapshot whose primary key names another object.

**Sealing the history.** Rows written before v4, and v1 rows below the floor, still verify with the state a rollback would apply outside any keyed hash. `manage.py seal_audit_history` writes a `legacy_seal` on each such row that verifies, and on each row erased before the upgrade, under the unkeyed v1 seal or the keyed v2 seal that leaves out the performer, timestamp, request and project (R1-03): a keyed HMAC over every column a rollback or a check reads, erasure columns included. Once `ACTIVITY_HASH_UNKEYED_THROUGH` is set, a row that is neither v4 nor sealed fails verification, so it is refused for rollback, left out of the change listing's rollback offers and reported by the integrity check; a sealed row whose columns change fails too, and so does a v1 or v2 erasure without a seal: the first is what a sealed row rewritten as erased would look like, and the second could have its performer or time rewritten with no key. The rules follow the floor rather than the key because setting the floor is the step that closes the history; without it older rows verify and roll back as before. The command seals what it finds, so it runs once, straight after upgrading, before the floor is set. With the floor set it seals nothing, since an unsealed row then fails: a stripped seal cannot be restored by a second run. Sealing rows a restore brought back means removing the floor from `.env`, running the command and setting the floor again, a step outside the database. The full order, with `restore_performer_keys` and `rekey_digests`, is in [docs/operations.md → Upgrade from 0.3 to 0.4](../docs/operations.md#upgrade-from-03-to-04).

**Numbers.** PostgreSQL's `jsonb` keeps a number's value, not its spelling, so `1e16` comes back as an integer and `-0.0` as `0.0`. The v4 hash, the v3 erased seal and the legacy seal are computed with integral floats written as the integer their decimal spelling names (`1e23` as `10**23`, not the float's binary value) and with dict keys as JSON writes them, which both sides of the round trip share.

**Malformed rows.** A row whose JSON columns are the wrong shape, whose chained algorithm has no `sequence_no`, or whose key version is not configured fails verification rather than raising; the integrity check counts missing-key rows one by one instead of stopping at the first.

**The key is the only piece of audit-trail integrity that does not live in the repo.** Treat it with the same care as `BORG_PASSPHRASE`: losing it means no past keyed row will verify. `init_env` generates `ACTIVITY_HASH_KEY_V1` on fresh deploys; the `rotate_activity_hash_key` management command rolls forward to a newly-staged version while keeping the old key reachable for past rows.

**Anchoring is what answers the rewrite-to-the-tail row.** A forger holding the key re-seals the chain and `verify_chain` passes, but a head already published off-host still names the old hash. See [chain-head anchoring](#chain-head-anchoring).

**Write-path serialisation.** A chained row is written under a Postgres advisory lock on its content type (`pg_advisory_xact_lock(namespace, content_type_id)`), held until the transaction ends, so that reading the tail and inserting after it is serialised per shard. The locks are taken once, just before the outermost transaction commits: every row the transaction recorded waits until then, the locks of all their shards are taken in ascending order, and the rows are inserted in the order they were recorded. Taken at each write instead, they deadlocked two requests on unrelated objects that wrote the same two models in opposite order, and a long transaction stalled every writer of the models it had touched (0b NV-2). SQLite has no such lock, and its rows are written at once.

What this asks of code inside a transaction: a query does not find the rows that transaction has recorded so far, and the instance `create_chained_change_log` returns has no primary key or hash yet. A caller that has to read or scrub them first calls `write_waiting_changes`, as the erasure helpers do; its locks are then held to the end. A change and its row still commit or roll back together, and a row that cannot be written fails the commit. The moment before the commit comes from the platform's database backend, [`epicurrents.postgresql`](../epicurrents/postgresql/base.py); a settings module that names Django's own PostgreSQL backend keeps the old order of writing, and `manage.py check` warns about it (`activity.W003`).

A receiver on `ObjectChangeLog` runs while those rows are written, so a tracked change it makes would come too late for a row of its own. The commit is refused with a `RuntimeError` instead. Make such a change in `transaction.on_commit`.

## Subject erasure (GDPR Art. 17)

The audit trail is append-only, but a data subject's erasure request has to reach it: `before_state` / `changes` payloads embed usernames, emails, OIDC subjects, and push endpoints, both where the user was the actor and where the change targeted their account. [erasure.py](erasure.py) (⚠️ load-bearing) resolves the tension between "never mutate audit rows" and "erase on request" with tombstones:

- **Scrub** — each matching row's registered PII fields are replaced by `"<erased>"` in `before_state` and `changes`. Matching is by `object_id` for the user model itself and by the serialized owner FK (`before_state.user_id`) for dependent models.
- **Seal** — `after_hash` is left untouched, so every downstream row's `prev_hash` link keeps verifying and the chain never breaks. Content integrity of the scrubbed payload is instead sealed by `erased_hash`, an HMAC (or SHA-256 fingerprint on unkeyed deployments) over the post-scrub payload bound to the original `after_hash`, stored with its own `erased_hash_algorithm` / `erased_hash_key_version`. The v3 seal, written since S-H8, also covers `performed_by_id`, `created_at`, `activity_id`, `project` and `extra_payload`: the original hash is never recomputed for an erased row, so under the v2 seal those could be edited on an erased row with no key at all (0b-02). Rows sealed under v2 keep verifying with that gap until the floor is set; from then on they verify only with the legacy seal `seal_audit_history` writes, which covers every column. `verify_change_hash` branches on `erased_at`: erased rows verify against the seal, so post-erasure tampering is still detectable.
- **Record** — the scrub appends a chained `erase` row on the user shard summarising what was erased (row counts per model, no PII), so the erasure event is itself part of the tamper-evident record.
- **Refuse rollback** — erased rows and erasure records raise on `rollback_change`; their state payload is gone by design.

`Activity` rows targeting the subject get their PII-bearing metadata keys (currently `email_hash`) replaced by the sentinel. Integer FK values referencing the user elsewhere in the trail are retained deliberately: once the account row and its payloads are erased, a bare pk no longer relates to an identifiable person. `ObjectChangeLog.performed_by` and `Activity.actor` keep theirs through the deletion itself, which `SET_NULL` used to null.

**Rows nulled before the key was kept.** On a deployment that erased or deleted an account before the upgrade, that account's rows hold no performer and fail verification, every shard it wrote reports a chain break on each integrity run, and a new break is lost among them. `manage.py restore_performer_keys` (`--dry-run` first) tries, for each row with no performer that fails, every key no live account holds, and writes back the one under which the row's own hash or erased seal recomputes. The hash is the evidence, so the candidate list sets the cost only. Keys the trail names as gone are tried first (the spool's erasure record, the user shard's erase and delete rows, `--user-id`), then every other key up to the user sequence's last value, since a delete from a shell or the admin outside an audited scope left no row naming the account. A row none of them verifies is left alone and counted, and so is a row whose hash or seal holds with no performer at all: an erasure sealed under v1 or v2 leaves the key out, so any key would match it. An older row that `seal_audit_history` passed over because it failed still lacks a legacy seal once its key is back. Such a row is restored only where it then verifies, which is while the floor is unset, and `seal_audit_history` seals it afterwards; `--seal` seals it in the same run. Either is a trust step, since a hash before v4 does not cover `before_state` or the "from" values of `changes`, so `--seal` is refused while the floor is set, as `seal_audit_history` seals nothing then (R1-01): a database writer could otherwise strip a seal, rewrite a deleted account's row, null its performer, and have the remedy for that symptom seal the forgery. Run the command before `rekey_digests`, whose scrub leaves a failing row as it is. Reads attributed before the upgrade have no hash to recover them from, and stay unattributed.

**The user key sequence.** A kept key is safe only while no new account can take it. `loaddata` resets a table's sequence to its highest row, and a restore to the dump's, so the next account would inherit a deleted account's reads, changes and package uploads. The integrity run compares the sequence's last value with the highest key the three columns hold and reports `audit.user_sequence_behind` when it has fallen behind ([user_keys.py](user_keys.py)); set the sequence past that key. A sequence it cannot read counts as a verification error, not a pass.

Which models and fields participate is a registration, not a hardcode: owning apps call `register_subject_pii(model_label, owner_field=..., pii_fields=...)` from `AppConfig.ready()`. Core registrations live in [user/apps.py](../user/apps.py) (`user.user`, `user.externalidentity`) and [notifications/apps.py](../notifications/apps.py) (`notifications.pushsubscription`). A project plugin whose models store user-linked personal data registers the same way. [library/apps.py](../library/apps.py) registers the names and descriptions a user typed, and `owner_through` for `library.datasetfolder`, which names no user: its rows are found through the rows of the datasets the subject owned, by the state each dataset's deletion left in the trail. Annotation text is deliberately not registered, being clinical content of the recording ([docs/gdpr-compliance.md](../docs/gdpr-compliance.md#data-subject-families)).

A registered model that is later dropped from the schema keeps its registration, with `historical=True`: the audit rows outlive the model and still need scrubbing, and the scrub itself needs only the ContentType row, which survives a model deletion. The flag tells the system check in [checks.py](checks.py) not to expect the model — and to error the other way, when a historical registration's model turns out to still exist. It also forfeits the check's typo protection, so every historical registration needs a test scrubbing synthesized rows end-to-end. The shape is a project that dropped a profile model: the registration stays in its `apps.py` with the flag, and its erasure test pins the scrub.

The surviving ContentType row is load-bearing, which is why `ObjectChangeLog.content_type` is `on_delete=PROTECT`: `manage.py remove_stale_contenttypes` offers to delete exactly that row, and under CASCADE a confirmed run would take the whole shard with it — outside the sanctioned tombstoning path, and silently unhooking the scrub. With PROTECT the command fails loudly on any ContentType the trail still references; leave stale ContentTypes in place.

### Row scrubs

`scrub_rows` is the same scrub and seal keyed by rows instead of a subject. Each `RowScrub` names a model label, the object ids and the payload fields, and every change-log row of those objects has those fields scrubbed, delete and rollback rows included. It is for values that are not personal data alone but would join two records the platform keeps apart: a submission pool's hand-over scrubs the code values, onsets and digests of a review copy, which would otherwise pair the pooled file with the round it came from.

- **Validated before any write.** An uninstalled model, a field the model does not have and a scrub naming no fields are refused with `ValueError`, as is a reason that is not a lower-case code. A wrong name would otherwise scrub nothing and report zero rows, which a clean run reports too, and the registry check that catches this for `register_subject_pii` cannot see a direct call.
- **One record per shard, naming no object.** The run appends a chained `erase` row on each content type it scrubbed, all with one random run id as their object id, carrying the row counts, the field names and the reason. The objects are what the scrub exists to stop joining, so the record does not list them.
- **Deleting and scrubbing together.** A delete record's state is outside its seal, so deleting the objects and scrubbing their trail in one transaction leaves nothing readable a moment later; the run is atomic and nests inside the caller's transaction.

Activity metadata is not touched: by [the metadata rule](../docs/agent-rules/cross-cutting-rules.md#activity-metadata-carries-identifiers-never-names) it carries identifiers, and a deleted object's id resolves to nothing.

The operator-facing entry point is the [`erase_user` management command](../user/README.md#account-erasure-gdpr-art-17) in the user app, which handles the account row, owned files, and sessions before calling `erase_subject`. Calling `erase_subject(user_pk)` directly covers the audit trail only.

A scrub verifies the row first, trying the erased account's id where the performer was already nulled. A row that no longer verifies is still scrubbed, because the personal data must go either way, but it is saved without a seal and logged as `audit.hash_verification_failed` with `reason="scrubbed_unsealed"`, so an erasure cannot launder a rewritten row into a validly sealed one. A caller with no duty to remove the values now passes `unverified={}` to `scrub_rows`: a row that fails is then left as it is and counted per model label. `rekey_digests` does, because a row that fails only until `restore_performer_keys` or `seal_audit_history` has run could never be sealed once scrubbed (R1-02). In that mode the run's `erase` record goes only to shards a row was scrubbed in and names the rows left per label as `unverified`, so a repeated run that scrubs nothing appends nothing.

### Credential masking at write time

Complementing retroactive erasure, `serialize_instance` masks registered credential fields *before* they reach any audit payload: the value is replaced by `"<masked:<digest12>>"`, a truncated HMAC of the stored value under `DIGEST_KEY` ([epicurrents/README.md → Keyed digests](../epicurrents/README.md#keyed-digests)). Equal secrets mask identically (no phantom diffs), changed secrets produce a visible-but-opaque diff. Registered via `register_masked_fields` from the owning app's `ready()`: the user's `password` hash, the 2FA secret and recovery codes, and the push subscription's `p256dh` / `auth` keys; a maintenance job's output is free text and is withheld. Rollback skips masked sentinels so restoring an old state never clobbers a live secret with the placeholder string.

A digest hides a value only from someone who does not hold it, and anyone holding the key can test a guess against a keyed one; equal values also mask alike, so a mask links the rows that share a value. Masking therefore suits high-entropy secrets only. Personal data is registered with `register_masked_fields(..., withhold=True)`, which writes the constant `"<masked:withheld>"`: uploaded filenames and processing errors of recordings and media, bulk-import paths, submission files, a channel's `source_*` labels, DICOM demographics, dates, descriptions and UIDs, and a project's free text. The mask was an unsalted 48-bit digest until S-H3 (a birth date fell to under 47,000 guesses, 0b-05); `rekey_digests` scrubs what rows written before hold. A withheld field leaves no diff when it changes: a save that changes only such a field (a processing error rewritten, a DICOM description corrected) writes no change row, and one that changes other fields too shows only those. That is the price of keeping no trace of the value. A field registered both ways is withheld, and registrations for one label accumulate, so a later call cannot unmask a field (0b-11). `registered_masked_fields` answers for both.

Session rows are excluded from audit tracking entirely (`EXCLUDED_MODELS` in [signals.py](signals.py)): auditing them would write `session_key` — a live bearer credential — into the permanent trail on every login. Two append-only logs are excluded by label (`EXCLUDED_LABELS`): `federation.FederationAuditLog` and `compute.PipelineRunAudit`. A copy in the change log outlived the federation log's retention prune and gave rollback a way to delete an entry of a log no endpoint edits (3a-04); `prune_federation_audit_log` scrubs the copies written before, as they pass the retention window ([federation/README.md](../federation/README.md)).

## Derived-row digests

Some operations bulk-create dependent rows that don't fit the per-row chain pattern — typically because the rows are deterministic functions of an external input (e.g. `SignalInfo` derived from an EDF header) or are too numerous to be worth a chain entry each. The cross-cutting rule in [the cross-cutting rules](../docs/agent-rules/cross-cutting-rules.md#bulk-orm-operations-bypass-the-audit-signal) calls for a single audit row on the *parent* transition that embeds a digest of the dependent rows. The digest rides on `ObjectChangeLog.extra_payload` and is mixed into the row's `after_hash`.

**How writers attach a digest.** Pass `extra_payload={"<key>": "<hex digest>"}` to `record_modify_change` (or `record_create_change` / `record_delete_change`) when computing a state transition:

```python
record_modify_change(
    actor=None,
    obj=recording,
    before_state=before,
    extra_payload={
        SIGNAL_INFO_DIGEST_KEY: compute_signal_info_digest(recording),
    },
)
```

The chain-write helper stores the dict on the row and mixes it into the HMAC payload (for v3 and v4) or the v1 / v2 payload, so tampering with the column breaks the row's own `after_hash`.

**How verifiers re-derive.** Apps register a recompute function per `(target_model, key)` pair at `AppConfig.ready` time:

```python
register_derived_state_digester(
    target_model=Recording,
    key=SIGNAL_INFO_DIGEST_KEY,
    digester=compute_signal_info_digest,
)
```

`verify_derived_state(change)` loops over each key in the row's `extra_payload`, looks up the registered digester, runs it against the live target, and compares the result to the stored hex. The result object reports per-key verdicts: `"ok"`, `"mismatch"`, or `"no_digester"` (the row carries a digest under a key no app has registered). The recompute path is on-demand; the future periodic-integrity Celery task will call it on a sliding window.

**Documentary records.** A writer may seal a payload that describes a moment rather than live state — the settings in force when the row was written — and nothing can recompute such a value. Declare the key with `register_derived_state_record(target_model=..., key=...)` and the verifier reports it as `"record"`, which counts as intact: the row's `after_hash` covers it, so editing the column still breaks chain verification, and a declared key stays distinguishable from one no app knows, which is `"no_digester"` and what the integrity check logs. The recordings app's `deidentification_record` is the one registered today.

**Two layers of detection.** The chain catches naive tampering with the stored digest column (recomputed `after_hash` no longer matches). The recompute catches tampering with the dependent rows themselves (live digest differs from stored). To hide a derived-row tamper an attacker would have to recompute the digest, update the audit row's column, recompute its `after_hash` — and *then* rewrite every subsequent row in the same chain shard so the link forward stays consistent.

Canonical example: [recordings/audit_digests.py](../recordings/audit_digests.py) hashes all `SignalInfo` rows attached to a `Recording`; the digest rides on the final READY transition's audit row.

## API

Mounted at `/api/v1/activity/`. All endpoints require an authenticated session.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/changes/` | List the change entries the caller may roll back, newest first, as `{"items": [...], "next_cursor": ...}`. Filters: `action`, `model`, `activity_id`; `limit` (1–200, default 50) and `cursor` page it, as described below. The `activity_id` filter returns every row that shares a parent `Activity`, which is how the full set of rows produced by a cascade deletion is discovered. |
| `POST` | `/rollback/{change_id}` | Roll back a single entry. |
| `POST` | `/rollback/bulk` | Roll back a list of entries atomically (all succeed or none do, in a single DB transaction). |

### Paging the change list

A page ends with `next_cursor`, which the next request sends back as `cursor`; null is the last page. The cursor is the position of the page's last row by `created_at` and id, encrypted and issued to one caller ([epicurrents/README.md → Listing cursors](../epicurrents/README.md#permissions)), and anything else answers 400. A superuser is listed every entry, as stored. Any other caller is not listed an entry on a recording hidden from them (FAILED or in the trash and not theirs, or an unreleased gated member they do not manage, [recordings/lookup.py](../recordings/lookup.py)), and a rollback of one answers 404 as a missing entry does. A recording that is gone is judged by the state its newest entry stored, so every entry of a recording purged from the trash answers alike: the row as it stood for a DELETE, the row as made for a CREATE, the state after the change for a MODIFY or ROLLBACK. An entry on an event, label, interruption or annotation is judged by its target: hidden from every non-superuser while the target is in the trash, as the annotation routes answer 404 to every caller then, and hidden like the recording's own entries when the target is a recording hidden from the caller. An entry on any other object with an author and a trash (a media file, a DICOM study, a dataset, a collection) is hidden from everyone but its author while the object is in the trash, and after its purge. A live media file attached to a trashed recording keeps its entries, as the file itself stays readable, and so does a row with an author of its own under a trashed dataset, a snapshot for one. An entry on a recording they may see names it by its hash in `object_id`, and is dated to the first of its month unless they authored the recording, as the recordings API dates it (0b-07). For any other caller only the entries the rule below could allow are read, `iter_rollback_candidates` in [listing.py](listing.py): entries on objects they authored, one arm for each model with an `author`, and entries other than a CREATE on objects they hold an active write row on. The arms are read as a union, each cut to a chunk, because one filter of alternatives makes the database test every entry of the log: at two million entries a caller with three waited a second and a half, and under a millisecond once each arm could start from the caller's objects. Those are decided 200 at a time by `rollbackable_change_ids` in [audit.py](audit.py), the batch form of `can_rollback_change`, so a page costs what the caller holds and reaches entries however many others lie above them. The batch form loads the live rows and the write rows of a chunk once, and asks each [rollback guard](#api) once for the entries it covers where the guard registered a form for a chunk. [tests/test_changelog_paging.py](tests/test_changelog_paging.py) holds the batch form to the per-entry rule for a cast of callers and the candidates to a superset of both.

### Who can roll back what — `can_rollback_change()`

The permission check ([audit.py](audit.py) `can_rollback_change`) returns `True` if any of these hold, in order:

1. The caller is a superuser.
2. The caller is the object's author (`can_modify_object`), when the object still exists.
3. The caller (or a group they're in) holds an active `AccessRight` with `can_write=True` on the target object.

**CREATE entries are stricter:** only steps 1 and 2 apply. Rolling back a creation destroys the object, and `can_write` is a collaboration grant, not a deletion grant — a grantee who could roll back the CREATE entry of a shared object would hold a destruction path its owner never delegated. The check fetches the object itself when the caller passes `existing_obj=None`, for an entry of any action, so the listing and the bulk pre-flight resolve authorship the same way execution does: an author holds no access row on an object nobody shared.

Note: there is no stored-`author_id` fallback. If the target object has been deleted and no `AccessRight` row survives the deletion, only a superuser can rollback the DELETE entry. The fallback was removed because it implicitly trusted every tracked model to maintain `author_id` honestly against API write paths — see the ROADMAP item that drove this decision.

**Trash and untrash are the author's.** A rollback that would change `deleted_at` is allowed to the object's author (`can_modify_object`) and superusers only, in `can_rollback_change`, `rollbackable_change_ids` and `rollback_change` alike. Trashing is the author's act and the purge after it is a recording subject's erasure path; a write grantee rolling back the author's trash would keep the object out of the purge for as long as they watched for it (6c-05).

The bulk endpoint does a **pre-flight pass**: every ID in `change_ids` is validated for existence and permission *before* any data is touched. A single 404 or 403 aborts the whole batch.

### Rollback guards

A rollback writes a row's audited state back directly, past every endpoint rule, so an app whose rows carry rules its endpoints enforce registers a guard with `register_rollback_guard(model_label, guard)` from its `AppConfig.ready()`. `guard(change, existing_obj)` returns a reason to refuse or `None`; `existing_obj` is the live row or `None`. `rollback_refusal(change)` is the first reason any guard gives. `can_rollback_change` answers `False` for a refused change whoever asks, superusers included, so the change listing for non-superusers and the bulk pre-flight (403) never offer it, and `rollback_change` raises `RollbackRefused`, a `ValueError`, which the single endpoint answers with 400 once the caller's access is established. A state the database itself refuses, such as a deleted row whose unique value another row has since taken, answers 409 on both endpoints and writes nothing. Guards protect invariants, not access. A guard that runs a query also registers `batch=`, `batch(entries)` taking a list of `(change, existing_obj)` pairs and returning a reason by `change.pk` for each entry the guard would refuse; the change listing asks it once for a chunk, and asks a guard without one for each entry. The single and bulk rollback paths always ask the guard itself, so the two forms have to agree, which the registering app tests. The library registers guards for the pool and release models ([library/README.md → Gotchas](../library/README.md#gotchas)).

A guard decides on `rollback_target_state(change, existing_obj)`, the fields the rollback would write, not on `before_state`; `rollback_changed_fields(change, existing_obj, fields)` names which of *fields* it would set to another value than they hold (or than the model default, for a row it would recreate), and `field_change_guard(fields, reason)` is the guard refusing any such rollback. The core apps register:

| Model | Refused |
|---|---|
| `user.user` | Rolling back the creation, recreating a deleted account, and any change to `is_superuser`, `is_staff`, `is_active`, `email`, `email_self_asserted`. The account endpoints gate those behind step-up and security events (1-04). |
| `user.twofactorcredential`, `user.externalidentity` | Every rollback. |
| `epicurrents.accessright` | Restoring a deleted share link whose value was withheld; recreating a grant to, or moving one onto, a [dedicated group](../user/README.md) (6a-07). |
| `recordings.recording` | Any change to `status` or `ingested_at`, which belong to the pipeline (2b-06). |
| `annotations.code` | A row its vocabulary refuses now, or not in the vocabulary's stored spelling (5c-04). |
| `federation.federatedpeer` | Any change to `public_key`, `public_key_next` or `is_trusted`. |
| `federation.federationauditlog`, `compute.pipelinerunaudit` | Every rollback. Both are kept out of the change log; the guard covers copies written before. |
| `media.mediafile` | One that would attach the file to a parent it does not have now: attaching shares the file, which the endpoint asks the share right for. |
| `dicom.dicomstudy`, `dicom.dicominstance` | The study's `deidentification_version`, which the terms refusal reads (5d-02); an instance's file state. |

### Rollback execution

`rollback_change` runs in one transaction: the access check, the guards, the hash check, the write, the rollback `Activity` and the chained ROLLBACK row commit together or not at all (0b-08). The row is locked with `select_for_update` for the duration.

**The diff, not the snapshot.** A MODIFY or ROLLBACK entry on a live row writes back only the fields in its `changes`, so rolling back an old entry reverts what that entry changed and leaves every later change to other fields standing, a later trash included (0b-10). A row that is gone is recreated from the whole snapshot. A snapshot whose primary key names another object is refused, though only the diff is written.

**Creation rollbacks.** A hard delete runs with the signals on, in an audited scope whatever the caller's, under the rollback's `Activity` and user, so every row the cascade deletes gets a DELETE entry and every row it repoints a MODIFY entry; the deleted object itself is recorded once, by the ROLLBACK row. Before deleting, the collector's reach is checked: a delete whose object or cascade is of a soft-deletable model (a `deleted_at` field), a model with a `FileField`, or a model registered with `register_rollback_delete_barrier(label)` is refused, because a foreign-key cascade unlinks no file and skips the trash and purge (0b-04). The many-to-many tables Django creates are barriers too: their rows go without a delete signal, so a group with members is not removed by rolling back its creation. Recordings register their import and submission files, compute its artifact cache entries and the DICOM plugin its instances.

**Pointers to a deleted row.** A rollback that would set a foreign key to a row that no longer exists is refused with a message naming the model, in the listing as in execution, instead of failing on the constraint at commit; this is the usual state of a delete's pointer rows until the deleted row is restored. The bulk endpoint leaves that check out of its pre-flight and runs it once after its last entry, on every row it restored, so one call may restore a cascade delete's entries in any order, as the `activity_id` filter lists them. Pointer rows cost a delete one query and one row per repointed child, so deleting an account that thousands of rows point at writes thousands of rows.

**The ROLLBACK row's hash.** It is computed over the payload verification rebuilds from `before_state` and `changes`. Until fix PR 11 a rollback that deleted a row hashed `{}` and one that recreated a row hashed the whole row, so both failed verification and broke their shard's chain; verification also accepts those two shapes on ROLLBACK rows, each a function of the row's sealed columns, so rows written before verify without a reseal. A recreation row whose model has gained a column since still fails.

### Worked example — restore a recording from trash

Soft-delete sets `Recording.deleted_at`, which the auto-signal records as a MODIFY. To restore:

```bash
# Find the soft-delete entry:
GET /api/v1/activity/changes/?model=recording&action=modify
# `items` includes `{"id": 142, "action": "modify", "model": "recording", ...}`

# Restore:
POST /api/v1/activity/rollback/142
```

The recording reappears in the active list. The rollback itself is logged as ACTION_ROLLBACK on entry 143, so "I restored this by mistake" is also undoable.

## Management command

### `rollback_change`

Host-side equivalent of the rollback endpoint, useful for incident recovery when the API is offline.

```bash
docker compose run --rm web python manage.py rollback_change <change_id> --user-id <user_pk>
```

The user must satisfy the same permission rules as the API. Errors raise `CommandError`; on success the command prints the restored model label and PK.

### `anchor_keygen` and `verify_anchors`

The key that signs [chain-head anchors](#chain-head-anchoring), and the audit against them. `anchor_keygen` prints the private key alone on stdout and the public key on stderr, so a redirect writes the secret and nothing else; `verify_anchors FILE --public-key=KEY` (with `=`, since a base64url key can begin with `-`) checks every head in the receiver's export against the chain and exits non-zero on a mismatch or a bad signature. Both commands are spelled out in [examples/evidence-host/README.md](../examples/evidence-host/README.md#audit-chain-anchors).

## Known limitations

The auto-signal trail is **not** a complete record of every destructive change in the database. Two gaps share the same root cause: the signal handlers in [signals.py](signals.py) only run when (a) the underlying write fires `pre_save` / `post_save` / `pre_delete` and (b) `is_audited_context()` returns `True`.

**Gap A — Bulk DML on tracked models.** Django's `Model.objects.filter(...).update(...)`, `bulk_create`, `bulk_update`, and raw SQL do not fire the relevant signals. Any of these on a tracked model leaves no `ObjectChangeLog` entry, even within an audited scope. A delete's `SET_NULL`, `SET_DEFAULT` and `SET()` updates are also bulk updates, but the delete's own `pre_delete` signal records each repointed row as a MODIFY entry (0b-06), so a rollback of the delete followed by those entries puts the pointers back. The cross-cutting "Bulk ORM operations bypass the audit signal" rule in [the cross-cutting rules](../docs/agent-rules/cross-cutting-rules.md#bulk-orm-operations-bypass-the-audit-signal) covers the closure pattern: load the affected rows, iterate the explicit `record_*_change` helpers inside `transaction.atomic()`, then bulk-write. Known in-tree sites that rely on this deliberately:

- `annotations.models.AnnotationBase.recompute_content_hash` — uses `.update()` so a parent annotation's `content_hash` change from a Code mutation is invisible. See [annotations/README.md](../annotations/README.md#update_parent_hash_on_code_change) for the full context.
- `activity.tasks.archive_old_activity` — batched archive of old Activity rows; self-referential (the audit trail archiving itself).

**Gap B — Non-API code paths.** The `_track_sender` guard requires `is_audited_context()`, which is False by default outside an HTTP request. The closure mechanism is [`activity.system_activity.with_system_activity`](system_activity.py): opening that context manager creates a parent `Activity` row (tagged `interface="celery"` or `"command"`), flips the audit flag for the scope, and lets nested signal-driven writes attribute correctly. See [Audited scope for non-request callers](#audited-scope-for-non-request-callers) below.

**Consequence for rollback.** The bulk rollback path in [api/v1/ninja.py](api/v1/ninja.py) assumes the trail is complete. If a `.update(...)` or an unaudited non-API path removed the row the operator wants to restore, the changelog has no record of the prior state and rollback fails. For now: use the `Manual recording` helpers below or the `Suppression mechanism` (also below) explicitly when these paths matter.

Closure of the in-tree bulk-write sites is tracked under the "Activity — close the bulk-operations audit-trail gap" entry in [ROADMAP.md](../ROADMAP.md).

## Audited scope for non-request callers

Celery tasks and management commands open an audited scope with `with_system_activity`:

```python
from activity.models import Activity
from activity.system_activity import with_system_activity


@shared_task
def process_recording(recording_id: int):
    recording = Recording.objects.get(pk=recording_id)
    with with_system_activity(
        "recordings.process",
        interface=Activity.Interface.CELERY,
        target=recording,
        metadata={"recording_id": recording_id},
    ):
        # ORM writes that go through .save() / .delete() are audited
        # via the existing signal layer. Bulk writes still need explicit
        # record_*_change calls (see Manual recording below).
        ...
```

The scope creates one parent `Activity` row whose `interface` distinguishes the caller (`celery` for tasks, `command` for management commands). Verbs follow the same `<app>.<resource>.<action>` taxonomy as HTTP endpoints. `actor` is `None` unless a management command knows a triggering user (e.g. a `--user` flag).

Skip the scope when the operation makes no model writes (file-system housekeeping, log shipping). Apply it to all new Celery tasks and management commands that touch user-owned data.

## Endpoint annotation — overriding the middleware default

`ApiActivityLoggingMiddleware` creates the request's `Activity` row with a default verb (lowercased HTTP method, e.g. `"get"`) and no semantic target. Endpoints override those defaults with the operation-specific verb / target / metadata using the **`log_activity`** helper in [audit.py](audit.py):

```python
from activity.audit import log_activity


@api.post("/subscribe")
def subscribe(request, payload: SubscribeIn):
    subscription, created = PushSubscription.objects.update_or_create(...)
    log_activity(
        verb="notifications.subscription.create",
        target=subscription,
        metadata={"subscription_id": subscription.pk, "upserted": not created},
    )
    return {"status": "ok"}
```

`log_activity(verb, *, target=None, metadata=None)` resolves the request's `Activity` via the request-context ContextVar, sets the fields, and persists with a scoped `update_fields`. Key behaviours:

- **No active Activity** → silent no-op. Safe to call from code paths that may run outside an API request (signal handlers, helpers reused by Celery tasks).
- **`target`** → optional model instance. When passed, `target_content_type` is set from the instance's content type and `target_object_id` from its `pk`. Listing endpoints and bulk actions without a single target pass `None`.
- **`metadata`** → merged into the existing `metadata` dict on the row; existing keys are preserved unless the new dict overrides them.
- **`save(update_fields=...)`** is scoped to fields the helper actually mutated, so concurrent writes by the middleware (most importantly the exit-time `status_code`) survive.

Which verb to use is settled by the [verb taxonomy](#verb-taxonomy) below; the per-app tables of verbs already in use are in the [verb registry](#verb-registry) after it.

## Verb taxonomy

The [verb registry](#verb-registry) says which verbs exist. This says which one to reach for when adding an endpoint, and which distinctions the platform already draws that are easy to get wrong.

### Shape

A verb is dotted segments running general to specific, starting with the Django app label (or the project / plugin name for project verbs):

```
library.collection.access.grant
│       │          │      └── the operation
│       │          └───────── narrowed scope
│       └──────────────────── the resource
└──────────────────────────── the app
```

Where an operation is a variant of one that already exists, the variant is appended to the operation rather than replacing it — `recordings.read.slice` beside `recordings.read`, `activity.rollback.bulk` beside `activity.rollback`, `user.password.reset.confirm` as a step of a reset. That holds for a variant of any kind: a range of the same object (`read.slice`) and an alternate representation of it (a study's viewer manifest is a `read` variant, not a fourth thing) append the same way. A representation that replaces the base action instead disappears from any query for reads of that resource. That is also why a middle segment is sometimes a noun and sometimes a verb: the segments narrow, and only the whole string names the operation.

The last segment names the operation, so a base action goes there whenever one describes it. Promoting a resource noun into that slot hides the operation — a verb ending in `status` where the endpoint returns one identified job is a `read`, and calling it anything else costs the trail the ability to answer "every read of this resource" in one query. The same word can serve as a resource elsewhere (a project's `status.list` verb lists status rows); what matters is that the final segment says what was done.

An `<app>.<action>` verb with no middle segment is for an operation that acts on the app rather than on one resource in it — `recordings.upload`, `library.purge`.

### The base actions

Five actions cover just over half the registry, and reaching for one of them is almost always right:

| Action | Use when |
|---|---|
| `create` | A new row comes into existence. |
| `read` | One identified object is returned. |
| `list` | A collection is returned, whatever the filters. |
| `update` | An existing row's fields change. |
| `delete` | A row is removed with no recovery path. |

Then the sets that carry a distinction worth keeping:

| Actions | Domain |
|---|---|
| `trash` / `restore` / `purge` | The soft-delete lifecycle. |
| `add` / `remove` / `move` | Membership of a container, not existence. |
| `grant` / `revoke` | Access rights on an object. |
| `upload` / `download` | Bytes crossing the boundary. |
| `mine` | A list narrowed to the caller. |
| `import` / `export` | Bulk movement in or out of the platform. |

### Distinctions the platform already draws

**`trash` vs `delete` vs `purge`.** Three words for making something go away, applied consistently across sixteen verbs. `trash` sets `deleted_at` on a model that has it, and is reversible. `delete` removes a row that has no soft-delete column, so there is nothing to reverse. `purge` is the retention-window sweep that finally removes soft-deleted rows and their files, and is only ever emitted by a Celery task. Picking `delete` for a soft-deletable model is the common error; it reads as destructive in the audit trail when the row is still there.

**`read` vs `list` vs `mine`.** `read` returns one identified object, `list` returns a collection. A filtered, paginated or searched collection is still `list` — the filters are metadata on the Activity row, not part of the verb. `mine` exists because a caller-scoped list answers a different question about a person than a filtered one does, and the audit trail is asked that question.

**One endpoint, one verb.** A separate verb needs a separate endpoint behind it. `recordings.status` earns its own name because it is a distinct route serving a deliberately light payload for polling, next to `recordings.read` and its full metadata. Where a single route answers both the poll and the finished result, varying only its response as the state advances, that is one `read` — the state belongs in the Activity row's metadata, which is what makes it filterable, rather than in a second verb that no second endpoint backs.

**`add` / `remove` vs `create` / `delete`.** Membership is not existence. Putting a recording into a collection is `library.collection.item.add`; the recording is untouched and would survive the collection. Use `create` / `delete` only when the row itself begins or ends.

**`upload` / `download` vs `create` / `read`.** Bytes crossing the boundary get their own verbs, because the interesting fact for an audit reader is that a file moved, not that a row appeared. A recording's metadata is `recordings.read`; its bytes are `recordings.download`.

**`update` vs a named operation.** A bulk or semantically specific mutation earns its own verb when "what changed" would otherwise be recoverable only by reading the diff — `recordings.set_mains`, `library.collection.recordings.bulk_rename`. A plain field edit is `update`.

### When nothing fits

Roughly a fifth of the registry is a one-off: `login`, `logout`, `rollback`, `process`, `import`, `run`, `probe`, `erase`. That is the taxonomy working. An operation the base actions do not describe should be named in the app's own language rather than forced into `update` or `create`, which would leave the audit trail saying less than it could.

The test is whether the verb tells an audit reader what happened without opening the row. `user.password.reset.request` and `user.password.reset.confirm` are two verbs rather than one because the two steps mean different things to someone reading the trail months later.

### Adding one

Reuse before coining: if the operation already has a name in the app's table, use that name — a synonym beside an existing verb (`delete` where the app says `trash`) makes the trail unfilterable, and the review agent rejects it on exactly that basis. When the operation genuinely has no name yet, add the row to the app's table in the same commit as the endpoint, and say so in the commit message so the taxonomy is reviewed alongside the code.

## Verb registry

The authoritative list of every verb in use across the core apps. A new verb belongs here in the same commit that introduces it: the [`audit-trail-completeness`](../.review/agents/audit-trail-completeness.md) review agent matches each endpoint's verb literal against this table and fails the commit when it finds no row, so an endpoint whose verb never reached the registry does not merge.

The match is on the exact string, which is the point — it catches the case where an endpoint invents a synonym for an operation the app already names, the drift that leaves a trail unfilterable because half the deletions are `trash` and half are `delete`. Being in the table makes a verb known, not correct; whether it is the right verb for the operation is still a judgement the taxonomy check and the reviewer make.

Unless marked, a verb is emitted from an endpoint in that app's v1 Ninja API module. A † marks a non-request caller — a Celery task or management command inside a [`with_system_activity`](#audited-scope-for-non-request-callers) scope — where the same verb often has a second emitting site. A verb with two entries is emitted from both, which is deliberate for the federation operations that are reachable as an API call and as an operator command alike.

To check the table against the tree, walk the AST for `log_activity` / `with_system_activity` calls and compare the constant first argument or `verb=` keyword; a plain grep for `verb="` misses the positional `with_system_activity` sites and picks up test fixtures.

### `activity`

| Verb | Emitted by |
|---|---|
| `activity.changelog.list` | `list_change_logs` |
| `activity.digest.accept` | `accept_activity_days` † |
| `activity.digest.seal` | `seal_activity_days` † |
| `activity.history.restore_performers` | `restore_performer_keys` † |
| `activity.history.seal` | `seal_audit_history` † |
| `activity.rollback` | `rollback_change_endpoint` |
| `activity.rollback.bulk` | `rollback_bulk_endpoint` |

### `annotations`

| Verb | Emitted by |
|---|---|
| `annotations.annotation.create` | `create_annotation` |
| `annotations.annotation.delete` | `delete_annotation` |
| `annotations.annotation.list` | `list_annotations` |
| `annotations.annotation.mine` | `list_my_annotations` |
| `annotations.annotation.update` | `update_annotation` |
| `annotations.annotation_set.list` | `list_recording_annotation_sets` |
| `annotations.annotator.list` | `list_export_annotators` |
| `annotations.code.create` | `create_code` |
| `annotations.code.delete` | `delete_code` |
| `annotations.code.list` | `summarise_recording_codes` |
| `annotations.code.update` | `update_code` |
| `annotations.event.create` | `create_event` |
| `annotations.event.delete` | `delete_event` |
| `annotations.event.list` | `list_events` |
| `annotations.event.mine` | `list_my_events` |
| `annotations.event.update` | `update_event` |
| `annotations.export` | `export_annotations` |
| `annotations.export.types` | `list_export_types` |
| `annotations.interruption.create` | `create_interruption` |
| `annotations.interruption.delete` | `delete_interruption` |
| `annotations.interruption.list` | `list_interruptions` |
| `annotations.interruption.mine` | `list_my_interruptions` |
| `annotations.interruption.update` | `update_interruption` |
| `annotations.label.create` | `create_label` |
| `annotations.label.delete` | `delete_label` |
| `annotations.label.list` | `list_labels` |
| `annotations.label.mine` | `list_my_labels` |
| `annotations.label.update` | `update_label` |
| `annotations.orphans.purge` | `handle` † |
| `annotations.vocabulary.list` | `list_vocabularies` |

### `compute`

| Verb | Emitted by |
|---|---|
| `compute.analysis.run` | `_record_launch` † |
| `compute.derive.run` | `run_derive_job` † |
| `compute.reconstruction.run` | `run_reconstruction` † |

### `epicurrents`

| Verb | Emitted by |
|---|---|
| `epicurrents.access_rights.overcap_report` | `handle` † |
| `epicurrents.access_rights.purge` | `purge_expired_access_rights` † |
| `epicurrents.access_rights.weak_token_report` | `handle` † |
| `epicurrents.digests.rekey` | `handle` † |
| `epicurrents.grant_assessments` | `handle` † |
| `epicurrents.viewer_config.read` | `get_viewer_config` |
| `epicurrents.viewer_config.update` | `update_viewer_config` |

### `federation`

| Verb | Emitted by |
|---|---|
| `federation.grant.assess` | `handle` †, `record_assessment` † |
| `federation.grant.create` | `create_grant` †, `handle` † |
| `federation.grant.list` | `list_grants` |
| `federation.grant.renew` | `handle` †, `renew_grant` † |
| `federation.grant.revoke` | `handle` †, `revoke_grant` † |
| `federation.inbound.probe` | `deny`, `inbound_check_object` |
| `federation.peer.create` | `handle` †, `register_peer` † |
| `federation.peer.delete` | `delete_peer` † |
| `federation.peer.list` | `list_peers` |
| `federation.peer.read` | `get_peer` |
| `federation.peer.refresh_key` | `handle` †, `refresh_peer_key` † |
| `federation.peer.update` | `handle` †, `set_peer_display_name` †, `set_peer_trust` †, `update_peer` |
| `federation.remote.access` | `_record_federation_access` † |
| `federation.remote.read` | `_record_federation_read` † |

### `library`

| Verb | Emitted by |
|---|---|
| `library.catalogue.list` | `list_catalogue` |
| `library.collection.create` | `create_collection` |
| `library.collection.export` | `export_collection_to_dataset` |
| `library.collection.item.add` | `add_item` |
| `library.collection.item.list` | `list_items` |
| `library.collection.item.move` | `move_item` |
| `library.collection.item.remove` | `remove_item` |
| `library.collection.list` | `list_collections` |
| `library.collection.read` | `get_collection` |
| `library.collection.recordings.bulk_rename` | `bulk_rename_recordings` |
| `library.collection.restore` | `restore_collection` |
| `library.collection.trash` | `delete_collection` |
| `library.collection.update` | `update_collection` |
| `library.dataset.access.assess` | `assess_dataset_access` |
| `library.dataset.access.grant` | `grant_dataset_access` |
| `library.dataset.access.list` | `list_dataset_access_rights` |
| `library.dataset.access.revoke` | `revoke_dataset_access` |
| `library.dataset.access_report` | `handle` † |
| `library.dataset.annotation_sets.import` | `handle` † |
| `library.dataset.anonymity_report` | `handle` † |
| `library.dataset.lapsed_report` | `handle` † |
| `library.dataset.create` | `create_dataset` |
| `library.dataset.folder.create` | `create_dataset_folder` |
| `library.dataset.folder.delete` | `delete_dataset_folder` |
| `library.dataset.folder.list` | `list_dataset_folders` |
| `library.dataset.folder.update` | `update_dataset_folder` |
| `library.dataset.item.add` | `add_dataset_item` |
| `library.dataset.item.list` | `list_dataset_items` |
| `library.dataset.item.move` | `move_dataset_item` |
| `library.dataset.item.order` | `order_dataset_item` |
| `library.dataset.item.remove` | `remove_dataset_item` |
| `library.dataset.list` | `list_datasets` |
| `library.dataset.listing.clear` | `clear_public_listing` |
| `library.dataset.listing.read` | `get_public_listing` |
| `library.dataset.listing.set` | `set_public_listing` |
| `library.dataset.member.approval.create` | `approve_dataset_member` |
| `library.dataset.member.approval.delete` | `withdraw_dataset_member_approval` |
| `library.dataset.member.subject.update` | `update_dataset_member_subject` |
| `library.dataset.member.veto` | `veto_dataset_member` |
| `library.dataset.pool.create` | `configure_dataset_pool` |
| `library.dataset.pool.delete` | `dissolve_dataset_pool` |
| `library.dataset.pool.read` | `get_dataset_pool` |
| `library.dataset.pool.update` | `update_dataset_pool` |
| `library.dataset.public.list` | `list_public_datasets` |
| `library.dataset.read` | `get_dataset` |
| `library.dataset.recording.list` | `browse_dataset` |
| `library.dataset.release` | `handle` † |
| `library.dataset.review.read` | `list_dataset_reviews` |
| `library.dataset.snapshot.create` | `create_dataset_snapshot` |
| `library.dataset.snapshot.list` | `list_dataset_snapshots` |
| `library.dataset.snapshot.read` | `get_dataset_snapshot` |
| `library.dataset.subject_schema.read` | `get_dataset_subject_schema` |
| `library.dataset.subject_schema.update` | `update_dataset_subject_schema` |
| `library.dataset.tag.add` | `tag_dataset_members` |
| `library.dataset.tag.remove` | `untag_dataset_members` |
| `library.dataset.trash` | `delete_dataset` |
| `library.dataset.update` | `update_dataset` |
| `library.purge` | `purge_deleted_library` † |
| `library.tag.create` | `create_tag` |
| `library.tag.delete` | `delete_tag` |
| `library.tag.item.add` | `tag_item` |
| `library.tag.item.list` | `list_tagged_items` |
| `library.tag.item.remove` | `untag_item`, `untag_object` |
| `library.tag.list` | `list_tags` |
| `library.tag.recording.list` | `list_recording_tags` |
| `library.tag.read` | `get_tag_detail` |
| `library.tag.update` | `update_tag` |

### `maintenance`

| Verb | Emitted by |
|---|---|
| `maintenance.closures.reapply` | `closures.reapply` † |
| `maintenance.configuration.read` | `get_configuration` |
| `maintenance.job.abandon` | `abandon_job` |
| `maintenance.job.approve` | `approve_job` |
| `maintenance.job.cancel` | `cancel_job` |
| `maintenance.job.create` | `create_job`, `request_configuration` |
| `maintenance.job.list` | `list_jobs` |
| `maintenance.job.log` | `get_job_log` |
| `maintenance.job.read` | `get_job` |
| `maintenance.job.reap` | `reap_stale_jobs`, `expire_approvals` † |
| `maintenance.job.rollback` | `rollback_job` |
| `maintenance.job.run` | `run_job` † |
| `maintenance.job.sync` | `spool.sync` † |
| `maintenance.job.verify` | `verify_job` |
| `maintenance.operation.list` | `list_operations` |
| `maintenance.package.create` | `upload_package` |
| `maintenance.package.delete` | `delete_package` |
| `maintenance.package.list` | `list_packages` |
| `maintenance.package.sync` | `packaging.reconcile` † |
| `maintenance.status.read` | `get_status` |

### `media`

| Verb | Emitted by |
|---|---|
| `media.download` | `download_media` |
| `media.list` | `list_media` |
| `media.purge` | `purge_deleted_media` † |
| `media.read` | `get_media_detail` |
| `media.trash` | `delete_media` |
| `media.update` | `patch_media` |
| `media.upload` | `upload_media` |

### `notifications`

| Verb | Emitted by |
|---|---|
| `notifications.subscription.create` | `subscribe` |
| `notifications.subscription.delete` | `unsubscribe` |
| `notifications.subscription.purge_stale` | `send_push_to_user` † |

### `recordings`

| Verb | Emitted by |
|---|---|
| `recordings.access.assess` | `assess_recording_access` |
| `recordings.access.list` | `list_recording_access` |
| `recordings.access.revoke` | `revoke_recording_access` |
| `recordings.annotations.list` | `list_recording_annotations` |
| `recordings.attachments.list` | `list_attachments` |
| `recordings.channel.check` | `check_channels` |
| `recordings.channel_map.list` | `list_channel_maps` |
| `recordings.deidentification_report` | `handle` † |
| `recordings.download` | `download_recording`, `_serve_version_file` |
| `recordings.download.signal` | `read_version_signal` |
| `recordings.download.slice` | `slice_recording` |
| `recordings.files.sweep` | `handle` † |
| `recordings.import` | `_run_job` † |
| `recordings.job.list` | `list_recording_jobs` |
| `recordings.job.update` | `update_recording_jobs` |
| `recordings.list` | `list_recordings` |
| `recordings.metadata.refresh` | `handle` † |
| `recordings.process` | `process_recording` † |
| `recordings.purge` | `purge_deleted_recordings` † |
| `recordings.purge_dataset` | `handle` † |
| `recordings.read` | `recording_detail` |
| `recordings.read.slice` | `recording_detail_slice` |
| `recordings.set_mains` | `bulk_set_mains` |
| `recordings.stored_hash.backfill` | `handle` † |
| `recordings.status` | `recording_status` |
| `recordings.submission.file.accept` | `submit_file` |
| `recordings.submission.file.reject` | `submit_file` |
| `recordings.submission.ingest` | `ingest_pooled_submissions` † |
| `recordings.submission.pool.list` | `list_submission_pools` |
| `recordings.submission.profile.list` | `list_submission_profiles` |
| `recordings.submission.purge` | `ingest_pooled_submissions` † |
| `recordings.trash` | `delete_recording` |
| `recordings.update` | `update_recording` |
| `recordings.upload` | `upload_recording` |
| `recordings.upload.reject` | `upload_recording` |
| `recordings.upload_extension.list` | `list_upload_extensions` |
| `recordings.upload_policy.read` | `get_upload_policy` |
| `recordings.variant.list` | `list_recording_variants` |
| `recordings.version.list` | `list_recording_versions` |

### `user`

| Verb | Emitted by |
|---|---|
| `user.2fa.backup.regenerate` | `regenerate_backup_codes` |
| `user.2fa.confirm` | `confirm_enrolment` |
| `user.2fa.disable` | `disable` |
| `user.2fa.enroll` | `start_enrolment` |
| `user.2fa.read` | `get_status` |
| `user.account.2fa.reset` | `reset_account_two_factor` |
| `user.account.create` | `create_account` |
| `user.account.erase` | `_scrub_only` †, `handle` † |
| `user.account.groups.set` | `set_account_groups` |
| `user.account.invite.resend` | `resend_account_invitation` |
| `user.account.list` | `list_accounts` |
| `user.account.password.set` | `set_account_password` |
| `user.account.read` | `get_account` |
| `user.account.update` | `update_account` |
| `user.agreement.accept` | `accept_agreement_endpoint` |
| `user.agreement.publish` | `publish_agreement` (command) |
| `user.agreement.read` | `agreement_endpoint` |
| `user.group.create` | `create_group` |
| `user.group.delete` | `delete_group` |
| `user.group.list` | `list_groups`, `list_group_details` |
| `user.group.members.set` | `set_group_members` |
| `user.group.update` | `rename_group` |
| `user.login` | `login_endpoint`, `login_two_factor_endpoint`, `oidc_callback` |
| `user.login.challenge` | `login_endpoint` |
| `user.login.initiate` | `oidc_start` |
| `user.logout` | `logout_endpoint` |
| `user.password.change` | `change_password_endpoint` |
| `user.password.reset.confirm` | `confirm_password_reset` |
| `user.password.reset.request` | `request_password_reset` |
| `user.preferences.read` | `get_preferences` |
| `user.preferences.update` | `put_preferences` |
| `user.profile.read` | `me_endpoint` |
| `user.profile.update` | `update_profile_endpoint` |
| `user.role.list` | `list_role_providers` |
| `user.search` | `search_users` |
| `user.superuser.activate` | `handle` † |
| `user.superuser.deactivate` | `handle` † |
| `user.superuser.demote` | `handle` † |
| `user.superuser.promote` | `handle` † |
| `user.superuser.reset_2fa` | `handle` † |
| `user.superuser.set_email` | `handle` † |
| `user.superuser.set_password` | `handle` † |

Project and plugin verbs are not listed here. They live in `projects/<name>/README.md` or `plugins/<name>/README.md`, per the segregation rule that keeps a project's surface documented with the project, and a project is expected to leave this repository once it is finished — a core-side list of them would go stale the first time one did. They follow the same taxonomy with the project or plugin name as the leading segment.

For those verbs to be enforced rather than merely written down, the README needs a section headed exactly `Verb registry` or `Audit verbs`, with the verbs inside it. The review agent matches only within such a section, and only on that exact title: a verb named anywhere else in a README cannot be distinguished from one proposed in an open TODO or given as an example of the naming pattern, and treating those as registrations would pass an unregistered verb. A project that carries no such section, or no README at all, has its verbs reported as unchecked rather than enforced.

## Manual recording — for non-API code paths

Code outside an audited scope (Celery tasks or management commands that haven't opened `with_system_activity`, signal handlers on non-tracked events) bypasses the auto-signal. The preferred path is to wrap the operation in `with_system_activity` (see above) and use the helpers below for the bulk-write subset that signals don't cover. Helpers in [audit.py](audit.py):

| Helper | When |
|---|---|
| `record_api_activity(request, verb, ...)` | Endpoint wants a custom `verb` or extra `metadata` on the parent Activity row. Returns the Activity. |
| `log_activity(verb, target=..., metadata=...)` | Endpoint wants to override the middleware default on the live Activity row (see above). |
| `record_create_change(actor=..., obj=..., activity=..., project=...)` | Manually log a creation. |
| `record_modify_change(actor=..., obj=..., before_state=..., activity=..., project=...)` | Manually log a modification with a captured before-state. |
| `record_delete_change(actor=..., obj=..., before_state=..., activity=..., project=...)` | Manually log a deletion. |

`before_state` must be obtained from `serialize_instance(obj)` *before* the write (the signal can't reach across function boundaries).

## Suppression mechanism

```python
from activity.request_context import set_change_logging_suppressed, reset_change_logging_suppressed

token = set_change_logging_suppressed(True)
try:
    # bulk writes that should not produce ObjectChangeLog entries
    ...
finally:
    reset_change_logging_suppressed(token)
```

The token is per-`ContextVar`-scope so nested suppress blocks compose correctly. Two production uses:

- **Rollback execution** in [audit.py](audit.py) — the restoring `save()` would otherwise fire the auto-signal and write a MODIFY entry. Suppression silences that path; `rollback_change` writes its own `ACTION_ROLLBACK` entry, so the change is logged with the correct action type and only once. A hard delete on a CREATE rollback is not suppressed, so its cascade is recorded; the deleted object carries `_audit_recorded_by_rollback`, which keeps the signal from writing a second entry for it.
- `_save_edf_results` in [recordings/tasks.py](../recordings/tasks.py) — annotations created from an EDF parse are pre-existing data, not user-driven changes.

Project code can use suppression for the same reason: bulk import, fixture loading, or any path where the audit row would be noise.

## Soft archive of `Activity`

The `archive_old_activity` Celery task ([tasks.py](tasks.py)) marks Activity rows older than `ACTIVITY_ARCHIVE_AFTER_DAYS` (default 90) as archived. Archived rows stay in the database — they're hidden from `Activity.objects` but accessible via `Activity.including_archived`.

| Setting | Default | Effect |
|---|---|---|
| `ACTIVITY_ARCHIVE_AFTER_DAYS` | `90` | Archive cutoff. Set to `0` to disable archiving entirely. |

Scheduled by [Celery Beat](../epicurrents/settings/common.py) under `archive-old-activity`, runs every 24 h. Rows are archived in batches of 1 000 to keep lock windows small.

`ObjectChangeLog` rows are **never** archived. They are the permanent audit trail and rolling them up would defeat the rollback guarantee.

## Periodic integrity check

The `verify_audit_integrity` Celery task ([tasks.py](tasks.py)) runs daily and proactively walks the audit trail looking for tamper. Three phases share one task invocation:

1. **Chain verification.** For every `content_type` that has any row, the task calls `verify_chain`, then verifies each row outside the chain (v1, v2) on its own, and emits security events for any anomaly: `audit.chain_break` (content tamper or link break), `audit.chain_gap` (missing `sequence_no`), `audit.genesis_invalid` (lifted shard), `audit.unchained_row_invalid` (a row outside the chain that does not verify, or is unkeyed past the floor), `audit.hash_key_missing` (key version absent from `settings.ACTIVITY_HASH_KEYS`) and `audit.verification_error` (any other error in one shard, which no longer stops the walk for the rest). Through S-H8 only shards with v3 rows were walked, so a shard rewritten as v1 rows left the check entirely (0b-02). Rows are streamed, so memory does not grow with the largest shard (0b-17).
2. **Derived-state recompute.** For each row in a sliding window (`ACTIVITY_DERIVED_CHECK_WINDOW_DAYS`, default 7) with a non-empty `extra_payload`, the task calls `verify_derived_state` and emits `audit.derived_state_mismatch` per diverging digest. Older rows are covered by chain verification (which catches tampering with the stored digest); the recompute layer additionally catches tampering with the *dependent* rows the digest covers and is bounded to recent rows because the digester cost is per-row.
3. **Activity digests.** Every sealed day of `Activity` rows is recomputed; see [activity digests](#activity-digests).

Clean runs log a single INFO line. Anomalies emit one `epicurrents.security` WARNING per class via `log_security_event`, plus a WARNING summary line at end-of-run. The event-type set is enumerated in [epicurrents/security_log.py](../epicurrents/security_log.py) and pinned by the security-log taxonomy test. SIEM rules pivot on `security_event_type=audit.*`.

The function is also callable directly for ad-hoc forensics: `python manage.py shell` → `from activity.integrity_check import run_integrity_check; run_integrity_check(derived_window_days=30)`.

## Activity digests

`Activity` rows are the only record of reads, downloads and logins, and a single row carries no hash. Every six hours `seal_activity_days` takes each finished UTC day that has no digest, 24 hours after it ended, and writes an `ActivityDigest` over its rows ([digests.py](digests.py)). The write is audited, so the count and the digest stand in an `ObjectChangeLog` row of the shard `activity.activitydigest`: inside the hash chain, and published with its head where [anchoring](#chain-head-anchoring) is on. `verify_audit_integrity` recomputes every sealed day against that row and reports `audit.activity_digest_mismatch` for a day whose rows were changed, removed or added since, `audit.activity_digest_missing` for days nothing sealed, and `audit.activity_digest_late` for days sealed more than two days after they were due.

- **It names the day, not the row.** Equal counts mean a row was changed, unequal ones that rows were added or removed. A backup from around that day shows which.
- **It vouches from the seal on.** A row changed in the day or two before is not detected, and the first run after an upgrade seals the whole history as it finds it. A chain over the table would close that window, but every request would wait for its tail.
- **Without anchoring, it holds against a writer who cannot delete change-log rows.** Forging a seal takes the key, but a chain does not show that its newest rows were cut off. A database writer can remove the seals from a changed day on, and the platform then seals those days again, as it finds them, under the real key. The date of the new seals gives that away as a late seal, unless the day was sealed within the last two days. Removing the whole shard does not: it reads as a first run, and only the anchors contradict it.
- **Accepting a day.** A day can fail with nobody tampering: a command that ran more than 24 hours past the end of its day fills in its row after the seal, a scheduler stands still, a database is restored from an older backup. `manage.py accept_activity_days 2026-03-05 [2026-03-09]` seals the days in that range that fail, as they are now, and the check compares with the new seal from then on. The first seal stays in the chain, and each acceptance is logged as `audit.activity_digest_accepted`. Look into the day first: what is accepted is no longer reported.
- **Every column is covered but `archived_at`**, which the archiving sets, and the metadata keys `email_digest`, `email_hash` and `query_hash`, which an erasure and `rekey_digests` remove. A command that changes old rows in any other way makes their days fail, so do not write one. Deleting a content type (`remove_stale_contenttypes`) clears it from the rows that targeted it and does the same; accept those days afterwards.
- **Cost.** Every sealed day is read on every run, about 90,000 rows a second when measured on PostgreSQL.

## Chain-head anchoring

[anchoring.py](anchoring.py) publishes the chain's heads to a receiver on the evidence host, so that a chain rewritten under a stolen `ACTIVITY_HASH_KEYS` contradicts something its forger cannot reach. A chain pins backwards, so one published head fixes every row behind it; what gets published is therefore the newest head of each shard, again and again, and the five-minute cadence of `publish_chain_anchor` is the window in which a rewrite goes uncontradicted. The receiver, its rules and the setup are in [examples/evidence-host/README.md](../examples/evidence-host/README.md#audit-chain-anchors); the design is Phase 7 of [the intrusion-detection note](../docs/engineering-notes/intrusion-detection-design.md).

Each run asks the receiver for the heads it holds, and builds a bundle carrying every chained shard, by `app_label.model`, with its newest `sequence_no` and `after_hash` and with `prior`: the hash the chain holds now at the receiver's anchored point, or null if the chain no longer reaches it. Unchanged shards are included, so that an absent shard means a deleted one. The run compares the two itself and logs `audit.anchor_mismatch` for each shard that disagrees, then signs the canonical JSON of the bundle with Ed25519 and posts it; the receiver makes the same comparison and alarms from the evidence host. `mismatches` here and `compare` in the receiver are the same function written twice, because the receiver imports nothing from the platform, and a test holds them to the same answers.

- **`after_hash`, not the payload.** Subject erasure rewrites a row's payload and leaves `after_hash` as it was, so an erasure never trips an anchor.
- **Nothing is kept locally.** The heads to answer come from the receiver on every run, so there is no anchoring state on the application host for an attacker to edit.
- **A separate key.** The signing key is not an HMAC key of the chain. It is a compose secret mounted into the celery container only, never a `.env` value, which every container receives.
- **Runs do not overlap.** A cache lock keeps a second run from answering the same anchor as the first, which the receiver would report as `prior_unconfirmed`.
- **Failures are reported, never raised.** A run that cannot publish logs `audit.anchor_publish_failed` with a `reason` and no URL or credential.

What it does not do: host root can read the anchoring key as well as the hash keys, and can change the code that reports the chain, so the live comparison catches a forger who rewrote rows and not one who also rewrote the reporter. Published heads cannot be withdrawn, which is what `verify_anchors` relies on when run against the export on a database restored elsewhere. A database restored from an older backup reports `chain_shortened` for every shard written since the dump, exactly as deleting those rows would.

## Settings consumed

| Variable | Default | Source | Notes |
|---|---|---|---|
| `ACTIVITY_ARCHIVE_AFTER_DAYS` | `90` | `.env` / `epicurrents/settings/common.py` | `0` to disable Activity archive. |
| `ACTIVITY_ANCHOR_ENABLED` | `False` | set by [the anchoring overlay](../examples/evidence-host/docker-compose.anchor.yml) | Switches on `publish_chain_anchor`. |
| `ACTIVITY_ANCHOR_URL` | `""` | `.env`, passed to celery by the overlay | The receiver behind the evidence host's Caddy, ending in `/anchors`. |
| `ACTIVITY_ANCHOR_KEY_FILE` | `/run/secrets/activity_anchor_key` | `epicurrents/settings/common.py` | The signing key; where the overlay mounts it. |
| `ACTIVITY_ANCHOR_PASSWORD_FILE` | `/run/secrets/anchor_shipper_password` | `epicurrents/settings/common.py` | The shipping credential; where the overlay mounts it. |
| `ACTIVITY_ANCHOR_PROXY_URL` | `""` | the overlay, from `TAILNET_PROXY_URL` | Outbound proxy to the tailnet; empty sends direct. |
| `ACTIVITY_HASH_UNKEYED_THROUGH` | unset | `.env` (shell-only) | Highest `ObjectChangeLog` id that may carry an unkeyed v1 hash or erased seal; past it a v1 row fails verification. `0` when the deployment was keyed from its first row, which `init_env` writes into a new `.env`; `audit_unkeyed_floor` prints the value. Once set, a row from before v4 rolls back only if `seal_audit_history` sealed it. Unset accepts every v1 row and raises `activity.W001`. See [Threat model](#threat-model). |
| `ACTIVITY_DERIVED_CHECK_WINDOW_DAYS` | `7` | `.env` / `epicurrents/settings/common.py` | Sliding-window length for the derived-state phase of `verify_audit_integrity`. `0` skips that phase. Chain verification is always full-scope. |
| `ACTIVITY_PATH_SKIP_LIST` | the health and readiness probes, the VAPID public key, the login-method discovery, the enabled plugins, the maintenance lock probe and the maintenance change token | `epicurrents/settings/common.py` | Exact-match paths that bypass `Activity`-row creation in `ApiActivityLoggingMiddleware`. Used for operational endpoints whose volume would drown the data-interaction signal. Per-endpoint policy in [`.review/exemptions/audit-trail-completeness.md`](../.review/exemptions/audit-trail-completeness.md). |
| `EPICURRENTS_PROJECT` | `""` | `.env` | Environment variable, not a Django setting. Read by `ApiActivityLoggingMiddleware` through `get_active_project()`; populates `Activity.project` on requests to `/project/api/`. |

## Project plugin extension points

Tracking is fully generic — project models are audited automatically:

- Any model under `projects.<name>` is included in the auto-signal coverage (the excluded models are `Activity`, `ObjectChangeLog`, `Session` and the two append-only logs; see `EXCLUDED_MODELS` and `EXCLUDED_LABELS` in [signals.py](signals.py)).
- API endpoints in `projects/<name>/urls.py` get their parent `Activity` row from the middleware and don't need to do anything else.
- The `project` field on both models is populated automatically when the request path contains `/project/api/`.

If a project model needs to be excluded from auto-logging (e.g. an ephemeral cache table that writes frequently), use the suppression helpers around its writes; don't extend `EXCLUDED_MODELS` directly.

Two registries exist for personal-data handling, both called from `AppConfig.ready()` (see [Subject erasure](#subject-erasure-gdpr-art-17)):

- `activity.erasure.register_subject_pii` — declare which of the project model's audited fields carry a user's personal data, so `erase_subject` scrubs them on an Art. 17 request.
- `activity.audit.register_masked_fields` — declare fields that must never reach the audit trail in the clear: credentials are masked with a keyed digest, personal data is registered with `withhold=True`. Registrations accumulate.

Field names in both are the **serialized attnames** `serialize_instance` writes, so a foreign key is `user_id` rather than `user`. Getting one wrong used to be free: a bad model label makes `erase_subject` skip the spec, a bad `owner_field` matches no rows, and a bad `pii_fields` entry is never found — all three leaving the erasure summary reporting zero for the model, which is what a legitimately clean run reports too. [activity/checks.py](checks.py) closes that with a Django system check validating every registration against the real model, so a typo fails `manage.py check` rather than surfacing as an unfulfillable erasure request months later.

A system check rather than a test because it runs after every app's `ready()` — it therefore covers whatever project and plugins a deployment has active, where a test under the platform test settings sees only the core registrations. One deliberate non-check: a field registered for both masking and erasure looks like dead configuration but is not, and `user.user` does it with `password` on purpose.

## Tests

```bash
pytest activity/tests/
```

Patterns to follow:

- **`test_audit.py`** — direct use of `record_*_change` helpers + `rollback_change`. Good model for testing audit coverage of new endpoints.
- **`test_api.py`** — `client.force_login(user)` + `post_json` (fixture in [conftest.py](../conftest.py)). Includes the pre-flight semantics of bulk rollback.
- **`test_anchor_receiver.py`** — loads the evidence host's receiver by path, and holds its comparison and the application's to the same answers.
- **`test_tasks.py`** — exercises `archive_old_activity`. Uses `_backdate` to set `created_at` on existing rows (regular `.save()` doesn't override `auto_now_add`; use `.update()` instead — see [signals.py](signals.py) gotcha below).

## Gotchas

- **`auto_now_add` cannot be overridden by `save()`.** Tests that need rows with old `created_at` values must use `Model.objects.filter(pk=...).update(created_at=...)` after creation. The `_backdate` helper in [test_tasks.py](tests/test_tasks.py) is the canonical example.
- **Signals fire only on API requests.** A `model.save()` from a management command writes no ObjectChangeLog entry by default. Wrap such writes with `record_*_change` if audit coverage is required, or run the command via the API instead.
- **`changes` is `null` on CREATE and DELETE entries.** The diff is only meaningful for MODIFY (and ROLLBACK, which is implemented as a MODIFY-shaped change). Filter accordingly when listing.
- **Rollback of a CREATE is destructive.** It deletes the object, and the cascade with it (recorded, and refused where it reaches a row owning a file). The deletion is itself logged as ROLLBACK with `before_state` capturing the deleted fields, so "undo my rollback" works — but until the rollback-of-rollback runs, the object is gone from regular queries.
- **`Activity.project` ≠ `ObjectChangeLog.project` reliability.** When a request hits `/api/v1/...` (core, not project), both fields are empty. When a request hits `/project/api/v1/...`, both are set to `EPICURRENTS_PROJECT`. Don't filter the change log by `project` alone if your handler can be called from either path.
- **Direct DB writes (`.update()`, raw SQL, `bulk_create`) bypass the signals entirely.** This is sometimes desirable (the archive task uses `.update()` for exactly this reason) and sometimes a bug. If you write a Celery task that mutates user data, prefer per-row `.save()` so it gets logged.
