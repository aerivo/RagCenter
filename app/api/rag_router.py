from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
    from ..log.log import logger
    from ..providers import EmbeddingProvider, ProviderError
    from ..services.knowledge_base import KnowledgeBaseNotFoundError
    from ..services.retrieval import (
        DEFAULT_TOP_K,
        MAX_TOP_K,
        retrieve_chunks,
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
    from providers import EmbeddingProvider, ProviderError
    from services.knowledge_base import KnowledgeBaseNotFoundError
    from services.retrieval import (
        DEFAULT_TOP_K,
        MAX_TOP_K,
        retrieve_chunks,
    )
    from storage import AccessMode, Storage

rag_router = APIRouter(prefix="/rag", tags=["检索"])


class RetrieveRequest(BaseModel):
    knowledge_base_id: int = Field(..., gt=0, description="目标知识库 ID")
    query: str = Field(..., description="用户检索问题")
    top_k: int = Field(
        default=DEFAULT_TOP_K,
        ge=1,
        le=MAX_TOP_K,
        description=f"最多返回的相关分块数量（1-{MAX_TOP_K}）",
    )
    score_threshold: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="可选的最低相似度阈值（0.0-1.0），低于该阈值的分块将被过滤",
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


class RetrievedChunkData(BaseModel):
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


class RetrieveData(BaseModel):
    knowledge_base_id: int
    query: str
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


def get_embedding_provider(request: Request) -> EmbeddingProvider:
    provider = getattr(request.app.state, "embedding_provider", None)
    if provider is None:
        logger.error("embedding_provider_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Embedding 模型尚未初始化，请先在 .env 中配置 DOUBAO_EMBEDDING_API_KEY 和 DOUBAO_EMBEDDING_MODEL",
        )
    return provider


def get_optional_authorizer(request: Request) -> AccessAuthorizer | None:
    return getattr(request.app.state, "authorizer", None)


@rag_router.post(
    "/retrieve",
    status_code=status.HTTP_200_OK,
    summary="按知识库执行向量检索（支持知识库级鉴权与飞书文档 ACL 过滤）",
)
def retrieve(
    payload: RetrieveRequest,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    embedding_provider: EmbeddingProvider = Depends(get_embedding_provider),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> RetrieveResponse:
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
            "rag_retrieve_embedding_failed",
            knowledge_base_id=payload.knowledge_base_id,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    items = [
        RetrievedChunkData(
            chunk_id=item.chunk_id,
            document_id=item.document_id,
            chunk_index=item.chunk_index,
            content=item.content,
            score=item.score,
            distance=item.distance,
            filename=item.filename,
            source_uri=item.source_uri,
            access_mode=item.access_mode,
            external_doc_token=item.external_doc_token,
            external_doc_type=item.external_doc_type,
            wiki_node_token=item.wiki_node_token,
            wiki_space_id=item.wiki_space_id,
        )
        for item in result.items
    ]
    return RetrieveResponse(
        data=RetrieveData(
            knowledge_base_id=result.knowledge_base_id,
            query=result.query,
            top_k=result.top_k,
            total=len(items),
            items=items,
        )
    )
