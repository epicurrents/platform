#!/usr/bin/env bash
# make-bootstrap-fixture.sh — assemble a minimal copy of the platform in one of
# three shapes: a CI bootstrap-smoke fixture (default), a browsable base-UI demo
# (--demo), or a runnable distribution for a project (--dist).
#
# By default it copies only the Docker config and backend platform parts — no
# frontend, no projects, no plugins, no docs, no git history. The Vue frontend
# and the projects/ and plugins/ trees are excluded by default: the base platform
# imports none of them when EPICURRENTS_PROJECT and EPICURRENTS_PLUGINS are
# blank, and a backend bring-up does not need the frontend bundles. Pass
# --with-frontend, --with-project and/or --with-plugin to include them. The
# projects/__init__.py package marker is the one exception, and always ships —
# the bundled Dockerfile copies projects/ unconditionally, so a package without
# it cannot build its own image.
#
# Projects and plugins are both add-on trees merged into settings and URLs at
# boot, and are copied by the same rules; they differ in cardinality. Exactly one
# project is active (EPICURRENTS_PROJECT), so copying several activates none and
# leaves the choice to the operator, whereas every copied plugin is activated
# (EPICURRENTS_PLUGINS is a comma-separated list) because that is the composition
# a deployment actually runs.
#
# --demo builds a self-contained package an interested party can run on a naive
# Docker host to browse the base UI: it bundles the prebuilt frontend/dist (no
# viewer-dist, no project) and generates a human start.sh + README.md.
#
# --dist builds a runnable distribution: like --demo but also bundles the
# compiled viewer-dist (so the signal viewer works) and, with --with-project
# NAME, activates that project — the full experience for a given project.
#
# Usage:
#   scripts/make-bootstrap-fixture.sh <dest> [options]
#
#   <dest>               Directory to populate. Created if absent. Must be empty
#                        unless --force is given (which clears it first).
#   --force              Overwrite a non-empty destination.
#   --with-frontend      Also copy the Vue frontend source (excludes
#                        node_modules / dist / caches; the frontend-build service
#                        rebuilds those). The runner then builds the bundles.
#   --with-project NAME  Also copy projects/NAME. Repeatable. With --dist (or the
#                        default fixture) a single project is activated
#                        (EPICURRENTS_PROJECT) so its migrations run and API mounts.
#                        Only the files git tracks ship, and the rest are named in
#                        the output; the same holds for a plugin or a converter that is
#                        a git repository of its own. See --with-untracked.
#   --with-projects      Copy every projects/* tree (none auto-activated).
#   --with-untracked     Ship the untracked files of those too, such as
#                        an asset its .gitignore leaves out. Only the names in
#                        SECRET_EXCLUDES are then kept back, so look at what lies
#                        in the directory first.
#   --with-plugin NAME   Also copy plugins/NAME and activate it
#                        (EPICURRENTS_PLUGINS) so its migrations run and its API
#                        mounts. Repeatable. With --dist every other plugin is
#                        carried as well, inactive (see --dist).
#   --with-plugins       Copy and activate every plugins/* tree.
#   --with-converter NAME  Ship the converter checkout recordings/converters/NAME
#                        in bundled-converters/NAME, which the image installs.
#                        Repeatable. A checkout not named here never ships: a
#                        converter may be copyleft, and a package hands it to
#                        whoever receives it. The manifest names what ships, and
#                        an update refuses a package that drops one.
#   --demo               Browsable base-UI package: prebuilt frontend/dist (run
#                        `npm run build` in frontend/ first), no viewer-dist, no
#                        project, no plugins; human start.sh + README.md. The
#                        signal viewer is not included. Excludes --with-frontend
#                        and the project / plugin flags.
#   --dist               Runnable distribution: prebuilt frontend/dist + viewer-dist
#                        (run `npm run build` and `npm run build:viewer` first),
#                        plus --with-project NAME and/or --with-plugin NAME to
#                        activate them. Carries every plugins/* tree, the ones not
#                        named inactive: the manifest lists them as carried_plugins,
#                        and a deployment enables any of them in its own .env.
#                        Generates a human start.sh + README.md. Excludes
#                        --with-frontend.
#   --proxy-domain DOMAIN  Preconfigure the package for a domain: PROXY_DOMAIN,
#                        FRONTEND_URL, and the host-header allowlist, which is
#                        appended to rather than replaced. A bare hostname, no
#                        scheme. Requires --acme-email, because the stack refuses
#                        to start with a domain and no certificate contact, and
#                        --demo or --dist, since only their start.sh acts on it.
#   --acme-email ADDRESS Certificate-authority contact for --proxy-domain. Expiry
#                        warnings go there, which on an unmonitored deployment is
#                        the only notice before a certificate lapses.
#   --federation         Also set FEDERATION_INSTANCE_URL from --proxy-domain.
#                        Off by default: init_env already generates the keypair,
#                        so filling the URL is what completes the trio and leaves
#                        the instance ready to federate. Inert until a peer is
#                        added, but a posture worth choosing rather than
#                        inheriting from having named a domain.
#   --tarball            Also pack <dest> into <dest>.tar.gz, stamped as owned by
#                        uid/gid 1000 — the default deployment account. Ownership
#                        is why this exists rather than being left to the caller:
#                        tar records the *builder's* uid, an update rsyncs it onto
#                        the deployment as root, and the deployment account then
#                        cannot write its own deployment root. The package gets a
#                        FILELIST at its root (every file it ships, so update.sh
#                        can prune what the previous release shipped and this one
#                        does not) and a manifest beside the tarball,
#                        <dest>.tar.gz.manifest.json, naming its version, hash,
#                        project and plugins.
#   --sign-key PATH      Sign the manifest with this Ed25519 private key (made
#                        with scripts/lib/release_sign.py keygen) and ship the
#                        public key as RELEASE_KEY.pub at the package root. The
#                        signature lands in <dest>.tar.gz.manifest.sig; update.sh
#                        verifies it before extracting anything and applies an
#                        unsigned package only on an explicit opt-out. Required
#                        with --tarball unless --unsigned is given. Refused
#                        when the platform version is not greater than the newest
#                        release tag, because a remotely applied package must be
#                        newer than what it replaces; the tagged commit itself,
#                        with no tracked file changed, may be signed.
#   --unsigned           Build the --tarball without a signature, on purpose: a
#                        development build, or a version not yet released. A
#                        deployment applies it only with
#                        ./update.sh --archive FILE --allow-unsigned, from a
#                        directory outside its update/, and the Maintenance tab
#                        refuses it.
#   --successor-key PATH Announce the next release key: the public key at PATH
#                        (the .pub file keygen writes) goes into the signed
#                        manifest and ships as RELEASE_KEY.next.pub, so a
#                        deployment that applies this package trusts packages
#                        signed with it from then on. Sign the release after
#                        this one with the new key. Requires --sign-key.
#   --network-name NAME  Docker network the package joins. Defaults to the
#                        destination directory name, which is what keeps a
#                        package off any other stack on the same host — see the
#                        note below. Pass a name to join an existing network on
#                        purpose.
#
# On the network default: the compose file names its network, rather than letting
# compose scope it to the project, so an externally-managed container can join a
# predictable one. That makes the name a host-wide identifier, and two stacks
# sharing it share the alias `db` — a package then reaches whichever database
# answers first, which on a developer machine can be the live one. It is refused
# only because each deployment generates its own password. Deriving the default
# from the destination gives every package its own network without anyone having
# to remember to ask for one.
#
# After it runs: cd into <dest> and run ./start.sh (--demo / --dist) or
# ./bootstrap-smoke.sh (default), or the docker compose `test` / `test-postgres`
# services.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# ── Helpers ──────────────────────────────────────────────────────────────────

bold() { printf '\033[1m%s\033[0m\n'          "$*"; }
info() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
ok()   { printf '    \033[32m✓\033[0m  %s\n'  "$*"; }
warn() { printf '    \033[33m!\033[0m  %s\n'  "$*" >&2; }
die()  { printf '\n\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Flags that stamp an archive as owned by the deployment account rather than by
# whoever built it. An archive built on macOS otherwise carries the builder's uid
# (501 there), update.sh rsyncs it onto the deployment as root, and the account the
# containers run as is locked out of files in its own tree.
#
# 1000 rather than 0, deliberately: root-owned members land as root-owned files when
# root extracts them, and reproduce the same lockout with a different uid. 1000 is
# the default deployment account (EPICURRENTS_UID). A deployment running as another
# account is unaffected either way: update.sh overlays a package with the ownership
# of the tree it is applied to, and an account extracting the archive itself gets
# its own ownership, since tar cannot set ownership unprivileged.
#
# The two tar flavours spell this differently. Read to EOF rather than piping into
# `head` — under `set -o pipefail` an early close kills the producer and the whole
# substitution fails.
tar_ownership_flags() {
    local version
    version="$(tar --version 2>/dev/null | awk 'NR == 1 { v = $0 } END { print v }')"
    case "$version" in
        *GNU*) printf '%s' "--owner=1000 --group=1000 --numeric-owner" ;;
        *)     printf '%s' "--uid 1000 --gid 1000 --numeric-owner" ;;
    esac
}

# COPYFILE_DISABLE stops macOS writing extended attributes as ._* members, but
# bsdtar still records them as LIBARCHIVE.xattr.* pax headers, and macOS stamps
# com.apple.provenance on most files a checkout holds. GNU tar ignores each header
# with a warning, so a recipient's first extraction prints hundreds of lines that
# read like a damaged archive. GNU tar stores no xattrs unless asked, so only bsdtar
# needs telling.
tar_metadata_flags() {
    local version
    version="$(tar --version 2>/dev/null | awk 'NR == 1 { v = $0 } END { print v }')"
    case "$version" in
        *bsdtar*) printf '%s' "--no-xattrs --no-mac-metadata" ;;
        *)        printf '%s' "" ;;
    esac
}

# ── Provenance of the prebuilt bundle ────────────────────────────────────────
# Vite bakes VITE_PROJECT into the SPA at build time, so a
# package assembled from a prebuilt frontend/dist inherits whatever the builder's
# checkout happened to have active when it last ran `npm run build`. Building a
# base distribution on a checkout with a project active is the ordinary way to
# reach that, and it ships the project's entire UI — its routes, its nav links,
# its name — inside a package whose backend is configured to run no project.
# Nothing fails: the package starts, and the recipient is offered links into API
# mounts that do not exist.
#
# frontend/dist/build-info.json is the stamp the build writes about itself, and
# it is read here rather than frontend/.env because the .env can be edited after
# a build while the stamp cannot. A bundle may be blank — the base UI, which
# every package can serve — or name one of the projects this package carries.
# Anything else is the mismatch above, and it stops the packaging.

# Read one string field out of the flat JSON the build stamps. Deliberately not
# jq: this is host tooling that must run wherever a developer builds a package.
# grep reads the file directly rather than feeding a pipeline that stops early —
# under `set -o pipefail` an early close kills the producer and takes the whole
# substitution with it, which is the same trap tar_ownership_flags documents.
bundle_field() {
    local line
    line="$(grep -m1 "\"$1\"" "$REPO_ROOT/frontend/dist/build-info.json" || true)"
    line="${line#*:}"
    line="${line#*\"}"
    printf '%s' "${line%%\"*}"
}

# Whether $1 appears in the remaining arguments. A loop rather than a pattern
# match on a joined string, which would let "demo" match "demonstration".
contains() {
    local needle="$1"
    shift
    local item
    for item in "$@"; do
        [ "$item" = "$needle" ] && return 0
    done
    return 1
}

check_bundle_provenance() {
    local info_file="$REPO_ROOT/frontend/dist/build-info.json"
    local bundle_project
    # An unreadable stamp is refused the same way a missing one is. Reading the
    # value alone would not do it: a truncated or hand-edited file yields an empty
    # project, which is the spelling of "the base UI" and goes into any package —
    # so the check would pass on exactly the file it could not read.
    if [ ! -f "$info_file" ] || ! grep -q '"project"' "$info_file"; then
        die "$(printf '%s\n' \
            "frontend/dist carries no readable build-info.json, so nothing says which project" \
            "it was built for and the package cannot be shown to match itself. Rebuild the SPA:" \
            "  cd frontend && npm run build")"
    fi
    bundle_project="$(bundle_field project)"
    if [ -n "$bundle_project" ] && ! contains "$bundle_project" ${PROJECTS[@]+"${PROJECTS[@]}"}; then
        die "$(printf '%s\n' \
            "frontend/dist was built for the project '${bundle_project}', which this package" \
            "does not carry. Shipping it would put that project's whole UI in front of a" \
            "backend configured to run none of it. Either build the base UI:" \
            "  blank VITE_PROJECT in frontend/.env, then cd frontend && npm run build" \
            "or bundle the project the UI expects:" \
            "  --with-project ${bundle_project}")"
    fi
    # A build that compiled its plugins in stamped their list; one that loads
    # the plugins the server enables stamps none. The former serves exactly its
    # list, and a deployment enabling another carried plugin would get that
    # plugin's backend without its frontend.
    if grep -q '"plugins"' "$info_file"; then
        die "$(printf '%s\n' \
            "frontend/dist was built with its plugins compiled in, by a frontend from before" \
            "the SPA loaded the plugins the server enables. Rebuild it:" \
            "  cd frontend && npm run build")"
    fi
    ok "Bundle built for: ${bundle_project:-<base>}"
}

# ── Arguments ────────────────────────────────────────────────────────────────

DEST=""
FORCE=false
WITH_FRONTEND=false
WITH_ALL_PROJECTS=false
WITH_ALL_PLUGINS=false
DEMO=false
DIST=false
TARBALL=false
SIGN_KEY=""
SIGN_KEY_ID=""
UNSIGNED=false
SUCCESSOR_KEY=""
NETWORK_NAME=""
PROXY_DOMAIN_ARG=""
ACME_EMAIL_ARG=""
FEDERATION=false
PROJECTS=()
PLUGINS=()
CONVERTERS=()
WITH_UNTRACKED=false

while [ $# -gt 0 ]; do
    case "$1" in
        --force) FORCE=true ;;
        --with-frontend) WITH_FRONTEND=true ;;
        --with-projects) WITH_ALL_PROJECTS=true ;;
        --with-plugins) WITH_ALL_PLUGINS=true ;;
        --with-untracked) WITH_UNTRACKED=true ;;
        --demo) DEMO=true ;;
        --dist) DIST=true ;;
        --tarball) TARBALL=true ;;
        --unsigned) UNSIGNED=true ;;
        --sign-key)
            shift
            [ $# -gt 0 ] || die "--sign-key requires a key file path."
            SIGN_KEY="$1"
            ;;
        --successor-key)
            shift
            [ $# -gt 0 ] || die "--successor-key requires a public key file path."
            SUCCESSOR_KEY="$1"
            ;;
        --with-project)
            shift
            [ $# -gt 0 ] || die "--with-project requires a project name."
            PROJECTS+=("$1")
            ;;
        --with-plugin)
            shift
            [ $# -gt 0 ] || die "--with-plugin requires a plugin name."
            PLUGINS+=("$1")
            ;;
        --with-converter)
            shift
            [ $# -gt 0 ] || die "--with-converter requires a converter name."
            CONVERTERS+=("$1")
            ;;
        --network-name)
            shift
            [ $# -gt 0 ] || die "--network-name requires a name."
            NETWORK_NAME="$1"
            ;;
        --proxy-domain)
            shift
            [ $# -gt 0 ] || die "--proxy-domain requires a hostname."
            PROXY_DOMAIN_ARG="$1"
            ;;
        --acme-email)
            shift
            [ $# -gt 0 ] || die "--acme-email requires an address."
            ACME_EMAIL_ARG="$1"
            ;;
        --federation) FEDERATION=true ;;
        # Print the header comment as the usage text: from line 2 up to the first
        # line that is not a comment, so adding options above never needs a line
        # number here (the old fixed range had drifted into the code below it).
        -h|--help) sed -n '2,$p' "$0" | sed -n '/^#/!q; s/^# \{0,1\}//p'; exit 0 ;;
        -*) die "Unknown option: $1 (try --help)" ;;
        *)
            [ -z "$DEST" ] || die "Only one destination may be given (got '$DEST' and '$1')."
            DEST="$1"
            ;;
    esac
    shift
done

[ -n "$DEST" ] || die "Destination directory required. Usage: $0 <dest> [options]"
command -v rsync &>/dev/null || die "rsync is required but not installed."

# ── Release signing ──────────────────────────────────────────────────────────
# The manifest and the signature are produced by scripts/lib/release_sign.py.
# The manifest needs any Python 3; signing needs the `cryptography` package,
# because the system openssl on a Mac is LibreSSL and cannot sign Ed25519. The
# project venv has it; a bare python3 may not. Everything here is checked
# before a single file is copied, so a missing key or module fails in a second
# rather than after the copy.
RELEASE_SIGN="$SCRIPT_DIR/lib/release_sign.py"
if [ -x "$REPO_ROOT/.venv/bin/python" ]; then
    PYTHON="$REPO_ROOT/.venv/bin/python"
else
    PYTHON="$(command -v python3 || true)"
fi
# A tarball is signed unless the builder says otherwise: update.sh refuses an
# unsigned package by default, so an unsigned one built by accident would only
# move the failure to the deployment.
if [ "$UNSIGNED" = true ]; then
    [ "$TARBALL" = true ] || die "--unsigned applies to --tarball only."
    [ -z "$SIGN_KEY" ] || die "--unsigned and --sign-key contradict each other; pick one."
elif [ "$TARBALL" = true ] && [ -z "$SIGN_KEY" ]; then
    die "$(printf '%s\n' \
        "--tarball signs the package: pass --sign-key PATH (make a key with" \
        "  python3 scripts/lib/release_sign.py keygen release.key" \
        "and give each deployment release.key.pub as RELEASE_KEY.pub), or pass --unsigned" \
        "for a build a deployment applies only by naming it with --allow-unsigned.")"
fi
if [ "$TARBALL" = true ]; then
    [ -f "$RELEASE_SIGN" ] || die "scripts/lib/release_sign.py is missing; the packager cannot write a manifest without it."
    [ -n "$PYTHON" ] || die "python3 is required to write the package manifest."
fi
#: What update.sh must be at least, for a package this packager writes. Bumped
#: with UPDATER_SCRIPT_VERSION in scripts/update.sh whenever a package starts
#: relying on something an older script does not do.
MIN_UPDATER_VERSION=2
#: The host agent this package ships under updater/, from its own constant; the
#: manifest names it so a deployment can see whether a newer agent is on offer.
#: Empty, and the manifest says null, where the tree has no agent (a synthetic
#: repository root in the tests); a distribution build refuses that below.
AGENT_VERSION="$(sed -n '/^AGENT_VERSION=/{s/^AGENT_VERSION=//p;q;}' "$REPO_ROOT/scripts/updater/epicurrents-updater.sh" 2>/dev/null || true)"

if [ -n "$SIGN_KEY" ]; then
    [ "$TARBALL" = true ] || die "--sign-key signs the tarball's manifest; add --tarball."
    [ -f "$SIGN_KEY" ] || die "--sign-key: no such file: $SIGN_KEY"
    "$PYTHON" -c 'import cryptography' 2>/dev/null \
        || die "Signing needs the 'cryptography' package for $PYTHON. Use the project venv (.venv), or pip install cryptography."
    SIGN_PUB="$(mktemp)"
    trap 'rm -f "$SIGN_PUB"' EXIT
    "$PYTHON" "$RELEASE_SIGN" pubkey "$SIGN_KEY" --out "$SIGN_PUB" \
        || die "--sign-key: $SIGN_KEY is not a usable Ed25519 private key."
    SIGN_KEY_ID="$("$PYTHON" "$RELEASE_SIGN" key-id "$SIGN_PUB")"
    # A signed package is what a remote update applies, and a remote update is
    # refused unless the package is newer than the installed release. A package
    # carrying an already-released version would be refused everywhere it is
    # sent, so refuse it here, where the fix (bump __version__) is one line away.
    # The release itself is the exception: its tag may be made before its package
    # is, so an equal version signs from the tagged commit with nothing changed.
    PLATFORM_VERSION="$("$PYTHON" "$RELEASE_SIGN" version)"
    NEWEST_TAG=""
    while IFS= read -r _tag; do
        [ -n "$_tag" ] || continue
        _tagv="${_tag#v}"
        # Only plain MAJOR.MINOR.PATCH tags take part: the platform's parser
        # rejects a pre-release or a partial tag, and one of those seeded as
        # the newest would mask every later comparison.
        "$PYTHON" "$RELEASE_SIGN" vercmp "$_tagv" "$_tagv" >/dev/null 2>&1 || continue
        if [ -z "$NEWEST_TAG" ] || [ "$("$PYTHON" "$RELEASE_SIGN" vercmp "$_tagv" "$NEWEST_TAG")" = 1 ]; then
            NEWEST_TAG="$_tagv"
        fi
    done < <(git -C "$REPO_ROOT" tag -l 'v[0-9]*' 2>/dev/null || true)
    _order=1
    if [ -n "$NEWEST_TAG" ]; then
        _order="$("$PYTHON" "$RELEASE_SIGN" vercmp "$PLATFORM_VERSION" "$NEWEST_TAG")"
    fi
    if [ "$_order" = 0 ]; then
        _tagged="$(git -C "$REPO_ROOT" rev-parse -q --verify "refs/tags/v$NEWEST_TAG^{commit}" 2>/dev/null || true)"
        _head="$(git -C "$REPO_ROOT" rev-parse -q --verify HEAD 2>/dev/null || true)"
        if [ -z "$_tagged" ] || [ "$_tagged" != "$_head" ]; then
            die "Refusing to sign version $PLATFORM_VERSION: the newest release tag is v$NEWEST_TAG and it is on another commit than the one checked out, so this package would carry a released version without being that release. Check out v$NEWEST_TAG to package the release, or bump __version__ in epicurrents/version.py."
        fi
        # Tracked files only: a checkout holds untracked work of its own. Nor
        # the submodules, which a development checkout keeps at commits of its
        # own: a release package copies nothing from them. The compiled frontend
        # it does carry is untracked, so no check here says what it was built from.
        _changed="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=no --ignore-submodules=all)" \
            || die "Refusing to sign version $PLATFORM_VERSION: git could not say whether the checkout matches v$NEWEST_TAG."
        if [ -n "$_changed" ]; then
            die "Refusing to sign version $PLATFORM_VERSION: the checkout is at v$NEWEST_TAG but these tracked files differ from it, so the package would not be that release. Restore them first:
$_changed"
        fi
    elif [ "$_order" != 1 ]; then
        die "Refusing to sign version $PLATFORM_VERSION: the newest release tag is v$NEWEST_TAG, and a signed package must be newer than any release it could be applied over. Bump __version__ in epicurrents/version.py first."
    fi
    # The other half: a version above every tag is not thereby a release. The
    # tree carries the next version while it is being built, and a package
    # signed from it then would leave every deployment that applied it
    # refusing the release itself as no newer than what it runs. The changelog
    # says which of the two this is. EPICURRENTS_CHANGELOG names another file
    # for the tests, and must exist when it is set; a tree without a changelog
    # of its own is not checked.
    RELEASE_CHANGELOG="${EPICURRENTS_CHANGELOG:-$REPO_ROOT/CHANGELOG.md}"
    [ -z "${EPICURRENTS_CHANGELOG:-}" ] || [ -f "$RELEASE_CHANGELOG" ] \
        || die "EPICURRENTS_CHANGELOG names $RELEASE_CHANGELOG, which is not a file."
    if [ -f "$RELEASE_CHANGELOG" ] && ! grep -Fq "## [$PLATFORM_VERSION]" "$RELEASE_CHANGELOG"; then
        die "Refusing to sign version $PLATFORM_VERSION: $RELEASE_CHANGELOG has no '## [$PLATFORM_VERSION]' heading, so the version is still being built. A deployment that applied a signed package of it would refuse the release itself as no newer. Give the release its changelog heading first."
    fi
fi
SUCCESSOR_KEY_ID=""
if [ -n "$SUCCESSOR_KEY" ]; then
    [ -n "$SIGN_KEY" ] || die "--successor-key announces the key that signs the next release; it needs --sign-key for this one."
    [ -f "$SUCCESSOR_KEY" ] || die "--successor-key: no such file: $SUCCESSOR_KEY"
    SUCCESSOR_KEY_ID="$("$PYTHON" "$RELEASE_SIGN" key-id "$SUCCESSOR_KEY" 2>/dev/null)" \
        || die "--successor-key: $SUCCESSOR_KEY is not an Ed25519 public key (pass the .pub file keygen wrote)."
    [ "$SUCCESSOR_KEY_ID" != "$SIGN_KEY_ID" ] || die "--successor-key names the key that signs this release; a successor is a different key."
fi

# Resolve DEST to an absolute path without requiring it to exist yet.
mkdir -p "$DEST"
DEST="$(cd "$DEST" && pwd)"
[ "$DEST" != "$REPO_ROOT" ] || die "Destination must not be the repository root itself."

if [ -n "$(ls -A "$DEST" 2>/dev/null)" ]; then
    [ "$FORCE" = true ] || die "Destination '$DEST' is not empty. Re-run with --force to overwrite."
    info "Clearing non-empty destination (--force)"
    find "$DEST" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    ok "Cleared $DEST"
fi

# Resolve the project list: --with-projects expands to every project directory.
if [ "$WITH_ALL_PROJECTS" = true ]; then
    while IFS= read -r d; do PROJECTS+=("$(basename "$d")"); done \
        < <(find "$REPO_ROOT/projects" -mindepth 1 -maxdepth 1 -type d ! -name '__pycache__' | sort)
fi
# Deduplicate (a name passed via both --with-project and --with-projects).
# A read loop rather than mapfile, which macOS's bash 3.2 lacks.
if [ ${#PROJECTS[@]} -gt 0 ]; then
    _dedup=()
    while IFS= read -r _p; do
        [ -n "$_p" ] && _dedup+=("$_p")
    done < <(printf '%s\n' "${PROJECTS[@]}" | sort -u)
    PROJECTS=("${_dedup[@]}")
fi

# Same two steps for plugins. Deliberately mirrored rather than factored into a
# helper: bash 3.2 has neither namerefs nor a safe way to pass a possibly-empty
# array under `set -u`, so a shared function would need more guard syntax than
# the duplication costs.
if [ "$WITH_ALL_PLUGINS" = true ]; then
    while IFS= read -r d; do PLUGINS+=("$(basename "$d")"); done \
        < <(find "$REPO_ROOT/plugins" -mindepth 1 -maxdepth 1 -type d ! -name '__pycache__' | sort)
fi
if [ ${#PLUGINS[@]} -gt 0 ]; then
    _dedup=()
    while IFS= read -r _p; do
        [ -n "$_p" ] && _dedup+=("$_p")
    done < <(printf '%s\n' "${PLUGINS[@]}" | sort -u)
    PLUGINS=("${_dedup[@]}")
fi

# The plugin trees the package carries: the ones activated, and under --dist
# every other one as well, inactive. A deployment's EPICURRENTS_PLUGINS then
# picks among them without a package built for its set.
CARRIED_PLUGINS=(${PLUGINS[@]+"${PLUGINS[@]}"})
if [ "$DIST" = true ]; then
    for p in ${PLUGINS[@]+"${PLUGINS[@]}"}; do
        [ -d "$REPO_ROOT/plugins/$p" ] || die "Plugin not found: plugins/$p"
    done
    # In a git checkout a directory under plugins/ with no tracked file is
    # somebody's work in progress or a private clone, and a sweep would put it
    # into a signed release unnoticed. It is carried only when named with
    # --with-plugin, which is the builder saying so. Outside a checkout there
    # is nothing to ask, and every directory is carried.
    CARRIED_PLUGINS=()
    _in_git=false
    git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1 && _in_git=true
    while IFS= read -r d; do
        p="$(basename "$d")"
        if [ "$_in_git" = true ] && [ -z "$(git -C "$REPO_ROOT" ls-files -- "plugins/$p")" ] \
            && ! contains "$p" ${PLUGINS[@]+"${PLUGINS[@]}"}; then
            warn "plugins/$p is not tracked by git and is left out; name it with --with-plugin $p to carry it."
            continue
        fi
        CARRIED_PLUGINS+=("$p")
    done < <(find "$REPO_ROOT/plugins" -mindepth 1 -maxdepth 1 -type d ! -name '__pycache__' 2>/dev/null | LC_ALL=C sort)
fi

# Converters: a name is a directory under recordings/converters/, where a
# developer clones one, and nothing else. Checked before anything is copied,
# since a name with a slash or a leading dot would reach outside that directory.
if [ ${#CONVERTERS[@]} -gt 0 ]; then
    _dedup=()
    while IFS= read -r _c; do
        [ -n "$_c" ] && _dedup+=("$_c")
    done < <(printf '%s\n' "${CONVERTERS[@]}" | sort -u)
    CONVERTERS=("${_dedup[@]}")
    for c in "${CONVERTERS[@]}"; do
        [[ "$c" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
            || die "--with-converter takes the name of a checkout under recordings/converters/, not '$c'."
        [ -d "$REPO_ROOT/recordings/converters/$c" ] \
            || die "Converter not found: recordings/converters/$c. Clone it there first; see recordings/README.md."
        [ -f "$REPO_ROOT/recordings/converters/$c/pyproject.toml" ] || [ -f "$REPO_ROOT/recordings/converters/$c/setup.py" ] \
            || die "recordings/converters/$c has no pyproject.toml or setup.py, so the image could not pip install it."
        # A package carries a checkout without its .git, so a build that reads
        # the version from the repository fails in the image, on the deployment,
        # long after this run could have said so.
        if grep -Eqs 'setuptools[_-]scm|hatch-vcs|versioningit|setuptools-git-versioning|poetry-dynamic-versioning|dunamai' \
            "$REPO_ROOT/recordings/converters/$c/pyproject.toml" "$REPO_ROOT/recordings/converters/$c/setup.py" \
            "$REPO_ROOT/recordings/converters/$c/setup.cfg"; then
            die "recordings/converters/$c takes its version from git, which a package does not carry, so the image could not build it. Give it a version its own files state."
        fi
    done
fi

# ── Mode validation ────────────────────────────────────────────────────────────
# --demo and --dist are human-package modes; both ship the prebuilt frontend/dist
# (not the source) and the dist must already be built on the host. --dist adds the
# compiled viewer-dist and supports activating a project; --demo is base-UI only.
[ "$DEMO" = false ] || [ "$DIST" = false ] \
    || die "--demo and --dist are mutually exclusive (--demo is base UI only; --dist bundles the viewer and a project)."

if [ "$DEMO" = true ] || [ "$DIST" = true ]; then
    [ "$WITH_FRONTEND" = false ] \
        || die "--demo / --dist ship the prebuilt frontend/dist, not the source; drop --with-frontend."
    [ -f "$REPO_ROOT/frontend/dist/index.html" ] \
        || die "frontend/dist is not built. Run 'npm run build' in frontend/ (or scripts/rebuild-frontend.sh) first."
    check_bundle_provenance
fi

# A deployment's upload check leaves the pins of the projects and plugins a package
# carries to this one: the package replaces the installed copies, so their pins speak
# for the release being replaced. A bundled pin that excludes this version would boot
# into a failing manage.py check after the deployment's snapshot, so it stops here.
if [ "$TARBALL" = true ]; then
    _pin_apps=()
    for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
        [ ! -f "$REPO_ROOT/projects/$p/apps.py" ] || _pin_apps+=("$REPO_ROOT/projects/$p/apps.py")
    done
    # Every carried plugin, enabled or not: one enabled later boots against its
    # pin with no package upload to check it.
    for p in ${CARRIED_PLUGINS[@]+"${CARRIED_PLUGINS[@]}"}; do
        [ ! -f "$REPO_ROOT/plugins/$p/apps.py" ] || _pin_apps+=("$REPO_ROOT/plugins/$p/apps.py")
    done
    if [ ${#_pin_apps[@]} -gt 0 ]; then
        "$PYTHON" "$RELEASE_SIGN" pin-check "${_pin_apps[@]}" \
            || die "A bundled project or plugin pins a platform range that excludes $("$PYTHON" "$RELEASE_SIGN" version); move its requires_platform after testing it against this version."
    fi
fi
# A bundled API that serves its schema in production fails manage.py check
# (epicurrents.E060), which a deployment first meets at migrate; refuse it here.
_api_dirs=()
for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
    [ ! -d "$REPO_ROOT/projects/$p" ] || _api_dirs+=("$REPO_ROOT/projects/$p")
done
for p in ${PLUGINS[@]+"${PLUGINS[@]}"}; do
    [ ! -d "$REPO_ROOT/plugins/$p" ] || _api_dirs+=("$REPO_ROOT/plugins/$p")
done
if [ ${#_api_dirs[@]} -gt 0 ]; then
    "$PYTHON" "$RELEASE_SIGN" docs-check "${_api_dirs[@]}" \
        || die "A bundled project or plugin builds a NinjaAPI that serves its docs in production; pass docs_url=settings.API_DOCS_URL and openapi_url=settings.API_OPENAPI_URL."
fi
if [ "$DEMO" = true ]; then
    [ ${#PROJECTS[@]} -eq 0 ] \
        || die "--demo builds the base platform with no project; use --dist --with-project NAME for a project distributable."
    [ ${#PLUGINS[@]} -eq 0 ] \
        || die "--demo builds the base platform with no plugins; use --dist --with-plugin NAME to include one."
    [ ${#CONVERTERS[@]} -eq 0 ] \
        || die "--demo builds the base platform with no converters; use --dist --with-converter NAME to include one."
fi
if [ "$DIST" = true ]; then
    # The builder edition copied into viewer-dist/ names its UMD bundle .umd.js; the
    # per-project base builds under viewer-dist/<project>/ name theirs .umd.cjs.
    [ -f "$REPO_ROOT/frontend/viewer-dist/epicurrents-lib.umd.js" ] \
        || die "frontend/viewer-dist has no builder edition. Install the pinned one with 'manage.py vendor_viewer', or build it from the viewer checkout with 'npm run build:edition' in frontend/."
fi

# ── What to copy ─────────────────────────────────────────────────────────────
# The Dockerfile builds from the whole backend tree (COPY . .), so every backend
# app in INSTALLED_APPS must be present for migrate to succeed.

ROOT_FILES=(
    Dockerfile
    .dockerignore
    entrypoint.sh
    docker-compose.yml
    docker-compose.prod.yml
    docker-compose.proxy.yml
    requirements.txt
    # The lock, not just the requirements it was resolved from: the Dockerfile
    # copies it and installs the production closure with --require-hashes, so a
    # package without it cannot build its own image. Nothing else reveals the
    # omission — the tree looks complete and the failure arrives as a missing
    # file inside a docker build on someone else's machine.
    requirements.lock
    requirements-test.txt
    requirements-dev.txt
    constraints.txt
    manage.py
    pytest.ini
    conftest.py
    ruff.toml
    .env.example
)

# Backend apps from INSTALLED_APPS (the django.contrib.* and pip apps need no
# source copy), plus the two service config directories that are mounted rather
# than built in: borgmatic/ for the borg service and caddy/ for the optional TLS
# proxy overlay. caddy/ is not optional to copy even though the overlay is —
# epicurrents/tests/test_proxy_asset_headers.py reads the Caddyfile, so a fixture
# without it fails the suite rather than skipping it.
#
# tailscale/ holds serve.json, which docker-compose.yml bind-mounts into the
# profile-gated tailscale service. A missing bind-mount source is not an error
# the runtime reports: Docker creates the path as an empty directory, so the
# container starts with a directory where its serve config should be and the
# tailnet node comes up serving nothing.
# Every platform app in INSTALLED_APPS must be here, or a package's image cannot
# boot: scripts/tests/test_make_bootstrap_fixture.py derives the expected set
# from the settings module and fails when this list falls behind it.
PLATFORM_DIRS=(
    user activity annotations compute epicurrents recordings
    media notifications library federation maintenance borgmatic caddy tailscale
)

# Caches, VCS metadata, build outputs, and developer residue never belong here.
COMMON_EXCLUDES=(
    --exclude '.git'
    --exclude '.gitmodules'
    --exclude '__pycache__'
    --exclude '*.py[cod]'
    --exclude '.pytest_cache'
    --exclude '.ruff_cache'
    --exclude '.DS_Store'
    --exclude '*.sqlite3'
    --exclude '.coverage'
    --exclude '.coverage.*'
)
# A site's secrets, at any depth, in every copy: a project or plugin is its own
# repository and may keep a .env or a key in its working tree, ignored by its
# .gitignore. copy_addon leaves out what git does not track, so this list is what
# holds for the other copies and for a secret somebody committed. Applied to a
# package these would replace the target deployment's own files. The template
# is the one env file that ships. update.sh refuses a package carrying any of
# these names and keeps the deployment's own; scripts/tests/test_update_secrets.py
# keeps the two lists equal, and .dockerignore keeps the same names out of an image.
SECRET_EXCLUDES=(
    --include '.env.example'
    --exclude '.env'
    --exclude '.env.*'
    --exclude '*.pem'
    --exclude '*.key'
    --exclude '*.p12'
    --exclude '*.pfx'
    --exclude 'id_rsa'
    --exclude 'id_ecdsa'
    --exclude 'id_ed25519'
    --exclude 'shipper-password'
    --exclude 'anchor-signing-key'
    --exclude 'smtp-password'
    --exclude 'watchdog-url'
)
COMMON_EXCLUDES+=("${SECRET_EXCLUDES[@]}")
# Heavy subtrees that never belong in an add-on (project or plugin) copy: JS
# dependency trees, and the ohif-viewer submodule — a large DICOM viewer checkout
# that is gated behind its own build and unrelated to backend migrations. It
# currently lives in plugins/dicom, having moved there from projects/dicom; the
# exclude is applied to both trees so it keeps holding wherever the submodule
# ends up, and costs nothing where there is no such directory.
ADDON_EXCLUDES=(
    --exclude 'node_modules'
    --exclude 'ohif-viewer'
)
# Frontend/JS build artifacts and dependency trees — rebuilt by frontend-build.
# .env is excluded for a different reason than the rest: it is the builder's own,
# naming their active project, their backend URL and the hostnames their dev
# server answers to, and the runner's sync_frontend_project writes the package's
# own copy from .env.example at bootstrap. Shipping it would hand the recipient a
# VITE_PROJECT for a project the package does not carry.
FRONTEND_EXCLUDES=(
    --exclude '.env'
    --exclude 'node_modules'
    --exclude 'node_external'
    --exclude 'dist'
    --exclude 'viewer-dist'
    --exclude '.vite'
    --exclude '*.tsbuildinfo'
)

# Copy an add-on's directory, $1 (projects/NAME, plugins/NAME or a converter's
# checkout), to $2 in the package. Further arguments are passed to rsync.
#
# A working tree holds what its owner keeps beside the code: an env file under a
# name of their own, a credentials file, a database dump, a recording. No list of
# names covers those, so only what git tracks ships, with SECRET_EXCLUDES as the
# second check. The directories the platform itself tracks under plugins/ keep the
# plain copy, because the built OHIF viewer there is untracked and has to ship, and
# so does a converter unpacked from an archive, which git knows nothing about.
copy_addon() {
    local rel="$1" to="$DEST/$2" src="$REPO_ROOT/$1" lists left sub
    shift 2
    if [ "$WITH_UNTRACKED" = true ] || { [[ "$rel" != projects/* ]] && [ ! -e "$src/.git" ]; }; then
        rsync -a "${COMMON_EXCLUDES[@]}" "${ADDON_EXCLUDES[@]}" "$@" "$src/" "$to/"
        return 0
    fi
    lists="$(mktemp -d)"
    if ! tracked_in "$src" "" "$lists"; then
        rm -rf "$lists"
        die "git cannot list the files of $rel, so the package cannot tell the code from what lies beside it. Make $rel a git repository, or pass --with-untracked after looking at what it holds."
    fi
    if [ ! -s "$lists/files" ]; then
        rm -rf "$lists"
        die "git tracks no file in $rel. Add and commit its code there first, or pass --with-untracked after looking at what it holds."
    fi
    mkdir -p "$to"
    rsync -a "${COMMON_EXCLUDES[@]}" "${ADDON_EXCLUDES[@]}" "$@" --from0 --files-from="$lists/files" "$src/" "$to/"
    left="$(untracked_in "$src" "")"
    while IFS= read -r -d '' sub; do
        left="$left"$'\n'"$(untracked_in "$src/$sub" "$sub/")"
    done < "$lists/nested"
    while IFS= read -r -d '' sub; do
        warn "Nothing of $rel/$sub ships: $rel tracks it as a git repository of its own, and it is not checked out here. Check it out if the package needs it (git submodule update --init, for a submodule)."
    done < "$lists/absent"
    rm -rf "$lists"
    left="$(printf '%s\n' "$left" | sed '/^$/d')"
    if [ -n "$left" ]; then
        warn "Left out of $rel, because git does not track it (git add what the package needs, or pass --with-untracked):"
        printf '%s\n' "$left" | sed 's/^/    /' >&2
    fi
}

# Append the tracked files of the repository $1 to the file "files" in the
# directory $3, each behind the prefix $2 and ended by a NUL. A repository inside
# it, which git lists as one entry of mode 160000, contributes its own tracked
# files, whether or not a .gitmodules names it: rsync would make an empty
# directory of the bare entry. The nested repositories go to "nested", those not checked out to "absent".
tracked_in() {
    local dir="$1" prefix="$2" out="$3" entry f stage
    touch "$out/files" "$out/nested" "$out/absent"
    stage="$(mktemp "$out/stage.XXXXXX")"
    git -C "$dir" ls-files -z --stage > "$stage" || return 1
    while IFS= read -r -d '' entry; do
        f="${entry#*$'\t'}"
        if [[ "$entry" == 160000\ * ]]; then
            # Without a .git of its own, git would answer for the repository around it.
            if [ -e "$dir/$f/.git" ]; then
                printf '%s\0' "$prefix$f" >> "$out/nested"
                tracked_in "$dir/$f" "$prefix$f/" "$out" || return 1
            else
                printf '%s\0' "$prefix$f" >> "$out/absent"
            fi
        # A tracked file deleted in the working tree is still listed, and rsync
        # would fail on it.
        elif [ -e "$dir/$f" ] || [ -L "$dir/$f" ]; then
            printf '%s\0' "$prefix$f" >> "$out/files"
        fi
    done < "$stage"
}

# The untracked files of the repository $1, each behind the prefix $2, without the
# caches nobody would look for in a package.
untracked_in() {
    git -C "$1" -c core.quotePath=false ls-files --others --directory --no-empty-directory \
        | grep -vE '(^|/)(__pycache__|node_modules|\.pytest_cache|\.ruff_cache|\.DS_Store)(/|$)' \
        | while IFS= read -r f; do printf '%s%s\n' "$2" "$f"; done || true
}

# ── Copy ─────────────────────────────────────────────────────────────────────

info "Copying Docker config + root files"
for f in "${ROOT_FILES[@]}"; do
    [ -e "$REPO_ROOT/$f" ] || die "Expected file missing from repo: $f"
    cp -p "$REPO_ROOT/$f" "$DEST/$f"
done
ok "${#ROOT_FILES[@]} root files"

# ── Docker network name ──────────────────────────────────────────────────────
# The compose file names its network instead of letting compose scope it to the
# project, so that an externally-managed container can join a predictable one.
# The cost is that the name is host-wide: two stacks sharing it also share the
# alias `db`, and a package then reaches whichever database answers first, which
# on a developer machine can be the live one. Nothing fails loudly, because the
# passwords differ per deployment; where they match, migrations apply to the
# wrong database and report success.
#
# So the default is derived from the destination rather than inherited. A package
# is isolated because it was built that way, not because whoever ran it
# remembered to ask. --network-name overrides it for the case where joining an
# existing network is the point.
if [ -n "$NETWORK_NAME" ]; then
    case "$NETWORK_NAME" in
        [A-Za-z0-9]*) ;;
        *) die "--network-name must start with a letter or digit (got '$NETWORK_NAME')." ;;
    esac
    case "$NETWORK_NAME" in
        *[!A-Za-z0-9_.-]*) die "--network-name may contain only letters, digits and _ . - (got '$NETWORK_NAME')." ;;
    esac
else
    # printf rather than echo: the newline basename appends is outside tr's
    # keep-set and would otherwise become part of the name.
    NETWORK_NAME="$(printf '%s' "$(basename "$DEST")" | tr -c 'A-Za-z0-9_.-' '-' | sed 's/^[^A-Za-z0-9]*//')"
    # Falling back to the shared default here would hand the package exactly the
    # network this derivation exists to keep it off, and silently. A destination
    # that sanitises away leaves nothing safe to guess, so ask instead.
    [ -n "$NETWORK_NAME" ] \
        || die "Cannot derive a Docker network name from '$(basename "$DEST")'; pass --network-name NAME."
fi
info "Setting the Docker network name"
grep -q '^EPICURRENTS_NETWORK_NAME=' "$DEST/.env.example" \
    || die "EPICURRENTS_NETWORK_NAME is missing from .env.example; the package would silently join the default network."
# No sed -i: BSD and GNU disagree about its argument, and rewriting in place
# keeps the key beside the comment that documents it.
sed "s|^EPICURRENTS_NETWORK_NAME=.*|EPICURRENTS_NETWORK_NAME=${NETWORK_NAME}|" \
    "$DEST/.env.example" > "$DEST/.env.example.tmp" \
    && mv "$DEST/.env.example.tmp" "$DEST/.env.example"
ok "Docker network: $NETWORK_NAME"

# ── Deployment domain ────────────────────────────────────────────────────────
# One domain, four keys, and a recipient who has no way of knowing that. Naming
# it here rather than in a README step means the package either arrives
# consistent or does not arrive at all.
#
# ALLOWED_HOSTS is appended to, never replaced: the web container health-checks
# itself over loopback, so a list without 127.0.0.1 makes every probe a 400 and
# the container reports unhealthy while serving traffic normally.

# Rewrite one key in the package's .env.example, whether it ships commented out
# (the proxy pair) or with a value. No sed -i, since BSD and GNU disagree about
# its argument, and the substitution is in place so each key keeps the comment
# block that documents it.
set_env_key() {
    local key="$1" value="$2" file="$DEST/.env.example"
    grep -qE "^#* *${key}=" "$file" \
        || die "${key} is missing from .env.example; the package would ship without it."
    sed "s|^#* *${key}=.*|${key}=${value}|" "$file" > "$file.tmp" && mv "$file.tmp" "$file"
}

if [ -n "$PROXY_DOMAIN_ARG" ] || [ -n "$ACME_EMAIL_ARG" ]; then
    [ "$DEMO" = true ] || [ "$DIST" = true ] \
        || die "--proxy-domain / --acme-email apply to --demo or --dist; the default fixture ships no start.sh to act on them."
    [ -n "$PROXY_DOMAIN_ARG" ] || die "--acme-email needs --proxy-domain."
    [ -n "$ACME_EMAIL_ARG" ] \
        || die "--proxy-domain needs --acme-email; the stack refuses to start without a certificate contact."
    case "$PROXY_DOMAIN_ARG" in
        *://*|*/*|*" "*)
            die "--proxy-domain takes a bare hostname, not a URL (got '$PROXY_DOMAIN_ARG')." ;;
    esac
    case "$ACME_EMAIL_ARG" in
        *@*.*) ;;
        *) die "--acme-email does not look like an address (got '$ACME_EMAIL_ARG')." ;;
    esac

    info "Preconfiguring the deployment domain"
    set_env_key PROXY_DOMAIN "$PROXY_DOMAIN_ARG"
    set_env_key PROXY_ACME_EMAIL "$ACME_EMAIL_ARG"
    set_env_key FRONTEND_URL "https://$PROXY_DOMAIN_ARG"

    HOSTS="$(grep -E '^ALLOWED_HOSTS=' "$DEST/.env.example" | head -1 | cut -d= -f2-)"
    case ",$HOSTS," in
        *",$PROXY_DOMAIN_ARG,"*) ok "ALLOWED_HOSTS already lists $PROXY_DOMAIN_ARG" ;;
        *) set_env_key ALLOWED_HOSTS "${HOSTS},${PROXY_DOMAIN_ARG}" ;;
    esac
    ok "Domain: $PROXY_DOMAIN_ARG (ACME contact $ACME_EMAIL_ARG)"
fi

if [ "$FEDERATION" = true ]; then
    [ -n "$PROXY_DOMAIN_ARG" ] || die "--federation needs --proxy-domain; the instance URL is built from it."
    set_env_key FEDERATION_INSTANCE_URL "https://$PROXY_DOMAIN_ARG"
    ok "Federation instance URL: https://$PROXY_DOMAIN_ARG"
fi

# ── Settings the release introduces ──────────────────────────────────────────
# The platform's scripts/env-additions and each bundled project's and plugin's
# env-additions, merged into one file at the package root. update.sh appends the
# entries a deployment's .env lacks when it applies the package; a fresh install
# takes the same values from .env.example, written in here.
ENV_ADDITION_SOURCES=()
[ ! -f "$REPO_ROOT/scripts/env-additions" ] || ENV_ADDITION_SOURCES+=("$REPO_ROOT/scripts/env-additions")
for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
    [ ! -f "$REPO_ROOT/projects/$p/env-additions" ] || ENV_ADDITION_SOURCES+=("$REPO_ROOT/projects/$p/env-additions")
done
for p in ${CARRIED_PLUGINS[@]+"${CARRIED_PLUGINS[@]}"}; do
    [ ! -f "$REPO_ROOT/plugins/$p/env-additions" ] || ENV_ADDITION_SOURCES+=("$REPO_ROOT/plugins/$p/env-additions")
done
if [ ${#ENV_ADDITION_SOURCES[@]} -gt 0 ]; then
    info "Writing the settings this release introduces"
    [ -n "$PYTHON" ] || die "python3 is required to validate env-additions."
    ENV_ADDITIONS_KV="$("$PYTHON" "$SCRIPT_DIR/lib/release_sign.py" env-additions \
        --out "$DEST/env-additions" "${ENV_ADDITION_SOURCES[@]}")" \
        || die "An env-additions file is invalid; see the messages above."
    while IFS= read -r _kv; do
        [ -n "$_kv" ] || continue
        if grep -qE "^#* *${_kv%%=*}=" "$DEST/.env.example"; then
            set_env_key "${_kv%%=*}" "${_kv#*=}"
        else
            printf '\n%s\n' "$_kv" >> "$DEST/.env.example"
        fi
        ok "$_kv"
    done <<< "$ENV_ADDITIONS_KV"
fi

info "Copying backend app trees"
for d in "${PLATFORM_DIRS[@]}"; do
    [ -d "$REPO_ROOT/$d" ] || die "Expected directory missing from repo: $d/"
    # The converter checkouts cloned under recordings/converters/ stay behind:
    # only the ones named with --with-converter ship, and those to
    # bundled-converters/ below. The platform's own converter modules are files
    # and still go.
    _app_excludes=()
    [ "$d" != recordings ] || _app_excludes=(--exclude '/converters/*/')
    rsync -a "${COMMON_EXCLUDES[@]}" ${_app_excludes[@]+"${_app_excludes[@]}"} "$REPO_ROOT/$d/" "$DEST/$d/"
    ok "$d/"
done

if [ "$WITH_FRONTEND" = true ]; then
    info "Copying frontend source (excluding node_modules / dist / caches)"
    [ -d "$REPO_ROOT/frontend" ] || die "frontend/ not found in repo."
    rsync -a "${COMMON_EXCLUDES[@]}" "${FRONTEND_EXCLUDES[@]}" \
        "$REPO_ROOT/frontend/" "$DEST/frontend/"
    ok "frontend/ ($(du -sh "$DEST/frontend" | cut -f1))"
fi

if [ "$DEMO" = true ] || [ "$DIST" = true ]; then
    info "Copying compiled frontend (frontend/dist)"
    # Without --with-frontend nothing has created frontend/ yet, and rsync
    # does not create intermediate destination components (openrsync does,
    # which masks this on stock macOS).
    mkdir -p "$DEST/frontend"
    rsync -a "${COMMON_EXCLUDES[@]}" "$REPO_ROOT/frontend/dist/" "$DEST/frontend/dist/"
    ok "frontend/dist ($(du -sh "$DEST/frontend/dist" | cut -f1))"
    # The viewer pin travels with the bundles. update.sh runs `vendor_viewer`
    # on every update and rollback, and the command refuses a tree with no pin
    # file; without it every packaged deployment reported a failed vendoring
    # step on its first update. An empty pin is the statement that the shipped
    # edition is the one to keep.
    if [ -f "$REPO_ROOT/frontend/viewer-pin.json" ]; then
        cp "$REPO_ROOT/frontend/viewer-pin.json" "$DEST/frontend/viewer-pin.json"
        ok "frontend/viewer-pin.json"
    else
        die "frontend/viewer-pin.json is missing; update.sh's viewer check needs it in the package."
    fi
fi
if [ "$DIST" = true ]; then
    info "Copying compiled viewer (frontend/viewer-dist)"
    # The per-project viewer overlays build into viewer-dist/<project>/, and a
    # checkout that has built for several holds several. A base distribution must
    # not ship a directory named after a project it has never heard of — the same
    # leak the bundle check above refuses in the SPA — so the segments belonging
    # to projects this package does not carry are left behind.
    #
    # Named individually rather than excluding every top-level directory but the
    # allowed ones. The rest of this tree belongs to `manage.py vendor_viewer`,
    # which unpacks a pinned edition into whatever layout the release declares,
    # and a blanket exclude would silently drop a future artifact that arrives in
    # a subdirectory. Dropping a project segment is visible (the public viewer
    # 404s on one page); dropping the edition is not.
    VIEWER_SEGMENTS=()
    while IFS= read -r _seg; do
        _seg="$(basename "$_seg")"
        contains "$_seg" ${PROJECTS[@]+"${PROJECTS[@]}"} \
            || VIEWER_SEGMENTS+=(--exclude "/$_seg/")
    done < <(find "$REPO_ROOT/projects" -mindepth 1 -maxdepth 1 -type d ! -name '__pycache__')
    rsync -a "${COMMON_EXCLUDES[@]}" ${VIEWER_SEGMENTS[@]+"${VIEWER_SEGMENTS[@]}"} \
        "$REPO_ROOT/frontend/viewer-dist/" "$DEST/frontend/viewer-dist/"
    ok "frontend/viewer-dist ($(du -sh "$DEST/frontend/viewer-dist" | cut -f1))"
    # The public viewer serves /viewer/<segment>/, so a missing segment is a 404
    # on that page and nothing anywhere else — worth saying while the build host
    # is still at hand. `npm run build:viewer` writes the segment for whatever
    # VITE_PROJECT names, so this is the same "built for something else" as above.
    for seg in base ${PROJECTS[@]+"${PROJECTS[@]}"}; do
        [ -d "$DEST/frontend/viewer-dist/$seg" ] \
            || ok "no viewer-dist/$seg/ — the public viewer has no bundle for that segment"
    done
fi

ACTIVE_PROJECT=""
if [ ${#PROJECTS[@]} -gt 0 ]; then
    info "Copying projects"
    # rsync does not create intermediate destination components; see the
    # frontend/dist copy above.
    mkdir -p "$DEST/projects"
    for p in "${PROJECTS[@]}"; do
        [ -d "$REPO_ROOT/projects/$p" ] || die "Project not found: projects/$p"
        copy_addon "projects/$p" "projects/$p"
        ok "projects/$p/"
    done
    if [ ${#PROJECTS[@]} -eq 1 ]; then
        ACTIVE_PROJECT="${PROJECTS[0]}"
        ok "Active project: $ACTIVE_PROJECT"
    else
        ok "${#PROJECTS[@]} projects copied; none auto-activated (set EPICURRENTS_PROJECT yourself)"
    fi
fi

# projects/ is a Python package, and its marker ships even when no project does.
# The bundled Dockerfile copies the tree unconditionally, in a stage that resolves
# an absent project lock at build time — which is how "no project" stays a
# supported configuration. A COPY whose source is missing from the build context
# fails before any of that runs, so a package built without a project could not
# build its own image. Only the marker is needed: rsync and git alike drop an
# empty directory, and it is also what an active project imports as
# projects.<name>.
info "Copying the projects package marker"
mkdir -p "$DEST/projects"
[ -f "$REPO_ROOT/projects/__init__.py" ] \
    || die "projects/__init__.py is missing from the repository; the package cannot build without it."
cp -p "$REPO_ROOT/projects/__init__.py" "$DEST/projects/__init__.py"
ok "projects/__init__.py"

# ACTIVE_PLUGINS is the comma-separated EPICURRENTS_PLUGINS value the generated
# runner writes into .env: the plugins named with --with-plugin. The others a
# --dist package carries stay inactive until a deployment enables them.
ACTIVE_PLUGINS=""
if [ ${#PLUGINS[@]} -gt 0 ]; then
    ACTIVE_PLUGINS="$(printf '%s,' "${PLUGINS[@]}")"
    ACTIVE_PLUGINS="${ACTIVE_PLUGINS%,}"
fi
CARRIED_PLUGIN_LIST=""
if [ ${#CARRIED_PLUGINS[@]} -gt 0 ]; then
    CARRIED_PLUGIN_LIST="$(printf '%s,' "${CARRIED_PLUGINS[@]}")"
    CARRIED_PLUGIN_LIST="${CARRIED_PLUGIN_LIST%,}"
    info "Copying plugins"
    mkdir -p "$DEST/plugins"
    for p in "${CARRIED_PLUGINS[@]}"; do
        [ -d "$REPO_ROOT/plugins/$p" ] || die "Plugin not found: plugins/$p"
        copy_addon "plugins/$p" "plugins/$p"
        ok "plugins/$p/"
    done
    # Mirror of the projects marker above: each plugin imports as plugins.<name>.
    [ -f "$REPO_ROOT/plugins/__init__.py" ] && cp -p "$REPO_ROOT/plugins/__init__.py" "$DEST/plugins/__init__.py"
    ok "Active plugins: ${ACTIVE_PLUGINS:-<none>}"
fi

# The converters the image installs. The marker ships in every package, as the
# projects one does, because the Dockerfile copies the directory; each named
# checkout goes beside it without what a local build or install leaves in one.
# The licence is printed because shipping a converter distributes it, and the
# builder is the one who can still decide otherwise.
info "Copying the bundled converters"
mkdir -p "$DEST/bundled-converters"
[ -f "$REPO_ROOT/bundled-converters/README.md" ] \
    || die "bundled-converters/README.md is missing from the repository; the package cannot build without it."
cp -p "$REPO_ROOT/bundled-converters/README.md" "$DEST/bundled-converters/README.md"
ok "bundled-converters/README.md"
ACTIVE_CONVERTERS=""
CONVERTER_SOURCES=""
for c in ${CONVERTERS[@]+"${CONVERTERS[@]}"}; do
    copy_addon "recordings/converters/$c" "bundled-converters/$c" \
        --exclude '/build/' --exclude '/dist/' --exclude '*.egg-info' --exclude '.venv' --exclude '.tox'
    _licence="$(sed -n 's/^license[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
        "$REPO_ROOT/recordings/converters/$c/pyproject.toml" 2>/dev/null || true)"
    ok "bundled-converters/$c/ (licence: ${_licence:-not read from pyproject.toml; check its LICENSE})"
    ACTIVE_CONVERTERS="${ACTIVE_CONVERTERS}${ACTIVE_CONVERTERS:+,}$c"
    # Which revision this was, for the manifest: the package is the only record
    # of what a deployment runs, and a source request for a copyleft converter
    # is answered from it. A checkout that is no repository of its own has none
    # to name, and one with uncommitted changes is not the commit it names.
    _source=unversioned
    _top="$(git -C "$REPO_ROOT/recordings/converters/$c" rev-parse --show-toplevel 2>/dev/null || true)"
    if [ -n "$_top" ] && [ "$(cd "$_top" && pwd -P)" = "$(cd "$REPO_ROOT/recordings/converters/$c" && pwd -P)" ]; then
        _source="$(git -C "$_top" rev-parse --verify -q HEAD 2>/dev/null || echo unversioned)"
        if [ "$_source" != unversioned ] && [ -n "$(git -C "$_top" status --porcelain 2>/dev/null)" ]; then
            _source="$_source+modified"
            echo "    WARNING: recordings/converters/$c has uncommitted changes; the manifest records its commit as modified." >&2
        fi
    else
        echo "    WARNING: recordings/converters/$c is not a git checkout of its own; the manifest records no revision for it." >&2
    fi
    CONVERTER_SOURCES="${CONVERTER_SOURCES}${CONVERTER_SOURCES:+,}$c=$_source"
done

# State what the package runs rather than inheriting it. .env.example is copied
# out of the checkout, where editing it is ordinary, and the generated runner
# writes these two keys only when there is something to activate — so a base
# package would otherwise ship whatever the builder's tree happened to say and
# activate a project it does not even carry, which fails at boot with an import
# error rather than a sentence anybody can act on.
info "Recording the package's project and plugins"
set_env_key EPICURRENTS_PROJECT "$ACTIVE_PROJECT"
set_env_key EPICURRENTS_PLUGINS "$ACTIVE_PLUGINS"
ok "EPICURRENTS_PROJECT=${ACTIVE_PROJECT:-<blank>}, EPICURRENTS_PLUGINS=${ACTIVE_PLUGINS:-<blank>}"

# ── Generated runner + docs ───────────────────────────────────────────────────
# --demo / --dist ship a human start.sh + README.md (bring up and stay up). The
# default CI-fixture mode ships bootstrap-smoke.sh + FIXTURE_README (build →
# init_env → up → health → tear down).

if [ "$DEMO" = true ] || [ "$DIST" = true ]; then
    info "Writing start.sh"
    {
        echo '#!/usr/bin/env bash'
        echo "# Generated by make-bootstrap-fixture.sh — do not edit by hand."
        echo "ACTIVE_PROJECT=\"${ACTIVE_PROJECT}\""
        echo "ACTIVE_PLUGINS=\"${ACTIVE_PLUGINS}\""
        # --dist bundles the signal viewer, which is what makes the vendored browser
        # assets worth fetching; a --demo package has no viewer to serve them to.
        echo "VIEWER_BUNDLED=${DIST}"
        cat <<'START'

# start.sh — bring up Epicurrents and leave it running. ./start.sh --help for
# the tailnet flags.
set -euo pipefail
cd "$(dirname "$0")"

usage() {
    cat <<'USAGE'
start.sh — bring up Epicurrents and leave it running.

Usage:
  ./start.sh [--tailscale-authkey <tskey-...>] [--tailscale-hostname <name>]
             [--tailscale-mode join|serve]

Run with no arguments to start (or restart) the deployment. The tailnet flags
apply once, after the stack is up; the key is never written to disk and may be
passed in the TS_AUTHKEY environment variable instead.

  join   (default) Install Tailscale on the host. The host gets a tailnet
         address and containers get a route out — what the evidence-host log
         shipper needs.
  serve  Run a userspace Tailscale container that publishes the web UI at
         https://<name>.<tailnet>.ts.net. Inbound only; the host is untouched.
USAGE
}

TS_AUTHKEY_ARG=""
TS_HOSTNAME_ARG=""
TS_MODE="join"
# `shift 2` on a flag given as the last argument shifts past the end, which fails
# under set -e and exits with no message at all — so the count is checked first
# and the complaint names the flag.
need_value() {
    if [ "$2" -lt 2 ]; then
        echo "$1 needs a value." >&2
        exit 1
    fi
}
while [ $# -gt 0 ]; do
    case "$1" in
        --tailscale-authkey)    need_value "$1" $#; TS_AUTHKEY_ARG="$2"; shift 2 ;;
        --tailscale-authkey=*)  TS_AUTHKEY_ARG="${1#*=}"; shift ;;
        --tailscale-hostname)   need_value "$1" $#; TS_HOSTNAME_ARG="$2"; shift 2 ;;
        --tailscale-hostname=*) TS_HOSTNAME_ARG="${1#*=}"; shift ;;
        --tailscale-mode)       need_value "$1" $#; TS_MODE="$2"; shift 2 ;;
        --tailscale-mode=*)     TS_MODE="${1#*=}"; shift ;;
        -h|--help)              usage; exit 0 ;;
        *) echo "Unknown argument: $1 (try --help)" >&2; exit 1 ;;
    esac
done
# The key may also arrive in the environment, which keeps it out of argv and the
# shell history: TS_AUTHKEY=tskey-... ./start.sh
TS_AUTHKEY_ARG="${TS_AUTHKEY_ARG:-${TS_AUTHKEY:-}}"
case "$TS_MODE" in
    join|serve) ;;
    *) echo "--tailscale-mode must be 'join' or 'serve' (got '$TS_MODE')." >&2; exit 1 ;;
esac
TS_SCRIPT="./tailscale-${TS_MODE}.sh"
# Checked before the build rather than after the stack is up: a run that is going
# to fail on a missing script should fail in the first second, not ten minutes in
# with a deployment already running and the operator's auth key half-spent.
if [ -n "$TS_AUTHKEY_ARG" ] && [ ! -f "$TS_SCRIPT" ]; then
    echo "$TS_SCRIPT is not in this package — the tailnet scripts ship with a" >&2
    echo "distribution, not a demo. Install Tailscale on the host yourself, or" >&2
    echo "use a distribution package." >&2
    exit 1
fi

# ── Preflight ────────────────────────────────────────────────────────────────
# Each of these is a condition that otherwise surfaces minutes later as a message
# about something else — a BuildKit checksum error naming a ref, a permission
# denied inside a migration — with a half-built deployment already on the disk.
# The order is dependency order: no daemon check can run before a runtime exists.
#
# Two runtimes are supported, both driven by docker-compose v2. Podman is not a
# lesser path here: the compose files were deliberately moved off `volume.subpath:`
# to per-domain named volumes because Podman's Docker-API socket drops that option,
# and the resulting layout was verified end to end on Podman. What separates the two
# is how compose is invoked, not what the stack can do.

CONTAINER_RUNTIME=""
if command -v docker >/dev/null 2>&1 && ! docker --version 2>&1 | grep -qi podman; then
    CONTAINER_RUNTIME=docker
elif command -v podman >/dev/null 2>&1; then
    CONTAINER_RUNTIME=podman
fi
# podman-docker installs a `docker` that answers every command below by execing
# podman, so the name in the version string is what tells the two apart — not
# whether the command exists. Checking that first keeps a host with both from
# being driven as Docker through a shim. The same decision scripts/lib/compose.sh
# makes for the checkout's scripts, restated because a package carries no such
# file; the platform's scripts/tests/test_compose_lib.py holds the two together.

if [ -z "$CONTAINER_RUNTIME" ]; then
    echo "No container runtime found. This package needs either Docker Engine or" >&2
    echo "Podman, each with Compose v2, and nothing else — no Python, Node or" >&2
    echo "database." >&2
    if [ -f ./prepare-host.sh ]; then
        echo "On a fresh Debian/Ubuntu server, run the host preparation first:" >&2
        echo "    sudo ./prepare-host.sh" >&2
        echo "It installs Docker and creates the account this deployment runs as." >&2
        echo "On RHEL and its rebuilds, follow INSTALL-RHEL.md instead." >&2
    else
        echo "Install Docker Engine: https://docs.docker.com/engine/install/" >&2
    fi
    exit 1
fi

if [ "$CONTAINER_RUNTIME" = docker ]; then
    # Compose v1 is a separate `docker-compose` binary and cannot read this
    # package's compose files, so its presence is not a substitute for the plugin.
    if ! docker compose version >/dev/null 2>&1; then
        echo "docker is installed but 'docker compose' is not. Compose v2 ships as the" >&2
        echo "docker-compose-plugin package; the standalone docker-compose v1 binary" >&2
        echo "cannot read these compose files." >&2
        exit 1
    fi

    RUNTIME_VERSION="$(docker version --format '{{.Server.Version}}' 2>/dev/null || true)"
    if [ -z "$RUNTIME_VERSION" ]; then
        echo "The Docker daemon is not reachable. Check that it is running, and that" >&2
        echo "this user is in the docker group — group membership applies only to a" >&2
        echo "new login session, so it needs a fresh login after usermod." >&2
        exit 1
    fi
    # The same floor bootstrap.sh enforces.
    RUNTIME_FLOOR=25
    RUNTIME_LABEL="Docker Engine"
else
    # Rootful, deliberately. Every service runs as the deployment account's uid
    # against a bind mount of this directory, and only a rootful runtime maps a
    # container uid to the same host uid. Rootless Podman remaps it into the
    # invoking user's subuid range, where the tree this account owns is one the
    # containers cannot write — the same failure as unpacking as root, arriving
    # from the opposite direction. So compose runs under sudo even though the
    # script itself must not.
    if ! command -v sudo >/dev/null 2>&1; then
        echo "Podman needs sudo here: the stack runs rootful, because only a rootful" >&2
        echo "runtime maps the containers' uid to this directory's owner." >&2
        exit 1
    fi

    # `podman compose` is a shim that delegates to whichever compose provider it
    # finds. podman-compose (the Python one) silently ignores parts of the spec
    # these files rely on, so the provider has to be docker-compose v2 — the same
    # requirement scripts/bootstrap-podman.sh enforces.
    # Read to EOF rather than piping into `head` — under `set -o pipefail` an early
    # close kills the producer and takes the whole substitution with it. Pick the
    # version line rather than the first: podman prints a banner naming the external
    # provider ahead of it, and that banner carries the provider's path, so matching
    # line one answers correctly for the wrong reason and stops doing so the moment
    # the banner is reworded.
    PODMAN_PROVIDER="$(sudo -E podman compose version 2>&1 | awk '/ompose version/ && !v { v = $0 } END { print v }' || true)"
    case "$PODMAN_PROVIDER" in
        *[Dd]ocker\ [Cc]ompose*|*docker-compose*) : ;;
        *)
            echo "podman compose is not backed by docker-compose v2." >&2
            echo "Got: ${PODMAN_PROVIDER:-nothing}" >&2
            echo "Install Docker Inc.'s docker-compose binary and remove podman-compose;" >&2
            echo "INSTALL-RHEL.md has the commands." >&2
            exit 1
            ;;
    esac

    # `podman --version`, not `podman version --format '{{.Server.Version}}'`. Podman
    # has no daemon, so there is often no Server section to template against: the
    # format either errors or yields an empty string, and an empty string here reads
    # as "not installed" for a runtime that is working fine.
    RUNTIME_VERSION="$(podman --version 2>/dev/null | awk '{print $NF}' || true)"
    if [ -z "$RUNTIME_VERSION" ]; then
        echo "Podman is installed but not answering. Check that the rootful socket is" >&2
        echo "enabled: sudo systemctl enable --now podman.socket" >&2
        exit 1
    fi
    # Container DNS. Every service reaches the database as the name `db`, and
    # netavark answers that through aardvark-dns — which Ubuntu packages as a
    # *recommendation* of netavark rather than a dependency, so a host installed
    # with --no-install-recommends runs a Podman that resolves no service name at
    # all. The RHEL family pulls it in as a hard dependency, which is why nothing
    # here had to check until a distribution met Ubuntu.
    #
    # Worth a preflight because every symptom points away from DNS: migrate waits
    # on a name that never resolves and sits at Up with empty logs, compose
    # reports the services behind it as Waiting, and db and redis report healthy
    # throughout, their probes running inside their own containers. The stack
    # reads as slow rather than broken, for as long as anyone is willing to wait.
    #
    # Only a positive answer is acted on: podman names the resolver it found, and
    # an empty value is that name being absent. An older podman without the field
    # fails the template instead, which leaves the question unanswered and is
    # allowed through — this checks for one packaging gap rather than gating the
    # network stack.
    if PODMAN_DNS_PATH="$(sudo -E podman info --format '{{.Host.NetworkBackendInfo.DNS.Path}}' 2>/dev/null)"; then
        if [ -z "$PODMAN_DNS_PATH" ]; then
            echo "Podman has no container DNS resolver installed (aardvark-dns)." >&2
            echo "Containers cannot reach each other by name, so the database is" >&2
            echo "unreachable as 'db' and the stack stalls without reporting an error." >&2
            echo >&2
            echo "Install it:" >&2
            echo "  sudo apt-get install -y aardvark-dns    (Debian/Ubuntu)" >&2
            echo "  sudo dnf install -y aardvark-dns        (RHEL family)" >&2
            echo >&2
            echo "Then run this script again. If a previous attempt already created" >&2
            echo "the stack, bring it down first: a network keeps the DNS setting it" >&2
            echo "was created with, so installing the package leaves it unchanged." >&2
            exit 1
        fi
    fi

    # Podman 4 is where its Docker-API compose compatibility became usable; the
    # combination this was verified against is newer (Podman 5.8.2 with
    # docker-compose 5.1.4 on RHEL 9), and anything in between is expected to work.
    RUNTIME_FLOOR=4
    RUNTIME_LABEL="Podman"
fi

case "${RUNTIME_VERSION%%.*}" in
    ""|*[!0-9]*)
        echo "Warning: cannot parse the ${RUNTIME_LABEL} version (${RUNTIME_VERSION}); continuing." >&2
        ;;
    *)
        if [ "${RUNTIME_VERSION%%.*}" -lt "$RUNTIME_FLOOR" ]; then
            echo "${RUNTIME_LABEL} ${RUNTIME_FLOOR}+ is required (found ${RUNTIME_VERSION})." >&2
            exit 1
        fi
        ;;
esac

# The image build copies projects/ whether or not a project is active — the stage
# that reads a project's requirements resolves an absent lock at build time, which
# is what keeps "no project" a supported configuration. BuildKit fails a COPY
# whose source is missing from the context before reaching any of that, and
# reports it as a checksum error naming an internal ref, which points nowhere.
if [ ! -d projects ]; then
    echo "This package has no projects/ directory. The image build copies it" >&2
    echo "whether or not a project is active, so the build cannot start." >&2
    echo "The package was assembled incorrectly — rebuild it with" >&2
    echo "scripts/make-bootstrap-fixture.sh." >&2
    exit 1
fi

# web, celery, celery-beat and migrate all run as the deployment account against a
# bind mount of this directory, so it has to be writable by that account regardless
# of who launches the stack. Extracting a package as root produces a tree that is
# not, and the deployment then comes up and fails on its first write — far from
# the cause. Linux only: Docker Desktop maps ownership inside its own VM, where
# none of this applies, and `getent` is the same Linux probe bootstrap.sh uses.
#
# The deployment account is EPICURRENTS_UID / EPICURRENTS_GID in .env. A first run
# has no .env, and takes the account running this script, which is recorded once
# .env exists; every later run, and update.sh, reads it back. The ids are exported
# so the compose calls below, the first image build included, use them before .env
# can say so. Outside Linux nothing is exported and the default of 1000 stands.
RECORD_DEPLOY_IDS=false
if command -v getent >/dev/null 2>&1; then
    env_id() {
        [ -f .env ] || return 0
        grep -E "^$1=[0-9]+[[:space:]]*$" .env | tail -1 | cut -d= -f2 | tr -d ' ' || true
    }
    DEPLOY_UID="$(env_id EPICURRENTS_UID)"
    DEPLOY_GID="$(env_id EPICURRENTS_GID)"
    if [ -z "$DEPLOY_UID" ] || [ -z "$DEPLOY_GID" ]; then
        DEPLOY_UID="$(id -u)"
        DEPLOY_GID="$(id -g)"
        RECORD_DEPLOY_IDS=true
    fi
    export EPICURRENTS_UID="$DEPLOY_UID" EPICURRENTS_GID="$DEPLOY_GID"

    # Two different questions, and the ownership check below answers only the
    # second. A tree already handed to the deployment account is writable by it, so
    # it passes that check no matter who invokes this — including root, who can
    # write anywhere. The .env generated below belongs to the invoking user, so a root
    # run leaves a root-owned .env inside a tree the deployment account and the
    # containers both need to write, and nothing fails until much later.
    if [ "$(id -u)" -eq 0 ]; then
        echo "Do not run this as root. The deployment runs as the account that owns" >&2
        echo "this directory, and the .env this generates belongs to whoever invokes" >&2
        echo "it — as root that is a file neither the account nor the containers can" >&2
        echo "write." >&2
        if [ -f ./prepare-host.sh ]; then
            echo "If the host is not prepared yet, that is the script to run as root:" >&2
            echo "    sudo ./prepare-host.sh" >&2
            echo "It creates the account and hands this directory over; then log in as" >&2
            echo "that account and run this script there." >&2
        else
            echo "Log in as the account owning this directory and run it there." >&2
        fi
        exit 1
    fi

    DIR_MODE="$(stat -c %a . 2>/dev/null || true)"
    # Numeric before arithmetic: a stat that answered something unexpected would
    # otherwise abort the script inside printf or $(( )) under set -e, turning a
    # check that exists to produce a clear message into a cryptic failure of its
    # own. An unreadable mode means the check does not run, not that the run stops.
    case "$DIR_MODE" in
        ""|*[!0-7]*) DIR_MODE="" ;;
    esac
    if [ -n "$DIR_MODE" ]; then
        DIR_UID="$(stat -c %u .)"
        DIR_GID="$(stat -c %g .)"
        # Zero-pad so the owner / group / other digits sit at fixed offsets whether
        # or not stat reported a leading setuid digit.
        DIR_MODE="$(printf "%04d" "$DIR_MODE")"
        WRITABLE=false
        if [ "$DIR_UID" = "$DEPLOY_UID" ] && [ "$(( ${DIR_MODE:1:1} & 2 ))" -ne 0 ]; then
            WRITABLE=true
        fi
        if [ "$DIR_GID" = "$DEPLOY_GID" ] && [ "$(( ${DIR_MODE:2:1} & 2 ))" -ne 0 ]; then
            WRITABLE=true
        fi
        if [ "$(( ${DIR_MODE:3:1} & 2 ))" -ne 0 ]; then
            WRITABLE=true
        fi
        if [ "$WRITABLE" = false ]; then
            echo "$(pwd) is not writable by uid ${DEPLOY_UID}, which is the user every" >&2
            echo "container runs as (owner ${DIR_UID}:${DIR_GID}, mode ${DIR_MODE})." >&2
            echo "The stack would start and then fail on its first write." >&2
            if [ -f ./prepare-host.sh ]; then
                echo "Run the host preparation, which hands the package to that account:" >&2
                echo "    sudo ./prepare-host.sh" >&2
                echo "Or fix the ownership yourself:" >&2
            else
                echo "Fix the ownership and run this again:" >&2
            fi
            echo "    sudo chown -R ${DEPLOY_UID}:${DEPLOY_GID} $(pwd)" >&2
            echo "Then run this script as the account holding uid ${DEPLOY_UID}, so the" >&2
            echo ".env it generates belongs to the same user." >&2
            exit 1
        fi
    fi
fi

# On a host with SELinux enforcing, a container may only touch files labelled for
# containers. An unlabelled package fails on "Permission denied" for
# /code/manage.py once the image is built, which names neither the cause nor the
# way out. First run only: a deployment that has its .env works as it is, by this
# label or by another arrangement of the host. A .env that still is .env.example
# is what a first run that failed left behind.
if [ "$CONTAINER_RUNTIME" = podman ] && { [ ! -f .env ] || cmp -s .env.example .env; } \
    && command -v getenforce >/dev/null 2>&1 && [ "$(getenforce)" = Enforcing ] \
    && [ "$(stat -c %C . 2>/dev/null | cut -d: -f3)" != container_file_t ]; then
    echo "SELinux is enforcing and containers cannot read $(pwd -P)." >&2
    case "$(pwd -P)" in
        *[[:space:]]*)
            echo "SELinux takes no rule for a path with a space in it. Move the package to a" >&2
            echo "path without spaces, then run this again." >&2
            exit 1
            ;;
    esac
    # semanage takes a regular expression, so what the path has of one is escaped.
    LABEL_PATTERN="$(pwd -P | sed 's/[][\.*^$+?(){}|]/\\&/g')(/.*)?"
    echo "Label it for containers, then run this again:" >&2
    echo "    sudo dnf install -y policycoreutils-python-utils" >&2
    echo "    sudo semanage fcontext -a -t container_file_t '${LABEL_PATTERN}'" >&2
    echo "    sudo restorecon -R '$(pwd -P)'" >&2
    echo "Give the package a directory of its own first if this is a home directory:" >&2
    echo "the label would lock sshd out of its authorized_keys." >&2
    exit 1
fi

# The maintenance spool: the package drop directory, and under it what the
# platform and the host agent exchange (maintenance/README.md in the platform
# repository). Created here, by the account that runs the stack, because a
# bind-mount source the runtime creates itself belongs to root, and the web
# tier could then never write a request into it.
mkdir -p update/packages update/jobs
# The default source of the read-only linked-recordings mount, created for the
# same reason: Podman refuses a bind source that does not exist.
mkdir -p linked

# Two modes, chosen by whether .env names a domain — the same rule bootstrap.sh
# and update.sh use, so a deployment behaves identically however it was created.
#
#   PROXY_DOMAIN empty  -> local: the development compose on 127.0.0.1. Fine for
#                          trying the platform out on a laptop; no TLS, and the
#                          Django development server rather than gunicorn.
#   PROXY_DOMAIN set    -> production: gunicorn, DJANGO_MODE=production, and the
#                          bundled Caddy terminating TLS with a certificate it
#                          obtains for that name.
#
# The domain has to resolve to this host before the production pass runs: Caddy
# asks for the certificate as it starts, and ACME validates over port 80.
#
# First run writes .env and comes up locally, because a name cannot be known
# before there is a machine to point it at. Add PROXY_DOMAIN to .env and run
# this again to switch.
read_env() {
    [ -f .env ] || return 0
    grep -E "^$1=" .env | head -1 | cut -d= -f2- | tr -d ' "' || true
}

# Built from the runtime the preflight settled on. Everything below drives the
# stack through this one array, so supporting a second runtime is a question of
# how compose is spelled and nothing further.
if [ "$CONTAINER_RUNTIME" = podman ]; then
    COMPOSE=(sudo -E podman compose -f docker-compose.yml)
else
    COMPOSE=(docker compose -f docker-compose.yml)
fi
PROXY_DOMAIN="$(read_env PROXY_DOMAIN)"
if [ -n "$PROXY_DOMAIN" ]; then
    COMPOSE+=(-f docker-compose.prod.yml -f docker-compose.proxy.yml)
    MODE="production"
else
    MODE="local"
fi

# On the first run .env does not exist yet, and docker compose evaluates the
# redis ${REDIS_PASSWORD:?} guard at config-load for every subcommand — so the
# build and init_env below need a throwaway value. Once init_env writes the real
# secret into .env we unset it so the running stack uses the real one.
# A .env that still is .env.example was never filled: an earlier first run
# stopped between copying it and init_env, so this one is the first run again.
NEED_INIT=false
if [ ! -f .env ] || cmp -s .env.example .env; then
    NEED_INIT=true
    export REDIS_PASSWORD="setup-placeholder"
fi

echo "==> Building the platform image (first run can take several minutes)…"
"${COMPOSE[@]}" build web

if [ "$NEED_INIT" = true ]; then
    echo "==> Generating configuration and secrets (.env)…"
    # The owner's alone: it is about to receive every secret the stack has.
    (umask 077 && cp .env.example .env)
    chmod 600 .env
    "${COMPOSE[@]}" run --rm --no-deps --entrypoint python \
        --user "$(id -u):$(id -g)" web manage.py init_env
    unset REDIS_PASSWORD
fi

# Activate the bundled project and plugins so migrate applies their migrations
# and their APIs mount. Idempotent: rewrites each key in place (BSD/GNU sed
# differ, avoid -i). Plugin settings merge below the project's, so the platform
# order (common < plugins < project) holds however these two lines land.
if [ -n "$ACTIVE_PROJECT" ]; then
    echo "==> Activating project: $ACTIVE_PROJECT"
    (umask 077 && grep -v '^EPICURRENTS_PROJECT=' .env > .env.tmp) && mv .env.tmp .env
    echo "EPICURRENTS_PROJECT=$ACTIVE_PROJECT" >> .env
fi
if [ -n "$ACTIVE_PLUGINS" ]; then
    echo "==> Activating plugins: $ACTIVE_PLUGINS"
    (umask 077 && grep -v '^EPICURRENTS_PLUGINS=' .env > .env.tmp) && mv .env.tmp .env
    echo "EPICURRENTS_PLUGINS=$ACTIVE_PLUGINS" >> .env
fi
# The mode this script chose, in .env, where the platform's operator scripts
# (scripts/lib/compose.sh) read it: they drive a stack whose DJANGO_MODE is not
# development through the production overlays, which on the local stack would
# recreate db and redis with the production definitions. The services take
# their own DJANGO_MODE from the compose files, so this changes nothing they run.
if [ "$MODE" = production ]; then
    STACK_MODE=production
else
    STACK_MODE=development
fi
if [ "$(read_env DJANGO_MODE)" != "$STACK_MODE" ]; then
    (umask 077 && grep -v '^DJANGO_MODE=' .env > .env.tmp) && mv .env.tmp .env
    echo "DJANGO_MODE=$STACK_MODE" >> .env
fi
if [ "$RECORD_DEPLOY_IDS" = true ]; then
    echo "==> Recording the deployment account: uid ${DEPLOY_UID}, gid ${DEPLOY_GID}"
    (umask 077 && grep -v -E '^EPICURRENTS_(UID|GID)=' .env > .env.tmp) && mv .env.tmp .env
    printf 'EPICURRENTS_UID=%s\nEPICURRENTS_GID=%s\n' "$DEPLOY_UID" "$DEPLOY_GID" >> .env
fi

if [ "$MODE" = production ]; then
    # FRONTEND_URL is the base of every password-reset link, and the platform
    # refuses to start in production while it still holds the .env.example
    # placeholder — mailing users a link to a Vite dev server nobody runs is
    # the failure it is guarding against. Behind the bundled proxy it has
    # exactly one correct value, so asking for it again only creates a way to
    # get it wrong. Anything already customised is left alone.
    if [ "$(read_env FRONTEND_URL)" = "http://localhost:5173" ]; then
        echo "==> Pointing FRONTEND_URL at https://${PROXY_DOMAIN}"
        (umask 077 && grep -v '^FRONTEND_URL=' .env > .env.tmp) && mv .env.tmp .env
        echo "FRONTEND_URL=https://${PROXY_DOMAIN}" >> .env
    fi

    # Django rejects any request whose Host is not in ALLOWED_HOSTS, so a
    # deployment that has just obtained a certificate for a name it will not
    # answer to returns 400 to every visitor — TLS working perfectly in front
    # of a wall. Appended rather than replaced: the web container's healthcheck
    # probes over loopback, so dropping 127.0.0.1 makes every probe a 400 and
    # the container reports unhealthy while serving traffic normally.
    CURRENT_HOSTS="$(read_env ALLOWED_HOSTS)"
    case ",${CURRENT_HOSTS}," in
        *",${PROXY_DOMAIN},"*) ;;
        *)
            echo "==> Adding ${PROXY_DOMAIN} to ALLOWED_HOSTS"
            (umask 077 && grep -v '^ALLOWED_HOSTS=' .env > .env.tmp) && mv .env.tmp .env
            echo "ALLOWED_HOSTS=${CURRENT_HOSTS:+${CURRENT_HOSTS},}${PROXY_DOMAIN}" >> .env
            ;;
    esac

    # The backup repository has to exist before the backup container runs, and
    # nothing else creates it: borgmatic does not initialise a missing
    # repository, it fails. Production starts the borg service, so without this
    # a distribution deployment has a backup container failing every cycle from
    # the day it is installed — visible only as a line in a log nobody reads
    # until a restore is attempted. bootstrap.sh has always done this; start.sh
    # did not, which is the entire difference between a deployment with backups
    # and one that only appears to have them. Idempotent, same check as
    # bootstrap.sh: `borg info` succeeds exactly when the repository is there.
    #
    # Skipped when BORG_PASSPHRASE is empty, which .env documents as the way to
    # turn repokey backups off. `borg init --encryption repokey` with no
    # passphrase asks for one, and `compose run` allocates a TTY by default — so
    # without this guard the documented opt-out makes start.sh hang at a prompt
    # rather than start the deployment. -T removes the TTY regardless, so a
    # future prompt from any cause fails the step instead of waiting for ever.
    if [ -z "$(read_env BORG_PASSPHRASE)" ]; then
        echo "==> Skipping backup repository init (BORG_PASSPHRASE is empty)"
    else
        # The local tier is optional — a deployment with an append-only remote
        # may not want a second copy on the disk it is protecting.
        case "$(read_env BACKUP_LOCAL_ENABLED | tr "[:upper:]" "[:lower:]")" in
            0|false|no|off)
                echo "==> Local backup repository disabled (BACKUP_LOCAL_ENABLED)"
                ;;
            *)
                echo "==> Initialising the local backup repository…"
                if "${COMPOSE[@]}" run --rm -T --entrypoint borg borg info /backup >/dev/null 2>&1; then
                    echo "    already initialised"
                else
                    "${COMPOSE[@]}" run --rm -T --entrypoint borg borg init --encryption repokey /backup
                fi
                ;;
        esac

        # And the remote, for the same reason: borgmatic does not create a
        # missing repository, it fails. Not fatal — the remote host may not
        # exist yet — because the container refuses to start with no repository
        # at all, so the case where this matters is already caught loudly.
        REMOTE_REPO="$(read_env BORG_REMOTE_REPO)"
        if [ -n "$REMOTE_REPO" ]; then
            echo "==> Initialising the remote backup repository…"
            if "${COMPOSE[@]}" run --rm -T --entrypoint borg borg info "$REMOTE_REPO" >/dev/null 2>&1; then
                echo "    already initialised"
            elif "${COMPOSE[@]}" run --rm -T --entrypoint borg borg init --encryption repokey "$REMOTE_REPO"; then
                echo "    initialised — export its key, it is not the same as the local one"
            else
                echo "    could not be initialised; do it before relying on off-host backup" >&2
            fi
        fi
    fi

    # Everything in the default set: web, workers, the beat scheduler that runs
    # the purges and the audit-integrity check, the backup container and the TLS
    # proxy. A deployment missing celery-beat looks healthy and quietly runs no
    # periodic task at all.
    echo "==> Starting the platform in production mode (TLS for ${PROXY_DOMAIN})…"
    "${COMPOSE[@]}" up -d --build
else
    echo "==> Starting the platform (web + workers)…"
    "${COMPOSE[@]}" up -d --build web celery celery-beat
fi

# After the stack, because the serve container proxies to a web service that has
# to exist. The key travels only in this process's environment.
if [ -n "$TS_AUTHKEY_ARG" ]; then
    TS_ARGS=()
    if [ -n "$TS_HOSTNAME_ARG" ]; then
        TS_ARGS=(--hostname "$TS_HOSTNAME_ARG")
    fi
    TS_AUTHKEY="$TS_AUTHKEY_ARG" bash "$TS_SCRIPT" ${TS_ARGS[@]+"${TS_ARGS[@]}"}
fi

# Both modes publish the application on 127.0.0.1:$HOST_PORT — the proxy overlay
# overrides the binding rather than removing it — so one health check serves.
PORT="$(read_env HOST_PORT)"
PORT="${PORT:-8000}"
echo "==> Waiting for the platform to become ready…"
READY=false
for _ in $(seq 1 60); do
    if curl -fsS "http://localhost:${PORT}/api/v1/health" >/dev/null 2>&1; then
        READY=true
        break
    fi
    sleep 2
done

# ── Vendored browser assets ──────────────────────────────────────────────────
# The viewer loads its Python interpreter, and the lead fields its
# source-localisation tool prefers, from this deployment's own origin. Neither
# ships in the package: the interpreter is ~47 MiB of version-pinned files, the
# lead fields are computed here against the database. Skipped, the platform runs
# and the analysis panel fails in a browser console, which is a bad way to find
# out — so the first start does it. Idempotent: a later start costs a hash check.
#
# The `vendor` service, not `web`: production mounts that tree into web
# read-only, so web is the one container that cannot write it.
if [ "$VIEWER_BUNDLED" = true ] && [ "$READY" = true ]; then
    echo "==> Vendoring the browser assets the viewer loads (first run downloads ~47 MiB)…"
    if ! "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T vendor \
            python manage.py vendor_pyodide; then
        echo "    failed — the viewer works, its Python analysis tools do not." >&2
        echo "    Re-run ./start.sh once this host can reach the CDN." >&2
    fi
    if ! "${COMPOSE[@]}" --profile vendor run --rm --no-deps -T vendor \
            python manage.py generate_compute_static; then
        echo "    lead fields were not generated — source localisation still works," >&2
        echo "    computing each montage on the server instead of fetching it." >&2
    fi
fi

ADMIN_USER="$(read_env ADMIN_USERNAME)"
ADMIN_USER="${ADMIN_USER:-admin}"
# Deliberately not read in production. The generated password is printed only
# on the first local run — the laptop case, where you need it to log in and
# there is no log to leak into. Every later run, and every production run,
# names the file instead: this summary goes to a terminal that is routinely
# redirected (`./start.sh > setup.log`, nohup, CI capture), and a credential
# echoed on every invocation ends up in a file nobody remembers writing.
ADMIN_PW=""
if [ "$MODE" != production ] && [ "$NEED_INIT" = true ]; then
    ADMIN_PW="$(read_env ADMIN_PASSWORD)"
fi

echo
echo "================================================================"
if [ "$READY" = true ]; then
    echo " Epicurrents is running"
else
    echo " Epicurrents did not become ready — check the logs"
fi
echo "================================================================"
if [ "$MODE" = production ]; then
    echo "  Open:       https://${PROXY_DOMAIN}/"
    echo "  Mode:       production (gunicorn + TLS)"
else
    echo "  Open:       http://localhost:${PORT}/"
    echo "  Mode:       local, no TLS — set PROXY_DOMAIN in .env and re-run"
    echo "              this script to switch to a production deployment."
fi
if [ -n "$ADMIN_PW" ]; then
    echo "  Log in as:  ${ADMIN_USER} / ${ADMIN_PW}"
else
    # Not "the password is ADMIN_PASSWORD in the env file", which it stops being the
    # moment the account exists: createadmin reads that value once, at creation,
    # and no-ops on every later run. Naming the file sends an operator who has
    # lost the password to edit a value that changes nothing — and the restart
    # afterwards reports success, so the only signal that it did nothing is a
    # login refused in the same words as a wrong password.
    echo "  Log in as:  ${ADMIN_USER}"
    echo "  Password:   the one the account was created with. ADMIN_PASSWORD in"
    echo "              .env applies at creation only; editing it resets nothing."
    echo "              To set a new password:"
    echo "              ${COMPOSE[*]} exec web python manage.py changepassword ${ADMIN_USER}"
fi
if [ -n "$ACTIVE_PROJECT" ]; then
    echo "  Project:    ${ACTIVE_PROJECT} (active)"
fi
if [ -n "$ACTIVE_PLUGINS" ]; then
    echo "  Plugins:    ${ACTIVE_PLUGINS} (active)"
fi
echo
echo "  Logs:        ${COMPOSE[*]} logs -f web"
echo "  Stop:        ${COMPOSE[*]} down"
echo "  Stop + wipe: ${COMPOSE[*]} down -v"
echo "================================================================"

# Podman has no daemon, so nothing starts the containers after the host restarts
# unless podman-restart.service is enabled, and most distributions leave it
# disabled. Up to Podman 5.7 the unit starts only `restart: always` containers,
# while the compose files say `unless-stopped`, so it needs a drop-in there. The
# unit's text is what is read, not the version, since a distribution may patch it.
# A warning rather than a refusal: the stack itself is fine until the restart.
# The same function is in update.sh; change them together.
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
warn_unless_started_on_boot
[ "$READY" = true ] || exit 1
START
    } > "$DEST/start.sh"
    chmod +x "$DEST/start.sh"
    ok "start.sh"

    # The Docker install is defined once, in scripts/lib/install-docker.sh, and
    # bundled rather than reproduced here: bootstrap.sh sources the same file, so
    # a repository deployment and a packaged one cannot drift onto different
    # engines or a different version floor.
    info "Writing prepare-host.sh"
    mkdir -p "$DEST/lib"
    cp -p "$REPO_ROOT/scripts/lib/install-docker.sh" "$DEST/lib/install-docker.sh"
    {
        echo '#!/usr/bin/env bash'
        echo "# Generated by make-bootstrap-fixture.sh — do not edit by hand."
        cat <<'PREPARE'

# prepare-host.sh — one-time preparation of a fresh Linux server. Run as root,
# once, before ./start.sh.
#
# Two things stand between an unpacked package and a deployment, and both need
# root: Docker has to exist, and the files have to belong to the account the
# containers run as. start.sh can do neither, because it must run AS that
# unprivileged account — it writes .env as whoever invokes it, and every service
# runs as that account against a bind mount of this directory. A root-run start.sh
# would produce exactly the tree its own preflight refuses.
#
# Idempotent: run it again after changing anything and it will report what is
# already in place rather than redoing it.
#
# Usage:
#   sudo ./prepare-host.sh [--user NAME] [--no-sudoers] [--with-updater]
#
#   --user NAME    Account to create and hand the deployment to. Default
#                  "epicurrents". An existing account of that name is used as
#                  it is.
#   --no-sudoers   Skip the passwordless-sudo drop-in for that account.
#   --with-updater Install the remote-maintenance host agent as well
#                  (updater/install-updater.sh), so later releases can be
#                  applied from the web UI. It starts disabled; see updater/README.md.
set -euo pipefail
cd "$(dirname "$0")"

DEPLOY_USER="epicurrents"
WRITE_SUDOERS=true
WITH_UPDATER=false
KEY_WARNING=false
# `shift 2` on a flag given as the last argument shifts past the end, which fails
# under set -e and exits with no message at all — so the count is checked first
# and the complaint names the flag.
need_value() {
    if [ "$2" -lt 2 ]; then
        echo "$1 needs a value." >&2
        exit 1
    fi
}
while [ $# -gt 0 ]; do
    case "$1" in
        --user)       need_value "$1" $#; DEPLOY_USER="$2"; shift 2 ;;
        --user=*)     DEPLOY_USER="${1#*=}"; shift ;;
        --no-sudoers) WRITE_SUDOERS=false; shift ;;
        --with-updater) WITH_UPDATER=true; shift ;;
        -h|--help)    sed -n '3,26p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown argument: $1 (try --help)" >&2; exit 1 ;;
    esac
done

if [ -z "$DEPLOY_USER" ]; then
    echo "--user needs an account name." >&2
    exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this as root: sudo ./prepare-host.sh" >&2
    echo "It installs packages and creates an account, neither of which an" >&2
    echo "unprivileged user can do. ./start.sh is the one you run afterwards," >&2
    echo "as the account created here, and never as root." >&2
    exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
    echo "This script targets Debian/Ubuntu servers and found no apt-get." >&2
    echo "On macOS or Windows install Docker Desktop and run ./start.sh directly;" >&2
    echo "there is no separate deployment account to create there." >&2
    exit 1
fi

echo "==> Installing Docker Engine…"
# shellcheck source=/dev/null
. ./lib/install-docker.sh
install_docker_engine
DOCKER_VERSION="$(require_docker_engine_version)"
echo "    Docker Engine ${DOCKER_VERSION}"

# The deployment account is an account of its own, whatever uid it gets: the
# containers run as the account that owns this directory, which start.sh records
# in .env on its first run. uid 1000 is taken when free, since a deployment that
# predates the setting runs as 1000, but an account already holding it is never
# adopted — on a server it is as likely to be a service's account (a log
# forwarder, say) as a person's, and the deployment's files would become that
# service's to read and write.
echo "==> Resolving the deployment account…"
if getent passwd "$DEPLOY_USER" >/dev/null 2>&1; then
    echo "    ${DEPLOY_USER} exists (uid $(id -u "$DEPLOY_USER")); using it."
elif getent passwd 1000 >/dev/null 2>&1; then
    echo "    uid 1000 belongs to '$(getent passwd 1000 | cut -d: -f1)'; creating ${DEPLOY_USER} with its own uid…"
    adduser --disabled-password --gecos "" "$DEPLOY_USER"
else
    echo "    Creating ${DEPLOY_USER} with uid 1000…"
    adduser --disabled-password --gecos "" --uid 1000 "$DEPLOY_USER"
fi
DEPLOY_UID="$(id -u "$DEPLOY_USER")"

DEPLOY_HOME="$(getent passwd "$DEPLOY_USER" | cut -d: -f6)"

echo "==> Docker group…"
# The group normally arrives with the docker-ce package, but an engine installed
# some other way may not have created it, and usermod against a group that does
# not exist aborts the run three lines before the chown that matters.
if ! getent group docker >/dev/null 2>&1; then
    groupadd docker
    echo "    Created the docker group."
fi
if id -nG "$DEPLOY_USER" | tr " " "\n" | grep -qx docker; then
    echo "    ${DEPLOY_USER} is already in the docker group."
else
    usermod -aG docker "$DEPLOY_USER"
    echo "    Added ${DEPLOY_USER} to the docker group."
fi

# Ownership before the conveniences below, and not after. Handing the package to
# the deployment account is the half of this script start.sh cannot do for
# itself, so it must not be reachable only by way of steps that can legitimately
# fail on a given image — an earlier version put it last, and a missing
# /etc/sudoers.d aborted the run with the tree still owned by root.
echo "==> Handing the package to ${DEPLOY_USER}…"
chown -R "${DEPLOY_USER}:" .
echo "    $(pwd) is now owned by ${DEPLOY_USER}."

# After the handover, so the spool directories the installer creates take the
# account's ownership from the tree rather than root's. Optional: a host with
# a shell may never want updates driven from the browser.
if [ "$WITH_UPDATER" = true ]; then
    echo "==> Remote-maintenance agent…"
    [ -x ./updater/install-updater.sh ] || { echo "This package carries no updater/; cannot install the agent." >&2; exit 1; }
    ./updater/install-updater.sh --root "$(pwd)"
fi

# Without this the account created above cannot be logged into at all on a server
# reached only by key, and the operator is left with a deployment user they can
# only become via `su` from the root session they happen to still hold.
echo "==> SSH access…"
if [ -s "${DEPLOY_HOME}/.ssh/authorized_keys" ]; then
    echo "    ${DEPLOY_USER} already has authorized_keys."
elif [ -s /root/.ssh/authorized_keys ]; then
    install -d -m 700 -o "$DEPLOY_USER" -g "$(id -g "$DEPLOY_USER")" "${DEPLOY_HOME}/.ssh"
    install -m 600 -o "$DEPLOY_USER" -g "$(id -g "$DEPLOY_USER")" \
        /root/.ssh/authorized_keys "${DEPLOY_HOME}/.ssh/authorized_keys"
    echo "    Copied root's authorized_keys to ${DEPLOY_USER}."
else
    KEY_WARNING=true
    echo "    No keys found to copy." >&2
fi

# --disabled-password leaves nothing for sudo to prompt on, so an unattended
# `sudo` as this account waits for a password that can never be typed. Absent
# /etc/sudoers.d means sudo itself is not installed, which is a normal state for
# a minimal image and not a reason to stop.
if [ "$WRITE_SUDOERS" = true ]; then
    echo "==> Sudo…"
    if [ ! -d /etc/sudoers.d ]; then
        echo "    sudo is not installed; skipping the passwordless-sudo drop-in."
    elif [ -f "/etc/sudoers.d/${DEPLOY_USER}" ]; then
        echo "    /etc/sudoers.d/${DEPLOY_USER} already exists."
    else
        echo "${DEPLOY_USER} ALL=(ALL) NOPASSWD:ALL" > "/etc/sudoers.d/${DEPLOY_USER}"
        chmod 440 "/etc/sudoers.d/${DEPLOY_USER}"
        echo "    Wrote /etc/sudoers.d/${DEPLOY_USER} (passwordless sudo)."
    fi
fi

echo
echo "================================================================"
echo " Host prepared"
echo "================================================================"
echo
echo "  Docker:      ${DOCKER_VERSION}"
echo "  Account:     ${DEPLOY_USER} (uid ${DEPLOY_UID}, docker group)"
echo "  Deployment:  $(pwd)"
echo
echo "  Next, as ${DEPLOY_USER} rather than root — group membership applies"
echo "  only to a new session, so log in again rather than using su:"
echo
echo "      ssh ${DEPLOY_USER}@<this host>"
echo "      cd $(pwd) && ./start.sh"
if [ "$WITH_UPDATER" = false ]; then
    echo
    echo "  To apply later releases from the web UI, install the host agent:"
    echo "      sudo ./updater/install-updater.sh"
fi
if [ "$KEY_WARNING" = true ]; then
    echo
    echo "  WARNING: ${DEPLOY_USER} has no authorized_keys and root had none to"
    echo "  copy, so that ssh will not let you in. Give the account a way to log"
    echo "  in before you close this session."
fi
echo "================================================================"
PREPARE
    } > "$DEST/prepare-host.sh"
    chmod +x "$DEST/prepare-host.sh"
    ok "prepare-host.sh + lib/install-docker.sh"

    # Bundle the in-place updater so a deployed distribution can update itself
    # from a newer archive (archive mode is the only mode that works without a
    # git checkout). update.sh detects this layout via the root-level compose file.
    info "Bundling update.sh"
    cp "$REPO_ROOT/scripts/update.sh" "$DEST/update.sh"
    chmod +x "$DEST/update.sh"
    # No update/ in the package: start.sh creates the spool as the account that
    # runs the stack, and update.sh refuses an archive carrying an update/
    # member, since that directory belongs to the deployment. The drop-directory
    # instructions are in the package README instead.
    ok "update.sh"

    if [ "$DIST" = true ]; then
        # A distribution had no way onto a tailnet: bootstrap.sh carries the
        # flags and ships only in a git checkout, so a tarball deployment could
        # be updated and rolled back but never connected to anything. Both
        # scripts locate the deployment root by the compose file beside them, so
        # they need no adjustment at this level.
        info "Bundling tailnet scripts"
        for s in tailscale-join.sh tailscale-serve.sh; do
            cp -p "$REPO_ROOT/scripts/$s" "$DEST/$s"
            chmod +x "$DEST/$s"
        done
        ok "tailscale-join.sh + tailscale-serve.sh"

        # The package carries every plugin and .env decides which run, so the
        # two scripts that change that list ship with it: enabling is more than
        # an edit, since the plugin's migrations have to apply first and dicom
        # needs its UID key generated. They find the root by the compose file
        # beside them and source the compose helper from lib/, which
        # prepare-host.sh above already made.
        info "Bundling the plugin scripts"
        for s in enable_plugin.sh disable_plugin.sh; do
            cp -p "$REPO_ROOT/scripts/$s" "$DEST/$s"
            chmod +x "$DEST/$s"
        done
        mkdir -p "$DEST/lib"
        cp -p "$REPO_ROOT/scripts/lib/compose.sh" "$DEST/lib/compose.sh"
        ok "enable_plugin.sh + disable_plugin.sh + their compose helper"

        # start.sh sets up the borg repository and starts the service that
        # fills it, so the package carries what takes a backup now and, above
        # all, what restores one. A restore put together by hand skips the
        # replay that keeps erased accounts and revoked grants closed.
        info "Bundling the backup and restore scripts"
        for s in backup.sh restore.sh; do
            cp -p "$REPO_ROOT/scripts/$s" "$DEST/$s"
            chmod +x "$DEST/$s"
        done
        cp -p "$REPO_ROOT/scripts/lib/borg_repo.sh" "$DEST/lib/borg_repo.sh"
        ok "backup.sh + restore.sh + their repository helper"

        # The application and its guides send the operator to a management
        # command for what no request may do, such as managing a superuser.
        info "Bundling the management command runner"
        cp -p "$REPO_ROOT/scripts/manage.sh" "$DEST/manage.sh"
        chmod +x "$DEST/manage.sh"
        ok "manage.sh"

        # The application half of the evidence-host arrangement. The sink half —
        # Loki, Alertmanager, the rules — is not here on purpose: it belongs on a
        # different machine, built from a checkout, and a copy riding along in
        # every deployment would invite someone to run it beside the application
        # it is supposed to outlive.
        #
        # Named files rather than a directory sweep, and fatal when one is
        # missing. examples/ also accumulates deployment secrets that are
        # gitignored but present on the packager's disk — shipper-password,
        # watchdog-url, smtp-password — and an rsync of the tree would put them
        # in a tarball meant to be handed to someone else. An allowlist cannot
        # do that: a new file is absent from the package until it is named here,
        # which is the failure that gets noticed rather than the one that does not.
        # The anchoring overlay is the application half too; its receiver, under
        # anchor-receiver/, runs on the evidence host and stays out.
        info "Bundling the log-shipper and anchoring overlays"
        SHIPPER_FILES=(
            examples/evidence-host/README.md
            examples/evidence-host/docker-compose.anchor.yml
            examples/evidence-host/docker-compose.shipper.yml
            examples/evidence-host/promtail-remote.yaml
        )
        mkdir -p "$DEST/examples/evidence-host"
        for f in "${SHIPPER_FILES[@]}"; do
            [ -f "$REPO_ROOT/$f" ] || die "Expected file missing from repo: $f"
            cp -p "$REPO_ROOT/$f" "$DEST/$f"
        done
        ok "examples/evidence-host/ (${#SHIPPER_FILES[@]} files, shipper half only)"

        # The remote-maintenance host agent: the root-owned half of applying a
        # package from the web UI. Shipped in every distribution and installed
        # by the operator once (prepare-host.sh --with-updater, or the
        # installer by hand); a later package is then applied from the
        # Maintenance tab. Named files, for the same reason as above.
        info "Bundling the host agent"
        UPDATER_FILES=(
            epicurrents-updater.sh
            install-updater.sh
            epicurrents-updater.service
            epicurrents-updater.timer
            epicurrents-updater.cil
            README.md
        )
        mkdir -p "$DEST/updater"
        for f in "${UPDATER_FILES[@]}"; do
            [ -f "$REPO_ROOT/scripts/updater/$f" ] || die "Expected file missing from repo: scripts/updater/$f"
            cp -p "$REPO_ROOT/scripts/updater/$f" "$DEST/updater/$f"
        done
        chmod +x "$DEST/updater/epicurrents-updater.sh" "$DEST/updater/install-updater.sh"
        ok "updater/ (agent version ${AGENT_VERSION:-unknown})"

        # The agent's own list of the settings a configuration change may
        # touch, from the same files the platform's registry reads: the
        # platform's, and those of the plugins and the project this package
        # carries. It rides inside the signed archive because the agent must
        # not take the list from the web tier, which writes the requests.
        info "Writing the list of configurable settings"
        [ -n "$PYTHON" ] || die "python3 is required to write updater/configurable-keys."
        SETTINGS_SOURCES=("$REPO_ROOT/maintenance/configurable-settings.json")
        [ -f "${SETTINGS_SOURCES[0]}" ] || die "Expected file missing from repo: maintenance/configurable-settings.json"
        for p in ${CARRIED_PLUGINS[@]+"${CARRIED_PLUGINS[@]}"}; do
            [ ! -f "$REPO_ROOT/plugins/$p/configurable-settings.json" ] \
                || SETTINGS_SOURCES+=("$REPO_ROOT/plugins/$p/configurable-settings.json")
        done
        for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
            [ ! -f "$REPO_ROOT/projects/$p/configurable-settings.json" ] \
                || SETTINGS_SOURCES+=("$REPO_ROOT/projects/$p/configurable-settings.json")
        done
        SETTINGS_COUNT="$("$PYTHON" "$SCRIPT_DIR/lib/release_sign.py" configurable-keys \
            --out "$DEST/updater/configurable-keys" "${SETTINGS_SOURCES[@]}")" \
            || die "A configurable-settings.json file is invalid; see the messages above."
        ok "updater/configurable-keys ($SETTINGS_COUNT settings from ${#SETTINGS_SOURCES[@]} file(s))"
    fi

    info "Writing README.md"
    {
        if [ "$DIST" = true ]; then
            echo "# Epicurrents — distribution package"
            echo
            if [ -n "$ACTIVE_PROJECT" ]; then
                echo "A runnable distribution of the Epicurrents platform with the **$ACTIVE_PROJECT**"
                echo "project active. It contains the backend (Django + Celery + PostgreSQL + Redis,"
                echo "all via Docker), the compiled web UI, and the signal viewer — the full"
                echo "experience for this project."
            else
                echo "A runnable distribution of the base Epicurrents platform. It contains the"
                echo "backend (Django + Celery + PostgreSQL + Redis, all via Docker), the compiled"
                echo "web UI, and the signal viewer."
            fi
        else
            echo "# Epicurrents — demo package"
            echo
            echo "A self-contained, runnable copy of the **base Epicurrents platform** for trying"
            echo "it out locally. It contains the backend (Django + Celery + PostgreSQL + Redis,"
            echo "all via Docker) and the compiled web UI. No project plugin is activated, and the"
            echo "embedded signal viewer is not bundled in this package: you can browse the base"
            echo "platform UI — sign in, the recordings list, library, profile — but opening a"
            echo "recording in the viewer will not work here."
        fi
        cat <<'COMMON'

Working with an AI assistant? Point it at this file and it can walk you through
each step.

## What you need

- **A container runtime with Docker Compose v2** — Docker Desktop on
  macOS/Windows, or Docker Engine 25+ / Podman 4+ on Linux. Nothing else: no
  Python, Node, or database to install. `start.sh` detects which runtime is
  present and drives it; on Podman it runs the stack rootful through `sudo`,
  because only a rootful runtime maps the containers' uid to this directory's
  owner. On RHEL and its rebuilds, see `INSTALL-RHEL.md`.
- On Linux, **a normal user account, not root**, which owns this directory.
  Every container runs as that account: `start.sh` records its uid and gid in
  `.env` (`EPICURRENTS_UID`, `EPICURRENTS_GID`) on the first run. Any uid will
  do; use an account of its own rather than one a service already runs as, since
  the containers' files become that account's. A tree unpacked as root is one
  the containers cannot write.

## Prepare the host (fresh Linux server)

On a server with no Docker — a new cloud VM, where you are root and nothing else
exists yet — run this once, as root:

```bash
sudo ./prepare-host.sh
```

It installs Docker Engine, creates the `epicurrents` account (uid 1000 when that
is free, the next free uid otherwise) and puts it in the docker group, copies root's SSH keys across so you can log in as
it, and hands this directory over. Then log in as that account rather than using
`su`, because docker group membership applies only to a new session.

Skip this on macOS or Windows: install Docker Desktop and go straight to the next
step. Skip it too on a server that already has Docker and an account to run under.

## Start it

```bash
./start.sh
```

The first run builds the image (a few minutes), generates configuration and
random secrets, starts the stack, and prints the URL and the admin login. Open
the printed address (default http://localhost:8000/) and sign in.

The password is printed only on that first local run. Later runs — and every
production run — name `ADMIN_PASSWORD` in `.env` instead, because this summary
often ends up redirected to a file.

That first pass is deliberately local: the Django development server on
127.0.0.1, no TLS. It is the right thing for trying the platform out, and the
wrong thing to leave running on a server.

## Deploy it properly

To run this as a real deployment, give it a domain that resolves to the machine
and re-run the same script:

1. Point a DNS A record at the host.
2. Set two values in `.env`:
   - `PROXY_DOMAIN=your.domain`
   - `PROXY_ACME_EMAIL=you@example.com` — the certificate authority mails
     expiry warnings there, which on an unmonitored deployment is the only
     warning you get before the certificate lapses. It is required; the stack
     refuses to start without it.
3. `./start.sh`

The script switches on that one value, exactly as the platform's own
`bootstrap.sh` and `update.sh` do: gunicorn instead of the development server,
`DJANGO_MODE=production`, the full service set including the scheduler that runs
retention and audit-integrity jobs, and a bundled Caddy that obtains a
certificate for the name. Nothing else changes, and running it again is safe.

The domain must resolve **before** you run it — the certificate is requested as
Caddy starts, and the authority validates by connecting back on port 80. Open
80 and 443 to the internet on any firewall in front of the host.

## Apply a later release from a shell

Put a newer distribution tarball (named `epicurrents*.tar.gz`) in `update/`,
together with the `.manifest.json` and `.manifest.sig` files that came with it,
and run `./update.sh` from the deployment root. The newest matching archive is
applied over this deployment, preserving `.env` and your data; the database is
migrated and the containers are recreated. A pre-update snapshot (code, database
and `.env`) is written to `backups/` first — undo with `./update.sh --rollback`.

`./update.sh --check-archive update/<file>.tar.gz` verifies a package — its
signature against `RELEASE_KEY.pub`, its hash, its contents and its version —
without touching the deployment.
COMMON
        if [ "$DIST" = true ]; then
            cat <<'BACKUPS'

## Back up and restore

A production deployment backs itself up on the schedule in `.env`, into a Docker
volume on this host. Keep `.env` somewhere else as well: it holds the
passphrase, and without that no archive can be read. A copy on another machine
takes `BORG_REMOTE_REPO`.

```bash
./backup.sh           # back up now
./backup.sh --list    # list the archives
./restore.sh          # choose an archive and restore it
```

Restore with the script, not with borg by hand. It replaces the database and,
if you say so, the files, then closes again what was erased, revoked or deleted
since that backup, before anyone can sign in. Everybody signs in again
afterwards. To undo a deletion instead, run
`./restore.sh --discard-closures-after TIME` with a UTC time from before it.

## Run a management command

Some tasks are done from a shell on this host and not in the web interface,
such as managing superusers or erasing an account. Where the documentation says
`scripts/manage.sh`, run the one here:

```bash
./manage.sh help                # list the commands
./manage.sh superuser --help    # the options of one
```
BACKUPS
        fi
        if [ "$DIST" = true ]; then
            cat <<'TAILNET'

## Put it on a tailnet

A tailnet (Tailscale) gives this deployment a private address reachable from
your other machines without opening a port. Two arrangements, and they answer
different questions:

```bash
./start.sh --tailscale-authkey tskey-... --tailscale-hostname my-deployment
```

That is `--tailscale-mode join`, the default: Tailscale is installed on the
host, which gets a tailnet address and MagicDNS. It is the only arrangement in
which **containers can reach the tailnet**, because they route out through the
host — needed if you ship logs to an evidence host, federate over the tailnet,
or want to reach the machine without a public SSH port.

```bash
./start.sh --tailscale-authkey tskey-... --tailscale-mode serve
```

`serve` instead runs a Tailscale container in userspace mode that publishes the
web UI at `https://<name>.<tailnet>.ts.net`. Nothing is installed on the host,
which is the point — but it is inbound only, and no other container can use it
to get out.

Generate a key at https://login.tailscale.com/admin/settings/keys. It is used
once and never written to disk; pass it in `TS_AUTHKEY` instead of on the
command line to keep it out of your shell history. Re-running is safe: a host
already on a tailnet is left joined and only its name is reconciled.

## Apply later releases from the web UI

A newer package can be applied from the Maintenance tab of the account
administration pages instead of from a shell, once a host agent is installed.
The agent runs as root under a systemd timer, outside the containers, and is
what verifies a package's signature and version and drives `update.sh`; the web
application itself never executes anything on the host. Install it once:

```bash
sudo ./updater/install-updater.sh
```

or pass `--with-updater` to `prepare-host.sh`. Then set `ENABLED=1` in
`/etc/epicurrents-updater/config`, and `REMOTE_MAINTENANCE_ENABLED=true` and
`REMOTE_UPDATE_ENABLED=true` in `.env`, and run `./start.sh`. A superuser uploads the
next release's three files in the tab; the platform is suspended while the
update runs, comes back on the new release for a verification window, and rolls
itself back if nobody confirms. `updater/README.md` has the details, and the
states that need a shell after all.

## Ship the security log off this machine

`examples/evidence-host/` holds the application half of an arrangement where
security events are pushed to a second, separately-administered machine, so an
intruder on this host cannot edit the record of what they did. Only the
`epicurrents.security` stream is sent — never application logs, which carry
paths and tracebacks. The overlay and its reasoning are documented in
`examples/evidence-host/README.md`; building the receiving host needs the
platform repository.

The sink is not in this package. It belongs on a different machine, and a copy
riding along here would invite running it beside the deployment it exists to
outlive.
TAILNET
        fi
        cat <<'COMMONTAIL'

## Stop it

```bash
docker compose down        # stop, keep data
docker compose down -v     # stop and wipe all data
```

## Good to know

- Without `PROXY_DOMAIN` this runs Django's development server on loopback —
  fine for trying the platform out, not for exposing to the internet.
COMMONTAIL
        if [ "$DEMO" = true ]; then
            echo "- The signal viewer (opening a recording) is intentionally left out of this"
            echo "  package; the base UI is fully browsable without it."
        fi
        echo "- For a full deployment — backups, the production server, switching projects —"
        echo "  start from the main repository's getting-started guide."
    } > "$DEST/README.md"
    ok "README.md"

    # The README and start.sh send a Red Hat recipient here, since prepare-host.sh is
    # Debian/Ubuntu only. The docker-compose release and its checksums are read out of
    # bootstrap-podman.sh, the checkout path's RHEL preparation, so the two never pin
    # different binaries.
    info "Writing INSTALL-RHEL.md"
    DC_PIN_VERSION="$(sed -n 's/^ *DC_VERSION="\(v[0-9.]*\)".*/\1/p' "$REPO_ROOT/scripts/bootstrap-podman.sh")"
    DC_PIN_X86="$(sed -n 's/^ *x86_64) *DC_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$REPO_ROOT/scripts/bootstrap-podman.sh")"
    DC_PIN_ARM="$(sed -n 's/^ *aarch64) *DC_SHA256="\([0-9a-f]\{64\}\)".*/\1/p' "$REPO_ROOT/scripts/bootstrap-podman.sh")"
    [[ -n "$DC_PIN_VERSION" && -n "$DC_PIN_X86" && -n "$DC_PIN_ARM" ]] \
        || die "Could not read the docker-compose pin from scripts/bootstrap-podman.sh for INSTALL-RHEL.md."
    sed -e "s/@DC_VERSION@/${DC_PIN_VERSION}/g" -e "s/@DC_SHA_X86@/${DC_PIN_X86}/g" -e "s/@DC_SHA_ARM@/${DC_PIN_ARM}/g" \
        > "$DEST/INSTALL-RHEL.md" <<'RHEL'
# Installing on RHEL and its rebuilds

`prepare-host.sh` is for Debian and Ubuntu. On RHEL 9 and its rebuilds (Alma, Rocky) the stack runs on rootful Podman, and the host is prepared by hand with the steps below. Run them in order, as a user with sudo. `start.sh` checks each of these itself and names the fix if one is missing.

## 1. Podman, its DNS resolver and docker-compose

The compose provider has to be Docker Inc.'s docker-compose v2: podman-compose silently ignores parts of the compose files, and `start.sh` refuses it. No RHEL package ships docker-compose v2, so it is downloaded and checked against a pinned checksum.

```bash
sudo dnf install -y podman aardvark-dns
sudo dnf remove -y podman-compose
curl -fsSL https://github.com/docker/compose/releases/download/@DC_VERSION@/docker-compose-linux-$(uname -m) -o /tmp/docker-compose
```

Check the download against the checksum for the machine's architecture, then install it. On x86_64:

```bash
echo "@DC_SHA_X86@  /tmp/docker-compose" | sha256sum -c -
```

On aarch64:

```bash
echo "@DC_SHA_ARM@  /tmp/docker-compose" | sha256sum -c -
```

Then:

```bash
sudo install -m 0755 /tmp/docker-compose /usr/local/bin/docker-compose
sudo cp /usr/local/bin/docker-compose /usr/bin/docker-compose
sudo systemctl enable --now podman.socket
sudo -E podman compose version
```

The last command should name Docker Compose. The copy into `/usr/bin` is for a sudo whose `secure_path` leaves out `/usr/local/bin`.

Podman has no daemon that would start the containers when the server restarts. A system service does that, and it is disabled by default:

```bash
sudo systemctl enable podman-restart.service
```

Up to Podman 5.7 (`podman --version`) that service passes over the restart policy the platform uses, and needs this as well:

```bash
sudo mkdir -p /etc/systemd/system/podman-restart.service.d
printf '[Service]\nExecStart=/usr/bin/podman start --all --filter restart-policy=unless-stopped\n' \
    | sudo tee /etc/systemd/system/podman-restart.service.d/unless-stopped.conf
sudo systemctl daemon-reload
```

## 2. The deployment account

Every container runs as the account that owns this directory, which `start.sh` records in `.env` (`EPICURRENTS_UID`, `EPICURRENTS_GID`) on its first run. Any uid will do. Use an account of its own rather than one a service already runs as, since the containers' files become that account's: on a server, uid 1000 is often taken by a service such as a log forwarder. The account needs sudo, because the stack runs through `sudo podman`.

```bash
sudo useradd -m epicurrents
sudo usermod -aG wheel epicurrents
sudo passwd epicurrents
```

## 3. Unpack as that account

Log in as the account rather than switching to it from root, and unpack in its home directory. Unpacked by the account itself, the files are its own whatever the archive records.

```bash
tar -xzf epicurrents-*.tar.gz -C ~
```

## 4. SELinux

With SELinux enforcing (`getenforce` says `Enforcing`), containers cannot read a home directory as it is labelled by default, and the first `./start.sh` stops and says so. Label the deployment for containers, with the account's home and the unpacked directory's name filled in:

```bash
sudo semanage fcontext -a -t container_file_t "/home/epicurrents/DIRECTORY(/.*)?"
sudo restorecon -R /home/epicurrents/DIRECTORY
```

`semanage` comes with `policycoreutils-python-utils`. The rule is recorded, so a later relabel of the file system keeps it, and files the stack creates inherit the label.

If `backups/` is a link to a directory elsewhere, such as another disk, give that directory the same label. Without it the host agent's updates cannot read the package and the snapshots there:

```bash
sudo semanage fcontext -a -t container_file_t "/path/to/folder(/.*)?"
sudo restorecon -R /path/to/folder
```

The host agent that applies updates from the Maintenance tab needs a policy module as well, which `updater/install-updater.sh` installs on its own when SELinux is enabled; without it every update from the tab fails and its automatic rollback with it. See `updater/README.md`.

## 5. Start

```bash
cd ~/DIRECTORY
./start.sh
```

The first run builds the image, records the account in `.env`, starts the stack and prints the URL and the admin login. Without `PROXY_DOMAIN` it listens on the server's loopback only; reach it through an SSH tunnel:

```bash
ssh -L 8000:127.0.0.1:8000 epicurrents@SERVER
```

## Linking an archive in place

Recordings can be registered where they are rather than copied (`import_recordings --link`; see the platform's recordings documentation). The archive is mounted read-only at `/data/linked`, set in `.env`:

```
RECORDINGS_LINKED_HOST_PATH=/path/to/archive
RECORDINGS_LINKED_ROOTS=/data/linked
```

Under SELinux the archive needs a label containers may read. On a local disk:

```bash
sudo semanage fcontext -a -t container_ro_file_t "/path/to/archive(/.*)?"
sudo restorecon -R /path/to/archive
```

On NFS, allow containers to read NFS instead: `sudo setsebool -P virt_use_nfs 1`. Relabelling changes no modification time, so label before or after linking alike.
RHEL
    ok "INSTALL-RHEL.md"
else
    info "Writing bootstrap-smoke.sh runner"
    {
        echo '#!/usr/bin/env bash'
        echo "# Generated by make-bootstrap-fixture.sh — do not edit by hand."
        echo "ACTIVE_PROJECT=\"${ACTIVE_PROJECT}\""
        echo "ACTIVE_PLUGINS=\"${ACTIVE_PLUGINS}\""
        echo "WITH_FRONTEND=${WITH_FRONTEND}"
        cat <<'SMOKE'

# bootstrap-smoke.sh — frontend-free-by-default end-to-end bring-up of the
# backend stack. Mirrors the backend steps of the platform's bootstrap.sh
# (build the image, generate .env with secrets, bring the stack up, verify
# health) minus the borg/prod overlay. Intended as a CI job step; exits
# non-zero on any failure and tears the stack down on the way out.
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE="docker compose"
cleanup() { $COMPOSE --profile build down -v >/dev/null 2>&1 || true; }
trap cleanup EXIT

# docker compose evaluates the redis ${REDIS_PASSWORD:?} guard at config-load
# for every subcommand, so the build and the init_env run below (both before
# .env exists) need a value. Use a throwaway one for them, then unset it so the
# bring-up reads the real secret init_env writes into .env.
export REDIS_PASSWORD="bootstrap-placeholder"

# Every container runs as EPICURRENTS_UID and reads .env through the `.:/code`
# bind mount, and .env is private (0600) to the account that writes it. On Linux
# the containers must therefore run as this account, as start.sh arranges: export
# its ids for every compose call, the image build included, and record them in
# .env below. Outside Linux the VM maps ownership and the default stands.
RECORD_DEPLOY_IDS=false
if command -v getent >/dev/null 2>&1; then
    EPICURRENTS_UID="$(id -u)"
    EPICURRENTS_GID="$(id -g)"
    export EPICURRENTS_UID EPICURRENTS_GID
    RECORD_DEPLOY_IDS=true
fi

echo "==> Building the web image"
$COMPOSE build web

# The web service declares `env_file: ./.env`, which compose requires to exist
# before `run`. Seed it from .env.example (all keys, placeholder secrets); then
# init_env fills the empty/placeholder secrets (SECRET_KEY, REDIS_PASSWORD,
# ADMIN_PASSWORD, BORG_PASSPHRASE, VAPID + federation keypairs) in place.
echo "==> Generating .env with secrets"
(umask 077 && cp .env.example .env)
chmod 600 .env
$COMPOSE run --rm --no-deps --entrypoint python \
    --user "$(id -u):$(id -g)" web manage.py init_env

unset REDIS_PASSWORD

if [ "$RECORD_DEPLOY_IDS" = true ]; then
    echo "==> Recording the deployment account: uid ${EPICURRENTS_UID}, gid ${EPICURRENTS_GID}"
    (umask 077 && grep -v -E '^EPICURRENTS_(UID|GID)=' .env > .env.tmp) && mv .env.tmp .env
    printf 'EPICURRENTS_UID=%s\nEPICURRENTS_GID=%s\n' "$EPICURRENTS_UID" "$EPICURRENTS_GID" >> .env
fi

# Activate the copied project and plugins so migrate applies their migrations and
# their APIs mount — the point of copying an add-on into the fixture is to prove
# its migrations apply on a clean database. Rewrites each key portably (BSD/GNU
# sed differ, so avoid sed -i).
if [ -n "$ACTIVE_PROJECT" ]; then
    echo "==> Activating project: $ACTIVE_PROJECT"
    (umask 077 && grep -v '^EPICURRENTS_PROJECT=' .env > .env.tmp) && mv .env.tmp .env
    echo "EPICURRENTS_PROJECT=$ACTIVE_PROJECT" >> .env
fi
if [ -n "$ACTIVE_PLUGINS" ]; then
    echo "==> Activating plugins: $ACTIVE_PLUGINS"
    (umask 077 && grep -v '^EPICURRENTS_PLUGINS=' .env > .env.tmp) && mv .env.tmp .env
    echo "EPICURRENTS_PLUGINS=$ACTIVE_PLUGINS" >> .env
fi

# Note on the frontend: the source is copied with --with-frontend, but this
# smoke does NOT build it. The viewer is a multi-workspace monorepo whose
# clean-room build (its per-package dist/ is gitignored, so a fresh clone must
# regenerate it) is its own concern and does not reliably complete from the
# frontend-build service alone. The backend bring-up below does not need the
# bundles — the API and /api/v1/health respond without them.
if [ "$WITH_FRONTEND" = true ]; then
    echo "==> Frontend source present (not built by this smoke)."
    echo "    To build it: docker compose --profile build run --rm frontend-build"
fi

# Bring up only web + celery; depends_on pulls init-volumes, db, redis, and the
# migrate one-shot (migrations + collectstatic + createadmin) in order.
echo "==> Bringing up the stack (web + celery)"
$COMPOSE up -d --build web celery

PORT="$(grep -E '^HOST_PORT=' .env | head -1 | cut -d= -f2 | tr -d ' "' || true)"
PORT="${PORT:-8000}"
echo "==> Waiting for the health endpoint on :${PORT}"
healthy=false
for _ in $(seq 1 30); do
    if curl -fsS "http://localhost:${PORT}/api/v1/health" | grep -q '"status": *"ok"'; then
        echo "    stack healthy"
        healthy=true
        break
    fi
    sleep 2
done
if [ "$healthy" != true ]; then
    echo "ERROR: health endpoint did not become ready in time" >&2
    $COMPOSE logs --no-color --tail=200 || true
    exit 1
fi

echo "==> Smoke test passed"
SMOKE
    } > "$DEST/bootstrap-smoke.sh"
    chmod +x "$DEST/bootstrap-smoke.sh"
    ok "bootstrap-smoke.sh"

    info "Writing FIXTURE_README.md"
    {
        cat <<'README'
# Bootstrap fixture

A minimal copy of the Epicurrents platform — Docker config plus the backend
Django apps — assembled by `scripts/make-bootstrap-fixture.sh` for CI
bootstrap-smoke testing.

## Run the bring-up smoke test

```bash
./bootstrap-smoke.sh
```

Builds the image, generates `.env` with `manage.py init_env`, brings up
`web` + `celery` (which pulls `db`, `redis`, and the `migrate` one-shot via
`depends_on`), and polls `/api/v1/health`. Exits non-zero on failure and tears
the stack down on exit.

## Run the test suite

```bash
docker compose run --rm test            # platform suite on SQLite
docker compose run --rm test-postgres   # same suite against the live Postgres
```

## What was included
README
        echo
        if [ "$WITH_FRONTEND" = true ]; then
            echo "- **Frontend**: source copied, but the smoke does not build it. The viewer"
            echo "  monorepo's clean-room build is its own concern; build it explicitly with"
            echo "  \`docker compose --profile build run --rm frontend-build\` if you need the SPA."
        else
            echo "- **Frontend**: excluded. Only the API and \`/api/v1/health\` respond;"
            echo "  the SPA and viewer are absent. Re-run with \`--with-frontend\` to include."
        fi
        if [ ${#PROJECTS[@]} -eq 0 ]; then
            echo "- **Projects**: none. The base platform runs with \`EPICURRENTS_PROJECT\` blank."
        elif [ -n "$ACTIVE_PROJECT" ]; then
            echo "- **Projects**: \`$ACTIVE_PROJECT\` (activated by the runner so its migrations run)."
        else
            echo "- **Projects**: ${PROJECTS[*]} (none auto-activated — set \`EPICURRENTS_PROJECT\` in \`.env\` to pick one)."
        fi
        if [ -z "$ACTIVE_PLUGINS" ]; then
            echo "- **Plugins**: none. The base platform runs with \`EPICURRENTS_PLUGINS\` blank."
        else
            echo "- **Plugins**: \`$ACTIVE_PLUGINS\` (all activated by the runner so their migrations run)."
        fi
        if [ -n "$ACTIVE_CONVERTERS" ]; then
            echo "- **Converters**: \`$ACTIVE_CONVERTERS\` in \`bundled-converters/\`, installed by the image build."
        fi
    } > "$DEST/FIXTURE_README.md"
    ok "FIXTURE_README.md"
fi

# ── Summary ──────────────────────────────────────────────────────────────────

echo
bold "================================================================"
if [ "$DIST" = true ]; then
    bold " Distribution package assembled"
elif [ "$DEMO" = true ]; then
    bold " Demo package assembled"
else
    bold " Fixture assembled"
fi
bold "================================================================"
echo
ok "Location: $DEST"
ok "Size:     $(du -sh "$DEST" | cut -f1)"
if [ "$DIST" = true ]; then
    ok "Frontend: compiled dist + viewer-dist bundled"
    [ -n "$ACTIVE_PROJECT" ] && ok "Project:  $ACTIVE_PROJECT (activated on start)"
    [ -n "$ACTIVE_PLUGINS" ] && ok "Plugins:  $ACTIVE_PLUGINS (activated on start)"
    [ -n "$CARRIED_PLUGIN_LIST" ] && ok "Carried:  $CARRIED_PLUGIN_LIST (enable any in .env EPICURRENTS_PLUGINS)"
    [ -n "$ACTIVE_CONVERTERS" ] && ok "Converters: $ACTIVE_CONVERTERS (installed in the image)"
elif [ "$DEMO" = true ]; then
    ok "Frontend: compiled dist bundled (viewer-dist omitted)"
else
    [ "$WITH_FRONTEND" = true ] && ok "Frontend: source included"
    [ ${#PROJECTS[@]} -gt 0 ] && ok "Projects: ${PROJECTS[*]}"
    [ ${#PLUGINS[@]} -gt 0 ] && ok "Plugins:  ${PLUGINS[*]}"
    [ -n "$ACTIVE_CONVERTERS" ] && ok "Converters: $ACTIVE_CONVERTERS"
fi
if [ "$TARBALL" = true ]; then
    if [ -n "$SIGN_KEY" ]; then
        # Inside the package, so an update installs the key that verifies the
        # next package: trust on first install. update.sh reads it from the
        # deployment root by default; the remote updater keeps its own copy.
        cp "$SIGN_PUB" "$DEST/RELEASE_KEY.pub"
        chmod 0644 "$DEST/RELEASE_KEY.pub"
        ok "RELEASE_KEY.pub (key id $SIGN_KEY_ID)"
        if [ -n "$SUCCESSOR_KEY" ]; then
            # The platform trusts this key beside the current one once the
            # package is installed, so the next release, signed with it, is
            # accepted at upload; the manifest carries the same key for the
            # host agent, which keeps its own root-owned copies.
            cp "$SUCCESSOR_KEY" "$DEST/RELEASE_KEY.next.pub"
            chmod 0644 "$DEST/RELEASE_KEY.next.pub"
            ok "RELEASE_KEY.next.pub (successor key id $SUCCESSOR_KEY_ID)"
        fi
    fi

    # update.sh overlays a package with rsync and no --delete, so a file a
    # release removes stays on the deployment and gets baked into the image. The
    # list of what this package ships is what lets the next update delete what
    # this one shipped and it does not — and nothing else, since a file no
    # package listed is the operator's or runtime-generated. Every regular file,
    # the list itself included, sorted under one collation so the comparison on
    # the deployment holds. Symlinks are refused rather than listed: update.sh
    # rejects an archive carrying one, and better here than on the deployment.
    info "Writing FILELIST"
    if [ -n "$(find "$DEST" -type l)" ]; then
        die "$(printf '%s\n' \
            "The package tree contains symlinks, which update.sh refuses in an archive:" \
            "$(find "$DEST" -type l | sed "s|^$DEST/|  |")" \
            "Exclude or dereference them before packing.")"
    fi
    # The list is assembled outside the tree, or find would list the half-written
    # list itself; the empty placeholder is what puts FILELIST in its own list.
    : > "$DEST/FILELIST"
    FILELIST_TMP="$(mktemp)"
    (cd "$DEST" && find . -type f | sed 's|^\./||' | LC_ALL=C sort) > "$FILELIST_TMP"
    mv "$FILELIST_TMP" "$DEST/FILELIST"
    chmod 0644 "$DEST/FILELIST"
    ok "FILELIST ($(wc -l < "$DEST/FILELIST" | tr -d ' ') files)"

    info "Packing the archive"
    ARCHIVE="$DEST.tar.gz"
    # COPYFILE_DISABLE keeps macOS from storing extended attributes as ._* members,
    # which GNU tar materialises as real files on the target — enough to make the
    # archive unrecognisable to update.sh; tar_metadata_flags keeps them out of the
    # pax headers too. The ownership flags are the other half: see tar_ownership_flags.
    # shellcheck disable=SC2046  # the flag lists are meant to word-split.
    COPYFILE_DISABLE=1 tar -czf "$ARCHIVE" $(tar_ownership_flags) $(tar_metadata_flags) \
        -C "$(dirname "$DEST")" "$(basename "$DEST")"
    ok "$ARCHIVE ($(du -h "$ARCHIVE" | cut -f1))"

    # The manifest binds the tarball by hash and names what the package is; the
    # signature is over the manifest. update.sh checks both before extracting
    # anything. Written beside the tarball, not inside it, because a manifest
    # inside the thing it hashes cannot hold the hash.
    info "Writing the manifest"
    if command -v sha256sum >/dev/null 2>&1; then
        ARCHIVE_SHA256="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
    else
        ARCHIVE_SHA256="$(shasum -a 256 "$ARCHIVE" | awk '{print $1}')"
    fi
    ARCHIVE_SIZE="$(wc -c < "$ARCHIVE" | tr -d ' ')"
    MANIFEST="$ARCHIVE.manifest.json"
    "$PYTHON" "$RELEASE_SIGN" manifest \
        --package "$(basename "$ARCHIVE")" \
        --sha256 "$ARCHIVE_SHA256" \
        --size "$ARCHIVE_SIZE" \
        --version "$("$PYTHON" "$RELEASE_SIGN" version)" \
        --platform-compatible "$("$PYTHON" "$RELEASE_SIGN" compatible)" \
        --project "$ACTIVE_PROJECT" \
        --plugins "$ACTIVE_PLUGINS" \
        --carried-plugins "$CARRIED_PLUGIN_LIST" \
        --converters "$ACTIVE_CONVERTERS" \
        --converter-sources "$CONVERTER_SOURCES" \
        --min-updater-version "$MIN_UPDATER_VERSION" \
        --agent-version "${AGENT_VERSION:-0}" \
        --key-id "${SIGN_KEY_ID:-}" \
        ${SUCCESSOR_KEY:+--successor-key "$SUCCESSOR_KEY"} \
        --out "$MANIFEST"
    ok "$MANIFEST"
    if [ -n "$SIGN_KEY" ]; then
        "$PYTHON" "$RELEASE_SIGN" sign "$SIGN_KEY" "$MANIFEST" > "$MANIFEST.tmp"
        mv "$MANIFEST.tmp" "${MANIFEST%.json}.sig"
        ok "${MANIFEST%.json}.sig"
    else
        echo
        echo "    WARNING: the package is NOT signed (--unsigned). update.sh refuses it unless" >&2
        echo "    named outside update/ with --archive FILE --allow-unsigned; a remote update" >&2
        echo "    refuses it. Re-run with --sign-key PATH to sign it." >&2
        echo
    fi
fi

echo
echo "Next:"
if [ "$DEMO" = true ] || [ "$DIST" = true ]; then
    echo "  cd $DEST && ./start.sh"
    echo
    if [ "$TARBALL" = true ]; then
        if [ -n "$SIGN_KEY" ]; then
            echo "  Ship $(basename "$ARCHIVE") with its .manifest.json and .manifest.sig to the"
            echo "  deployment's update/ directory, then run ./update.sh there."
        else
            echo "  Copy $(basename "$ARCHIVE") with its .manifest.json to a directory on the"
            echo "  deployment host that only the operator can write (not update/), then run"
            echo "  ./update.sh --archive <that path> --allow-unsigned there."
        fi
    else
        echo "  To ship it as an archive that update.sh can apply, re-run with --tarball"
        echo "  and --sign-key, or pack it by hand with the ownership flags this platform"
        echo "  needs (update.sh then applies it only with --archive FILE --allow-unsigned):"
        echo "    COPYFILE_DISABLE=1 tar -czf $(basename "$DEST").tar.gz $(tar_ownership_flags) $(tar_metadata_flags) \\"
        echo "        -C $(dirname "$DEST") $(basename "$DEST")"
        echo
        echo "  Both parts matter. COPYFILE_DISABLE and the metadata flags keep macOS"
        echo "  extended attributes out of the archive, where GNU tar would materialise"
        echo "  them as real files or warn about each one. The ownership flags stamp"
        echo "  the tree as uid 1000, the default deployment account, instead of"
        echo "  whoever happened to build it."
    fi
else
    echo "  cd $DEST && ./bootstrap-smoke.sh"
fi
