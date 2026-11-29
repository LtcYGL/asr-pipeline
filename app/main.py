"""FastAPI 入口：API + 静态前端。master 由 entrypoint 作为独立进程启动。"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import db
from . import __version__
from .api.routes import router
from .config import API_TOKEN, DATA_DIR

log = logging.getLogger("api")
STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    log.info("API 启动，DATA_DIR=%s", DATA_DIR)
    yield


app = FastAPI(title="ASR Pipeline", version=__version__, lifespan=lifespan)
app.include_router(router)


_OPEN_PATHS = ("/api/health",)


@app.middleware("http")
async def _auth(request: Request, call_next):
    """可选口令：设了 ASR_API_TOKEN 就必须带上。

    事件流（EventSource）不能自定义请求头，所以同时接受 ?token= 查询参数。
    未设置时完全放行——默认部署是家里的可信局域网。
    """
    if API_TOKEN:
        path = request.url.path
        if path.startswith("/api") and path not in _OPEN_PATHS:
            tok = (request.headers.get("x-api-token")
                   or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
                   or request.query_params.get("token") or "")
            if tok != API_TOKEN:
                return JSONResponse({"detail": "需要访问口令"}, status_code=401)
    return await call_next(request)


class NoCacheStatic(StaticFiles):
    """静态资源加 no-cache：改前端后只需 docker cp，浏览器强校验 E-Tag 即拿新版。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


@app.get("/")
def index():
    p = STATIC / "index.html"
    if not p.exists():
        return JSONResponse({"error": "前端未安装"}, status_code=500)
    return FileResponse(str(p), media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """内联 SVG 图标，省一个 404 噪音（无头浏览器日志里最容易误判成资源缺失）。"""
    from fastapi.responses import Response
    svg = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
           b'<rect width="32" height="32" rx="7" fill="#0b0e14"/>'
           b'<g fill="#7dd3fc"><rect x="7" y="12" width="3" height="8" rx="1.5"/>'
           b'<rect x="12" y="8" width="3" height="16" rx="1.5"/>'
           b'<rect x="17" y="11" width="3" height="10" rx="1.5"/>'
           b'<rect x="22" y="14" width="3" height="4" rx="1.5"/></g></svg>')
    return Response(svg, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


if STATIC.exists():
    app.mount("/static", NoCacheStatic(directory=str(STATIC)), name="static")
