#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
venv_python="$project_dir/.venv/bin/python"

if [ ! -x "$venv_python" ]; then
    printf '找不到虚拟环境中的 Python：%s\n' "$venv_python" >&2
    exit 1
fi

mode="${1:-all}"
pg_container="${RAGCENTER_PG_CONTAINER:-ragcenter-pg}"
redis_container="${RAGCENTER_REDIS_CONTAINER:-ragcenter-redis}"
queue="${CELERY_INDEXING_QUEUE:-ragcenter.indexing}"
concurrency="${CELERY_WORKER_CONCURRENCY:-4}"
pool="${CELERY_WORKER_POOL:-threads}"
loglevel="${CELERY_WORKER_LOGLEVEL:-info}"

ensure_docker() {
    if [ "${RAGCENTER_SKIP_DOCKER:-0}" = "1" ]; then
        return 1
    fi

    if ! command -v docker >/dev/null 2>&1; then
        printf '未找到 docker 命令，跳过容器检查（请确保 PostgreSQL / Redis 已启动）\n' >&2
        return 1
    fi

    if docker info >/dev/null 2>&1; then
        return 0
    fi

    if command -v colima >/dev/null 2>&1; then
        printf 'Docker 未就绪，正在自动启动 Colima...\n'
        colima start
    fi

    if ! docker info >/dev/null 2>&1; then
        printf '无法连接 Docker Daemon，请先启动 Colima 或 Docker Desktop\n' >&2
        exit 1
    fi
}

ensure_container_running() {
    name="$1"
    if ! docker container inspect "$name" >/dev/null 2>&1; then
        printf '未找到 Docker 容器 %s，请先创建或设置 RAGCENTER_SKIP_DOCKER=1 跳过容器检查\n' "$name" >&2
        return 1
    fi

    running="$(docker inspect -f '{{.State.Running}}' "$name" 2>/dev/null || echo false)"
    if [ "$running" != "true" ]; then
        printf '正在启动容器 %s...\n' "$name"
        docker start "$name" >/dev/null
    fi
}

wait_for_pg() {
    name="$1"
    retries=30
    while [ "$retries" -gt 0 ]; do
        if docker exec "$name" pg_isready >/dev/null 2>&1; then
            return 0
        fi
        retries=$((retries - 1))
        sleep 1
    done
    printf '等待 PostgreSQL 容器 %s 就绪超时\n' "$name" >&2
    exit 1
}

wait_for_redis() {
    name="$1"
    retries=15
    while [ "$retries" -gt 0 ]; do
        if [ "$(docker exec "$name" redis-cli ping 2>/dev/null || true)" = "PONG" ]; then
            return 0
        fi
        retries=$((retries - 1))
        sleep 1
    done
    printf '等待 Redis 容器 %s 就绪超时\n' "$name" >&2
    exit 1
}

start_infra() {
    if ! ensure_docker; then
        return 0
    fi

    if ensure_container_running "$pg_container"; then
        wait_for_pg "$pg_container"
        printf 'PostgreSQL (%s) 已就绪\n' "$pg_container"
    fi

    if ensure_container_running "$redis_container"; then
        wait_for_redis "$redis_container"
        printf 'Redis (%s) 已就绪\n' "$redis_container"
    fi
}

cd -- "$project_dir"

case "$mode" in
    infra)
        start_infra
        ;;
    api)
        start_infra
        exec "$venv_python" -m app.main
        ;;
    worker)
        start_infra
        exec "$venv_python" -m celery -A app.workers.celery_app:celery_app worker \
            --pool="$pool" \
            --concurrency="$concurrency" \
            --queues="$queue" \
            --loglevel="$loglevel"
        ;;
    all)
        start_infra
        worker_pid=""
        cleanup() {
            if [ -n "$worker_pid" ] && kill -0 "$worker_pid" 2>/dev/null; then
                printf '\n正在停止 Celery Worker (PID %s)...\n' "$worker_pid"
                kill -TERM "$worker_pid" 2>/dev/null || true
                wait "$worker_pid" 2>/dev/null || true
            fi
        }
        trap cleanup EXIT INT TERM

        printf '正在启动 Celery Worker (queue=%s, pool=%s, concurrency=%s)...\n' "$queue" "$pool" "$concurrency"
        "$venv_python" -m celery -A app.workers.celery_app:celery_app worker \
            --pool="$pool" \
            --concurrency="$concurrency" \
            --queues="$queue" \
            --loglevel="$loglevel" &
        worker_pid=$!

        printf '正在启动 RagCenter API 服务 (http://127.0.0.1:8000)...\n'
        "$venv_python" -m app.main
        ;;
    *)
        printf '用法：%s [all|api|worker|infra]\n' "$0" >&2
        exit 2
        ;;
esac
