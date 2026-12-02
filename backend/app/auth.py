# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""JWT 认证与依赖。

飞书 OAuth 回调后签发 JWT（载 open_id/name），前端持 Bearer 调 API。
管理员判定按 settings.admin_id_set()。
"""
from __future__ import annotations

import time

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import settings

_ALGO = "HS256"
_TTL = 7 * 24 * 3600  # 7 天

_MIN_SECRET_LEN = 32

_bearer = HTTPBearer(auto_error=False)


def _secret() -> str:
    """签名密钥。未配置或过短时拒绝服务（fail closed）：空密钥签出的 token 任何人都能伪造。"""
    secret = settings.jwt_secret or ""
    if len(secret) < _MIN_SECRET_LEN:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            f"服务端未配置 JWT_SECRET（至少 {_MIN_SECRET_LEN} 个字符）")
    return secret


def issue_token(open_id: str, name: str, email: str = "") -> str:
    """email = 飞书 OAuth 拿到的邮箱（email 或 enterprise_email），供 REQUIRE_FEISHU_EMAIL_MATCH 校验。"""
    payload = {"sub": open_id, "name": name, "iat": int(time.time()),
               "exp": int(time.time()) + _TTL}
    if email:
        payload["email"] = email
    return jwt.encode(payload, _secret(), algorithm=_ALGO)


def _decode(token: str) -> dict:
    secret = _secret()
    try:
        return jwt.decode(token, secret, algorithms=[_ALGO])
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, f"无效 token: {exc}")


class CurrentUser:
    def __init__(self, open_id: str, name: str, email: str = ""):
        self.open_id = open_id
        self.name = name
        self.email = email  # 飞书登录邮箱；旧 token 或飞书没给邮箱权限时为空
        self.is_admin = open_id in settings.admin_id_set()


def current_user(cred: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> CurrentUser:
    if cred is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "缺少认证")
    data = _decode(cred.credentials)
    return CurrentUser(open_id=data["sub"], name=data.get("name", ""), email=data.get("email", ""))


def require_admin(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "需要管理员权限")
    return user