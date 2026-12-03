from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, field_validator

if __package__ and "." in __package__:
    from ..feishu import (
        AccessMode,
        AuthMode,
        FeishuApiError,
        FeishuAuthContext,
        FeishuDocumentNotFoundError,
        FeishuPermissionError,
    )
    from ..log.log import logger
    from ..parsers import (
        EmptyDocumentError,
        FeishuDocumentParser,
        InvalidFeishuUrlError,
        UnsupportedFeishuDocumentError,
    )
    from ..services.document import (
        DocumentNotFoundError,
        KnowledgeBaseNotFoundError,
        get_document_detail,
        ingest_feishu_document,
        trigger_document_reindex,
    )
    from ..storage import IndexStatus, Storage
    from ..workers import IndexingDispatcher, IndexingDispatchError
else:
    from feishu import (
        AccessMode,
        AuthMode,
        FeishuApiError,
        FeishuAuthContext,
        FeishuDocumentNotFoundError,
        FeishuPermissionError,
    )
    from log.log import logger
    from parsers import (
        EmptyDocumentError,
        FeishuDocumentParser,
        InvalidFeishuUrlError,
        UnsupportedFeishuDocumentError,
    )
    from services.document import (
        DocumentNotFoundError,
        KnowledgeBaseNotFoundError,
        get_document_detail,
        ingest_feishu_document,
        trigger_document_reindex,
    )
    from storage import IndexStatus, Storage
    from workers import IndexingDispatcher, IndexingDispatchError

documents_router = APIRouter(prefix="/documents", tags=["文档"])


class UploadDocumentRequest(BaseModel):
    knowledge_base_id: int = Field(..., gt=0, description="目标知识库 ID")
    url: str = Field(..., description="飞书文档链接（支持 /docx/ 与 /wiki/）")
    auth_mode: AuthMode = Field(
        default="app",
        description="身份模式：app（公共库应用身份）或 user（登录用户身份）",
    )
    user_access_token: str | None = Field(
        default=None,
        description="当 auth_mode=user 时传入的飞书 user_access_token（也可通过请求头 X-Feishu-User-Access-Token 传入）",
    )

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("飞书文档链接不能为空")
        return cleaned


class UploadedDocumentData(BaseModel):
    id: int
    knowledge_base_id: int
    filename: str
    source_uri: str | None
    media_type: str | None
    size_bytes: int | None
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None
    revision_id: int | None
    content_version: int
    index_status: IndexStatus
    indexed_version: int | None
    index_error: str | None
    task_id: str | None
    block_count: int
    created: bool
    created_at: datetime
    updated_at: datetime
    warnings: list[str]


class UploadDocumentResponse(BaseModel):
    code: int
    msg: str
    data: UploadedDocumentData


class DocumentDetailData(BaseModel):
    id: int
    knowledge_base_id: int
    filename: str
    source_uri: str | None
    media_type: str | None
    size_bytes: int | None
    access_mode: AccessMode
    external_doc_token: str | None
    external_doc_type: str | None
    wiki_node_token: str | None
    wiki_space_id: str | None
    revision_id: int | None
    content_version: int
    index_status: IndexStatus
    indexed_version: int | None
    index_error: str | None
    indexed_at: datetime | None
    block_count: int
    chunk_count: int
    created_at: datetime
    updated_at: datetime


class DocumentDetailResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: DocumentDetailData


class ReindexDocumentData(BaseModel):
    id: int
    knowledge_base_id: int
    content_version: int
    index_status: IndexStatus
    task_id: str | None


class ReindexDocumentResponse(BaseModel):
    code: int = status.HTTP_202_ACCEPTED
    msg: str = "已提交异步重建索引任务"
    data: ReindexDocumentData


def get_storage(request: Request) -> Storage:
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        logger.error("storage_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="数据存储尚未初始化",
        )
    return storage


def get_feishu_parser(request: Request) -> FeishuDocumentParser:
    parser = getattr(request.app.state, "feishu_parser", None)
    if parser is None:
        logger.error("feishu_parser_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="飞书文档解析器尚未初始化，请先在 .env 中配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET",
        )
    return parser


def get_optional_indexing_dispatcher(request: Request) -> IndexingDispatcher | None:
    return getattr(request.app.state, "indexing_dispatcher", None)


def get_indexing_dispatcher(request: Request) -> IndexingDispatcher:
    dispatcher = getattr(request.app.state, "indexing_dispatcher", None)
    if dispatcher is None:
        logger.error("indexing_dispatcher_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="异步索引任务队列尚未初始化，请先在 .env 中配置 RAGCENTER_REDIS_URL 或 CELERY_BROKER_URL",
        )
    return dispatcher


def _build_auth_context(
    auth_mode: AuthMode,
    body_token: str | None,
    header_token: str | None,
) -> FeishuAuthContext:
    resolved_token = (header_token or body_token or "").strip() or None
    if auth_mode == "app":
        if resolved_token is not None:
            raise ValueError("auth_mode 为 app 时不需要提供 user_access_token")
        return FeishuAuthContext.app()
    if resolved_token is None:
        raise ValueError("auth_mode 为 user 时必须提供 user_access_token")
    return FeishuAuthContext.user(resolved_token)


@documents_router.post(
    "/upload",
    status_code=status.HTTP_201_CREATED,
    summary="解析飞书文档存入 documents 表，并异步投递 Celery 切块与向量化任务",
)
def upload_document(
    payload: UploadDocumentRequest,
    response: Response,
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    parser: FeishuDocumentParser = Depends(get_feishu_parser),
    dispatcher: IndexingDispatcher | None = Depends(get_optional_indexing_dispatcher),
) -> UploadDocumentResponse:
    try:
        auth = _build_auth_context(
            payload.auth_mode,
            payload.user_access_token,
            x_feishu_user_access_token,
        )
        record = ingest_feishu_document(
            storage,
            parser,
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            auth=auth,
            dispatcher=dispatcher,
        )
    except (InvalidFeishuUrlError, ValueError) as exc:
        logger.warning(
            "document_upload_rejected",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except FeishuPermissionError as exc:
        logger.warning(
            "document_upload_forbidden",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (KnowledgeBaseNotFoundError, FeishuDocumentNotFoundError) as exc:
        logger.warning(
            "document_upload_not_found",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except UnsupportedFeishuDocumentError as exc:
        logger.warning(
            "document_upload_unsupported",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        ) from exc
    except EmptyDocumentError as exc:
        logger.warning(
            "document_upload_empty",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except FeishuApiError as exc:
        logger.error(
            "document_upload_upstream_failed",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    status_code = status.HTTP_201_CREATED if record.created else status.HTTP_200_OK
    response.status_code = status_code

    return UploadDocumentResponse(
        code=status_code,
        msg="文档入库成功" if record.created else "文档更新成功",
        data=UploadedDocumentData(
            id=record.id,
            knowledge_base_id=record.knowledge_base_id,
            filename=record.filename,
            source_uri=record.source_uri,
            media_type=record.media_type,
            size_bytes=record.size_bytes,
            access_mode=record.access_mode,
            external_doc_token=record.external_doc_token,
            external_doc_type=record.external_doc_type,
            wiki_node_token=record.wiki_node_token,
            wiki_space_id=record.wiki_space_id,
            revision_id=record.revision_id,
            content_version=record.content_version,
            index_status=record.index_status,
            indexed_version=record.indexed_version,
            index_error=record.index_error,
            task_id=record.task_id,
            block_count=len(record.blocks),
            created=record.created,
            created_at=record.created_at,
            updated_at=record.updated_at,
            warnings=list(record.warnings),
        ),
    )


@documents_router.get(
    "/{document_id}",
    status_code=status.HTTP_200_OK,
    summary="查询文档元数据与异步切块/向量化索引状态",
)
def get_document(
    document_id: int,
    storage: Storage = Depends(get_storage),
) -> DocumentDetailResponse:
    try:
        record = get_document_detail(storage, document_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return DocumentDetailResponse(
        data=DocumentDetailData(
            id=record.id,
            knowledge_base_id=record.knowledge_base_id,
            filename=record.filename,
            source_uri=record.source_uri,
            media_type=record.media_type,
            size_bytes=record.size_bytes,
            access_mode=record.access_mode,
            external_doc_token=record.external_doc_token,
            external_doc_type=record.external_doc_type,
            wiki_node_token=record.wiki_node_token,
            wiki_space_id=record.wiki_space_id,
            revision_id=record.revision_id,
            content_version=record.content_version,
            index_status=record.index_status,
            indexed_version=record.indexed_version,
            index_error=record.index_error,
            indexed_at=record.indexed_at,
            block_count=len(record.blocks),
            chunk_count=record.chunk_count,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
    )


@documents_router.post(
    "/{document_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    summary="手动触发文档异步切块与向量化重建",
)
def reindex_document(
    document_id: int,
    storage: Storage = Depends(get_storage),
    dispatcher: IndexingDispatcher = Depends(get_indexing_dispatcher),
) -> ReindexDocumentResponse:
    try:
        record = trigger_document_reindex(storage, dispatcher, document_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except DocumentNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except IndexingDispatchError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    return ReindexDocumentResponse(
        data=ReindexDocumentData(
            id=record.id,
            knowledge_base_id=record.knowledge_base_id,
            content_version=record.content_version,
            index_status=record.index_status,
            task_id=record.task_id,
        )
    )
