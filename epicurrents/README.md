# epicurrents

The platform's core app. Owns the access-control model that every other app builds on, the request-logging middleware that wires audit signals, the project loader that activates per-deployment customisation, the settings module, and the management commands for bootstrapping and lifecycle work.

There are no domain endpoints here — no recordings, no annotations, no library. The only HTTP surface is a one-route health endpoint. Everything else is plumbing other apps depend on.

## Permissions

The permission system is the load-bearing piece of this app. Three layers compose to answer "can `user` do `X` to `obj`?":

1. **`AccessRight` rows** — generic, per-object grants stored in `epicurrents_accessright`. One row per `(content_type, object_id, target)` grant, enforced by three partial unique constraints (one per user target, group target, and `(federated_peer, remote_user_id)` pair; share-token rows are covered by the token's global uniqueness).
2. **Permission functions** in [permissions.py](permissions.py) — `can_read_object`, `can_write_object`, `can_modify_object`, `can_annotate_object` plus their `ensure_*` exception-raising counterparts. Endpoints call these; they never query `AccessRight` directly.
3. **Permission extensions** registered via `register_read_permission_extension` — checked only when no direct `AccessRight` row matches. Library uses this to grant read access via Dataset membership.

Above the three grant layers sits their restrictive counterpart: **read-visibility gates** registered via `register_read_visibility_gate(model_label, gate)`. A gate receives `(user, obj, share_token)` and returns `True` when the object must be treated as invisible to that caller; the resolver consults gates after the superuser fast-path and before any grant, so no `AccessRight` row or extension can surface an object its model's gate hides. The federated resolver consults the same gates with `user=None`, which a gate must treat as a fully unprivileged caller. Recordings register the only core gate ([recordings/permissions.py](../recordings/permissions.py)): FAILED recordings are hidden from everyone but the author, trashed recordings from every caller. Register gates from `AppConfig.ready()`; registration is idempotent.

### `AccessRight` model

Generic FK to the target object (`content_type` + `object_id`), with exactly one of four target types per row:

| Target type | Field | Used for |
|---|---|---|
| Local user | `access_target` | Direct share between two users on this instance. |
| Local group | `access_target_group` | Share with everyone in a Django group. |
| Public share token | `public_share_token` | Unauthenticated read access via a URL containing the token. Token rows are always `can_write=False`, `can_share=False`, `can_annotate=False`. The token is generated server-side by [share_tokens.py](share_tokens.py) (32 random bytes) and never taken from a client; its value is served in an access listing only to a caller who could have conferred the row. `manage.py weak_share_tokens` lists the tokens shorter than a generated one, typed before generation was enforced or made by a project without `new_share_token()`. The audit trail withholds the value, so a rollback cannot restore a deleted link. |
| Federated peer | `federated_peer` (+ optional `remote_user_id`) | Grant to a trusted remote instance. `remote_user_id=""` is a wildcard for any authenticated user from that peer. |

The four-way disjunction is enforced by `access_right_exactly_one_target` (`CheckConstraint`). A second check, `access_right_requires_some_permission`, requires at least one of `can_read` / `can_write` / `can_share` to be set. A third, `access_right_annotate_needs_account`, keeps `can_annotate` off token and peer rows: an annotation is attributed to an account on this instance, and neither names one. Per-target uniqueness is enforced by three partial `UniqueConstraint` rows (`access_right_unique_user_target`, `access_right_unique_group_target`, `access_right_unique_federated_target`), so granting the same target twice on one object is a constraint violation — the grant endpoints answer it with 409 before the database has to.

Permission booleans:

| Flag | Default | Effect |
|---|---|---|
| `can_read` | `True` | List + view + download. |
| `can_write` | `False` | Modify fields the author can modify, soft-delete. |
| `can_share` | `False` | Create new `AccessRight` rows that re-share this object. |
| `can_annotate` | `False` | Add annotations of one's own to the object, for a caller who can also read it. User and group rows only. |
| `apply_middleware` | `True` | Pipe EDF/BDF content through the configured pipeline when serving downloads. An explicit `False` grants the raw file. No effect on the object's author, superusers, or non-EDF files: a grant the author reads their own object by resolves raw whatever its row says, so the row an upload writes for them states no terms. |

Other fields:

| Field | Notes |
|---|---|
| `access_giver` | The user who granted this right. Cascades on user delete. A row stands only while its giver may share the object; see [standing rows](#standing-rows). |
| `expires_at` | Optional. Expired rows are filtered out by `AccessRight.objects.active()` and hard-deleted on a 6-hourly schedule by `purge_expired_access_rights` ([tasks.py](tasks.py)). |
| `assessment_reference`, `assessment_date` | The sharer's documented contextual assessment for this grant, where one exists: a reference (an identifier or a URL) and the date it was made or last re-run, set together or not at all (`access_right_assessment_dated`). The platform holds the finding beside the grant and reports when it is due for re-checking; it never makes it. Served to the row's giver, the object's author and superusers, and as `null` to everyone else, so a grantee cannot tell whether one exists. Exported under the grants a subject gave and scrubbed with their account; see [assessment.py](assessment.py) and `grant_assessments` below. The guidelines name no reference vocabulary, so the field is free text; the SPA prefixes it with the kind of document (a written contextual assessment, a DPIA, a data-sharing agreement with a re-identification prohibition, or a published dataset's own anonymity statement, which a sharer adopts as their finding for a recipient who could fetch the same data from the publisher; the four kinds the guidelines let one deduce). |
| `include_media` | Federated rows only: the giver's acknowledgement that media files reach the peer unchanged. A direct federated row on a media file conveys it only with the flag, and a federated row on a dataset conveys the dataset's media members only with it. Local rows ignore it. See federated read access under [Permissions](#permissions). |
| `created_at`, `modified_at` | Standard timestamps. |

`AccessRight` rows are cleaned up when their target object is hard-deleted via reverse `GenericRelation` declarations on every target model (`Recording`, `Collection`, `Dataset`, plus any project-plugin model that wants to be accessible). New target-capable models must declare `access_rights = GenericRelation("epicurrents.AccessRight")` to participate. See [Cross-cutting rules → GenericFK target cascade pattern](../docs/agent-rules/cross-cutting-rules.md#genericfk-target-cascade-pattern) for the full rule.

### Permission functions

All four are in [permissions.py](permissions.py). Each returns `bool`; the `ensure_*` variants raise `HttpError(403)` instead.

| Function | Grants when |
|---|---|
| `can_read_object(user, obj, share_token=None)` | Superuser, **or** — provided no read-visibility gate hides the object from this caller — an active `AccessRight` with `can_read=True` matching the user / one of their groups / the supplied token, **or** a registered read-permission extension returns truthy. |
| `can_write_object(user, obj)` | Superuser, **or** object author, **or** an active, standing `AccessRight` conveying `can_write` to the user / one of their groups. **Never** granted via share token or extension. |
| `can_modify_object(user, obj, author_field="author")` | Superuser or object author only. Used for endpoints where authorship alone matters (e.g. updating one's own annotation). |
| `can_annotate_object(user, obj)` | Superuser, **or** object author, **or** a caller who can read the object and holds an active, standing `can_annotate` or `can_write` on it, **or** who can read it and whom a registered annotate-permission extension answers for. Required for annotation creation. **Never** granted via share token. |

Annotating is a right apart from reading and from writing: a sharer can let someone add observations without letting them change the recording, and let someone read without letting them add any. The right covers adding annotations. Changing or deleting one requires `can_modify_object` against the annotation itself, so its author keeps that after the right on the object is withdrawn. A grant surface that receives `can_annotate` stores `can_read` with it, as it does for `can_write`.

### `ReadAccessTerms`

`can_read_object` returns a bool. When the caller needs the underlying `AccessRight.apply_middleware` flag too (for choosing whether to pipe an EDF file through the middleware pipeline), use `get_read_access_result` instead:

```python
result = get_read_access_result(user, recording, share_token=token)
if not result.granted:
    raise HttpError(403)
if result.apply_middleware:
    # serve through the EDF middleware pipeline
else:
    # serve raw bytes
```

`ReadAccessTerms.__bool__` returns `granted`, so `if result:` works the same as `if result.granted:`.

Every grant states its terms: `ReadAccessTerms(granted=True)` without `apply_middleware` raises `TypeError`, because terms that reached a caller unstated are how an attachment's read came out raw (review finding 0a-01). A denial may leave the flag out and carries `True`. Direct-match reads return whatever `apply_middleware` is on the matching row; an extension returns the terms of the row it inherits from.

### Resolution order

`get_read_access_result` checks in this order; the first match wins:

1. Superuser → granted raw (`apply_middleware=False`). Gates are not consulted, so a superuser reaches trashed and FAILED recordings here; the routes hide those themselves.
2. Read-visibility gates → `granted=False` when any gate hides the object from this caller. A trashed recording, media file or DICOM study is hidden from every grant this way.
3. Direct `AccessRight` query matching user, group, or supplied share token, among the rows that stand. Returns the matching row's `apply_middleware`, held at `True` where its giver reads the object de-identified.
4. Registered extensions in registration order (see below), on the terms each returns. A bare `True` grants de-identified read. The first extension to grant decides, so with `library` installed before `media` a raw dataset grant on a media file wins over the de-identified terms of its parent; the federated resolver instead lets a de-identifying grant win a tie.
5. The last word on what step 3 or 4 granted (`_refused_under_terms`): the object's own author reads raw whatever the terms say, and a terms refusal, below, denies anyone else whose terms carry `apply_middleware`.

Within step 3, a caller can match through several targets at once — their own user row plus group rows, or a group row plus a presented share token. Per-target uniqueness caps each target at one row, and the query orders the survivors so the winner is defined rather than creation-order accident, in two tiers. The caller's direct user row wins outright, whatever its `apply_middleware` — the same [explicit-grants-win rule](#gotchas) that lets a direct row beat a more-sanitizing extension grant. Among the remaining group and token rows, the de-identifying row (`apply_middleware=True`) wins, so within that tier an ambiguous overlap never serves raw bytes a stricter grant would have sanitized.

The early-return on step 3 is important: if a direct row matches and has `apply_middleware=False`, extensions are not consulted even if they would have granted middleware-piped access. This is intentional — explicit grants win.

### Standing rows

A row is its giver's decision, and it lasts only as long as the giver's right to make it. A row given by the object's author or a superuser stands while it is active. A row given by anyone else, a delegate holding `can_share` through rows of their own, stands only while a standing `can_share` row and a standing `can_read` row on the object reach that giver, as a user or through a group. The least set closed under that rule is taken, so a chain of delegations holds only back to an unrestricted giver, and two delegates who granted each other keep nothing once the rows that reached them from outside are gone. Revoking a delegate, taking `can_share` from them, removing them from the group that carried it, letting their row expire or demoting them from superuser ends everything they gave at the next request; giving them the right again brings it back. A lapsed row is as if it were not there, so another row that reaches the caller decides: where the author also grants the caller's group raw, a reader whose own de-identified row lapses reads raw by that group row, as they would had the row been revoked. A standing delegated row conveys no more than its giver holds now: its read is served de-identified where the giver reads the object de-identified (their own user row's terms, else de-identified where any group read row reaching them is), and its write and its right to annotate each hold only while the giver holds a standing row with the same flag. Holding write does not entitle a delegate to confer `can_annotate`: write on a dataset reaches none of its members, where the right to annotate reaches them all. Dataset memberships follow the same rule through their adder ([library/README.md → Datasets](../library/README.md#datasets)).

It is decided at read time in [permissions.py](permissions.py): `settle_rows(content_type, rows)` takes the rows a resolver found for a caller and returns what each standing one conveys, a `RowEffect`. Rows from the author or a superuser are settled with no further query where the caller passes the objects' authors (`authors=`), and one query for them where it does not; the rest go through `standing_row_effects`, three queries for any number of objects. A model with no `author_id` field is outside the rule: each of its rows conveys its own flags. Deactivating an account (`is_active=False`) takes nothing away: its grants and the dataset memberships it added keep conveying until they are revoked, as an author's grants do (`conferrable_rights` and `settle_rows` do not read `is_active`). That is a ruling (2026-12-21), not an oversight; lapsing a deactivated delegate's grants would be the place to tighten it. A row a project writes with a giver who is neither the author nor a superuser and may not share the object conveys nothing, which is why a workflow writes its grants with [`give_access`](#permissions). Every resolver reads rows through it: the local and federated read resolvers and their batch forms, `can_write_object`, `can_annotate_object`, the dataset extension and its federated pair, `conferrable_rights` and `standing_delegations` in [granting.py](granting.py), the dataset manager check and the rollback permission. A lapsed row stays in the access listings so its manager can remove it, `explain_access` names it, and `overcap_grants` lists it as `giver_may_not_share`. Code that reads `AccessRight` rows to decide access settles them the same way. A listing prefilter (`get_read_candidate_parts`, the change listing's candidate arms) may keep a lapsed row's object; the per-object decision that follows drops it.

### Federated read access

`get_federated_read_access_result(peer, remote_user_id, obj)` is the federation analogue: matches `AccessRight` rows where `federated_peer` equals the peer and `remote_user_id` is blank (wildcard) or matches exactly. When both a wildcard row and an exact-user row stand, the exact row's terms win; a lapsed exact row leaves the wildcard to answer. There is no superuser/author fast path for federated callers — peers are always governed by explicit grants. Gates and terms refusals apply with no user. A model registered with `register_federated_media_model` (the media app registers `media.mediafile`) is reached only through a row with `include_media`, direct or on a dataset, since no pass de-identifies it. See [federation/README.md](../federation/README.md).

### Permission extensions

```python
# In your app's ready():
from epicurrents.permissions import register_read_permission_extension


def can_read_via_my_rule(user, obj, share_token=None):
    # return bool or ReadAccessTerms
    ...


register_read_permission_extension(can_read_via_my_rule, candidate_ids=my_rule_candidate_ids, batch=my_rule_batch)
```

Extensions are only consulted when no direct `AccessRight` row matches. Each callable receives `(user, obj, share_token)` and may return:

- `False` / `None` → no opinion, fall through to the next extension.
- `ReadAccessTerms(granted=True, apply_middleware=...)` → grant on the stated terms. This is the form to return: dataset membership carries `apply_middleware` from the dataset's `AccessRight`, held de-identified where the member's adder reads it so and conveying nothing once the adder may no longer share it ([library/README.md → Permission extensions](../library/README.md#permission-extensions)), and the media and DICOM attachment extensions carry the terms the caller reads the parent on.
- `True` → grant de-identified (`apply_middleware=True`). An extension conveys raw read only by returning terms that say so, because a project rule that grants with a bare `True` would otherwise be the most permissive grant on the platform (review finding 5e-07). The batch resolver, the federated resolver and its listing, and `explain_access` read an answer through the same function, `_extension_terms`, so none of them can read it differently.

An extension is asked about objects of every model, so one that grants a single model tests `isinstance` first.

A read extension conveys reading alone. `register_annotate_permission_extension(checker)` registers a route by which the right to annotate reaches an object, `checker(user, obj) -> bool`, asked only once the caller is known to read the object. The library registers one for dataset members, and the media app and the DICOM plugin one each for what is attached to a parent.

`candidate_ids=` is the extension's answer for a listing: `candidate_ids(user, content_type)` returns the ids of that model it could grant the user (a superset is fine) or `None` when it cannot say. It answers with a set, or with a one-column queryset of the ids as text when they can number in the thousands, as dataset membership's do: `read_candidate_filter` puts a queryset into the listing's own query as a subquery, so no id list is read out and sent back. `get_read_candidate_ids` merges the answers with the user's direct rows into a set, and a listing narrows its rows by them before each row is decided. An extension answering `None` for a model puts every listing of that model back on a check of each row, which for the recording listing is several queries per recording in the deployment. One registered without `candidate_ids` does that to every listing, whichever model it grants, and `manage.py check` names it (`epicurrents.W040`). An extension that grants only its own model answers `set()` for any other, as the attachment extensions do; for their own model they answer with `attached_read_candidate_ids` in [attachments.py](attachments.py), which narrows by each parent type's candidates and keeps every row on a parent type it cannot narrow, another attachment for one.

`batch=` is the extension's answer for a page of loaded objects: `batch(caller, objects)` returns the terms it grants a `ReadCaller` on objects of one model, keyed by object id, leaving out what it does not grant. `get_read_access_results` asks it once where it would otherwise call the extension for each object, so it has to grant what the extension grants, on the same terms, and the extension's tests assert that with `assert_batch_read_parity` from [tests/read_parity.py](tests/read_parity.py). One registered without a batch form is still answered for correctly, at its per-object cost for every row of every page, and `manage.py check` names it (`epicurrents.W041`). The form is asked about every model, as the extension is, so one that grants only its own model returns an empty mapping for any other before it runs a query.

Registration is idempotent. The core production registration lives in [library/apps.py](../library/apps.py): `can_read_via_dataset` (dataset membership). Project plugins can register their own from `apps.py`.

To see which step of the resolver answers for a concrete (object, caller) pair — superuser fast-path, author shortcut, direct row with its `apply_middleware` value, or a named extension — run `manage.py explain_access <app.model> <pk> [username] [--share-token ...]`. Read-only; it mirrors the resolver's order and reports the first step that grants.

Three registry-wide contract tests back the permission surface: [tests/test_api_auth_sweep.py](tests/test_api_auth_sweep.py) walks every mounted Ninja operation of the platform and its plugins and fails any route without a recognised authentication shape or a reviewed allowlist entry, and [tests/test_access_matrix.py](tests/test_access_matrix.py) pins the cross-cutting outcomes (FAILED-hidden, soft-delete hiding, author-private nulls, sanitised bytes for middleware grants) as one caller × state × route table. Adding a route means the sweep sees it automatically; adding a caller class or surface means adding its row to the matrix. [tests/test_route_matrix.py](tests/test_route_matrix.py) walks the same operations and sends each as 14 caller classes in six object states against the tables in [tests/route_matrix/expected/](tests/route_matrix/expected/), so a new route fails until its rows are generated and reviewed, and a change in what any caller can do shows up as a table diff. See [tests/route_matrix/README.md](tests/route_matrix/README.md). The sweep leaves the active project's routes out, because platform code can neither name the helpers that authenticate for a project's views nor say why one of its endpoints is public: a project sweeps its own routes with the walker in [tests/auth_sweep.py](tests/auth_sweep.py) against an allowlist it keeps. The same module has three sweeps for what an authentication shape does not show: `credentials_unstated`, `annotation_text_questions` and `logins_open_to_forms`; see [Credentials of a project's own](../docs/agent-rules/cross-cutting-rules.md#credentials-of-a-projects-own).

### Terms refusals

`register_terms_refusal(model_label, refuses)` registers `refuses(obj) -> bool`, True for an object that holds what the de-identifying pipeline exists to withhold and that no pipeline applies to. Once `get_read_access_result` has found a grant, a direct row or an extension's, it denies the read when the grant's terms carry `apply_middleware` and a rule for the object's model refuses it. A proxy or multi-table subclass of a registered model is held to the model's rules. The object's author reads it raw, since `apply_middleware` has no effect on the author, and superusers never reach it. The dicom plugin registers a study stored without its header pass, so a de-identifying grant on such a study conveys nothing however it is reached. The per-object federated resolver consults it too, with no user, so a peer under a de-identifying grant is refused such an object; the federated batch form does not, so a model that registers one must still not be listed to peers. Contract tests in [tests/test_permissions.py](tests/test_permissions.py) (`TestTermsRefusal`).

A listing that has to leave out what a refusal denies, before it pages, cannot ask per row. `get_direct_read_terms(user, content_type, object_ids, share_token=None)` answers the direct-row step for many objects in one query, with the targets, expiry and ranking of the per-object check, and leaves an object without a direct row out of its answer; the library's dataset item listing uses it to decide a withheld member by the caller's own row before the dataset's terms ([library/README.md → Member types](../library/README.md#member-types)). It consults no gate, extension or refusal. `TestGetDirectReadTerms` holds it to the per-object answer.

`get_read_access_results(user, objects, share_token=None)` is the whole resolution for many objects: it takes saved, loaded instances of one model, refusing anything else with `ValueError`, and returns the terms the caller reads each on, keyed by object id, leaving out what they do not read. It runs the five steps of `get_read_access_result` in the same order, each over the objects the step before left undecided, with the direct rows read in one query. A gate or an extension answers for the batch through a batch form registered beside its per-object form, `hidden_ids(caller, objects) -> set[str]` on `register_read_visibility_gate` and `batch(caller, objects) -> Mapping[str, ReadAccessTerms]` on `register_read_permission_extension`, each taking a `ReadCaller` (the user, their group ids read once, the share token as presented). One registered without a batch form is asked through its per-object form for each object, so a missing form costs queries and never changes an answer. The library registers a batch form for the release gate and for dataset membership, and the media app and the dicom plugin one each for their attachment extension; the recording and dataset gates read fields of the row and need none. The per-object resolver is the reference. [tests/test_batch_read_parity.py](tests/test_batch_read_parity.py) asserts the two agree for every caller of the access matrix over recordings and datasets covering each rule, and an app that registers a batch form adds its own cases with `assert_batch_read_parity` from [tests/read_parity.py](tests/read_parity.py).

A listing decides its rows through the batch resolver with the three helpers in [listings.py](listings.py). `narrow_to_candidates(user, queryset)` filters a model's queryset to the caller's own rows and their read candidates inside the database, and returns it unchanged when an extension cannot name its candidates. `read_page(rows, readable, offset=, limit=)` reads the rows `READ_PAGE_CHUNK` (200) at a time, asks `readable` which of a chunk pass, and counts the offset and the limit over those, so a row that is dropped never shortens a page and a chunk past the page is never read; `iter_readable` is the same walk as a generator, for a listing that filters further before it counts. `readable_keys(user, objects)` is the usual `readable`: the caller's own objects and those the resolver grants. A listing with a rule of its own wraps it, as the recording listing does to hide FAILED uploads, and one where authorship alone grants nothing passes `authored=False`, as the media listing does. The recording, media, dataset and catalogue listings and the library's item listings and tag reach are written this way; the surfaces still on a batch form of their own are listed in [ROADMAP.md](../ROADMAP.md). [tests/test_listings.py](tests/test_listings.py) covers the helpers, and each listing pins a query count that grows neither with the rows the caller cannot read nor with those they can.

**Listing cursors.** A listing ordered newest first pages by position with [cursors.py](cursors.py): `resume_newest_first(queryset, scope=, user=, cursor=)` orders by `created_at` and primary key, both descending, and starts after the row the cursor names, and `cut_page(rows, limit=, scope=, user=)` returns the page and the cursor for what follows, null when nothing does. The endpoint answers `{"items": [...], "next_cursor": ...}` and takes the cursor back as `?cursor=`. A page costs its own rows however deep it lies, and a row written or removed between two requests neither repeats nor hides another. The token is the position encrypted under a key derived from `SECRET_KEY`, since the position is a creation time and a primary key and several listings serve neither; it names the listing and the caller it was issued for and raises `InvalidCursor` anywhere else, which an endpoint answers with 400. Rotating `SECRET_KEY` invalidates outstanding cursors, and a client starts its walk again. `cut_page` reads one row past the page, after any per-row decision, so it composes with `iter_readable`: the change-log listing and the annotation lists page this way. A listing ordered by anything else encodes its own position with `encode_cursor` and `decode_cursor`. A listing that reads its own rows a chunk at a time continues from the last row of each with `newest_first_after`. [tests/test_cursors.py](tests/test_cursors.py).

### Attachments

[attachments.py](attachments.py) lists the objects attached to a recording the same way whatever they are. An owning app registers its type from `ready()` with `register_attachment_type(AttachmentType(...))`: the model, which carries `attachment_content_type` / `attachment_object_id`, which rows are live, how an item is described (public hash, grantee-visible name, a `details` map for opening it), the pass the platform applied (`platform_pass`) and whether its serving endpoints take a share token. The media app registers `mediafile`, the dicom plugin `dicomstudy`. `attachments_of(parents, user, share_token)` decides the rows of each type a chunk at a time through `get_read_access_results`, as `can_read_object` decides each, so every type's own attachment extension stays in charge and the listing costs a fixed number of queries for each type. It names each item's parent by the public key the caller gave it, never the primary key. A type whose endpoints take no share token is decided without the token: skipped for a caller with no session, and listed to a signed-in caller only where their own access reaches it. Registering a key again for the same model has no effect; a second model under one key raises. The endpoint is the recordings app's [attachments listing](../recordings/README.md#attachments). `attached_read_candidate_ids(user, rows)` is the listing answer an attachment type's read extension registers as `candidate_ids`: the rows whose parent is a candidate of its own type or authored by the user, as a queryset, with every row kept on a parent type that cannot name its candidates or is itself a registered attachment type, which would ask for its own attachments' candidates in turn. `attached_parent_terms(caller, objects)` is the part their `batch` forms share: it loads the parents of a batch of attached objects, one query for each parent type, decides them through `get_read_access_results` and returns each object's parent with the terms the caller reads it on, leaving the rules that read the parent or the object to the extension.

An attachment's content is its submitter's responsibility. A biosignal recording is de-identified by the platform; an attachment is not, and `platform_pass` records what was done to one, never an assurance a reader can rely on.

### Giving access from code

A project's workflow that lets people into an object writes the grant with `give_access` from [granting.py](granting.py), not with `AccessRight.objects.create`. A row written directly is accepted whoever its giver is, so a workflow whose giver may not share the object completes without error and every reader it let in gets a 403.

```python
from epicurrents.granting import GrantRefused, give_access

try:
    give_access(instructor, dataset, target=account, apply_middleware=True, expires_at=session.close_at)
except GrantRefused as refusal:
    raise HttpError(409, "This dataset cannot be shared with the session") from refusal
```

The grant always reads; `can_write`, `can_share` and `can_annotate` are off unless given. `apply_middleware` and `expires_at` have no default, so whether the reader gets the raw file and until when is written where the grant is made. The giver is held to the cap the grant endpoints apply. `GrantRefused.reason` says which condition failed; the reasons are listed in the function's docstring.

- **One row per target.** A target that already holds a row is refused with `already_granted`. To renew or change a grant the workflow gave earlier, pass that row as `replacing=`: it takes the new terms in full, and loses its contextual assessment if the giver or `apply_middleware` changes. The author's own row cannot be given an end. A delegate can replace only a row they gave, and cannot end or turn raw one that they could not revoke because it keeps somebody's access de-identified.
- **A target's own row decides their terms.** Giving a de-identified row to somebody who reads the object raw through a group makes them read it de-identified.
- **A share guard refuses it.** The workflow that holds the object passes `held_by_caller=True` for the people it lets in, and to replace a grant it registered as held.
- **It checks the giver, once.** Whether the object can be read at all, after a failed ingest or behind a release gate, is not looked at. A grant from a delegate lapses when they lose the right to share, like any other; `overcap_grants` lists those.
- **The verb is the caller's.** The row is in the change log of the activity in scope. A command or task opens one with `with_system_activity`.

Share tokens and peer grants have rules of their own: `new_share_token()` for the first, the federation service for the second.

### Share guards and held grants

Two registries in [granting.py](granting.py) let a workflow keep an object between the parties it names. `register_share_guard(model_label, guard)` registers `guard(obj) -> str | None`; every endpoint that adds an object to a dataset, including a dataset created around recordings and a collection export, calls `share_refusal(obj)` first and answers 409 with the reason, and the dataset resolvers ask the guards again at every read, so a member already in a dataset when the workflow takes hold of it stops conveying (`share_refused_ids`). Grants on a recording are written at upload only, so the guard covers the one route that would carry an existing recording further. `register_held_grants(source)` registers `source(rights) -> set[int]`, the grant rows a workflow issued and revokes itself; the recording access listing leaves them out and the assessment and revocation routes answer 404 for them, since what the row would show the object's author is the grantee's username. A review workflow's claim registers both: a recording sent for review takes no dataset membership, and its claim grant is the project's to list.

## Middleware

`ApiActivityLoggingMiddleware` in [middleware.py](middleware.py) creates an `Activity` row on entry to every API request, stores the user and Activity in ContextVars, and fills in `status_code` plus `target_object_id` (extracted from URL kwargs) on exit. The signal handlers in [activity/signals.py](../activity/signals.py) read those ContextVars to attach `ObjectChangeLog` entries to the current request. See [activity/README.md](../activity/README.md) for the full picture.

The middleware also populates `Activity.project` from `EPICURRENTS_PROJECT` when the request path contains `/project/api/`, which lets the audit layer filter changes by project after the active project has been switched.

**What counts as an "API request"** is decided by `_API_PATH_RE` — a regex matching `/api/v<N>/...` (core / user / activity / notifications / library / federation) and `/<app>/api/v<N>/...` (annotations / compute / recordings / the active project). The matcher is the **load-bearing path-classification decision** in this app; mis-classifying silently strips the audit trail off every endpoint mounted under the affected prefix. Two contract tests backstop it: [`tests/test_middleware_path_recognition.py`](tests/test_middleware_path_recognition.py) walks `urlpatterns` and asserts every mounted `api/v<N>/` path matches the regex, and [`tests/test_middleware_audit_trail.py`](tests/test_middleware_audit_trail.py) makes a real request to each API mount and asserts the `Activity` row appears. AGENTS.md → *Load-bearing files* records the convention.

`ApiThrottleMiddleware` runs just before the audit middleware (and after `AuthenticationMiddleware` / `SessionMiddleware`, whose state it reads) and rejects API requests that exceed a per-identity request-rate ceiling. The logic lives in [throttle.py](throttle.py): a signed-in caller is counted per account alone, so a NAT'd shared-egress group is throttled per identity rather than per address; anyone else is counted against the client IP always (an IPv6 client by its /64), and in addition against the `share_token` they present from that IP and the session they hold where the server holds it. The token and a cookie are values the caller picks, so keying on them alone gave a fresh budget per request (0a-02), and a token counted across addresses would let one client spend a public link's budget for all its readers. The path matcher is the audit middleware's `_API_PATH_RE`, so plugin mounts are throttled too (0a-03). It runs before the audit middleware so a throttled flood creates no `Activity` rows, and it [fails open](#gotchas) — a cache outage lets requests through rather than erroring the API. See [docs/operations.md → API rate limiting](../docs/operations.md#api-rate-limiting) for the operator-facing tuning.

`AnonymousUploadMiddleware` in [upload_guard.py](upload_guard.py) answers 401 to a multipart body over `DATA_UPLOAD_MAX_MEMORY_SIZE` from a caller without a session, before anything reads it. Ninja resolves a view's `File(...)` parameters before the view authenticates the caller, so an upload route would otherwise write the body to disk first. It covers every path, so a project's upload route needs nothing of its own; a smaller anonymous body still reaches the route. A route that authenticates by a token rather than a session is anonymous to the middleware, so it takes uploads up to that size only.

## Limiting wrong codes

A project route that lets a caller in on a short code, with no account behind it, uses `FailedCodeLimit` from [code_limit.py](code_limit.py). The request throttle is no protection there: it allows an address without an account 1,000 requests a minute, because a class or a hospital can share one.

```python
_JOIN_CODES = FailedCodeLimit("myproject.join")


def join(request, code: str):
    _JOIN_CODES.check(request)
    session = Session.objects.filter(code=code).first()
    if session is None:
        _JOIN_CODES.record_failure(request)
        raise HttpError(404, "No such code")
```

The limit is 100 wrong codes per address in 10 minutes unless the route says otherwise, and an address over it gets 429 until the 10 minutes from its first wrong code are over. Only wrong codes count, so any number of people behind one address can join with the right one. An address over the limit is refused with the right code too, and a right code clears nothing: either would help a guesser. Reaching the limit is logged once as `auth.code_lockout`.

- **Every route that says whether a code exists shares one scope.** A second route with its own limit, or none, is a second budget.
- **The code still has to be long.** An attacker with many addresses has the limit many times over, and every code in use is another one to hit. Eight random characters out of 32 leave room for both; six digits do not.
- **Only the routes that take a new visitor's code check it.** Someone already let in is known by their session or token. A page that keeps polling with a code that has expired counts as wrong codes and can use up the limit for its whole network.
- **`TRUSTED_PROXIES` has to name every proxy.** Behind an unlisted one all callers share its address, and one person guessing stops everybody from joining.
- **It needs the shared cache.** The production settings' Redis is one count for all workers; the in-memory cache of the development settings is one per process. A cache error fails the request, as at login, where the request throttle lets it through.

## Versioning and the platform pin

The platform version lives in [version.py](version.py) as `__version__`, re-exported as `epicurrents.__version__`. It is [semantic](https://semver.org): a release tags that exact value as `v<version>`. Releases are plain `MAJOR.MINOR.PATCH` — pre-release and build metadata are part of semver but are rejected rather than half-supported, because their precedence rules are subtle and nothing needs them yet.

### Below 1.0

The platform is on `0.x`, which is semver's provision for initial development and is a statement about the surface below, not about the code: it is feature-complete, but the extension points a project builds on are still moving. The number goes to 1.0 when they stop.

**The consequence is that the breaking bump is the minor, not the major.** `0.1 → 0.2` is allowed to break anything; `0.1.0 → 0.1.7` is not. So a cap is the next *minor* — `>=0.1,<0.2` — and a cap of `<1` would silently admit every breaking release there is. `compatible_range()` in [version.py](version.py) encodes that rule and the check's hint reads it from there, so the two cannot disagree. From 1.0 onwards it returns the familiar `>=1.4,<2`.

The module imports nothing but `re`. `epicurrents/__init__.py` imports the Celery app, so a version read through the package drags Celery in, and the readers include a system check that runs before most of Django is up.

### What a major version promises

A version is only worth the scope it covers, and this one is deliberately narrower than the codebase. A number promising compatibility across every module would have to bump its major on nearly every change, which promises nothing.

Covered — a breaking change to any of these bumps the major:

- The four permission functions, `register_read_permission_extension` and `register_annotate_permission_extension`.
- The pipeline, converter, CSV-subconverter and conversion-hook registries, and the settings keys that configure them.
- The EDF middleware ABCs in [federation/middleware.py](../federation/middleware.py) and `build_header` / `recordings.testing` in [recordings](../recordings/README.md).
- The audit recorders in [activity/audit.py](../activity/audit.py) and `with_system_activity`, which cross-cutting rules require projects to call directly.
- The annotation-export registries `register_export_extension` and `register_export_row_source` in [annotations/export.py](../annotations/export.py).
- The AppConfig contract a project or plugin implements: `requires_platform`, `plugin_url_namespace`, `requires`.
- The URL mount points (`/project/api/v1/`, `/project/<name>/`, `/plugin/<name>/`).
- Core model names and their identity fields, which project foreign keys point at.
- `new_share_token()` in [share_tokens.py](share_tokens.py), the one way to make a share token. Nothing in `AccessRight` makes one, so a project that writes token rows itself calls it; a row it fills with a token of its own making is listed by `weak_share_tokens` when it is shorter than a generated one.
- `give_access` and `GrantRefused` in [granting.py](granting.py), its arguments and the `reason` values: how a project [gives access from code](#permissions).
- `FailedCodeLimit` in [code_limit.py](code_limit.py), its `check` and `record_failure`: a [limit on wrong codes](#limiting-wrong-codes) for a route that lets a caller in on a code alone.
- The `Recording.status` values and what each means, which projects filter on, and the post-ingest lifecycle's extension points: `register_reconstruction_stage` and its stage contract, `register_derive_job`, and `register_lifecycle_provider` ([recordings/README.md → Post-ingest lifecycle](../recordings/README.md#post-ingest-lifecycle)).

Not covered: everything else, including any name not documented as an extension point. The surface is expected to widen as more of it is written down; it is not expected to shrink.

The REST API is versioned separately in its own path segment and is not what this number tracks.

### Declaring a pin

A project or plugin states the range it was built against, on its `AppConfig`:

```python
class MyprojectConfig(AppConfig):
    name = "projects.myproject"
    label = "myproject"
    requires_platform = ">=0.1,<0.2"
```

The AppConfig rather than `settings.py`, because several plugins can be enabled at once and the settings merge replaces scalars — each loaded plugin would silently overwrite the last one's value. Every app config is its own declaration.

Clauses are comma-separated and ANDed, with `>=`, `>`, `<`, `<=`, `==`, `!=`. A version on the right may have one, two or three components and is padded with zeroes, so `<2` means `<2.0.0` and `>=1.4` means `>=1.4.0`. Note what that does to equality: `==1.4` is `==1.4.0` and matches no other patch release, so write a range to mean "any 1.4".

[checks.py](checks.py) verifies every declaration at `manage.py check`, which Django runs before `runserver` and before `migrate` — so a mismatched pair stops the stack coming up rather than being found by whatever it corrupts first. An unsatisfied pin is an error and blocks the boot; an absent one is a warning, because that is what every project written before this looked like and refusing to start over a missing declaration is a worse outage than the drift it guards against.

The pin **gates, it does not drive**. Nothing reads it to select a platform checkout. Do not downgrade a platform a deployment has already migrated: migrations are forward-only in practice, and the audit chain carries a `hash_key_version` and per-content-type chain state that an older platform will not verify.

## Settings architecture

Three modules under [settings/](settings/):

| Module | When | Source of `DEBUG`, `DATABASES`, security headers |
|---|---|---|
| `common.py` | Loaded by both modes | Defines defaults shared by development and production. Calls `apply_project_settings()` at the end to merge the active project's overrides. |
| `development.py` | `DJANGO_MODE=development` (or unset) | SQLite by default, Postgres if `DB_DEV_ENGINE=postgres`. `DEBUG=True`. |
| `production.py` | `DJANGO_MODE=production` (Docker default) | Postgres, `DEBUG=False`, HTTPS security headers, Redis cache, JSON logging to stdout. |
| `test_platform.py` | Selected via `pytest.ini` | In-memory SQLite, MD5 hasher, `CELERY_TASK_ALWAYS_EAGER=True`, locmem email, in-process cache. |

[`settings_mode.py`](settings_mode.py) picks the right module from `DJANGO_MODE`; `DJANGO_SETTINGS_MODULE` is a fallback when `DJANGO_MODE` is unset. Setting both with conflicting values emits a `RuntimeWarning` and `DJANGO_MODE` wins.

### Settings the core app consumes directly

| Variable | Default | Purpose |
|---|---|---|
| `EPICURRENTS_PROJECT` | `""` | Active project name. Read by `apply_project_settings` and the middleware. Must be set *before* the Django process starts. |
| `RECORDINGS_TRASH_RETENTION_DAYS` | `30` | Days before soft-deleted recordings are purged. |
| `RECORDINGS_MAX_UPLOAD_SIZE` | `2 GiB` | Hard cap on an uploaded recording, enforced by the upload view as it streams chunks to disk. |
| `DATA_UPLOAD_MAX_MEMORY_SIZE` | `10 MiB` | Django's ceiling on non-file request data held in memory. Unrelated to the recording cap despite the name — the multipart parser applies it to form fields only. Also the most a caller without a session may send as a multipart body; see [Middleware](#middleware). |
| `ACTIVITY_ARCHIVE_AFTER_DAYS` | `90` | `0` disables archive. |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` / `ADMIN_EMAIL` | `admin` / `admin` / `admin@epicurrents.local` | Bootstrap admin credentials used by `createadmin`. |
| `RECORDING_PIPELINES` | `{}` | Override / extend named ingest pipelines. See [recordings/README.md](../recordings/README.md). |
| `FEDERATION_*` | `""` | Federation key pair, instance URL, JWT TTL. See [federation/README.md](../federation/README.md). |
| `WEBPUSH_VAPID_*` | `""` | VAPID key pair for web push. See [notifications/README.md](../notifications/README.md). |
| `SESSION_CSRF_ENFORCED` | `True` (prod), `False` (dev) | Master switch for the `enforce_session_csrf` chokepoint in [auth.py](auth.py). |
| `API_THROTTLE_ENABLED` | `True` (prod), `False` (dev) | Master switch for the per-identity API request-rate throttle in [throttle.py](throttle.py). |
| `API_THROTTLE_RATE_DEFAULT` / `API_THROTTLE_RATE_UPLOAD` / `API_THROTTLE_IP_RATE` | `300` / `30` / `1000` (per minute) | Throttle ceilings. `API_THROTTLE_RATES` and `API_THROTTLE_SCOPE_MAP` carry the full scope structure; see [docs/operations.md → API rate limiting](../docs/operations.md#api-rate-limiting). |
| `DISABLE_NO_STORE_HEADERS` | `False` | PHI hygiene: `SecurityHeadersMiddleware` sets `Cache-Control: no-store` on every response (via `setdefault`) unless this is set; non-PHI static assets opt back into caching themselves. See AGENTS.md → *PHI no-store caching*. |
| `ENABLE_PUBLIC_VIEWER` | `False` | Serves the standalone, auth-free viewer at `/viewer/<mode>`. See [Public viewer](#public-viewer). |
| `TEXT_HYGIENE_PATTERNS` | `{}` | Deployment-specific identifier patterns, kind → regular expression, added to the built-in heuristic in [text_hygiene.py](text_hygiene.py) that returns `warnings` beside every write of a grantee-visible label. A project settings module extends it (dict-merge); `manage.py check` refuses a pattern that does not compile. |
| `LIBRARY_TAG_CREATION_REQUIRES_STAFF` | `True` | Reserve tag creation for staff; see [library/README.md](../library/README.md#tag-reach). |
| `BACKUP_REMOTE_COMPACTION_DAYS` / `BACKUP_SNAPSHOT_MAX_AGE_DAYS` | `""` | The two terms of the backup horizon `.env` does not otherwise carry: the attested compaction interval of the append-only remote, and the age past which update.sh and the host agent remove a snapshot. With the `BACKUP_KEEP_*` retention and `BACKUP_INTERVAL`, which the borg service reads too, [backup_horizon.py](backup_horizon.py) computes how long every backup taken before a moment outlives it. See [docs/operations.md → The backup horizon](../docs/operations.md#the-backup-horizon). |
| `BACKUP_HORIZON_REQUIRED` | `False` | Set by a project that dates pooled files by the horizon. `manage.py check` then refuses a deployment whose horizon cannot be computed (`epicurrents.E030`); otherwise a remote without an attested compaction interval is a warning (`epicurrents.W030`). |
| `DIGEST_KEY` | `""` | The keyed-digest key, base64url, at least 32 bytes; see [Keyed digests](#keyed-digests). Generated by `init_env`. |
| `PUBLIC_VIEWER_MODES` | one `public` mode | Per-mode viewer lib + SETUP for the public viewer; project-overridable. See [Public viewer](#public-viewer). |

Project plugins extend the settings via `projects/<name>/settings.py`. The merge rules — list-append for `INSTALLED_APPS` / `MIDDLEWARE` / `RECORDING_CHANNEL_RULES` / a few other named lists, dict-merge for `CELERY_BEAT_SCHEDULE`, `RECORDING_CONVERTERS` and `TEXT_HYGIENE_PATTERNS`, replace for everything else — are defined in [project_loader.py](project_loader.py).

## Project loader

The project layer is designed for one active project per deployment. Switching projects is a development feature and is refused in production; see [project switching](#project-switching). Each switch stops the application services, renames live tables, runs migrations, and rebuilds the frontend; none of that is production-friendly.

[`project_loader.py`](project_loader.py) is what makes the project-plugin system work. It exposes:

- `get_active_project()` — returns `EPICURRENTS_PROJECT` (stripped) or `""`.
- `apply_project_settings(globals())` — called once from `common.py`. Validates that `projects/<name>/apps.py` exists, appends `projects.<name>` to `INSTALLED_APPS`, then merges the project's `settings.py` into the active globals using the rules above.
- `import_optional_module(dotted_path)` — imports a project's or plugin's `settings.py`, `urls.py` or `public_urls.py`, and returns `None` only when that file does not exist. A `ModuleNotFoundError` raised inside it propagates, so a missing dependency stops the process instead of dropping the project's settings or API.
- `get_project_state()` / `set_project_state()` — read/write `projects/.state.json`. The state file is only touched by the lifecycle management commands; the running Django server never reads it. A malformed state file (truncated write, manual edit that broke JSON) is not swallowed — `JSONDecodeError` propagates so corruption is loud.
- `archived_project_tables(name)` — the archived tables that belong to a project, with the names to restore them to. See [project switching](#project-switching).
- `rename_db_table(cursor, old, new)` — vendor-neutral `ALTER TABLE ... RENAME TO`. Identifier quoting goes through `connection.ops.quote_name`, not raw f-strings. Used by `activate_project` / `deactivate_project` to archive and restore project tables.
- `ARCHIVE_PREFIX` — the `_archived_` table-name prefix used by the three lifecycle commands. Defined here so the commands cannot drift apart on the value.

The whole project layer is invisible to runtime code paths — projects appear as ordinary Django apps once activated.

## Public viewer

A standalone, auth-free viewer page at `/viewer/<mode>` ([views.py](views.py) `public_viewer_view`), separate from the project SPA. It opens the viewer with no platform data, no auth, and no URL parameters — for demos, embedding, or a public landing viewer. Off unless `ENABLE_PUBLIC_VIEWER` is set; the view 404s when disabled even though the route is mounted.

The page sets its own `COOP: same-origin` + `COEP: require-corp`, so the document is cross-origin isolated and the viewer's SharedArrayBuffer memory manager works regardless of the site-wide `ENABLE_CROSS_ORIGIN_ISOLATION`. Same-origin viewer assets carry `CORP: same-origin` from the asset views.

The page also loads one piece of platform JavaScript, `/viewer/epicurrents-public-setup.js`, between its SETUP declaration and the viewer lib. It exists because a mode's `setup` is serialised with `json.dumps` and the viewer's source-localisation tool asks for its lead fields through a *provider function*, which no JSON value can express — without the script the tool reports every montage as unavailable, on a page that otherwise works. The SPA and the per-project viewer build supply the same provider by importing it; this is the third host, for the one surface that runs no platform code of its own. It is built by [vite.config.publicsetup.ts](../frontend/vite.config.publicsetup.ts) as the last step of `npm run build:viewer`, and a deployment whose bundles predate it serves a 404 for the tag and loads the page on the viewer's own defaults.

The provider is what forced the script into existence, but the setup it carries is not limited to it. The split with `PUBLIC_VIEWER_MODES` is by owner: [publicSetup.ts](../frontend/src/viewer/publicSetup.ts) holds what the *platform* decides about how the viewer behaves — the provider, the trend selection, the shared-memory request — and the mode holds what the *deployment* decides. A value a mode names wins over the script's default, so a deployment tuning trends does it from `PUBLIC_VIEWER_MODES` (`setup.modules.eeg.trends`) and the script supplies the rest.

Three keys stay on the Python side for reasons of their own. `containerId` pairs with the container element the page template renders. `pyodideAssetPath` names the tree the deploy step writes, so it comes from `PYODIDE_ASSET_PATH` rather than from a mode: `public_viewer_view` adds it to every mode's setup over anything the mode names, and `manage.py vendor_pyodide` reads the version back out of the same setting to decide what to download. A project that redefines the `public` mode therefore keeps it, and the SPA's viewer, which loads the same tree whatever the modes say, keeps an interpreter to load. `assetPath` is not configured at all — it is the directory the lib was loaded from, so `public_viewer_view` derives it from `lib_path` and a mode that points at a different build cannot half-move.

Since the page is auth-free, the provider's second source — the compute API — is unreachable from it. The provider treats 401 and 403 there as "nothing for this caller" rather than an error, so a montage missing from the static bundle reads as unavailable instead of offering a retry that cannot succeed.

The page's two inline scripts carry a nonce, because its setup is generated per request and cannot move to a file. `with_inline_scripts` in [csp.py](csp.py) makes the nonce and adds it to the policy of that one response; any other view that renders a script into its page uses it too, or the production policy refuses the script.

Each mode in `PUBLIC_VIEWER_MODES` names a viewer lib (`lib_path`) and the deployment's half of the `setup` object injected into the page; the lib is loaded as a classic-script UMD that sets `window.Epicurrents`. The bundle's filename comes from the mode's optional `lib_file`, because the two viewer builds name theirs differently: the builder edition copied into `/viewer/` emits `epicurrents-lib.umd.js`, while the per-project builds under `/viewer/<project>/` emit `epicurrents-lib.umd.cjs` — which is the default when a mode omits the key. The built-in `public` mode loads the builder edition at `/viewer/`. A project's `settings.py` can add a mode or override `public` through the settings dict-merge — e.g. pointing `lib_path` at its own `/viewer/<project>/` build so the public page carries the project's setups, montages and trend derivations, which the generic build does not. The route's mode segment is built from the configured keys, so only configured modes resolve.

## Viewer config overrides

A deployment can override viewer settings — `eeg.defaultMontage`, `eeg.trends.amplitude.epochLength`, any dotted-path settings field — without patching and rebuilding the viewer source. The effective configuration the frontend applies on launch is two layers merged, overrides winning:

- **Seed** — a viewer-config.json file in the active project's source directory. Read-only, ships with the project source (and its distribution bundle). A flat map of dotted-path field to value (`{"eeg.defaultMontage": "lon"}`). Absent, malformed, or non-object files resolve to an empty seed.
- **Overrides** — a `ViewerConfigOverride` row ([models.py](models.py)), keyed one-per-project, editable from the frontend. Same flat-map shape as the seed.

[`viewer_config.py`](viewer_config.py) exposes `load_viewer_config_seed(project)`, `get_project_overrides(project)`, and `get_effective_viewer_config()` (the merge for the active project). The frontend fetches the effective config and applies each entry through the viewer's interface-then-core `setFieldValue` fallback; an entry naming an unknown field is skipped with a console warning rather than failing the launch.

Write access is gated on **staff** (`is_staff` or `is_superuser`), not superuser. This is a deliberate departure from the platform's usual write→superuser rule: deployment operators who tune the viewer (e.g. course instructors) are staff but not superusers, and the override surface holds no PHI and is reversible. The departure is documented inline at the endpoint. Reads are open to any authenticated user, since the viewer applies the same config for everyone.

The staff editor dry-validates the overrides before saving. Since validity depends on the live settings tree (which spans both the interface and core layers and only exists after a viewer loads its modules), the editor launches a hidden, data-less viewer instance and runs each field through the same `setFieldValue` the applier uses. An unknown field or a wrong-typed value is reported up front and blocks the save, rather than being silently dropped at viewer launch. If the hidden viewer cannot launch, the editor saves without validation rather than blocking.

### Trend epoch lengths

`eeg.trends.<type>.epochLength` is the one viewer setting whose shipped default is not a value but a request. The viewer ships it as `0`, which asks it to derive an epoch length from the length of the recording being viewed — 2 s for a routine EEG, 5 s past 45 minutes, 10 s past an hour and a half, and beyond roughly five and a half hours a length that holds the epoch count near 2000 whatever the recording's duration. A short excerpt is therefore summarised finely and a multi-day recording coarsely, without either being configured.

Naming the field from either layer — a mode's `setup.modules.eeg.trends` or a viewer-config override — pins it at that value for every recording, and the derivation never overrides it. That is what `0` buys: settings reach the viewer already merged, so an absent key and a deliberate default cannot be told apart, and a derivation that triggered on absence would silently beat a value a deployment had chosen. Writing `0` back returns the field to deriving.

The floor is two seconds and no derivation goes below it, because EEG activity worth seeing on a trend routinely lasts longer than a second and a shorter epoch splits such an event across two of them. A deployment is not stopped from pinning something shorter, but the spectrogram will not resolve its one-bin-per-Hz output below a one-second epoch.

## Vendored browser assets

`VENDOR_DIR` (default `frontend/vendor`) holds version-pinned assets the browser loads directly, served at `/vendor/<path>` by [views.py](views.py) `vendor_view`. The tree is gitignored, generated at deploy, and served rather than bundled — it is not part of `collectstatic` or the Vite build. `vendor_view` tags each response with `Cross-Origin-Resource-Policy` so the files load under the viewer's `COEP: require-corp` isolation, and caches the version-pinned files as `immutable` while letting `pyodide-lock.json` revalidate.

Two producers write into it, and [bootstrap.sh](../scripts/bootstrap.sh) and [update.sh](../scripts/update.sh) run both: `vendor_pyodide` for the Python interpreter, and `generate_compute_static` ([compute/](../compute/management/commands/generate_compute_static.py)) for the pre-computed lead fields. They differ in kind — one downloads a pinned distribution, the other computes from the platform's own MNE install — which is why one is skipped when a hash check passes and the other simply runs.

Both run in the `vendor` compose service rather than in `web`. Production mounts this tree into web read-only — web serves the interpreter every viewer session executes, so a write path from the request-handling container would reach every visitor's browser — which leaves web the one container that cannot populate it. The `vendor` service carries the same image, settings and database with that single mount inverted, sits behind a compose profile so `up` never starts it, and runs as root because the bind is a host directory Docker creates on first use, owned by root.

### The Pyodide runtime

The viewer's analysis tools run Python in the browser, and the interpreter comes from the deployment's own origin — `PYODIDE_ASSET_PATH` names `/vendor/pyodide/<version>/`, and the production CSP allows no third-party origin, so a CDN fallback is refused rather than silently taken.

`vendor_pyodide` populates that path with the runtime core and only the wheels the viewer loads: the closure of numpy, scipy and matplotlib, plus mne and whatever mne needs that the distribution lacks. That is 26 packages out of the distribution's 354, around 47 MiB. It writes a pruned `pyodide-lock.json` describing exactly what is on disk — a full lock over a partial tree would let `loadPackage` name a wheel that was never downloaded, turning a resolution error into a 404.

mne is resolved from PyPI because Pyodide un-bundled it after 0.28. Only pure-Python wheels are accepted; a dependency needing compilation has to come from the distribution, and one that satisfies neither aborts the run rather than being dropped to surface later as an `ImportError` in someone's browser.

Two things follow from the path carrying a version. Setting `PYODIDE_ASSET_PATH` at all commits the runtime to self-hosted package resolution — every package must resolve from that folder's lock — so pointing it at an upstream CDN takes the same branch against a lock with no mne and fails. And the version string appears in three places: this setting and the two frontend entry points that seed the viewer SETUP. The command reads the setting and warns when a frontend file disagrees, because a mismatch is otherwise invisible until the browser requests a path nothing populated.

The tree is held to [pyodide-pin.json](pyodide-pin.json), which commits per Pyodide version the SHA-256 of each runtime file, each wheel and the written lock, plus the PyPI versions (mne and what it pulls in). Upstream's own lock states its wheels' hashes, so it cannot vouch for itself, and nothing else vouched for the core files. A wheel set that differs from the pin (a newer mne, a new transitive dependency, a swapped file) aborts before any download, and a core file that does not match is never written. `--update-pin` is the deliberate way to change it: run it on a development machine for a new Pyodide version or mne release, read the diff and commit it. PyPI packages are requested at exactly the pinned versions (mne and pooch), so a newer release neither fails the run nor changes what is downloaded; only `--update-pin` moves them. A version with no pin is refused, so a project that moves `PYODIDE_ASSET_PATH` to another version ships the pin entry with it. `--package` is only accepted together with `--update-pin`.

`--check` verifies an existing tree against the pin and its own lock (every file present, every hash matching, no file the pin does not name, no dependency the lock omits) and downloads nothing. [scripts/update.sh](../scripts/update.sh) runs it on every update and re-vendors only when it fails — the tree is excluded from the update rsync so each deployment keeps its own copy, which also means a fresh host or a restored snapshot arrives with nothing to serve.

### Static lead fields

`generate_compute_static` writes pre-computed lead fields to `/vendor/leadfields/` for the viewer's source-localisation tool, which prefers them over the compute API: a manifest fetch plus a blob, no metadata round-trip, and cacheable by the service worker so the tool works offline. Blob filenames carry a content hash, so a regenerated field that has not changed keeps its name and every cached copy stays valid.

The consequence of an absent bundle is milder than a missing interpreter: [leadFields.ts](../frontend/src/viewer/leadFields.ts) falls back to `/compute/api/v1/eeg/leadfield/`, so the tool works but computes per montage against the database and loses offline use. A montage missing from both sources reports itself as unavailable rather than failing.

Generation reads and writes `LeadFieldCache`, so unlike the Pyodide vendoring it needs a migrated database and cannot run before migrations. It takes seconds, so both deploy paths run it unconditionally — which is also the only way a change to the generator's montages or grid parameters reaches a deployment.


## Management commands

All commands run inside the Docker stack so they target PostgreSQL, not the host SQLite dev DB. Run them with [scripts/manage.sh](../scripts/manage.sh), which uses the compose files of the stack `.env` describes (the production overlays unless `.env` says `DJANGO_MODE=development`); a bare `docker compose run` without the overlays runs a deployment's command under development settings against its production database. Running them on the host while the Docker stack is up applies migrations to the wrong database and breaks the stack.

| Command | Purpose |
|---|---|
| `init_env` | Fill empty values in `.env` with generated secrets — `SECRET_KEY`, `BORG_PASSPHRASE`, `ADMIN_PASSWORD`, VAPID keypair, federation Ed25519 keypair. Never overwrites a value you have already set. Prints the names of the keys it filled, never the values. Creates `.env` from `.env.example` if missing. |
| `createadmin` | Create a superuser from `ADMIN_USERNAME` / `ADMIN_PASSWORD` / `ADMIN_EMAIL`. No-op when any superuser already exists. Run automatically by [entrypoint.sh](../entrypoint.sh) on first start. |
| `generate_vapid_keys` | Print a freshly-generated VAPID keypair to stdout for manual paste into `.env`. Use `init_env` instead for the normal bootstrap path. |
| `activate_project <name> [--fresh] [--allow-production]` | Restore the project's [archived tables](#project-switching) (default) and run `migrate`; or clear migration history and start fresh. `EPICURRENTS_PROJECT` must equal `<name>`. Under production settings a [project switch](#project-switching) is refused: `--fresh`, archived project tables, or migration history of an app that is neither installed nor a plugin's. A first activation passes, on an empty database too. |
| `deactivate_project [--allow-production]` | Rename live tables of the currently-active project to `_archived_<name>_*`. `EPICURRENTS_PROJECT` must match the currently-active project. Refused under production settings. |
| `remove_project_data <name> [--yes] [--allow-production]` | Irreversibly drop the project's [archived tables](#project-switching). Prompts for confirmation. `EPICURRENTS_PROJECT` is not required. Refused under production settings; on a deployment that was switched anyway it is the repair, since it lifts the archived tables' foreign keys off core tables. |
| `vendor_pyodide [--check] [--update-pin] [--pyodide-version V] [--package NAME[==VERSION]] [--force]` | Download the self-hosted Pyodide runtime and the wheel closure the viewer loads into `VENDOR_DIR`, verified against [pyodide-pin.json](pyodide-pin.json), and write a pruned lock. Idempotent. Run by [bootstrap.sh](../scripts/bootstrap.sh) and, when the tree fails `--check`, by [update.sh](../scripts/update.sh), in the `vendor` service rather than `web` — see [vendored browser assets](#vendored-browser-assets). |
| `generate_compute_static` | Regenerate the compute-side vendored assets (lead-field blobs plus their manifest); lives in [compute/](../compute/management/commands/generate_compute_static.py). Needs a migrated database. Run by both deploy scripts, in the `vendor` service rather than `web` — see [vendored browser assets](#vendored-browser-assets). |
| `rekey_digests [--dry-run]` | Recompute every annotation's `content_hash` under `DIGEST_KEY` and scrub change-log values of withheld fields that rows written before hold, as the old unkeyed mask or in the clear, with `scrub_rows` (reason `unkeyed_mask`). A change row that does not verify is left unscrubbed and counted (`rows_unverified`), since a scrubbed row is never sealed afterwards; `--scrub-unverified` scrubs it anyway. Run once after upgrading past keyed digests, after `restore_performer_keys`, and again after setting or changing the key. Idempotent; audited with counts. See [Keyed digests](#keyed-digests). |
| `weak_share_tokens [--format json]` | List active share tokens shorter than a generated one, which [share_tokens.py](share_tokens.py) did not generate, without their values; a row the public dataset listing names a dataset by is marked. Reads only. |
| `explain_access <model> <pk> [username] [--share-token]` | Print the read-access resolution path for an object and a caller, with the `apply_middleware` outcome and the assessment recorded on the winning row. See [Permissions](#permissions). |
| `grant_assessments [--older-than DAYS] [--due] [--format json]` | List every active grant with the state of its contextual assessment: `none`, `current`, `stale` (older than the cut-off, half a year by default) or `reprocessed` (a recording it covers, directly or as a dataset member, was written by the de-identification pass after the assessment). `--due` keeps the last two, the list a sharer re-runs. Each grant also reports how many of the recordings it covers carry `Recording.public_source`, and the summary counts the grants covering only recordings from a published dataset, where the finding can rest on the publisher's statement. Targets are named by kind and pk. Every run opens with the currency of the platform's own assessment from [epicurrents/assessment.py](assessment.py) (the guidelines version, the last full review, the next one due, flagged when overdue), also under `assessment` in the JSON. Reads only; the run is audited with counts. Also the `epicurrents.grant_assessments` maintenance operation. |

For the recommended end-to-end project-switch flow on a development stack use [scripts/switch_project.sh](../scripts/switch_project.sh) — see [project switching](#project-switching).

## Project switching

Switching the active project is a development feature. `deactivate_project` renames a project's tables to `_archived_<name>_*` and leaves their foreign keys into core tables in place; Django no longer knows the tables, so it cannot cascade into them, and PostgreSQL refuses `recording.delete()` and `user.delete()`. The retention purge and account erasure then fail until `remove_project_data` drops the tables (review finding 5e-01). A plugin disabled with [scripts/disable_plugin.sh](../scripts/disable_plugin.sh) leaves its tables live with the same effect.

So a deployment keeps one project. [scripts/switch_project.sh](../scripts/switch_project.sh) refuses unless `.env` says `DJANGO_MODE=development`, and the three lifecycle commands refuse a switch under production settings unless `--allow-production` is passed, which is meant for repairing a deployment after a backup. The script builds the frontend for the new project first, then deactivates the old project, activates the new one with `EPICURRENTS_PROJECT` passed to the run, and only then writes the env files, so a run that stops part-way can be run again.

`deactivate_project` records the tables it archives in `projects/.state.json`, and `activate_project` and `remove_project_data` act on the recorded ones. The `_archived_<name>_` prefix alone does not say whose a table is: `clinic`'s also matches the tables of a project called `clinic_demo`. It is used only where there is no record (an archive older than it, or a lost state file), and then a table that another project's record names, or that carries the prefix of a longer app label in `django_migrations` or the state file, is left alone and listed in a warning. So is a table that references `_archived_<name>` itself, which is how the many-to-many table of `clinic`'s model `Demo` is told from a table of `clinic_demo`.

## Celery tasks

Defined in [tasks.py](tasks.py), scheduled in [settings/common.py](settings/common.py) under `CELERY_BEAT_SCHEDULE`:

| Task | Schedule | Purpose |
|---|---|---|
| `purge_expired_access_rights` | every 6 h | Hard-delete `AccessRight` rows whose `expires_at` has passed. Expired rights are already inactive via `AccessRight.objects.active()`; this just compacts the table. |
| `clear_expired_sessions` | daily | Delegate to Django's built-in `clearsessions`. Sessions expire on their own; the task just reclaims the rows. |

The schedule itself also includes `purge-deleted-recordings` (owned by `recordings`) and `archive-old-activity` (owned by `activity`).

## API

The endpoints owned by this app:

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/v1/health` | Liveness. Returns `{"status": "ok", "mode", "debug"}` without touching any backing service. |
| `GET` | `/api/v1/ready` | Readiness. Checks the database and cache; 200 `{"status": "ready", "checks"}` when both answer, 503 otherwise. The `web` container healthcheck polls this. |
| `GET` | `/api/v1/viewer-config` | Returns `{seed, overrides, effective}` for the active project. Any authenticated user. |
| `PUT` | `/api/v1/viewer-config` | Replace the editable overrides (request body is the flat overrides map). Staff only. |

All other `/api/v1/*` mounts are owned by other apps — see [urls.py](urls.py) for the full list.

Every `NinjaAPI`, a project's and a plugin's included, takes `docs_url=settings.API_DOCS_URL` and `openapi_url=settings.API_OPENAPI_URL`, which are `None` in production: the schema lists every route and field to an anonymous caller. `manage.py check` refuses a mount that serves either with `DEBUG` off (`epicurrents.E060`, [checks.py](checks.py)); the route-authentication sweep cannot catch one, since Ninja's docs routes are plain URL patterns. The check keys on the docs route names, so a mount that guards its docs with Ninja's `docs_decorator` is refused like an open one; there is no opt-out. `make-bootstrap-fixture.sh` refuses a bundled project or plugin whose source builds a `NinjaAPI` without both arguments (`release_sign.py docs-check`), so the owner meets it before a deployment does.

## System user

[`system_user.py`](system_user.py) exposes `get_system_user()`, which returns the `__system__` account, creating it on first call. The account has `is_active=False` so it can never authenticate; use it as the `author` for Celery-generated or signal-generated objects that have no human author (e.g. annotations parsed from an uploaded EDF file).

## Keyed digests

[digests.py](digests.py) holds `keyed_digest(purpose, payload)`, HMAC-SHA256 under `DIGEST_KEY` with the purpose bound into the message. Every digest the platform keeps or serves of something a reader is not given goes through it: an annotation's `content_hash`, a new recording's `content_hash`, the audit trail's credential masks, and the `query_digest` and `email_digest` on Activity rows. The exception is the security log, whose hashes of usernames and addresses stay unkeyed so a SIEM can correlate them across deployments. A plain SHA-256 of a short or guessable input is an offline confirmation oracle. A digest is not a substitute for withholding: personal data in the audit trail is withheld as a constant, since even a keyed digest links the rows that hold one value and is a test for whoever holds the key.

The key is its own: not `SECRET_KEY`, which an operator rotates to end sessions, and not the audit-trail key, which verifies rows by version. A deployment with no `DIGEST_KEY` runs on a key derived from `SECRET_KEY`, and `manage.py check` warns (`epicurrents.W050`); a malformed or short key is an error (`epicurrents.E050`), and the app refuses to boot with one, since the first audited save would fail. Refusing to boot without a key would fail the health check of the first update to this release, which the agent applies with the previous release's `update.sh`. `init_env` fills the key only on a line `.env` already has, so an upgraded deployment adds it by hand ([docs/operations.md](../docs/operations.md#keyed-digests)). A new key changes the digests computed after it: stored identifiers such as a recording's `content_hash` keep their value, and `rekey_digests` recomputes annotations.

## Cross-app rules this app enforces

These belong to the platform as a whole; the core app is where they live in code.

- **Multi-step write atomicity.** Endpoints that perform two or more DB writes must wrap them in `transaction.atomic()`. Use `transaction.on_commit()` for side effects (e.g. dispatching Celery tasks) that must only run after a successful commit. The canonical example is the recording upload endpoint in [recordings/api/v1/ninja.py](../recordings/api/v1/ninja.py), which creates the `Recording` and the `AccessRight` in one transaction.
- **De-identification.** Recording responses never include the integer PK or `author_id`. Annotation-type responses omit `id`, `created_at`, `modified_at`; `author_id` is kept. CRUD endpoints use `/{object_hash}` not `/{id}`. The exception is Datasets, which are identified by integer PK in viewer URLs because their content set is mutable and the PK conveys nothing about the contained data.

## Project plugin extension points

| Hook | How |
|---|---|
| Add models, endpoints, settings, middleware | Standard project structure — see [projects/example/](../projects/example/) for the scaffolded template. An endpoint that serves text or identifiers about a recording's subject resolves the caller's terms with `get_read_access_result` and withholds them under `apply_middleware`, as the template's `get_note` does. |
| Add a read-permission rule | `register_read_permission_extension(callable)` from your project's `apps.py::ready()`. |
| Let the right to annotate reach an object by another route | `register_annotate_permission_extension(callable)` from your project's `apps.py::ready()`. A read rule on its own lets nobody annotate. |
| Override settings | `projects/<name>/settings.py`. Merge rules in [project_loader.py](project_loader.py). |
| Add EDF middleware | Subclass `EDFHeaderMiddleware` / `EDFSignalMiddleware` from [federation/middleware.py](../federation/middleware.py), register via `RECORDING_PIPELINES`. See [recordings/README.md](../recordings/README.md). |
| Add Python dependencies | `projects/<name>/requirements.txt` plus a lock — see [Project dependencies](#project-dependencies). |

## Project dependencies

A project needing Python packages the platform does not declares them in `projects/<name>/requirements.txt` and ships a hash-pinned lock beside it:

```bash
scripts/lock-requirements.sh --project <name>
```

The Dockerfile's `project-reqs` stage picks that lock out of `projects/` using the `EPICURRENTS_PROJECT` build argument (interpolated from `.env` by compose) and installs it as a further `pip install --require-hashes`, after the platform's own closure. A project with no `requirements.txt` needs no lock and nothing runs; a `requirements.txt` with no lock beside it fails the build with the command to generate one.

The reason for the separate lock command, rather than running `uv` against the project's requirements directly, is that the two closures overlap and pip does not treat the overlap as a conflict. `numpy` is in the platform's lock and in any project doing array work. A project lock resolved independently that names a different version installs cleanly over the platform's, reports nothing, and leaves an image running a version neither lock was audited against. `--project` resolves against the platform lock's exact versions as constraints so the overlap agrees by construction.

Regenerating the platform's `requirements.lock` invalidates every project lock resolved against the previous one. Each project lock records a `platform-versions` digest of the constraints it used, so `--check` reports that by name rather than as generic staleness. Re-run `--project` after any platform relock.

Registering a project's requirements is not needed anywhere else — no settings entry, no `apps.py` call. The presence of the file is the registration.

## Tests

```bash
pytest epicurrents/tests/
```

| File | What it covers |
|---|---|
| `test_permissions.py` | Resolution order through `get_read_access_result`, the extension protocol, and `apply_middleware` propagation. |
| `test_archived_project_tables.py` | The lifecycle commands restore and drop their own project's archived tables only, with and without a record in the state file. |
| `test_models.py` | `AccessRight` model + `AccessRightQuerySet` (`active`, `for_object`, `for_target`, `has_permission_for_token`). |
| `test_optional_modules.py` | An absent `settings.py` / `urls.py` / `public_urls.py` is fine; an import that fails inside one stops the boot. |
| `test_tasks.py` | `purge_expired_access_rights` + `clear_expired_sessions` Celery tasks. |
| `test_middleware_path_recognition.py` | Contract — every API mount in `urlpatterns` is matched by `_API_PATH_RE`. Backstop against the 2026-05-29 audit-trail middleware regression. |
| `test_middleware_audit_trail.py` | End-to-end — one GET per API mount creates an `Activity` row. |
| `test_upload_guard.py` | A large anonymous multipart body is refused on every path before a part of it is stored, and the guard's place in `MIDDLEWARE`. |
| `test_middleware_failure_modes.py` | MIDDLEWARE ordering, `transaction.on_commit` runs inside request context, Activity-insert failure degrades gracefully, federated inbound carries `actor=None`. |
| `test_route_matrix.py` | Contract — every mounted operation × 14 caller classes × 6 object states against `route_matrix/expected/`, with known-wrong cells as strict expected failures. Marked `route_matrix`, deselected by default; CI runs it in its own job. |
| `test_give_access.py` | `give_access`: each reason it refuses for, the cap on a delegate, and replacing an earlier row. |
| `test_project_sweeps.py` | The sweeps a project runs over its own routes: credentials, annotation text and logins. |
| `test_code_limit.py` | `FailedCodeLimit`: what counts, per address and scope, the window, and the single log entry. |
| `test_security_log_taxonomy.py` | Contract — every `log_security_event(...)` call site uses a documented event-type, and every documented event-type has at least one call site. |

## Gotchas

- **Extension order matters when grants disagree.** Step 3 (direct `AccessRight`) wins over step 4 (extensions) even when an extension would have granted more. A user with a direct `can_read=True, apply_middleware=False` row will get raw downloads even if an extension would have granted `apply_middleware=True`. This is intentional — explicit grants are the source of truth. The same precedence applies inside step 3: a direct user row beats a sanitizing group row, so granting a group member an unrelated direct right with `apply_middleware=False` switches that member's reads to raw. The exposure is bounded by the grant capping in [granting.py](granting.py) — a grantor whose own read access is sanitized cannot confer `apply_middleware=False`, so only a principal already authorized for the raw bytes (author, superuser, raw-holding sharer) can create that row — and the raw row takes an explicit `False`, so a direct row created without a decision leaves the group's sanitizing policy in force.
- **Share-token rows must stay restrictive.** Always create them with `can_write=False` and `can_share=False`. Destructive operations require an authenticated session for audit attribution; token holders can't be held accountable.
- **Federated grants don't honour authorship.** A peer is never automatically granted access to objects its remote users authored on the local instance. Only explicit `AccessRight` rows with `federated_peer` set grant federated access.
- **`EPICURRENTS_PROJECT` is read at process start.** Changing the variable while the Django/Celery containers are running has no effect, and `docker compose restart` keeps the old value — recreate `web`, `celery`, and `celery-beat` after switching projects, which `scripts/switch_project.sh` does automatically.
- **`apply_project_settings` is no-op when the variable is empty.** Setting it to a name that doesn't exist as a directory raises `ImproperlyConfigured` at startup, which is the right behaviour but can be confusing in dev when typos happen.
- **The API throttle fails open.** Any cache error during `check_request_throttle` lets the request through rather than erroring the API. For a defence-in-depth rate limit, an outage on the happy path is worse than a brief unthrottled window — so a misconfigured or unreachable cache silently disables throttling rather than blocking traffic. The throttle is not a substitute for the auth-specific limits (login / reset / federation), which enforce independently.
