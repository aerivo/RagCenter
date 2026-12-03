from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from celery import Celery
from celery.signals import worker_process_init, worker_process_shutdown
from dotenv import load_dotenv

if __package__ and "." in __package__:
    from ..chunking import StructureChunker
    from ..log.log import configure_logging, logger
    from ..providers import DoubaoEmbeddingProvider, EmbeddingProvider
    from ..storage import Storage
    from .config import CeleryConfig
else:
    from chunking import StructureChunker
    from log.log import configure_logging, logger
    from providers import DoubaoEmbeddingProvider, EmbeddingProvider
    from storage import Storage
    from workers.config import CeleryConfig

_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


@dataclass
class WorkerRuntime:
    """每个 Worker 进程独立持有的资源，避免跨 fork 复用数据库连接或 HTTP 连接池。"""

    storage: Storage
    embedding_provider: EmbeddingProvider | None
    chunker: StructureChunker

    def close(self) -> None:
        if self.embedding_provider is not None:
            self.embedding_provider.close()


_runtime_lock = Lock()
_runtime: WorkerRuntime | None = None


def configure_celery_app(app: Celery, config: CeleryConfig) -> Celery:
    app.conf.update(
        broker_url=config.broker_url,
        result_backend=None,
        task_ignore_result=True,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        broker_connection_retry_on_startup=True,
        broker_transport_options={"visibility_timeout": config.visibility_timeout},
        task_default_queue=config.indexing_queue,
        task_always_eager=config.always_eager,
        task_eager_propagates=True,
        task_soft_time_limit=config.soft_time_limit,
        task_time_limit=config.time_limit,
    )
    return app


def create_celery_app(config: CeleryConfig | None = None) -> Celery:
    load_dotenv(_ENV_FILE, override=False)
    configure_logging()
    resolved_config = config or CeleryConfig.from_env(optional=False)
    app = Celery("ragcenter", include=["app.workers.tasks"])
    return configure_celery_app(app, resolved_config)


celery_app = create_celery_app()


def get_worker_runtime() -> WorkerRuntime:
    global _runtime
    if _runtime is not None:
        return _runtime

    with _runtime_lock:
        if _runtime is not None:
            return _runtime
        load_dotenv(_ENV_FILE, override=False)
        configure_logging()
        storage = Storage()
        storage.initialize()
        embedding_provider = DoubaoEmbeddingProvider.from_env(
            dimensions=storage.dimensions,
            optional=True,
        )
        chunker = StructureChunker.from_env()
        _runtime = WorkerRuntime(
            storage=storage,
            embedding_provider=embedding_provider,
            chunker=chunker,
        )
        logger.info(
            "celery_worker_runtime_initialized",
            dimensions=storage.dimensions,
            chunk_size=chunker.config.chunk_size,
            chunk_overlap=chunker.config.chunk_overlap,
            embedding_configured=embedding_provider is not None,
        )
        return _runtime


def reset_worker_runtime() -> None:
    global _runtime
    with _runtime_lock:
        if _runtime is not None:
            _runtime.close()
            _runtime = None


@worker_process_init.connect
def _on_worker_process_init(**_: object) -> None:
    # prefork 模式下子进程初始化时清理可能继承的引用，按需重新初始化资源
    reset_worker_runtime()
    get_worker_runtime()


@worker_process_shutdown.connect
def _on_worker_process_shutdown(**_: object) -> None:
    reset_worker_runtime()
