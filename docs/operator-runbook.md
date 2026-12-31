# Operator runbook

**Audience: operators / system administrators.** You keep the deployment
running. You are comfortable with Linux, Docker, and networking, but you do
**not** need to know the platform's code or internals. Everything here is
black-box: container state, the health endpoint, logs, restart, restore. When
a problem turns out to be code-level, [Escalate to a developer](#escalate-to-a-developer)
tells you what to capture and hand over.

Run every command from the deployment directory (where `docker-compose.yml`
lives). Nothing here edits code or the database directly.

**On a Podman host, read `docker` as `sudo -E podman`** in every command here. The `-E` keeps the `COMPOSE_FILE` set below.

**First, find out which stack this is.** The command also works while the platform is down:

```bash
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$(docker compose ps -a -q web)" | grep '^DJANGO_MODE='
```

`DJANGO_MODE=production` is a production deployment. Then, in every new shell, tell compose so. Without it, `docker compose up -d` brings the platform back in development mode, with `DEBUG` on, and reports success:

```bash
export COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
if grep -q '^PROXY_DOMAIN=.' .env; then export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.proxy.yml"; fi
if grep -q '^ACTIVITY_ANCHOR_URL=.' .env && [ -f anchor-signing-key ] && [ -f shipper-password ]; then
    export COMPOSE_FILE="$COMPOSE_FILE:examples/evidence-host/docker-compose.anchor.yml"
fi
```

`DJANGO_MODE=development` is a local trial, started from a package without a `PROXY_DOMAIN`: leave the variable unset. On a site that people use it means that an earlier `docker compose up -d` put it in development mode: set the variable and run `docker compose up -d` again. [Dev vs production compose](operations.md#dev-vs-production-compose) has the details.

## First response

Two commands tell you most of what you need:

```bash
docker compose ps                                 # which services are up / healthy?
curl -s localhost:${HOST_PORT:-8000}/api/v1/ready # can the app reach its dependencies?
```

A healthy system shows every service `Up`/`running`, with `db`, `redis`, `web`
and `celery` reporting `healthy`, and the readiness probe returns
`{"status": "ready", "checks": {"database": "ok", "cache": "ok"}}`.

A 503 from the probe names the dependency that did not answer in `checks` —
go straight to that service's log. `/api/v1/health` is the liveness counterpart:
it answers `{"status": "ok", "mode": "production", ...}` from a web container
whose database is unreachable, so use it to confirm the web tier is alive, never
to conclude the system is working.

From there, work the triage flow:

1. **Is a service missing or not `Up`?** → [The services](#the-services) names what each one does and how to bring it back.
2. **Is a service up but `unhealthy`, or constantly restarting?** → read its log: `scripts/logs.sh <service> 200`. Then match what you see in [Reading the logs](#reading-the-logs).
3. **Are all services `Up` and healthy, but a feature is broken or a user reports an error?** → that is an application-level problem, not an infrastructure one. Go to [Escalate to a developer](#escalate-to-a-developer).

## The services

| Service | What it does | If it's down |
|---|---|---|
| `web` | Serves the API and the app to users. | Users get connection errors. Check its log, then restart. |
| `celery` | Background processing — recording ingest, notifications. | Uploads never finish (stay "processing"); the app itself still loads. Restart it. |
| `celery-beat` | Scheduler that triggers periodic jobs (purges, integrity checks). | Scheduled maintenance stops; no immediate user impact. Restart it. |
| `db` (PostgreSQL) | The database. | Almost everything fails. This is usually the root cause when multiple services are unhealthy. |
| `redis` | Message broker + cache. | `celery` won't start; rate-limiting and some caching degrade. |
| `borg` | Scheduled backups. | Backups stop — no user impact, but fix before you need a restore. |

Bring a service back:

```bash
docker compose restart <service>      # restart one service
docker compose up -d                  # (re)start anything that's stopped
```

If everything was down after the server restarted, and the server runs Podman, bring the platform back and then set up its [start after a host restart](operations.md#start-after-a-host-restart).

If `db` or `redis` is down, start it first, then restart the services that
depend on it (`web`, `celery`, `celery-beat`).

## Reading the logs

```bash
scripts/logs.sh <service> 200         # last 200 lines from one service
scripts/logs.sh                       # follow the whole stack
```

You are looking for the **first** error, near where the service started or
crashed. Match the message to the cause:

| What the log says | Likely cause | Operator action |
|---|---|---|
| `connection refused` / `could not connect to server` (in `web`/`celery`) | `db` or `redis` isn't up yet | Confirm `db`/`redis` are `healthy`, then restart the complaining service. |
| `bind for 0.0.0.0:8000 failed: port is already allocated` | Another process owns the host port | Set `HOST_PORT` in `.env` to a free port, then `docker compose up -d`. |
| `no space left on device` | Disk full | See [Disk space](#disk-space). |
| `permission denied` on a data path | Volume ownership | `docker compose run --rm init-volumes`, then restart. |
| `ImproperlyConfigured: ... must be set` / `REDIS_PASSWORD is not set` | A required value is missing from `.env` | Set the named value in `.env` (see [getting-started.md](getting-started.md) / [.env.example](../.env.example)), then `docker compose up -d`. |
| `401 ... JWT 'iat' is too old` / `JWT has expired` between federated instances | Server clock drift | Fix time sync (NTP) on the host; no platform change needed. |
| A `Traceback (most recent call last):` followed by `File ".../*.py"` | An application (code) error | **Do not try to fix.** [Escalate to a developer](#escalate-to-a-developer). |
| A line containing `epicurrents.security` and an `audit.` event type | Audit-integrity alarm — possible tampering or corruption | Escalate immediately to a developer / your security contact. Do not restart or "clean up" first. |

The symptom-keyed [troubleshooting.md](troubleshooting.md) has more entries; the
ones above are the conditions an operator can resolve without code knowledge.

## Disk space

```bash
df -h                  # host disk usage
docker system df       # space used by Docker images / volumes
```

Recordings and backups grow over time. If a data volume is full, **do not
delete files inside it by hand** — that can orphan database rows. Free space
by pruning unused Docker images (`docker image prune`) or expanding the disk,
and escalate if recordings/backups themselves need trimming.

## Recovering from data loss

If the database or recording files are lost or corrupted, restore from the most
recent Borg backup. The procedure (stop app services → restore DB → restore
files → restart) is in [operations.md → Restore from a backup](operations.md#restore-from-a-backup).
Practise it once on a scratch host before you need it for real — a restore you
have never run is not a backup you can rely on.

## A recording is stuck "processing"

If uploads never finish, the `celery` worker likely died mid-job:

```bash
docker compose restart celery
```

New uploads should process again. Clearing the *already-stuck* recordings
requires a developer (it touches the database); if recordings keep getting
stuck after a restart, that is a code-level problem — escalate.

## A remote update went wrong

Updates applied from the web UI's Maintenance tab are carried out by a host
agent (`journalctl -t epicurrents-updater` shows its timeline). Most outcomes
need nobody: a refused package changes nothing, and a failed update or a
closed verification window rolls the deployment back on its own. Two states
on the job page need a shell.

**`rollback_failed`.** The agent could not restore the update's snapshot, or
the platform did not answer after it did. The maintenance flag is left up, so
the site keeps saying why it is not serving. From the deployment directory,
as root, since the agent's snapshots directory is root's to read:

```bash
sudo ./update.sh --rollback --snapshot <name>   # the job page names the snapshot
rm update/maintenance.json                      # once the platform answers again
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d celery-beat
```

**`failed` with reason `stale`.** The agent's run died before the update took
its snapshot (a reboot mid-update, typically); nothing was changed and the
platform is serving the previous release. Nothing to repair — check the job's
log for what was attempted, then request the update again.

**A rollback requested from the snapshots section ended in `rollback_failed`.** The same recovery as above: the job page names the snapshot, and the safety snapshot the agent took first is `pre-rollback-<stamp>` under `backups/`, holding what the database had before the attempt. A job that ended `failed` with `refused_code_only` or `snapshot_failed` changed nothing: the first means the database could not be kept because a migration was applied since the snapshot (request the rollback again with the database restored), the second that a snapshot did not complete (check the host's disk).

**"Agent not running" on the Maintenance tab.** The timer is stopped or the
agent is failing before it writes its heartbeat:

```bash
systemctl status epicurrents-updater.timer
journalctl -t epicurrents-updater -n 50
```

A request made while the agent is not running waits as `requested`; cancel it
from the job page or let the agent pick it up once it is back.

## After a security incident

If an incident touched the originals volume, a backup, the database, a
federation peer's credentials or a share token in circulation, two things
follow once the service itself is safe. Both are the data controller's, not
the software's; the runbook's part is to make sure they happen.

**Reassess any shared data.** Some sharers may have documented that a
particular recipient cannot identify anyone from what they receive. An
incident can hand someone exactly the information that finding assumed they
lacked, so every such finding has to be re-run. List them:

```bash
scripts/manage.sh grant_assessments
```

Every grant with an assessment date is one to hand back to whoever made it,
whatever its status column says; the `--due` filter is for the routine
six-monthly sweep, not for this. The second line of the output says which
version of the guidelines the platform's own assessment is written against
and whether its half-yearly reading is overdue; after an incident that
reading is due whatever the date says. The output names grantees by kind and id
only, and the reference column is whatever the sharer wrote. The PUBLIC
column counts how many of the recordings a grant covers are recorded as
taken from a published dataset, the case where the finding can rest on the
publisher's own statement. The same listing is the "Grant assessments"
operation on the Maintenance tab for a deployment without a shell.

**Re-run the dataset reports.** A deployment with a release-gated dataset
re-runs its anonymity report for every release, and its access report for
the window the incident may have covered:

```bash
scripts/manage.sh dataset_anonymity_report <dataset-hash>
scripts/manage.sh dataset_access_report <dataset-hash> --days 183
```

Both are on the Maintenance tab as well. A manifest compromise at a
contributing centre is an incident for that centre's contributions even
when nothing on this deployment was touched; the participation agreement
carries the duty to report it, and the reports are what the reassessment
starts from.

**Consider notification.** An incident of this kind may also engage the
breach-notification duties in the deployment's data-protection documentation.
That decision is not made from this runbook; hand the timeline to the person
responsible for it, along with the grant list.

Background for the developer who is asked why: [anonymisation-compliance.md → Reassessment](anonymisation-compliance.md#reassessment).

## Escalate to a developer

Hand off when the problem is **not** "a service is down":

- A service keeps exiting or restarting even though `db`, `redis`, and disk are fine.
- The log shows a Python `Traceback` rather than an infrastructure message (connection refused, no space, permission denied, port in use).
- Every service is `Up` and `healthy`, but a specific feature or user action fails.
- Any `epicurrents.security` log line with an `audit.` event type (escalate immediately).

Capture these and include them in the handoff:

```bash
docker compose ps > state.txt
scripts/logs.sh <implicated-service> 500 > issue.log
curl -s localhost:${HOST_PORT:-8000}/api/v1/ready > ready.json
```

Plus: the time the problem started, what the user was doing, and which project
plugin is active (the `EPICURRENTS_PROJECT` value in `.env`). The developer's
starting point is [debugging.md](debugging.md).

## What's out of scope here

These need a developer (and are intentionally **not** in this runbook): editing
code or configuration logic, database/Django-shell recoveries, debugging why a
feature behaves wrong, federation key rotation, and anything that reads or
changes data inside the database. Those live in [troubleshooting.md](troubleshooting.md),
[debugging.md](debugging.md), and [operations.md](operations.md).
