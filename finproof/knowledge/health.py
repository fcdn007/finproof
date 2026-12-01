"""知识库健康度检查：缺失 / 过期 / 冲突三项体检 + 加权评分。

参考 `reference/CASE-知识库处理/3-知识库健康度检查.py`，针对本项目做了三处必要改写：

1. **必须分批**：参考实现把整个知识库塞进一个 prompt（示例只有 5 条）。
   本项目 9 份报告 377 个 chunk，必须按批（默认 40 块）调用，再对分批结果做聚合。
2. **「过期」口径贴合财报**：财报是历史快照，不存在「今天过期」。
   这里的「时效」改判为：同一指标在不同报告/不同期次里数值或口径不一致，
   或本应出现最新期数据的位置缺失/依旧是旧期数据。
3. **chunk 要有稳定 id**：参考实现用 `chunk['id']`，本项目 chunk 没有 id 字段，
   这里用 `公司|sha1前8位|页码|序号` 组合生成，便于把 LLM 的发现映射回原文。

健康度总分沿用参考实现的权重：覆盖率 0.4 + 时效 0.3 + 一致性 0.3。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from finproof.llm.client import chat_json

DEFAULT_CHUNKS_PER_CALL = 40
MAX_CHUNK_CHARS = 700

_MISSING_SYSTEM = """你是企业财报知识库的完整性审计员。

给定「知识库分片」与「用户问题」，判断哪些问题在知识库里找不到可靠答案（缺少关键数据、只有口径没有数值、只有结论没有依据等）。

只输出 JSON：
{"missing_knowledge": [{"query": "原问题", "missing_aspect": "缺什么", "importance": "高/中/低", "suggested_content": "应补充的内容", "category": "指标类/业务类/风险类/其他"}],
 "coverage_score": 0.0~1.0,
 "completeness_analysis": "一句话结论"}"""

_OUTDATED_SYSTEM = """你是企业财报知识库的时效审计员。

注意：财报是历史快照，「过期」不等于「日期旧」。只有当下面情况才算时效问题：
1. 同一指标在不同报告/不同期次里数值或口径不一致（例如有的用 GAAP、有的用 Non-GAAP，或单位不同）；
2. 本应包含最新期数据的位置仍停留在旧期（例如 2025 年一季报点评里引用的仍是 2023 年数据且未说明）；
3. 同一指标出现「同比」但基期未标明，导致结论无法验证。

只输出 JSON：
{"outdated_knowledge": [{"chunk_id": "分片id", "content": "问题内容(截断)", "outdated_aspect": "口径/期次/单位", "severity": "高/中/低", "suggested_update": "建议"}],
 "freshness_score": 0.0~1.0,
 "update_recommendations": "一句话结论"}"""

_CONFLICT_SYSTEM = """你是企业财报知识库的一致性审计员。

在同一家公司不同券商研报 / 不同期次财报之间，找出同一指标的**数值或口径冲突**，例如：
营业收入、毛利率、产能利用率、ASP、资本开支、目标价等，在同一期次上给出不同数字，或单位/口径不同却并列比较。

只输出 JSON：
{"conflicting_knowledge": [{"conflict_type": "数值冲突/口径冲突/单位冲突", "chunk_ids": ["分片idA", "分片idB"], "conflicting_content": ["A 的说法", "B 的说法"], "severity": "高/中/低", "resolution_suggestion": "建议"}],
 "consistency_score": 0.0~1.0,
 "conflict_analysis": "一句话结论"}"""


def _clamp(value) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, score))


def _chunk_id(company: str, chunk: Dict, index: int) -> str:
    sha1 = (chunk.get("sha1") or "")[:8]
    return f"{company}|{sha1}|p{chunk.get('page')}|#{index}"


def load_chunks(reports_dir: Path, company: Optional[str] = None) -> List[Dict]:
    """读取 `chunked_reports/*.json`，把 chunk 摊平成带 `company` / `id` 的列表。"""
    reports_dir = Path(reports_dir)
    if not reports_dir.exists():
        raise FileNotFoundError(f"分块报告目录不存在：{reports_dir}")
    items: List[Dict] = []
    for path in sorted(reports_dir.glob("*.json")):
        with open(path, "r", encoding="utf-8") as handle:
            report = json.load(handle)
        metainfo = report.get("metainfo", {})
        name = metainfo.get("company_name") or path.stem
        if company and company not in name:
            continue
        # chunked_reports 的 chunk 只有 page/lines/text，sha1 与 file_name 在 metainfo 里
        sha1 = metainfo.get("sha1") or ""
        file_name = (metainfo.get("file_name") or path.name).rsplit(".md", 1)[0]
        for index, chunk in enumerate(report.get("content", {}).get("chunks", [])):
            text = (chunk.get("text") or "").strip()
            if not text:
                continue
            page = chunk.get("page")
            items.append({
                "id": _chunk_id(name, {"sha1": sha1, "page": page}, index),
                "company": name,
                "file_name": chunk.get("file_name") or file_name,
                "page": page,
                "text": text,
            })
    return items


class KnowledgeBaseHealthChecker:
    """对知识库做三项 LLM 体检并给出加权健康度。"""

    def __init__(self, model: Optional[str] = None, chunks_per_call: int = DEFAULT_CHUNKS_PER_CALL):
        self.model = model
        self.chunks_per_call = max(1, chunks_per_call)

    @staticmethod
    def _format_chunks(chunks: Iterable[Dict]) -> str:
        lines = []
        for chunk in chunks:
            text = chunk["text"][:MAX_CHUNK_CHARS].replace("\n", " ")
            lines.append(f"[{chunk['id']}] {chunk['file_name']} 第{chunk['page']}页：{text}")
        return "\n".join(lines)

    def _batches(self, chunks: List[Dict]) -> List[List[Dict]]:
        return [chunks[i:i + self.chunks_per_call] for i in range(0, len(chunks), self.chunks_per_call)]

    def _ask(self, system: str, user: str) -> Optional[dict]:
        return chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            model=self.model,
        )

    # ---- 三项检查 -------------------------------------------------------
    def check_missing_knowledge(self, chunks: List[Dict], queries: List[str]) -> Dict:
        """检查知识库对给定问题的覆盖情况（分批后取覆盖率的平均值）。"""
        collected: List[Dict] = []
        scores: List[float] = []
        notes: List[str] = []
        query_text = "\n".join(f"- {q}" for q in queries) if queries else "（未提供，按通用财务问题评估）"
        for batch_no, batch in enumerate(self._batches(chunks), 1):
            payload = self._ask(
                _MISSING_SYSTEM,
                f"### 知识库分片（第 {batch_no} 批）\n{self._format_chunks(batch)}\n\n### 用户问题\n{query_text}",
            )
            if not payload:
                continue
            collected.extend(payload.get("missing_knowledge") or [])
            if payload.get("coverage_score") is not None:
                scores.append(_clamp(payload["coverage_score"]))
            if payload.get("completeness_analysis"):
                notes.append(str(payload["completeness_analysis"]))
        return {
            "missing_knowledge": collected,
            "coverage_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "completeness_analysis": "；".join(notes[:5]),
        }

    def check_outdated_knowledge(self, chunks: List[Dict]) -> Dict:
        """检查同一指标跨报告/跨期次的口径与期次不一致。"""
        collected: List[Dict] = []
        scores: List[float] = []
        notes: List[str] = []
        for batch_no, batch in enumerate(self._batches(chunks), 1):
            payload = self._ask(
                _OUTDATED_SYSTEM,
                f"### 知识库分片（第 {batch_no} 批）\n{self._format_chunks(batch)}\n\n"
                f"### 当前时间\n{datetime.now().strftime('%Y年%m月%d日')}",
            )
            if not payload:
                continue
            collected.extend(payload.get("outdated_knowledge") or [])
            if payload.get("freshness_score") is not None:
                scores.append(_clamp(payload["freshness_score"]))
            if payload.get("update_recommendations"):
                notes.append(str(payload["update_recommendations"]))
        return {
            "outdated_knowledge": collected,
            "freshness_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "update_recommendations": "；".join(notes[:5]),
        }

    def check_conflicting_knowledge(self, chunks: List[Dict]) -> Dict:
        """检查同一公司内的数值/口径冲突。"""
        collected: List[Dict] = []
        scores: List[float] = []
        notes: List[str] = []
        by_company: Dict[str, List[Dict]] = {}
        for chunk in chunks:
            by_company.setdefault(chunk["company"], []).append(chunk)
        for company, company_chunks in by_company.items():
            for batch_no, batch in enumerate(self._batches(company_chunks), 1):
                payload = self._ask(
                    _CONFLICT_SYSTEM,
                    f"### 公司\n{company}\n\n### 知识库分片（第 {batch_no} 批）\n{self._format_chunks(batch)}",
                )
                if not payload:
                    continue
                collected.extend(payload.get("conflicting_knowledge") or [])
                if payload.get("consistency_score") is not None:
                    scores.append(_clamp(payload["consistency_score"]))
                if payload.get("conflict_analysis"):
                    notes.append(str(payload["conflict_analysis"]))
        return {
            "conflicting_knowledge": collected,
            "consistency_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "conflict_analysis": "；".join(notes[:5]),
        }

    # ---- 评分与报告 -----------------------------------------------------
    @staticmethod
    def calculate_overall_health_score(missing: Dict, outdated: Dict, conflicting: Dict) -> float:
        """加权总分：覆盖率 0.4 + 时效 0.3 + 一致性 0.3。"""
        return round(
            _clamp(missing.get("coverage_score", 0)) * 0.4
            + _clamp(outdated.get("freshness_score", 0)) * 0.3
            + _clamp(conflicting.get("consistency_score", 0)) * 0.3,
            4,
        )

    @staticmethod
    def get_health_level(score: float) -> str:
        if score >= 0.8:
            return "优秀"
        if score >= 0.6:
            return "良好"
        if score >= 0.4:
            return "一般"
        return "需要改进"

    @staticmethod
    def generate_recommendations(missing: Dict, outdated: Dict, conflicting: Dict) -> List[str]:
        recommendations: List[str] = []
        missing_items = missing.get("missing_knowledge") or []
        if missing_items:
            recommendations.append(f"补充 {len(missing_items)} 个缺失知识点，提高覆盖率")
        outdated_items = outdated.get("outdated_knowledge") or []
        if outdated_items:
            recommendations.append(f"核对 {len(outdated_items)} 处口径/期次不一致，确保可比性")
        conflict_items = conflicting.get("conflicting_knowledge") or []
        if conflict_items:
            recommendations.append(f"解决 {len(conflict_items)} 处数值冲突，提高一致性")
        if not recommendations:
            recommendations.append("知识库状态良好，建议定期维护")
        return recommendations

    def generate_health_report(self, chunks: List[Dict], queries: List[str]) -> Dict:
        """跑三项检查并组装完整报告。"""
        print(f"正在检查知识库健康度（{len(chunks)} 个 chunk，每批 {self.chunks_per_call} 块）...")
        print("1. 检查缺失知识...")
        missing = self.check_missing_knowledge(chunks, queries)
        print(f"   → 覆盖率 {missing['coverage_score']}，缺失 {len(missing['missing_knowledge'])} 项")
        print("2. 检查时效/口径问题...")
        outdated = self.check_outdated_knowledge(chunks)
        print(f"   → 时效 {outdated['freshness_score']}，问题 {len(outdated['outdated_knowledge'])} 项")
        print("3. 检查冲突...")
        conflicting = self.check_conflicting_knowledge(chunks)
        print(f"   → 一致性 {conflicting['consistency_score']}，冲突 {len(conflicting['conflicting_knowledge'])} 项")

        overall = self.calculate_overall_health_score(missing, outdated, conflicting)
        return {
            "overall_health_score": overall,
            "health_level": self.get_health_level(overall),
            "missing_knowledge": missing,
            "outdated_knowledge": outdated,
            "conflicting_knowledge": conflicting,
            "recommendations": self.generate_recommendations(missing, outdated, conflicting),
            "chunk_count": len(chunks),
            "check_date": datetime.now().isoformat(timespec="seconds"),
        }


def _report_to_markdown(report: Dict) -> str:
    lines = [
        "# 知识库健康度报告",
        "",
        f"- 健康度总分：**{report['overall_health_score']}**（{report['health_level']}）",
        f"- 参与检查的分块数：{report['chunk_count']}",
        f"- 检查时间：{report['check_date']}",
        "",
        "## 三项评分",
        "",
        "| 维度 | 权重 | 得分 | 问题数 |",
        "|---|---|---|---|",
        f"| 覆盖率 | 0.4 | {report['missing_knowledge']['coverage_score']} | {len(report['missing_knowledge']['missing_knowledge'])} |",
        f"| 时效/口径 | 0.3 | {report['outdated_knowledge']['freshness_score']} | {len(report['outdated_knowledge']['outdated_knowledge'])} |",
        f"| 一致性 | 0.3 | {report['conflicting_knowledge']['consistency_score']} | {len(report['conflicting_knowledge']['conflicting_knowledge'])} |",
        "",
        "## 改进建议",
        "",
    ]
    lines.extend(f"- {item}" for item in report["recommendations"])

    conflicts = report["conflicting_knowledge"]["conflicting_knowledge"]
    if conflicts:
        lines.extend(["", "## 冲突明细", ""])
        for item in conflicts:
            lines.append(f"- **{item.get('conflict_type', '冲突')}**（{item.get('severity', '-')}）："
                         f"{'; '.join(map(str, item.get('conflicting_content', [])))} → {item.get('resolution_suggestion', '')}")

    outdated = report["outdated_knowledge"]["outdated_knowledge"]
    if outdated:
        lines.extend(["", "## 时效/口径明细", ""])
        for item in outdated:
            lines.append(f"- [{item.get('chunk_id', '-')}] {item.get('outdated_aspect', '-')}："
                         f"{item.get('content', '')} → {item.get('suggested_update', '')}")

    missing = report["missing_knowledge"]["missing_knowledge"]
    if missing:
        lines.extend(["", "## 缺失明细", ""])
        for item in missing:
            lines.append(f"- {item.get('query', '-')}：缺 {item.get('missing_aspect', '-')}"
                         f"（{item.get('importance', '-')}）→ {item.get('suggested_content', '')}")
    return "\n".join(lines) + "\n"


def write_report(report: Dict, output_dir: Path) -> Dict[str, Path]:
    """把报告写成 JSON + Markdown 两个文件，返回路径。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = output_dir / f"health_report_{stamp}.json"
    md_path = output_dir / f"health_report_{stamp}.md"
    with open(json_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    md_path.write_text(_report_to_markdown(report), encoding="utf-8")
    return {"json": json_path, "markdown": md_path}
