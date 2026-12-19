# Route authorisation matrix

The contract test in [../test_route_matrix.py](../test_route_matrix.py) sends every mounted Ninja operation as every caller class in every object state and compares each answer with a table in [expected/](expected/). A route is in the matrix the day it is mounted: the operations come from the URL resolver, and a route with no row fails the test.

## Layout

| File | What it holds |
|---|---|
| [world.py](world.py) | The one world, the 14 caller classes (`CALLERS`), the six states (`STATES`) and the planted strings (`World.needles`). |
| [harness.py](harness.py) | The resolver walk, path filling, request bodies, the run over one state and the table format. |
| [defects.py](defects.py) | Cells that are wrong today, each with its finding, the fixing PR, today's answer and the correct one. |
| `expected/<state>.md` | One table per state: the correct answer per (method, route) and caller. |

The world is a recording R with meta, a media file M attached to R, a dataset D holding both, a collection, a tag, each annotation type on R and on M, and a code. Each grantee class holds the same rows on R, M and D, except `dsr` and `rcr`, which hold a row on D or on R alone. The annotation listings and creates are sent twice, once at R and once at M (`[target M]` rows), because an attachment is read on its parent's terms.

The callers: `anon` (no session), `unr` (signed in, no grant), `stf` (staff), `rd` (de-identifying direct rows), `raw` (raw direct rows), `grp` (de-identifying group rows), `dsr` (read on D only), `rcr` (read on R only), `wr` (read and write), `wo` (write without read), `shr` (read and share), `tok` (the share token of R, M or D by route), `auth` (author), `su` (superuser). The states: `ready`, `failed` (R FAILED), `trashed` (R trashed), `gated` (D release-gated, R unreleased), `media_trashed`, `ds_trashed`.

## Reading a cell

A cell is the status code, then the planted strings the body carried, whatever its status: `rhash` and `mhash` (R's and M's public hashes), `orig` and `morig` (their original filenames, author-private), `fhash` and `m_fhash` (their `file_hash`, served to nobody), `evname`, `lbname`, `anname`, `antext` (annotation names and content on R), the same with an `m_` prefix for M, `ds` (D's hash) and `tok` (any of the world's share tokens). `EXC:<type>` is an unhandled exception, a 500 in production.

Objects the world does not build (federation peers and grants, maintenance jobs and packages, snapshots, OIDC providers, signal versions, change rows) are addressed by an identifier that does not exist, so their cells pin the tier check that runs before the lookup. Their own access rules are their apps' tests.

## When the test fails

- **A route is not in the table.** A new or renamed route. Regenerate and read the new rows: they are what each caller can do with it.
- **A cell changed.** A change in what a caller can do. If it is deliberate, regenerate and commit the table with the change; the reviewer reads the table diff. If not, it is a regression.
- **`FIXED <finding>`.** A known-wrong cell now gives the correct answer. Remove its entry from `defects.py`; the table already holds the correct answer.
- **An operation the world cannot address.** A path parameter `fill_path` does not know. Teach it the parameter, or name the operation in `UNFILLED` with the reason.
- **A GET wrote a table.** A read route with a side effect outside the audit trail.

## Regenerating

```
ROUTE_MATRIX_UPDATE=1 EPICURRENTS_PROJECT= EPICURRENTS_PLUGINS= pytest -m route_matrix --no-cov
```

The update writes what the run saw, except in a cell a defect entry covers, which always holds the entry's correct answer. Read `git diff epicurrents/tests/route_matrix/expected/` before committing it. A cell whose correct answer a finding establishes goes into `defects.py` rather than into the table as today's answer.

The run takes about a minute per state, so `pytest.ini` deselects it by default and CI runs it in its own `route-matrix` job. Name the marker to run it: one state is `pytest -m route_matrix "epicurrents/tests/test_route_matrix.py::test_route_matrix[ready]"`.

## Limits

- Ninja operations of the platform only, with no project or plugin active. Plain Django views (the federation well-known document, the viewer and static assets) and project or plugin mounts are not in the table.
- No federated caller; federation inbound answers to no caller here.
- Write bodies are the smallest valid payload, so a check that depends on a field value is tested with one value. Uploads answer at validation.
- CSRF is not exercised; the test client skips it. [../test_api_auth_sweep.py](../test_api_auth_sweep.py) checks the shape.
- Streamed bodies (file and download routes) are not scanned for needles; the serve pipeline's own tests cover the bytes.
- `transaction.on_commit` callbacks do not run inside the savepoint, so a GET whose side effect is deferred to commit is not seen writing.
- SQLite only.
