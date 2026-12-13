from dataclasses import dataclass, replace
from math import isfinite
from time import perf_counter
from typing import Any, Literal

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from ..log.log import logger
    from ..providers import EmbeddingProvider, ProviderError, RerankProvider
    from ..storage import AccessMode, Storage
    from ..storage.bm25 import query_terms
    from ..storage.repository import Repository
    from .knowledge_base import KnowledgeBaseNotFoundError
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        DocumentResource,
        RagAccessAuthorizer,
    )
    from log.log import logger
    from providers import EmbeddingProvider, ProviderError, RerankProvider
    from services.knowledge_base import KnowledgeBaseNotFoundError
    from storage import AccessMode, Storage
    from storage.bm25 import query_terms
    from storage.repository import Repository

DEFAULT_TOP_K = 5
MAX_TOP_K = 50
OVERFETCH_MULTIPLIER = 4
MIN_OVERFETCH_BUFFER = 20
MAX_CANDIDATE_LIMIT = 200
RRF_K = 60
MAX_RRF_SCORE = 2 / (RRF_K + 1)
RetrievalMode = Literal["dense", "bm25", "hybrid"]


def validate_score_threshold(mode: RetrievalMode, threshold: float | None) -> None:
    if threshold is None:
        return
    if not isfinite(threshold) or threshold < 0:
        raise ValueError("score_threshold 必须为非负有限数")
    if mode == "dense" and threshold > 1:
        raise ValueError("向量检索的 score_threshold 必须在 0.0 到 1.0 之间")
    if mode == "hybrid" and threshold > MAX_RRF_SCORE:
        raise ValueError(f"混合检索的 score_threshold 不能超过 2/{RRF_K + 1}")


@dataclass(frozen=True)
class RetrievedChunk:
    """召回分块及其来源。score 始终保留重排前的分数。"""

    chunk_id: int
    document_id: int
    chunk_index: int
    content: str
    score: float
    distance: float | None
    filename: str
    source_uri: str | None
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None
    dense_rank: int | None = None
    bm25_rank: int | None = None
    rerank_score: float | None = None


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
    mode: RetrievalMode = "dense"
    rerank: bool = False


def _chunk(
    row: dict[str, Any],
    score: float,
    *,
    distance: float | None = None,
    dense_rank: int | None = None,
    bm25_rank: int | None = None,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=int(row["id"]),
        document_id=int(row["document_id"]),
        chunk_index=int(row["chunk_index"]),
        content=row["content"],
        score=score,
        distance=distance,
        filename=row.get("filename") or "",
        source_uri=row.get("source_uri"),
        access_mode=row.get("access_mode", "public"),
        external_doc_token=row.get("external_doc_token"),
        external_doc_type=row.get("external_doc_type"),
        wiki_node_token=row.get("wiki_node_token"),
        wiki_space_id=row.get("wiki_space_id"),
        dense_rank=dense_rank,
        bm25_rank=bm25_rank,
    )


def _reciprocal_rank_fusion(
    dense: list[dict[str, Any]], bm25: list[dict[str, Any]],
) -> list[RetrievedChunk]:
    """按 chunk_id 合并两路候选，每路的每个分块只贡献一次排名。"""
    rows: dict[int, dict[str, Any]] = {}
    dense_ranks: dict[int, int] = {}
    bm25_ranks: dict[int, int] = {}
    for hits, ranks in ((dense, dense_ranks), (bm25, bm25_ranks)):
        for row in hits:
            chunk_id = int(row["id"])
            rows.setdefault(chunk_id, row)
            ranks.setdefault(chunk_id, len(ranks) + 1)

    fused = []
    for chunk_id, row in rows.items():
        dense_rank, bm25_rank = dense_ranks.get(chunk_id), bm25_ranks.get(chunk_id)
        score = sum(1 / (RRF_K + rank) for rank in (dense_rank, bm25_rank) if rank is not None)
        fused.append(_chunk(row, score, dense_rank=dense_rank, bm25_rank=bm25_rank))
    return sorted(fused, key=lambda item: (-item.score, item.chunk_id))


def _recall(
    repo: Repository,
    knowledge_base_id: int,
    query: str,
    vector: list[float] | None,
    mode: RetrievalMode,
    limit: int,
    only_public: bool,
) -> list[RetrievedChunk]:
    if mode == "bm25":
        rows = repo.search_chunks_bm25(knowledge_base_id, query, limit=limit, only_public=only_public)
        return [_chunk(row, float(row["score"])) for row in rows]

    assert vector is not None
    dense = repo.search_chunks(knowledge_base_id, vector, limit=limit, only_public=only_public)
    if mode == "hybrid":
        bm25 = repo.search_chunks_bm25(knowledge_base_id, query, limit=limit, only_public=only_public)
        return _reciprocal_rank_fusion(dense, bm25)[:limit]
    return [
        _chunk(row, max(0.0, round(1.0 - row["distance"], 6)), distance=round(row["distance"], 6))
        for row in dense
    ]


def _rerank(
    provider: RerankProvider, query: str, readable: list[RetrievedChunk],
) -> list[RetrievedChunk]:
    scores = provider.rerank(query, [item.content for item in readable])
    if len(scores) != len(readable) or not all(isfinite(score) for score in scores):
        raise ProviderError("重排模型返回的分数无效")
    # Stable sort keeps retrieval order for tied scores.
    ranked = sorted(zip(readable, scores, strict=True), key=lambda pair: pair[1], reverse=True)
    return [replace(item, rerank_score=score) for item, score in ranked]


def retrieve_chunks(
    storage: Storage,
    embedding_provider: EmbeddingProvider | None = None,
    *,
    knowledge_base_id: int,
    query: str,
    mode: RetrievalMode = "dense",
    rerank: bool = False,
    rerank_provider: RerankProvider | None = None,
    top_k: int = DEFAULT_TOP_K,
    score_threshold: float | None = None,
    subject: AccessSubject | None = None,
    authorizer: AccessAuthorizer | None = None,
    max_candidates: int = MAX_CANDIDATE_LIMIT,
) -> RetrievalResult:
    """单路召回或 RRF 融合，按召回分过滤并鉴权，只对可读候选执行可选重排。"""
    if knowledge_base_id < 1:
        raise ValueError("知识库 ID 必须为正整数")

    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("检索问题 query 不能为空")

    if not 1 <= top_k <= MAX_TOP_K:
        raise ValueError(f"top_k 必须在 1 到 {MAX_TOP_K} 之间")

    if mode not in ("dense", "bm25", "hybrid"):
        raise ValueError("mode 必须为 dense、bm25 或 hybrid")
    if rerank and rerank_provider is None:
        raise ValueError("重排需要配置 Rerank 模型")
    validate_score_threshold(mode, score_threshold)

    if max_candidates < top_k:
        raise ValueError("max_candidates 不能小于 top_k")

    started = perf_counter()
    effective_authorizer = authorizer or RagAccessAuthorizer()
    resolved_subject = effective_authorizer.resolve_subject(subject or AccessSubject.anonymous())

    def require_read_access(repo: Repository) -> None:
        kb_row = repo.get_knowledge_base(knowledge_base_id)
        if kb_row is None:
            raise KnowledgeBaseNotFoundError(f"知识库不存在: id={knowledge_base_id}")
        effective_authorizer.authorize_knowledge_base_row(
            repo,
            kb_row,
            action="read",
            subject=resolved_subject,
        )

    # 1. 模型调用前检查权限与词项上限，避免无效请求产生外部调用。
    vector = None
    if mode != "bm25":
        with storage.transaction() as repo:
            require_read_access(repo)
        if mode == "hybrid":
            query_terms(cleaned_query)
        if embedding_provider is None:
            raise ValueError("向量或混合检索需要配置 Embedding 模型")
        vector = embedding_provider.embed_query(cleaned_query)

    # 2. 公开请求也要给融合和重排预留候选，不能先按最终 top_k 截断。
    only_public = not effective_authorizer.can_access_restricted_documents(resolved_subject)
    candidate_limit = top_k
    if not only_public or mode == "hybrid" or rerank:
        candidate_limit = min(
            max(top_k * OVERFETCH_MULTIPLIER, top_k + MIN_OVERFETCH_BUFFER),
            max_candidates,
        )
    # 混合召回或向重排服务发送正文时，在同一快照内确认读权限、读取分块。
    # 若向量化期间成员权限被撤销，不能沿用调用模型前的授权。
    snapshot = mode == "hybrid" or rerank
    transaction = storage.transaction(repeatable_read=True) if snapshot else storage.transaction()
    with transaction as repo:
        if snapshot or mode == "bm25":
            require_read_access(repo)
        candidates = _recall(repo, knowledge_base_id, cleaned_query, vector, mode, candidate_limit, only_public)

    # 3. 先按原始召回分过滤，再在数据库事务外校验文档权限。
    qualified = [item for item in candidates if score_threshold is None or item.score >= score_threshold]
    filtered_out_by_score = len(candidates) - len(qualified)
    resources = [
        DocumentResource(
            access_mode=item.access_mode,
            doc_token=item.external_doc_token,
            doc_type=item.external_doc_type or "docx",
        )
        for item in qualified
    ]
    readable_mask = effective_authorizer.filter_readable_documents(resources, resolved_subject)
    readable = [item for item, allowed in zip(qualified, readable_mask, strict=True) if allowed]
    filtered_out_by_acl = len(qualified) - len(readable)

    # 4. 重排只接收通过鉴权的正文，不发送用户凭据、文档地址或其他元数据。
    if rerank and rerank_provider is not None and readable:
        readable = _rerank(rerank_provider, cleaned_query, readable)
    items = tuple(readable[:top_k])

    duration_ms = round((perf_counter() - started) * 1000, 2)
    logger.info(
        "rag_retrieval_completed",
        mode=mode,
        rerank=rerank,
        reranked_count=len(readable) if rerank else 0,
        knowledge_base_id=knowledge_base_id,
        user_id=resolved_subject.user_id,
        identity_source=resolved_subject.identity_source,
        only_public=only_public,
        top_k=top_k,
        candidate_count=len(candidates),
        filtered_out_by_score=filtered_out_by_score,
        filtered_out_by_acl=filtered_out_by_acl,
        returned_count=len(items),
        duration_ms=duration_ms,
    )
    return RetrievalResult(
        mode=mode,
        rerank=rerank,
        knowledge_base_id=knowledge_base_id,
        query=cleaned_query,
        top_k=top_k,
        items=items,
        candidate_count=len(candidates),
        filtered_out_by_score=filtered_out_by_score,
        filtered_out_by_acl=filtered_out_by_acl,
    )
