# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""FastAPI 应用入口。

启动时拉起飞书 WS 长连接（接收审批卡片回调，免公网）。
前端构建产物（若存在）由本服务托管 static/。
"""
from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import admin_router, auth_router, request_router

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = FastAPI(title="Kiro 账号管理平台（积分池版）", version="3.0.0-dev")

class JsonCharsetMiddleware:
    """所有 JSON 响应声明 charset=utf-8。

    Starlette 的 JSONResponse（含 HTTPException / 校验错误的默认处理）只写 `application/json`，
    Safari 遇到没声明字符集的响应会把中文显示成乱码（Chrome 默认按 UTF-8 解析所以正常）。
    在 ASGI 层统一补上，路由和异常处理都不用改。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def _send(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (k, b"application/json; charset=utf-8")
                    if k.lower() == b"content-type" and v.strip().lower() == b"application/json" else (k, v)
                    for k, v in message.get("headers", [])]
            await send(message)

        await self.app(scope, receive, _send)


app.add_middleware(JsonCharsetMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_url],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router.router)
app.include_router(request_router.router)
app.include_router(admin_router.router)


@app.get("/api/health")
def health():
    return {"status": "ok", "version": app.version}


@app.on_event("startup")
def _startup():
    if len(settings.jwt_secret) < 32:
        logger.error("JWT_SECRET 未配置或少于 32 个字符：登录与所有 API 将拒绝服务，请在 .env 配置随机长字符串")
    # 仅在配置了飞书凭证时启动 WS（测试/本地无凭证时跳过）
    if settings.feishu_app_id and settings.feishu_app_secret:
        try:
            from app.feishu_ws import start_ws_client
            start_ws_client()
        except Exception:
            logger.exception("启动飞书 WS 失败（不影响 HTTP 服务）")
    else:
        logger.info("未配置飞书凭证，跳过 WS 长连接启动")
    if settings.recover_approved_within_hours > 0:
        import threading
        threading.Thread(target=_recover_stuck_requests, daemon=True).start()


def _recover_stuck_requests():
    """恢复执行中途重启留下的 approved 申请。启动时扫一次；STALE 秒后再扫一次，
    覆盖重启前刚点通过、启动时还没到「卡住」判定时间的申请。"""
    import time

    from app.approval import STALE_APPROVED_SECONDS, ApprovalService

    for delay in (0, STALE_APPROVED_SECONDS + 5):
        time.sleep(delay)
        try:
            ids = ApprovalService().recover_stuck()
            if ids:
                logger.info("自动恢复了 %d 条卡住的申请: %s", len(ids), ", ".join(ids))
        except Exception:  # noqa: BLE001 - 恢复失败不影响服务，管理员仍可手动重试
            logger.exception("自动恢复卡住的申请失败")


# 托管前端构建产物（可选）。
# 前端是 BrowserRouter（history 模式），/auth/callback、/admin 等是客户端路由，
# 磁盘上无对应文件。StaticFiles 默认会对这些路径返回 404，故需 SPA fallback：
# 真实静态资源走 StaticFiles，其余非 /api 路径一律回退 index.html 交前端路由处理。
def resolve_static(root: str, full_path: str) -> str | None:
    """把请求路径映射到 root 目录内的真实文件；越界（如「..%2f」解码后的 ../）或不存在返回 None。"""
    if not full_path:
        return None
    root = os.path.realpath(root)
    candidate = os.path.realpath(os.path.join(root, full_path))
    if os.path.commonpath([root, candidate]) != root or not os.path.isfile(candidate):
        return None
    return candidate


_static = os.path.join(os.path.dirname(__file__), "..", "static")
if os.path.isdir(_static):
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    # 静态资源（js/css/图片等）挂在 /assets
    _assets = os.path.join(_static, "assets")
    if os.path.isdir(_assets):
        app.mount("/assets", StaticFiles(directory=_assets), name="assets")

    _index = os.path.join(_static, "index.html")

    @app.get("/{full_path:path}")
    def spa_fallback(full_path: str):
        # /api/* 已由上面的路由处理；走到这里的非 api 路径一律回退 SPA 入口。
        # 只允许返回 static 目录内的文件：路径参数已做过百分号解码，「..%2f」会变成「../」，
        # 必须按真实路径校验，否则可以读到 static 之外的文件（如 backend/.env）。
        candidate = resolve_static(_static, full_path)
        if candidate:
            return FileResponse(candidate)
        return FileResponse(_index)