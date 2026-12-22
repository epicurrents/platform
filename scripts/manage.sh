#!/usr/bin/env bash
# manage.sh — run a Django management command inside the web container
#
# Usage:
#   ./scripts/manage.sh <command> [args...]
#
# Examples:
#   ./scripts/manage.sh migrate
#   ./scripts/manage.sh createsuperuser
#   ./scripts/manage.sh shell
#   ./scripts/manage.sh rollback_change 42 --user-id 1
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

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
compose_add_stack_files "$(pwd)"

exec "${COMPOSE[@]}" run --rm ${COMPOSE_CHECKOUT[@]+"${COMPOSE_CHECKOUT[@]}"} web python manage.py "$@"
