#!/usr/bin/env bash
#
# Update the API service and worker nodes by pulling the latest code and
# rebuilding/restarting the docker-compose stack on each machine.
#
# Usage:
#     ./update_all_nodes.sh [--no-cache]
#
# Prerequisites:
#   * Passwordless SSH access (e.g., via SSH keys) to each host listed below.
#     (ssh-keygen, press enter three times, then ssh-copy-id user@host to api server and workers)
#   * The `api-doc2md` repository already cloned on the remote hosts under
#     the user's home directory (~/api-doc2md).

set -euo pipefail

USE_NO_CACHE=0
UP_ONLY=0
DOWN_FIRST=0
DOWN_ONLY=0
RESET_EVERYTHING=0
SWITCH_BRANCH=""
BUILD_ONLY=0
TARGET_NODES=()

print_usage() {
    echo "Usage: $0 [--no-cache] [--up] [--down-first] [--down] [--build-only] [--reset-everything] [--switch <branch>] [--nodes worker1,worker2|api-node|...]" >&2
    echo "  --no-cache   Build without cache" >&2
    echo "  --up         Only run docker compose up (skip build)" >&2
    echo "  --down-first Run docker compose down before build/up" >&2
    echo "  --down       Only run docker compose down (no build/up)" >&2
    echo "  --build      Only run docker compose build (no down/up)" >&2
    echo "  --reset-everything   Down with volumes + purge shared storage (keeps stats folder) on API host" >&2
    echo "  --switch     Git switch to the specified branch on all target hosts (no build/up/down)" >&2
    echo "  --nodes      Comma-separated list of nodes (default: all api + workers)" >&2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-cache)
            USE_NO_CACHE=1
            shift
            ;;
        --up)
            UP_ONLY=1
            shift
            ;;
        --down-first)
            DOWN_FIRST=1
            shift
            ;;
        --down)
            DOWN_ONLY=1
            shift
            ;;
        --build)
            BUILD_ONLY=1
            shift
            ;;
        --reset-everything)
            RESET_EVERYTHING=1
            shift
            ;;
        --switch)
            value="${2:-}"
            if [[ -z "$value" ]]; then
                echo "--switch requires a branch name" >&2
                exit 1
            fi
            SWITCH_BRANCH="$value"
            shift 2
            ;;
        --node|--nodes)
            value="${2:-}"
            if [[ -z "$value" ]]; then
                echo "$1 requires a value (comma-separated: worker1,worker2,worker3,api-node)" >&2
                exit 1
            fi
            IFS=',' read -r -a parsed_nodes <<< "$value"
            TARGET_NODES+=("${parsed_nodes[@]}")
            shift 2
            ;;
        -h|--help)
            print_usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            print_usage
            exit 1
            ;;
    esac
done

if [[ $DOWN_ONLY -eq 1 && $UP_ONLY -eq 1 ]]; then
    echo "Cannot combine --down with --up" >&2
    exit 1
fi

BUILD_FLAG=""
if [[ $USE_NO_CACHE -eq 1 ]]; then
    BUILD_FLAG="--no-cache"
fi

REMOTE_PATH="api-doc2md"
API_COMPOSE_FILE="docker-compose.main.yml"
WORKER_COMPOSE_FILE="docker-compose.worker.yml"
PYTORCH_BASE_70_DEFAULT="rocm/pytorch:rocm7.1_ubuntu24.04_py3.12_pytorch_release_2.8.0"
PYTORCH_BASE_711="rocm/pytorch:rocm7.1.1_ubuntu24.04_py3.12_pytorch_release_2.9.1"
SHARED_HOST_PATH="${SHARED_HOST_PATH:-/mnt/apidoc2md}"
LOCAL_SHARED_PATH="${SHARED_HOST_PATH}"

declare -a API_HOSTS=(
    "deploy@api-node.example.com"
)

declare -a WORKER_HOSTS=(
    "deploy@worker1.example.com"
    "deploy@worker2.example.com"
    "deploy@worker3.example.com"
)

add_targets_for_node() {
    local node="$1"
    local -n hosts_ref="$2"
    local -n compose_ref="$3"

    case "$node" in
        api-node)
            hosts_ref+=("deploy@api-node.example.com")
            compose_ref+=("${API_COMPOSE_FILE}")
            ;;
        worker1)
            hosts_ref+=("deploy@worker1.example.com")
            compose_ref+=("${WORKER_COMPOSE_FILE}")
            ;;
        worker2)
            hosts_ref+=("deploy@worker2.example.com")
            compose_ref+=("${WORKER_COMPOSE_FILE}")
            ;;
        worker3)
            hosts_ref+=("deploy@worker3.example.com")
            compose_ref+=("${WORKER_COMPOSE_FILE}")
            ;;
        *)
            echo "Unknown node: $node (expected worker1|worker2|worker3|api-node)" >&2
            exit 1
            ;;
    esac
}

select_targets() {
    local hosts_var="$1"
    local compose_var="$2"
    local -n hosts_ref="$hosts_var"
    local -n compose_ref="$compose_var"

    if [[ ${#TARGET_NODES[@]} -eq 0 ]]; then
        hosts_ref=("${API_HOSTS[@]}" "${WORKER_HOSTS[@]}")
        compose_ref=(
            "${API_COMPOSE_FILE}"
            "${WORKER_COMPOSE_FILE}"
            "${WORKER_COMPOSE_FILE}"
            "${WORKER_COMPOSE_FILE}"
        )
    else
        for node in "${TARGET_NODES[@]}"; do
            add_targets_for_node "$node" "$hosts_var" "$compose_var"
        done
    fi
}

run_remote_update() {
    local host="$1"
    local compose_file="$2"
    local skip_build="${3:-0}"
    echo ""
    echo "===== Updating ${host} using ${compose_file} ====="
    ssh "$host" bash <<EOF
set -euo pipefail
cd "${REMOTE_PATH}"
export HOSTNAME="$(hostname)"
if [[ -n "${SWITCH_BRANCH}" ]]; then
    git fetch origin "${SWITCH_BRANCH}"
    git switch "${SWITCH_BRANCH}"
fi
git pull --ff-only
if [[ -n "${SWITCH_BRANCH}" ]]; then
    exit 0
fi
if [[ "${compose_file}" == "${WORKER_COMPOSE_FILE}" ]]; then
    # Prefer ROCm 7.1.1 only if it is actually installed (not just an empty bind mount).
    if [[ -x /opt/rocm-7.1.1/bin/rocm-smi || -x /opt/rocm-7.1.1/bin/rocminfo ]]; then
        export PYTORCH_BASE="\${PYTORCH_BASE:-${PYTORCH_BASE_711}}"
    else
        export PYTORCH_BASE="\${PYTORCH_BASE:-${PYTORCH_BASE_70_DEFAULT}}"
    fi
fi
if [[ "${BUILD_ONLY}" -eq 1 ]]; then
    docker compose -f "${compose_file}" build ${BUILD_FLAG}
    exit 0
fi
if [[ "${RESET_EVERYTHING}" -eq 1 ]]; then
    echo "Resetting ${host}: docker compose down -v and purging shared storage (keeping stats)..."
    docker compose -f "${compose_file}" down -v
    docker container prune -f || true
    docker image prune -af || true
    docker system prune -a || true

    if [[ "${compose_file}" == "${API_COMPOSE_FILE}" ]]; then
        SHARED_PATH="${LOCAL_SHARED_PATH}"
        if [[ -d "\${SHARED_PATH}" ]]; then
            find "\${SHARED_PATH}" -mindepth 1 -maxdepth 1 -path "\${SHARED_PATH}/stats_apidoc2md" -o -type d -mmin +30 -print0 | xargs -0 rm -rf
        fi
    fi
    if [[ "${DOWN_ONLY}" -eq 1 ]]; then
        exit 0
    fi
elif [[ "${DOWN_ONLY}" -eq 1 ]]; then
    docker compose -f "${compose_file}" down
    docker container prune -f || true
    docker image prune -af || true
    exit 0
fi
if [[ "${DOWN_FIRST}" -eq 1 && "${RESET_EVERYTHING}" -ne 1 ]]; then
    docker compose -f "${compose_file}" down
    # Remove dangling images and stopped containers to free space, keep volumes
    docker container prune -f || true
    docker image prune -af || true
fi
if [[ "${UP_ONLY}" -eq 1 ]]; then
    docker compose -f "${compose_file}" up -d
else
    if [[ "${skip_build}" -ne 1 ]]; then
        docker compose -f "${compose_file}" build ${BUILD_FLAG}
    fi
    docker compose -f "${compose_file}" up -d
fi
EOF
}

run_remote_build_only() {
    local host="$1"
    local compose_file="$2"
    echo ""
    echo "===== Building ${host} using ${compose_file} (build-only) ====="
    ssh "$host" bash <<EOF
set -euo pipefail
cd "${REMOTE_PATH}"
export HOSTNAME="$(hostname)"
if [[ -n "${SWITCH_BRANCH}" ]]; then
    git fetch origin "${SWITCH_BRANCH}"
    git switch "${SWITCH_BRANCH}"
fi
git pull --ff-only
if [[ "${compose_file}" == "${WORKER_COMPOSE_FILE}" ]]; then
    if [[ -x /opt/rocm-7.1.1/bin/rocm-smi || -x /opt/rocm-7.1.1/bin/rocminfo ]]; then
        export PYTORCH_BASE="\${PYTORCH_BASE:-${PYTORCH_BASE_711}}"
    else
        export PYTORCH_BASE="\${PYTORCH_BASE:-${PYTORCH_BASE_70_DEFAULT}}"
    fi
fi
docker compose -f "${compose_file}" build ${BUILD_FLAG}
EOF
}

run_updates_batch() {
    local -n hosts_ref="$1"
    local -n compose_ref="$2"
    local skip_build="${3:-0}"
    if [[ ${#hosts_ref[@]} -eq 0 ]]; then
        return 0
    fi

    echo "Launching updates for: ${hosts_ref[*]}"
    local pids=()
    local hosts_in_progress=()

    for i in "${!hosts_ref[@]}"; do
        host="${hosts_ref[$i]}"
        compose_file="${compose_ref[$i]}"
        (
            run_remote_update "$host" "$compose_file" "$skip_build"
        ) &
        pids+=("$!")
        hosts_in_progress+=("$host")
    done

    local exit_code=0
    echo "Waiting for updates to complete..."
    for i in "${!pids[@]}"; do
        pid="${pids[$i]}"
        host="${hosts_in_progress[$i]}"
        if wait "$pid"; then
            echo "✅ ${host} update finished."
        else
            echo "❌ ${host} update failed." >&2
            exit_code=1
        fi
    done
    return $exit_code
}

run_build_batch() {
    local -n hosts_ref="$1"
    local -n compose_ref="$2"
    if [[ ${#hosts_ref[@]} -eq 0 ]]; then
        return 0
    fi

    echo "Launching build-only batch for: ${hosts_ref[*]}"
    local pids=()
    local hosts_in_progress=()

    for i in "${!hosts_ref[@]}"; do
        host="${hosts_ref[$i]}"
        compose_file="${compose_ref[$i]}"
        (
            run_remote_build_only "$host" "$compose_file"
        ) &
        pids+=("$!")
        hosts_in_progress+=("$host")
    done

    local exit_code=0
    echo "Waiting for build-only batch to complete..."
    for i in "${!pids[@]}"; do
        pid="${pids[$i]}"
        host="${hosts_in_progress[$i]}"
        if wait "$pid"; then
            echo "✅ ${host} build finished."
        else
            echo "❌ ${host} build failed." >&2
            exit_code=1
        fi
    done
    return $exit_code
}

declare -a TARGET_HOSTS=()
declare -a TARGET_COMPOSE_FILES=()
select_targets TARGET_HOSTS TARGET_COMPOSE_FILES

if [[ ${#TARGET_HOSTS[@]} -ne ${#TARGET_COMPOSE_FILES[@]} ]]; then
    echo "Internal error: host and compose file counts differ (${#TARGET_HOSTS[@]} hosts vs ${#TARGET_COMPOSE_FILES[@]} files)" >&2
    exit 1
fi

if [[ -n "${SWITCH_BRANCH}" ]]; then
    if ! run_updates_batch TARGET_HOSTS TARGET_COMPOSE_FILES 0; then
        exit 1
    fi
    echo ""
    echo "All hosts switched to branch ${SWITCH_BRANCH}."
    exit 0
fi

# Ensure API hosts finish before workers so workers are not taken down before the API is ready.
declare -a API_TARGET_HOSTS=()
declare -a API_TARGET_COMPOSES=()
declare -a WORKER_TARGET_HOSTS=()
declare -a WORKER_TARGET_COMPOSES=()

for i in "${!TARGET_HOSTS[@]}"; do
    host="${TARGET_HOSTS[$i]}"
    compose_file="${TARGET_COMPOSE_FILES[$i]}"
    if [[ "$compose_file" == "$API_COMPOSE_FILE" ]]; then
        API_TARGET_HOSTS+=("$host")
        API_TARGET_COMPOSES+=("$compose_file")
    else
        WORKER_TARGET_HOSTS+=("$host")
        WORKER_TARGET_COMPOSES+=("$compose_file")
    fi
done

# Optionally pre-build workers in parallel while the API updates, but avoid stopping/starting them until after the API is ready.
worker_prebuild_pid=""
worker_skip_build=0

# If no API targets were selected, just update workers immediately.
if [[ ${#API_TARGET_HOSTS[@]} -eq 0 ]]; then
    if ! run_updates_batch WORKER_TARGET_HOSTS WORKER_TARGET_COMPOSES 0; then
        exit 1
    fi
else
    if [[ ${#WORKER_TARGET_HOSTS[@]} -gt 0 && $UP_ONLY -eq 0 && $DOWN_ONLY -eq 0 ]]; then
        worker_skip_build=1
        echo "Starting worker prebuild batch in background..."
        ( run_build_batch WORKER_TARGET_HOSTS WORKER_TARGET_COMPOSES ) &
        worker_prebuild_pid=$!
    fi

    if ! run_updates_batch API_TARGET_HOSTS API_TARGET_COMPOSES 0; then
        exit 1
    fi

    if [[ -n "$worker_prebuild_pid" ]]; then
        echo "Waiting for worker prebuild batch (pid ${worker_prebuild_pid}) to finish..."
        if ! wait "$worker_prebuild_pid"; then
            echo "Worker build batch failed; aborting." >&2
            exit 1
        fi
    fi

    if ! run_updates_batch WORKER_TARGET_HOSTS WORKER_TARGET_COMPOSES "$worker_skip_build"; then
        exit 1
    fi
fi

echo ""
echo "All hosts updated."
