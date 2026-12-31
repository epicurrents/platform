# Epicurrents Frontend

Vue 3 + TypeScript frontend scaffolded with Vite.

## Scripts

- `npm run dev` starts the Vite development server.
- `npm run build` runs type-checking then creates a production build.
- `npm run build:viewer` builds the platform-side base bundle ([vite.config.base.ts](vite.config.base.ts)) and the public viewer's platform-owned setup ([vite.config.publicsetup.ts](vite.config.publicsetup.ts)) into `viewer-dist/`; it needs the submodule's [packages](#the-viewers-packages) fetched and built first.
- `npm run build:edition` builds the viewer's full edition from the `viewer/` submodule into the top level of `viewer-dist/`. Only for developing the viewer from source — a deployment installs the edition from a pinned release instead, and `build:viewer` does not run it, so a frontend rebuild leaves that release in place. See [The viewer edition is pinned, not built](#the-viewer-edition-is-pinned-not-built).
- `npm run test` runs the vitest suite; `npm run test:watch` keeps it running.
- `npm run preview` serves the built app locally.
- `npm run link:projects` symlinks `node_modules` into each project frontend; `postinstall` runs it for you.

## The viewer edition is pinned, not built

`viewer-dist/` holds two different viewers plus a shim, and knowing which is which is the thing that saves an afternoon.

| What | Where | Written by | Loaded by |
|---|---|---|---|
| Builder edition | `viewer-dist/epicurrents-lib.umd.js` and the chunks beside it | [manage.py vendor_viewer](../epicurrents/management/commands/vendor_viewer.py), from a pinned release | the public viewer page |
| Per-project lib | `viewer-dist/<project>/epicurrents-lib.umd.cjs` | `npm run build:viewer` | the authenticated SPA |
| Public-setup shim | `viewer-dist/epicurrents-public-setup.js` | `npm run build:viewer` | the public viewer page |

The edition is fetched rather than built because building it means running the builder's `npm run setup`, which clones every workspace package from its own repository and builds them in dependency order. [frontend/viewer-pin.json](viewer-pin.json) names one archive per edition by release tag and SHA-256; the fetch verifies the checksum before unpacking and records what it installed, so a later edition removes exactly its own files and leaves the other two writers alone. Nothing in this directory may be cleared wholesale — an `rm -rf` or a vite `emptyOutDir` at the top level takes another writer's output with it, and the symptom is a 404 for one viewer while the other keeps working.

The pin names the full edition the builder's release publishes as `full-<x.y.z>.zip`; a new edition is pinned by its tag, the archive's name and the SHA-256 of the downloaded zip, after its release run has finished. With an empty pin nothing is fetched and the deploy host builds the edition from the checkout.

## The viewer's packages

The `viewer/` submodule holds build scripts and a lockfile. Its packages are repositories of their own, and [viewer-packages.txt](viewer-packages.txt) pins each to a commit. [scripts/fetch-viewer-packages.sh](../scripts/fetch-viewer-packages.sh) puts them in place; both bootstraps and `update.sh --from repo` run it. It moves only a package that is still where it put it, so a tree somebody develops in keeps its work.

The viewer's own `npm run setup` takes the head of every main branch instead, and the heads do not always build together.

The `frontend-build` service builds the packages in full when the pinned set differs from the one it built last. On the host, run `npm ci && npm run build:assets` inside `viewer/` after fetching them.

Bumping the submodule means pinning a set that builds with it. Check out that set (the `manifest.json` of a builder release names the commits it was made from), run the build, then `scripts/fetch-viewer-packages.sh --record`, and commit the file with the submodule. A test fails while the two disagree.

## What the SPA takes from the viewer

Nothing, for a base deployment. `npm run build` and `npm run test` need no `viewer/` checkout on disk: the core types come from the `@epicurrents/core` dev dependency, and the toast stack ([lib/toast.ts](src/lib/toast.ts), [ToastStack.vue](src/components/ToastStack.vue), [AppIcon.vue](src/components/AppIcon.vue)) is the platform's own. The viewer's interface package keeps a copy of the toast files for a standalone viewer with no host; the two are separate on purpose, because a re-export across that boundary is what would put the checkout back in the build.

`@epicurrents/core` is a dev dependency and pinned to an exact version, both deliberately. Dev, because every import of it is `import type` and its runtime closure is large; exact, because a published version does not currently identify a source state (see [ROADMAP.md](../ROADMAP.md)), so a range would let the types drift under the build without anything saying so.

API newer than the pinned release is declared in [core-global-augment.ts](src/types/core-global-augment.ts) until a release carries it, mirroring the core declaration. Today that is the export-target registry: `EpicurrentsApp`'s three registry methods and the `SignalExport*` types a target is built from. The mirrored types are interfaces where core's are type aliases, so pinning a release that declares them fails the build at each one to delete.

Two things still reach the checkout. An active project's frontend does: its `scoped-event-log` import is a single module, but a project that constructs annotations through a dynamic `#epicurrents/eeg-module` import pulls the core runtime into a lazily loaded chunk — the route [ROADMAP.md](../ROADMAP.md) plans to replace with the viewer's template methods. And the per-project viewer lib built by [vite.config.base.ts](vite.config.base.ts) bundles the interface from source. Both are why a deployment still needs the submodule even though the base SPA does not.

## Environment Variables

Copy `.env.example` to `.env` (or provide equivalent server-side env values).

- `VITE_API_BASE_URL`: Axios base URL used by `src/lib/http.ts`.
- `VITE_BACKEND_URL`: Controls API routing in the Vite dev server. Set to `mock` for the in-memory mock API (no backend needed), or to a URL like `http://localhost:8000` to proxy requests to a real Django server. Leave unset when the backend shares the same origin (e.g. behind a reverse proxy).
- `VITE_ENABLE_SINGLEFILE`: Enables `vite-plugin-singlefile` when set to `true`.

See [.env.example](.env.example) for defaults.

### What a build says about itself

`VITE_PROJECT` is baked in at build time, and afterwards nothing in the output names it — a bundle built for a project looks like any other. Every production build therefore writes `dist/build-info.json` naming the project it was compiled with, and [scripts/make-bootstrap-fixture.sh](../scripts/make-bootstrap-fixture.sh) reads it before assembling a package, refusing one whose UI belongs to a project the package does not carry. The stamp names no plugins, since every build carries them all; a stamp that does comes from a build that compiled its plugins in, and the packager refuses it as well.

That refusal is the whole reason the file exists, so treat it as part of the build rather than a convenience: a package assembled from an unstamped `dist/` is rejected too, because provenance that cannot be established is not provenance. The stamp ships inside the package, where it also answers "which project is this deployment's UI?" for anyone holding one.

## Mock dev server

The Vite dev server includes an in-memory mock API that covers all currently implemented endpoints. It lets you work on UI styling and interactions without running Django, Celery, PostgreSQL, or Redis.

**Enable:**
```
# frontend/.env
VITE_BACKEND_URL=mock
```
Then run `npm run dev` as normal. Log in with any credentials — the mock accepts everything and returns a fixed `mockuser` session.

**Seed data** (resets on every full page reload):
- 15 recordings — 12 ready EEG (resting-state, P300, ERP, N-back, SSVEP), 1 EMG, 1 ECoG, 1 pending EEG
- 2 collections: *Sleep Studies* (2 items, 1 share token), *Epilepsy Cases* (1 item)
- 2 datasets: *Public EEG Dataset* (2 items, 1 share token), *Research Cohort A* (1 item)
- 4 accounts and 2 groups for the administration surface, including one deactivated and unnamed account, and one group carrying access grants so a delete is refused
- 2 maintenance jobs (a finished audit check and a rolled-back update), five listed operations including a host-tier update and the test mail, four configurable settings (one whose running value lags the file, one the mock agent does not carry), and two uploaded update packages (`MOCK_PACKAGE_SHA256`, version 0.1.2 against an installed 0.1.1, and an `invalid` 0.1.4)

**Behaviour notes:**
- The pending recording flips to `ready` on its second status poll, exercising the upload-progress UI.
- Renaming a recording propagates immediately to any collection/dataset items that reference it.
- A dataset's items start unsorted, in name order, and the order actions of the dataset page arrange them (`POST /datasets/{id}/items/{itemId}/order`); the mock keeps no folders, so the dataset root is the one order, and the browser's default `order` sort follows it.
- `GET /annotations/api/v1/vocabularies` lists `hed`, and the HED-SCORE policy names the release of the viewer's own term index, read from the viewer checkout, so the finding picker opens rather than reporting a mismatch. Start the dev server with `MOCK_PLUGINS=hedscore` in its environment to see it, since the mock's `/api/v1/plugins` enables only what that names.
- Every dataset declares the same three subject fields (`MOCK_SUBJECT_FIELDS`), one a number field with an age seeded per member, a recording carries a subset of `MOCK_TAGS` picked by its hash until a tag write changes its set, tags created in the picker join the list, and every recording answers the same code summary and annotation sets, so the browser's columns and drawer sections all have something to show. Subject values and tags set in the drawer or by a batch are kept until the next reload. The browser filters and counts its facets in the mock; a dataset made release-gated answers as to a reader who does not manage it, with the displayed field only, and appears in the catalogue.
- `mockuser` is a superuser, which is what makes the staff- and superuser-gated surfaces (administration, viewer settings, annotation export) reachable at all in mock mode.
- All CRUD is fully in-memory — nothing is persisted between page reloads.
- A requested maintenance job walks through its states on a timer: a worker job finishes in a few seconds, a host update reaches the confirmation window and waits for verify or rollback, and so does a change of settings, which raises no lock, admits a worker job beside it and puts the file back on a rollback. Step-up confirmations accept the password `password`, and the code `123456` when the mock user has a second factor. While a mock update runs, the mock raises the lock the host would (`updating`, then `verifying` at the confirmation window, `rolling_back` during a rollback), answers the lock probe, and refuses requests with the 503 body and `Retry-After` the lock middleware sends. A database restore answers the erasure 409 (`MOCK_ERASURES_SINCE_SNAPSHOT`), a host request is claimed (`step: "check"`) before it runs, and an uploaded package stays `unverified` for a few seconds; the seed also holds an `invalid` one. A page load while a mock update or rollback runs, and for a minute after one ends, keeps the state and the session instead of resetting them, because the maintenance store reloads the page when the code changes and a real deployment keeps both across that reload. The mock has no mail backend, so every invitation answers `invitation_sent: false`. A package upload accepts any three files and reads the version and hash from the manifest part when it can parse one; nothing is verified.

**Project roles.** `MOCK_ROLE_PROVIDERS` at the top of [mocks.ts](mocks.ts) is what `GET /admin/roles` answers with. Its keys and values are deliberately fictional, since a real one sitting in a fixture is how a role the platform must not know quietly becomes load-bearing. Set it to `[]` to exercise the roleless deployment, where no role UI may render at all — that is the shape a dev stack with a project active never shows by eye, and the one most likely to be broken without anyone noticing.

The mock handler lives in [mocks.ts](mocks.ts) (project root, compiled by Vite at dev-server startup). The Vite plugin wiring is in [vite.config.ts](vite.config.ts).

## One document, one account

Stores, the viewer and running uploads keep what they loaded for as long as the document lives, so a document never serves two accounts. `documentStale` in [src/stores/auth.ts](src/stores/auth.ts) is set by a logout and by a sign-in as someone else, and `staleDocumentGuard` in [src/router/guard.ts](src/router/guard.ts) then makes the next navigation a page load. The same person signing in again after their session expired keeps the page and an open viewer. A store therefore needs no reset of its own, and code that signs a user out calls `authStore.logout()` and navigates through the router.

Tabs share the session cookie. `watchForSessionChange` in [src/lib/sessionWatch.ts](src/lib/sessionWatch.ts) reads `/me` when a tab is shown or focused, at most every 10 seconds with a skipped check made up at the end of the gap, and reloads the page if it names another account. A page that declines the reload, over unsaved work, stops writing: [src/lib/http.ts](src/lib/http.ts) refuses every request but a read. Until the check has answered, a write still goes out as whoever holds the session: the click that focuses a window can send one.

## App Wiring

- Router setup: [src/router/index.ts](src/router/index.ts)
- State setup (Pinia): [src/stores/index.ts](src/stores/index.ts)
- i18n setup: [src/i18n/index.ts](src/i18n/index.ts)
- HTTP client: [src/lib/http.ts](src/lib/http.ts)
- Timestamp formatting: [src/lib/datetime.ts](src/lib/datetime.ts) — `formatDate` for a date alone, `formatDateTime` where the time of day matters. Both return the raw string for input that will not parse, so a timestamp the platform cannot read stays visible instead of becoming "Invalid Date". Pair either with `<wa-relative-time>` when "how long ago" is the useful part.
- Vite plugins/config: [vite.config.ts](vite.config.ts)

## Project and Plugin Extensions

Project-specific frontend modules live at `projects/<name>/frontend/` and are
selected at build time via `VITE_PROJECT` (see [src/projects/active.ts](src/projects/active.ts)).
Exactly one project is active per build.

Plugin frontend modules live under `src/plugins/<name>/`. Every build carries each as its own chunk, and
[src/main.ts](src/main.ts) asks `/api/v1/plugins` which ones the backend's `EPICURRENTS_PLUGINS` enables, imports
those ([src/plugins/active.ts](src/plugins/active.ts)), adds their routes and only then mounts the app, so one build
serves every plugin set and enabling a plugin needs no rebuild. The last list the server gave is kept in the browser
for a start while it cannot be reached; after such a start the app keeps asking and offers a reload when the
server's list differs, and a plugin whose chunk failed to load is named in a toast. `plugin` and `isPluginEnabled`
are empty until that load, so read them in a component's setup or later, never at the top level of a module. Zero or more plugins may be enabled alongside the active project; their
contributions are merged by `mergePlugins` in [src/plugins/base.ts](src/plugins/base.ts), in the server's order.
Plugins use the same contract as projects, re-exported from [src/plugins/types.ts](src/plugins/types.ts). DICOM is
a plugin, and so is HED-SCORE, which contributes no routes, only the policy provider the viewer's finding picker calls
([plugins/hedscore/README.md](../plugins/hedscore/README.md#frontend)). A plugin with no frontend half (`acc`, `emg`,
`seeg`) has no chunk, and base UI that depends on it asks `isPluginEnabled` in [src/plugins/enabled.ts](src/plugins/enabled.ts),
which is how the upload form decides whether to offer `acc`, `emg` and `seeg`.

The `extraSetup` of every plugin and of the project are merged by `mergeSetup` in the same file, which
recurses into plain objects, so a plugin and the project can each configure `modules.eeg` without one
dropping the other's keys; on a conflicting value the project wins, then the later plugin.

The plugin contract in `src/projects/types.ts` supports:

- `routes`: additional Vue Router records injected at startup.
- `navLinks`: additional top-navigation links injected into `App.vue`.
- `publicPage`: a component and a label for the deployment's public page at `/about`, which anyone can read without an account: who runs the deployment, who processes what, whom to contact. The platform owns the address, the frame ([src/views/PublicPageView.vue](src/views/PublicPageView.vue)) and the links that lead there, from the sign-in page, the user agreement and the user menu; the project owns what the page says. A project route without `requiresAuth` is public too, but nothing links to it for a visitor who is signed out, which is what this field adds. The component must not need a session or call the API. Without the field there is no route and no link ([src/router/publicPage.ts](src/router/publicPage.ts)).
- `icons`: additional icon name → raw SVG entries for project-only views/nav.
- `iconLibraries`: optional named icon libraries for variant icons (for
    example regular + solid with the same `name`).

For nav highlighting, routes should set `meta.navSection`, and each nav link
should set the matching `section` key. `App.vue` marks a link as active when
`route.meta.navSection === link.section`.

A project's frontend lives at `projects/<name>/frontend/`, outside this
directory, because the project is its own repository checked out alongside the
platform. `src/projects/` keeps only what the platform owns: the plugin type,
the base no-op plugin, the event bus, and
[active.ts](src/projects/active.ts), which resolves the one active project
through the `#project` alias.

Example, for a project supplying a session list:

- `projects/<name>/frontend/index.ts` adds `/sessions` to `routes`.
- `projects/<name>/frontend/index.ts` adds a `Sessions` entry to `navLinks`.
- `projects/<name>/frontend/SessionsView.vue` provides the route component.
- `projects/<name>/frontend/icons.ts` registers project-only icons (merged at startup).

Base and project icon registries are merged in `src/main.ts`. If a project icon
name already exists in `src/icons.ts`, the base icon wins and the project
entry is ignored to prevent accidental overrides.

A project's specs are collected by `npm run test` from the same directory, and a project declares in its `frontend/package.json` which of them import viewer build output — `"epicurrents": { "viewerDependentTests": [...] }`, read by [project-specs.ts](project-specs.ts). Those files cannot be loaded until the viewer submodule is built, and the runner has to know which they are before it collects them. The declaration lives with the project because the platform does not track one.

When multiple variants of the same icon are needed, keep the default registry
for one variant and register others under `iconLibraries` (project plugin).
Then choose variants in templates with the `library` attribute:

```vue
<wa-icon name="users"></wa-icon>
<wa-icon library="fa-solid" name="users"></wa-icon>
```

This is backwards-compatible: existing icons that omit `library` continue to
resolve through the default icon library.

## Opening a dataset in the viewer

[ViewerView.vue](src/views/ViewerView.vue) lists every item of the datasets it opens before loading any of them. Each item is listed with `listStudy` as a resource of its module that has read nothing, from the importer and URL [datasetStudies.ts](src/viewer/datasetStudies.ts) describes it by, and opening it loads it in place, on the same object. A loaded recording holds a reader, and with shared memory a worker, for as long as the tab lives, so loading every item up front is what crashed the tab at a few hundred recordings.

A dataset's recordings are listed from the dataset browser's rows, `listMatchingRecordings` in [src/api/library.ts](src/api/library.ts), which pages `GET /datasets/{id}/browse/` 200 rows at a time and reads every page after the first together, so a dataset costs a handful of requests whatever its size, where one request per member keeps a thousand-recording dataset behind the spinner for most of ten seconds; only a media member is read for its detail, with the share token the dataset was opened with, and one whose detail cannot be read is left out with a warning toast. A member the browser does not list to the caller, one they cannot read, is left out rather than failing the whole dataset, and a recording is listed under the grantee-visible `display_name` the browser shows every reader, its author included. The items keep the order of the dataset's item listing, which is the dataset page's read top to bottom: the root's items first and then each folder, and in each the items a manager arranged ahead of the rest by name ([library/README.md → Manual order](../library/README.md#manual-order)). The first item the viewer opens is therefore the first row of that page, and a project's session that opens a dataset through `resolveSessionDatasets` follows the same order. A recording's detail, which carries its interruption table, is read when the recording loads, in the listing's `onLoad` hook, which runs beside the read of the file and which the recording's setup waits for, since the setup hands the table to the reader before anything is read; a `?files=` link reads its recordings' details up front instead. The [kept variants](../recordings/README.md#jobs-and-versions) of the version the recording opens in are read then too, in the listing's `resolveOptions`, which the read of the file waits for because the importer takes them as the `channelVariants` option; a recording whose variants cannot be read opens with each kept channel under the name it is stored by, and so does every recording on a viewer edition older than `resolveOptions`. A recording that has finished processing is listed with its duration and channel count from the metadata the platform recorded at ingest, so listing it costs no fetch. The viewer only displays those values; opening the recording still reads its header. Three kinds of item are loaded up front instead, as many as the viewer's `app.eagerStudyLoadLimit` allows (default 50, the rest listed):

- every member of a dataset flagged `preload_members` ([library/README.md](../library/README.md)), or one a project's `resolveSessionDatasets` returns with `preload`, which holds for that session link only;
- every item of a `?files=` or `?media=` link, which names a selection the user made;
- a member the platform holds no metadata for, a media file or a recording still processing, which would otherwise be listed by name alone.

An attachment listed under a recording is never loaded up front, whichever of the three its recording falls under: it loads when it is opened. Loading attachments eagerly would read a document per recording before the first recording opens, and in a preloading dataset would take the eager slots of the recordings behind them. `loadsUpFront` in [datasetStudies.ts](src/viewer/datasetStudies.ts) is the decision.

The listing needs a viewer edition that has `listStudy`. On an older one, when none of the items can be listed, or when opening fails unexpectedly, the view shows an error in place of the viewer rather than staying on its status.

While the viewer lists a set of more than one item and loads the ones it loads up front, a status over the viewer says which it is doing ("Opening 1032 items…", "Loading 3 of 50 items…") and goes once the first item opens. Listing a thousand items still holds the main thread for most of a second while the navigator renders them.

Two more kinds of item join a bundle. What is attached to its recordings comes from one request per 100 recordings to the recordings attachments listing, `listRecordingAttachments` in [src/api/recordings.ts](src/api/recordings.ts); the hashes travel in the query, and 100 of them keep the request line under the 4094 bytes a production gunicorn accepts. The pages settle individually: a page that fails leaves its recordings to open without their attachments, behind a warning toast. Each attachment is listed under its recording, as one of its child resources rather than a dataset member: media through the media importers, and a plugin's type through its source's `describeAttachment`. Attached video is not listed, since it plays on its recording's timeline: `mergeAttachments` in [datasetStudies.ts](src/viewer/datasetStudies.ts) hands the listing's video rows to their recording, whose load hook sets them on the resource with no request of its own, so a share-token reader gets them too, at an address carrying the token. Only a recording the listing did not cover asks the session-authenticated media listing instead. Anything the bundle already holds as an item of its own is left out as well, a media member or a plugin's item such as a study that is both attached and a dataset member. And a plugin lists items of its own type through `viewerItems` sources on its `ViewerPlugin` ([src/projects/types.ts](src/projects/types.ts)): `params` and `fromQuery` for the viewer URL parameters that name its items (the dicom plugin's `?dicom=`), `describeAttachment` for an attachment of its type, and `describeDatasetItem` for a dataset member of its type. Each answers the `StudyDescription` the viewer lists the item by, so [ViewerView.vue](src/views/ViewerView.vue) learns no plugin's types.

Opening an attachment opens its recording behind it, so a radiology study's way back goes through the recording, and returning to the recording is instant. The memory cost of the recording set up behind its attachment is accepted, since an attachment is viewed in its recording's context.

A recording's annotation sets, the raters' readings imported onto it ([library/README.md](../library/README.md#annotation-sets)), are read as it loads, one request per recording, by `loadAnnotationSets` in [annotationSets.ts](src/viewer/annotationSets.ts). Nothing waits for them: they appear on the open recording when they arrive, and the viewer lists them under *Display → Annotations*. A failed read opens the recording without its sets behind a warning toast, and a viewer edition that takes no sets is asked for nothing.

The viewer's disclaimer is marked accepted for a signed-in session and shown to a guest reading through a share token.

A project's `onStudiesReady` receives only the studies loaded up front, never an attachment, so a workflow that needs every member loaded flags its dataset rather than loading the rest itself. Every project gets this same rule: whether everything loads depends on the dataset, never on which project is active. Edu flags its session datasets when a session is created.

A `?dataset=` link can also carry a dataset browser query, its filters (`modality`, `subject.<key>`, `subject.<key>.min` and `.max`, `tag`) and its `sort`, named as `GET /datasets/{id}/browse/` names them. The viewer then opens only the recordings the browser lists under that query, in its order, by paging the browse endpoint with the same parameters; media are left out, as the browser lists recordings only. The browser's "Open matching in viewer" button builds this link, so its length grows with the filters chosen and not with the recordings they match. The navigator keeps the order the recordings were added in, which is the browser's.

The listing API comes from the viewer edition built from source. The `@epicurrents/core` dev dependency the SPA takes its types from predates it, so `ListingStudyApp` and `ListedResource` in [datasetStudies.ts](src/viewer/datasetStudies.ts) declare the part the SPA calls until that dependency moves to a release carrying it.

## Leaving the viewer

Leaving the page ends the review session: what is open in the viewer closes, the position the user navigated to is lost, and any annotation edits go with it. None of it is recoverable — a recording opened from the platform can be reloaded, but relocating it and navigating back is the expensive part, and a file the user opened from their own disk cannot be reopened without them picking it again. So the viewer asks whenever anything is open, not only when annotations have been edited, and a viewer tab with a recording in it prompts on the way out by design. With nothing open, leaving is unremarkable and nothing is asked.

Two guards cover the two kinds of exit, and they are separate because neither sees the other's.

The viewer itself installs a `beforeunload` handler for the document-level exits — closing the tab, reloading, navigating away — and asks its own `unloadNeedsConfirmation`. [ViewerView.vue](src/views/ViewerView.vue) covers in-app navigation, the Back button included, with `onBeforeRouteLeave` and a dialog, because a route change never unloads the document and so never reaches the viewer's handler.

**A programmatic reload has to waive the guard**, by calling `allowUnload()` on the viewer application immediately before navigating. [reloadPage](src/stores/maintenance.ts) does it for the platform update reload, and [main.ts](src/main.ts) for the reload onto a new app version once its Reload is clicked in that tab: without the waiver an update prompts the user about itself, and a cancelled reload leaves the SPA running code the server has already replaced. The method is optional on the type, since a vendored viewer edition may predate it, so the call is `?.allowUnload?.()`.

The other caller is `ViewerView` itself. The viewer allows one application per document and the container div is destroyed when the view unmounts, so a remount — a route change away and back — cannot re-attach the existing application and reloads the document instead. That reload is programmatic, hence the same waiver.

## Light theme on viewer routes

The viewer has a light theme only, so a route that mounts it sets `meta.lightOnly: true` and the interface around it — navigation bar, drawers, dialogs, the project toggle tab — stays light while the route is active. A dark interface against the light signal display is a hard contrast with nothing to gain. `syncRouteTheme` in [src/router/theme.ts](src/router/theme.ts) reads the flag from every matched record after each navigation, so a parent route covers its children, and sets `lightOnly` on the theme store, which applies `wa-light` regardless of the stored choice. The choice itself is untouched: the theme picker shows disabled on such a route, and the user's mode applies again on the next route without the flag.

Core sets the flag on `/viewer`, which is also where a project's `viewerPanel` renders, so an overlay panel needs nothing of its own. A project route that mounts the viewer itself sets it on its route record.

## Viewer export targets

The viewer's file menu offers "Send recording to" entries for a recording opened from a local file, one per export target the host registers with `registerSignalExportTarget`; a recording loaded from a URL is offered none, which core enforces. The viewer knows no platform endpoint, so each target's `submit` is platform code. [lib/exportTargets.ts](src/lib/exportTargets.ts) holds the templates:

- `createUploadTarget` sends the de-identified container (the EDF with its sidecar embedded as a footer, so its event codes arrive) to the person's own recordings. [ViewerView.vue](src/views/ViewerView.vue) registers it as `platform/upload` for a signed-in session without a share token. Its optional `onUploaded` callback receives the platform's answer to an accepted upload before the outcome is reported, which is how a project learns the new recording's hash, the stem of its `stored_name`.
- `createSubmissionTarget(pool, options)` turns the published ingest profile of a pool from `GET /recordings/api/v1/submissions/pools` into the export dialog's constraints, asks for a plain de-identified EDF and its de-identified sidecar, declares the file's SHA-256 in the sidecar as `recording_sha256`, and posts both to the pool, where the server records the file on the contributor's ledger without the client naming one. It returns null for a profile whose digital range is not the encoder's −32768 to 32767, which no export can meet. `options` carries what a project fine-tunes: the label, constraints replacing the profile's key by key, and `extendSidecar` for the sidecar keys a profile requires. A profile with an embargo requires `attestation`, which the template never adds itself: the project asks the person to confirm the embargo and adds the profile's published `attestation` value as it stands, and a sidecar without it is refused before anything is sent. The export is dithered, so re-encoding a copy of the original never reproduces the submitted bytes. An accepted submission therefore returns a receipt, built by `submissionReceipt`, which names the file by the SHA-256 of the bytes sent: withdrawal from a pool is keyed on that hash and nothing else, and only the contributor holds it. The viewer shows the receipt in a dialog that offers the download and a copy, and stays open until it is closed.

Which pools become targets is the project's configuration, not the SPA's: a project calls the template from its `onAppReady`, so a profile can change without a platform release. The profile's forbidden sidecar keys become the constraint's `forbiddenMetadataKeys`, which the export dialog passes to the exporter to remove at any depth, since the gate refuses a sidecar carrying one even where the de-identification only blanks it (`subject`, `text`).

A target may carry a `toggle`, which the export dialog shows as a switch: the target's own constraints, options, sidecar and `submit` apply while it is on, and the toggle's `off` mode while it is off. It is how one menu entry offers two exports that need different files, since the switch is set before anything is encoded. Core declares it, and [src/types/core-global-augment.ts](src/types/core-global-augment.ts) mirrors it until the pinned core release does. A viewer that predates it ignores the switch and exports in the target's own mode.

A target reports its outcome as a message rather than throwing, and the gate's 422 is an outcome, not an error. The per-project viewer lib registers the EDF exporter the targets encode with, in [src/viewer/base.ts](src/viewer/base.ts).

## Routes

| Path | View | Description |
|---|---|---|
| `/` | `HomeView` | Recording list with upload, rename, delete (delete on one's own recordings, or for a superuser) |
| `/library` | `LibraryView` | Top-level collections list |
| `/library/collections/:id` | `CollectionView` | Collection detail — items, access rights |
| `/datasets` | `DatasetsView` | Dataset list |
| `/catalogue` | `CatalogueView` | The release-gated datasets the caller can read that have released recordings, each linking to its dataset page, and the public listing when the deployment serves one, each linking to its read-only browser through the listed token |
| `/datasets/:id` | `DatasetView` | Dataset detail — items under two tabs, the folder tree (the whole membership, read a page at a time) and the [dataset browser](#reusable-components-srccomponents), then access rights, and the submission pool section (author, superuser); on a release-gated dataset, the curator review on each recording row (approval count, approve or withdraw, veto with a reason from a closed list) for whoever the review endpoint answers, which includes write grantees. A plain reader is refused the access listing (`listDatasetAccessIfManager` answers null) and gets the items without the access section and without the edit, share, trash, add and remove controls, or "Edit" and "Attach media" on a recording row. A row's remove, move and order controls need the row's `id`, which the server gives the dataset's managers only. The order controls ("Move up", "Move down", "Move to top", "Move to bottom", "Remove from order" on an arranged row; "Add to order" and "Move to top" on an unsorted one) are offered to the author and superusers, as the folder controls are, with the moves that would change nothing at an edge disabled, and an arranged row shows its number in the folder's order; the answer to an action is put back into the list in place through [datasetItemOrder.ts](src/lib/datasetItemOrder.ts), and the listing is read again where the two disagree. A member of a type a plugin registers is listed with the same controls and, when its `platform_pass` is `none`, the "Stored as uploaded" tag |
| `/datasets/:id/browse` | `DatasetBrowseView` | A dataset's recordings in the read-only browser, under its name, description and licence; the browser's own button opens what it matches in the viewer. Opened with `?token=` it needs no account and reads the dataset with that share token; it is the page a copied browse link and the public listing open |
| `/public-datasets` | `PublicDatasetsView` | The deployment's [public listing](../library/README.md#public-listing), needing no account: each listed dataset with its published sources, a browse link and a viewer link through its token. Shows the listing as unavailable when the deployment does not serve it |
| `/upload` | `UploadView` | Recording upload |
| `/about` | `PublicPageView` | The project's public page, when it supplies one (`publicPage` on its plugin); public |
| `/viewer` | `ViewerView` | Embedded signal viewer; [held light](#light-theme-on-viewer-routes) |
| `/annotations/export` | `AnnotationExportView` | Annotation export (staff) |
| `/settings/viewer` | `ViewerConfigView` | Viewer settings (staff) |
| `/admin/accounts` | `AdminAccountsView` | Account roster — search, paging, create (staff) |
| `/admin/accounts/:id` | `AdminAccountView` | Account detail — fields, groups, password, second factor (staff) |
| `/admin/groups` | `AdminGroupsView` | Group roster — member and grant counts, create, delete (staff) |
| `/admin/groups/:id` | `AdminGroupView` | Group detail — rename, roles, member roll (staff) |
| `/admin/maintenance` | `AdminMaintenanceView` | Maintenance — deployment state, registered operations, configurable settings, uploaded update packages, job history (staff; hidden unless the deployment enables the feature) |
| `/admin/maintenance/:id` | `AdminMaintenanceJobView` | Maintenance job — timeline, log, confirm / roll back / cancel (staff) |
| `/profile` | `ProfileView` | User profile / password change |
| `/login` | `LoginView` | Login form |
| `/agreement` | `AgreementView` | The deployment's [user agreement](#the-user-agreement), read by anyone and accepted by an account before it can use anything else |
| `/reset-password` | `ResetPasswordView` | Password reset confirmation |

### Administration

The `/admin/` routes are the client for the account and group API at `/api/v1/user/admin/` and, for the two maintenance routes, the maintenance API at `/api/v1/maintenance/`. They are reached from the user menu in the nav bar, not from the main nav, and every one gates on `requiresStaff`.

Staff read, superuser writes — the same tier the API enforces. A staff account that is not a superuser sees the rosters and every detail page with the controls absent, gated in each component on `authStore.isSuperuser`. No page makes or unmakes a superuser, and another superuser's address, Active switch, password and invitation are disabled or absent, since the API refuses them ([user/README.md → Superusers are managed from a shell](../user/README.md#superusers-are-managed-from-a-shell)). The route guard also honours `requiresSuperuser`, mirroring the nav-link flag of the same name, so a route marked that way is refused as a URL and not only hidden as a link; none of the administration routes needs it, since staff may read all of them. Refusals are surfaced as the server reports them rather than pre-checked client-side: the last-active-superuser guard, the grant count blocking a group deletion, the password validators' messages and the duplicate-name conflicts are each decided against server state the client sees stale or not at all.

There is no account deletion control anywhere in the surface. [`erase_user`](../user/README.md#account-erasure-gdpr-art-17) is the sanctioned path because it also unlinks owned recording and media files, which FK cascade never does; the account page points at the command instead of offering a control.

**Membership is written from the account page only.** A deployment has far more users than groups, so assigning groups to a user is a short list of checkboxes while assigning users to a group is an unbounded one. The group page shows its members as a read-only roll linking back to each account. It is also the safer direction. Both membership endpoints take a whole-membership replacement, so a picker built from the capped account roster would drop every member past the cap — people the operator never saw listed — where the group list on an account page is never paged and cannot. [src/api/admin.ts](src/api/admin.ts) wraps only the account-side write for that reason.

**Step-up confirmation.** The account API asks for the caller's own credentials (`password`, `totp_code`) before a change that leaves them holding a way in: a staff tier, a new address or an activation on `PATCH /admin/accounts/{id}`, a group added from either side, a role set to a value on a group, every account creation (sent there as `current_password`, since `password` is the new account's), every operator-set password and second-factor clear, and an address change on the caller's own profile. [src/lib/stepUp.ts](src/lib/stepUp.ts) mirrors each trigger, comparing against the values the page loaded, and `withStepUp` in [src/composables/useStepUpPrompt.ts](src/composables/useStepUpPrompt.ts) opens the one shared prompt ([src/components/StepUpDialog.vue](src/components/StepUpDialog.vue), mounted in `App.vue`) only when the rule says the request needs it, so a rename stays one click. When the rule and the server disagree, a 400 "Confirmation failed." to an unconfirmed request opens the prompt instead of failing. The group form sends only the roles that changed: the server asks whenever the payload carries a role value, changed or not, and the changed set is a subset of the rendered keys, so it cannot pad the map. Set-password and clear-second-factor always ask, inside their own dialogs, and are not offered on the caller's own account, which the server refuses. `authStore.stepUp` derives what the caller confirms with from `external_provider` and `is_2fa_enabled`.

**A dedicated group shows its owner instead of its roles.** `GroupDetail.dedicated_to` names the feature that owns a group ([user/README.md → Dedicated groups](../user/README.md#dedicated-groups)); `AdminGroupView` then shows a banner, a submission pool's with a link to its dataset, and renders no role selector, so its save sends no role map. `AdminGroupsView` badges a pool group and offers no delete action on a dedicated one. Membership is managed as for any group.

**An affiliation is the one dedicated group the operator makes.** The new-group dialog creates one ([user/README.md → Affiliations](../user/README.md#affiliations)); the roster badges it and offers its delete, the group page explains it in place of the owner banner, and the account page marks it in the group list. The profile page lists the caller's own affiliations from `AuthUser.affiliations`.

Two shapes to know before changing these views. `GET /admin/accounts` returns a bare list with no total, so paging can show "there is more" but not "N of M" — a full page is the entire signal. And there is no single-group read endpoint, so `AdminGroupView` resolves its group out of the group roster, and reads the account roster to name its members; the server caps that at 500, and the view says how many of the group's `member_count` it could show when the two disagree.

### Maintenance

The Maintenance segment of the administration tabs is the client for the [maintenance app](../maintenance/README.md): the deployment's state (installed version, host agent, lock), the operations the server registers, and the job history. It renders only where the deployment has `REMOTE_MAINTENANCE_ENABLED` on; `useMaintenanceStore().probeFeature()` asks `/api/v1/maintenance/status` once and reads a 404 as "off" — the tab is hidden, not broken. An operation's form is built from the argument schema the server publishes for it (`args_schema`: booleans become switches, integers number inputs, strings inputs with the schema's pattern), so a project's registered operation gets a form with no frontend change; the two arguments the form knows by name are `package_sha256`, a choice among the applicable uploaded packages (without the ones the server marks `needs_other_superuser`, which the caller uploaded and another superuser applies; their Apply button is disabled and the row says why), and `snapshot`, a choice among the snapshots the agent's heartbeat lists, which the tab also shows as a section of its own with a "take a snapshot" action and a "roll back to this" action per row. The job page's rollback dialog words its warning by `migrations_applied`: an update that applied no migration is rolled back with the database kept. The step-up inputs in every confirming dialog come from [src/components/StepUpFields.vue](src/components/StepUpFields.vue), which renders what the status's `step_up.method` says the caller has: the password, the second-factor code, or the code alone for an externally authenticated account. A restore of the database — rolling an update back, or the roll-back operation with `restore_database` on — answers 409 `erasures_since_snapshot` while accounts were erased after the snapshot; the dialog then shows the count through [src/components/ErasureAcknowledgement.vue](src/components/ErasureAcknowledgement.vue) and resends with `acknowledge_erasures` once it is ticked. "Mark as failed" on the job page abandons a job in flight whose executor is gone, which the server allows for a worker job at any time and for a host job only while the agent is not reporting. A host request the agent has claimed publishes `step: "check"` while still `requested`, and loses its Cancel button then. Each confirmation dialog runs through `useDialog`, which closes it on success, ignores a second submit and refuses Escape while the request is out. Job reasons and package states are labelled in [src/lib/maintenanceLabels.ts](src/lib/maintenanceLabels.ts); an `unverified` or `invalid` package has no Apply button.

The Configuration section ([src/components/MaintenanceConfiguration.vue](src/components/MaintenanceConfiguration.vue)) is the client of `GET` and `POST /api/v1/maintenance/configuration`. It lists every setting the server registers, by the server's groups, with what the host agent reports of the configuration file; a secret shows as set or not set. A setting's description opens from its info button, and is the comment above the key in `.env.example` as the API serves it. Labels, group names and descriptions go through `t()` with the English text as the key (`serverText`), so a project's settings render with no frontend change and a translation is an ordinary entry under the `MaintenanceConfiguration` scope; a text holding message syntax is shown as it came. A superuser opens the form with "Change settings". The form logic lives in [src/lib/maintenanceConfiguration.ts](src/lib/maintenanceConfiguration.ts): the request carries only what differs from the file, an emptied input clears a setting, a secret's input starts empty and leaves the secret alone unless a value is typed or its removal is ticked, and a setting the agent would refuse (not on its list yet, or twice in the file) gets no input. The checks beside an input are the ones a typist trips over (the characters no value may hold, an integer's range, the entries a host list must keep); the server and the agent decide. The review dialog lists the change without any secret value and asks for the step-up, and the accepted `platform.configure` job opens on the job page, which words its window, confirmation and rollback as a change of settings: its rollback restores the file, loses nothing and asks for no acknowledgement, and is offered only until the change is confirmed. `platform.configure` is left out of the operation list, since the schema form has no input for values. One job runs at a time except that a worker operation may be requested while a configuration change awaits confirmation. Login and mail settings are not configurable from the tab; they are set from a shell ([maintenance/README.md → Configurable settings](../maintenance/README.md#configurable-settings)), and the test mail is an ordinary operation in the list. Regression coverage in [src/lib/maintenanceConfiguration.test.ts](src/lib/maintenanceConfiguration.test.ts).

The lock is the other half. [src/lib/http.ts](src/lib/http.ts) carries a response interceptor that records a `503 {"detail": "maintenance", …}` in [src/lib/maintenanceLock.ts](src/lib/maintenanceLock.ts), a module below both the wrapper and the stores so neither imports the other; the maintenance store watches it and owns what follows: the banner in [src/App.vue](src/App.vue), one toast per phase change, the callout and disabled submit on the login page while the phase is `updating` or `rolling_back`, and a reload of the document when the platform comes back on new code — leaving `updating` or `rolling_back` for `verifying` or for no lock, since after either the server runs a release this bundle is not. A confirmed update's window closing is announced, not reloaded, and so is the step from `verifying` to `rolling_back`. Everyone but a superuser is refused during the window, so a page that was refused something is told to save again or reload; reloading it unasked could discard work. The store also learns of the lock from a status read, which is how a superuser hears of it: their reads pass during every phase and they receive no 503 while an update awaits confirmation.

**Only the public lock probe decides the lock has lifted.** `GET /api/v1/maintenance/lock` answers 200 to anyone, in every phase and with the feature off, with `locked` and the phase. The store asks it once at start-up (so a page opened during maintenance shows the banner before anything is refused) and then every ten seconds while the platform is suspended, every thirty while an update awaits confirmation, or after a refusal's `Retry-After` bounded to a minute, and not while the tab is hidden. Never use another request as the release signal: a superuser's `GET /me` passes during a lock, so reading its 200 as "back" reloads the page in a loop. The phase toast is persistent and is dismissed when the phase changes or the lock lifts. Regression coverage in [src/stores/maintenance.test.ts](src/stores/maintenance.test.ts).

A failed host job shows the agent's failure report above its log, under "Why it failed": each failed step with its last lines of output. The job page polls through `usePolling`, backing off from three to ten seconds while nothing changes, and counts the confirmation window down against the server's clock (`server_now` from the status) rather than the browser's. It keeps polling after a confirmation or rollback was requested until the agent acts on it, and after a failed first load, which a restart answers with errors for a while. Both the tab and the job page poll `GET /api/v1/maintenance/changes`, which is not audited, and read the job, its log, the status or the packages only when its token moves, so a page left open adds nothing to the audit trail while nothing happens; the job page passes its job, so the token also moves as a superuser's log grows. The token moves when the agent goes stale, and a read of a host job in flight reads the status as well ([needsAgentStatus](src/lib/maintenanceJobs.ts)), since "Mark as failed" is offered once the agent has stopped reporting, which changes nothing on the job. A tab that was hidden through an update saw no lock phase and is not reloaded by the store; the app's own check for a new build ([src/lib/appUpdate.ts](src/lib/appUpdate.ts)), hourly and whenever a hidden tab is shown, brings up the reload prompt there.

### The user agreement

Once a deployment publishes a user agreement, an account whose `agreement_required` is true reaches nothing else. The guard sends it to `/agreement` from every route with `requiresAuth`, before the staff and superuser checks, with `?redirect=` naming where it was going, and the nav bar stays hidden until it accepts. A version published during a session is noticed by a request instead: the API answers `403 {"code": "agreement_required"}`, [src/lib/agreementGate.ts](src/lib/agreementGate.ts) reports it from the HTTP wrapper, and `App.vue` refreshes the account and moves to the page. The route itself needs no session, so the redirect cannot loop and the agreement can be read before signing in. The text is the deployment's Markdown, rendered with raw HTML disabled. The mechanism and the publishing command are in [user/README.md → User agreement](../user/README.md#user-agreement).

### Password reset and invitation links

Reset and invitation mails link to `/reset-password#uid=<b64>&token=<token>`, with `&welcome=1` for an invitation. The credential is in the fragment so it never reaches the server's access log or a `Referer`; [src/lib/resetLink.ts](src/lib/resetLink.ts) reads it while the view is set up and replaces the history entry without the fragment before the first render, keeping the values in memory only, and the view posts them to `/api/v1/user/reset-password/confirm`. The query-string form is not read. The route needs no authentication, so the guard passes the navigation through with the fragment intact.

### Project roles

Roles belong to groups; accounts inherit them through membership. The platform knows the role *mechanism* — a registry, an endpoint listing what is registered, a selector on the group form, badges on the account page — and must never know any role's *meaning*. No role key, value or label appears anywhere in the frontend, fixtures included.

The consequence worth stating plainly: **roles need no project-supplied frontend code and must not grow an extension point.** No entry in [src/projects/types.ts](src/projects/types.ts), no project component, no registration call. `GET /admin/roles` is the sole authority for which selectors render and what goes in them, read at runtime, so a deployment running an unknown project gets working role management with no frontend change. Wanting a project hook here means something has gone wrong.

The trap is the write. `GroupDetailOut.roles` carries an entry for **every** registered key including the nulls, and `PATCH /admin/groups/{id}` reads an explicit `null` as "clear this role" while leaving an absent key untouched. Seeding a reactive form object from the group payload and submitting it back wholesale — the natural Vue idiom — therefore sends a padded map that clears every role the form did not render. It is harmless only while `/admin/roles` and the group payload agree, and stops being harmless exactly when the roles call fails or returns stale data. Build the payload with `rolesPayload(renderedKeys, values)` from [src/api/admin.ts](src/api/admin.ts), which carries the rendered keys and nothing else and maps the blank option to `null` — an empty string is not among a provider's declared choices and the server rejects it with a 400. Regression coverage in [src/api/admin.test.ts](src/api/admin.test.ts), which asserts on the request body rather than the resulting state, since a state assertion passes in the configuration where the bug is dormant.

**Which selectors render is the provider's `group_kind` against the group's `dedicated_to.kind`.** `rolesForGroup` in [src/api/admin.ts](src/api/admin.ts) is the single filter: unscoped roles on an ordinary group, those scoped to affiliations on an affiliation, none on a group another feature owns. The group page seeds and sends only those keys, so the payload stays bounded by what was rendered.

A rejected role value aborts the rename with it — the server writes both in one transaction — so `AdminGroupView` saves name and roles together and reports one outcome. Reporting the rename as saved and the role as failed would be untrue.

## API Modules (`src/api/`)

| File | Backend prefix | Covers |
|---|---|---|
| `recordings.ts` | `/recordings/api/v1/` | List, upload, status, patch (rename/modality), delete |
| `library.ts` | `/api/v1/library/` | Collections, datasets, their items and access rights; the dataset browser's page with its filters, the tags of many recordings, a member's subject values, and the catalogue; tags, their name search and creation, tagging one object by hash, and tagging the members a browser query matches with the same filters the page sends. `listAllCollections`, `listAllCollectionItems`, `listAllDatasets` and `listAllDatasetItems` read a listing to its end, and every view, picker and dialog that shows or acts on a whole collection or dataset uses them: the server serves at most 200 rows a page, and a caller reading one page leaves the rest out with nothing to show it |
| `annotations.ts` | `/annotations/api/v1/` | The code summary of a recording, its annotation sets, and the registered vocabularies |
| `user.ts` | `/api/v1/user/` | Login, logout, me, password change |
| `admin.ts` | `/api/v1/user/admin/` | Account and group administration; `rolesPayload` builds the partial role map, `rolesForGroup` picks the roles a group takes |
| `notifications.ts` | `/api/v1/notifications/` | VAPID key, push subscription |
| `maintenance.ts` | `/api/v1/maintenance/` | Lock probe, status, operation registry, jobs (request, cancel, verify, rollback, abandon), packages, the configurable settings and the request that changes them; `isFeatureDisabled` reads the gate's 404, `erasureConflict` the 409 that asks for erasures to be acknowledged |

## Composables (`src/composables/`)

| File | Description |
|---|---|
| `usePolling.ts` | Repeats an async read on a backing-off timer while the component is mounted: the delay grows on every failure or unchanged read and resets when the read reports a change; a failure's `Retry-After` is honoured, bounded. Reads never overlap, so a `refresh` cannot land out of order with a scheduled read, and a read due while the tab is hidden waits until it is shown. After the component is unmounted `start` does nothing, so a page that starts its poll when a load answers cannot leave one running. `start`, `stop`, `refresh`. |
| `useDialog.ts` | The open / busy / error state of one confirmation dialog: `run` closes it on success and ignores a second submit while the first is out, and `onHide` (the `@wa-hide.self` handler) refuses Escape and the overlay while busy. |
| `useStepUpPrompt.ts` | The shared step-up prompt. `withStepUp(required, prompt, submit)` sends at once when no confirmation is needed and otherwise opens the prompt, which keeps a refusal on screen for another try. |
| `useFileTree.ts` | Normalises all four file/folder input methods (multi-file `<input>`, `webkitdirectory`, drag-and-drop files, drag-and-drop folders) into a unified `UploadTree` structure. Exports `treeFromInputEvent`, `treeFromDropEvent`, `filterByExtension`, `countFiles`, `hasFolders`, `isEmpty`. |

## Reusable Components (`src/components/`)

| Component | Description |
|---|---|
| `AdminTabs.vue` | Segmented control switching between the administration sections. A route-linked control rather than a `wa-tab-group`, since the sections are separate pages with their own URLs and tab panels would put them all behind one address. Takes `active` (`'accounts' \| 'groups' \| 'maintenance'`); the Maintenance segment renders only where the deployment enables the feature. |
| `AppLogo.vue` | The Epicurrents mark as inline SVG, rendered in the nav brand link. Geometry is a verbatim port of the logo component in the epicurrents.github.io repository; the colouring is not, so the two can be re-synced by copying the paths across. Size is set by the consumer through the `--logo-size` custom property, outline weight through the `strokeWidth` prop. |
| `MaintenanceConfiguration.vue` | The Configuration section of the Maintenance tab: the configurable settings by group, each with its description behind an info button, and for a superuser the form, the review dialog and the step-up that request a change. Takes `canWrite`, `stepUp`, `busy` and `refreshKey`; emits `requested` with the accepted job. |
| `JobStateBadge.vue` | A maintenance job's state as a badge, coloured by what it asks of the reader (warning while a confirmation is awaited or a rollback runs, danger for a failure). Takes `state`. |
| `StepUpFields.vue` | The credential inputs of a step-up confirmation, rendered from the method the maintenance status (or `authStore.stepUp`) reports for the caller. Takes the parent's reactive `credentials` (`password`, `totp_code`) and `stepUp`. |
| `StepUpDialog.vue` | The one step-up prompt, mounted in `App.vue` and driven by `useStepUpPrompt`. |
| `StoredAsUploadedTag.vue` | The warning tag and tooltip on a study the platform stored without its header pass, shown on the dicom plugin's study rows and on a dataset's item rows so its owner does not share it onward by accident. Decided from the listed row alone: `storedAsUploaded` in [src/lib/platformPass.ts](src/lib/platformPass.ts) for a dataset item or an attachment, `studyStoredAsUploaded` in [src/plugins/dicom/api.ts](src/plugins/dicom/api.ts) for a study row. The plugin's share and add-to-dataset dialogs carry a warning callout for the same study, and the viewer lists it with "(stored as uploaded)" after its name. It says what was done and nothing about a study the pass did run on. Takes an `anchor` id unique on the page. |
| `ErasureAcknowledgement.vue` | The count of erased accounts a database restore brings back and the tick the resend waits for. Takes `count` and a reactive `state` (`acknowledged`). |
| `DatasetPoolSection.vue` | The dataset page's "Submission pool" section for the author and superusers: the action that makes an empty dataset a pool (a profile picker with each profile's channels, rate and durations), the profile and group of a configured pool with its intake switch and dissolve action, and a filling pool's locked fields and file totals. Emits `change` with the pool state so the page drops the gate switch and the manual item actions a pool does not allow. |
| `DatasetPublicListingSection.vue` | The dataset page's "Public listing" section for the author and superusers: lists the dataset through one of its share tokens or takes it off, and shows the server's reasons it does not qualify, both before listing and for a listed dataset the listing leaves out. Its listed token is marked on the access panel's row |
| `DataTable.vue` | A server-sorted, server-paged table on Web Awesome's native `<table>` styles, generic over its row type. Takes `columns` (`DataTableColumn`: key, label, `sortable`, `numeric`, `wrap`, `format`), `rows`, `rowKey`, `sort` (a key, `-` prefixed for descending), `page`, `pageSize`, `total`, `loading` and `label`; emits `update:sort`, `update:page` and `activate`. A cell is overridden with a `cell-<key>` slot. The host fetches every page, so the order a release-gated dataset allows is the server's to decide. |
| `DatasetBrowser.vue` | The dataset page's Browse tab: one page of the dataset's recordings with their ingest metadata, the subject fields the caller is shown and up to three tags, sorted and paged by the browse endpoint. It opens in the dataset's own order (`sort=order`, the item listing's, with the items a manager arranged first), which no column header shows as sorted, and "Dataset order" returns to it after a column sort. A row opens `RecordingDetailsDrawer` with every tag, the subject values (a form for `canManage`, whose refusals the server makes), the code summary with the registered vocabularies it has no codes from, and an "Open in viewer" action; for `canManage` the drawer's tags are a `TagPicker` and "Tag recordings…" adds a tag to, or removes it from, every recording the current filters match, reporting what the server changed and skipped. Filters through `DatasetBrowserFilters`. Exposes `reload`. Given a `shareToken`, it reads the dataset with it; a reader with a token and no account gets no tags and no codes from the server, so the tag column and the drawer's tags and codes are left out for them. "Open matching in viewer" ("Open all in viewer" unfiltered) opens the recordings the current filters match in the viewer, in the browser's sort, through a link that carries the query rather than the recordings ([Opening a dataset in the viewer](#opening-a-dataset-in-the-viewer)) |
| `DatasetBrowserFilters.vue` | The browser's filter bar: a multiple select per facet (modality, each subject field of choices shown, tags), each option carrying the server's count and disabled at zero unless selected, and a from–to pair per number field, its placeholders the lowest and highest value under the other filters. Emits `change` with the whole selection. |
| `TagPicker.vue` | The chosen tags as removable chips above a search field listing the tags within reach (`GET /tags/?q=`), with "Create tag" for a search it did not find where `canCreate` (staff, from the auth store). Emits `add` and `remove`; the host writes them and passes `selected` back. A listbox with focus moved into it, since `wa-input`'s shadow root keeps `aria-activedescendant` from reaching its input. `wa-combobox` would do this but is not in the free tier. |
| `RecordingDetailsDrawer.vue` | The file and recording facts of one recording in a `wa-drawer`, shared by the home page and the dataset browser. Takes `label`, `open` and `recording` (null shows a spinner while the host loads it); the default slot adds sections below the facts and `footer` holds actions; emits `close`. |
| `CollectionPickerDialog.vue` | Dialog for browsing the Collection hierarchy, creating new collections inline, and selecting a target. Controlled via `:open` prop; emits `select` (with a `PickerSelection`) and `close`. Use when any feature needs the user to pick a collection destination or browse library items. Two modes: `collection` (pick a folder) and `item` (pick a recording inside a folder). Breadcrumb navigation via `wa-breadcrumb`. |

`CollectionPickerDialog` usage pattern:

```vue
<collection-picker-dialog
    :open="showPicker"
    mode="collection"
    @select="onPickerSelect"
    @close="showPicker = false"
/>
```

```ts
import CollectionPickerDialog, { type PickerSelection } from '#components/CollectionPickerDialog.vue'

const showPicker = ref(false)

function onPickerSelect(sel: PickerSelection) {
    if (sel.type === 'collection') {
        // sel.collection is Collection | null (null = library root)
    }
    showPicker.value = false
}
```

## Stores (`src/stores/`)

| Store | File | State |
|---|---|---|
| `useAuthStore` | `auth.ts` | Authenticated user, login/logout, and whether the document outlived its session |
| `useThemeStore` | `theme.ts` | The user's colour mode, and the light-only override a viewer route sets |
| `useRecordingsStore` | `recordings.ts` | Recording list, upload queue |
| `useLibraryStore` | `library.ts` | Top-level collections and datasets lists |
| `useMaintenanceStore` | `maintenance.ts` | The maintenance lock as a refusal, a status read or the lock probe last reported it, the probe poll and reload, and whether the maintenance feature is enabled on this deployment |

## Styling

Global layout classes live in [src/style.css](src/style.css). Scoped styles inside components are kept minimal — only component-specific overrides that cannot be shared.

### CSS bundle filename must contain `"epicurrents"`

The Epicurrents viewer (`DefaultInterface`) strips all `<link rel="stylesheet">` tags from the page whose filename does not contain the string `"epicurrents"` when it mounts in non-embedded mode. This is intentional — it was introduced to avoid style conflicts when Epicurrents is hosted inside third-party platforms such as Nextcloud. On this platform the viewer mounts non-embedded, so without intervention the main app CSS bundle would be silently removed the moment the viewer loads.

The Vite config (`vite.config.ts`) works around this via `build.rollupOptions.output.assetFileNames`, which names every CSS output file `epicurrents-platform-[hash].css`. Do not change this naming — if the CSS file no longer matches the `"epicurrents"` substring check the viewer will strip it and all platform styles will disappear on the viewer page.

### WebAwesome version must stay in sync with the viewer UMD

The platform vendors WebAwesome Pro under `node_external/webawesome-<version>/`. The viewer's interface (`frontend/viewer/interface/`) has its own pinned WA dependency in `package.json` and `package-lock.json`. **Both must be kept at the same version.**

When the viewer UMD is rebuilt, the interface build resolves WA from its own `node_modules` (not the workspace root). If the interface's WA drifts ahead of the platform's vendored copy, the `customElements.define` guard in `index.html` will make the platform's older version win — and the viewer's components will silently run against the wrong implementation, causing subtle bugs (e.g. `wa-select` not displaying the selected value).

**To update WebAwesome:**
1. Obtain the new WebAwesome Pro zip and extract it to `node_external/webawesome-<new-version>/`.
2. Update the alias in `vite.config.ts` to point at the new directory.
3. Update `"@awesome.me/webawesome"` in `frontend/viewer/interface/package.json` to the exact new version.
4. Run `npm install --package-lock-only` from `frontend/viewer/interface/` to update its lock file.
5. Rebuild the viewer UMD and the platform frontend (`npm run build`).

The alternative is to set `embedded: true` in the viewer setup in `index.html`. In embedded mode the viewer creates a shadow DOM instead of stripping page styles, which is the cleaner long-term approach but requires auditing platform styles to ensure they still apply correctly inside the shadow root.

Key global classes:

- **Layout**: `.app-nav`, `.page-view`, `.page-view--narrow`, `.page-header`
- **Lists**: `.list-rows`, `.list-row`, `.list-row-main`, `.list-row-name`, `.list-row-meta`, `.list-row-actions`, `.row-badges`
- **Sections**: `.section-header`, `.form-panel`, `.form-actions`
- **Access rights**: `.access-row`, `.access-target`, `.access-perms`, `.perm-row`
- **States**: `.loading-center`, `.empty-state`

## UI Components

The app uses [WebAwesome](https://webawesome.com/) (`wa-*`) web components throughout. The base path is set in `src/main.ts` via `setBasePath`.

Notable usage patterns:

- **Dialogs**: `wa-dialog` with `ref` + `.show()` / `.hide()` for confirmations and forms.
- **Modality picker**: `wa-combobox` on the recording edit dialog (EEG, EMG, ECG, EOG, MEG, ECoG, sEEG).
- **Permission checkboxes**: Native `<input type="checkbox">` inside `<label class="perm-row">` — `wa-checkbox` is avoided because its `checked` property does not bind reliably with `v-model`.

### Design conventions

- **Colors**: always use WebAwesome semantic color tokens — never static palette steps (`--wa-color-neutral-100` etc.). Semantic tokens adapt automatically to light/dark mode. Available families: `neutral`, `brand`, `danger`, `success`, `warning`. Roles: `fill-quiet/normal/loud` (backgrounds), `border-quiet/normal/loud` (borders), `on-quiet/normal/loud` (text on those fills), `text-normal/quiet` (body text), `surface-default/raised/lowered/border` (page surfaces).
- **Inline SVG**: colour it from a scoped `<style>` block, not from `fill=` / `stroke=` presentation attributes — those do not accept `var()`, so a token written there silently resolves to nothing. Put a class on the element (or on a `<g>`, since `fill` and `stroke` inherit) and set the property in CSS. [src/components/AppLogo.vue](src/components/AppLogo.vue) is the worked example: `currentColor` for the outlines, `--wa-color-brand-on-quiet` and `--wa-color-brand-border-loud` for the two blues, which sit on opposite sides of the brand scale and swap places between light and dark mode.
- **Buttons**: the default is `variant="brand" appearance="filled-outlined"`. Either attribute can be omitted to create visual distinction — e.g. drop `appearance` on the single primary CTA to make it stand out, or drop `variant` on a secondary/cancel button to de-emphasise it. Destructive actions use `variant="danger"`. Navigation / lowest-emphasis links use `variant="text"`. Do not use the standalone `outline` boolean attribute — `filled-outlined` already provides the border.
- **Dropdown menus** (`wa-dropdown` + `wa-dropdown-item`): use for row and page-level context actions to allow future extension. Trigger button uses `appearance="plain"`. Destructive items (delete, remove) use `variant="danger"`. Icon slot in dropdown items is `slot="icon"`; icon slot in buttons is `slot="start"`.
- **Overlay close events — common pitfall**: always use `@wa-hide.self` and `@wa-after-hide.self` (not `@wa-hide` / `@wa-after-hide`) on `wa-dialog` and `wa-drawer`. Child components inside the overlay (`wa-combobox`, `wa-dropdown`, `wa-tooltip`, etc.) fire their own `wa-hide` and `wa-after-hide` events when they close; these bubble up and trigger the overlay's handler, closing it prematurely. The `.self` modifier restricts the handler to events whose `target` is the overlay element itself. This applies to every handler on any overlay-type component — add `.self` as a matter of course.
- **Closing a `wa-dialog` from a button**: add `data-dialog="close"` to the button element — the dialog handles the click natively, plays the hide animation, and fires `wa-hide`. Do not call `.hide()` on the element ref (the method is internal and may not be accessible) and do not emit `close` directly from the button (bypasses the animation).
- **Form components** (`wa-input`, `wa-textarea`, `wa-combobox`, `wa-file-input`): always include `size="small"` to keep the UI compact.
- **Icons**: all icons are imported as raw SVGs in [`src/icons.ts`](src/icons.ts) and registered via `registerIconLibrary` in `src/main.ts`. To add a new icon, import it from `@fa/svgs/regular/<name>.svg?raw` and add it to the map. Icon names follow FontAwesome conventions (e.g. `xmark`, `plus`, `file-music`) — do not use Bootstrap icon names.

### Vue template formatting

- Place each tag on its own line; do not place nested tags on the same line.
- Indent nested tags by one level (4 spaces).
- Opening and closing tags with short text content may be written on one line, but the line must stay within 120 characters.
- At most 3 attributes may appear on one line with the opening/closing tags when the line stays short; otherwise, put attributes on separate lines.
- If attributes are on separate lines, place the opening tag closing `>` on its own line at the same indent level as the opening `<tag` line.
- Exception: empty tags (no content) may use `></tag>` on the same line.
- Keep `v-if`, `v-else-if`, `v-else`, `v-for`, and `:key` on the same line as the opening tag.
- Sort attributes alphabetically; treat `v-` attributes (except the directive exceptions above) after regular attributes, and place `@` event attributes last.
- Avoid inline styles; use dedicated CSS classes.
- Route all user-facing template text through `t(key, SCOPE, params?)`. Use the visible English string itself as the key/fallback text.

### JavaScript conventions

- Never use `var`. Use `const` by default and use `let` only when reassignment is required.
- Do not use single-line control flow blocks. Always write `if`/`else`, `for`, `while`, `try`/`catch`/`finally`, etc. with braces and place the body on separate lines.
- Keep short ternary assignments on one line. For longer ternary assignments, use multiline formatting with `?` and `:` on their own indented lines.
- Do not add semicolons unless they are required for correctness (for example, when a line starts with `[` and could otherwise be parsed as part of the previous statement).
- Do not place inline JavaScript expressions in templates for behaviour. Template event handlers should call named methods/functions.
- Omit explicit return types on function declarations when the return type is obvious from the implementation (for example: `void`, `string`, `boolean`, and straightforward async `Promise<void>` handlers).

## De-identification

Recording integer PKs are never returned by the API and must not appear in frontend code. All recording references use the 32-character hex hash (`Recording.hash` = first segment of `stored_name`). `CollectionItem.object_hash` and `object_name` are resolved server-side so the frontend never needs to resolve a PK to a display name.

## Folder uploads + PHI

Folder names on a clinician's workstation routinely embed patient identifiers — site IDs, study codes, subject initials, dates of birth. When the user picks a folder via the UploadView "Upload folder" affordance, the on-disk folder names are present in the browser's `FileList` via `webkitRelativePath`. Letting those strings flow through to the server and become persisted `Collection.name` rows is a PHI-leak vector with the same blast radius as `Recording.original_name`.

### Policy

**Flat by default.** `useRecordingsStore.uploadTree` collects every file in the selected tree and attaches each one directly to the target collection. No new `Collection` rows are created from folder uploads on this path. The folder names exist only in the browser's memory during the upload session and never leave it. Filename collisions are resolved with a ` (N)` suffix before the extension via `computeDedupedNames` in [src/composables/useFileTree.ts](src/composables/useFileTree.ts).

**Hierarchy is opt-in.** UploadView shows a "Preserve folder hierarchy as subcollections" checkbox in the preview stage *only when* the upload contains at least one folder. Default state is off. When the user checks it, a `wa-callout variant="warning"` appears immediately below with explicit instruction that the folder names will be visible as collection names to anyone with access. The store then takes the hierarchy-preserving code path (`_uploadFolder`), which creates a `Collection` row per folder using the on-disk name as the `Collection.name`.

### Why opt-in, not opt-out

The clinician's mental model of "I'm uploading this folder" includes the folder structure they see in their file browser. Removing it silently — even when safe — risks the user losing track of which file belongs to which study. Inverting the default to opt-in is the safer compromise: the user has to make an explicit choice to expose folder names, with a visible warning at the moment of decision. The cost is one extra click for the genuinely-non-PHI use cases (e.g. uploading public datasets); the benefit is that the most common clinical workflow defaults to safe.

### Audit pointers

- Policy enforcement: [src/stores/recordings.ts](src/stores/recordings.ts) `uploadTree` — the `preserveFolderHierarchy` branch is the only path that calls `_uploadFolder`. Any future change that lifts a `createCollection` call out of that branch needs to be flagged here.
- UI surface: [src/views/UploadView.vue](src/views/UploadView.vue) — the checkbox + warning callout are rendered behind a `v-if="willCreateCollections"` gate and `v-if="input.preserveFolderHierarchy"` for the warning. Both default-off; the warning is unconditional when checked.
- Dedup logic: [src/composables/useFileTree.ts](src/composables/useFileTree.ts) `computeDedupedNames`, covered by unit tests in [src/composables/useFileTree.test.ts](src/composables/useFileTree.test.ts).

The Collection-name PHI vector is the only known leak path tied to folder uploads; the file *contents* are separately sanitised by the EDF/BDF header-rewriting pipeline (see [recordings/processors/edf.py](../recordings/processors/edf.py) and `recordings/README.md`).
