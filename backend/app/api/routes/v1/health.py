from __future__ import annotations

import sys
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import get_settings
from app.core.config import Settings

router = APIRouter(tags=["health"])


@router.get("/health")
def health(settings: Settings = Depends(get_settings)) -> dict:
    return {
        "status": "ok",
        "app": settings.app_name,
        "python": sys.version.split()[0],
        "data_root": str(settings.data_root),
        "auth_required": bool(settings.api_token),
    }


@router.get("/health/ready")
def ready(settings: Settings = Depends(get_settings)) -> dict:
    """就绪探针：只检查关键产物是否存在，不触发加载。"""
    from pathlib import Path

    db = Path(settings.data_root) / "databases"
    checks = {
        "chunked_reports": (db / "chunked_reports").is_dir(),
        "vector_dbs": (db / "vector_dbs").is_dir(),
        "company_documents": (db / "company_documents").is_dir(),
        "reports_markdown": (Path(settings.data_root) / "debug_data" / "03_reports_markdown").is_dir(),
    }
    ok: bool = all(checks.values())
    return {"status": "ready" if ok else "degraded", "checks": checks}
