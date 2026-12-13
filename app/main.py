from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI

if __package__:
    from .api.router import api_v1_router
    from .authz import RagAccessAuthorizer
    from .feishu import (
        FeishuClient,
        FeishuIdentityResolver,
        FeishuOAuthService,
        FeishuPermissionChecker,
    )
    from .log.log import RequestLoggingMiddleware, configure_logging, logger
    from .parsers import FeishuDocumentParser
    from .providers import DoubaoEmbeddingProvider, rerank_provider_from_env
    from .storage import Storage
    from .workers import CeleryIndexingDispatcher
else:
    from api.router import api_v1_router
    from authz import RagAccessAuthorizer
    from feishu import (
        FeishuClient,
        FeishuIdentityResolver,
        FeishuOAuthService,
        FeishuPermissionChecker,
    )
    from log.log import RequestLoggingMiddleware, configure_logging, logger
    from parsers import FeishuDocumentParser
    from providers import DoubaoEmbeddingProvider, rerank_provider_from_env
    from storage import Storage
    from workers import CeleryIndexingDispatcher

_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    load_dotenv(_ENV_FILE, override=False)
    storage = Storage()
    storage.initialize()
    app.state.storage = storage

    embedding_provider = DoubaoEmbeddingProvider.from_env(
        dimensions=storage.dimensions,
        optional=True,
    )
    app.state.embedding_provider = embedding_provider
    if embedding_provider is None:
        logger.warning("embedding_provider_not_configured", provider="doubao")
    else:
        logger.info(
            "embedding_provider_initialized",
            provider="doubao",
            model=embedding_provider.model_name,
            api_mode=embedding_provider.api_mode,
        )

    feishu_client = FeishuClient.from_env(optional=True)
    app.state.feishu_client = feishu_client
    if feishu_client is None:
        app.state.feishu_parser = None
        app.state.feishu_permission_checker = None
        app.state.feishu_identity_resolver = None
        app.state.feishu_oauth_service = None
        logger.warning("feishu_client_not_configured")
    else:
        app.state.feishu_parser = FeishuDocumentParser(feishu_client)
        app.state.feishu_permission_checker = FeishuPermissionChecker(feishu_client)
        app.state.feishu_identity_resolver = FeishuIdentityResolver(feishu_client)
        app.state.feishu_oauth_service = FeishuOAuthService(
            feishu_client,
            app.state.feishu_identity_resolver,
        )
        logger.info(
            "feishu_client_initialized",
            app_id=feishu_client.app_id,
            domain=feishu_client.domain,
        )

    app.state.authorizer = RagAccessAuthorizer(
        feishu_permission_checker=app.state.feishu_permission_checker,
        feishu_identity_resolver=app.state.feishu_identity_resolver,
    )
    logger.info(
        "authorizer_initialized",
        feishu_acl_enabled=app.state.authorizer.has_feishu_permission_checker,
        feishu_identity_enabled=app.state.authorizer.has_feishu_identity_resolver,
    )

    indexing_dispatcher = CeleryIndexingDispatcher.from_env(optional=True)
    app.state.indexing_dispatcher = indexing_dispatcher
    if indexing_dispatcher is None:
        logger.warning("indexing_dispatcher_not_configured", broker="redis")
    else:
        logger.info(
            "indexing_dispatcher_initialized",
            queue=indexing_dispatcher.queue,
            always_eager=indexing_dispatcher.config.always_eager,
        )

    rerank_provider = None
    try:
        rerank_provider = rerank_provider_from_env(optional=True)
        app.state.rerank_provider = rerank_provider
        if rerank_provider is not None:
            logger.info(
                "rerank_provider_initialized",
                provider=type(rerank_provider).__name__,
                model=rerank_provider.model_name,
            )
        yield
    finally:
        if rerank_provider is not None:
            rerank_provider.close()
        if embedding_provider is not None:
            embedding_provider.close()


configure_logging()
app = FastAPI(title="RagCenter", lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware)
app.include_router(api_v1_router)


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=8000, access_log=False)


if __name__ == "__main__":
    main()
