#!/usr/bin/env bash
# Disable an Epicurrents plugin.
#
# Usage: disable_plugin.sh <plugin-name>
#
# Removes <plugin-name> from EPICURRENTS_PLUGINS in .env. The frontend loads the
# plugins the server enables, so nothing is rebuilt; restarting the stack stops
# serving the plugin.
#
# Runs the same in a developer's checkout, in a checkout deployed with
# bootstrap.sh and at the root of a deployment installed from a package; see
# enable_plugin.sh for how the root and the stack's compose files are found.
#
# This does NOT drop the plugin's database tables — disabling is reversible and
# a re-enable expects its data intact. To remove a plugin's data permanently,
# handle that explicitly out of band. Keeps db and redis untouched.

set -euo pipefail

PLUGIN="${1:-}"
if [[ -z "$PLUGIN" ]]; then
    echo "Usage: $0 <plugin-name>" >&2
    exit 1
fi

# In a checkout this script lives in scripts/; in a package it sits at the
# deployment root, beside the compose file.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SCRIPT_DIR/docker-compose.yml" ]]; then
    ROOT="$SCRIPT_DIR"
else
    ROOT="$(dirname "$SCRIPT_DIR")"
fi
ENV_FILE="$ROOT/.env"

# The restart command is printed for the runtime this host has and the compose
# files this stack runs with, from the helper every operator script shares: a
# restart that left the production overlay out would bring a deployment up as a
# development stack. This script drives no container itself, so a host with no
# runtime is not refused; the hint then names Docker, the helper's fallback.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
# A package installed before its start.sh recorded the stack's mode is refused,
# since the files below would then be the wrong ones.
if [[ "$ROOT" == "$SCRIPT_DIR" ]]; then
    compose_require_recorded_mode "$ROOT" || exit 1
fi
compose_add_stack_files "$ROOT"

# Return the comma-separated value of KEY from FILE (empty if absent/blank).
read_list() {
    grep -E "^$1=" "$2" 2>/dev/null | head -1 | cut -d= -f2- | tr -d ' "'"'"'' || true
}

# Remove PLUGIN from a comma-separated list, preserving the order of the rest.
list_remove() {
    local current="$1" out="" item
    # Early return on an empty list: `read -ra items <<< ""` leaves the array
    # unset under bash 3.2 (macOS), and "${items[@]}" then trips `set -u`.
    if [[ -z "$current" ]]; then
        printf ''
        return 0
    fi
    local items=()
    IFS=',' read -ra items <<< "$current"
    for item in "${items[@]}"; do
        [[ -z "$item" || "$item" == "$PLUGIN" ]] && continue
        [[ -z "$out" ]] && out="$item" || out="$out,$item"
    done
    printf '%s' "$out"
}

# Set KEY=VALUE in FILE in place. No-op when the key is absent. Rewrites via a
# temp file rather than sed -i, whose in-place flag is incompatible between
# BSD (macOS) and GNU (Linux) sed.
set_kv() {
    local key="$1" value="$2" file="$3" tmp
    grep -qE "^$key=" "$file" 2>/dev/null || return 0
    tmp="$(mktemp)"
    awk -v key="$key" -v value="$value" \
        'index($0, key "=") == 1 { print key "=" value; next } { print }' \
        "$file" > "$tmp"
    # Written back rather than moved over it, which would leave .env with the mode
    # and the SELinux label the file had in /tmp.
    cat "$tmp" > "$file"
    rm -f "$tmp"
}

echo "==> Disabling plugin: $PLUGIN"
echo ""

NEW_BACKEND=$(list_remove "$(read_list EPICURRENTS_PLUGINS "$ENV_FILE")")

echo "--- Updating .env..."
set_kv EPICURRENTS_PLUGINS "$NEW_BACKEND" "$ENV_FILE"
echo "    .env: EPICURRENTS_PLUGINS=$NEW_BACKEND"
echo ""

echo "==> Plugin '$PLUGIN' disabled (its data was left intact). Restart the stack:"
echo "    $(compose_command_line) up -d"
echo ""
echo "Its tables stay in the database with their foreign keys into core tables, which Django no"
echo "longer knows about: a recording or account a plugin row points to can then be neither purged"
echo "nor erased. Re-enable the plugin, or drop its tables, before relying on either."
