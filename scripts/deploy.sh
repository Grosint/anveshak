#!/usr/bin/env bash
# =============================================================================
# Anveshak - Deploy and Rollback
#
# Run on a deployment VM: preprod or production. The VM's .env names which
# with DEPLOY_ENV, and the Makefile turns that into the compose command, so a
# deploy and every manual make target run the same stack. See ADR 0010.
#
# Usage:
#   bash scripts/deploy.sh [deploy] [REF]   deploy REF               (origin/main)
#   bash scripts/deploy.sh rollback         undo the last deploy
#
# Production deploys origin/main. Preprod deploys the branch under test, e.g.
#   bash scripts/deploy.sh deploy origin/feature/narrative_signal
#
# Deploy runs infrastructure first, so new code never starts on the old schema:
#   1. fetch the new code
#   2. back up PostgreSQL, while it still holds the old schema
#   3. build the new images
#   4. migrate, in a one-off container from the new api image
#   5. start the application on the migrated schema
#   6. wait for every healthcheck
#
# Migrations run in a one-off container (make migrate-oneoff) because `exec`
# into the running api would use the old image, whose migrations directory does
# not hold the new revisions, and alembic would then apply nothing without an
# error. See .agents/skills/learned/references/migration-not-visible-in-container.md.
#
# Rollback restores PostgreSQL from the pre-deploy backup and redeploys the
# commit that ran before. Checking out the old commit alone is not a rollback:
# the schema stays migrated forward and the old code then runs on it.
# Rollback discards every database write made after the pre-deploy backup.
#
# Environment overrides, for running the same steps outside the VM:
#   DEPLOY_ROOT           checkout to deploy                (/data/anveshak)
#   DEPLOY_REF            git ref to deploy, if no REF arg  (origin/main)
#   DEPLOY_BACKUP_ROOT    where pre-deploy backups go       (/data/backups)
#   DEPLOY_WAIT_TIMEOUT   seconds to wait for healthchecks  (900)
# =============================================================================

set -Eeuo pipefail

DEPLOY_ROOT="${DEPLOY_ROOT:-/data/anveshak}"
DEPLOY_REF="${2:-${DEPLOY_REF:-origin/main}}"
DEPLOY_BACKUP_ROOT="${DEPLOY_BACKUP_ROOT:-/data/backups}"
DEPLOY_WAIT_TIMEOUT="${DEPLOY_WAIT_TIMEOUT:-900}"

# The record of the last deploy, which rollback reads. It lives beside the
# backups rather than in the checkout, so a checkout cannot overwrite it.
STATE_FILE="${DEPLOY_BACKUP_ROOT}/last-deploy.env"

cd "${DEPLOY_ROOT}"

# The compose command comes from the Makefile of the checkout being deployed,
# never from a second copy here. load_compose runs after every checkout,
# because the checkout can change the Makefile.
COMPOSE_CMD=""
load_compose() {
    local deploy_env
    deploy_env="$(make -s --no-print-directory print-deploy-env)"
    [ -n "${deploy_env}" ] || die "DEPLOY_ENV is not set in ${DEPLOY_ROOT}/.env; set preprod or production"
    COMPOSE_CMD="$(make -s --no-print-directory print-compose)"
    [ -n "${COMPOSE_CMD}" ] || die "make print-compose returned nothing"
    printf "  DEPLOY_ENV=%s\n" "${deploy_env}"
    # ANVESHAK_GPU=true on a daemon with no nvidia runtime fails here, before
    # the backup and the migration, rather than at the first GPU container.
    make -s --no-print-directory gpu-check || die "make gpu-check refused this VM's ANVESHAK_GPU"
}

# Word splitting of COMPOSE_CMD is intended: it holds several flags.
# shellcheck disable=SC2086
compose() { ${COMPOSE_CMD} "$@"; }

step() { printf "\n[%s] %s\n" "$1" "$2"; }
die()  { printf "\nERROR: %s\n" "$1" >&2; exit 1; }

require_clean_tree() {
    if ! git diff --quiet || ! git diff --cached --quiet; then
        die "the checkout at ${DEPLOY_ROOT} has local changes; commit or discard them first"
    fi
}

# Every service except postgres. Rollback stops these before the restore,
# because a service left running reconnects and writes into the database
# while it is being rebuilt.
# One KEY=value line from the deploy record, as a plain string.
state_value() { sed -n "s/^$1=//p" "${STATE_FILE}" | tail -1; }

app_services() { compose config --services | grep -vx postgres; }

# -----------------------------------------------------------------------------
# Deploy
# -----------------------------------------------------------------------------

deploy() {
    require_clean_tree

    local prev_rev new_rev backup_dir
    prev_rev="$(git rev-parse HEAD)"

    # Failure handling changes once the database is touched, so the trap is
    # replaced at that point.
    trap 'printf "\nDeploy failed before the database was touched.\nThe running containers are unchanged. To return the checkout: git checkout --detach %s\n" "${prev_rev}" >&2' ERR

    echo "=== Anveshak Deploy ==="

    step "1/6" "Fetching ${DEPLOY_REF}..."
    git fetch origin
    # A detached checkout of an exact commit, rather than `git pull`, so a
    # deploy after a rollback works the same as any other.
    git checkout --detach "${DEPLOY_REF}"
    new_rev="$(git rev-parse HEAD)"
    printf "  %s -> %s\n" "${prev_rev:0:12}" "${new_rev:0:12}"
    load_compose

    step "2/6" "Backing up PostgreSQL..."
    # The backup needs postgres running. --no-recreate starts it if it is
    # down and leaves a running one untouched, still on the old config.
    compose up -d --wait --no-recreate postgres
    backup_dir="${DEPLOY_BACKUP_ROOT}/pre-deploy_$(date +%Y%m%d_%H%M%S)_${new_rev:0:12}"
    mkdir -p "${DEPLOY_BACKUP_ROOT}"
    ANVESHAK_BACKUP_TARGET="${backup_dir}" make --no-print-directory backup BACKUP_ARGS=--postgres-only

    # Recorded before the migration, so a migration that fails half way can
    # still be rolled back.
    ( umask 077; cat > "${STATE_FILE}" ) <<EOF
PREV_REV=${prev_rev}
NEW_REV=${new_rev}
BACKUP_DIR=${backup_dir}
EOF

    trap 'printf "\nDeploy failed. The pre-deploy backup is %s.\nTo roll back: bash scripts/deploy.sh rollback\n" "${backup_dir}" >&2' ERR

    step "3/6" "Building images..."
    compose build

    step "4/6" "Running migrations..."
    make --no-print-directory migrate-oneoff

    step "5/6" "Starting services..."
    # --wait returns non-zero if any container fails its healthcheck, so an
    # unhealthy deploy stops here instead of reporting success.
    compose up -d --remove-orphans --wait --wait-timeout "${DEPLOY_WAIT_TIMEOUT}"

    step "6/6" "Validating..."
    make health
    # Host nginx is not part of the stack, so a changed ANVESHAK_DOMAIN reaches
    # API_ALLOWED_ORIGINS here but nginx only on `make nginx-install`. A
    # warning, not a failure: the release is up and healthy, and rolling it
    # back would not change what nginx serves.
    if ! make --no-print-directory nginx-check; then
        printf "\nWARNING: host nginx does not serve the profile's domain. Run: make nginx-install\n" >&2
    fi

    trap - ERR
    echo ""
    echo "=== Deploy Complete: ${new_rev:0:12} ==="
    echo "Pre-deploy backup: ${backup_dir}"
    echo "Full validation:   make validate"
    echo "Rollback:          bash scripts/deploy.sh rollback"
}

# -----------------------------------------------------------------------------
# Rollback
# -----------------------------------------------------------------------------

rollback() {
    [ -f "${STATE_FILE}" ] || die "no deploy recorded at ${STATE_FILE}, nothing to roll back"
    require_clean_tree

    local PREV_REV NEW_REV BACKUP_DIR
    # Read as data, never sourced: anything that can write to the backup root
    # would otherwise run code as the deploy user on the next rollback.
    PREV_REV="$(state_value PREV_REV)"
    NEW_REV="$(state_value NEW_REV)"
    BACKUP_DIR="$(state_value BACKUP_DIR)"
    [[ "${PREV_REV}" =~ ^[0-9a-f]{40}$ ]] || die "PREV_REV in ${STATE_FILE} is not a commit id"
    [[ "${NEW_REV}" =~ ^[0-9a-f]{40}$ ]] || die "NEW_REV in ${STATE_FILE} is not a commit id"
    case "${BACKUP_DIR}" in
        "${DEPLOY_BACKUP_ROOT}"/pre-deploy_*) ;;
        *) die "BACKUP_DIR in ${STATE_FILE} is not a pre-deploy backup under ${DEPLOY_BACKUP_ROOT}" ;;
    esac
    case "${BACKUP_DIR}" in
        *..*) die "BACKUP_DIR in ${STATE_FILE} contains .." ;;
    esac
    [ -f "${BACKUP_DIR}/postgres.dump" ] || die "pre-deploy backup missing: ${BACKUP_DIR}/postgres.dump"

    echo "=== Anveshak Rollback ==="
    printf "  code:     %s -> %s\n" "${NEW_REV:0:12}" "${PREV_REV:0:12}"
    printf "  database: restored from %s\n" "${BACKUP_DIR}"
    printf "  Every database write since that backup is lost.\n"

    # The compose command and the restore script come from the checkout that
    # is running now, before the old commit is checked out. The old commit may
    # predate the deployment profiles, so its Makefile and restore.sh cannot
    # be relied on to rebuild the same command.
    load_compose
    local deploy_env restore_script
    deploy_env="$(make -s --no-print-directory print-deploy-env)"
    if ! git cat-file -e "${PREV_REV}:infra/env/${deploy_env}.env" 2>/dev/null; then
        die "${PREV_REV:0:12} has no infra/env/${deploy_env}.env, so its stack cannot be started with this profile; restore by hand"
    fi
    # Before the split, compose.prod.yml reserved an nvidia GPU on every VM, so
    # a CPU VM cannot start that commit, and this command names compose.gpu.yml,
    # which it lacks. Refused before the database is touched.
    if ! git cat-file -e "${PREV_REV}:infra/compose.gpu.yml" 2>/dev/null; then
        die "${PREV_REV:0:12} predates infra/compose.gpu.yml, so its stack cannot be started with this command; restore by hand"
    fi
    restore_script="$(mktemp -t anveshak-restore.XXXXXX)"
    # shellcheck disable=SC2064
    trap "rm -f '${restore_script}'" EXIT
    cp scripts/restore.sh "${restore_script}"

    trap 'printf "\nRollback failed. The pre-deploy backup is still at %s.\nFix the cause and run bash scripts/deploy.sh rollback again.\n" "${BACKUP_DIR}" >&2' ERR

    step "1/5" "Checking out ${PREV_REV:0:12}..."
    git checkout --detach "${PREV_REV}"

    step "2/5" "Building images..."
    # Built while the new release still serves, to keep the outage short.
    compose build

    step "3/5" "Stopping services that write to PostgreSQL..."
    # shellcheck disable=SC2046
    compose stop $(app_services)
    compose up -d --wait postgres

    step "4/5" "Restoring PostgreSQL..."
    # restore.sh asks for confirmation before it drops the database.
    COMPOSE="${COMPOSE_CMD}" bash "${restore_script}" --postgres-only "${BACKUP_DIR}"
    rm -f "${restore_script}"

    step "5/5" "Starting services..."
    compose up -d --remove-orphans --wait --wait-timeout "${DEPLOY_WAIT_TIMEOUT}"
    make health

    trap - ERR
    # The backup is kept; only the record is retired, so a second rollback
    # cannot restore the same backup over writes made since this one.
    mv "${STATE_FILE}" "${STATE_FILE}.rolled-back"

    echo ""
    echo "=== Rollback Complete: ${PREV_REV:0:12} ==="
}

case "${1:-deploy}" in
    deploy)   deploy ;;
    rollback) rollback ;;
    *)        die "usage: bash scripts/deploy.sh [deploy [REF]|rollback]" ;;
esac
