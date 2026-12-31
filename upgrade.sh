#!/bin/bash
#
# upgrade.sh — update the whole stack in place: pull the code (unless the
# deploy workflow has already checked out a SHA), fill in any missing secrets,
# pull that commit's images from GHCR, restart (migrations run in the API
# container's entrypoint), refresh the lead agent's read-only database role,
# and check that everything answers.
#
# Production runs the root-owned copy in /usr/local/lib/diplomacy, called by
# host/deploy_hook.sh; a change here takes effect there only once the
# maintainer reviews it and runs `sudo ./install.sh --toolkit`. Run that copy by
# hand too: the checkout's own refuses on a host whose toolkit has host additions.
#
#   ./upgrade.sh           pull the images GitHub Actions built for this commit
#                          (ghcr.io/tenderi/diplomacy-<service>:<sha>); if the
#                          pull fails, build them here instead, with a warning
#   ./upgrade.sh --build   build the images on this host and skip the pull
#                          (GHCR or Actions down, or a commit Actions never built)
#
# Postgres data (pg_data) and the bot's queue (bot_data) are named volumes and
# survive every rebuild. While the API restarts the bot queues player writes
# and replays them once it is back.
#
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# Installed in the host toolkit (/usr/local/lib/diplomacy, install.sh --toolkit),
# toolkit.env names the checkout; run from the checkout, it is this directory.
# shellcheck source=/dev/null
[ -f "$HERE/toolkit.env" ] && . "$HERE/toolkit.env"
cd "${DIPLOMACY_DIR:-$HERE}"

# EU-C1: name the compose files; never let Compose choose them. Left to itself
# Compose prefers a compose.yaml over docker-compose.yml and merges any
# *.override.y(a)ml, and deploy_hook.sh reviews docker-compose.yml alone: such a
# file from the repository could otherwise widen what the containers may touch
# on the host. The host's own additions (none in the repository) live in the
# root-owned toolkit as docker-compose.host.yml; a copy in the checkout is ignored.
COMPOSE_FILE="$PWD/docker-compose.yml"
if [ "$HERE" != "$PWD" ] && [ -f "$HERE/docker-compose.host.yml" ]; then
    COMPOSE_FILE="$COMPOSE_FILE:$HERE/docker-compose.host.yml"
fi
# Fixed too: a COMPOSE_PATH_SEPARATOR from .env would split the list differently.
export COMPOSE_FILE COMPOSE_PATH_SEPARATOR=:

build=0
for arg in "$@"; do
    case "$arg" in
        --build) build=1 ;;
        -h | --help)
            sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "upgrade.sh: unknown argument: $arg (try --help)" >&2
            exit 2
            ;;
    esac
done

# PR #604 follow-up: never deploy without a host override this host is known to
# have. `up --remove-orphans` would recreate the services without the host's
# settings and remove the services only the override defines. Checked before
# anything changes. (DIPLOMACY_TOOLKIT_DIR only moves the toolkit for tests.)
INSTALLED="${DIPLOMACY_TOOLKIT_DIR:-/usr/local/lib/diplomacy}"
if [ "$HERE" = "$PWD" ] && [ -f "$INSTALLED/docker-compose.host.yml" ]; then
    echo "::error::Not upgrading: this is the checkout's upgrade.sh, which would leave out" \
        "the host's additions in $INSTALLED/docker-compose.host.yml. Run the installed copy:" \
        "sudo $INSTALLED/upgrade.sh${1:+ $*}" >&2
    exit 3
fi
# Either copy: an override the toolkit has not taken in would be left out too.
# The toolkit is this directory for the installed copy, $INSTALLED for the checkout's.
if [ "$HERE" != "$PWD" ]; then toolkit="$HERE"; else toolkit="$INSTALLED"; fi
if [ ! -f "$toolkit/docker-compose.host.yml" ] && [ -f docker-compose.override.yml ]; then
    echo "::error::Not upgrading: the checkout has a docker-compose.override.yml that the" \
        "toolkit has not taken in, so it would be left out. Review it, then run" \
        "sudo ./install.sh --toolkit (it becomes $toolkit/docker-compose.host.yml)." >&2
    exit 3
fi

# By hand this runs on the main branch and pulls. The deploy workflow checks
# out the exact SHA the Test Suite passed on (a detached HEAD) before calling
# this script, and a pull would then fail with "not on a branch".
if git symbolic-ref -q HEAD >/dev/null; then
    echo "==> Pulling latest code..."
    git pull --ff-only
else
    echo "==> Detached at $(git rev-parse --short HEAD); not pulling."
fi

"$HERE/ensure_env.sh"

# docker-compose.yml names our images ghcr.io/tenderi/diplomacy-<service>:${DIPLOMACY_IMAGE_TAG}.
# The deploy workflow passes the SHA it checked out; by hand it is the checkout's commit.
DIPLOMACY_IMAGE_TAG=${DIPLOMACY_IMAGE_TAG:-$(git rev-parse HEAD)}
export DIPLOMACY_IMAGE_TAG

built=0
build_here() {
    echo "==> Building images on this host (tag ${DIPLOMACY_IMAGE_TAG})..."
    docker compose build
    built=1
}

if [ "$build" = 1 ]; then
    build_here
else
    # Only the images we build, and only those of active profiles: diplomacy_docs
    # runs with Caddy (COMPOSE_PROFILES=tls). postgres and caddy are pinned by digest
    # in docker-compose.yml: `up` below pulls a digest this host doesn't have yet,
    # before it stops anything, and recreates that container; otherwise it leaves it.
    active=$(docker compose config --services)
    own=()
    for svc in diplomacy_api diplomacy_bot diplomacy_web diplomacy_docs; do
        if grep -qx "$svc" <<<"$active"; then
            own+=("$svc")
        fi
    done
    echo "==> Pulling images for ${DIPLOMACY_IMAGE_TAG} from GHCR: ${own[*]}"
    if ! docker compose pull --quiet "${own[@]}"; then
        # The `::warning::` prefix makes the deploy workflow's log flag it.
        echo "::warning::Could not pull ghcr.io/tenderi/diplomacy-*:${DIPLOMACY_IMAGE_TAG}" \
            "(not built yet, a private package, or GHCR down); building on this host instead."
        build_here
    fi
fi

# One-time cutover from the new_implementation/ layout (v3.0.1). That
# directory was the Compose project name, so the running containers are
# "new_implementation-*". Stop them first -- volumes are kept, and reused by
# name (docker-compose.yml) -- or two Postgres containers would share one data
# volume and the old Caddy would still hold ports 80/443.
if [ -n "$(docker ps -aq --filter label=com.docker.compose.project=new_implementation)" ]; then
    echo "==> Stopping the stack started from new_implementation/ (volumes kept)..."
    docker compose -p new_implementation down --remove-orphans
fi

echo "==> Recreating containers..."
docker compose up -d --no-build --remove-orphans

# Record the running tag in .env, which Compose reads: without it a bare
# `docker compose up -d` by hand would ask for the `local` tag and build it.
if grep -q '^DIPLOMACY_IMAGE_TAG=' .env; then
    (umask 077 && awk -v v="$DIPLOMACY_IMAGE_TAG" 'BEGIN{FS=OFS="="} $1=="DIPLOMACY_IMAGE_TAG"{$0="DIPLOMACY_IMAGE_TAG="v} {print}' .env >.env.tmp)
    cat .env.tmp >.env # keeps .env's owner and mode (600)
    rm -f .env.tmp
else
    printf 'DIPLOMACY_IMAGE_TAG=%s\n' "$DIPLOMACY_IMAGE_TAG" >>.env
fi

echo "==> Cleaning up old images..."
# Our images are tagged by commit, so the replaced ones are not dangling: remove
# every image of ours that no container uses (`prune -a` keeps those in use),
# by the source label that both the GHCR images and host builds carry
# (docker-compose.yml's build labels). Never a bare `prune -a`: the host runs
# other projects' images too.
docker image prune -af --filter "label=org.opencontainers.image.source=https://github.com/tenderi/diplomacy"
docker image prune -f
# After a build here (--build, or a failed pull): nothing above prunes the
# BuildKit cache, and it grew to 6.5 GB of the 20 GB disk. Empty it: a capped
# prune (--max-used-space) leaves the records it counts as "shared", which
# still held 2.8 GB of real disk. The next local build is cold. The cache is
# shared by every project on the host.
if [ "$built" = 1 ]; then
    echo "==> Emptying the build cache..."
    docker builder prune -af >/dev/null
    docker system df | grep -E '^(TYPE|Build Cache)'
fi

WEB_PORT=$(grep -E '^WEB_PORT=' .env 2>/dev/null | cut -d= -f2- || true)
WEB_PORT=${WEB_PORT:-80}
echo "==> Waiting for the API..."
api_ok=0
for _ in $(seq 1 45); do
    if curl -fsS -m 3 -o /dev/null http://127.0.0.1:8000/healthz; then
        api_ok=1
        break
    fi
    sleep 2
done
if [ "$api_ok" = 1 ]; then
    echo "    API healthy."
    # After the API's migrations: the lead agent's read-only role, re-granted from
    # its column allow-list (host/agent_db_role.sql; unlisted columns stay hidden).
    role_sql="$HERE/agent_db_role.sql"
    [ -f "$role_sql" ] || role_sql="$HERE/host/agent_db_role.sql"
    if [ -f "$role_sql" ]; then
        if docker compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U diplomacy -d diplomacy_db <"$role_sql" >/dev/null; then
            echo "    Agent database role up to date."
        else
            echo "    WARNING: could not apply $role_sql"
        fi
    fi
else
    echo "    ERROR: API not healthy after 90s; check: docker compose logs diplomacy_api"
fi
echo "==> Checking the web frontend..."
web_ok=0
if curl -fsS -m 5 -o /dev/null "http://127.0.0.1:${WEB_PORT}/api/healthz"; then
    web_ok=1
    echo "    nginx answering on :${WEB_PORT} and reaching the API."
else
    echo "    ERROR: http://127.0.0.1:${WEB_PORT}/api/healthz failed; check: docker compose logs diplomacy_web"
fi

# HTTPS (DOMAIN set): check Caddy answers with a valid certificate. Only a
# warning -- the certificate depends on DNS and the provider's firewall, which a
# deploy can't fix, and nginx behind it was checked above. Asks this host
# (--resolve) so it doesn't depend on DNS or hairpin routing.
DOMAIN=$(grep -E '^DOMAIN=' .env 2>/dev/null | cut -d= -f2- || true)
if [ -n "$DOMAIN" ]; then
    echo "==> Checking https://${DOMAIN} ..."
    tls_ok=0
    for _ in $(seq 1 30); do
        if curl -fsS -m 5 -o /dev/null --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/api/healthz"; then
            tls_ok=1
            break
        fi
        sleep 3
    done
    if [ "$tls_ok" = 1 ]; then
        echo "    https://${DOMAIN} is up with a valid certificate."
    else
        echo "    WARNING: https://${DOMAIN} not answering yet. Check that ${DOMAIN}'s A record"
        echo "    points here and TCP 80/443 are open, then: docker compose logs caddy"
    fi
fi

DOCS_DOMAIN=$(grep -E '^DOCS_DOMAIN=' .env 2>/dev/null | cut -d= -f2- || true)
if [ -n "$DOMAIN" ] && [ -n "$DOCS_DOMAIN" ]; then
    echo "==> Checking https://${DOCS_DOMAIN} ..."
    docs_ok=0
    for _ in $(seq 1 20); do
        if curl -fsS -m 5 -o /dev/null --resolve "${DOCS_DOMAIN}:443:127.0.0.1" "https://${DOCS_DOMAIN}/"; then
            docs_ok=1
            break
        fi
        sleep 3
    done
    if [ "$docs_ok" = 1 ]; then
        echo "    https://${DOCS_DOMAIN} is up."
    else
        echo "    WARNING: https://${DOCS_DOMAIN} not answering yet. Check its A record, then:"
        echo "    docker compose logs caddy diplomacy_docs"
    fi
fi

echo "==> Container status:"
docker compose ps
# A deploy that leaves the API or the site down must fail the workflow.
[ "$api_ok" = 1 ] && [ "$web_ok" = 1 ]
