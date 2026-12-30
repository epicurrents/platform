# Epicurrents — Roadmap

Tracked work items across bugs, technical debt, features, investigations, documentation, and architectural improvements. Each entry is tagged with a visual priority marker; investigations are deliberately a different shape because they're decisions to be made, not tasks to be done.

| Marker | Meaning |
|---|---|
| 🔴 | High — bugs affecting users; work blocking other work; security-relevant. |
| 🟡 | Medium — debt or features with real ROI; schedule when convenient. |
| 🟢 | Low — nice-to-have; opportunistic. |
| 🔍 | Investigation — decision pending on whether to do it. |

Items are grouped by priority. Within a tier the order is loose — re-sort by topic when scanning if it helps. Finished work is removed rather than kept here; this file describes what is still to do.

## Contents

### 🔴 High

- Federation — peer version gating, suspension, and a reason the other side can act on (a peer running a release with a known flaw is a hole in *this* instance's perimeter, since grants let it reach local data. Each side enforces its own `FEDERATION_MINIMUM_PEER_VERSION` rather than negotiating one; the version travels as a claim inside the signed JWT and over an authenticated peer-info endpoint, **not** in `/.well-known/epicurrents-federation.json` — the request-binding release added `htm` / `htp` / `bnd` alongside a mandatory `jti`, so the pattern for a required claim and for refusing a peer that predates one is already in `verify_jwt`, and the rejection message it returns is the shape the machine-readable reason should take, which is unauthenticated and would advertise to the whole internet which release each instance is running. Existing grants are *suspended* with a reason and a timestamp rather than deleted, so an upgrade can restore them; rejection returns a machine-readable reason — `peer_version_unsupported`, the minimum required, and the version seen — which the outdated instance stores and surfaces to its own operator as "peer X suspended this connection, upgrade to Y". Fail closed on an absent or unparseable version. Distinguish this from compromise: version gating catches *outdated*, and revoking an instance known to be compromised is peer revocation, which stays manual until there is a signed advisory channel to distribute. Depends on `epicurrents.version`; follows the evidence host because the suspension and rejection events are among the first things worth shipping off-host)
- Platform — remote maintenance: superuser-driven upgrade with verified rollback for instances without shell access, generalised to other management operations (design in [docs/engineering-notes/remote-maintenance-design.md](docs/engineering-notes/remote-maintenance-design.md), 2026-09-19, four phases. A same-day review of the design found defects in the shipped [scripts/update.sh](scripts/update.sh) that the plan's guarantees rest on — the rollback restore leaves behind every table the failed release created, so a retry dies in `migrate` and rolls back again forever; a scheduled borg backup can block the restore; the recreate starts beat, which fires every overdue purge at once; rollback re-runs neither the vendor checks nor collectstatic — fixed on 2026-09-20 as the note's phase 0, with a real-Postgres test for the restore. Phase 1 landed the same day: the packager signs a manifest with an Ed25519 release key and ships a file list, and [update.sh](scripts/update.sh) verifies signature, hash, contents, project and version before extracting anything, prunes what the previous package shipped and the new one dropped, takes and restores named snapshots, and reports progress on `::` lines; Phase 2's backend landed on 2026-09-20 as the `maintenance` app: the operation registry and celery-tier executor, the spool reader that re-creates job rows after a restore, step-up confirmation, the gated API and the lock middleware, with the production overlay mounting `./update/` into `web` and `celery`; its admin tab (`/admin/maintenance`, schema-built operation forms, the job page with confirm and rollback), the SPA's lock banner, login callout and self-reload landed the same day; phase 3's host half, the agent under a systemd timer with its installer, shipped in every distribution as `updater/` and driven end to end by a fakebin suite, landed the same day too, and so did the package upload endpoint with the tab's package section and picker; the end-to-end run against a real host on 2026-09-21 passed all three shapes (confirmed, deadline rollback, health-gate rollback) and found only that the packager had never gained the `maintenance` app; phase 4 (hardening) landed the same day: a rollback that keeps the database when the release applied no migration, `platform.backup` and `platform.rollback` as operations of their own with a snapshots section in the tab, key rotation through a successor key the signed manifest announces, and an opt-in self-update of the agent. A second end-to-end run on a real host the same day covered all four (backups, a rollback that kept the database and one that restored it, a standalone rollback behind its safety snapshot, a refused code-only rollback, rotation to a successor key, the agent replacing itself and running a job as the new version, a code-only downgrade across three releases) and found only that the spool sync blanked a rollback job's target version, fixed the same day; a residual it showed, the platform's key view regressing with a code-only rollback past the announcing release, is in the note's risk register. An adversarial review on 2026-09-27, before the feature is merged, found that the web tier could become root through the spool — the agent followed links there, wrote through names the web tier could plant, and acted on status and lock files it had not written — and around sixty lesser defects across [update.sh](scripts/update.sh), the `maintenance` app, account administration and the tab; all were fixed the same day. The spool is now one-way (the agent's record lives in a root-only state directory and the spool receives published copies; a request is claimed by rename), [update.sh](scripts/update.sh) dumps the database before the tree changes and refuses unsigned packages and downgrades where a release key is present, admin writes that raise privilege require step-up, and the SPA detects release through an unauthenticated lock probe. The retest on a fresh host followed the same day, from a pre-branch distribution upgraded by its own [update.sh](scripts/update.sh) and then through the tab: a backup, updates with and without a migration, a code-only rollback after confirmation, a database rollback that asked for and then re-applied an erasure, key rotation, the agent replacing itself, standalone rollbacks accepted and refused, and a deadline rollback all passed. It found three defects the suites could not, fixed the same day: the packager shipped `update/README.md`, which the tightened [update.sh](scripts/update.sh) refuses as a deployment-owned member, so every package was refused; the package removal locked across a nullable join that Postgres refuses; and a package a rollback had made newer again could not be requested because it was marked applied. On 2026-11-17 a rehearsal of updating a 0.1.2 edu deployment on an SELinux-enforcing Podman host to 0.2.0 found that a breaking release was refused at upload by the installed project's pin, that the agent's rsync runs confined as `rsync_t` so every update and its automatic rollback failed there, and that a release needing a new `.env` value failed `migrate`; all three were fixed the same day (the upload skips the pins of what a package carries and the packager checks them, a policy module the installer loads, and the `env-additions` a release declares and [update.sh](scripts/update.sh) 6 appends), and a 0.2.1 and a breaking 0.3.0 test release then went through the tab with enforcement on, a rollback included. A deployment still on 0.1.x takes 0.2.0 from a shell once. Next: merge. A fifth phase, editing `.env` from the tab through the same spool, agent and window (a key registry that admits no key compose reads before a container exists and no generated credential, values travelling in a spool file and never a row, a rewrite plus recreate with a config-only rollback, a window that locks nothing because the database is never touched), is designed in the note as of 2026-09-21. Its host half was built on 2026-12-06: agent 7 carries out `platform.configure` against its own list of configurable settings, and [update.sh](scripts/update.sh) 7 restores `.env` alone. Its platform half followed the same day: the settings registry in [maintenance/configurable-settings.json](maintenance/configurable-settings.json), held in step with `.env.example` by a test, the packager's `updater/configurable-keys`, `GET` and `POST /api/v1/maintenance/configuration`, and a celery-tier job admitted while a configuration change awaits confirmation. The tab's Configuration section was built the same day as well: each setting with what the file holds, its description shown on request, a form that sends only what was changed, a review before the step-up, and the test mail beside the mail settings while a change awaits confirmation ([frontend/README.md → Maintenance](frontend/README.md#maintenance)). The rehearsal on AlmaLinux 9 with SELinux enforcing and Podman passed the same day, driven through the API: the release applied from the previous one, the agent replacing itself and taking the list from the package, a change confirmed, rolled back on request, rolled back by the gate and left to expire, a test mail during a window. It found two older defects, both fixed: the agent's rsync could not pass through a home directory under SELinux, and [update.sh](scripts/update.sh) left a copy of the package under `backups/` on every run. The Configuration section itself has not been clicked through in a browser against a real host. A review of the whole feature on 2026-12-06 found no route from the web tier to root, a signature bypass or a leaked secret, and five defects that were fixed the same day: a rollback made the tree match its snapshot and so deleted recordings linked since and files an operator had added (it now removes only what a release's file list names); the agent released its active lock before the status that replaced it, so a failed write stranded a job; a status written in the same second as the one before was dropped by the sync; [update.sh](scripts/update.sh) ended silently on a `.env` without `HOST_PORT`; and the tab never sent the confirmation window typed for a settings change. The fixes ran under the fakebin suites on macOS and with GNU tools on Linux, not on a real host. Three more were fixed the same day: the job and package rows gained rollback guards, the digest of a settings change is over a document with a random nonce, and the tab checks for a new build when it is shown again, stops its poll when left and re-reads the agent's state while a host job is in flight. An activity row for every maintenance poll, which the job page's extra status read added to, was the last open item of that review; since 2026-12-07 the pages poll an unaudited change token and read the audited endpoints only when it moves. A failed step left only `update_failed` on the job, its error mid-log above the rollback output; since 2026-12-07 agent 8 reports each failed run with its step and last lines, served on the log endpoint and shown on the job page. The heartbeat written once per run, which showed the agent as stale during a long job and let a running backup be marked as failed, was fixed on 2026-12-07: agent 8 repeats it every 30 seconds while a tick runs. The constraint that shapes the design stands: the web application must never hold the capability to execute a host operation, so the UI uploads a signed package and writes an audited intent into the `./update/` spool, and a root-owned host agent under a systemd timer — never a compose service holding `/var/run/docker.sock` — verifies the signature and version monotonicity and drives [update.sh](scripts/update.sh), which does most of the work already. Three findings from the design pass change what the agent must do beyond "call the script and gate on health". First, [update.sh](scripts/update.sh) dumps the database before the image build and only then stops the services, so every write during the build is lost on rollback, and the beat purges unlink files a rollback then cannot restore: a maintenance lock flag, honoured by a middleware and written by [update.sh](scripts/update.sh) itself so the manual path gets it too, suspends the platform from acceptance to the terminal state. Second, the archive overlay never deletes, so modules and migrations a release removes stay in the tree and in the image; the package carries a signed file list and the update prunes what the previous package shipped and the new one does not. Third, rollback now does restore code and rebuild every image, so the earlier concern about new code over an old schema is closed, but a post-update snapshot must not be named like the pre-update ones or rollback picks it. The release carrying this must be installed by shell once, together with the agent; every later one goes through the UI. Measured 2026-08-29: the outage is ~17 s of `502` from Caddy, short enough for a polling client to ride out, and a health gate can accept the first `200`)

### 🟡 Medium

- Viewer — finish opening large datasets: rendering only the navigator rows in view, releasing the readers of opened recordings, the interface overhead left in a switch, and dropping the SPA's local declaration of the listing API (see the entry below)
- Library — public listing follow-ups: whether the `public_source` condition holds up, and a way to find the listing (see the entry below)
- DICOM — group grants on studies, the dicom plugin on the demo deployment and a side-by-side NCS + ultrasound view; the OHIF 3.13 viewer standalone and embedded in the signed-in viewer, its DICOMweb study list, user sharing, studies as attachments and dataset members, and the header safeguard at ingest work end to end (see the entry below)
- Recordings / Compute — finish the post-ingest pipeline. The lifecycle (`available`, the ledgers, chained dispatch into the artifact cache, `/jobs` and `/versions`) shipped on 2026-11-07 for 0.2.0; still open: cache eviction and rebuild-on-miss, so a `version_id` the cache no longer holds answers 202 and rebuilds instead of 409 ([signal-pipeline-plan.md](recordings/signal-pipeline-plan.md) §3.5, with the reference-provider registry of [pipeline-persistence-models.md](recordings/pipeline-persistence-models.md) §E, which eviction depends on); the `PipelineRunAudit` writer; the per-recording stage toggle and constrained reorder UI, which the API already accepts; the core viewer comparing two versions itself rather than reading the `_orig` interchange form (plan §8), after which a stage's version should stop carrying `_orig` channels; migrating recordings a project corrected in place before the lifecycle, whose stored file is no longer the ingested source (plan §11); `import_recordings`, which writes `READY` directly instead of going through `lifecycle.begin`, so an imported recording gets no reconstruction stages or derive jobs, and `PATCH /recordings/api/v1/{hash}/jobs` answers 404 for it, having no jobs to change; and rebuilding a version whose stage has a newer `code_version`, since `PATCH /jobs` reruns a stage only when the plan changed or a stage failed, so a recording corrected under an older code version keeps that version until someone toggles a stage or requeues it by hand (`plan`, `settle` and `start` in a shell). Wanted: a management command that requeues the recordings whose default version's manifest names an older stage code version than the registered stage, under `with_system_activity`, with a dry run, and an author-facing rebuild in the jobs API. [compute/README.md → Recording lifecycle](compute/README.md#recording-lifecycle).
- Infrastructure — before the release that ships agent 5, run the real handover on a throwaway VM: install a package carrying agent 2 with `--self-update`, update it from the Maintenance tab, and check that agent 5 closes the job as `handover` without running it again and lifts the flag; then let an update's window lapse unconfirmed and check that the agent restores the snapshot and the lock clears. The fakebin suite covers both against a stand-in [update.sh](scripts/update.sh), and the automatic rollback has not yet run on a real host. Found on 2026-11-02, when the agent that replaced agent 2 on a deployment re-ran the update that shipped it.
- Infrastructure — for the release after 0.4.1: stop [scripts/update.sh](scripts/update.sh) from following a link when it writes under `backups/` as root. The host agent runs it as root, and `.update.lock` and the other markers are opened in place in a directory the deployment account owns, so a link there makes the run empty or overwrite a file outside the tree. The severity is low, since that account usually reaches root through the runtime anyway. The spool is tested against links at every published name; `backups/` needs the same test. Found in the review of [#130](https://github.com/epicurrents/platform/pull/130) on 2026-12-30.
- Annotations — serve an annotation's target by its hash rather than its primary key. Every annotation response carries `target_object_id`, the target's integer key, to anyone who may list the annotations, which for a recording is the sequential key the recording responses withhold, giving away arrival order (AGENTS.md → De-identification). A create or a listing already accepts the hash since 2026-10-22, so the response can switch; a client that reads the field back needs the change with it, and a test should pin the key out of every annotation response as [recordings/tests/test_grantee_visible_shape.py](recordings/tests/test_grantee_visible_shape.py) does for recordings.
- User / Infrastructure — outbound mail: the three message classes, the shared delivery path, the invitation flow, the externally-authenticated gate and the send-test operation all shipped; what remains is bounce / complaint handling and making the messages name the deployment rather than the platform (see the entry below)
- Infrastructure — relabel the checkout for SELinux in [scripts/bootstrap-podman.sh](scripts/bootstrap-podman.sh), or refuse with an explanation: on an Enforcing RHEL host the containers cannot read the bind mount and the run dies on a bare `Permission denied` for `/code/manage.py`. A distribution's INSTALL-RHEL.md documents the `semanage` / `restorecon` labelling since 2026-10-08; the checkout path and start.sh still neither label nor detect it
- Infrastructure — make the first bootstrap pass atomic: it copies `.env.example` to `.env` before `init_env` populates it, so a failure in between leaves a file that makes every later run take the second-pass branch and die on a missing `REDIS_PASSWORD` instead of resuming
- Infrastructure — support Podman on Debian/Ubuntu, which today falls between the two bootstraps: [scripts/bootstrap-podman.sh](scripts/bootstrap-podman.sh) refuses anything that is not RHEL-like, [scripts/bootstrap.sh](scripts/bootstrap.sh) installs Docker Engine, and the packaged prepare-host.sh is Debian/Ubuntu-only and also installs Docker — so the combination is reached by following the RHEL steps by hand, which is where the aardvark-dns gap came from (verified on Ubuntu 24.04, 2026-09-18: `apt install podman` with recommends is fine, and `--no-install-recommends` produces a stack that stalls in silence). The generated start.sh now refuses that host, so this is the branch that would install the package rather than name it — noting that the preflight answers for the package only, while a host firewall filtering the container bridge produces the same unresolvable name and is what a managed host tends to hit; the bounded wait in the migrate service is what covers the rest. The installation guide for the RHEL family is the second half: the packaged README and two start.sh errors point a reader at INSTALL-RHEL.md, but it is in neither `ROOT_FILES` nor any heredoc in [scripts/make-bootstrap-fixture.sh](scripts/make-bootstrap-fixture.sh), so a package built from the current tree ships a pointer to a file it does not contain
- Library — a dataset browser: a table of a dataset's recordings with ingest metadata, the dataset's declared subject fields and up to three tags per row, and a details drawer with the recording's distinct codes and the deployment's vocabularies. For every dataset; on a release-gated one the displayed subject fields must be part of the equivalence class. Subject fields are per recording, fixed choices only, and arrive from the pool sidecar or a published dataset's subject table (plan in [docs/engineering-notes/dataset-browser-plan.md](docs/engineering-notes/dataset-browser-plan.md), 2026-11-18; five phases, phase 1 built: `GET /datasets/{id}/browse/` with the ingest columns and the sort allowlist; phase 2 under way, with the subject schema, member values, their endpoints, the browser's subject column, the submission sidecar key, the subject-table import and the displayed fields on a gated dataset built, so phase 2 is complete; phase 3 built: up to three tags per row with `GET /recording-tags/` for the rest, and `GET /annotations/api/v1/recordings/{hash}/codes/`; phase 4 built: a Browse tab on the dataset page with the shared `DataTable` and `RecordingDetailsDrawer`, and the folder tree reading the whole membership; phase 5 built: filters by modality, subject field and tag with facet counts, and the catalogue page of released datasets, so the plan is complete; number subject fields with a range filter added 2026-11-19 for ungated datasets; a CSV export of the table is left for later)
- Library — a dataset properties panel on the dataset page: the distribution of each subject field (a histogram of a number field, the counts of a field's choices) beside the dataset's origin, licence and release facts, so a reader sees what a dataset holds before filtering it (noted in [docs/engineering-notes/dataset-browser-plan.md](docs/engineering-notes/dataset-browser-plan.md#decisions))
- Federation — carry a dataset's folder structure to the peer, so a recipient expecting a layout (BIDS) receives one (`DatasetItem.folder` already describes the tree on the owning side; the federated listing and the FUSE mount are what flatten it)
- Infrastructure — give a project a release version of its own, for 0.4: a package has one version, the platform's `__version__`, so a project change cannot be released without a platform release. [scripts/make-bootstrap-fixture.sh](scripts/make-bootstrap-fixture.sh) refuses to sign a version that is not above the newest platform tag, and both the tab upload and [scripts/update.sh](scripts/update.sh) refuse a package whose version is not above the installed one, so a deployment on the current platform release has no way to take a newer build of its project. To settle: where the project version lives (its `AppConfig`, read as `requires_platform` is, or a tag in the project's repository), how the manifest carries it beside the platform version, and what "newer" means to the packager's signing gate, the upload check, `update.sh` and a rollback when only the project version moved. The agent applies a release with the installed `update.sh`, so the comparison has to ship one release before the first package that relies on it
- Infra — a deployment-local compose overlay the deploy scripts honour, for pins and tweaks that must survive an update (explicit `-f` flags suppress the override file Docker would otherwise load on its own, so today there is nowhere for them to live)
- Infrastructure — keep a local-mode distribution in local mode across an update: without `PROXY_DOMAIN` a package's start.sh runs the development compose file, while `update.sh` always adds the production overlay, so the first update silently turns such a deployment into a production one — `FRONTEND_URL` becomes mandatory and a placeholder value stops the run at `migrate` with the services down, and plain HTTP answers with a redirect to HTTPS on a host that has no TLS in front. Found on 2026-09-29 upgrading a 0.1.0 project package locally; a deployment already in production mode is unaffected. Either `update.sh` follows the mode start.sh chose, or it refuses a local-mode deployment before the snapshot and says what to set
- Compute — ship pre-generated lead fields as PWA-cached static files (backend, deploy wiring, service-worker rules and the SPA's fetch all shipped; what remains is confirming the caching behaviour against a deployment that serves the generated tree)
- Recordings — rename the recordings `import_recordings` created with lower-case `stored_name`s, which every by-hash route answers 404 for on Postgres (the naming was fixed 2026-10-08; existing rows and their files on disk still carry the old names). A management command that upper-cases the hex part and renames the managed file in one audited step, skipping linked recordings, whose file is not named after it
- ✅ Recordings — the submission spool's rows kept out of the database backups (2026-10-11: the borg dump is the deployment's database in the custom format with `--exclude-table-data` for the spool's table, and the pre-update snapshot passes the same flag; a restore or a rollback brings the table back empty. Pinned by the emitter's tests, the fakebin and real-Postgres update tests and the restore drill; [recordings/README.md → Submissions](recordings/README.md#submissions))
- Recordings — linked recordings: a way back for a refused file, and a check a preserved-mtime replacement cannot pass (the feature shipped 2026-10-08; see the entry below)
- Recordings — keep duplicate non-EEG channel labels addressable: the de-identification pass makes EEG labels unique but leaves non-EEG duplicates as they are, so two channels that canonicalise alike (`ECG` twice, `ECG+` / `ECG-` from a Natus `Data.ChanNames`, HEOG and VEOG both `EOG`, `EOG1` / `EOG2`) are stored under one name, and the viewer, which claims a label for one setup channel, and the compute loader, which de-duplicates by name, can reach only the first. The fix is a collision fallback for them like the EEG one, keeping the distinguishing token as a canonical that reads back as itself, which bumps `DEIDENTIFICATION_VERSION` (deferred 2026-10-17, when pass version 4 settled the rest of the channel-label conventions) Pass version 6 makes this commoner: an unplaced muscle channel is `EMG`, so a file with `EMG` transducers stores several of them, and a study's two diaphragm channels, or `Audio` beside `Audio Volume`, share a name under a channel map. The PSG module's setup survives this; the compute loader still reaches only the first.
- Recordings — MEG and SEEG channel names at ingest: the de-identification pass knows neither modality, so an Elekta / MEGIN export loses 385 of its 388 labels to `MISC_<n>` (the sensors `MEG0112`…, the EEG `EEG001-REF`…, the stimulus and head-position lines) and a stereo-EEG file 142 of 145 (its contacts, `LINM1`…). The viewer's MEG module (meg-module, 2026-11-23) builds its regional montages from the sensor names, so it serves files opened in the viewer directly and finds nothing in a stored copy, and a stored stereo-EEG recording does not say which contact is which. The route for both is a plugin vocabulary a deployment that holds such recordings enables (`meg`, `seeg`), not the shipped vocabulary, which stays generic: registered names are deployment data, sealed per recording, with no `DEIDENTIFICATION_VERSION` bump, and a channel map cannot carry them, since it chooses among stored names and cannot name an intracranial contact. That also settles the MEGIN names being a vendor's: they reach only a deployment that chose them, and a helmet's 306-channel layout names its vendor whatever the labels say. What `register_channel_names` lacks: signal types beyond `eeg` and the auxiliaries (`meg`, `seeg`), a pattern registration for contacts (shaft letters plus a number, named per implant, so not a list), a recording declared stereo-EEG at upload or import (shaft `A` contact 1 is `A1`, so the reading has to be per recording) and an order by shaft and contact. Each plugin needs an assessment-log row; contact names encode the implant plan. The SEEG half is phase 1 of linking a recording's contacts to the segmentation in its attached imaging, highlighted in the OHIF frame while the pointer is over an event ([docs/engineering-notes/seeg-contact-linking-plan.md](docs/engineering-notes/seeg-contact-linking-plan.md)). Built for stereo-EEG: the pattern registration, the declared modality reaching the pass, the order by shaft and contact and the [`seeg` plugin](plugins/seeg/README.md) registering the pattern, which completes phase 1. Phase 2 is built in the viewer interface: an attached study shown beside its recording, in the radiology view's dark theme while the EEG stays light. Phase 3 is built: hovering an event's label posts its electrode names into the pane's frame, and the OHIF configuration marks the segments labelled with those names. It was driven against a running OHIF 3.13 on 2026-11-25, which found that a stored stereo-EEG recording does not open in the viewer at all, since no edition registers a `seeg` importer. Phase 4 is that, built the same day: a private `seeg-module` opening a recording in the EEG viewer with stereo-EEG settings of its own, carried by the builder's local profile, so the public full edition still opens no stereo-EEG recording. Phase 5 is built on 2026-11-26: a study places its contacts from a 3D Slicer markups file (positions, with an optional orientation, radius and type, so scalp arrays and MEG sensors fit too), and the frame marks a hovered contact as a disc in each 2D plane that cuts it and a sphere with a ring in 3D. Phase 6 the same day: the contacts of the seizure events under the EEG viewer's main cursor light up as it is dragged, the events counted by a HED setting defaulting to the seizure terms. Next are the hover over an event on a trace, centring the images on a contact on click, opacity settings that let the 3D view show contacts inside the structures, and readers for a BIDS `electrodes.tsv` and for formats that record orientations. Since 2026-11-28 the upload form offers `seeg` only where the plugin is enabled, and upload and import refuse it where no pattern is registered, because the names cannot be recovered after the pass. The MEG half is not started: no `meg` plugin and no sensor names, so the upload form does not offer `meg` until that vocabulary exists.
- Recordings — widen Natus / Xltek coverage beyond the verified headbox (the reader shipped; one headbox, one ERD schema and full-rate-only files are the verified surface, and everything outside it fails closed rather than guessing)
- Viewer — finish the worker settings auto-sync
- Additional getting-started scenarios
- Recordings — contract tests + load-bearing flag for `preservation.write_original` byte integrity
- Shared batched-permission helper + paginated list endpoints (activity, library, annotations)
- Library — a tag page, and cursor paging for a tag's items before it is built (design in the entry below)
- Activity — optional periodic integrity-check Celery task
- Activity — close the bulk-operations audit-trail gap (the core closure shipped; the optional opt-in registry and lint follow-on did not)
- Tooling — pre-commit / CI banner when a LOAD-BEARING file is in the diff
- Tooling — additional review-agent workflows for load-bearing features without coverage (PHI sanitisation, object-level permissions, multi-step atomicity, audit-trail tamper-detection)
- Testing — integration-test layer for cross-app contracts
- Testing — container-based integration tests for the bootstrap pipeline (Tier 3)
- Recordings — duplicate-content detection on upload (file_hash collision policy)
- Recordings — share an individual recording after upload (the grant endpoints are read and revoke only; there is no POST to create one)
- Viewer — consume the viewer as a published edition rather than a submodule build (decision 2026-09-03, recorded in the entry; the setup-skeleton half of that entry shipped)
- CI/CD — full-stack pipeline: build → setup scripts → init → unit + integration (consolidates the two Testing entries below; the `stack-smoke` and `bootstrap-fixture-smoke` jobs are the first rung, the compose integration suite and the production-overlay path remain)
- CI/CD — run `vue-tsc` / `vite build` in CI (vitest runs in the `frontend` job; the typecheck and build are blocked on the viewer's types being a declared dependency — see the viewer distribution decision under the manifest-driven setup entry)
- Setup — single discoverable entrypoint (Makefile / justfile) for setup and management tasks
- Setup — `manage.py doctor` preflight (env completeness, Docker version, free ports, DB / Redis reachability)
- Federation — tailnet network layer + management-command flow (slice one — `federation/services.py` extraction + peer/grant/`check_peer` commands + grant-renew — in progress; network layer prefers Route B dual userspace roles; grant-request protocol and SSRF host-suffix carve-out deferred; see [engineering note](docs/engineering-notes/federation-tailscale.md))
- Privacy — purge-time audit tombstoning for patient-side snapshots (Recording / annotation content persists in `ObjectChangeLog` after a recording purge; extend the erasure engine to tombstone the purged object's audit rows after a retention window — the subject-erasure tombstone mechanics in [activity/erasure.py](activity/erasure.py) are the building block)
- Privacy — dataset snapshots sealed before keyed digests: `served_manifest` serves a member's old text digest as `withheld`, but `manifest_hash` is still a plain SHA-256 over the sealed manifest, so for a snapshot with one withheld annotation member a reader could rebuild the manifest from a guessed text and test it offline (several such members multiply the guesses). Withhold `manifest_hash` from readers the text is withheld from on such snapshots, or note it in the release docs. Found in the re-review of the keyed-digest fix, 2026-12-21; no affected snapshot was found in the rehearsal data.
- Privacy — *self-service* Art. 15 export endpoint (the operator command shipped 2026-08-28; `user.export.export_user_data` is already separate from the command so an endpoint would reuse it) (compile every row keyed to a user id — recordings, annotations, media, access rights, subscriptions, identity, audit references — into a portable bundle; complements the erase_user inverse)
- Recordings — retention-window enforcement (the privacy notice states a ten-year retention for recordings and nothing implements it; `purge_deleted_recordings` only reaps rows already soft-deleted, so today the ten years elapse and the recording stays. Needs an age-based sweep keyed to a configurable window, an operator confirmation step rather than a silent mass delete, and a decision on whether the clock runs from upload or from the acquisition date the header no longer carries)
- Recordings — transfer ownership, or release to a pool detached from the account, before account erasure (`Recording.author` is `on_delete=CASCADE` and the reverse `GenericRelation`s cascade with it, so erasing an account destroys the uploader's recordings **and every annotation on them, including other people's**. That is the intended policy for recordings whose original annotations are in the database, but it leaves no option for data colleagues depend on. The notice discloses the consequence in the meantime)
- Infrastructure — revisit Borg encryption mode once passphrase custody exists (`bootstrap.sh` initialises `--encryption repokey`, which stores the key inside the repository wrapped by `BORG_PASSPHRASE`. With an off-site evidence host holding that repository, a copy plus the passphrase is full read access. `keyfile` mode keeps the key on the application host and leaves the remote repository undecryptable on its own, closing exactly the case an off-premises evidence host opens. It is not a free swap: losing the keyfile loses the backups even with the passphrase, and it turns one escrowed secret into two — so it follows the passphrase-custody arrangement in [docs/operations.md](docs/operations.md), never precedes it. Revisit deliberately rather than switching a flag)
- Annotations — a server-side vocabulary allowlist for `Code` (**mechanism shipped 2026-09-02**: the registry in [annotations/vocabularies.py](annotations/vocabularies.py) validates API writes per `standard`, with `ANNOTATION_CODE_STRICT_VOCABULARY` for the closed-set posture — what remains is registering a real vocabulary and the free-text decision below. Original rationale: `annotations.Code` stored `standard` and `value` as free-form fields with no validation, and annotation bodies carry free text, so a project whose data-protection position depends on annotations carrying only a closed set of terms has a convention rather than a control. A teaching project is exactly that case: its position that the platform receives no patient personal data rests on coded annotations being recording-condition markers only — eyes open/closed, photic, hyperventilation, calibration, impedance — with everything clinical added afterwards *on* the platform. A per-project allowlist rejecting out-of-vocabulary writes, plus a decision on whether free-text annotation bodies are permitted at all for such a project, converts that into something describable to a supervisory authority. Same shape as the upload-disable switch below, and for the same reason: a position resting on client behaviour is falsified by one curious user, retroactively, for a patient who never consented to anything)
- Annotations — adopt HED-SCORE as the first external `Code` vocabulary (the allowlist above, generalised: the registry now exists in core; what remains is a `hedscore` provider plugin shipping the vendored CC-BY schema. Since 2026-10-15 it is the platform's one finding vocabulary: the viewer's own EEG findings and the channel-readable physiology terms were removed, with both sets re-pinned at 2.0, the plugin's phase 1 is built (2026-10-16, [plugins/hedscore/](plugins/hedscore/README.md): the vendored schema, its index, a validator accepting a value placeholder only where its value class is numeric, a list of canonical channel labels or a finding group's number, and an endpoint serving the version and allowed branches), eeg-module's term index is generated from the same pinned schema and tied to it by a plugin test (2026-10-16), the viewer's picker over it and the SPA plugin passing the policy in are built (2026-10-17), with a new event named by its finding and a de-identified export carrying codes but no typed text, the picker's property sets, abbreviations, comparisons, side and dominance are built (2026-10-22), its repeat key, stamp mode, fields shown only for the findings they suit, finding groups numbered by `ID` and an annotate tool in the toolbar too (2026-10-22), and the teaching project's review route codes findings through it (2026-10-22), with codes saved inline with their event, annotation targets named by hash, and `hed` registered as a *confined* vocabulary whose readings the plugin holds to declared domains ([annotation-event-vocabulary.md § 9](docs/engineering-notes/annotation-event-vocabulary.md)). A teaching project's condition-marker set — manual eye closure and opening, photic stimulation, hyperventilation graded by effort — is one branch of that schema, so restricting the project to it converts the position into something rejected at the API; a project whose reviewers code findings needs the finding branches as well. Also supplies Phase 4 of the channel-de-identification plan with a target vocabulary, though tagging alone does not stop `Event.name` serving the vendor string. Design in [engineering note](docs/engineering-notes/hed-score-integration.md))
- Recordings — a deployment switch that disables upload entirely (browser-only deployments — a project that opens recordings from the user's own machine and processes them in the browser — exist; nothing derived from a local file reaches the server, which is what lets their privacy notice omit Art. 14 entirely and avoid an Art. 9(2) condition. But the upload endpoint is still mounted and reachable by any authenticated user, so that position rests on convention rather than on a control — one curious tester falsifies it, and the notice becomes untrue retroactively for a person who never consented to anything. A `RECORDINGS_UPLOAD_ENABLED=False` setting returning 404 from the upload endpoints — 404 rather than 403, so a disabled deployment does not advertise the route — plus hiding the frontend upload surface, would let such a deployment state that recordings *cannot* be received rather than asking that they not be sent. Worth a contract test, since the failure mode is an endpoint quietly staying reachable)
- Privacy — Art. 13/14 privacy-notice frontend surface (the template shipped 2026-08-26 as [docs/privacy-notice-template.md](docs/privacy-notice-template.md); what remains is serving it at the point of collection — nothing in the application links or shows it today — tracked in [docs/gdpr-compliance.md](docs/gdpr-compliance.md#known-gaps))
- ✅ Privacy — dataset release gating, Phase 7 of the [anonymisation plan](docs/engineering-notes/anonymisation-compliance-plan.md) (2026-09-24: the gate, the monthly cadence, the release record, the purge command and content pinning shipped 2026-09-23 under [library/README.md → Release gating](library/README.md#release-gating); the validating submission path with pooled ingest under the system user, the pool configuration on the dataset (2026-09-26, [library/README.md → Submission pools](library/README.md#submission-pools)) and the `library.release_dataset` maintenance operation under [recordings/README.md → Submissions](recordings/README.md#submissions); and the two reports, `dataset_access_report` (requests and distinct readers per member over a window, from `Activity` rows, archived ones included) and `dataset_anonymity_report` (the ¶ 41 record per release with the equivalence-class sizes over the pool through a project-registered class function), both also maintenance operations; and the release conditions on 2026-09-26, `select_by_class_size` for a selector applying k per class and the profile's m held per pool at intake and at ingest, with a withdrawal reaching the spool; and the curator review on 2026-09-27, approvals per member with a veto that removes the recording, and the approving curators as the run's sign-off. An adversarial review on 2026-09-27, after the branch was rebased onto the remote-maintenance merge, found fifty-three defects, all fixed by 2026-09-28; the worst was that any reader could hide a pooled recording from everyone, or delete it through a veto, by adding it to a gated dataset of their own, and arrival order leaked through sequential item keys and through annotation hashes keyed on the primary key. The gate now acts only on memberships its dataset controls, rollbacks respect pool and release rules, de-identification pass version 3 blanks the per-signal reserved field the gate now also refuses, and the submission body stays in memory until the gate has passed. Two residuals it recorded were closed on 2026-09-29: the pooled ingest re-dithers every file, so a receipt matches no downloaded member, and the gate refuses any record duration but one second; see the [assessment log](docs/anonymisation-compliance.md#assessment-log).)
- ✅ Privacy — load-bearing status for the anonymisation path, an `anonymisation` review agent and a currency for the assessment (2026-09-24, Phase 8 of the [anonymisation plan](docs/engineering-notes/anonymisation-compliance-plan.md): the release gate, the submission gate, the dataset reports, the assessment record and [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md) itself entered the load-bearing registry with their contract tests; the agent checks the vocabulary rule, the assessment log, the paragraph references and the document's Currency block on every diff; the block is mirrored in [epicurrents/assessment.py](epicurrents/assessment.py), printed by `grant_assessments`, warned about by `manage.py check` as `epicurrents.W020` once the half-year review is overdue, and pinned by [epicurrents/tests/test_assessment_currency.py](epicurrents/tests/test_assessment_currency.py))
- Privacy — annotation event vocabulary still fingerprints the acquisition software (**designed and built through the ingest translation 2026-09-24**: the acquisition set is a shared vocabulary on the viewer's `GenericBiosignalEvent` extended by `EegEvent`, each a JSON file its package ships, pinned copies registered as `epicurrents.biosignal` and `epicurrents.eeg`, and ingest translating a file's events into `Event` rows coded with those terms, fail-closed, through [recordings/event_translation.py](recordings/event_translation.py); the Nicolet `.e` mapping is built in the viewer's reader and as a table for its server-side converter; the viewer's EDF export carries the codes to the platform in the container it embeds as a footer, detached at ingest (2026-09-25); what remains is planned in [annotation-event-vocabulary.md § 8](docs/engineering-notes/annotation-event-vocabulary.md): submitting a locally opened file from the viewer's file menu to an export target the host application configures, with every reduction (range, channels, rate, amplitude) done in the browser by generic viewer-core export tools against the constraints the ingest profile publishes (the core selection transform, the anti-aliased downsampler, the EDF exporter's `selection` option, the published profile, core's export-target registry with its local-file rule, the viewer's export dialog and target menu, the SPA's upload target and submission template, and the teaching project's targets built 2026-09-25), and a teaching project's span, age, sex and recording labels; the footer's coded labels became `Label` rows the same day, written by one writer for the footer and a pooled submission's sidecar, with a release-gated deployment required to discard embedded text on both; a submission pool is configured from the dataset page since 2026-09-26, with a dedicated contributor group and a ledger per contributor the server resolves ([library/README.md → Submission pools](library/README.md#submission-pools)), and the teaching project registers a target per pool. The first submission from the viewer was followed end to end on a local stack on 2026-09-26, through the spool and the pooled ingest to an unreleased member, which found two defects since fixed: every plain file was stored marked `EDF+C`, and the permanent trail joined each pooled recording to its ledger. **Blocking for a teaching project**, which was not the case when this was deferred: that project's position is that nothing identifying reaches the platform, and a converter-derived event string that identifies the acquisition software — and through it the acquiring laboratory — is site metadata surviving inside the annotations that position depends on. Phase 4 of the channel-de-identification plan; converter-derived event ID strings and taxonomies are near-signatures of the vendor software. The translation mechanism — a per-vendor mapping registry beside the Phase 0 validator, plus the blob-vs-`Event`-row storage decision — is designed in [hed-score-integration.md §8](docs/engineering-notes/hed-score-integration.md); the shipped registry needs no change to accommodate it. Phases 1, 1b, 2 and 3 — ingest-time channel-block cleaning with author-private `source_*` capture, montage-shape assessment, federation-middleware parity, and canonical channel order — are implemented; see [engineering note](docs/engineering-notes/channel-deidentification-plan.md))
- Privacy — a keyed digest for pinning pooled content (a release-gated member's `stored_hash` is withheld from its readers since 2026-09-27, which takes the content pin with it; an HMAC of the stored digest under a server-side key would give the pin back without being matchable against a contributor's receipt. Build when a study needs to pin pooled content; the design and its costs are under [library/README.md → Release gating](library/README.md#release-gating))
- ✅ Privacy — `file_hash` off the wire (2026-09-22: the SHA-256 of the pre-de-identification upload was served to every reader and shown in the details panel, a bit-exact linkage and membership-inference key to the original. No response carries it now, the author's included; `Recording.stored_hash`, the digest of the de-identified file, is served instead, stamped at ingest, re-derived by `refresh_signal_metadata`, and backfilled with `backfill_stored_hash`. Assessment in [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md#design-gaps))
- ✅ Privacy — `created_at` month-truncated for non-authors (2026-09-22: the upload time reinstated the acquisition date at hours' resolution; it is now served exact to the author and superusers and as the first of its month to everyone else. The exact key set every non-author reader receives is pinned by [recordings/tests/test_grantee_visible_shape.py](recordings/tests/test_grantee_visible_shape.py), registered as load-bearing, so the next `Out` field fails the suite until the given-data table is re-read)
- ✅ Privacy — grantee-visible free text warned about and tags scoped (2026-09-23: every write of `display_name`, a collection, dataset, folder or tag name or description, or the bulk-rename prefix returns `warnings` from the heuristic in [epicurrents/text_hygiene.py](epicurrents/text_hygiene.py) (person-name shapes, digit runs, dates, plus per-deployment `TEXT_HYGIENE_PATTERNS`), surfaced as a toast in the SPA; push bodies name the recording by its hash-prefix handle; `list_tags` and every other tag endpoint answer by reach, with creation reserved for staff by default and staff-created tags curated for everyone; the privacy notice template says labels are shown as typed. A warning, not a control: the text is still stored and shown as typed. Assessment in [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md#design-gaps))
- ✅ Privacy — contextual-assessment record on grants and the reassessment sweep (2026-09-23: `AccessRight.assessment_reference` / `assessment_date`, the sharer's dated reference to a documented contextual finding, settable on the dataset, recording and federation grant surfaces and in the dataset page's access panel (with a document-kind selector and an expandable explanation of what to record), visible to the giver, the object's author and superusers only, exported under the grants a subject gave and scrubbed on erasure; `manage.py grant_assessments` (also a maintenance operation) classifies every active grant as `none`, `current`, `stale` or `reprocessed` for the six-monthly sweep and the runbook's new after-incident step; `explain_access` names the assessment on the winning row; the `phi-exposure` agent gains the given-data currency check. Phase 6 of [the execution plan](docs/engineering-notes/anonymisation-compliance-plan.md))
- ✅ Privacy — annotation export labelled and given a withholding mode (2026-09-23: format version 3 carries `data_classification: pseudonymised_personal_data` and the de-identification pass versions of the exported recordings in both formats; `withhold_text=true` withholds the text of every row the exporter did not write, own rows and machine-produced findings excepted, through the redaction module's own decision; the Export annotations page offers it as a switch and states what the file is. The tier is unchanged. Gap closed in [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md#design-gaps))
- ✅ Privacy — per-recording record of the de-identification applied (2026-09-23: `RecordingMeta.deidentification_version` and `annotation_text_preserved` stamped at ingest, the READY audit row sealing both with the ingest privacy overrides in force, `deidentification_report` presenting the record and flagging recordings behind the current pass, also as a maintenance operation; a pinned source digest ties `DEIDENTIFICATION_VERSION` to the two de-identification functions. The ¶ 41 gap is closed in [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md#design-gaps))
- ✅ Privacy — "anonymous" / "anonymisation" wording swept out of code, UI strings and documentation (2026-09-22: `AnonymizeEDFHeader` is now `DeidentifyEDFHeader` with the old name kept as an alias for project pipelines; the token panel, upload form and the FAILED-serving API error say de-identified; the published data-protection page is edited in the docs submodule and ships with its next release. The rule is in AGENTS.md → De-identification; the assessment is [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md))
- ✅ Privacy — `AccessRight.apply_middleware` model default flipped to `True` (2026-09-22: every API and command path already defaulted it to `True` while the model said `False`, so an ORM-created row was a raw grant by omission. Default change only, no row rewritten; an explicit `False` is now the deliberate act of granting the raw file. Behaviour change for project code recorded in the CHANGELOG)
- Federation — erasure path for remote data subjects (a `(peer, remote_user_id)` sweep across `AccessRight` grants and `FederationAuditLog` rows for Art. 17 requests arriving from a peer's user)
- ✅ Federation — media files reach a peer only where the grant says so (2026-12-20: `AccessRight.include_media`, required on a direct federated grant on a media file and what lets a federated dataset grant carry its media members; existing direct media grants were marked by the migration, dataset grants were not. Still open: no de-identification exists for media, so what an acknowledged grant serves is the file as stored, and image metadata stripping is a longer-term item)
- ✅ Security — one delegation cap on every grant surface (2026-12-20: `epicurrents.granting.confer_refusal` is the request-free core the dataset, DICOM and federation grant paths share; the cap follows the terms the grantor is served rather than a fold over rows, and bounds a grant's expiry by every row it rests on; federated grants are read-only, capped, for trusted peers only, re-capped on renewal and revocable by the object's author; write implies read; upload grants de-identify unless `raw` is named)
- ✅ Security — annotation text fails closed in stored and served bytes (2026-12-20, S-H2: pass version 11, one `is_annotation_label` predicate for parser, strip and wire pass, ingest refuses a length its header does not describe and a TAL signal under another label, `annotation_text_preserved` read from the bytes, the wire pass zero-fills and blanks rather than passing bytes through, de-identifying readers refused a file no pass reads, the slice route cut by the header; canonical units and two-digit ECG/EMG numbers in the same version; file times at the epoch and no `Last-Modified`/`Etag` on the offload; DICOM stamp `NO`. Still open: files stored by older passes keep their text until re-uploaded, so run `check_stored_recordings` after upgrading; a project that builds its own serving pipeline is not reached by this; a narrower `SEEG_SHAFTS` pattern per site (5a-01) is not done)
- Recordings — tell the uploader when a signal whose label holds `annot` carried samples: the pass reads such a signal as annotations and overwrites its records with timekeeping (pass version 11, by design, since reading a signal as annotations costs samples and never text), but nothing on the recording says so. Needs an ingest notice the author sees on a READY recording, which the platform has no channel for yet: the upload and PATCH `warnings` are answered before ingest runs (raised in the PR 45 re-review, 2026-12-21)
- ✅ Security — a delegate's grants lapse with the delegate's own right (2026-12-20: every `AccessRight` row is settled at read time by `epicurrents.permissions.settle_rows`; a row from anyone but the author or a superuser stands only while standing share and read rows reach its giver, down every chain, and conveys no more than the giver holds now; reads, peers, dataset grants and memberships, writes, dataset management, sharing onward and the rollback permission all count standing rows only. Open: a deactivated account still shares, as it did before; whether deactivation should lapse its grants and memberships is not decided)
- Infrastructure — extend the reverse-proxy byte offload to media downloads (recordings shipped; media still streams through a gunicorn thread)
- Recordings — retire `preserve_annotations` in favour of permissioned annotation publication (the flag puts a second, permission-free copy of clinical text in the stored file, which a project's raw-serving grants hand out verbatim; the annotations are already in the database behind permission checks)
- User — drop `django.contrib.admin` from INSTALLED_APPS (the admin surface is retired; what remains is the `django_admin_log` table, which sits outside the hash chain and outside `erase_subject`, plus the static tree and the `messages` dependency the app keeps load-bearing)
- Evidence host — support more than one instance sending to it (a separate evidence host per deployment is largely redundant, but the current one is single-tenant in the half that matters. Borg is nearly there: a second instance needs only its own key, its own `--restrict-to-repository` path and its own forced-command line, and each repository is encrypted with its own passphrase so the host holds ciphertext it cannot read. Loki is not: there is one shared `shipper` credential, so revoking one instance revokes all; the `host` label that distinguishes instances is asserted by the client, so any instance holding the credential can forge or suppress another's stream, including its dead-man's absence rule; and the rules hardcode `host="epicurrents-app"`. The anchor receiver's `job="anchor-receiver"` label is client-asserted in the same way, so the shipping credential can forge the `audit.anchor_received` line whose absence is the anchoring dead-man; a tenant for the receiver's own lines closes that. The receiver also takes a correctly signed bundle a second time, since it does not compare `created_at` with the newest one stored: a replay that moves a head back is reported as `chain_shortened`, but one from a quiet period passes and writes `audit.anchor_received`. Refusing a bundle no newer than the last stored belongs with the tenant, since until then the same credential can write that line without a replay. Real multi-tenancy means a credential per instance with Caddy injecting `X-Scope-OrgID`, absence rules generated from a roster of expected instances rather than one literal, and per-instance Alertmanager routing. Storage needs a quota per instance too, or one runaway deployment fills the disk for everyone. **And note the non-technical half:** hosting another controller's security logs makes the evidence host operator their processor, requiring an agreement — logs carry IP addresses and actor ids in the clear, unlike the backups)
- Security — detect unauthorised direct database / filesystem access (the audit trail only sees writes that went through Django; a direct `UPDATE` or a shell on the recordings volume leaves the hash chain valid but no longer descriptive — three architectural moves (model-gated audit registration, an append-only evidence-host topology, off-host chain-head anchoring with a federation-countersigning option) plus eight in-stack phases from an audit-coverage check through DB role separation, Postgres connection/DDL logging, a stored-file sweep, a honeytoken, and stack hardening, and the host controls that cannot live in compose; see [engineering note](docs/engineering-notes/intrusion-detection-design.md))
- Platform — tables an archived project or a disabled plugin leaves behind (5e-01 remainder: switching is now refused in production and the purge skips a row the database refuses, but `erase_user` still unlinks the subject's files before `user.delete()` commits, so a refused delete leaves the files gone and the erasure undone; a refused purge row likewise loses its file before the row; and nothing lists non-project tables holding a foreign key into a core table. Wanted: unlink on commit in `erase_user`, the purge's delete and unlink paired, and a `manage.py check` naming such tables. Both pipelines are load-bearing)
- Recordings / Viewer — composite studies: a vendor-neutral study document for multi-test examinations (nerve conduction, F-wave, EMG and MUP first; H-reflex, repetitive stimulation, single-fibre EMG and evoked potentials later), canonical English names mapped by the submitter in the viewer before upload, and measurements made in the viewer and bound into the tables (design in [docs/engineering-notes/composite-study-document.md](docs/engineering-notes/composite-study-document.md), specification plan in [docs/engineering-notes/composite-module-plan.md](docs/engineering-notes/composite-module-plan.md), 2026-11-15)
- Recordings — keep the muscle of a single-file EMG recording: the EMG converter labels its channel `EMG` and drops the muscle a Sierra export names, since an EDF label holds 16 characters and the de-identification pass stores no muscle name. The plan is the `epicurrents.anatomy` vocabulary of the composite plan (point 5), built in viewer core and pinned by the platform, with the muscle and side as fields of the recording checked against it, filled from the converter's sidecar; the field is grantee-visible, so the given-data tables of the compliance assessment move with it (deferred 2026-12-03)
- Recordings — converter options at upload: a command converter takes its arguments from settings, so the EMG converter's KeyPoint rate (24 kHz) and WAV full scale (50,000 µV) apply to every file of the extension. An upload field the converter is run with needs a declared, validated option set per converter, so no client value reaches a command line unchecked (deferred 2026-12-03)
- ✅ Recordings — `RECORDINGS_DIRECT_UPLOAD`, a deployment-level switch closing the direct upload route (**shipped 2026-11-15** for EDF and BDF: [recordings/direct_upload.py](recordings/direct_upload.py), [recordings/README.md → API](recordings/README.md#api). The header is checked as the body arrives, by an upload handler that writes nothing until it passes, and the gate's own `validate_file` is the check; the length and a container's footer are checked once the body has arrived, before staging. A hypnogram, a channel map and `preserve_annotations` are refused with the route closed. A project names the accounts that keep the route with `register_direct_upload_allowance`, and the composite module registers its format's header length and check with `register_prepared_check` when it lands. The gate's header checks cover every field that takes text: transducer blank, unit known, prefiltering in the de-identifier's form, and on this route a label the platform stores or `MISC_<n>`; the viewer's de-identified export writes the first three that way (edf-reader `EdfEncoder`). Decided 2026-11-15: a channel whose label the platform does not store is refused with the route closed, and the person renames it `MISC_<n>` or drops it in the export; the viewer does not rename it. Whether a pool takes a `MISC_<n>` channel is its profile's to say. As planned: read with `env_bool`, default on, since every existing deployment relies on it). Off, the upload endpoint accepts only files the viewer prepared — an EDF whose identification fields are blanked and which carries no annotation text, as the submission gate checks without a pool profile's values, the viewer's export container, a canonical composite file with no source names — and refuses anything needing conversion or mapping on the platform before writing anything, as a refused submission does. The educational review project needs it, and so does a deployment whose clients must prepare every file before sending it; the switch does not stop labels a user types, `original_name` and `display_name`, from arriving; the operator's `import_recordings` stays outside it, running on the host with files the operator already holds
- ✅ Permissions — a grant written by code is checked when it is made (2026-12-27: `epicurrents.granting.give_access` writes a user or group grant only where its giver may give it on the stated terms, and raises `GrantRefused` with a reason otherwise; for project workflows, which wrote `AccessRight` rows directly and got no signal when one conveyed nothing. The platform's own grant endpoints keep their own checks, since they answer 409 and 403 to a person and log refusals. [epicurrents/README.md → Permissions](epicurrents/README.md#permissions))
- ✅ Permissions — a right to annotate, `AccessRight.can_annotate`, apart from reading and writing (2026-12-27: adding an annotation takes a readable object and either the right or `can_write`, where any read right was enough; the right on a dataset reaches the members whose adder could confer it, and on a recording or study what is attached to it; a grantor confers it only when they hold it ([epicurrents/granting.py](epicurrents/granting.py)); a share token and a peer grant never carry it. Existing user and group read grants were given the right by the migration, and new grants leave it off. Changing an annotation stays with its author. [epicurrents/README.md → Permission functions](epicurrents/README.md#permission-functions))

### 🟢 Low
- Context menus for annotations and signal selections
- Annotations — annotating through a share link, by invitation
- Annotations — seed the `AnnotationKind` token vocabulary (possibly project-specific)
- Annotations — tie an annotation set to the signal version it was made on. A reviewer's annotations are made against what the viewer showed, which is the recording's default version, and that changes when a stage is enabled, disabled or rerun; nothing records which one it was, so a set cannot be told apart from one made before the change, or compared with the same events on another version to see what a correction did. Waits on versions for processing results, the other half of the lifecycle; until then an annotation refers only to a time position, which no reconstruction stage moves.
- Annotations — keep the annotations a user makes in the platform's own viewer. The viewer holds each reading of a recording in an annotation set, with imported ones locked and the user's own editable ([frontend/README.md](frontend/README.md#opening-a-dataset-in-the-viewer), 2026-12-23), but the core SPA saves nothing: what a user adds is lost when the page closes, and only a project saves annotations. The right to annotate (`AccessRight.can_annotate`) decides who may. To settle: whether a save happens on every change or on request, and how a user's stored set is told from another's. The teaching project's review sync writes one set through the annotations API as it changes and is the pattern to take into the platform.
- Viewer — release core, the modality modules and the interface with annotation sets, and move [frontend/viewer-pin.json](frontend/viewer-pin.json) to an edition carrying them. The pinned one opens recordings without the sets, and the teaching project's reviews need them.
- Annotations — carry the annotation-text rule into the two places outside this repository (the viewer renders an event whose `name` is empty and `text_withheld` true, which under a de-identifying grant is now every event a caller did not write — confirm it shows the row rather than a blank line; and a project that reads `Event` and `Label` rows through its own endpoints should resolve terms and call `annotations.redaction.withheld_row_ids` like the core surfaces do. The one that does today gives its readers raw grants, so nothing there behaves differently yet — this is about the rule holding when a grant is made de-identifying)
- Federation — give a denied inbound probe's `Activity` row its target (the `deny()` helper in [federation/api/v1/ninja.py](federation/api/v1/ninja.py) carries the probed identifiers in metadata even when the object resolved, so the row names what was asked for but not what was found; the `FederationAuditLog` row written beside it does record the resolved target, which makes this a consistency and query-convenience item rather than a forensics gap)
- Viewer annotation persistence through the platform API
- `scoped-event-log` — JSON export / import + hide empty context line
- Viewer — Migrate epicurrents packages from webpack to Vite
- Viewer — defer resource open until activation setup completes (replace the re-dispatch band-aid)
- Viewer — give the reader worker substitutes the same treatment as the workers (the workers now share one dispatch; the substitutes are still hand-written and cover different sets, so the as-recorded view is missing on the no-SAB path for four formats — decide first whether substitutes are worth keeping)
- Viewer — additional EEG trend types (BSR/iBI, rEEG)
- Viewer — click-to-seek inside trend strips
- Viewer — live cascade montage mode for streaming single-channel recordings (EMG, NCS, …)
- Viewer — phase 2/3 of the cascade montage: per-row time axis, annotation routing, cursor-to-time inverse mapping, navigator viewport sized to `rowCount * pageLength`
- Viewer — cascade montage worker enablement (filters, derivations); phase 1 ships worker-bypassed reading raw source — see [cascade entry](#-viewer--cascade-montage-worker-enablement)
- Document the iOS PWA install flow for push notifications
- Borgmatic — README for the backup/restore workflow (the security pass is done; this is the operator walkthrough)
- Frontend README review
- Activity — split `audit.py` into focused submodules
- Testing — federation integration test harness (mock peer + two-instance smoke suite)
- Federation — bind the serving-relevant query parameters of the slice endpoints (`bnd` covers the `Range` header, so a captured download token cannot be widened to pull the whole file, but `/{hash}/slice` and `/{hash}/file/slice` take their time range in the query, which is deliberately unbound because intermediaries rewrite it. The escalation is bounded — a peer holding a token for one slice is already authorised for the whole object, so redirecting it between slices grants nothing new — which is why this is a consistency item rather than a hole. The fix is to fold the named parameters into the `bnd` digest rather than binding the query wholesale; nothing in the platform mints a token for those endpoints today, so the work is only worth doing alongside a client that uses them)
- Testing — narrow the `require_fuse` marker to the tests that actually need a POSIX host (the whole of [federation/tests/test_fuse_fs.py](federation/tests/test_fuse_fs.py) is gated on libfuse resolving, but the file builds its instances with `object.__new__` precisely so it needs none — its own docstring says so. With the gate lifted, 52 of 58 pass anywhere; the 6 that fail are `TestGetattr` plus `test_getattr_reports_output_file_size`, which call `os.getuid()` and so want a POSIX host rather than libfuse. The cost of the current breadth is that the FUSE client is unverified on any developer machine that is not Linux or macOS — the request-binding work refactored every call site in it with the whole file skipping silently, and the assertions it broke were only found by lifting the gate by hand)
- Activity — document and auto-handle rollback ordering for cascade deletions
- Polysomnography — the ingest half is done; the viewer module, scoring and automated staging remain
- Compute — generalise channel-type assumption beyond EEG (PSG / MEG)
- Compute — check whether MNE community has already discussed the sphere-centre singularity
- Compute — MNI152 cortical surface mesh for 3-D source-localisation view
- Compute — EEG processing-tool expansion (SpikeNet + ML models, preprocessing / qEEG) — survey + phased plan in engineering notes
- Normalise hex hash convention to lowercase across recordings + annotations
- Infrastructure — make the web image's entrypoint skip the postgres wait for DB-less commands
- Infrastructure — revert to single `data` volume + `volume.subpath:` once Podman's Docker-API translates it
- Infrastructure — decide whether the Docker Engine floor of 25 still earns its keep now that `volume.subpath:` is gone
- Recordings — recoverable ingest state machine so a dropped Celery task is re-derivable from `Recording.status` (the broker now persists with an `everysec` fsync window; this closes the remaining second and also covers a worker dying mid-task)
- Tooling — schedule periodic `phi-exposure` full-surface sweeps (prompt keyword `full-surface`); the per-commit gate stays diff-scoped
- Compute — move lead-field computation into a Celery task (bounded synchronous computation shipped as the interim guard)
- Dependencies — migrate `psycopg2-binary` to psycopg 3 (or source-built psycopg2) so libpq/OpenSSL fixes reach production
- Testing — Playwright end-to-end suite against the running stack (login → upload → view)
- Documentation — root `CONTRIBUTING.md` pointer to `docs/developing.md`
- Recordings — `import_recordings` logs operator source paths that can embed patient identifiers; log the job-file id / stored_name instead
- Recordings — retention pruning for completed / aborted `ImportJob` rows (source paths + error text currently persist indefinitely)
- Federation — per-peer opaque pseudonym for the outbound JWT `sub` (the local integer pk is stable across every peer, so peers can correlate a user; also disclose the flow in the privacy notice)
- User — single-bundle Art. 20 export convenience (per-type `/mine` feeds + recording downloads already exist; a one-call bundle is polish)
- Infra — per-file hashes beside a package's file list, to tell an installed file that drifted from what the release shipped (idea, 2026-12-07). The signed manifest already binds every file at install, so the value is afterwards: `--check-archive` naming the locally modified files an update will overwrite (the hand-edited `Dockerfile` case), and pruning or a rollback keeping and warning about a listed file someone edited instead of deleting it. It detects drift, not tampering, since whoever can write the tree can rewrite the installed list. It must be a sibling file such as `FILESUMS` in `sha256sum` format, never hashes inside `FILELIST`: the agent runs its own older [update.sh](scripts/update.sh) against a new package, and one reading `hash  path` lines as paths would prune every file the previous release listed.
- Infra — copy a project or plugin into a package from what its git repository tracks (`git ls-files`) rather than from its working tree, and refuse an untracked file the builder has not named (idea, 2026-12-19, from the security review's 5e-03). Since 2026-12-19 the packager excludes a fixed list of secret names (`.env`, `.env.*`, key and certificate files, SSH private keys, the evidence-host credential files) and `update.sh` refuses them; a credential under any other name in a project's working tree still ships

### 🔍 Investigation
- Investigate the project loader ignoring `.env` (host runs and the CI drift gate silently load no project)
- Investigate a native notification companion app
- Investigate activity / changelog API user-data isolation (GDPR Art. 15 inverse)
- Investigate type-checking the frontend test files (nothing does today)
- Investigate Norwegian BankID as an additional authentication method
- Investigate Windows integrated login (Edge / Kerberos) as an additional authentication method

---

## 🟡 Viewer — finish the worker settings auto-sync

**The three-step fix below is superseded and must not be followed as written.** `syncSettings` now carries an `@deprecated` block saying "Do not call this function", and the canonical pattern is shipping `SETTINGS._CLONABLE` in the `setup-worker` commission, as `MontageService` and `TrendService` do. The problem this entry describes is still real — nothing relays a settings change to a worker after setup — so what is needed is a live-change relay on top of `_CLONABLE`, not the revival of `syncSettings`. The steps are kept below as a record of the original diagnosis.

The design exists in `epicurrents/core/src/util/worker.ts` (`syncSettings` helper) and `epicurrents/core/src/assets/service/GenericService.ts` (the `update-settings` action handler that registers main-thread property-change listeners and posts changes back to the worker). The intent: each worker subscribes to the fields it cares about, and any subsequent `coreApp.configure()` / `SettingsDialog` change on the main thread automatically flows to the worker.

Three gaps stop it from functioning today:

**1. No worker calls `syncSettings(map, postMessage)` to initiate subscription.** `syncSettings` is exported but never imported anywhere outside its own definition. Without that initial call, `GenericService.handleMessage` never receives a `{ action: 'update-settings', fields: [...] }` from a worker, so it never registers the property-update listeners that would send changes back.

**2. `syncSettings`'s internal model doesn't match how workers actually read settings.** The helper writes received `{ name, value }` pairs into a `Map<string, value>` supplied by the caller — but workers read their settings as `this.SETTINGS.app.maxLoadCacheSize` etc., from the bundled `core/config/Settings.ts` module-level singleton. Even if a worker subscribed, the resulting Map would be a parallel data structure that nothing reads from.

**3. The format worker's hand-rolled `update-settings` action handler is incompatible with what `GenericService` sends.** `edf.worker.ts` expects `data.settings = { ...whole object... }`; `GenericService` line 287–298 sends `{ field, value }` per individual change. The newer `edf.worker.ts` handler I added for the rolling-cache rollout (`Object.assign(SETTINGS.app, data.settingsApp)`) explicitly snapshots the whole app settings at `setup-worker` time — that's currently the only path that actually transports settings to the EDF worker, and it only fires once at startup.

### Fix plan

A self-contained cleanup PR, separate from the rolling-cache work:

1. **Reconcile `syncSettings`'s model with `SETTINGS`.** Rewrite it to update the worker's `SETTINGS` module singleton via dotted-path assignment (`field = 'app.maxLoadCacheSize'` → `SETTINGS.app.maxLoadCacheSize = value`), or — slightly cleaner — accept a target object and mutate it. The Map model is the wrong abstraction given the established way workers read settings.

2. **Call `syncSettings(SETTINGS, postMessage)` at worker boot** in every format/service worker (`edf.worker.ts`, `montage.worker.ts`, `pyodide.worker.ts`, …). One line each.

3. **Replace each worker's hand-rolled `update-settings` handler** with `syncSettings(SETTINGS, message)`. Removes the divergent message-shape expectations.

4. **Decide what to do about the initial state.** `addPropertyUpdateHandler` only fires on subsequent changes, not on registration. Three options:
   - Keep the explicit `settingsApp` snapshot at `setup-worker` time as the "initial state" mechanism (smallest delta, but leaves two parallel sync paths).
   - Make `addPropertyUpdateHandler` fire once on registration with the current value (cleanest, but might trigger unexpected handlers elsewhere — audit needed).
   - Have the worker's "subscribe me to fields X" message return the current values immediately as the response (custom protocol, no global behaviour change).

Recommended: option 3 — it keeps the auto-sync self-contained without changing the broader property-handler semantics.

Once finished, the rolling-cache snapshot in `EegService.setupWorker` (which manually packs `dataBlockDuration`, `maxLoadCacheSize`, etc. into the `setup-worker` commission payload) can be deleted.

---

## 🟡 Viewer — consume the viewer as a published edition rather than a submodule build

**The setup-skeleton half of this entry shipped; what remains is the distribution decision at the end.** The problem it solved was that the UMD lib build entered through a demo-wired setup where every module registered unconditionally, so a deployment needing only EEG, markdown and PDF still shipped DICOM and Pyodide. That entry point is gone: `setups/index.ts` in the viewer's interface package is the empty-default framework setup, registering nothing and taking a consumer callback, with `full.example.ts` as the all-in reference. The builder went further than the sketch below and trims the registry at build time rather than reading a runtime manifest — `vite.config.lib.ts` rewrites the setup registry to import only the active profile's registrars. The platform-side switch landed with it: [frontend/src/viewer/base.ts](frontend/src/viewer/base.ts) passes its own module registration into the framework app.

The sections below are kept because the reasoning still explains the shape of what shipped.

### Two shapes considered

| Approach | Boundary | Notes |
|---|---|---|
| Platform overrides the setup entirely | The platform calls `new Epicurrents()` directly and registers each module / importer itself. | Forces the platform to import every reader package and manage worker URLs (PdfImporter mutates `PdfWorkerSubstitute.source` on construction; the Vite `?raw` + `inlineWorker` glue lives in `setups/default.ts`). Duplicates worker-bundle plumbing across two build systems. |
| Manifest-driven skeleton in the viewer | A new `setups/skeleton.ts` exports a `createEpicurrentsApp(config)` that reads a list of module specs from `config.activeModules` (or a richer manifest) and registers only those. The standalone demo keeps `setups/default.ts` for its all-in build. | Keeps the worker-bundle / `inlineWorker` glue on the viewer side where the build already knows about it. Platform passes a manifest via `plugin.extraSetup` (e.g. `activeModules: ['eeg', 'doc-md', 'doc-pdf']`). Build command becomes `SETUP=setups/skeleton npm run build`. |

Recommended path is the second: keep the worker bundles and the Vite-specific `?raw` imports inside the viewer monorepo; let the consumer declare what it wants. The first option spreads the worker contract across two build pipelines and loses the cleanly bounded responsibility the viewer has today.

### Sketch

```ts
// frontend/viewer/interface/src/setups/skeleton.ts
export const createEpicurrentsApp = async (config?: ApplicationInterfaceConfig) => {
    Object.assign(SETUP, config)
    const coreApp = new Epicurrents()
    // …common pre-launch configure() block…
    for (const spec of SETUP.activeModules) {
        const module = MODULE_REGISTRY[spec]
        if (!module) {
            Log.warn(`Unknown module ${spec} requested`, 'setups/skeleton')
            continue
        }
        await module.register(coreApp, USE_SAB)
    }
    // …interface registration + launch()…
}
```

Each `MODULE_REGISTRY[name]` is a thin record holding the importer constructor and the `registerStudyImporter` calls — essentially the per-module block currently inlined in `setups/default.ts`, extracted into named units (`registerEegEdf`, `registerDocMd`, `registerDocPdf`, …). The default setup becomes a one-line list of every key in the registry; the skeleton takes only what the caller passed.

### Platform-side switch

After the skeleton lands:

1. Pass `SETUP=setups/skeleton` in `scripts/rebuild-frontend.sh`.
2. Platform's `ViewerPlugin.extraSetup` declares the manifest: `{ activeModules: ['eeg', 'doc-md', 'doc-pdf'], usePyodide: false }`.
3. Pyodide-dependent features (topomap, Python-side analysis) stay opt-in per deployment via the same `extraSetup`.

### Not in scope

- Refactoring the standalone `setups/default.ts`. It stays as-is; the demo build keeps loading everything.
- Trying to lazy-load modules at runtime. The manifest is build-time — we want the bundle to drop unused code entirely, not defer it.

### Refinement (2026-06-13): empty-default framework setup + publish to NPM

Clarifying the recommended second option above. The framework setup ships with no modules registered — just the interface — and the consumer registers the resource modules, their importers, and the services it needs through a small registration API (the parts the default setup currently hard-codes). This is a contained change, not a runtime-lazy-loading rewrite: strip the default setup down to the common pre-launch block, and expose the module registry to the caller. The build-time-vs-runtime tradeoff in the original "Not in scope" note is unaffected — the consumer still decides what to import, the setup just stops hard-coding it.

Concrete naming (decided): the framework setup becomes the default export at `setups/index`, and the all-in `setups/default` is renamed `setups/full` (the standalone demo build). The full implementation plan lives in the viewer repo's roadmap.

Two payoffs beyond per-deployment bundle trimming:

1. **Publish the framework (and modules) to NPM.** The consumer installs a prebuilt, versioned package instead of running the clone-and-build monorepo setup, which fetches each workspace package from its own repo and builds them in dependency order — the step that makes a clean-room / CI frontend build fragile (surfaced by the bootstrap-fixture work; the standalone smoke deliberately does not build the frontend for this reason). This is the platform-facing, hermetic-build enabler. Concretely, as of 2026-08-29 a fresh clone **cannot build the frontend at all**: the `frontend-build` service runs `npm ci` inside the viewer submodule but never `npm run setup`, which is what creates the `epicurrents/*` workspaces `npm ci` is then meant to install — and `node:20-bookworm-slim` carries no `git` for setup to shell out to. Both are fixable in place and neither is worth fixing, because publication removes the clone step rather than repairing it. Until then a deploy host must receive prebuilt bundles, which is what a distribution does.
2. **A zero-module build is trivial.** The empty framework with no modules is exactly what a bootstrap-smoke or a minimal embed needs — buildable without any module setup at all.

Both are viewer-repo work; the platform's interest is the NPM-published build.

### Platform decision (2026-09-03): a published edition, not a submodule build

The platform will not pin the builder as a submodule long-term. The intended supply of the viewer distributable is a builder-generated edition release — the builder's `<edition>-v<major>.<minor>.<patch>` tags attach the built edition (`epicurrents-lib.*` plus the standalone `index.html`) and its reproducibility manifest to a GitHub release — fetched into `frontend/viewer-dist/` at deploy by a script that pins edition, version and checksum in the tree, and later the npm packages above. The `frontend/viewer` checkout then becomes the development route for building the viewer from source, documented as such rather than required. Until that lands the submodule pin stands and the deploy host builds the viewer from it.

**The SPA's half is done (2026-09-11), for a deployment with no project.** The core types come from an exactly-pinned `@epicurrents/core` dev dependency — dev, because every one of those imports is `import type` and none of the package's runtime closure (`onnxruntime-web`, `webdav`, `@stdlib/*`) reaches the bundle. The toast helper, `ToastStack` and `AppIcon` are the platform's own files again, which is where they started; each imports nothing but `vue` and its siblings, so the copy carried no cascade. The interface's `announce` augmentation is inlined into [core-global-augment.ts](frontend/src/types/core-global-augment.ts) rather than named in `include`, because naming it puts a checkout file back into the compilation unit and that is the thing being removed. The viewer's export-target registry (2026-09-25) is mirrored there the same way until a core release carries it, as interfaces where core has type aliases, so pinning that release fails the build at each mirrored declaration to delete.

Measured rather than asserted: a base SPA build's sourcemaps carry 0 modules from `frontend/viewer/`, out of 371. A build for a project carries 238 of 648, and they split unevenly. `scoped-event-log` accounts for one — `Log.js`, in the main chunk, there so a project's `Log.warn(…, { announce })` reaches the viewer's callout pipeline. The other 237 arrive through a deliberately dynamic `import('#epicurrents/eeg-module/dist/components/EegEvent')` and its `EegLabel` sibling, which a project uses to construct annotations for viewer resources, and which pull the core runtime into a lazily loaded chunk. That copy of core loads only when the project opens annotations, but it is still a second copy beside the one the viewer UMD embeds, and the instances it constructs are handed to resources owned by the other.

### The project half goes through the viewer, not around it (2026-09-12)

`BiosignalResource.addEventsFromTemplates` and `addLabelsFromTemplates` take plain templates and let the viewer's own classes construct the annotations, so a project needs no eeg-module import at all. Everything a project sets by hand after construction is a template field in current source — `class`, `annotator`, and `locked`, the last of which the published `@epicurrents/core@1.0.3` types do not have, a small instance of the divergence recorded below. Two steps remain before a project can switch. eeg-module returns what it creates (done, eeg-module `33be453`), because the ids are generated there and a project has to correlate them with its own records. Core's interface still declares both methods `void`, and its base stub returns nothing, so a caller holding `BiosignalResource` cannot see that return until core follows. After the switch `scoped-event-log` is the only viewer import a project keeps; it is published, though at a commit behind the checkout's.

The prototype base viewer build under `src/viewer/` bundles the interface from source and stays on the checkout route, which is why a deployment is not checkout-free yet even for the base.

### The fetch shipped (2026-09-11)

[manage.py vendor_viewer](epicurrents/management/commands/vendor_viewer.py) installs the edition named in [frontend/viewer-pin.json](frontend/viewer-pin.json): one archive per edition, pinned by release tag and SHA-256, verified in memory and only then unpacked. `--check` compares a stamp written inside the destination against the pin and downloads nothing, which is the idiom [scripts/update.sh](scripts/update.sh) already uses for the Pyodide tree. The pin's `artifacts` is a map so a per-project lib can be added as a second entry without reshaping the file, and a `url` key overrides the derived release URL so a candidate can be tested from a `file://` archive before it is tagged.

Three details that are not arbitrary. An archive rather than a list of loose assets, because the edition emits a content-hashed worker chunk: a file list needs re-pinning whenever a chunk name changes, and a file missing from such a list is silently not fetched instead of being an error. The stamp records which files each artifact installed, so an edition bump removes exactly its own predecessor and leaves the per-project libs and the public-setup shim that share the directory alone. And the step runs unprivileged — viewer-dist is inside the code snapshot a rollback restores with rsync as the deploy user, so root-owned files there would leave a tree the rollback cannot overwrite.

**The pin names `full-v1.3.0` (2026-12-09).** The builder's release job attaches each edition as one `<edition>-<x.y.z>.zip` beside its reproducibility manifest, and the command reads a zip as it reads a tar, with the same screening before anything is written. A deployment fetches the edition instead of building it from the checkout; the per-project libs under `viewer-dist/<project>/` are still built from the checkout.

### What the npm packages are actually in (2026-09-11)

Reaching the checkout-free state needs `@epicurrents/interface`, `dicom-reader` and `nic-reader` published — the base build imports the first two and a project overlay the third. That was the whole of the remaining work until the registry was checked, and it is not: every already-published package has diverged from its source **while keeping the same version number**.

| Package | Version, local and npm | npm `gitHead` dates from | Checkout HEAD |
|---|---|---|---|
| `@epicurrents/core` | 1.0.3 | 2026-08-04 | 2026-09-09 |
| `@epicurrents/eeg-module` | 0.1.1-8 | 2024-02-18 | 2026-09-09 |
| `@epicurrents/edf-reader` | 0.2.0-0 | 2024-03-13 | 2026-09-09 |
| `scoped-event-log` | 3.2.2 | 2026-10-02 | 2026-10-02 |

`scoped-event-log` is the first row to close, on 2026-10-02: 3.2.2 was published from the commit the checkout is on, so a consumer installing it from the registry and one building from source now get the same code. The other three still answer the same version string with source states weeks to years apart.

So installing `@epicurrents/eeg-module@0.1.1-8` returns early-2024 code while the checkout at that same version is two and a half years newer. Publishing on a better cadence does not close that: a version string has to identify a source state before pinning one means anything, which makes a republish round the prerequisite rather than the three missing packages. Everything else the builder clones sits at `0.0.0` or `0.0.1` and has never been published at all.

The mechanism for keeping it closed is already in the builder rather than needing invention. `manifest.json` records each package's exact commit and npm records `gitHead` for each published version, so at **edition-release time** a package whose manifest commit differs from its published `gitHead` needs a version bump before the edition can be tagged. That fires when a release is cut rather than on every merge, which is what keeps it from becoming a per-tweak tax across twenty packages, and it makes "substantive enough to publish" mechanical while leaving the patch/minor/major call to a human.

### Two drift checks, specified and not built

Both follow from the shape above rather than from anything already broken, and neither is worth building before the first release exists.

**Edition against lockfile.** Once the project lib builds from npm while the public edition comes from a release tarball, one deployment runs two viewers from two supply chains. If those drift it runs two different cores, with no symptom until something behaves differently on one page than the other. Comparing the pinned edition's `manifest.json` package commits against [frontend/package-lock.json](frontend/package-lock.json) catches it, and the platform owns the check because the platform is what ships both.

**Published against source.** The edition-release gate described above, which belongs in the builder's release job.

---

## 🟢 Viewer — give the reader worker substitutes the same treatment as the workers

The reader workers now share one dispatch: `SignalReaderWorker` in core registers every commission a `GenericSignalReader` answers alike, each package adds `setup-worker`, and `BaseWorker.handleMessage` answers an unregistered action with a failure instead of leaving the caller waiting. The substitutes did not move. Each is still a hand-written `switch`, and they cover different sets: the EDF and Natus substitutes answer `request-signals`, the CSV, NIC, WAV and DICOM ones do not, so the as-recorded view is unavailable on the no-SAB path for those formats.

The failure there is at least loud — `ServiceWorkerSubstitute.postMessage` reports an unimplemented action rather than staying silent — which is why this ranks below the worker half rather than beside it. The decision to make first is whether substitutes are worth the extraction at all: the class docstring marks them **subject to deprecation**, and cross-origin isolation is no longer exotic. Retiring them removes more code than consolidating them would.

One thing to settle either way: a reader worker's `setup-cache` answers the shared-memory case with cache properties and the fallback case with a bare success, because a cache on the worker's own heap survives `postMessage` only as a structured clone with no link to the memory it stands for. `GenericBiosignalService.setupCache` is typed `Promise<SignalDataCache|null>` and `EegRecording` treats an empty answer as a failure, so a real worker running without the memory manager reports a cache setup failure by construction. That is the honest outcome — the substitute is what serves that configuration — but the contract reads as though a worker could satisfy it, and the type should say what the code means.

## 🟡 Viewer — finish opening large datasets

A dataset now lists its recordings and loads each when it is opened ([frontend/README.md → Opening a dataset in the viewer](frontend/README.md#opening-a-dataset-in-the-viewer)), which keeps a thousand-recording dataset from crashing the tab on open. Three pieces are left:

- **The navigator renders every listed study.** A dataset is listed from the browser's pages and the viewer's controls bar checks its position once per batch, which brought a thousand-recording dataset from about twelve seconds to under three; what is left is a main-thread task of most of a second while the navigator renders a thousand rows, which the opening status covers. Rendering only the rows in view would remove it, in the interface's navigator.
- **Opened recordings keep their reader.** Montage workers start on demand and stop when a recording goes out of view, which took stepping through a thousand-recording dataset from nine threads per recording opened to two, its reader's and its trends'. Those two and the signal cache stay until the dataset closes, so stepping through a few hundred recordings in one tab can still exhaust it; the viewer side is in the core ROADMAP ("Release the readers of opened recordings"), with why destroying older recordings was not taken.
- **Switching recordings costs about half a second.** Announcing a recording's montages together, starting their workers on demand and ordering the dataset's resources without a quadratic sort took a switch from about 740 ms to about 460 ms, and stepping back to a recording already opened from about 330 ms to about 200 ms. Most of what remains is drawing and filling the cache; the interface overhead still visible is Vue's `v-bind()` in component styles, which searches the whole document for each instance (`PlotYAxis`, `SplitPanelView` and the cursor overlays, about 20 ms per switch), and reading the 1,032 resources through reactive proxies for the navigator and the controls bar (about 10 ms).
- **The SPA declares the listing API itself.** `ListingStudyApp` and `ListedResource` in [datasetStudies.ts](frontend/src/viewer/datasetStudies.ts) stand in for declarations the `@epicurrents/core` dev dependency gains with the 2.4.0 release; move the dependency and delete them.
- **A project casts the studies its `onStudiesReady` hook receives.** [types.ts](frontend/src/projects/types.ts) types the hook with `DataResource` from the pinned `@epicurrents/core` dev dependency (1.0.3), and a project describes the same objects through the `#epicurrents/core` checkout alias, so its implementation holds one `as unknown as DataResource[]` to hand them to its own code. Measured 2026-11-22: neither description is assignable to the other. The checkout's adds `load`, `retryLoad`, `canRetryLoad`, `isListed` and `setListing`, and its `getMainProperties()` returns a wider map than the release's, so no variance trick on the hook removes the cast today. Two steps do: pin the core release that carries the checkout's declarations (2.4.0, the same move as the item above), then move the project's type imports from `#epicurrents/core` to `@epicurrents/core`, which is the project half recorded under "The project half goes through the viewer, not around it" and retires the alias in [tsconfig.app.json](frontend/tsconfig.app.json). Pinning alone is not enough: a project on the checkout alias stops matching again whenever the checkout adds a member.

Related, and visible in the same list: a recording uploaded with `RECORDINGS_DISCARD_ORIGINAL_NAME` on is named `upload-<timestamp>` to the second, so a bulk upload gives a dozen or more recordings the same display name.

## 🟡 DICOM — the plugin on the demo, group grants and the side-by-side view

**The standalone half shipped on 2026-11-21.** The [dicom plugin](plugins/dicom/README.md) pins OHIF at `v3.13.15` (from the Nextcloud app's `release/3.9`), [build_ohif.sh](scripts/build_ohif.sh) builds it with pnpm for the `/plugin/dicom/ohif/` mount, and a study opens at `/plugin/dicom/ohif/viewer/dicomjson?url=<ohif-json>`. It was driven in Chrome under the enforced production CSP with cross-origin isolation on: an uncompressed CT volume, a five-frame instance stepped to frame 3 and a JPEG 2000 MR all render, with no CSP violation, no off-origin request and no service worker registered. The fixes that took — the mount path, `frame=` instead of `frameNumber=`, numeric metadata with empty tags left out, rescale values, the scoped `'unsafe-eval'`, the disabled service worker — are in the plugin README.

**A study list of the platform's own studies inside OHIF — shipped 2026-11-21.** The plugin answers QIDO-RS search and WADO-RS metadata, and OHIF's default `platform` source lists every study the caller may list ([plugins/dicom/README.md → DICOMweb](plugins/dicom/README.md#dicomweb)). Sharing followed on the same day: the study access API now follows the dataset grant rules, and the study list has a Share dialog (the shared `AccessRightsPanel`, user mode only). Decided 2026-11-21: studies readable only through an attachment stay out of both study lists. **Still open: group grants**, wanted later — the grant endpoint, the panel's group mode and `listed_studies` all need it together, as [plugins/dicom/README.md → Access control](plugins/dicom/README.md#access-control) lists.

**De-identification on ingest — shipped 2026-11-21.** Default on: the PS3.15 Annex E table from Kitware `dicom-anonymizer` applied at every nesting level with the platform's own dummies, keyed deterministic UIDs, originals to the write-only volume, and the uploader's confirmation for images that may carry burned-in text (US, SC, OT, `BurnedInAnnotation=YES`) instead of refusal ([plugins/dicom/README.md → De-identification](plugins/dicom/README.md#de-identification)). It closed the gap the `phi-exposure` review found the same day, a de-identifying recording grant conveying its attached studies raw: an attached study is now de-identified, or, with the setting off, conveys nothing through such a grant. **Still open: the pixels.** Text burned into an image is checked by the uploader for the flagged modalities and by nobody for the rest; a redaction stage is on the plugin's roadmap.

**Embedded radiology view — shipped 2026-11-21.** A study opens in the signed-in viewer's radiology view, which frames its OHIF page from the plugin's own mount in a same-origin iframe rather than loading OHIF into the viewer's document; the edition's `rad` module knows no DICOM and takes a page address through `rad/viewer-url`. A study reaches the viewer from the study list (`?dicom=`), attached to a recording (a core attachments listing every attachable type registers with) and as a dataset member (a library member-type registry). The radiology view hides the dataset navigator, shows a dataset › study trail, and OHIF's logo becomes a Back button when framed; theme switches crossfade. Driven in Chrome under the enforced production policy with cross-origin isolation on, frame included: no violation. The same change closed a live gap, a study stored without the pass served raw through a de-identifying dataset grant, with a resolver step refusing what cannot honour `apply_middleware`. Plan, decisions and the attachment boundary in [dicom-embedded-view-plan.md](docs/engineering-notes/dicom-embedded-view-plan.md); mechanics in [plugins/dicom/README.md → Embedded view](plugins/dicom/README.md#embedded-view). **Still open:**

- A side-by-side view in the NCS module, signals beside the ultrasound study, likely through the same iframe isolation with a small Cornerstone page on the plugin mount, since Cornerstone binds its configuration to globals and allows one instance per document. The pane itself exists: the biosignal view shows an attached study beside its recording, for every biosignal module, and an NCS module would set `sidePaneTheme: 'view'` to keep the two halves in one theme (interface AGENTS.md, Radiology module).
- The dataset navigator lists attachments flat after their recording; a compact navigator listing nested resources, for attachments and for the composite resource, is in the interface ROADMAP.
- A theme chosen per resource rather than per view, which the side-by-side view needs for the whole view; a side pane already takes a theme of its own (interface ROADMAP).
- Attaching a study after upload ([plugins/dicom/README.md → Roadmap](plugins/dicom/README.md#roadmap)).

**Demo deployment.** Needs `dicom` enabled in the deployment's `EPICURRENTS_PLUGINS` (every `--dist` package carries the plugin, and the SPA loads its frontend when the server enables it), a built `plugins/dicom/ohif-dist/` in the build tree (126 MB, git-ignored, copied by the packager), and `ENABLE_CROSS_ORIGIN_ISOLATION=True` on the host. The demo should still hold only public sample data: the header safeguard runs, but nothing checks the pixels, and a study is its submitter's responsibility.

## 🟢 Library — public listing follow-ups

The [public listing](library/README.md#public-listing) lists a dataset through one of its share tokens only when every member is a recording carrying `public_source`, and it was built to see whether that condition holds up in use. Open questions:

- **The condition itself.** It refuses a dataset with a single unsourced recording, and any media member, and drops a listed dataset off the listing the moment one is added. If that proves too strict in practice, the alternative considered was leaving the judgement to the author, as for subject fields; it would need its own row in the [assessment log](docs/anonymisation-compliance.md#assessment-log), since the ¶ 26 argument would no longer carry it.
- **Finding the listing.** A signed-in reader finds it in the catalogue, which lists the public datasets beside the released ones. Nothing links to `/public-datasets` for a visitor without an account; the login page could link to it when the listing answers, which costs one anonymous request per visit.
- **Several tokens.** A dataset is listed through one token. Rotating a listed token means listing the new one and revoking the old, which works but is two steps.

## 🟢 Viewer — defer resource open until activation setup completes (replace the re-dispatch band-aid)

`setActiveResource` ([runtime/index.ts](frontend/viewer/epicurrents/core/src/runtime/index.ts)) flips `resource.isActive = true` with no `isReady` check, and the loader starts `prepare()` without awaiting it ([core/index.ts](frontend/viewer/epicurrents/core/src/index.ts)). So a recording — and its `EegViewer` — can be activated *before* it is prepared and its montages / signal cache exist. The ACTIVATE handler's one-time setup is gated on `state === 'ready'`, so it was silently skipped and the recording opened permanently stuck on "Setting up montage 1 of N" with stacked channel labels and no cached data, recovering only on reopen.

**Interim fix shipped (band-aid).** `EegRecording.prepare()` applies the default setups before flipping `state` to `'ready'`, then — if the recording was already activated — **re-dispatches the ACTIVATE event** so the deferred setup runs. This stops the permanent stuck state: the unlucky opens now show a brief "Setting up montage…" flash and recover within ~1 s. Two smells: re-dispatching ACTIVATE **fires the post-activation event an extra time**, so every ACTIVATE listener runs twice (only the guarded setup handler today, but fragile for any future listener); and delaying `'ready'` widened the pre-ready window, so the flash now appears *more often* than the old stuck state, just self-healing.

**Proper fix.** Defer the *open* until the recording's activation setup is complete, instead of mounting the viewer early and self-healing by re-firing a lifecycle event. Distinguish prepared (`state === 'ready'`), activated, and **display-ready** (montages built + first cache window available); the interface shows one unified loading state until display-ready and only then mounts the modality viewer — no internal "Setting up montage" flash and no double-fired event. Concretely: gate `setActiveResource` (or the interface's resource-view switch) on readiness and surface an explicit "setup complete" signal the viewer awaits, or have the activation path await `prepare()` + the ACTIVATE setup before committing the active resource.

Once the deferral lands, remove the `prepare()` re-dispatch + its `Log.debug` in `EegRecording`. `AccRecording` and the other modules share the same early-activation exposure and benefit from the same fix.

Rare in practice — it only triggers when an item is auto-opened at the same moment it is loaded (the first item in a dataset on page load), and even then only under specific timing; the interim fix recovers within ~1 s. Hence 🟢. But the band-aid (the double-fired event) should not outlive a proper deferral.

**Planned as part of the core load-in-place lifecycle (2026-11-21).** "Load a study in place, not through a placeholder" in the core ROADMAP lists studies as their real resource with no worker, and finishes the setup on the same object at first activation. The interface shows one loading state and mounts the modality viewer only once the resource is ready, which is the deferral described above, and the `prepare()` re-dispatch goes with it. The platform lists its items with `listStudy` and links an attached study to its recording once, at listing; consuming the 2.4.0 release removes the `ListingStudyApp` declarations. Attachments are listed as child resources of their recording rather than as dataset members after it, and open with the recording set up behind them.

---

## 🟡 Additional getting-started scenarios

[docs/getting-started.md](docs/getting-started.md) currently covers deployment, dev clone, and creating a new project plugin's backend layer. Several more scenarios — for plugin authors and operators — are real friction points today and worth documenting as their own walkthroughs.

### Scaffolding a frontend module for a new project

`frontend/src/projects/<name>/` is the entry point for a project's frontend customisation — adding routes, nav links, icons, viewer setup hooks, and registering the project against the `ViewerPlugin` contract. Currently documented piecemeal in [`frontend/README.md`](frontend/README.md) and reverse-engineerable from the existing project sources. A worked walkthrough covering the directory structure, the `index.ts` plugin contract, route / navLink / icon registration, and the build-time tree-shaking via `VITE_PROJECT` would let plugin authors scaffold the frontend without reading existing project code.

### Listening to and reacting to events from the EventBus

`scoped-event-bus` ([`frontend/viewer/util/scoped-event-bus/`](frontend/viewer/util/scoped-event-bus/)) is the cross-component communication primitive in the viewer. The pattern of "project listens to viewer events and reacts" — e.g. syncing user changes back to the backend on annotation-change events — is a recurring need but isn't documented as a general recipe. A scenarios doc would cover: subscribing to property-change events, annotation lifecycle events, recording open / close events, and debouncing strategies to avoid noisy backend traffic.

### Verifying that user annotations are being written to the database

After implementing a project annotation flow, a contributor wants to confirm annotations are actually persisting. Diagnostic recipe: inspect `ObjectChangeLog` entries via the activity API or shell; query the relevant `Annotation` / `Event` / `Interruption` / `Label` table directly; use the annotations list endpoint. This belongs in [docs/operations.md](docs/operations.md) under "verifying X works" or as a [docs/troubleshooting.md](docs/troubleshooting.md) entry for "I expected annotations and they aren't there".

### Setting up borgmatic backups for a new deployment

Once a deployment is running, configuring backups properly is the next critical step but currently has no walkthrough. The pieces are scattered across [`.env.example`](.env.example) (the `BORG_*` env vars), [`scripts/backup.sh`](scripts/backup.sh) (the trigger), [`scripts/restore.sh`](scripts/restore.sh) (the restore workflow), and the borgmatic config files in [`borgmatic/`](borgmatic/) themselves. A walkthrough would cover: setting `BORG_PASSPHRASE` securely and recording it where it survives a server loss; initialising the local repo with `borg init --encryption=repokey`; setting up remote SSH backup (key generation, `BORG_SSH_KEY_PATH`, `BORG_REMOTE_REPO`); running the first backup; verifying with `scripts/backup.sh --list`; and rehearsing a restore so the operator knows the path works before they actually need it. Closely related to the borgmatic README entry below — the README is the reference doc, this is the task walkthrough.

The four scenarios are independent — pick up individually as authors / operators hit the friction.

---

## 🟡 Shared batched-permission helper + paginated list endpoints (activity, library, annotations)

Until 2026-12-01 the activity changelog list ran `can_rollback_change` for each `ObjectChangeLog` of the newest 1000 and cut the page from those, so a page cost several queries a row and a caller whose entries lay deeper was served a short result with no sign that more existed; the library's collection and tag item lists did the same for read access. Both are closed by the steps below: the library lists by step 3, the changelog by step 5.

Since 2026-12-01 a tag's item listing and the tag reach narrow to the caller's read candidates and decide the rows that remain in chunks (AGENTS.md → Listings narrow before the per-object check), so the rows walked grow with what the caller holds and a chunk costs a fixed number of queries; what is left for the library is the offset paging, whose tag-specific design is in the entry below.

The annotations list endpoints were a shape-different third case: no N+1, since one `can_read_object` check on the parent target gates the whole result set, and offset paging with high defaults (`limit=500`, at most `1000`) on the assumption that a recording's annotations fit in one page. They page by cursor since step 5.

**Design (2026-12-01): a batch read resolver.** A single helper answering for direct rows would leave extensions to a per-row call, which is the half that costs. Narrowing to candidates (2026-12-01) fixed which rows are walked, and left three things: each remaining row still costs about four queries, so a reader of a gated dataset pays for every unreleased member on every poll (30 unreleased members took the recording listing from 24 to 144 queries); the tree holds six hand-written batch approximations of the per-object resolver (`get_read_candidate_ids`, `get_federated_access_terms`, `hidden_member_ids`, `dataset_conveys_read`, the dicom plugin's `listed_studies`, `readable_ids` in [library/browse.py](library/browse.py)) and nothing checks that any of them agrees with it; and `listed_studies` already does not, since it reads user rows and no group rows.

```python
# epicurrents/permissions.py
@dataclass(frozen=True)
class ReadCaller:
    """Who is asking, resolved once for a batch: the user, their group ids and a share token."""

    user: Any
    group_ids: tuple[int, ...]
    share_token: str


def get_read_access_results(user, objects, share_token=None) -> dict[str, ReadAccessTerms]:
    """Terms per string pk for the objects of one model this caller reads, decided as get_read_access_result decides each."""
```

It takes loaded objects of one model, because gates and terms refusals read fields (`status`, `deleted_at`, `author_id`, `deidentification_version`) and every listing has the rows in hand. Objects the caller does not read are absent from the result. The steps are the per-object resolver's, in its order, each over the objects the step before left:

1. Superuser: every object, default terms.
2. Read-visibility gates, through each gate's batch form.
3. Direct rows: one query over the batch, ordered as the per-object query orders it (user row first, then the de-identifying row), first row per object wins.
4. Extensions in registration order, each asked only for objects no direct row and no earlier extension granted, so the first granting extension wins as it does per object.
5. Terms refusals, per object in Python as now. They read a field and run no query.

Authorship stays the caller's to add, as with `can_read_object`.

**Batch forms are registered beside the per-object form, and a missing one is slow, never wrong.**

- `register_read_visibility_gate(label, gate, *, hidden_ids=None)` with `hidden_ids(caller, objects) -> set[str]`. The recording and dataset gates read fields only and need none. The release gate registers `hidden_member_ids`, which is already its batch form.
- `register_read_permission_extension(checker, *, candidate_ids=None, batch=None)` with `batch(caller, objects) -> Mapping[str, ReadAccessTerms]`. Dataset membership: the memberships of the batch in one query, the rights on those datasets in a second, folded per object with the ordering `_dataset_read_right` uses. The attachment extensions: group by parent type, load the parents, resolve them through `get_read_access_results`, then apply the FAILED-parent rule and, for a study, the stored-as-uploaded refusal. A shared helper in [epicurrents/attachments.py](epicurrents/attachments.py) does the grouping, as `attached_read_candidate_ids` does for candidates.
- Where a gate or extension has no batch form the resolver calls its per-object form for each object. That differs from `candidate_ids`, where a missing answer is `None` and turns narrowing off for every model: here the result is the per-object answer by construction, and only that step costs per row. The system check names it (`epicurrents.W041`, beside `W040`).

**Candidates stay, with a narrower job.** `get_read_candidate_ids` decides which rows a listing loads; the resolver decides them. A listing narrows, walks the queryset in chunks of about 200, resolves each chunk and cuts the page from what was granted, through one helper so the four walks (`list_recordings`, `list_media`, `list_datasets` and the catalogue, `_filter_readable` with the tag reach) stop each spelling the skip-and-fill loop. A chunk costs a fixed number of queries, so the unreleased backlog above costs one chunk per 200 members. Two candidate defects are fixed in the same change: `attached_read_candidate_ids` answers `None` for the whole model when one live row anywhere has an attachment-typed parent, and should keep every row of that parent type as candidates and narrow the others; and the candidate ids are materialised and sent back as literals where a `Cast` subquery, as `narrow_to_read_candidates` uses for authored rows, keeps them in the database.

**Agreement is tested, not reviewed.** One parity module, [epicurrents/tests/test_batch_read_parity.py](epicurrents/tests/test_batch_read_parity.py), runs every caller of the access-matrix cast in [epicurrents/tests/test_access_matrix.py](epicurrents/tests/test_access_matrix.py) against every object and asserts `get_read_access_results` equals `get_read_access_result` object by object, `apply_middleware` included, with and without a share token. Each app that registers a batch form adds its own cases to the same assertion: unreleased, released and third-party-gated members; an expired row; a recording in two datasets on different terms; a user row against a group row; media and studies on FAILED, trashed and de-identified parents; a study stored as uploaded. Each converted listing has a query-count pin asserting the count does not grow with readable rows inside a chunk. [epicurrents/permissions.py](epicurrents/permissions.py) is load-bearing and the batch resolver joins its contract.

**Decided against.** Making `get_read_access_result` call the batch resolver with one object would give agreement by construction, and would also change the query shape of every single-object read in the platform in the same commit that introduces the new code. The per-object resolver stays as written and stays the reference; folding the two is a later question once the batch form has run in production. A write or modify batch (`can_rollback_change` on the activity changelog) is a different rule with no extensions and stays with the pagination half of this entry. The federated resolvers already have this shape with a different caller and are left alone.

**Pagination shape.**

Cursor over `(created_at, id)`, descending, sent as `?cursor=` and returned as `{ "items": [...], "next_cursor": "..." | null }`. Cheap deep paging, stable under concurrent writes, no offset arithmetic. The token is the position encrypted and bound to its listing and caller ([epicurrents/cursors.py](epicurrents/cursors.py)), where this entry first proposed `?before=<iso-timestamp>:<id>` in clear: an annotation response serves neither value, and the tag listing below needs the binding.

**Migration order.**

1. ✅ (2026-12-01) `ReadCaller`, `get_read_access_results` with the per-object fallback and the `hidden_ids=` / `batch=` registration, and the parity module against the fallback and test-local batch forms. No batch form is registered and no listing calls the resolver, so nothing a caller sees has changed. The shared assertion for the per-app cases of step 2 is `assert_batch_read_parity` in [epicurrents/tests/read_parity.py](epicurrents/tests/read_parity.py).
2. ✅ (2026-12-01) Batch forms for the release gate (`members_hidden_from_caller`, over `hidden_member_ids`), dataset membership (`read_via_dataset_batch`) and the two attachment extensions (`read_via_attachment_batch` in the media app and the dicom plugin, over `attached_parent_terms`), each with parity cases in its app's `test_batch_read_parity.py`, and `epicurrents.W041`, which names extensions only: a gate that reads fields of the row needs no batch form and the check cannot tell which gates those are. Still nothing a caller sees has changed, since no listing calls the resolver. Left for step 3 to weigh: `hidden_member_ids` asks `is_dataset_manager` for each gated dataset holding an unreleased member of the page, two queries a dataset, where one query over the caller's write rows would answer for all of them.
3. ✅ (2026-12-01) The chunked page helper, `narrow_to_candidates`, `read_page` and `readable_keys` in [epicurrents/listings.py](epicurrents/listings.py), and onto it `list_recordings`, `list_media`, `list_datasets` and the catalogue, with `_filter_readable` and the tag reach deciding their mixed-type rows through `readable_item_refs` in [library/item_access.py](library/item_access.py). Both candidate fixes: a source may answer with a queryset, which `read_candidate_filter` carries into the listing's query as a subquery against the primary key cast to text, and `attached_read_candidate_ids` keeps every row on a parent type it cannot narrow. `hidden_member_ids` reads the managed datasets of a page in one query through `managed_dataset_ids`. Measured on the recording listing: 20 queries for 65 readable rows, direct and through a dataset, and the same for 4; 30 unreleased members add none. Two things seen and left: the recording listing orders by release month or upload time, then name, then `stored_name`, which is total, and the media listing orders by `created_at` alone, so two files of one instant can swap between pages; and the cast in the candidate filter keeps the listing's own table off its primary-key index for that clause, a sequential read of the caller-independent rows, which is the price of sending no id list and is worth measuring on a deployment of some size before step 4 leans on it further.
4. ✅ (2026-12-01) The hand-written forms decide through the resolver: `readable_ids` in [library/browse.py](library/browse.py) for the members the dataset's own grant does not cover, `attachments_of`, `tags_on_objects` when no decided set is passed (through `readable_item_refs`), and the dicom plugin's `listed_studies` and `resolve_study`, so the study list and the DICOMweb search honour group rows. Two shortcuts stay, each now held to the per-object check: `dataset_conveys_read` answers for a whole membership in one query, which is what lets the browser filter and sort a dataset without loading its members, and `TestBrowserMembers` in [library/tests/test_batch_read_parity.py](library/tests/test_batch_read_parity.py) runs it against `can_read_object` for every caller and dataset of the cast; and the study list keeps its own scope, studies held on a direct row and never one read only through its attachment, by deciding only the studies that hold a row. Left: `get_federated_access_terms` and `hidden_member_ids` are batch forms with parity cases of their own and are not approximations any longer; `user_can_read_item` stays for the one item an endpoint names and as the reference `readable_item_refs` is held to.
5. ✅ (2026-12-01) Cursor paging through `resume_newest_first` and `cut_page` in [epicurrents/cursors.py](epicurrents/cursors.py) for `list_change_logs` and the eight annotation lists, whose responses are now `{items, next_cursor}`; `offset` is removed from the annotation lists. No frontend change went with it, since nothing in the platform frontend or the project frontends read these lists. The changelog lost its 1000-row window, so it reads only the entries the rule could allow, `iter_rollback_candidates` in [activity/listing.py](activity/listing.py), as a union of one arm for each way the rule names its rows, each cut to a chunk so the database can start from the caller's objects (measured at two million entries: under a millisecond for a caller holding few, where a single filter walked the log for a second and a half), and decides the candidates in chunks through `rollbackable_change_ids` in [activity/audit.py](activity/audit.py), the batch form of `can_rollback_change`, held to it in [activity/tests/test_changelog_paging.py](activity/tests/test_changelog_paging.py). A rollback guard that runs a query registers a form for a chunk (`register_rollback_guard(..., batch=)`), which the recording and membership guards in [library/rollback_guards.py](library/rollback_guards.py) do, held to the guards by `TestChunkForms` in [library/tests/test_rollback_guards.py](library/tests/test_rollback_guards.py), so a page of recording entries costs the same as one. The pre-flight rule now resolves authorship for an entry of any action, as execution does. Left: a superuser is listed every entry, guard-refused ones included, as before; the recording, media and library listings still narrow by one filter over the primary key cast to text, the shape the changelog left, and read through `.iterator()`, which needs `DISABLE_SERVER_SIDE_CURSORS` behind a transaction-pooling proxy; the query-count pins cannot see rows scanned, so a plan regression needs a run at scale on PostgreSQL; and the recordings app's own annotation-bundle listing and the recording, media and library listings still page by offset.


---
## 🟡 Library — a tag page, and cursor paging for a tag's items

There is no page listing a tag's items yet; `GET /api/v1/library/tags/{id}/items/` has no consumer. Build the cursor below **before** the page, so the page is written against it and offset paging never gets a client to keep compatible.

**Why a cursor.** A tag can hold a whole dataset — a bulk tagging of a 1000-recording dataset as `Normal` is the case that prompted this. The listing narrows to the caller's read candidates before the per-item check (2026-12-01), so a reader who can open none of the items costs a constant handful of queries on every page; measured on the dev stack, 8274 queries and 2 s a page before, 17 after. A reader who can open them all is the remaining cost: page *n* with `offset` decides every candidate before it, so page 20 of 50 loads and decides about 950 rows to return 50. Since 2026-12-01 that is a fixed number of queries for each 200 rows rather than several for each row, so the cost left is the rows read. A cursor starts the walk at the last row served, so every page costs its own rows.

**The sort key.** The listing is ordered by `member_name_ordering(user)` in [library/release.py](library/release.py) plus `tag_id`: `sort_name` (nulls last), `sort_hash` (nulls last), `content_type_id`, `object_id`, `tag_id`. The cursor is the position after the last row of a page, and the next page filters to rows strictly after it, written out as the OR-expansion of the tuple comparison, with the nulls-last terms handled explicitly, since a row-value comparison does not order nulls last.

**What the cursor may carry.** Not that tuple in clear: `object_id` is the member's primary key, which no item listing serves to anyone, and its sequence gives away arrival order ([Cross-cutting rules → De-identification](docs/agent-rules/cross-cutting-rules.md#de-identification)). Two shapes, to choose when building:

1. Encrypt the tuple server-side, so the client holds an opaque token. `encode_cursor` and `decode_cursor` in [epicurrents/cursors.py](epicurrents/cursors.py) do this since 2026-12-01, Fernet under a key derived from `SECRET_KEY`, and bind the token to a listing and a caller. Signing alone is not enough: `django.core.signing` output is readable base64.
2. Carry only what the row already serves the caller — the name, `object_hash` and tag id — and drop `content_type_id` / `object_id` from the order. That needs every listed row to have a public hash, which holds for the registered item types but not for a type with none, which the listing currently orders last by those two columns.

The first is the smaller change and keeps the order exactly as it is.

**The name is per caller.** `sort_name` comes from `member_name_subquery(user)`, so a cursor is good only for the caller it was issued to; bind it to the user (include the user id in the encrypted payload and refuse a mismatch with 400) rather than let a forwarded cursor skip or repeat rows. A rename between two pages moves that row, which keyset paging tolerates: it can be skipped or repeated once, never loop.

**Response shape.** `{"items": [...], "next_cursor": "..." | null}` with `?cursor=`, the shape the entry above proposes for the activity and annotations lists, so the three agree. `limit` stays; `offset` is removed from this endpoint in the same change, since nothing consumes it.

**Tests.** A full walk by cursor returns every readable row exactly once and ends with `next_cursor: null`; a late page's query count equals the first page's (the counterpart of `TestTagItems` in [library/tests/test_listing_candidates.py](library/tests/test_listing_candidates.py)); the cursor carries no primary key in readable form; another caller's cursor is refused; a rename between pages neither loops nor errors.

---

## 🟡 Recordings — widen Natus / Xltek coverage beyond the verified headbox

The reader shipped 2026-09-07 as two standalone pieces, with nothing about the format in the platform: `natus2edf`, a package whose command-line interface the platform drives through its external-converter mechanism, and `@epicurrents/natus-reader` for the viewer. Both were written from the format's observable behaviour rather than from either of the two unlicensed public implementations, and the package's PROVENANCE.md records how each layout was established and why that record exists. Web uploads arrive zipped; `import_recordings` reads unpacked studies through the `.stc` segment table. The viewer reads lazily — each `.etc` block re-anchors every channel on an absolute value, so a block decodes without walking the stream from its start.

What is deliberately narrow is the *verified* surface, because the alternative to refusing is returning signal data that looks entirely plausible and is wrong:

- **One headbox.** Only EEG32 (type 1) ships a channel map, confirmed against a real recording by its posterior alpha gradient. Every other amplifier falls back to positional `MISC_<n>` labels. Adding one means obtaining its channel order and per-channel conversion from vendor documentation or a verified recording — **not** from a third-party table, which is the provenance line this package holds. The DC-coupled inputs some headboxes mix in take a different conversion factor from the EEG inputs, so `Headbox.scale_for` already takes a channel index for the case.
    - **The study can name its own channels, and the hardcoded map is wrong where it does.** A montage annotation's `Data.ChanNames` holds the amplifier's channel list in order — 32 names for the verified recording, matching the ERD channel count. It agrees with the EEG32 table at 30 of 32 positions and disagrees at two: the file says `ECG+` and `ECG-` where the table guesses `PG1` and `PG2`. The signal settles which is right: the two channels carry 465 complexes at 70/min whose R wave is positive in the lead they form, which is an ECG and not a periorbital electrode. Reading the labels from the study would correct that, and would give an unknown headbox real labels instead of `MISC_<n>` placeholders whenever the ENT carries a montage. What needs deciding first is precedence (the file over the table, or only as a fallback), what to do when the two disagree on a *known* headbox, and how a per-channel label interacts with the platform's channel de-identification, which rewrites labels to a canonical set at ingest.
- **One ERD schema.** Schema 9 with 8-bit deltas. Earlier schemas move header fields, and the reader refuses rather than guessing.
- **No mixed sampling rates.** A file whose channels run at divided rates carries a rate-selection byte and a channel subset per packet; decoding it as full-rate desynchronises the stream, so it is refused. Supporting it is a decoder change, not a header change.

Three smaller follow-ups. The decode is a Python loop — about 5 s for a 24-minute 32-channel study, so a multi-hour study is minutes of Celery time; the packet layout is scan-then-decode and would vectorise if that becomes a problem. And a converter checkout is excluded from both git and the Docker build context, so CI and image builds never carry one: the platform's own tests exercise the external-converter mechanism against a stub rather than any real converter, and a deployment that wants one inside its containers names it with the packager's `--with-converter`, which ships it in bundled-converters/ for the image to install, as recordings/README.md describes.

The viewer side opens a study through a **local** setup, and reaching a released edition is the remaining work there. `NatusImporter` registers as a `study` importer — the mode that treats a chosen directory as one recording, where `folder` imports each file in it as a recording of its own — and `setups/standalone.ts` launches any `*.local.ts` setup beside it in preference to `full.example.ts`. Both the tracked example and the builder's `eeg` registrar are closed to it while the package has no public release: rollup resolves a static import before it can trim what the import provides, so naming the package in either breaks every build in a tree that does not have it. A public edition therefore needs the package published, or the builder needs the local-registrar counterpart of its `profiles/local/` convention.

A worker is not optional here — `BiosignalMutex` takes its lock with a blocking `Atomics.wait`, so the main thread can serve the fallback cache and nothing else, and the substitute refuses a shared-memory commission rather than attempting one. The package resolves its own: it is built with Vite (following `@epicurrents/core`, and skipping the webpack step the older readers are being migrated off), which inlines the worker bundle into `dist/`, so nothing has to be copied into the interface's `dist/workers/` or registered by a setup. Lazy reading keeps either path cheap: a 10-second read from the middle of a 24-minute study costs about 11 ms, and nothing decodes the study up front.

The conversion carries a sign as well as a scale: a rising converter count is a falling potential, so a count is negated on its way to microvolts. Nothing else that vouches for the decode could have caught the sign — amplitude, spectrum and topography are all unchanged by an inversion — so it took waveforms whose direction physiology already fixes, and the recording labelled two of them itself: the technologist's own `Blink` marker sits on a frontal deflection that is positive only once the count is negated, and the ECG lead's R wave behaves the same way. Both implementations pin the sign in a test against a literal, because reaching for the magnitude alone would reintroduce the inversion without a single check going red.

Annotations reach a resource through the cache-progress update, which reports the events falling in each chunk as it is cached — a route built for a format that carries its annotations inside the signal stream and discovers them while decoding. A Natus study keeps them in a separate `.ent` file and knows them all before the first chunk is read, so the reader seeds its event map at setup and they travel the usual way from there. Putting them only in the biosignal header reaches nothing: no consumer reads `header.events`.

### Not in scope

Video. The `.vtc` / `.vt2` files index the synchronised video streams and the reader ignores them; the platform has no video-alongside-signal concept to attach them to, and `media` attachments are the shape that would serve it if it ever earns the work.

---

## 🟡 Recordings — share an individual recording after upload

Recording grants are created at upload and by `import_recordings`, and `GET` / `DELETE /recordings/api/v1/{hash}/access/` now list and revoke them. What is still missing is the third verb: granting access to a recording that already exists. Today the only way to share one after the fact is to put it in a collection or dataset and share that, which is disproportionate when the intent is "let this one colleague see this one recording".

The endpoint is a `POST` on the same path, mirroring `POST /collections/{id}/access/`: same `GrantAccessIn` shape, same owner-or-`can_share` gate, same `AccessRightOut` response. Two things need care that the collection version does not face as sharply:

- **`apply_middleware` is the de-identification flag**, and on a recording it decides whether the grantee is served the de-identified bytes or the original file. The default must be the safe one, and the field must be explicit in the UI rather than a checkbox nobody reads. See [recordings/README.md → Serving](recordings/README.md#serving-and-the-middleware-pipeline).
- **The `can_share` cap.** A grantee sharing onward must not be able to grant more than they hold — the same cap `can_read_via_collection` enforces in [library/permissions.py](library/permissions.py).

Once this exists, the revoke endpoint's refusal to delete the author's own self-grant could in principle be relaxed, since the grant would become recreatable. It should stay anyway: an author locking themselves out of their own recording is a bad outcome whether or not it is recoverable, and the 409 costs nothing.

### Not in scope

`PATCH` on an existing grant. Editing a grant's flags in place is a worse expression of every intent it could serve — narrowing access reads more clearly as revoke-and-regrant, and the audit trail says what happened rather than that some bits changed. Decided 2026-08-25.

---

## 🟡 User — drop `django.contrib.admin` from INSTALLED_APPS

The admin surface is gone: the `admin/` mount, the three `admin.py` registrations and the `admin/base_site.html` banner override were removed, and [epicurrents/tests/test_admin_is_retired.py](epicurrents/tests/test_admin_is_retired.py) holds the line. Account and group management lives at `/api/v1/user/admin/`, where the audit trail, the CSRF chokepoint and the de-identification rules apply by construction, and the SPA's `/admin/` routes are its client. What remains here is the app itself.

Keeping it installed costs three things. `django_admin_log` stays in the database — a record of who changed what, outside the hash chain and unreachable by `erase_subject`, which is the wrong shape for a store that can name a user. `collectstatic` keeps collecting the admin's CSS and JS into the served static tree. And the admin's system checks keep `django.contrib.messages` and two context processors load-bearing, so nothing else can drop them.

The work is small but not a one-liner. `manage.py migrate admin zero` has to run *before* the app leaves `INSTALLED_APPS`, or the table is orphaned rather than dropped, and that ordering is an operator step on every existing deployment rather than a code change. Existing `django_admin_log` rows are history that predates the retirement: decide whether to export them for the record or accept losing them, and say which in the release note. Afterwards, check whether `django.contrib.messages` still has a consumer.

The `debug_mode` context processor already survives with no consumer ([epicurrents/context_processors.py](epicurrents/context_processors.py)); the SPA reads the same signal from `/api/v1/health`. It is three lines and any future template wants exactly it, so it stays until something either uses it or replaces it.

### Not in scope

Removing `createadmin` / `createsuperuser`. Bootstrap must not depend on a UI that requires an account to reach.

## 🟢 Recordings — mark a kept variant in the version record and retire the `_orig` label suffix (built; the releases that carry it open)

A kept variant is a channel a project's signal-repair stage keeps as it read it, beside the corrected one. It was once marked with an `_orig` suffix on the label, which nothing reads or writes now.

Decided 2026-12-02:

- A kept variant carries no suffix. It is labelled `MISC_<n>`, numbered on from the file's own, so the header pass over a version served de-identified leaves the label as it is and a caller that reads no further takes it for unknown data.
- The version's channel list says what it holds: `variant_of`, the channel and the version its samples come from.
- An export, if one is built, writes either the original signals or the corrected ones under the correct channel label, never both.

Built: `keep_variants` in [recordings/pipeline/variants.py](recordings/pipeline/variants.py), the third value of a stage's `transform`, and `variant_of` in the version's audit record and in `GET /{hash}/versions` ([compute/README.md → Recording lifecycle](compute/README.md#recording-lifecycle)). The viewer pairs by the marker: a host names a study's kept variants in the `channelVariants` loader option, a map from each kept signal's name to its channel's, and the channel setup, the montage mapping and the EEG and accelerometry plots read the `variantOf` it puts on the channel. `correctedChannelSuffix` is gone from the viewer, which reads nothing from a channel name. The de-identification pass reads nothing from the suffix either, from version 10: a registered name or a pattern's match may fill the sixteen bytes of the label field, an uploaded `Fp1_orig` is stored as `MISC_<n>`, and the [acc plugin](plugins/acc/README.md) stores the upper arm as `upperarm`. The [seeg plugin](plugins/seeg/README.md)'s contact pattern keeps its eight-letter shaft.

The one project that wrote the suffix writes the marker, in its own repository: its correction stage calls `keep_variants` and writes each corrected channel over its own samples, both its stages carry a new `code_version` so every version is rebuilt, and its offline before/after commands take the original and the corrected file as two inputs, in line with the export decision above.

The viewer view passes the map. A listed study takes its loader options when it is listed, before anything is known of its versions, so the viewer's study listing takes `resolveOptions`, called as a study's load reads it and merged over the listed options, and [ViewerView.vue](frontend/src/views/ViewerView.vue) reads `GET /{hash}/variants` there: one request for each recording opened, none for one only listed. That route serves the default version's kept channels to every reader, by the names their own download carries and with no version id, so a share-token holder and a reader under a de-identifying grant are served it where the version listing refuses them ([recordings/README.md → Jobs and versions](recordings/README.md#jobs-and-versions)). A project's frontend does nothing for this.

Released: the resolver and the marker are in viewer edition 1.3.0 (core 2.5.0, eeg-module 1.4.0), which [frontend/viewer-pin.json](frontend/viewer-pin.json) names; an edition older than that ignores `resolveOptions` and opens a kept variant as an unpaired `MISC_<n>` channel.

Open: the project's `requires_platform` floor rises to the platform release that carries `keep_variants`. The viewer opens the default version only, so the route answers for that one; a view that opens or compares other versions asks for theirs through the same hook, by a route that names a version without handing a digest-denied reader its id, which is not designed.

## 🟡 Recordings — linked recordings: re-acceptance and a stronger change check

Linked recordings shipped 2026-10-08 ([recordings/README.md → Linked recordings](recordings/README.md#linked-recordings)): `import_recordings --link --source-deidentified` registers files in place, and every reader is refused a file whose size differs or whose modification time is after `linked_at`. Two gaps remain.

**No way back for a refused file.** A file touched without being changed — a `touch`, a restore from backup, a copy that does not preserve times — is refused for good: relinking says "already linked", and deleting the recording to relink it takes its annotations and labels with it. The fix is a `verify_linked_recordings` command (and the matching maintenance operation) that re-hashes each refused file and, where the digest still equals `stored_hash`, moves `linked_at` forward on an audited row; a file whose digest differs stays refused and is reported.

**A replacement that keeps an older modification time passes.** `rsync -a`, `cp -p` and an archive extracted with times preserved all write different bytes of the same size under an older mtime, which the check accepts, and the rows then describe other bytes. Comparing `st_ctime` as well closes it, since no tool can set it; the cost is that a `chmod` or `chown` over the archive refuses every file, which the re-acceptance command above makes cheap to recover from. Build the two together.

## 🟡 Recordings — duplicate-content detection on upload (file_hash collision policy)

The upload endpoint in [recordings/api/v1/ninja.py](recordings/api/v1/ninja.py) computes `file_hash = sha256(file bytes)` during the streaming write, then unconditionally calls `Recording.objects.create(...)`. `Recording.content_hash` is **indexed but not unique**, and `Recording.file_hash` — the field a dedup check would query — carries **no index at all**, so adding one is part of this work rather than a precondition it can assume ([recordings/models.py](recordings/models.py)). So byte-identical uploads produce N distinct Recording rows sharing a `file_hash` — visible to the author as N library entries that are the same recording. The flat-upload path that lands in the same commit cycle as this entry makes the failure mode slightly easier to hit: dragging a folder twice (or once with the new `(N)`-suffix dedup masking the collision) produces silent duplicates.

`content_hash` is **not** the right dedup signal: it's a keyed digest of `file_hash + serialize_instance(recording)`, and the serialised payload includes `original_name`, so a `(2)`-suffixed copy gets a different `content_hash` despite identical bytes. `file_hash` is the right signal.

### Design choices to settle before implementing

1. **Scope of the dedup check.**
   - *Per-author.* Allows two clinicians to legitimately upload the same source file (e.g. shared dataset, separate annotation intents). Catches the accidental-double-drop case in one user's library. Probably the right default.
   - *Per-collection.* Even narrower: same file in the same collection is forbidden, but the same file in different collections of the same author is allowed. Useful if recordings get shared across study folders.
   - *Global.* Strict. Saves storage but blocks legitimate cross-author use cases.
2. **Block vs. warn.**
   - *Hard 409.* Reject the upload; surface the existing recording's hash so the frontend can link to it. Simplest to reason about.
   - *Soft warn.* Allow the upload but include `{ "duplicate_of": "<hash>" }` in the response. Frontend shows a toast / dialog asking the user to confirm. Preserves user agency at the cost of a less crisp contract.
3. **Storage policy.** If we land any form of dedup, do we still write the duplicate bytes to disk? Hard-block on file-system write is the safer side; soft-warn implies writing the second copy.
4. **Federation interaction.** A federated peer pushing a recording that matches a locally-authored file should never block — different ownership, different access semantics. The check is local-uploads-only.

### Suggested minimum viable shape

Per-author, hard 409, no disk write on rejection. Response body: `{"code": "duplicate_content", "duplicate_of": "<hash-prefix>", "stored_name": "<existing>"}`. Frontend surfaces a toast linking to the existing recording. The user can explicitly confirm "upload anyway" with a follow-up POST that carries a `allow_duplicate=true` query param (so the soft-warn case is available behind an explicit flag without complicating the default).

### Not in scope

- Retroactive dedup of existing rows (operator concern; one-shot SQL if it ever matters).
- Content-aware similarity (e.g. matching on signal content with a fingerprint tolerance). Byte-identical only.

Surfaced 2026-06-05 alongside the flat-upload PHI fix; the flat path made the duplicate failure mode more visible because the `(N)`-suffix dedup on names masks the underlying byte-identical collision.

---

## 🟡 Testing — integration-test layer for cross-app contracts

The 2026-05-29 audit-trail middleware bug shipped through a fully unit-tested codebase. The middleware regex passed its own tests; the URL config passed its own tests; the audit signals passed their own tests; the chain between them — middleware → signals → `ObjectChangeLog` — had no test at all. Every unit was correct in isolation; the contract between units was broken silently.

The same shape — three correctly-tested units, untested contract — exists elsewhere:

- **Upload pipeline.** Endpoint accepts a file ✓, Celery task processes it ✓, federation grants get created ✓, but does the full chain end-to-end produce the expected `AccessRight` rows in the expected order? Untested as a whole.
- **Federation read-with-middleware.** Permission check returns `apply_middleware=True` ✓, EDF middleware pipeline applies header sanitization ✓, but does an actual federated download through the actual pipeline produce a sanitized file? Partially covered by `recordings/tests/test_federation.py`; the full chain isn't.
- **Collection share inheritance.** Permission extension is registered ✓, `can_read_via_collection` walks parents ✓, but does an actual list endpoint for collection items honour the inheritance at the response-shape level? Worth confirming.
- **Project plugin lifecycle.** `activate_project` / `deactivate_project` rename tables ✓, migrations apply ✓, but does the full switch leave the running application in a coherent state (no orphan tables, no missing columns, beat schedule rebuilt)?

### Specific contract gaps observed during the middleware audit (2026-05-29)

These are the audit-trail-side failure modes that were untested before the fix, plus a couple that remain untested after. They are listed here so a future integration-test pass picks them up without re-deriving them.

- **`transaction.on_commit()` callbacks run inside the request context** (pinned by `test_on_commit_callback_runs_inside_request_context`). Anything that changes the middleware's context lifetime — moving the reset earlier, wrapping in `ATOMIC_REQUESTS`, etc. — breaks this contract.
- **`MIDDLEWARE` ordering / presence** (pinned by `test_middleware_is_registered` and `test_middleware_runs_after_authentication`). Removing the audit middleware or moving it before `AuthenticationMiddleware` silently degrades every Activity row.
- **Activity-row insert failure logs WARNING and continues** (pinned by `test_activity_creation_failure_does_not_break_request`). Without SIEM integration, this gap could persist invisibly in production. The SIEM ROADMAP item closes the loop.
- **Federated inbound requests carry `actor=None`** (pinned by `test_federated_inbound_request_logs_with_no_actor`). Intentional — federation audit lives in `FederationAuditLog` — but worth keeping pinned so a "fix" doesn't silently start double-attributing.
- **Bulk DML and Celery tasks bypass signals** — documented in `activity/README.md` *Known limitations*. The audited-models opt-in registry (see [activity bulk-operations gap](#-activity--close-the-bulk-operations-audit-trail-gap)) is the long-term fix.
- **`target_object_id` extraction is name-sensitive.** The middleware's response-phase loop matches kwargs named `pk`, `id`, or `*_id`. Endpoints that use `{recording_hash}` or `{object_hash}` paths (most of `/recordings/`, `/annotations/`) leave `target_object_id` empty even though there's an obvious target. Doesn't break the audit trail but makes filtering by target harder. An integration test that exercises a representative endpoint per kwarg style and asserts `target_object_id` is populated would surface the gap.
- **`public_urls.py` routes are not audit-tracked.** Documented in AGENTS.md *Project system*; the next step is a test that demonstrates the gap so the documentation has a backing assertion.
- **Async views are untested** against this middleware shape. Worth checking when the first async view actually lands; until then, asserting hypothetical behaviour adds noise.

### Proposed shape

1. **`tests/integration/` at the repo root** (or `tests_integration/` if name collision with pytest config is an issue). One directory, with subdirectories per chain (`audit_trail/`, `upload/`, `federation_read/`, `share_inheritance/`, `project_lifecycle/`).
2. **Granularity is *contract*, not *function*.** Each test names the chain it guards (`"middleware → signals → ObjectChangeLog when a tracked model is created via API"`) and exercises the full chain end-to-end. If the test passes, the contract holds. If it fails, the contract is broken — even if every component unit test still passes.
3. **Contract tests are themselves load-bearing.** Each new file lands with a `⚠️ LOAD-BEARING — contract test for X` header and an entry in AGENTS.md → *Load-bearing files*.
4. **Pivot order, lowest-risk first:**
   1. Audit-trail chain — already started this session; the path-recognition contract test and the failure-mode tests are the first integration coverage. Move them into `tests/integration/audit_trail/` when the directory exists.
   2. Federation read-with-middleware — the security-sensitive chain.
   3. Upload pipeline — the largest cross-app surface.
   4. Share inheritance, project lifecycle, anything else identified later.

### Why not "convert all tests to integration"

Unit tests remain the right shape for the things they're testing — `compute_audit_hash`, `_API_PATH_RE`, individual permission predicates. They're cheap, they pinpoint regressions quickly, and they catch real bugs in the unit. The pivot isn't "replace unit tests"; it's "add a layer that asserts the contracts between units." Many of the failures we'd otherwise miss are at the seams, and seams are where contract tests live.

### Why yellow

The platform has shipped without this layer up to now; nothing is on fire. But the 2026-05-29 incident shows the failure mode is real and the cost of a regression is high (audit-trail gap invisible until forensics). Worth doing on a multi-week timescale; not blocking.

---

## 🟡 Testing — container-based integration tests for the bootstrap pipeline (Tier 3)

**The Docker half of the scope below has since shipped as the `stack-smoke` and `bootstrap-fixture-smoke` jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml)**, which build the image, run `manage.py check` against the built image with the source unmounted, bring the stack up through migrate and `createadmin`, poll the health endpoint and tear down with volumes — covering scope items 1, 5 and 6. `bootstrap-fixture-smoke` also assembles a `--demo` package and runs its own start script end to end, which is the runner a recipient uses and shares no code with the fixture's — over a stubbed UI bundle and a world-writable tree, since a runner can neither build the real frontend nor become the uid a deployment runs as. What remains is the explicit `showmigrations --plan` assertion, the superuser assertion, the volume-ownership check (item 4 below, which is the container's view of /data/recordings and not the package-tree ownership the start script checks), and the whole Podman job.

Tier 1 (shellcheck + `bash -n`) and Tier 2 (mocked dry-run via the `fakebin` fixture in [scripts/tests/](scripts/tests/)) ship and catch typos, wrong flags, reordered steps, missed distro branches, and management-command regressions. What they cannot catch is the actual container-runtime behaviour that broke the most recent fresh-deploy attempt: volume permissions, `init-volumes` ordering vs `db`, postgres-data-not-empty on `subpath:`-incompatible runtimes, network labels conflicting across compose backends, frontend-build `EACCES` on first-write to a named volume. Every one of those manifested only when a real Docker / Podman daemon executed the compose graph.

### Scope

A CI job that spins up an actual container runtime (`docker compose up -d --wait` for the Docker variant; `sudo podman compose up -d` for the Podman variant) against a fixture `.env`, asserts the resulting state, and tears down. Distinct from the existing per-app pytest suite — those run *inside* a single container against an in-memory SQLite. This harness validates the **outside** of the platform: the compose graph itself.

### Per-runtime coverage

Two CI jobs (Docker, Podman), each running:

1. **Stack-up smoke.** `bootstrap.sh --no-start` produces a clean image; then a manual `compose up -d --wait` brings up db / redis / migrate / web. Assert `compose ps` shows every service `running` (or `migrate` `exited 0`).
2. **Migrations applied.** `compose exec web python manage.py showmigrations --plan | grep '\[ \]'` is empty.
3. **Admin user created.** `compose exec web python manage.py shell -c "from django.contrib.auth import get_user_model; assert get_user_model().objects.filter(is_superuser=True).exists()"`.
4. **Volume ownership.** `compose exec celery stat -c '%U:%G' /data/recordings` returns the expected UID:GID (the `init-volumes` chown gap that broke `frontend-build` on first-write).
5. **HTTP reachability.** `curl -sf http://localhost:$HOST_PORT/api/v1/ready` returns 200 with `{"status":"ready"}` — the readiness probe, so the assertion covers database and cache reachability rather than only that the process answers.
6. **Teardown is clean.** `compose down -v --remove-orphans`; `compose ps` is empty; `volume ls` shows no `platform_*` volumes.

### Why yellow

Tier 1+2 land 80% of the regression-catching value for ~1 day of work. Tier 3 lands the remaining 20% but costs ~3 days of harness work plus ongoing maintenance against distro image churn and compose-spec drift. The Podman job specifically needs nested-container privileges (rootful podman or `--privileged`) which most CI providers gate behind self-hosted runners or paid tiers. Worth doing once Tier 2 misses start to outnumber Tier 2 catches — until then, the Tier 2 + management-command coverage is the better value-per-engineering-hour.

### Reference

The Tier 1+2 scaffolding that this entry sits on top of: [scripts/tests/](scripts/tests/), [scripts/lint-shell.sh](scripts/lint-shell.sh), the `shell` and `test` jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml). Future Tier 3 jobs would mirror that placement under a new `e2e-docker` and `e2e-podman` workflow file gated by a path filter or a manual `workflow_dispatch` so they don't run on every PR.

---

## 🟡 Tooling — pre-commit / CI banner when a LOAD-BEARING file is in the diff

The [Load-bearing files](AGENTS.md#load-bearing-files) registry in `AGENTS.md` lists a handful of files where silently breaking a contract has no visible failure mode in unit tests. **The defensive layer this entry proposes already exists, and it blocks rather than warns**: [.review/agents/load-bearing-diff-reviewer.md](.review/agents/load-bearing-diff-reviewer.md) checks a diff against the registry and runs each named contract test, and `scripts/git-hooks/pre-commit` refuses the commit while any findings file is non-empty. What is left of this entry is the cheap always-on half — a `scripts/check_load_bearing.sh` and a CI job-summary line — for the case where the agent has not been run; the rationale below for warning rather than blocking no longer matches how the repository actually works. The convention when this was written was "header in the module docstring + AGENTS.md registry"; the next defensive layer is to surface a banner whenever a diff touches one of these files.

**Shape.** A small `scripts/check_load_bearing.sh` (or a ruff rule, or a pre-commit hook) that:

1. Scans the staged / pushed diff for any of the registered LOAD-BEARING files.
2. Prints a banner naming the file, the feature at stake, and the contract test to run.
3. Does **not** block the commit / push — the registry is a hint, not a gate. The contract tests themselves are the hard backstop; the banner just makes it harder to skim past.

**Minimum viable form.**

- A check-in script under `scripts/` that takes the list of changed paths (from `git diff --name-only` or the pre-commit hook's argv) and matches against a hardcoded list of LOAD-BEARING files. Prints a banner per match.
- A GitHub Actions step that runs the same script against the PR's changeset and posts the banner as a job summary so it's visible in the PR view.

**Why yellow rather than red.** The convention plus AGENTS.md + the contract tests already cover the failure mode. The banner is belt-and-suspenders — most valuable in multi-actor AI work where the agent may not read AGENTS.md in full before editing, or in human work where the file looks small enough that no-one stops to check the registry. Worth doing, doesn't block production.

**Why not block.** Blocking on touching a LOAD-BEARING file punishes the legitimate refactor case (which is the most common LOAD-BEARING edit). The hard guarantee should live in the contract test, not in pre-commit. A banner is the right friction level: visible enough to interrupt the skim, soft enough not to obstruct the legit case.

---

## 🟡 Tooling — additional review-agent workflows for load-bearing features without coverage

The `.review/agents/audit-trail-completeness.md` reviewer covers one load-bearing feature group (audit trail — middleware, signals, audit, request_context, settings). Several other load-bearing files have no dedicated coverage reviewer, just the generic `load-bearing-diff-reviewer` banner. The gap is silent-failure-shaped: a new endpoint that misses a PHI check, a permission gate, or a transaction wrapper passes unit tests, looks fine in PR review, and ships.

### Gap analysis against the AGENTS.md load-bearing table

| Load-bearing feature group | Files | Dedicated reviewer? |
|---|---|---|
| Audit trail | middleware, signals, audit, request_context, settings | ✅ audit-trail-completeness |
| Object-level access control | epicurrents/permissions, library/permissions | ❌ |
| SIEM rule surface | security_log | ❌ (covered by contract tests) |
| Federated JWT auth | federation/auth | ❌ (covered by 40+ contract tests) |
| PHI sanitisation | federation/middleware, recordings/processors/edf | ✅ shipped as [.review/agents/phi-exposure.md](.review/agents/phi-exposure.md), with an exemption registry |

Plus AGENTS.md cross-cutting rules with the same silent-failure shape that aren't on the LOAD-BEARING table: multi-step write atomicity, de-identification (`original_name` vs `display_name`), FAILED-recording hiding, GenericFK reverse relations.

### Reviewers to design, in priority order

**1. PHI / de-identification reviewer.** Highest payoff. The rules are scattered across recordings + annotations + library + federation; a misstep at any endpoint leaks PHI on the wire. Sweeps every API endpoint that returns recording / annotation / metadata bytes and checks: opaque hashes (not integer PKs) in URLs and response shapes; `display_name + file_extension` in `Content-Disposition`, never `original_name`; `recording_hidden_from` applied; `_can_see_original_name` gating author-private fields; EDF byte responses route through `federation/middleware.py` with the correct `apply_middleware` propagation through any `can_read_via_*` extension. Exemption registry for endpoints that legitimately bypass (download endpoints with apply_middleware off because they're caller-authenticated for unaltered bytes — currently zero, but the slot needs to exist).

**2. Object-level permission coverage reviewer.** Same shape as `audit-trail-completeness`: walk every Ninja router endpoint, check for a `can_*_object` / `ensure_*_object` call or a `_require_staff` / `_require_superuser` gate before serve / write. Exemption registry for endpoints that legitimately bypass (health, public keys, well-known, OPTIONS, vapid-public-key — bounded set). Catches the failure shape where a new endpoint fetches `Recording.objects.get(content_hash=...)` and serves it without consulting permissions.

**3. Multi-step write atomicity reviewer.** Narrower scope. Scans POST/PUT/PATCH/DELETE endpoints for ≥2 ORM writes (`.save()` / `.create()` / `.update()` / `.delete()`) not wrapped in `transaction.atomic()`. Catches the canonical hazards AGENTS.md spells out: object + AccessRight together, parent + children, token TOCTOU. Lower hit rate than the PHI sweep but bounded and mechanical.

**4. Audit-trail tamper-detection reviewer.** Distinct from `audit-trail-completeness` (which checks endpoint Activity-row annotation) and from `load-bearing-diff-reviewer` (which runs contract tests when [activity/audit.py](activity/audit.py) / [activity/signals.py](activity/signals.py) appear in the diff). Sweeps for code paths that bypass the canonical write / verify flow:

- New `ObjectChangeLog.objects.create(...)` outside [activity/audit.py](activity/audit.py) and [activity/signals.py](activity/signals.py) — manual audit-row writes that skip `current_write_hash_version()` and write under the default `hash_algorithm="v1"` instead of the configured keyed algorithm.
- New references to `compute_audit_hash`, `current_write_hash_version`, or `_compute_audit_hash_v{N}` outside the canonical helpers and tests.
- New reads of `change.before_state` followed by writes to the target model — restoration logic that bypasses [`verify_change_hash`](activity/audit.py) and the rollback path's `ChangeHashMismatch` guard.
- New migrations that modify the `after_hash`, `hash_algorithm`, `hash_key_version`, `before_state`, or `changes` columns on existing rows. The historical claim that "the hash was written at the time of the event" is destroyed by retroactive rewrites; any such migration needs explicit sign-off.
- New writes to `ObjectChangeLog` from a `RunPython` migration — same concern as above plus the migration runs outside the request-context bridge so the actor field defaults to NULL.

Lower hit rate than the first three. Belt-and-suspenders over the load-bearing-diff coverage on the relevant files plus the contract tests in [activity/tests/test_audit.py](activity/tests/test_audit.py). The marginal value is catching the case where someone adds a NEW write/read site outside the canonical locations; load-bearing-diff only fires when the canonical files are touched directly.

### Shape of each agent (reference: `.review/agents/audit-trail-completeness.md`)

- Markdown frontmatter naming the agent + tool set (Bash, Read, Grep, Write).
- A "The invariant you enforce" section spelling out the rule.
- A 5-6 step procedure: (1) identify changed files in the diff, (2) enumerate in-scope endpoints / models / writes, (3) filter against the exemption registry, (4) verify each remaining item against the rule, (5) compose the report with `PASS` / `FAIL` verdict, (6) write the findings file (empty = clean, non-empty = blocks pre-commit hook).
- A "What you will NOT do" section bounding scope (don't edit source, don't run tests, don't flag unrelated regressions).
- Per-reviewer exemption registry at `.review/exemptions/<name>.md` for the legitimately-bypassing endpoints.
- A findings file at `.review/findings/<name>.md` that the pre-commit hook checks for size.

### Why yellow

The three reviewers cover real silent-failure surfaces, but the existing combination of contract tests + load-bearing banner + cross-cutting rules in AGENTS.md catches most violations already. The reviewers are belt-and-suspenders for the cases where the cross-cutting rule is most likely to be missed (PHI surface is broad and easy to miss one field; permission gates are easy to forget on a new endpoint). Worth doing in sequence, not blocking on any one feature.

---

## 🟡 Activity — optional periodic integrity-check Celery task

**Most of this shipped; only the orphan-`Activity` check below is open, and the settings table further down describes settings that do not exist.** [activity/integrity_check.py](activity/integrity_check.py) walks every chain shard, and `verify_audit_integrity` in [activity/tasks.py](activity/tasks.py) runs it daily from the beat schedule, emitting `audit.chain_break`, `audit.chain_gap`, `audit.genesis_invalid`, `audit.hash_key_missing` and `audit.derived_state_mismatch`, with one INFO line on a clean run. It is unconditional rather than operator-gated, verifies full scope rather than a lookback window, and has no notification step — so none of `ACTIVITY_INTEGRITY_CHECK_ENABLED`, `_LOOKBACK_DAYS`, `_BATCH_SIZE` or `_NOTIFY_ON_MISMATCH` exists; the only related setting is `ACTIVITY_DERIVED_CHECK_WINDOW_DAYS`. What remains is detecting `Activity` rows left with a null `status_code` past some threshold, which nothing checks. The original framing follows.

An audit trail is only as good as the discipline of verifying it. At the time of writing nothing recomputed `ObjectChangeLog.after_hash` against the stored row contents after the fact — a tampered row would sit silently in the database until the next rollback against it happens to fail (and even then, the failure mode is "rollback restores wrong state," not "tampering detected"). A periodic Celery task that re-validates recent rows would catch silent corruption while the relevant operators / Activity rows are still in scope.

**Scope (initial).** A `verify_audit_trail_integrity` task that:

1. **Recomputes the hash** for every `ObjectChangeLog` row created within the last `ACTIVITY_INTEGRITY_LOOKBACK_DAYS` and compares against the stored value. Mismatches are logged at ERROR with the row pk, content_type, action, and `performed_by_id`. The task does not delete or modify the row.
2. **Detects orphan Activity rows** — rows where `status_code` is `null` more than N minutes after `created_at`. These represent requests that the middleware started but the response phase never finalised (process kill, exception inside response post-processing, etc.). Useful operational signal even outside the integrity story.
3. **Surfaces results** — logger at INFO when clean, ERROR per mismatch; optionally a `send_push_to_user` to all superusers when any mismatch is found.

**Scope (gated on later work).**

- **Chain validation — done.** The chain-hash hardening landed, and `verify_chain` in [activity/audit.py](activity/audit.py) walks each shard end to end verifying `prev_hash` continuity, over full scope rather than a lookback window. A break in the chain is the canonical "row N was inserted out of band" signal.
- **Bulk-bypass detection.** If `AUDITED_MODELS` opt-in tracking lands (see [bulk-operations audit-trail gap](#-activity--close-the-bulk-operations-audit-trail-gap)), cross-check that the database row count for each audited model matches the implied count from `ObjectChangeLog` (create entries minus delete entries, give or take pre-tracking baseline). Wide discrepancies indicate bypassed writes.

**Configuration.**

| Setting | Default | Notes |
|---|---|---|
| `ACTIVITY_INTEGRITY_CHECK_ENABLED` | `False` | Off by default — operator must opt in. Mirrors the "optional" framing. |
| `ACTIVITY_INTEGRITY_LOOKBACK_DAYS` | `7` | Bound the lookback window so the task stays bounded as the change-log grows. |
| `ACTIVITY_INTEGRITY_CHECK_BATCH_SIZE` | `1000` | Batch the hash recomputes the same way `archive_old_activity` batches its update. |
| `ACTIVITY_INTEGRITY_NOTIFY_ON_MISMATCH` | `True` | If a `send_push_to_user` to superusers is desired on detected tampering. |

Beat schedule: weekly or daily depending on data volume and operator preference. Run at off-peak hours (the task is read-heavy but does recompute hashes for thousands of rows per day's worth of activity).

**Why optional.** The integrity check makes most sense once the hash itself is HMAC- or chain-hardened (otherwise tampering attackers also re-hash). For a sandbox deployment with the fingerprint-only hash and no production data, the task is mostly useful as a "did I accidentally break the change-logging pipeline" canary — still valuable, but not load-bearing. Enabling it should be an explicit operator decision per deployment, especially because the bypass / orphan checks may produce noisy results until the surrounding hardening lands.

This is the natural complement to the hash-hardening and bulk-gap items above — together they form "the audit trail is forgery-resistant *and* actively verified."

---

## 🟡 Security — detect unauthorised direct database / filesystem access

Every detection control the platform has observes writes that went *through Django*. `verify_audit_integrity` proves the logged history was not forged; nothing asks whether something happened that was never logged at all. An actor who reaches Postgres with `DB_PASSWORD` — from a leaked `.env`, a CI secret, or a restored Borg archive — or who gets a shell on the host and reads the recordings volume, operates entirely beneath the audit layer: the chain stays valid, it simply stops describing reality. Writes of this kind *are* detectable from inside the application (the newest `ObjectChangeLog` row's reconstructed after-state stops matching `serialize_instance` of the live row, and nothing currently compares the two); reads are not detectable from inside the application at all, and need either pgaudit or host-level kernel instrumentation. Redis and the backup repository are direct-access surfaces of the same class: a leaked `REDIS_PASSWORD` allows Celery task injection and federation replay-cache flushing, and a copied Borg archive plus the passphrase from the same `.env` is the full PHI corpus readable offline.

The note's v2 (2026-08-23, after a clean-slate review of v1) makes three of the fixes architectural rather than additive:

- **Model-gated audit registration** — an explicit `AUDITED_MODELS` registry replaces the emergent context-gated coverage set as the source of truth: the signal handlers consult it, the coverage check walks it, and a registered model saved outside an audited context becomes a loud write-time event instead of a divergence finding days later. This absorbs the registry the [bulk-operations audit-trail gap](#-activity--close-the-bulk-operations-audit-trail-gap) already wanted, and becomes a hard prerequisite for the coverage check.
- **An evidence-host topology** — *shipped 2026-09-04 at [examples/evidence-host/](examples/evidence-host/), except WAL archiving; the heartbeat became a dedicated `emit_security_heartbeat` beat task rather than the clean-run summary lines described here* — the off-host log sink, WAL archiving, the append-only Borg repository, and dead-man absence alerting (the tasks' clean-run summary lines are the heartbeat; stopping `celery-beat` must page, not silence everything) named as one deployable append-only unit on the tailnet, replacing scattered per-control operator obligations.
- **Chain-head anchoring** — *built 2026-12-07 with the evidence-host transport ([activity/README.md → Chain-head anchoring](activity/README.md#chain-head-anchoring), receiver at [examples/evidence-host/anchor-receiver/](examples/evidence-host/anchor-receiver/)); federated peer countersigning remains, gated as below.* Periodic off-host publication of each shard's `(content_type, sequence_no, after_hash)` head, so an attacker holding `ACTIVITY_HASH_KEYS` from the same host can forge rows but not make the published head match; forgery becomes detectable at anchor cadence. Federated peers countersigning each other's heads over the existing Ed25519 channel is the preferred transport (decision-gated on the federation network layer stabilising), the evidence host the fallback.

Around those, eight in-stack phases (registry; coverage / state-divergence check with re-verify-before-alarm discipline; DB role separation plus append-only + event triggers and `pg_hba` tightening; Postgres connection + DDL logging, then pgaudit with its stolen-app-credential scoping limit stated honestly; a stored-file sweep over `Recording.file_hash` *and* `MediaFile.file_hash`; a canary recording plus a plaintext-share-token honeytoken — the one in-stack read signal; stack hardening covering runtime posture, Redis ACLs, file-based secrets and image digest pinning; anchoring) and the host controls that cannot live in compose (auditd, Falco, host FIM, LUKS, per-administrator attribution, egress). New `epicurrents.security` event types, settings, the documentation surface, and an honest residual-risk section — transient modify-then-revert between scans is invisible to the coverage check (WAL evidence bounds it forensically), and statement-level read visibility for an attacker using stolen application credentials is unattainable, with session-level connection anomaly as the compensating control — in **[docs/engineering-notes/intrusion-detection-design.md](docs/engineering-notes/intrusion-detection-design.md)**.

Interacts with three entries here: the unaudited Django admin window (the coverage check turns that silent gap into a loud one — every admin edit surfaces as `audit.state_divergence`, so the two should be scheduled together), the [bulk-operations audit-trail gap](#-activity--close-the-bulk-operations-audit-trail-gap) (converges into the Phase 0 registry rather than shipping a parallel mechanism), and the [periodic integrity-check task](#-activity--optional-periodic-integrity-check-celery-task), whose scheduled entry point the coverage check reuses. Off-host custody of `ACTIVITY_HASH_KEYS` (KMS / signing agent) is deliberately out of the note's scope and should become its own entry — anchoring reduces its urgency from "the trail is forgeable" to "forgery is detected at anchor cadence", no further.

---

## 🟢 Activity — close the bulk-operations audit-trail gap

Core closure landed in five phases (`git log --grep "with_system_activity\|extra_payload\|recordings.purge\|recordings.import\|access_rights.purge"`):

1. **Audited scope for non-request callers** — `activity.system_activity.with_system_activity(verb, *, interface, target, metadata)` opens an `Activity` row (`interface ∈ {api, celery, command}`) and flips the audit-context ContextVar so nested signal-driven writes attribute correctly. The gate is `is_audited_context()`.
2. **Derived-row digests** — `ObjectChangeLog.extra_payload` (`JSONField`, mixed into the hash) carries caller-supplied digests of bulk-created dependent rows; `activity.derived_state.verify_derived_state(change)` recomputes them against live state via a per-`(target_model, key)` digester registry. The canonical example is the `SignalInfo` digest on `Recording`'s READY transition in [recordings/audit_digests.py](recordings/audit_digests.py).
3. **`recordings.process` (Celery)** — `process_recording` wraps the body in `with_system_activity` and emits three `Recording` modify rows for the state transitions, with the final READY transition carrying the SignalInfo digest.
4. **`recordings.purge` (Celery)** — `purge_deleted_recordings` wraps both the soft-delete and orphan-reaper passes; per-row `pre_delete` produces DELETE entries.
5. **`recordings.import` (command)** — `import_recordings._run_job` wraps under `interface=command`; the per-recording final-transition `.update()` carries the same SignalInfo digest as the Celery path.
6. **Cleanup tasks** — `purge_expired_access_rights` and the stale-subscription cleanup inside `send_push_to_user` both audit each removed row.

Two known sites are intentionally NOT audited:

- [annotations/models.py::recompute_content_hash](annotations/models.py) — fires on every `Code` mutation; the parent's `content_hash` change is invisible by design. Documented in [annotations/README.md](annotations/README.md#update_parent_hash_on_code_change).
- [activity/tasks.py::archive_old_activity](activity/tasks.py) — batched archive of old Activity rows. Self-referential (the audit trail archiving itself).

The cross-cutting rule "Bulk ORM operations bypass the audit signal" in [the cross-cutting rules](docs/agent-rules/cross-cutting-rules.md#bulk-orm-operations-bypass-the-audit-signal) names the closure pattern and the digest-in-parent recipe. The [activity/README.md → Derived-row digests](activity/README.md#derived-row-digests) section documents the verifier.

**Plugin punt.** Each project's and plugin's `tasks.py` / management commands have their own bulk-write sites (state-transition `.update()` calls, bulk delete + `bulk_create` swaps where digest-in-parent is the natural shape); the closure work for those lives in the owning README.

### Optional follow-on — opt-in tracking + bypass lint

The opt-in / lint shape originally sketched here remains a clean-up worth doing but no longer load-bearing:

- Replace `signals.py`'s implicit "track every non-`Activity`/`ObjectChangeLog` model" gate with explicit `AuditedModel` opt-in tracking (settings list or marker mixin).
- Then write a `ruff` / `pre-commit` rule that flags `.update(...)`, `.bulk_create(...)`, `.bulk_update(...)` on opted-in models, with a grep-able `# noqa: ACT001 — see <site>` escape hatch.

Order of work: opt-in tracking first, then the lint rule against that subset. Both can land as one PR.

---

## 🟡 Recordings — contract tests + load-bearing flag for `preservation.write_original` byte integrity

[recordings/preservation.py](recordings/preservation.py) — `write_original` is the operator's regulatory-backstop write path: under `RECORDINGS_PRESERVE_MODE=all`, every uploaded recording's raw bytes go to the host-controlled originals volume before any sanitisation step touches them. **The mode names used below are wrong — the three modes are `none`, `failed` and `all`, not strict / weak / disabled — and the test half of this entry has largely landed**: [recordings/tests/test_preservation.py](recordings/tests/test_preservation.py) covers idempotency, a missing source, path traversal, manifest clobbering, the converter-rename case, per-mode gating on both the Celery and import paths, and the `validate_originals` command. What is genuinely still open is the flag itself: the module carries no `⚠️ LOAD-BEARING` block and is not in the AGENTS.md registry. The function's invariants are tight: byte-identical write, hash recomputation that matches the source, no half-files left on failure, no programmatic read path (the volume is operator-managed, not platform-managed).

### Why load-bearing

The preservation tier exists to satisfy a regulatory claim the operator makes to auditors. A function that writes "mostly the bytes" or "the bytes minus a trailing newline" silently breaks that claim — externally invisible until a re-hash compares the preservation copy against the upload-time hash and disagrees. Silent-failure surfaces:

- Byte drift — a future text-mode open (`"w"` instead of `"wb"`), an encoding-detection step, a "normalise line endings" helper applied in the wrong place. Produces a file whose hash no longer matches the source.
- Hash recomputation skipped — a future code path that writes the file but trusts the upload-time hash without re-verifying. The on-disk copy could be corrupt and no-one would know until an external audit.
- Partial-write tolerance — a write that fails midway and gets logged-and-swallowed leaves a half-file with no DB record that it's bad. The next operator scan thinks the recording is preserved.
- Read-path drift — a future "convenience" management command that adds a read on the preservation volume reintroduces the PHI surface the volume exists to bound (already covered by the PHI-exposure C7 rule, but a contract test pins the invariant from the other side).

### Shape of the contract test set

- A successful write produces a file whose SHA-256 matches the upload-time hash byte-for-byte.
- A partial-write failure (simulated via a mid-write exception) raises, does not log-and-continue, and leaves the volume without a half-file (clean up partial bytes).
- The write is binary, never text-mode, regardless of source content.
- The preservation-mode setting gates the call site, not the function — `write_original` writes when called, period; the caller decides whether to call.
- The manifest entry (`manifest.json`) is written atomically with the file write — both succeed or neither does.

### What to do when scoping the work

1. Read `write_original` end-to-end; identify the current safety guarantees (atomic move? lockfile? hash recompute on write?).
2. Sketch the contract test set; flag any invariant the current code does not actually preserve.
3. Add the file to the AGENTS.md load-bearing table.

### Why yellow

The function is small and the preservation tier already works for the documented cases. Hardening, not fixing. Pairs naturally with the erasure-pathway entry above since both deal with the regulatory-backstop side of the recording lifecycle.

---

## 🟢 Context menus for annotations and signal selections

**Half of this is already written but unreachable.** The viewer ships a `ContextMenu` component whose `annotation` branch offers a type submenu and a delete action, but the only two call sites that build a menu context both pass `plot` as the target, so the annotation branch is dead code. The missing piece is the right-click handler that identifies an annotation under the cursor and opens the menu against it — not the menu itself. Selection actions are partly there too: cancelling a pending selection is a menu item, and inspect is wired to right-click directly rather than through the menu.

- Right-clicking an existing annotation marker in the navigator or trace should open a context menu with quick actions: edit, lock/unlock, delete, copy time.
- Right-clicking a completed signal selection should offer: annotate selection, inspect selection (open analysis tool), clear selection.

Referenced in the [Annotations](docs/epicurrents/src/docs/latest/annotations.md) documentation page.

---

## 🟢 Annotations — annotating through a share link, by invitation

A share link carries read only: `access_right_annotate_needs_account` and the grant endpoints refuse `can_annotate` on a token row, because an annotation is attributed to an account and a link names none. Letting someone without an account annotate is wanted, as something the sharer invites on a particular link and never as a default.

1. **Attribution first.** Store who made the annotation when no account did: a name given by the annotator, or one the sharer attaches to the link. It is personal data, so it is registered for erasure, and it counts as annotation text for a reader under `apply_middleware`.
2. **The right on the link.** Off unless the sharer turns it on for that link, and held to what the sharer may confer. The constraint and the refusals above are relaxed for token rows in the same change; peer rows keep them.
3. **The endpoints.** The annotation creates accept a share token, with a rate limit and an answer to the CSRF rule for a caller without a session. Decide whether the holder may change or delete what they wrote, since nothing else identifies them.
4. **Audit.** An `Activity` row takes its user from the session. Record the access right the token belongs to, never the token or the name.

`COMPOSITE_WORK_SHARE_TOKEN_WRITES` in [the composite module plan](docs/engineering-notes/composite-module-plan.md) rests on this.

---

## 🟢 Annotations — seed the `AnnotationKind` token vocabulary (possibly project-specific)

The [`AnnotationKind`](annotations/models.py) table (added with the pipeline-persistence §F version binding) is the controlled vocabulary of semantic kind tokens that analysis producers advertise (`compute.AnalysisRun.produces_kind`) and consumers require — the registry from [retention-and-lifecycle-plan §1.1](recordings/retention-and-lifecycle-plan.md). It ships **empty**: the canonical tokens (`hypnogram`, `spike_events`, `artifact_spans`, …) still need populating before an analysis dispatch DAG can resolve a consumer's required kind against a producer's advertised one.

Seeding is deferred deliberately — the canonical vocabulary is a domain decision, not a schema one, and it is likely **project-specific** rather than a single global registry:

- A sleep-study deployment cares about `hypnogram`, `spindles`, `arousals`, `respiratory_events`; an epilepsy deployment cares about `spike_events`, `seizure_events`, `hfo`. One global list serves neither cleanly.
- `AnnotationKind` is currently **global** (no project scope), so `token` is globally unique. If the vocabulary becomes project-specific, the table needs a project scope and `token` uniqueness moves to per-project — a table-shape change. Settle the scoping question *before* seeding, since it changes the model.
- Seeding then happens either as a data migration (global set) or a project-bootstrap step that installs the deployment's starter set (per-project).

Until seeded, `produces_kind` still works as a free token (the string is the identity); the registry simply isn't yet enforcing a controlled set. Populate it — globally or per-project — when the analysis dispatch layer that resolves kind dependencies is built.

---

## 🟢 Viewer annotation persistence through the platform API

Annotations created through the viewer UI are stored **in-memory only** — the viewer has no `DatabaseAPIConnector` configured, so nothing is written to the Django `annotations` tables. As a result, a project panel that offers "my annotations" has nothing to load on page reload.

Two approaches to fix this:

**Option A — Configure `DatabaseAPIConnector` in the viewer setup** (`ViewerView.vue → Epicurrents.createEpicurrentsApp(setup)`). The connector needs the platform's annotation API base URL (`/annotations/api/v1/`) and the session auth token forwarded as a header. Once configured, the viewer will persist `Event`, `Label`, and `Interruption` writes to the database automatically, and a project panel can load them back via the annotation list API (`GET /annotations/api/v1/events/?target_object_id=<recording_pk>&author_id=<user_pk>`).

**Option B — a project-side submission flow** (a teaching project has one: join a session under a staff account, annotate, submit, mark the set as the reference). Simpler — works with the existing infrastructure today, but only for a project that carries such a flow.

Until one of these is implemented, a project's restore path can only fall back to resetting the annotations.

---

## 🟢 `scoped-event-log` — JSON export / import + hide empty context line

Lives in `frontend/viewer/util/scoped-event-log`.

**JSON export / import.** Add a method on `Log` (e.g. `Log.exportAsJson()` / `Log.importFromJson(blob)`) that serialises the in-memory event buffer to a JSON object containing timestamp, level, scope, message and context, and a matching importer that re-populates the buffer for inspection. Useful when an issue only reproduces on the user's machine — they can capture the log on a freeze that doesn't kill the renderer, hand the JSON file to an agent/dev, and the same events can be re-played through `LogInspector` for triage. There is already `Log.exportToJson(level?)` which returns events filtered by level; consider whether the import side just rehydrates that output or whether we want a richer format.

**Hide the empty `[object Object]` context print — done.** `Log.print` now makes a single console call, joining the message with the formatted extra, and returns nothing for an absent extra. Only the JSON import half of this entry remains. As originally written: every `Log.add(...)` call printed two lines to the console: the formatted message and the context object. When the context is `{}` (the common case — most call sites pass no context), the second line is just `[object Object]` and adds noise that drowns useful output (the EegTrend mount/freeze investigation is a recent example). In `Log.print` (or wherever the context dump is wired), skip the second `console.<level>(...)` call when the context has no own enumerable keys, or when it equals `Object.create(null)` / `{}`.

Both items are small but compounding wins for debuggability.

---

## 🟢 Viewer — Migrate epicurrents packages from webpack to Vite

All 14 packages under `frontend/viewer/epicurrents/` currently build with webpack + ts-loader. Three liabilities motivate the migration: declaration files leak into `dist/` during the UMD pass, `tsconfig-replace-paths` is a fragile post-processing step that creates a corruption window between `tsc` and path replacement, and `libraryTarget: 'umd'` is the legacy module format. Vite's library mode (powered by Rollup) addresses all three — esbuild handles transpilation without declaration emit, `#`-aliases resolve at bundle time, and Rollup emits dual ESM + CJS output.

In progress — `core` migrated on 2026-08-20 and inlines its own workers; the sibling packages remain on webpack. Full plan including shared config design, worker handling, `dts` plugin setup, three-batch migration order (easiest → most complex), per-conversion considerations (`package.json` exports, `moduleResolution`, Python `?raw` imports, sourcemaps), and post-migration devDependency cleanup in **[docs/engineering-notes/vite-migration.md](docs/engineering-notes/vite-migration.md)**.

---

## 🟢 Viewer — additional EEG trend types (BSR/iBI, rEEG)

Four trend types ship today (aEEG, spectrogram, frequency ratio, pdBSI). The next two clinically-meaningful additions are burst-suppression metrics and a percentile-based range-EEG.

- **BSR (burst-suppression ratio)** — fraction of each epoch spent below an amplitude threshold; relevant in coma and anaesthesia monitoring. Distinct math from aEEG envelope detection.
- **iBI (inter-burst interval)** — mean or median time between bursts; usually paired with BSR.
- **rEEG (range-EEG)** — same envelope idea as aEEG but with 5th and 95th percentiles in place of min/max, less artefact-sensitive.

Adding a trend type is mostly the math plus a renderer Vue component — lifecycle, settings, worker commissions, and UI scaffolding are all in place. Follow the seven-step recipe in CLAUDE.md ("Biosignal trends — Adding a new trend type").

---

## 🟢 Viewer — click-to-seek inside trend strips

Clicking inside a trend band (aEEG, spectrogram, pdBSI, ratio) currently does nothing. A natural UX win is to seek the EEG view to the clicked time, mirroring `EegNavigator`'s behaviour. Mechanically straightforward: a pointer-event handler in `EegTrend.vue` that converts canvas X to recording time and dispatches the existing `set-view-start` action.

---

## 🟢 Viewer — cascade montage worker enablement

Phase 1 of the cascade montage (shipped 2026-06-06) deliberately bypasses the montage worker — `GenericBiosignalCascadeMontage.getAllSignals` reads the source channel directly via `recording.getAllRawSignals` and slices on the main thread, and `GenericBiosignalResource.addCascadeMontage` skips the `setup-worker` / `setup-cache` / `set-interruptions` commission chain.

This works for the polygraphic-scanning use cases that motivated phase 1 (visual inspection of EKG, breathing, EMG bursts) where raw signal is acceptable. It does not support:

- **Filters.** Highpass / lowpass / notch are applied by the montage worker's `MontageProcessor`. Cascade montages currently render raw bytes regardless of the user's filter settings. Most clinical EKG scanning expects a 0.5–40 Hz band; EMG often wants higher cutoffs.
- **Derivations.** The cascade always reads one source channel as-is. There's no way today to express, say, an EKG cascade against a (EKG-L − EKG-R) bipolar derivation, or a cleaned-up EOG derived against the ground.
- **Project-specific processing.** Any modality-specific pipeline that lives in the worker (Pyodide-based processing, custom filtering) is unreachable from cascade.

### What the worker enablement needs

The worker doesn't know what a cascade montage is — it expects a `ConfigMapChannels` to map the setup channels to N derivations, and a setup-worker commission carrying that config. The cascade montage's channel definitions are constructed manually (N identical entries pointing at the same source index), so a synthetic config that the worker's `mapMontageChannels` can accept needs to be either: (a) derived from the cascade's per-row spec at commission time, or (b) replaced by a "raw-source-N-rows" mode the worker understands directly. (b) is the smaller surface change but requires `MontageProcessor.setupChannels` to learn a new branch.

Once the worker is wired:
- `GenericBiosignalResource.addCascadeMontage` restores `setupWorker` + `setupServiceWithInputMutex` / `setupServiceWithCache` + `setInterruptions` calls.
- `GenericBiosignalCascadeMontage.getAllSignals` goes through the worker again (`super.getAllSignals` with `include: [0]`), so filters and any future per-derivation processing apply.
- **Remove the no-op overrides** on `GenericBiosignalCascadeMontage`: `setInterruptions` (currently swallows the call) and `updateFilters` (currently returns `{ success: true, updated: false }` without commissioning). Each has a `GOTCHA` block on the method docstring pointing back here so the cleanup is locally discoverable. Leaving them in place after the worker lands would silently drop interruption updates and filter changes — the most insidious "looks right but isn't" failure mode the codebase has, because the local `this._filters` state still updates so the UI continues to show the user's filter selection as active.
- The mock + slice test get updated to mirror the worker path.

Defer until cascade is actually being used in clinical workflows where filtered visualization matters; the visual-scan use case shipped in phase 1 is the larger value delivery.

---

## 🟢 Viewer — live cascade montage mode for streaming single-channel recordings

`GenericBiosignalCascadeMontage` (shipped 2026-06-05) implements a static page-stacked view: N time-shifted slices of one source channel laid out as N rows on a finished recording, page-turns advance `viewStart` by the full visible reach. The natural extension is a **live mode** where the bottom row scrolls in real time as new samples arrive from a streaming source — paper-strip readout semantics — older rows shifting up as the bottom fills.

The clinical use cases all involve a single continuously-streaming channel: real-time EMG monitoring (motor unit firing, fatigue), NCS during nerve-conduction studies, single-channel EKG / respiration in a bedside setup, eventually live EEG when streaming ingest lands. Polygraphic scanning of a finished recording (the v1 static cascade) and live monitoring share the same visual shape but have very different data-flow assumptions.

### Phase outline (rough)

1. **Streaming source contract** — define how the cascade montage learns about new samples (event on the recording? polling `signalCacheStatus`?). The viewer already has `signalCacheStatus[1]` as a "data is loaded up to here" marker; live mode could watch that property and trigger a redraw shift each time it advances by ≥ 1 row's worth.
2. **Row shift logic** — when the cached end advances past the current bottom row's window, drop the top row, shift remaining rows up, append a new bottom row whose data is the freshly cached samples. The renderer doesn't change shape — only the data fed to each WebGL trace.
3. **viewStart semantics in live mode** — auto-track the trailing edge of the cache. The user can scroll backward into history (where it behaves like the static cascade) and a button / hotkey snaps back to "follow live".
4. **Modality wrappers** — `EmgCascadeMontage` (analogue to `EegCascadeMontage`), eventual `NcsCascadeMontage`. Each just plugs into the existing template-method hook on its resource (`_constructCascadeMontage`) and sets the worker. The streaming logic stays in `GenericBiosignalCascadeMontage`.
5. **Cache cooperation** — live mode is the case where the rolling-cache work matters most: a streaming source feeds into the same cache, the cascade reads from it, the renderer reads the cascade. Was gated on the rolling cache stabilising; that entry closed 2026-09-04, so the gate is lifted.

### Out of scope for v1 live mode

- Backend ingestion of live streams (LSL, ad-hoc REST, federation channels, ...) — separate workstream.
- Multi-channel live cascade (multiple sources stacked in parallel) — the v1 shape is one source × N rows; multi-source is a different layout problem.

Filed separately from the EEG-specific roadmap items because the use cases (EMG / NCS / live EEG) and the time-flow model (trailing-edge tracking) are modality-agnostic and don't share design surface with the EEG aEEG / spectrogram entries above.

---

## 🟢 Document the iOS PWA install flow for push notifications

iOS Safari supports Web Push only when the site is installed as a PWA via "Add to Home Screen" (Apple-imposed since iOS 16.4). Users on iPhone who visit the site in a regular Safari tab and grant notification permission silently receive nothing — there is no error and no guidance.

To-do:

- Add a short onboarding page (or section in the existing profile / settings flow) that detects iOS and walks the user through "Add to Home Screen". On Android / desktop, hide the guidance.
- Verify the build produces a valid `manifest.json` (proper `name`, 192×192 and 512×512 icons, `display: "standalone"`). Largely satisfied already: [frontend/vite.config.ts](frontend/vite.config.ts) registers `vite-plugin-pwa` unconditionally with a manifest carrying the name and both icon sizes, so only `display` is worth checking. There is no `VITE_ENABLE_PWA` switch — the opt-in was retired when singlefile builds were.
- Document the iOS limitation in the external docs / onboarding so users (and the support channel) know what to expect.

Cheap to write; meaningfully reduces "I never get notifications" support churn on iOS.

---

## 🟢 Borgmatic README + frontend README review

Two documentation debts left over from the per-app README cascade.

**Borgmatic.** The borgmatic backup service has no README of its own. The configuration model, retention policy, SSH key setup for remote backups, and the restore workflow are documented only inline in `.env.example`, in [`scripts/backup.sh`](scripts/backup.sh) / [`scripts/restore.sh`](scripts/restore.sh), and in the borgmatic config files themselves. A short `borgmatic/README.md` covering where backups land, the keep-daily / weekly / monthly retention semantics, the remote-repo bootstrap (`borg init`), key rotation, and restore-from-archive would close the gap.

**Frontend README review.** [`frontend/README.md`](frontend/README.md) is comprehensive but predates the AI-friendly restructure and the in-repo README style guide. A tone pass for consistency with the per-app READMEs is overdue — specifically: check for "draw a picture" codas, restated explanations, prose-bold emphasis used outside of warnings, and any sections that have drifted out of sync with the current frontend code.

Both deferred from the original documentation audit. Low priority; debt items to close opportunistically.

---

## 🟢 Activity — split `audit.py` into focused submodules

**The sizing and the inventory below are both stale, and the split is no longer cosmetic.** The file is now 1356 lines and additionally carries the versioned hash dispatcher and its three algorithms, the erased-hash sealing surface, the masked-field registry, the chain machinery and the single chained write entry point — none of which has a home in the four-module layout proposed here. It is also in the AGENTS.md load-bearing registry, so a split is a change to a guarded contract rather than the "purely readability, no functional impact" refactor described below. Re-plan before acting.

As originally written: [activity/audit.py](activity/audit.py) is ~425 lines and does four jobs: serialization (`_json_safe`, `serialize_instance`, `compute_audit_hash`, `diff_states`), recording (`record_api_activity`, `record_*_change`), permission (`can_rollback_change`, `_has_write_access_for_ref`), and rollback execution (`rollback_change`, `_restore_object_state`, `_create_rollback_activity`). Each concern is independently testable and has a natural module home.

**Proposed layout:**

```
activity/audit/
    __init__.py       # re-exports the public API for backwards compatibility
    serialize.py      # _json_safe, serialize_instance, compute_audit_hash, diff_states, snapshot_instance
    record.py         # record_api_activity, record_create_change, record_modify_change, record_delete_change
    permission.py     # _has_write_access_for_ref, can_rollback_change
    rollback.py       # _restore_object_state, _create_rollback_activity, rollback_change
```

Benefits beyond surface-area reduction: each file ends up small enough that internal ordering (alphabetical vs. dependency-bottom-up — the debate touched on during the audit pass) stops mattering, and changes to one concern have a smaller blast radius on diffs.

**Constraints to respect:** the `_audit_before_state` piggy-back attribute between `signals.py` `pre_save` and `post_save` handlers must keep working; the rollback path's transaction boundaries (currently inside `_restore_object_state` and `rollback_change`) must not be split across files in a way that obscures atomicity; tests in `activity/tests/test_audit.py` import from `activity.audit` and should continue to work via the `__init__.py` re-exports.

Low priority — purely a readability / maintainability gain; no functional impact.

---

## 🟢 Activity — bound the cost of a growing change log (noted option, nothing needs it yet)

`ObjectChangeLog` is permanent and nothing trims it. Size is not what grows first: measured on a development deployment (2026-12-01) an entry is about 900 bytes, a state snapshot 0.2 to 1.4 kB since a recording's entry holds its metadata and no signal, so a million entries are roughly 1 GB, and the `Activity` table beside it was four times the size. What grows with the log is the daily integrity check, which walks every chain in full.

The `Activity` treatment does not carry over. `archive_old_activity` sets a flag and keeps the row, which for the change log would hide entries from rollback and reclaim nothing. Removing rows breaks what reads them: each entry's hash covers the one before it in its content type, rollback restores from `before_state`, `erase_subject` has to reach every payload to scrub it, and the de-identification record reads the READY entries. A dump outside the database also puts personal data where no erasure path reaches.

If the log becomes a cost, in this order:

1. **A sealed checkpoint for each chain.** A record of the chain's verified tail (sequence number, hash, when and under which key), itself sealed, so `verify_chain` resumes from it and a daily run costs the entries written since. A full walk stays available for forensics. This changes what the integrity check promises day to day and is a change to [activity/audit.py](activity/audit.py), a load-bearing file.
2. **Dropping the state of old entries behind a checkpoint.** Only once 1 exists, and only as the erasure tombstone does it: the payload goes, the row and its `after_hash` stay, and the entry is re-sealed so the chain still verifies. Those entries stop being rollbackable, so the cut-off is a deployment's retention decision and needs a setting, a place in the compliance documents and an answer for the de-identification record, which must keep the entries it reads.

Not an option: deleting rows, or moving them to a file.

---

## 🟢 Activity — document and auto-handle rollback ordering for cascade deletions

When an API DELETE on a parent cascades to N child rows (e.g. an `Event` with attached `Code` rows, or a future `Recording` with its annotations), `activity/signals.py` records one `ObjectChangeLog` DELETE entry per row. All entries share the same `activity_id` (now discoverable via `?activity_id=` on `/changes/`).

Two sharp edges remain for callers wanting to undo the whole cascade:

**1. Rollback ordering is the caller's responsibility.** `rollback_bulk_endpoint` iterates `change_ids` in the order supplied. Cascade deletions log leaves-first (FK constraints force the SQL DELETE order), so a caller listing the entries by `?activity_id=` and passing them through to bulk-rollback as-is will try to restore a `Code` before its parent `Event` exists — the generic-FK target is gone, the restore fails. The caller must **reverse** the listing order to restore parent-first. Since fix PR 11 (S-H10) the same holds for a creation rollback's cascade, which is now recorded under the rollback's activity, and a delete also records a MODIFY entry for each row whose foreign key it nulled (`SET_NULL`, `SET_DEFAULT`, `SET()`); those entries restore the pointer and so roll back only after the parent's DELETE entry.

**2. The rollback endpoint's docstring doesn't mention this.** A developer hitting this for the first time would have to derive the rule from a failure.

### Two fixes — pick one, possibly both

- **Document it.** Add a "Rolling back a cascade" section to [activity/README.md](activity/README.md) walking through the `?activity_id=` filter, the reverse-order rule, and a concrete example. Low effort, addresses the discoverability concern.
- **Auto-order in `rollback_bulk_endpoint`.** The endpoint could topologically sort `change_ids` by dependency before iterating: CREATE entries first (parents have to exist before children that FK-point at them), then MODIFY, then DELETE in reverse-cascade-dependency order. Higher effort, but eliminates a class of "you held it wrong" foot-guns. Requires the endpoint to look up the content_type → FK-graph for each row, which Django's `Collector` already encodes — but accessing that from outside the delete path needs some careful plumbing.

Recommendation: ship the docs entry first (1-2 hour task); revisit auto-ordering if the manual approach proves error-prone in practice. Together with the `activity_id` filter already in `list_change_logs`, the docs path closes the practical gap.

---

## 🟢 Testing — federation integration test harness (mock peer + two-instance smoke suite)

The existing federation unit tests in [federation/tests/](federation/tests/) exercise auth functions, middleware, limits, and the FUSE filesystem in isolation, but mock `urllib.request.urlopen` for outbound calls and use Django's in-process test `client` for inbound. Either side can drift away from production behaviour without the suite noticing — URL handling, `iss` normalisation, header forwarding, replay-cache wiring, and the well-known endpoint shape are all candidates for "passes unit tests, breaks federation in production."

### Phase 1 — Mock-peer fixture (✅ landed)

[`federation/tests/conftest.py`](federation/tests/conftest.py) provides a `mock_federated_peer` fixture that stands up a real HTTP server via [`pytest-httpserver`](https://pytest-httpserver.readthedocs.io/), registers a corresponding `FederatedPeer` row, serves a real `.well-known/epicurrents-federation.json`, and exposes a `sign_jwt(audience=..., path=..., subject=..., jti=...)` helper for impersonating the peer (`path` has no default — a token is bound to the request it authorises, so a test signing one has to say which request it means). SSRF guard is opened (`FEDERATION_ALLOW_PRIVATE_PEER_URLS=True`) for the test scope so loopback addresses pass.

[`federation/tests/test_integration.py`](federation/tests/test_integration.py) demonstrates the fixture with seven passing tests covering:

- Real `.well-known/` fetch through `urllib.request` (replaces the existing `urlopen`-mocked test of `fetch_peer_public_key`).
- Inbound auth at the request layer: valid JWT + grant → 200, tampered signature → 401, JTI replay → 401 on second use, audience mismatch → 401, peer-rotation overlap accepts the `next_key`, untrusted peer rejected even with a valid signature.

Combined runtime: ~2 s. Safe to run on every push.

### Recommended next steps for Phase 1

The current seven tests cover the inbound auth pipeline well, but several federation paths are still mock-only or untested:

- **Recording download with range header.** `_serve_recording_with_middleware` exercises the EDF middleware pipeline plus HTTP range handling — neither is covered by `inbound_check_object`. Build a recording with on-disk EDF bytes, grant the peer read access, request a byte range with the federated bearer, assert range response shape.
- **Outbound peer registration via the API.** `POST /api/v1/federation/peers/` triggers `fetch_peer_public_key` server-side. Use the mock peer as the registration target and assert the resulting `FederatedPeer` row matches.
- **`refresh-key` rotation overlap propagation.** Confirm that flipping `public_key_next` server-side via the rotation endpoint immediately affects which signatures the inbound pipeline accepts.
- **Inbound rate limiter.** Send N+1 requests within the rate window, expect the (N+1)th to return 429.
- **Audit-log writes on inbound failures.** Assert that `FederationAuditLog` rows are written for 401 / 403 / 404 outcomes with the right `target` resolution (the indistinguishability invariant in `inbound_check_object` is a forensics gotcha worth pinning).

Each is ~30–50 lines on top of the existing fixture; doable as a single follow-up PR.

### Phase 2 — Two-instance smoke suite (still future)

A small `docker-compose.federation-test.yml` bringing up two complete stacks on different ports with `mkcert`-issued self-signed certs and `/etc/hosts` entries (`alpha.local`, `beta.local`). The suite is small (5–10 tests) and targets the paths Phase 1 fundamentally cannot prove:

- TLS chain validation on outbound `urllib.request.urlopen()`.
- `iss` claim normalisation across mixed `http://` / `https://` schemes.
- SNI handling if peers share IP infrastructure.
- FUSE filesystem mounting a remote peer's recording — needs a real remote.
- Clock-skew behaviour (single-process Phase 1 has only one clock).

Runs in a dedicated CI job, not on every push.

### Open questions to settle when picking up Phase 2

- **Database isolation between stacks.** Each Docker stack has its own Postgres — standard.
- **CI cost.** Phase 2 adds ~30–60 s of stack boot. Run only on PRs that touch `federation/` or in a nightly job.
- **Local dev ergonomics.** Phase 2 requires `mkcert` installed. Document in `docs/developing.md`. Avoid `verify=False` as a fallback — that's a foot-gun.

### Why this is 🟢 rather than 🟡

The federation surface is well-tested in isolation today, and the production deployment is small (single instance, occasional federation). The cost of *not* having this layer is bounded — a subtle inter-instance bug in production would be caught by user reports rather than production data loss. Worth doing before public release / multi-instance scale-up but not blocking current work.

---

## 🟡 Compute — ship pre-generated lead fields as PWA-cached static files

Standard-montage lead fields are small (10-20 ≈ hundreds of KB, mid-density 10-10 still modest) and identical for every user, so shipping them as static, service-worker-cached assets — like the Pyodide wheels — lets the browser source-localisation script start instantly and offline, falling back to the compute API only for montages/params that aren't pre-generated.

**Format decision.** The static file is the **raw `float64` blob** — byte-identical to the API's `/eeg/leadfield/{montage}/data/` body — with the shape, channel names, and section byte-lengths carried in `manifest.json`. Chosen over a self-describing container (npz) because the viewer fetches and slices the lead field in **JavaScript** (`Float64Array` views) before handing it to Pyodide; a raw blob is trivial to slice in JS and keeps the door open to JS-side lead-field algorithms, whereas npz would need a zip/`.npy` parser in the browser.

**Backend — done.** [compute/eeg/leadfield_io.py](compute/eeg/leadfield_io.py): the raw-blob serialisation, a content hash (arrays + params) for cache-busting filenames, and the manifest-entry builder. The `generate_static_leadfields` command writes the mid-density default set (`standard_1020`, free orientation, 7.5 mm) as content-addressed `.bin` files + a `manifest.json`, sweeping away every blob the manifest no longer names, and caches each row so the existing `/data/` endpoint serves the byte-identical field ad-hoc (the API fallback — no new endpoint needed). Covered by `test_leadfield_io.py` + `test_generate_static_leadfields.py`. The service worker ([frontend/vite.config.ts](frontend/vite.config.ts)) runtime-caches the manifest (StaleWhileRevalidate) and the `.bin` blobs (CacheFirst).

**Generated, not committed — vendored beside the viewer.** Output goes to `frontend/vendor/leadfields/`, served at `/vendor/leadfields/` by [`vendor_view`](epicurrents/views.py) — the same mechanism (and directory tree) that serves the self-hosted Pyodide runtime. That follows the `VENDOR_DIR` rule that vendored assets live *beside their consumer*: lead fields are consumed only by the viewer, are deploy-generated and gitignored (`frontend/.gitignore` ignores `vendor`), and are **served, not bundled** — not part of `collectstatic` or the Vite build, so the old `STATIC_ROOT`/named-volume-shadow problem is gone entirely. `vendor_view` already tags each response with `Cross-Origin-Resource-Policy` (so blobs load under the viewer's `COEP: require-corp` document) and applies exactly the cache split these assets want (`manifest.json` revalidates; content-hashed `.bin` blobs are `immutable`). An umbrella `generate_compute_static` command runs every compute-static generator (just the lead-field one for now) as the single deploy entry point, and both [bootstrap.sh](scripts/bootstrap.sh) and [update.sh](scripts/update.sh) call it beside `vendor_pyodide`, which fills the interpreter side of the same tree. Neither depends on `collectstatic`; both need a migrated database, which is what fixes their position in each script.

**Frontend — shipped, and not where this entry expected.** The manifest fetch, the entry lookup, the byte-slicing and the API fallback are all in platform code at [frontend/src/viewer/leadFields.ts](frontend/src/viewer/leadFields.ts): the viewer no longer knows where lead fields come from, because the platform injects a provider into its setup. Three hosts do that injecting, because there are three ways the viewer is launched: the SPA imports the provider ([frontend/src/views/ViewerView.vue](frontend/src/views/ViewerView.vue)), the per-project viewer build bakes it in ([frontend/src/viewer/base.ts](frontend/src/viewer/base.ts)), and the public viewer page loads it as a standalone script ([frontend/src/viewer/publicSetup.ts](frontend/src/viewer/publicSetup.ts)) because its SETUP is JSON and a provider is a function — that script has since grown into the platform-owned half of the page's whole setup. The deploy wiring is in place too: both deploy scripts invoke `generate_compute_static`. The original framing: the lead-field fetch lives in the `frontend/viewer` **git submodule** (separate repo; only its built `dist` is in this tree). Change its acquisition to: fetch `manifest.json` (SW-cached) → find the entry for `(montage, n_orient, grid)` → fetch the `.bin` (SW-cached) → slice into `Float64Array`s using the manifest's `lead_field_bytes`/`src_pos_bytes` → **fall back to the existing `/data/` API on miss** (same blob, lengths from headers). Deployment: none extra — `vendor_view` already serves `/vendor/leadfields/` with the `Cross-Origin-Resource-Policy` header, and the SW `/leadfields/` rule matches on that path segment unchanged. Also decide the final montage set (default `standard_1020`; add whichever 10-10 montage was validated for size).

---

## 🟢 Polysomnography

Continuous EDF/BDF sleep studies as a modality of their own, `psg`. Decided: a study is declared, never inferred, and an interrupted one is refused; channel names come from our own rule table, modelled on Luna's `CANONICAL` matching with nothing copied from its GPL rule files.

**Done, in [recordings/README.md → Modality](recordings/README.md#modality) and [Channel rules](recordings/README.md#channel-rules):** the upload's `modality` parameter, the continuity check on every route that sets it, the rule table and site tables, de-identification pass version 5, derivations kept for a study.

**Also done:** the `epicurrents.psg` vocabulary, translation of stage annotations, and the `psg-module` package with `PsgRecording`, `PsgStudyLoader`, the setup built from a study's own channels and the `Hypnogram` model, built by the builder's local `psg` profile. The package is private, so the platform's base viewer does not register it (2026-11-07) and opens a study as EEG. The study setup and montages as JSON in the module's `config/defaults/psg/`, laid out as the EEG module's: roles, channel types with the other names files give them, electrode names and default display in the setup file, and montages built against a study's channels: named derivations read as stored or derived from their electrodes, role groups, a height per group through core's `groupHeights`, and anything unnamed left out, a sensitivity or a display range per channel, channel filters, and module defaults for both: the AASM 0.3–35 Hz band for EEG and EOG, 0.5–40 Hz for ECG, SpO2 against 50–100 % and CO2 against 5–15 kPa. Three ship: as recorded, sleep staging and respiratory events. EEG in pairs front to back, left first, and chin and limb EMG in groups of their own (2026-11-05).

**Remaining, in order:**

- A PSG setup of its own: the module is expected to end up in a dedicated edition, as EEG is now, rather than in the base viewer. The repository is private (`public: false` in the builder's `scripts/env.mjs`), so until then it is built only by a local profile and registered by no public build.
- Fix what the first browser run found. The builder's Playwright tests (`frontend/viewer/e2e/`) open a synthetic study in the built PSG edition: it loads, renders, and pages through the night under the rolling cache with every block read from its own place, and finishes montage setup on its own "As recorded" montage (2026-11-05: `EegRecording.montagesReady`, which `EegViewer` waits on instead of counting the EEG default montages). One defect stands, pinned by an expected-failure test:
    - An interrupted file opens. `PsgRecording.isContinuous` reads the header's interruptions, which are empty when `PsgStudyLoader` checks them; the recording's `totalDuration` already exceeds its `dataDuration`. Ingest refuses such a study at upload, so this reaches only a file opened in the viewer directly.
- Smaller findings from the same run: the plot requests signals before the worker reports ready, logging "Reading signals failed" twice before it recovers; the edition ships no report schema, so `/report/setup.yaml` 404s on every load; and the channel label column cuts `EMG/LegL` and `EMG/LegR` to the same `EMG/Leg`.
- Display tuning. A channel is drawn by sensitivity or against a range that fills its band (2026-11-05: `displayRange` on core's channels, drawn by the interface's `WebGlPlot`), and the module's defaults per channel type (2026-11-05: ECG, nasal pressure and snore scaled, the respiratory, leg EMG, snore and ECG bands, ECG positive up) are tuned against one study and need a second look on others. Thorax and abdomen have no sensitivity of their own yet. A range-mode trace is not clipped to its band, and the channel properties panel offers no range control yet.
- Sleep interface: a hypnogram strip, 30-second epoch paging and keyboard scoring. A study has the `eeg` modality in the viewer, so this goes in the EEG interface or a `psg` interface module.
- Whole-night trends. `TrendProcessor` reads the live cache, so under the rolling cache a trend covers only what has been loaded.
- Automated staging: `compute/sleep` as an analysis processor writing `PSG_STAGE_*` codes, instead of the CSV `sleep_stage` writes.
- Label coverage against more exports. Sleep-EDF and CAP are covered; `DX1-DX2` and `SX1-SX2` stay `MISC_<n>` because the label does not say which muscle.
- Scoring on overnight EEG. A long EEG may be scored as a study is, but ingest writes scoring terms on a recording declared `psg` only and the viewer's `Hypnogram` belongs to `PsgRecording`. Scoring already survives a change of modality; taking it in and showing it on an EEG needs those two to move, and a row in the anonymisation assessment for the wider exposure.
- A hypnogram for a study already ingested. A separate file is taken at upload and import only, because aligning it needs the study's raw start time, which ingest blanks. Keeping that time for the author, or accepting a stated offset, would open this.

## 🟢 Compute — generalise channel-type assumption beyond EEG (PSG / MEG)

[`compute_eeg_lead_field`](compute/eeg/forward.py) currently calls `mne.create_info(ch_names=ch_names, sfreq=1.0, ch_types="eeg")`, hard-coding every channel name from a standard montage as an EEG sensor. This is correct for the current EEG-only use-case — standard MNE montages return only EEG sensor labels in `ch_names` and store fiducials separately — but the assumption needs to be revisited when the compute app gains support for other modalities:

- **MEG.** MEG forward modelling is the more common use of analytical sphere models historically (Sarvas 1987 et al.). A `compute.meg` module would need to mark channels as `mag`, `grad`, or a mix per the MEG montage's actual sensor layout, and the sphere model parameters (radius, centre, conductivities) differ from EEG defaults.
- **PSG.** Polysomnography montages mix EEG, EOG, EMG, ECG, and respiratory channels in a single recording. Only the EEG subset participates in source-localisation; the others have no forward-model meaning and must not be passed to `make_forward_solution` as EEG. The compute side should accept either a pre-filtered EEG-only montage or a typed channel list.

When generalising, also revisit:

- Splitting `compute/eeg/forward.py` into a modality-agnostic core (`compute/_forward.py` or similar) plus per-modality entry points, so the `n_orient`, sphere, and source-space machinery is shared.
- Adding `ch_types` to the `LeadFieldCache` model (or a new per-modality cache table) so the cached row can self-describe which channels are present and of what type.
- Verifying the "source space inside a sphere" choice is still appropriate for MEG — for MEG the Berg series is sometimes used; for PSG only the EEG subset is forward-modelled at all.

Surfaced during the manual audit of the compute app on 2026-05-26 — the EEG-only assumption is documented but not currently obstructed by anything in the design.

---

## 🟢 Compute — check whether MNE community has already discussed the sphere-centre singularity

[`compute_eeg_lead_field`](compute/eeg/forward.py) hits a coordinate singularity in MNE's analytical-sphere forward formula whenever a source grid point coincides with the sphere centre `r0` — the `1.0 / rd2` division in `mne/forward/_compute_forward.py` produces NaN / Inf for the corresponding lead-field column. We work around it with a post-hoc filter that drops affected sources and logs a warning. This is well-known in the EEG / MEG forward-modelling literature (Sarvas 1987 et al.) and almost certainly has been raised on the MNE issue tracker or discourse forum at some point, but a quick search has not been done.

Action: search MNE-Python's GitHub issues, discussions, and the MNE discourse site for prior threads on:

- `make_forward_solution` / `_compute_forward` divide-by-zero or NaN with analytical sphere models.
- Whether `make_forward_solution` or `setup_volume_source_space` should warn / auto-exclude sources at the sphere centre.
- Existing recommendations for "min distance from sphere centre" or "exclude origin" patterns in user code.

Possible outcomes:

- **Prior discussion exists** — link it from [compute/eeg/forward.py](compute/eeg/forward.py) and the [compute README](compute/README.md) so the workaround has provenance, and adopt any upstream-recommended pattern that's stronger than the current post-hoc filter.
- **No prior discussion** — open a discourse thread (not a bug, more "should this raise / warn?") with the minimal reproducer (10 mm grid spacing, sphere centred at `(0, 0, 0.04)`). Add the link back to this entry when filed.
- **Already fixed upstream in a newer MNE version** — bump MNE in [requirements.txt](requirements.txt), drop the workaround, keep the guard.

Low priority — the workaround is correct and observable (the warning fires when it triggers); this is provenance / community-engagement work, not a blocker.

---

## 🟢 Compute — MNI152 cortical surface mesh for 3-D source-localisation view

The current source-localisation 3-D viewer renders activation points over a head-sphere wireframe. An MNI152 cortical surface mesh would give clinical anatomical context that the sphere cannot. Three questions to settle before starting:

1. **Mesh source** — MNE's built-in `fsaverage`, a pre-processed asset shipped alongside the lead-field endpoint, or a WebGL-friendly glTF served from the compute app.
2. **Rendering path** — `mpl_toolkits.mplot3d` inside Pyodide is unlikely to handle a dense surface mesh at interactive frame rates; a dedicated Three.js renderer on the JS side, with mesh data passed from Python, is the more probable approach.
3. **Coordinate alignment** — the source grid uses MNI-like mm coordinates from the spherical head model; any surface mesh must share the same origin and scale.

Likely architecture: Python computes `{pos_mm, power}` source activations and returns them as JSON; JS renders points over a simplified (~5 k vertex) glass-brain mesh using Three.js point sprites with power-coded colour.

---

## 🟢 Compute — EEG processing-tool expansion (SpikeNet + ML models, preprocessing / qEEG)

A literature survey of openly published EEG tools deployable in Python or as Docker containers, plus a phased plan to fold the useful ones into the compute app alongside the lead-field work. Detector scaffolds for SpikeNet 1 and 2 were built against this plan and stayed in the archive repository when the platform went public: their weights are CC BY-NC licensed and the platform ships no limitedly-licensed model artefacts, so re-homing them means the operator-provisioned, sidecar-shaped pattern documented in [compute/README.md](compute/README.md). The engineering notes below carry the full detail:

- Survey of ML models (SpikeNet 1/2, seizure / sleep / foundation models) and preprocessing / qEEG / connectivity toolkits, each with licence, weights availability, and Python/Docker deployability — `eeg-tooling-literature-search.md`, kept in the archive repository.
- Phased integration roadmap (detection MVP → automated preprocessing QC → qEEG feature layer → seizure detection + the SzCORE Docker I/O contract → foundation models), with per-item compute/Pyodide/sidecar placement and licensing gates — **[docs/engineering-notes/eeg-tooling-roadmap.md](docs/engineering-notes/eeg-tooling-roadmap.md)**.
- SzCORE / BIDS integration — storage decision (BIDS as export-only, no layout migration), detector dispatch + communication chain (sidecar-runner model, DERIVE-phase ledger mapping, HED-SCORE → `Event` + `Code`), and transport (materialise-to-tempdir, hardlink not symlink) — **[docs/engineering-notes/szcore-bids-integration.md](docs/engineering-notes/szcore-bids-integration.md)**.
- `to_bids` export — privacy / audit / GDPR threat model for materialising a de-identified BIDS view to an untrusted detector container (reuse the federation de-id boundary, two-entry `DetectorRunAuditLog`, no-DPA analysis for `--network=none`, erasure reachability, load-bearing PHI-leak tests) — **[docs/engineering-notes/bids-export-privacy-design.md](docs/engineering-notes/bids-export-privacy-design.md)**.

---

## 🟢 Normalise hex hash convention to lowercase across recordings + annotations

The platform's public-facing 32-character hashes — `Recording.stored_name` prefix, `AnnotationBase.object_hash` on all four annotation types — are currently stored uppercase. The transform was originally added for display purposes and propagated into normalisation paths over time. It runs against the hex norm everywhere else in the ecosystem: SHA-256 digests, git commit IDs, npm package hashes, IPFS / content-addressed storage all default to lowercase.

### Current state

- [`AnnotationBase.save()`](annotations/models.py) uppercases `object_hash` on every save.
- [Recordings API endpoints](recordings/api/v1/ninja.py) call `(hash or "").strip().upper()` on every URL-kwarg lookup.
- [`_resolve_recording_object_id`](library/api/v1/ninja.py) does the same when accepting recording hashes as collection / dataset / tag items.
- Tests across all three apps pass uppercase literals (`"A" * 32`, `"E" * 32`, etc.).

### Why change

Consistency with content-addressed storage conventions outside the platform. A hash that lands in a log line, a SIEM event, an external script, or a federated peer's database should look like a hash, not like something with a custom display convention. Lowercase is also what every other tool the project integrates with produces (git, npm, the OS-level `sha256sum`).

### Migration plan

1. Strip the `.upper()` call from `AnnotationBase.save()`.
2. Strip the `.strip().upper()` chain from every recordings endpoint lookup. Keep `.strip()`.
3. Strip `.upper()` from `_resolve_recording_object_id`.
4. Switch hash-based lookups to case-insensitive (`stored_name__istartswith`, `object_hash__iexact`) so existing-uppercase rows and incoming-lowercase rows both resolve.
5. One-shot data migration: `UPDATE annotations_annotation SET object_hash = LOWER(object_hash)` and equivalents for `Event`, `Interruption`, `Label`, and the recordings `stored_name` column. Run inside the deploy window so the case-insensitive lookups don't outlive the need.
6. Update tests across `recordings/tests/`, `annotations/tests/`, `library/tests/` to use lowercase literals (mechanical sed pass).
7. Drop the case-insensitive lookups once a release window has passed and any cached / bookmarked uppercase URLs are confirmed obsolete.

### Why not now

Orthogonal to any single feature, touches ~6 files plus their tests, and any frontend URL bookmarks or third-party scripts that copied a hash from a URL would break case sensitivity if we don't include the case-insensitive lookup step. Best done as a deliberate dedicated commit + data-migration commit pair, not folded into unrelated work.

---

## 🟢 Infrastructure — make the web image's entrypoint skip the postgres wait for DB-less commands

[entrypoint.sh](entrypoint.sh) unconditionally blocks on `nc -z $DB_HOSTNAME $DB_PORT` before executing the passed command. Every DB-less management command — `init_env`, `generate_vapid_keys`, ad-hoc Django shell invocations that don't touch models — has to bypass the entrypoint with `--entrypoint ""` (or `--entrypoint python`, the form [scripts/bootstrap.sh:184](scripts/bootstrap.sh#L184) uses). This is documented in [docs/epicurrents/src/docs/latest/platform/deployment.md:39](docs/epicurrents/src/docs/latest/platform/deployment.md#L39) as the operator workaround, and it works, but it leaks a Docker-quirk into every operator's muscle memory and produces friction in alternate runtimes (`podman compose` is fussier about `--entrypoint ""` syntax than Docker Compose).

### Options

- **Env-var opt-out.** `SKIP_DB_WAIT=1` in the environment short-circuits the wait. Simplest change; every DB-less compose run sets the var inline.
- **Command sniff.** The entrypoint inspects `$1` (and maybe `$2`) against a known set of DB-less management commands and skips the wait when matched. No env-var burden on callers, but the list becomes a source of truth that drifts.
- **Bounded timeout.** Replace the infinite loop with a 30s timeout so a misconfigured DB stops hanging the run forever. Doesn't solve the friction but does solve the related operator hazard of "init_env hung — what's wrong?".

Recommend the env-var opt-out plus a bounded timeout; the sniff approach inverts the responsibility wrongly (the entrypoint shouldn't know which management commands need a DB).

### Touchpoints

- [entrypoint.sh](entrypoint.sh) — the wait loop.
- [scripts/bootstrap.sh](scripts/bootstrap.sh) — the canonical `--entrypoint python` workaround, now at line 435; two more call sites have appeared since, in [scripts/bootstrap-podman.sh](scripts/bootstrap-podman.sh) and [scripts/make-bootstrap-fixture.sh](scripts/make-bootstrap-fixture.sh). All three could drop the override once the env var lands.
- [docs/epicurrents/src/docs/latest/platform/deployment.md:39](docs/epicurrents/src/docs/latest/platform/deployment.md#L39) — operator doc that names the workaround; needs to learn the env-var form.

---

## 🟢 Infrastructure — revert to single `data` volume + `volume.subpath:` once Podman's Docker-API translates it

The compose files used to declare a single `data` named volume and reference per-domain subpaths via `volume.subpath:` (postgres / recordings / staging / celery / borg). The structure was reverted to five independent named volumes because **Podman's Docker-API socket drops `subpath:` when translating Compose mounts to native mounts**: Postgres mounts the whole data volume root, sees the sibling subdirectories created by `init-volumes`, and refuses initdb. docker-compose v2/v5 emits the spec correctly; the gap is in Podman's API implementation. Verified end-to-end against Podman 5.8.2 + docker-compose 5.1.4 on RHEL 9.

### Why revert eventually

The subpath shape is the more operator-friendly default: one volume to back up, one volume to provision via a Docker volume driver (NFS / cloud storage / encrypted block device), and the runtime composes the subdirectory layout. The per-domain volumes work for every runtime today but multiply the operator's backup and provisioning surface by 5×, which matters for any deploy that lives behind a managed-volume driver.

### When to revert

Watch upstream Podman for the volume-subpath translation landing in its Docker-API compatibility layer. Search [github.com/containers/podman/issues](https://github.com/containers/podman/issues) for `volume.subpath` and the matching `compatibility` label.

### How to revert

Mechanical:

1. In [docker-compose.yml](docker-compose.yml), collapse the seven top-level volumes (`postgres-data`, `redis-data`, `recordings-data`, `staging-data`, `media-data`, `celery-data`, `borg-data`) back into a single `data:` entry. Take the list from the file rather than from here — `media-data` and `redis-data` were added after this recipe was written, and a collapse that omits one silently leaves its data behind.
2. Restore the long-form mount block (`type: volume` / `source: data` / `volume.subpath:`) on every service: `db` (postgres), `web` (recordings, staging), `celery` (recordings, staging, celery), `borg` (recordings ro, borg).
3. Restore `init-volumes`'s shared-data mount + `mkdir -p` for each subdirectory, plus the `depends_on init-volumes` block on `db`.
4. Repeat the matching changes in [docker-compose.prod.yml](docker-compose.prod.yml) — same five `subpath:` mounts on `web` and `celery`.
5. Remove the inline reversion comment block at the top of `docker-compose.yml`.

Both shapes work on Docker Engine ≥ 25; the revert simply trades 5 volumes for 1.

---

## ✅ Infrastructure — a fresh clone can build the frontend (2026-12-26)

The viewer submodule carries its build scripts and lockfile but none of its packages, which are separate repositories, so the `frontend-build` service failed on any host that had not set up the viewer before. [scripts/fetch-viewer-packages.sh](scripts/fetch-viewer-packages.sh) now fetches them, called by both bootstraps and by `update.sh --from repo`, and the service builds them ([frontend/README.md](frontend/README.md#the-viewers-packages)).

The viewer's own `npm run setup`, which this entry used to propose, takes the head of every main branch, and on 2026-12-26 the heads did not build together: core used a mutex API that the mutex package's main did not have. The packages are therefore pinned by commit in [frontend/viewer-packages.txt](frontend/viewer-packages.txt), 16 of them to the commits the full 1.3.0 release was made from. The release's manifest does not cover `ncs-module`, `tab-module` and `onnx-service`, which the lockfile and the interface's type-check need too.

### Still open

- The whole bootstrap on a clean instance, as in [examples/hetzner/testing-bootstrap.md](examples/hetzner/testing-bootstrap.md). The build itself ran under Docker on 2026-12-27, from a fresh clone on Ubuntu 24.04; `bootstrap.sh` and `update.sh --from repo` around it did not. No CI job builds the real frontend.
- Publishing the packages to npm would replace the fetch.

---

## ✅ Infrastructure — bring `bootstrap-podman.sh` back level with `bootstrap.sh` (2026-09-10)

Both bootstraps now run the same body. [scripts/lib/bootstrap_plan.sh](scripts/lib/bootstrap_plan.sh) holds the argument parsing, the .env-derived state and the shared tail of the progress plan; [scripts/lib/bootstrap_steps.sh](scripts/lib/bootstrap_steps.sh) holds everything from the point a runtime is available to the closing summary. Each script keeps only its own prerequisites — Docker Engine on one side, Podman plus docker-compose v2 and the rootful socket on the other — and the spelling of `COMPOSE`.

### What had drifted

[scripts/bootstrap-podman.sh](scripts/bootstrap-podman.sh) sat untouched from the initial release while [scripts/bootstrap.sh](scripts/bootstrap.sh) gained six steps, so a Podman checkout deployment never cloned its project, vendored the Pyodide runtime, activated the project, generated lead fields, selected the TLS proxy overlay, or had its .env values guarded against silent truncation. It did not fail while skipping them — it succeeded into a deployment missing all six, which is the failure mode worth remembering when the next runtime-specific script is proposed.

### Why extraction rather than porting

Porting the six steps by hand would have left two copies to diverge a seventh time. The shared body turned out to be almost runtime-agnostic already: of 637 lines in the original script only one referenced Docker in a way that mattered (`newgrp docker`, now behind `${NEEDS_NEWGRP:-false}`, which the Podman path never sets), because everything else already went through `$COMPOSE`. Keep it that way — a bare `docker` call added to bootstrap_steps.sh breaks Podman silently, since compose would still work and only that one call would fail.

Regression coverage in [scripts/tests/test_bootstrap_podman.py](scripts/tests/test_bootstrap_podman.py): one test per recovered step, plus the rootful `sudo -E podman compose` spelling and the shared refusal to run as root.

### Still open

Whether the Docker Engine floor of 25 earns its keep now that `volume.subpath:` is gone from the compose files. It is in the backlog above; it was never a Podman question, and closing it needs someone to decide what the compose files actually require.

---

## 🟡 Infrastructure — extend the byte offload to media downloads

Recording downloads offload; media downloads still stream through a gunicorn thread. The mechanism is already built and media is the easier case — `media/api/v1/ninja.py` applies no middleware at all, so every media file is offload-eligible and the interlock is trivially satisfied.

What is not yet settled is the path mapping. `MEDIA_UPLOAD_PATH` is `/data/media/uploads`, a *subdirectory* of the `media-data` volume, and Docker cannot mount a volume subpath (the same Podman limitation documented at the top of [docker-compose.yml](docker-compose.yml)). So either the proxy mounts the whole volume and Django emits volume-root-relative paths — which puts the staging directory inside the proxy's root, where a path-mapping bug becomes an exposure rather than a 404 — or the media layout changes. Decide that before wiring it.

Also worth folding in: `_serve_media_file` returns `(response, range_start)` so the caller logs only on `range_start == 0`, deliberately not writing one audit row per video seek. Offloaded responses must preserve that sampling rather than quietly losing it.

### Why yellow

Most media files are documents, small next to the multi-hundred-megabyte recordings that motivated the offload. Video changes that, and any deployment can enable it from .env, so this moves up once one serves video to more than a handful of viewers at a time: every playing video holds a gunicorn thread for as long as it streams.

---


## 🔍 Investigate a native notification companion app

**Motivation.** A teaching project's feedback workflow has a delay built in — students submit their annotations, the instructor reviews later (hours to days), the student needs to find out when feedback is ready. Web push from a browser tab works on desktop and Android, and on iOS only via the PWA-installed flow. For students who never install the PWA, never get notifications. A native companion app would give reliable cross-platform push without depending on the user installing a home-screen shortcut.

**The question.** Is a thin notification-only native app worth the engineering cost, or is the existing PWA path enough if we document it well?

**What "minimal" could look like.** Strictly a notification relay — no platform UI inside the app:

1. App registers for native push tokens (APNs on iOS, FCM on Android) on first launch.
2. App sends the token to a new `/api/v1/notifications/native-subscribe` endpoint, scoped to the authenticated user.
3. `send_push_to_user` learns to dispatch to both web push and native push targets for a user, using the existing `PushSubscription`-style storage extended with a `kind` field.
4. Tapping a notification opens the platform site in the system browser (or the PWA if installed), pre-filled with the action target — e.g. `/project/<name>/feedback/{token}`.

The app itself is essentially a launcher with a login screen. No EDF viewing, no annotation UI, no offline functionality.

**Implementation options, ordered by effort.**

| Option | Effort | Wins | Costs |
|---|---|---|---|
| **Capacitor** wrapper around the existing Vue frontend | Lowest | Single codebase. Native push, badges, deep links. The wrapped web app is the same Vue build, so all features work on day one. | One additional build pipeline, App / Play Store submission process. |
| **Expo / React Native** thin app | Medium | Cleaner native feel. Smaller bundle than Capacitor. | Separate codebase from the web app — duplicate the login + push registration UI. |
| **Native Swift + Kotlin** notification apps | Highest | Fullest control, smallest binary. | Two codebases, two toolchains, dedicated maintenance. |
| **Third-party relay** (ntfy, OneSignal, Pushover) | Lowest infra, highest data risk | No native app to maintain. | User PHI / clinical context flows through a third party. Probably a dealbreaker for clinical deployments; possibly acceptable for a non-clinical teaching deployment. |

**Capacitor is the most credible "minimal" path.** The existing Vue frontend would run unchanged inside the native shell, with a small Capacitor plugin handling the push token registration and `notificationclick` deep-link routing. Both stores accept it as a regular app.

**Open questions.**

- Does a single-institution teaching deployment's scale (predictable user count) justify the App Store / Play Store accounts and yearly Apple developer fee?
- Would students actually install a project-specific app, or is the PWA install friction roughly equivalent to app-install friction in practice?
- Notification badge counts are an iOS-only feature; is "you have N feedbacks waiting" worth the trade-off vs. just sending one notification per feedback?
- Does any future use of the platform (clinical deployment, federated research) also benefit, or is this purely a teaching concern?

**Recommendation for the investigation.**

1. First, ship the iOS PWA documentation entry above and measure: how many iOS users of such a deployment install as PWA voluntarily? Could be a settings-page flag or just survey data.
2. If PWA install rate is low and notification engagement is bottlenecking that workflow, prototype a Capacitor wrapper in a branch. The wrapper itself is a 1–2 day exercise; the surrounding plumbing (token registration endpoint, `send_push_to_user` dual-dispatch, Store submission, certificates) is the bulk of the work — call it 1–2 weeks for a polished v1.
3. If PWA install rate is acceptable, defer indefinitely.

Not currently blocking — but a teaching workflow is the most concrete justification the platform has for native push, and worth deciding intentionally rather than letting it drift.

---

## 🔍 Investigate activity / changelog API user-data isolation (GDPR Art. 15 inverse)

**Motivation.** GDPR Art. 15 gives every data subject the right to see what is held about them. The audit trail and changelog rollback APIs in [activity/api/v1/ninja.py](activity/api/v1/ninja.py) are the natural surface for that right — a user pulling their changelog gets the "everything that happened to my data" feed. The inverse failure is the dangerous one: a regression that lets user A see entries about user B's data is a silent compliance breach, not a user-visible bug.

The audit trail is comprehensive (intentionally — that's the whole point of the load-bearing audit-trail layer), so the scoping decision sits on the API read side. There are two scope flavours to keep separate:

- **Entries the caller performed** — `Activity.actor = caller`. Simple identity filter.
- **Entries that targeted the caller's data** — `ObjectChangeLog.target_object_id` resolves to an object the caller can read. Requires walking the access-rights model.

A regression in either filter shows the wrong other-user entries; a regression that mixes the two could silently merge them, producing a feed that looks right to the user but to a passing auditor reads as a privacy breach.

### The investigation

1. Read the activity ninja module end-to-end and enumerate every endpoint that returns `Activity` or `ObjectChangeLog` rows — list / detail / rollback / bulk-rollback / changes feed.
2. For each, identify the current filter: is it `actor=caller`, `target ∈ caller-readable`, or `is_staff` short-circuit? Document the matrix.
3. Identify which filters are mechanical (one ORM `filter()` call) vs. which delegate to `can_read_object` / `get_read_access_result` / a permission helper.
4. Decide whether any filter looks too loose for GDPR Art. 15 inverse — e.g. a staff endpoint that surfaces everyone's entries (legitimate, but should be staff-gated explicitly), or a permission-helper call that doesn't propagate `apply_middleware` in a way that affects what fields land in the response.
5. Confirm test coverage — does any contract test currently assert "user A cannot see user B's changelog entry"? If not, that's the gap.

### Possible outcomes

- **No real gap.** The current filters cover both scope flavours correctly; we add a contract test that pins the inverse-read invariant and add `activity/api/v1/ninja.py` to the load-bearing table. Smallest landing.
- **Filter gap on a specific endpoint.** Fix the filter, add the contract test, add to the load-bearing table. Mid-sized landing depending on which endpoint.
- **Architectural gap.** The scoping model needs to choose explicitly between actor-scoped vs. target-scoped feeds, or merge them with documented precedence. Larger landing that touches the API shape and probably the frontend that consumes it.

### Why investigation, not direct addition

The contract test set depends on what the current code does. Sketching contract tests without first knowing the existing filters would either re-derive the obvious cases (and miss the subtle ones) or pin the wrong invariant. The investigation is small — read the module, write the matrix, decide.

### Why this matters

The audit trail surface is normally thought of in terms of completeness (every action logged, the audit-trail-completeness reviewer covers this). The Art. 15 inverse is the other side: every action logged means every action *readable* if scoping breaks. A two-sided invariant deserves a two-sided guard, and right now only one side is load-bearing-flagged.

---

## 🟢 Security sweep follow-ups — deferred items from the 2026-06 sweep

The P0–P3 remediation batch closed every code-level finding; these are the
items deliberately left open, recorded here so the deferral is visible
rather than forgotten. Green-lit work is indexed in the Contents tiers
above; the rest is documented as considered-and-declined.

### Green-lit (indexed above)

- **Compiled lockfile** (Medium) — *shipped: [requirements.lock](requirements.lock).* `constraints.txt` pinned CVE floors for
  transitives, but every image build still resolved fresh. A hashed
  lockfile makes the audited environment the deployed environment.
- **Lean production image** (Low) — *shipped: the multi-stage Dockerfile.* It was blocked on the multi-stage build
  noted in [docs/developing.md](docs/developing.md); the
  `test`-profile service was why test deps lived in the runtime image.
- **Restore drill** (Low) — *shipped 2026-08-24: [scripts/restore-drill.sh](scripts/restore-drill.sh).* The `borg-restore` extraction path was pinned
  by dry-run tests only; a real archive restored into a scratch stack is
  the proof that counts.
- **Periodic full-surface PHI sweep** (Low) — the per-commit `phi-exposure`
  gate is diff-scoped by design; latent gaps in untouched code only
  surface through the opt-in `full-surface` mode.
- **Lead-field computation to Celery** (Low) and **psycopg 3 migration**
  (Low) — both flagged during the sweep, both feature-sized.
- **`can_share` delegation semantics** (Investigation) — **closed
  2026-09-02: capped.** The publication review settled the product
  question: the uncapped form let a de-identified share-holder grant
  *themselves* `apply_middleware=False` and read a dataset's raw bytes
  through the read extension — a PHI exposure, not a delegation-style
  preference. Grants now cap at the delegator's own rights
  ([epicurrents/granting.py](epicurrents/granting.py)): write requires write, raw requires raw,
  conferred expiry cannot outlive the delegator's share expiry, expired
  share rows qualify for nothing, share-token rows refuse write/share
  for everyone, and the author's own row is revocable only by the author
  or a superuser. Contract tests in
  [test_grant_capping.py](library/tests/test_grant_capping.py).

### Considered and declined

- **Per-service env files / Docker secrets.** Every app container
  currently receives the full secret set (celery-beat sees the federation
  private key it never uses). Splitting env files per service is invasive
  compose restructuring for modest gain while all containers run the same
  first-party code — revisit if a third-party container ever joins the
  app network.
- **fusepy replacement.** Upstream is unmaintained, but it is a thin
  ctypes wrapper, optional, and not network-facing by itself. Acceptable
  while the FUSE mount stays an optional operator feature; revisit if it
  graduates to a supported deployment mode.

---

## 🟡 Recordings — retire `preserve_annotations` in favour of permissioned annotation publication

`preserve_annotations` was built for a teaching use: keep the original clinical annotations in the recording so students meet a case as a clinician would. The goal is right and the mechanism is wrong, in a way that only became visible once a project's raw-serving grants were examined alongside it.

Annotation text is **always** extracted to the database at ingest, whatever `preserve_annotations` is set to — `HeaderPipelineOptions` documents this. The annotations an instructor wants shown are therefore already stored and already behind the permission checks that govern every other annotation. `preserve_annotations` adds a second copy *inside the file*, where no permission check reaches, and a project's `apply_middleware=False` grants serve that copy verbatim to any holder of a share link.

So the flag is strictly worse than the database copy even for its own purpose. It gives the instructor no control over which annotations are shown, no way to withhold a diagnosis until after submission, and no audit of the disclosure — while exposing everything the acquisition system happened to record.

### The replacement

The project side is a session-planning UI that surfaces the extracted annotations and lets the instructor publish a chosen set to a session, as an ordinary permissioned grant over `annotations.Annotation` rows. That gives the authentic-case experience the flag was reaching for, plus selection, timing (withhold the reading until submissions are in) and an audit trail. The viewer needs no change: it already renders annotations it is allowed to read.

### Until then

Ingest strips by default, upload preserves nothing by default, and the upload page's checkbox, off by default and with a warning, is the one place core requests preservation; the project that motivated this pins those facts, and the raw-serving posture of its grants, in its own tests. A deployment can now refuse the parameter outright: `RECORDINGS_ALLOW_PRESERVE_ANNOTATIONS=False` makes the upload endpoint, the Celery task and `import_recordings` each reject it. Under the shipped default of `True`, though, nothing stops an author passing it on an individual upload.

Closing that properly needs a persisted marker on `Recording` recording whether the stored file retains annotation text, so the serving path can refuse to hand a retained-text file to a raw grant. `RecordingMeta.annotation_text_preserved` is that marker now; the serving path does not yet refuse on it.

---

## 🔍 Investigate type-checking the frontend test files (nothing does today)

**Symptom.** Surfaced on 2026-08-26 while adding a required `is_2fa_enabled` field to `AuthUser`. [frontend/src/stores/auth.test.ts](frontend/src/stores/auth.test.ts) declares a `const STUDENT: AuthUser = { ... }` literal that does not satisfy the interface with that field on it. Both gates stayed green: `vue-tsc -b` never saw the file, and vitest strips types rather than checking them. It was found by reading, which is not a gate.

**Cause.** [frontend/tsconfig.app.json](frontend/tsconfig.app.json) excludes `src/**/__tests__/**`, `src/**/*.test.ts` and `src/**/*.spec.ts`, and no other project in the references picks them up — [frontend/tsconfig.node.json](frontend/tsconfig.node.json) covers only [frontend/vite.config.ts](frontend/vite.config.ts), [frontend/mocks.ts](frontend/mocks.ts) and one declaration file. So the test files belong to no compilation unit at all. The exclusion is right on its own terms (the test files import vitest globals the app build should not see); what is missing is the second project that claims them.

**Open questions.**

- Add a `tsconfig.vitest.json` extending the app config, including the excluded patterns plus `"types": ["vitest/globals"]`, and reference it from [frontend/tsconfig.json](frontend/tsconfig.json) so `vue-tsc -b` builds it too. Confirm that is enough, or whether vitest's own transform needs the same config pointed at it.
- Claim the build-time config modules in the same pass. [frontend/tsconfig.node.json](frontend/tsconfig.node.json) names three files by hand, so [frontend/build-aliases.ts](frontend/build-aliases.ts), [frontend/project-specs.ts](frontend/project-specs.ts), [frontend/vitest.config.ts](frontend/vitest.config.ts) and the two secondary vite configs are in no compilation unit either. They decide which project's plugin is in the bundle and which specs are collected, so a type error there is worth catching by a gate rather than by a build that resolves the wrong module.
- Find out what it surfaces first. Three test files have been written with no type checking over them (the `AuthUser` literal that motivated this entry has since been fixed), so the first run is likely to report pre-existing errors unrelated to whatever prompts the change — worth knowing the size before starting.
- Decide whether [frontend/mocks.ts](frontend/mocks.ts) deserves the same look. It is type-checked, via [frontend/tsconfig.node.json](frontend/tsconfig.node.json), but shares no types with the API client it imitates, which is how its `GET /me` handler drifted to returning a bare user while the SPA read `data.user`. A shared response type would have caught that; the mock deliberately not importing from `src/` is what prevents it.

**Timing.** Not urgent and not blocking. The failure mode is a stale test literal compiling silently, which costs a confusing test failure at worst — but it is a gate that is not running, and the cheap fix may not be cheap once the backlog is visible.

---

## 🔍 Additional authentication methods — to investigate

Two optional authentication paths raised during the 2026-06 security
discussion. None is committed; each is recorded here for evaluation. They
share one enabling prerequisite, which should land first.

### Enabling prerequisite — pluggable authentication layer

Login today is a single `authenticate()` + `login()` call in
[user/api/v1/ninja.py](user/api/v1/ninja.py) against Django's default
`ModelBackend`; `AUTHENTICATION_BACKENDS` is unset and there is no
`RemoteUserMiddleware`. Each method below is an *additional* or
*alternative* path, so the high-leverage first step is a pluggable
authentication-backend layer — populate `AUTHENTICATION_BACKENDS` and let
a deployment or project plugin register extra login routes/backends —
rather than three bespoke patches to the user app. This also subsumes the
existing Medium-tier TOTP item, which becomes the in-house baseline factor.

### Norwegian BankID as an additional factor

Modern BankID is consumed as a standard OIDC authorization-code flow
through a broker (Vipps MobilePay operates BankID OIDC; Signicat is the
common aggregator). The platform already validates JWTs for federation, so
the token-verification machinery exists. Store the broker-scoped pseudonym
(PID) or a salted hash, never the raw fødselsnummer — the national ID
number is itself sensitive under Norwegian law. The long pole is a broker
merchant agreement, not the code; brokers provide sandbox test users so it
is developable before the contract is production-grade.

### Windows integrated login (Edge / Kerberos)

Edge and Chrome on a domain-joined Windows machine perform Negotiate /
SPNEGO automatically against a site in the Local Intranet zone, passing
the Windows logon identity with no prompt. Preferred shape: terminate the
Kerberos handshake at the reverse proxy (`mod_auth_gssapi` on Apache, or
an nginx SPNEGO module) and pass the principal to Django as `REMOTE_USER`
via `RemoteUserMiddleware` + `RemoteUserBackend` — keeping GSSAPI out of
the Python process. Requires a domain-joined deployment with an `HTTP/`
SPN and keytab in AD, and the site in clients' Intranet zone. It works
only for domain-joined Windows + a configured browser, so it must stay
optional alongside password and BankID. Prefer Kerberos over NTLM, require
HTTPS, and treat `REMOTE_USER` with the same trust discipline as
`X-Forwarded-Proto`: the proxy must be the only path to the app and must
strip any client-supplied header, or a forged `REMOTE_USER` is an auth
bypass. Worth a contract test on that invariant if built.

---

## 🔍 Federation — optional Tailscale network layer

An optional WireGuard tailnet as network-layer defence-in-depth for
inter-instance federation. The finding that decides the shape: federated data
flows **server-to-server** — a user's home instance relays peer bytes and the
browser never contacts the peer — so **only the instances join the tailnet;
users do not**. Recommended shape: a Tailscale sidecar behind a compose
profile, the `web` container sharing its network namespace, and `tailscale
serve` for a real Let's Encrypt cert on the `*.ts.net` MagicDNS name. The one
code change is a narrow, settings-gated carve-out in the federation SSRF guard
([federation/auth.py](federation/auth.py)) so peer URLs in CGNAT space
(`100.64.0.0/10`) are accepted — they are non-global and the guard rejects them
today. The Ed25519 per-peer JWT auth stays the authority (a tailnet node
identity is a software secret and can be cloned), so this hardens the wire but
never replaces application-layer trust. Strictly optional.

Full data-flow trace, topology, the three configuration gotchas (SSRF range,
strict TLS solved by MagicDNS certs, `iss`/`aud` pinning), the security
posture, and an implementation checklist in
**[docs/engineering-notes/federation-tailscale.md](docs/engineering-notes/federation-tailscale.md)**.

---

## 🟡 Hardening, setup, and CI backlog — 2026-06 review

A review pass after the security sweep and the diagnostic-logging work
surfaced these. The serious security holes were already fixed; what follows
is the next tier of hardening, the setup-convenience gaps for less technical
operators, and the path to full-stack CI. Recorded here so they don't have to
be re-derived.

### Security

- **Content-Security-Policy.** *(Shipped 2026-08-28 — enforced by default; procedure in [docs/operations.md → Security headers](docs/operations.md#security-headers).)* Production set HSTS, `nosniff`, X-Frame, and COOP/COEP-when-enabled, but no CSP, Referrer-Policy, or Permissions-Policy. For a Vue SPA that mounts the viewer and renders user-supplied annotation content, a baseline `default-src 'self'` CSP (via `django-csp` or a middleware, tuned for the viewer) is the main XSS blast-radius reducer. `'unsafe-inline'` left `script-src` on 2026-12-25: the bootstrap is `frontend/public/boot.js`, and a page with a script of its own takes a nonce ([epicurrents/csp.py](epicurrents/csp.py)).
- **Global API throttling.** *(Shipped 2026-06-13 — [epicurrents/throttle.py](epicurrents/throttle.py).)* Login (per-username), password-reset (per-email), and federation (per-peer) were the only rate-limited paths; uploads, annotations, library, and the anonymous share-token reads had no ceiling, leaving share-token enumeration and abusive load unbounded. `ApiThrottleMiddleware` now caps the whole API surface per identity, resolved in priority order — authenticated user → `share_token` → session → client IP — so a NAT'd shared-egress population (a classroom on one access point, a hospital behind a proxy) is keyed per identity rather than per address. The IP tier is a last resort with its own high ceiling. The original constraints all hold in the implementation: project-disablable and per-scope tunable via `API_THROTTLE_ENABLED` / `API_THROTTLE_RATES` / `API_THROTTLE_SCOPE_MAP` / `API_THROTTLE_IP_RATE` (on in production, off in development); identity-keyed over IP; the IP ceiling can be zeroed to defer IP-level limiting to the reverse proxy. Fails open on cache error, emits `throttle.rate_limited`, and returns 429 with `Retry-After`. *(Amended 2026-12-20, security review 0a-02 / 0a-03: a caller without an account is now counted against the client IP always, with the token and an existing session counted beside it, since a made-up token or cookie per request was a fresh budget; plugin mounts are throttled through the audit middleware's path matcher.)*
- **Full CSRF enforcement.** *(Shipped 2026-06-13 — [epicurrents/auth.py](epicurrents/auth.py).)* The Ninja mounts use `auth=None` plus a manual `_require_auth(request)` that reads `request.user`, so no Ninja auth class runs and `csrf=True` would be a no-op — Django Ninja enforces CSRF only inside its auth classes (`check_csrf` in `APIKeyCookie.__call__`). The chokepoint approach landed: `enforce_session_csrf(request)` runs Django's token check for unsafe methods on session-cookie callers, and every per-app `_require_auth` helper plus the session branch of `_require_auth_or_federated` calls it. FederatedBearer-JWT and share-token paths authenticate outside the chokepoint and are exempt by construction (a federated peer or anonymous share-token writer has no CSRF token). Frontend plumbing: axios is configured with `xsrfCookieName: "csrftoken"` / `xsrfHeaderName: "X-CSRFToken"`, and the served `index.html` seeds the `csrftoken` cookie. Gated by `SESSION_CSRF_ENFORCED` (production on, development off because the cross-origin Vite SPA and host tooling cannot echo the token). The Django test client's CSRF exemption keeps the suite green; `csrf-coverage` is a new review agent guarding future endpoints. The alternative — a sweeping Ninja `django_auth` refactor across every endpoint's auth declaration — was rejected as higher-risk for the same protection.
- **Disclosure policy.** *(Shipped 2026-06-13 — [SECURITY.md](SECURITY.md).)* For a PHI platform a missing security-disclosure document is both a governance gap and a practical one — a researcher has nowhere to report. The policy covers private reporting, response expectations, scope, supported versions, and PHI/secret handling; the contact address is a placeholder to set before publishing.

### Dependencies

- **Automated update PRs.** *(Shipped 2026-06-13 — [.github/dependabot.yml](.github/dependabot.yml).)* Version pins rot between manual audits. Dependabot now opens grouped weekly PRs for the pip, npm, docker (Dockerfile base), and github-actions ecosystems. Still manual: docker-compose image pins (Dependabot's docker ecosystem scans Dockerfiles only) and the git submodules, which carry their dependencies in their own repos.

### Setup convenience and AI-assisted management

[scripts/bootstrap.sh](scripts/bootstrap.sh) is already a clean two-pass one-script setup, and the AGENTS.md getting-started flow gives an AI assistant a guided routing script. Two additions serve the less-technical operator (and the assistant driving on their behalf):

- **Single discoverable entrypoint.** A Makefile or justfile with named targets (`setup`, `up`, `logs`, `backup`, `restore`, `doctor`) so the management surface is discoverable via `make help` rather than requiring knowledge of every script in the scripts directory. Machine-readable, named commands are also far easier for an AI assistant to drive than free-form invocations.
- **`manage.py doctor` preflight.** The boot guards in [epicurrents/apps.py](epicurrents/apps.py) refuse to start on a few placeholder secrets; a friendly preflight that checks every required `.env` value, the Docker version, free ports, and DB / Redis reachability — printing plain-language fixes — catches misconfiguration before cryptic boot failures.

### Testing and CI

The end-target is a CI pipeline that builds the image, runs the setup scripts and init, and then runs unit + integration tests against the real stack. Current CI is host-only (SQLite / test settings) and never builds or runs the Docker stack, so a class of real-deploy breakage (e.g. an image that omits an app) is invisible. A staged path:

1. **Stack smoke job** — *(shipped: the `stack-smoke` and `bootstrap-fixture-smoke` jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml))* `docker compose build` → `up -d` → wait for the health endpoint → `migrate` + `createadmin` → assert health → tear down. Validates the image build and init path; smallest step, catches the most.
2. **Compose integration suite** — exercise cross-service flows against real Postgres + Redis + Celery (upload → `process_recording` → download, an annotation round-trip, a two-instance federation handshake). The compose `test` profile service is the hook. Builds on the existing *Testing — integration-test layer for cross-app contracts* and *Testing — federation integration test harness* entries.
3. **Frontend in CI** — run `vitest` and `vue-tsc` / `vite build`. *(vitest runs in the `frontend` job; the typecheck and build still do not, so a broken frontend build still merges green.)*
4. **End-to-end and Tier 3** — a Playwright suite against the running stack, and a real-container run of [scripts/bootstrap.sh](scripts/bootstrap.sh) (the existing *container-based integration tests for the bootstrap pipeline (Tier 3)* entry).

Sequence the heavy Docker jobs (PRs to main + nightly) separately from the fast unit / lint jobs (every push) to keep CI time and cost bounded.

### Other

- **Restore drill in CI.** [scripts/restore-drill.sh](scripts/restore-drill.sh) validates the restore path end-to-end and runs on demand; wiring it into the integration-CI tier would catch a regression in the backup or restore path without anyone remembering to run it.

---

## 🟡 User / Infrastructure — outbound mail: three classes, one delivery path

**Planned 2026-09-20. The foundations, the welcome / invite flow, the externally-authenticated gate and the send-test operation are done; what remains is the deferred work at the end.** The deployment is moving from Django's console backend to a real relay (Scaleway Transactional Email, `fr-par`; provider decision, credentials shape and DNS in the active project's own documentation), which turns mail from a thing that silently goes nowhere into a thing that can fail in public. Three classes of message are in scope, two of which exist today.

| Class | Today |
|---|---|
| Welcome / invite for a new account, carrying a set-password link | `send_welcome_email` in [user/tasks.py](user/tasks.py) |
| Password reset the user asked for | [user/tasks.py](user/tasks.py) |
| Maintenance job lifecycle to superusers | [maintenance/notify.py](maintenance/notify.py) |

All three go through `send_mail` in [epicurrents/mail.py](epicurrents/mail.py), which reduces a failed recipient to a truncated hash and the failure to its exception class, and raises a `MailDeliveryError` carrying neither an address nor a chained cause — so that what a celery worker prints when a task exhausts its retries is safe too.

### Foundations, independent of everything else — done

- **`EMAIL_TIMEOUT` is set nowhere**, so Django waits forever on a relay that accepts a connection and stalls. It matters more than it looks: [maintenance/notify.py](maintenance/notify.py) sends synchronously inside Celery and `sync_spool` runs every minute, so one hung send holds a worker child and the next minute's brings another, with recording processing queueing behind them.
- **One delivery helper**, hashed recipients and exception class only, shared by all three classes. `_deliver` in [user/tasks.py](user/tasks.py) already does this correctly and the maintenance notifier does not; a third class would otherwise be a third copy. Core is the right home, since two apps need it.
- **The notifier logs what the reset path deliberately does not.** It reports failures with `logger.exception`, which writes the SMTP traceback — and rejection messages routinely echo the recipient address, which the cross-cutting rule in [AGENTS.md](AGENTS.md) says must never reach the log stream. It also passes `fail_silently=True`, so Django swallows most failures before that handler runs: an "Update needs your confirmation" mail can fail to send with nothing logged, the window then closes, and the update rolls back for want of a message nobody knew was lost.

### Welcome / invite, and the account-creation change under it — done

Decided with the deployment owner on 2026-09-20: **the invite link replaces the operator-issued password.** `password` on `POST /admin/accounts` ([user/api/v1/accounts.py](user/api/v1/accounts.py)) becomes optional; absent, the account is created with an unusable password and the welcome mail carries a set-password link. This removes the step where an operator knows a password they then have to convey out of band. Link validity stays at Django's three-day `PASSWORD_RESET_TIMEOUT` rather than growing a second token type, paired with a resend action on the account page for the person who was away.

The task takes a primary key and mints the token at send time, as the reset task does and for the same reason — the broker persists to an append-only file, so a payload carrying a link outlives the token it embeds. The contract test in [user/tests/test_reset_email_payload.py](user/tests/test_reset_email_payload.py) is the shape to copy.

### The gap this uncovers: externally-authenticated accounts — done

An account provisioned through OIDC has an unusable password on purpose. Nothing currently stops it being given one:

- **Password reset does not exclude it.** `request_password_reset` filters on `email__iexact` and `is_active` only, and an OIDC account always carries an email from its claims — so it receives a link, and confirming it mints a local password that bypasses the tenant (`tid`) and email-domain gates in [user/oidc.py](user/oidc.py). Inert while `OIDC_ENABLED` is off; live the day it is turned on.
- **Change-password refuses it by accident.** `check_password` against an unusable password is always false, so the caller is told their current password is incorrect, which is not what happened.
- **The profile page cannot know.** `UserOut` carries no signal, so [ProfileView.vue](frontend/src/views/ProfileView.vue) renders a form that can never succeed.

**`has_usable_password()` is not the discriminator**, and this is the trap to remember: after the change above, an invited account also has an unusable password until the person sets one. The identity is what separates them, and that test keeps working when a second provider is added. [user/stepup.py](user/stepup.py) already reasons this way and is the pattern to follow.

`is_externally_authenticated` in [user/identity.py](user/identity.py) is the single decision site, and it takes the identity row *and* the absence of a usable password together. The second half was added during implementation and is a narrowing of what was planned here: an account linked to a provider by verified email (`OIDC_LINK_BY_VERIFIED_EMAIL`) keeps the password it already had, so refusing it a reset would remove a recovery path without closing anything — nothing new is bypassed by restoring a credential the account already uses. Only a provider-provisioned account is refused.

So: the reset endpoint skips such accounts while still answering `ok` (no change to enumeration behaviour) and records `auth.password_reset_refused_external`; change-password refuses them with a message naming the identity provider; `UserOut` carries `external_provider` and the profile page hides the form; and invite mail is never sent to them.

### Verifying it on a deployment with no shell — done

The managed instance this is for has no shell access, so "did the relay work" cannot be answered by a management command. The maintenance app's operation registry already carries superuser gating, an audited job row and captured output shown in its tab — so the celery-tier `mail.send_test` operation, backed by `send_test_email`, answers it from a browser and shows the SMTP error class when it fails.

It mails every active superuser rather than only the requester: the job row does carry `requested_by`, but `command_args` sees the validated argument schema and nothing else, so reaching the requester would mean either an argument naming a recipient — which is what the registry exists to prevent — or a second channel into the executor. The roster is a better answer anyway, since the requester is on it.

### What is deliberately left

- **Bounce and complaint webhooks.** The relay knows an address is dead and the platform does not, so an account whose address stopped working goes on being mailed and nothing records it.
- **A brand-name setting, and mail in more than one language.** All three classes hardcode "Epicurrents" and English. The invitation is the one a recipient reads before they have ever seen the platform, which is where a deployment's own name would matter most.

### Deliberately not in this entry

Bounce and complaint webhooks from the relay (a new signed, unauthenticated endpoint — its own decision), and the branding and language of the messages: all three classes hardcode "Epicurrents" in subject and body and are English-only, which is wrong for a deployment branded otherwise and serving Finnish speakers. One brand setting read by all three would close the first half; the second needs a decision about the audience before it needs code.
