# Operations cookbook

**Audience: operators and developers.** Intent-keyed reference for day-to-day work on a running stack. Each entry is "I want to do X" → command(s). The stack-management, backup, and update sections are operator-facing; the "After making code changes" and "Development-only operations" sections are for developers.

> For an incident — a crashed or degraded system — start with the [operator runbook](operator-runbook.md) rather than scanning this cookbook. For diagnosing a specific symptom, see [docs/troubleshooting.md](troubleshooting.md). For first-time setup, see [docs/getting-started.md](getting-started.md).

All commands below assume you are in the platform repository root and the Docker stack is running (`docker compose up -d`) unless noted.

> **On a production deployment, set `COMPOSE_FILE` first**, once per shell, as [Dev vs production compose](#dev-vs-production-compose) shows. A plain `docker compose up -d` reads the base file alone and recreates the stack in development mode, with `DEBUG` on, and nothing in its output says so.

> **On a Podman host, read `docker` as `sudo -E podman`** in these commands. The `-E` keeps `COMPOSE_FILE`; without it the proxy is missing from the stack.

## After making code changes

### I changed a Python file

```bash
scripts/apply-changes.sh
```

Builds the frontend, runs any pending migrations, and restarts `web`, `celery`, and `celery-beat` so all Python services pick up the change. Use this as the default after touching any backend code.

If you only changed a view (no model or task changes), `docker compose restart web` is enough and faster.

### I changed a model

```bash
docker compose exec web python manage.py makemigrations
scripts/apply-changes.sh
```

`makemigrations` generates the migration file from your model change; `apply-changes.sh` then runs `migrate` and restarts services. Commit the generated migration alongside the model change.

### I changed a frontend file

If the Vite dev server is running (`npm run dev` from `frontend/`), changes are picked up automatically — nothing to do.

If you are running the built frontend served by Django:

```bash
scripts/rebuild-frontend.sh             # platform-only iteration (assumes viewer dist/ is current)
scripts/rebuild-frontend.sh --viewer    # also rebuild viewer per-workspace dist/ (after clean clone or viewer-source change)
```

Rebuilds the frontend bundles and restarts `web`.

### I changed `.env`

Recreate the containers. Compose reads `.env` when it creates a container, so `docker compose restart` starts the old one again with the old values and reports success:

```bash
docker compose up -d
```

On a production deployment, set `COMPOSE_FILE` first ([Dev vs production compose](#dev-vs-production-compose)). Only the containers whose configuration changed are replaced.

Special cases:

- `EPICURRENTS_PROJECT` — a deployment keeps one project. On a development stack use [`scripts/switch_project.sh`](../scripts/switch_project.sh); changing the value alone leaves the database in an inconsistent state.
- `DB_PASSWORD`, `REDIS_PASSWORD` and `BORG_PASSPHRASE` — changing the line alone locks the platform or the backups out; see [Rotate the generated secrets](#rotate-the-generated-secrets).
- `DB_NAME` and `DB_USERNAME` — Postgres reads them only when it creates an empty database; on an existing one they have to be renamed in Postgres as well.
- `OIDC_*` and `EMAIL_*` — by hand here, or from a file prepared elsewhere: [Send a site its secrets](#send-a-site-its-secrets).
- `WEBPUSH_VAPID_*` or `FEDERATION_*` keys — existing browser subscriptions and federated peers may need to re-register against the new keys. The federation app refuses to start if `FEDERATION_PUBLIC_KEY` does not match the key derived from `FEDERATION_PRIVATE_KEY` — see [troubleshooting.md](troubleshooting.md#service-wont-start-improperlyconfigured-federation_public_key-does-not-match) if `web` does not come up. For routine federation key rotation, prefer the two-phase overlap flow (`rotate_federation_keys --announce` → `--promote`) over editing the env vars directly; see [federation/README.md](../federation/README.md#key-rotation).

### I changed `requirements.txt` or `Dockerfile`

The image needs rebuilding:

```bash
docker compose build web celery celery-beat
docker compose up -d
```

The Dockerfile is multi-stage. `runtime` is what the application services build and is the default for a bare `docker build .`; `test` is `runtime` plus `requirements-test.txt` and is what the `test` and `test-postgres` profile services build. A dependency that only pytest needs goes in `requirements-test.txt`, which never reaches a production container. After changing test dependencies, rebuild with the profile so the right stage is picked up:

```bash
docker compose --profile test build test
```

**Changing a production dependency also means regenerating the lock.** `requirements.txt` is the file you edit; `requirements.lock` is generated from it and is what the image installs, with `--require-hashes`, so an artifact that does not match the resolution fails the build instead of shipping:

```bash
scripts/lock-requirements.sh
```

That runs uv inside a container pinned to the image's Python, so you need no uv on the host and the resolution does not depend on your machine. Commit the regenerated lock alongside the `requirements.txt` change — CI runs `scripts/lock-requirements.sh --check` and fails if the two have drifted, because a stale lock means the vulnerability audit and the image disagree about what is installed. `pip-audit` runs against the lock rather than `requirements.txt`, so transitive packages are in scope.

Adding a package to `requirements.txt` and forgetting to regenerate installs the old closure silently; the contract test in [test_image_targets.py](../epicurrents/tests/test_image_targets.py) catches that case without waiting for a build.

### I changed `package.json`

```bash
cd frontend && npm install && cd ..
scripts/rebuild-frontend.sh
```

## Stack management

### Start the stack

```bash
docker compose up -d
```

First start runs migrations and creates the admin user from `ADMIN_*` env vars. Subsequent starts skip the bootstrap and come up faster.

### Stop the stack

```bash
docker compose down          # preserves volumes (database, recordings, etc.)
docker compose down -v       # DESTROYS volumes — all data lost (dev only)
```

The `-v` form is destructive. For dev resets use [`scripts/reset.sh`](../scripts/reset.sh) — it refuses to run unless `DJANGO_MODE=development`.

### Start after a host restart

Docker's daemon starts the containers again when the host restarts. Podman has no daemon and leaves it to `podman-restart.service`, which most distributions ship disabled; without it every container stays stopped. `scripts/bootstrap-podman.sh` enables the service, and `start.sh` and `update.sh` warn when it is not set up. By hand:

```bash
sudo systemctl enable podman-restart.service
```

Up to Podman 5.7 the service starts only containers with the policy `always`, and the compose files use `unless-stopped`, so it needs a drop-in too:

```bash
sudo mkdir -p /etc/systemd/system/podman-restart.service.d
printf '[Service]\nExecStart=/usr/bin/podman start --all --filter restart-policy=unless-stopped\n' \
    | sudo tee /etc/systemd/system/podman-restart.service.d/unless-stopped.conf
sudo systemctl daemon-reload
```

With the drop-in, a container that was stopped on purpose starts again as well, `borg` included. Remove it after an upgrade to Podman 5.8 or later, which does without: delete `/etc/systemd/system/podman-restart.service.d/unless-stopped.conf` and run `sudo systemctl daemon-reload`.

### Restart a single service

```bash
docker compose restart <service>     # web | celery | celery-beat | db | redis
```

Restart is faster than `down`/`up` and preserves volumes. Use it after a worker crash. It does not apply a change to a service's environment: see [I changed `.env`](#after-making-code-changes).

### TLS certificates

Only relevant with the bundled proxy (`PROXY_DOMAIN` set in `.env`; see [getting-started.md](getting-started.md#exposure-and-tls)). Caddy obtains and renews certificates on its own — renewal starts about a third of the way through the lifetime and needs no cron entry — so these are diagnostic commands, not routine ones.

```bash
docker compose logs caddy | grep -iE "certificate|acme"        # what issuance actually did
docker compose exec caddy ls -R /data/caddy/certificates       # what is currently held
```

There is no `caddy list-certificates` subcommand; the on-disk layout under `/data/caddy/certificates/<ca>/<domain>/` is the readable answer, and each domain directory holds the `.crt`, `.key` and a `.json` with the issuer and expiry.

Certificates and the ACME account key live in the `caddy-data` volume. Treat it as state: losing it forces re-issuance on the next start, and Let's Encrypt's duplicate-certificate limit refuses after a handful of those in a week.

After editing `caddy/Caddyfile`, reload without dropping connections:

```bash
docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile
```

If issuance fails, the cause is almost always outside the stack: the domain does not resolve to this host yet, or port 80 is closed and the HTTP-01 challenge cannot complete. Work it out against Let's Encrypt's staging directory rather than the production one — set `PROXY_ACME_CA=https://acme-staging-v02.api.letsencrypt.org/directory`, which has far higher rate limits and issues untrusted certificates. Clear the staging certificate afterwards (`docker compose exec caddy rm -rf /data/caddy`) or the browser keeps warning.

### Byte-serving offload

With the proxy overlay deployed, a raw recording download is handed to Caddy instead of streaming through a gunicorn thread for the whole transfer. `PROXY_FILE_OFFLOAD_ENABLED` is set by [docker-compose.proxy.yml](../docker-compose.proxy.yml) and is off everywhere else, because the capability is a statement about deployment topology — the proxy has to be in front *and* mounting `recordings-data` read-only at `/srv/protected/recordings` — rather than a judgement about risk.

Django is not bypassed. It handles, authenticates, authorises and audits every request, including every Range request the viewer issues while seeking; it simply answers with an empty 200 and an `X-Serve-Path` header instead of the bytes. So the `Activity` trail is unchanged, and a 403 or a 404 is produced by the same code as before. What Django no longer observes is whether the transfer *completed* — which it never observed anyway, since a client can abandon a streamed response mid-flight.

It never applies to a grant with `apply_middleware=True`. Those bytes are computed per request, so there is no file to hand over; the request streams as it always did. Enabling middleware for a population therefore also disables their offload, which is worth knowing before changing a grant on a deployment that depends on the throughput.

To confirm it is working, download a recording as a grantee whose access right has `apply_middleware=False` and look at the proxy's access log rather than the app's: the app logs a small 200, the proxy logs the full byte count.

```bash
docker compose logs --tail=50 caddy | grep '"uri":"/recordings'
```

The proxy's `PROXY_MAX_BODY_SIZE` and the application's `RECORDINGS_MAX_UPLOAD_SIZE` are two ceilings on the same thing, set in different files. If the proxy's is the lower of the two, uploads in the gap pass every check the operator can see and then die at the edge with a bare 413. Django refuses to boot on that mismatch rather than letting it surface as a mystery upload failure, so a stack that comes up has already agreed with itself. Mind the units when overriding: Caddy reads `2GB` as 2,000,000,000 and only `2GiB` as 2,147,483,648, so the plausible-looking `2GB` is *below* the 2 GiB application default.

A download that 404s for one specific recording while the metadata endpoint works is the path mapping having drifted — Django, `caddy/Caddyfile` and the compose mount all have to agree on `/srv/protected/recordings`. `epicurrents/tests/test_offload.py` pins that pairing, so run it before assuming a data problem.

### Know when the platform is down

The web container's healthcheck probes `/api/v1/ready`, which answers 503 when the database or the cache has gone away, so `docker compose ps` shows a platform that runs but cannot serve as unhealthy. Nobody is told, though, and a host that is down reports nothing at all. A monitor that can reach the deployment can poll `/api/v1/ready` itself. One that cannot, because the deployment sits behind a firewall that admits no inbound connection, is told instead: the host agent pings a Healthchecks-compatible URL (healthchecks.io, a self-hosted Healthchecks) every five minutes with whether the platform answers ready, and the monitor reports a failure ping and the silence of a host that is gone. It takes `UPTIME_PING_URL` in the agent's root-only configuration, works with remote updates left disabled, and leaves planned updates out of the reports; see [scripts/updater/README.md → Uptime monitor](../scripts/updater/README.md#uptime-monitor). It is listed as a processor flow in [gdpr-compliance.md](gdpr-compliance.md#processor-and-cross-controller-flows).

### Tail the logs

```bash
scripts/logs.sh              # follow all services, last 100 lines
scripts/logs.sh web          # follow one service
scripts/logs.sh web 500      # custom tail line count
```

Equivalent to `docker compose logs -f --tail=N [service]`.

### Raise log verbosity

Set `LOG_LEVEL` (all application modules) and/or `DJANGO_LOG_LEVEL` (request
handling, ORM) in `.env`, then recreate the containers:

```bash
# .env
LOG_LEVEL=DEBUG
```

```bash
docker compose up -d
```

Lower it again afterwards — `DEBUG` is noisy and increases log-shipper volume
in production. Reading failure traces, the `processing_error` field, and
background-task state is covered in [docs/debugging.md](debugging.md).

### Run a management command

```bash
scripts/manage.sh <command> [args...]
```

Always runs inside the Docker container so it targets PostgreSQL, through the compose files of the stack `.env` describes: the production overlays (and the proxy and anchoring overlays where `.env` turns them on), unless `.env` says `DJANGO_MODE=development`. [scripts/logs.sh](../scripts/logs.sh), [backup.sh](../scripts/backup.sh) and [restore.sh](../scripts/restore.sh) choose their files the same way. A bare `docker compose run` without the overlays runs a deployment's command under development settings against the production database, with no boot guards. A one-off command these scripts run on a deployment mounts the checkout at `/code`, so it runs the checkout's code under production settings: update the image and the checkout together. See [docs/management-commands.md](management-commands.md) for the full index. When `.env` says development and the running web container says production, the operator scripts refuse and name the line to correct, because the base file would recreate the production database container.

### Open a Django shell

```bash
scripts/manage.sh shell
```

An interactive Python shell with Django configured. `Recording`, `User`, and other models are accessible after importing.

### Open a database shell

```bash
docker compose exec db psql -U $DB_USERNAME $DB_NAME
```

Direct PostgreSQL shell. Useful for ad-hoc queries; for writes prefer the Django shell or a management command so audit trails are kept.

## Audit and compliance

### Query the federation audit log

`FederationAuditLog` records one row per inbound federation request that reached the access-decision stage — successful accesses and access denials, but **not** auth failures (those are in the Django `WARNING` log). The table answers the compliance question "which peer, acting on whose behalf, accessed which object when, with what outcome". See [federation/README.md](../federation/README.md#federationauditlog) for the model schema and operational policy (append-only, retention, indistinguishability invariant).

Common queries via the Django shell:

```python
scripts/manage.sh shell
>>> from federation.models import FederationAuditLog

# What did peer X access in the last 24 hours?
>>> from datetime import timedelta
>>> from django.utils import timezone
>>> cutoff = timezone.now() - timedelta(hours=24)
>>> FederationAuditLog.objects.filter(
...     peer__url="https://peer.example.com",
...     created_at__gte=cutoff,
... ).order_by("-created_at")

# Who accessed recording with pk=42?
>>> from django.contrib.contenttypes.models import ContentType
>>> from recordings.models import Recording
>>> ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
>>> FederationAuditLog.objects.filter(
...     target_content_type=ct, target_object_id="42"
... ).order_by("-created_at")

# All denials by a remote user in the last week
>>> FederationAuditLog.objects.filter(
...     remote_user_id="user-42",
...     status_code__in=(403, 404),
...     created_at__gte=timezone.now() - timedelta(days=7),
... )
```

Retention is the deployment's regulatory minimum — HIPAA-style deployments must keep at least 6 years. A management command for CSV export (SAR / breach response) is planned; query via shell or admin until then.

**Where to look for grant-deletion history.** `FederationAuditLog` records inbound access events, not administrative grant changes. When investigating "what happened to peer X's grants" — for example after deleting a peer, which cascades to every `AccessRight` row for that peer (see [federation/README.md](../federation/README.md#peer-deletion)) — look at `activity.models.ObjectChangeLog` instead. Each cascaded grant produces a delete entry with the full `before_state`, captured by the activity app's `pre_delete` signal.

```python
>>> from activity.models import ObjectChangeLog
>>> from django.contrib.contenttypes.models import ContentType
>>> from epicurrents.models import AccessRight
>>> ar_ct = ContentType.objects.get_for_model(AccessRight)
>>> ObjectChangeLog.objects.filter(
...     content_type=ar_ct, action=ObjectChangeLog.ACTION_DELETE
... ).order_by("-created_at")[:20]
```

The activity signal only fires inside an API request context, so peer deletions performed via the Django shell or admin bypass it. Use the federation API endpoint for any deletion where audit retention matters.

**Tuning per-peer download limits.** Federated download paths enforce a per-peer daily byte budget and per-minute request rate to bound exfiltration by a compromised peer. Defaults (1 TiB/day, 60 req/min) are conservative for the abuse case; legitimate bulk workflows may need to raise them. Set `FEDERATION_PEER_DAILY_BYTE_LIMIT` and/or `FEDERATION_PEER_DOWNLOAD_RATE_LIMIT` in `.env` (`0` disables the corresponding limit) and run `docker compose up -d`. Investigate suspected runaway clients via `FederationAuditLog` filtered on `status_code=429`. Full design rationale and the charging model (which charges full file size even for Range / slice requests) is in [federation/README.md](../federation/README.md#rate-limiting-and-quotas).

### Security log stream

Separate from `FederationAuditLog` and the `activity` audit trail (which record *data access* and *data changes*), the application emits a stream of security-relevant *operational* events — authentication failures, permission denials, rate-limit hits, federation auth failures, and audit-integrity alarms — to a dedicated logger so an external SIEM or log shipper can alert on them.

- **Logger name:** `epicurrents.security`
- **Level:** `WARNING`
- **Pivot field:** `security_event_type` — emitted as a discrete JSON key in production (alongside structured fields like `actor_id`, `ip`, `reason`), not just inside the message text. Alert rules filter on it.

The well-known event types (the authoritative per-event field list lives in the [epicurrents/security_log.py](../epicurrents/security_log.py) module docstring, which a contract test keeps in sync):

| Prefix | Event types | Signal |
|---|---|---|
| `auth.*` | `login_failed`, `login_lockout`, `login_blocked`, `password_reset_rate_limited`, `2fa_lockout`, `code_lockout` | Credential attacks, brute force |
| `permission.*` | `denied` | IDOR probing, escalation attempts |
| `federation.*` | `auth_failed` | Cross-instance auth probing or a misconfigured/compromised peer |
| `notifications.*` | `subscription_rejected` | SSRF probe via a push endpoint |
| `audit.*` | `hash_verification_failed`, `chain_break`, `chain_gap`, `genesis_invalid`, `hash_key_missing`, `derived_state_mismatch`, `derived_state_no_digester`, `anchor_mismatch`, `anchor_publish_failed` | Audit-trail tampering or corruption — highest severity |
| `system.*` | `heartbeat` | The one event that reports nothing wrong. Every five minutes, carrying `interval_seconds` and no identifier. Alert on its **absence**: a stream of security events alone is silent on a healthy system, so an off-host sink cannot tell calm from a severed connection without it. Its silence covers the beat scheduler, the worker, the logging configuration, the shipper and the network at once |

**Ship it off-host.** All services log to container stdout; a compromise of `web` or `celery` can rewrite or truncate local logs, so the security stream must be shipped somewhere the application cannot reach. A worked Loki + Promtail + Grafana setup — parsing the JSON, promoting `security_event_type` to a label, and a starter set of alert rules (audit tampering, federation auth failures, login brute force, permission-denial spikes) — is in [examples/observability/](../examples/observability/):

```bash
docker compose -f docker-compose.yml \
  -f examples/observability/docker-compose.observability.yml \
  --profile observability up -d
```

That example runs the sink on the application host, which makes it a good way to learn the queries and no use at all as tamper evidence — an attacker who can rewrite the logs can rewrite the copy sitting beside them. For the arrangement that satisfies the sentence above, the sink lives on a second machine along with the alerting and the backup repository: [examples/evidence-host/](../examples/evidence-host/). Its dead-man rules are the part with no local equivalent, because they fire on the application host going quiet, and nothing hosted there can report on its own silence.

**Celery tasks log through Django, not Celery.** `CELERY_WORKER_HIJACK_ROOT_LOGGER = False` is what makes that true, and it is load-bearing for this stream rather than a style preference. `epicurrents.security` has no handler of its own and propagates to root; Celery replaces root's handlers on worker startup by default, so with the hijack on, every security event emitted from a task is plain text while the rest of the production stream is JSON. The events that suffer most are the ones that matter most — `audit.chain_break`, `audit.chain_gap`, `audit.genesis_invalid` and `audit.derived_state_mismatch` all come from `verify_audit_integrity`, a beat task. Any consumer parsing the line as JSON matches none of them, and nothing reports the mismatch.

**Never log raw PII.** Callers hash usernames and emails before passing them to the logger (`actor_id`, an integer FK, is fine); this matters more once the stream leaves the host. The rule is enforced by convention at the call site — see [Cross-cutting rules → Log security-related activity](agent-rules/cross-cutting-rules.md#log-security-related-activity).

### Security headers

Production emits, in addition to nosniff / X-Frame-Options:

- **Strict-Transport-Security** — see the HSTS ramp below.

- **Referrer-Policy: `same-origin`** (via `SECURE_REFERRER_POLICY`).
- **Permissions-Policy** denying browser features the platform does not use (camera, microphone, geolocation, …) — override with `PERMISSIONS_POLICY`.
- **Content-Security-Policy** — see the rollout below.

CSP is **enforced** in production (`CSP_REPORT_ONLY=False`). It shipped report-only while the policy had never been checked against a running deployment; that pass is done, and a control that is off unless an operator knows to turn it on is off nearly everywhere. The baseline permits no third-party origin at all — Pyodide's runtime is vendored same-origin under `/vendor/pyodide/<version>/`. No inline script runs. The application's bootstrap is a file, [frontend/public/boot.js](../frontend/public/boot.js), and a view that renders a page with a script in it goes through `with_inline_scripts` in [epicurrents/csp.py](../epicurrents/csp.py), which gives the response a nonce. A `frontend/dist` built before `boot.js` existed has the scripts inline and does not start under this policy, so the frontend and the backend are deployed together.

**Nothing collects violation reports server-side.** Reading them means a person with the browser console open, not a log to grep. That is the whole reason enforcement is the default: an enforced policy fails visibly, where report-only on a deployment nobody is watching reports to no one.

The tuning pass covered the base platform and an installed project plugin across the SPA, viewer, upload and library views. Two configurations were **not** covered — the dicom plugin, whose OHIF viewer is a submodule that was not checked out at the time, and any project whose own views reach an external origin. If you are running either, go report-only for a cycle first:

1. Set `CSP_REPORT_ONLY=True` in `.env` and run `docker compose up -d`.
2. Exercise the app — especially the viewer and any project-specific view — with the browser console open.
3. Extend `CONTENT_SECURITY_POLICY` (in `.env`, or in the project's `settings.py`) until no legitimate use produces a violation.
4. Remove the `CSP_REPORT_ONLY` override so the enforcing default applies again, and run `docker compose up -d`.

Adding a `report-uri` / `report-to` directive to `CONTENT_SECURITY_POLICY` lets a collector gather violations instead, which is worth doing on a deployment with users you cannot ask.

The baseline policy is in [epicurrents/settings/production.py](../epicurrents/settings/production.py); override it wholesale via the `CONTENT_SECURITY_POLICY` env var. An override written before this version may still name `'unsafe-inline'` in `script-src`; remove it, since with it the policy stops no injected script.

#### The HSTS ramp

`SECURE_HSTS_SECONDS` defaults to **300 seconds**, not the year that hardening guides recommend. The header is a one-way promise: a browser that has seen `max-age=31536000` refuses plain HTTP to the host for a year, and there is no mechanism to recall that from clients which already cached it. On a deployment whose certificate renewal has not yet been proven, a year-long value converts a lapsed certificate — or a domain that has to move — from a rollback into a year-long outage for everyone who visited in the meantime. Five minutes gives the same protection against an active downgrade attempt, and costs nothing to raise.

Raise it in steps, each after the previous value has served without incident, and only once the certificate has renewed at least once on the real domain:

| Value | When |
|---|---|
| `300` | Default. First deployment, certificate not yet renewed. |
| `3600` | Issuance and renewal both observed working. |
| `604800` | A week of normal operation. |
| `31536000` | Steady state. |

`SECURE_HSTS_PRELOAD` stays `False` until the year-long value has been serving without incident *and* every subdomain of the registered domain is HTTPS-only. Submission to the browser preload list is effectively irreversible — removal requests take months to propagate and cannot be forced.

The header comes from Django, never from the proxy, so the two layers cannot drift apart. Caddy-served static responses do not carry it; they do not need to, since the browser applies the policy per host and every SPA document response comes from Django.

### CSRF enforcement

The REST API is built on Django Ninja with the mounts running `csrf_exempt`, so cross-site request forgery protection on state-changing requests does not come from Django's middleware. It comes from three layers working together:

- **SameSite=Lax cookies** stop the browser attaching the session cookie to cross-site requests in the first place.
- **An explicit token check** runs for every session-authenticated unsafe request (POST/PUT/PATCH/DELETE) through `enforce_session_csrf` in [epicurrents/auth.py](../epicurrents/auth.py). The SPA reads the `csrftoken` cookie — seeded on the served `index.html` document — and echoes it back in the `X-CSRFToken` header; the backend rejects a session write that lacks a valid token with HTTP 403.
- **A body is read only as declared JSON.** Login and password reset have no session to check a token against, so every mount's `JSONParser` ([epicurrents/parsers.py](../epicurrents/parsers.py)) answers 400 to a body whose `Content-Type` is not `application/json`. A page on another site can send a form without asking the browser's permission, but not that type. A refusal that the browser marks as sent by another site is logged as `auth.cross_site_body_refused`. The two endpoints that read the raw body themselves, `PUT /api/v1/viewer-config` and the DICOM contacts route, rely on the token check. This layer has no switch and holds in development too.

Federated peers (FederatedBearer JWT) and share-token callers authenticate with credentials a browser does not send automatically, so they are not a CSRF vector and bypass the check by design.

The master switch is `SESSION_CSRF_ENFORCED`:

- **Production** defaults it to `True`. Leave it on. Turning it off removes the token layer, leaving only SameSite.
- **Development** defaults it to `False`, because the Vite dev server serves the SPA from a different origin than the API and cannot read the `csrftoken` cookie to echo it back, and host tooling (httpie, curl) would otherwise need a token on every write. Set `SESSION_CSRF_ENFORCED=true` in a dev `.env` to exercise the production path locally — you then need to send the `csrftoken` cookie value back as the `X-CSRFToken` header on each write.

A 403 with "CSRF verification failed" on a logged-in user's write almost always means the SPA did not receive or could not read the `csrftoken` cookie. Confirm the served `index.html` set the cookie (check the response headers on the document request) and that the browser is sending it back on the API call.

### API rate limiting

A global request-rate throttle ([epicurrents/throttle.py](../epicurrents/throttle.py)) caps how fast a single identity can hit the REST API, complementing the auth-specific throttles (login per-username, password-reset per-email, federation per-peer). It bounds upload/annotation/library flooding and share-token enumeration.

The key design point is that it never keys naively on client IP. Deployments serve NAT'd shared-egress groups — a classroom annotating from one access point, a hospital behind a corporate proxy — that all present as a single address, so a per-IP throttle would lock out a whole room for one user. A signed-in caller is counted per account alone. A caller without an account is counted against the client IP always (an IPv6 client by its /64, since it picks its own addresses within one), and in addition against the `share_token` they present from that IP and against their session when the server holds it; the IP tier is the one that shares a ceiling across a NAT, and the one that binds an enumeration, since a token or a cookie is whatever the caller sends. Plugin API mounts (`/plugin/<name>/api/vN/`) are throttled like any other.

**Behind a proxy of your own, set `TRUSTED_PROXIES`.** A deployment that leaves it unset sees every request come from the proxy's own address, so all callers without an account share one IP bucket and one bucket per share token: 1000 requests a minute between them, which one client can spend for everyone. Signed-in callers are unaffected. The bundled proxy overlay sets it to its own `caddy` service. An entry is a CIDR range or a host name, which is looked up again every 30 seconds, and within a second or so when a request comes from an address it did not have, so a recreated proxy is soon recognised. The client is the last address in `X-Forwarded-For` that is not itself listed, so every hop of a chain, a CDN's ranges included, has to be listed; with one missing, that hop is taken for the client. Addresses further left are the client's own claim and are never used. List the proxies' own addresses, never a range that clients connect from too, such as all of `10.0.0.0/8` on an institutional network: a client inside a listed range is taken for a proxy, and behind a proxy that appends it can then claim any address.

It is **on by default in production**, off in development, gated by `API_THROTTLE_ENABLED`. Limits:

- `API_THROTTLE_RATES` — per-minute ceilings for identified callers, keyed by scope. Defaults: `default` 300/min, `upload` 30/min. Override the individual values with `API_THROTTLE_RATE_DEFAULT` / `API_THROTTLE_RATE_UPLOAD`.
- `API_THROTTLE_SCOPE_MAP` — ordered `(path-prefix, scope)` pairs mapping paths to a scope; first match wins, everything else is `default`.
- `API_THROTTLE_IP_RATE` — the single high ceiling (default 1000/min) per client IP for every caller without an account, share-token readers included. Set to `0` to defer IP-level limiting entirely to the reverse proxy. With `0`, nothing in the application bounds token guessing by a caller without an account, since every guessed token is a fresh bucket of its own, nor what one link serves in total, since a token is counted per address: the proxy must then rate-limit the share-token routes per address.

A throttled request gets HTTP 429 with a `Retry-After` header and emits a `throttle.rate_limited` security-log event (the event carries the identity *kind*, not the identity itself). The throttle fails open: a cache outage lets requests through rather than 500-ing the API.

A project plugin that runs a shared-account population (the canonical case is a classroom on one student login) can disable or raise the limits in its `settings.py` — set `API_THROTTLE_ENABLED = False`, or widen `API_THROTTLE_RATES`. Because such a deployment keys everyone onto one `user` identity, the per-user ceiling is the one that bites; raise it or turn the throttle off there.

### Share tokens in access logs

A `?share_token=` in a URL is a credential: whoever holds it reads what it was given for. The web container's access log ([docker-compose.prod.yml](../docker-compose.prod.yml)) and the bundled proxy's ([caddy/Caddyfile](../caddy/Caddyfile)) record the path of a request without its query string or `Referer`, and so do the server error records of both. The development server logs whole URLs. Another proxy in front of the platform needs the same: configure its log format to leave the query string and the `Referer` out.

Logs written before 0.4 hold the tokens in clear. Delete them, or withdraw the share links that were in use, if anyone who may read the logs may not read the recordings; a new link is one click for the sharer.

### Keyed digests

Every digest the platform keeps or serves of annotation text, audited field values, search text or a reset address is an HMAC under `DIGEST_KEY`; the security log's hashes of usernames and addresses stay unkeyed so a SIEM can correlate them ([epicurrents/README.md → Keyed digests](../epicurrents/README.md#keyed-digests)). `init_env` generates it on a new deployment. On one upgraded from an earlier release, add the key once and recompute what the earlier release stored:

```bash
# On the host, in the deployment root, with COMPOSE_FILE set as "Dev vs production compose" shows.
# A key .env already sets is left alone.
grep -q '^DIGEST_KEY=.' .env || {
    { grep -v '^DIGEST_KEY=' .env || true; } > .env.new
    printf 'DIGEST_KEY=%s\n' "$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')" >> .env.new
    chmod 600 .env.new && mv .env.new .env
}
docker compose up -d        # the containers read .env at start
```

Then run `rekey_digests` at its place in [the upgrade order](#upgrade-from-03-to-04): after `restore_performer_keys` and before `seal_audit_history`. Until the key is set, `manage.py check` warns `epicurrents.W050` and digests use a key derived from `SECRET_KEY`. `rekey_digests` recomputes every annotation's digest and scrubs from the change log the values of withheld fields that rows written before still hold (uploaded filenames, import paths, processing errors, DICOM header values, channels' source labels), sealing each scrubbed row as an erasure does. A scrubbed row cannot be rolled back afterwards, which covers every change row written before the upgrade on a model whose withheld field is always set (recordings, media files, DICOM instances, series and studies, import jobs and their files) and some on others (channels, access rights): `--dry-run` counts the objects, and `--no-scrub` recomputes the digests only, for a site that needs one of those rollbacks first. It also removes the unkeyed search and reset-address hashes from older Activity rows, and counts dataset snapshots that name an annotation by its old text digest, which the snapshot route serves as `withheld`. Keep the key with the rest of `.env`; changing it later means running `rekey_digests` again.

A change row that holds such a value but does not verify is left unscrubbed and counted, because a scrubbed row is never sealed afterwards and would fail every integrity run for good. Two kinds fail only until they are repaired: a row whose performer was nulled by a deletion before the upgrade (`restore_performer_keys`) and an older row a restore brought back while the floor was set (`seal_audit_history`, floor out). After running those, run `rekey_digests` again; a row it still leaves is an integrity alarm, and keeps its value in the change log until it verifies. Once the alarm has been investigated, `rekey_digests --scrub-unverified` scrubs such rows as an erasure does, unsealed.

Run it again after three other events. A database restore to a point before the first run brings the old values back; follow [the restore order](#after-restoring-a-dump-from-before-the-upgrade). The command sees only the registrations of the project and plugins that are active, so a plugin disabled at the time keeps its rows until it is enabled and the command runs. A downstream project that moves a registration to `withhold=True` needs a run to clear what its rows held before.

### Audit hash floor

A change row hashed under the unkeyed `v1` algorithm, or sealed under it after an erasure, verifies against a SHA-256 anyone can compute, so a database writer could rewrite it with every check passing. `ACTIVITY_HASH_UNKEYED_THROUGH` names the highest row id that may still be unkeyed; past it such a row fails verification ([activity/README.md → Threat model](../activity/README.md#threat-model)). Rows written before this release also keep the state a rollback restores outside any keyed hash, and rows erased before it carry a seal that leaves out their performer, time, request and project. `seal_audit_history` seals them, and the floor goes into `.env` after it; [the upgrade order](#upgrade-from-03-to-04) gives the commands and where they fall among the others.

Once the floor is set, a row written before this release verifies and rolls back only if `seal_audit_history` sealed it, and a row erased before it verifies only if sealed. A row the command reports as failing verification is not sealed and cannot be rolled back; treat it as an integrity alarm. With the floor set the command seals nothing, and `restore_performer_keys --seal` is refused: either would certify whatever a database writer had left in an unsealed row. Every reseal therefore takes the floor out of `.env` first, which is the step outside the database, and certifies whatever the unsealed rows then hold: on a live database, run `verify_audit_integrity` with the floor still set beforehand and account for every row it names ([upgrade order](#upgrade-from-03-to-04)). `restore_performer_keys` writes back the performer key that rows of an account erased or deleted before this release lost, where the row's own hash names it ([activity/README.md → Subject erasure](../activity/README.md#subject-erasure-gdpr-art-17)). Name an account it cannot find with `--user-id`. If the integrity run reports `audit.user_sequence_behind` after a `loaddata` or a restore, set the user table's sequence past the key it names before anyone creates an account. A deployment created with `init_env` from this release on gets `ACTIVITY_HASH_UNKEYED_THROUGH=0` in its new `.env` and has no older rows to seal. One installed with 0.4.0 lacks the line and was keyed from its first row all the same: set it to `0` by hand and run `docker compose up -d` (a restart [keeps the old value](#after-making-code-changes)), then run `verify_audit_integrity` and `audit_unkeyed_floor`. A row that fails, or any printed value but `0`, is an integrity alarm and not a value to copy.

A deployment that had `ACTIVITY_HASH_KEY_V1` from its first row prints `0`. Until the line is set, `manage.py check` warns `activity.W001` and each integrity-check run logs a warning. Leave it unchanged afterwards: no release writes an unkeyed row while a key is configured, so the value never needs to rise.

### Bound the workers

`CELERY_MEM_LIMIT` and `CELERY_CPUS` cap the worker container; `CELERY_CONCURRENCY` sets how many jobs run inside it. The two caps default to unset, which compose emits as no limit, and production warns at boot while the memory limit is unset. Setting `CELERY_MEM_LIMIT=0` is how you record a deliberate decision to run unbounded; it silences the warning without applying a cap. The pool size does carry a default of 2, because celery's own default is the host's CPU count, which sizes the container's peak by the host rather than by the workload.

The `0` idiom does not carry across to the pool. Celery reads a non-positive `--concurrency` as no value at all and falls back to the CPU count, so `CELERY_CONCURRENCY=0` restores the unbounded pool instead of recording a choice about it. Production warns at boot if it finds one.

The workers are the only tier worth capping. A denoise or a leadfield computation allocates in proportion to the recording rather than to request volume, so one large job can consume the host — and when it does, the kernel's OOM killer chooses by score, not by blame. Postgres is large, long-lived and shared-memory heavy, which makes it a strong candidate, so an ingest job takes the database down with it. `web` and `db` have no equivalent failure mode and are left unbounded.

**What the host can spare.** For a single-host deployment:

1. Start from total host RAM.
2. Subtract what Postgres will use (`shared_buffers` plus roughly `work_mem` × `max_connections` in the worst case; the stock container settles around 1–2 GB on a small host).
3. Subtract the web tier: roughly 200–400 MB per gunicorn worker, so `GUNICORN_WORKERS` × that.
4. Subtract about 1 GB for Redis, the proxy and the operating system.
5. Give the remainder to `CELERY_MEM_LIMIT`, rounded down.

On an 8 GB host with two gunicorn workers that lands near 4 GB.

**What the jobs will ask for.** A worker child sits at about 160 MB once it has run a signal job, and the job itself is added on top of that:

| Job | Peak above the floor |
|---|---|
| EEG lead field | ≈ 190 MB at the 7.5 mm default grid, ≈ 820 MB at 5 mm on a 10-05 montage |
| Recording ingest | Negligible — the EDF passes are per-data-record rather than whole-file |

**Check the two against each other.** Multiply the largest job you expect by `CELERY_CONCURRENCY` and confirm it fits inside `CELERY_MEM_LIMIT`. The defaults — a pool of 2 under a 4 GB cap — hold two concurrent lead-field builds at the 5 mm grid with room to spare, and the cap is what stops a finer grid, or a signal-processing job added later, from taking the host down with it. The same arithmetic is why the pool is pinned rather than left to celery's default: on a 4-core host the cap would have to hold four jobs instead of two.

Set `CELERY_CPUS` only if the workers are starving the web tier of CPU. A limit there bounds throughput rather than survival, and it does not change the pool size, so setting it below `CELERY_CONCURRENCY` leaves the children contending for a fraction of a core each.

**Telling a limit that is too low from a job that is genuinely broken.** A container killed for exceeding `mem_limit` exits 137 and the task disappears without a Python traceback, which reads like a crash:

```bash
docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}}' $(docker compose ps -q celery)
```

`OOMKilled` true means the cap, not the code. Raise `CELERY_MEM_LIMIT` and re-run the same recording before looking for a bug.

## Secrets

### Send a site its secrets

A relay password or an Entra client secret often sits with someone who has no shell on the site, and ordinary mail is no place for it. Where the site's operator can make the credential themselves in the relay's or Entra's own console, that is better: nothing travels. Otherwise it goes as a sealed file, encrypted to a key only root on the site can read and signed with the release key. It needs the host agent ([Remote maintenance](#remote-maintenance)), installed but not necessarily enabled.

**Once per site.** The operator makes the site's key:

```bash
sudo /usr/local/lib/epicurrents-updater/epicurrents-updater.sh secrets-key
```

Within a minute its public half can be downloaded from the site's Maintenance tab, by staff and superusers. Whoever holds the release key signs in there, over HTTPS, downloads it and stores it under a name of their own:

```bash
.venv/bin/python scripts/lib/seal_secrets.py trust north north.example.org.pub --downloaded
```

Use `--downloaded` only for a file you downloaded yourself. Where the tab is off or you have no account, the operator mails what `secrets-key` printed, and `trust` without the option asks for the fingerprint they **read out over the telephone**: a key somebody swapped in the mail fails there, and nowhere else.

**For each rotation.**

1. Make the new credential beside the old one. Entra keeps several client secrets at a time, and most relays several passwords.
2. Seal it, on the machine that signs releases. A secret is asked for and not shown; a setting that is none can be given as `KEY=value`:

    ```bash
    .venv/bin/python scripts/lib/seal_secrets.py seal north EMAIL_HOST=smtp.example.org EMAIL_HOST_PASSWORD
    ```

3. Mail the file it wrote. It can be applied for 14 days (`--days`), at this site only, and not after a newer one.
4. The operator applies it. The command shows which settings change, and the values of those that are not secret:

    ```bash
    sudo /usr/local/lib/epicurrents-updater/epicurrents-updater.sh apply-secrets FILE
    ```

5. Check that the credential works, with the test mail on the Maintenance tab or a sign-in with an external account. The platform answers ready with a wrong one.
6. Revoke the old credential and delete the file.

A password with a space, a quote, or one of `$`, `#` and the backslash is refused, because readers of `.env` disagree about those characters; generate another. The settings a file can carry are `EMAIL_*`, `OIDC_*` and `BORG_MONITOR_URL`. An operator with root can read the applied values in `.env`; the file protects them on the way and keeps them off the screen. A password that has been sent by ordinary mail before is exposed already, so rotate it first. What is checked, and how a failed change is undone, is in [scripts/updater/README.md → Sealed files](../scripts/updater/README.md#sealed-files).

### Rotate the generated secrets

The database, Redis and Borg passwords are made on the host and never need to leave it, except for the copy of the Borg passphrase kept elsewhere. Run these in the deployment root as the account that owns `.env`, with `COMPOSE_FILE` set as [Dev vs production compose](#dev-vs-production-compose) shows, and not while an update runs. This defines what each of them uses:

```bash
new="$(openssl rand -hex 32)"
put() {
    sed -i -f /dev/stdin .env <<< "s/^$1=.*/$1=$new/"
    printf '%s\t%s\n' "$1" "$(date -u +%Y%m%d-%H%M%S)" >> .env.rotated
}
```

Make a fresh `new` for each secret. `.env.rotated` holds names and times and no values; [update.sh](../scripts/update.sh) reads it, so that a rollback to an older snapshot keeps the new secret instead of restoring one that opens nothing.

**Database.** Postgres reads `DB_PASSWORD` only when it creates an empty database, so the role is changed first:

```bash
printf "ALTER ROLE CURRENT_USER PASSWORD '%s';\n" "$new" \
    | docker compose exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    && put DB_PASSWORD && docker compose up -d
```

**Redis.** The recreate gives the server and everything that connects to it the new password:

```bash
put REDIS_PASSWORD && docker compose up -d
```

**Borg passphrase.** Each repository holds its own key, so each is changed, the local one and the remote one. An append-only remote allows it. Store the new passphrase [off the host](#keep-the-passphrase-somewhere-the-host-loss-cannot-reach) before anything else, since a run that stops half way leaves the two repositories on different ones:

```bash
echo "$new"    # into the password manager, now
docker compose stop borg
change() {
    printf '%s\n' "$new" | docker compose run --rm -T --entrypoint sh borg -c \
        'IFS= read -r BORG_NEW_PASSPHRASE; export BORG_NEW_PASSPHRASE; borg key change-passphrase "$1"' sh "$1"
}
change /backup                                                       # the local repository, unless it is off
change "$(sed -n 's/^BORG_REMOTE_REPO=//p' .env)"                    # the remote one, if there is one
put BORG_PASSPHRASE && docker compose up -d borg
```

Then list the archives of each repository, [export both keys again](#export-the-repository-keys-one-per-repository) and destroy the old exports. The passphrase wraps the repository's key and the archives are not encrypted anew, so someone who holds the old passphrase **and** an old copy of the repository or an old key export can still read them. An append-only remote keeps the old key in its history as well. After a real leak, start a new repository.

## Backups

### Take a backup

```bash
scripts/backup.sh
```

A deployment installed from a package has this script and `restore.sh` at its root, so they are `./backup.sh` and `./restore.sh` there. Releases up to 0.3 carried neither.

Creates a Borg backup (database dump, recordings, media uploads and DICOM files) and applies the retention policy: every archive is kept for three days, and after that the newest of each day, week and month as `BACKUP_KEEP_DAILY`, `_WEEKLY` and `_MONTHLY` say. Backups land in the `borg-data` named volume, mounted at `/backup` in the borg container.

### List existing backups

```bash
scripts/backup.sh --list
```

### Restore from a backup

```bash
scripts/restore.sh
```

Interactive: choose an archive, choose what to restore (the database, or the database and the recording, media and DICOM files). File extraction runs through the `borg-restore` compose service, which mounts the data volumes read-write. **Stop the stack first** unless you really mean to overwrite a running system.

The database is dumped in PostgreSQL's custom format and restored with `pg_restore`, without roles or ownership, into whatever account `.env` names. The script drops and recreates the database schema first, because `pg_restore` replaces only the objects in the dump and a table from a later migration would otherwise survive and fail the `migrate` that follows; a restore that fails after that point leaves an empty database. The submission spool's rows are left out of every dump, the borg archives and the pre-update snapshots alike, because a row joins a contributor to the recording their file becomes ([recordings/README.md → Submissions](../recordings/README.md#submissions)). A restore or a rollback therefore discards every file waiting in a submission pool's spool. Its contributors are not told, and a file that reached the spool from a project's own route may exist nowhere else. With [audit chain anchoring](../examples/evidence-host/README.md#audit-chain-anchors) on, restoring a dump older than the newest anchor makes the evidence host page `chain_shortened` once for every shard written since the dump; note the restore where whoever answers that page will find it.

**What was closed since the backup stays closed.** The restored database holds every account erased, grant revoked and recording purged since the archive was made. Before it starts the application, the script lists these from the records in `update/`, asks, and applies them again (`manage.py reapply_closures`; [maintenance/README.md → Erasures and rollbacks](../maintenance/README.md#erasures-and-rollbacks)). Read the output: it names the accounts whose earlier password or second factor works again, which need to change it once more. Everybody is signed out, since sessions ended since the backup would be valid again. If something could not be applied, the script asks whether to start anyway; if the replay did not run to its end, the application stays stopped until it has. The records of the newest archive are added to the host's own first, so on a replacement host point the script at a repository that has it. After a restore made any other way, run `manage.py reapply_closures --end-sessions` yourself before users return.

**Restoring to undo a deletion or a revocation.** The replay would apply it again. Pass the time before it happened, in UTC: `scripts/restore.sh <archive> --discard-closures-after 2026-12-23T08:30`. What was closed after that time is left as the backup has it, for later restores too, and everything before it is applied. Erased accounts are erased again whatever the time is, and accounts whose earlier password works again are named. A deletion that answered a data subject's request and falls after the time has to be repeated by hand.

### Rehearse a restore

```bash
scripts/restore-drill.sh
```

An untested restore is a hypothesis. The drill seeds a database row and a recording file, backs both up through the same borgmatic config production uses, destroys the database volume and unlinks the file, restores, and asserts the row came back and the file is byte-identical. It also asserts both halves were genuinely gone before the restore, so a drill whose destroy step quietly did nothing cannot report a pass, and that a seeded submission spool row did not come back while its table did.

Everything runs under a dedicated compose project with its own network and volumes, and it publishes no host port, so it is safe to run alongside a live deployment. Pass `--keep` to leave the scratch stack up for inspection instead of tearing it down. Expect a few minutes: the run builds the image, initialises Postgres twice and creates a real Borg archive.

What the drill does not cover: an off-host repository (it exercises the local one), and whether anyone would notice a failing backup — that is [monitoring](#know-when-a-backup-fails).

### Know when a backup fails

A backup that has been failing for six weeks looks exactly like one that has been working, until a restore is attempted. Two independent reports close that:

- Every failure writes an `EPICURRENTS_BACKUP_FAILURE` line to the `borg` container's log, naming the repository and the error. The token is stable operator-visible API — build the log-shipper rule on it. Both borgmatic's own error hook and the entrypoint's fallback emit it, so the rule also catches borgmatic failing before it runs any hook at all.
- Setting `BORG_MONITOR_URL` to a Healthchecks-compatible ping URL (healthchecks.io, a self-hosted Healthchecks, anything speaking the same protocol) makes each run ping on start, finish and failure. The ping carries no content by default — the monitor is a third-party destination and "a backup failed" is the whole signal it needs. `BORG_MONITOR_SEND_LOGS=true` attaches the run's log tail, which is worth turning on when whoever gets paged has no shell access to the host; it is registered as a processor flow in [gdpr-compliance.md](gdpr-compliance.md#processor-and-cross-controller-flows).

The monitor is the stronger half, because it also alerts on *silence*. A hook inside the container cannot report that the stack is stopped; a monitor expecting a periodic ping notices exactly that. Treat the URL as a secret — anyone holding it can report your backups as healthy.

The borg container warns at start when either `BORG_MONITOR_URL` or `BORG_REMOTE_REPO` is unset, and the web container refuses to leave the local-only case unacknowledged: production with an empty `BORG_REMOTE_REPO` logs a warning at boot unless `BACKUP_LOCAL_ONLY=true` says the choice was deliberate.

### Choosing which repositories to write to

Two tiers, selected independently, and they are not substitutes — they fail in different ways:

| Failure | Local repository | Remote, append-only |
|---|---|---|
| Operator error, a bad migration | Yes, and fastest — no network in the path | Yes |
| Disk failure | Only if the volume is separate storage | Yes |
| Host loss | No | Yes |
| Host compromise, an attacker with root deleting archives | No | Yes |
| Provider or datacentre loss | No | Yes |

The bottom two rows are why the remote tier is append-only. An attacker with root on the application host holds the passphrase and can destroy any repository that host can write to, so a second copy is only worth what its write restriction is worth. Moving the local repository onto a separately mounted volume raises it one row and no further — it is still writable from the same machine.

By default the local tier is on. It is worth keeping: it is the one used for the ordinary case — something deleted an hour ago, restored at disk speed without depending on the remote host being reachable — and dedup plus compression mean the second copy is far smaller than the data it covers. Note that a stock deployment puts it on the same disk as the data, so out of the box it protects against mistakes rather than against hardware.

Set `BACKUP_LOCAL_ENABLED=false` for the remote-only arrangement, which is the right choice when disk is tight and an append-only remote is already in place. `BORG_REMOTE_REPO` must be set if you do: with both tiers off there is nowhere to write, and rather than emit a configuration that backs up nothing while reporting success, the backup container refuses to start. The web container logs the same at boot, because a refusal inside a container nobody opens is not a signal.

A value outside `true`/`false`/`yes`/`no`/`on`/`off`/`1`/`0` is also refused rather than treated as the default. `BACKUP_LOCAL_ENABLED=flase` quietly keeping the local tier would leave an operator believing they had turned it off, with nothing about the running system distinguishing the two.

### Expire the remote repository

The retention the deployment sets (`BACKUP_KEEP_DAILY`, `BACKUP_KEEP_WEEKLY`, `BACKUP_KEEP_MONTHLY`) is applied to both repositories, but on the append-only remote it only marks archives as deleted. Borg keeps the data until the repository is compacted by someone with full access, and the host has append-only access precisely so that it cannot do that. Left alone, the remote grows without bound and keeps everything it was ever sent, including data an account erasure removed everywhere else, which makes the retention stated in [gdpr-compliance.md](gdpr-compliance.md#data-inventory) untrue.

Compaction therefore runs on the remote side, on a schedule, by whoever administers the remote: `borg compact` against the repository with full access, at least once per retention period and preferably monthly. Before compacting, check that the deletions the host recorded since the last compaction are the ones the retention policy explains: a compromised host can also only mark archives as deleted, and compaction is the moment those deletions become permanent. Record the schedule and who runs it with the deployment's records of processing; the erasure procedure relies on it. Record its interval in `.env` as well, as `BACKUP_REMOTE_COMPACTION_DAYS`: `manage.py check` warns while a remote is configured without it, and the [backup horizon](#the-backup-horizon) cannot be computed.

### The backup horizon

The horizon is how long after a moment every copy of the database taken before it is gone. A project that pools a file the server held dates the file past it, so that no backup still holds the copy the file was made from. [epicurrents/backup_horizon.py](../epicurrents/backup_horizon.py) computes it from what `.env` declares, as the longest of three terms:

| Copy | Term | Default retention |
|---|---|---|
| Borg archives | A bound on the age at which a prune removes an archive, from the three days every archive is kept, `BACKUP_KEEP_DAILY`, `_WEEKLY`, `_MONTHLY` and the gap between runs (`BACKUP_INTERVAL` plus six hours for the run itself) | 191 days at 7 / 3 / 5 |
| The append-only remote | The archive bound plus `BACKUP_REMOTE_COMPACTION_DAYS` | Unbounded without the setting |
| Snapshots under `backups/` | `BACKUP_SNAPSHOT_MAX_AGE_DAYS` plus a day | Unbounded without the setting: snapshots are kept by count |

The archive bound is not the retention's nominal length. Borg does not count an archive an earlier rule already keeps towards a later rule, so the monthly archives begin where the weekly ones end: at 7 / 4 / 6 an archive can survive 222 days, where "six monthly" would suggest about 180. The bound is checked against a port of borg's own prune.

`BACKUP_SNAPSHOT_MAX_AGE_DAYS` applies to every snapshot whatever its label, the pre-update and backup ones and those taken by hand alike. The snapshot an unfinished update waits to be rolled back to is the exception. [update.sh](../scripts/update.sh) applies the limit when it updates, and the host agent runs `update.sh --prune-snapshots` once a day. On a deployment without the agent, schedule that command yourself, or the limit holds only from one update to the next. Setting it below the archive bound keeps the snapshots from lengthening the horizon.

A project that relies on the horizon sets `BACKUP_HORIZON_REQUIRED`, and `manage.py check` then refuses the deployment (`epicurrents.E030`) while any term is unbounded or a value does not parse. Elsewhere only the remote term is reported, as a warning (`epicurrents.W030`).

The bound assumes the backups run. A stopped backup container, an unreachable remote or a run longer than six hours each delay a prune past it, which is what the [monitor](#know-when-a-backup-fails) is for. Copies outside the platform's view are beyond it altogether.

### Keep the passphrase somewhere the host loss cannot reach

`BORG_PASSPHRASE` lives in `.env`, and `.env` is deliberately in no archive — an archive carrying the passphrase that decrypts it is not a control. The consequence is that losing the host loses the ability to read the backups, off-host copies included. The passphrase therefore needs custody arranged *before* it is needed, not after:

- Store it in a password manager the deployment's operators can reach without this host, or seal it in an envelope held wherever the organisation keeps its other break-glass credentials.
- Record alongside it which repository it opens and where that repository lives. A recovered passphrase with no repository address is not a recovery.
- Rehearse the retrieval as part of the [restore drill](#rehearse-a-restore) at least once, from the custody store rather than from `.env`.

The same applies to the rest of `.env`: `SECRET_KEY`, `ACTIVITY_HASH_KEYS`, the federation Ed25519 private key and the VAPID keys are all unrecoverable from a backup. Losing `ACTIVITY_HASH_KEYS` specifically means the restored audit trail can no longer be verified, which is a compliance problem rather than an availability one.

The residual worth stating plainly: because the passphrase sits in `.env` on the host, anyone who copies both an archive and `.env` can read the archive offline. That is a custody problem, not a storage one — it is not fixed by where the archives are kept.

### Export the repository keys, one per repository

`repokey` encryption keeps the key *inside* the repository, wrapped by the passphrase. So an intact repository plus the passphrase is everything you need, and the export protects against a different failure from the one above: damage to the repository itself. Lose the few hundred bytes of the repository config and the archives beside it become unreadable with a passphrase that is perfectly correct.

**A deployment with off-host backups has two keys, not one.** The local repository and the remote one are initialised separately, and each `borg init` generates its own key. They are unrelated, and exporting one leaves the other unrecoverable. This is the part that is easy to get wrong, because both repositories hold the same archives and open with the same passphrase, so one export looks like it covers both.

Run the export in the borg container, which is where borg and the passphrase already are. From the deployment root, with a directory bind-mounted for the output because nothing writable is mounted there by default:

```bash
mkdir -p ~/borg-key-export
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -T \
    -v "$HOME/borg-key-export:/out" --entrypoint borg borg \
    key export /backup /out/borg-key-local.txt
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm -T \
    -v "$HOME/borg-key-export:/out" --entrypoint borg borg \
    key export "$BORG_REMOTE_REPO" /out/borg-key-remote.txt
```

Add whatever other compose overlays the deployment runs with, or the run reports the deployment's own containers as orphans. The container writes as root, so `chown` the results before copying them off.

Then move them off this host and delete the originals. Leaving them here protects against very little: the machine already holds the passphrase, and host loss is what the custody arrangement above is for.

Store the exports **apart from the passphrase**. Each export is still wrapped by it, so a file on its own is not a credential — but a file plus the passphrase is full read access to every archive in that repository, which is the pair an escrow arrangement exists to keep separated. `borg key export --paper` prints a checksummed block that can be put on paper and retyped, for the case where the storage holding your exports has failed too.

Re-export after any `borg key change-passphrase`, and after initialising any further repository. `update.sh` initialises one too, and says so, when the deployment runs the `borg` service and the repository is missing: that is how a production deployment without a domain gets its first.

## Updates

### Update to a new release

`scripts/update.sh` updates a running deployment and recreates its stack from one of two sources, then runs a shared tail: back up, rebuild the image, apply all pending migrations, collect static files, and recreate the application containers on the production overlay.

**From a distribution archive (default)** — for a deployment installed from a distribution tarball, with no git checkout. Drop the newer `epicurrents*.tar.gz` into `./update/`, with the `.manifest.json` and `.manifest.sig` files the packager wrote beside it, then run `./update.sh` from the deployment root. The archive is applied over the deployment, preserving `.env`, every secret file (below) and the data volumes. The glob looks at `./update/` itself, not its subdirectories; a package that sits anywhere else is named with `--archive FILE`.

**`./update/` is writable by the web and celery containers**, so a file found there may have been put there by a compromised web tier rather than by you. A plain `./update.sh` therefore does not choose among files: it refuses when `./update/` holds more than one `epicurrents*.tar.gz` (name the one to apply with `--archive FILE` and remove the others; one you did not put there is a sign of compromise), refuses a file whose modification time lies more than five minutes in the future, applies the file only when its signature verifies whatever flags are passed, and at a terminal shows the file's name, size, sha256, version and signature and asks before applying it (`--yes` skips the question; without a terminal it is not asked).

**A package is verified before anything is extracted.** The manifest names the package's version, project, plugins, converters and sha256; the signature is over the manifest, made with the release key the packager was given (`--sign-key`, see [packaging](getting-started.md#packaging-a-distribution-to-share)). `update.sh` verifies the signature against `RELEASE_KEY.pub` at the deployment root, which the previous package installed there, and against `RELEASE_KEY.next.pub` beside it when a release announced a successor key (or `--release-key PATH`, repeatable, names the keys to try; the first that verifies is reported on a `::key=` line), checks the hash, and refuses a package for a different project or plugin set, one without a converter the deployment's image installs (a directory under [bundled-converters/](../bundled-converters/), read from the archive itself), one that needs a newer `update.sh` than the installed one, and any archive that carries a link, a device node, a setuid file, a parent reference, a second top-level entry, or a `.env`, `.git/`, `backups/`, `update/` or `.epicurrents-files` member. Every package needs a signature that verifies against a release key: a missing manifest or signature, a signature no key on the host verifies and a host that cannot check one are all refusals, with or without a key at the deployment root. `--allow-unsigned` waives that on one run, and only for an archive named with `--archive` outside `./update/` (links followed): for a file in `./update/` the waiver would apply whatever a compromised web tier left there. A deployment without a key reads the next section. A package older than the installed release is refused unless `--allow-downgrade` is passed — a downgrade never migrates the database backwards, so rolling back to a snapshot is almost always what is meant — and `--require-newer` refuses one of the same version too. The archive and its sidecars are copied into a private directory under `backups/` before anything reads them, and the copy is what is verified and extracted: `./update/` is writable by the web containers, and a file checked where it lies could be exchanged between the check and the extraction. Every check runs before the snapshot, so a refused package changes nothing; so does a package whose unpacked size the disk under `backups/` cannot hold twice over. A host verifies with OpenSSL 3, or with `python3` and the `cryptography` package where the system OpenSSL is older; with neither the signature is reported as unverifiable, which `--require-signature` also refuses.

#### A deployment without a release key

Before [update.sh](../scripts/update.sh) required signatures, a package built without `--sign-key` applied with a warning, so a deployment that has only ever received such packages has no `RELEASE_KEY.pub` and refuses the next one. It has two ways forward.

- **Sign, which is the default and the recommendation.** On the build machine, once: `.venv/bin/python scripts/lib/release_sign.py keygen ~/.epicurrents/release.key`, and keep the private half off every deployment host. Copy `release.key.pub` to the deployment as `RELEASE_KEY.pub` at its root by a channel you trust, check that `python3 scripts/lib/release_sign.py key-id RELEASE_KEY.pub` on the host prints the id the build machine prints for the same file, and build every package with `--sign-key`. Each signed package ships the key again, and a successor key rotates it (see Remote maintenance below).
- **Stay unsigned, explicitly.** Build with `--unsigned`, copy the package from where it was built to a directory on the deployment host that only you can write (not `./update/`, and no other directory a container mounts; a package taken from `./update/` is refused, and so is one with a second name, a hard link, anywhere), and apply it by name: `./update.sh --archive ~/packages/epicurrents-myproject.tar.gz --allow-unsigned`. The Maintenance tab never applies an unsigned package.

#### Secret files never travel in a package

An env file other than the `.env.example` template (`.env`, `.env.*`), a private key, certificate or key store (`*.pem`, `*.key`, `*.p12`, `*.pfx`), an SSH private key (`id_rsa`, `id_ecdsa`, `id_ed25519`) and the evidence host's credential files (`shipper-password`, `anchor-signing-key`, `smtp-password`, `watchdog-url`) belong to the deployment they were made for, at any depth: a project or plugin is its own repository and may keep its own `.env` in its working tree. The packager leaves those names out of every copy, `update.sh` refuses a package that carries one, the overlay never writes one and the pruning never removes one, so `projects/<name>/.env` on the deployment stays the deployment's own. A package built before this rule may carry them; it is refused, and rebuilding it with the current packager is the fix.

`.env` is made readable by its owner only (0600), and `backups/` by its owner only (0700), on every run that changes the deployment, and every snapshot is written with umask 077: a snapshot holds a full database dump and a copy of `.env`. `init_env`, the bootstrap and the packaged start scripts create `.env` 0600 as well. A site that let another account read `.env` through its group loses that access, without a warning; grant it again only with a reason, since the file holds every secret of the deployment. The dev compose reads `.env` through its `.:/code` bind mount as `EPICURRENTS_UID` (1000 by default), so on a Linux checkout owned by another uid set `EPICURRENTS_UID` and `EPICURRENTS_GID` to the owner's ids, as `start.sh` and the bootstrap record them.

```bash
./update.sh --check-archive update/epicurrents-myproject.tar.gz
```

runs every check and stops: nothing is extracted, no container is touched, and it needs no container runtime. It also lists what sits under the package's directories in the tree that the package does not carry, for an operator who wants to clean by hand.

**The plugin set.** A package carries every plugin, its manifest lists them as `carried_plugins`, and the deployment's `EPICURRENTS_PLUGINS` decides which run: update.sh 9 and later accept a package that carries every plugin `.env` enables and never write the list, which [scripts/enable_plugin.sh](../scripts/enable_plugin.sh) changes. An enabled plugin missing from the manifest or from the archive is refused by name. A package without `carried_plugins`, or an update.sh before 9, holds the deployment to the manifest's `plugins` exactly. For such a package, `--adopt-plugins` applies one built with another plugin set and writes its list, in the manifest's order, to `EPICURRENTS_PLUGINS` in `.env` after the snapshot, so the migrations create the new plugin's tables and a rollback restores the previous list with the previous code. It needs the manifest, refuses a list naming a plugin the archive does not carry, and accepts a package of the installed version with a warning, as any update does without `--require-newer`. Adopting `dicom` generates `DICOM_UID_KEY` when `.env` has none. `--check-archive` with the flag reports the list on a `::plugins_set=` line. The sequence, from building the package on, is in [plugins.md](plugins.md#on-a-deployment-installed-from-a-package).

**Files a release removes are pruned.** The overlay never deletes, so without pruning a module or migration a release dropped would stay in the tree and be baked into the image. A package built with `--tarball` carries a `FILELIST` naming every file it ships, and the script keeps the installed release's list at `.epicurrents-files` in the deployment root. After the overlay it deletes what the previous package shipped and the new one does not, and nothing else: a file no package ever listed, whether the operator added it or the runtime generated it, is never a candidate, and `.env`, every secret file, `backups/`, `update/`, `static/`, the vendored asset trees, a project with its own `.git`, vendored converters, `linked/`, `local/` and `testdata/` are never touched even when listed. The first update to a deployment that has no installed list records the package's list and deletes nothing; pruning starts with the update after it. Migrations are the exception: from [update.sh](../scripts/update.sh) 8 on, a module in a `migrations/` directory the package ships into that the package does not carry is removed on every update, the first included, because Django loads every module there and one left by a build from before file lists stops `migrate` with two leaf nodes. The snapshot is taken first, so a rollback restores it. `--check-archive` names each such module on a `::orphan_migrations=` line. The agent runs its own copy of the script and takes the package's copy only after applying it, so the removal starts with the update after the one that brings update.sh 8.

**Named snapshots.** `./update.sh --snapshot LABEL` takes a snapshot named `backups/LABEL-<stamp>` (code, database, `.env`) and exits, without stopping anything. The code is the tree without the deployment's own data: `linked/`, `local/`, `testdata/` and the tree `RECORDINGS_LINKED_HOST_PATH` names when it lies inside the deployment are in no snapshot. `./update.sh --rollback --snapshot NAME` restores a named snapshot. A plain `--rollback` still picks the newest complete `pre-update-*` snapshot and ignores named ones, which is the point of the name: a snapshot taken before rolling back, so that what the database gained since the update stays recoverable, must not be the one the rollback restores.

**A rollback that keeps the database.** Every snapshot records which migrations the database had applied, and an update reports on a `::migrations=` line whether it applied any; the pre-update snapshot's `MANIFEST` says the same. When it applied none, `./update.sh --rollback --code-only` restores the code and rebuilds, and leaves the database and `.env` alone, so nothing written since the update is lost. The script compares the database's applied migrations with the snapshot's record before it touches anything and refuses, naming `code_only`, when they differ or when the snapshot predates the record; roll back without the flag then, which restores the database too. A remote update whose release applied no migration is rolled back this way on its own.

The script also reports its progress on lines starting with `::` (`::step=`, `::snapshot=` once the snapshot is complete, `::health=`, `::done`, `::failed=`, and the facts `--check-archive` establishes) for a caller that drives it; the vocabulary is pinned in [scripts/tests/test_update_targets.py](../scripts/tests/test_update_targets.py).

**From git** — for a checkout that follows the upstream platform:

```bash
scripts/update.sh --from repo            # git pull + frontend build, then the tail
scripts/update.sh --from repo --no-pull  # rebuild the current checkout (e.g. in CI, or after a manual checkout)
scripts/update.sh --skip-beat            # either mode: leave celery-beat stopped until the update is verified
```

Before touching anything, [update.sh](../scripts/update.sh) raises the maintenance flag, stops the workers, and writes a pre-update snapshot — the code tree, then a database dump plus `.env` — under `./backups/` (and a full borg backup when borg is enabled); only then is the tree changed. A run that fails after that point leaves the flag up and says which snapshot `--rollback --snapshot NAME` restores; until that rollback, or a successful update, a new update is refused (`unfinished`) and the snapshot is never pruned, so a retried update cannot rotate the real pre-update snapshot out. One [update.sh](../scripts/update.sh) runs at a time: a second is refused (`locked`), and so is a manual run while a maintenance flag is up that it did not raise. A failed health check at the end is a failed run. Undo the last update with `./update.sh --rollback`, which restores the most recent complete snapshot's database, `.env` and code, rebuilds the images from the restored code, re-runs the static and vendoring steps an update runs, recreates the stack and polls the health endpoint. The rebuild is what makes the rollback real: the image carries the code, so restoring the tree alone would leave the new code running against the old schema. The database restore replaces the schema rather than overlaying it — a table the failed release created is gone afterwards, so a retry of the same package or the next update migrates cleanly instead of dying on a relation that already exists. It runs as one explicit transaction that is committed only after the whole dump was read, and a dump whose gzip stream does not check is refused before anything is touched, so a restore that fails — a truncated dump included — leaves the database exactly as it was. The task queue is purged after a database restore, since a task queued before it may name rows the restored database does not hold. The code restore removes the files a release added since the snapshot and then copies the snapshot's files over the tree. The files it removes are the ones a file list names and the snapshot does not hold: the list of the package the update applied, kept in its snapshot as `incoming-files`, and the installed `.epicurrents-files`, or in a checkout what git tracks. A migration the release added goes that way, so the recreate does not apply it again. A file no list names stays as it is, as it does through an update, and the data directories named under the snapshots above are never written, so a recording linked since the snapshot is still there afterwards. Only a snapshot from before code snapshots existed falls back to data and config alone, and the script says so. A rollback is refused before it touches anything when the `.env` it leaves in force enables a plugin the code it leaves lacks, since the platform does not start without the plugin's directory: a full rollback checks the snapshot's `.env` against the snapshot's code, `--code-only` the current `.env` against the snapshot's code, and `--config-only` the snapshot's `.env` against the tree. A snapshot taken after `EPICURRENTS_PLUGINS` was edited by hand, ahead of the package that brings the plugin, is such a pairing; the refusal says how to restore it. Writes made between the snapshot and the rollback are lost from the database, so roll back promptly or not at all. With [audit chain anchoring](../examples/evidence-host/README.md#audit-chain-anchors) on, an audit row among them that was already anchored makes the evidence host page `audit.anchor_mismatch` with `kind` `chain_shortened` for its shard; the `maintenance.job_state` events of the rollback, in the same stream, are what tell that apart from deleted rows.

The snapshots may live on another disk with `backups/` as a link to it. A run as root, the host agent's included, follows that link only when the directory it leads to belongs to the account that owns the deployment, or when root made the link. A link inside `backups/` is never followed: one at the lock's or a snapshot's name stops the run, one at a marker is replaced, and a snapshot that is a link or holds one is not restored.

Where SELinux is enforcing, AlmaLinux and RHEL by default, the directory the link leads to needs the label the deployment has, or the host agent's `rsync` cannot read the package and the snapshots in it. [update.sh](../scripts/update.sh) then refuses before it stops anything; 0.4.1 and earlier stopped the site first and could not roll back, so label the directory before updating from one of those:

```bash
sudo semanage fcontext -a -t container_file_t '/path/to/folder(/.*)?'
sudo restorecon -R /path/to/folder
```

The vendoring steps after the build — the viewer edition, the Pyodide runtime, the static lead fields — do not end the run when one fails. They execute with the services stopped, so a fatal failure there would leave the stack down over an asset tree; each is reported, the recreate and the health check still run, and the summary repeats what did not happen. A project whose public viewer mode names no Pyodide asset path has nothing to vendor, and `vendor_pyodide` says so instead of failing.

Both directions stop `borg` alongside the application services and start it again at the end if it was running — as recorded in `backups/.borg-was-running`, which the stop writes and the restart clears, so a run that stops borg and then fails does not leave the next run believing the deployment never ran backups: a scheduled backup dumps the database from inside the container, and a dump in progress holds locks that a migration queues behind and the restore's schema drop would wait on for good. The restore waits a bounded time for its locks and then fails rather than hanging; a lock timeout in its output means something else is still connected to the database.

While it runs, the script keeps a maintenance flag at `update/maintenance.json` with the phase (`updating` or `rolling_back`) and a timestamp, written in a private directory and renamed into place so that nothing is written through a name the web tier could have planted. The database dump is taken before the tree changes, and the web service keeps running until the build finishes, so every write in that gap is one a rollback loses; the flag is what lets the platform decline them. It is removed at exit, unless the run failed after the stack was stopped or the tree was changed — the platform is not serving what it should then, and the flag is what tells anyone who reaches it why — in which case the script says so and the file is removed by hand once the deployment is repaired or rolled back. `--keep-lock` leaves it in place for a caller that manages the flag itself.

`--skip-beat` leaves `celery-beat` stopped after the recreate. The scheduler fires every periodic task that came due while it was down the moment it starts, so a purge that fell due during the build unlinks files seconds after the recreate — files a rollback restores the rows for and cannot bring back. Verify the update first, then start beat:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d celery-beat
```

`--root DIR` operates on the deployment at `DIR` rather than the one the script sits in, for a copy of the script kept outside the deployment tree.

For development checkouts where you want manual control:

```bash
git pull
git submodule update --init --recursive
scripts/fetch-viewer-packages.sh
scripts/apply-changes.sh
```

### Upgrade from 0.3 to 0.4

The security fixes in 0.4 add operator steps. Several of them trust the database as it stands or change rows another step reads, so the order matters. Run them in one sitting, straight after the update and before anyone could have written to the database unobserved. Each step names what it needs from the ones before.

**Before step 2, set `COMPOSE_FILE` in the shell you work in**, and again in any new shell. Without it the `docker compose` commands below read the base file alone: they succeed, and `up -d` leaves the site in development mode with `DEBUG` on. The lines pick the overlays `update.sh` picks; add any other one the deployment runs with to the list.

```bash
# In the deployment root.
export COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
if grep -q '^PROXY_DOMAIN=.' .env; then export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.proxy.yml"; fi
if grep -q '^ACTIVITY_ANCHOR_URL=.' .env && [ -f anchor-signing-key ] && [ -f shipper-password ]; then
    export COMPOSE_FILE="$COMPOSE_FILE:examples/evidence-host/docker-compose.anchor.yml"
fi
```

1. **Back up, then update.** [Take a backup](#take-a-backup) and keep a copy of `.env` with it. Apply the release with [update.sh](../scripts/update.sh) (it migrates); a deployment that has never received a signed package [installs a release key first](#a-deployment-without-a-release-key). A deployment with no `ACTIVITY_HASH_KEY_V{N}` in `.env` adds one now: step 5 seals under it.
2. **Keep the floor out of `.env`.** `ACTIVITY_HASH_UNKEYED_THROUGH` must be unset until step 6. If a rehearsal or an earlier attempt set it, remove the line and run `docker compose up -d`.
3. **Set `DIGEST_KEY`** and run `docker compose up -d`, as [Keyed digests](#keyed-digests) shows.
4. **Restore the performer keys, then rekey.** `restore_performer_keys` must come before `rekey_digests`: the rekey scrubs older change rows, a scrubbed row is never sealed afterwards, and a row still missing its performer fails verification until its key is back. The rekey leaves a row that does not verify alone and counts it.
5. **Seal the history.** `seal_audit_history` seals every older row that now verifies, rows erased before the upgrade included.
6. **Set the floor.** `audit_unkeyed_floor` prints the line; add it to `.env` and run `docker compose up -d`.
7. **Record a clean baseline.** `verify_audit_integrity` should report no anomaly. A row it names is an integrity alarm, not an upgrade leftover.
8. **Read the reports**, in any order. Each reads only and lists by hash or id. `lapsed_dataset_members` lists the memberships that stopped conveying with migration `library.0008`, and in a second table those that convey only through a superuser adder. `overcap_grants` lists the grants the delegation cap would refuse today; its `giver_may_not_share` rows are the delegated grants that lapsed with this release, and each comes back if its giver may share again. `weak_share_tokens` lists share links the platform did not generate. `check_stored_recordings` lists recordings an older de-identification pass left text in. `sweep_recording_files` lists uploads left on disk by an ingest whose worker was killed; run it again with `--delete` once the list is accounted for. `purge_orphaned_annotations` counts the annotations left behind by media files and DICOM studies already purged or erased, and removes them with `--delete`.
9. **Downstream projects** move their pin to `>=0.4,<0.5` after checking each read extension's answer (a bare `True` now grants de-identified read) and the `AccessRight` rows they write (a row whose target should annotate sets `can_annotate`), and move off the old recording lookup helper names before 0.5. The [CHANGELOG](../CHANGELOG.md) names each.

```bash
docker compose run --rm web python manage.py restore_performer_keys --dry-run
docker compose run --rm web python manage.py restore_performer_keys
docker compose run --rm web python manage.py rekey_digests --dry-run
docker compose run --rm web python manage.py rekey_digests
docker compose run --rm web python manage.py seal_audit_history --dry-run
docker compose run --rm web python manage.py seal_audit_history
docker compose run --rm web python manage.py audit_unkeyed_floor
# prints e.g. ACTIVITY_HASH_UNKEYED_THROUGH=0; add that line to .env, then
docker compose up -d
docker compose exec web printenv DJANGO_MODE    # must print production
docker compose run --rm web python manage.py verify_audit_integrity
docker compose run --rm web python manage.py lapsed_dataset_members
docker compose run --rm web python manage.py overcap_grants
docker compose run --rm web python manage.py weak_share_tokens
docker compose run --rm web python manage.py check_stored_recordings
docker compose run --rm web python manage.py purge_orphaned_annotations
docker compose run --rm web python manage.py sweep_recording_files
```

During the upgrade, if `restore_performer_keys` reports rows it holds back, the floor is still set (step 2). If `rekey_digests` reports rows it left unscrubbed, run steps 4 and 5 again in order; what is left after that is an alarm, and `--scrub-unverified` removes its values once it has been looked into. Run no account erasure between steps 1 and 5: an erasure scrubs a row that fails then and leaves it unsealed for good. A row an earlier attempt scrubbed in the other order (it shows `erased_at` with an empty seal and fails `verify_audit_integrity`) cannot be repaired in place; it comes back only from the backup of step 1.

Once the floor is set and the history sealed, the same symptoms mean something else. Rows `restore_performer_keys` holds back, older rows without a seal and rows `rekey_digests` leaves unscrubbed are an integrity alarm unless a restore of a dump from before the upgrade explains them, because a seal a database writer stripped looks exactly like one that was never written. A floor-off reseal is not the remedy for them: `seal_audit_history` certifies whatever an unsealed row holds. Before taking the floor out on a live database for any reason, run `verify_audit_integrity` with the floor still set and account for every row it names.

#### After restoring a dump from before the upgrade

A restore brings back older rows without seals and values the rekey had scrubbed. With the floor still in `.env` those rows fail verification, and a rekey would leave them unscrubbed. There is nothing to compare such rows against, so the reseal trusts the dump as it trusted the database at the upgrade. Take the floor line out of `.env`, run `docker compose up -d`, run steps 4 to 6 again (`restore_performer_keys`, `rekey_digests`, `seal_audit_history`, then the floor), and record a new baseline with step 7.

### The maintenance lock

While `update.sh` runs, and while a remote update is in flight, the platform is suspended. The flag file described above is read by a middleware that answers `503` with `{"detail": "maintenance", "phase", "since", "expected_until", "message"}` and a `Retry-After`: while the phase is `updating` or `rolling_back` every API request is refused except a superuser's reads, so the database dump the rollback would restore is not written to; while it is `verifying` (a remote update waiting for confirmation) only superusers can use it, so they can test the release, because a rollback would discard the audit trail of whatever other users read in the window. Signing in and out still works for everyone. Confirm soon after checking, since the platform is closed to everyone else until then. The health and readiness probes, the SPA document, the asset routes and the federation key document answer in every phase, so the login page renders and shows the message. The policy table is in [maintenance/README.md](../maintenance/README.md#the-maintenance-lock).

The flag is a file rather than a database row because the rollback restores the dump and would erase a row half-way through the operation it announces. A flag left behind by a failed run keeps the platform suspended until the file is removed by hand, which is the right direction: the message says why the platform is not serving.

### Remote maintenance

A superuser can run registered management commands from the Maintenance tab of the account administration pages once `REMOTE_MAINTENANCE_ENABLED=True` is set in `.env` and `web`, `celery` and `celery-beat` are recreated. Each request is a `MaintenanceJob` row, audited under the requester, and carries a step-up confirmation (the password, plus the second factor when enrolled) for any operation that writes. The commands available out of the box are the audit-integrity check, the originals-volume validation and the signal-metadata refresh; a project registers its own. The endpoints answer 404 while the flag is off.

Applying an update from the tab needs the host agent as well: a root-owned script under a one-minute systemd timer, outside the containers, which verifies the package a request names and drives `update.sh`. The web application never executes anything on the host; it writes the request into `./update/`, the package drop directory, which the production overlay bind-mounts into `web` and `celery`, and the agent picks it up from there. A distribution ships the agent as `updater/`; install it once, as root, from the unpacked package:

```bash
sudo ./updater/install-updater.sh
```

or run the packaged `prepare-host.sh --with-updater` on a fresh host. The installer copies the release key from the package root into `/etc/epicurrents-updater/`, prints the key's id so it can be compared with the publisher's out of band, and leaves the agent disabled. Switching remote updates on is then three settings: `ENABLED=1` in `/etc/epicurrents-updater/config`, and `REMOTE_UPDATE_ENABLED=true` beside `REMOTE_MAINTENANCE_ENABLED=true` in `.env`, followed by a recreate of `web`, `celery` and `celery-beat`. The Maintenance tab shows the agent's heartbeat; two minutes without one and it reports the agent as not running.

A release is uploaded from the tab as the three files the packager writes: the archive, its manifest and the signature over the manifest. The platform verifies the signature against the release key at `REMOTE_UPDATE_RELEASE_KEY_PATH` (`RELEASE_KEY.pub` at the deployment root, which the previous package installed) and refuses, with the reason worded, a package that is not newer than the installed version, is built for another project, does not carry a plugin `EPICURRENTS_PLUGINS` enables ([plugins.md](plugins.md#on-a-deployment-installed-from-a-package)), drops a converter the image installs, is larger than `REMOTE_UPDATE_MAX_PACKAGE_SIZE`, or whose version falls outside a project's or plugin's platform pin; only then is the archive kept under `update/packages/<sha256>/`. The newest `REMOTE_UPDATE_KEEP_PACKAGES` packages keep their files, older ones lose them and stay in the list as removed, and a package can be removed by hand from the tab. With `REMOTE_UPDATE_SECOND_SUPERUSER` on, the superuser who uploaded a package cannot apply it and another superuser does, as long as the deployment has more than one active superuser; with one, that superuser applies their own upload and the audit row says so ([maintenance/README.md](../maintenance/README.md#maintenancepackage)). The host agent repeats the verification on its own copy before anything runs; the upload check is what turns a failed job a minute later into an immediate answer.

A remote update runs `update.sh` as a manual one would, with the signature and version checks made refusals, and refuses a release older than one that has already run there, also after a rollback ([the version floor](../scripts/updater/README.md#the-version-floor)). It then waits for a superuser's confirmation for a window (the deployment's `REMOTE_UPDATE_VERIFY_WINDOW_MINUTES`, or what the request named, five minutes to a day). The platform is suspended while the update and any rollback run and closed to other users during the window. A confirmation ends the job; a rollback request, a closed window, a failed readiness probe or a version that is not the package's rolls the deployment back to the update's own snapshot, after a `post-update` snapshot of what the database gained meanwhile. The agent's own log of each job is readable from the job page, and every state change goes to the host's journal under `epicurrents-updater`, which a database restore cannot erase. What each state means, and the two that need a shell after all, are in [scripts/updater/README.md](../scripts/updater/README.md); the runbook has the recovery steps.

The agent refuses a git checkout by default, since remote updates are meant for distribution deployments; `ALLOW_CHECKOUT=1` in its config overrides that for a checkout that is updated from packages anyway.

**Snapshots and rollbacks from the tab.** The Maintenance tab lists the snapshots the host holds, as the agent reports them, with when each was taken and the version its code carries. "Take a snapshot" runs `platform.backup`: code, database and `.env` under `backups/backup-<stamp>`, without stopping anything, the newest three kept, and none past `BACKUP_SNAPSHOT_MAX_AGE_DAYS` when it is set ([The backup horizon](#the-backup-horizon)). "Roll back to this" runs `platform.rollback` on a snapshot. When it restores the database and the deployment has more than one active superuser, another one approves the request on its job page first; it lapses after 24 hours ([maintenance/README.md](../maintenance/README.md#a-second-superuser-for-a-restore)). Then the platform is suspended, a `pre-rollback` safety snapshot is taken, and the snapshot is restored, the database included unless the request keeps it. Keeping the database is allowed only while no migration was applied since the snapshot, which `update.sh` checks against the database; otherwise the job fails as `refused_code_only` and nothing changes. An update's own rollback keeps the database on its own when the release applied no migration, and the job page says which of the two a rollback would be before the click.

**Rotating the release key.** A key travels in the channel it protects: the packager's `--successor-key PATH` puts the next signing key's public half inside the signed manifest of a release and ships it as `RELEASE_KEY.next.pub`. Applying that release teaches both sides: the platform accepts uploads signed with either key from then on, and the agent installs the successor beside its current key. Sign the release after it with the new key; the first package that verifies with the successor makes it the agent's current key and drops the old one. So a rotation is two releases: one signed with the old key announcing the new, one signed with the new. A deployment that skipped the announcing release does not know the new key and refuses the next one; on such a host the installer with `--key PATH` installs it by hand. The tab shows the ids of the keys the platform accepts and the agent trusts, so a rotation can be seen through.

**Updating the agent.** The agent's own copy of `update.sh` follows every applied package. The agent itself is replaced only with `SELF_UPDATE=1` in `/etc/epicurrents-updater/config` (or the installer's `--self-update`): after a package verifies and applies, its `updater/epicurrents-updater.sh` replaces the installed one when it is newer and parses, the copy replaced stays beside it as `.previous`, and the new agent runs from the next tick. Off, re-run the package's `updater/install-updater.sh` to update the agent, which is the route where an unattended change to a root-owned script is not wanted. The heartbeat's `updater_script` and `version` on the tab say what runs.

### Dev vs production compose

The platform uses a base [docker-compose.yml](../docker-compose.yml) plus a [docker-compose.prod.yml](../docker-compose.prod.yml) overlay. The Python image is identical in both — what differs is what gets mounted at runtime and how the frontend bundles arrive on disk.

- **Dev (default)** — `docker compose <command>`. The web/celery containers bind-mount `.:/code` so the host source tree is what runs. Frontend bundles come from the host's `frontend/dist` and `frontend/viewer-dist`, built locally via `scripts/rebuild-frontend.sh` (which runs the Node toolchain on the host machine).
- **Production** — `docker compose -f docker-compose.yml -f docker-compose.prod.yml <command>`. The overlay replaces the `.:/code` bind-mount with selective read-only mounts of `frontend/dist` and `frontend/viewer-dist` (plus the runtime data volumes). The deploy host doesn't need Node installed; the frontend is built by the on-demand `frontend-build` compose service.

`scripts/update.sh` wires the overlay and the `frontend-build` invocation in, so the typical operator never types either flag manually. For ad-hoc operations against a running production stack, set the env var once per shell:

```bash
# In the deployment root.
export COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml
if grep -q '^PROXY_DOMAIN=.' .env; then export COMPOSE_FILE="$COMPOSE_FILE:docker-compose.proxy.yml"; fi
if grep -q '^ACTIVITY_ANCHOR_URL=.' .env && [ -f anchor-signing-key ] && [ -f shipper-password ]; then
    export COMPOSE_FILE="$COMPOSE_FILE:examples/evidence-host/docker-compose.anchor.yml"
fi
```

…and plain `docker compose logs`, `docker compose ps`, `docker compose up -d` etc. now operate on the production view of the stack. The other lines add the TLS proxy and the [audit-chain anchoring](../examples/evidence-host/README.md) on a deployment that uses them, by the rule `update.sh` follows: recreated without its overlay, celery stops publishing anchors and nothing says so. Add any other overlay the deployment runs with the same way. `docker compose exec web printenv DJANGO_MODE` says which mode a running stack is in. If it prints `development` on a production site, set the variable and run `docker compose up -d` again.

### The `frontend-build` service

A Node 24 container defined in `docker-compose.yml` under the `build` profile. Profile-gated so it never starts with `docker compose up`. Invoke explicitly:

```bash
docker compose --profile build run --rm frontend-build
```

Runs `npm ci --ignore-scripts` in `frontend/`, then the same in `frontend/viewer/`, builds the viewer's packages, then runs `npm run build:viewer && npm run build`. Outputs `frontend/dist` and `frontend/viewer-dist` directly to the host filesystem via bind-mount. node_modules go to named volumes (`frontend-node-modules`, `frontend-viewer-node-modules`) so the container's linux-x64 binaries don't collide with the host's npm install if a developer also runs npm locally.

npm runs as the account that owns `./frontend`, without the packages' install scripts, and sees `projects/` read-only, so a compromised npm package cannot write the Python that the next image build copies into the platform. It can still change the rest of `frontend/`, the bundle the browser loads included. The links a project's frontend needs in `projects/`, and the directories the `node_modules` volumes are mounted on, are made by the `frontend-links` service, which compose runs first; do not pass `--no-deps`. The image is pinned by digest in `docker-compose.yml` and bumped by hand.

**Two use cases:**

1. **Deploy host (production)** — invoked by `scripts/update.sh --from repo` as the canonical way to refresh the frontend bundles on each deploy. The host carries the frontend source and viewer submodule on disk; the Node toolchain is what we don't want installed there, and the `frontend-build` service provides it via Docker without polluting the host.
2. **Dev convenience** — developers without Node installed on their machine can use it as an alternative to `scripts/rebuild-frontend.sh`. Slower than running npm directly on the host (container start overhead), but doesn't require Node installation.

> **Production-deploy prerequisites.** The viewer submodule holds none of its packages. `bootstrap.sh` and `scripts/update.sh --from repo` fetch them at the commits [frontend/viewer-packages.txt](../frontend/viewer-packages.txt) pins; before running the service by hand on a fresh clone, or after `update.sh --no-pull` on one, run `scripts/fetch-viewer-packages.sh` on the host, since the container has no git. The service builds them in full when the pinned set is not the one it built last, which adds a few minutes, and runs only `npm run build:tsc-all` otherwise.

### Update submodules to their latest commits

```bash
git submodule update --remote --recursive
git add .gitmodules <any-updated-submodule-paths>
git commit -m "Update submodules"
```

`--remote` pulls the latest commit of each submodule's tracked branch, regardless of what the platform repo had pinned. Review the diff before committing. A new `frontend/viewer` commit also needs a set of packages that builds with it ([frontend/README.md](../frontend/README.md#the-viewers-packages)).

## Development-only operations

### Reset everything

```bash
scripts/reset.sh
```

Destroys all containers, volumes, and data. Refuses to run unless `DJANGO_MODE=development` is set in `.env`. Optionally redeploys after the reset. Use this when the local stack is in a state you don't care to repair.

### Switch the active project

```bash
scripts/switch_project.sh <name>
```

Builds the frontend for the new project, stops application services, deactivates the current project (archives its tables), activates the new project, edits `.env`, restarts services. Keeps `db` and `redis` running throughout. Development only: it refuses unless `.env` says `DJANGO_MODE=development`, and the lifecycle commands refuse a switch under production settings without `--allow-production`, because archived project tables keep foreign keys that block the retention purge and account erasure ([epicurrents/README.md](../epicurrents/README.md#project-switching)).

### Run the frontend against a mock backend

```bash
cd frontend
# Edit .env: set VITE_BACKEND_URL=mock
npm run dev
```

The Vite dev server serves an in-memory API with seeded data (see [`frontend/mocks.ts`](../frontend/mocks.ts) and [`frontend/README.md`](../frontend/README.md)). State resets on every full page reload. Useful when working on Vue components without needing the full backend stack.
