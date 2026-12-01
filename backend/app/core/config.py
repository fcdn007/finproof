"""运行时配置：统一从仓库根目录的 .env 读取，与 CLI / Web API 共用同一套变量。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> 仓库根
ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "finproof API"
    host: str = "127.0.0.1"
    port: int = 8000
    debug: bool = False

    # 前端开发服务器 + 允许的来源
    cors_origins: List[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8501",
        ]
    )

    # 数据根目录（与 Pipeline 一致）
    data_root: Path = ROOT / "data" / "stock_data"

    # 单用户 MVP：配了就要求 Authorization: Bearer <token> 或 X-API-Token
    api_token: str = ""

    # ── 多用户 Auth（JWT）──────────────────────────────────────────────
    # SECRET_KEY 生产必须通过 .env 覆盖；不覆盖则使用开发默认值
    secret_key: str = "finproof-dev-secret-key-change-me-in-prod"
    algorithm: str = "HS256"
    # access token 有效期（分钟），默认 7 天
    access_token_expire_minutes: int = 60 * 24 * 7

    # 默认推理参数
    default_mode: str = "auto"           # auto | reactive | deliberative | rag
    default_model: str = "qwen-plus"
    memory_backend: str = "auto"         # auto | es | sqlite
    default_session: str = "web"

    # SSE
    sse_heartbeat_seconds: float = 15.0

    @property
    def root(self) -> Path:
        return ROOT


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
