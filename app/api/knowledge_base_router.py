from datetime import datetime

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
    from ..services.knowledge_base import (
        KnowledgeBase,
        KnowledgeBaseNotFoundError,
        KnowledgeBasePermissionNotFoundError,
        create_knowledge_base as create_knowledge_base_service,
        delete_knowledge_base as delete_knowledge_base_service,
        get_knowledge_base_detail as get_knowledge_base_detail_service,
        grant_knowledge_base_permission as grant_knowledge_base_permission_service,
        list_knowledge_base_permissions as list_knowledge_base_permissions_service,
        list_knowledge_bases as list_knowledge_bases_service,
        revoke_knowledge_base_permission as revoke_knowledge_base_permission_service,
        update_knowledge_base as update_knowledge_base_service,
    )
    from ..storage import KnowledgeBaseAccessMode, KnowledgeBaseRole, Storage
else:
    from authz import (
        AccessAuthorizer,
        AccessSubject,
        AuthorizationError,
        IdentityResolutionError,
    )
    from log.log import logger
    from services.knowledge_base import (
        KnowledgeBase,
        KnowledgeBaseNotFoundError,
        KnowledgeBasePermissionNotFoundError,
        create_knowledge_base as create_knowledge_base_service,
        delete_knowledge_base as delete_knowledge_base_service,
        get_knowledge_base_detail as get_knowledge_base_detail_service,
        grant_knowledge_base_permission as grant_knowledge_base_permission_service,
        list_knowledge_base_permissions as list_knowledge_base_permissions_service,
        list_knowledge_bases as list_knowledge_bases_service,
        revoke_knowledge_base_permission as revoke_knowledge_base_permission_service,
        update_knowledge_base as update_knowledge_base_service,
    )
    from storage import KnowledgeBaseAccessMode, KnowledgeBaseRole, Storage

knowledge_bases_router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])


class CreateKnowledgeBaseRequest(BaseModel):
    name: str = Field(..., description="知识库名称")
    description: str = Field(default="", description="知识库描述")
    access_mode: KnowledgeBaseAccessMode = Field(
        default="public",
        description="知识库访问模式：public（全员可读）或 private（仅授权成员可访问）",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("知识库名称不能为空")
        return cleaned


class UpdateKnowledgeBaseRequest(BaseModel):
    name: str | None = Field(default=None, description="新的知识库名称")
    description: str | None = Field(default=None, description="新的知识库描述")
    access_mode: KnowledgeBaseAccessMode | None = Field(
        default=None,
        description="新的知识库访问模式：public 或 private",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("知识库名称不能为空")
        return cleaned


class KnowledgeBaseData(BaseModel):
    id: int
    name: str
    description: str
    access_mode: KnowledgeBaseAccessMode
    owner_id: str | None
    document_count: int = 0
    my_role: KnowledgeBaseRole | None = None
    created_at: datetime


class CreateKnowledgeBaseResponse(BaseModel):
    code: int = status.HTTP_201_CREATED
    msg: str = "知识库创建成功"
    data: KnowledgeBaseData


class KnowledgeBaseDetailResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: KnowledgeBaseData


class UpdateKnowledgeBaseResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "知识库更新成功"
    data: KnowledgeBaseData


class ListKnowledgeBasesData(BaseModel):
    total: int
    items: list[KnowledgeBaseData]


class ListKnowledgeBasesResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: ListKnowledgeBasesData


class DeleteKnowledgeBaseData(BaseModel):
    id: int
    deleted: bool = True


class DeleteKnowledgeBaseResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "知识库删除成功"
    data: DeleteKnowledgeBaseData


class GrantKnowledgeBasePermissionRequest(BaseModel):
    user_id: str = Field(..., description="被授权的用户 ID（如飞书 open_id 或业务用户 ID）")
    role: KnowledgeBaseRole = Field(..., description="角色：viewer / editor / owner")

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("user_id 不能为空")
        return cleaned


class KnowledgeBasePermissionData(BaseModel):
    id: int
    knowledge_base_id: int
    user_id: str
    role: KnowledgeBaseRole
    created_at: datetime
    updated_at: datetime


class GrantKnowledgeBasePermissionResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "知识库权限更新成功"
    data: KnowledgeBasePermissionData


class ListKnowledgeBasePermissionsData(BaseModel):
    knowledge_base_id: int
    total: int
    items: list[KnowledgeBasePermissionData]


class ListKnowledgeBasePermissionsResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "查询成功"
    data: ListKnowledgeBasePermissionsData


class RevokeKnowledgeBasePermissionData(BaseModel):
    knowledge_base_id: int
    user_id: str
    revoked: bool = True


class RevokeKnowledgeBasePermissionResponse(BaseModel):
    code: int = status.HTTP_200_OK
    msg: str = "知识库权限撤销成功"
    data: RevokeKnowledgeBasePermissionData


def _to_kb_data(kb: KnowledgeBase) -> KnowledgeBaseData:
    return KnowledgeBaseData(
        id=kb.id,
        name=kb.name,
        description=kb.description,
        access_mode=kb.access_mode,
        owner_id=kb.owner_id,
        document_count=kb.document_count,
        my_role=kb.my_role,
        created_at=kb.created_at,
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


def get_optional_authorizer(request: Request) -> AccessAuthorizer | None:
    return getattr(request.app.state, "authorizer", None)


@knowledge_bases_router.post("/create", status_code=status.HTTP_201_CREATED)
def create_knowledge_base(
    payload: CreateKnowledgeBaseRequest,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> CreateKnowledgeBaseResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        knowledge_base = create_knowledge_base_service(
            storage,
            name=payload.name,
            description=payload.description,
            access_mode=payload.access_mode,
            subject=subject,
            authorizer=authorizer,
        )
    except IdentityResolutionError as exc:
        logger.warning("knowledge_base_create_unauthorized", name=payload.name, reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    except AuthorizationError as exc:
        logger.warning("knowledge_base_create_forbidden", name=payload.name, reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        logger.warning("knowledge_base_create_rejected", name=payload.name, reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return CreateKnowledgeBaseResponse(data=_to_kb_data(knowledge_base))


@knowledge_bases_router.get(
    "",
    status_code=status.HTTP_200_OK,
    summary="查询当前用户有权限访问的知识库列表",
)
def list_knowledge_bases(
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> ListKnowledgeBasesResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        kbs = list_knowledge_bases_service(storage, subject=subject, authorizer=authorizer)
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    items = [_to_kb_data(kb) for kb in kbs]
    return ListKnowledgeBasesResponse(
        data=ListKnowledgeBasesData(total=len(items), items=items)
    )


@knowledge_bases_router.get(
    "/{knowledge_base_id}",
    status_code=status.HTTP_200_OK,
    summary="查询单个知识库详情",
)
def get_knowledge_base(
    knowledge_base_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> KnowledgeBaseDetailResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        kb = get_knowledge_base_detail_service(
            storage,
            knowledge_base_id,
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

    return KnowledgeBaseDetailResponse(data=_to_kb_data(kb))


@knowledge_bases_router.put(
    "/{knowledge_base_id}",
    status_code=status.HTTP_200_OK,
    summary="更新知识库名称、描述或访问模式",
)
def update_knowledge_base(
    knowledge_base_id: int,
    payload: UpdateKnowledgeBaseRequest,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> UpdateKnowledgeBaseResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        kb = update_knowledge_base_service(
            storage,
            knowledge_base_id,
            name=payload.name,
            description=payload.description,
            access_mode=payload.access_mode,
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

    return UpdateKnowledgeBaseResponse(data=_to_kb_data(kb))


@knowledge_bases_router.delete(
    "/{knowledge_base_id}",
    status_code=status.HTTP_200_OK,
    summary="删除知识库（级联删除下属文档、分块与权限记录）",
)
def delete_knowledge_base(
    knowledge_base_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> DeleteKnowledgeBaseResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        delete_knowledge_base_service(
            storage,
            knowledge_base_id,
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

    return DeleteKnowledgeBaseResponse(data=DeleteKnowledgeBaseData(id=knowledge_base_id))


@knowledge_bases_router.put(
    "/{knowledge_base_id}/permissions",
    status_code=status.HTTP_200_OK,
    summary="授予或变更用户在指定知识库的访问角色（仅 owner 可操作）",
)
def grant_knowledge_base_permission(
    knowledge_base_id: int,
    payload: GrantKnowledgeBasePermissionRequest,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> GrantKnowledgeBasePermissionResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        perm = grant_knowledge_base_permission_service(
            storage,
            knowledge_base_id=knowledge_base_id,
            target_user_id=payload.user_id,
            role=payload.role,
            subject=subject,
            authorizer=authorizer,
        )
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KnowledgeBaseNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return GrantKnowledgeBasePermissionResponse(
        data=KnowledgeBasePermissionData(
            id=perm.id,
            knowledge_base_id=perm.knowledge_base_id,
            user_id=perm.user_id,
            role=perm.role,
            created_at=perm.created_at,
            updated_at=perm.updated_at,
        )
    )


@knowledge_bases_router.get(
    "/{knowledge_base_id}/permissions",
    status_code=status.HTTP_200_OK,
    summary="查询指定知识库的成员权限列表（仅 owner 可操作）",
)
def list_knowledge_base_permissions(
    knowledge_base_id: int,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> ListKnowledgeBasePermissionsResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        perms = list_knowledge_base_permissions_service(
            storage,
            knowledge_base_id=knowledge_base_id,
            subject=subject,
            authorizer=authorizer,
        )
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except KnowledgeBaseNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    items = [
        KnowledgeBasePermissionData(
            id=perm.id,
            knowledge_base_id=perm.knowledge_base_id,
            user_id=perm.user_id,
            role=perm.role,
            created_at=perm.created_at,
            updated_at=perm.updated_at,
        )
        for perm in perms
    ]
    return ListKnowledgeBasePermissionsResponse(
        data=ListKnowledgeBasePermissionsData(
            knowledge_base_id=knowledge_base_id,
            total=len(items),
            items=items,
        )
    )


@knowledge_bases_router.delete(
    "/{knowledge_base_id}/permissions/{user_id}",
    status_code=status.HTTP_200_OK,
    summary="撤销指定用户在知识库的访问权限（仅 owner 可操作）",
)
def revoke_knowledge_base_permission(
    knowledge_base_id: int,
    user_id: str,
    x_user_id: str | None = Header(default=None),
    x_feishu_user_access_token: str | None = Header(default=None),
    storage: Storage = Depends(get_storage),
    authorizer: AccessAuthorizer | None = Depends(get_optional_authorizer),
) -> RevokeKnowledgeBasePermissionResponse:
    subject = AccessSubject.from_request(
        header_user_id=x_user_id,
        header_feishu_token=x_feishu_user_access_token,
    )
    try:
        revoke_knowledge_base_permission_service(
            storage,
            knowledge_base_id=knowledge_base_id,
            target_user_id=user_id,
            subject=subject,
            authorizer=authorizer,
        )
    except IdentityResolutionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    except AuthorizationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (KnowledgeBaseNotFoundError, KnowledgeBasePermissionNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return RevokeKnowledgeBasePermissionResponse(
        data=RevokeKnowledgeBasePermissionData(
            knowledge_base_id=knowledge_base_id,
            user_id=user_id.strip(),
        )
    )
