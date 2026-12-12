from typing import Any, Literal, Protocol, overload

if __package__ and "." in __package__:
    from ..log.log import logger
    from .celery_app import celery_app, configure_celery_app
    from .config import CeleryConfig
else:
    from log.log import logger
    from workers.celery_app import celery_app, configure_celery_app
    from workers.config import CeleryConfig


def _default_index_task() -> Any:
    if __package__ and "." in __package__:
        from .tasks import index_document_task
    else:
        from workers.tasks import index_document_task
    return index_document_task


class IndexingDispatchError(RuntimeError):
    """向异步任务队列投递文档索引任务失败时抛出的异常。"""


class IndexingDispatcher(Protocol):
    """文档异步切块与向量化任务投递抽象接口。"""

    def enqueue_document_indexing(self, document_id: int, target_version: int) -> str | None:
        """在文档事务提交后，将 (document_id, target_version) 投递到异步队列。"""


class CeleryIndexingDispatcher:
    """基于 Celery + Redis 的文档索引任务投递器。"""

    def __init__(
        self,
        config: CeleryConfig,
        *,
        task: Any = None,
    ) -> None:
        self._config = config
        self._task = task

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[False] = False) -> "CeleryIndexingDispatcher": ...

    @overload
    @classmethod
    def from_env(cls, *, optional: Literal[True]) -> "CeleryIndexingDispatcher | None": ...

    @classmethod
    def from_env(cls, *, optional: bool = False) -> "CeleryIndexingDispatcher | None":
        if optional:
            config = CeleryConfig.from_env(optional=True)
            if config is None:
                return None
        else:
            config = CeleryConfig.from_env(optional=False)

        configure_celery_app(celery_app, config)
        return cls(config)

    @property
    def config(self) -> CeleryConfig:
        return self._config

    @property
    def queue(self) -> str:
        return self._config.indexing_queue

    def enqueue_document_indexing(self, document_id: int, target_version: int) -> str | None:
        task = self._task if self._task is not None else _default_index_task()
        try:
            async_result = task.apply_async(
                kwargs={
                    "document_id": document_id,
                    "target_version": target_version,
                },
                queue=self._config.indexing_queue,
            )
        except Exception as exc:
            logger.error(
                "document_indexing_enqueue_failed",
                document_id=document_id,
                content_version=target_version,
                queue=self._config.indexing_queue,
                error=str(exc),
            )
            raise IndexingDispatchError(f"异步索引任务投递失败: {exc}") from exc

        task_id = str(async_result.id) if getattr(async_result, "id", None) else None
        logger.info(
            "document_indexing_enqueued",
            document_id=document_id,
            content_version=target_version,
            queue=self._config.indexing_queue,
            task_id=task_id,
        )
        return task_id
