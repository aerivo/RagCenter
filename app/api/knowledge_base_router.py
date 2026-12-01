from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator

if __package__ and "." in __package__:
    from ..log.log import logger
    from ..services.knowledge_base import create_knowledge_base as create_knowledge_base_service
    from ..storage import Storage
else:
    from log.log import logger
    from services.knowledge_base import create_knowledge_base as create_knowledge_base_service
    from storage import Storage

knowledge_bases_router = APIRouter(prefix="/knowledge-bases", tags=["知识库"])


class CreateKnowledgeBaseRequest(BaseModel):
    name: str = Field(..., description="知识库名称")
    description: str = Field(default="", description="知识库描述")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("知识库名称不能为空")
        return cleaned


class KnowledgeBaseData(BaseModel):
    id: int
    name: str
    description: str
    created_at: datetime


class CreateKnowledgeBaseResponse(BaseModel):
    code: int = status.HTTP_201_CREATED
    msg: str = "知识库创建成功"
    data: KnowledgeBaseData


def get_storage(request: Request) -> Storage:
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        logger.error("storage_not_initialized", path=request.url.path)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="数据存储尚未初始化",
        )
    return storage


@knowledge_bases_router.post("/create", status_code=status.HTTP_201_CREATED)
def create_knowledge_base(
    payload: CreateKnowledgeBaseRequest,
    storage: Storage = Depends(get_storage),
) -> CreateKnowledgeBaseResponse:
    try:
        knowledge_base = create_knowledge_base_service(
            storage,
            name=payload.name,
            description=payload.description,
        )
    except ValueError as exc:
        logger.warning("knowledge_base_create_rejected", name=payload.name, reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return CreateKnowledgeBaseResponse(
        data=KnowledgeBaseData(
            id=knowledge_base.id,
            name=knowledge_base.name,
            description=knowledge_base.description,
            created_at=knowledge_base.created_at,
        )
    )
