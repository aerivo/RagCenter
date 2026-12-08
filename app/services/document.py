from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

if __package__ and "." in __package__:
    from ..feishu import AccessMode, FeishuAuthContext
    from ..log.log import logger
    from ..parsers import FeishuDocumentParser
    from ..storage import IndexStatus, Storage
    from ..workers.dispatcher import IndexingDispatcher, IndexingDispatchError
    from .indexing import record_indexing_failure
else:
    from feishu import AccessMode, FeishuAuthContext
    from log.log import logger
    from parsers import FeishuDocumentParser
    from services.indexing import record_indexing_failure
    from storage import IndexStatus, Storage
    from workers.dispatcher import IndexingDispatcher, IndexingDispatchError


class KnowledgeBaseNotFoundError(LookupError):
    """目标知识库不存在时抛出的异常。"""


class DocumentNotFoundError(LookupError):
    """目标文档不存在时抛出的异常。"""


@dataclass(frozen=True)
class DocumentRecord:
    """已入库文档的领域记录，包含原文、轻量结构块及异步索引状态。"""

    id: int
    knowledge_base_id: int
    filename: str
    source_uri: str | None
    media_type: str | None
    size_bytes: int | None
    content: str | None
    blocks: tuple[dict[str, Any], ...]
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None
    revision_id: int | None
    created_at: datetime
    updated_at: datetime
    created: bool
    content_version: int = 1
    index_status: IndexStatus = "pending"
    indexed_version: int | None = None
    index_error: str | None = None
    indexed_at: datetime | None = None
    chunk_count: int = 0
    task_id: str | None = None
    warnings: tuple[str, ...] = ()


def _to_document_record(
    row: dict[str, Any],
    *,
    created: bool,
    warnings: tuple[str, ...] = (),
    chunk_count: int = 0,
    task_id: str | None = None,
) -> DocumentRecord:
    raw_blocks = row.get("blocks") or []
    return DocumentRecord(
        id=row["id"],
        knowledge_base_id=row["knowledge_base_id"],
        filename=row["filename"],
        source_uri=row.get("source_uri"),
        media_type=row.get("media_type"),
        size_bytes=row.get("size_bytes"),
        content=row.get("content"),
        blocks=tuple(dict(block) for block in raw_blocks),
        access_mode=row.get("access_mode", "public"),
        external_doc_token=row.get("external_doc_token"),
        external_doc_type=row.get("external_doc_type"),
        wiki_node_token=row.get("wiki_node_token"),
        wiki_space_id=row.get("wiki_space_id"),
        revision_id=row.get("revision_id"),
        created_at=row["created_at"],
        updated_at=row.get("updated_at") or row["created_at"],
        created=created,
        content_version=int(row.get("content_version") or 1),
        index_status=row.get("index_status") or "pending",
        indexed_version=row.get("indexed_version"),
        index_error=row.get("index_error"),
        indexed_at=row.get("indexed_at"),
        chunk_count=chunk_count,
        task_id=task_id,
        warnings=warnings,
    )


def ingest_feishu_document(
    storage: Storage,
    parser: FeishuDocumentParser,
    *,
    knowledge_base_id: int,
    url: str,
    auth: FeishuAuthContext | None = None,
    dispatcher: IndexingDispatcher | None = None,
) -> DocumentRecord:
    """编排飞书文档入库：校验知识库 -> 解析飞书文档 -> 落库 documents -> 提交后投递异步切块向量化任务。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    cleaned_url = url.strip()
    if not cleaned_url:
        raise ValueError("飞书文档链接不能为空")

    resolved_auth = auth or FeishuAuthContext.app()

    # 1. 先校验知识库存在性，避免在无效知识库上浪费飞书 API 调用，也不跨网络 I/O 持有数据库事务
    with storage.transaction() as repo:
        if repo.get_knowledge_base(knowledge_base_id) is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")

    # 2. 在数据库事务外执行飞书文档解析（获取规范化 Markdown 原文与轻量结构块）
    parsed = parser.parse(cleaned_url, auth=resolved_auth)

    # 3. 事务内幂等写入 documents 表（同知识库内按 external_doc_token 更新或新建，置为 pending）
    with storage.transaction() as repo:
        if repo.get_knowledge_base(knowledge_base_id) is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")

        existing = repo.get_document_by_external_token(knowledge_base_id, parsed.document_id)
        if existing is None:
            doc_id = repo.create_document(
                knowledge_base_id,
                parsed.title,
                source_uri=parsed.source_url,
                media_type=parsed.media_type,
                size_bytes=parsed.size_bytes,
                content=parsed.content,
                blocks=parsed.blocks,
                access_mode=parsed.access_mode,
                external_doc_token=parsed.document_id,
                external_doc_type=parsed.external_doc_type,
                wiki_node_token=parsed.wiki_node_token,
                wiki_space_id=parsed.wiki_space_id,
                revision_id=parsed.revision_id,
                index_status="pending",
            )
            created = True
        else:
            doc_id = existing["id"]
            repo.update_document(
                doc_id,
                filename=parsed.title,
                source_uri=parsed.source_url,
                media_type=parsed.media_type,
                size_bytes=parsed.size_bytes,
                content=parsed.content,
                blocks=parsed.blocks,
                access_mode=parsed.access_mode,
                external_doc_token=parsed.document_id,
                external_doc_type=parsed.external_doc_type,
                wiki_node_token=parsed.wiki_node_token,
                wiki_space_id=parsed.wiki_space_id,
                revision_id=parsed.revision_id,
                index_status="pending",
                index_error=None,
                bump_content_version=True,
            )
            created = False

        row = repo.get_document(doc_id)

    if row is None:
        logger.error(
            "document_readback_failed",
            document_id=doc_id,
            knowledge_base_id=knowledge_base_id,
        )
        raise RuntimeError(f"文档入库后未能读取记录: id={doc_id}")

    record = _to_document_record(row, created=created, warnings=parsed.warnings)

    # 4. 事务已 COMMIT，安全投递轻量异步索引任务 (document_id, content_version)
    if dispatcher is not None:
        try:
            task_id = dispatcher.enqueue_document_indexing(record.id, record.content_version)
        except Exception as exc:
            error_msg = str(exc)
            record_indexing_failure(
                storage,
                document_id=record.id,
                target_version=record.content_version,
                error=error_msg,
            )
            record = replace(
                record,
                index_status="failed",
                index_error=error_msg,
                warnings=(
                    *record.warnings,
                    "文档原文已入库，但异步索引任务投递失败，请稍后调用 reindex 接口重试",
                ),
            )
        else:
            record = replace(record, task_id=task_id)

    logger.info(
        "feishu_document_ingested",
        document_id=record.id,
        knowledge_base_id=record.knowledge_base_id,
        external_doc_token=record.external_doc_token,
        access_mode=record.access_mode,
        revision_id=record.revision_id,
        content_version=record.content_version,
        index_status=record.index_status,
        task_id=record.task_id,
        block_count=len(record.blocks),
        size_bytes=record.size_bytes,
        created=record.created,
        warning_count=len(record.warnings),
    )
    return record


def get_document_detail(storage: Storage, document_id: int) -> DocumentRecord:
    """查询单个文档元数据与切块/向量化索引状态。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")

    with storage.transaction() as repo:
        row = repo.get_document(document_id)
        if row is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        chunk_count = repo.count_chunks(document_id)

    return _to_document_record(row, created=False, chunk_count=chunk_count)


def trigger_document_reindex(
    storage: Storage,
    dispatcher: IndexingDispatcher,
    document_id: int,
) -> DocumentRecord:
    """重置文档索引状态并递增版本号，在提交后重新投递异步切块向量化任务。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")

    with storage.transaction() as repo:
        row = repo.mark_document_index_pending(document_id, bump_content_version=True)
        if row is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        chunk_count = repo.count_chunks(document_id)

    record = _to_document_record(row, created=False, chunk_count=chunk_count)

    try:
        task_id = dispatcher.enqueue_document_indexing(record.id, record.content_version)
    except Exception as exc:
        record_indexing_failure(
            storage,
            document_id=record.id,
            target_version=record.content_version,
            error=str(exc),
        )
        if isinstance(exc, IndexingDispatchError):
            raise
        raise IndexingDispatchError(f"异步索引任务投递失败: {exc}") from exc

    logger.info(
        "document_reindex_triggered",
        document_id=record.id,
        knowledge_base_id=record.knowledge_base_id,
        content_version=record.content_version,
        task_id=task_id,
    )
    return replace(record, task_id=task_id)
