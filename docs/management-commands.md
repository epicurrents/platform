# Management commands

Index of the custom Django management commands available on the platform. This page is the index — for full options and worked examples, follow the cross-link per command to the relevant app README. Argument lists below are the ones the commands declare; `--help` is always authoritative.

## Running commands

All commands run inside the Docker stack. The helper script handles the invocation:

```bash
scripts/manage.sh <command> [args...]
```

A distribution carries it at its root, so run `./manage.sh <command> [args...]` there.

It's a thin wrapper around:

```bash
docker compose run --rm web python manage.py <command> [args...]
```

The exception is the three commands that write the vendored asset tree (`frontend/vendor/`): `vendor_pyodide`, `generate_compute_static` and `generate_static_leadfields`. Production mounts that tree into `web` read-only, so their examples below name the `vendor` service, which is the one container that has it writable — see [epicurrents/README.md](../epicurrents/README.md#vendored-browser-assets).

> **Always run management commands inside the Docker container, not on the host.** The host's local SQLite development database is different from the Docker stack's PostgreSQL. Running a command on the host while the Docker stack is up applies migrations or writes data to the wrong database and leaves the stack in a broken state.

Every command supports `--help`:

```bash
scripts/manage.sh <command> --help
```

This shows the full argument list with descriptions.

## Bootstrap and setup

Commands you run once when first deploying. After the stack is running, you usually don't need these again.

| Command | What it does | Example |
|---|---|---|
| `init_env` | Fill empty values in `.env` with generated secrets — `SECRET_KEY`, `BORG_PASSPHRASE`, `ADMIN_PASSWORD`, VAPID keypair, federation Ed25519 keypair. Never overwrites a value you've already set. Prints the names of the keys it filled, never the values. Creates `.env` from `.env.example` if missing.<br/>**Args:** `--force` (regenerate every secret regardless), `--output <path>` (write to a different file). | `scripts/manage.sh init_env` |
| `createadmin` | Create a superuser from `ADMIN_USERNAME` / `ADMIN_PASSWORD` / `ADMIN_EMAIL`. No-op when any superuser already exists. Run automatically by `entrypoint.sh` on first start. | `scripts/manage.sh createadmin` |
| `superuser <action> [username] [address]` | Manage superusers, which the account API no longer does: `list`, `promote`, `demote`, `deactivate`, `activate`, `set-email <address>`, `set-password` (prompts), `reset-2fa`. `promote` makes the account's password unusable, removes its second factor and external logins and ends its sessions. Refuses to leave no active superuser; a refusal or a no-op records nothing, and each write is audited and emits `admin.superuser_changed`. See [user/README.md → Superusers are managed from a shell](../user/README.md#superusers-are-managed-from-a-shell). | `scripts/manage.sh superuser promote alice` |
| `generate_vapid_keys` | Print a freshly-generated VAPID keypair to stdout for manual paste into `.env`. Use `init_env` instead for the normal bootstrap path. | `scripts/manage.sh generate_vapid_keys` |
| `vendor_pyodide` | Download the self-hosted Pyodide runtime and the wheel closure the viewer loads into `VENDOR_DIR`, refuse any file whose SHA-256 the committed pin does not record, and write a pruned lock for exactly what landed. Idempotent; run by both deploy scripts.<br/>**Args:** `--check` (verify an existing tree against the committed pin, download nothing), `--update-pin` (maintainers only: rewrite `epicurrents/pyodide-pin.json` from what upstream serves now), `--pyodide-version <v>`, `--package <name[==version]>` (repeatable, adds to the closure, needs `--update-pin`), `--output-dir <path>`, `--force`. | `docker compose --profile vendor run --rm --no-deps vendor python manage.py vendor_pyodide` |

Full detail: [epicurrents/README.md](../epicurrents/README.md#management-commands).

## Project lifecycle

Commands for activating, switching, or removing project plugins. Under production settings a project switch is refused unless `--allow-production` is passed; see [epicurrents/README.md → Project switching](../epicurrents/README.md#project-switching). **Stop the application services first** — the helper script [`scripts/switch_project.sh`](../scripts/switch_project.sh) automates the full switch sequence.

| Command | What it does | Example |
|---|---|---|
| `activate_project <name>` | Restore the project's archived tables back to live, run `migrate`. `EPICURRENTS_PROJECT` must equal `<name>`.<br/>**Args:** `--fresh` (clear migration history and start with empty tables; archived data preserved). | `scripts/manage.sh activate_project <project>` |
| `deactivate_project` | Rename live tables of the currently-active project to `_archived_<name>_*` so a different project can be activated. `EPICURRENTS_PROJECT` must match the currently-active project. | `scripts/manage.sh deactivate_project` |
| `remove_project_data <name>` | **Irreversibly** drop the project's archived tables, never those of a project whose name begins with `<name>_`. Prompts for confirmation unless `--yes` is given. `EPICURRENTS_PROJECT` is not required. | `scripts/manage.sh remove_project_data old_project --yes` |

Full detail: [epicurrents/README.md](../epicurrents/README.md#management-commands). For the recommended switch flow: [`scripts/switch_project.sh`](../scripts/switch_project.sh).

## Data operations

Day-to-day data management.

| Command | What it does | Example |
|---|---|---|
| `import_recordings <path> --username <user>` | Bulk import EDF/BDF files — and any format with a converter registered in `RECORDING_CONVERTERS` — from a directory tree.<br/>**Args:** `--pipeline <label>` (default `import`), `--structure {recursive,recursive-flat,flat}`, `--preserve-annotations`, `--modality <value>`, `--resume` / `--discard`, `--reprocess`. Supports resume after interruption. With `--modality psg`, annotation-only EDF files are read as hypnograms and paired with their studies by header rather than imported. | `scripts/manage.sh import_recordings /data/import --username alice --structure recursive-flat --preserve-annotations` |
| `index_dicom <directory> --user <user>` | Bulk-index DICOM files from a directory into the platform. Ships with the `dicom` plugin and is only available when that plugin is enabled.<br/>**Args:** `--dry-run`, `--resume`. | `scripts/manage.sh index_dicom /data/dicom --user alice` |
| `refresh_signal_metadata` | Re-derive `RecordingMeta`, `SignalInfo` and `Recording.stored_hash` from the recording files on disk, for every recording or one.<br/>**Args:** `--recording <hash>`, `--dry-run`. | `scripts/manage.sh refresh_signal_metadata --dry-run` |
| `backfill_stored_hash` | Compute `Recording.stored_hash` from the stored file for READY recordings that lack one, which is every recording processed before the field existed. Idempotent; FAILED and trashed recordings are never stamped; a missing file is reported and skipped.<br/>**Args:** `--dry-run`. | `scripts/manage.sh backfill_stored_hash --dry-run` |
| `release_dataset <dataset-hash>` | Run a release on a release-gated dataset: publish the members eligible under the monthly cadence (uploaded in month M, eligible from the start of M+2), as narrowed by the project's release selector, and record the run with its profile version, de-identification version range, k and m, sign-offs and assessment reference. Released members are dated by the run's month from then on.<br/>**Args:** `--as-of <YYYY-MM-DD>`, `--dry-run`, `--actor <username>`, `--profile-version <v>`, `--k <n>`, `--m <n>`, `--sign-off <user-pk>` (repeatable), `--assessment-reference <text>`, `--format {text,json}`. | `scripts/manage.sh release_dataset 0123ABCD... --dry-run` |
| `purge_dataset_recordings <sha256>...` | Withdraw members of release-gated datasets by the SHA-256 of the submitted file: unlink and delete every match, report `purged` or `not found` per hash. The report is the contributor's confirmation and the platform's only answer to whether a hash exists. Never touches the originals volume.<br/>**Args:** `--hashes-file <path>`, `--dataset <hash>`, `--dry-run`, `--format {text,json}`. | `scripts/manage.sh purge_dataset_recordings --hashes-file withdrawal.txt` |
| `deidentification_report` | Report, per READY recording, which de-identification pass wrote the stored file, whether its annotation text was kept, and the ingest privacy overrides sealed into its audit row, beside the running code's values; flags recordings behind the current pass and repeats each recording's `public_source`, the published dataset the author says it was taken from. Reads only; the artefact for a process record under EDPB Guidelines 02/2026 ¶ 41.<br/>**Args:** `--recording <hash>`, `--format {text,json}`. | `scripts/manage.sh deidentification_report --format json` |
| `backfill_canonical_labels` | Re-derive `SignalInfo.canonical_label` from raw labels. Idempotent; `signal_type` is never changed. Reports channels it could not classify.<br/>**Args:** `--dry-run`, `--batch-size <n>` (default 2000), `--show-unclassified`. | `scripts/manage.sh backfill_canonical_labels --show-unclassified` |
| `validate_originals` | Validate the recordings originals volume against the database. Read-only and metadata-only; the check a restore drill ends with.<br/>**Args:** `--json`, `--no-size-check`, `--expect-tier <mode>` (validate against a given originals-preservation mode instead of the current setting, e.g. when auditing a volume after a mode switch). | `scripts/manage.sh validate_originals --json` |

Full detail: [recordings/README.md](../recordings/README.md) for the recordings commands; [plugins/dicom/README.md](../plugins/dicom/README.md) for `index_dicom`.

## Compute and analysis

Server-side signal processing from [compute/](../compute/README.md). The `--input` / `--output` commands operate on files, not on stored recordings, so they can be run on operator-supplied data without touching the database. Model-based commands load weights from operator-supplied paths only — the platform ships the mechanism and the provisioning instructions, never the weights; see [compute/README.md → Integrating an ML model-analysis workflow](../compute/README.md).

| Command | What it does | Example |
|---|---|---|
| `compute_leadfield <montage>...` | Pre-compute and cache EEG lead field matrices for one or more standard MNE montages (`standard_1020`, `biosemi64`, etc.) so the browser-side source-localisation script doesn't have to redo the forward solution.<br/>**Args:** `--grid-resolution-mm <mm>` (default 7.5), `--n-orient {1,3}` (default 1 = fixed), `--sphere-radius-m <r>`, `--sphere-center-m <x> <y> <z>`, `--force` (replace an existing cached entry). | `scripts/manage.sh compute_leadfield standard_1020 biosemi64 --n-orient 3` |
| `generate_static_leadfields <montage>...` | Generate static, content-addressed lead-field blobs plus a manifest for PWA caching. Same geometry arguments as `compute_leadfield`, plus `--output-dir <path>`. | `docker compose --profile vendor run --rm --no-deps vendor python manage.py generate_static_leadfields standard_1020` |
| `generate_compute_static` | (Re)generate every compute static asset (lead fields, …) for service-worker caching in one go. | `docker compose --profile vendor run --rm --no-deps vendor python manage.py generate_compute_static` |
| `eeg_clean --input <edf> --output <edf>` | Clean EEG with ICLabel ICA component removal and/or autoreject bad-channel repair.<br/>**Args:** `--method {iclabel,ransac,both}` (default `iclabel`), `--montage <name>` (default `standard_1020`), `--n-components <n>` (default 15), `--prob-threshold <p>`, `--epoch-seconds <s>` (default 2.0). | `scripts/manage.sh eeg_clean --input in.edf --output out.edf --method both` |
| `sleep_stage --input <edf> --output <csv>` | YASA sleep staging, with optional spindle and slow-wave detection, after 10-20 remontaging.<br/>**Args:** `--eeg <derivation>` (default `C4-M1`), `--eog`, `--emg`, `--age`, `--male {0,1}`, `--spindles`, `--slow-waves`, `--events-output <path>`. | `scripts/manage.sh sleep_stage --input night.edf --output stages.csv --spindles` |
| `braindecode_score --input <edf> --output <csv> --sfreq <hz>` | Score an EEG recording with a braindecode model and write per-window scores. Requires the explicit `--noncommercial` acknowledgement, matching the `EPICURRENTS_NONCOMMERCIAL_USE` declaration for licence-restricted models.<br/>**Args:** `--repo-id` / `--checkpoint` / `--arch` / `--random-init` (model source), `--n-chans`, `--channels`, `--window-seconds`, `--n-times`, `--hop-seconds` (default 1.0), `--n-outputs` (default 2), `--output-type {logits,probs,raw}`, `--normalization {none,zscore,percentile,exp_moving}`, `--notch`, `--positive-index`, `--threshold` (default 0.5), `--noncommercial`. | `scripts/manage.sh braindecode_score --input in.edf --output scores.csv --sfreq 256 --checkpoint /models/model.pt --noncommercial` |

Full detail: [compute/README.md](../compute/README.md) and the per-model READMEs under `compute/`.

## Recovery, audit and access

| Command | What it does | Example |
|---|---|---|
| `rollback_change <change_id> --user-id <id>` | Roll back a single `ObjectChangeLog` entry. Host-side equivalent of the rollback API; useful during incident recovery when the API is offline. The user must satisfy the same permission rules as the API. | `scripts/manage.sh rollback_change 142 --user-id 1` |
| `verify_audit_integrity` | Walk every audit chain and recompute the derived-state digests of the recent window — the same check the daily beat task runs. Prints the summary as JSON; exits non-zero on any anomaly, so a maintenance job running it reads as failed. Also registered as the `activity.verify_audit_integrity` maintenance operation.<br/>**Args:** `--derived-window-days <n>` (0 skips the derived phase; default `ACTIVITY_DERIVED_CHECK_WINDOW_DAYS`). | `scripts/manage.sh verify_audit_integrity` |
| `audit_unkeyed_floor` | Print the `ACTIVITY_HASH_UNKEYED_THROUGH` value for this audit trail: the highest row id hashed or sealed under the unkeyed v1 algorithm, or `0`. Run once after upgrading, before anyone could have written to the database unobserved, and put the value in `.env`. Writes nothing. | `scripts/manage.sh audit_unkeyed_floor` |
| `seal_audit_history` | Write a keyed `legacy_seal` on every change-log row written before hash v4 that still verifies, and on every row erased under the v1 or v2 seal, so older rows keep verifying and rolling back once `ACTIVITY_HASH_UNKEYED_THROUGH` is set. Run once after upgrading, after `rekey_digests` and before `audit_unkeyed_floor` ([upgrade order](operations.md#upgrade-from-03-to-04)). `--dry-run` counts. Rows that fail verification are reported and left unsealed. With the floor set it seals nothing. |
| `restore_performer_keys` | Write back the performer key that change rows of an account erased or deleted before the key was kept lost, where the row's own hash or erased seal names it, trying every key no live account holds. Rows none verifies are counted and left alone. Run once after upgrading, before `rekey_digests` and with the floor unset ([upgrade order](operations.md#upgrade-from-03-to-04)).<br/>**Args:** `--dry-run` (count only), `--user-id <n>` (a deleted account's key to try first; repeatable), `--seal` (seal the older rows it restores under the current key; refused while `ACTIVITY_HASH_UNKEYED_THROUGH` is set). | `scripts/manage.sh restore_performer_keys` |
| `rekey_digests` | Recompute every annotation's `content_hash` under `DIGEST_KEY`, scrub change-log values of withheld fields that rows written before still hold (a scrubbed row can no longer be rolled back), and remove the unkeyed `query_hash` / `email_hash` from older Activity rows. Run once after upgrading, after `restore_performer_keys`, and after changing the key, a restore, or a move to `withhold=True`. A row that holds such a value but does not verify is left unscrubbed and counted. <br/>**Args:** `--dry-run` (count only), `--no-scrub` (recompute the digests, leave the change log), `--scrub-unverified` (scrub the rows that do not verify too, unsealed, once the alarm is investigated). | `scripts/manage.sh rekey_digests` |
| `rotate_activity_hash_key` | Bump `ACTIVITY_HASH_KEY_CURRENT` in `.env` to the next key version of the audit-chain HMAC. Refuses if the next version is not yet present in settings, so the key is announced before it is used.<br/>**Args:** `--target-version <n>`, `--env-file <path>` (default `.env`). | `scripts/manage.sh rotate_activity_hash_key` |
| `explain_access <model> <object_id> [username]` | Print the read-access resolution path for an object and a user or share token — superuser fast-path, direct `AccessRight` row, or which registered extension granted, with the `apply_middleware` outcome and the contextual assessment recorded on a winning direct row. The permission debugger.<br/>**Args:** `--share-token <token>` instead of a username. | `scripts/manage.sh explain_access recordings.recording 42 alice` |
| `overcap_grants` | List the active access rights the delegation cap would refuse today, each with its reasons: `beyond_giver:<field>` (the giver's own rows no longer cover it, raw given by a de-identified giver included), `giver_may_not_share`, `federated_write_or_share` and `untrusted_peer`. Run once after the upgrade that capped every grant surface, and after revoking a delegate. Rows are named by id, objects by public hash, givers by account id and targets by kind. Reads only; nothing is revoked.<br/>**Args:** `--format {text,json}`. | `scripts/manage.sh overcap_grants` |
| `lapsed_dataset_members` | List the dataset memberships that convey read to nobody because their adder may no longer share the member, and separately those that convey only because their adder is a superuser who did not author the member. Run once after the upgrade that added `DatasetItem.added_by` (migration `library.0008`), and whenever a dataset's reach is in question. Names datasets by hash, members by type and public hash, adders by account id. Reads only.<br/>**Args:** `--format {text,json}`. | `scripts/manage.sh lapsed_dataset_members` |
| `check_stored_recordings` | Re-read every stored EDF/BDF file and report, by recording hash, what an older de-identification pass left: `layout` (length disagrees with the header), `text` (annotation text in a file recorded as stripped), `unnamed` (annotation lists in a sample signal) and `times` (file times not the epoch). Run once after the upgrade to de-identification pass version 11. A reported file needs its author to upload it again.<br/>**Args:** `--format {text,json}`, `--reset-file-times` (set stored files' times to the epoch; the only write). | `scripts/manage.sh check_stored_recordings` |
| `purge_orphaned_annotations` | Count the annotations whose media file, DICOM study or other target has been deleted, which releases before 0.4.0 left behind. Removes nothing without `--delete`, and never those on a model that declares no annotation relations, which it lists apart.<br/>**Args:** `--delete`. | `scripts/manage.sh purge_orphaned_annotations` |
| `sweep_recording_files` | List the files in `RECORDINGS_UPLOAD_PATH` that no recording accounts for, such as the upload an ingest left when its worker was killed. Removes nothing without `--delete`; after a database restore the list can hold recordings uploaded since the backup.<br/>**Args:** `--delete`, `--min-age-hours <n>` (default 24, at least 1). | `scripts/manage.sh sweep_recording_files` |
| `weak_share_tokens` | List the active share tokens shorter than a generated one, which the platform did not generate and may be guessable (2d-03): typed before tokens were generated, or made by a project without `new_share_token()`. Each row gives the row, the object's type and public hash, the giver's account id, the token's length, whether it reads raw, and whether the public dataset listing names a dataset by it (its value is published by design, and revoking it unlists the dataset). Never prints a value. Reads only; revoke each listed link and create a new one, which changes the link for everyone it was sent to. `--format json` for the rows. |
| `grant_assessments` | List every active grant with the state of its sharer's contextual assessment: `none`, `current`, `stale` (older than the cut-off) or `reprocessed` (a recording it covers was written by the de-identification pass after the assessment). Each grant also counts how many of the recordings it covers are recorded as taken from a published dataset. The six-monthly sweep and the after-incident step under EDPB Guidelines 02/2026 ¶ 42 and 88; targets are named by kind and pk. Opens with the currency of the platform's own assessment: the guidelines version, the last full review and the next one due. Reads only.<br/>**Args:** `--older-than <days>` (default 183), `--due` (only stale and reprocessed), `--format {text,json}`. | `scripts/manage.sh grant_assessments --due` |
| `access_review` | The periodic access review: every account with its tier, sign-in means, last sign-in, groups, affiliations and project roles; superuser and staff request counts over the window; and the accounts and groups created, deleted or changed in tier, activation or membership in it. Flags active accounts that never signed in or have not since the window opened. Reads only; the run is recorded with counts and no names.<br/>**Args:** `--days <n>` (default 92), `--since YYYY-MM-DD`, `--format {text,json}`, `--output <path>`. | `scripts/manage.sh access_review --output review-2026-Q4.txt` |
| `erase_user <username>` | GDPR Art. 17 account erasure: unlink owned recording/media files, flush the user's sessions, delete the account (cascading to owned data), and scrub the subject's personal data from the audit trail. Prints an inventory without `--yes`.<br/>**Args:** `--yes` (perform the erasure), `--user-id <pk>` (scrub-only mode for an account already deleted through another path). | `scripts/manage.sh erase_user alice --yes` |
| `export_user` | GDPR Art. 15 subject-access export for one user, as text or JSON, to stdout or a file.<br/>**Args:** `--username <name>` or `--user-id <pk>`, `--format {text,json}` (default `text`), `--output <path>`. | `scripts/manage.sh export_user --username alice --format json --output alice.json` |

Full detail: [activity/README.md](../activity/README.md), [epicurrents/README.md](../epicurrents/README.md) for `explain_access`, [user/README.md → Access review](../user/README.md#access-review), and [user/README.md → Account erasure](../user/README.md#account-erasure-gdpr-art-17).

## Federation

Peer and grant management for the tailnet federation layer. The `--user` / `--giver` / `--actor` arguments name the local account the action is audited under.

| Command | What it does | Example |
|---|---|---|
| `federation_add_peer --url <url>` | Register a federated peer by URL and fetch its public key. The peer is created **untrusted**.<br/>**Args:** `--display-name <name>`, `--user <username>`. | `scripts/manage.sh federation_add_peer --url https://peer.example --display-name "Peer"` |
| `federation_trust_peer --peer <id>` | Set a peer's trust flag. `--fingerprint <fp>` enforces the out-of-band key check before trusting.<br/>**Args:** `--fingerprint`, `--untrust`, `--user`. | `scripts/manage.sh federation_trust_peer --peer 3 --fingerprint SHA256:…` |
| `federation_check_peer` | Check reachability, TLS, key, and mutual trust with a peer.<br/>**Args:** `--peer <id>` or `--url <url>`, `--timeout <s>` (default 10), `--no-probe`. | `scripts/manage.sh federation_check_peer --peer 3` |
| `federation_refresh_peer_key --peer <id>` | Re-fetch and store a peer's public key from its well-known URL — the receiving side of a peer's key rotation.<br/>**Args:** `--user`. | `scripts/manage.sh federation_refresh_peer_key --peer 3` |
| `federation_list_peers` | List federated peers: id, URL, trust state, key fingerprint. | `scripts/manage.sh federation_list_peers` |
| `federation_grant --peer <id> --giver <username>` | Grant a peer (optionally one remote user) read access to an object, capped by what the giver holds on it. De-identification is on by default for federated grants.<br/>**Args:** `--recording <hash>` (the 32-character hash from the recording's URL, or its `content_hash`) or `--content-type <app.model> --object-id <id>`, `--remote-user <sub>`, `--no-apply-middleware` (serve raw bytes — a deliberate cross-controller disclosure), `--include-media` (media files go to the peer unchanged; required for a media file, and what lets a dataset grant carry its media), `--expires <datetime>`. | `scripts/manage.sh federation_grant --peer 3 --giver alice --recording <hash>` |
| `federation_list_grants` | List federation grants: peer, remote user, target, expiry.<br/>**Args:** `--giver <username>`. | `scripts/manage.sh federation_list_grants` |
| `federation_renew_grant --grant-id <id>` | Set a grant's expiry, or clear it with `--no-expiry`.<br/>**Args:** `--expires <datetime>`, `--no-expiry`, `--actor <username>`. | `scripts/manage.sh federation_renew_grant --grant-id 7 --expires 2027-01-01` |
| `federation_assess_grant --grant-id <id>` | Record the giver's contextual assessment on a federation grant (a reference and the date it was made or re-run), or clear it. `federation_grant` accepts the same pair at creation as `--assessment-reference` / `--assessment-date`.<br/>**Args:** `--reference <ref>` with `--date <YYYY-MM-DD>`, or `--clear`; `--actor <username>`. | `scripts/manage.sh federation_assess_grant --grant-id 7 --reference DPIA-2026-04 --date 2026-09-01` |
| `federation_revoke_grant --grant-id <id>` | Revoke a federation grant.<br/>**Args:** `--actor <username>`. | `scripts/manage.sh federation_revoke_grant --grant-id 7` |
| `mount_federation_fs <mountpoint> --user-id <id>` | Mount a read-only FUSE virtual filesystem exposing federated recordings as ordinary local files for the given local user. Requires `fusepy` (in requirements.txt) and `libfuse2` (in the Dockerfile). Inside Docker the container needs `--cap-add SYS_ADMIN --device /dev/fuse`.<br/>**Args:** `--foreground` (don't daemonize), `--debug` (verbose FUSE logging), `--no-threads` (single-threaded; useful for debugging). | `scripts/manage.sh mount_federation_fs /mnt/fed --user-id 1 --foreground` |
| `rotate_federation_keys` | Generate a new Ed25519 federation keypair and (optionally) rewrite `.env`. Prints to stdout by default for review.<br/>**Args (mutually exclusive):** `--announce` (phase 1 of overlap rotation — writes the new pair to `FEDERATION_*_KEY_NEXT`, current key keeps signing), `--promote` (phase 2 — moves NEXT into current and clears NEXT), `--apply` (emergency one-step replacement, breaks outbound traffic until every peer refreshes). Also `--env <path>` to target a non-default `.env`.<br/>Recommended flow: `--announce` → wait for peer refreshes → `--promote`. See [federation/README.md](../federation/README.md#key-rotation) for details. | `scripts/manage.sh rotate_federation_keys --announce` |

Full detail: [federation/README.md](../federation/README.md#management-commands).

Inbound federation requests are also recorded in `FederationAuditLog` for compliance reconstruction. No management command for this yet — query via the Django shell or admin (see [operations.md](operations.md#query-the-federation-audit-log)).

## Adding a new command

Any Django app, plugin or project plugin can register management commands under `<app>/management/commands/<name>.py`. After adding one, update this file with a new row in the appropriate category (or add a new category if none fit). The convention used here is intent-based grouping rather than alphabetical, so a reader looking up "I need to do X" can find the command without already knowing its name.
