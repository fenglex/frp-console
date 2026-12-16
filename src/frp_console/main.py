"""FastAPI application assembly: middleware, routers, templates, static files."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .settings import load_settings

PACKAGE_DIR = Path(__file__).resolve().parent


def create_app(*, init_db: bool = True) -> FastAPI:
    settings = load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if init_db:
            from .app import service

            service.bootstrap(settings)
        yield

    app = FastAPI(title="frp-console", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    # ------------------------------------------------------------- middleware
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        # HTML pages carry per-session CSRF tokens and live status: never let the browser store them,
        # otherwise a page rendered before the session expired can be replayed from bfcache/history.
        if request.url.path.startswith("/static/") is False and resp.headers.get("content-type", "").startswith("text/html"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    @app.exception_handler(StarletteHTTPException)
    async def http_exc(request: Request, exc: StarletteHTTPException):
        # Redirects used as auth guards
        if exc.status_code == 302 and "Location" in (exc.headers or {}):
            from fastapi.responses import RedirectResponse

            return RedirectResponse(exc.headers["Location"], status_code=303)
        if request.url.path.startswith("/api/"):
            detail = exc.detail
            if isinstance(detail, dict):
                return JSONResponse(detail, status_code=exc.status_code)
            return JSONResponse({"code": exc.status_code, "message": str(detail), "detail": ""}, status_code=exc.status_code)
        if exc.status_code == 404:
            return PlainTextResponse("404 page not found", status_code=404)
        return PlainTextResponse(f"{exc.status_code}: {exc.detail}", status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        import traceback

        traceback.print_exc()
        if request.url.path.startswith("/api/"):
            return JSONResponse({"code": 500, "message": "服务器内部错误", "detail": str(exc)[:400]}, status_code=500)
        return PlainTextResponse("500 internal error（详见服务端日志）", status_code=500)

    # ------------------------------------------------------------- routers
    from .web.agent_api import router as agent_router
    from .web.json_api import router as api_router
    from .web.pages import router as pages_router

    app.include_router(agent_router)
    app.include_router(api_router)
    app.include_router(pages_router)

    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    @app.get("/healthz")
    def plain_healthz():
        return {"status": "ok", "version": __version__}

    return app


def app_instance() -> FastAPI:
    return create_app()
