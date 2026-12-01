"""知识库运维接口：统计、健康度报告、切片版本、方法库（Skill）、文件管理、重建索引。"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool

from app.api.deps import get_current_user, get_pipeline, require_admin
from app.core.config import Settings, get_settings

router = APIRouter(prefix="/kb", tags=["knowledge-base"], dependencies=[Depends(get_current_user)])

_SUBSET_FIELDS = ["sha1", "file_name", "company_name"]


def _kb_dirs(settings: Settings) -> dict[str, Path]:
    """知识库相关目录：源 PDF、解析 markdown、分块报告。"""
    data = Path(settings.data_root)
    return {
        "pdf": data / "pdf_reports",
        "markdown": data / "debug_data" / "03_reports_markdown",
        "chunked": data / "databases" / "chunked_reports",
        "vector": data / "databases" / "vector_dbs",
        "company_docs": data / "databases" / "company_documents",
        "bm25": data / "databases" / "bm25_dbs",
        "subset": data / "subset.csv",
    }


def _read_subset(path: Path) -> List[dict]:
    if not path.is_file():
        return []
    for enc in ("utf-8", "gbk"):
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                return list(csv.DictReader(f))
        except UnicodeDecodeError:
            continue
    raise HTTPException(500, f"无法读取 {path.name}：编码不是 utf-8/gbk")


def _write_subset(path: Path, rows: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=_SUBSET_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: (row.get(k) or "") for k in _SUBSET_FIELDS})


def _stem(value: str) -> str:
    return os.path.splitext(value or "")[0]


def _company_map(rows: List[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for row in rows:
        file_name = str(row.get("file_name") or "")
        company = str(row.get("company_name") or "")
        mapping[file_name] = company
        if file_name:
            mapping[_stem(file_name)] = company
    return mapping


def _clear_dir(path: Path) -> None:
    if not path.is_dir():
        return
    for child in list(path.iterdir()):
        if child.is_file() or child.is_symlink():
            child.unlink()
        else:
            shutil.rmtree(child)


# ---- 后台重建任务（单线程队列，进程内） ----
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _set_job(job_id: str, **fields: Any) -> None:
    with _jobs_lock:
        _jobs[job_id].update(fields)


def _swap_dir(tmp: Path, real: Path) -> None:
    """把临时目录的内容原子地换进真实目录（旧的清掉，失败的临时目录删掉）。"""
    real.parent.mkdir(parents=True, exist_ok=True)
    _clear_dir(real)
    if tmp.is_dir():
        for child in list(tmp.iterdir()):
            shutil.move(str(child), str(real / child.name))
        tmp.rmdir()


def _run_rebuild(job_id: str, data_root: str) -> None:
    from finproof.pipeline import Pipeline, configs

    try:
        pipeline = Pipeline(Path(data_root), run_config=configs["base"])
        # 先把输入指纹同步为「当前」，让 MinerU 只补解析缺失/变更的 markdown，
        # 而不是因为 PDF 集合变化把已有配额全部重烧一遍。
        _set_job(job_id, step="sync-state")
        signature = pipeline._compute_input_signature()
        pipeline._update_state(signature, {})

        _set_job(job_id, step="parse-pdfs")
        pipeline.parse_pdf_reports()  # mineru 默认：只解析缺失 markdown 的 PDF

        _set_job(job_id, step="chunk-reports")
        pipeline.chunk_reports()

        # 向量库/合并文档/BM25 先写临时目录，全部成功后再替换，避免半成品覆盖可用索引。
        _set_job(job_id, step="build-vector")
        db = pipeline.paths.databases_path
        tmp_vector = db / "vector_dbs.tmp"
        tmp_company = db / "company_documents.tmp"
        pipeline.paths.vector_db_dir = tmp_vector
        pipeline.paths.company_documents_dir = tmp_company
        pipeline.create_vector_dbs()
        _swap_dir(tmp_vector, db / "vector_dbs")
        _swap_dir(tmp_company, db / "company_documents")

        _set_job(job_id, step="build-bm25")
        tmp_bm25 = db / "bm25_dbs.tmp"
        pipeline.paths.bm25_db_path = tmp_bm25
        pipeline.create_bm25_db(use_generated_questions=False)
        _swap_dir(tmp_bm25, db / "bm25_dbs")

        _set_job(job_id, status="done", step="done", finished_at=time.time())
    except Exception as exc:  # noqa: BLE001 - 后台任务要把失败暴露给前端
        _set_job(job_id, status="failed", step="failed", error=str(exc), finished_at=time.time())


def _start_rebuild(data_root: str) -> dict:
    with _jobs_lock:
        if any(j["status"] == "running" for j in _jobs.values()):
            raise HTTPException(409, "已有重建任务在运行，请等待完成")
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {
            "id": job_id,
            "status": "running",
            "step": "queued",
            "error": None,
            "started_at": time.time(),
            "finished_at": None,
        }
    threading.Thread(target=_run_rebuild, args=(job_id, data_root), daemon=True).start()
    return _jobs[job_id]


# ---- 文件管理接口 ----
@router.get("/files")
def list_files(settings: Settings = Depends(get_settings)) -> dict:
    dirs = _kb_dirs(settings)
    companies = _company_map(_read_subset(dirs["subset"]))
    items = []
    for p in sorted(dirs["pdf"].glob("*.pdf")):
        st = p.stat()
        items.append(
            {
                "name": p.name,
                "size": st.st_size,
                "modified_at": st.st_mtime,
                "company": companies.get(p.name) or companies.get(p.stem) or "",
                "markdown": (dirs["markdown"] / f"{p.stem}.md").is_file(),
            }
        )
    return {"files": items, "dir": str(dirs["pdf"])}


def _safe_name(name: str) -> str:
    name = os.path.basename((name or "").strip())
    if not name:
        raise HTTPException(400, "缺少文件名（name）")
    if name != os.path.basename(name) or "/" in name or "\\" in name:
        raise HTTPException(400, "文件名不能包含路径分隔符")
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "仅支持 .pdf 文件")
    return name


def _upsert_subset_row(rows: List[dict], file_name: str, company: Optional[str], sha1: str) -> None:
    target_stem = _stem(file_name)
    for row in rows:
        if _stem(str(row.get("file_name") or "")) == target_stem:
            row["file_name"] = file_name
            row["sha1"] = sha1 or row.get("sha1", "")
            if company:
                row["company_name"] = company
            return
    rows.append({"sha1": sha1, "file_name": file_name, "company_name": company or ""})


@router.post("/files", status_code=201)
async def upload_file(
    request: Request,
    company: str = Query(..., min_length=1, description="公司名（写入 subset.csv 的 company_name）"),
    name: Optional[str] = Query(None, description="目标文件名，默认取前端上传文件名"),
    settings: Settings = Depends(get_settings),
    _: Any = Depends(require_admin),
) -> dict:
    body = await request.body()
    if not body:
        raise HTTPException(400, "文件内容为空")
    file_name = _safe_name(name or "")
    dirs = _kb_dirs(settings)
    dirs["pdf"].mkdir(parents=True, exist_ok=True)
    target = dirs["pdf"] / file_name
    if target.is_file():
        raise HTTPException(409, f"文件已存在：{file_name}（如需替换请用 PUT）")
    target.write_bytes(body)
    rows = _read_subset(dirs["subset"])
    _upsert_subset_row(rows, file_name, company, hashlib.sha1(body).hexdigest())
    _write_subset(dirs["subset"], rows)
    return {
        "name": file_name,
        "size": len(body),
        "company": company,
        "markdown": False,
    }


@router.put("/files/{name}")
async def replace_file(
    name: str,
    request: Request,
    company: Optional[str] = Query(None, description="可选：同时更新公司名"),
    settings: Settings = Depends(get_settings),
    _: Any = Depends(require_admin),
) -> dict:
    body = await request.body()
    if not body:
        raise HTTPException(400, "文件内容为空")
    file_name = _safe_name(name)
    dirs = _kb_dirs(settings)
    target = dirs["pdf"] / file_name
    if not target.is_file():
        raise HTTPException(404, f"文件不存在：{file_name}")
    target.write_bytes(body)
    # 旧 markdown 已失效，删掉让重建任务重新解析这一份
    (dirs["markdown"] / f"{target.stem}.md").unlink(missing_ok=True)
    rows = _read_subset(dirs["subset"])
    _upsert_subset_row(rows, file_name, company, hashlib.sha1(body).hexdigest())
    _write_subset(dirs["subset"], rows)
    return {"name": file_name, "size": len(body), "markdown": False}


@router.delete("/files/{name}")
def delete_file(
    name: str,
    settings: Settings = Depends(get_settings),
    _: Any = Depends(require_admin),
) -> dict:
    file_name = _safe_name(name)
    dirs = _kb_dirs(settings)
    target = dirs["pdf"] / file_name
    if not target.is_file():
        raise HTTPException(404, f"文件不存在：{file_name}")
    stem = target.stem
    target.unlink()
    (dirs["markdown"] / f"{stem}.md").unlink(missing_ok=True)
    # 分块报告按 md 名（stem）落盘，删除该文件对应的所有分块
    if dirs["chunked"].is_dir():
        for p in list(dirs["chunked"].iterdir()):
            if p.name.startswith(stem):
                p.unlink()
    rows = [r for r in _read_subset(dirs["subset"]) if _stem(str(r.get("file_name") or "")) != stem]
    _write_subset(dirs["subset"], rows)
    return {"name": file_name, "deleted": True}


# ---- 重建索引 ----
@router.post("/rebuild")
def rebuild_index(
    settings: Settings = Depends(get_settings),
    _: Any = Depends(require_admin),
) -> dict:
    """触发后台重建：解析缺失 markdown → 分块 → 向量库 + 合并文档 + BM25。"""
    return _start_rebuild(settings.data_root)


@router.get("/rebuild/status")
def rebuild_status() -> dict:
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: j.get("started_at") or 0, reverse=True)
    return {"jobs": jobs[:5]}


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
    from finproof.memory.skill import list_skills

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
    from finproof.memory.skill import load_skill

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
