#!/usr/bin/env bash
# restore.sh — restore the PostgreSQL database (and optionally file data) from a Borg archive
#
# Usage:
#   ./scripts/restore.sh             — interactive: list archives and prompt for selection
#   ./scripts/restore.sh <archive>   — restore directly from the named archive
#   … --discard-closures-after TIME  — for a restore meant to undo a deletion or
#                                      a revocation: leave open what was closed
#                                      after TIME (UTC), and close the rest again
#
# What this script restores:
#   - PostgreSQL database via borgmatic restore
#   - Recording, media and DICOM files in the data volumes (optional, prompted;
#     extracted through the borg-restore compose service, which mounts the
#     volumes read-write — the backup-side borg service mounts them ro)
#
# NOTE: The web, celery, and celery-beat containers are stopped during restore
#       and restarted afterward. The db container stays running.
#
# A package carries this script at its root: run ./restore.sh there.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# In a checkout this script lives in scripts/; in a package it sits at the
# deployment root, beside the compose file.
if [ -f "$SCRIPT_DIR/docker-compose.yml" ]; then
    ROOT="$SCRIPT_DIR"
else
    ROOT="$(dirname "$SCRIPT_DIR")"
fi
cd "$ROOT"

bold()  { printf '\033[1m%s\033[0m\n'           "$*"; }
info()  { printf '\n\033[1;34m==> %s\033[0m\n'  "$*"; }
ok()    { printf '    \033[32m✓\033[0m  %s\n'   "$*"; }
warn()  { printf '    \033[33m!\033[0m  %s\n'   "$*"; }
die()   { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
confirm() {
    printf '\n\033[1;33m%s [y/N] \033[0m' "$*"
    read -r reply
    [[ "$reply" =~ ^[Yy]$ ]]
}

deploy_id() {
    local value
    value="$(grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d ' "' || true)"
    case "$value" in
        ""|*[!0-9]*) value=1000 ;;
    esac
    printf '%s' "$value"
}

DISCARD_AFTER=""
ARCHIVE=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --discard-closures-after)
            [ -n "${2:-}" ] || die "--discard-closures-after takes a time, such as 2026-12-23T08:30."
            DISCARD_AFTER="$2"
            shift 2
            ;;
        -*) die "Unknown option: $1" ;;
        *)
            ARCHIVE="$1"
            shift
            ;;
    esac
done

APP_SERVICES="web celery celery-beat"

# The deployment's compose files. The migrate in step 6 is the reason: through
# the base file alone it runs the checkout's code under development settings
# against the production database.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
compose_require_runtime || die "No container runtime found."
# A package whose .env does not say which stack it runs is asked, and refused
# when it cannot tell, since the files below would then be the wrong ones.
if [ "$ROOT" = "$SCRIPT_DIR" ]; then
    compose_require_recorded_mode "$ROOT" || exit 1
fi
compose_add_stack_files "$ROOT"

# Which repository holds the archives depends on which tiers the deployment
# runs; resolved once so listing and extracting cannot disagree.
# shellcheck source=scripts/lib/borg_repo.sh
. "$SCRIPT_DIR/lib/borg_repo.sh"
resolve_borg_repo || die "Cannot restore: no Borg repository is configured."

# ── 1. Select archive ─────────────────────────────────────────────────────────

if [ -z "$ARCHIVE" ]; then
    info "Available Borg archives"
    # Capture archive list; borg list outputs lines like:
    #   <name>                       <date>   <time>  [<size>]
    ARCHIVE_LIST="$("${COMPOSE[@]}" run --rm borg borg list --short "$BORG_REPO_TARGET" 2>/dev/null)"

    if [ -z "$ARCHIVE_LIST" ]; then
        die "No archives found in the Borg repository. Run '$SCRIPT_DIR/backup.sh' first."
    fi

    # Number the archives and display
    i=1
    while IFS= read -r line; do
        printf '  %3d)  %s\n' "$i" "$line"
        i=$((i + 1))
    done <<< "$ARCHIVE_LIST"

    echo
    printf 'Enter archive number (or press Enter to cancel): '
    read -r selection

    [ -z "$selection" ] && { echo "Cancelled."; exit 0; }
    [[ "$selection" =~ ^[0-9]+$ ]] || die "Invalid selection."

    ARCHIVE="$(sed -n "${selection}p" <<< "$ARCHIVE_LIST")"
    [ -z "$ARCHIVE" ] && die "Selection out of range."
fi

# Before anything is stopped or cleared: a mistyped name, or one from the other
# repository, would otherwise be found out with the database already empty.
"${COMPOSE[@]}" run --rm borg borg info "${BORG_REPO_TARGET}::$ARCHIVE" > /dev/null \
    || die "Cannot read archive $ARCHIVE in $BORG_REPO_TARGET; nothing was changed. To restore from the remote repository while the local one is configured, set BACKUP_LOCAL_ENABLED=false in .env first."

manage() {
    "${COMPOSE[@]}" run --rm --no-deps ${COMPOSE_CHECKOUT[@]+"${COMPOSE_CHECKOUT[@]}"} --entrypoint python web manage.py "$@"
}

if [ -n "$DISCARD_AFTER" ]; then
    manage reapply_closures --check-time "$DISCARD_AFTER" \
        || die "Cannot use --discard-closures-after $DISCARD_AFTER; nothing was changed."
fi

# ── 2. Confirm ────────────────────────────────────────────────────────────────

echo
bold "Archive to restore: $ARCHIVE"
warn "This will OVERWRITE the current database."
confirm "Proceed with restore?" || { echo "Cancelled."; exit 0; }

# ── 3. Stop application containers ───────────────────────────────────────────

info "Stopping application containers"
# shellcheck disable=SC2086
"${COMPOSE[@]}" stop $APP_SERVICES
ok "Application containers stopped"

# Before anything is overwritten, so that a repository that cannot be read
# stops the restore while there is still nothing to repair. On a replacement
# host the records of what was closed are gone with the old one, or hold only
# what was done here since; the newest archive has the rest, whichever archive
# is being restored.

info "Collecting the records of what was erased, revoked or deleted"
mkdir -p update
newest="$("${COMPOSE[@]}" run --rm -T --entrypoint borg borg list --short --last 1 "$BORG_REPO_TARGET" | tail -1)" \
    || die "Could not list the Borg repository; nothing was restored. The application is stopped: ${COMPOSE[*]} start $APP_SERVICES"
for record in erasures.jsonl closures.jsonl; do
    archived="update/.$record.archived"
    extract_rc=0
    "${COMPOSE[@]}" run --rm -T --entrypoint borg borg \
        extract --stdout "${BORG_REPO_TARGET}::$newest" "data/update/$record" > "$archived" || extract_rc=$?
    # 1 is borg's warning that the archive has no such file, as one made
    # before the records were backed up.
    if [ "$extract_rc" -ge 2 ]; then
        rm -f "$archived"
        die "Could not read $record from archive $newest; nothing was restored. The application is stopped: ${COMPOSE[*]} start $APP_SERVICES"
    fi
    if [ -s "$archived" ]; then
        # The archive's lines first: the last line about a row decides.
        touch "update/$record"
        awk '!seen[$0]++' "$archived" "update/$record" > "$archived.merged"
        cat "$archived.merged" > "update/$record"
        chmod 640 "update/$record"
        ok "update/$record holds what archive $newest recorded"
    elif [ ! -e "update/$record" ]; then
        warn "No $record, here or in archive $newest: nothing it would name can be closed again"
    fi
    rm -f "$archived" "$archived.merged"
done
if [ "$(id -u)" -eq 0 ]; then
    # The containers read the records and append to them.
    chown "$(deploy_id EPICURRENTS_UID):$(deploy_id EPICURRENTS_GID)" update
    for record in update/erasures.jsonl update/closures.jsonl; do
        [ ! -e "$record" ] || chown "$(deploy_id EPICURRENTS_UID):$(deploy_id EPICURRENTS_GID)" "$record"
    done
fi

# ── 4. Restore PostgreSQL ─────────────────────────────────────────────────────

info "Restoring PostgreSQL from archive: $ARCHIVE"
# pg_restore --clean drops only the objects the dump holds, so a table a later
# migration created would survive the restore while the restored
# django_migrations says its migration never ran, and the migrate below would
# die on "relation already exists". Dropping the schema first makes the restore
# a replacement, as update.sh does for a rollback. Not in the restore's
# transaction, so a restore that fails after this leaves an empty database.
# SC2016: $POSTGRES_* must expand inside the db container's shell, not here.
# shellcheck disable=SC2016
"${COMPOSE[@]}" exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SET lock_timeout = '"'"'30s'"'"'; DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;"' \
    || die "Could not clear the database schema; nothing was restored. Stop whatever holds a connection (the borg service mid-backup, a shell) and retry."
# With two repositories configured, borgmatic would look for the archive in both,
# and an archive's name carries the time it was made in each.
"${COMPOSE[@]}" run --rm borg borgmatic restore --repository "$BORG_REPO_TARGET" --archive "$ARCHIVE"
ok "Database restored"

# ── 5. Optionally restore recording files ────────────────────────────────────

echo
if confirm "Also restore recording, media and DICOM files from this archive?"; then
    info "Extracting recording, media and DICOM files"
    # The backup-side borg service mounts the data volumes read-only, so
    # extraction goes through the dedicated borg-restore service, which
    # mounts them read-write under /restore in the same layout the
    # archive stores (borg extract writes relative to its working
    # directory, /restore). Borg exits 1 for warnings — e.g. an archive
    # from before the DICOM files were backed up has no data/media/dicom
    # match — which must not abort the restore; only rc >= 2 is an error.
    extract_rc=0
    "${COMPOSE[@]}" run --rm borg-restore \
        borg extract "${BORG_REPO_TARGET}::$ARCHIVE" data/recordings data/media/uploads data/media/dicom \
        || extract_rc=$?
    if [ "$extract_rc" -ge 2 ]; then
        die "borg extract failed with exit code $extract_rc"
    fi
    [ "$extract_rc" -eq 1 ] && warn "borg reported warnings during extract (see output above)"
    ok "Recording, media and DICOM files restored"
fi

# ── 6. Apply any pending migrations ──────────────────────────────────────────
# The restored dump is at the schema version that was live when the backup
# ran. If the codebase has migrated since (any commit between backup and
# now), Django would start against a stale schema — produces
# "column does not exist" errors or, worse, silent data corruption on the
# first write. Run `migrate` here, with the db container running but the
# app containers still stopped, to bring the schema up to the current
# codebase before traffic resumes.

info "Applying any pending migrations"
"${COMPOSE[@]}" run --rm --no-deps ${COMPOSE_CHECKOUT[@]+"${COMPOSE_CHECKOUT[@]}"} --entrypoint python web manage.py migrate
ok "Migrations applied"

# ── 7. Close again what the restore opened ───────────────────────────────────
# The restored database and files hold every account erased, grant revoked and
# recording purged since the archive was made. The maintenance spool's records
# say what those were, and they are applied before anyone can sign in.

RESUME="${COMPOSE[*]} run --rm --no-deps --entrypoint python web manage.py reapply_closures --end-sessions"
START="${COMPOSE[*]} start $APP_SERVICES"

info "Closing again what was erased, revoked or deleted since the backup"
replay_rc=0
if [ -n "$DISCARD_AFTER" ]; then
    RESUME="$RESUME --discard-after '$DISCARD_AFTER'"
    manage reapply_closures --end-sessions --discard-after "$DISCARD_AFTER" || replay_rc=$?
else
    preview="$(manage reapply_closures --dry-run)" \
        || die "Could not read what was closed since the backup, so the application stays stopped. Run it once that is resolved: $RESUME. Then start it: $START"
    printf '%s\n' "$preview"
    case "$preview" in
        ""|"Nothing to re-apply"*) ;;
        *)
            confirm "Apply these again? Answer no only if this restore is meant to bring something of it back." \
                || die "Nothing was applied, and the application stays stopped. To leave open what was closed after a given time and apply the rest: $RESUME --discard-after TIME. Then start it: $START"
            ;;
    esac
    manage reapply_closures --end-sessions || replay_rc=$?
fi
# 3 is the command's own status for a replay that ran and left something out.
# Any other failure may have applied nothing, erased accounts included.
if [ "$replay_rc" -ne 0 ] && [ "$replay_rc" -ne 3 ]; then
    die "The replay did not finish, and what was erased, revoked or deleted since the backup may be back. The application stays stopped. Resolve what the output names and run: $RESUME. Then start it: $START"
elif [ "$replay_rc" -eq 3 ]; then
    warn "Not everything erased, revoked or deleted since the backup could be applied again; see above."
    confirm "Start the application anyway?" \
        || die "The application stays stopped. Resolve what the output names and run: $RESUME. Then start it: $START"
else
    ok "Erasures, revocations and deletions are in force again"
fi

# ── 8. Restart application containers ────────────────────────────────────────

info "Restarting application containers"
# shellcheck disable=SC2086
"${COMPOSE[@]}" start $APP_SERVICES
ok "Application containers restarted"

echo
ok "Restore complete from archive: $ARCHIVE"
