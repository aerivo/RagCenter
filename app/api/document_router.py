from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator

if __package__ and "." in __package__:
    from ..authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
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
        DEFAULT_CHUNK_LIST_LIMIT,
        DEFAULT_DOCUMENT_LIST_LIMIT,
        MAX_CHUNK_LIST_LIMIT,
        MAX_DOCUMENT_LIST_LIMIT,
        DocumentNotFoundError,
        DocumentRecord,
        KnowledgeBaseNotFoundError,
        delete_document as delete_document_service,
        get_document_detail,
        ingest_feishu_document,
        list_document_chunks as list_document_chunks_service,
        list_documents as list_documents_service,
        trigger_document_reindex,
    )
    from ..storage import IndexStatus, Storage
    from ..workers import IndexingDispatcher, IndexingDispatchError
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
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
        DEFAULT_CHUNK_LIST_LIMIT,
        DEFAULT_DOCUMENT_LIST_LIMIT,
        MAX_CHUNK_LIST_LIMIT,
        MAX_DOCUMENT_LIST_LIMIT,
        DocumentNotFoundError,
        DocumentRecord,
        KnowledgeBaseNotFoundError,
        delete_document as delete_document_service,
        get_document_detail,
        ingest_feishu_document,
        list_document_chunks as list_document_chunks_service,
        list_documents as list_documents_service,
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


class ListDocumentsData(BaseModel):
    knowledge_base_id: int
    total: int
    limit: int
    offset: int
    items: list[DocumentDetailData]


class ListDocumentsResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: ListDocumentsData


class DeleteDocumentData(BaseModel):
    id: int
    knowledge_base_id: int
    deleted: bool = True


class DeleteDocumentResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "文档删除成功"
    data: DeleteDocumentData


class ChunkSummaryData(BaseModel):
    id: int
    document_id: int
    chunk_index: int
    content: str
    has_embedding: bool


class ListDocumentChunksData(BaseModel):
    document_id: int
    knowledge_base_id: int
    total: int
    limit: int
    offset: int
    items: list[ChunkSummaryData]


class ListDocumentChunksResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: ListDocumentChunksData


def _to_document_detail_data(record: DocumentRecord) -> DocumentDetailData:
    return DocumentDetailData(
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


def get_optional_authorizer(request: Request) -> AccessAuthorizer | None:
    return getattr(request.app.state, "authorizer", None)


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
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    parser: FeishuDocumentParser = Depends(get_feishu_parser),
    dispatcher: IndexingDispatcher | None = Depends(get_optional_indexing_dispatcher),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> UploadDocumentResponse:
    try:
        auth = _build_auth_context(
            payload.auth_mode,
            payload.user_access_token,
            x_feishu_user_access_token,
        )
        subject = AccessSubject.from_request(
            header_user_id=x_user_id,
            header_feishu_token=x_feishu_user_access_token,
            body_feishu_token=payload.user_access_token,
        )
        record = ingest_feishu_document(
            storage,
            parser,
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            auth=auth,
            dispatcher=dispatcher,
            subject=subject,
            authorizer=authorizer,
        )
    except (InvalidFeishuUrlError, ValueError) as exc:
        logger.warning(
            "document_upload_rejected",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        logger.warning(
            "document_upload_unauthorized",
            knowledge_base_id=payload.knowledge_base_id,
            url=payload.url,
            reason=str(exc),
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except (FeishuPermissionError, AuthorizationError) as exc:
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
    "",
    status_code=status.HTTP_200_OK,
    summary="分页查询知识库下当前用户可见的文档列表与索引状态",
)
def list_documents(
    knowledge_base_id: int = Query(..., gt=0, description="目标知识库 ID"),
    index_status: IndexStatus | None = Query(
        default=None,
        description="按索引状态筛选：pending / indexing / ready / failed",
    ),
    limit: int = Query(
        default=DEFAULT_DOCUMENT_LIST_LIMIT,
        ge=1,
        le=MAX_DOCUMENT_LIST_LIMIT,
        description=f"每页条数（1-{MAX_DOCUMENT_LIST_LIMIT}）",
    ),
    offset: int = Query(default=0, ge=0, description="偏移量"),
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> ListDocumentsResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        result = list_documents_service(
            storage,
            knowledge_base_id,
            index_status=index_status,
            limit=limit,
            offset=offset,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KnowledgeBaseNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return ListDocumentsResponse(
        data=ListDocumentsData(
            knowledge_base_id=result.knowledge_base_id,
            total=result.total,
            limit=result.limit,
            offset=result.offset,
            items=[_to_document_detail_data(item) for item in result.items],
        )
    )


@documents_router.get(
    "/{document_id}",
    status_code=status.HTTP_200_OK,
    summary="查询文档元数据与异步切块/向量化索引状态",
)
def get_document(
    document_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> DocumentDetailResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        record = get_document_detail(
            storage,
            document_id,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (DocumentNotFoundError, KnowledgeBaseNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return DocumentDetailResponse(data=_to_document_detail_data(record))


@documents_router.delete(
    "/{document_id}",
    status_code=status.HTTP_200_OK,
    summary="删除文档并级联清理下属分块",
)
def delete_document(
    document_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> DeleteDocumentResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        knowledge_base_id = delete_document_service(
            storage,
            document_id,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (DocumentNotFoundError, KnowledgeBaseNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return DeleteDocumentResponse(
        data=DeleteDocumentData(id=document_id, knowledge_base_id=knowledge_base_id)
    )


@documents_router.get(
    "/{document_id}/chunks",
    status_code=status.HTTP_200_OK,
    summary="分页查询单篇文档的分块正文与向量化状态",
)
def list_document_chunks(
    document_id: int,
    limit: int = Query(
        default=DEFAULT_CHUNK_LIST_LIMIT,
        ge=1,
        le=MAX_CHUNK_LIST_LIMIT,
        description=f"每页条数（1-{MAX_CHUNK_LIST_LIMIT}）",
    ),
    offset: int = Query(default=0, ge=0, description="偏移量"),
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> ListDocumentChunksResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        result = list_document_chunks_service(
            storage,
            document_id,
            limit=limit,
            offset=offset,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (DocumentNotFoundError, KnowledgeBaseNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return ListDocumentChunksResponse(
        data=ListDocumentChunksData(
            document_id=result.document_id,
            knowledge_base_id=result.knowledge_base_id,
            total=result.total,
            limit=result.limit,
            offset=result.offset,
            items=[
                ChunkSummaryData(
                    id=item.id,
                    document_id=item.document_id,
                    chunk_index=item.chunk_index,
                    content=item.content,
                    has_embedding=item.has_embedding,
                )
                for item in result.items
            ],
        )
    )


@documents_router.post(
    "/{document_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    summary="手动触发文档异步切块与向量化重建",
)
def reindex_document(
    document_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    dispatcher: IndexingDispatcher = Depends(get_indexing_dispatcher),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> ReindexDocumentResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        record = trigger_document_reindex(
            storage,
            dispatcher,
            document_id,
            subject=subject,
            authorizer=authorizer,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (DocumentNotFoundError, KnowledgeBaseNotFoundError) as exc:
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
