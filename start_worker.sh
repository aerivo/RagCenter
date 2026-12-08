#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
venv_python="$project_dir/.venv/bin/python"

if [ ! -x "$venv_python" ]; then
    printf '找不到虚拟环境中的 Python：%s\n' "$venv_python" >&2
    exit 1
fi

queue="${CELERY_INDEXING_QUEUE:-ragcenter.indexing}"
concurrency="${CELERY_WORKER_CONCURRENCY:-4}"
pool="${CELERY_WORKER_POOL:-threads}"
loglevel="${CELERY_WORKER_LOGLEVEL:-info}"

cd -- "$project_dir"
exec "$venv_python" -m celery -A app.workers.celery_app:celery_app worker \
    --pool="$pool" \
    --concurrency="$concurrency" \
    --queues="$queue" \
    --loglevel="$loglevel"
