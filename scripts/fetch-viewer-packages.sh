#!/usr/bin/env bash
# fetch-viewer-packages.sh — put the viewer's packages where its build expects them
#
# Usage:
#   ./scripts/fetch-viewer-packages.sh           — fetch every package at the commit it is pinned to
#   ./scripts/fetch-viewer-packages.sh --record  — pin the commits that are checked out now
#
# frontend/viewer carries the viewer's build scripts and its lockfile, and none
# of its packages: each is a repository of its own. frontend/viewer-packages.txt
# names them with an exact commit. The viewer's own `npm run setup` takes the
# head of each main branch instead, and two heads need not agree with each other
# or with the lockfile.
#
# Run by bootstrap.sh and by update.sh in repo mode, on the host: the build
# container has no git. A package somebody works on is never touched, only one
# that is missing, or that this script put there and nobody has changed since.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

PINS="frontend/viewer-packages.txt"
VIEWER="frontend/viewer"
# Ignored by the viewer's git, and outside every directory npm reads as a package.
PARTIAL="$VIEWER/build/fetch"
# Set in a package's own git config: the commit this script left it at. A head
# anywhere else is somebody's, and may carry commits no branch points at.
PLACED="epicurrents.fetchedCommit"

info() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '    \033[33m!\033[0m  %s\n' "$*" >&2; }
die()  { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

RECORD=false
for arg in "$@"; do
    case "$arg" in
        --record) RECORD=true ;;
        *) die "Unknown argument: $arg" ;;
    esac
done

[ -f "$PINS" ] || die "$PINS is missing."
[ -f "$VIEWER/package.json" ] \
    || die "$VIEWER is empty. Run 'git submodule update --init --recursive' first."

if [ "$RECORD" = true ]; then
    tmp="$(mktemp)"
    trap 'rm -f "$tmp"' EXIT
    while read -r dir rest; do
        case "$dir" in
            "#"|"") printf '%s\n' "$dir${rest:+ $rest}" ;;
            builder) printf 'builder %s\n' "$(git -C "$VIEWER" rev-parse HEAD)" ;;
            *)
                [ -e "$VIEWER/$dir/.git" ] || die "$VIEWER/$dir is not a git checkout."
                [ -z "$(git -C "$VIEWER/$dir" status --porcelain --untracked-files=no)" ] \
                    || die "$VIEWER/$dir has uncommitted changes."
                printf '%s %s %s\n' "$dir" "${rest%% *}" "$(git -C "$VIEWER/$dir" rev-parse HEAD)"
                ;;
        esac
    done < "$PINS" > "$tmp"
    cat "$tmp" > "$PINS"
    echo "Recorded in $PINS. Every commit has to be pushed before anyone else can fetch it."
    exit 0
fi

info "Fetching the viewer's packages"
while read -r dir url commit; do
    case "$dir" in "#"*|""|builder) continue ;; esac
    target="$VIEWER/$dir"
    if [ -e "$target" ]; then
        # Its own .git, or git would answer for the viewer around it.
        if [ ! -e "$target/.git" ]; then
            warn "$dir is not a git checkout, leaving it as it is"
            continue
        fi
        head="$(git -C "$target" rev-parse HEAD)"
        [ "$head" != "$commit" ] || continue
        if branch="$(git -C "$target" symbolic-ref --quiet --short HEAD)"; then
            warn "$dir is on branch $branch, leaving it as it is (pinned: $commit)"
            continue
        fi
        if [ "$head" != "$(git -C "$target" config --local --get "$PLACED" || true)" ]; then
            warn "$dir is at ${head:0:9}, where this script did not put it, leaving it as it is (pinned: $commit)"
            continue
        fi
        if [ -n "$(git -C "$target" status --porcelain --untracked-files=no)" ]; then
            warn "$dir has uncommitted changes, leaving it as it is (pinned: $commit)"
            continue
        fi
        git -C "$target" fetch --quiet --depth 1 "$url" "$commit"
        git -C "$target" checkout --quiet --detach "$commit"
        git -C "$target" config --local "$PLACED" "$commit"
        echo "    $dir moved to ${commit:0:9}"
        continue
    fi
    # Beside the packages until it is whole, so that an interrupted fetch is
    # not mistaken for a package next time.
    rm -rf "$PARTIAL"
    mkdir -p "$PARTIAL" "$(dirname "$target")"
    git init --quiet "$PARTIAL"
    git -C "$PARTIAL" remote add origin "$url"
    git -C "$PARTIAL" fetch --quiet --depth 1 origin "$commit"
    git -C "$PARTIAL" checkout --quiet --detach "$commit"
    git -C "$PARTIAL" config --local "$PLACED" "$commit"
    mv "$PARTIAL" "$target"
    echo "    $dir at ${commit:0:9}"
done < "$PINS"
