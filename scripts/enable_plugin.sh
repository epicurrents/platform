#!/usr/bin/env bash
# Enable an Epicurrents plugin.
#
# Usage: enable_plugin.sh <plugin-name>
#
# Adds <plugin-name> to EPICURRENTS_PLUGINS in .env (comma-separated), fetches
# any plugin-specific submodule in a git checkout (the dicom plugin's OHIF viewer
# source; a distribution carries it built), and applies the plugin's migrations
# against PostgreSQL. The frontend loads the plugins the server enables, so
# nothing is rebuilt; restarting the stack serves the plugin.
#
# Runs the same in a developer's checkout, in a checkout deployed with
# bootstrap.sh and at the root of a deployment installed from a package, which
# carries this script beside its compose files. The deployment root is found by
# the compose file, as update.sh finds it, and the compose files are the ones
# DJANGO_MODE in .env stands for (compose_add_stack_files in lib/compose.sh): a
# package's start.sh records there the mode it started the stack in.
#
# Symmetric with scripts/switch_project.sh, but a deployment may enable zero
# or more plugins, so this is additive rather than a swap. Keeps db and redis
# running throughout.
#
# NEVER run migrate directly on the host — that would target the local SQLite
# dev database, not the Docker PostgreSQL, leaving the two inconsistent.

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

if [[ ! -d "$ROOT/plugins/$PLUGIN" ]]; then
    echo "Error: plugins/$PLUGIN/ does not exist." >&2
    exit 1
fi

# Docker or Podman, settled by the helper every operator script shares. Array
# form keeps a root path with a space in it one argument. A host with no runtime
# is refused here, before the submodule fetch and before any env file is edited.
# shellcheck source=scripts/lib/compose.sh
. "$SCRIPT_DIR/lib/compose.sh"
compose_detect_runtime
compose_require_runtime || exit 1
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

# Add PLUGIN to a comma-separated list, idempotently, preserving order.
list_add() {
    local current="$1"
    case ",$current," in
        *",$PLUGIN,"*) printf '%s' "$current" ;;                 # already present
        *) [[ -z "$current" ]] && printf '%s' "$PLUGIN" || printf '%s,%s' "$current" "$PLUGIN" ;;
    esac
}

# Upsert KEY=VALUE in FILE. Appends the line if the key is absent. Rewrites
# via a temp file rather than sed -i, whose in-place flag is incompatible
# between BSD (macOS) and GNU (Linux) sed.
set_kv() {
    local key="$1" value="$2" file="$3"
    if grep -qE "^$key=" "$file" 2>/dev/null; then
        local tmp
        tmp="$(mktemp)"
        awk -v key="$key" -v value="$value" \
            'index($0, key "=") == 1 { print key "=" value; next } { print }' \
            "$file" > "$tmp"
        # Written back rather than moved over it, which would leave .env with the mode
        # and the SELinux label the file had in /tmp.
        cat "$tmp" > "$file"
        rm -f "$tmp"
    else
        printf '%s=%s\n' "$key" "$value" >> "$file"
    fi
}

echo "==> Enabling plugin: $PLUGIN ($COMPOSE_STACK stack at $ROOT)"
echo ""

NEW_BACKEND=$(list_add "$(read_list EPICURRENTS_PLUGINS "$ENV_FILE")")

# Step 1: plugin-conditional submodules. The dicom plugin's OHIF viewer is
# marked `update = none` in .gitmodules; --checkout overrides that for this
# single invocation so it gets a real working tree.
echo "--- Step 1/3: Fetching plugin submodules (if any)..."
if [[ "$PLUGIN" == "dicom" && -e "$ROOT/.git" ]]; then
    git -C "$ROOT" submodule update --init --checkout plugins/dicom/ohif-viewer
fi
echo ""

# Step 2: migrate with the new plugin list passed as an explicit override, so
# .env is only written once the migration has succeeded — a failed
# migrate must not leave the plugin half-enabled in .env.
echo "--- Step 2/3: Ensuring database is running and applying migrations..."
"${COMPOSE[@]}" up -d db redis
"${COMPOSE[@]}" run --rm --no-deps ${COMPOSE_CHECKOUT[@]+"${COMPOSE_CHECKOUT[@]}"} -e EPICURRENTS_PLUGINS="$NEW_BACKEND" web python manage.py migrate
echo ""

echo "--- Step 3/3: Updating .env..."
set_kv EPICURRENTS_PLUGINS "$NEW_BACKEND" "$ENV_FILE"
# The dicom plugin refuses uploads until its UID key is set; generate one when
# .env has none, and never replace one it has, since a new key splits every
# study uploaded since from its later uploads.
if [[ "$PLUGIN" == "dicom" && -z "$(read_list DICOM_UID_KEY "$ENV_FILE")" ]]; then
    set_kv DICOM_UID_KEY "$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')" "$ENV_FILE"
    echo "    .env: DICOM_UID_KEY generated"
fi
echo "    .env: EPICURRENTS_PLUGINS=$NEW_BACKEND"
echo ""

echo "==> Plugin '$PLUGIN' enabled. Restart the stack to serve it:"
echo "    $(compose_command_line) up -d"
