# shellcheck shell=bash
# compose.sh — the one statement of how a host script spells its compose command.
#
# Sourced, never executed, and sourcing it does nothing but define functions.
# Safe under `set -euo pipefail`, and written for bash 3.2 so it runs on macOS.
#
# Docker or Podman is settled the way scripts/update.sh settles it, which is the
# reference: podman-docker installs a `docker` that answers by execing podman,
# so the name in the version string is the discriminator, not whether the
# command exists. Podman runs rootful, because every service runs as the
# deployment account against a bind mount and only a rootful runtime maps that
# uid to the deployment's owner — through sudo unless the caller is root
# already, since a root-owned caller's host may not have sudo at all.
#
# Who sources this and who cannot. The operator scripts do: manage.sh, logs.sh,
# switch_project.sh and rebuild-frontend.sh, which live only in a checkout, and
# backup.sh, restore.sh, enable_plugin.sh and disable_plugin.sh, which a package
# also carries at its root with this file as lib/compose.sh beside them.
# update.sh, the updater agent and the start.sh a package carries each keep
# their own copy of the detection, because each runs as a single file with no
# lib/ beside it — update.sh at a package's root and as the agent's root-owned
# copy, and a release is applied by the previous release's update.sh, which
# would not know to install a new file first. scripts/tests/test_compose_lib.py
# runs those copies against this file for every runtime case, so they cannot
# drift from it unnoticed. Change the logic here and there together.

# Set CONTAINER_RUNTIME (docker, podman, or empty) and COMPOSE, an array holding
# the compose command with no -f flags. Always returns 0. With no runtime on
# PATH, CONTAINER_RUNTIME is empty and COMPOSE falls back to `docker compose`,
# as update.sh has it: a script that drives a container then calls
# compose_require_runtime, and one that only prints a command still has one.
compose_detect_runtime() {
    if command -v docker >/dev/null 2>&1 && ! docker --version 2>&1 | grep -qi podman; then
        CONTAINER_RUNTIME=docker
        COMPOSE=(docker compose)
    elif command -v podman >/dev/null 2>&1; then
        CONTAINER_RUNTIME=podman
        if [ "$(id -u)" = 0 ]; then
            COMPOSE=(podman compose)
        else
            COMPOSE=(sudo -E podman compose)
        fi
    else
        # shellcheck disable=SC2034  # read by the sourcing script.
        CONTAINER_RUNTIME=""
        COMPOSE=(docker compose)
    fi
    return 0
}

# Refuse, in update.sh's words, when compose_detect_runtime found no runtime.
# Returns 1 rather than exiting, so the caller decides: `compose_require_runtime
# || exit 1`. Call it before the first change a script makes.
compose_require_runtime() {
    if [ -n "${CONTAINER_RUNTIME:-}" ]; then
        return 0
    fi
    echo "Error: No container runtime found — this needs Docker Engine or Podman, either one with Compose v2." >&2
    return 1
}

# Append the compose files of a deployed stack to COMPOSE, as update.sh layers
# them: the base file and the production overlay always, and the TLS proxy
# overlay when the .env named in $1 (default ./.env) carries a PROXY_DOMAIN
# value. The file names are relative, so the caller has changed into the
# deployment root. A stack brought up with the proxy overlay has to be driven
# with it, or `up -d` treats the running caddy container as an orphan. The
# audit-chain anchoring overlay is added when .env carries an
# ACTIVITY_ANCHOR_URL value and the overlay and its two secret files exist:
# celery recreated without it stops publishing anchors, and compose refuses a
# secret whose file is missing.
compose_add_production_overlays() {
    local env_file="${1:-.env}"
    COMPOSE+=(-f docker-compose.yml -f docker-compose.prod.yml)
    if [ -f "$env_file" ] && grep -qE '^PROXY_DOMAIN=[^[:space:]]' "$env_file"; then
        COMPOSE+=(-f docker-compose.proxy.yml)
    fi
    if [ -f "$env_file" ] && grep -qE '^ACTIVITY_ANCHOR_URL=[^[:space:]]' "$env_file" \
        && [ -f examples/evidence-host/docker-compose.anchor.yml ] \
        && [ -f anchor-signing-key ] && [ -f shipper-password ]; then
        COMPOSE+=(-f examples/evidence-host/docker-compose.anchor.yml)
    fi
    return 0
}

# Append the compose files of the stack this checkout runs to COMPOSE, and set
# COMPOSE_STACK to "production" or "development" and COMPOSE_CHECKOUT to the run
# flags a one-off command needs. $1 is the deployment root; the files are named
# by absolute path under it, so the command also works, and prints as a command
# that works, from another directory. Development only when $1/.env says
# DJANGO_MODE=development, the rule reset.sh applies before it wipes anything;
# any other value, or none, is a deployment and gets the files
# compose_add_production_overlays chooses. The base file alone runs web with
# DJANGO_MODE=development and the checkout bind-mounted, so a command a script
# runs through it on a production host reaches the production database under
# development settings: no boot guards and the in-process cache. Prints the stack it chose to stderr, so a developer whose
# .env still carries .env.example's DJANGO_MODE=production sees why the
# production overlay was used. Returns 1 when .env says development and the web
# container says production: a package's start.sh records development for the
# local stack, and one that later became a production stack without a domain
# still says so.
#
# COMPOSE_FILE, from the environment or $1/.env, is honoured as compose itself
# would: its files, relative ones under $1, replace the chosen list, since a
# deployment that layers further overlays there is driven with them. The mode
# still decides COMPOSE_STACK.
#
# COMPOSE_CHECKOUT holds `-v <root>:/code` on a production stack, for `run`
# only: the production web service mounts no checkout, and the commands these
# scripts run read and write host files under it (projects/.state.json, .env,
# an --output path). The production settings, and the image's entrypoint, stay,
# but the code is the checkout's, as it was through the base file: on a
# deployment whose checkout is ahead of its image, a restore's migrate applies
# the checkout's migrations. Update the image and the checkout together. Never
# pass it to `up`, which would put the checkout under the serving tier.
compose_add_stack_files() {
    local root="$1" env_file="$1/.env" mode="" start here word previous="" files="" file
    local separator="${COMPOSE_PATH_SEPARATOR:-}"
    if [ -f "$env_file" ]; then
        mode="$(grep -E '^DJANGO_MODE=' "$env_file" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'"'' || true)"
        if [ -z "$separator" ]; then
            separator="$(grep -E '^COMPOSE_PATH_SEPARATOR=' "$env_file" | tail -n 1 | cut -d= -f2- \
                | tr -d '[:space:]"'"'"'' || true)"
        fi
    fi
    separator="${separator:-:}"
    files="${COMPOSE_FILE:-}"
    if [ -z "$files" ] && [ -f "$env_file" ]; then
        files="$(grep -E '^COMPOSE_FILE=' "$env_file" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'"'' || true)"
    fi
    if [ "$mode" = development ]; then
        # shellcheck disable=SC2034  # read by the sourcing script.
        COMPOSE_STACK=development
        COMPOSE_CHECKOUT=()
    else
        # shellcheck disable=SC2034  # read by the sourcing script.
        COMPOSE_STACK=production
        # shellcheck disable=SC2034  # read by the sourcing script.
        COMPOSE_CHECKOUT=(-v "$root:/code")
    fi
    if [ -n "$files" ]; then
        while [ -n "$files" ]; do
            file="${files%%"$separator"*}"
            if [ "$file" = "$files" ]; then
                files=""
            else
                files="${files#*"$separator"}"
            fi
            if [ -z "$file" ]; then
                continue
            fi
            case "$file" in
                /*) COMPOSE+=(-f "$file") ;;
                *) COMPOSE+=(-f "$root/$file") ;;
            esac
        done
        echo "Using the $COMPOSE_STACK compose stack with the files COMPOSE_FILE names (DJANGO_MODE=${mode:-<unset>} in $env_file)." >&2
        return 0
    fi
    if [ "$COMPOSE_STACK" = development ]; then
        if [ "$(compose_deployed_mode "$root")" = production ]; then
            echo "Error: DJANGO_MODE in $env_file is 'development', but the web container was created by the production stack." >&2
            echo "       Going on would recreate its database container from the development files and run under development settings." >&2
            echo "       On a deployment, set DJANGO_MODE=production in $env_file and run this again." >&2
            echo "       On a development machine, start the development stack first: ${COMPOSE[*]} -f docker-compose.yml up -d" >&2
            return 1
        fi
        COMPOSE+=(-f "$root/docker-compose.yml")
    else
        # compose_add_production_overlays names its files relative to the root,
        # which it also checks them from; make each one absolute afterwards.
        start=${#COMPOSE[@]}
        here="$(pwd)"
        cd "$root" || return 1
        compose_add_production_overlays .env
        cd "$here" || return 1
        while [ "$start" -lt "${#COMPOSE[@]}" ]; do
            word="${COMPOSE[$start]}"
            if [ "$previous" = "-f" ]; then
                COMPOSE[start]="$root/$word"
            fi
            previous="$word"
            start=$((start + 1))
        done
    fi
    echo "Using the $COMPOSE_STACK compose stack (DJANGO_MODE=${mode:-<unset>} in $env_file)." >&2
    return 0
}

# Print the DJANGO_MODE of the web container of the stack at $1, running or
# stopped; nothing when there is no such container or the runtime does not
# answer. The overlay that created the container set it, whatever .env says.
# Call it before the compose files are added to COMPOSE.
compose_deployed_mode() {
    local id="" all runtime=("${COMPOSE[@]}")
    unset "runtime[$((${#runtime[@]} - 1))]"
    # The running one first, since -a can also list what a `run web` left behind.
    for all in "" -a; do
        id="$("${COMPOSE[@]}" -f "$1/docker-compose.yml" ps ${all:+"$all"} -q web 2>/dev/null \
            | grep -E '^[0-9a-f]{12,}$' | tail -n 1 || true)"
        if [ -n "$id" ]; then
            break
        fi
    done
    if [ -z "$id" ]; then
        return 0
    fi
    # The environment holds every secret, so only the one value leaves the pipe.
    "${runtime[@]}" inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2>/dev/null \
        | sed -n 's/^DJANGO_MODE=//p' | tail -n 1 || true
}

# Refuse when the package deployed at $1 has no record of the mode its stack
# runs in, and the stack does not say. A package's start.sh starts the local
# stack, the base file alone, when .env carries no PROXY_DOMAIN value, and
# writes DJANGO_MODE=development for compose_add_stack_files to read. A
# deployment installed by a start.sh from before it wrote that runs the local
# stack with no such record, and compose_add_stack_files would drive it through
# the production overlays, recreating db and redis with the production
# definitions. The same .env is right for a deployment whose TLS is terminated
# elsewhere: it runs the production stack without a domain, as update.sh brings
# it up. The web container tells the two apart, and start.sh is never advised
# for the second, where it would put the development stack over the production
# database. Returns 1 rather than exiting. Call it only for a script at a
# package's root, before compose_add_stack_files: a checkout deployed with
# bootstrap.sh is a production stack with or without a domain.
compose_require_recorded_mode() {
    local env_file="$1/.env" mode="" deployed=""
    if [ -f "$env_file" ]; then
        if grep -qE '^PROXY_DOMAIN=[^[:space:]]' "$env_file"; then
            return 0
        fi
        mode="$(grep -E '^DJANGO_MODE=' "$env_file" | tail -n 1 | cut -d= -f2- | tr -d '[:space:]"'"'"'' || true)"
    fi
    if [ "$mode" = development ]; then
        return 0
    fi
    deployed="$(compose_deployed_mode "$1")"
    case "$deployed" in
        production) return 0 ;;
        development)
            echo "Error: this package runs the local stack, but DJANGO_MODE in $env_file is '${mode:-<unset>}' and not 'development'." >&2
            echo "       Run ./start.sh once, which records the mode it starts the stack in, and run this again." >&2
            ;;
        *)
            echo "Error: $env_file names no PROXY_DOMAIN, and there is no web container to tell whether this deployment runs the production stack or the local one." >&2
            echo "       If TLS is terminated elsewhere, create the production stack and run this again:" >&2
            echo "         ${COMPOSE[*]} -f docker-compose.yml -f docker-compose.prod.yml up -d" >&2
            echo "       If this is a local trial, run ./start.sh instead. Do not run it on a production deployment without a domain: it starts the development server over the database." >&2
            ;;
    esac
    return 1
}

# Print COMPOSE as one line an operator can paste: each word shell-quoted, so a
# root path with a space in it survives the copy.
compose_command_line() {
    local word line=""
    for word in "${COMPOSE[@]}"; do
        line="$line$(printf '%q' "$word") "
    done
    printf '%s' "${line% }"
}
