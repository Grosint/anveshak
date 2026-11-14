#!/usr/bin/env bash
# =============================================================================
# Anveshak — Restore Script
#
# Restores from a backup created by backup.sh:
#   1. PostgreSQL database (pg_restore)
#   2. Redis RDB snapshot
#   3. Media assets
#
# Usage:
#   ./scripts/restore.sh ./backups/anveshak_20260417_120000
#   ./scripts/restore.sh --postgres-only ./backups/anveshak_20260417_120000
#
# --postgres-only restores the database alone, which is what a deploy
# rollback needs. Redis is left as it is because it holds live counters, the
# X read budget among them (rule 11), and rewinding them to the backup would
# let the platform spend reads it has already spent.
#
# Stop every service that writes to PostgreSQL first. A service left running
# reconnects between the drop and the restore and writes into a half-built
# database. deploy.sh rollback does this for you.
#
# WARNING: This replaces the current database! Back up first if needed.
# =============================================================================

set -euo pipefail

POSTGRES_ONLY=false
if [ "${1:-}" = "--postgres-only" ]; then
    POSTGRES_ONLY=true
    shift
fi

if [ $# -lt 1 ]; then
    echo "Usage: $0 [--postgres-only] <backup-directory>"
    echo "Example: $0 ./backups/anveshak_20260417_120000"
    exit 1
fi

BACKUP_DIR="$1"
# `make backup` and `make restore` pass the compose command the stack runs
# with, deployment profile and prod overlay included (ADR 0010). The default
# is the development stack, for a direct run on a laptop.
COMPOSE="${COMPOSE:-docker compose --env-file .env -p anveshak -f infra/compose.yml}"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log() { printf "${CYAN}[restore]${NC} %s\n" "$1"; }
ok()  { printf "${GREEN}  ✓${NC} %s\n" "$1"; }
err() { printf "${RED}  ✗${NC} %s\n" "$1"; }

# ---------------------------------------------------------------------------
# Pre-checks
# ---------------------------------------------------------------------------

if [ ! -d "${BACKUP_DIR}" ]; then
    err "Backup directory not found: ${BACKUP_DIR}"
    exit 1
fi

if [ ! -f .env ]; then
    err ".env file not found — run from project root"
    exit 1
fi

set -a
source .env
set +a

printf "${YELLOW}WARNING: This will replace the current database.${NC}\n"
printf "Restoring from: ${BACKUP_DIR}\n"
printf "Press Enter to continue or Ctrl+C to abort..."
read -r

# ---------------------------------------------------------------------------
# 1. PostgreSQL restore
# ---------------------------------------------------------------------------

if [ -f "${BACKUP_DIR}/postgres.dump" ]; then
    log "Restoring PostgreSQL..."

    # Drop and recreate the database. WITH (FORCE) terminates the sessions
    # still connected, which a plain DROP refuses to run against.
    ${COMPOSE} exec -T postgres psql -U anveshak -d postgres -v ON_ERROR_STOP=1 \
        -c "DROP DATABASE IF EXISTS anveshak WITH (FORCE);" > /dev/null
    ${COMPOSE} exec -T postgres psql -U anveshak -d postgres -v ON_ERROR_STOP=1 \
        -c "CREATE DATABASE anveshak OWNER anveshak;" > /dev/null

    # Restore from dump. Any error stops the restore and rolls the whole of it
    # back, so the database is either the backup or visibly empty, never a
    # partial copy reported as restored.
    if ${COMPOSE} exec -T postgres pg_restore \
        -U anveshak \
        -d anveshak \
        --no-owner \
        --no-privileges \
        --exit-on-error \
        --single-transaction \
        < "${BACKUP_DIR}/postgres.dump"; then
        ok "PostgreSQL restored"
    else
        err "pg_restore failed: database anveshak is empty, not restored"
        exit 1
    fi
else
    if [ "${POSTGRES_ONLY}" = true ]; then
        err "No postgres.dump in ${BACKUP_DIR}"
        exit 1
    fi
    printf "${YELLOW}  ⚠${NC} No postgres.dump found — skipping\n"
fi

if [ "${POSTGRES_ONLY}" = true ]; then
    printf "\n${GREEN}Restore complete (PostgreSQL only).${NC}\n"
    exit 0
fi

# ---------------------------------------------------------------------------
# 2. Redis restore
# ---------------------------------------------------------------------------

if [ -f "${BACKUP_DIR}/redis.rdb" ]; then
    log "Restoring Redis..."
    ${COMPOSE} exec -T redis redis-cli SHUTDOWN NOSAVE > /dev/null 2>&1 || true
    sleep 1
    cat "${BACKUP_DIR}/redis.rdb" | docker run --rm -i \
        -v anveshak_redis_data:/data \
        alpine:3.19 sh -c 'cat > /data/dump.rdb' 2>/dev/null
    ${COMPOSE} restart redis > /dev/null 2>&1
    ok "Redis restored"
else
    printf "${YELLOW}  ⚠${NC} No redis.rdb found — skipping\n"
fi

# ---------------------------------------------------------------------------
# 3. Media assets
# ---------------------------------------------------------------------------

if [ -f "${BACKUP_DIR}/media.tar.gz" ]; then
    log "Restoring media assets..."
    docker run --rm \
        -v anveshak_vision_media:/data \
        -v "$(realpath "${BACKUP_DIR}"):/backup:ro" \
        alpine:3.19 \
        sh -c 'cd /data && tar xzf /backup/media.tar.gz' 2>/dev/null
    ok "Media assets restored"
else
    printf "${YELLOW}  ⚠${NC} No media.tar.gz found — skipping\n"
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------

printf "\n${GREEN}Restore complete.${NC}\n"
printf "Run ${CYAN}make health${NC} to verify services are operational.\n"
