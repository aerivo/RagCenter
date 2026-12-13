from dataclasses import dataclass
from time import perf_counter
from typing import Literal

if __package__ and "." in __package__:
    from ..chunking import StructureChunker
    from ..log.log import logger
    from ..providers import EmbeddingProvider, ProviderError
    from ..storage import ChunkInput, Storage
else:
    from chunking import StructureChunker
    from log.log import logger
    from providers import EmbeddingProvider, ProviderError
    from storage import ChunkInput, Storage


class NonRetryableIndexingError(RuntimeError):
    """不可通过重试恢复的索引异常（如文档无有效正文、配置缺失等）。"""


@dataclass(frozen=True)
class IndexingResult:
    """单次文档切块与向量化执行结果。"""

    document_id: int
    content_version: int
    status: Literal["ready", "skipped", "failed"]
    chunk_count: int = 0
    reason: str | None = None


def record_indexing_failure(
    storage: Storage,
    *,
    document_id: int,
    target_version: int,
    error: str,
) -> bool:
    """在文档版本仍匹配时记录索引失败状态，避免旧任务覆盖新版本状态。"""
    with storage.transaction() as repo:
        updated = repo.mark_document_index_failed(document_id, target_version, error)
    logger.error(
        "document_indexing_failed",
        document_id=document_id,
        content_version=target_version,
        updated=updated,
        error=error,
    )
    return updated


def index_document(
    storage: Storage,
    embedding_provider: EmbeddingProvider | None,
    *,
    document_id: int,
    target_version: int | None = None,
    chunker: StructureChunker | None = None,
) -> IndexingResult:
    """执行文档切块、可选向量化与原子落库。显式传入 None 时仅构建关键词索引。

    关键设计：
    1. 仅在短事务内读取原文并推进状态为 indexing，不跨 Embedding 网络请求持有数据库事务；
    2. 写入 chunks 前在行锁内二次核对 content_version，防止旧版本异步任务覆盖新版本索引；
    3. ProviderError 等外部网络/接口异常向上抛出，交由 Celery 执行退避重试。
    """
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")
    if target_version is not None and target_version < 1:
        raise ValueError("target_version 必须为正整数")

    started = perf_counter()

    # 1. 短事务校验版本并标记为 indexing
    with storage.transaction() as repo:
        if target_version is None:
            existing = repo.get_document(document_id)
            if existing is None:
                logger.info(
                    "document_indexing_skipped",
                    document_id=document_id,
                    reason="document_not_found",
                )
                return IndexingResult(
                    document_id=document_id,
                    content_version=0,
                    status="skipped",
                    reason="document_not_found",
                )
            effective_version = int(existing.get("content_version") or 1)
        else:
            effective_version = target_version

        doc = repo.mark_document_indexing(document_id, effective_version)
        if doc is None:
            current = repo.get_document(document_id)
            reason = "document_not_found" if current is None else "stale_version"
            logger.info(
                "document_indexing_skipped",
                document_id=document_id,
                target_version=effective_version,
                current_version=current.get("content_version") if current else None,
                reason=reason,
            )
            return IndexingResult(
                document_id=document_id,
                content_version=effective_version,
                status="skipped",
                reason=reason,
            )

    # 2. 事务外执行本地切块 + 外部 Embedding 网络请求
    resolved_chunker = chunker or StructureChunker.from_env()
    chunks = resolved_chunker.chunk(
        blocks=doc.get("blocks"),
        content=doc.get("content"),
    )
    if not chunks:
        raise NonRetryableIndexingError(f"文档未提取到可切分的有效正文内容: document_id={document_id}")

    if embedding_provider is None:
        chunk_inputs = [ChunkInput(content=item.content) for item in chunks]
    else:
        vectors = embedding_provider.embed_texts([item.content for item in chunks])
        if len(vectors) != len(chunks):
            raise ProviderError(
                f"Embedding 返回向量数量与分块数量不一致: expected={len(chunks)}, actual={len(vectors)}"
            )
        chunk_inputs = [
            ChunkInput(content=item.content, embedding=vector)
            for item, vector in zip(chunks, vectors, strict=True)
        ]

    # 3. 事务内行锁复核版本，原子替换 chunks 并更新 index_status = 'ready'
    with storage.transaction() as repo:
        committed = repo.complete_document_indexing(
            document_id,
            effective_version,
            chunk_inputs,
        )

    duration_ms = round((perf_counter() - started) * 1000, 2)
    if not committed:
        logger.info(
            "document_indexing_discarded_stale",
            document_id=document_id,
            content_version=effective_version,
            chunk_count=len(chunk_inputs),
            duration_ms=duration_ms,
        )
        return IndexingResult(
            document_id=document_id,
            content_version=effective_version,
            status="skipped",
            reason="stale_version",
        )

    logger.info(
        "document_indexing_completed",
        bm25_only=embedding_provider is None,
        document_id=document_id,
        content_version=effective_version,
        chunk_count=len(chunk_inputs),
        duration_ms=duration_ms,
    )
    return IndexingResult(
        document_id=document_id,
        content_version=effective_version,
        status="ready",
        chunk_count=len(chunk_inputs),
    )
