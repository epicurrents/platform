#!/usr/bin/env bash
# restore.sh — restore the PostgreSQL database (and optionally file data) from a Borg archive
#
# Usage:
#   ./scripts/restore.sh             — interactive: list archives and prompt for selection
#   ./scripts/restore.sh <archive>   — restore directly from the named archive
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
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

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

APP_SERVICES="web celery celery-beat"

# The deployment's compose files. The migrate in step 6 is the reason: through
# the base file alone it runs the checkout's code under development settings
# against the production database.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
compose_require_runtime || die "No container runtime found."
compose_add_stack_files "$(pwd)"

# Which repository holds the archives depends on which tiers the deployment
# runs; resolved once so listing and extracting cannot disagree.
# shellcheck source=scripts/lib/borg_repo.sh
. "$(dirname "${BASH_SOURCE[0]}")/lib/borg_repo.sh"
resolve_borg_repo || die "Cannot restore: no Borg repository is configured."

# ── 1. Select archive ─────────────────────────────────────────────────────────

ARCHIVE="${1:-}"

if [ -z "$ARCHIVE" ]; then
    info "Available Borg archives"
    # Capture archive list; borg list outputs lines like:
    #   <name>                       <date>   <time>  [<size>]
    ARCHIVE_LIST="$("${COMPOSE[@]}" run --rm borg borg list --short "$BORG_REPO_TARGET" 2>/dev/null)"

    if [ -z "$ARCHIVE_LIST" ]; then
        die "No archives found in the Borg repository. Run './scripts/backup.sh' first."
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

# ── 7. Restart application containers ────────────────────────────────────────

info "Restarting application containers"
# shellcheck disable=SC2086
"${COMPOSE[@]}" start $APP_SERVICES
ok "Application containers restarted"

echo
ok "Restore complete from archive: $ARCHIVE"
