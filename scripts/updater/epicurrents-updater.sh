#!/usr/bin/env bash
# epicurrents-updater.sh — the host agent of the remote-maintenance feature.
#
# Runs as root from a systemd timer, once a minute, outside every container.
# It reads the requests the web tier wrote into the deployment's ./update/
# spool, verifies the package each one names, and drives the deployment's own
# update.sh — which is what does the update, the snapshot and the rollback.
# The web application never executes anything on the host; this agent is the
# only thing that does, and nothing it executes comes from a request. A request
# is an operation key plus a package hash; the operation is one this script
# allowlists, the package is copied out of the spool and verified as a copy,
# and update.sh is run from this agent's own root-owned copy.
#
# The spool is one-way. The web tier can write anything there, so the agent
# never follows a link in it, never writes into a file it finds there, and
# never acts on anything it did not put there itself. What it acts on — the
# status of record of each job, the active-run lock, the job logs — lives in a
# root-only state directory; the spool receives published copies, each written
# as a fresh file with O_EXCL|O_NOFOLLOW and renamed over whatever stood at the
# name. A request is claimed by renaming it before a byte of it is read, which
# is what makes a cancel from the platform and a claim from here exclusive.
# The markers the platform writes to confirm or roll back an update are read
# for their presence only.
#
# One job at a time. A tick either refuses or accepts a request, runs the
# update to its verification window, acts on a confirmation or a rollback
# marker, or rolls a job back whose window closed. Every state it reaches is
# written to the state directory, published into the spool where the platform
# projects it onto the job row, and logged to the system journal, which
# survives the database restore a rollback performs.
#
# Four operations. platform.update applies a package as above; a release
# that applied no migration is rolled back with --code-only, which keeps the
# database and everything written since. platform.backup takes a snapshot of
# code, database and .env without stopping anything. platform.rollback
# restores a named snapshot, the database too unless the request says to keep
# it. platform.configure changes values in the deployment's .env and recreates
# the application containers to read them, with the same verification window
# as an update; only the settings named in the agent's own list, which a
# verified package ships, can be changed, and its rollback restores .env and
# nothing else. A release may announce the key that signs the next one; the agent
# installs that successor beside the current key and promotes it the first
# time a package verifies with it. With SELF_UPDATE=1 the agent replaces
# itself with the copy a verified package ships.
#
# Optionally, with UPTIME_PING_URL set, the agent also tells an uptime monitor
# whether the platform answers ready, whether or not it is enabled for
# updates: an outbound ping, for a deployment no monitor can reach.
#
# Two commands are for root at a shell and never run from the timer or on a
# request. secrets-key makes the key pair sealed files are encrypted to and
# prints its public half. apply-secrets FILE checks a file the release key
# signed, shows what it changes without showing a password, and writes it into
# .env. Login and mail settings travel this way and no other.
#   epicurrents-updater.sh secrets-key [--replace]
#   epicurrents-updater.sh apply-secrets FILE [--yes]
#
# Configuration: /etc/epicurrents-updater/config (see install-updater.sh).
# The full protocol is in docs/engineering-notes/remote-maintenance-design.md.
#
set -euo pipefail
# Everything this process creates is root's alone unless it says otherwise:
# the files it publishes into the spool set their own mode.
umask 077

AGENT_VERSION=11
PROTOCOL=1
OPERATION_UPDATE="platform.update"
OPERATION_BACKUP="platform.backup"
OPERATION_ROLLBACK="platform.rollback"
OPERATION_CONFIGURE="platform.configure"
# update.sh from this version on takes --code-only and several --release-key.
UPDATER_SCRIPT_CODE_ONLY=3
# update.sh from this version on takes --prune-snapshots.
UPDATER_SCRIPT_PRUNE=5
# update.sh from this version on takes --rollback --config-only.
UPDATER_SCRIPT_CONFIG_ONLY=7
# update.sh from this version on keeps, through a rollback, what a sealed file
# set after the snapshot was taken.
UPDATER_SCRIPT_KEEPS_SEALED=10

CONFIG_DIR="${EPICURRENTS_UPDATER_CONFIG_DIR:-/etc/epicurrents-updater}"
LIB_DIR="${EPICURRENTS_UPDATER_LIB_DIR:-/usr/local/lib/epicurrents-updater}"
STATE_DIR="${EPICURRENTS_UPDATER_STATE_DIR:-/var/lib/epicurrents-updater}"
RUN_LOCK="${EPICURRENTS_UPDATER_LOCK_FILE:-/run/lock/epicurrents-updater.lock}"
BOOT_ID_FILE="${EPICURRENTS_UPDATER_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
# The kernel's table of held file locks, read to tell whether an update.sh
# started from a shell holds its run lock, without taking that lock.
PROC_LOCKS="${EPICURRENTS_UPDATER_PROC_LOCKS:-/proc/locks}"
# The log of a job is head-truncated at this many bytes: the first lines say
# what was attempted, the last say how it ended, and the middle is the build.
LOG_CAP="${EPICURRENTS_UPDATER_LOG_CAP:-8388608}"
# Seconds between polls of the readiness probe and the worker drain. Tests set
# it to 0.
POLL_SECONDS="${EPICURRENTS_UPDATER_POLL_SECONDS:-5}"
# The longest a question asked inside the web container may take, in seconds.
STATUS_TIMEOUT="${EPICURRENTS_UPDATER_STATUS_TIMEOUT:-30}"
# How many lines of update.sh output go by between two publications of the log.
LOG_PUBLISH_LINES=100
# Seconds between two heartbeats while a tick runs, well inside the platform's
# AGENT_STALE_SECONDS. Tests set it to 1.
HEARTBEAT_SECONDS="${EPICURRENTS_UPDATER_HEARTBEAT_SECONDS:-30}"
# The longest one run of update.sh may take, in seconds; 0 sets no ceiling. A
# run past it is stopped and fails its job, and should it survive that, the
# heartbeat is no longer repeated for it, so the platform sees the agent go
# stale and lets the job be abandoned. RUN_TIMEOUT in the configuration file
# overrides it for a deployment whose backups take longer.
RUN_TIMEOUT="${EPICURRENTS_UPDATER_RUN_TIMEOUT:-21600}"
# Seconds a stopped run is given to end before it is killed.
RUN_KILL_SECONDS="${EPICURRENTS_UPDATER_RUN_KILL_SECONDS:-60}"

UPDATE_SH="$LIB_DIR/update.sh"
AGENT_SELF="$LIB_DIR/epicurrents-updater.sh"
RELEASE_KEY="$CONFIG_DIR/release.pub"
# The successor a release announced, trusted beside the current key until a
# package signed with it verifies, at which point it becomes the current key.
RELEASE_KEY_NEXT="$CONFIG_DIR/release.pub.next"
# The settings a configuration request may change, with the kind of value each
# takes: the agent's own copy, installed from a verified package. The web tier
# can ask for anything, so its registry is never what decides.
CONFIGURABLE_KEYS="$CONFIG_DIR/configurable-keys"
# Keys no configuration request writes, whatever the list says: credentials the
# deployment generated or initialised another container with, the keys that
# shape the stack before any container exists, and the gates of remote
# maintenance itself. The same pattern as ENV_NEVER_ADD in update.sh and in
# scripts/lib/release_sign.py; scripts/tests/test_updater_agent.py keeps them
# equal.
CONFIG_NEVER_SET='^(SECRET_KEY|DB_[A-Z0-9_]*|REDIS_PASSWORD|CELERY_BROKER_URL|CELERY_RESULT_BACKEND|BORG_PASSPHRASE|ADMIN_[A-Z0-9_]*|VAPID_[A-Z0-9_]*|FEDERATION_[A-Z0-9_]*KEY[A-Z0-9_]*|[A-Z0-9_]*_PRIVATE_KEY|DJANGO_MODE|DEBUG|EPICURRENTS_PROJECT|EPICURRENTS_PLUGINS|EPICURRENTS_NETWORK_NAME|EPICURRENTS_UID|EPICURRENTS_GID|HOST_PORT|PROXY_DOMAIN|TS_[A-Z0-9_]*|REMOTE_MAINTENANCE_ENABLED|REMOTE_UPDATE_ENABLED|ACTIVITY_HASH_[A-Z0-9_]*|DIGEST_KEY|DICOM_UID_KEY)$'
# Login and mail settings, set from a shell on the host only: whoever sets them
# decides who signs in and where password-reset links go. Refused whatever the
# list says, as CONFIG_NEVER_SET is. The same pattern as SHELL_ONLY in
# maintenance/configuration.py, which refuses them in every settings file.
CONFIG_SHELL_ONLY='^(OIDC_[A-Z0-9_]*|EMAIL_[A-Z0-9_]*|FRONTEND_URL)$'
CONFIG_REFUSED="$CONFIG_NEVER_SET|$CONFIG_SHELL_ONLY"
# The key pair sealed files are encrypted to, made by secrets-key.
SECRETS_KEY="$CONFIG_DIR/secrets.key"
SECRETS_PUB="$CONFIG_DIR/secrets.pub"
# The settings a sealed file may set, in the shape of the configurable list.
# The same table as SEALABLE in scripts/lib/seal_secrets.py, which makes the
# files; scripts/tests/test_sealed_secrets.py keeps the two equal.
SEALABLE_KEYS='{"protocol": 1, "version": "0.0.0", "keys": {
"BORG_MONITOR_URL": {"kind": "url", "secret": true},
"EMAIL_BACKEND": {"kind": "choice", "secret": false, "choices": ["django.core.mail.backends.smtp.EmailBackend", "django.core.mail.backends.console.EmailBackend"]},
"EMAIL_FROM": {"kind": "email", "secret": false},
"EMAIL_HOST": {"kind": "hostname", "secret": false},
"EMAIL_HOST_PASSWORD": {"kind": "token", "secret": true},
"EMAIL_HOST_USER": {"kind": "token", "secret": false},
"EMAIL_PORT": {"kind": "integer", "secret": false, "min": 1, "max": 65535},
"EMAIL_TIMEOUT": {"kind": "integer", "secret": false, "min": 1, "max": 300},
"EMAIL_USE_SSL": {"kind": "boolean", "secret": false},
"EMAIL_USE_TLS": {"kind": "boolean", "secret": false},
"OIDC_AUTO_CREATE_USERS": {"kind": "boolean", "secret": false},
"OIDC_ENABLED": {"kind": "boolean", "secret": false},
"OIDC_ENTRA_ALLOWED_DOMAINS": {"kind": "hostname_list", "secret": false},
"OIDC_ENTRA_CLIENT_ID": {"kind": "token", "secret": false},
"OIDC_ENTRA_CLIENT_SECRET": {"kind": "token", "secret": true},
"OIDC_ENTRA_TENANT_ID": {"kind": "token", "secret": false},
"OIDC_LINK_BY_VERIFIED_EMAIL": {"kind": "boolean", "secret": false},
"OIDC_REDIRECT_URI": {"kind": "url", "secret": false}
}}'
# The state of record, root's own. The spool holds copies of some of it.
STATE_JOBS="$STATE_DIR/jobs"
ACTIVE_LOCK="$STATE_DIR/active.lock"
STATE_FLAG="$STATE_DIR/maintenance.json"
STATE_HEARTBEAT="$STATE_DIR/agent.json"
# When the last sealed file applied here was made; an older one is refused.
STATE_SECRETS="$STATE_DIR/secrets.json"
# When the run of update.sh in progress should have ended, as epoch seconds;
# absent between runs.
RUN_DEADLINE="$STATE_DIR/run-deadline"
STATE_CONFIGURATION="$STATE_DIR/configuration.json"
# The highest version that has been in place here with no job in flight. An
# update below it is refused, since a rollback lowers the installed version and
# with it what counts as newer.
VERSION_FLOOR="$STATE_DIR/version-floor"
# A snapshot name as update.sh writes them: a label, a UTC date and a time.
SNAPSHOT_NAME_RE='^[A-Za-z0-9][A-Za-z0-9_-]*-[0-9]{8}-[0-9]{6}$'
UUID_RE='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'

# Defaults the config file may override.
DEPLOY_ROOT=""
ENABLED=0
ALLOW_CHECKOUT=0
SELF_UPDATE=0
MIN_FREE_BYTES=1073741824
HEALTH_TIMEOUT=300
DRAIN_TIMEOUT=60
VERIFY_WINDOW_MINUTES=30
UPTIME_PING_URL=""
UPTIME_PING_INTERVAL=300

# ── Output ────────────────────────────────────────────────────────────────────

clean() {
    # $1 = text that may carry a value from the spool. Control characters
    # dropped and the length bounded, so a request cannot forge a line in the
    # journal or the job log, or paint the operator's terminal.
    local value
    value="$(printf '%s' "$1" | LC_ALL=C tr -d '\000-\037\177')"
    printf '%s' "${value:0:1000}"
}

log() {
    # To the journal when running under systemd, to stderr otherwise; a
    # `logger` line as well so the timeline exists somewhere the database
    # restore cannot reach.
    local line
    line="$(clean "$*")"
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$line" >&2
    if command -v logger >/dev/null 2>&1; then
        logger -t epicurrents-updater -- "$line" 2>/dev/null || true
    fi
}

die() {
    log "ERROR: $*"
    exit 1
}

# ── Configuration ─────────────────────────────────────────────────────────────

load_config() {
    local config="$CONFIG_DIR/config"
    [ -f "$config" ] || return 1
    # The file is root's own, written by the installer; sourcing it is the
    # same trust /etc/default/* gets. A file anyone else can write is refused,
    # since a line in it becomes code here.
    if [ "$(id -u)" = 0 ]; then
        local mode owner
        mode="$(stat -c %a "$config" 2>/dev/null || stat -f %Lp "$config" 2>/dev/null || echo 600)"
        owner="$(stat -c %u "$config" 2>/dev/null || stat -f %u "$config" 2>/dev/null || echo 0)"
        if [ "$owner" != 0 ] || [ "$(( 8#$mode & 8#022 ))" -ne 0 ]; then
            die "$config must be owned by root and writable by nobody else (owner $owner, mode $mode)."
        fi
    fi
    # shellcheck source=/dev/null
    . "$config"
    [ -n "$DEPLOY_ROOT" ] || die "$config names no DEPLOY_ROOT."
    case "$DEPLOY_ROOT" in
        /*) ;;
        *) die "DEPLOY_ROOT $DEPLOY_ROOT is not an absolute path." ;;
    esac
    [ -d "$DEPLOY_ROOT" ] || die "DEPLOY_ROOT $DEPLOY_ROOT does not exist."
    [ -f "$DEPLOY_ROOT/docker-compose.yml" ] || die "DEPLOY_ROOT $DEPLOY_ROOT is not a deployment (no docker-compose.yml)."
    DEPLOY_ROOT="$(cd "$DEPLOY_ROOT" && pwd -P)"
    check_intervals
    return 0
}

check_intervals() {
    # A heartbeat interval that is no positive number would make the keeper
    # spin, and a ceiling that is no number would bound nothing; either falls
    # back to its default.
    if ! [[ "$HEARTBEAT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
        log "the heartbeat interval $HEARTBEAT_SECONDS is not a positive number of seconds; using 30"
        HEARTBEAT_SECONDS=30
    fi
    if ! [[ "$RUN_TIMEOUT" =~ ^(0|[1-9][0-9]{0,8})$ ]]; then
        log "the run ceiling $RUN_TIMEOUT is not a number of seconds; using 21600"
        RUN_TIMEOUT=21600
    fi
    [[ "$RUN_KILL_SECONDS" =~ ^(0|[1-9][0-9]{0,5})$ ]] || RUN_KILL_SECONDS=60
}

SPOOL=""
TREE_OWNER="1000:1000"

locate_spool() {
    SPOOL="$DEPLOY_ROOT/update"
    # Whoever owns the deployment tree is who the containers run as; every file
    # this root process publishes into the spool is handed to them, or the web
    # tier could never read its own job's status.
    TREE_OWNER="$(stat -c %u:%g "$DEPLOY_ROOT" 2>/dev/null || echo 1000:1000)"
    [[ "$TREE_OWNER" =~ ^[0-9]+:[0-9]+$ ]] || TREE_OWNER="1000:1000"
    mkdir -p "$STATE_JOBS" "$STATE_DIR/work"
    chmod 0700 "$STATE_DIR"
    spoolfs init || die "the spool at $SPOOL cannot be used safely; nothing was done"
}

# ── The spool, touched only through this ──────────────────────────────────────
# Every operation on a path under ./update/ goes through spoolfs, which opens
# each directory with O_NOFOLLOW relative to the one above it and never
# resolves a path by name. A symlink, a hard link, a FIFO or a directory the
# web tier left where a file belongs is refused, never followed.
#   init                 ensure update/, jobs/ and packages/ are real directories
#   publish REL SRC ...  publish each root-owned file SRC at its REL (agent.json,
#                        maintenance.json, configuration.json,
#                        jobs/<id>.status.json, jobs/<id>.log)
#   remove REL           unlink maintenance.json, configuration.json, a marker or
#                        a job's configuration file
#   present REL          0 when a marker is a regular file
#   requests             unclaimed request ids, oldest first
#   claim ID DEST        rename jobs/ID.json to jobs/ID.claimed.json, then copy
#                        it to DEST; 4 when there was nothing to claim
#   read-earlier REL DEST   copy jobs/<id>.status.json, jobs/<id>.log or
#                        maintenance.json, as an agent before this one left it,
#                        to DEST; 4 when absent
#   package-size SHA     the size of packages/SHA/package.tar.gz; 4 when absent
#   fetch-package SHA DIR SIZE   copy the package's three files into DIR
#   fetch-delta ID DEST  copy jobs/ID.configuration.json, the values a
#                        configuration request carries, to DEST; 4 when absent
# Exit status: 0 done, 1 no, 3 a spool directory is unusable, 4 absent,
# 5 present but unusable; a message on stderr for anything but 0 and 1.

read -r -d '' SPOOLFS_PY <<'PY' || true
import os, re, secrets, stat, sys

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PUBLISHED = re.compile(rf"(agent\.json|maintenance\.json|configuration\.json|jobs/{UUID}\.(status\.json|log))")
REMOVABLE = re.compile(rf"(maintenance\.json|configuration\.json|jobs/{UUID}\.(verify|rollback|configuration\.json))")
MARKER = re.compile(rf"jobs/{UUID}\.(verify|rollback)")
EARLIER = re.compile(rf"(maintenance\.json|jobs/{UUID}\.(status\.json|log))")
EARLIER_LOG_CAP = int(os.environ.get("EPICURRENTS_UPDATER_LOG_CAP", 8 * 1024 * 1024))
SHA256 = re.compile(r"[0-9a-f]{64}")
TEMP = re.compile(r"\.agent-[0-9a-f]{16}\.tmp")
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | CLOEXEC
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | CLOEXEC
NEW_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | CLOEXEC
REQUEST_CAP = 64 * 1024
PACKAGE_SIDECARS = (("manifest.json", ".manifest.json", 64 * 1024), ("manifest.sig", ".manifest.sig", 4 * 1024))


class Refused(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def owner():
    uid, _, gid = os.environ["SPOOL_OWNER"].partition(":")
    return int(uid), int(gid)


def open_dir(name, parent):
    try:
        return os.open(name, DIR_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        raise Refused(4, f"{name} does not exist")
    except OSError as exc:
        raise Refused(3, f"{name} is not a directory ({exc.strerror})")


def open_spool():
    root = os.open(os.environ["DEPLOY_ROOT"], os.O_RDONLY | os.O_DIRECTORY | CLOEXEC)
    try:
        return open_dir("update", root)
    finally:
        os.close(root)


def parent_of(rel):
    spool = open_spool()
    if "/" not in rel:
        return spool, rel
    sub, _, name = rel.partition("/")
    try:
        return open_dir(sub, spool), name
    finally:
        os.close(spool)


def ensure_dir(name, parent):
    created = False
    try:
        os.mkdir(name, 0o755, dir_fd=parent)
        created = True
    except FileExistsError:
        pass
    fd = open_dir(name, parent)
    if created and os.geteuid() == 0:
        os.fchown(fd, *owner())
        os.fchmod(fd, 0o755)
    return fd


def sweep_temps(fd):
    for name in os.listdir(fd):
        if TEMP.fullmatch(name):
            try:
                os.unlink(name, dir_fd=fd)
            except OSError:
                pass


def safe_read(parent, name, cap):
    try:
        fd = os.open(name, READ_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        raise Refused(4, f"{name} does not exist")
    except OSError as exc:
        raise Refused(5, f"{name} cannot be opened as a plain file ({exc.strerror})")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused(5, f"{name} is not a regular file")
        if info.st_nlink != 1:
            raise Refused(5, f"{name} has {info.st_nlink} links")
        if info.st_size > cap:
            raise Refused(5, f"{name} is larger than {cap} bytes")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise Refused(5, f"{name} grew past {cap} bytes while being read")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def write_private(path, data):
    fd = os.open(path, NEW_FLAGS, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def cmd_init():
    root = os.open(os.environ["DEPLOY_ROOT"], os.O_RDONLY | os.O_DIRECTORY | CLOEXEC)
    try:
        spool = ensure_dir("update", root)
    finally:
        os.close(root)
    sweep_temps(spool)
    for name in ("jobs", "packages"):
        fd = ensure_dir(name, spool)
        if name == "jobs":
            sweep_temps(fd)
        os.close(fd)
    os.close(spool)


def cmd_publish(*pairs):
    if not pairs or len(pairs) % 2:
        raise Refused(5, "publish takes pairs of a name and a source")
    for index in range(0, len(pairs), 2):
        publish_one(pairs[index], pairs[index + 1])


def publish_one(rel, source):
    if not PUBLISHED.fullmatch(rel):
        raise Refused(5, f"{rel} is not a name the agent publishes")
    with open(source, "rb") as handle:
        data = handle.read()
    parent, name = parent_of(rel)
    temp = f".agent-{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(temp, NEW_FLAGS, 0o600, dir_fd=parent)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            if os.geteuid() == 0:
                os.fchown(fd, *owner())
            os.fchmod(fd, 0o644)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError as exc:
            raise Refused(5, f"{rel} cannot be replaced ({exc.strerror})")
    except BaseException:
        try:
            os.unlink(temp, dir_fd=parent)
        except OSError:
            pass
        raise
    finally:
        os.close(parent)


def cmd_remove(rel):
    if not REMOVABLE.fullmatch(rel):
        raise Refused(5, f"{rel} is not a name the agent removes")
    parent, name = parent_of(rel)
    try:
        os.unlink(name, dir_fd=parent)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Refused(5, f"{rel} cannot be removed ({exc.strerror})")
    finally:
        os.close(parent)


def cmd_present(rel):
    if not MARKER.fullmatch(rel):
        raise Refused(5, f"{rel} is not a marker")
    parent, name = parent_of(rel)
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return 1
    finally:
        os.close(parent)
    return 0 if stat.S_ISREG(info.st_mode) else 1


def cmd_requests():
    parent, _ = parent_of("jobs/x")
    found = []
    try:
        for name in os.listdir(parent):
            match = re.fullmatch(rf"({UUID})\.json", name)
            if not match:
                continue
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                found.append((info.st_mtime_ns, match.group(1)))
    finally:
        os.close(parent)
    for _, job_id in sorted(found):
        print(job_id)


def cmd_claim(job_id, dest):
    if not re.fullmatch(UUID, job_id):
        raise Refused(5, f"{job_id} is not a job id")
    parent, _ = parent_of("jobs/x")
    try:
        try:
            os.rename(f"{job_id}.json", f"{job_id}.claimed.json", src_dir_fd=parent, dst_dir_fd=parent)
        except FileNotFoundError:
            raise Refused(4, "the request was withdrawn")
        write_private(dest, safe_read(parent, f"{job_id}.claimed.json", REQUEST_CAP))
    finally:
        os.close(parent)


def cmd_read_earlier(rel, dest):
    if not EARLIER.fullmatch(rel):
        raise Refused(5, f"{rel} is not a file an earlier agent kept in the spool")
    parent, name = parent_of(rel)
    try:
        write_private(dest, safe_read(parent, name, EARLIER_LOG_CAP if rel.endswith(".log") else REQUEST_CAP))
    finally:
        os.close(parent)


def cmd_fetch_delta(job_id, dest):
    if not re.fullmatch(UUID, job_id):
        raise Refused(5, f"{job_id} is not a job id")
    parent, _ = parent_of("jobs/x")
    try:
        write_private(dest, safe_read(parent, f"{job_id}.configuration.json", REQUEST_CAP))
    finally:
        os.close(parent)


def open_package(sha):
    if not SHA256.fullmatch(sha):
        raise Refused(5, f"{sha} is not a package hash")
    packages, _ = parent_of("packages/x")
    try:
        return open_dir(sha, packages)
    finally:
        os.close(packages)


def package_fd(pkgdir):
    try:
        fd = os.open("package.tar.gz", READ_FLAGS, dir_fd=pkgdir)
    except FileNotFoundError:
        raise Refused(4, "package.tar.gz does not exist")
    except OSError as exc:
        raise Refused(5, f"package.tar.gz cannot be opened as a plain file ({exc.strerror})")
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise Refused(5, "package.tar.gz is not a plain file with one link")
    return fd, info.st_size


def cmd_package_size(sha):
    pkgdir = open_package(sha)
    try:
        for name, _, _ in PACKAGE_SIDECARS:
            try:
                info = os.stat(name, dir_fd=pkgdir, follow_symlinks=False)
            except FileNotFoundError:
                raise Refused(4, f"{name} does not exist")
            if not stat.S_ISREG(info.st_mode):
                raise Refused(5, f"{name} is not a regular file")
        fd, size = package_fd(pkgdir)
        os.close(fd)
        print(size)
    finally:
        os.close(pkgdir)


def cmd_fetch_package(sha, dest, size):
    size = int(size)
    pkgdir = open_package(sha)
    try:
        for name, suffix, cap in PACKAGE_SIDECARS:
            write_private(os.path.join(dest, "package.tar.gz" + suffix), safe_read(pkgdir, name, cap))
        fd, have = package_fd(pkgdir)
        try:
            if have != size:
                raise Refused(5, f"package.tar.gz is {have} bytes, not the {size} it was a moment ago")
            out = os.open(os.path.join(dest, "package.tar.gz"), NEW_FLAGS, 0o600)
            try:
                copied = 0
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > size:
                        raise Refused(5, "package.tar.gz grew while being copied")
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out, view):]
            finally:
                os.close(out)
        finally:
            os.close(fd)
    finally:
        os.close(pkgdir)


COMMANDS = {
    "init": cmd_init,
    "publish": cmd_publish,
    "remove": cmd_remove,
    "present": cmd_present,
    "requests": cmd_requests,
    "claim": cmd_claim,
    "read-earlier": cmd_read_earlier,
    "package-size": cmd_package_size,
    "fetch-package": cmd_fetch_package,
    "fetch-delta": cmd_fetch_delta,
}

try:
    sys.exit(COMMANDS[sys.argv[1]](*sys.argv[2:]) or 0)
except Refused as refusal:
    print(refusal, file=sys.stderr)
    sys.exit(refusal.code)
except OSError as exc:
    print(f"{exc.strerror or exc}", file=sys.stderr)
    sys.exit(3)
PY

spoolfs() {
    DEPLOY_ROOT="$DEPLOY_ROOT" SPOOL_OWNER="$TREE_OWNER" python3 -c "$SPOOLFS_PY" "$@"
}

publish() {
    # Pairs of a name under the spool and the root-owned file it copies. A
    # failure is logged and survived: the state of record is unaffected, and
    # the next write publishes again.
    local err
    if ! err="$(spoolfs publish "$@" 2>&1)"; then
        log "could not publish $1 into the spool: $err"
        return 1
    fi
    return 0
}

marker_present() {
    # $1 = verify or rollback. Only whether the platform left one; what it
    # says is never read.
    spoolfs present "jobs/$JOB_ID.$1" 2>/dev/null
}

remove_marker() {
    spoolfs remove "jobs/$JOB_ID.$1" 2>/dev/null || log "could not remove the $1 marker of job $JOB_ID"
}

decline_marker() {
    # $1 = the marker, $2 = why it is not acted on. Said in the job's log,
    # which is published, since no status write follows to carry it.
    job_note "$2"
    remove_marker "$1"
    publish_log
}

# ── Runtime detection, as update.sh settles it ────────────────────────────────
# A copy of scripts/lib/compose.sh, as update.sh's is: the agent is installed as
# a single root-owned file. scripts/tests/test_compose_lib.py runs the copies
# beside the helper; change them together.

CONTAINER_RUNTIME=""
COMPOSE=()

detect_runtime() {
    if command -v docker >/dev/null 2>&1 && ! docker --version 2>&1 | grep -qi podman; then
        CONTAINER_RUNTIME=docker
        COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
    elif command -v podman >/dev/null 2>&1; then
        CONTAINER_RUNTIME=podman
        if [ "$(id -u)" = 0 ]; then
            COMPOSE=(podman compose -f docker-compose.yml -f docker-compose.prod.yml)
        else
            COMPOSE=(sudo -E podman compose -f docker-compose.yml -f docker-compose.prod.yml)
        fi
    else
        return 1
    fi
    if [ -f "$DEPLOY_ROOT/.env" ] && grep -qE '^PROXY_DOMAIN=[^[:space:]]' "$DEPLOY_ROOT/.env"; then
        COMPOSE+=(-f docker-compose.proxy.yml)
    fi
    if [ -f "$DEPLOY_ROOT/.env" ] && grep -qE '^ACTIVITY_ANCHOR_URL=[^[:space:]]' "$DEPLOY_ROOT/.env" \
        && [ -f "$DEPLOY_ROOT/examples/evidence-host/docker-compose.anchor.yml" ] \
        && [ -f "$DEPLOY_ROOT/anchor-signing-key" ] && [ -f "$DEPLOY_ROOT/shipper-password" ]; then
        COMPOSE+=(-f examples/evidence-host/docker-compose.anchor.yml)
    fi
    return 0
}

# ── JSON, through python3 ─────────────────────────────────────────────────────
# A minimal host ships python3 and not jq. Values pass as arguments, never
# through a shell string, and nothing read from a file is evaluated. Both
# helpers work on root's own files only; the spool is reached through spoolfs.

json_get() {
    # $1 = file, $2 = key, $3 = optional sub-key of an object value. Prints the
    # value as a string; nothing for null, absent or unreadable.
    python3 - "$1" "$2" "${3:-}" <<'PY' 2>/dev/null || true
import json, sys
path, key, sub = sys.argv[1:4]
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
except (OSError, ValueError):
    sys.exit(0)
if not isinstance(data, dict):
    sys.exit(0)
value = data.get(key)
if sub:
    value = value.get(sub) if isinstance(value, dict) else None
if value is None or isinstance(value, (dict, list)):
    sys.exit(0)
if isinstance(value, bool):
    print("true" if value else "false")
else:
    print(value)
PY
}

json_write() {
    # $1 = target file, then key=value pairs. A value of @null, @true, @false,
    # @int:N, @list:a,b or @json:<document> is typed; everything else is a
    # string. Written to a fresh temporary file beside the target and renamed
    # into place, so a reader never sees a partial file. A write that fails
    # leaves the target as it was and returns non-zero: where errexit is off,
    # as it is throughout the recovery of a stale lock, the rename would
    # otherwise put an empty file where the record was.
    local target="$1" tmp
    shift
    tmp="$(mktemp "$(dirname "$target")/.$(basename "$target").XXXXXX")" || return 1
    python3 - "$tmp" "$@" <<'PY' || { rm -f "$tmp"; return 1; }
import json, sys
out = sys.argv[1]
data = {}
for pair in sys.argv[2:]:
    key, _, raw = pair.partition("=")
    if raw == "@null":
        value = None
    elif raw == "@true":
        value = True
    elif raw == "@false":
        value = False
    elif raw.startswith("@int:"):
        value = int(raw[5:])
    elif raw.startswith("@list:"):
        value = [item for item in raw[6:].split(",") if item]
    elif raw.startswith("@json:"):
        try:
            value = json.loads(raw[6:])
        except ValueError:
            value = None
    else:
        value = raw
    data[key] = value
with open(out, "w", encoding="utf-8") as fh:
    json.dump(data, fh, sort_keys=True, indent=2)
    fh.write("\n")
PY
    mv -f "$tmp" "$target"
}

now_iso() {
    date -u +%Y-%m-%dT%H:%M:%SZ
}

deadline_iso() {
    # $1 = minutes from now.
    python3 -c 'import datetime, sys; print((datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=int(sys.argv[1]))).strftime("%Y-%m-%dT%H:%M:%SZ"))' "$1"
}

is_past() {
    # $1 = ISO-8601 timestamp. 0 when it lies in the past.
    python3 -c 'import datetime, sys
value = sys.argv[1].replace("Z", "+00:00")
try:
    when = datetime.datetime.fromisoformat(value)
except ValueError:
    sys.exit(1)
if when.tzinfo is None:
    when = when.replace(tzinfo=datetime.timezone.utc)
sys.exit(0 if when <= datetime.datetime.now(datetime.timezone.utc) else 1)' "$1"
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

key_id_of() {
    # $1 = a PEM public key. The identifier release_sign.py prints: the leading
    # hex of the SHA-256 of the raw 32-byte key, which ends the DER encoding.
    # Nothing when the file is absent or the host cannot decode it.
    local tmp id=""
    [ -f "$1" ] || return 0
    command -v openssl >/dev/null 2>&1 || return 0
    tmp="$(mktemp)"
    if openssl pkey -pubin -in "$1" -outform DER -out "$tmp" 2>/dev/null && [ "$(wc -c < "$tmp" | tr -d ' ')" -ge 32 ]; then
        id="$(tail -c 32 "$tmp" | sha256_of /dev/stdin 2>/dev/null | cut -c1-16 || true)"
    fi
    rm -f "$tmp"
    printf '%s' "$id"
}

updater_script_version() {
    # The UPDATER_SCRIPT_VERSION of the agent's own copy of update.sh; 0 when
    # it declares none.
    local version
    version="$(sed -n '/^UPDATER_SCRIPT_VERSION=/{s/^UPDATER_SCRIPT_VERSION=\([0-9]*\)$/\1/p;q;}' "$UPDATE_SH" 2>/dev/null || true)"
    [[ "$version" =~ ^[0-9]+$ ]] || version=0
    printf '%s' "$version"
}

updater_supports_code_only() {
    [ "$(updater_script_version)" -ge "$UPDATER_SCRIPT_CODE_ONLY" ]
}

KEY_ARGS=()

set_key_args() {
    # The --release-key arguments update.sh gets: the current key and, while a
    # successor is installed, that one too.
    KEY_ARGS=(--release-key "$RELEASE_KEY")
    [ ! -f "$RELEASE_KEY_NEXT" ] || KEY_ARGS+=(--release-key "$RELEASE_KEY_NEXT")
}

valid_snapshot() {
    [[ "$1" =~ $SNAPSHOT_NAME_RE ]]
}

snapshots_json() {
    # The snapshots under the deployment's backups/, newest first, as a JSON
    # list for the heartbeat: name, when it was taken, the version its code
    # carries, whether it holds a code archive, and what the update after it
    # did to the schema. Read from each MANIFEST; nothing there is executed.
    python3 - "$DEPLOY_ROOT/backups" <<'PY' 2>/dev/null || printf '[]'
import json, os, re, sys
root = sys.argv[1]
pattern = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_-]*)-(\d{8})-(\d{6})$")
rows = []
try:
    names = os.listdir(root)
except OSError:
    names = []
for name in names:
    match = pattern.match(name)
    path = os.path.join(root, name)
    if not match or not os.path.isdir(path):
        continue
    if not (os.path.isfile(os.path.join(path, "db.sql.gz")) and os.path.isfile(os.path.join(path, ".env"))):
        continue
    manifest = {}
    try:
        with open(os.path.join(path, "MANIFEST"), encoding="utf-8") as fh:
            for line in fh:
                key, sep, value = line.rstrip("\n").partition("=")
                if sep:
                    manifest[key] = value
    except OSError:
        pass
    date, time = match.group(2), match.group(3)
    migrations = manifest.get("migrations")
    rows.append({
        "name": name,
        "taken_at": f"{date[:4]}-{date[4:6]}-{date[6:]}T{time[:2]}:{time[2:4]}:{time[4:]}Z",
        "version": manifest.get("version") or None,
        "code": os.path.isfile(os.path.join(path, "code.tar.gz")),
        "migrations": migrations if migrations in ("none", "applied") else None,
    })
rows.sort(key=lambda row: row["taken_at"], reverse=True)
print(json.dumps(rows[:50]))
PY
}

# ── Configuration: the list, the checks and the rewrite of .env ───────────────
# One helper holds everything that reads the list of configurable settings, a
# request's values or .env, so no value ever passes through a shell string, an
# argument list or a log line: a message names a setting and never what it is
# set to. .env belongs to the deployment account, so it is opened without
# following a link and rewritten as a fresh file renamed over the name.
#   list-version LIST            the release the list was built for; non-zero
#                                when the file is not a list this agent reads
#   check LIST DELTA ROOT NEVER REQUEST
#                                every check a request's values must pass;
#                                prints what would change, or TOKEN<TAB>message
#                                and exits 1
#   apply DELTA ROOT             rewrite ROOT/.env; one line per setting saying
#                                what was done to it
#   report LIST ROOT OUT NEVER   write to OUT what .env holds for each setting
#                                on the list: the value of one that is not
#                                secret, set-or-unset alone for one that is
#   fingerprint PUB              the SHA-256 of a public key's DER encoding
#   open-sealed FILE SITE_KEY SITE_PUB STATE ROOT DELTA RELEASE_KEY...
#                                every check a sealed file must pass, with the
#                                sealable table on stdin; writes its values to
#                                DELTA and prints what it changes, one line per
#                                setting, a secret's value left out
#   apply-sealed DELTA ROOT SAVED STATE   keep .env as SAVED, rewrite it as apply does
#                                and note in ROOT/.env.rotated which settings
#                                were set and when
#   restore-sealed ROOT SAVED    put .env and .env.rotated back as they were
#   record-sealed DELTA STATE    remember when the applied file was made
# A value is checked twice over. Whatever its kind it carries no control
# character, no whitespace at either end, and none of the characters that mean
# something to a reader of the file: $ and backslash, which compose expands, #,
# which starts a comment, and the three quotes. Then its kind bounds it: there
# is no kind that takes free text.

read -r -d '' CONFIG_PY <<'PY' || true
import base64, datetime, hashlib, json, os, re, secrets, stat, subprocess, sys, tempfile

KEY = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST = rf"{LABEL}(?:\.{LABEL})*"
HOSTNAME = re.compile(HOST)
HOST_ENTRY = re.compile(rf"\.?{HOST}")
EMAIL = re.compile(rf"[A-Za-z0-9._%+-]{{1,64}}@{HOST}")
URL = re.compile(rf"https?://{HOST}(?::[0-9]{{1,5}})?(?:/[A-Za-z0-9._~%+,;=:@/?&-]*)?")
TOKEN = re.compile(r"[!-~]{1,200}")
INTEGER = re.compile(r"-?[0-9]{1,12}")
BOOLEANS = {"true", "false", "yes", "no", "on", "off", "1", "0"}
FORBIDDEN = set("$#\\'\"`")
VALUE_CAP = 500
ENV_CAP = 1024 * 1024
LIST_CAP = 256 * 1024
DELTA_CAP = 64 * 1024
ENV_LINE = re.compile(r"[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=")
TEMP = re.compile(r"\.env\.agent-[0-9a-f]{16}\.tmp")
CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class Refused(Exception):
    def __init__(self, token, message):
        super().__init__(message)
        self.token = token


def load_json(path, cap, token, what):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(cap + 1)
        if len(raw) > cap:
            raise ValueError
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        raise Refused(token, f"{what} cannot be read")
    if not isinstance(data, dict):
        raise Refused(token, f"{what} is not the shape this agent reads")
    return data


def load_list(path):
    data = load_json(path, LIST_CAP, "key", "the list of configurable settings")
    keys = data.get("keys")
    if data.get("protocol") != 1 or not isinstance(keys, dict) or not isinstance(data.get("version"), str):
        raise Refused("key", "the list of configurable settings is not one this agent reads")
    if not VERSION.fullmatch(data["version"]):
        raise Refused("key", "the list of configurable settings names no release")
    for name, spec in keys.items():
        if not isinstance(name, str) or not KEY.fullmatch(name) or not isinstance(spec, dict):
            raise Refused("key", "the list of configurable settings holds an entry this agent cannot read")
    return data


def value_problem(spec, value):
    """Why *value* cannot be written for a setting of *spec*, as (token, text), or None."""
    if not value:
        return "value", "an empty value is not written; clear the setting instead"
    if len(value) > VALUE_CAP:
        return "value", f"the value is longer than {VALUE_CAP} characters"
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or value != value.strip():
        return "value", "the value carries a control character, or whitespace at an end"
    if FORBIDDEN & set(value):
        return "value", "the value carries one of $ # \\ ' \" `, which a .env line cannot hold safely"
    kind = spec.get("kind")
    if kind == "boolean":
        ok = value.lower() in BOOLEANS
    elif kind == "integer":
        low, high = spec.get("min"), spec.get("max")
        if not isinstance(low, int) or not isinstance(high, int) or isinstance(low, bool) or isinstance(high, bool):
            return "key", "the list bounds this number with something other than two whole numbers"
        ok = bool(INTEGER.fullmatch(value)) and low <= int(value) <= high
    elif kind == "choice":
        choices = spec.get("choices")
        if not isinstance(choices, list) or not choices or not all(isinstance(item, str) for item in choices):
            return "key", "the list names no choices for this setting"
        ok = value in choices
    elif kind == "hostname":
        ok = bool(HOSTNAME.fullmatch(value)) and len(value) <= 253
    elif kind == "hostname_list":
        entries = value.split(",")
        required = spec.get("require", [])
        if not isinstance(required, list):
            return "key", "the list requires something other than a list of names for this setting"
        ok = all(HOST_ENTRY.fullmatch(entry) and len(entry) <= 254 for entry in entries)
        missing = [name for name in required if name not in entries]
        if ok and missing:
            return "value", "the value must keep " + ", ".join(str(name)[:64] for name in missing[:8])
    elif kind == "email":
        ok = bool(EMAIL.fullmatch(value)) and len(value) <= 254
    elif kind == "url":
        ok = bool(URL.fullmatch(value))
    elif kind == "token":
        ok = bool(TOKEN.fullmatch(value))
    else:
        shown = kind if isinstance(kind, str) and re.fullmatch(r"[a-z_]{1,32}", kind) else "unreadable"
        return "key", f"its kind ({shown}) is one this agent does not know; a newer agent may"
    return None if ok else ("value", f"the value is not a valid {kind.replace('_', ' ')}")


def open_root(root):
    return os.open(root, os.O_RDONLY | os.O_DIRECTORY | CLOEXEC)


def read_env(root_fd):
    """The text of .env and its stat, read without following a link."""
    try:
        fd = os.open(".env", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | CLOEXEC, dir_fd=root_fd)
    except OSError:
        raise Refused("env", ".env cannot be opened as a plain file")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("env", ".env is not a regular file")
        if info.st_size > ENV_CAP:
            raise Refused("env", f".env is larger than {ENV_CAP} bytes")
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    # Bytes that are not UTF-8 come back out as the bytes they were.
    return b"".join(chunks).decode("utf-8", "surrogateescape"), info


def split_lines(text):
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def key_of(line):
    match = ENV_LINE.match(line)
    return match.group(1) if match else None


def refuse_duplicates(lines, names):
    """Refuse a setting whose line cannot be replaced or removed as one line."""
    counts = {}
    for line in lines:
        name = key_of(line)
        if name in names:
            counts[name] = counts.get(name, 0) + 1
            # A quote that opens and does not close on the line starts a value
            # that runs over the lines below, which a one-line edit would cut.
            value = line[ENV_LINE.match(line).end():].strip()
            if value[:1] in ("'", '"') and (len(value) < 2 or value[-1] != value[0]):
                raise Refused(
                    "env",
                    f"{name} holds a quoted value in .env that does not end on its own line; edit it from a shell",
                )
    for name in sorted(names):
        if counts.get(name, 0) > 1:
            raise Refused(
                "env",
                f"{name} appears {counts[name]} times in .env, and its readers do not agree on which line wins; "
                "remove the extra lines from a shell first",
            )


def read_delta(path):
    delta = load_json(path, DELTA_CAP, "request", "the configuration file")
    sets, clears = delta.get("set", {}), delta.get("clear", [])
    # The nonce is the platform's, there so that the digest a request names
    # cannot be worked back to a value by guessing; nothing here uses it.
    nonce = delta.get("nonce", "")
    shaped = (
        delta.get("protocol") == 1
        and set(delta) <= {"protocol", "set", "clear", "nonce"}
        and isinstance(nonce, str)
        and re.fullmatch(r"[0-9a-f]{0,64}", nonce) is not None
        and isinstance(sets, dict)
        and isinstance(clears, list)
        and all(isinstance(name, str) and isinstance(value, str) for name, value in sets.items())
        and all(isinstance(name, str) for name in clears)
    )
    if not shaped:
        raise Refused("request", "the configuration file is not the shape this agent reads")
    names = list(sets) + clears
    if not names:
        raise Refused("request", "the configuration file changes nothing")
    if len(set(names)) != len(names):
        raise Refused("request", "the configuration file names a setting twice")
    return sets, clears


def cmd_list_version(list_path):
    print(load_list(list_path)["version"])


def cmd_check(list_path, delta_path, root, never, request_path):
    keys = load_list(list_path)["keys"]
    sets, clears = read_delta(delta_path)
    names = list(sets) + clears
    request = load_json(request_path, DELTA_CAP, "request", "the request")
    args = request.get("args")
    named = args.get("keys") if isinstance(args, dict) else None
    if not isinstance(named, list) or sorted(str(name) for name in named) != sorted(names):
        raise Refused("request", "the request names other settings than its configuration file carries")
    for name in sorted(names):
        if not KEY.fullmatch(name):
            raise Refused("key", "the configuration file names something that is not a setting")
        if re.fullmatch(never, name) or name not in keys:
            raise Refused("key", f"{name} is not a setting this agent changes")
    for name in sorted(sets):
        problem = value_problem(keys[name], sets[name])
        if problem:
            raise Refused(problem[0], f"{name}: {problem[1]}")
    root_fd = open_root(root)
    try:
        text, _ = read_env(root_fd)
    finally:
        os.close(root_fd)
    refuse_duplicates(split_lines(text), set(names))
    parts = []
    if sets:
        parts.append("set " + ", ".join(sorted(sets)))
    if clears:
        parts.append("clear " + ", ".join(sorted(clears)))
    print("; ".join(parts))


def write_beside(root_fd, name, data, info):
    """Replace *name* in the deployment root with *data*, keeping the owner and mode in *info*."""
    for entry in os.listdir(root_fd):
        if TEMP.fullmatch(entry):
            try:
                os.unlink(entry, dir_fd=root_fd)
            except OSError:
                pass
    temp = f".env.agent-{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | CLOEXEC, 0o600, dir_fd=root_fd)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            if os.geteuid() == 0:
                os.fchown(fd, info.st_uid, info.st_gid)
            os.fchmod(fd, stat.S_IMODE(info.st_mode))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(temp, name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    except BaseException:
        try:
            os.unlink(temp, dir_fd=root_fd)
        except OSError:
            pass
        raise
    os.fsync(root_fd)


def rewritten(text, sets, clears, origin):
    """The text of .env with *sets* and *clears* carried out, and a line on what was done to each."""
    sets, clears = dict(sets), set(clears)
    lines = split_lines(text)
    # Checked at acceptance too; the file may have been edited since.
    refuse_duplicates(lines, set(sets) | clears)
    out, done = [], []
    for line in lines:
        name = key_of(line)
        if name in clears:
            clears.discard(name)
            done.append(f"removed {name}")
            continue
        if name in sets:
            # The line's own indentation, `export` and ending are kept.
            lead = line[: ENV_LINE.match(line).start(1)]
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            out.append(f"{lead}{name}={sets.pop(name)}{ending}")
            done.append(f"replaced {name}")
            continue
        out.append(line)
    done.extend(f"absent {name}, nothing to remove" for name in sorted(clears))
    if sets:
        ending = "\r\n" if lines and lines[-1].endswith("\r\n") else "\n"
        if out and not out[-1].endswith("\n"):
            out[-1] += ending
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        out.append(f"{ending if out else ''}# Set from {origin} on {today}.{ending}")
        for name in sorted(sets):
            out.append(f"{name}={sets[name]}{ending}")
            done.append(f"added {name}")
    return "".join(out).encode("utf-8", "surrogateescape"), done


def cmd_apply(delta_path, root):
    sets, clears = read_delta(delta_path)
    root_fd = open_root(root)
    try:
        text, info = read_env(root_fd)
        data, done = rewritten(text, sets, clears, "the Maintenance tab")
        write_beside(root_fd, ".env", data, info)
    finally:
        os.close(root_fd)
    for line in done:
        print(line)


def file_value(line):
    value = line[ENV_LINE.match(line).end():].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return "".join(char for char in value if ord(char) >= 32 and ord(char) != 127)[:1000]


def cmd_report(list_path, root, out, never):
    listed = load_list(list_path)
    keys = {name: spec for name, spec in listed["keys"].items() if not re.fullmatch(never, name)}
    readable, found, counts = True, {}, {}
    try:
        root_fd = open_root(root)
        try:
            text, _ = read_env(root_fd)
        finally:
            os.close(root_fd)
        for line in split_lines(text):
            name = key_of(line)
            if name in keys:
                counts[name] = counts.get(name, 0) + 1
                found.setdefault(name, file_value(line))
    except (Refused, OSError):
        readable = False
    rows = {}
    for name in sorted(keys):
        # Secret unless the list says otherwise, so a damaged entry shows less.
        secret = keys[name].get("secret") is not False
        row = {"secret": secret, "set": name in found, "duplicated": counts.get(name, 0) > 1}
        if name in found and not secret:
            row["value"] = found[name]
        rows[name] = row
    document = {
        "protocol": 1,
        "list_version": listed["version"],
        "readable": readable,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "keys": rows,
    }
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(document, handle, sort_keys=True, indent=2)
        handle.write("\n")


# ── Sealed files ──
# {"format": "epicurrents-sealed-secrets", "body": base64, "signature": base64}.
# The signature is the release key's, over SEALED_PREFIX and the body's bytes;
# the prefix keeps a signature made for a package manifest from standing here,
# and the other way round. The body is JSON: protocol, site (the fingerprint of
# the key it is encrypted to), issued_at and expires_at in epoch seconds, and
# values, each one RSA-OAEP block. Names are readable, values are not.

SEALED_FORMAT = "epicurrents-sealed-secrets"
SEALED_PREFIX = b"epicurrents sealed secrets v1\n"
SEALED_CAP = 256 * 1024
ROTATED = ".env.rotated"
ROTATED_LINE = re.compile(r"([A-Z][A-Z0-9_]{0,63})\t([0-9]{8}-[0-9]{6})")


def openssl(*args, data=None):
    """The output of an openssl run, or None when it failed or the host has none."""
    try:
        done = subprocess.run(["openssl", *args], input=data, capture_output=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def verified(message, signature, key_path):
    version = openssl("version") or b""
    if re.match(rb"OpenSSL ([3-9]|[1-9][0-9])\.", version):
        with tempfile.TemporaryDirectory() as scratch:
            paths = [os.path.join(scratch, name) for name in ("message", "signature")]
            for path, content in zip(paths, (message, signature)):
                with open(path, "wb") as handle:
                    handle.write(content)
            return (
                openssl(
                    "pkeyutl", "-verify", "-pubin", "-inkey", key_path, "-rawin", "-in", paths[0], "-sigfile", paths[1]
                )
                is not None
            )
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        raise Refused("host", "this host needs OpenSSL 3, or python3 with cryptography, to check the signature")
    try:
        with open(key_path, "rb") as handle:
            serialization.load_pem_public_key(handle.read()).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def fingerprint(path):
    try:
        with open(path, encoding="ascii") as handle:
            pem = handle.read(65536)
        lines = [line.strip() for line in pem.split("-----BEGIN PUBLIC KEY-----")[1].split("-----END")[0].splitlines()]
        return hashlib.sha256(base64.b64decode("".join(lines), validate=True)).hexdigest()
    except (OSError, ValueError, IndexError):
        raise Refused("site", "this site has no key for sealed files; make one with secrets-key")


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def moment(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def unsealed_body(path, release_keys):
    outer = load_json(path, SEALED_CAP, "file", "the sealed file")
    if outer.get("format") != SEALED_FORMAT:
        raise Refused("file", "this is not a sealed file")
    try:
        body = base64.b64decode(outer["body"], validate=True)
        signature = base64.b64decode(outer["signature"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise Refused("file", "the sealed file is damaged")
    if not any(verified(SEALED_PREFIX + body, signature, key) for key in release_keys):
        raise Refused("signature", "the file is not signed by a release key this host trusts; do not use it")
    data = json.loads(body.decode("utf-8"))
    if data.get("protocol") != 1:
        raise Refused("file", "the file was made for a newer agent; update the platform first")
    if not whole(data.get("issued_at")) or not whole(data.get("expires_at")):
        raise Refused("file", "the file does not say when it was made")
    if not isinstance(data.get("values"), dict) or not data["values"]:
        raise Refused("file", "the file sets nothing")
    return data


def cmd_fingerprint(path):
    print(fingerprint(path))


def refuse_replay(issued_at, state):
    if not os.path.lexists(state):
        return
    last = load_json(state, 65536, "state", f"the record of the last sealed file, {state},").get("issued_at")
    if not whole(last):
        raise Refused("state", f"the record of the last sealed file, {state}, is damaged")
    if issued_at <= last:
        raise Refused("replayed", f"a file made on {moment(last)} was already applied, and this one is not newer")


def cmd_open_sealed(path, site_key, site_pub, state, root, delta_path, *release_keys):
    keys = json.load(sys.stdin)["keys"]
    site = fingerprint(site_pub)
    data = unsealed_body(path, release_keys)
    if data.get("site") != site:
        raise Refused("site", "the file was made for another site, or for a key this site has since replaced")
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    if data["expires_at"] <= now:
        raise Refused("expired", f"the file expired on {moment(data['expires_at'])}; ask for a new one")
    if data["issued_at"] > now + 86400:
        raise Refused("expired", "the file is dated in the future; check this host's clock")
    refuse_replay(data["issued_at"], state)
    sets = {}
    for name, sealed in sorted(data["values"].items()):
        if name not in keys:
            shown = name if KEY.fullmatch(name) else "a setting with an unreadable name"
            raise Refused("key", f"{shown} is not a setting this agent takes from a sealed file")
        plain = openssl(
            "pkeyutl", "-decrypt", "-inkey", site_key, "-pkeyopt", "rsa_padding_mode:oaep",
            "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256",
            data=base64.b64decode(sealed, validate=True),
        )
        if plain is None:
            raise Refused("site", f"{name} cannot be decrypted with this site's key")
        try:
            value = plain.decode("utf-8")
        except ValueError:
            raise Refused("value", f"{name}: the value is not text")
        problem = value_problem(keys[name], value)
        if problem:
            raise Refused(problem[0], f"{name}: {problem[1]}")
        sets[name] = value
    root_fd = open_root(root)
    try:
        text, _ = read_env(root_fd)
    finally:
        os.close(root_fd)
    lines = split_lines(text)
    refuse_duplicates(lines, set(sets))
    current = {key_of(line): file_value(line) for line in lines if key_of(line) in sets}
    fd = os.open(delta_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"issued_at": data["issued_at"], "set": sets}, handle)
    print(f"Signed by a trusted release key, made on {moment(data['issued_at'])}.")
    for name, value in sets.items():
        if keys[name].get("secret") is not False:
            shown = "a new value, not shown"
            was = "" if name in current else " (not set now)"
            if current.get(name) == value:
                shown = "the value it already has, not shown"
        else:
            shown = value
            was = " (not set now)" if name not in current else f" (now {current[name] or 'empty'})"
        print(f"  {name}: {shown}{was}")


def read_small(root_fd, name):
    """A plain file of the deployment root as bytes, or None when it is absent or not a plain file."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | CLOEXEC, dir_fd=root_fd)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read(65536) if stat.S_ISREG(os.fstat(fd).st_mode) else None


def cmd_apply_sealed(delta_path, root, saved, state):
    delta = load_json(delta_path, DELTA_CAP, "request", "the opened file")
    # Again, now under the lock: a newer file may have been applied while this one waited at the prompt.
    refuse_replay(delta["issued_at"], state)
    sets = delta["set"]
    root_fd = open_root(root)
    try:
        text, info = read_env(root_fd)
        data, done = rewritten(text, sets, [], "a sealed file")
        rotated = read_small(root_fd, ROTATED)
        before = {"env": text, "rotated": None if rotated is None else rotated.decode("utf-8", "replace")}
        fd = os.open(saved, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            json.dump(before, handle)
        stamps = dict(ROTATED_LINE.findall(before["rotated"] or ""))
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d-%H%M%S")
        stamps.update(dict.fromkeys(sets, now))
        # First, so that no moment has a new value in .env that a rollback would not know to keep.
        write_beside(root_fd, ROTATED, "".join(f"{k}\t{v}\n" for k, v in sorted(stamps.items())).encode(), info)
        write_beside(root_fd, ".env", data, info)
    finally:
        os.close(root_fd)
    for line in done:
        print(line)


def cmd_restore_sealed(root, saved):
    before = load_json(saved, 4 * ENV_CAP, "env", "the saved .env")
    root_fd = open_root(root)
    try:
        _, info = read_env(root_fd)
        write_beside(root_fd, ".env", before["env"].encode("utf-8", "surrogateescape"), info)
        if before["rotated"] is None:
            os.unlink(ROTATED, dir_fd=root_fd)
        else:
            write_beside(root_fd, ROTATED, before["rotated"].encode(), info)
    finally:
        os.close(root_fd)


def cmd_record_sealed(delta_path, state):
    delta = load_json(delta_path, DELTA_CAP, "request", "the opened file")
    temp = f"{state}.tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump({"protocol": 1, "issued_at": delta["issued_at"], "keys": sorted(delta["set"])}, handle)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.rename(temp, state)


COMMANDS = {
    "list-version": cmd_list_version,
    "check": cmd_check,
    "apply": cmd_apply,
    "report": cmd_report,
    "fingerprint": cmd_fingerprint,
    "open-sealed": cmd_open_sealed,
    "apply-sealed": cmd_apply_sealed,
    "restore-sealed": cmd_restore_sealed,
    "record-sealed": cmd_record_sealed,
}

try:
    COMMANDS[sys.argv[1]](*sys.argv[2:])
except Refused as refusal:
    print(f"{refusal.token}\t{refusal}")
    sys.exit(1)
except Exception as exc:
    # The type alone: an exception's text may quote the line it choked on.
    print(f"failed\t{type(exc).__name__}")
    sys.exit(2)
PY

configure_py() {
    python3 -c "$CONFIG_PY" "$@"
}

configurable_keys_version() {
    # The release the installed list was built for, or nothing when there is
    # no list or it is not one this agent reads.
    # A refusal prints its reason where the version would be, so the exit
    # status is what says which of the two was printed.
    local version
    [ -f "$CONFIGURABLE_KEYS" ] || return 0
    version="$(configure_py list-version "$CONFIGURABLE_KEYS" 2>/dev/null)" || version=""
    printf '%s' "$version"
}

adopt_configurable_keys() {
    # $1 = a verified package copy. Installs the list of configurable settings
    # the package ships as the agent's own. The package's signature is the
    # trust the list needs, as it is for update.sh.
    local top tmp version
    top="$(package_top "$1")"
    [ -n "$top" ] || return 0
    tmp="$(mktemp "$CONFIG_DIR/.configurable-keys.XXXXXX")"
    if ! tar -xzOf "$1" "$top/updater/configurable-keys" > "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        job_note "the package carries no list of configurable settings; the agent keeps what it has"
        return 0
    fi
    version="$(configure_py list-version "$tmp" 2>/dev/null)" || version=""
    if [ -z "$version" ]; then
        rm -f "$tmp"
        job_note "the package's list of configurable settings is not one this agent reads; the agent keeps what it has"
        return 0
    fi
    if [ -f "$CONFIGURABLE_KEYS" ] && cmp -s "$tmp" "$CONFIGURABLE_KEYS"; then
        rm -f "$tmp"
        return 0
    fi
    chmod 0600 "$tmp"
    mv -f "$tmp" "$CONFIGURABLE_KEYS"
    job_note "list of configurable settings installed from the package (release $version)"
    return 0
}

adopt_keys_once() {
    # Once per update job, from the job's verified package copy while it is
    # still held: listing a package means reading all of it.
    local work="$STATE_DIR/work/$JOB_ID"
    [ -f "$work/package.tar.gz" ] || return 0
    [ ! -e "$work/.keys-adopted" ] || return 0
    adopt_configurable_keys "$work/package.tar.gz"
    : > "$work/.keys-adopted"
    publish_log
}

write_configuration() {
    # What .env holds for each setting on the list, published every tick:
    # nothing in a container can read the file. Without a list there is
    # nothing to say, and a report left from an earlier one is withdrawn.
    local tmp
    if [ -z "$(configurable_keys_version)" ]; then
        if [ -f "$STATE_CONFIGURATION" ]; then
            rm -f "$STATE_CONFIGURATION"
            spoolfs remove configuration.json 2>/dev/null || log "could not remove the configuration report from the spool"
        fi
        return 0
    fi
    tmp="$(mktemp "$STATE_DIR/.configuration.XXXXXX")"
    if configure_py report "$CONFIGURABLE_KEYS" "$DEPLOY_ROOT" "$tmp" "$CONFIG_REFUSED" >/dev/null 2>&1; then
        mv -f "$tmp" "$STATE_CONFIGURATION"
        publish configuration.json "$STATE_CONFIGURATION" || true
    else
        rm -f "$tmp"
        log "the configuration report could not be written"
    fi
    return 0
}

# ── The heartbeat ─────────────────────────────────────────────────────────────

# The fields of the tick's heartbeat but last_run, kept for the keeper.
HEARTBEAT_FIELDS=()
KEEPER_PID=""

write_heartbeat() {
    local enabled=@false self_update=@false key_id next_key_id capabilities keys_version
    [ "$ENABLED" = 1 ] && enabled=@true
    [ "$SELF_UPDATE" = 1 ] && self_update=@true
    capabilities="$OPERATION_UPDATE,$OPERATION_BACKUP,$OPERATION_ROLLBACK"
    keys_version="$(configurable_keys_version)"
    # Offered only when a request could be carried out: with a list to check
    # it against, and an update.sh that can take the change back.
    if [ -n "$keys_version" ] && [ "$(updater_script_version)" -ge "$UPDATER_SCRIPT_CONFIG_ONLY" ]; then
        capabilities="$capabilities,$OPERATION_CONFIGURE"
    fi
    key_id="$(key_id_of "$RELEASE_KEY")"
    next_key_id="$(key_id_of "$RELEASE_KEY_NEXT")"
    HEARTBEAT_FIELDS=(
        "protocol=@int:$PROTOCOL"
        "version=$AGENT_VERSION"
        "enabled=$enabled"
        "self_update=$self_update"
        "runtime=${CONTAINER_RUNTIME:-@null}"
        "capabilities=@list:$capabilities"
        "configurable_keys=$(opt "$keys_version")"
        "updater_script=$(updater_script_version)"
        "key_id=$(opt "$key_id")"
        "next_key_id=$(opt "$next_key_id")"
        "secrets_key=$(opt "$(cat "$SECRETS_PUB" 2>/dev/null || true)")"
        "snapshots=@json:$(snapshots_json)"
    )
    json_write "$STATE_HEARTBEAT" "${HEARTBEAT_FIELDS[@]}" "last_run=$(now_iso)"
    publish agent.json "$STATE_HEARTBEAT" || true
}

start_heartbeat_keeper() {
    # A tick that runs a job can outlast AGENT_STALE_SECONDS, and an agent the
    # platform calls stale has its running job open to abandonment. The keeper
    # re-writes the tick's heartbeat with a fresh last_run every
    # HEARTBEAT_SECONDS. It carries the fields of the tick's first write rather
    # than recomputing them, so the snapshot list a backup or rollback changes
    # is brought up to date by the next tick, not mid-job. It closes the run
    # lock's descriptor, so it can never hold the lock for a later tick, and
    # stops writing as soon as the agent is gone, so a dead agent never looks
    # alive. It also stops while a run of update.sh is past its ceiling and
    # the grace it was given to end: such a run could not be stopped, and the
    # heartbeat going stale is what lets its job be abandoned. Its sleep is a
    # child it waits for, killed with it, so no orphan sleep keeps the agent's
    # output open.
    [ "${#HEARTBEAT_FIELDS[@]}" -gt 0 ] || return 0
    local parent=$$
    (
        exec 9>&-
        set +e
        sleeper="" deadline=""
        trap '[ -z "$sleeper" ] || kill "$sleeper" 2>/dev/null; exit 0' TERM
        while :; do
            sleep "$HEARTBEAT_SECONDS" &
            sleeper=$!
            wait "$sleeper"
            sleeper=""
            kill -0 "$parent" 2>/dev/null || exit 0
            deadline="$(cat "$RUN_DEADLINE" 2>/dev/null)"
            if [[ "$deadline" =~ ^[0-9]+$ ]] && [ "$(date +%s)" -ge "$deadline" ]; then
                continue
            fi
            json_write "$STATE_HEARTBEAT" "${HEARTBEAT_FIELDS[@]}" "last_run=$(now_iso)" \
                && publish agent.json "$STATE_HEARTBEAT"
        done
    ) </dev/null &
    KEEPER_PID=$!
}

stop_heartbeat_keeper() {
    [ -n "$KEEPER_PID" ] || return 0
    kill "$KEEPER_PID" 2>/dev/null || true
    wait "$KEEPER_PID" 2>/dev/null || true
    KEEPER_PID=""
}

# ── Job state ─────────────────────────────────────────────────────────────────
# One job's fields live in these globals while it is being worked on; every
# status write carries the full set, because the platform blanks a field the
# file does not carry. The file of record is STATE_JOBS/<id>.status.json;
# what the spool holds is a copy of it.

JOB_ID=""
JOB_OPERATION=""
JOB_STATE=""
JOB_REASON=""
JOB_STEP=""
JOB_STARTED_AT=""
JOB_FINISHED_AT=""
JOB_DEADLINE=""
JOB_SNAPSHOT=""
JOB_POST_SNAPSHOT=""
JOB_INSTALLED_BEFORE=""
JOB_TARGET=""
JOB_RUNNING=""
JOB_RETRIES=0
JOB_WINDOW=""
# What the update did to the schema: none, applied, or empty when unknown.
JOB_MIGRATIONS=""
# Why each failed run of update.sh in this job failed: its step, its message
# and the last lines it printed, one paragraph per run. Empty while none has.
JOB_FAILURE=""
# How many lines of a failed run's output its report keeps, and the bound on
# the whole report in characters.
FAILURE_LINES=15
FAILURE_CAP=8000

job_log() {
    printf '%s\n' "$STATE_JOBS/$JOB_ID.log"
}

job_status() {
    printf '%s\n' "$STATE_JOBS/$JOB_ID.status.json"
}

job_request() {
    # The agent's copy of the request, taken when it was claimed.
    printf '%s\n' "$STATE_JOBS/$JOB_ID.request.json"
}

job_delta() {
    # The agent's copy of the values a configuration request carries. Root's
    # own, and gone when the job reaches a terminal state.
    printf '%s\n' "$STATE_JOBS/$JOB_ID.configuration.json"
}

drop_delta() {
    # The values live for the length of one job: the agent's copy and the one
    # in the spool both go, whichever way the job ended.
    rm -f "$(job_delta)"
    spoolfs remove "jobs/$JOB_ID.configuration.json" 2>/dev/null \
        || log "could not remove the configuration file of job $JOB_ID from the spool"
}

publish_log() {
    [ ! -f "$(job_log)" ] || publish "jobs/$JOB_ID.log" "$(job_log)" || true
}

job_note() {
    # A line of the agent's own into the job's log, and into the journal.
    local line
    line="[updater] $(clean "$*")"
    append_log "$line"
    log "job $JOB_ID: $*"
}

append_log() {
    printf '%s\n' "$*" >> "$(job_log)"
}

opt() {
    # A JSON string or null for an empty value.
    if [ -n "$1" ]; then
        printf '%s' "$1"
    else
        printf '@null'
    fi
}

migrations_applied_json() {
    # JOB_MIGRATIONS as the status file spells it: a boolean, or null when
    # the run never got as far as migrating.
    case "$JOB_MIGRATIONS" in
        none) printf '@false' ;;
        applied) printf '@true' ;;
        *) printf '@null' ;;
    esac
}

write_status() {
    # $1 = state, $2 = reason (may be empty). Stamps updated_at from this
    # clock, to the second; the platform applies a status that is newer than
    # the one it has, or as new and saying something else, so the stamp must
    # never go back. Non-zero when the status of record could not be written,
    # in which case nothing is published either.
    JOB_STATE="$1"
    JOB_REASON="${2:-}"
    json_write "$(job_status)" \
        "protocol=@int:$PROTOCOL" \
        "job_id=$JOB_ID" \
        "operation=$JOB_OPERATION" \
        "state=$JOB_STATE" \
        "reason=$JOB_REASON" \
        "step=$JOB_STEP" \
        "updated_at=$(now_iso)" \
        "started_at=$(opt "$JOB_STARTED_AT")" \
        "finished_at=$(opt "$JOB_FINISHED_AT")" \
        "verify_deadline=$(opt "$JOB_DEADLINE")" \
        "snapshot=$JOB_SNAPSHOT" \
        "post_snapshot=$JOB_POST_SNAPSHOT" \
        "migrations_applied=$(migrations_applied_json)" \
        "agent_version=$AGENT_VERSION" \
        "installed_version_before=$JOB_INSTALLED_BEFORE" \
        "target_version=$JOB_TARGET" \
        "running_version=$JOB_RUNNING" \
        "retries=@int:$JOB_RETRIES" \
        "failure=$(opt "$JOB_FAILURE")" || return 1
    if [ -f "$(job_log)" ]; then
        publish "jobs/$JOB_ID.status.json" "$(job_status)" "jobs/$JOB_ID.log" "$(job_log)" || true
    else
        publish "jobs/$JOB_ID.status.json" "$(job_status)" || true
    fi
    log "job $JOB_ID: $JOB_STATE${JOB_REASON:+ ($JOB_REASON)}${JOB_STEP:+ step=$JOB_STEP}"
}

load_status() {
    # Read a job's status of record back into the globals, for a job that a
    # previous tick left in flight. The snapshot names are checked again on
    # the way in, since every path the rollback builds starts from them.
    local path
    path="$(job_status)"
    JOB_OPERATION="$(json_get "$path" operation)"
    JOB_STATE="$(json_get "$path" state)"
    JOB_REASON="$(json_get "$path" reason)"
    JOB_STEP="$(json_get "$path" step)"
    JOB_STARTED_AT="$(json_get "$path" started_at)"
    JOB_FINISHED_AT="$(json_get "$path" finished_at)"
    JOB_DEADLINE="$(json_get "$path" verify_deadline)"
    JOB_SNAPSHOT="$(json_get "$path" snapshot)"
    JOB_POST_SNAPSHOT="$(json_get "$path" post_snapshot)"
    JOB_INSTALLED_BEFORE="$(json_get "$path" installed_version_before)"
    JOB_TARGET="$(json_get "$path" target_version)"
    JOB_RUNNING="$(json_get "$path" running_version)"
    JOB_RETRIES="$(json_get "$path" retries)"
    [[ "$JOB_RETRIES" =~ ^[0-9]+$ ]] || JOB_RETRIES=0
    JOB_FAILURE="$(json_get "$path" failure)"
    case "$(json_get "$path" migrations_applied)" in
        false) JOB_MIGRATIONS=none ;;
        true) JOB_MIGRATIONS=applied ;;
        *) JOB_MIGRATIONS="" ;;
    esac
    [ -z "$JOB_SNAPSHOT" ] || valid_snapshot "$JOB_SNAPSHOT" || JOB_SNAPSHOT=""
    [ -z "$JOB_POST_SNAPSHOT" ] || valid_snapshot "$JOB_POST_SNAPSHOT" || JOB_POST_SNAPSHOT=""
}

reset_job() {
    JOB_ID="$1"
    JOB_OPERATION="" JOB_STATE="" JOB_REASON="" JOB_STEP="" JOB_STARTED_AT="" JOB_FINISHED_AT="" JOB_DEADLINE=""
    JOB_SNAPSHOT="" JOB_POST_SNAPSHOT="" JOB_INSTALLED_BEFORE="" JOB_TARGET="" JOB_RUNNING=""
    JOB_RETRIES=0 JOB_WINDOW="" JOB_MIGRATIONS="" JOB_FAILURE=""
}

finish() {
    # $1 = terminal state, $2 = reason.
    JOB_FINISHED_AT="$(now_iso)"
    [ "$JOB_OPERATION" != "$OPERATION_CONFIGURE" ] || drop_delta
    write_status "$1" "${2:-}"
}

settle() {
    # $1 = terminal state, $2 = reason, for a job that holds the active lock.
    # The status first and the lock after it. The lock is all the next tick
    # recovers from, so it must outlive the status that replaces it: released
    # first, a write that failed or a run killed between the two left the job
    # in flight with nothing looking at it. Kept until the status is down, the
    # worst case is a lock beside a settled job, which the next tick removes.
    finish "$1" "${2:-}" || return 1
    remove_active_lock
}

# ── The flag and the active-run lock ──────────────────────────────────────────

write_flag() {
    # $1 = phase, $2 = message, $3 = expected_until (may be empty). Non-zero
    # when the flag could not be published, which leaves the platform
    # accepting writes: an update does not start without it.
    local since
    since="$(json_get "$STATE_FLAG" since)"
    [ -n "$since" ] || since="$(now_iso)"
    json_write "$STATE_FLAG" \
        "protocol=@int:$PROTOCOL" \
        "phase=$1" \
        "job_id=$JOB_ID" \
        "since=$since" \
        "expected_until=$(opt "${3:-}")" \
        "message=$2" || return 1
    publish maintenance.json "$STATE_FLAG"
}

remove_flag() {
    rm -f "$STATE_FLAG"
    spoolfs remove maintenance.json 2>/dev/null || log "could not remove the maintenance flag from the spool"
}

boot_id() {
    cat "$BOOT_ID_FILE" 2>/dev/null || echo unknown
}

write_active_lock() {
    # Who is executing which job. Present from the claim until the job no
    # longer needs this process; a lock whose process is gone, or from another
    # boot, is what tells the next tick the previous one died mid-way. Root's
    # own: nothing in the spool can hold or forge it.
    json_write "$ACTIVE_LOCK" \
        "protocol=@int:$PROTOCOL" \
        "pid=@int:$$" \
        "boot_id=$(boot_id)" \
        "job_id=$JOB_ID" \
        "since=$(now_iso)"
}

remove_active_lock() {
    rm -f "$ACTIVE_LOCK"
}

# ── The stack ─────────────────────────────────────────────────────────────────

compose() {
    (cd "$DEPLOY_ROOT" && "${COMPOSE[@]}" "$@")
}

stop_beat() {
    # The scheduler fires every purge that came due while it was down the
    # moment it starts, and a purge unlinks files a rollback restores the rows
    # for and cannot bring back. Down from acceptance to the terminal state.
    job_note "stopping celery-beat"
    compose stop celery-beat >>"$(job_log)" 2>&1 || job_note "celery-beat did not stop cleanly; continuing"
}

start_beat() {
    job_note "starting celery-beat"
    compose up -d celery-beat >>"$(job_log)" 2>&1 || job_note "celery-beat did not start; start it by hand: ${COMPOSE[*]} up -d celery-beat"
}

drain_worker() {
    # An upload dispatched just before the lock went up may still be moving a
    # file from staging to permanent storage; the dump must not be taken under
    # it. Bounded, because a stuck task is not a reason to never update.
    local waited=0 active
    job_note "draining the worker (up to ${DRAIN_TIMEOUT}s)"
    while [ "$waited" -lt "$DRAIN_TIMEOUT" ]; do
        active="$(compose exec -T celery celery -A epicurrents inspect active -j 2>/dev/null || true)"
        if worker_idle "$active"; then
            job_note "worker idle"
            return 0
        fi
        sleep "$POLL_SECONDS"
        waited=$((waited + POLL_SECONDS))
        [ "$POLL_SECONDS" -gt 0 ] || waited=$DRAIN_TIMEOUT
    done
    job_note "worker still busy after ${DRAIN_TIMEOUT}s; continuing"
    return 0
}

worker_idle() {
    # $1 = the JSON `inspect active -j` printed. Idle when every worker's list
    # is empty, and when the worker did not answer at all (it is down, which
    # is idle enough).
    python3 -c 'import json, sys
raw = sys.argv[1].strip()
start = raw.find("{")
if start < 0:
    sys.exit(0)
try:
    data = json.loads(raw[start:])
except ValueError:
    sys.exit(0)
sys.exit(0 if not any(data.values()) else 1)' "$1"
}

# ── Asking the platform ───────────────────────────────────────────────────────
# Every question the agent has for the running platform is asked inside the
# web container, so no answer depends on where, or whether, the deployment
# publishes its port. web_status names the queries and prints a key=value line
# for each one the platform answered; one compose exec carries them all. A new
# question is a new entry in QUERIES. An answer is a single line, whitespace
# collapsed, and a query that raises is left out.
#   ready     the status code /api/v1/ready answers on the container's own
#             loopback (the probe the web healthcheck runs), or none
#   version   the version the web container is serving, read from the one
#             module that carries it; the version endpoint is authenticated

read -r -d '' STATUS_PY <<'PY' || true
import sys


def ready():
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/api/v1/ready", timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return "none"


def version():
    from epicurrents.version import __version__

    return __version__


QUERIES = {"ready": ready, "version": version}

for name in sys.argv[1:]:
    query = QUERIES.get(name)
    if query is None:
        continue
    try:
        answer = " ".join(str(query()).split())
    except Exception:
        continue
    print(f"{name}={answer}")
PY

web_status() {
    # $@ = query names from QUERIES. Prints nothing when the web container is
    # not running, and nothing when the runtime does not answer within
    # STATUS_TIMEOUT: an exec that hangs would hold the run lock, and with it
    # every later tick, for as long as it did.
    local bound=()
    if command -v timeout >/dev/null 2>&1; then
        bound=(timeout -k 5 "$STATUS_TIMEOUT")
    fi
    (cd "$DEPLOY_ROOT" && ${bound[@]+"${bound[@]}"} "${COMPOSE[@]}" exec -T web python -c "$STATUS_PY" "$@") 2>/dev/null \
        || true
}

status_value() {
    # $1 = what web_status printed, $2 = a query name. The answer, or nothing.
    printf '%s\n' "$1" | awk -v key="$2" 'index($0, key "=") == 1 { value = substr($0, length(key) + 2) } END { print value }'
}

gate() {
    # $1 = the version that must be serving, or empty to accept whatever
    # serves. 0 when the readiness probe answers 200 within HEALTH_TIMEOUT
    # and the running version is the expected one.
    local waited=0 answer code version
    job_note "waiting for the platform to become ready (up to ${HEALTH_TIMEOUT}s)"
    while true; do
        answer="$(web_status ready version)"
        code="$(clean "$(status_value "$answer" ready)")"
        if [ "$code" = 200 ]; then
            break
        fi
        if [ "$waited" -ge "$HEALTH_TIMEOUT" ]; then
            job_note "readiness probe did not answer 200 within ${HEALTH_TIMEOUT}s (last answer: ${code:-none})"
            return 1
        fi
        sleep "$POLL_SECONDS"
        waited=$((waited + POLL_SECONDS))
        [ "$POLL_SECONDS" -gt 0 ] || waited=$HEALTH_TIMEOUT
    done
    job_note "readiness probe answered 200"
    version="$(clean "$(status_value "$answer" version)")"
    JOB_RUNNING="${version:0:32}"
    if [ -z "$version" ]; then
        job_note "could not read the running version from the web container"
        return 1
    fi
    if [ -n "$1" ] && [ "$version" != "$1" ]; then
        job_note "the platform is serving version $version, expected $1"
        return 1
    fi
    job_note "the platform is serving version $version"
    return 0
}

# ── Running update.sh ─────────────────────────────────────────────────────────

FACTS=""
# Which field of the job a ::snapshot= line of the run being streamed fills:
# snapshot for an update or a backup, post_snapshot for the safety snapshot
# ahead of a rollback, nothing for a rollback. Written into the status of
# record the moment the line arrives, so a run that dies after it leaves the
# next tick a snapshot to roll back to.
SNAPSHOT_INTO=""

stream_log() {
    # Reads update.sh's output line by line into the job log (head-capped),
    # follows its :: lines, and records the facts the caller needs in $FACTS.
    # Runs in the pipe's subshell, so it writes the status itself on each step
    # and leaves the rest to the facts file.
    local line size=0 capped=false key value lines=0 name
    local -a tail=()
    while IFS= read -r line; do
        if [ "$capped" = false ]; then
            size=$((size + ${#line} + 1))
            if [ "$size" -gt "$LOG_CAP" ]; then
                capped=true
                append_log "[updater] log truncated at $LOG_CAP bytes; the rest of the output is in the journal"
            else
                append_log "$line"
            fi
        fi
        lines=$((lines + 1))
        if [ $((lines % LOG_PUBLISH_LINES)) = 0 ]; then
            publish_log
        fi
        case "$line" in
            ::*)
                key="${line#::}"
                value="${key#*=}"
                key="${key%%=*}"
                case "$key" in
                    step)
                        JOB_STEP="$(clean "$value")"
                        printf '%s=%s\n' "$key" "$JOB_STEP" >> "$FACTS"
                        if [ -n "$JOB_STATE" ]; then
                            write_status "$JOB_STATE" "$JOB_REASON"
                        fi
                        ;;
                    snapshot)
                        printf '%s=%s\n' "$key" "$value" >> "$FACTS"
                        name="${value##*/}"
                        if valid_snapshot "$name"; then
                            case "$SNAPSHOT_INTO" in
                                snapshot) JOB_SNAPSHOT="$name"; write_status "$JOB_STATE" "$JOB_REASON" ;;
                                post_snapshot) JOB_POST_SNAPSHOT="$name"; write_status "$JOB_STATE" "$JOB_REASON" ;;
                            esac
                        fi
                        ;;
                    health|failed|refused|done|installed|version|migrations|key|restored)
                        printf '%s=%s\n' "$key" "$(clean "$value")" >> "$FACTS"
                        ;;
                esac
                ;;
            *[![:space:]]*)
                tail+=("$line")
                [ "${#tail[@]}" -le "$FAILURE_LINES" ] || tail=("${tail[@]:1}")
                ;;
        esac
    done
    # The last lines, for the report of a run that fails without saying why.
    # Colour codes dropped first, so no remnant of one survives clean.
    if [ "${#tail[@]}" -gt 0 ]; then
        printf '%s\n' "${tail[@]}" | sed $'s/\x1b\\[[0-9;]*[A-Za-z]//g' > "$FACTS.tail"
    fi
    publish_log
}

record_failure() {
    # $@ = the arguments of the run that failed. Adds its paragraph to the
    # job's failure report, which the next status write carries: the run, the
    # step it reached, the message it ended on and its last lines of output.
    # A refusal is not reported here; its reason token says what it was.
    local run=update.sh section line
    [ -z "$(fact refused)" ] || return 0
    case " $* " in
        *" --rollback "*) run="update.sh --rollback" ;;
        *" --snapshot "*) run="update.sh --snapshot" ;;
    esac
    section="$run failed at step ${JOB_STEP:-unknown}"
    [ -z "$(fact failed)" ] || section="$section"$'\n'"$(fact failed)"
    if [ -s "$FACTS.tail" ]; then
        section="$section"$'\n'
        while IFS= read -r line; do
            section="$section"$'\n'"$(clean "$line")"
        done < "$FACTS.tail"
    fi
    if [ -n "$JOB_FAILURE" ]; then
        JOB_FAILURE="$JOB_FAILURE"$'\n\n'"$section"
    else
        JOB_FAILURE="$section"
    fi
    # Over the bound, the oldest lines go: the newest run is the one that says
    # how the job ended.
    if [ "${#JOB_FAILURE}" -gt "$FAILURE_CAP" ]; then
        JOB_FAILURE="${JOB_FAILURE:$(( ${#JOB_FAILURE} - FAILURE_CAP ))}"
        JOB_FAILURE="${JOB_FAILURE#*$'\n'}"
    fi
}

fact() {
    # $1 = key. The last value recorded for it, or nothing.
    sed -n "s/^$1=//p" "$FACTS" 2>/dev/null | tail -1
}

snapshot_fact() {
    # The last ::snapshot= of the run, as a name, or nothing when it is not
    # the shape update.sh writes.
    local name
    name="$(fact snapshot)"
    name="${name##*/}"
    if valid_snapshot "$name"; then
        printf '%s' "$name"
    fi
}

drop_facts() {
    # The facts of the last run, and its last lines of output, which can quote
    # row values; gone once the next run starts or the tick ends.
    [ -z "$FACTS" ] || rm -f "$FACTS" "$FACTS.tail"
    FACTS=""
}

end_tick() {
    stop_heartbeat_keeper
    drop_facts
    rm -f "$RUN_DEADLINE"
}

run_update_sh() {
    # $@ = arguments. Runs the agent's own copy against the deployment root,
    # streaming into the job log. Returns update.sh's exit status. The run is
    # bounded by RUN_TIMEOUT where the host has timeout(1), and the keeper is
    # told when it should have ended either way.
    local rc started bound=()
    drop_facts
    FACTS="$(mktemp "$STATE_DIR/work/.facts.XXXXXX")"
    append_log "[updater] $(now_iso) update.sh $*"
    if [ "$RUN_TIMEOUT" -gt 0 ]; then
        if command -v timeout >/dev/null 2>&1; then
            bound=(timeout -k "$RUN_KILL_SECONDS" "$RUN_TIMEOUT")
        fi
        printf '%s\n' "$(( $(date +%s) + RUN_TIMEOUT + RUN_KILL_SECONDS ))" > "$RUN_DEADLINE"
    fi
    started="$(date +%s)"
    set +e
    ${bound[@]+"${bound[@]}"} "$UPDATE_SH" --root "$DEPLOY_ROOT" "$@" 2>&1 | stream_log
    rc=${PIPESTATUS[0]}
    set -e
    rm -f "$RUN_DEADLINE"
    # timeout(1) answers 124 for a run it stopped and 137 for one it killed. A
    # run that ended on its own can answer either as well, so the time it took
    # is what tells them apart.
    if [ "${#bound[@]}" -gt 0 ] && { [ "$rc" = 124 ] || [ "$rc" = 137 ]; } \
        && [ "$(( $(date +%s) - started ))" -ge "$RUN_TIMEOUT" ]; then
        printf 'failed=%s\n' "the run was stopped after $RUN_TIMEOUT seconds without ending" >> "$FACTS"
        append_log "[updater] $(now_iso) update.sh was stopped after $RUN_TIMEOUT seconds"
    fi
    # The steps were followed in the pipe's subshell; the last one is what
    # the job's status keeps.
    local last
    last="$(fact step)"
    [ -z "$last" ] || JOB_STEP="$last"
    [ "$rc" = 0 ] || record_failure "$@"
    return "$rc"
}

# ── Claiming and accepting a request ──────────────────────────────────────────

refuse() {
    # $1 = reason token, $2 = message. A refused request changes nothing and
    # leaves no work copy.
    job_note "refused: $2"
    rm -rf "${STATE_DIR:?}/work/$JOB_ID"
    settle failed "refused_$1"
}

free_bytes() {
    # $1 = a path. Free bytes on its filesystem.
    df -Pk "$1" | awk 'NR==2{print $4 * 1024}'
}

device_of() {
    stat -c %d "$1" 2>/dev/null || stat -f %d "$1" 2>/dev/null || echo "$1"
}

disk_ok() {
    # $1 = bytes needed under DEPLOY_ROOT, $2 = bytes needed under STATE_DIR.
    # One filesystem holding both has to hold the sum.
    local deploy state
    deploy="$(free_bytes "$DEPLOY_ROOT")"
    state="$(free_bytes "$STATE_DIR")"
    if [ "$(device_of "$DEPLOY_ROOT")" = "$(device_of "$STATE_DIR")" ]; then
        [ "${deploy:-0}" -ge $(($1 + $2)) ]
    else
        [ "${deploy:-0}" -ge "$1" ] && [ "${state:-0}" -ge "$2" ]
    fi
}

claim_request() {
    # Takes the request out of the platform's reach before reading a byte of
    # it: once renamed, a cancel finds nothing to withdraw. 0 when claimed; 1
    # when there was nothing to claim, or the claimed file was unusable (then
    # the job has been failed).
    local err rc=0
    # The lock first: a run that dies between the claim and its first status
    # leaves the next tick a lock naming this job, which fails it as stale
    # rather than leaving a claimed request nobody owns.
    write_active_lock
    err="$(spoolfs claim "$JOB_ID" "$(job_request)" 2>&1)" || rc=$?
    case "$rc" in
        0) ;;
        4)
            log "request $JOB_ID was withdrawn before it could be claimed"
            remove_active_lock
            return 1
            ;;
        *)
            JOB_OPERATION=unknown
            refuse request "the request file is not a plain readable file: $err"
            return 1
            ;;
    esac
    local operation
    operation="$(json_get "$(job_request)" operation)"
    case "$operation" in
        "$OPERATION_UPDATE"|"$OPERATION_BACKUP"|"$OPERATION_ROLLBACK"|"$OPERATION_CONFIGURE")
            JOB_OPERATION="$operation"
            ;;
        *) JOB_OPERATION=unknown ;;
    esac
    if [ "$(json_get "$(job_request)" job_id)" != "$JOB_ID" ]; then
        refuse request "the request names a different job id"
        return 1
    fi
    # Picked up: the platform can see the request is no longer withdrawable.
    JOB_STEP=check
    write_status requested ""
    return 0
}

accept_or_refuse() {
    # Every check a request must pass before anything is touched, in the
    # order that matters: the checks every operation shares, then the
    # operation's own. The request read is the agent's own copy.
    local request protocol operation
    request="$(job_request)"
    protocol="$(json_get "$request" protocol)"
    operation="$(json_get "$request" operation)"

    if [ "$ENABLED" != 1 ]; then
        refuse disabled "the agent is installed but not enabled (ENABLED=1 in $CONFIG_DIR/config)"
        return
    fi
    if [ "$protocol" != "$PROTOCOL" ]; then
        refuse protocol "the request carries protocol '$(clean "${protocol:-none}")'; this agent speaks $PROTOCOL"
        return
    fi
    case "$operation" in
        "$OPERATION_UPDATE"|"$OPERATION_BACKUP"|"$OPERATION_ROLLBACK"|"$OPERATION_CONFIGURE") ;;
        *)
            refuse operation "operation '$(clean "${operation:-none}")' is not one this agent carries out"
            return
            ;;
    esac
    if [ -e "$DEPLOY_ROOT/.git" ] && [ "$ALLOW_CHECKOUT" != 1 ]; then
        refuse checkout "$DEPLOY_ROOT is a git checkout; remote operations are for distribution deployments (ALLOW_CHECKOUT=1 overrides)"
        return
    fi
    JOB_STEP=""
    case "$operation" in
        "$OPERATION_BACKUP") accept_backup ;;
        "$OPERATION_ROLLBACK") accept_rollback "$request" ;;
        "$OPERATION_CONFIGURE") accept_configure "$request" ;;
        *) accept_update "$request" ;;
    esac
}

accept_backup() {
    if ! disk_ok "$MIN_FREE_BYTES" 0; then
        refuse disk "$(free_bytes "$DEPLOY_ROOT") bytes free under $DEPLOY_ROOT; a snapshot needs at least $MIN_FREE_BYTES"
        return
    fi
    JOB_INSTALLED_BEFORE="$(installed_tree_version)"
    write_status accepted ""
    run_backup
}

accept_rollback() {
    # $1 = the request copy. The snapshot is named by a shape this agent
    # checks and must exist as a restorable directory; whether the database
    # is restored with the code is the request's choice, restore by default.
    local request="$1" snapshot restore_db
    snapshot="$(json_get "$request" args snapshot)"
    restore_db="$(json_get "$request" args restore_database)"
    if ! valid_snapshot "$snapshot"; then
        refuse snapshot "the request names no snapshot"
        return
    fi
    if [ ! -f "$DEPLOY_ROOT/backups/$snapshot/db.sql.gz" ] || [ ! -f "$DEPLOY_ROOT/backups/$snapshot/.env" ]; then
        refuse snapshot "no complete snapshot named $snapshot under $DEPLOY_ROOT/backups"
        return
    fi
    if [ "$restore_db" = false ] && [ ! -f "$DEPLOY_ROOT/backups/$snapshot/code.tar.gz" ]; then
        refuse snapshot "snapshot $snapshot holds no code archive, so there is nothing to restore while keeping the database"
        return
    fi
    if [ "$restore_db" = false ] && ! updater_supports_code_only; then
        refuse code_only "the agent's update.sh (version $(updater_script_version)) cannot keep the database on a rollback; apply a release carrying update.sh $UPDATER_SCRIPT_CODE_ONLY or newer first"
        return
    fi
    if ! disk_ok "$MIN_FREE_BYTES" 0; then
        refuse disk "$(free_bytes "$DEPLOY_ROOT") bytes free under $DEPLOY_ROOT; a rollback needs at least $MIN_FREE_BYTES for its safety snapshot"
        return
    fi
    JOB_SNAPSHOT="$snapshot"
    JOB_INSTALLED_BEFORE="$(installed_tree_version)"
    write_status accepted ""
    run_standalone_rollback "$restore_db"
}

installed_tree_version() {
    local version
    version="$(sed -n '/^__version__ = "/{s/^__version__ = "\([^"]*\)".*/\1/p;q;}' "$DEPLOY_ROOT/epicurrents/version.py" 2>/dev/null || true)"
    clean "${version:0:32}"
}

is_version() {
    [[ "$1" =~ ^[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}$ ]]
}

version_gt() {
    # $1 > $2, both plain MAJOR.MINOR.PATCH, as in update.sh.
    local a b i
    IFS=. read -r -a a <<< "$1"
    IFS=. read -r -a b <<< "$2"
    for i in 0 1 2; do
        if [ "${a[i]}" -gt "${b[i]}" ]; then return 0; fi
        if [ "${a[i]}" -lt "${b[i]}" ]; then return 1; fi
    done
    return 1
}

raise_version_floor() {
    # Records the installed version when it is the highest seen. Called at the
    # start of a tick, before any request or marker is read, and only while no
    # job is in flight: a release in its verification window, or one that
    # failed and is being rolled back, was never confirmed, and recording it
    # would refuse the lower-numbered release that replaces it. An update.sh
    # from a shell is waited out for the same reason. A floor that does not
    # read as a version is left for a person to look at.
    local installed floor tmp
    if in_flight_elsewhere "" || update_sh_running; then
        return 0
    fi
    installed="$(installed_tree_version)"
    is_version "$installed" || return 0
    if [ -f "$VERSION_FLOOR" ]; then
        floor="$(cat "$VERSION_FLOOR" 2>/dev/null || true)"
        if ! is_version "$floor" || ! version_gt "$installed" "$floor"; then
            return 0
        fi
    fi
    if tmp="$(mktemp "$STATE_DIR/.version-floor.XXXXXX")" \
        && printf '%s\n' "$installed" > "$tmp" && mv -f "$tmp" "$VERSION_FLOOR"; then
        log "version $installed is the lowest an update from the platform may install from now on"
    else
        [ -z "$tmp" ] || rm -f "$tmp"
        log "the version floor could not be written to $VERSION_FLOOR; trying again on the next tick"
    fi
    return 0
}

below_version_floor() {
    # $1 = the package's version. 0, with the reason printed, when it is below
    # the floor or the floor cannot be read; 1 when it may be installed.
    local floor
    [ -f "$VERSION_FLOOR" ] || return 1
    floor="$(cat "$VERSION_FLOOR" 2>/dev/null || true)"
    if ! is_version "$floor"; then
        printf '%s holds no version, so the package cannot be compared with the releases that ran here' "$VERSION_FLOOR"
        return 0
    fi
    if is_version "$1" && ! version_gt "$floor" "$1"; then
        return 1
    fi
    printf 'the package is version %s and this deployment has run %s; after a rollback the platform may install only that release or a later one. To allow an older one, delete %s as root, or apply it from a shell with update.sh' \
        "$(clean "$1")" "$floor" "$VERSION_FLOOR"
}

accept_update() {
    # $1 = the request copy.
    local request="$1" sha work copy have size rc token key err
    sha="$(json_get "$request" args package_sha256)"
    JOB_WINDOW="$(json_get "$request" args verify_window_minutes)"
    if ! [[ "$sha" =~ ^[0-9a-f]{64}$ ]]; then
        refuse hash "the request names no package hash"
        return
    fi
    rc=0
    size="$(spoolfs package-size "$sha" 2>"$STATE_DIR/work/.spoolfs.err")" || rc=$?
    err="$(cat "$STATE_DIR/work/.spoolfs.err" 2>/dev/null || true)"
    rm -f "$STATE_DIR/work/.spoolfs.err"
    case "$rc" in
        0) ;;
        4) refuse hash "no uploaded package has hash $sha"; return ;;
        *) refuse hash "the package with hash $sha cannot be read safely: $err"; return ;;
    esac
    # Twice the package plus the reserve under the deployment (update.sh
    # extracts beside its snapshots, and checks the unpacked size itself),
    # and the copy under the state directory.
    if ! disk_ok $((size * 2 + MIN_FREE_BYTES)) "$size"; then
        refuse disk "$(free_bytes "$DEPLOY_ROOT") bytes free under $DEPLOY_ROOT and $(free_bytes "$STATE_DIR") under $STATE_DIR; an update of a $size-byte package needs twice the package plus $MIN_FREE_BYTES, and the package once more for the agent's copy"
        return
    fi

    # Out of the uid-1000 tree before anything reads it as a package: the
    # copy is what gets verified, and the copy is what gets applied.
    work="$STATE_DIR/work/$JOB_ID"
    rm -rf "$work"
    mkdir -p "$work"
    copy="$work/package.tar.gz"
    if ! err="$(spoolfs fetch-package "$sha" "$work" "$size" 2>&1)"; then
        refuse hash "the package with hash $sha could not be copied safely: $err"
        return
    fi
    have="$(sha256_of "$copy")"
    if [ "$have" != "$sha" ]; then
        refuse hash "the package's sha256 is $have, the request names $sha"
        return
    fi

    job_note "checking the package ($sha)"
    set_key_args
    run_update_sh --check-archive "$copy" --require-signature "${KEY_ARGS[@]}" --require-newer && rc=0 || rc=$?
    if [ "$rc" -ne 0 ]; then
        token="$(fact refused)"
        [[ "$token" =~ ^[a-z_]{1,32}$ ]] || token=check
        refuse "$token" "update.sh refused the package: $(fact failed)"
        return
    fi
    JOB_INSTALLED_BEFORE="$(fact installed)"
    JOB_TARGET="$(fact version)"
    if err="$(below_version_floor "$JOB_TARGET")"; then
        refuse version_not_newer "$err"
        return
    fi
    JOB_STEP=""
    # The package verified. A signature by the successor key is what settles
    # a rotation: from here on that key is the current one. And a manifest
    # may announce the next successor, which the signature just vouched for.
    key="$(fact key)"
    if [ -n "$key" ] && [ "$key" = "$RELEASE_KEY_NEXT" ] && [ -f "$RELEASE_KEY_NEXT" ]; then
        mv -f "$RELEASE_KEY_NEXT" "$RELEASE_KEY"
        job_note "release key rotated: the package is signed with the successor key (id $(key_id_of "$RELEASE_KEY")), which is now the current key"
    fi
    install_successor_key "$copy.manifest.json"
    write_status accepted ""
    run_update
}

install_successor_key() {
    # $1 = the verified manifest copy. The successor's PEM travels inside the
    # signed manifest, so its bytes are as trusted as the package. Installed
    # beside the current key, root-owned; the current key stays in force
    # until a package signed with the successor verifies.
    local manifest="$1" pem id have tmp
    pem="$(json_get "$manifest" successor_key)"
    [ -n "$pem" ] || return 0
    id="$(json_get "$manifest" successor_key_id)"
    case "$pem" in
        *"BEGIN PUBLIC KEY"*) ;;
        *)
            job_note "the manifest announces a successor key that is not a PEM public key; ignored"
            return 0
            ;;
    esac
    if [ "$(cat "$RELEASE_KEY" 2>/dev/null)" = "$pem" ]; then
        return 0
    fi
    if [ -f "$RELEASE_KEY_NEXT" ] && [ "$(cat "$RELEASE_KEY_NEXT")" = "$pem" ]; then
        return 0
    fi
    tmp="$(mktemp "$CONFIG_DIR/.release.pub.XXXXXX")"
    printf '%s\n' "$pem" > "$tmp"
    chmod 0600 "$tmp"
    have="$(key_id_of "$tmp")"
    if [ -n "$have" ] && [ -n "$id" ] && [ "$have" != "$id" ]; then
        rm -f "$tmp"
        job_note "the manifest's successor key has id $have but claims $(clean "$id"); not installed"
        return 0
    fi
    mv -f "$tmp" "$RELEASE_KEY_NEXT"
    job_note "successor release key installed (id ${have:-${id:-unknown}}); the next package may be signed with it"
    return 0
}

# ── The update ────────────────────────────────────────────────────────────────

window_minutes() {
    local minutes="$JOB_WINDOW"
    [[ "$minutes" =~ ^[0-9]{1,5}$ ]] || minutes="$VERIFY_WINDOW_MINUTES"
    [[ "$minutes" =~ ^[0-9]{1,5}$ ]] || minutes=30
    if [ "$minutes" -lt 5 ]; then minutes=5; fi
    if [ "$minutes" -gt 1440 ]; then minutes=1440; fi
    printf '%s' "$minutes"
}

run_update() {
    local copy="$STATE_DIR/work/$JOB_ID/package.tar.gz" rc
    write_active_lock
    if ! write_flag updating "The platform is being updated." ""; then
        job_note "the maintenance flag could not be raised, so the platform would keep accepting writes; nothing was changed"
        settle_failed spool_unwritable
        return
    fi
    stop_beat
    drain_worker
    JOB_STARTED_AT="$(now_iso)"
    write_status running ""
    set_key_args
    SNAPSHOT_INTO=snapshot
    run_update_sh --archive "$copy" --require-signature "${KEY_ARGS[@]}" --require-newer \
        --skip-beat --keep-lock --yes && rc=0 || rc=$?
    SNAPSHOT_INTO=""
    JOB_SNAPSHOT="$(snapshot_fact)"
    JOB_MIGRATIONS="$(fact migrations)"
    if [ "$rc" -ne 0 ]; then
        if [ -n "$JOB_SNAPSHOT" ]; then
            job_note "update.sh failed (exit $rc) after the snapshot; rolling back"
            rollback update_failed false
        else
            job_note "update.sh failed (exit $rc) before the snapshot completed; nothing to roll back"
            settle_failed update_failed_before_snapshot
        fi
        return
    fi
    if ! gate "$JOB_TARGET"; then
        job_note "the update applied but the platform did not pass the gate; rolling back"
        rollback health_failed false
        return
    fi
    refresh_update_sh "$copy"
    adopt_keys_once
    refresh_agent "$copy"
    JOB_DEADLINE="$(deadline_iso "$(window_minutes)")"
    write_flag verifying "The platform was updated and is waiting for a superuser to confirm it." "$JOB_DEADLINE" \
        || job_note "the maintenance flag could not be moved to verifying"
    JOB_STEP=""
    job_note "awaiting verification until $JOB_DEADLINE"
    # The window on record before the lock goes, as in settle.
    write_status awaiting_verification "" || return 1
    remove_active_lock
}

settle_failed() {
    # $1 = reason. The stack is where update.sh left it: running the old
    # release, since nothing past the snapshot happened.
    remove_flag
    start_beat
    rm -rf "${STATE_DIR:?}/work/$JOB_ID"
    settle failed "$1"
}

package_top() {
    # $1 = the verified package copy. Its wrapper directory, or nothing.
    # `|| true` inside the substitution: a package that is not a tarball is a
    # refusal update.sh already made, and here it must not end the run.
    (tar -tzf "$1" 2>/dev/null || true) | awk -F/ 'NR==1{sub(/^\.\//, ""); top=$1} END{print top}'
}

refresh_update_sh() {
    # $1 = the verified package copy. The agent's update.sh is replaced with
    # the one the package ships, so the next package finds the script it was
    # built for; the package was verified, which is the trust the copy needs.
    local top tmp
    top="$(package_top "$1")"
    if [ -z "$top" ]; then
        job_note "the package cannot be listed for an update.sh; the agent keeps its copy"
        return 0
    fi
    tmp="$(mktemp "$LIB_DIR/.update.sh.XXXXXX")"
    if tar -xzOf "$1" "$top/update.sh" > "$tmp" 2>/dev/null && [ -s "$tmp" ] && bash -n "$tmp" 2>/dev/null; then
        chmod 0755 "$tmp"
        mv -f "$tmp" "$UPDATE_SH"
        job_note "update.sh refreshed from the package"
    else
        rm -f "$tmp"
        job_note "the package carries no usable update.sh; the agent keeps its copy"
    fi
    return 0
}

refresh_agent() {
    # $1 = the verified package copy. Opt-in (SELF_UPDATE=1): the agent
    # replaces itself with the copy the package ships when that one is newer
    # and parses. A rename onto a new inode, never a write into this file,
    # since bash reads a script as it runs it; the copy being replaced is
    # kept beside it for an operator who needs to go back. The new agent runs
    # from the next tick.
    [ "$SELF_UPDATE" = 1 ] || return 0
    local top tmp version readme
    top="$(package_top "$1")"
    [ -n "$top" ] || return 0
    tmp="$(mktemp "$LIB_DIR/.epicurrents-updater.sh.XXXXXX")"
    if ! tar -xzOf "$1" "$top/updater/epicurrents-updater.sh" > "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        job_note "the package carries no agent; this one stays"
        return 0
    fi
    if ! bash -n "$tmp" 2>/dev/null; then
        rm -f "$tmp"
        job_note "the package's agent does not parse; this one stays"
        return 0
    fi
    version="$(sed -n '/^AGENT_VERSION=/{s/^AGENT_VERSION=\([0-9]*\)$/\1/p;q;}' "$tmp")"
    if ! [[ "$version" =~ ^[0-9]+$ ]] || [ "$version" -le "$AGENT_VERSION" ]; then
        rm -f "$tmp"
        job_note "the package's agent is version ${version:-unknown}, this is $AGENT_VERSION; this one stays"
        return 0
    fi
    cp -p "$AGENT_SELF" "$AGENT_SELF.previous" 2>/dev/null || true
    chmod 0755 "$tmp"
    mv -f "$tmp" "$AGENT_SELF"
    readme="$(mktemp "$LIB_DIR/.README.md.XXXXXX")"
    if tar -xzOf "$1" "$top/updater/README.md" > "$readme" 2>/dev/null && [ -s "$readme" ]; then
        chmod 0644 "$readme"
        mv -f "$readme" "$LIB_DIR/README.md"
    else
        rm -f "$readme"
    fi
    job_note "agent updated to version $version from the package; it runs from the next tick (the previous copy is $AGENT_SELF.previous)"
    return 0
}

# ── A configuration change ────────────────────────────────────────────────────
# Values in .env, changed on request. The request names the settings and the
# digest of a file beside it in the spool that carries the values; the agent
# copies that file out, and from then on works from the copy. Every setting
# must be on the agent's own list and outside CONFIG_REFUSED, every value
# must fit its kind, and no setting may stand in .env twice. Then a snapshot,
# the rewrite, the application containers recreated without a rebuild, the
# gate, and a verification window as an update has. Its rollback restores
# .env from the snapshot and nothing else, so the window runs without a flag:
# nothing written during it is at risk.

KEEP_CONFIGURE_SNAPSHOTS=2
CONFIGURE_SERVICES=(web celery celery-beat)

accept_configure() {
    # $1 = the request copy.
    local request="$1" sha have err rc answer token
    sha="$(json_get "$request" args delta_sha256)"
    JOB_WINDOW="$(json_get "$request" args verify_window_minutes)"
    if ! [[ "$sha" =~ ^[0-9a-f]{64}$ ]]; then
        refuse hash "the request names no digest for its configuration file"
        return
    fi
    if [ -z "$(configurable_keys_version)" ]; then
        refuse key "this agent holds no list of configurable settings; it arrives with a release that ships one, or by re-running install-updater.sh from such a package"
        return
    fi
    if [ "$(updater_script_version)" -lt "$UPDATER_SCRIPT_CONFIG_ONLY" ]; then
        refuse config_only "the agent's update.sh (version $(updater_script_version)) cannot restore .env alone, so a change could not be taken back; apply a release carrying update.sh $UPDATER_SCRIPT_CONFIG_ONLY or newer first"
        return
    fi
    rm -f "$(job_delta)"
    rc=0
    err="$(spoolfs fetch-delta "$JOB_ID" "$(job_delta)" 2>&1)" || rc=$?
    case "$rc" in
        0) ;;
        4) refuse hash "the request's configuration file is not in the spool"; return ;;
        *) refuse hash "the request's configuration file cannot be read safely: $err"; return ;;
    esac
    have="$(sha256_of "$(job_delta)")"
    if [ "$have" != "$sha" ]; then
        refuse hash "the configuration file's sha256 is $have, the request names $sha"
        return
    fi
    rc=0
    answer="$(configure_py check "$CONFIGURABLE_KEYS" "$(job_delta)" "$DEPLOY_ROOT" "$CONFIG_REFUSED" "$request" 2>/dev/null)" || rc=$?
    if [ "$rc" -ne 0 ]; then
        token="${answer%%$'\t'*}"
        case "$token" in
            key|value|env|request) ;;
            *) token=check ;;
        esac
        refuse "$token" "${answer#*$'\t'}"
        return
    fi
    if ! disk_ok "$MIN_FREE_BYTES" 0; then
        refuse disk "$(free_bytes "$DEPLOY_ROOT") bytes free under $DEPLOY_ROOT; a configuration change needs at least $MIN_FREE_BYTES for its snapshot"
        return
    fi
    job_note "the request is in order: $answer"
    JOB_INSTALLED_BEFORE="$(installed_tree_version)"
    write_status accepted ""
    run_configure
}

service_ids() {
    # service=container-id for each application service, as the runtime names
    # the container now; an empty id for one that does not exist.
    local service id
    for service in "${CONFIGURE_SERVICES[@]}"; do
        id="$(compose ps -q "$service" 2>/dev/null | awk 'NR == 1 { id = $1 } END { print id }' || true)"
        printf '%s=%s\n' "$service" "$(clean "$id")"
    done
}

recreated() {
    # $1 = what service_ids printed before the recreate. 0 when every service
    # now runs in a container it did not run in then: a container that
    # survived the recreate still holds the values it was created with, and
    # would pass the gate on the old configuration.
    local before="$1" now service was is
    now="$(service_ids)"
    for service in "${CONFIGURE_SERVICES[@]}"; do
        was="$(status_value "$before" "$service")"
        is="$(status_value "$now" "$service")"
        if [ -z "$is" ]; then
            job_note "$service has no container after the recreate"
            return 1
        fi
        if [ "$is" = "$was" ]; then
            job_note "$service still runs in the container it had before the recreate"
            return 1
        fi
    done
    return 0
}

settle_configure_failed() {
    # $1 = reason. Nothing was changed: .env is as it was and no container
    # was touched.
    remove_flag
    JOB_STEP=""
    settle failed "$1"
}

run_configure() {
    local rc before line answer
    write_active_lock
    if ! write_flag updating "The platform's configuration is being changed." ""; then
        job_note "the maintenance flag could not be raised; nothing was changed"
        settle_configure_failed spool_unwritable
        return
    fi
    JOB_STARTED_AT="$(now_iso)"
    write_status running ""
    SNAPSHOT_INTO=snapshot
    run_update_sh --snapshot pre-configure --keep-lock && rc=0 || rc=$?
    SNAPSHOT_INTO=""
    JOB_SNAPSHOT="$(snapshot_fact)"
    if [ "$rc" -ne 0 ] || [ -z "$JOB_SNAPSHOT" ] || [ ! -f "$DEPLOY_ROOT/backups/$JOB_SNAPSHOT/.env" ]; then
        job_note "the snapshot failed (exit $rc); nothing was changed"
        JOB_SNAPSHOT=""
        settle_configure_failed snapshot_failed
        return
    fi
    prune_labelled_snapshots pre-configure "$KEEP_CONFIGURE_SNAPSHOTS"
    before="$(service_ids)"
    JOB_STEP=configure
    write_status running ""
    rc=0
    answer="$(configure_py apply "$(job_delta)" "$DEPLOY_ROOT" 2>/dev/null)" || rc=$?
    if [ "$rc" -ne 0 ]; then
        job_note ".env could not be rewritten (${answer#*$'\t'}); nothing was changed"
        settle_configure_failed apply_failed
        return
    fi
    while IFS= read -r line; do
        [ -z "$line" ] || job_note ".env: $line"
    done <<< "$answer"
    JOB_STEP=recreate
    write_status running ""
    job_note "recreating ${CONFIGURE_SERVICES[*]}"
    if ! compose up -d --no-build --force-recreate "${CONFIGURE_SERVICES[@]}" >>"$(job_log)" 2>&1; then
        job_note "the containers could not be recreated; restoring the previous .env"
        rollback_configure recreate_failed
        return
    fi
    JOB_STEP=health
    write_status running ""
    if ! gate "$JOB_INSTALLED_BEFORE" || ! recreated "$before"; then
        job_note "the change was written but the platform did not pass the gate; restoring the previous .env"
        rollback_configure health_failed
        return
    fi
    JOB_DEADLINE="$(deadline_iso "$(window_minutes)")"
    remove_flag
    JOB_STEP=""
    job_note "awaiting verification until $JOB_DEADLINE; the platform stays open meanwhile"
    write_status awaiting_verification "" || return 1
    remove_active_lock
}

handle_awaiting_configure() {
    # As for an update: the markers count only while the agent is enabled,
    # the deadline regardless.
    if [ "$ENABLED" = 1 ] && marker_present verify; then
        job_note "confirmed from the platform"
        JOB_STEP=""
        finish succeeded ""
    elif [ "$ENABLED" = 1 ] && marker_present rollback; then
        job_note "rollback requested from the platform"
        rollback_configure requested
    elif [ -n "$JOB_DEADLINE" ] && is_past "$JOB_DEADLINE"; then
        job_note "the verification window closed at $JOB_DEADLINE without a confirmation"
        rollback_configure deadline
    fi
}

rollback_configure() {
    # $1 = reason. .env back from the pre-configure snapshot and the
    # containers recreated, by update.sh; the database and the code are never
    # part of it, so there is no safety snapshot to take and no worker to
    # drain.
    local reason="$1" rc
    write_active_lock
    JOB_STEP=""
    # On record before the flag goes up and the marker is consumed, as in
    # rollback.
    write_status rolling_back "$reason" || return 1
    write_flag rolling_back "The platform's configuration is being restored." "" \
        || job_note "the maintenance flag could not be raised; restoring regardless"
    remove_marker rollback
    if [ -z "$JOB_SNAPSHOT" ] || [ ! -f "$DEPLOY_ROOT/backups/$JOB_SNAPSHOT/.env" ]; then
        job_note "no pre-configure snapshot to restore .env from ('${JOB_SNAPSHOT:-none}'); the rollback needs a shell"
        settle_rollback_failed
        return
    fi
    job_note "restoring .env from $JOB_SNAPSHOT"
    run_update_sh --rollback --config-only --snapshot "$JOB_SNAPSHOT" --yes --keep-lock && rc=0 || rc=$?
    if [ "$rc" -ne 0 ]; then
        job_note "update.sh --rollback --config-only failed (exit $rc); the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    if ! gate "$JOB_INSTALLED_BEFORE"; then
        job_note ".env was restored but the platform did not pass the gate; the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    remove_flag
    JOB_STEP=""
    settle rolled_back "$reason"
}

# ── A snapshot on request ─────────────────────────────────────────────────────

run_backup() {
    # code + database + .env under backups/backup-<stamp>, without a flag or
    # a stop: the dump is one transaction and the platform keeps serving.
    local rc
    JOB_STARTED_AT="$(now_iso)"
    write_status running ""
    SNAPSHOT_INTO=snapshot
    run_update_sh --snapshot backup && rc=0 || rc=$?
    SNAPSHOT_INTO=""
    JOB_SNAPSHOT="$(snapshot_fact)"
    JOB_STEP=""
    if [ "$rc" -ne 0 ] || [ -z "$JOB_SNAPSHOT" ]; then
        job_note "update.sh --snapshot failed (exit $rc)"
        settle failed snapshot_failed
        return
    fi
    prune_labelled_snapshots backup "$KEEP_BACKUP_SNAPSHOTS"
    settle succeeded ""
}

# ── A rollback on request ─────────────────────────────────────────────────────

take_safety_snapshot() {
    # $1 = label. 0 with JOB_POST_SNAPSHOT set when one exists or was taken.
    if [ -n "$JOB_POST_SNAPSHOT" ] && [ -d "$DEPLOY_ROOT/backups/$JOB_POST_SNAPSHOT" ]; then
        job_note "keeping the safety snapshot already taken: $JOB_POST_SNAPSHOT"
        return 0
    fi
    job_note "taking a $1 snapshot"
    SNAPSHOT_INTO=post_snapshot
    if run_update_sh --snapshot "$1" --keep-lock; then
        SNAPSHOT_INTO=""
        JOB_POST_SNAPSHOT="$(snapshot_fact)"
        if [ -n "$JOB_POST_SNAPSHOT" ]; then
            job_note "$1 snapshot: $JOB_POST_SNAPSHOT"
            return 0
        fi
    fi
    SNAPSHOT_INTO=""
    return 1
}

run_standalone_rollback() {
    # $1 = whether to restore the database ("false" keeps it). A safety
    # snapshot first, so what the live database holds now is recoverable
    # from somewhere; then update.sh restores the named snapshot; then the
    # gate against whatever version the restored tree carries.
    local restore_db="$1" rc restored
    write_active_lock
    write_flag rolling_back "The platform is being rolled back to an earlier snapshot." "" \
        || job_note "the maintenance flag could not be raised; rolling back regardless"
    stop_beat
    drain_worker
    JOB_STARTED_AT="${JOB_STARTED_AT:-$(now_iso)}"
    write_status running ""
    if ! take_safety_snapshot pre-rollback; then
        job_note "the safety snapshot failed; nothing was changed"
        settle_failed snapshot_failed
        return
    fi
    if [ "$restore_db" = false ]; then
        job_note "restoring the code of $JOB_SNAPSHOT; the database is kept"
        run_update_sh --rollback --snapshot "$JOB_SNAPSHOT" --code-only --yes --skip-beat --keep-lock && rc=0 || rc=$?
        if [ "$rc" -ne 0 ] && [ "$(fact refused)" = code_only ]; then
            job_note "update.sh declined to keep the database: $(fact failed)"
            settle_failed refused_code_only
            return
        fi
    else
        job_note "restoring $JOB_SNAPSHOT"
        run_update_sh --rollback --snapshot "$JOB_SNAPSHOT" --yes --skip-beat --keep-lock && rc=0 || rc=$?
    fi
    if [ "$rc" -ne 0 ]; then
        job_note "update.sh --rollback failed (exit $rc); the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    restored="$(fact restored)"
    if ! gate "$restored"; then
        job_note "the rollback applied but the platform did not pass the gate; the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    prune_labelled_snapshots pre-rollback "$KEEP_POST_SNAPSHOTS" "$KEEP_ROLLBACK_DAYS"
    remove_flag
    start_beat
    JOB_STEP=""
    settle succeeded ""
}

# ── The verification window ───────────────────────────────────────────────────

handle_awaiting() {
    # The markers count only while the agent is enabled; the deadline counts
    # regardless, since a disabled agent must not leave the platform in its
    # verification window for ever.
    if [ "$ENABLED" = 1 ] && marker_present verify; then
        job_note "confirmed from the platform"
        settle_succeeded
    elif [ "$ENABLED" = 1 ] && marker_present rollback; then
        job_note "rollback requested from the platform"
        rollback requested true
    elif [ -n "$JOB_DEADLINE" ] && is_past "$JOB_DEADLINE"; then
        job_note "the verification window closed at $JOB_DEADLINE without a confirmation"
        rollback deadline true
    fi
}

settle_succeeded() {
    remove_flag
    start_beat
    rm -rf "${STATE_DIR:?}/work/$JOB_ID"
    JOB_STEP=""
    finish succeeded ""
}

newest_settled() {
    # $1 = job id. 0 when no update, rollback or configuration change settled
    # after it: a late rollback of an older update would restore a tree, or a
    # .env, that a newer job has already replaced.
    python3 - "$STATE_JOBS" "$1" <<'PY'
import json, os, sys
root, mine = sys.argv[1:3]
newest, newest_id = "", None
for name in os.listdir(root):
    if not name.endswith(".status.json"):
        continue
    try:
        with open(os.path.join(root, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        continue
    operation, state = data.get("operation"), data.get("state")
    if operation in ("platform.update", "platform.rollback"):
        if state not in ("succeeded", "rolled_back"):
            continue
    elif operation != "platform.configure" or state != "succeeded":
        # A configuration change that was confirmed counts: the snapshot of an
        # earlier update holds the .env from before it.
        continue
    finished = data.get("finished_at") or ""
    if finished > newest:
        newest, newest_id = finished, data.get("job_id")
sys.exit(0 if newest_id == mine else 1)
PY
}

handle_succeeded() {
    # A rollback may still be asked for after confirmation, while the
    # pre-update snapshot exists, nothing else is in flight, and no update or
    # rollback has settled since.
    [ "$ENABLED" = 1 ] || return 0
    marker_present rollback || return 0
    if in_flight_elsewhere "$JOB_ID"; then
        decline_marker rollback "late rollback refused: another job is in flight"
    elif ! newest_settled "$JOB_ID"; then
        decline_marker rollback "late rollback refused: a later update, rollback or configuration change has settled since this job"
    elif [ -n "$JOB_SNAPSHOT" ] && [ -d "$DEPLOY_ROOT/backups/$JOB_SNAPSHOT" ]; then
        job_note "late rollback requested from the platform"
        rollback late true
    else
        decline_marker rollback "rollback requested, but the snapshot '${JOB_SNAPSHOT:-none}' no longer exists; nothing to roll back to"
    fi
}

# ── Rollback ──────────────────────────────────────────────────────────────────

rollback() {
    # $1 = reason, $2 = whether the platform served during a window (true when
    # the job reached awaiting_verification). The post-update snapshot is
    # what keeps that window's data recoverable, so when there was a window
    # its failure is a failed rollback; when there was none there is nothing
    # to preserve and the rollback goes ahead without it.
    local reason="$1" had_window="$2" rc
    write_active_lock
    JOB_STEP=""
    # On record before the flag goes up and the marker is consumed. The marker
    # is the request: a run that dies here with the marker gone and the job
    # still confirmed has a flag nothing will lift and a rollback nobody will
    # make. With the status down first, a death at any later line leaves a
    # lock beside a job that is rolling back, which the next tick retries.
    write_status rolling_back "$reason" || return 1
    write_flag rolling_back "The platform is being rolled back to the previous release." "" \
        || job_note "the maintenance flag could not be raised; rolling back regardless"
    remove_marker rollback
    if [ -z "$JOB_SNAPSHOT" ] || [ ! -d "$DEPLOY_ROOT/backups/$JOB_SNAPSHOT" ]; then
        job_note "no pre-update snapshot to restore ('${JOB_SNAPSHOT:-none}'); the rollback needs a shell"
        settle_rollback_failed
        return
    fi
    stop_beat
    drain_worker
    if ! take_safety_snapshot post-update; then
        if [ "$had_window" = true ]; then
            job_note "the post-update snapshot failed; refusing to roll back over data written since the update"
            settle_rollback_failed
            return
        fi
        job_note "the post-update snapshot failed; nothing was served since the snapshot, so the rollback goes ahead"
    fi
    job_note "restoring $JOB_SNAPSHOT"
    if [ "$JOB_MIGRATIONS" = none ] && updater_supports_code_only; then
        # The release applied no migration, so the database still fits the
        # code being restored: keep it, and with it everything written since
        # the update. update.sh checks the same fact against the database
        # and may decline, in which case the database is restored after all.
        job_note "the update applied no migration; restoring the code and keeping the database"
        run_update_sh --rollback --snapshot "$JOB_SNAPSHOT" --code-only --yes --skip-beat --keep-lock && rc=0 || rc=$?
        if [ "$rc" -ne 0 ] && [ "$(fact refused)" = code_only ]; then
            if [ "$reason" = late ]; then
                decline_late_rollback "$(fact failed)"
                return
            fi
            job_note "update.sh declined to keep the database ($(fact failed)); restoring it too"
            run_update_sh --rollback --snapshot "$JOB_SNAPSHOT" --yes --skip-beat --keep-lock && rc=0 || rc=$?
        fi
    elif [ "$JOB_MIGRATIONS" = none ] && [ "$reason" = late ]; then
        decline_late_rollback "the agent's update.sh cannot keep it"
        return
    else
        run_update_sh --rollback --snapshot "$JOB_SNAPSHOT" --yes --skip-beat --keep-lock && rc=0 || rc=$?
    fi
    if [ "$rc" -ne 0 ]; then
        job_note "update.sh --rollback failed (exit $rc); the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    if ! gate "$JOB_INSTALLED_BEFORE"; then
        job_note "the rollback applied but the platform did not pass the gate; the deployment needs a shell"
        settle_rollback_failed
        return
    fi
    prune_labelled_snapshots post-update "$KEEP_POST_SNAPSHOTS" "$KEEP_ROLLBACK_DAYS"
    remove_flag
    start_beat
    rm -rf "${STATE_DIR:?}/work/$JOB_ID"
    JOB_STEP=""
    settle rolled_back "$reason"
}

decline_late_rollback() {
    # $1 = why the database cannot be kept. The platform took this request
    # from one superuser because it would keep the database; restoring one
    # takes two, so the update stands and the restore is asked for by name.
    job_note "the database cannot be kept ($1); nothing was changed. Request a roll-back to $JOB_SNAPSHOT to restore it"
    remove_flag
    start_beat
    JOB_STEP=""
    settle succeeded refused_code_only
}

# Snapshots update.sh names for their purpose are never pruned by update.sh
# itself, so the ones this agent takes would accumulate a database dump each.
# Of the post-update and pre-rollback ones the newest two are kept: the one
# just taken, and the one before it in case the rollback was of a rollback.
# Of the backups a superuser asked for, the newest three.
KEEP_POST_SNAPSHOTS=2
KEEP_BACKUP_SNAPSHOTS=3
# Both hold the audit trail that a restore replaced, so a few rollbacks in a
# row must not rotate it out: any younger than this is kept as well. The age
# limit of update.sh applies on top, whatever the label.
KEEP_ROLLBACK_DAYS=14

prune_labelled_snapshots() {
    # $1 = label, $2 = how many to keep, $3 = keep any younger than this many
    # days as well. The names carry a UTC stamp, so the glob's order is
    # chronological. Housekeeping after the operation: a failure here is noted
    # and never ends the run, which still has a flag to lift and a job to settle.
    local label="$1" keep="$2" days="${3:-0}" dirs i cutoff
    cutoff="$(python3 -c 'import datetime, sys
now = datetime.datetime.now(datetime.timezone.utc)
print((now - datetime.timedelta(days=int(sys.argv[1]))).strftime("%Y%m%d-%H%M%S"))' "$days")" || {
        job_note "could not work out which $label snapshots are old; none was pruned"
        return 0
    }
    dirs=("$DEPLOY_ROOT"/backups/"$label"-*)
    [ -d "${dirs[0]}" ] || return 0
    for ((i = 0; i < ${#dirs[@]} - keep; i++)); do
        valid_snapshot "$(basename "${dirs[i]}")" || continue
        [ ! -L "${dirs[i]}" ] || continue
        [[ "$days" -eq 0 || "${dirs[i]: -15}" < "$cutoff" ]] || continue
        job_note "pruning old $label snapshot $(basename "${dirs[i]}")"
        rm -rf "${dirs[i]}" || job_note "could not remove $(basename "${dirs[i]}")"
    done
    return 0
}

settle_rollback_failed() {
    # The flag stays: the platform is not serving reliably, and the message
    # is what tells anyone who reaches it why. The active lock goes, since
    # nothing is running any more.
    JOB_STEP=""
    settle rollback_failed "$JOB_REASON"
}

# ── A previous tick that died mid-way ─────────────────────────────────────────

handle_stale_lock() {
    [ -f "$ACTIVE_LOCK" ] || return 0
    local pid boot job
    pid="$(json_get "$ACTIVE_LOCK" pid)"
    boot="$(json_get "$ACTIVE_LOCK" boot_id)"
    job="$(json_get "$ACTIVE_LOCK" job_id)"
    if [ "$boot" = "$(boot_id)" ] && [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
        log "another run (pid $pid) is executing job $job; nothing to do"
        return 1
    fi
    if ! [[ "$job" =~ $UUID_RE ]]; then
        log "stale lock names no job; removing it"
        remove_active_lock
        return 0
    fi
    if [ ! -f "$STATE_JOBS/$job.status.json" ]; then
        # Died between taking the lock and the first status: at most the
        # request was claimed, and nothing else happened.
        reset_job "$job"
        JOB_OPERATION="$(json_get "$(job_request)" operation)"
        JOB_OPERATION="$(clean "${JOB_OPERATION:-unknown}")"
        job_note "the run that claimed this job (pid ${pid:-?}) is gone before it checked anything; nothing was changed"
        settle failed stale
        return 0
    fi
    reset_job "$job"
    load_status
    job_note "the run executing this job (pid ${pid:-?}, boot ${boot:-?}) is gone; the lock is stale"
    case "$JOB_OPERATION" in
        "$OPERATION_BACKUP")
            # A snapshot that did not complete is a directory update.sh
            # prunes as half-written; nothing else was touched.
            job_note "the snapshot did not complete; nothing was changed"
            settle failed stale
            return 0
            ;;
        "$OPERATION_ROLLBACK")
            if [ "$JOB_STATE" = requested ]; then
                job_note "the request was interrupted while being checked; nothing was changed"
                settle failed stale
            elif [ "$JOB_RETRIES" -lt 1 ]; then
                JOB_RETRIES=$((JOB_RETRIES + 1))
                job_note "retrying the interrupted rollback"
                run_standalone_rollback "$(json_get "$(job_request)" args restore_database)"
            else
                job_note "the rollback was interrupted and already retried once; the deployment needs a shell"
                settle_rollback_failed
            fi
            return 0
            ;;
        "$OPERATION_CONFIGURE")
            case "$JOB_STATE" in
                requested|accepted|running)
                    if [ -n "$JOB_SNAPSHOT" ]; then
                        # The rewrite may or may not have happened; restoring
                        # the snapshot's .env is right either way.
                        job_note "the configuration change had taken its snapshot; restoring .env from it"
                        rollback_configure stale
                    else
                        job_note "the configuration change had not taken its snapshot; nothing was changed"
                        settle_configure_failed stale
                    fi
                    ;;
                rolling_back)
                    if [ "$JOB_RETRIES" -ge 1 ]; then
                        job_note "the rollback was already retried once; the deployment needs a shell"
                        settle_rollback_failed
                    else
                        JOB_RETRIES=$((JOB_RETRIES + 1))
                        job_note "retrying the interrupted rollback"
                        rollback_configure "${JOB_REASON:-stale}"
                    fi
                    ;;
                *)
                    job_note "lock left behind by a job in state '$JOB_STATE'; removing it"
                    remove_active_lock
                    ;;
            esac
            return 0
            ;;
    esac
    case "$JOB_STATE" in
        requested|accepted|running)
            if [ -n "$JOB_SNAPSHOT" ]; then
                job_note "the update had taken its snapshot; rolling back to it"
                rollback stale false
            else
                job_note "the update had not taken its snapshot; nothing was changed"
                settle_failed stale
            fi
            ;;
        rolling_back)
            if [ "$JOB_RETRIES" -ge 1 ]; then
                job_note "the rollback was already retried once; the deployment needs a shell"
                settle_rollback_failed
            else
                JOB_RETRIES=$((JOB_RETRIES + 1))
                job_note "retrying the interrupted rollback"
                rollback "${JOB_REASON:-stale}" true
            fi
            ;;
        *)
            job_note "lock left behind by a job in state '$JOB_STATE'; removing it"
            remove_active_lock
            ;;
    esac
    return 0
}

# ── Jobs an earlier agent started ─────────────────────────────────────────────
# Agent 2 and earlier read a request where it lay and kept the job's status
# beside it in the spool, so every job they ran is still there as an unclaimed
# request when a deployment's agent updates past them, often in the middle of
# the job that carried the new agent. Taken as new, that update is run again
# and refused as not newer, and an old rollback request restores an old
# snapshot. The spool is the web tier's to write, so what it says about such a
# job decides only that the request is not run.

close_earlier_job() {
    # $1 = job id. 0 when the spool holds a status beside the request, which
    # only an agent before this one writes ahead of a claim: the request is
    # claimed and never run. 1 when there is none, and when what is there is
    # not a plain file, which no agent wrote.
    local copy="$STATE_DIR/work/.earlier.$1" flag="$STATE_DIR/work/.earlier-flag.$1" state
    rm -f "$copy" "$flag"
    if ! spoolfs read-earlier "jobs/$1.status.json" "$copy" 2>/dev/null; then
        rm -f "$copy"
        return 1
    fi
    state="$(clean "$(json_get "$copy" state)")"
    reset_job "$1"
    if ! spoolfs claim "$JOB_ID" "$(job_request)" 2>/dev/null; then
        rm -f "$copy"
        return 0
    fi
    JOB_OPERATION="$(clean "$(json_get "$(job_request)" operation)")"
    JOB_OPERATION="${JOB_OPERATION:-unknown}"
    case "$state" in
        succeeded|failed|cancelled|rolled_back|rollback_failed)
            # Over before this agent arrived: the earlier agent's status stays
            # the account of it.
            log "job $JOB_ID was finished by an earlier agent ($state); its request is retired"
            rm -f "$copy" "$(job_request)"
            return 0
            ;;
    esac
    # The earlier agent's log is the account of what ran; publishing this
    # agent's notes alone would replace it.
    rm -f "$(job_log)"
    spoolfs read-earlier "jobs/$JOB_ID.log" "$(job_log)" 2>/dev/null || rm -f "$(job_log)"
    job_note "this job was taken by an earlier agent (version $(clean "$(json_get "$copy" agent_version)")), which was replaced while the job was ${state:-in an unknown state}; it is not run again"
    [ -z "$(json_get "$copy" snapshot)" ] \
        || job_note "the earlier agent reported the snapshot $(clean "$(json_get "$copy" snapshot)"); check the deployment, and roll back to it from the Maintenance tab if it is not serving what it should"
    # The earlier agent's maintenance flag is in the spool alone, so nothing
    # else lifts it; it goes when it names this job.
    if [ ! -f "$STATE_FLAG" ] && spoolfs read-earlier maintenance.json "$flag" 2>/dev/null \
        && [ "$(json_get "$flag" job_id)" = "$JOB_ID" ]; then
        job_note "removing the maintenance flag the earlier agent left"
        remove_flag
    fi
    rm -f "$copy" "$flag"
    finish failed handover
    return 0
}

# ── The tick ──────────────────────────────────────────────────────────────────

in_flight_elsewhere() {
    # Whether any job other than $1 is in a state this agent still owns,
    # according to the agent's own records.
    local path id state
    for path in "$STATE_JOBS"/*.status.json; do
        [ -f "$path" ] || continue
        id="$(basename "$path" .status.json)"
        [ "$id" != "$1" ] || continue
        state="$(json_get "$path" state)"
        case "$state" in
            requested|accepted|running|awaiting_verification|rolling_back) return 0 ;;
        esac
    done
    return 1
}

tick() {
    local path id state
    raise_version_floor
    # Requests first, oldest first, so a queue drains in order; a request
    # while another job is in flight waits for its turn. One request per
    # tick: the next is looked at once this one has reached a state that
    # lets another start.
    for id in $(spoolfs requests 2>/dev/null || true); do
        [[ "$id" =~ $UUID_RE ]] || continue
        # A request for a job the agent already knows is the platform's
        # business, not a new job; it is never taken twice.
        [ ! -f "$STATE_JOBS/$id.status.json" ] || continue
        # Retired without running, and without using up this tick's request.
        if close_earlier_job "$id"; then
            continue
        fi
        if in_flight_elsewhere "$id"; then
            break
        fi
        reset_job "$id"
        if claim_request; then
            accept_or_refuse
        fi
        break
    done
    # Jobs in their window, or confirmed and asked to roll back after all,
    # from the agent's own records; the in-flight ones are published again
    # in case their copy in the spool went missing.
    for path in "$STATE_JOBS"/*.status.json; do
        [ -f "$path" ] || continue
        id="$(basename "$path" .status.json)"
        [[ "$id" =~ $UUID_RE ]] || continue
        reset_job "$id"
        load_status
        state="$JOB_STATE"
        case "$state" in
            requested|accepted|running|awaiting_verification|rolling_back)
                publish "jobs/$id.status.json" "$path" || true
                ;;
        esac
        case "$JOB_OPERATION:$state" in
            "$OPERATION_UPDATE:awaiting_verification")
                # An agent that replaced its predecessor mid-job finds the
                # verified package still here, and with it the list the
                # predecessor did not know to install.
                adopt_keys_once
                handle_awaiting
                ;;
            "$OPERATION_UPDATE:succeeded") handle_succeeded ;;
            "$OPERATION_CONFIGURE:awaiting_verification") handle_awaiting_configure ;;
        esac
    done
    prune_state
}

prune_state() {
    # The agent's copies of logs and requests of jobs finished more than 90
    # days ago; the status files stay, since they are what a late rollback is
    # checked against and they are small. A status loses its failure report
    # with the log, since the report quotes the same output, which a failed
    # data migration can fill with row values.
    local path id state
    for path in "$STATE_JOBS"/*.log "$STATE_JOBS"/*.request.json; do
        [ -f "$path" ] || continue
        [ -n "$(find "$path" -mtime +90 2>/dev/null)" ] || continue
        id="$(basename "$path")"
        id="${id%%.*}"
        state="$(json_get "$STATE_JOBS/$id.status.json" state)"
        case "$state" in
            succeeded|failed|rolled_back|rollback_failed|cancelled)
                rm -f "$path"
                [ "${path%.log}" = "$path" ] || drop_failure_report "$STATE_JOBS/$id.status.json"
                ;;
        esac
    done
}

drop_failure_report() {
    # $1 = a status of record. Rewritten with failure null and every other
    # field as it was, through a fresh file renamed into place; not published,
    # since the platform prunes its copy of a finished job's files sooner.
    local tmp
    [ -n "$(json_get "$1" failure)" ] || return 0
    tmp="$(mktemp "$(dirname "$1")/.$(basename "$1").XXXXXX")" || return 0
    if python3 - "$1" "$tmp" <<'PY' 2>/dev/null; then
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
data["failure"] = None
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    json.dump(data, fh, sort_keys=True, indent=2)
    fh.write("\n")
PY
        mv -f "$tmp" "$1"
    else
        rm -f "$tmp"
        log "could not drop the failure report from $1"
    fi
}

# ── The snapshot age limit ────────────────────────────────────────────────────

# When the agent last applied it. Checked against 23 hours rather than 24, so
# the run does not slide a minute later every day.
SNAPSHOT_PRUNE_MARKER="$STATE_DIR/snapshots-pruned"

prune_snapshots_daily() {
    # update.sh applies BACKUP_SNAPSHOT_MAX_AGE_DAYS when it updates, and a
    # deployment that is not updated would keep a snapshot past it for as long
    # as it is not; the backup horizon counts on no snapshot outliving the
    # limit. So once a day, between jobs, the agent runs the prune alone. A
    # failure is logged and retried on the next tick: update.sh refuses while
    # another run holds its lock, which is the expected case during an update
    # started from a shell.
    [ ! -f "$ACTIVE_LOCK" ] || return 0
    [ "$(updater_script_version)" -ge "$UPDATER_SCRIPT_PRUNE" ] || return 0
    if [ -f "$SNAPSHOT_PRUNE_MARKER" ] && [ -z "$(find "$SNAPSHOT_PRUNE_MARKER" -mmin +1380 2>/dev/null)" ]; then
        return 0
    fi
    local output rc line
    set +e
    output="$("$UPDATE_SH" --root "$DEPLOY_ROOT" --prune-snapshots 2>&1)"
    rc=$?
    set -e
    while IFS= read -r line; do
        case "$line" in
            ::pruned=*) log "pruned snapshot ${line#::pruned=}, older than BACKUP_SNAPSHOT_MAX_AGE_DAYS" ;;
        esac
    done <<< "$output"
    if [ "$rc" -eq 0 ]; then
        touch "$SNAPSHOT_PRUNE_MARKER" 2>/dev/null || true
    else
        log "the snapshot prune failed (exit $rc): $(printf '%s\n' "$output" | grep -E '^::(failed|refused)=' | tail -1)"
    fi
    return 0
}

# ── The uptime monitor ────────────────────────────────────────────────────────

# When the last ping reached the monitor, in epoch seconds, and what it said.
UPTIME_PING_STATE="$STATE_DIR/uptime-ping"

update_sh_running() {
    # 0 when an update.sh holds its run lock on this deployment, as one started
    # from a shell does. Read from the kernel's lock table rather than tested
    # with flock: a test takes the lock, and an update.sh starting in that
    # instant would refuse. Matched by inode alone, since the device number
    # stat reports differs from the kernel's on btrfs, and not by the holder,
    # since the table names the flock process that took the lock and has since
    # exited. A stranger's lock on the same inode number on another filesystem
    # holds the pings back for as long as it is held.
    local lock="$DEPLOY_ROOT/backups/.update.lock" inode
    [ -f "$lock" ] || return 1
    inode="$(stat -c %i "$lock" 2>/dev/null || stat -f %i "$lock" 2>/dev/null || true)"
    [[ "$inode" =~ ^[0-9]+$ ]] || return 1
    grep -qE ":${inode} " "$PROC_LOCKS" 2>/dev/null
}

ping_uptime() {
    # With UPTIME_PING_URL set, tells a Healthchecks-compatible monitor once
    # every UPTIME_PING_INTERVAL seconds whether the platform answers ready:
    # the URL itself when it does, URL/fail when three probes in a row do not.
    # Nothing is sent while a job or an update.sh from a shell changes the
    # stack, so planned work is a gap the monitor's grace period absorbs; a
    # host that is down, or an agent that no longer runs, is silence the
    # monitor reports on its own. The request carries no content.
    [ -n "$UPTIME_PING_URL" ] || return 0
    case "$UPTIME_PING_URL" in
        https://*|http://*) ;;
        *)
            log "UPTIME_PING_URL is not an http(s) URL; no uptime ping is sent"
            return 0
            ;;
    esac
    local interval="$UPTIME_PING_INTERVAL" last=0 previous="" now result=fail code="" attempt url http rc
    [[ "$interval" =~ ^[0-9]+$ ]] || interval=300
    if [ -f "$UPTIME_PING_STATE" ]; then
        read -r last previous < "$UPTIME_PING_STATE" || true
        [[ "$last" =~ ^[0-9]+$ ]] || last=0
    fi
    now="$(date +%s)"
    # Half a tick of slack, so a timer that fires a moment early does not put
    # the ping a whole tick late. A last ping in the future is a clock that
    # stepped back, and waiting for it to catch up would be a false outage.
    if [ "$now" -ge "$last" ] && [ $((now - last + 30)) -lt "$interval" ]; then
        return 0
    fi
    if [ -f "$ACTIVE_LOCK" ] || update_sh_running; then
        return 0
    fi
    if ! command -v curl >/dev/null 2>&1; then
        log "UPTIME_PING_URL is set but curl is not installed; no uptime ping is sent"
        return 0
    fi
    for attempt in 1 2 3; do
        code="$(clean "$(status_value "$(web_status ready)" ready)")"
        if [ "$code" = 200 ]; then
            result=ok
            break
        fi
        [ "$attempt" = 3 ] || sleep "$POLL_SECONDS"
    done
    url="${UPTIME_PING_URL%/}"
    [ "$result" = ok ] || url="$url/fail"
    http="$(curl -fsS --max-time 10 --retry 2 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null)" && rc=0 || rc=$?
    if [ "$rc" != 0 ]; then
        # The time of the last ping that arrived is kept, so the next tick
        # tries again, and the journal hears of the first failure only.
        if [ "$previous" != unreachable ]; then
            [[ "$http" =~ ^[1-9][0-9]{2}$ ]] || http=none
            log "the uptime monitor could not be reached (curl exit $rc, answer: $http); trying again on every tick"
            printf '%s unreachable\n' "$last" > "$UPTIME_PING_STATE" || true
        fi
        return 0
    fi
    # A state that cannot be written costs an early ping, never the tick.
    printf '%s %s\n' "$now" "$result" > "$UPTIME_PING_STATE" || true
    # The journal hears of a change, not of every ping.
    if [ "$result" != "$previous" ]; then
        if [ "$result" = ok ]; then
            log "the platform answers ready; reported to the uptime monitor"
        else
            log "the platform does not answer ready (last answer: ${code:-none}); reported a failure to the uptime monitor"
        fi
    fi
    return 0
}

# ── Sealed files, from a shell ────────────────────────────────────────────────
# What changes the settings no request may: a file somebody holding the release
# key made for this site. That key already decides what runs here as root, so
# the file is trusted no further than a package is, and the web tier, which can
# at most carry the file, cannot make one. Root runs this at a shell.

need_root_config() {
    load_config || die "no configuration at $CONFIG_DIR/config; run install-updater.sh first."
    # EPICURRENTS_UPDATER_ALLOW_UNPRIVILEGED is for the tests.
    [ "$(id -u)" = 0 ] || [ -n "${EPICURRENTS_UPDATER_ALLOW_UNPRIVILEGED:-}" ] || die "run this as root."
}

grouped_fingerprint() {
    # The first 32 hex digits in groups of four, which is what two people can
    # compare over the telephone.
    local print
    print="$(configure_py fingerprint "$SECRETS_PUB")" || return 1
    printf '%s' "${print:0:32}" | sed 's/..../& /g; s/ $//'
}

secrets_key() {
    # $1 = --replace or nothing. The public half goes to stdout alone, so it
    # can be redirected into the file that is sent.
    local tmp
    case "${1:-}" in
        ""|--replace) ;;
        *) die "secrets-key takes --replace or nothing." ;;
    esac
    need_root_config
    if [ "${1:-}" = --replace ] || [ ! -f "$SECRETS_KEY" ]; then
        command -v openssl >/dev/null 2>&1 || die "openssl is needed to make the key."
        tmp="$(mktemp "$CONFIG_DIR/.secrets.XXXXXX")"
        if ! openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out "$tmp" 2>/dev/null \
            || ! openssl pkey -in "$tmp" -pubout -out "$tmp.pub" 2>/dev/null; then
            rm -f "$tmp" "$tmp.pub"
            die "openssl could not make the key."
        fi
        chmod 0600 "$tmp" "$tmp.pub"
        mv -f "$tmp" "$SECRETS_KEY"
        mv -f "$tmp.pub" "$SECRETS_PUB"
        log "made a new key pair for sealed files"
    elif [ ! -f "$SECRETS_PUB" ]; then
        openssl pkey -in "$SECRETS_KEY" -pubout -out "$SECRETS_PUB" || die "$SECRETS_KEY cannot be read."
    fi
    cat "$SECRETS_PUB"
    {
        echo
        echo "Whoever prepares this site's secrets downloads the key above from the site's"
        echo "Maintenance tab, where it appears within a minute. If they cannot sign in"
        echo "there, send them the key, which is not secret, and read them this fingerprint"
        echo "over the telephone, so that nobody can have put another key in its place:"
        echo
        echo "    $(grouped_fingerprint)"
    } >&2
}

backup_running() {
    # A recreate would cut off a backup in progress. The service's loop runs
    # borgmatic and sleeps, so the process is there only while one runs.
    compose exec -T borg ps 2>/dev/null </dev/null | grep '[b]orgmatic --config' >/dev/null
}

SEALED_DIR=""

end_sealed() {
    # The opened values and the old .env live for the length of one run.
    [ -z "$SEALED_DIR" ] || rm -rf "$SEALED_DIR"
}

sweep_sealed() {
    # What a run that was killed, or a power cut, left behind holds passwords.
    # The hour spares a run that is still waiting at its prompt.
    [ ! -d "$STATE_DIR/work" ] \
        || find "$STATE_DIR/work" -mindepth 1 -maxdepth 1 -type d -name '.sealed.*' -mmin +60 \
            -exec rm -rf {} + 2>/dev/null || true
}

undo_sealed() {
    # $1 = why. Puts .env back and recreates the services with it.
    log "$1; restoring the previous .env"
    configure_py restore-sealed "$DEPLOY_ROOT" "$SEALED_DIR/saved" >/dev/null \
        || die ".env could not be restored. Its settings are those of the sealed file."
    if ! compose up -d --no-build --force-recreate "${CONFIGURE_SERVICES[@]}" >&2 </dev/null \
        || { [ "$SEALED_GATE" = true ] && ! gate ""; }; then
        die "the previous .env is back, but the platform is not ready; look at the containers."
    fi
    die "the change was taken back and the platform runs on its previous settings."
}

apply_secrets() {
    local file="" assume_yes=false argument keys=("$RELEASE_KEY") answer rc reply before line
    for argument in "$@"; do
        case "$argument" in
            --yes) assume_yes=true ;;
            -*) die "Unknown argument: $argument" ;;
            *)
                [ -z "$file" ] || die "apply-secrets takes one file."
                file="$argument"
                ;;
        esac
    done
    [ -n "$file" ] || die "Usage: epicurrents-updater.sh apply-secrets FILE [--yes]"
    [ -f "$file" ] || die "No such file: $file"
    need_root_config
    [ -f "$SECRETS_KEY" ] || die "this site has no key for sealed files; make one with secrets-key."
    [ ! -f "$RELEASE_KEY_NEXT" ] || keys+=("$RELEASE_KEY_NEXT")
    detect_runtime || die "no container runtime found (Docker Engine or Podman with Compose v2)."
    mkdir -p "$STATE_JOBS" "$STATE_DIR/work"
    chmod 0700 "$STATE_DIR"
    sweep_sealed
    trap end_sealed EXIT
    SEALED_DIR="$(mktemp -d "$STATE_DIR/work/.sealed.XXXXXX")"

    rc=0
    answer="$(configure_py open-sealed "$file" "$SECRETS_KEY" "$SECRETS_PUB" "$STATE_SECRETS" "$DEPLOY_ROOT" \
        "$SEALED_DIR/values" "${keys[@]}" <<< "$SEALABLE_KEYS")" || rc=$?
    [ "$rc" -eq 0 ] || die "refused: ${answer#*$'\t'}. Nothing was changed."
    printf '%s\n' "$answer" >&2
    if [ "$assume_yes" = false ]; then
        [ -t 0 ] || die "nobody is at a terminal to confirm; pass --yes to apply without asking. Nothing was changed."
        printf '\nApply these to %s and recreate the containers that read them? [y/N] ' "$DEPLOY_ROOT" >&2
        read -r reply
        [[ "$reply" =~ ^[Yy]$ ]] || die "stopped. Nothing was changed."
    fi

    # Held from here on, so that no tick of the agent starts a job meanwhile.
    if command -v flock >/dev/null 2>&1; then
        mkdir -p "$(dirname "$RUN_LOCK")" 2>/dev/null || true
        exec 9>"$RUN_LOCK"
        flock -w 60 9 || die "the agent is busy with a job; try again when it has finished. Nothing was changed."
    fi
    if in_flight_elsewhere ""; then
        die "a job from the Maintenance tab is unfinished or waits for its confirmation; settle it first. Nothing was changed."
    fi
    if update_sh_running; then
        die "update.sh is running; try again when it has finished. Nothing was changed."
    fi

    # The agent's checks below write to a job's log; here they speak to the
    # terminal and the journal.
    job_note() { log "$*"; }
    CONFIGURE_SERVICES=()
    SEALED_GATE=false
    if grep -E '^  (EMAIL|OIDC)_' >/dev/null <<< "$answer"; then
        CONFIGURE_SERVICES+=(web celery celery-beat)
        SEALED_GATE=true
    fi
    if grep -E '^  BORG_' >/dev/null <<< "$answer" && [ -n "$(compose ps -q borg 2>/dev/null </dev/null)" ]; then
        if backup_running; then
            die "a backup is running; try again when it has finished. Nothing was changed."
        fi
        CONFIGURE_SERVICES+=(borg)
    fi
    before="$(service_ids </dev/null)"

    # A dropped connection or an impatient Ctrl-C must not leave .env and the
    # containers disagreeing; what follows is bounded by HEALTH_TIMEOUT.
    trap '' INT HUP TERM
    log "applying a sealed file, run by ${SUDO_USER:-$(id -un)}"
    rc=0
    answer="$(configure_py apply-sealed "$SEALED_DIR/values" "$DEPLOY_ROOT" "$SEALED_DIR/saved" \
        "$STATE_SECRETS")" || rc=$?
    [ "$rc" -eq 0 ] || die ".env could not be rewritten (${answer#*$'\t'}). Nothing was changed."
    while IFS= read -r line; do
        log ".env: $line"
    done <<< "$answer"
    if [ "${#CONFIGURE_SERVICES[@]}" -gt 0 ]; then
        log "recreating ${CONFIGURE_SERVICES[*]}"
        compose up -d --no-build --force-recreate "${CONFIGURE_SERVICES[@]}" >&2 </dev/null \
            || undo_sealed "the containers could not be recreated"
        if [ "$SEALED_GATE" = true ] && ! gate ""; then
            undo_sealed "the platform did not become ready"
        fi
        recreated "$before" || undo_sealed "a container was not recreated"
    fi
    configure_py record-sealed "$SEALED_DIR/values" "$STATE_SECRETS" >/dev/null \
        || log "WARNING: could not record this file as applied; an older one would still be accepted"
    log "the sealed file is applied"
    if [ "$(updater_script_version)" -lt "$UPDATER_SCRIPT_KEEPS_SEALED" ]; then
        log "WARNING: the agent's update.sh is older than this agent; a rollback would bring the previous values back"
    fi
    {
        echo
        echo "Before the old credential is revoked, check that the new one works:"
        echo "a test mail (Maintenance tab, or ./manage.sh send_test_email) for mail,"
        echo "a sign-in with an external account for login. Then delete the sealed file."
    } >&2
}

main() {
    if ! load_config; then
        log "no configuration at $CONFIG_DIR/config; nothing to do"
        exit 0
    fi
    if [ "$(id -u)" != 0 ]; then
        log "not running as root; the spool files this run writes cannot be handed to the deployment account"
    fi
    if command -v flock >/dev/null 2>&1; then
        mkdir -p "$(dirname "$RUN_LOCK")" 2>/dev/null || true
        exec 9>"$RUN_LOCK"
        if ! flock -n 9; then
            log "another run holds $RUN_LOCK; exiting"
            exit 0
        fi
    fi
    locate_spool
    [ -x "$UPDATE_SH" ] || die "$UPDATE_SH is missing or not executable; re-run install-updater.sh."
    if ! detect_runtime; then
        write_heartbeat
        die "no container runtime found (Docker Engine or Podman with Compose v2)."
    fi
    write_heartbeat
    trap end_tick EXIT
    # One left by a run that was killed with its agent says nothing of this tick.
    rm -f "$RUN_DEADLINE"
    start_heartbeat_keeper
    sweep_sealed
    handle_stale_lock || exit 0
    ping_uptime
    tick
    write_configuration
    prune_snapshots_daily
}

case "${1:-}" in
    secrets-key) shift; secrets_key "$@" ;;
    apply-secrets) shift; apply_secrets "$@" ;;
    "") main ;;
    *) die "Unknown command: $1 (secrets-key, apply-secrets, or none for one run of the agent)" ;;
esac
