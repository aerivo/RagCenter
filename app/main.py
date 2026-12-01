from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI

if __package__:
    from .api.router import api_v1_router
    from .log.log import RequestLoggingMiddleware, configure_logging, logger
    from .providers import DoubaoEmbeddingProvider
    from .storage import Storage
else:
    from api.router import api_v1_router
    from log.log import RequestLoggingMiddleware, configure_logging, logger
    from providers import DoubaoEmbeddingProvider
    from storage import Storage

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

    try:
        yield
    finally:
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
