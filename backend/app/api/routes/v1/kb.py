"""知识库运维接口：统计、健康度报告、切片版本、方法库（Skill）。全部只读或轻量计算。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.api.deps import get_pipeline, require_token
from app.core.config import Settings, get_settings

router = APIRouter(prefix="/kb", tags=["knowledge-base"], dependencies=[Depends(require_token)])


def _src(settings: Settings) -> None:
    p = str(settings.root / "src")
    if p not in sys.path:
        sys.path.insert(0, p)


@router.get("/stats")
def stats(settings: Settings = Depends(get_settings), pipeline: Any = Depends(get_pipeline)) -> dict:
    """每个公司的分块数、页数、报告数，以及全局 markdown 数量。"""
    db = Path(settings.data_root) / "databases"
    docs_dir = db / "company_documents"
    md_dir = Path(settings.data_root) / "debug_data" / "03_reports_markdown"
    companies: List[dict] = []
    for f in sorted(docs_dir.glob("*.json")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            content = data.get("content") or {}
            companies.append(
                {
                    "company": f.stem,
                    "chunks": len(content.get("chunks") or []),
                    "pages": len(content.get("pages") or []),
                }
            )
        except Exception:  # noqa: BLE001 - 坏文件跳过，不要让统计接口 500
            continue
    return {
        "companies": companies,
        "reports_markdown": len(list(md_dir.glob("*.md"))) if md_dir.is_dir() else 0,
        "bm25_dbs": [p.stem for p in (db / "bm25_dbs").glob("*.pkl")],
        "vector_dbs": [p.stem for p in (db / "vector_dbs").glob("*.faiss")],
    }


@router.get("/health/reports")
def health_reports(settings: Settings = Depends(get_settings)) -> dict:
    """列出已生成的知识库健康度报告（文件名 + 总分，不重算）。"""
    base = Path(settings.data_root) / "databases" / "knowledge" / "health_reports"
    items = []
    for f in sorted(base.glob("*.json"), reverse=True)[:20]:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            items.append(
                {
                    "name": f.stem,
                    "overall_health_score": data.get("overall_health_score"),
                    "health_level": data.get("health_level"),
                    "generated_at": data.get("generated_at") or data.get("timestamp"),
                }
            )
        except Exception:  # noqa: BLE001
            items.append({"name": f.stem})
    return {"reports": items, "dir": str(base)}


@router.get("/health/{name}")
def health_report(name: str, settings: Settings = Depends(get_settings)) -> dict:
    base = Path(settings.data_root) / "databases" / "knowledge" / "health_reports"
    path = base / f"{name}.json"
    if not path.is_file():
        raise HTTPException(404, f"报告不存在：{name}")
    return json.loads(path.read_text(encoding="utf-8"))


@router.get("/versions")
def versions(settings: Settings = Depends(get_settings)) -> dict:
    """切片版本清单（manifest 里的参数与统计）。"""
    base = Path(settings.data_root) / "databases" / "versions"
    items = []
    for d in sorted(base.iterdir()) if base.is_dir() else []:
        manifest = d / "manifest.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            items.append(
                {
                    "version_id": data.get("version_id") or d.name,
                    "params": data.get("params") or {},
                    "stats": data.get("stats") or {},
                    "created_at": data.get("created_at"),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return {"versions": items}


@router.get("/skills")
def skills(settings: Settings = Depends(get_settings)) -> dict:
    _src(settings)
    from memory.skill import list_skills

    items = []
    for s in list_skills():
        items.append(
            {
                "name": s.name,
                "title": s.title,
                "description": s.description,
                "steps": len(s.steps or []),
                "created_at": s.created_at,
                "source_session": s.source_session,
            }
        )
    return {"skills": items}


@router.get("/skills/{name}")
def skill_detail(name: str, settings: Settings = Depends(get_settings)) -> dict:
    _src(settings)
    from memory.skill import load_skill

    try:
        s = load_skill(name)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {
        "name": s.name,
        "title": s.title,
        "description": s.description,
        "steps": s.steps,
        "source_session": s.source_session,
        "source_msg_ids": s.source_msg_ids,
        "created_at": s.created_at,
    }
