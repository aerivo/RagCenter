import random
from typing import Any

import psycopg
from celery.exceptions import SoftTimeLimitExceeded

if __package__ and "." in __package__:
    from ..log.log import logger
    from ..providers import ProviderError
    from ..services.indexing import (
        NonRetryableIndexingError,
        index_document,
        record_indexing_failure,
    )
    from .celery_app import celery_app, get_worker_runtime
    from .config import CeleryConfig
else:
    from log.log import logger
    from providers import ProviderError
    from services.indexing import (
        NonRetryableIndexingError,
        index_document,
        record_indexing_failure,
    )
    from workers.celery_app import celery_app, get_worker_runtime
    from workers.config import CeleryConfig

_TASK_CONFIG = CeleryConfig.from_env(optional=False)
_RETRYABLE_ERRORS = (ProviderError, psycopg.OperationalError, SoftTimeLimitExceeded)


def _compute_retry_countdown(retries: int, config: CeleryConfig) -> int:
    base = min(config.retry_backoff_base * (2**retries), config.retry_backoff_max)
    jitter = random.randint(0, max(1, min(5, base // 4)))
    return int(base + jitter)


@celery_app.task(
    name="ragcenter.index_document",
    bind=True,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=_TASK_CONFIG.soft_time_limit,
    time_limit=_TASK_CONFIG.time_limit,
    rate_limit=_TASK_CONFIG.rate_limit,
)
def index_document_task(
    self: Any,
    document_id: int,
    target_version: int,
) -> dict[str, Any]:
    """异步执行单篇文档的切块、可选向量化与分块入库。

    仅传递 document_id 与 target_version，正文与结构块由 Worker 从 PostgreSQL 读取。
    """
    runtime = get_worker_runtime()
    config = CeleryConfig.from_env(optional=False)

    # Only an explicit keyword-only deployment may skip embedding. Missing
    # credentials or provider failures must not silently erase dense vectors.
    if runtime.embedding_provider is None and not config.index_bm25_only:
        message = "Embedding Provider 未配置，请先在 .env 中设置 DOUBAO_EMBEDDING_API_KEY 与 DOUBAO_EMBEDDING_MODEL"
        record_indexing_failure(
            runtime.storage,
            document_id=document_id,
            target_version=target_version,
            error=message,
        )
        raise NonRetryableIndexingError(message)

    try:
        result = index_document(
            runtime.storage,
            None if config.index_bm25_only else runtime.embedding_provider,
            document_id=document_id,
            target_version=target_version,
            chunker=runtime.chunker,
        )
        return {
            "document_id": result.document_id,
            "content_version": result.content_version,
            "status": result.status,
            "chunk_count": result.chunk_count,
            "reason": result.reason,
        }
    except _RETRYABLE_ERRORS as exc:
        retries = int(getattr(self.request, "retries", 0))
        if retries < config.max_retries:
            countdown = _compute_retry_countdown(retries, config)
            logger.warning(
                "document_indexing_retry_scheduled",
                document_id=document_id,
                content_version=target_version,
                retries=retries + 1,
                max_retries=config.max_retries,
                countdown_seconds=countdown,
                error=str(exc),
            )
            raise self.retry(exc=exc, countdown=countdown, max_retries=config.max_retries)

        record_indexing_failure(
            runtime.storage,
            document_id=document_id,
            target_version=target_version,
            error=f"重试 {config.max_retries} 次后仍失败: {exc}",
        )
        raise
    except Exception as exc:
        record_indexing_failure(
            runtime.storage,
            document_id=document_id,
            target_version=target_version,
            error=str(exc),
        )
        raise


@celery_app.task(
    name="ragcenter.requeue_stale_pending_documents",
    ignore_result=True,
)
def requeue_stale_pending_documents_task(
    older_than_seconds: int = 300,
    limit: int = 100,
) -> int:
    """兜底扫表任务：将超时停留在 pending 状态的文档重新投递到索引队列。"""
    runtime = get_worker_runtime()
    config = CeleryConfig.from_env(optional=False)

    with runtime.storage.transaction() as repo:
        stale_docs = repo.list_stale_pending_documents(
            older_than_seconds=older_than_seconds,
            limit=limit,
        )

    enqueued = 0
    for row in stale_docs:
        index_document_task.apply_async(
            kwargs={
                "document_id": int(row["id"]),
                "target_version": int(row["content_version"]),
            },
            queue=config.indexing_queue,
        )
        enqueued += 1

    if enqueued:
        logger.info(
            "stale_pending_documents_requeued",
            count=enqueued,
            older_than_seconds=older_than_seconds,
        )
    return enqueued
