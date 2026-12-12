from dataclasses import dataclass
from math import isfinite
from time import perf_counter

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from ..log.log import logger
    from ..providers import EmbeddingProvider
    from ..storage import AccessMode, Storage
    from .knowledge_base import KnowledgeBaseNotFoundError
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from log.log import logger
    from providers import EmbeddingProvider
    from services.knowledge_base import KnowledgeBaseNotFoundError
    from storage import AccessMode, Storage

DEFAULT_TOP_K = 5
MAX_TOP_K = 50
OVERFETCH_MULTIPLIER = 4
MIN_OVERFETCH_BUFFER = 20
MAX_CANDIDATE_LIMIT = 200


@dataclass(frozen=True)
class RetrievedChunk:
    """单条通过两层鉴权的检索命中分块。"""

    chunk_id: int
    document_id: int
    chunk_index: int
    content: str
    score: float
    distance: float
    filename: str
    source_uri: str | None
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None


@dataclass(frozen=True)
class RetrievalResult:
    """单次知识库检索的完整返回结果与过滤统计。"""

    knowledge_base_id: int
    query: str
    top_k: int
    items: tuple[RetrievedChunk, ...]
    candidate_count: int = 0
    filtered_out_by_score: int = 0
    filtered_out_by_acl: int = 0


def retrieve_chunks(
    storage: Storage,
    embedding_provider: EmbeddingProvider,
    *,
    knowledge_base_id: int,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    score_threshold: float | None = None,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
    max_candidates: int = MAX_CANDIDATE_LIMIT,
) -> RetrievalResult:
    """执行知识库向量检索与双层鉴权：

    1. 身份解析（优先飞书 user_access_token -> open_id，支持 X-User-Id）；
    2. 知识库级 read 鉴权（无权立即拒绝，不触发 Embedding 与查库）；
    3. Query 向量化；
    4. pgvector 召回（无受控文档访问前提时下推 only_public=True，否则适当过召回）；
    5. 相似度阈值预过滤 -> 文档级 ACL 并发过滤 -> 截断 top_k 返回。
    """
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("检索问题 query 不能为空")

    if not 1 <= top_k <= MAX_TOP_K:
        raise ValueError(f"top_k 必须在 1 到 {MAX_TOP_K} 之间")

    if score_threshold is not None:
        if not isfinite(score_threshold) or not 0.0 <= score_threshold <= 1.0:
            raise ValueError("score_threshold 必须在 0.0 到 1.0 之间")

    if max_candidates < top_k:
        raise ValueError("max_candidates 不能小于 top_k")

    started = perf_counter()
    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    # 1. 短事务校验知识库存在性与读权限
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

    # 2. 事务外执行 Query 向量化
    query_vector = embedding_provider.embed_query(cleaned_query)

    # 3. 确定是否下推 only_public 与候选召回数量
    can_read_restricted = effective_authorizer.can_access_restricted_documents(resolved_subject)
    if can_read_restricted:
        only_public = False
        candidate_limit = min(
            max(top_k * OVERFETCH_MULTIPLIER, top_k + MIN_OVERFETCH_BUFFER),
            max_candidates,
        )
    else:
        only_public = True
        candidate_limit = top_k

    # 4. 短事务执行 pgvector 相似分块召回
    with storage.transaction() as repo:
        raw_rows = repo.search_chunks(
            knowledge_base_id,
            query_vector,
            limit=candidate_limit,
            only_public=only_public,
        )

    # 5. 先计算相似度并按阈值过滤，避免对低分候选发起不必要的飞书 ACL 请求
    scored_rows: list[tuple[dict[str, object], float, float]] = []
    filtered_out_by_score = 0
    for row in raw_rows:
        distance = float(row["distance"])
        score = max(0.0, round(1.0 - distance, 6))
        if score_threshold is not None and score < score_threshold:
            filtered_out_by_score += 1
            continue
        scored_rows.append((row, distance, score))

    # 6. 事务外执行文档级 ACL 批量过滤（public 直接放行，feishu_acl 并发核验）
    resources = [
        DocumentResource(
            access_mode=str(row.get("access_mode") or "public"),  # type: ignore[arg-type]
            doc_token=row.get("external_doc_token"),  # type: ignore[arg-type]
            doc_type=str(row.get("external_doc_type") or "docx"),
        )
        for row, _, _ in scored_rows
    ]
    readable_mask = effective_authorizer.filter_readable_documents(resources, resolved_subject)

    items: list[RetrievedChunk] = []
    filtered_out_by_acl = 0
    for (row, distance, score), allowed in zip(scored_rows, readable_mask, strict=True):
        if not allowed:
            filtered_out_by_acl += 1
            continue
        if len(items) < top_k:
            items.append(
                RetrievedChunk(
                    chunk_id=int(row["id"]),
                    document_id=int(row["document_id"]),
                    chunk_index=int(row["chunk_index"]),
                    content=str(row["content"]),
                    score=score,
                    distance=round(distance, 6),
                    filename=str(row.get("filename") or ""),
                    source_uri=row.get("source_uri"),  # type: ignore[arg-type]
                    access_mode=str(row.get("access_mode") or "public"),  # type: ignore[arg-type]
                    external_doc_token=row.get("external_doc_token"),  # type: ignore[arg-type]
                    external_doc_type=row.get("external_doc_type"),  # type: ignore[arg-type]
                    wiki_node_token=row.get("wiki_node_token"),  # type: ignore[arg-type]
                    wiki_space_id=row.get("wiki_space_id"),  # type: ignore[arg-type]
                )
            )

    duration_ms = round((perf_counter() - started) * 1000, 2)
    logger.info(
        "rag_retrieval_completed",
        knowledge_base_id=knowledge_base_id,
        user_id=resolved_subject.user_id,
        identity_source=resolved_subject.identity_source,
        only_public=only_public,
        top_k=top_k,
        candidate_count=len(raw_rows),
        filtered_out_by_score=filtered_out_by_score,
        filtered_out_by_acl=filtered_out_by_acl,
        returned_count=len(items),
        duration_ms=duration_ms,
    )
    return RetrievalResult(
        knowledge_base_id=knowledge_base_id,
        query=cleaned_query,
        top_k=top_k,
        items=tuple(items),
        candidate_count=len(raw_rows),
        filtered_out_by_score=filtered_out_by_score,
        filtered_out_by_acl=filtered_out_by_acl,
    )
