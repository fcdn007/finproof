"""评测集构建：把 Doc2Query 生成的问题变成「问题 → 正确切片」的标注。

为什么能用生成的问题做 gold：每条问题都是模型**看着某个具体 chunk**生成的，
所以该 chunk 的 ``(sha1, page)`` 就是天然标注，不需要人工标注，也不存在
「问题与文档不同源」的问题。

三点注意事项（写进报告口径里）：

1. 生成的问题可能复用了原文措辞，因此 BM25 类配置会被高估——看**相对差异**
   （如加不加 Doc2Query 索引、换切分粒度）比看绝对值有意义。
2. 按报告分层抽样，避免长报告（年报 296 个 chunk）压过短研报。
3. 同一 chunk 只取前 ``per_chunk`` 条问题，降低同源重复。
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Dict, List, Optional

DEFAULT_REPORTS_DIR = (
    Path(__file__).resolve().parents[3]
    / "data"
    / "stock_data"
    / "databases"
    / "chunked_reports"
)
DEFAULT_EVAL_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "evaluation"
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).lower()


def build_eval_set(
    reports_dir: Optional[Path] = None,
    sample: int = 150,
    seed: int = 42,
    per_chunk: int = 2,
    min_chars: int = 8,
    max_chars: int = 80,
    company: Optional[str] = None,
) -> List[Dict]:
    """从分块产物里的 ``generated_questions`` 抽样，返回评测样本列表。"""
    reports_dir = Path(reports_dir) if reports_dir else DEFAULT_REPORTS_DIR
    files = sorted(reports_dir.glob("*.json"))
    if not files:
        raise FileNotFoundError(f"没有找到分块产物：{reports_dir}")

    pools: Dict[str, List[Dict]] = {}
    seen = set()
    for path in files:
        data = json.loads(path.read_text(encoding="utf-8"))
        meta = data.get("metainfo") or {}
        content = data.get("content") or {}
        pages = content.get("pages") or []
        # page -> (sha1, file_name)
        page_index: Dict[int, Dict] = {}
        for page in pages:
            if page.get("page") is not None:
                page_index[int(page["page"])] = page
        chunks = content.get("chunks") or []
        items: List[Dict] = []
        for chunk in chunks:
            questions = chunk.get("generated_questions") or []
            if not questions:
                continue
            page = chunk.get("page")
            if page is None:
                continue
            page_meta = page_index.get(int(page), {})
            sha1 = chunk.get("sha1") or page_meta.get("sha1") or ""
            file_name = chunk.get("file_name") or page_meta.get("file_name") or path.stem
            for question in questions[:per_chunk]:
                question = (question or "").strip()
                if not (min_chars <= len(question) <= max_chars):
                    continue
                key = _norm(question)
                if key in seen:
                    continue
                seen.add(key)
                items.append(
                    {
                        "question": question,
                        "company": meta.get("company_name") or "",
                        "gold_sha1": str(sha1),
                        "gold_page": int(page),
                        "gold_file": file_name,
                        "report": path.stem,
                        "chunk_preview": (chunk.get("text") or "")[:160],
                    }
                )
        if items:
            pools[path.stem] = items

    if not pools:
        raise RuntimeError("所有分块都没有 generated_questions，请先运行 finproof doc2query")

    total = sum(len(v) for v in pools.values())
    if sample and sample < total:
        rng = random.Random(seed)
        chosen: List[Dict] = []
        # 按报告占比分配名额，至少 1 条
        for name, items in sorted(pools.items()):
            quota = max(1, round(sample * len(items) / total))
            rng.shuffle(items)
            chosen.extend(items[:quota])
        rng.shuffle(chosen)
        chosen = chosen[:sample]
    else:
        chosen = [item for items in pools.values() for item in items]
        random.Random(seed).shuffle(chosen)

    for idx, item in enumerate(chosen, start=1):
        item["id"] = f"q{idx:04d}"
    return chosen


def save_eval_set(items: List[Dict], path: Optional[Path] = None) -> Path:
    path = Path(path) if path else DEFAULT_EVAL_DIR / f"eval_set_{len(items)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "n": len(items),
        "gold_granularity": "page",
        "source": "doc2query/generated_questions",
        "items": items,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_eval_set(path: Path) -> List[Dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data.get("items", data if isinstance(data, list) else [])
