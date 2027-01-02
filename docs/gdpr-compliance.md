# GDPR compliance

How this platform handles personal data, which GDPR obligations the code
discharges mechanically, which ones fall to the deployment operator, and the
rules for keeping this document current. Audience: the operator (acting as
data controller) and developers extending the platform.

The platform is software, not a controller — every deployment's operator is
the controller for the data it processes. This document maps the code to the
obligations; lawful basis, DPAs with processors, and controller-to-controller
arrangements with federation peers are the operator's paperwork.

## Data subject families

The platform processes personal data of two distinct families, with different
erasure mechanics:

| Family | Who | Personal data | Erasure path |
|---|---|---|---|
| **Account subjects** | Platform users (clinicians, researchers, students with accounts) | Username, names, email, password hash, OIDC identity (`sub`, cached email), push endpoints and keys, and the names and descriptions they gave their collections, datasets, dataset folders, snapshots and tags. Not annotation text: what a user wrote about a recording is clinical content of the recording, so it is not erased as theirs. Two kinds of text stay in the audit trail besides: what they typed into a dataset's settings (the subject schema's labels and choices, the licence and its address, the viewer configuration), and a name or description they gave another user's dataset or folder on a write grant, which is that dataset's | The `erase_user` command: cascade + file unlinks + session flush + audit-trail scrub ([user/README.md → Account erasure](../user/README.md#account-erasure-gdpr-art-17)) |
| **Recording subjects** | Patients whose signals, media, or DICOM data are uploaded | EDF/BDF signal data, uploaded filenames (`original_name`), clinical annotation text, media content, DICOM demographics as the de-identification pass leaves them, and DICOM pixel data (dicom plugin) | Soft-delete + purge pipelines ([recordings/README.md](../recordings/README.md#soft-delete-and-purge), media, library); write-time masking keeps identifiers out of the audit trail |
| **Third parties** | People mentioned in search queries, free text | Search strings (hashed since 2026-07), incidental mentions in notes | Prevented at write time where possible (hashing, masking); otherwise covered by the containing row's erasure |

Non-account data subjects (patients, or a project's participants without accounts) cannot be
keyed by a user FK, so their protection is **minimization at write time** —
masking registrations keep their identifiers out of the permanent audit
trail — plus deletion of the live rows through the owning feature's pipeline.

## Data inventory

Personal-data-bearing stores, their retention, and their erasure path. The
`gdpr-compliance` review agent blocks commits that add a personal-data model
without extending this table.

| Store | Data | Retention | Erasure |
|---|---|---|---|
| `user.User` | Identity, credentials | Life of account | `erase_user` (row + audit scrub) |
| `user.ExternalIdentity` | OIDC `sub`, cached email | Life of account | Cascade + audit scrub |
| `user.TwoFactorCredential` | TOTP shared secret, recovery-code hashes (authentication credentials bound to one account — not identity data, but account-linked secrets) | Life of the second factor / account | Cascade + audit scrub; `secret` and `backup_codes` masked in audit at write time |
| `user.UserPreference` | Client settings blob (no personal data by design — a settings scope accepts only setting-shaped keys and primitive values), and per document scope one structured document the user writes deliberately: the viewer's montage definitions (`viewer-montages`, up to 64 KiB), whose montage and group names are free text the user typed | Life of account; earlier versions of a document, including montages the user has since deleted or renamed, remain in the audit trail until account erasure | Cascade + audit scrub; `values` registered for scrubbing, which covers a document scope too, so neither a badly named client setting nor a montage name can strand data in the permanent trail; included in the subject export as "Your saved settings" |
| Browser storage of the viewer (`localStorage`, key `epicurrents.montages`) | The user's own montage definitions, the same document as the `viewer-montages` scope, on the device that saved them; a deleted montage leaves a tombstone of its id and deletion time only, for 90 days, so that another copy cannot bring it back. Written when the user saves a montage, whether or not they accepted the settings cookie, as storage strictly necessary for a service they explicitly asked for (ePrivacy Art. 5(3)) | Until the user deletes the montage or clears the browser's storage | Not reached by server-side erasure: signing out or `erase_user` leaves the device copy, which the user clears from the browser |
| `user.UserAgreementAcceptance` | Which version of the deployment's user agreement an account accepted, with its digest and the time; the versions themselves (`user.UserAgreement`) hold the deployment's text and no personal data | Life of account | Cascade + audit scrub (`accepted_at` registered); exported under `user` (Art. 15); rollback refused ([user/README.md → User agreement](../user/README.md#user-agreement)) |
| `user.Affiliation` + group membership | Which organisation an account belongs to, as membership of a group marked as an affiliation; the marker row holds the group id only | Life of the membership / account | Membership leaves with the account and is in the Art. 15 export as group membership; the marker carries no personal data. Shown to the account holder and the account surface only ([user/README.md → Affiliations](../user/README.md#affiliations)) |
| `notifications.PushSubscription` | Device endpoint, encryption keys | Life of subscription / account | Cascade + audit scrub; keys masked in audit |
| `maintenance.MaintenanceJob` / `MaintenancePackage` | Which account requested or approved a maintenance operation (`SET_NULL`) or uploaded an update package (the key kept after the account, which the second-superuser rule compares); the rows otherwise hold operation keys, states, hashes and versions, and a celery-tier job's captured command output) | Life of the row (the audit record of a platform operation; no automatic purge)  | Job links nulled with the account, package uploader key kept, rows kept; all three relations registered for the Art. 15 export; `output` masked in audit at write time |
| `recordings.Recording` + file | Signal PHI, `original_name`, `processing_error` | Until trashed + 30 d (`RECORDINGS_TRASH_RETENTION_DAYS`) | Purge task (trash of every finished ingest — READY, AVAILABLE, FAILED, and PROCESSING after ingest — and the orphan reaper for ingests that never finished); `original_name` / `processing_error` masked and `file_path` and `pending_scoring` withheld in audit; `pending_scoring`, a hypnogram's stages until the study is first openable, is cleared when they are written or the ingest fails. A linked recording's file is the operator's source archive, read in place and never removed by the platform: its purge removes the rows, and erasure of the file is the operator's, at the source ([recordings/README.md → Linked recordings](../recordings/README.md#linked-recordings)) |
| Artifact cache (`artifact-data` volume, `COMPUTE_ARTIFACT_CACHE_PATH`) + `compute.ArtifactCacheEntry` | Reconstructed versions of a recording's signal (the stored file put through a project's reconstruction stages): the same pseudonymised signal as the recording, built from its de-identified stored file | Life of the recording; rebuildable from the stored file and the manifest in the audit trail | Removed with the recording by every path that removes its file (`recordings.linked.unlink_recording_file`: purge, `erase_user`, dataset purge, release): the versions go before the recording's own file and the rows cascade; a version written while its recording was being deleted is removed by the write itself, and `sweep_artifact_cache` removes any file no row names after `COMPUTE_ARTIFACT_CACHE_SWEEP_GRACE_HOURS` (default 24). A linked recording gets no versions. Left out of every backup — the borg services do not mount the volume — so no restore brings a version back ([compute/README.md → Recording lifecycle](../compute/README.md#recording-lifecycle)) |
| `compute.RecordingJob` / `DeriveJob` | Which post-ingest stages and jobs ran on a recording, their states and, on failure, the exception text | Life of the recording | Cascade with the recording; the error text is shown to the author and superusers only, since a library's message can quote a path |
| `recordings.ImportJob` / `ImportJobFile` | Operator-supplied source directory and the source filename of each imported file — `original_name` before a Recording exists — plus per-file error text | Life of the job row (operator deletes; no automatic purge) | Author cascade on the job's owner; `source_path`, `relative_path` and `error` masked in audit at write time |
| `recordings.SubmissionLedger` / `SubmissionFile` | A ledger names its contributor (`SET_NULL`) and pool with a count, one per contributor per pool; a file row holds the verified hash and the validated sidecar of a submission waiting for the pooled ingest run, the two values that would join a recording back to its ledger | A file row lives until the hourly run ingests it (then deleted) or fails it, and a failed row with its spooled bytes is removed by the same run `RECORDINGS_SUBMISSION_FAILED_RETENTION_DAYS` (default 30) after it failed, as is a row of a pool held short of its `m` contributors `RECORDINGS_SUBMISSION_WAITING_RETENTION_DAYS` (default 180) after its receipt or its `not_before` date, whichever is set later; `purge_dataset_recordings` removes a received file by its receipt hash at any stage, and a file spooled from a copy the server held has no receipt; a row's bytes are unlinked whenever the row is deleted, and the hourly run sweeps spool files no row or recording names after `RECORDINGS_SUBMISSION_SPOOL_SWEEP_GRACE_HOURS` (default 24); the ledger lives with the dataset; file rows are left out of every backup and pre-update snapshot, so a restore or rollback brings the table back empty and the sweep removes the bytes | Contributor FK nulls on account deletion, and the ledger is exported under `contributor` (Art. 15); `file_hash`, `file_size`, `sidecar`, `sidecar_hash` and `not_before` are withheld from the audit trail as a constant, since a digest of them is recomputable from the recording's own rows, and so is `error`; the recording takes a fresh stored name and the run writes file-row and ledger changes after all of its recordings, so the permanent copy never holds the join |
| `library.MemberApproval` | A curator's approval of a release-gated dataset's member: the member, the curator (`SET_NULL`) and a time; no free text | Until the member is removed (withdrawal, veto, dataset deletion) | Curator FK nulls on account deletion and the approval keeps counting; exported under `reviewer` with the time only, since the recording is another subject's data; a veto writes no row and its reason is a code from a closed list |
| `recordings.SignalInfo` | Pre-de-identification channel descriptors (`source_label`, `source_transducer_type`, `source_prefiltering`, `source_physical_unit`, `source_index` — site-fingerprint metadata, author-private in the API) | Life of the recording | Cascade with recording purge; ingest bulk-creates the rows and writes only a digest to the trail, and a purge or erasure, which deletes them one by one inside an audited scope, writes the `source_*` fields as the withheld constant (6c-04). `rekey_digests` scrubs values from DELETE rows written before |
| `media.MediaFile` + file | Media PHI (faces, voices, document text), `original_name` | Until trashed + 30 d (`MEDIA_TRASH_RETENTION_DAYS`) | Purge task; `original_name` masked in audit |
| `library.Collection` / `Dataset` / items | User-chosen names and descriptions (free text) | Until trashed + 30 d (`LIBRARY_TRASH_RETENTION_DAYS`) | Purge task; author cascade + audit scrub of `name` and `description` |
| `library.Tag` | User-chosen name and description (free text), shown to whoever reads an object that carries the tag, or to everyone for a curated one | Until the author or a superuser deletes it / life of account | Author cascade, taking the tag off every object + audit scrub of both fields |
| `library.DatasetFolder` | User-chosen folder names (free text, grantee-visible) | Life of the dataset — no trash window; hard-deletes immediately on folder delete | Cascade from dataset (and so from the dataset author) + audit scrub of `name` with the dataset author. A name a write grantee typed is the dataset's and is not erased with the grantee |
| `library.DatasetItem.added_by` | Who added an object to a dataset, which is who shares it with the dataset's readers: the account (`SET_NULL`) and the time the row already carries; no free text | Life of the membership | Nulls on account deletion, and the membership then conveys read to nobody; exported under `added_by` with the time only, since the member is another subject's data |
| `library.DatasetItemSubject` + `DatasetMeta.subject_schema` | Recording subjects: a member's subject field values, each one of the dataset schema's declared choices (an age band, a diagnosis category) or, on a dataset that is not release-gated, not a pool and has had no release, a number (an age as a published table lists it), set by the dataset's managers, imported from a published original's subject table by `import_subject_table` or, in a submission pool, sent by the contributor in the sidecar; no free text. The schema holds the managers' field labels and choices, free text shown to every reader and warned on; on a release-gated dataset only the fields it marks `displayed` reach readers who do not manage it, and `dataset_anonymity_report` prints their value combinations to the operator as class keys | Life of the membership | Cascade with the membership, so withdrawal, veto, removal and the purge of the recording or the dataset take the values along; `values` is withheld in the audit trail (`register_masked_fields(..., withhold=True)`), which records that the values changed and never what they were, and no rollback restores them |
| `library.DatasetRelease` / `DatasetReleaseSignOff` | A release names its author (who ran it) and carries `assessment_reference`, a document reference the operator typed; a sign-off row names one signing user (`SET_NULL`) per release | Life of the dataset (a release is never deleted directly while its members point at it; it goes with the dataset) | Cascade from dataset; author and sign-off user set null on account deletion; `assessment_reference` exported under the runs a subject performed and registered as their PII, so `erase_subject` scrubs it from the audit rows of those runs, and it is cleared on the live row of every run the erased account performed; sign-offs are exported under `user` |
| `library.DatasetSnapshot` | User-chosen label; manifest of opaque member hashes (not personal data — non-invertible, non-confirmable, resolve to nothing) | Life of the dataset and of both linked accounts (create-only rows, no purge window) | Cascade from dataset and from snapshot author + audit scrub of `label`; member erasure leaves the sealed manifest intact by design |
| `annotations.*` | Clinical free text, author FK | Life of target object / account | Author cascade; target-object cascade on purge. The text in the audit trail is not scrubbed with its author: it is part of the record of the recording, kept as its other clinical content is (audit snapshots: see [Known gaps](#known-gaps)) |
| `activity.Activity` | Actor FK, verb, path, hashed metadata | Archived after 90 d (`ACTIVITY_ARCHIVE_AFTER_DAYS`); rows kept | Actor key kept after account deletion and erasure: who read which data is an access log, kept under Art. 17(3)(b) and (e); the key relates to no one once the account and its payloads are erased. PII metadata keys scrubbed by `erase_subject`, which the daily `ActivityDigest` over the rows leaves out, so an erasure does not read as tampering |
| `activity.ObjectChangeLog` | Serialized model states (masked fields excluded at write) | Permanent; the performer key outlives the account, since it is in every row hash | Subject-erasure tombstones ([activity/README.md → Subject erasure](../activity/README.md#subject-erasure-gdpr-art-17)); row scrubs, the same tombstones keyed by object for values that would join two records ([activity/README.md → Row scrubs](../activity/README.md#row-scrubs)) |
| `federation.FederationAuditLog` | Peer URL, remote subject id, access records | `FEDERATION_AUDIT_RETENTION_DAYS` (default 2200 d ≈ 6 y; 0 = keep) | Pruning task, which also scrubs the change-log copies written before the log was excluded from change tracking; remote-subject sweep is a ROADMAP item |
| `epicurrents.AccessRight` | Grantee FK / remote subject id; `assessment_reference`, free text the giver typed (a document reference or URL), shown to the giver, the object's author and superusers only | Life of grant; expired rows purged | Cascade with user / target object; `assessment_reference` registered as the giver's PII, so `erase_subject` scrubs it from the audit rows of the grants they gave |
| `django_session` | Session key, user pk (encoded) | 12 h in production (`SESSION_COOKIE_AGE`); expired rows reclaimed daily | Flushed by `erase_user`; excluded from audit tracking |
| `update/erasures.jsonl` (maintenance spool) | One line per account erasure: timestamp, user pk, `date_joined` — no name, email or other identifier | Kept, append-only, for as long as a snapshot older than an erasure may be restored; not pruned | Outside the database on purpose, so a database restore cannot remove it; read to refuse and then undo the resurrection a restore would cause (see [Erasure procedure](#erasure-procedure) step 4) |
| `update/closures.jsonl` (maintenance spool) | One line per revocation, deactivation, trashing or deletion, and per changed password or second factor: timestamps (the row's exact creation time among them), primary keys, permission flags, a project's status values (those among the field's choices), the random stored name of a deleted file — no name, email, original filename or credential | As `update/erasures.jsonl` | Outside the database for the same reason; replayed after a restore. Both records are in the Borg archives, so that a restore onto a replacement host has them |
| `update/jobs/<id>.configuration.json` (maintenance spool) and the settings it changes | The values of one requested change of settings. Most are not personal data; a relay user name and a sender address (`EMAIL_HOST_USER`, `EMAIL_FROM`) can be someone's mail address, and a relay password or an OIDC client secret is a credential | For the length of one job: the host agent removes the file when the job ends; a cancel, an abandon and a request that could not be written remove it at once; the spool sync removes the file of a settled job and, after a minute, one nothing refers to; `prune_spool` removes any left with a job finished more than 30 days ago. The values themselves live on in the deployment's `.env`, where they lived before | Written readable by its owner alone. The job row, the audit trail, the security log and every response carry the names of the settings and a digest of the file, never a value. `GET /api/v1/maintenance/configuration` shows staff the current value of each setting not marked secret, a mail address among them; a secret is shown as set or unset |
| A sealed file of settings, on its way to a site and where its operator saved it, and the host agent's `/var/lib/epicurrents-updater/work/.sealed.*` while it is applied | As the row above: a relay user name and a sender address can be someone's mail address, and the rest are credentials | The file is useless after its expiry, 14 days by default and 90 at most, and deleted by hand once applied. The working copy is root's alone and gone when the command ends; what a killed run left is removed by the agent's timer after an hour | Encrypted to the site's key; the names of the settings are readable. The marker in the deployment root and the agent's own record keep names and times only ([scripts/updater/README.md](../scripts/updater/README.md#sealed-files)) |
| `update/jobs/<id>.log` and `<id>.status.json` (maintenance spool), and the host agent's copies under `/var/lib/epicurrents-updater/jobs/` | The output of the [update.sh](../scripts/update.sh) runs of a host job, and in the status a `failure` report quoting the last lines of each run that failed. Mostly build and container output; a failed data migration can quote row values, which can be personal data | Spool copies: `prune_spool` removes them with every other file of a job finished more than 30 days ago. Agent copies: `prune_state` removes the log 90 days after the job finished and drops the `failure` report from the status, which it keeps without it as what a late rollback is checked against | Superusers only, through `GET /api/v1/maintenance/jobs/{job_id}/log`, answered `no-store`. The report is read from the spool at request time and never kept on a row, in the audit trail or in activity metadata, which carries the byte count alone |
| Recording originals volume (`RECORDINGS_ORIGINALS_PATH`) | Raw uploads incl. PHI + manifest; under `plugins/dicom/`, DICOM files as uploaded before the de-identification pass, each with a manifest naming the uploaded filename, both digests and the author's pk | Operator-controlled (write-only for the platform) | Out-of-band; `erase_user` prints the stored names and the `plugins/dicom/<prefix>` directories to reconcile. A DICOM file the pass refused has no row, so its directory is found by the manifest's `author_id` |
| Redis append-only file (`redis-data`) | Celery task arguments and results, hashed rate-limit keys, opaque federation replay `jti`s. Every task in the repo takes identifiers: the reset flow queues a user pk and mints the token in the worker, push payloads name a recording by its hash-prefix handle and carry neither `display_name` nor `original_name`, and there is deliberately no generic task accepting a recipient address or message body | Until the next AOF rewrite (Redis defaults: 64 MB / 100 % growth), so effectively unbounded on a low-volume deployment | No erasure path; `erase_user` does not reach it, and `BGREWRITEAOF` only compacts. The control is therefore upstream and has to stay there — a task signature that accepts personal data puts it beyond recall |
| Backups (borgmatic) | Everything above except the submission spool's file rows, which both the archives and the pre-update snapshots carry as an empty table, and the artifact cache, which no backup includes | Up to about six months (7 daily / 3 weekly / 5 monthly; borg counts the monthly archives from where the weekly ones end, [operations.md → The backup horizon](operations.md#the-backup-horizon)), encrypted. The append-only remote repository holds pruned data until it is compacted, so its retention is the compaction schedule's | See [Erasure procedure](#erasure-procedure) |
| Project plugin stores | See each project's and plugin's README (dicom demographics, which since 2026-11-21 hold the de-identification pass's dummies unless the deployment turns it off; a project's participant sets, labels or roles) | Project-specific | Project-specific, registered in each project's app config: `register_masked_fields` keeps credentials (a keyed mask) and identifiers (withheld as a constant) out of audit payloads at write time, `register_subject_pii` puts the rest in scope for Art. 17 scrubbing. A project model holding data about an account holder needs the second one; the FK cascade removes the live row but reaches nothing in the permanent trail. |

## Processor and cross-controller flows

Where personal data leaves the deployment. Adding an outbound flow requires a
row here (enforced by the `gdpr-compliance` agent) and, on the operator side,
a DPA or controller arrangement.

| Destination | Role | Data | Safeguard |
|---|---|---|---|
| Federated peer instances | Separate controller | Recording bytes (pseudonymised by default — header identification fields blanked, annotation text stripped; the signal itself is unchanged, so this is not anonymous data, see [anonymisation-compliance.md](anonymisation-compliance.md); raw only by explicit `--no-apply-middleware` / API opt-out), `display_name`, signal metadata; media bytes raw (ROADMAP); inbound: requesting user's pk as JWT `sub` | Per-peer trust gate, Ed25519 JWT auth, quotas, `FederationAuditLog`; grant default is de-identified |
| SMTP relay (`EMAIL_HOST`) | Processor | Recipient address, password-reset links, account emails, notices of a second-factor lockout | TLS; failure logs carry hashed recipients only |
| Web-push services (Google / Mozilla / Apple) | Processor | Device endpoint + timing; payload is end-to-end encrypted; bodies name a recording by its hash-prefix handle only, never `display_name` or `original_name` | RFC 8291 encryption; endpoint scrubbed from audit on erasure |
| OIDC provider (Microsoft Entra) | IdP / separate controller for its logs | Login events; inbound `sub`, email, name, tenant id | Tenant + nonce + audience checks; email-domain allowlist |
| Tailscale (optional) | Infrastructure processor | Connection metadata only; traffic stays WireGuard-encrypted between operator nodes | Metadata-only exposure |
| Backup monitor (`BORG_MONITOR_URL`, optional) | Processor | Default: the fact of a backup start / finish / failure, no content. With `BORG_MONITOR_SEND_LOGS`: the run's log tail — archive statistics, repository and hash-derived stored-file paths, database errors | Off unless the URL is set, and content off unless separately opted in; no `original_name` reaches this stream (backed-up files are addressed by `stored_name`) |
| Uptime monitor (host agent's `UPTIME_PING_URL`, optional) | Processor | The host's address and the time of each ping, and whether the platform answered ready; no content | Off unless the URL is set in the agent's root-only configuration, where it is kept as a secret; the request is a bare GET; nothing is sent while an update runs |

No analytics or error-reporting services are wired into the platform. The only
outbound operational telemetry is the optional backup monitor and the optional
uptime monitor above; both are off by default, and neither carries content
unless the operator opts in to the backup monitor's log tail.

## Data-subject rights

| Right | Mechanism |
|---|---|
| Access (Art. 15) | `manage.py export_user --username <name>` produces a plain-text document covering every relation to the user model; the classification is validated at `manage.py check`. Operator-run, not self-service — verifying the requester is the subject is not a software problem. See [user/README.md](../user/README.md#subject-access-export-gdpr-art-15). |
| Rectification (Art. 16) | Profile PATCH (`/api/v1/user/me`); recording `display_name` PATCH; annotation CRUD. |
| Erasure (Art. 17) | Accounts: `erase_user` (inventory dry run, file unlinks, session flush, cascade, audit-trail tombstoning). Recordings/media/library: trash + purge pipelines. Audit trail: tombstone + re-seal design keeps the integrity chain verifiable — see [activity/README.md](../activity/README.md#subject-erasure-gdpr-art-17). `scrub_rows` applies the same tombstone to named fields of named objects' rows, for a value that is not personal data alone but would join a pooled file to the attributed copy it was made from; its record of the run names no object. Submission-pool members: `purge_dataset_recordings` on the hash from the contributor's receipt; a file the server spooled from a copy it held has no receipt and is withdrawn by deleting that copy before the hand-over. |
| Restriction (Art. 18) | Soft-delete (trash) restricts visibility while preserving data during the retention window. |
| Portability (Art. 20) | Authors download their recordings raw; annotations/events/labels have per-type `/mine` JSON endpoints. `manage.py export_user --format json` gives the machine-readable form. |
| Transparency (Art. 13/14) | [privacy-notice-template.md](privacy-notice-template.md) — two notices, since account holders are Art. 13 and recording subjects are Art. 14 with a source-disclosure duty. Software-determined facts are filled in; controller identity, lawful basis, transfer mechanisms and retention overrides are `[FILL]` markers the operator completes, and the conditional blocks are keyed to the setting that enables each feature. Publishing it is the operator's step, and the platform has no page that serves it — see [Known gaps](#known-gaps). |

## Security of processing (Art. 32) — pointers

The measures live in code and are documented where they are enforced:

- Object-level permissions, share-token limits — [epicurrents/README.md](../epicurrents/README.md#permissions).
- TOTP second factor on password login, with hashed single-use recovery codes and a replay-guarded verification step — [user/README.md](../user/README.md#two-factor-authentication-totp). Opt-in per account by default; `TWO_FACTOR_REQUIRED_FOR_STAFF` and `TWO_FACTOR_REQUIRED_FOR_ALL` make it mandatory, and an account with no factor enrols during login rather than being locked out. Whether it is in force on a given deployment therefore remains the operator's configuration, but the software no longer leaves them without the option.
- Tamper-evident audit trail (HMAC + per-shard hash chain), credential masking, session exclusion — [activity/README.md](../activity/README.md#threat-model).
- PHI de-identification on upload and on federated serving — [recordings/README.md](../recordings/README.md), [federation/README.md](../federation/README.md#middleware-pipeline). This is pseudonymisation in the Art. 4(5) / Art. 32(1)(a) sense, not anonymisation; the assessment against the EDPB anonymisation guidelines, and the vocabulary rule that follows from it, are in [anonymisation-compliance.md](anonymisation-compliance.md).
- `Cache-Control: no-store` on all PHI-bearing responses; HSTS, CSP, secure cookies (12-hour production sessions), throttling keyed on hashed identities.
- Security event stream for SIEM with hashed identifiers — [docs/operations.md](operations.md).
- Encrypted backups (Borg repokey); Redis password-gated; internal-network-only services.

## Erasure procedure

Operator runbook for an Art. 17 request from an account holder:

1. `scripts/manage.sh erase_user <username>` — review the printed inventory.
   **Read the recording and media counts before going further.** Erasure
   cascades from the account row, so it destroys the recordings that account
   uploaded and the annotations on them — the subject's own clinical
   contributions, not merely their identity. Where a retention duty covers
   that data, the request has to be answered in part rather than in full, or
   ownership moved first; either way it is a decision to take at this step,
   because step 2 does not ask again. The dry run is the only place the
   consequence is visible.
2. `scripts/manage.sh erase_user <username> --yes` — performs the erasure.
3. If preservation is enabled, reconcile the write-only originals volume
   using the stored names the command prints (the platform never reads or
   deletes there).
4. **Backups:** erased data is not removed from backups at erasure. It is put beyond use until the backups expire: the archives are encrypted, every account erasure, and every deletion in the closure record, is applied again after a restore (below), and the copies expire on the retention schedule, which for the remote repository depends on its compaction schedule (below). The answer to the requester says that copies remain in encrypted backups until then, and for how long. `erase_user` records every erasure in `update/erasures.jsonl` (pk and timestamps only).
   - **Expiry.** The local Borg repository drops erased data once its archives rotate out, within about six months at default retention. The update snapshots under `backups/` go as the update keep-count prunes them, which is a count rather than an age, unless `BACKUP_SNAPSHOT_MAX_AGE_DAYS` sets one: `update.sh` then removes every snapshot past it when it updates, and the host agent once a day ([operations.md → The backup horizon](operations.md#the-backup-horizon)). The append-only remote repository expires nothing on its own: the host's prune only records the deletion, and the data stays until someone with full access compacts the repository, which the host cannot do by design. Without a compaction schedule the remote keeps erased data indefinitely and the retention stated in the [data inventory](#data-inventory) is untrue for it. The schedule is set up outside the deployment ([operations.md → Expire the remote repository](operations.md#expire-the-remote-repository)) and recorded with the deployment's records of processing.
   - **A database restore from the Maintenance tab** (an update rollback that
     restores the database, or `platform.rollback`) is refused with a 409
     naming how many erasures postdate the snapshot, until the superuser
     acknowledges them. Every recorded account that came back with the same pk
     and `date_joined` is erased again before the job finishes. No manual step
     is needed, but check the job's outcome.
   - **`scripts/restore.sh` and `update.sh --rollback`** apply the records again
     themselves before the application starts. Check that the output says so.
     A rollback to a release older than the command `reapply_closures` erases
     the accounts only, and warns. `restore.sh --discard-closures-after` leaves
     out what was closed after a time: repeat by hand any deletion a request
     asked for since then.
   - **Any other restore** — `pg_restore` by hand, a copied volume, a virtual
     machine snapshot — applies nothing on its own. Run
     `manage.py reapply_closures --end-sessions` immediately after it, before users return. A
     snapshot that takes `update/` back with the database takes the records
     back too, and nothing can then be applied again: keep a copy of
     `update/erasures.jsonl` and `update/closures.jsonl` from before it.

For recording subjects, the equivalent is trashing the recording (or the
operator deleting it) and letting the purge task complete after the retention
window; preserved originals follow step 3. The trashing, the purge and the
withdrawal of a pooled recording are recorded in `update/closures.jsonl`, and a
restore's replay trashes or deletes the recording again, its restored file
included ([maintenance/README.md → Erasures and rollbacks](../maintenance/README.md#erasures-and-rollbacks)). Deletions made before the release that
introduced the record are not in it: after a restore from a backup older than
that, compare against the deployment's own list of requests.

A recording in a submission pool has no owner to trash it: it is authored by the system user and joined to no contributor. Its withdrawal is `purge_dataset_recordings <sha256>`, keyed on the SHA-256 of the file as submitted. The contributor holds that hash on the receipt the viewer handed back at acceptance, and nothing else does, since the submission is dithered and a re-export gives other bytes. A request that arrives without the receipt cannot be fulfilled for a pooled recording, which the answer to the requester should say. A file the server spools from a copy it already holds, through `spool_held_file` and `accept_submission` ([recordings/README.md → Submissions](../recordings/README.md#submissions)), is re-dithered on the way in and its digest is handed to nobody, so no receipt exists for it. Such a file can be withdrawn only while the held copy is still on the platform, and a request after the hand-over removes nothing from the pool. The project that hands files over says so in its consent text.

## Known gaps

Tracked in [ROADMAP.md](../ROADMAP.md) with the `Privacy` / `Federation` /
`Security` prefixes; the load-bearing ones as of the 2026-08-26 audit:

- The served output is pseudonymised, not anonymous. The two linkage keys the platform itself used to add, the SHA-256 of the pre-de-identification upload and the exact upload timestamp, left the metadata API on 2026-09-22; free-text warnings, the per-recording process record and the labelled annotation export followed on 2026-09-23, and the remaining gaps (media and DICOM, and the contextual-assessment support of the plan's phase 6) are in [anonymisation-compliance.md → Design gaps](anonymisation-compliance.md#design-gaps).
- Patient-side audit snapshots (annotation content, recording states) persist
  after a recording purge — purge-time tombstoning is the planned extension.
- No *self-service* subject-access export — Art. 15 is served by the operator running `export_user`, which is a person's turnaround rather than a download link.
- No in-application surface serves the privacy notice. The template exists and
  the operator can publish it anywhere, but nothing links it from the sign-in
  page or shows it at account creation, which is where Art. 13 expects it —
  so whether a subject actually receives it currently depends on the operator
  wiring it up outside the platform. A deployment's user agreement, which every
  account reads before using the platform, can link it; nothing makes it do so.
- Remote federated subjects have no sweep command; media crosses federation
  raw.
- The append-only remote backup repository expires nothing until it is compacted from the remote side, which no deployment does by default. Until the remote's administrator runs `borg compact` on a schedule ([operations.md → Expire the remote repository](operations.md#expire-the-remote-repository)), a deployment with `BORG_REMOTE_REPO` set keeps erased data there indefinitely, and the retention it states to subjects is untrue for that copy.
- `compute.PipelineRunAudit` is a second permanent, hash-chained table with an
  actor FK and a free-form `meta` payload, and `erase_subject` does not walk
  it — it reaches `ObjectChangeLog` and `Activity` only. Nothing is written to
  it yet ([compute/tasks.py](../compute/tasks.py) calls it a later slice), so there is nothing to
  erase today; the gap opens on the first write. Either extend `erase_subject`
  to the table or keep `meta` to identifiers, and decide before it starts
  recording rather than after.
- A change-log row that fails hash verification keeps the withheld values an older release wrote into it (a filename, a DICOM header value) after `rekey_digests`, which scrubs only rows it can seal. It holds them until the row verifies or the operator runs `rekey_digests --scrub-unverified` after investigating the alarm ([operations.md → Upgrade from 0.3 to 0.4](operations.md#upgrade-from-03-to-04)). An erasure request still scrubs such a row.
- Project-specific gaps live in each project README (dicom ingest
  de-identification and retention; a project's participant-identity erasure,
  where free-text feedback about a participant typically sits unmasked next
  to a masked `annotator_name`).

## Audit log

The periodic sweep required below, recorded so the next one can tell when it
is due rather than inferring it from commit dates.

| Date | Scope | Outcome |
|---|---|---|
| 2026-08-26 | Full four-lens sweep, ahead of first production deployment | Six findings, all fixed in the same commit. The serious one is on the main ingest path: `with_system_activity` stored `str(target)` in `Activity.target_identifier`, and `Recording.__str__` renders `original_name`, so every processed recording published its uploaded filename into a permanent column — past the mask that keeps it out of `ObjectChangeLog`, past the author-private gate on the API, and past every erasure path, none of which touch that column. It now stores a content-type-and-pk locator. The other five are the bulk-import path (a raw username and the operator's source directory in `Activity` metadata; the per-file source filename and error text unmasked in `ObjectChangeLog`) and the same directory-in-metadata shape in `index_dicom`. Inventory gained `ImportJob` / `ImportJobFile`; `PipelineRunAudit` recorded above as a gap that opens on first write. Retention windows, processor flows and the other project registrations verified unchanged, and the active project's recording-name column confirmed a documented pseudonym rather than a leak. Regression tests in [activity/tests/test_system_activity_identifier.py](../activity/tests/test_system_activity_identifier.py) and [recordings/tests/test_import_audit_hygiene.py](../recordings/tests/test_import_audit_hygiene.py). **Operator step:** rows written before this date still carry the names — see below. |
| 2026-09-22 | Anonymisation lens only, against EDPB Guidelines 02/2026 (consultation version) | Served output classified as pseudonymised special-category personal data for every recipient; no anonymity claim is supportable without a per-recipient contextual assessment. Eight design gaps, led by `file_hash` and `created_at` exposure to non-authors; vocabulary in this document and the notice template corrected. Full assessment and gap table in [anonymisation-compliance.md](anonymisation-compliance.md), which the six-monthly sweep now includes. |
| 2026-10-11 | Backups as an erasure path | The append-only remote repository was documented as expiring with the ~6-month retention, but a prune from the host only records the deletion and nothing compacts it, so erased data stayed there indefinitely. The erasure procedure now treats backups as put beyond use until they expire, states that the remote expires only on a compaction schedule run outside the deployment, and points at the procedure in the operations guide. Process only; no code change |
| 2026-12-23 | Restores as the undoing of an erasure | A restore brought back purged recordings and media, files included, with nothing to remove them again, and re-opened every grant and account closed since the backup; only account erasures were recorded, outside the Borg archives, and only a restore from the Maintenance tab applied them. The closure record, its replay by all three restore paths and the archiving of both records close this for deletions made from this release on |

Existing `Activity` rows are not rewritten by the fix. A deployment that
processed recordings before 2026-08-26 has their filenames in
`target_identifier`, and the column has no erasure path, so the only remedies
are to overwrite it or to accept it. Where the deployment has not yet gone to
production, the cheapest answer is to clear the column for the affected verbs:

```python
from activity.models import Activity

LOCATOR = r"^[a-z_]+\.[a-z]+:[0-9]+$"
scoped = Activity.including_archived.filter(
    interface__in=[Activity.Interface.CELERY, Activity.Interface.COMMAND],
)
scoped.exclude(target_identifier="").exclude(target_identifier__regex=LOCATOR).update(target_identifier="")
```

The interface filter is what makes this safe to run. Only `with_system_activity`
wrote renderings; `API` rows carry the request path in the same column, put
there by the middleware, and blanking those would destroy legitimate audit
context to fix a problem they never had. The regex then spares any locator
already written under the new behaviour, so the statement is idempotent.

It is still a direct write to the audit trail, which is otherwise forbidden —
do it before there is a trail worth preserving, or not at all.

## Keeping this document current

This document is enforced, not aspirational:

- **Per-commit:** the [`gdpr-compliance` review agent](../.review/agents/gdpr-compliance.md)
  blocks commits that add a personal-data model or an outbound flow without
  extending the [Data inventory](#data-inventory) or
  [Processor and cross-controller flows](#processor-and-cross-controller-flows)
  tables, alongside its erasure-registration and log-hygiene checks.
- **Per-feature:** any change to an erasure path, retention window, masking
  or subject-PII registration, or processor updates the affected section in
  the same commit — same rule as app READMEs (AGENTS.md → Documentation
  workflow).
- **Periodic:** re-run the full GDPR audit (the four-lens sweep: inventory /
  retention, security of processing, third-party flows, project plugins)
  before each production release or every six months, whichever comes first,
  and refresh [Known gaps](#known-gaps) from the results. A deployment with a
  release-gated dataset adds its two reports to the sweep, the access report
  for the half year and the anonymity report for every release
  ([library/README.md → Release gating](../library/README.md#release-gating)).
  The anonymisation lens keeps its own date: the Currency block in
  [anonymisation-compliance.md](anonymisation-compliance.md#currency) records
  the last full reading, `grant_assessments` prints it at the head of the
  sweep, `manage.py check` warns once it is overdue, and the
  [`anonymisation` review agent](../.review/agents/anonymisation.md) fails
  every commit from that day until the document has been re-read and the
  date moved.
- **At release:** the operator-facing fact sheet (docs.epicurrents.io →
  Platform → Data protection, source in the docs/epicurrents submodule)
  summarises this document for deployment operators. Changes to the
  processor table, the retention windows, or the erasure mechanics
  propagate there with the release notes that ship them — the fact sheet
  stays stable between releases, this document churns with the code.
- **On erasure-request friction:** if fulfilling a real request needs a step
  this document doesn't describe, the procedure section is wrong — fix it
  with the fulfilment.
