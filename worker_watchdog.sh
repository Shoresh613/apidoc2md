#!/usr/bin/env bash
set -euo pipefail

WORKER_HOSTS=(${WORKER_HOSTS:-"deploy@worker1.example.com" "deploy@worker2.example.com" "deploy@worker3.example.com"})
REMOTE_PATH=${REMOTE_PATH:-api-doc2md}
COMPOSE_FILE=${COMPOSE_FILE:-docker-compose.worker.yml}
CONTAINER_NAME=${CONTAINER_NAME:-celery_worker_local}

timestamp() {
    date -Iseconds
}

run_simple_check() {
    local host="$1"
    echo "$(timestamp) - Checking $host..."

    ssh -o BatchMode=yes -o ConnectTimeout=5 "$host" \
        REMOTE_PATH="${REMOTE_PATH}" \
        COMPOSE_FILE="${COMPOSE_FILE}" \
        CONTAINER_NAME="${CONTAINER_NAME}" \
        bash <<'EOF'
set -euo pipefail
cd "${REMOTE_PATH}" || exit 1

# Check for running container by exact name
if docker ps --format '{{.Names}}' --filter "status=running" | grep -q "^${CONTAINER_NAME}$"; then
    echo "  [OK] ${CONTAINER_NAME} is already running."
else
    echo "  [DOWN] ${CONTAINER_NAME} is not running. Starting..."
    docker compose -f "${COMPOSE_FILE}" up -d
fi
EOF
}

for host in "${WORKER_HOSTS[@]}"; do
    run_simple_check "$host" || echo "  [ERROR] Could not reach $host"
done