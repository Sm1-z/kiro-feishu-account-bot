# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""认证路由：飞书 OAuth 登录 + 当前用户信息。"""
from __future__ import annotations

import logging
import secrets

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app import feishu
from app.auth import CurrentUser, current_user, issue_token
from app.config import settings
from app.resolver import Resolver, suggest_new_username

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger(__name__)

# OAuth state 防登录 CSRF：登录时把随机 state 写进 HttpOnly cookie，回调时要求 URL 里的 state
# 与 cookie 一致。state 绑定发起登录的浏览器，且不依赖进程内存（多实例部署也成立）。
_STATE_COOKIE = "kiro_oauth_state"
_STATE_TTL = 600


def _secure_cookie() -> bool:
    return settings.feishu_redirect_uri.startswith("https://")


@router.get("/feishu/login")
def feishu_login():
    state = secrets.token_urlsafe(24)
    resp = RedirectResponse(feishu.oauth_authorize_url(state))
    resp.set_cookie(_STATE_COOKIE, state, max_age=_STATE_TTL, httponly=True, samesite="lax",
                    secure=_secure_cookie(), path="/api/auth/feishu")
    return resp


def _back_to_login(error: str) -> RedirectResponse:
    """回调失败时 302 回登录页并带错误码（登录页显示中文提示），比直接给浏览器一段 JSON 友好。"""
    resp = RedirectResponse(f"{settings.frontend_url}/login?error={error}", status_code=302)
    resp.delete_cookie(_STATE_COOKIE, path="/api/auth/feishu")
    return resp


@router.get("/feishu/callback")
def feishu_callback(request: Request, code: str = "", state: str = ""):
    expected = request.cookies.get(_STATE_COOKIE, "")
    if not state or not expected or not secrets.compare_digest(state, expected):
        # state cookie 有效期 600 秒：超时、换了浏览器、或重复使用旧的回调链接都会走到这里
        return _back_to_login("state_expired")
    try:
        info = feishu.oauth_exchange_user(code) if code else {}
    except Exception:  # noqa: BLE001
        logger.exception("飞书 OAuth 换取用户信息失败")
        info = {}
    if not info.get("open_id"):
        return _back_to_login("oauth_failed")
    token = issue_token(info["open_id"], info["name"], info.get("email", ""))
    # token 放在 URL fragment（#）里：不会发给服务器，也不会出现在访问日志和 Referer 中
    resp = RedirectResponse(f"{settings.frontend_url}/auth/callback#token={token}")
    resp.delete_cookie(_STATE_COOKIE, path="/api/auth/feishu")
    return resp


@router.get("/me")
def me(user: CurrentUser = Depends(current_user)):
    from app import pool, usage
    from app.provisioner import live_status_map

    resolver = Resolver()
    accounts = resolver.accounts_of(user.open_id)
    taken = resolver.store.all_usernames()

    # JOIN 积分池实况：映射表的 status 是平台操作时的快照，管理员在控制台直接移出 / 加入
    # 不会回写，以实况为准展示（拉取失败降级用快照，live_synced=False）。
    ids = [a.kiro_user_id for a in accounts]
    live, limits, month, live_synced = {}, {}, {}, True
    if ids:  # 没有账号就不查 AWS
        try:
            live = live_status_map()
        except Exception:
            live_synced = False
        try:
            limits = pool.effective_limits(ids)
        except Exception:
            limits = {}
        month = usage.get_current_month_usage_by_user()
    # 停用期间查不到生效上限，但个人上限保留着：显示「原上限（停用中）」而不是「无上限」
    kept = {}
    if live_synced and any(uid not in live for uid in ids):
        try:
            kept = pool.user_limit_map()
        except Exception:  # noqa: BLE001
            kept = {}
    out = []
    for a in accounts:
        d = dict(a.__dict__)
        uid = a.kiro_user_id
        lv = live.get(uid)
        d["live_synced"] = live_synced
        d["pool_status"] = lv["status"] if lv else None  # None = 不在积分池
        if uid in limits:
            eff = limits[uid]
            d["limit"] = eff["limit"] if eff else None
            d["limit_scope"] = eff["scope"] if eff else "NONE"
        else:
            d["limit"], d["limit_scope"] = None, None  # 查询失败（前端显示 —）
        d["limit_suspended"] = live_synced and lv is None and uid in kept
        if d["limit_suspended"]:
            d["limit"], d["limit_scope"] = kept[uid], "USER"
        mu = month.get(uid)
        d["month_credits"] = mu["credits"] if mu else (0.0 if month else None)
        out.append(d)

    return {
        "open_id": user.open_id,
        "name": user.name,
        "is_admin": user.is_admin,
        # REQUIRE_FEISHU_EMAIL_MATCH 开启时，前端用 feishu_email 预填并锁定申请表的邮箱
        "require_feishu_email_match": settings.require_feishu_email_match,
        "feishu_email": user.email,
        "accounts": out,
        "suggested_username": suggest_new_username(user.name, taken),
    }