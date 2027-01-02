#!/usr/bin/env bash
# update.sh — update a running Epicurrents deployment and recreate its stack.
#
# Two source modes, then a shared tail (back up → build → migrate → recreate),
# always on the production compose overlay.
#
#   --from archive   (default) Apply a distribution tarball, the one named by
#                    --archive or else the single ./update/epicurrents*.tar.gz,
#                    over the deployment, preserving .env and runtime data. No
#                    host toolchain needed — the distribution ships prebuilt
#                    bundles. A package's manifest and signature are verified
#                    before anything is extracted, and a package without a
#                    signature that verifies against a release key is refused
#                    unless --allow-unsigned names a file outside update/.
#   --from repo      Pull from git and rebuild the frontend on the host (the
#                    path a git-checkout deployment or CI uses).
#
# Recovery:
#   --rollback       Restore the most recent pre-update snapshot — database,
#                    .env and code — rebuild the images from the restored code,
#                    re-run the static and vendoring steps, and recreate the
#                    stack. The rebuild is not optional: the image carries the
#                    code, so without it the recreate runs the new code against
#                    the restored database and re-applies the migrations being
#                    rolled back. With --code-only the database and .env are
#                    kept, which is allowed only while the set of applied
#                    migrations is the one the snapshot recorded. With
#                    --config-only nothing but .env is restored, from a named
#                    snapshot, and the application containers are recreated to
#                    read it: the undo of a configuration change.
#
# While it runs, the script keeps a maintenance flag at update/maintenance.json
# (phase "updating" or "rolling_back"). The platform reads it to suspend
# requests for the duration, and the flag is removed at exit unless the run
# left the stack stopped, or --keep-lock says the caller owns it.
#
# Progress is also reported on lines starting with "::" (::step=…, ::snapshot=…,
# ::health=…, ::migrations=…, ::restored=…, ::done, ::failed=…, and
# ::refused=<reason> ahead of a refusal the checks can name) for a caller that
# drives this script.
#
# Usage:
#   ./update.sh                          archive mode, the one ./update/epicurrents*.tar.gz;
#                                        refused when there are several, when its
#                                        modification time is in the future, or when
#                                        its signature does not verify; at a terminal
#                                        it is shown and confirmed first (--yes skips)
#   ./update.sh --archive ./foo.tar.gz   archive mode, explicit file
#   ./update.sh --check-archive FILE     verify a package — signature, hash, contents,
#                                        version — and report what an update would
#                                        prune, without touching the deployment
#   ./update.sh --require-signature      refuse a package without a signature that
#                                        verifies, whatever else is passed (the default
#                                        unless --allow-unsigned)
#   ./update.sh --release-key PATH       public key to verify against; repeatable,
#                                        the first that verifies wins (default:
#                                        RELEASE_KEY.pub at the deployment root and
#                                        RELEASE_KEY.next.pub beside it when present)
#   ./update.sh --require-newer          refuse a package whose version is not
#                                        greater than the installed one
#   ./update.sh --allow-unsigned         apply a package without a verifying signature
#                                        (refused otherwise). Only with --archive naming
#                                        a file outside update/, which the containers
#                                        can write: for a closed site without a release
#                                        key, see docs/operations.md
#   ./update.sh --allow-downgrade        apply a package older than the installed
#                                        release (refused otherwise)
#   ./update.sh --adopt-plugins          apply a package from before packages carried
#                                        every plugin, built with another plugin set,
#                                        and make its list this deployment's
#                                        EPICURRENTS_PLUGINS (refused otherwise); a
#                                        package naming carried_plugins needs none,
#                                        since .env decides which of them run
#   ./update.sh --from repo              repo mode, git pull + frontend build
#   ./update.sh --from repo --no-pull    repo mode, rebuild the current checkout
#   ./update.sh --no-backup              skip the pre-update snapshot (not advised —
#                                        it is what --rollback restores from)
#   ./update.sh --snapshot LABEL         take a snapshot (code, database, .env) named
#                                        backups/LABEL-<stamp> and exit
#   ./update.sh --rollback               undo the last update (database, .env, code)
#   ./update.sh --rollback --snapshot NAME   restore backups/NAME instead of the newest
#   ./update.sh --rollback --code-only   restore the code and rebuild, keeping the
#                                        database and .env; refused when a migration
#                                        was applied since the snapshot
#   ./update.sh --rollback --config-only --snapshot NAME
#                                        restore .env alone from backups/NAME and
#                                        recreate the application containers; the
#                                        database and the code are kept
#   ./update.sh --prune-snapshots        remove the snapshots under backups/ older than
#                                        BACKUP_SNAPSHOT_MAX_AGE_DAYS in .env and exit;
#                                        an update applies the same limit when it prunes
#   ./update.sh --skip-beat              leave celery-beat stopped after the recreate,
#                                        so no scheduled purge runs before the update
#                                        is verified; start it yourself afterwards
#   ./update.sh --root DIR               operate on the deployment at DIR instead of
#                                        the one this script sits in
#   ./update.sh --keep-lock              leave update/maintenance.json in place at
#                                        exit (for a caller that manages the flag)
#
set -euo pipefail

# Bumped whenever a package starts relying on something an older copy of this
# script does not do; a package's manifest names the minimum it needs. 3 added
# --code-only, repeatable --release-key and the migrations record in snapshots;
# 4 made a present release key require a signature, refused downgrades, took
# the database dump before the tree changes, and exits non-zero on a failed
# health check; 5 added --prune-snapshots and the age limit
# BACKUP_SNAPSHOT_MAX_AGE_DAYS sets on every snapshot; 6 appends to .env the
# settings a package declares in env-additions; 7 added --config-only; 8
# removes a module under a migrations directory the package ships into that the
# package does not carry, added --adopt-plugins and refuses a rollback that
# would enable a plugin its code lacks; 9 applies a package naming the plugins
# it carries over a deployment enabling any of them, leaving .env to decide; 10
# keeps, through a rollback, the settings a sealed file changed since.
UPDATER_SCRIPT_VERSION=10

info() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()   { printf '    \033[32m✓\033[0m  %s\n'  "$*"; }
warn() { printf '    \033[33m!\033[0m  %s\n'  "$*"; }
# Machine-readable progress, one fact per line, for a caller that tees this
# script's output. Kept to a small vocabulary: step, snapshot, pruned, health,
# env_added, done, failed, and the facts --check-archive reports.
emit() { printf '::%s\n' "$*"; }
die()  {
    local msg="$*"
    printf '\n\033[1;31mERROR:\033[0m %s\n' "$msg" >&2
    emit "failed=${msg%%$'\n'*}"
    exit 1
}
# A refusal with a reason a caller can key on: the host agent turns the token
# into the job's failure reason, where the free text of the message would not
# survive as a stable identifier. The vocabulary is the one the agent knows —
# signature, hash, manifest, contents, updater_too_old, incompatible,
# version_not_newer, code_only, disk, locked, unfinished — and is pinned in
# scripts/tests/test_update_targets.py.
refuse() {
    emit "refused=$1"
    shift
    die "$@"
}

usage() {
    # The header comment, from line 2 to the first line that is not a comment.
    # One awk, not a sed pipeline: a reader that quits early kills the writer
    # with SIGPIPE, which pipefail turns into exit 141 from --help.
    awk 'NR == 1 { next } /^#/ { sub(/^#{1,2} ?/, ""); print; next } { exit }' "$0"
}

require_value() {
    # $1 = flag name, $2 = the candidate value (empty if the flag was last).
    # Reject a missing or flag-like value so 'update.sh --from' fails with a
    # clear message instead of a cryptic 'shift' error under set -e.
    case "$2" in
        ""|-*) die "Option '$1' requires a value." ;;
    esac
}

# ── Arguments ─────────────────────────────────────────────────────────────────
MODE=archive
MODE_GIVEN=false
ARCHIVE=""
CHECK_ARCHIVE=""
REF=""
PULL=true
BACKUP=true
ROLLBACK=false
ASSUME_YES=false
SKIP_BEAT=false
KEEP_LOCK=false
REQUIRE_SIGNATURE=false
REQUIRE_NEWER=false
ALLOW_UNSIGNED=false
ALLOW_DOWNGRADE=false
ADOPT_PLUGINS=false
RELEASE_KEYS=()
CODE_ONLY=false
CONFIG_ONLY=false
SNAPSHOT=""
ROOT=""
PRUNE_ONLY=false

while [ $# -gt 0 ]; do
    case "$1" in
        --from)      require_value --from "${2:-}";    MODE="$2"; MODE_GIVEN=true; shift 2 ;;
        --from=*)    MODE="${1#*=}"; MODE_GIVEN=true; shift ;;
        --archive)   require_value --archive "${2:-}"; ARCHIVE="$2"; shift 2 ;;
        --archive=*) ARCHIVE="${1#*=}"; shift ;;
        --check-archive)   require_value --check-archive "${2:-}"; CHECK_ARCHIVE="$2"; shift 2 ;;
        --check-archive=*) CHECK_ARCHIVE="${1#*=}"; shift ;;
        --release-key)     require_value --release-key "${2:-}"; RELEASE_KEYS+=("$2"); shift 2 ;;
        --release-key=*)   RELEASE_KEYS+=("${1#*=}"); shift ;;
        --code-only) CODE_ONLY=true; shift ;;
        --config-only) CONFIG_ONLY=true; shift ;;
        --snapshot)  require_value --snapshot "${2:-}"; SNAPSHOT="$2"; shift 2 ;;
        --snapshot=*) SNAPSHOT="${1#*=}"; shift ;;
        --ref)       require_value --ref "${2:-}";     REF="$2"; shift 2 ;;
        --ref=*)     REF="${1#*=}"; shift ;;
        --root)      require_value --root "${2:-}";    ROOT="$2"; shift 2 ;;
        --root=*)    ROOT="${1#*=}"; shift ;;
        --no-pull)   PULL=false; shift ;;
        --no-backup) BACKUP=false; shift ;;
        --backup)    BACKUP=true; shift ;;
        --rollback)  ROLLBACK=true; shift ;;
        --skip-beat) SKIP_BEAT=true; shift ;;
        --keep-lock) KEEP_LOCK=true; shift ;;
        --prune-snapshots) PRUNE_ONLY=true; shift ;;
        --require-signature) REQUIRE_SIGNATURE=true; shift ;;
        --require-newer)     REQUIRE_NEWER=true; shift ;;
        --allow-unsigned)    ALLOW_UNSIGNED=true; shift ;;
        --allow-downgrade)   ALLOW_DOWNGRADE=true; shift ;;
        --adopt-plugins)     ADOPT_PLUGINS=true; shift ;;
        --yes|-y)    ASSUME_YES=true; shift ;;
        -h|--help)   usage; exit 0 ;;
        *)           die "Unknown argument: $1 (try --help)" ;;
    esac
done

# --snapshot means two things by mode: with --rollback it names the snapshot to
# restore; alone it is the snapshot-only mode. Combined with an update source it
# is ambiguous, so it is refused rather than guessed at.
SNAPSHOT_ONLY=false
if [ -n "$SNAPSHOT" ] && [ "$ROLLBACK" = false ]; then
    if [ "$MODE_GIVEN" = true ] || [ -n "$ARCHIVE" ]; then
        die "--snapshot LABEL takes a snapshot and exits; it does not combine with --from or --archive. An update always snapshots as pre-update-<stamp>."
    fi
    SNAPSHOT_ONLY=true
fi
if [ "$CODE_ONLY" = true ] && [ "$ROLLBACK" = false ]; then
    die "--code-only applies to --rollback only."
fi
if [ "$CONFIG_ONLY" = true ]; then
    [ "$ROLLBACK" = true ] || die "--config-only applies to --rollback only."
    [ "$CODE_ONLY" = false ] || die "--config-only restores .env alone and --code-only keeps it; pick one."
    # The newest snapshot is the newest pre-update one, which is rarely the
    # .env a configuration change replaced, so the snapshot is always named.
    [ -n "$SNAPSHOT" ] || die "--config-only needs --snapshot NAME: the snapshot whose .env is restored."
fi
if [ "$ADOPT_PLUGINS" = true ]; then
    if [ "$ROLLBACK" = true ] || [ "$SNAPSHOT_ONLY" = true ] || [ "$PRUNE_ONLY" = true ]; then
        die "--adopt-plugins applies to an update or --check-archive only."
    fi
    # A checkout changes its plugin set with its own scripts, which also
    # rebuild the frontend that repo mode builds on the host.
    [ "$MODE" != repo ] || die "--adopt-plugins is for a distribution package. In a git checkout, enable or disable a plugin with scripts/enable_plugin.sh or scripts/disable_plugin.sh."
fi
if [ "$PRUNE_ONLY" = true ]; then
    if [ "$ROLLBACK" = true ] || [ -n "$SNAPSHOT" ] || [ "$MODE_GIVEN" = true ] || [ -n "$ARCHIVE" ] || [ -n "$CHECK_ARCHIVE" ]; then
        die "--prune-snapshots prunes and exits; it does not combine with an update, a rollback, a snapshot or a check."
    fi
fi

# ── Locate the deployment root ────────────────────────────────────────────────
# --root names it outright, for a copy of this script that lives outside the
# deployment (a root-owned copy an updater runs, a checkout driving a packaged
# deployment). Otherwise: in a git checkout this script lives in scripts/; in a
# distribution it is bundled at the deployment root next to start.sh. Detect by
# the compose file.
if [ -n "$ROOT" ]; then
    [ -d "$ROOT" ] || die "--root: no such directory: $ROOT"
    ROOT="$(cd "$ROOT" && pwd)"
    [ -f "$ROOT/docker-compose.yml" ] || die "--root: $ROOT does not look like a deployment (no docker-compose.yml)."
else
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [ -f "$SCRIPT_DIR/docker-compose.yml" ]; then
        ROOT="$SCRIPT_DIR"
    else
        ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
    fi
fi
# A file named on the command line is relative to where the command was typed,
# not to the deployment root this script is about to change into.
absolute_from_caller() {
    case "$1" in
        ""|/*) printf '%s' "$1" ;;
        *)     printf '%s/%s' "$PWD" "$1" ;;
    esac
}
ARCHIVE="$(absolute_from_caller "$ARCHIVE")"
CHECK_ARCHIVE="$(absolute_from_caller "$CHECK_ARCHIVE")"
if [ "${#RELEASE_KEYS[@]}" -gt 0 ]; then
    for i in "${!RELEASE_KEYS[@]}"; do
        RELEASE_KEYS[i]="$(absolute_from_caller "${RELEASE_KEYS[i]}")"
    done
fi
cd "$ROOT"
# The physical path, for deciding whether a path this script is about to
# delete really lies under the tree.
ROOT_REAL="$(pwd -P)"

# Every compose call uses the production overlay, deliberately and without a
# toggle. update.sh only ever updates an already-deployed stack, and a deployed
# stack is production by definition — development happens on a local machine
# against the plain dev compose, never by updating a remote VM in place. So there
# is no dev mode here: the overlay is a constant, not a flag. Array form keeps the
# flags from word-splitting (and shellcheck quiet).
# Docker or Podman, settled the same way the distribution's start.sh settles it:
# podman-docker installs a `docker` that answers by execing podman, so the name in
# the version string is the discriminator, not whether the command exists. Podman
# runs rootful because every service declares the deployment account's uid as its
# `user:` against a bind mount, and only a rootful runtime maps that uid to the
# deployment's owner —
# through sudo when this script is not root already, and directly when it is,
# since a root-owned updater's host may not have sudo at all.
# This is a copy of scripts/lib/compose.sh, kept here because this script runs
# as a single file with no lib/ beside it, at a package's root and as the
# updater agent's own copy. scripts/tests/test_compose_lib.py runs the two side
# by side; change them together.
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
    CONTAINER_RUNTIME=""
    COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
fi
# Podman has no daemon, so nothing starts the containers after the host restarts
# unless podman-restart.service is enabled, and most distributions leave it
# disabled. Up to Podman 5.7 the unit starts only `restart: always` containers,
# while the compose files say `unless-stopped`, so it needs a drop-in there. The
# unit's text is what is read, not the version, since a distribution may patch it.
# A warning rather than a refusal: the stack itself is fine until the restart.
# The same function is in the start.sh make-bootstrap-fixture.sh writes; change them together.
warn_unless_started_on_boot() {
    [ "$CONTAINER_RUNTIME" = podman ] || return 0
    command -v systemctl >/dev/null 2>&1 || return 0
    local dropin=true enabled=true
    case "$(systemctl cat podman-restart.service 2>/dev/null || true)" in
        *should-start-on-boot*|*restart-policy=unless-stopped*) dropin=false ;;
    esac
    systemctl is-enabled --quiet podman-restart.service 2>/dev/null || enabled=false
    if [ "$dropin" = false ] && [ "$enabled" = true ]; then
        return 0
    fi
    echo
    echo "Warning: the platform will not start by itself after this host restarts."
    echo "Podman leaves that to podman-restart.service. To set it up:"
    echo
    if [ "$dropin" = true ]; then
        echo "  sudo mkdir -p /etc/systemd/system/podman-restart.service.d"
        printf '%s\n' "  printf '[Service]\\nExecStart=/usr/bin/podman start --all --filter restart-policy=unless-stopped\\n' \\"
        echo "      | sudo tee /etc/systemd/system/podman-restart.service.d/unless-stopped.conf"
        echo "  sudo systemctl daemon-reload"
    fi
    echo "  sudo systemctl enable podman-restart.service"
    echo
}

# The TLS proxy overlay is selected the same way bootstrap.sh selects it — a
# PROXY_DOMAIN value in .env. This is not cosmetic: a stack brought up with the
# overlay has to be updated with it too, or `up -d` treats the running caddy
# container as an orphan and the deployment loses its TLS terminator mid-update.
# The account every container runs as, EPICURRENTS_UID / EPICURRENTS_GID in .env.
# A deployment whose .env names neither predates the setting and runs as 1000.
deploy_id() {
    local value
    value="$(grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "' || true)"
    case "$value" in
        ""|*[!0-9]*) value=1000 ;;
    esac
    printf '%s' "$value"
}
DEPLOY_UID="$(deploy_id EPICURRENTS_UID)"
DEPLOY_GID="$(deploy_id EPICURRENTS_GID)"
PROXY_ENABLED=false
if [ -f .env ] && grep -qE '^PROXY_DOMAIN=[^[:space:]]' .env; then
    COMPOSE+=(-f docker-compose.proxy.yml)
    PROXY_ENABLED=true
fi
# The audit-chain anchoring overlay follows the same rule, keyed off an
# ACTIVITY_ANCHOR_URL value in .env: the recreate at the end of an update drops
# whatever the compose set does not name, and celery recreated without this
# overlay stops publishing anchors with nothing logged. The two secret files are
# part of the condition because compose refuses a secret whose file is missing,
# which would fail the update of a deployment that set the URL ahead of the key.
ANCHOR_OVERLAY=examples/evidence-host/docker-compose.anchor.yml
if [ -f .env ] && grep -qE '^ACTIVITY_ANCHOR_URL=[^[:space:]]' .env \
    && [ -f "$ANCHOR_OVERLAY" ] && [ -f anchor-signing-key ] && [ -f shipper-password ]; then
    COMPOSE+=(-f "$ANCHOR_OVERLAY")
fi
UPDATE_DIR="./update"
BACKUP_DIR="./backups"
KEEP_BACKUPS=3
MAINTENANCE_FLAG="$UPDATE_DIR/maintenance.json"
# An update that began changing the tree and has neither completed nor been
# rolled back names its pre-update snapshot here. While it does, a new update
# is refused and that snapshot is never pruned: retrying a failed update would
# otherwise snapshot the half-updated tree each time and rotate the real
# pre-update snapshot out.
UNFINISHED_MARKER="$BACKUP_DIR/.update-unfinished"
UNFINISHED_SNAPSHOT=""
# The installed release's file list, kept so the next update can prune what it
# shipped and the new package does not. A root file, so the code snapshot
# carries it and a rollback restores it with the code it describes.
INSTALLED_FILELIST="./.epicurrents-files"
# The list of the package an update is about to overlay, kept in its pre-update
# snapshot: what a rollback to that snapshot takes out of the tree again.
INCOMING_FILELIST="incoming-files"
# How long the restore waits for the locks the schema drop needs before giving
# up. Anything still connected — a backup dumping the database, a stray shell —
# holds a share lock the drop cannot get past, and without a bound the rollback
# hangs rather than failing. Overridable for tests; there is no reason to change
# it on a deployment.
RESTORE_LOCK_TIMEOUT="${UPDATE_RESTORE_LOCK_TIMEOUT:-60s}"

[ -f .env ] || die "No .env in $ROOT — initialize the deployment first (./start.sh in a distribution, or 'python manage.py init_env' in a checkout)."
# --check-archive reads the package and the tree, and --prune-snapshots the
# backups/ directory; neither drives a container.
[ -n "$CHECK_ARCHIVE" ] || [ "$PRUNE_ONLY" = true ] || [ -n "$CONTAINER_RUNTIME" ] \
    || die "No container runtime found — this needs Docker Engine or Podman, either one with Compose v2."

# ── Helpers ───────────────────────────────────────────────────────────────────

# Files that hold a site's secrets, matched by name at any depth: an env file
# other than the .env.example template, a private key, certificate or key
# store, an SSH private key, and the credential files the evidence-host
# overlay reads at the deployment root. A
# package never carries one (the packager excludes the same names, and
# scripts/tests/test_update_secrets.py keeps the lists equal), the content
# screen refuses one, the overlay never writes one and the prune never removes
# one: the target's own file of that name stays the target's.
SECRET_FILE_NAMES=(.env '.env.*' '*.pem' '*.key' '*.p12' '*.pfx' id_rsa id_ecdsa id_ed25519 shipper-password anchor-signing-key smtp-password watchdog-url)
SECRET_FILE_RE='(^|/)(\.env|\.env\.[^/]*|[^/]*\.pem|[^/]*\.key|[^/]*\.p12|[^/]*\.pfx|id_rsa|id_ecdsa|id_ed25519|shipper-password|anchor-signing-key|smtp-password|watchdog-url)/?$'

is_secret_path() {
    # $1 = a relative path. True when its last component is a secret's name.
    local base="${1##*/}"
    [ "$base" != .env.example ] || return 1
    case "$base" in
        .env|.env.*|*.pem|*.key|*.p12|*.pfx|id_rsa|id_ecdsa|id_ed25519|shipper-password|anchor-signing-key|smtp-password|watchdog-url) return 0 ;;
    esac
    return 1
}

confirm() {
    # $1 = prompt. Returns 0 to proceed. --yes bypasses the prompt.
    if [ "$ASSUME_YES" = true ]; then
        return 0
    fi
    printf '\033[1m%s [y/N] \033[0m' "$1"
    read -r reply
    [[ "${reply:-N}" =~ ^[Yy]$ ]]
}

env_value() {
    # $1 = key in .env. Quotes and surrounding spaces dropped; empty if absent.
    env_file_value .env "$1"
}

env_file_value() {
    # $1 = an env file, $2 = key. As env_value, for a file other than .env.
    # `|| true`: grep finding nothing fails the pipeline under pipefail, and an
    # assignment from it would end the run without a word.
    grep -E "^$2=" "$1" 2>/dev/null | sed -n '1{s/^[^=]*=//; s/^[[:space:]]*//; s/[[:space:]]*$//; s/^"\(.*\)"$/\1/; s/^'"'"'\(.*\)'"'"'$/\1/; p;}' || true
}

linked_tree() {
    # The linked-recordings tree when .env places it inside the deployment, as
    # a path relative to the root; nothing when it is the default, lies
    # elsewhere, or is spelled with a character a tar or rsync pattern reads.
    local path
    path="$(env_value RECORDINGS_LINKED_HOST_PATH)"
    case "$path" in
        "$ROOT_REAL"/*) path="${path#"$ROOT_REAL"/}" ;;
    esac
    path="${path#./}"
    path="${path%/}"
    case "$path" in
        ""|/*|.|./*|*/.|*/./*|..|../*|*/..|*/../*|*//*|*[][*?\\]*) return 0 ;;
    esac
    printf '%s\n' "$path"
}

data_trees() {
    # The directories under the root that hold the deployment's own files and
    # never a release's: no snapshot carries them and no rollback writes them.
    # The recordings linked in place are read where they lie, so a copy of an
    # older one put back over it would change a recording under the database.
    printf '%s\n' linked local testdata
    linked_tree
}

service_running() {
    # $1 = compose service name.
    "${COMPOSE[@]}" ps "$1" 2>/dev/null | grep -q "running\|Up"
}

ensure_db_up() {
    if service_running db; then
        return 0
    fi
    warn "Database container is not running; starting it."
    "${COMPOSE[@]}" up -d db
    printf '    Waiting for PostgreSQL'
    for _ in $(seq 1 60); do
        if "${COMPOSE[@]}" exec -T db pg_isready -q 2>/dev/null; then
            printf '\n'
            return 0
        fi
        printf '.'
        sleep 1
    done
    printf '\n'
    die "PostgreSQL did not become ready within 60s."
}

installed_version() {
    # The version of the code in the tree, from the one module that carries it.
    # Empty when the tree has none (a checkout that predates the module).
    sed -n '/^__version__ = "/{s/^__version__ = "\([^"]*\)".*/\1/p;q;}' "$ROOT/epicurrents/version.py" 2>/dev/null || true
}

applied_migrations() {
    # The migrations the database records as applied, one app.name per line,
    # sorted. Read from the table rather than through showmigrations, which
    # lists only the migration files the current code carries. Empty when the
    # table does not exist yet, which is a database nothing has migrated.
    # Non-zero when the database could not be asked: an empty answer then
    # would read as "nothing changed" and license a code-only rollback.
    local rows err rc=0
    err="$(mktemp)"
    # SC2016: $POSTGRES_* must expand inside the db container's shell, not here.
    # shellcheck disable=SC2016
    rows="$("${COMPOSE[@]}" exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -At -F . -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT app, name FROM django_migrations ORDER BY 1, 2"' 2>"$err")" \
        || rc=$?
    if [ "$rc" -ne 0 ]; then
        if grep -q 'relation "django_migrations" does not exist' "$err"; then
            rc=0
            rows=""
        fi
    fi
    rm -f "$err"
    [ "$rc" -eq 0 ] || return 1
    [ -z "$rows" ] || printf '%s\n' "$rows" | LC_ALL=C sort
}

version_gt() {
    # $1 > $2, both plain MAJOR.MINOR.PATCH — the only shape the platform's
    # version module admits, so no pre-release ordering is needed here.
    local a b i
    IFS=. read -r -a a <<< "$1"
    IFS=. read -r -a b <<< "$2"
    for i in 0 1 2; do
        if [ "${a[i]:-0}" -gt "${b[i]:-0}" ]; then return 0; fi
        if [ "${a[i]:-0}" -lt "${b[i]:-0}" ]; then return 1; fi
    done
    return 1
}

is_version() {
    [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
}

sha256_of() {
    # The caller has checked that one of the two exists: a die() here would
    # exit only the command substitution it runs in.
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    else
        shasum -a 256 "$1" | awk '{print $1}'
    fi
}

require_sha256_tool() {
    command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 \
        || die "Neither sha256sum nor shasum is available; the package hash cannot be checked."
}

# ── Private working space and mutual exclusion ────────────────────────────────
# update/ is bind-mounted read-write into the web containers, so whatever sits
# there may have been put there by a compromised web tier — and this script
# may run as root. Nothing is written through a name in update/: files are
# built in a private directory and renamed into place, and an archive picked
# up from there is copied out before it is verified. The private directory
# lives under backups/, which no container mounts, so it shares the
# deployment's filesystem (a rename stays a rename) and its disk check.

# What a root run writes there it writes for an account that owns the directory
# and can put a link at any name in it. So a file is built in the private
# directory and renamed into place, the lock is opened only when it is a plain
# file, a snapshot directory is made rather than found, and a link is neither
# followed nor read. The names are still resolved by path: an account that swaps
# one while a run is under way is not kept out, only one that planted it before.

PRIVATE=""

check_backup_link() {
    # backups/ itself may be a link to another disk. Run as root, one is
    # followed only when the tree's owner could have written there anyway or
    # when root made it: anything else would have root restrict and fill a
    # directory of somebody else's choosing. GNU stat only, like the ownership
    # preflight.
    [ -L "$BACKUP_DIR" ] && [ "$(id -u)" = 0 ] || return 0
    local owner
    owner="$(stat -c %u . 2>/dev/null || true)"
    [ -n "$owner" ] || return 0
    [ "$(stat -c %u "$BACKUP_DIR" 2>/dev/null || true)" != 0 ] || return 0
    [ "$(stat -L -c %u "$BACKUP_DIR" 2>/dev/null || true)" != "$owner" ] || return 0
    die "$BACKUP_DIR is a link to a directory that does not belong to the account that owns $ROOT, so this run, as root, does not follow it. Hand the directory it leads to to that account, or make the link again as root."
}

place_file() {
    # $1 = a file in the private directory, $2 = where it goes. A rename
    # replaces whatever stands at the name, a link included, and never writes
    # through it. -T keeps a directory at the name from turning the rename into
    # a move into it; where mv has no -T, such a name is refused instead.
    if mv -T "$1" "$2" 2>/dev/null; then
        :
    elif [ -d "$2" ] || [ -L "$2" ]; then
        die "$2 is a directory or a link; remove it and re-run."
    else
        mv -f "$1" "$2"
    fi
}

unfinished_snapshot() {
    # The snapshot an unfinished update names, or nothing. A link is not read:
    # its target would end up in a message.
    [ -f "$UNFINISHED_MARKER" ] && [ ! -L "$UNFINISHED_MARKER" ] || return 0
    cat "$UNFINISHED_MARKER" 2>/dev/null || true
}

ensure_backup_dir() {
    # backups/ holds full database dumps and copies of .env, so it is the
    # owner's alone whatever the umask was: 0700, and handed to the tree's
    # owner when root made it, so the deployment account can still take and
    # restore its own snapshots. A directory an earlier version left 0755 is
    # tightened on the next run. The chmod may fail for a run that is neither
    # its owner nor root, which then could not write a snapshot anyway.
    check_backup_link
    if [ ! -d "$BACKUP_DIR" ]; then
        mkdir -p "$BACKUP_DIR"
        if [ "$(id -u)" = 0 ]; then
            local owner
            owner="$(stat -c %u:%g . 2>/dev/null || true)"
            [ -z "$owner" ] || chown "$owner" "$BACKUP_DIR"
        fi
    fi
    chmod 0700 "$BACKUP_DIR" 2>/dev/null || warn "Could not make $BACKUP_DIR private (chmod 0700); its snapshots hold a database dump and .env."
}

protect_env_file() {
    # .env holds every secret the deployment has. It is the owner's alone:
    # compose reads it on the host as the invoking account, the production
    # overlay mounts no checkout, and the dev bind mount reads it as
    # EPICURRENTS_UID, the account that owns the tree. Tightened on every
    # mutating run, and after a restore that may have recreated the file
    # from an older snapshot.
    [ -f .env ] || return 0
    chmod 0600 .env 2>/dev/null || warn "Could not make .env private (chmod 0600); it is readable by $(stat -c %A .env 2>/dev/null || echo others)."
}

restore_env() {
    # $1 = the snapshot whose .env to put back. A setting rotated after the
    # snapshot was taken keeps the value it has now: the old one is a credential
    # that has since been revoked, or a passphrase that opens nothing any more.
    # .env.rotated names such settings, a name and a UTC time per line, never a
    # value: the host agent writes it when it applies a sealed file, an operator
    # as docs/operations.md says when rotating a generated one. A
    # snapshot whose name carries no time counts as older than all of them.
    local stamp="" key
    [[ "$(basename "$1")" =~ -([0-9]{8}-[0-9]{6})$ ]] && stamp="${BASH_REMATCH[1]}"
    private_dir
    : > "$PRIVATE/env.keep"
    if [ -f .env.rotated ] && [ ! -r .env.rotated ]; then
        warn ".env.rotated cannot be read, so a secret rotated since the snapshot comes back as it was; set it again by hand."
    elif [ -f .env.rotated ] && [ ! -L .env.rotated ] && [ -f .env ]; then
        LC_ALL=C awk -F '\t' -v stamp="$stamp" \
            '$1 ~ /^[A-Z][A-Z0-9_]*$/ && $2 ~ /^[0-9]+-[0-9]+$/ && ($2 "") >= (stamp "") && !seen[$1]++ { print $1 }' \
            .env.rotated > "$PRIVATE/env.keep"
    fi
    if [ ! -s "$PRIVATE/env.keep" ]; then
        cp "$1/.env" ./.env
    else
        # Whole lines move, so no value passes through a shell or an argument.
        LC_ALL=C awk '
            function name(line) {
                sub(/^[ \t]*(export[ \t]+)?/, "", line)
                if (line !~ /^[A-Za-z_][A-Za-z0-9_]*[ \t]*=/) return ""
                sub(/[ \t]*=.*/, "", line)
                return line
            }
            FILENAME == ARGV[1] { keep[$0] = 1; next }
            FILENAME == ARGV[2] { key = name($0); if (key in keep) now[key] = $0; next }
            { key = name($0) }
            key in now { if (!(key in done)) { print now[key]; done[key] = 1 } next }
            { print }
            END { for (key in now) if (!(key in done)) print now[key] }
        ' "$PRIVATE/env.keep" .env "$1/.env" > "$PRIVATE/env.restored"
        cat "$PRIVATE/env.restored" > .env
        rm -f "$PRIVATE/env.restored"
        while IFS= read -r key; do
            ! grep -qE "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" .env \
                || ok "$key keeps its current value, set after this snapshot was taken"
        done < "$PRIVATE/env.keep"
    fi
    rm -f "$PRIVATE/env.keep"
    protect_env_file
}

private_dir() {
    # Created on first use, root's (or the runner's) alone, removed at exit.
    # It sets PRIVATE and prints nothing, and is never called in a command
    # substitution: a subshell would make a directory of its own on every call
    # and leave the exit trap none to remove, a copy of the package each run.
    if [ -z "$PRIVATE" ]; then
        ensure_backup_dir
        PRIVATE="$(mktemp -d "$BACKUP_DIR/.update-private.XXXXXX")"
        chmod 0700 "$PRIVATE"
    fi
}

check_rsync_reaches_backups() {
    # An update copies the package into the tree with rsync, and a rollback the
    # snapshot's code, both from the private directory. Where SELinux confines
    # rsync, as it does under the host agent, a backups/ on another disk without
    # the label of the deployment is out of its reach. Found out at the copy,
    # the stack is down and the rollback fails at the same place, so it is asked
    # before anything stops. A real copy: --dry-run reports success for a file it
    # could not open.
    command -v rsync >/dev/null 2>&1 || return 0
    private_dir
    echo probe > "$PRIVATE/rsync-probe"
    if ! rsync "$PRIVATE/rsync-probe" "$PRIVATE/rsync-probe-copy" >/dev/null; then
        local real
        real="$(cd "$BACKUP_DIR" && pwd -P)"
        # semanage takes a regular expression, so what the path has of one is escaped.
        die "rsync cannot read under $BACKUP_DIR, so neither an update nor a rollback could copy the code from there. Nothing was changed. On a host with SELinux, the directory lacks the label of the deployment, as one that $BACKUP_DIR links to can; set it and run again:
    sudo semanage fcontext -a -t container_file_t '$(printf '%s' "$real" | sed 's/[][\.*^$+?(){}|]/\\&/g')(/.*)?'
    sudo restorecon -R '$real'"
    fi
    rm -f "$PRIVATE/rsync-probe" "$PRIVATE/rsync-probe-copy"
}

take_run_lock() {
    # One mutating run at a time. Two runs would prune each other's snapshots
    # and interleave their overlays; the lock file is under backups/, out of
    # the web tier's reach. Held until exit. Without flock (not a deployment
    # host) the runs are the operator's to keep apart.
    command -v flock >/dev/null 2>&1 || return 0
    ensure_backup_dir
    # The file outlives the run, so one that root created (the host agent runs
    # under umask 077) would shut the deployment account out of every later
    # run, a rollback included. Handed over on each root run, which also mends
    # a file an earlier version left behind. Never removed: a run holding it
    # and a run on a new file of the same name would not see each other.
    local lock="$BACKUP_DIR/.update.lock"
    if [ -L "$lock" ] || { [ -e "$lock" ] && [ ! -f "$lock" ]; }; then
        die "$lock is not a plain file, so this run does not open it. Remove it and run again."
    fi
    # A second name for some other file: handing the lock over would hand over
    # that file. The kernel lets no account link a file it does not own while
    # fs.protected_hardlinks is on, which is a setting.
    if [ -e "$lock" ] && [ "$(stat -c %h "$lock" 2>/dev/null || stat -f %l "$lock" 2>/dev/null || echo 1)" != 1 ]; then
        die "$lock is a hard link to another file, so this run does not open it. Remove it and run again."
    fi
    if [ -e "$lock" ] && [ ! -w "$lock" ]; then
        die "$lock belongs to another account, so this run cannot take the lock. An update the host agent ran left it so. Hand it to this account and run again:
    sudo chown $(id -u):$(id -g) $ROOT/${lock#./}"
    fi
    # Opened to append, which empties nothing.
    exec 8>>"$lock"
    hand_to_tree_owner "$lock"
    flock -n 8 || refuse locked "Another update.sh is running against $ROOT. Wait for it to finish."
    # A run that was killed leaves its private directory behind, and versions
    # 3 to 6 left one or more on every run. A day is longer than any run lasts,
    # so nothing in use is that old.
    find "$BACKUP_DIR" -maxdepth 1 -type d -name '.update-private.*' -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
}

# ── The maintenance flag ──────────────────────────────────────────────────────
# A file rather than a database row, because the rollback restores the database
# and would erase a row mid-way through the very operation the flag announces.
# It lives under update/, which every sync and snapshot in this script excludes,
# so neither direction of an update touches it. Written before anything else
# changes and removed by the exit trap below; a caller that manages the flag's
# lifecycle itself passes --keep-lock, and a pre-existing flag is then left as
# it is rather than overwritten, since it carries that caller's own fields.
# Without --keep-lock a flag this run did not write is a refusal: it belongs to
# the host agent mid-job, or to a run that left the stack stopped.

FLAG_WRITTEN=false
SERVICES_STOPPED=false
WORKERS_STOPPED=false
TREE_CHANGED=false
# A snapshot directory that is still being filled, and still root's.
SNAPSHOT_IN_PROGRESS=""
tmp=""

flag_present() {
    [ -e "$MAINTENANCE_FLAG" ] || [ -L "$MAINTENANCE_FLAG" ]
}

refuse_foreign_flag() {
    if [ "$KEEP_LOCK" = false ] && flag_present; then
        refuse locked "A maintenance flag is already up ($MAINTENANCE_FLAG): the host agent is carrying out a job, or an earlier run left the stack stopped. Wait for the job, or remove the file once the deployment is known to be in order, then re-run."
    fi
}

write_maintenance_flag() {
    # $1 = phase, $2 = message for the people locked out.
    if [ "$KEEP_LOCK" = true ] && flag_present; then
        return 0
    fi
    if [ ! -d "$UPDATE_DIR" ]; then
        # A checkout deployment may not have the directory yet. Created by root
        # it would belong to root, and the account the containers run as could
        # then never write under it; hand it to whoever owns the tree. GNU stat
        # only, like the ownership preflight — elsewhere the chown is skipped.
        mkdir "$UPDATE_DIR"
        chown "$(stat -c %u:%g . 2>/dev/null)" "$UPDATE_DIR" 2>/dev/null || true
    fi
    local now staged
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    private_dir
    staged="$PRIVATE/maintenance.json"
    printf '{"protocol": 1, "phase": "%s", "job_id": null, "since": "%s", "expected_until": null, "message": "%s"}\n' \
        "$1" "$now" "$2" > "$staged"
    chmod 0644 "$staged"
    place_file "$staged" "$MAINTENANCE_FLAG"
    FLAG_WRITTEN=true
}

cleanup() {
    local rc=$?
    [ -n "$tmp" ] && rm -rf "$tmp"
    [ -n "$PRIVATE" ] && rm -rf "$PRIVATE"
    [ -d "$SNAPSHOT_IN_PROGRESS" ] && hand_to_tree_owner "$SNAPSHOT_IN_PROGRESS"
    if [ "$rc" -ne 0 ] && [ "$TREE_CHANGED" = false ] && [ "$WORKERS_STOPPED" = true ] && [ "$SERVICES_STOPPED" = false ]; then
        # Stopped for the dump, and the run ended before it changed anything:
        # bring the workers back as they were.
        warn "Restarting the workers stopped for the snapshot"
        if [ "$SKIP_BEAT" = true ]; then
            "${COMPOSE[@]}" up -d celery || true
        else
            "${COMPOSE[@]}" up -d celery celery-beat || true
        fi
    fi
    if [ "$rc" -ne 0 ] && [ "$TREE_CHANGED" = true ] && [ "$ROLLBACK" = false ]; then
        warn "The run failed after it began changing the deployment. The pre-update snapshot is complete:"
        warn "  ./update.sh --rollback${UNFINISHED_SNAPSHOT:+ --snapshot $UNFINISHED_SNAPSHOT}"
        warn "restores the code, the database and .env as they were before this run."
    fi
    if [ "$FLAG_WRITTEN" = true ] && [ "$KEEP_LOCK" = false ]; then
        if [ "$rc" -ne 0 ] && { [ "$SERVICES_STOPPED" = true ] || [ "$TREE_CHANGED" = true ]; }; then
            # The stack was taken down and not brought back, or the tree is
            # half-updated, so the platform is not serving what it should; the
            # flag is what tells anyone who reaches it why. Removing it would
            # let writes onto a deployment that is about to be rolled back.
            warn "Leaving the maintenance flag in place ($MAINTENANCE_FLAG). Remove the file once the"
            warn "deployment is repaired or rolled back."
        else
            rm -f "$MAINTENANCE_FLAG"
        fi
    fi
}
trap cleanup EXIT

# ── Package verification ──────────────────────────────────────────────────────
# Everything an archive is checked for before a byte of it is extracted, in the
# order that matters: the signature first, because it is what makes the rest
# of the manifest worth reading; then the hash, which is what binds the tarball
# to the manifest; then the listing, which is read but never unpacked; then the
# versions. --check-archive runs exactly this and stops. The update path runs
# it before the snapshot, so a refused package changes nothing.

ARCHIVE_TOP=""
ARCHIVE_PREFIX=""
ARCHIVE_UNPACKED_BYTES=0
ARCHIVE_CONVERTERS=""
PKG_MANIFEST=""
PKG_VERSION=""
PKG_SHA256=""
INSTALLED_VERSION=""
# Set by check_archive when --adopt-plugins changes the plugin set: the list to
# write, in the manifest's order, and the plugins it no longer enables.
PLUGINS_CHANGE=false
# Set by check_archive when the manifest names the plugins the package carries.
CARRIES_PLUGINS=false
ADOPTED_PLUGINS=""
DROPPED_PLUGINS=""
SIGNATURE_STATE=unsigned

manifest_value() {
    # $1 = manifest path, $2 = key. Prints the value: strings unquoted, null as
    # empty, a list as comma-separated items. Relies on the shape the packager
    # writes — one key per line, lists inline — which release_sign.py fixes.
    local raw
    raw="$(sed -n "s/^  \"$2\": \(.*\)\$/\1/p" "$1")"
    raw="${raw%$'\r'}"
    raw="${raw%,}"
    case "$raw" in
        \"*\") raw="${raw#\"}"; raw="${raw%\"}" ;;
        null)  raw="" ;;
        \[*\]) raw="${raw#[}"; raw="${raw%]}"; raw="$(printf '%s' "$raw" | tr -d '" ')" ;;
    esac
    printf '%s' "$raw"
}

normalise_list() {
    # A comma-separated list, sorted and deduplicated, so two spellings of the
    # same plugin set compare equal.
    printf '%s' "$1" | tr ',' '\n' | sed '/^[[:space:]]*$/d; s/^[[:space:]]*//; s/[[:space:]]*$//' | LC_ALL=C sort -u | paste -sd, - 2>/dev/null || true
}

verify_manifest_signature() {
    # $1 = manifest, $2 = base64 signature file, $3 = public key (PEM).
    # 0: verifies. 1: does not. 2: no tool on this host can check it.
    # openssl pkeyutl handles Ed25519 from OpenSSL 3; LibreSSL and 1.1 do not,
    # so a host with an older one falls back to python3 with cryptography.
    local sigbin rc
    sigbin="$(mktemp)"
    if ! base64 -d < "$2" > "$sigbin" 2>/dev/null; then
        rm -f "$sigbin"
        return 1
    fi
    if command -v openssl >/dev/null 2>&1 && openssl version 2>/dev/null | grep -qE '^OpenSSL [3-9]'; then
        if openssl pkeyutl -verify -pubin -inkey "$3" -rawin -in "$1" -sigfile "$sigbin" >/dev/null 2>&1; then
            rc=0
        else
            rc=1
        fi
        rm -f "$sigbin"
        return $rc
    fi
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import cryptography' 2>/dev/null; then
        if python3 - "$1" "$sigbin" "$3" <<'PY' >/dev/null 2>&1
import sys
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
manifest, signature, key = (open(path, "rb").read() for path in sys.argv[1:4])
try:
    serialization.load_pem_public_key(key).verify(signature, manifest)
except (InvalidSignature, ValueError):
    sys.exit(1)
PY
        then
            rc=0
        else
            rc=1
        fi
        rm -f "$sigbin"
        return $rc
    fi
    rm -f "$sigbin"
    return 2
}

VERIFIED_KEY=""

verify_against_keys() {
    # $1 = manifest, $2 = signature file, then the keys to try, in order.
    # 0 when one verifies (VERIFIED_KEY names it), 1 when none does, 2 when
    # nothing on this host can check a signature. A key that is not there is
    # skipped: the successor a release announces exists only after that
    # release was applied.
    local manifest="$1" sig="$2" key rc
    shift 2
    for key in "$@"; do
        [ -f "$key" ] || continue
        verify_manifest_signature "$manifest" "$sig" "$key" && rc=0 || rc=$?
        case "$rc" in
            0) VERIFIED_KEY="$key"; return 0 ;;
            1) ;;
            *) return 2 ;;
        esac
    done
    return 1
}

inspect_archive_listing() {
    # Reads the member list and refuses anything an overlay must not receive.
    # Sets ARCHIVE_TOP (the single wrapper directory) and ARCHIVE_PREFIX ("./"
    # when the archive was packed with a leading ./).
    local names verbose tops top count inner secrets
    # Here-strings, never `printf … | grep -q`: under pipefail a grep that exits
    # on its first match kills a producer still writing with SIGPIPE, and a
    # listing longer than one stdio buffer then reads as "no match" — which
    # refused a valid package on a real host while the same check, run a
    # minute earlier, had passed.
    names="$(tar -tzf "$ARCHIVE" 2>/dev/null)" || refuse contents "Cannot read the archive: $ARCHIVE is not a gzipped tar file, or is truncated."
    [ -n "$names" ] || refuse contents "The archive is empty: $ARCHIVE"
    # Member names as tar will extract them: `a/./b` and `a//b` both land at
    # `a/b`, so the checks below look at the same spelling tar acts on.
    names="$(printf '%s\n' "$names" | sed 's|/\./|/|g; s|//*|/|g; s|/\./|/|g; s|/\.$||')"
    if grep -qE '^/|(^|/)\.\.(/|$)' <<< "$names"; then
        refuse contents "Refusing the archive: it carries an absolute path or a '..' component, which would extract outside the deployment."
    fi
    case "$names" in
        ./*) ARCHIVE_PREFIX="./" ;;
        *)   ARCHIVE_PREFIX="" ;;
    esac
    tops="$(printf '%s\n' "$names" | sed 's|^\./||; /^$/d; /^\.$/d; s|/.*||' | LC_ALL=C sort -u)"
    count="$(printf '%s\n' "$tops" | sed '/^$/d' | wc -l | tr -d ' ')"
    if [ "$count" != 1 ]; then
        if grep -q '^\._' <<< "$tops"; then
            refuse contents "Refusing the archive: it carries macOS extended-attribute members (._*). Rebuild it with COPYFILE_DISABLE=1, which the packager's --tarball does."
        fi
        refuse contents "Refusing the archive: expected exactly one top-level directory, found $count ($(printf '%s' "$tops" | tr '\n' ' ')). A distribution wraps its files in one versioned directory."
    fi
    top="$tops"
    # The paths inside the wrapper. Every member starts with the wrapper by
    # construction, so it is cut off rather than matched: a directory name is
    # data, and data built into a regular expression is a regular expression.
    inner="$(printf '%s\n' "$names" | sed 's|^\./||' | cut -s -d/ -f2- | sed '/^$/d')"
    if [ -z "$inner" ]; then
        refuse contents "Refusing the archive: its only top-level entry ($top) is not a directory."
    fi
    if grep -qE '^(\.env|\.git|backups|update|\.epicurrents-files)(/|$)' <<< "$inner"; then
        refuse contents "Refusing the archive: it carries .env, .git/, backups/, update/ or .epicurrents-files, which belong to the deployment and never to a package."
    fi
    if grep -qE '(^|/)\.git(/|$)' <<< "$names"; then
        refuse contents "Refusing the archive: it carries a .git directory."
    fi
    # A site's secrets at any depth: a project's or plugin's own .env, a
    # private key. The packager leaves them out; one in a package came from
    # the builder's working tree and would replace the target's own file.
    secrets="$(grep -E "$SECRET_FILE_RE" <<< "$inner" | grep -vE '(^|/)\.env\.example/?$' || true)"
    if [ -n "$secrets" ]; then
        refuse contents "Refusing the archive: it carries files that hold a site's secrets ($(head -5 <<< "$secrets" | paste -sd, -)). An env file or a private key belongs to the deployment it was made for and never ships in a package; rebuild it with the current packager."
    fi
    verbose="$(tar -tzvf "$ARCHIVE" 2>/dev/null)" || refuse contents "Cannot list the archive: $ARCHIVE"
    if grep -qE '^[lh]' <<< "$verbose"; then
        refuse contents "Refusing the archive: it carries symbolic or hard links. An overlay that follows a link can write outside the tree; the packager refuses to build one."
    fi
    # Device nodes and pipes have no place in a code tree, and an extraction run
    # as root would create them; setuid or setgid bits survive rsync -a the
    # same way and turn a file in the deployment account's tree into something else.
    if grep -qE '^[bcp]' <<< "$verbose"; then
        refuse contents "Refusing the archive: it carries a device node or a named pipe."
    fi
    if grep -qE '^.{3}[sS]|^.{6}[sS]' <<< "$verbose"; then
        refuse contents "Refusing the archive: it carries a setuid or setgid file."
    fi
    # What the archive unpacks to, for the disk check before the overlay: the
    # size column of the verbose listing, summed.
    ARCHIVE_UNPACKED_BYTES="$(awk '{ total += $3 } END { printf "%d", total }' <<< "$verbose")"
    # The converter checkouts the package carries, one name per line: what its
    # image will install. Read from the listing rather than the manifest, so a
    # package without one is held to the same rule.
    ARCHIVE_CONVERTERS="$(sed -n 's|^bundled-converters/\([^/][^/]*\)/..*|\1|p' <<< "$inner" | LC_ALL=C sort -u)"
    # The plugin directories it carries, for --adopt-plugins.
    ARCHIVE_PLUGINS="$(sed -n 's|^plugins/\([^/][^/]*\)/..*|\1|p' <<< "$inner" | LC_ALL=C sort -u)"
    ARCHIVE_TOP="$top"
}

check_bundled_converters() {
    # The image installs every directory under bundled-converters/, so a
    # package without one the deployment has rebuilds an image that has lost
    # that format, and its uploads fail with nothing naming the cause. Adding
    # one is allowed. Dropping one deliberately is a shell act: remove the
    # directory, then apply the package.
    local name missing=""
    [ -d "$ROOT/bundled-converters" ] || return 0
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        grep -qxF -- "$name" <<< "$ARCHIVE_CONVERTERS" || missing="$missing${missing:+, }$name"
    done < <(cd "$ROOT/bundled-converters" && find . -mindepth 1 -maxdepth 1 -type d | sed 's|^\./||' | LC_ALL=C sort)
    if [ -n "$missing" ]; then
        refuse incompatible "The package does not carry the converter(s) $missing that this deployment's image installs. Build it with --with-converter for each, or remove bundled-converters/<name> from the deployment first to drop one on purpose."
    fi
    if [ -n "$ARCHIVE_CONVERTERS" ]; then
        ok "Package carries the converters $(paste -sd, - <<< "$ARCHIVE_CONVERTERS")"
    fi
}

check_adopted_plugins() {
    # A plugin list --adopt-plugins is about to write must name only plugins
    # the package carries: the platform refuses to boot with one it cannot
    # find. The packager never builds such a package; a manifest is still only
    # what someone signed.
    local name missing=""
    [ "$PLUGINS_CHANGE" = true ] || return 0
    for name in ${ADOPTED_PLUGINS//,/ }; do
        grep -qxF -- "$name" <<< "$ARCHIVE_PLUGINS" || missing="$missing${missing:+, }$name"
    done
    [ -z "$missing" ] || refuse incompatible "The manifest names the plugin(s) $missing, which the package does not carry."
    emit "plugins_set=$ADOPTED_PLUGINS"
}

check_carried_plugins() {
    # Every plugin .env enables must be a tree in the archive, whatever the
    # manifest says it carries: the platform refuses to boot with an enabled
    # plugin it cannot find.
    local name missing=""
    [ "$CARRIES_PLUGINS" = true ] || return 0
    for name in $(env_value EPICURRENTS_PLUGINS | tr ',' ' '); do
        grep -qxF -- "$name" <<< "$ARCHIVE_PLUGINS" || missing="$missing${missing:+, }$name"
    done
    [ -z "$missing" ] || refuse incompatible "This deployment enables the plugin(s) $missing in EPICURRENTS_PLUGINS, and the archive does not carry them, though its manifest says it does."
}

set_env_plugins() {
    # Writes ADOPTED_PLUGINS as EPICURRENTS_PLUGINS: the first line that sets
    # the key is replaced, any later one dropped, and the key appended when no
    # line sets it. Rewritten through the existing file, which keeps its owner
    # and mode. Called after the snapshot that holds the previous .env, so a
    # rollback restores the plugin set with the code it belongs to. No other
    # setting a plugin reads is written, with the one exception below.
    [ "$PLUGINS_CHANGE" = true ] || return 0
    private_dir
    awk -v line="EPICURRENTS_PLUGINS=$ADOPTED_PLUGINS" '
        /^[[:space:]]*(export[[:space:]]+)?EPICURRENTS_PLUGINS=/ { if (!done) print line; done = 1; next }
        { print }
        END { if (!done) { print line } }
    ' .env > "$PRIVATE/env.plugins"
    # The dicom plugin refuses every upload until its UID key is set, and says
    # so only in a system check nothing here shows. One is generated when .env
    # has none, as enable_plugin.sh does, and one it has is never replaced: a
    # new key splits every study uploaded since from its later uploads.
    local keyed=false
    if grep -qxF dicom <<< "${ADOPTED_PLUGINS//,/$'\n'}" && [ -z "$(env_value DICOM_UID_KEY)" ]; then
        # A line that sets the key to nothing goes, so the file sets it once.
        { grep -v '^DICOM_UID_KEY=' "$PRIVATE/env.plugins" || true; } > "$PRIVATE/env.keyed"
        printf 'DICOM_UID_KEY=%s\n' "$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')" \
            >> "$PRIVATE/env.keyed"
        mv -f "$PRIVATE/env.keyed" "$PRIVATE/env.plugins"
        keyed=true
    fi
    cat "$PRIVATE/env.plugins" > .env
    rm -f "$PRIVATE/env.plugins"
    ok "EPICURRENTS_PLUGINS=$ADOPTED_PLUGINS in .env"
    [ "$keyed" = false ] || ok "DICOM_UID_KEY generated in .env"
    if [ -n "$DROPPED_PLUGINS" ]; then
        warn "No longer enabled: $DROPPED_PLUGINS. Their tables and data stay in the database; enabling them again finds them intact."
    fi
}

archive_member() {
    # $1 = path inside the wrapper directory. Streams the member to stdout, or
    # nothing when the archive has no such member; nothing touches the disk.
    tar -xzOf "$ARCHIVE" "${ARCHIVE_PREFIX}${ARCHIVE_TOP}/$1" 2>/dev/null || true
}

check_archive() {
    local manifest="$ARCHIVE.manifest.json" sig="$ARCHIVE.manifest.sig"
    local rc msg want have size want_size field pkg_project pkg_carried lacking pkg_plugins my_project my_plugins keys
    local present key no_key_hint
    info "Checking archive: $ARCHIVE"
    # The keys to try, in order. Without --release-key: the key at the
    # deployment root and, when a release announced a successor, the successor
    # beside it — the same pair the platform trusts at upload.
    keys=()
    if [ "${#RELEASE_KEYS[@]}" -gt 0 ]; then
        keys=("${RELEASE_KEYS[@]}")
    else
        keys=("$ROOT/RELEASE_KEY.pub")
        [ ! -f "$ROOT/RELEASE_KEY.next.pub" ] || keys+=("$ROOT/RELEASE_KEY.next.pub")
    fi
    present=""
    for key in "${keys[@]}"; do
        [ -f "$key" ] && present="$present${present:+, }$key"
    done
    # A package is applied only when its signature verifies against a
    # release key, unless the operator says otherwise, by flag, on this run;
    # the flag is honoured only for a file outside update/
    # (refuse_unsigned_from_spool). A deployment without a key therefore
    # needs one, or the flag, for every package. --require-signature, which
    # the host agent passes, holds whatever else is passed.
    if [ "$ALLOW_UNSIGNED" = false ]; then
        REQUIRE_SIGNATURE=true
    fi
    if [ -n "$present" ]; then
        no_key_hint=""
    else
        no_key_hint=" Install the release key of whoever builds your packages as $ROOT/RELEASE_KEY.pub (see docs/operations.md), or, for a package you built yourself, name it outside update/ with --archive FILE --allow-unsigned."
    fi

    if [ -f "$manifest" ]; then
        PKG_MANIFEST="$manifest"
        if [ -f "$sig" ]; then
            if [ -z "$present" ]; then
                SIGNATURE_STATE=unverifiable
                msg="The package is signed, but there is no release key to verify it against (looked for ${keys[*]}; pass --release-key PATH)."
                [ "$REQUIRE_SIGNATURE" = false ] || refuse signature "$msg$no_key_hint"
                warn "$msg"
            else
                verify_against_keys "$manifest" "$sig" "${keys[@]}" && rc=0 || rc=$?
                case "$rc" in
                    0)
                        SIGNATURE_STATE=verified
                        ok "Signature verified against $VERIFIED_KEY"
                        ;;
                    1)
                        refuse signature "The package signature does NOT verify against $present. Refusing it: the manifest or the signature was altered, or the package was signed with a different key."
                        ;;
                    *)
                        SIGNATURE_STATE=unverifiable
                        msg="The package is signed, but nothing on this host can check an Ed25519 signature (needs OpenSSL 3, or python3 with the cryptography package)."
                        [ "$REQUIRE_SIGNATURE" = false ] || refuse signature "$msg"
                        warn "$msg"
                        ;;
                esac
            fi
        else
            [ "$REQUIRE_SIGNATURE" = false ] || refuse signature "The package is not signed (no $sig), and update.sh applies only signed packages.${no_key_hint:- To apply it anyway, name it outside update/ with --archive FILE --allow-unsigned.}"
            warn "The package is not signed; its manifest is checked for consistency only."
        fi

        want="$(manifest_value "$manifest" sha256)"
        [ -n "$want" ] || refuse manifest "The manifest names no sha256; it is not a package manifest."
        require_sha256_tool
        have="$(sha256_of "$ARCHIVE")"
        [ "$want" = "$have" ] || refuse hash "The archive does not match its manifest: sha256 $have, manifest says $want. The file was altered or corrupted in transit."
        want_size="$(manifest_value "$manifest" size)"
        size="$(wc -c < "$ARCHIVE" | tr -d ' ')"
        [ -z "$want_size" ] || [ "$want_size" = "$size" ] || refuse hash "The archive does not match its manifest: $size bytes, manifest says $want_size."
        PKG_SHA256="$have"
        ok "Archive matches the manifest (sha256 ${have:0:12}…)"

        field="$(manifest_value "$manifest" manifest_version)"
        [ "$field" = 1 ] || refuse manifest "The manifest is version '$field'; this script understands version 1. Update update.sh first — the package carries a newer one at its root."
        field="$(manifest_value "$manifest" min_updater_version)"
        [[ "$field" =~ ^[0-9]+$ ]] || refuse manifest "The manifest's min_updater_version is not a number ('$field')."
        if [ "$field" -gt "$UPDATER_SCRIPT_VERSION" ]; then
            refuse updater_too_old "The package needs update.sh version $field and this is version $UPDATER_SCRIPT_VERSION. Replace this script with the package's copy (update.sh at its root) and re-run."
        fi
        PKG_VERSION="$(manifest_value "$manifest" version)"

        # A package for another project, or with another plugin set, applied
        # over this deployment would drop or add whole applications. The
        # manifest says what the package is; .env says what runs here.
        pkg_project="$(manifest_value "$manifest" project)"
        pkg_plugins="$(normalise_list "$(manifest_value "$manifest" plugins)")"
        my_project="$(env_value EPICURRENTS_PROJECT)"
        my_plugins="$(normalise_list "$(env_value EPICURRENTS_PLUGINS)")"
        if [ "$pkg_project" != "$my_project" ]; then
            refuse incompatible "The package is built for project '${pkg_project:-<none>}' and this deployment runs '${my_project:-<none>}'. Build a package for this deployment's project."
        fi
        if grep -q '^  "carried_plugins":' "$manifest"; then
            # A package that names what it carries loads in its frontend the
            # plugins the server enables, so it serves any deployment enabling
            # some of them, and .env stays the one place that says which.
            pkg_carried="$(normalise_list "$(manifest_value "$manifest" carried_plugins)")"
            [ "$ADOPT_PLUGINS" = false ] || refuse manifest "The package carries the plugins '${pkg_carried:-<none>}', and EPICURRENTS_PLUGINS in .env decides which of them run; --adopt-plugins is for a package built for one plugin set. Edit EPICURRENTS_PLUGINS to enable or disable a plugin (docs/plugins.md)."
            lacking="$(LC_ALL=C comm -23 <(tr ',' '\n' <<< "$my_plugins" | sed '/^$/d') <(tr ',' '\n' <<< "$pkg_carried" | sed '/^$/d') | paste -sd, - || true)"
            [ -z "$lacking" ] || refuse incompatible "This deployment enables the plugin(s) $lacking in EPICURRENTS_PLUGINS, and the package carries only '${pkg_carried:-<none>}'. Build a package that carries them, or remove them from EPICURRENTS_PLUGINS first."
            CARRIES_PLUGINS=true
            ok "Package is for project '${pkg_project:-<none>}' and carries plugins '${pkg_carried:-<none>}'; this deployment enables '${my_plugins:-<none>}'"
        elif [ "$pkg_plugins" = "$my_plugins" ]; then
            ok "Package is for project '${pkg_project:-<none>}', plugins '${pkg_plugins:-<none>}' — matches this deployment"
        elif [ "$ADOPT_PLUGINS" = true ]; then
            # In the manifest's order, which is the builder's: it sets the
            # plugins' settings precedence and mount order.
            PLUGINS_CHANGE=true
            ADOPTED_PLUGINS="$(manifest_value "$manifest" plugins)"
            [[ "$ADOPTED_PLUGINS" =~ ^([A-Za-z_][A-Za-z0-9_]*(,[A-Za-z_][A-Za-z0-9_]*)*)?$ ]] \
                || refuse manifest "The manifest's plugin list '$ADOPTED_PLUGINS' is not a list of plugin names."
            DROPPED_PLUGINS="$(LC_ALL=C comm -23 <(tr ',' '\n' <<< "$my_plugins" | sed '/^$/d') <(tr ',' '\n' <<< "$pkg_plugins" | sed '/^$/d') | paste -sd, - || true)"
            ok "Package is for project '${pkg_project:-<none>}'; it changes this deployment's plugins from '${my_plugins:-<none>}' to '${ADOPTED_PLUGINS:-<none>}' (--adopt-plugins)"
        else
            refuse incompatible "The package carries plugins '${pkg_plugins:-<none>}' and this deployment runs '${my_plugins:-<none>}'. Build a package with this deployment's plugins, or pass --adopt-plugins to make the package's list this deployment's."
        fi
    else
        [ "$ADOPT_PLUGINS" = false ] || refuse manifest "--adopt-plugins takes the plugin list from the package's manifest, and there is none beside the archive ($manifest)."
        [ "$REQUIRE_SIGNATURE" = false ] || refuse signature "No manifest beside the archive ($manifest), and update.sh applies only signed packages. A signed package ships as three files: the tarball, .manifest.json and .manifest.sig.${no_key_hint:- To apply it anyway, name it outside update/ with --archive FILE --allow-unsigned.}"
        warn "No manifest beside the archive ($manifest); the package cannot be verified. Its contents are still checked."
    fi

    inspect_archive_listing
    ok "Archive contents are safe to overlay (one directory: $ARCHIVE_TOP)"
    check_bundled_converters
    check_adopted_plugins
    check_carried_plugins

    if [ -z "$PKG_VERSION" ]; then
        PKG_VERSION="$(archive_member epicurrents/version.py | sed -n '/^__version__ = "/{s/^__version__ = "\([^"]*\)".*/\1/p;q;}')"
    fi
    INSTALLED_VERSION="$(installed_version)"
    if [ -n "$PKG_VERSION" ]; then
        is_version "$PKG_VERSION" || refuse manifest "The package version '$PKG_VERSION' is not a plain MAJOR.MINOR.PATCH version."
    fi
    if [ -n "$PKG_VERSION" ] && [ -n "$INSTALLED_VERSION" ]; then
        is_version "$INSTALLED_VERSION" || refuse incompatible "The installed version '$INSTALLED_VERSION' is not a plain MAJOR.MINOR.PATCH version."
        if version_gt "$PKG_VERSION" "$INSTALLED_VERSION"; then
            ok "Package version $PKG_VERSION is newer than the installed $INSTALLED_VERSION"
        elif [ "$PKG_VERSION" = "$INSTALLED_VERSION" ]; then
            msg="The package is version $PKG_VERSION, the same as the installed release."
            [ "$REQUIRE_NEWER" = false ] || refuse version_not_newer "$msg --require-newer refuses it."
            warn "$msg"
        else
            msg="The package is version $PKG_VERSION, OLDER than the installed $INSTALLED_VERSION."
            [ "$REQUIRE_NEWER" = false ] || refuse version_not_newer "$msg --require-newer refuses a downgrade."
            [ "$ALLOW_DOWNGRADE" = true ] || refuse version_not_newer "$msg A downgrade does not migrate the database backwards; roll back to a snapshot instead, or pass --allow-downgrade."
            warn "$msg Applying it is a downgrade (--allow-downgrade); the database will not be migrated backwards."
        fi
    elif [ "$REQUIRE_NEWER" = true ]; then
        refuse version_not_newer "--require-newer: cannot compare versions (package: '${PKG_VERSION:-unknown}', installed: '${INSTALLED_VERSION:-unknown}')."
    fi

    emit "archive=$ARCHIVE"
    emit "manifest=${PKG_MANIFEST:-none}"
    emit "signature=$SIGNATURE_STATE"
    emit "sha256=${PKG_SHA256:-unknown}"
    emit "version=${PKG_VERSION:-unknown}"
    emit "installed=${INSTALLED_VERSION:-unknown}"
    emit "key=${VERIFIED_KEY:-none}"
}

# ── Orphaned files ────────────────────────────────────────────────────────────
# The overlay never deletes, so a file a release removes stays in the tree and
# is baked into the image. The package's FILELIST names every file it ships;
# the installed release's list is kept at .epicurrents-files. After the overlay,
# old minus new is what the previous package shipped and this one does not —
# and only those are removed. A file no package listed is the operator's, or
# generated at runtime, and is never a candidate. The protect list is a second
# fence on top of that.

is_protected() {
    # $1 = path relative to the deployment root.
    is_secret_path "$1" && return 0
    case "$1" in
        .env|.env.*|RELEASE_KEY.pub|backups/*|update/*|static/*|frontend/vendor/*|frontend/node_modules/*|.git/*|linked/*|local/*|testdata/*|recordings/converters/*/*)
            return 0 ;;
        projects/*/*)
            # A project checked out by the operator is theirs; a copied one is
            # the package's. `.git` may be a file in a worktree, hence -e.
            local p="${1#projects/}"
            p="${p%%/*}"
            [ -e "$ROOT/projects/$p/.git" ] && return 0
            ;;
    esac
    return 1
}

inside_tree() {
    # $1 = a path from a file list. True when it is a plain relative path — no
    # leading slash, no `..`, no `.` or empty component — whose parent directory
    # resolves, links followed, to somewhere under the deployment root. The
    # lists are written by whoever can write the tree, which is not who runs
    # this script on a host with an updater: an entry of `../etc/x`, or
    # `link/x` where `link` points outside, must not turn a prune into a
    # deletion elsewhere.
    case "$1" in
        ""|/*|.|..|./*|../*|*/.|*/..|*/./*|*/../*|*//*) return 1 ;;
    esac
    local parent
    parent="$(cd "$ROOT/$(dirname "$1")" 2>/dev/null && pwd -P)" || return 1
    case "$parent/" in
        "$ROOT_REAL/"*) return 0 ;;
    esac
    return 1
}

remove_empty_parents() {
    # $1 = path relative to the root whose parents may now be empty.
    local d
    d="$(dirname "$1")"
    while [ "$d" != "." ] && [ "$d" != "/" ]; do
        rmdir "$ROOT/$d" 2>/dev/null || break
        d="$(dirname "$d")"
    done
}

record_installed_filelist() {
    # $1 = the list to keep as the installed release's. Handed to the tree's
    # owner when this runs as root, like the snapshot: a root-owned copy could
    # not be replaced by a later run as the deployment account, which would
    # die on the copy after the overlay — the worst place to stop.
    cp "$1" "$INSTALLED_FILELIST"
    hand_to_tree_owner "$INSTALLED_FILELIST"
}

prune_orphans() {
    # $1 = the new package's FILELIST (in the extracted tree).
    local removed=0 rel
    if [ ! -f "$1" ]; then
        warn "The package carries no FILELIST; files the previous release shipped and this one dropped are not pruned."
        return 0
    fi
    if [ ! -f "$INSTALLED_FILELIST" ]; then
        record_installed_filelist "$1"
        ok "Recorded the package's file list; pruning of dropped files starts with the next update"
        return 0
    fi
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        is_protected "$rel" && continue
        inside_tree "$rel" || { warn "Not pruning '$rel': it does not name a file inside the deployment tree."; continue; }
        if [ -f "$ROOT/$rel" ] && [ ! -L "$ROOT/$rel" ]; then
            rm -f "$ROOT/$rel"
            removed=$((removed + 1))
            remove_empty_parents "$rel"
        fi
    done < <(LC_ALL=C comm -23 <(LC_ALL=C sort -u "$INSTALLED_FILELIST") <(LC_ALL=C sort -u "$1"))
    record_installed_filelist "$1"
    ok "Pruned $removed file(s) the previous release shipped and this one does not"
}

unlisted_migrations() {
    # $1 = a package's file list, as text. Every module in the tree under a
    # migrations directory the package ships into that the list does not name.
    # Django loads every module there, so one a package from before file lists
    # left behind, which no list ever named, stops migrate with two leaf nodes.
    local dirs
    dirs="$(printf '%s\n' "$1" | grep -E '(^|/)migrations/[^/]+$' | sed 's|/[^/]*$||' | LC_ALL=C sort -u || true)"
    [ -n "$dirs" ] || return 0
    LC_ALL=C comm -23 \
        <(while IFS= read -r dir; do
            inside_tree "$dir/x" || continue
            if [ -d "$ROOT/$dir" ] && [ ! -L "$ROOT/$dir" ]; then
                (cd "$ROOT" && find "./$dir" -mindepth 1 -maxdepth 1 -type f -name '*.py' | sed 's|^\./||')
            fi
        done <<< "$dirs" | LC_ALL=C sort -u) \
        <(printf '%s\n' "$1" | LC_ALL=C sort -u) \
        | while IFS= read -r rel; do is_protected "$rel" || printf '%s\n' "$rel"; done
}

prune_unlisted_migrations() {
    # $1 = the new package's FILELIST (in the extracted tree). Unlike
    # prune_orphans, this needs no previous list, so it also runs on the first
    # update that has one. After the snapshot, which keeps the module for a
    # rollback to the release it ran beside.
    local candidates count=0 rel
    [ -f "$1" ] || return 0
    candidates="$(unlisted_migrations "$(cat "$1")")"
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        rm -f "$ROOT/$rel"
        count=$((count + 1))
        ok "Removed $rel: a migration the package does not carry"
    done <<< "$candidates"
    emit "migrations_pruned=$count"
}

shipped_since() {
    # $1 = the snapshot being restored. Every file a package put into the tree
    # since: the list of the package whose overlay followed the snapshot, kept
    # beside it, and the installed release's. The first covers a run that died
    # in its overlay, before the installed list was replaced; the second, a
    # release applied after that one. A checkout has neither, and what git
    # tracks is what its pull brought. Read before the restore, which puts the
    # snapshot's own installed list back.
    local listed=false
    if [ -f "$1/$INCOMING_FILELIST" ] && [ ! -L "$1/$INCOMING_FILELIST" ]; then
        cat "$1/$INCOMING_FILELIST"
        listed=true
    fi
    if [ -f "$INSTALLED_FILELIST" ] && [ ! -L "$INSTALLED_FILELIST" ]; then
        cat "$INSTALLED_FILELIST"
        listed=true
    fi
    if [ "$listed" = false ]; then
        git ls-files 2>/dev/null || true
    fi
}

remove_added() {
    # $1 = what shipped_since listed, $2 = the extracted snapshot. Removes the
    # listed files the snapshot does not hold: what a release added, a
    # migration above all, which the recreate would otherwise apply again to
    # the database just restored. A file no list names is the deployment's and
    # stays, as it does through an update.
    local removed=0 rel
    if [ ! -s "$1" ]; then
        warn "The tree holds no file list and is not a git checkout, so what a release added since the snapshot cannot be told from the deployment's own files, and none was removed."
        warn "A migration newer than the snapshot is applied again by the recreate below; check the tree for one."
        return 0
    fi
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        if [ ! -f "$ROOT/$rel" ] || [ -L "$ROOT/$rel" ]; then
            continue
        fi
        inside_tree "$rel" || { warn "Not removing '$rel': it does not name a file inside the deployment tree."; continue; }
        is_protected "$rel" && continue
        # The successor key a package installed stays, as the current one does.
        [ "$rel" != RELEASE_KEY.next.pub ] || continue
        # In the snapshot too, so the overlay puts its copy back. A directory
        # there is not this file: the release put a file where one was.
        if [ -f "$2/$rel" ] || [ -L "$2/$rel" ]; then
            continue
        fi
        rm -f "$ROOT/$rel"
        removed=$((removed + 1))
        remove_empty_parents "$rel"
    done < <(LC_ALL=C sort -u "$1")
    ok "Removed $removed file(s) a release added since the snapshot"
}

report_orphan_candidates() {
    # For --check-archive: what is in the tree, under the directories the
    # package populates, that the package does not carry. Informational —
    # an update prunes only what the previous package listed — so an operator
    # with a shell can clean by hand. frontend/dist and viewer-dist are left
    # out: the update empties and refills those two.
    local new tops top existing candidates migrations count shown
    new="$(archive_member FILELIST)"
    if [ -z "$new" ]; then
        warn "The package carries no FILELIST; nothing to compare the tree against."
        return 0
    fi
    tops="$(printf '%s\n' "$new" | grep '/' | sed 's|/.*||' | LC_ALL=C sort -u)"
    existing=""
    while IFS= read -r top; do
        if [ -z "$top" ] || [ ! -d "$ROOT/$top" ]; then
            continue
        fi
        # Run from the root so find prints relative paths and nothing has to
        # strip a prefix that could read as a pattern.
        existing="$existing$(cd "$ROOT" && find "$top" \( -name .git -o -name node_modules -o -name __pycache__ \
            -o -path frontend/vendor -o -path frontend/dist -o -path frontend/viewer-dist \) -prune \
            -o -type f -print)"$'\n'
    done <<< "$tops"
    candidates="$(LC_ALL=C comm -23 <(printf '%s' "$existing" | sed '/^$/d' | LC_ALL=C sort -u) <(printf '%s\n' "$new" | LC_ALL=C sort -u) \
        | while IFS= read -r rel; do is_protected "$rel" || printf '%s\n' "$rel"; done)"
    migrations="$(unlisted_migrations "$new")"
    count="$(printf '%s' "$migrations" | grep -c . || true)"
    emit "orphan_migrations=$count"
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        warn "  $rel is a migration the package does not carry; the update removes it"
    done <<< "$migrations"
    count="$(printf '%s' "$candidates" | grep -c . || true)"
    emit "orphan_candidates=$count"
    if [ "$count" = 0 ]; then
        ok "No file in the tree that the package does not carry"
        return 0
    fi
    warn "$count file(s) in the tree that the package does not carry (an update prunes only what the previous package listed):"
    shown=0
    while IFS= read -r rel; do
        [ -n "$rel" ] || continue
        if [ "$shown" -ge 40 ]; then
            warn "  … and $((count - shown)) more"
            break
        fi
        warn "  $rel"
        shown=$((shown + 1))
    done <<< "$candidates"
}

# ── Settings a release introduces ─────────────────────────────────────────────
# A package declares the .env settings its release introduces in env-additions
# at its root, since|KEY|value|comment per line (scripts/env-additions in the
# repository describes them). An entry introduced after the release being
# replaced, whose key .env lacks, is appended with the package's value after the
# snapshot that holds the previous .env, so a rollback takes it back out. An
# entry introduced at or before that release is left alone: its absence is the
# operator's doing. Nothing in this file ever replaces a value .env holds, and the
# keys ENV_NEVER_ADD and ENV_SHELL_ONLY name are never written whatever a package
# declares; the packager refuses them too, from the same patterns in
# scripts/lib/release_sign.py.

ENV_ADDITIONS_FILE="env-additions"
ENV_NEVER_ADD='^(SECRET_KEY|DB_[A-Z0-9_]*|REDIS_PASSWORD|CELERY_BROKER_URL|CELERY_RESULT_BACKEND|BORG_PASSPHRASE|ADMIN_[A-Z0-9_]*|VAPID_[A-Z0-9_]*|FEDERATION_[A-Z0-9_]*KEY[A-Z0-9_]*|[A-Z0-9_]*_PRIVATE_KEY|DJANGO_MODE|DEBUG|EPICURRENTS_PROJECT|EPICURRENTS_PLUGINS|EPICURRENTS_NETWORK_NAME|EPICURRENTS_UID|EPICURRENTS_GID|HOST_PORT|PROXY_DOMAIN|TS_[A-Z0-9_]*|REMOTE_MAINTENANCE_ENABLED|REMOTE_UPDATE_ENABLED|ACTIVITY_HASH_[A-Z0-9_]*|DIGEST_KEY|DICOM_UID_KEY)$'
# Login, mail and the address reset links carry are set from a shell only, so a
# package does not add one either, not even one .env lacks. The same pattern as
# SHELL_ONLY in maintenance/configuration.py.
ENV_SHELL_ONLY='^(OIDC_[A-Z0-9_]*|EMAIL_[A-Z0-9_]*|FRONTEND_URL)$'

env_has_key() {
    # $1 = key. A commented-out line does not count: that is how .env.example
    # documents a key it leaves unset. Space before the = counts, as the
    # settings reader takes it.
    grep -qE "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" .env 2>/dev/null
}

env_additions_due() {
    # stdin = an env-additions file; $1 = the version being replaced. Prints
    # KEY, value, since and comment for each entry due, separated by \x1f: read
    # folds a run of tabs into one, which would shift the fields after an empty
    # value. Warnings go to stderr, because callers capture the output.
    local installed="$1" since key value comment
    if [ -z "$installed" ]; then
        warn "The installed version is unknown, so no setting is added to .env." >&2
        return 0
    fi
    while IFS='|' read -r since key value comment || [ -n "$since" ]; do
        case "$since" in ""|\#*) continue ;; esac
        if ! is_version "$since" || ! [[ "$key" =~ ^[A-Z][A-Z0-9_]{0,63}$ ]] \
            || ! [[ "$value" =~ ^[A-Za-z0-9_.,:/@+-]{0,200}$ ]]; then
            warn "Ignoring an env-additions entry that cannot be read (${key:0:64})." >&2
            continue
        fi
        if [[ "$key" =~ $ENV_NEVER_ADD ]]; then
            warn "Ignoring $key in env-additions: an update never writes that key." >&2
            continue
        fi
        if [[ "$key" =~ $ENV_SHELL_ONLY ]]; then
            env_has_key "$key" \
                || warn "Ignoring $key in env-additions: it is set from a shell only. Add it to .env by hand if you need it." >&2
            continue
        fi
        version_gt "$since" "$installed" || continue
        env_has_key "$key" && continue
        comment="$(printf '%s' "$comment" | tr -d '\000-\037\177' | cut -c1-200)"
        printf '%s\x1f%s\x1f%s\x1f%s\n' "$key" "$value" "$since" "$comment"
    done
}

report_env_additions() {
    # For --check-archive: the settings applying the package would add.
    local due key value since comment keys=()
    due="$(archive_member "$ENV_ADDITIONS_FILE" | env_additions_due "$INSTALLED_VERSION")"
    [ -n "$due" ] || return 0
    while IFS=$'\x1f' read -r key value since comment; do
        ok "The update adds $key=$value to .env (introduced in $since)"
        keys+=("$key")
    done <<< "$due"
    emit "env_adds=$(IFS=,; printf '%s' "${keys[*]}")"
}

apply_env_additions() {
    # $1 = the extracted package's env-additions file. Appends in place, so the
    # file keeps its owner and mode.
    local due key value since comment added=()
    [ -f "$1" ] || return 0
    due="$(env_additions_due "$INSTALLED_VERSION" < "$1")"
    if [ -z "$due" ]; then
        ok "No new settings for .env"
        return 0
    fi
    if [ -s .env ] && [ -n "$(tail -c1 .env)" ]; then
        printf '\n' >> .env
    fi
    printf '\n# Added by the update to %s on %s.\n' "${PKG_VERSION:-a new release}" "$(date -u +%Y-%m-%d)" >> .env
    while IFS=$'\x1f' read -r key value since comment; do
        # Checked again: a package declaring a key twice must not write it twice.
        env_has_key "$key" && continue
        [ -z "$comment" ] || printf '# %s\n' "$comment" >> .env
        printf '%s=%s\n' "$key" "$value" >> .env
        added+=("$key")
        ok "Added $key=$value to .env (introduced in $since)"
    done <<< "$due"
    emit "env_added=$(IFS=,; printf '%s' "${added[*]}")"
}

# ── Unsigned packages and update/ ─────────────────────────────────────────────
# Defined here because --check-archive below applies the same refusal as an
# update: a check must not pass a file the update would refuse.

ARCHIVE_PICKED=false

in_spool() {
    # $1 = a path. True when the directory holding it is update/ or lies
    # beneath it, links followed: what the containers can write.
    local spool dir
    spool="$(cd "$UPDATE_DIR" 2>/dev/null && pwd -P)" || return 1
    dir="$(cd "$(dirname "$1")" 2>/dev/null && pwd -P)" || return 1
    case "$dir/" in
        "$spool/"*) return 0 ;;
    esac
    return 1
}

refuse_unsigned_from_spool() {
    # --allow-unsigned waives the signature for a file the operator names
    # from a place the containers cannot write, never for one in update/:
    # there the waiver would apply whatever a compromised web tier left.
    #
    # Where the file sits now is not enough: a package moved out of update/
    # keeps a second name there if a container hard-linked it first, and
    # through that name its contents can still change until it is copied.
    # So the waiver also needs a file with a single link. The cure is the
    # same either way: copy the package from where it was built.
    local links
    [ "$ALLOW_UNSIGNED" = true ] || return 0
    if [ "$ARCHIVE_PICKED" = true ] || in_spool "$ARCHIVE"; then
        refuse signature "--allow-unsigned does not apply to an archive in $UPDATE_DIR/, which the web and celery containers can write. Copy the package from where it was built, not from $UPDATE_DIR/, to a directory only you can write and name it there: ./update.sh --archive /path/to/$(basename "$ARCHIVE") --allow-unsigned"
    fi
    links="$(stat -c %h "$ARCHIVE" 2>/dev/null || stat -f %l "$ARCHIVE" 2>/dev/null || echo 0)"
    if [ "$links" != 1 ]; then
        refuse signature "--allow-unsigned needs a package with exactly one name, and $ARCHIVE has ${links/#0/an unknown number of} links. Another name, such as one in $UPDATE_DIR/, could change its contents. Copy the package from where it was built to a directory only you can write and name the copy."
    fi
}

# ── --check-archive ───────────────────────────────────────────────────────────

if [ -n "$CHECK_ARCHIVE" ]; then
    ARCHIVE="$CHECK_ARCHIVE"
    [ -f "$ARCHIVE" ] || die "Archive not found: $ARCHIVE"
    refuse_unsigned_from_spool
    check_archive
    report_orphan_candidates
    report_env_additions
    echo
    ok "Archive check passed. Nothing was changed."
    emit "check=ok"
    exit 0
fi

# ── Shared steps ──────────────────────────────────────────────────────────────
# Used by both the update and the rollback path, so a rollback reproduces every
# step an update runs after the image build. A rollback that skipped them left
# the failed release's vendored assets under the restored code and never
# checked the result was serving.

BORG_WAS_RUNNING=false
# Survives a run that stops borg and then dies: the next run finds borg stopped
# and cannot tell "never ran here" from "the last update stopped it", and the
# difference is whether a deployment silently loses its backups. Under backups/,
# which nothing this script syncs or snapshots touches and no container mounts.
BORG_MARKER="$BACKUP_DIR/.borg-was-running"

stop_app_services() {
    # borg as well as the application services. Its scheduler runs inside the
    # container and dumps the database on its own clock, and a dump in progress
    # holds share locks on every table: a migration's ALTER TABLE queues behind
    # it, and the rollback's schema drop waits on it indefinitely. Stopping the
    # container ends any dump with it. Whether it was running is recorded first,
    # so the restart at the end does not start a service the deployment never
    # ran.
    if service_running borg || [ -f "$BORG_MARKER" ]; then
        BORG_WAS_RUNNING=true
        private_dir
        : > "$PRIVATE/borg-was-running"
        place_file "$PRIVATE/borg-was-running" "$BORG_MARKER"
        hand_to_tree_owner "$BORG_MARKER"
    fi
    emit "step=stop"
    info "Stopping application services"
    "${COMPOSE[@]}" stop web celery celery-beat borg || true
    SERVICES_STOPPED=true
    ok "Application services stopped"
}

collect_static() {
    emit "step=static"
    info "Collecting static files"
    "${COMPOSE[@]}" run --rm --no-deps web python manage.py collectstatic --no-input
    ok "Static files collected"
}

refresh_vendored_assets() {
    # None of these three is allowed to end the run. They execute after the
    # services are stopped, so a failure that aborted here left the stack down
    # over an asset tree — observed on a deployment whose project names no
    # Pyodide asset path. The platform serves without any of them; each failure
    # is reported, counted, and repeated in the summary.
    #
    # a. Install the pinned viewer edition if it drifted. A pull can move
    # frontend/viewer-pin.json, so the check runs every update; it is a local
    # stamp comparison, so the common case costs nothing. An empty pin verifies
    # clean — that is a deployment still building the edition from the checkout,
    # not a broken one.
    #
    # After the image build, not beside the frontend build: production gives the
    # `vendor` service no /code bind, so it reads the pin baked into the image,
    # and running this earlier would install the edition the *previous* pin
    # named. --user because the production overlay runs the service as root for
    # the Pyodide tree, while viewer-dist is inside the code snapshot a rollback
    # restores with rsync as the deploy user — root-owned files there would
    # survive the rollback.
    emit "step=vendor"
    if "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T --user "${DEPLOY_UID}:${DEPLOY_GID}" vendor \
            python manage.py vendor_viewer --check > /dev/null 2>&1; then
        ok "Viewer edition matches the pin"
    else
        info "Installing the pinned viewer edition"
        if "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T --user "${DEPLOY_UID}:${DEPLOY_GID}" vendor \
                python manage.py vendor_viewer; then
            ok "Viewer edition installed"
        else
            vendor_failed "the viewer edition was not installed; the public viewer page will not load"
        fi
    fi

    # b. Vendor the Pyodide runtime if it is missing or incomplete. The tree is
    # excluded from this script's rsync so a deployment keeps its own copy, which
    # means an update never creates one: a fresh host, a restored snapshot, or a
    # version bump in settings all arrive here with nothing to serve. The check
    # is a local hash sweep, so the common case costs a second and the vendoring
    # runs only when it has to.
    #
    # This step and the next write through the `vendor` service: web mounts the
    # tree read-only in production, so it is the one container that cannot
    # populate it.
    if "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T vendor python manage.py vendor_pyodide --check > /dev/null 2>&1; then
        ok "Pyodide runtime present"
    else
        info "Vendoring the Pyodide runtime"
        if "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T vendor python manage.py vendor_pyodide; then
            ok "Pyodide runtime vendored"
        else
            vendor_failed "the Pyodide runtime was not vendored; the viewer works, its Python analysis tools do not"
        fi
    fi

    # c. Regenerate the static lead fields. The other half of the vendored tree,
    # and computed rather than downloaded, so it runs unconditionally: a couple
    # of seconds, and regenerating is the only way a change to the generator's
    # montages or grid parameters reaches the deployment. Blob filenames carry a
    # content hash, so an unchanged field keeps its name and every cached copy
    # stays valid. Needs the migrated database (it also refreshes the
    # LeadFieldCache rows the compute API serves from), which the caller has
    # ensured — by migrating, or by restoring a database that matches the code.
    info "Generating static lead fields"
    if "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T vendor python manage.py generate_compute_static; then
        ok "Static lead fields generated"
    else
        vendor_failed "the static lead fields were not generated; source localisation computes each montage on the server instead"
    fi
}

VENDOR_FAILURES=()

vendor_failed() {
    # $1 = what did not happen and what that costs. Reported now and again at
    # the end, because the run continues and the recreate output buries it.
    warn "$1"
    warn "Re-run the step once the cause is fixed; the platform serves without it."
    VENDOR_FAILURES+=("$1")
}

report_vendor_failures() {
    if [ "${#VENDOR_FAILURES[@]}" -gt 0 ]; then
        echo
        warn "${#VENDOR_FAILURES[@]} vendoring step(s) failed during this run:"
        local f
        for f in "${VENDOR_FAILURES[@]}"; do
            warn "  - $f"
        done
    fi
}

ensure_borg_repos() {
    # borgmatic does not create a missing repository, it fails on every run.
    # start.sh and bootstrap.sh make them, but start.sh only with a domain, so a
    # package that became a production stack through this script had none. Called
    # only where the deployment runs borg, and never fatal: the platform is
    # serving by then. `borg info` also fails on a repository that is there but
    # cannot be read, and then `borg init` refuses and changes nothing.
    if [ -z "$(env_value BORG_PASSPHRASE)" ]; then
        # Turns repokey backups off, and init would ask for a passphrase.
        return 0
    fi
    local repo remote repos=()
    case "$(env_value BACKUP_LOCAL_ENABLED | tr '[:upper:]' '[:lower:]')" in
        0|false|no|off) ;;
        *) repos+=(/backup) ;;
    esac
    remote="$(env_value BORG_REMOTE_REPO)"
    if [ -n "$remote" ]; then
        repos+=("$remote")
    fi
    for repo in ${repos[@]+"${repos[@]}"}; do
        if "${COMPOSE[@]}" run --rm -T --entrypoint borg borg info "$repo" </dev/null >/dev/null 2>&1; then
            continue
        fi
        if "${COMPOSE[@]}" run --rm -T --entrypoint borg borg init --encryption repokey "$repo" </dev/null; then
            warn "There was no Borg repository at $repo, so a new one was made. It holds no earlier backups; export its key."
        else
            warn "The Borg repository at $repo cannot be read and could not be made, so backups to it fail. Check it with:"
            warn "  ${COMPOSE[*]} run --rm -T --entrypoint borg borg info $repo"
        fi
    done
}

record_production_mode() {
    # A package's start.sh writes DJANGO_MODE=development for the local stack,
    # and the scripts at the package's root choose their compose files by it.
    # This script brings up the production stack, so the record is wrong from
    # here on: manage.sh or restore.sh would recreate the database container from
    # the development files. A git checkout is left alone, since a developer's
    # .env says what they work with.
    if [ -e .git ] || ! grep -qE "^DJANGO_MODE=[[:space:]\"']*development" .env 2>/dev/null; then
        return 0
    fi
    # The new text is on the disk before .env is emptied, so a full disk is met
    # while the file still holds its secrets. Written in place after that, which
    # keeps the file's owner, mode and SELinux label.
    private_dir
    if ! sed 's/^DJANGO_MODE=.*/DJANGO_MODE=production/' .env > "$PRIVATE/env.mode" || [ ! -s "$PRIVATE/env.mode" ]; then
        warn "Could not record DJANGO_MODE=production in .env; set it by hand, or the scripts beside this one take this for a development stack."
        return 0
    fi
    cat "$PRIVATE/env.mode" > .env
    ok "Recorded DJANGO_MODE=production in .env, the stack this script runs"
}

recreate_stack() {
    # --force-recreate so a changed .env is re-read (the prod overlay bakes env at
    # container-creation time; a plain restart keeps the stale value). Scoped to
    # the app services — db / redis stay up so the database is never bounced.
    #
    # celery-beat is the one autonomous source of work in the stack, and its
    # database scheduler fires every periodic task that came due while it was
    # down the moment it starts. A purge that fell due during the build then
    # unlinks files within seconds of the recreate — files a rollback restores
    # the rows for and cannot bring back. --skip-beat leaves it stopped until
    # whoever is verifying the update decides it stays.
    local services=(web celery)
    if [ "$SKIP_BEAT" = false ]; then
        services+=(celery-beat)
    fi
    emit "step=recreate"
    info "Recreating containers"
    # The default source of the read-only linked-recordings mount. A deployment
    # created before the mount existed has no such directory, and Podman refuses
    # a bind source that does not exist.
    mkdir -p linked
    record_production_mode
    "${COMPOSE[@]}" up -d --force-recreate "${services[@]}"
    if grep -qE '^ACTIVITY_ANCHOR_URL=[^[:space:]]' .env 2>/dev/null \
        && [[ " ${COMPOSE[*]} " != *" $ANCHOR_OVERLAY "* ]]; then
        warn "ACTIVITY_ANCHOR_URL is set, but $ANCHOR_OVERLAY, anchor-signing-key or shipper-password is missing:"
        warn "  celery was recreated without audit-chain anchoring, and the evidence host will report it missing."
    fi
    SERVICES_STOPPED=false
    WORKERS_STOPPED=false
    # Caddy serves /assets/, /viewer/ and /static/ straight off bind mounts, so
    # it has to be recreated after the tree underneath it changes — a running
    # container holds the mount it was started with. Left out, an archive update
    # takes the SPA offline while Django reports healthy.
    if [ "$PROXY_ENABLED" = true ]; then
        "${COMPOSE[@]}" up -d --force-recreate caddy \
            || die "The application is up but caddy could not be recreated, so the SPA is not being served. Check '${COMPOSE[*]} logs caddy'."
    fi
    if [ "$BORG_WAS_RUNNING" = true ]; then
        ensure_borg_repos
        # `up` rather than `start`, so a .env the rollback restored is re-read.
        # A backup service that fails to come back is not a failed update: the
        # platform is serving, so say so and leave the stack up.
        if "${COMPOSE[@]}" up -d borg; then
            rm -f "$BORG_MARKER"
        else
            warn "borg did not start; check '${COMPOSE[*]} logs borg' and start it with: ${COMPOSE[*]} up -d borg"
        fi
    fi
    ok "Stack is up"
    if [ "$SKIP_BEAT" = true ]; then
        warn "celery-beat is left stopped (--skip-beat). Once the update is verified, start it with:"
        warn "  ${COMPOSE[*]} up -d celery-beat"
    fi
}

reapply_closures() {
    # The restored database holds what was erased, revoked, trashed and purged
    # since the snapshot. The spool's record says what that was; this puts it
    # back before anything serves the restored database. Not fatal: a rollback
    # that stops here leaves the platform down for one row. The command tells
    # the superusers what it could not do, and the maintenance sync tries again
    # after a rollback it requested.
    info "Closing again what the restore opened"
    local replay_rc=0 erasures_only="from maintenance.erasures import reapply; print(reapply())"
    if [ -f maintenance/management/commands/reapply_closures.py ]; then
        "${COMPOSE[@]}" run --rm --no-deps -T web python manage.py reapply_closures --end-sessions --notify </dev/null \
            || replay_rc=$?
        if [ "$replay_rc" -eq 0 ]; then
            ok "Erasures, revocations and deletions since the snapshot are in force again"
        elif [ "$replay_rc" -ne 3 ]; then
            warn "The replay did not finish: what was erased, revoked or deleted since the snapshot may be back, and"
            warn "nobody was told. Resolve what the output names, then run at once:"
            warn "${COMPOSE[*]} exec web python manage.py reapply_closures --end-sessions --notify"
        else
            warn "Not everything erased, revoked or deleted since the snapshot could be applied again. Resolve what"
            warn "the output names, then run: ${COMPOSE[*]} exec web python manage.py reapply_closures"
        fi
        return 0
    fi
    warn "The restored release cannot close again what was revoked, deactivated, trashed or deleted since the"
    warn "snapshot. Review those by hand: update/closures.jsonl lists them by primary key."
    if [ -f maintenance/erasures.py ]; then
        "${COMPOSE[@]}" run --rm --no-deps -T web python manage.py shell -c "$erasures_only" </dev/null \
            || warn "Accounts erased since the snapshot could not be erased again either."
    fi
}

wait_for_health() {
    local port ready asset domain spa_served
    port="$(env_value HOST_PORT)"
    port="${port:-8000}"
    emit "step=health"
    info "Waiting for the platform to become ready"
    ready=false
    for _ in $(seq 1 60); do
        if curl -fsS "http://localhost:${port}/api/v1/health" >/dev/null 2>&1; then
            ready=true
            break
        fi
        sleep 2
    done
    if [ "$ready" = true ]; then
        ok "Health check passed"
        emit "health=ok"
    else
        emit "health=failed"
        die "Health check did not pass within the timeout; check '${COMPOSE[*]} logs web'."
    fi

    # The health endpoint says Django is answering. It says nothing about whether
    # the SPA can load, and those are separable: the bundles are served off disk
    # by the proxy, so the site can be entirely unusable to a new visitor while
    # /api/v1/health returns 200. That state shipped once and went unnoticed for
    # a day, because the hashed bundles are cached `immutable` and every browser
    # that had already loaded the page kept working. Fetch a real asset, named by
    # the index.html just installed, so the check fails on exactly what a
    # first-time visitor would hit.
    if [ "$PROXY_ENABLED" = true ] && [ -f frontend/dist/index.html ]; then
        asset="$(grep -oE '/assets/[A-Za-z0-9._-]+\.js' frontend/dist/index.html | head -1 || true)"
        domain="$(env_value PROXY_DOMAIN)"
        if [ -n "$asset" ] && [ -n "$domain" ]; then
            info "Verifying the SPA bundle is servable"
            # --resolve pins the name to this host so the check tests the local
            # proxy rather than whatever DNS points at, while still presenting
            # the SNI the certificate was issued for.
            # Retried, because the check runs seconds after caddy was recreated
            # and a starting proxy refuses the TLS handshake outright — reported
            # by curl as exit 35, which is indistinguishable here from a
            # genuinely unservable bundle. A single attempt therefore warned on
            # every successful update, and a check that cries wolf is worse than
            # no check: it trains the operator to skip the one signal that would
            # have caught the real outage this block exists to detect.
            spa_served=false
            for _ in $(seq 1 10); do
                if curl -fsS -o /dev/null --max-time 15 \
                    --resolve "${domain}:443:127.0.0.1" "https://${domain}${asset}"; then
                    spa_served=true
                    break
                fi
                sleep 3
            done
            if [ "$spa_served" = true ]; then
                ok "SPA bundle served ($asset)"
            else
                warn "The SPA bundle at $asset is NOT being served. The site will be blank for"
                warn "any visitor without a cached copy. Check that caddy restarted:"
                warn "  ${COMPOSE[*]} up -d --force-recreate caddy"
            fi
        fi
    fi
}

# ── Snapshots ─────────────────────────────────────────────────────────────────

snapshot_complete() {
    # $1 = snapshot directory. A snapshot that can actually be restored from:
    # database and .env present, and a code archive that reads if there is one.
    # Warnings go to stderr deliberately: callers run inside a command
    # substitution, where anything on stdout becomes part of the returned path.
    # Nothing in it may be a link: a rollback as root would restore, or print,
    # a file its owner cannot read.
    local path
    for path in "$1" "$1/db.sql.gz" "$1/.env" "$1/code.tar.gz" "$1/MANIFEST" "$1/migrations.txt"; do
        if [ -L "$path" ]; then
            warn "Skipping snapshot $(basename "$1") — $path is a link" >&2
            return 1
        fi
    done
    if [ ! -f "$1/db.sql.gz" ] || [ ! -f "$1/.env" ]; then
        warn "Skipping incomplete snapshot $(basename "$1") (no database or .env)" >&2
        return 1
    fi
    if [ -f "$1/code.tar.gz" ] && ! tar -tzf "$1/code.tar.gz" >/dev/null 2>&1; then
        warn "Skipping snapshot $(basename "$1") — its code archive is unreadable" >&2
        return 1
    fi
    # A truncated dump decompresses to a prefix of the database, and restored
    # it would be a prefix of the database; the gzip trailer is what tells.
    if ! gzip -t "$1/db.sql.gz" 2>/dev/null; then
        warn "Skipping snapshot $(basename "$1") — its database dump is truncated or corrupt" >&2
        return 1
    fi
    return 0
}

check_rollback_plugins() {
    # $1 = the .env a rollback leaves in force, $2 = the code archive it
    # restores, or empty when it keeps the tree as it is, $3 = what to do
    # instead. The platform refuses to boot with an enabled plugin whose
    # directory it cannot find, so a rollback that pairs a .env with code
    # lacking one of its plugins ends in a stack that does not start. An
    # update that enabled a plugin by editing .env before its snapshot leaves
    # exactly that pairing in the snapshot. Checked before anything is touched.
    local plugins listing name names missing=""
    plugins="$(normalise_list "$(env_file_value "$1" EPICURRENTS_PLUGINS)")"
    [ -n "$plugins" ] || return 0
    if [ -n "$2" ]; then
        listing="$(tar -tzf "$2" 2>/dev/null | sed 's|^\./||')" || die "Cannot list $2."
    fi
    # Split without word splitting: the value is the operator's text, and an
    # unquoted expansion would glob it against the working directory.
    IFS=, read -r -a names <<< "$plugins"
    for name in "${names[@]}"; do
        if [ -n "$2" ]; then
            awk -v p="plugins/$name/" 'index($0, p) == 1 { found = 1 } END { exit !found }' <<< "$listing" \
                || missing="$missing${missing:+, }$name"
        elif [ ! -d "plugins/$name" ]; then
            missing="$missing${missing:+, }$name"
        fi
    done
    [ -z "$missing" ] || die "The rollback would leave EPICURRENTS_PLUGINS enabling $missing without the code for it, and the platform does not start with a plugin it cannot find. Nothing was changed. $3"
}

find_latest_complete_snapshot() {
    # The newest snapshot that can actually be restored from — not simply the
    # newest. A run that dies between the code snapshot (step 0) and the
    # database dump (step 2) leaves a code-only directory behind, and that
    # directory is the newest; refusing on it would block rollback to the
    # perfectly good snapshot sitting behind it, which is the opposite of what
    # a recovery path should do when it meets damage.
    #
    # A glob rather than `ls -t`: the directory names are UTC timestamps this
    # script writes, so lexical order is chronological, and a glob cannot be
    # confused by a name containing whitespace. Iterated backwards for
    # newest-first. Only pre-update-* snapshots: a snapshot taken with
    # --snapshot LABEL is named for its purpose and restored by name.
    local dirs=("$BACKUP_DIR"/pre-update-*)
    local i d
    for ((i = ${#dirs[@]} - 1; i >= 0; i--)); do
        d="${dirs[i]}"
        [ -d "$d" ] || continue   # no matches: the glob stayed literal
        snapshot_complete "$d" || continue
        printf '%s' "$d"
        return 0
    done
    return 1
}

snapshot_max_age_days() {
    # BACKUP_SNAPSHOT_MAX_AGE_DAYS from .env: a whole number of days, at least
    # one, or empty for no age limit. Anything else is reported on stdout as
    # "invalid" for the caller to refuse or warn on, never read as a number.
    local value
    value="$(grep -E '^BACKUP_SNAPSHOT_MAX_AGE_DAYS=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "'"'"'' || true)"
    case "$value" in
        "") printf '' ;;
        0*|*[!0-9]*) printf 'invalid' ;;
        *) printf '%s' "$value" ;;
    esac
}

utc_stamp_days_ago() {
    # $1 = days. The UTC stamp, in the form snapshot names carry, of that many
    # days before now. GNU date takes -d, BSD date -r.
    local epoch=$(( $(date -u +%s) - $1 * 86400 ))
    date -u -d "@$epoch" +%Y%m%d-%H%M%S 2>/dev/null || date -u -r "$epoch" +%Y%m%d-%H%M%S
}

prune_snapshots_by_age() {
    # $1 = days. Remove every snapshot under backups/ whose stamp is older,
    # whatever its label: pre-update, the agent's backup, post-update and
    # pre-rollback ones, and those an operator named. A snapshot carries the
    # database, and the backup horizon (epicurrents/backup_horizon.py) counts
    # on no copy outliving this limit. Kept: the snapshot an unfinished update
    # waits to be rolled back to, and anything that is not a stamped directory.
    # The stamp in the name rather than the mtime, which a restore can change.
    local days="$1" cutoff keep_name d name stamp
    cutoff="$(utc_stamp_days_ago "$days")"
    keep_name="$(unfinished_snapshot)"
    for d in "$BACKUP_DIR"/*; do
        [[ -d "$d" && ! -L "$d" ]] || continue
        name="$(basename "$d")"
        [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*-([0-9]{8}-[0-9]{6})$ ]] || continue
        stamp="${BASH_REMATCH[1]}"
        [ "$name" != "$keep_name" ] || continue
        if [[ "$stamp" < "$cutoff" ]]; then
            info "Removing snapshot $name, older than $days days"
            emit "pruned=$name"
            rm -rf "$d"
        fi
    done
}

prune_backups() {
    # Keep the newest $KEEP_BACKUPS pre-update snapshots; drop the rest. ls -t
    # over our own timestamped dir names is fine — no untrusted filenames here.
    # Named snapshots (--snapshot LABEL) are not touched: whoever took one
    # removes it, and neither is the snapshot an unfinished update is waiting
    # to be rolled back to.
    local keep_name
    keep_name="$(unfinished_snapshot)"
    # shellcheck disable=SC2012
    ls -1dt "$BACKUP_DIR"/pre-update-* 2>/dev/null | tail -n +$((KEEP_BACKUPS + 1)) | while read -r old; do
        [ "$(basename "$old")" != "$keep_name" ] || continue
        rm -rf "$old"
    done || true
    # Drop snapshots left half-written by a run that died before the dump. They
    # can never be restored from, and they crowd out the ones that can.
    # shellcheck disable=SC2012
    ls -1dt "$BACKUP_DIR"/pre-update-* 2>/dev/null | while read -r d; do
        [ -f "$d/db.sql.gz" ] || { warn "Discarding half-written snapshot $(basename "$d")"; rm -rf "$d"; }
    done || true
    # Then the age limit, over every snapshot rather than the pre-update ones.
    local max_age
    max_age="$(snapshot_max_age_days)"
    case "$max_age" in
        "") ;;
        invalid) warn "BACKUP_SNAPSHOT_MAX_AGE_DAYS in .env is not a whole number of days above zero; no snapshot is pruned by age." ;;
        *) prune_snapshots_by_age "$max_age" ;;
    esac
}

snapshot_code() {
    # $1 = snapshot directory. The code tree as it is now, before anything
    # overwrites it.
    #
    # Excluded: the snapshots themselves (which would nest), the archive drop
    # directory, .env (saved with the database), git history, build caches — and
    # static/ plus frontend/vendor, which the containers write as root, so an
    # unprivileged restore cannot set their timestamps and tar fails the whole
    # extraction on "Cannot utime". static/ is regenerated by the collectstatic
    # step; frontend/vendor is not, which is why the vendoring step re-vendors
    # it whenever the tree does not match its own lock. The data trees are not
    # code, and the linked recordings can be the size of an archive.
    local data=() tree old_umask
    while IFS= read -r tree; do
        data+=(--exclude="./$tree")
    done < <(data_trees)
    ensure_backup_dir
    # A snapshot is the owner's alone, like backups/ around it: the code
    # archive carries any project's own .env, the dump every row.
    old_umask="$(umask)"
    umask 077
    # Made here, never found: the name is a timestamp, so a link could have been
    # waiting at it. It stays root's until the database is in it, so nobody can
    # put a link at the dump's name while the dump is made. Its own name is
    # still the account's to change, as the note on private working space says.
    mkdir "$1" || die "Could not make the snapshot directory $1."
    SNAPSHOT_IN_PROGRESS="$1"
    info "Snapshotting current code to $1"
    if tar -czf "$1/code.tar.gz" \
            "${data[@]}" \
            --exclude="./backups" \
            --exclude="./update" \
            --exclude="./.env" \
            --exclude="./.git" \
            --exclude="./frontend/node_modules" \
            --exclude="./static" \
            --exclude="./frontend/vendor" \
            --exclude="__pycache__" \
            -C . . 2>/dev/null; then
        umask "$old_umask"
        ok "Code snapshotted ($(du -h "$1/code.tar.gz" | cut -f1))"
    else
        rm -rf "$1"
        die "Code snapshot failed; aborting before any change. (Pass --no-backup to override.)"
    fi
}

hand_to_tree_owner() {
    # $1 = a path this script wrote. Run as root, it belongs to root, and the
    # deploy account can then neither prune a snapshot nor restore from it, nor
    # replace the installed file list. Hand it to whoever owns the tree. GNU
    # stat only, like the ownership preflight. Called after each write, not
    # once per run, and for a snapshot once the database is in it. -h hands
    # over a link itself, never what it leads to.
    if [ "$(id -u)" = 0 ]; then
        local owner
        owner="$(stat -c %u:%g . 2>/dev/null || true)"
        [ -n "$owner" ] && chown -R -h "$owner" "$1"
    fi
    return 0
}

snapshot_database() {
    # $1 = the directory snapshot_code made, $2 = the MANIFEST body (lines)
    # describing why.
    # Local snapshot = database + .env: small, fast, and the part an update can
    # destroy. Recording / media file volumes are out of scope here — they are
    # untouched by migrations; enable borg for full data-volume backups.
    local old_umask
    ensure_db_up
    old_umask="$(umask)"
    umask 077
    info "Backing up the database to $1"
    # The submission spool's rows are dumped as schema only: a row joins a
    # contributor's ledger to content the pooled member repeats, and a snapshot
    # is kept for as long as KEEP_BACKUPS lets it. A rollback therefore empties
    # the spool, and sweep_spool unlinks the bytes left behind. The borg dump
    # excludes the same tables (EXCLUDED_TABLE_DATA in
    # borgmatic/emit_runtime_config.py), and a test keeps the two lists equal.
    # SC2016: $POSTGRES_* must expand inside the db container's shell, not here.
    # shellcheck disable=SC2016
    if "${COMPOSE[@]}" exec -T db sh -c 'pg_dump --clean --if-exists --no-owner --exclude-table-data=recordings_submissionfile -U "$POSTGRES_USER" "$POSTGRES_DB"' \
            | gzip > "$1/db.sql.gz"; then
        ok "Database dumped ($(du -h "$1/db.sql.gz" | cut -f1))"
    else
        rm -rf "$1"
        die "Database dump failed; aborting before any change. (Pass --no-backup to override.)"
    fi
    if ! gzip -t "$1/db.sql.gz" 2>/dev/null; then
        rm -rf "$1"
        die "The database dump does not read back; aborting before any change."
    fi
    cp .env "$1/.env"
    # Which migrations the dump has applied, so a later rollback can tell
    # whether the database still matches the snapshot's code and keep it. A
    # snapshot whose record could not be taken has none, which is what makes
    # --code-only refuse it rather than guess.
    if ! applied_migrations > "$1/migrations.txt"; then
        rm -f "$1/migrations.txt"
        warn "Could not read the applied migrations; a rollback to this snapshot will restore the database too."
    fi
    printf '%s\n' "$2" > "$1/MANIFEST"
    umask "$old_umask"
    hand_to_tree_owner "$1"
    SNAPSHOT_IN_PROGRESS=""
    ok ".env + manifest saved"
    emit "snapshot=$1"
}

restore_stream() {
    # $1 = the dump. The whole restore as one explicit transaction: BEGIN, the
    # preamble, the dump, and COMMIT only once gunzip has read the dump to its
    # end. psql --single-transaction commits at end of input, so a stream cut
    # short by a truncated or corrupt dump would commit whatever part of it
    # arrived; here a short stream ends without COMMIT, the server rolls the
    # transaction back when psql disconnects, and the non-zero status of this
    # function fails the pipeline.
    printf 'BEGIN;\n'
    restore_sql_preamble
    gunzip -c "$1" || return 1
    printf '\nCOMMIT;\n'
}

restore_sql_preamble() {
    # What runs ahead of the dump, inside the same transaction. pg_dump --clean
    # drops only the objects it dumped, so a table the failed release created is
    # not in the dump and survives a restore — while the restored
    # django_migrations says its migration never ran. The next migrate then dies
    # on "relation already exists", after the snapshot, and rolls back again:
    # a retry loop with no way out except a shell. Dropping the schema first
    # makes the restore a replacement rather than an overlay. Inside the single
    # transaction, so a restore that fails leaves the schema exactly as it was.
    #
    # lock_timeout bounds how long the drop waits for the locks it needs; the
    # dump resets it to 0 in its own preamble, which is fine — once the drop has
    # its locks nothing else in the restore contends with anyone.
    cat <<SQL
SET lock_timeout = '$RESTORE_LOCK_TIMEOUT';
DROP SCHEMA IF EXISTS public CASCADE;
CREATE SCHEMA public;
SQL
}

# ── Prune-only mode ───────────────────────────────────────────────────────────
# The age limit alone, for the host agent to apply daily: an update prunes too,
# but a deployment that is not updated would otherwise keep its snapshots past
# the limit for as long as it is not. Takes the run lock, so it never prunes
# under an update in progress.

if [ "$PRUNE_ONLY" = true ]; then
    max_age="$(snapshot_max_age_days)"
    case "$max_age" in
        "")
            ok "BACKUP_SNAPSHOT_MAX_AGE_DAYS is not set; snapshots are kept by count."
            emit "done"
            exit 0
            ;;
        invalid) die "BACKUP_SNAPSHOT_MAX_AGE_DAYS in .env is not a whole number of days above zero." ;;
    esac
    take_run_lock
    emit "step=prune"
    prune_snapshots_by_age "$max_age"
    emit "done"
    exit 0
fi

# ── Snapshot-only mode ────────────────────────────────────────────────────────
# A named snapshot, taken without changing anything: what a caller takes before
# rolling back, so that whatever the live database gained since the update is
# recoverable from somewhere. Named for its purpose so --rollback never picks
# it in place of the pre-update one.

if [ "$SNAPSHOT_ONLY" = true ]; then
    [[ "$SNAPSHOT" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] \
        || die "--snapshot: a label is letters, digits, '-' and '_' (got '$SNAPSHOT')."
    protect_env_file
    stamp="$(date -u +%Y%m%d-%H%M%S)"
    snap="$BACKUP_DIR/$SNAPSHOT-$stamp"
    [ ! -e "$snap" ] || die "Snapshot $snap already exists."
    take_run_lock
    emit "step=snapshot"
    snapshot_code "$snap"
    snapshot_database "$snap" "timestamp_utc=$stamp
mode=snapshot
label=$SNAPSHOT
code_snapshot=yes
version=$(installed_version)"
    echo
    ok "Snapshot complete: $snap"
    echo "    Restore it with: ./update.sh --rollback --snapshot $(basename "$snap")"
    emit "done"
    exit 0
fi

# ── Rollback path ─────────────────────────────────────────────────────────────

if [ "$ROLLBACK" = true ] && [ -d "$BACKUP_DIR" ] && { [ ! -r "$BACKUP_DIR" ] || [ ! -x "$BACKUP_DIR" ]; }; then
    die "This account cannot read $BACKUP_DIR, so it cannot tell which snapshots there are. Run the rollback as root, or hand the directory and what is in it to the account that owns the deployment."
fi

if [ "$ROLLBACK" = true ] && [ "$CONFIG_ONLY" = true ]; then
    # .env alone, and the containers recreated to read it: what undoes a
    # configuration change. Neither the database nor the code is touched, so
    # the snapshot needs nothing but its .env, and no image is rebuilt.
    case "$SNAPSHOT" in
        */*|.|..) die "--snapshot NAME names a directory under $BACKUP_DIR (got '$SNAPSHOT')." ;;
    esac
    latest="$BACKUP_DIR/$SNAPSHOT"
    if [ ! -d "$latest" ] || [ -L "$latest" ]; then
        die "No snapshot named $SNAPSHOT under $BACKUP_DIR."
    fi
    if [ ! -f "$latest/.env" ] || [ -L "$latest/.env" ]; then
        die "Snapshot $SNAPSHOT holds no .env to restore."
    fi
    check_rollback_plugins "$latest/.env" "" "The code in the tree does not carry it; restore a snapshot that holds the code as well, or remove it from EPICURRENTS_PLUGINS in $latest/.env first."
    info "Restoring .env from $(basename "$latest")"
    confirm "Restore .env from this snapshot and recreate the application containers? The database and the code are kept." \
        || die "Rollback aborted."
    take_run_lock
    if [ "$KEEP_LOCK" = false ] && flag_present; then
        warn "A maintenance flag is already up ($MAINTENANCE_FLAG); the rollback takes it over."
        rm -f "$MAINTENANCE_FLAG"
    fi
    write_maintenance_flag rolling_back "The platform's configuration is being restored."
    emit "step=restore-env"
    restore_env "$latest"
    ok ".env restored"
    emit "restored=$(installed_version)"
    # From here a failure leaves the containers in an unknown state, which is
    # what keeps the flag up at exit.
    SERVICES_STOPPED=true
    recreate_stack
    wait_for_health
    echo
    ok "Rollback complete — .env restored; the database and the code were kept."
    emit "done"
    exit 0
fi

if [ "$ROLLBACK" = true ]; then
    # Every piece is verified before anything is touched — including that the
    # code archive actually reads, since it is restored *after* the database
    # and a truncated one would otherwise strand the deployment half rolled
    # back. An incomplete snapshot is skipped rather than fatal when the newest
    # is being looked for; a named one is what was asked for, so it is refused.
    if [ -n "$SNAPSHOT" ]; then
        case "$SNAPSHOT" in
            */*|.|..) die "--snapshot NAME names a directory under $BACKUP_DIR (got '$SNAPSHOT')." ;;
        esac
        latest="$BACKUP_DIR/$SNAPSHOT"
        [ -d "$latest" ] || die "No snapshot named $SNAPSHOT under $BACKUP_DIR."
        snapshot_complete "$latest" || die "Snapshot $SNAPSHOT is incomplete or unreadable and cannot be restored from."
    else
        latest="$(find_latest_complete_snapshot || true)"
        [ -n "$latest" ] || die "No complete pre-update snapshot found under $BACKUP_DIR (a snapshot needs db.sql.gz and .env, and a readable code.tar.gz if it has one)."
    fi
    info "Rolling back to $(basename "$latest")"
    [ -f "$latest/MANIFEST" ] && cat "$latest/MANIFEST"
    rollback_code=""
    [ ! -f "$latest/code.tar.gz" ] || rollback_code="$latest/code.tar.gz"
    if [ "$CODE_ONLY" = true ]; then
        check_rollback_plugins ./.env "$rollback_code" "The snapshot's code predates it; roll back without --code-only, which restores the snapshot's .env as well."
    else
        check_rollback_plugins "$latest/.env" "$rollback_code" "The snapshot's .env names a plugin its code lacks. Remove the plugin from EPICURRENTS_PLUGINS in $latest/.env and roll back again, or roll back to another snapshot with --snapshot NAME."
    fi
    if [ "$CODE_ONLY" = true ]; then
        # The database is kept only while it is the one the snapshot's code ran
        # against: the set of applied migrations must not have moved since the
        # snapshot recorded it. Checked before anything is touched, so a
        # refusal changes nothing, and named so a caller can key on it.
        [ -f "$latest/code.tar.gz" ] || refuse code_only "--code-only needs a snapshot with a code archive, and $(basename "$latest") has none."
        [ -f "$latest/migrations.txt" ] || refuse code_only "Snapshot $(basename "$latest") predates migration records, so whether the database still matches its code cannot be told. Roll back without --code-only, which restores the database too."
        ensure_db_up
        current_migrations="$(applied_migrations)" \
            || refuse code_only "The applied migrations could not be read from the database, so whether it still matches the snapshot's code cannot be told. Roll back without --code-only, which restores the database too."
        if [ "$current_migrations" != "$(LC_ALL=C sed '/^$/d' "$latest/migrations.txt" | LC_ALL=C sort)" ]; then
            refuse code_only "Migrations were applied since snapshot $(basename "$latest") was taken, so its code cannot run against the current database. Roll back without --code-only, which restores the database too."
        fi
        ok "No migration was applied since the snapshot; the database and .env are kept"
        confirm "Restore the code from this snapshot? The database and .env are kept." \
            || die "Rollback aborted."
    else
        confirm "Restore database + .env from this snapshot? Current data will be overwritten." \
            || die "Rollback aborted."
    fi
    take_run_lock
    [ -z "$rollback_code" ] || check_rsync_reaches_backups
    # A rollback is the repair a failed update asks for, so a flag left up by
    # that update, or by the agent, is taken over rather than refused.
    if [ "$KEEP_LOCK" = false ] && flag_present; then
        warn "A maintenance flag is already up ($MAINTENANCE_FLAG); the rollback takes it over."
        rm -f "$MAINTENANCE_FLAG"
    fi
    write_maintenance_flag rolling_back "The platform is being rolled back to the previous release."
    ensure_db_up
    stop_app_services
    # From the .env in force now, before the snapshot's replaces it: where the
    # deployment's data lies today is what the restore must keep off.
    DATA_EXCLUDES=()
    while IFS= read -r tree; do
        DATA_EXCLUDES+=(--exclude="/$tree/")
    done < <(data_trees)
    if [ "$CODE_ONLY" = false ]; then
        emit "step=restore-db"
        info "Restoring database (single transaction — all or nothing)"
        # One explicit transaction + ON_ERROR_STOP: the schema drop and the
        # restore commit or roll back as one unit, and COMMIT is sent only
        # after the whole dump was read (restore_stream), so a failure leaves
        # the database exactly as it was rather than half-restored. On failure
        # we stop here — .env is untouched and the stack is not recreated — so
        # the operator never lands in a partially-recovered state.
        # SC2016: $POSTGRES_* must expand inside the db container's shell, not here.
        # shellcheck disable=SC2016
        if ! restore_stream "$latest/db.sql.gz" \
                | "${COMPOSE[@]}" exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
                    >/dev/null; then
            die "Database restore FAILED and was rolled back — the database is unchanged, .env was not touched, and the stack was not recreated. If the error above is a lock timeout, something is still connected to the database (a backup in progress, a shell); see pg_stat_activity. Investigate before retrying."
        fi
        ok "Database restored"
        # Tasks queued before the restore name rows the restored database may
        # not hold, or hold differently; the queue is dropped rather than run
        # against them. The broker is redis, which the restore does not touch.
        if "${COMPOSE[@]}" run --rm --no-deps -T celery celery -A epicurrents purge -f >/dev/null 2>&1; then
            ok "Task queue purged"
        else
            warn "Could not purge the task queue; tasks queued before the restore may run against the restored database."
        fi
        emit "step=restore-env"
        restore_env "$latest"
        ok ".env restored"
    fi

    # Code after the database, deliberately. A failed database restore leaves
    # everything untouched (above); a failure here leaves the old database under
    # new code, which the recreate below resolves by re-migrating — consistent,
    # if not what was asked for. The reverse order would leave new code with no
    # way back.
    if [ -f "$latest/code.tar.gz" ]; then
        emit "step=restore-code"
        info "Restoring code"
        # Out with what a release added since the snapshot, then the snapshot
        # over the tree. In that order because the snapshot may hold a file
        # where a release put a directory, which the overlay cannot make way
        # for while the release's files are in it. The overlay alone would restore every old file and delete none of the
        # new ones — so a migration added by the update survives, the recreate
        # applies it again, and a rollback of a destructive migration destroys
        # the data it just recovered. What goes is what a file list names and
        # the snapshot lacks, never everything the snapshot lacks: rsync
        # --delete at the root removed each recording linked since the snapshot
        # and every file the operator had added, as the update's own overlay is
        # careful not to.
        #
        # The excludes keep the overlay off what is not a release's: .env, the
        # snapshots, the archive drop directory, and the data trees, which a
        # snapshot taken before they were left out of it still carries.
        #
        # -m on extraction: do not restore mtimes, so a root-owned path in a
        # future snapshot cannot fail an entire recovery on "Cannot utime".
        #
        # Anchored at the root, so a directory of the same name deeper in the
        # code (a static/ inside an app) is restored like the rest. .git/ is
        # the one left unanchored on purpose: a project checked out under
        # projects/ is the operator's, and so is its history. The release keys
        # stay as they are — restoring an older one would undo a rotation and
        # refuse the next package.
        private_dir
        rtmp="$PRIVATE/restore"
        mkdir -p "$rtmp"
        shipped_since "$latest" > "$PRIVATE/shipped"
        if tar -xzmf "$latest/code.tar.gz" -C "$rtmp" \
            && remove_added "$PRIVATE/shipped" "$rtmp" \
            && rsync -a \
                "${DATA_EXCLUDES[@]}" \
                --exclude="/.env" \
                --exclude="/backups/" \
                --exclude="/update/" \
                --exclude="/static/" \
                --exclude="/frontend/vendor/" \
                --exclude="/frontend/node_modules/" \
                --exclude="/RELEASE_KEY.pub" \
                --exclude="/RELEASE_KEY.next.pub" \
                --exclude=".git/" \
                "$rtmp"/ ./; then
            rm -rf "$rtmp"
            ok "Code restored"
        else
            rm -rf "$rtmp"
            if [ "$CODE_ONLY" = true ]; then
                die "Code restore FAILED. The database and .env were kept as they were; the tree is in an unknown state. Re-apply a known archive before starting the stack."
            fi
            die "Code restore FAILED. The database and .env are already rolled back; the tree is in an unknown state. Re-apply a known archive before starting the stack."
        fi
        # The images carry the code (Dockerfile: COPY . .), so restoring the
        # tree changes nothing that runs until they are rebuilt. Every service
        # with a build section, not just web: migrate declares its own, so
        # `build web` leaves the migrate image holding the code being rolled
        # back — and the recreate below then applies the very migrations the
        # rollback just undid, to the data it just restored. Observed exactly
        # that before this line said `build` instead of `build web`. The vendor
        # profile for the same reason the update build names it: the vendoring
        # steps below run from that image.
        emit "step=build"
        info "Rebuilding images from the restored code"
        "${COMPOSE[@]}" --profile vendor build
        ok "Images rebuilt"
        CODE_RESTORED=true
    else
        CODE_RESTORED=false
        warn "Snapshot $(basename "$latest") predates code snapshots — restoring data only."
        warn "The recreate below will run the current code against the restored database, and"
        warn "any migration newer than the snapshot will be re-applied. If one of them destroyed"
        warn "data, it is about to destroy it again. Re-apply a known-good archive first."
    fi

    # The version the tree now carries, for a caller that gates on it.
    emit "restored=$(installed_version)"

    # The same tail an update runs after its build. Static storage is not
    # manifest-based, so a stale hashed file would merely linger; the vendored
    # trees are what matter, since a newer Pyodide closure vendored by the
    # failed release would otherwise sit under the restored viewer.
    collect_static
    refresh_vendored_assets
    if [ "$CODE_ONLY" = false ]; then
        reapply_closures
    fi
    recreate_stack
    wait_for_health
    report_vendor_failures
    # Rolled back: whatever update was left unfinished is settled.
    rm -f "$UNFINISHED_MARKER"
    echo
    if [ "$CODE_ONLY" = true ]; then
        ok "Rollback complete — code restored; the database and .env were kept."
    elif [ "$CODE_RESTORED" = true ]; then
        ok "Rollback complete — database, .env and code restored."
    else
        warn "Rolled back the database and .env, not the code/image."
        ok "Rollback complete."
    fi
    emit "done"
    exit 0
fi

# ── Mode validation ───────────────────────────────────────────────────────────

case "$MODE" in
    archive|repo) ;;
    *) die "Unknown --from mode: '$MODE' (expected 'archive' or 'repo')." ;;
esac

info "Updating from $MODE (backup: $([ "$BACKUP" = true ] && echo on || echo off), overlay: production)"

# ── Preflight: the tree must belong to the account the containers run as ──────
# web, celery, celery-beat and migrate all run as the deployment account
# (EPICURRENTS_UID / EPICURRENTS_GID, 1000 when .env does not say) against a bind mount
# of this directory, so a tree owned by anyone else comes up and then fails on its
# first write, far from the cause. The way it happens is an archive: tar records
# the *builder's* uid, and an update applied as root preserves it, so a package
# built on a laptop can hand a deployment a tree its own account cannot write.
# Checked here, before anything is touched, rather than discovered later.
#
# Linux only, which is what gating on `stat -c` amounts to: Docker Desktop maps
# ownership inside its own VM, where none of this applies. Fatal in archive mode,
# which is the case that breaks; a warning in repo mode, where a checkout owned by
# a developer's own uid is a legitimate arrangement this cannot tell apart.

if DIR_MODE="$(stat -c %a . 2>/dev/null)"; then
    DIR_UID="$(stat -c %u .)"
    DIR_GID="$(stat -c %g .)"
    DIR_MODE="$(printf '%04d' "$DIR_MODE")"
    TREE_WRITABLE=false
    if [ "$DIR_UID" = "$DEPLOY_UID" ] && [ "$(( ${DIR_MODE:1:1} & 2 ))" -ne 0 ]; then
        TREE_WRITABLE=true
    fi
    if [ "$DIR_GID" = "$DEPLOY_GID" ] && [ "$(( ${DIR_MODE:2:1} & 2 ))" -ne 0 ]; then
        TREE_WRITABLE=true
    fi
    if [ "$(( ${DIR_MODE:3:1} & 2 ))" -ne 0 ]; then
        TREE_WRITABLE=true
    fi
    if [ "$TREE_WRITABLE" = false ]; then
        if [ "$MODE" = archive ]; then
            die "$ROOT is not writable by uid ${DEPLOY_UID}, the user every container runs as \
(owner ${DIR_UID}:${DIR_GID}, mode ${DIR_MODE}). The update would apply and the stack \
would then fail on its first write. Fix the ownership and re-run:
    sudo chown -R ${DEPLOY_UID}:${DEPLOY_GID} $ROOT"
        else
            warn "$ROOT is owned by ${DIR_UID}:${DIR_GID} and is not writable by uid ${DEPLOY_UID},"
            warn "which every container runs as. If this is a deployment rather than a"
            warn "development checkout, fix it with: sudo chown -R ${DEPLOY_UID}:${DEPLOY_GID} $ROOT"
        fi
    fi
fi

# ── Which archive, and from where ──────────────────────────────────────────────
# update/ is bind-mounted read-write into the web and celery containers, so a
# file found there may have been put there by a compromised web tier rather
# than by the operator. A file there is only ever applied when its signature
# verifies against a release key, it is the only candidate, and, at a
# terminal, the operator has seen what it is and said yes. Unsigned packages
# are applied only from a path the operator names outside update/.

# How far ahead of this host's clock a picked file's modification time may be:
# a copy that keeps the source's time from a host whose clock runs ahead.
SPOOL_MTIME_SKEW=300

pick_archive_from_spool() {
    # Sets ARCHIVE to the single update/epicurrents*.tar.gz, or refuses.
    local candidates=() mtime now
    shopt -s nullglob
    candidates=("$UPDATE_DIR"/epicurrents*.tar.gz)
    shopt -u nullglob
    if [ "${#candidates[@]}" -eq 0 ]; then
        die "No archive in $UPDATE_DIR/ (looked for epicurrents*.tar.gz). Drop the distribution there or pass --archive FILE."
    fi
    if [ "${#candidates[@]}" -gt 1 ]; then
        die "$(printf '%s\n' \
            "$UPDATE_DIR/ holds ${#candidates[@]} archives, and update.sh does not choose among them:" \
            "$(printf '    %s\n' "${candidates[@]}")" \
            "Name the one to apply with --archive FILE, and remove the others. update/ is writable by the" \
            "web and celery containers: an archive there that you did not put there is a sign of compromise.")"
    fi
    ARCHIVE="${candidates[0]}"
    ARCHIVE_PICKED=true
    # GNU stat, then BSD stat; a host with neither skips this check, which is
    # a tripwire beside the signature rather than the guard itself.
    mtime="$(stat -c %Y "$ARCHIVE" 2>/dev/null || stat -f %m "$ARCHIVE" 2>/dev/null || echo 0)"
    now="$(date +%s)"
    if [ "$mtime" -gt $((now + SPOOL_MTIME_SKEW)) ]; then
        die "$ARCHIVE has a modification time $((mtime - now)) seconds in the future. A file dated ahead was not copied there in the ordinary way; check where it came from, then name it with --archive FILE."
    fi
}

confirm_picked_archive() {
    # An archive picked from update/ is shown before it is applied, so the
    # operator sees which file this is and not only that one verified. Asked
    # at a terminal only: a caller that drives this script without one has
    # the signature check, which an archive from update/ cannot skip.
    [ "$ARCHIVE_PICKED" = true ] || return 0
    [ "$ASSUME_YES" = false ] || return 0
    [ -t 0 ] || return 0
    local sha="${PKG_SHA256:-}"
    [ -n "$sha" ] || sha="$(sha256_of "$ARCHIVE" 2>/dev/null || echo unknown)"
    printf '\n    The archive found in %s/:\n' "$UPDATE_DIR"
    printf '      file       %s\n' "$ARCHIVE_SOURCE"
    printf '      size       %s bytes\n' "$(wc -c < "$ARCHIVE" | tr -d ' ')"
    printf '      sha256     %s\n' "$sha"
    printf '      version    %s (installed: %s)\n' "${PKG_VERSION:-unknown}" "${INSTALLED_VERSION:-unknown}"
    printf '      signature  %s%s\n\n' "$SIGNATURE_STATE" "${VERIFIED_KEY:+ ($VERIFIED_KEY)}"
    confirm "Apply this archive?" || die "Not applied. Name a package explicitly with --archive FILE, or pass --yes to apply the one in $UPDATE_DIR/ without asking."
}

# ── Preflight: the archive, verified before anything is touched ───────────────
# Everything a package is refused for happens here, before the flag goes up and
# before the snapshot: a refused package leaves no trace. The extraction itself
# is step 1, after the snapshot, because the snapshot must capture the tree the
# package is about to overwrite.
#
# The archive and its sidecars are copied into the private directory first, and
# the copy is what is verified and extracted. update/ is writable by the web
# tier: a file verified where it lies could be exchanged between the check and
# the extraction.

take_run_lock
protect_env_file
refuse_foreign_flag
if [ -f "$UNFINISHED_MARKER" ]; then
    waiting="$(unfinished_snapshot)"
    refuse unfinished "An earlier update did not finish; its pre-update snapshot is ${waiting:-unknown}. Roll it back first (./update.sh --rollback --snapshot <that name>), or remove $UNFINISHED_MARKER once the deployment is known to be in order."
fi

ARCHIVE_SOURCE=""
ARCHIVE_PICKED=false
if [ "$MODE" = archive ]; then
    if [ -z "$ARCHIVE" ]; then
        pick_archive_from_spool
    fi
    { [ -f "$ARCHIVE" ] && [ ! -L "$ARCHIVE" ]; } || die "Archive not found, or not a plain file: $ARCHIVE"
    refuse_unsigned_from_spool
    command -v rsync >/dev/null 2>&1 || die "rsync is required for archive mode (apt-get install rsync)."
    ARCHIVE_SOURCE="$ARCHIVE"
    private_dir
    staged_pkg="$PRIVATE/package"
    mkdir "$staged_pkg"
    cp -- "$ARCHIVE" "$staged_pkg/package.tar.gz"
    for sidecar in manifest.json manifest.sig; do
        if [ -e "$ARCHIVE.$sidecar" ] || [ -L "$ARCHIVE.$sidecar" ]; then
            { [ -f "$ARCHIVE.$sidecar" ] && [ ! -L "$ARCHIVE.$sidecar" ]; } || die "$ARCHIVE.$sidecar is not a plain file."
            cp -- "$ARCHIVE.$sidecar" "$staged_pkg/package.tar.gz.$sidecar"
        fi
    done
    ARCHIVE="$staged_pkg/package.tar.gz"
    emit "step=check"
    check_archive
    confirm_picked_archive
    # Room for the extraction, which lives beside the snapshots, and for the
    # overlay's copy of it in the tree: the unpacked size twice, plus a margin.
    need=$((ARCHIVE_UNPACKED_BYTES * 2 + 268435456))
    free="$(df -Pk "$BACKUP_DIR" 2>/dev/null | awk 'NR==2{print $4 * 1024}' || true)"
    if [ -n "$free" ] && [ "$free" -lt "$need" ]; then
        refuse disk "$free bytes free under $BACKUP_DIR; the package unpacks to $ARCHIVE_UNPACKED_BYTES bytes and the update needs $need."
    fi
fi

# ── 0. Snapshot code and database, BEFORE anything changes ────────────────────
# The maintenance flag goes up first, so the platform declines writes from here
# on; the workers, which the flag does not reach, are stopped next — a warm
# shutdown, so a task in flight finishes — and brought back by the recreate.
# Then the code and the database are snapshotted together, and ::snapshot= is
# reported, before a single file of the tree is touched. A failure from there on
# always has a complete snapshot to roll back to; a failure before it has
# changed nothing.
#
# Retaining "the previous archive" instead would be cheaper and does not work:
# this script never moves, copies or records the archive it applied, so after a
# few updates nothing identifies the deployed lineage.
check_rsync_reaches_backups
write_maintenance_flag updating "The platform is being updated."
stamp="$(date -u +%Y%m%d-%H%M%S)"
snap="$BACKUP_DIR/pre-update-$stamp"
if [ -d "$snap" ] && [ ! -L "$snap" ]; then
    # Another run's snapshot of this same second: take the next one's name.
    sleep 1
    stamp="$(date -u +%Y%m%d-%H%M%S)"
    snap="$BACKUP_DIR/pre-update-$stamp"
fi
# The version the tree carries now, before the overlay replaces it: what the
# snapshot's code is, recorded in its MANIFEST the way a named snapshot does.
PRE_VERSION="$(installed_version)"
if [ "$BACKUP" = true ]; then
    info "Stopping the workers for the snapshot"
    WORKERS_STOPPED=true
    "${COMPOSE[@]}" stop -t 60 celery celery-beat || warn "The workers did not stop cleanly; continuing."
    emit "step=snapshot"
    snapshot_code "$snap"
    emit "step=backup"
    if [ "$MODE" = archive ]; then
        source_line="archive=$ARCHIVE_SOURCE
archive_sha256=${PKG_SHA256:-unknown}
package_version=${PKG_VERSION:-unknown}"
    else
        source_line="git_ref=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
    fi
    snapshot_database "$snap" "timestamp_utc=$stamp
mode=$MODE
code_snapshot=yes
version=${PRE_VERSION:-unknown}
$source_line"

    # If borgmatic is wired up and running, take a full backup too (data volumes).
    # A package has no scripts/: the backup is made from here instead of by the
    # backup.sh at its root, so that the agent's root-owned copy of this script
    # runs nothing more from the tree, and so that an update from a release that
    # carried no backup.sh takes the backup too. In the running container, since
    # a `run` against the entrypoint of 0.3 and earlier never returns. The borg
    # service prunes when it starts again at the end of the update.
    if service_running borg; then
        info "Borg is enabled — taking a full backup"
        if [ -x ./scripts/backup.sh ]; then
            ./scripts/backup.sh || warn "Borg backup reported an error; the local snapshot is still in place."
        elif ! "${COMPOSE[@]}" exec -T borg borgmatic --config /run/borgmatic-active create --stats </dev/null; then
            warn "Borg backup reported an error; the local snapshot is still in place."
        fi
    fi

    prune_backups
    UNFINISHED_SNAPSHOT="$(basename "$snap")"
    private_dir
    printf '%s\n' "$UNFINISHED_SNAPSHOT" > "$PRIVATE/update-unfinished"
    place_file "$PRIVATE/update-unfinished" "$UNFINISHED_MARKER"
    hand_to_tree_owner "$UNFINISHED_MARKER"
else
    warn "Skipping backup (--no-backup)."
fi

# ── 1. Acquire source ─────────────────────────────────────────────────────────

TREE_CHANGED=true
emit "step=acquire"
if [ "$MODE" = archive ]; then
    info "Applying archive: $ARCHIVE_SOURCE"
    private_dir
    tmp="$PRIVATE/extract"   # removed by the exit trap
    mkdir "$tmp"
    # --no-same-owner: extracted as root, a member would otherwise keep the
    # builder's uid, which the overlay below would carry into the tree.
    tar -xzf "$ARCHIVE" --no-same-owner -C "$tmp"
    # Distribution tars wrap their contents in a single versioned top-level dir,
    # which the listing check established; descend into it so the sync targets
    # the deployment files, not the wrapper.
    src="$tmp/$ARCHIVE_TOP"
    [ -f "$src/docker-compose.yml" ] || die "Archive does not look like an Epicurrents distribution (no docker-compose.yml under $ARCHIVE_TOP/)."
    OWNER_ARGS=()
    if [ "$(id -u)" = 0 ] && tree_owner="$(stat -c %u:%g . 2>/dev/null)"; then
        OWNER_ARGS=(--chown="$tree_owner")
    fi

    # Refresh the platform-owned, regenerable bundle dirs so stale content-hashed
    # chunks from prior releases don't pile up. These are the only trees we
    # actively empty; the root sync below is overlay-only (no --delete), so any
    # file the operator added that the archive doesn't carry — a
    # docker-compose.override.yml, certs, a .env.local, a .git checkout — is
    # always preserved. A denylist --delete at the deployment root would silently
    # wipe exactly those. What a release removed is pruned afterwards, from the
    # file lists, which name only what a package shipped.
    # Empty these, do not replace them. `rm -rf` followed by rsync recreates the
    # directory with a NEW inode, and the running caddy container bind-mounts the
    # old one — which it keeps, now orphaned and empty, so every /assets/ and
    # /viewer/ request 404s. The site is then down for anyone without a warm
    # cache, and invisible to everyone with one, because the bundles are
    # content-hashed and served `immutable`: the operator who just ran the update
    # reloads, sees their cached copy, and concludes it worked. Caddy is
    # recreated below as well, but keeping the inode is what makes the window
    # zero rather than merely short.
    for d in frontend/dist frontend/viewer-dist; do
        if [ -d "$src/$d" ] && [ -d "${ROOT:?}/$d" ]; then
            find "${ROOT:?}/$d" -mindepth 1 -delete
        elif [ -d "$src/$d" ]; then
            rm -rf "${ROOT:?}/$d"
        fi
    done

    # Overlay the new tree. rsync replaces files via atomic rename, so
    # overwriting this running script is safe — the shell keeps reading the
    # original inode. The excludes keep operator state from being overwritten
    # even if a future archive happens to carry one of these paths.
    # The package's list goes beside the snapshot before its first file lands,
    # so a rollback knows what to take out even when this run dies in the
    # overlay, with the installed list still the previous release's.
    if [ -d "$snap" ] && [ ! -L "$snap" ] && [ -f "$src/FILELIST" ] && [ ! -L "$src/FILELIST" ]; then
        cp "$src/FILELIST" "$PRIVATE/$INCOMING_FILELIST"
        place_file "$PRIVATE/$INCOMING_FILELIST" "$snap/$INCOMING_FILELIST"
        hand_to_tree_owner "$snap/$INCOMING_FILELIST"
    fi
    info "Updating files (preserving .env and every secret file, data, backups, update)"
    # Handed to the tree's owner on the way in when this runs as root: tar
    # records the builder's uid, and a tree owned by it is one the containers
    # cannot write.
    # The secrets' names are excluded at any depth, the .env.example template
    # excepted: the content screen has refused a package carrying one, and a
    # deployment's own file of that name is never the package's to replace.
    SECRET_EXCLUDES=(--include='.env.example')
    for name in "${SECRET_FILE_NAMES[@]}"; do
        SECRET_EXCLUDES+=(--exclude="$name")
    done
    rsync -a ${OWNER_ARGS[@]+"${OWNER_ARGS[@]}"} \
        --exclude='/.env' \
        --exclude='/backups/' \
        --exclude='/update/' \
        --exclude='/static/' \
        --exclude='/.epicurrents-files' \
        "${SECRET_EXCLUDES[@]}" \
        "$src"/ "$ROOT"/
    ok "Files updated"
    prune_orphans "$src/FILELIST"
    prune_unlisted_migrations "$src/FILELIST"
    apply_env_additions "$src/$ENV_ADDITIONS_FILE"
    set_env_plugins
else
    git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
        || die "repo mode needs a git checkout. In a distribution deployment use archive mode (the default)."
    if [ "$PULL" = true ]; then
        info "Pulling latest code"
        if [ -n "$REF" ]; then
            git fetch origin --tags --prune
            git checkout "$REF"
            # Fast-forward a tracking branch to its upstream; a no-op for a tag
            # or detached SHA (no origin/<ref> to merge).
            git merge --ff-only "origin/$REF" 2>/dev/null || true
        else
            git pull --ff-only \
                || die "Cannot fast-forward the current branch — it has diverged from upstream. Resolve manually; update.sh never force-merges."
        fi
        ok "Code up to date: $(git log -1 --format='%h %s')"
        info "Updating submodules"
        git submodule update --init --recursive
        bash scripts/fetch-viewer-packages.sh
        ok "Submodules and viewer packages up to date"
        # The active project is a separate repository cloned into projects/<name>/,
        # not a submodule, so neither the pull above nor the submodule update
        # reaches it. Without this it stays at whatever bootstrap cloned while the
        # platform moves — and the build below would bake that stale tree into the
        # image, dependencies and Python source alike, without failing.
        #
        # Only a branch tracking an upstream is moved. Pinning a project to a tag
        # or a commit is a manual operation today (see bootstrap.sh step 4c), and
        # an unconditional pull is exactly what would undo it.
        # The three states are told apart rather than collapsed, because the
        # remedy differs and each looks the same from the build's side. `rev-parse
        # --git-dir` is the repo test rather than a check for a .git directory: a
        # worktree or a submodule checkout has .git as a *file*.
        project="$(env_value EPICURRENTS_PROJECT)"
        if [ -n "$project" ] && [ -d "projects/$project" ]; then
            if ! git -C "projects/$project" rev-parse --git-dir > /dev/null 2>&1; then
                warn "projects/$project is not a git checkout — update it yourself before the build."
            elif ! git -C "projects/$project" rev-parse --abbrev-ref --symbolic-full-name '@{u}' > /dev/null 2>&1; then
                warn "projects/$project is pinned (no upstream branch) — leaving it as it is."
            else
                info "Pulling project $project"
                git -C "projects/$project" pull --ff-only \
                    || die "Cannot fast-forward projects/$project — it has diverged from upstream. Resolve manually; update.sh never force-merges."
                ok "Project up to date: $(git -C "projects/$project" log -1 --format='%h %s')"
            fi
        fi
    else
        info "Skipping git pull (--no-pull); rebuilding the current checkout"
    fi
    info "Building frontend bundles (Node container)"
    "${COMPOSE[@]}" --profile build run --rm frontend-build
    ok "Frontend bundles built"
fi


# ── 3. Build the image ────────────────────────────────────────────────────────

emit "step=build"
info "Building Docker images"
# --profile vendor so the one-shot writer used by the vendoring step is built
# here with everything else. Its image is the same one web runs, so this costs a
# cache hit and a tag; left out, the build happens inside that step instead,
# where a failure reads as a vendoring failure.
"${COMPOSE[@]}" --profile vendor build
ok "Images built"

# ── 4. Stop application services (so nothing races the schema change) ─────────

stop_app_services

# ── 5. Apply ALL pending migrations ───────────────────────────────────────────

ensure_db_up
emit "step=migrate"
info "Applying database migrations"
# What the database had applied before, so the run can say whether this release
# changed the schema: a release that applied nothing can be rolled back with
# --code-only, which keeps the database and everything written since.
# A record that could not be read on either side is "unknown", which no caller
# treats as licence to keep the database.
before_ok=true
before_migrate="$(applied_migrations)" || before_ok=false
"${COMPOSE[@]}" run --rm --no-deps web python manage.py migrate
ok "Migrations applied"
if [ "$before_ok" = true ] && after_migrate="$(applied_migrations)"; then
    if [ "$before_migrate" = "$after_migrate" ]; then
        MIGRATIONS=none
        ok "No migration was applied; this release can be rolled back with --code-only"
    else
        MIGRATIONS=applied
    fi
else
    MIGRATIONS=unknown
    warn "Could not read the applied migrations; a rollback of this release will restore the database too."
fi
emit "migrations=$MIGRATIONS"
if [ "$BACKUP" = true ] && [ ! -L "$snap" ] && [ -f "$snap/MANIFEST" ] && [ ! -L "$snap/MANIFEST" ]; then
    private_dir
    { cat "$snap/MANIFEST"; printf 'migrations=%s\n' "$MIGRATIONS"; } > "$PRIVATE/MANIFEST"
    chmod 0600 "$PRIVATE/MANIFEST"
    place_file "$PRIVATE/MANIFEST" "$snap/MANIFEST"
    hand_to_tree_owner "$snap/MANIFEST"
fi

# ── 6. Collect static files, refresh the vendored trees ───────────────────────

collect_static
refresh_vendored_assets

# ── 7. Recreate the application containers ────────────────────────────────────

recreate_stack

# ── 8. Health check + summary ─────────────────────────────────────────────────

wait_for_health
report_vendor_failures
rm -f "$UNFINISHED_MARKER"
TREE_CHANGED=false

echo
"${COMPOSE[@]}" ps
echo
ok "Update complete."
warn_unless_started_on_boot
if [ "$BACKUP" = true ]; then
    echo "    Roll back with: ./update.sh --rollback"
fi
emit "done"
