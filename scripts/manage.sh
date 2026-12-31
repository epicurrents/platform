#!/usr/bin/env bash
# manage.sh — run a Django management command inside the web container
#
# Usage:
#   ./scripts/manage.sh <command> [args...]
# A distribution carries this script at its root: ./manage.sh <command> there.
#
# Examples:
#   ./scripts/manage.sh migrate
#   ./scripts/manage.sh createsuperuser
#   ./scripts/manage.sh shell
#   ./scripts/manage.sh rollback_change 42 --user-id 1
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# In a checkout this lives in scripts/; a distribution ships it at the root.
if [ -f "$SCRIPT_DIR/docker-compose.yml" ]; then
    ROOT="$SCRIPT_DIR"
else
    ROOT="$(dirname "$SCRIPT_DIR")"
fi
cd "$ROOT"

if [ $# -eq 0 ]; then
    echo "Usage: $0 <management-command> [args...]"
    echo "       $0 help   — list available commands"
    exit 1
fi

# The stack's own compose files, so a command on a deployment runs under the
# production settings and image, not the base file's development model against
# the same database. Docker or Podman, as every operator script settles it.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
compose_require_runtime || exit 1
if [ "$ROOT" = "$SCRIPT_DIR" ]; then
    # A package's .env may not record which stack runs.
    compose_require_recorded_mode "$ROOT" || exit 1
fi
compose_add_stack_files "$ROOT"

exec "${COMPOSE[@]}" run --rm ${COMPOSE_CHECKOUT[@]+"${COMPOSE_CHECKOUT[@]}"} web python manage.py "$@"
