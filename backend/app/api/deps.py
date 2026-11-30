"""依赖注入：Pipeline / MemoryManager 都是重对象，进程内单例 + 线程安全懒加载。"""
from __future__ import annotations

import threading
from typing import Any, Optional

from fastapi import Depends, Header, HTTPException, status

from app.core.config import Settings, get_settings

_lock = threading.Lock()
_pipeline: Any = None
_memory: Any = None


def get_pipeline(settings: Settings = Depends(get_settings)) -> Any:
    """进程内单例 Pipeline（检索索引只读复用；建库类操作不要走这里）。"""
    global _pipeline
    if _pipeline is None:
        with _lock:
            if _pipeline is None:
                import sys

                sys.path.insert(0, str(settings.root / "src"))
                from pipeline import Pipeline, configs

                _pipeline = Pipeline(settings.data_root, run_config=configs["base"])
    return _pipeline


def get_memory(settings: Settings = Depends(get_settings)) -> Any:
    global _memory
    if _memory is None:
        with _lock:
            if _memory is None:
                from memory import MemoryManager

                _memory = MemoryManager(prefer=settings.memory_backend)
    return _memory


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
