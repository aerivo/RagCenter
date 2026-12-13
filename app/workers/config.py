import os
from dataclasses import dataclass
from typing import Literal, overload

DEFAULT_CELERY_BROKER_URL = "redis://127.0.0.1:6379/0"
DEFAULT_INDEXING_QUEUE = "ragcenter.indexing"
DEFAULT_INDEXING_MAX_RETRIES = 5
DEFAULT_INDEXING_RETRY_BACKOFF_BASE = 5
DEFAULT_INDEXING_RETRY_BACKOFF_MAX = 300
DEFAULT_INDEXING_SOFT_TIME_LIMIT = 300
DEFAULT_INDEXING_TIME_LIMIT = 360
DEFAULT_BROKER_VISIBILITY_TIMEOUT = 3600


def _parse_bool_env(raw: str | None, *, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"无效的布尔环境变量值: {raw}")


@dataclass(frozen=True)
class CeleryConfig:
    """Celery + Redis 异步索引任务配置。"""

    broker_url: str = DEFAULT_CELERY_BROKER_URL
    indexing_queue: str = DEFAULT_INDEXING_QUEUE
    always_eager: bool = False
    max_retries: int = DEFAULT_INDEXING_MAX_RETRIES
    retry_backoff_base: int = DEFAULT_INDEXING_RETRY_BACKOFF_BASE
    retry_backoff_max: int = DEFAULT_INDEXING_RETRY_BACKOFF_MAX
    soft_time_limit: int = DEFAULT_INDEXING_SOFT_TIME_LIMIT
    time_limit: int = DEFAULT_INDEXING_TIME_LIMIT
    rate_limit: str | None = None
    visibility_timeout: int = DEFAULT_BROKER_VISIBILITY_TIMEOUT
    index_bm25_only: bool = False

    def __post_init__(self) -> None:
        broker_url = self.broker_url.strip()
        indexing_queue = self.indexing_queue.strip()
        rate_limit = self.rate_limit.strip() if self.rate_limit else None
        if not broker_url:
            raise ValueError("CELERY_BROKER_URL / RAGCENTER_REDIS_URL 不能为空")
        if not indexing_queue:
            raise ValueError("CELERY_INDEXING_QUEUE 不能为空")
        if self.max_retries < 0:
            raise ValueError("CELERY_INDEXING_MAX_RETRIES 不能小于 0")
        if self.retry_backoff_base < 1:
            raise ValueError("CELERY_INDEXING_RETRY_BACKOFF_BASE 必须为正整数")
        if self.retry_backoff_max < self.retry_backoff_base:
            raise ValueError("CELERY_INDEXING_RETRY_BACKOFF_MAX 不能小于退避基准值")
        if self.soft_time_limit < 1 or self.time_limit < self.soft_time_limit:
            raise ValueError("CELERY_INDEXING_TIME_LIMIT 必须大于等于 CELERY_INDEXING_SOFT_TIME_LIMIT")
        if self.visibility_timeout < 60:
            raise ValueError("CELERY_BROKER_VISIBILITY_TIMEOUT 至少为 60 秒")

        object.__setattr__(self, "broker_url", broker_url)
        object.__setattr__(self, "indexing_queue", indexing_queue)
        object.__setattr__(self, "rate_limit", rate_limit or None)

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[False] = False) -> "CeleryConfig": ...

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[True]) -> "CeleryConfig | None": ...

    @classmethod
    def from_env(cls, *, optional: bool = False) -> "CeleryConfig | None":
        raw_broker = (
            os.environ.get("CELERY_BROKER_URL")
            or os.environ.get("RAGCENTER_REDIS_URL")
            or ""
        ).strip()
        always_eager = _parse_bool_env(os.environ.get("CELERY_TASK_ALWAYS_EAGER"), default=False)

        if not raw_broker and not always_eager and optional:
            return None

        broker_url = raw_broker or DEFAULT_CELERY_BROKER_URL
        indexing_queue = (os.environ.get("CELERY_INDEXING_QUEUE") or DEFAULT_INDEXING_QUEUE).strip()
        max_retries = int(
            os.environ.get("CELERY_INDEXING_MAX_RETRIES") or DEFAULT_INDEXING_MAX_RETRIES
        )
        retry_backoff_base = int(
            os.environ.get("CELERY_INDEXING_RETRY_BACKOFF_BASE")
            or DEFAULT_INDEXING_RETRY_BACKOFF_BASE
        )
        retry_backoff_max = int(
            os.environ.get("CELERY_INDEXING_RETRY_BACKOFF_MAX")
            or DEFAULT_INDEXING_RETRY_BACKOFF_MAX
        )
        soft_time_limit = int(
            os.environ.get("CELERY_INDEXING_SOFT_TIME_LIMIT") or DEFAULT_INDEXING_SOFT_TIME_LIMIT
        )
        time_limit = int(
            os.environ.get("CELERY_INDEXING_TIME_LIMIT") or DEFAULT_INDEXING_TIME_LIMIT
        )
        rate_limit = (os.environ.get("CELERY_INDEXING_RATE_LIMIT") or "").strip() or None
        visibility_timeout = int(
            os.environ.get("CELERY_BROKER_VISIBILITY_TIMEOUT")
            or DEFAULT_BROKER_VISIBILITY_TIMEOUT
        )

        return cls(
            broker_url=broker_url,
            indexing_queue=indexing_queue,
            always_eager=always_eager,
            max_retries=max_retries,
            retry_backoff_base=retry_backoff_base,
            retry_backoff_max=retry_backoff_max,
            soft_time_limit=soft_time_limit,
            time_limit=time_limit,
            rate_limit=rate_limit,
            visibility_timeout=visibility_timeout,
            index_bm25_only=_parse_bool_env(os.environ.get("RAGCENTER_INDEX_BM25_ONLY")),
        )
