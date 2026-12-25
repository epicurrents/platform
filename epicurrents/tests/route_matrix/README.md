# Route authorisation matrix

The contract test in [../test_route_matrix.py](../test_route_matrix.py) sends every mounted Ninja operation as every caller class in every object state and compares each answer with a table in [expected/](expected/). A route is in the matrix the day it is mounted: the operations come from the URL resolver, and a route with no row fails the test.

## Layout

| File | What it holds |
|---|---|
| [world.py](world.py) | The one world, the 16 caller classes (`CALLERS`), the seven states (`STATES`), the planted strings (`World.needles`) and the ones nobody may be served (`NEVER_SERVED`). |
| [harness.py](harness.py) | The resolver walk and the views it leaves out (`NOT_NINJA`), path filling, request bodies, the run over one state and the table format. |
| [defects.py](defects.py) | Cells that are wrong today, each with its finding, the fixing PR, today's answer and the correct one. |
| `expected/<state>.md` | One table per state: the correct answer per (method, route) and caller. |

The world is a recording R with meta and a channel row, a media file M attached to R, a dataset D holding both, a collection, a tag, each annotation type on R and on M, an event on R written by `wr`, a code and one audited change. Each grantee class holds the same rows on R, M and D, except `dsr` and `rcr`, which hold a row on D or on R alone. The annotation listings and creates are sent twice, once at R and once at M (`[target M]` rows), because an attachment is read on its parent's terms. The by-hash event routes are sent twice, once at the author's event and once at `wr`'s own (`[grantee's]` rows). The routes that tag R are sent twice, once with the tag R carries, which writes for nobody, and once with one it does not (`[new tag]` rows).

The features a deployment opts into are on: remote maintenance (with the spool in the test's temporary directory, emptied after every cell), the public dataset listing, and `.pdf` in the media allowlist, so media bytes are served. OIDC stays off, since a configured provider would send the login routes to a network discovery document.

The callers: `anon` (no session), `unr` (signed in, no grant), `stf` (staff), `rd` (de-identifying direct rows), `raw` (raw direct rows), `grp` (de-identifying group rows), `dsr` (read on D only), `rcr` (read on R only), `wr` (read and write), `wo` (write without read), `shr` (read and share), `tok` (the share token of R, M or D by route), `xtok` (the token of an object that shares the route's own: D's on R's and M's routes, R's on M's and D's), `ntok` (a token that conveys nothing on the route: M's on R's and D's, an empty dataset's on M's and the annotations'; the test fails where it is served a planted string `anon` is not, or answered with anything but a 401, 403 or 404 where `anon` is refused, outside the routes `ANSWERS_ANY_TOKEN` names), `auth` (author), `su` (superuser). The states: `ready`, `failed` (R FAILED), `trashed` (R trashed), `gated` (D release-gated, R unreleased), `media_trashed`, `ds_trashed`, `lapsed` (R and M were added to D by `rd`, who may not share them, so D conveys neither).

## Reading a cell

A cell is the status code, then `+db` when a write request changed a row outside the audit trail, compared with the rows before the request and leaving out the time stamps a save sets by itself, so a refused request that wrote and rolled back does not carry it and a bulk route that skipped every object reads differently from one that applied them, then the planted strings the body carried, whatever its status. `EXC:<type>` is an unhandled exception, a 500 in production. The planted strings:

| Label | What it is |
|---|---|
| `rhash`, `mhash`, `ds` | R's, M's and D's public hashes |
| `orig`, `morig` | R's and M's original filenames, author-private |
| `perr`, `src`, `src_tt`, `src_pf`, `src_pu` | R's `processing_error` and a channel's `source_label`, `source_transducer_type`, `source_prefiltering` and `source_physical_unit`, author-private |
| `evname`, `lbname`, `anname`, `antext` | the author's annotation names and content on R; `m_` before each for M |
| `g_evname` | the name of `wr`'s event on R |
| `chg` | the audited change's `after_hash`: the caller was listed the change |
| `dsname`, `folder`, `coll`, `tag` | the names of D, its folder, the collection and the tag |
| `uname`, `email` | the author's username and email |
| `tok_r`, `tok_m`, `tok_d` | R's, M's and D's share tokens |
| `fhash`, `m_fhash`, `path` | `file_hash` and the files' location on disk, served to nobody |

Every needle is read back from the world's rows. In `ready` each must be served to somebody, or be named in `NEVER_SERVED` with the reason and be served to nobody in any state; a needle that can no longer fire fails the test.

Objects the world does not build (federation peers and grants, maintenance jobs and packages, snapshots, OIDC providers, signal versions) are addressed by an identifier that does not exist, so their cells pin the tier check that runs before the lookup. Their own access rules are their apps' tests.

Three deletes of something the world does not hold answer success and write for nobody, so only their status says who is allowed: a dataset's public listing, a reviewer's approval and the caller's push subscription.

## When the test fails

- **A route is not in the table.** A new or renamed route. Regenerate and read the new rows: they are what each caller can do with it.
- **A cell changed.** A change in what a caller can do. If it is deliberate, regenerate and commit the table with the change; the reviewer reads the table diff. If not, it is a regression.
- **`FIXED <finding>`.** A known-wrong cell now gives the correct answer. Remove its entry from `defects.py`; the table already holds the correct answer.
- **An operation the world cannot address.** A path parameter `fill_path` does not know. Teach it the parameter, or name the operation in `UNFILLED` with the reason.
- **A GET wrote a table.** A read route with a side effect outside the audit trail.
- **A needle is served to nobody, or to somebody it must not be.** The world or a serialiser changed; see [Reading a cell](#reading-a-cell).
- **A resolver leaf is no Ninja operation.** A view the walk cannot send, such as an operation behind a decorator that hides its `PathView`. Make it walkable, or name it in `NOT_NINJA` with the reason.

## Regenerating

```
ROUTE_MATRIX_UPDATE=1 EPICURRENTS_PROJECT= EPICURRENTS_PLUGINS= pytest -m route_matrix --no-cov
```

The update refuses to run with a project or plugin installed, whose rows would otherwise land in the platform's tables. It writes what the run saw, except in a cell a defect entry covers, which always holds the entry's correct answer. Read `git diff epicurrents/tests/route_matrix/expected/` before committing it. A cell whose correct answer a finding establishes goes into `defects.py` rather than into the table as today's answer.

The run takes about a minute per state, so `pytest.ini` deselects it by default and CI runs it in its own `route-matrix` job. Name the marker to run it: one state is `pytest -m route_matrix "epicurrents/tests/test_route_matrix.py::test_route_matrix[ready]"`.

## Limits

- Ninja operations of the platform only, with no project or plugin active. Plain Django views (`NOT_NINJA`: the federation well-known document, the viewer and static assets) and project or plugin mounts are not in the table.
- Many rows are the same for every caller, or give no caller a 2xx, because their objects are absent or the smallest body reaches validation; such a row pins the check order and nothing more.
- A `200` with no `+db` on a write row is a request that changed nothing, because the smallest body holds no change (the subject and pool PATCH) or the world already is as it asks. Which callers may write there is read from the status alone.
- A bulk route is sent the world's objects, but the outcome per object is in the body; `+db` says only that something was written.
- No federated caller; federation inbound answers to no caller here.
- Write bodies are the smallest valid payload, so a check that depends on a field value is tested with one value. Uploads answer at validation.
- CSRF is not exercised; the test client skips it. [../test_api_auth_sweep.py](../test_api_auth_sweep.py) checks the shape.
- Streamed bodies (file and download routes) are not scanned for needles; the serve pipeline's own tests cover the bytes.
- `transaction.on_commit` callbacks do not run inside the savepoint, so a GET whose side effect is deferred to commit is not seen writing.
- SQLite only.
