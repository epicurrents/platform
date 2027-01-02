# Epicurrents — Instructions for AI coding assistants

This file is the entry point for AI coding assistants working in this repository. It captures the conventions, gotchas, and process rules that don't change between sessions. App-specific architecture lives in per-app READMEs (linked from the "Repository orientation" section below).

The content is **tool-agnostic**: the conventions apply to any AI coding assistant (Claude, GPT-class, Cursor, Copilot, etc.). A few subsections under "Session hooks" reference Claude Code-specific features (`/skill` commands, `.claude/skills/` files); assistants using other tools should follow the underlying intent rather than the literal command.

## Helping the user get started

When the user's first message in a session is conversational or asks for help getting started — rather than describing a specific task — do **not** dump a list of options or proceed silently on a guess. Instead:

1. Briefly acknowledge what the repo is, in one sentence.
2. Ask one open-ended clarifying question to understand what they're trying to do.
3. Based on their answer, walk them through the relevant guide one decision at a time. Don't paste the whole guide — read it, restate the next step in plain language, wait for their input or confirmation, then proceed.

### When to apply this behaviour

**Apply** when the first message is:
- A bare greeting (`hi`, `hello`, `hey`).
- An explicit help request (`help me get started`, `I'm new here`, `what can I do here`, `how do I begin`).
- Otherwise conversational with no actionable task.

**Skip** when the first message contains a specific task or question:
- `audit X`, `find the bug in Y`, `add a feature to Z`.
- A specific question about code (`how does the permission system work`).
- A directive to inspect (`tell me about the federation app`).

When in doubt, lean toward skipping. False positives (showing the greeting when the user wanted a task done) are annoying; false negatives (just doing the task) are harmless.

### Suggested opening

Use this shape where possible to keep behaviour consistent across sessions:

> Welcome — this is the Epicurrents platform, a Django + Vue neurophysiological signal viewer with REST API, background workers, and optional inter-instance federation. Before I show you around, what are you trying to do? Common starting points are setting up a fresh deployment, joining an existing one, starting your own project plugin, or just exploring without a specific goal yet — but if you have a different intent, just describe it.

### Routing the user's intent

Once their intent is clear, locate the relevant guide and walk them through it step-by-step:

| Intent | Where to look |
|---|---|
| Fresh deployment | `docs/getting-started.md` (deployment section), `scripts/bootstrap.sh` |
| Joining or installing existing | `docs/getting-started.md` (install / clone section) |
| Starting a new project plugin | `docs/getting-started.md` (project plugin section) and `projects/example/` as the scaffolded template |
| Packaging a demo or a project distribution to share | `docs/getting-started.md` (packaging section); `scripts/make-bootstrap-fixture.sh --help` for `--demo` / `--dist` |
| Operator restoring a crashed/degraded system | `docs/operator-runbook.md` (black-box; escalates to developer docs) |
| Debugging / operating (developer) | `docs/troubleshooting.md`, `docs/debugging.md`, and `docs/operations.md` |
| Just exploring | This file's "Repository orientation" section; per-app READMEs for depth |

The `docs/` guides land in subsequent commits of this restructure; if they don't exist yet in the current tree, fall back to the relevant app README, `projects/example/`, or `docs/epicurrents/` (the vendored external docs).

## Documentation workflow

Documentation lives in three tiers, each with a defined audience:

| Tier | File(s) | Audience | Contains |
|---|---|---|---|
| `AGENTS.md` | This file | AI assistant in a session | Process rules, style conventions, repo orientation, cross-cutting rules, gotchas, recipes |
| App READMEs | `<app>/README.md` | In-repo developer | Substantive architecture: models, endpoints, signals, extension points |
| External docs | `docs/epicurrents/` (git submodule) and `docs.epicurrents.io` (rendered) | Operator / external user | Deployment, configuration, project-development tutorials |

Always add relevant README entries and code documentation without asking for separate permission.

### When to update what

After any non-trivial change that affects documented behaviour:

1. **App README first.** This is the canonical human-facing source and must not lag behind code. If the affected app has no README yet, write one. Same commit as the code change.
2. **AGENTS.md only when the change affects a rule.** New endpoints, models, or semantic detail do **not** belong here — they go to the app README. AGENTS.md changes when a *rule* changes: a new style convention, a new cross-cutting invariant, a new gotcha that must be applied across future sessions, or a new entry in the "Backend apps" table. A rule's full text goes in the matching file under [docs/agent-rules/](docs/agent-rules/), and AGENTS.md carries its one-row summary; change the two together.
3. **External docs deferred.** Update `docs.epicurrents.io` (in `docs/epicurrents/`) when the feature is referenced from a release note or user-facing changelog. Do not block code changes on it.

### Split between AGENTS.md and app READMEs

- AGENTS.md is **lean and instructional**. If a section grows past "when X, do Y", it belongs in an app README.
- App READMEs are **the canonical narrative**. Architecture, models, endpoints, signals, extension points, and app-specific gotchas live here.
- The AGENTS.md "Backend apps" table is one line per app + a link to its README. That link is what keeps AGENTS.md from growing without bound.
- When AGENTS.md and an app README appear to overlap, the README is authoritative. AGENTS.md may carry a one-sentence summary plus the link, never the full detail.

### Minimum contents of an app README

- Purpose (one paragraph)
- Models (each: what it represents, key fields, relationships)
- API endpoints (table; link to source for full request/response detail)
- Signals / Celery tasks
- Settings / env vars consumed by the app
- Extension points (how a project plugin hooks in through this app)
- Gotchas / common pitfalls specific to the app

### In-repo README style

App READMEs target developers working in this codebase, not external users. Tone is matter-of-fact; trust the reader.

- **No restating.** Don't paraphrase a sentence you just wrote.
- **No "draw a picture" codas.** "X — just Y" / "X, so Y can be inferred" / "(i.e. X)" patterns that spell out implications a developer reader will draw on their own.
- **No glossing of standard terms.** A parenthetical that clarifies a domain term ("atomically (all succeed or none do)") is fine when the term may be ambiguous in context. A parenthetical that re-explains a referenced concept ("`CommandError` (non-zero exit)") is noise.
- **Justification over explanation.** Em-dash and parenthetical asides carry weight when they explain *why* a choice was made. They become noise when they explain what a referenced term already means.
- **Some emphasis is fine.** Bold leads in lists give the eye an anchor. Prose bold for emphasis ("**never**", "**absolutely**") should be reserved for genuine warnings.
- **Single asides for colour are fine.** A one-off observation that makes a section memorable without being load-bearing can stay — but don't repeat the same colour twice.

When prose in a README refers to a concept documented under a level-2 heading elsewhere in the same file, link the natural phrase to that heading using a fragment link (e.g. `[rolling back](#rollback)`). Only link to level-2 headings (`##`), not deeper. Do not add links inside code blocks or table cells that contain only a path or command.

## Session hooks

> The first three subsections below reference `.claude/skills/` files and Claude Code's `/skill` command system. They are Claude Code-specific; assistants using other tools (Cursor, Copilot, GPT-class, etc.) should follow the underlying intent — run the matching documentation update after the matching kind of change — even though they cannot execute the `/skill` literally. The `npm run build` instruction at the end of "Frontend sessions" is tool-agnostic.

### Viewer library documentation

After any change to `frontend/viewer/epicurrents/` that affects the public API, user-visible behaviour, or a concept described in the viewer docs, run `/update-viewer-docs`. The skill is at `.claude/skills/update-viewer-docs.md` and contains the full page-to-concept mapping and update checklist. Do not skip this for new features, changed method signatures, or modified semantics — only skip it for pure internal refactors, test changes, and bug fixes that restore already-documented behaviour.

### Platform documentation

After any platform change (Django apps, API endpoints, env vars, settings, CI jobs, project plugin system, deployment) that affects documented behaviour, run `/update-platform-docs`. The skill is at `.claude/skills/update-platform-docs.md`. Skip for internal refactors, test-only changes, and bug fixes that restore existing behaviour.

### Frontend sessions

At the start of any session that involves frontend work, open and read [.claude/skills/check-frontend-imports.md](.claude/skills/check-frontend-imports.md) before making changes to Vue files. This is a Markdown instructions file, not an executable script. Read [docs/agent-rules/frontend-conventions.md](docs/agent-rules/frontend-conventions.md) as well; the Vue, i18n, colour, button, toast, icon, access-control and WebAwesome layout rules live there.

After making major changes to frontend files (new components, exports, significant refactors), run `npm run build` from the `frontend/` directory and confirm it succeeds before reporting the work as done.

### Handover checklist

**No piece of work is finished, staged, or presented as ready until the handover checklist has run and its report is given — every time, including when every step comes back clean.** The checklist is the `/handover` skill ([.claude/skills/handover.md](.claude/skills/handover.md)); assistants without skill support follow that file directly. Standing permission — running it is a step in the workflow, not a favour to request.

Its four steps, in order: the review agents matched to what the change touches (the trigger table lives in the skill), the clean-slate pass over the finished code, the ROADMAP and documentation refresh, and the handover report naming what each step returned. A green suite substitutes for none of them, and silence cannot be distinguished from a pass that never ran — the report says "nothing found" deliberately.

## Style and convention rules

### Line length

- **Python and TypeScript source wrap at a 120-column soft cap** — code, docstrings, and comments alike. Break lines that would exceed it; the editor ruler sits at column 120. This is the `line-length` set in [ruff.toml](ruff.toml) for Python. (Commit-message wrapping is a separate, tighter rule — see below.)
- **Exception — TypeScript `@param` (method parameter) docstrings stay on one line regardless of length.** Wrapping a `@param` onto a second line renders poorly in the VS Code hover / signature popup, so let these lines run past 120. This is the only sanctioned overrun of the cap.
- **Do not hard-wrap Markdown prose.** Write one line per paragraph (and one per list item / table row) and let the viewer wrap it. Documentation is read as rendered output — on GitHub and often side-by-side at a varying width — where every hard linefeed prints, so manual wrapping produces ragged output. The exception is fenced code blocks inside Markdown, which follow the 120-column source rule.

### Commit messages

The repo uses [Conventional Commits](https://www.conventionalcommits.org/) with a scope. Canonical spec in [docs/developing.md → Commit messages](docs/developing.md#commit-messages); summary here so an agent doesn't have to follow the link before drafting:

```
<type>(<scope>): <imperative subject>
```

**Types:** `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`, `style`, `build`, `ci`, `revert`.

**Scopes:** `activity`, `annotations`, `compute`, `epicurrents`, `federation`, `library`, `maintenance`, `notifications`, `recordings`, `user`, `frontend`, `viewer`, `docs`, `infra`, `deps`, `tests` — plus the project name for project-plugin work (e.g. `feat(example): ...`).

Rules:

- Imperative subject, lower-case after the colon, no trailing period, wrap at ~72 chars including the prefix.
- **Multi-scope commits drop the scope** rather than picking one (`chore: bump dependencies and rebuild lockfiles`). If a change genuinely spans many scopes, that's usually a signal to split it.
- Body optional; when present, explains *why* not what, wraps at 72 chars, references the related ROADMAP / README / issue.
- Enforcement is **at the PR-title level**, not per-commit — default merge is squash, so the PR title becomes `main`'s history.
- **Every commit carries a `Signed-off-by:` trailer**, which `git commit -s` adds and a `commit-msg` hook refuses a commit without, in every repository of the tree. `npm version` cannot satisfy it unaided and needs npm's `message` config to carry the trailer. Both are documented in [docs/developing.md → Signing](docs/developing.md#signing).

When the user asks for a commit-message suggestion, invoke the `/commit-message` skill — it inspects the staged diff and generates conforming suggestions.

### Python docstring conventions

- **Every Python file gets a module docstring**, including `__init__.py`. One sentence is enough when the file is trivial; longer prose for files with real behaviour. The IDE surfaces this on hover-over imports, which makes even one-line docstrings worth writing.
- **Public functions, methods, and classes** (anything not `_`-prefixed) get a docstring.
- **Private helpers** get a docstring when the name doesn't fully convey intent. Skip it when the name does.
- **Test methods** don't need docstrings — make the test name descriptive enough to stand alone.
- **Dunder methods** (`__str__`, `__repr__`, trivial `__init__`) don't need docstrings.
- **Parameter semantics** go in the prose docstring, mentioning the parameter by name where its behaviour isn't obvious from name + type hint. Do not add `:param x:` lines for every parameter — Python's type hints already convey shape, and ritual per-parameter lines are noise.

The module-docstring rule is enforced via `ruff` (D100 + D104) in `pyproject.toml`. The method-level rules are convention; reviewers and follow-up audits enforce them.

### TypeScript type imports

When accessing viewer objects (resources, annotations, montages, events, labels) from platform code, always import and use the appropriate type from the viewer packages rather than writing inline structural types or `as unknown as { ... }` casts.

Available entry points:
- `#epicurrents/core/dist/types` — `DataResource`, `BiosignalResource`, `BiosignalMontage`, `BiosignalAnnotationEvent`, `AnnotationLabel`, `StudyContext`, `StateManager`, …
- `scoped-event-bus/dist/types` — `ScopedEventBus`
- `#epicurrents/eeg-module/dist/` — `EegEvent`, `EegRecording`, … (prefer the core biosignal abstractions unless you genuinely need EEG-specific API)

The only acceptable `as unknown as` or `as any` casts are for accessing private backing fields (prefixed `_`) that have no public API equivalent — document each one with a comment and file a ROADMAP item for the missing API.

### JavaScript conventions

- Never use `var`. Use `const` by default and use `let` only when reassignment is required.
- Do not use single-line control flow blocks. Always write `if`/`else`, `for`, `while`, `try`/`catch`/`finally`, etc. with braces and place the body on separate lines.
- Keep short ternary assignments on one line. For longer ternary assignments, use multiline formatting with `?` and `:` on their own indented lines.
- Do not add semicolons unless they are required for correctness (for example, when a line starts with `[` and could otherwise be parsed as part of the previous statement).
- Omit explicit return types on function declarations when the return type is obvious from the implementation (for example: `void`, `string`, `boolean`, and straightforward async `Promise<void>` handlers).

### TypeScript class member ordering

Arrange class members in this order, and sort alphabetically by name within each group:

1. Protected properties
2. Constructor
3. Getters & setters (paired together by property name; getter before setter within each pair)
4. Protected methods
5. Public methods

Type-only files (files that export only `type` / `interface` declarations) sort all top-level declarations alphabetically by name — no grouping by `type` vs `interface`.

### TypeScript docstring conventions

The Python docstring rules above apply by analogy. The differences:

- **Every TypeScript file gets a module docstring.** One sentence is enough when the file is trivial; longer prose for files with real behaviour. The IDE surfaces this on hover-over imports, which makes even one-line docstrings worth writing. The `@package` / `@copyright` / `@license` tags belong here too.
- **Public API docstrings belong on the interface, not the class.** When an interface or `type` alias declares the public surface (`BiosignalResource`, `SignalDataReader`, etc.), the class implementation does not redocument those members. Reading the type is the authoritative description; redundant class-side docstrings drift from the interface and rot.
- **Class-side docstrings document protected and private members.** Internal mechanism, override notes, race-condition rationale, and any "why" that wouldn't survive a refactor go on the class.
- **Constructor docstrings are encouraged whenever they serve a purpose.** Substantive setup beyond what the signature conveys, a non-obvious initialisation order, or a reference to the activation lifecycle each earns a docstring. Thin wrappers that just forward to the super-class constructor let the super-class docstring pass through; no re-document is needed.
- **Parameter docs (`@param`) are encouraged.** VSCode and other TS-aware editors surface `@param` lines on per-parameter hover and in completion popups, so they earn their keep at every call site even when the prose already covers the same ground. Use `@param name - description` on interface declarations and on class methods whose parameters carry information the type signature does not: purpose, units, sentinel values, optional-but-required-together conditions, etc.
- **Module-level functions** follow the Python rule: public exports get a docstring; private helpers get one when the name doesn't fully convey intent.
- **Static members** come first in the class body, above `protected` properties. The class member ordering rule above starts at protected properties; statics are conventionally a separate block sorted alphabetically within their kind (properties first, then methods).

### Frontend conventions

The rules for Vue templates, i18n (`t(key, SCOPE)`), colour tokens, button tiers, toast variants, icon registration, staff and superuser gating, project roles and the WebAwesome layout traps are in [docs/agent-rules/frontend-conventions.md](docs/agent-rules/frontend-conventions.md). Read it before changing a Vue file. Three that cost the most when missed:

- Wrap every user-facing string in `t(key, SCOPE, params?)`.
- Use WebAwesome semantic colour tokens, never a hardcoded colour.
- Bind WebAwesome form controls with `v-wa="[reactiveObject, 'key']"`, never `v-model`.

## Cross-cutting rules

Each row is a rule that holds across the repository, with its reasoning, its helpers and its regression tests in [docs/agent-rules/cross-cutting-rules.md](docs/agent-rules/cross-cutting-rules.md). Open the full text before working in a row's area: the summary says that a rule exists, not how to satisfy it.

| When you touch | The rule | Full text |
|---|---|---|
| Anything in the `maintenance` app, or an operation that needs the container runtime | The web tier never executes a host operation: no subprocess, runtime client or socket mount, and a request never names what runs. | [rule](docs/agent-rules/cross-cutting-rules.md#the-web-tier-never-executes-a-host-operation) |
| A boolean setting | Read it with `env_bool`, never `cast=bool`; an empty value must leave the default standing. | [rule](docs/agent-rules/cross-cutting-rules.md#boolean-settings-are-read-with-env_bool) |
| A key in `.env.example`, or a setting the Maintenance tab can change | Every key `.env.example` shows is declared in a `configurable-settings.json`, matches the never-set pattern, or is named as shell-only with a reason; login (`OIDC_*`), mail (`EMAIL_*`) and `FRONTEND_URL` are shell-only in every settings file; a declared setting's description is the comment directly above its key. | [rule](docs/agent-rules/cross-cutting-rules.md#envexample-and-the-configurable-settings-say-the-same) |
| An access tier on an endpoint or view | `is_staff` is the admin tier and `is_superuser` is for destructive actions; use `_require_staff` / `_require_superuser`, not a project role model. | [rule](docs/agent-rules/cross-cutting-rules.md#staff-vs-superuser-tier) |
| Reading `AccessRight` rows to decide what a caller may do, or writing one from code | A delegate's row stands only while its giver may still share the object; settle rows with `settle_rows` (or use the resolvers) instead of trusting an active row's own flags, and write one with `give_access`, which refuses a grant that would not stand. | [rule](docs/agent-rules/cross-cutting-rules.md#a-grant-lasts-only-as-long-as-its-givers-right) |
| Serialising `Event`, `Label` or `Annotation` rows, or a read extension | A caller whose read terms carry `apply_middleware` receives no annotation text they did not write; pass `withhold_text` and keep the access result, not a boolean. A read extension states `apply_middleware` in the terms it returns, and an attachment returns its parent's. | [rule](docs/agent-rules/cross-cutting-rules.md#annotation-text-follows-apply_middleware) |
| A POST, PUT, PATCH or DELETE endpoint | Obtain the caller through the app's `_require_auth*` helper, which is the only CSRF check on session writes; a new `NinjaAPI` takes `parser=JSONParser()`. | [rule](docs/agent-rules/cross-cutting-rules.md#session-authenticated-write-csrf) |
| An endpoint with two or more database writes | Wrap them in `transaction.atomic()` and dispatch side effects with `transaction.on_commit()`. | [rule](docs/agent-rules/cross-cutting-rules.md#multi-step-write-atomicity) |
| A listing endpoint | Narrow with `narrow_to_candidates`, decide in chunks with `read_page`, and cut the page after the check; a read extension registers `candidate_ids=` and `batch=`. | [rule](docs/agent-rules/cross-cutting-rules.md#listings-narrow-before-the-per-object-check) |
| A Celery task or management command that writes | Open the audited scope with `with_system_activity`, a verb and the right `interface`. | [rule](docs/agent-rules/cross-cutting-rules.md#audited-scope-for-non-request-callers) |
| `metadata=` on an activity row | Primary keys, hashes, counts, enums and booleans only: never a name, an email, a path or typed text. | [rule](docs/agent-rules/cross-cutting-rules.md#activity-metadata-carries-identifiers-never-names) |
| `QuerySet.update()`, `bulk_create()` or a queryset `delete()` | They fire no audit signal; call the explicit recorders in [activity/audit.py](activity/audit.py) for each row inside the scope. | [rule](docs/agent-rules/cross-cutting-rules.md#bulk-orm-operations-bypass-the-audit-signal) |
| An endpoint-enforced invariant on a tracked model | Register a rollback guard so the activity rollback cannot restore what the endpoint refuses. | [rule](docs/agent-rules/cross-cutting-rules.md#rollback-respects-the-rules-endpoints-enforce) |
| A model whose field or deletion closes access, or trashes or erases data | Register it with `maintenance.closures.register_closure`, so that a database restore does not open it again; a project's or plugin's model with nothing to close says so with `register_nothing_to_close`. | [rule](docs/agent-rules/cross-cutting-rules.md#what-was-closed-stays-closed-across-a-restore) |
| A model with a foreign key to the user | Classify it for subject export with `register_export_relation`, as well as for erasure. | [rule](docs/agent-rules/cross-cutting-rules.md#models-linking-to-a-user-must-be-classified-for-subject-export) |
| A model holding a user's personal data, or a credential field | Register it with `register_subject_pii` and `register_masked_fields`, with `withhold=True` for anything but a high-entropy credential; never edit `ObjectChangeLog` rows directly. | [rule](docs/agent-rules/cross-cutting-rules.md#personal-data-in-audited-models-must-be-registered-for-erasure) |
| A recording or annotation `Out` schema, a URL identifier or a download filename | Hashes, not primary keys; `file_hash` is never served and `created_at` is month-truncated for non-authors; `original_name`, `processing_error` and the `source_*` fields are author-private; filenames come from `display_name`; a write of a grantee-visible label returns `warnings`. | [rule](docs/agent-rules/cross-cutting-rules.md#de-identification) |
| The ingest de-identification pass, channel naming, a DICOM pass, an attachment or dataset-member type, or a submission path | Every pass is versioned and pinned by a source digest, so a behaviour change bumps the version; a site's or vendor's channel names go in a channel map; an attachment is its submitter's responsibility and is never said to be de-identified by the platform; a refused submission writes nothing, and its trail never joins a ledger to a recording. | [rule](docs/agent-rules/cross-cutting-rules.md#de-identification) |
| A string, notice, API message or document describing what a recipient receives | The output is pseudonymised, never called anonymous or anonymised; a change to a serving surface re-checks the given-data tables in [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md). | [rule](docs/agent-rules/cross-cutting-rules.md#de-identification) |
| An endpoint or listing that surfaces a `Recording` | A FAILED recording is hidden from everyone but its author and superusers, as a 404; find it with `recordings.lookup` (`resolve_recording`, or `find_recording` plus `recording_hidden_from`) before the permission check, writes included, and by its hash only. | [rule](docs/agent-rules/cross-cutting-rules.md#failed-recording-hiding) |
| The originals volume | Write-only: no read path of any kind. | [rule](docs/agent-rules/cross-cutting-rules.md#originals-preservation-volume-is-strictly-write-only) |
| Deleting, rewriting or reading a recording's file | A linked recording's file is never written or unlinked; delete through `unlink_recording_file` and check `linked_file_change` before reading. | [rule](docs/agent-rules/cross-cutting-rules.md#a-linked-recordings-file-is-never-written-or-unlinked) |
| A `Cache-Control` header | Never a cacheable one on a response that can carry PHI; `no-store` is the default. | [rule](docs/agent-rules/cross-cutting-rules.md#phi-no-store-caching) |
| A byte-serving endpoint | `offload_file_response` is never reached with `apply_middleware=True`. | [rule](docs/agent-rules/cross-cutting-rules.md#raw-byte-serving-may-be-offloaded-to-the-proxy--never-for-a-middleware-grant) |
| Cache or cross-origin headers on static assets | They are defined in the views and in the Caddyfile; change both. | [rule](docs/agent-rules/cross-cutting-rules.md#asset-cache-headers-are-defined-in-two-places) |
| A new app's migrations, or a squash | Foreign keys are inlined in `0001_initial`; generation order produces that, not hand-editing. | [rule](docs/agent-rules/cross-cutting-rules.md#initial-migrations) |
| A model that can be the target of a generic foreign key | Declare the reverse `GenericRelation` fields, with the one documented exception for regeneratable models. | [rule](docs/agent-rules/cross-cutting-rules.md#genericfk-target-cascade-pattern) |
| A request rejected for a security reason | Log it with `log_security_event`; hash usernames and emails. | [rule](docs/agent-rules/cross-cutting-rules.md#log-security-related-activity) |
| Work in or for a project | A project is its own git repository; lifecycle commands run inside the stack ([scripts/manage.sh](scripts/manage.sh)) only, and a project switch is refused in production; `requires_platform` is never widened untested; its lock comes from `scripts/lock-requirements.sh --project`; a breaking change to the compatibility surface bumps the version and the changelog. | [rule](docs/agent-rules/cross-cutting-rules.md#project-system) |
| A project route that lets a caller in on a code or token of the project's own | Settle its strength, expiry, scope and revocation, limit wrong codes where it is short, confine the account it signs a browser in to with `register_confinement`, and state them in a `Credential` entry of the project's sweep; the sweep also lists logins open to cross-site forms and annotation rows read without the caller's terms. | [rule](docs/agent-rules/cross-cutting-rules.md#credentials-of-a-projects-own) |
| Work in or for a plugin | A plugin composes with the active project and never owns the landing page; its config sets `default = True`. | [rule](docs/agent-rules/cross-cutting-rules.md#plugin-system) |
| The `frontend/viewer` submodule pointer | Record a set of packages that builds with it (`scripts/fetch-viewer-packages.sh --record`) and commit [frontend/viewer-packages.txt](frontend/viewer-packages.txt) with the pointer; CI fails while the two disagree. | [rule](docs/agent-rules/infrastructure.md#bumping-the-viewer-submodule) |

## Load-bearing files

A small set of files are *load-bearing* for security-critical platform features. Modifying one with anything but a behaviour-preserving refactor risks silently disabling the feature with no test failure or runtime error. Each carries a `⚠️ LOAD-BEARING` block at the top of its module docstring.

The registry, with the feature each file upholds and the contract test that backstops it, is in [docs/agent-rules/load-bearing-files.md](docs/agent-rules/load-bearing-files.md#files-currently-marked). Before editing a file listed below, read its row there and the [conventions](docs/agent-rules/load-bearing-files.md#conventions-for-working-with-load-bearing-files):

- Run the contract test before and after the change.
- When tightening a check, enumerate the inputs that previously matched and confirm each still does.
- Never fix a red contract test by editing the test.
- Adding a file to the registry is a rule change; add it to the list below as well.

### Files currently marked

- [annotations/redaction.py](annotations/redaction.py): whose annotation text a de-identified reader sees
- [epicurrents/middleware.py](epicurrents/middleware.py): which requests get an audit trail
- [maintenance/lock.py](maintenance/lock.py) and `MaintenanceLockMiddleware` / `maintenance_verdict` in [epicurrents/middleware.py](epicurrents/middleware.py): the maintenance lock on writes
- [epicurrents/permissions.py](epicurrents/permissions.py): object-level access control and its batch forms
- [epicurrents/auth.py](epicurrents/auth.py): the session CSRF chokepoint
- [epicurrents/parsers.py](epicurrents/parsers.py): the JSON-only body rule that stops login CSRF
- [activity/signals.py](activity/signals.py): which model writes are audited
- [activity/audit.py](activity/audit.py): the audit hash chain and the rollback guards
- [epicurrents/offload.py](epicurrents/offload.py): proxy byte serving and its middleware interlock
- [activity/system_activity.py](activity/system_activity.py): the audited scope for tasks and commands
- [activity/request_context.py](activity/request_context.py): the bridge between entry points and the audit signals
- [activity/erasure.py](activity/erasure.py): subject erasure across the audit trail
- [user/management/commands/erase_user.py](user/management/commands/erase_user.py): account erasure, owned files included
- [epicurrents/security_log.py](epicurrents/security_log.py): the SIEM rule surface
- [epicurrents/urls.py](epicurrents/urls.py): fallback route ordering
- [epicurrents/settings/common.py](epicurrents/settings/common.py): middleware ordering
- [federation/auth.py](federation/auth.py): federated authentication
- [federation/middleware.py](federation/middleware.py): PHI sanitisation on the wire
- [library/permissions.py](library/permissions.py): dataset grants and author-only collections
- [media/permissions.py](media/permissions.py): attached-media access inheritance
- [recordings/lookup.py](recordings/lookup.py): finding a recording by its hash and hiding it from callers who may not see it
- [recordings/processors/edf.py](recordings/processors/edf.py): header and channel de-identification at ingest
- [recordings/api/v1/ninja.py](recordings/api/v1/ninja.py) — `_build_recording_out`, the slice serialiser and `_visible_created_at`: the grantee-visible response shape
- [recordings/api/v1/ninja.py](recordings/api/v1/ninja.py) — `_build_serve_pipeline`: one sanitisation pipeline for every serving path
- [recordings/tasks.py](recordings/tasks.py) — `purge_deleted_recordings`: recording purge after the retention window
- [media/tasks.py](media/tasks.py) — `purge_deleted_media`: media purge after the retention window
- [library/release.py](library/release.py): the release gate and member ordering
- [recordings/direct_upload.py](recordings/direct_upload.py): the closed direct upload route
- [recordings/submissions.py](recordings/submissions.py): the submission gate, where a refusal writes nothing
- [library/reports.py](library/reports.py): the access and anonymity reports, which name nobody
- [epicurrents/assessment.py](epicurrents/assessment.py): who sees a grant's assessment, and the assessment's currency
- [docs/anonymisation-compliance.md](docs/anonymisation-compliance.md): the assessment itself
- [plugins/dicom/deidentify.py](plugins/dicom/deidentify.py): DICOM header de-identification at ingest
- [user/confinement.py](user/confinement.py): what an account confined to named routes reaches
- [user/oidc.py](user/oidc.py): the external-login authorisation boundary

## Repository orientation

Neurophysiological signal viewer — Django 6 + Django Ninja REST API, Celery workers, Vue 3 + TypeScript frontend, PostgreSQL, Redis. Deployed via Docker Compose; see `scripts/` for host tooling.

### Backend apps

| App | Responsibility |
|---|---|
| `activity` | Per-request audit log + field-level change tracking + rollback API at `/api/v1/activity/`. See [activity/README.md](activity/README.md). |
| `annotations` | Generic annotations attached to any model via content types. Four concrete types (`Annotation`, `Event`, `Interruption`, `Label`) plus `Code` for standardised classification. API at `/annotations/api/v1/`. See [annotations/README.md](annotations/README.md). |
| `compute` | Server-side scientific Python (MNE, LAPACK/BLAS) that can't run in Pyodide. Lead-field caching for source localisation; the post-ingest pipeline (reconstruction stages into the artifact cache, derive jobs) and its ledgers. API at `/compute/api/v1/`. See [compute/README.md](compute/README.md). |
| `epicurrents` | Core app: `AccessRight`, permission functions, request middleware, settings layers, project loader, lifecycle management commands, health endpoint at `/api/v1/`. See [epicurrents/README.md](epicurrents/README.md). |
| `federation` | Inter-instance federated data sharing — `FederatedPeer`, Ed25519 JWT auth, well-known endpoint, peer/grant management API at `/api/v1/federation/`, optional FUSE filesystem for mounting remote recordings as local files. See [federation/README.md](federation/README.md). |
| `library` | Collections (folder tree), Datasets (flat sets with downward read inheritance), Tags (hierarchical labels). Endpoints at `/api/v1/library/`. See [library/README.md](library/README.md). |
| `maintenance` | Management operations requested from the web UI and carried out elsewhere: a celery tier for registered management commands, a host tier that writes intent into the `./update/` spool for the root-owned host agent. Also the maintenance lock the middleware honours. API at `/api/v1/maintenance/`. See [maintenance/README.md](maintenance/README.md). |
| `media` | Non-signal media files (documents today; image / audio / video later) with per-project extension allowlist and optional GenericFK attachment to a parent object. API at `/media/api/v1/`. See [media/README.md](media/README.md). |
| `notifications` | `PushSubscription` model, VAPID subscribe/unsubscribe API, `send_push_to_user` Celery task. See [notifications/README.md](notifications/README.md). |
| `recordings` | EDF/BDF upload, processing, storage, delivery. Owns the ingest pipeline + converter registry, soft-delete / purge, bulk import. API at `/recordings/api/v1/`. See [recordings/README.md](recordings/README.md). |
| `user` | Custom `AbstractUser` model (`AUTH_USER_MODEL`), login/logout/profile/password-reset endpoints at `/api/v1/user/`. See [user/README.md](user/README.md). |

### API layout

```
/api/v1/                epicurrents (health)
/api/v1/user/           login, logout, me, change-password, reset-password, search
/api/v1/activity/       changelog, rollback, bulk-rollback
/api/v1/notifications/  vapid-public-key, subscribe, unsubscribe
/api/v1/library/        collections + datasets CRUD, items (generic), access rights, tags
/api/v1/federation/     peers, grants, inbound object check
/api/v1/maintenance/    status, change token, operations, jobs (request, cancel, verify, rollback), packages (upload, list, remove)
/.well-known/epicurrents-federation.json   public key document
/recordings/api/v1/     upload, list, status, download, delete (soft), jobs, versions
/media/api/v1/          upload, list, detail, file download, patch, delete (soft)
/annotations/api/v1/    bundles, events, interruptions, labels, codes
/compute/api/v1/        eeg/leadfield/ — list, trigger, metadata, binary download
```

### Frontend (`frontend/src/`)

Vue 3 + Vite + Pinia + Vue Router. Path aliases: `#api/`, `#composables/`, `#stores/`, `#views/`, `#lib/`, `#i18n`. UI components are WebAwesome (`wa-*`) — initialised with `setBasePath` in `main.ts`. API calls go through `#lib/http` (axios wrapper). Auth state lives in `#stores/auth`.

**Mock dev server**: set `VITE_BACKEND_URL=mock` in `frontend/.env` to run against an in-memory API (no backend stack required). State resets on every page reload. Handler: `frontend/mocks.ts`. See `frontend/README.md` for seed data details.

**`v-wa` directive** (`frontend/src/directives/wa.ts`, registered globally): two-way binding for WebAwesome form controls (`wa-input`, `wa-textarea`, `wa-combobox`, `wa-select`, `wa-switch`, `wa-checkbox`). Standard `v-model` does not work reliably on these custom elements — always use `v-wa` instead. Syntax: `v-wa="[reactiveObject, 'key']"` where `reactiveObject` is a `reactive({})` object and `'key'` is the property name. Never bind to a standalone `ref` — wrap the value in a reactive object first.

### Infrastructure

Docker Compose runs `web`, `celery`, `celery-beat`, `db`, `redis` and `borg`; production and proxy overlays layer on top, and Docker Engine and Podman are both supported. The volume layout, the runtime detection, the bootstrap scripts, the three writers of the viewer bundle directory and the host updater agent are described in [docs/agent-rules/infrastructure.md](docs/agent-rules/infrastructure.md). Read it before changing a compose file, a script under [scripts/](scripts/) or anything that writes to `frontend/viewer-dist/`.

### Subsystem cheat sheet

One-paragraph behaviour summaries of permissions and read-terms resolution, the audit trail and rollback, soft delete, collections and tags, federation, the EDF middleware pipeline, ingest, annotations, the post-ingest lifecycle, authentication, push notifications and the settings modes are in [docs/agent-rules/subsystems.md](docs/agent-rules/subsystems.md), each pointing at the app README that holds the detail.

## Testing conventions

- **Run**: `pytest` from the repo root (settings auto-selected via `pytest.ini`).
- **The platform suite runs with no project or plugin active.** `common.py` merges the settings `EPICURRENTS_PROJECT` and `EPICURRENTS_PLUGINS` name, and docker compose passes `.env` into the containers, so on a checkout with a project active the platform suite runs that project's configuration and fails every test of a default the project changes. Blank both (`-e EPICURRENTS_PROJECT= -e EPICURRENTS_PLUGINS=`), as CI does, and run a project's suite separately. A project sweeps its own routes for authentication with [epicurrents/tests/auth_sweep.py](epicurrents/tests/auth_sweep.py); the platform's sweep leaves them out.
- **Fixtures**: `user`, `superuser`, `auth_client`, `superuser_client`, `make_user`, `make_superuser` are available globally from `conftest.py`.
- **API tests**: use `client.force_login(user)` + `client.post(url, json.dumps(data), content_type="application/json")`. Helper functions `post_json`, `patch_json`, `delete_json` live in `conftest.py`.
- **Celery tasks**: `CELERY_TASK_ALWAYS_EAGER=True` runs tasks synchronously; just call the task function directly in tests or use `.delay()` — both work.
- **`webpush` mock path**: patch at `pywebpush.webpush`, not `notifications.tasks.webpush` — the symbol is imported inside the task function. Worked test pattern in [notifications/README.md](notifications/README.md#mocking-webpush).
- **`auto_now_add` fields**: use `.update()` after creation to backdate `created_at` (e.g. `activity.tests.test_tasks._backdate`).
- **`make_user` / `make_superuser` unique names**: both fixtures use an `itertools.count` counter to generate unique `testuser_N` / `testsuperuser_N` usernames when none is passed. Pass an explicit `username=` when the test depends on a specific name.
- **Reset-password rate limit in tests**: rate-limited per email address (case-normalised). A second request for the same address within the window returns 429; different addresses are independent. Use distinct emails for parallel reset-flow tests.
- **`AccessRight` for listing annotations**: `list_annotations` calls `can_read_object` on the parent object — the recording author must have an explicit `AccessRight` row (not auto-granted by `baker.make`).
- **Route matrix**: a new route, or a change in what a caller gets, fails [epicurrents/tests/test_route_matrix.py](epicurrents/tests/test_route_matrix.py) until its tables are regenerated and the diff is committed with the change, as [its README](epicurrents/tests/route_matrix/README.md) describes.
- **Adding a new test file**: create `<app>/tests/test_<topic>.py` (the directory and `__init__.py` already exist for every app).
- **Shell scripts**: the dry-run harness for the scripts under [scripts/](scripts/), the packager test rules and the shell linter are described in [docs/agent-rules/infrastructure.md](docs/agent-rules/infrastructure.md#testing-shell-scripts).
