"""Unified QPanel ASGI application serving `/api/v1`, `/health`, SSE, and compiled Vite SPA assets."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from qpanel.api import create_api_router
from qpanel.core.container import AppContainer


def create_app(container: AppContainer | None = None) -> FastAPI:
    app_container = container or AppContainer()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.container = app_container
        try:
            await app_container.startup()
            yield
        finally:
            await app_container.shutdown()

    app = FastAPI(
        title="QPanel",
        version="1.0.0",
        docs_url="/api/docs" if app_container.settings.app_env != "production" else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.container = app_container

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlparse

                origin_host = urlparse(origin).netloc.strip().lower()
                req_host = (
                    request.headers.get("x-forwarded-host")
                    or request.headers.get("host")
                    or request.url.netloc
                )
                req_host_clean = req_host.split(",")[0].strip().lower()
                if not origin_host or origin_host != req_host_clean:
                    return JSONResponse(
                        status_code=403,
                        content={
                            "success": False,
                            "error": {
                                "code": "CSRF_ORIGIN_MISMATCH",
                                "message": "跨站请求来源校验未通过",
                            },
                        },
                    )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.exception_handler(HTTPException)
    async def _http_exc_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict) and "code" in exc.detail:
            err = exc.detail
        else:
            err = {"code": f"HTTP_{exc.status_code}", "message": str(exc.detail)}
        return JSONResponse(status_code=exc.status_code, content={"success": False, "error": err})

    @app.exception_handler(RequestValidationError)
    async def _validation_exc_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", ()))
        return JSONResponse(
            status_code=422,
            content={
                "success": False,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": f"请求参数格式有误 ({loc})",
                },
            },
        )

    @app.get("/health")
    async def root_health() -> dict[str, Any]:
        return {"status": "ok"}

    app.include_router(create_api_router())

    @app.api_route(
        "/api/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    async def api_not_found(rest: str):
        _ = rest
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": {"code": "NOT_FOUND", "message": "API 路径不存在"}},
        )

    # Serve compiled Vite SPA static bundle inside the single unified `qpanel` container
    dist_path = Path(app_container.settings.frontend_dist_dir)
    if dist_path.is_dir():
        resolved_dist = dist_path.resolve()
        assets_dir = resolved_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="spa-assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            if full_path == "api" or full_path.startswith("api/"):
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "error": {"code": "NOT_FOUND", "message": "API 路径不存在"}},
                )
            if "\x00" in full_path:
                return JSONResponse(
                    status_code=404,
                    content={"ok": False, "error": {"code": "NOT_FOUND", "message": "路径不存在"}},
                )
            try:
                candidate = (resolved_dist / full_path).resolve()
            except (ValueError, OSError):
                candidate = resolved_dist
            if full_path and candidate.is_relative_to(resolved_dist) and candidate.is_file():
                return FileResponse(str(candidate))
            index_file = resolved_dist / "index.html"
            if index_file.is_file():
                return FileResponse(str(index_file))
            raise HTTPException(status_code=404, detail={"code": "SPA_NOT_BUILT", "message": "前端资源尚未构建"})

    return app


def get_asgi_app() -> FastAPI:
    return create_app()
