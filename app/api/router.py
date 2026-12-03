from fastapi import APIRouter, status
from pydantic import BaseModel

if __package__:
    from .document_router import documents_router
    from .knowledge_base_router import knowledge_bases_router
else:
    from document_router import documents_router
    from knowledge_base_router import knowledge_bases_router

api_v1_router = APIRouter(prefix="/api/v1")
rag_router = APIRouter(prefix="/rag", tags=["检索"])


class PendingResponse(BaseModel):
    code: int = status.HTTP_501_NOT_IMPLEMENTED
    msg: str
    data: None = None


@rag_router.post("/retrieve", status_code=status.HTTP_501_NOT_IMPLEMENTED)
def retrieve() -> PendingResponse:
    return PendingResponse(msg="知识库检索尚未接入")


api_v1_router.include_router(knowledge_bases_router)
api_v1_router.include_router(documents_router)
api_v1_router.include_router(rag_router)
