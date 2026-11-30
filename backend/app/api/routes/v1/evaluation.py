"""评估接口：列出评估集与历史报告、按需跑一次检索评测。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool

from app.api.deps import require_token
from app.core.config import Settings, get_settings

router = APIRouter(prefix="/eval", tags=["evaluation"], dependencies=[Depends(require_token)])


@router.get("/sets")
def sets(settings: Settings = Depends(get_settings)) -> dict:
    base = Path(settings.data_root) / "evaluation"
    items = []
    for f in sorted(base.glob("eval_set_*.json"), reverse=True)[:20]:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            items.append({"name": f.name, "size": len(data.get("items") or [])})
        except Exception:  # noqa: BLE001
            continue
    return {"sets": items}


@router.get("/reports")
def reports(settings: Settings = Depends(get_settings)) -> dict:
    base = Path(settings.data_root) / "evaluation" / "reports"
    items = []
    for f in sorted(base.glob("eval_*.md"), reverse=True)[:30]:
        items.append({"name": f.stem, "size": f.stat().st_size})
    return {"reports": items}


@router.get("/reports/{name}")
def report(name: str, settings: Settings = Depends(get_settings)) -> dict:
    base = Path(settings.data_root) / "evaluation" / "reports"
    path = base / f"{name}.md"
    if not path.is_file():
        raise HTTPException(404, f"报告不存在：{name}")
    return {"name": name, "markdown": path.read_text(encoding="utf-8")}


@router.post("/run")
async def run_eval(
    eval_set: str = "eval_set_40.json",
    configs: str = "bm25,hybrid",
    top_k: int = 10,
    settings: Settings = Depends(get_settings),
) -> dict:
    """跑一次检索评测（懒加载模型，首次会比较慢）。"""
    src = str(settings.root / "src")
    if src not in sys.path:
        sys.path.insert(0, src)

    def _run() -> dict:
        from evaluation import EvalRunner, load_eval_set

        base = Path(settings.data_root) / "evaluation"
        items = load_eval_set(base / eval_set)
        db = Path(settings.data_root) / "databases"
        runner = EvalRunner(
            vector_db_dir=db / "vector_dbs",
            documents_dir=db / "company_documents",
            bm25_db_dir=db / "bm25_dbs",
            top_n=top_k,
        )
        report = runner.run(items, [c.strip() for c in configs.split(",") if c.strip()])
        return report

    return await run_in_threadpool(_run)
