from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from ortopol import __version__
from ortopol.api import catalog, health, tiles, viewer
from ortopol.config import Settings, get_settings
from ortopol.db import create_pool

#: A 400 is a property of the URL, which will not start working later.
CACHE_CONTROL_400 = "public, max-age=86400"


async def _validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Unsupported values are a 400, not FastAPI's default 422."""
    return JSONResponse(
        status_code=400,
        content={"detail": jsonable_encoder(exc.errors())},
        headers={"Cache-Control": CACHE_CONTROL_400},
    )


async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
    headers = dict(exc.headers or {})
    if exc.status_code == 400:
        headers.setdefault("Cache-Control", CACHE_CONTROL_400)
    return JSONResponse(
        status_code=exc.status_code, content={"detail": exc.detail}, headers=headers
    )


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the connection pool for the app's lifetime."""
    app.state.pool = create_pool(app.state.settings)
    await app.state.pool.open()
    try:
        yield
    finally:
        await app.state.pool.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory, usable as ``uvicorn --factory ortopol.api:create_app``."""
    app = FastAPI(title="ortopol", version=__version__, lifespan=_lifespan)
    app.state.settings = settings or get_settings()
    # Map clients fetch tiles cross-origin: MapLibre uses fetch() and draws through
    # WebGL, which fails without CORS. Plain GETs need no preflight, and `*` needs
    # no `Vary: Origin`, which keeps cache keys clean.
    app.add_middleware(
        CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "HEAD"]
    )
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.include_router(health.router)
    app.include_router(catalog.router)
    app.include_router(tiles.router)
    app.include_router(viewer.router)
    return app
