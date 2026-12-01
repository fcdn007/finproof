"""依赖注入：Pipeline / MemoryManager / UserStore 都是重对象，进程内单例 + 线程安全懒加载。"""
from __future__ import annotations

import threading
from typing import Any, Optional

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings
from app.core.security import verify_token

_lock = threading.Lock()
_pipeline: Any = None
_memory: Any = None
_user_store: Any = None

_bearer = HTTPBearer(auto_error=False)


def get_pipeline(settings: Settings = Depends(get_settings)) -> Any:
    """进程内单例 Pipeline（检索索引只读复用；建库类操作不要走这里）。"""
    global _pipeline
    if _pipeline is None:
        with _lock:
            if _pipeline is None:
                from finproof.pipeline import Pipeline, configs

                _pipeline = Pipeline(settings.data_root, run_config=configs["base"])
    return _pipeline


def get_memory(settings: Settings = Depends(get_settings)) -> Any:
    global _memory
    if _memory is None:
        with _lock:
            if _memory is None:
                from finproof.memory import MemoryManager

                _memory = MemoryManager(prefer=settings.memory_backend)
    return _memory


def get_user_store() -> Any:
    global _user_store
    if _user_store is None:
        with _lock:
            if _user_store is None:
                from app.services.user_store import UserStore

                _user_store = UserStore()
    return _user_store


async def require_token(
    settings: Settings = Depends(get_settings),
    authorization: Optional[str] = Header(default=None),
    x_api_token: Optional[str] = Header(default=None),
) -> None:
    """单用户 MVP：配了 API_TOKEN 才校验；支持 Bearer 与 X-API-Token 两种头。"""
    if not settings.api_token:
        return
    token = x_api_token
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if token != settings.api_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="无效的 API Token")


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    store: Any = Depends(get_user_store),
) -> Any:
    """JWT 多用户鉴权：解析 Bearer token → 取用户 → 校验启用状态。"""
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录：缺少 Authorization: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = verify_token(credentials.credentials)
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已过期或 token 无效，请重新登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = store.get_by_id(payload.get("sub"))
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="用户不存在")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="账号已被禁用")
    return user


def require_admin(user: Any = Depends(get_current_user)) -> Any:
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    return user
