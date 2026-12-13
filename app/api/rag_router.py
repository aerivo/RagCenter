from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, ValidationInfo, field_validator

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
    from ..log.log import logger
    from ..providers import EmbeddingProvider, ProviderError, RerankProvider
    from ..services.knowledge_base import KnowledgeBaseNotFoundError
    from ..services.retrieval import (
        DEFAULT_TOP_K,
        MAX_TOP_K,
        RetrievalMode,
        retrieve_chunks,
        validate_score_threshold,
    )
    from ..storage import AccessMode, Storage
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
    from log.log import logger
    from providers import EmbeddingProvider, ProviderError, RerankProvider
    from services.knowledge_base import KnowledgeBaseNotFoundError
    from services.retrieval import (
        DEFAULT_TOP_K,
        MAX_TOP_K,
        RetrievalMode,
        retrieve_chunks,
        validate_score_threshold,
    )
    from storage import AccessMode, Storage

rag_router = APIRouter(prefix="/rag", tags=["检索"])


class RetrieveRequest(BaseModel):
    knowledge_base_id: int = Field(..., gt=0, description="目标知识库 ID")
    query: str = Field(..., description="用户检索问题")
    mode: RetrievalMode = Field(default="dense", description="dense 向量、bm25 关键词、hybrid 双路 RRF 融合")
    rerank: bool = Field(default=False, strict=True, description="使用重排模型对已通过鉴权的候选打分")
    top_k: int = Field(
        default=DEFAULT_TOP_K,
        ge=1,
        le=MAX_TOP_K,
        description=f"最多返回的相关分块数量（1-{MAX_TOP_K}）",
    )
    score_threshold: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="重排前的最低召回分。dense 为 0 到 1，bm25 为非负数，hybrid 为 0 到 2/61",
    )
    user_access_token: str | None = Field(
        default=None,
        description="可选的飞书 user_access_token（也可通过请求头 X-Feishu-User-Access-Token 传入）",
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("检索问题 query 不能为空")
        return cleaned

    @field_validator("score_threshold")
    @classmethod
    def validate_threshold(cls, value: float | None, info: ValidationInfo) -> float | None:
        validate_score_threshold(info.data.get("mode", "dense"), value)
        return value


class RetrievedChunkData(BaseModel):
    chunk_id: int
    document_id: int
    chunk_index: int
    content: str
    score: float = Field(description="重排前的向量相似度、BM25 分数或 RRF 融合分")
    distance: float | None = Field(description="dense 模式的余弦距离，其他模式为 null")
    dense_rank: int | None = Field(description="hybrid 中的向量排名，未命中为 null")
    bm25_rank: int | None = Field(description="hybrid 中的关键词排名，未命中为 null")
    rerank_score: float | None = Field(description="启用重排时按此分数降序返回，未启用为 null")
    filename: str
    source_uri: str | None
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None


class RetrieveData(BaseModel):
    knowledge_base_id: int
    query: str
    mode: RetrievalMode
    rerank: bool
    top_k: int
    total: int
    items: list[RetrievedChunkData]


class RetrieveResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "检索成功"
    data: RetrieveData


def get_storage(request: Request) -> Storage:
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        logger.error("storage_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="数据存储尚未初始化",
        )
    return storage


def get_embedding_provider(request: Request) -> EmbeddingProvider | None:
    return getattr(request.app.state, "embedding_provider", None)


def get_rerank_provider(request: Request) -> RerankProvider | None:
    return getattr(request.app.state, "rerank_provider", None)


def get_optional_authorizer(request: Request) -> AccessAuthorizer | None:
    return getattr(request.app.state, "authorizer", None)


@rag_router.post(
    "/retrieve",
    status_code=status.HTTP_200_OK,
    summary="向量、BM25 或 RRF 混合检索，支持文档 ACL 过滤和模型重排",
)
def retrieve(
    payload: RetrieveRequest,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    embedding_provider: EmbeddingProvider | None = Depends(get_embedding_provider),
    rerank_provider: RerankProvider | None = Depends(get_rerank_provider),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> RetrieveResponse:
    if payload.mode in ("dense", "hybrid") and embedding_provider is None:
        logger.error("embedding_provider_not_initialized")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Embedding 模型尚未初始化，请先在 .env 中配置 DOUBAO_EMBEDDING_API_KEY 和 DOUBAO_EMBEDDING_MODEL",
        )
    if payload.rerank and rerank_provider is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="重排模型尚未初始化，请配置 RAGCENTER_RERANK_URL 和对应服务的模型及鉴权参数",
        )
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
        body_feishu_token=payload.user_access_token,
    )
    try:
        result = retrieve_chunks(
            storage,
            embedding_provider,
            knowledge_base_id=payload.knowledge_base_id,
            query=payload.query,
            mode=payload.mode,
            rerank=payload.rerank,
            rerank_provider=rerank_provider,
            top_k=payload.top_k,
            score_threshold=payload.score_threshold,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        logger.warning(
            "rag_retrieve_rejected",
            knowledge_base_id=payload.knowledge_base_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        logger.warning(
            "rag_retrieve_unauthorized",
            knowledge_base_id=payload.knowledge_base_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        logger.warning(
            "rag_retrieve_forbidden",
            knowledge_base_id=payload.knowledge_base_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KnowledgeBaseNotFoundError as exc:
        logger.warning(
            "rag_retrieve_kb_not_found",
            knowledge_base_id=payload.knowledge_base_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ProviderError as exc:
        logger.error(
            "rag_retrieve_provider_failed",
            knowledge_base_id=payload.knowledge_base_id,
            mode=payload.mode,
            rerank=payload.rerank,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    items = [RetrievedChunkData.model_validate(item, from_attributes=True) for item in result.items]
    return RetrieveResponse(
        data=RetrieveData(
            knowledge_base_id=result.knowledge_base_id,
            query=result.query,
            mode=result.mode,
            rerank=result.rerank,
            top_k=result.top_k,
            total=len(items),
            items=items,
        )
    )
