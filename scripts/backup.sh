#!/usr/bin/env bash
# backup.sh — trigger an on-demand Borg backup and prune old archives
#
# Usage:
#   ./scripts/backup.sh            — create backup and apply retention policy
#   ./scripts/backup.sh --list     — list existing archives only, no backup
#
# A package carries this script at its root: run ./backup.sh there.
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

info()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()    { printf '    \033[32m✓\033[0m  %s\n'  "$*"; }
die()   { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# The deployment's compose files: the production overlay changes the borg
# service's mounts and runtime posture, and a run through the base file alone
# would back up under a different definition from the one the stack runs.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
compose_require_runtime || exit 1
# A package whose .env does not say which stack it runs is asked, and refused
# when it cannot tell, since the files below would then be the wrong ones.
if [ "$ROOT" = "$SCRIPT_DIR" ]; then
    compose_require_recorded_mode "$ROOT" || exit 1
fi
compose_add_stack_files "$ROOT"

# ── Verify borg container / borg repo exist ───────────────────────────────────

"${COMPOSE[@]}" ps --services 2>/dev/null | grep -q '^borg$' \
    || die "No 'borg' service found in docker-compose.yml."

# ── List only ─────────────────────────────────────────────────────────────────

if [ "${1:-}" = "--list" ]; then
    # shellcheck source=scripts/lib/borg_repo.sh
    . "$SCRIPT_DIR/lib/borg_repo.sh"
    resolve_borg_repo || die "Nothing to list."
    info "Existing Borg archives ($BORG_REPO_TARGET)"
    "${COMPOSE[@]}" run --rm borg borg list "$BORG_REPO_TARGET"
    exit 0
fi

# ── Create backup ─────────────────────────────────────────────────────────────

info "Creating Borg backup"
"${COMPOSE[@]}" run --rm borg borgmatic create --stats --list
ok "Backup complete"

# ── Prune old archives ────────────────────────────────────────────────────────

info "Pruning archives according to retention policy"
"${COMPOSE[@]}" run --rm borg borgmatic prune --stats --list
ok "Prune complete"

info "Done"
