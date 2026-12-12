from fastapi import APIRouter

if __package__:
    from .auth_router import auth_router
    from .document_router import documents_router
    from .knowledge_base_router import knowledge_bases_router
    from .rag_router import rag_router
else:
    from auth_router import auth_router
    from document_router import documents_router
    from knowledge_base_router import knowledge_bases_router
    from rag_router import rag_router

api_v1_router = APIRouter(prefix="/api/v1")

api_v1_router.include_router(auth_router)
api_v1_router.include_router(knowledge_bases_router)
api_v1_router.include_router(documents_router)
api_v1_router.include_router(rag_router)
