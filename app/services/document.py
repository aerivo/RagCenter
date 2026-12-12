import inspect
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from ..feishu import AccessMode, FeishuAuthContext
    from ..log.log import logger
    from ..parsers import FeishuDocumentParser
    from ..storage import IndexStatus, Storage
    from ..workers.dispatcher import IndexingDispatcher, IndexingDispatchError
    from .indexing import record_indexing_failure
    from .knowledge_base import KnowledgeBaseNotFoundError
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from feishu import AccessMode, FeishuAuthContext
    from log.log import logger
    from parsers import FeishuDocumentParser
    from services.indexing import record_indexing_failure
    from services.knowledge_base import KnowledgeBaseNotFoundError
    from storage import IndexStatus, Storage
    from workers.dispatcher import IndexingDispatcher, IndexingDispatchError


class DocumentNotFoundError(LookupError):
    """目标文档不存在时抛出的异常。"""


DEFAULT_DOCUMENT_LIST_LIMIT = 50
MAX_DOCUMENT_LIST_LIMIT = 200
DEFAULT_CHUNK_LIST_LIMIT = 100
MAX_CHUNK_LIST_LIMIT = 500


@dataclass(frozen=True)
class ChunkSummary:
    """文档分块轻量视图（不含高维向量数组）。"""

    id: int
    document_id: int
    chunk_index: int
    content: str
    has_embedding: bool


@dataclass(frozen=True)
class DocumentListResult:
    """知识库下文档列表查询结果。"""

    knowledge_base_id: int
    total: int
    limit: int
    offset: int
    items: tuple["DocumentRecord", ...]


@dataclass(frozen=True)
class DocumentChunksResult:
    """单篇文档分块分页查询结果。"""

    document_id: int
    knowledge_base_id: int
    total: int
    limit: int
    offset: int
    items: tuple[ChunkSummary, ...]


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


def _parser_accepts_resolved_hook(parser: Any) -> bool:
    try:
        signature = inspect.signature(parser.parse)
    except (TypeError, ValueError):
        return False
    return "on_document_resolved" in signature.parameters


def ingest_feishu_document(
    storage: Storage,
    parser: FeishuDocumentParser,
    *,
    knowledge_base_id: int,
    url: str,
    auth: FeishuAuthContext | None = None,
    dispatcher: IndexingDispatcher | None = None,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> DocumentRecord:
    """编排飞书文档入库：身份解析 -> KB 写权限校验 -> 外部文档读权限与解析 -> 落库 -> 提交后投递异步索引任务。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    cleaned_url = url.strip()
    if not cleaned_url:
        raise ValueError("飞书文档链接不能为空")

    resolved_auth = auth or FeishuAuthContext.app()
    effective_subject = subject or AccessSubject(
        feishu_user_access_token=resolved_auth.user_access_token,
    )
    if (
        resolved_auth.user_access_token is not None
        and effective_subject.feishu_user_access_token is None
    ):
        effective_subject = AccessSubject(
            user_id=effective_subject.user_id,
            feishu_user_access_token=resolved_auth.user_access_token,
        )

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(effective_subject)

    # 1. 先校验知识库存在性与写权限，避免在无效或无权知识库上浪费飞书 API 调用
    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="write",
            subject=resolved_subject,
        )

    # 2. 在数据库事务外执行外部文档读权限前置校验 + 飞书文档解析
    should_precheck_external = resolved_auth.mode == "user" and authorizer is not None
    if should_precheck_external:
        def _verify_external_read(doc_token: str, doc_type: str) -> None:
            assert authorizer is not None
            authorizer.authorize_external_document_read(
                doc_token=doc_token,
                doc_type=doc_type,
                subject=resolved_subject,
            )

        if _parser_accepts_resolved_hook(parser):
            parsed = parser.parse(
                cleaned_url,
                auth=resolved_auth,
                on_document_resolved=_verify_external_read,
            )
        else:
            parsed = parser.parse(cleaned_url, auth=resolved_auth)
            _verify_external_read(parsed.document_id, parsed.external_doc_type)
    else:
        parsed = parser.parse(cleaned_url, auth=resolved_auth)

    # 3. 事务内幂等写入 documents 表（同知识库内按 external_doc_token 更新或新建，置为 pending）
    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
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


def get_document_detail(
    storage: Storage,
    document_id: int,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> DocumentRecord:
    """查询单个文档元数据与切块/向量化索引状态（执行 KB 读权限 + 文档级读权限校验）。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        row = repo.get_document(document_id)
        if row is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        kb_row = repo.get_knowledge_base(row["knowledge_base_id"])
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={row['knowledge_base_id']}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="read",
            subject=resolved_subject,
        )
        chunk_count = repo.count_chunks(document_id)

    # 在数据库事务外执行文档级读权限校验（feishu_acl 会调用飞书接口）
    resource = DocumentResource(
        access_mode=row.get("access_mode", "public"),
        doc_token=row.get("external_doc_token"),
        doc_type=row.get("external_doc_type") or "docx",
    )
    effective_authorizer.authorize_document_resource_read(resource, resolved_subject)

    return _to_document_record(row, created=False, chunk_count=chunk_count)


def trigger_document_reindex(
    storage: Storage,
    dispatcher: IndexingDispatcher,
    document_id: int,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> DocumentRecord:
    """重置文档索引状态并递增版本号，在提交后重新投递异步切块向量化任务（执行 KB 写权限校验）。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        existing = repo.get_document(document_id)
        if existing is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        kb_row = repo.get_knowledge_base(existing["knowledge_base_id"])
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={existing['knowledge_base_id']}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="write",
            subject=resolved_subject,
        )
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


def list_documents(
    storage: Storage,
    knowledge_base_id: int,
    *,
    index_status: IndexStatus | None = None,
    limit: int = DEFAULT_DOCUMENT_LIST_LIMIT,
    offset: int = 0,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> DocumentListResult:
    """分页查询知识库下当前用户可见的文档列表（支持按 index_status 筛选并执行双层 ACL 过滤）。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")
    if not 1 <= limit <= MAX_DOCUMENT_LIST_LIMIT:
        raise ValueError(f"limit 必须在 1 到 {MAX_DOCUMENT_LIST_LIMIT} 之间")
    if offset < 0:
        raise ValueError("offset 不能为负数")
    if index_status is not None and index_status not in ("pending", "indexing", "ready", "failed"):
        raise ValueError("index_status 仅支持 pending、indexing、ready 或 failed")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="read",
            subject=resolved_subject,
        )
        only_public = not effective_authorizer.can_access_restricted_documents(resolved_subject)
        raw_rows = repo.list_documents(
            knowledge_base_id,
            index_status=index_status,
            only_public=only_public,
        )

    # 在事务外执行文档级 ACL 批量过滤，避免泄露无权访问的 feishu_acl 文档元数据
    resources = [
        DocumentResource(
            access_mode=str(row.get("access_mode") or "public"),  # type: ignore[arg-type]
            doc_token=row.get("external_doc_token"),
            doc_type=str(row.get("external_doc_type") or "docx"),
        )
        for row in raw_rows
    ]
    readable_mask = effective_authorizer.filter_readable_documents(resources, resolved_subject)
    readable_rows = [
        row for row, allowed in zip(raw_rows, readable_mask, strict=True) if allowed
    ]

    total = len(readable_rows)
    page_rows = readable_rows[offset : offset + limit]

    chunk_counts: dict[int, int] = {}
    if page_rows:
        page_doc_ids = [int(row["id"]) for row in page_rows]
        with storage.transaction() as repo:
            chunk_counts = repo.count_chunks_by_document_ids(page_doc_ids)

    items = tuple(
        _to_document_record(
            row,
            created=False,
            chunk_count=chunk_counts.get(int(row["id"]), 0),
        )
        for row in page_rows
    )
    return DocumentListResult(
        knowledge_base_id=knowledge_base_id,
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )


def delete_document(
    storage: Storage,
    document_id: int,
    *,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> int:
    """删除文档并级联清理分块（执行 KB 写权限校验），返回所属 knowledge_base_id。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        doc_row = repo.get_document(document_id)
        if doc_row is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        knowledge_base_id = int(doc_row["knowledge_base_id"])
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="write",
            subject=resolved_subject,
        )
        deleted = repo.delete_document(document_id)
        if not deleted:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")

    logger.info(
        "document_deleted",
        document_id=document_id,
        knowledge_base_id=knowledge_base_id,
        operator_user_id=resolved_subject.user_id,
    )
    return knowledge_base_id


def list_document_chunks(
    storage: Storage,
    document_id: int,
    *,
    limit: int = DEFAULT_CHUNK_LIST_LIMIT,
    offset: int = 0,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
) -> DocumentChunksResult:
    """分页查询单篇文档的切块内容与向量化状态（执行 KB 读权限 + 文档级读权限校验）。"""
    if document_id < 1:
        raise ValueError("文档 ID 必须为正整数")
    if not 1 <= limit <= MAX_CHUNK_LIST_LIMIT:
        raise ValueError(f"limit 必须在 1 到 {MAX_CHUNK_LIST_LIMIT} 之间")
    if offset < 0:
        raise ValueError("offset 不能为负数")

    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    with storage.transaction() as repo:
        doc_row = repo.get_document(document_id)
        if doc_row is None:
            raise DocumentNotFoundError(f"文档不存在: id={document_id}")
        knowledge_base_id = int(doc_row["knowledge_base_id"])
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="read",
            subject=resolved_subject,
        )

    # 事务外执行文档级读权限校验
    resource = DocumentResource(
        access_mode=doc_row.get("access_mode", "public"),
        doc_token=doc_row.get("external_doc_token"),
        doc_type=doc_row.get("external_doc_type") or "docx",
    )
    effective_authorizer.authorize_document_resource_read(resource, resolved_subject)

    with storage.transaction() as repo:
        total = repo.count_chunks(document_id)
        rows = repo.list_chunk_summaries(document_id, limit=limit, offset=offset)

    items = tuple(
        ChunkSummary(
            id=int(row["id"]),
            document_id=int(row["document_id"]),
            chunk_index=int(row["chunk_index"]),
            content=str(row["content"]),
            has_embedding=bool(row.get("has_embedding", False)),
        )
        for row in rows
    )
    return DocumentChunksResult(
        document_id=document_id,
        knowledge_base_id=knowledge_base_id,
        total=total,
        limit=limit,
        offset=offset,
        items=items,
    )
