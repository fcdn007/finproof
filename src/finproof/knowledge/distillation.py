"""对话知识沉淀：从历史问答里抽取可复用知识，合并去重后落盘，并可回灌到问答上下文。

参考 `reference/CASE-知识库处理/2-对话知识沉淀.py`，针对本项目做了三处改写：

1. **「对话」的载体不同**：参考实现传入一段 `role/content` 对话列表；本项目的历史问答
   都在 `data/stock_data/answers_*.json` 里（`question` + `final_answer` + `references`），
   一次问答即一轮对话，直接按文件读取。
2. **保留参考实现的过滤口径**：`knowledge_type` 为「需求」「问题」的条目不进知识库
   （它们描述的是用户想做什么，不是可复用的事实）。
3. **补上参考实现缺的回灌环节**：参考实现只产出「合并后的知识列表」，没有写回检索。
   这里加 `DialogueKnowledgeStore`（BM25 检索 + `build_context`），由
   `--dialogue-knowledge` 开关把命中的历史知识拼到 `rag_context` 前面。
"""

from __future__ import annotations

import glob
import json
import os
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from rank_bm25 import BM25Okapi

from finproof.llm.client import chat_json
from finproof.indexing.tokenization import tokenize_for_bm25

DEFAULT_KNOWLEDGE_MODEL = os.getenv("DASHSCOPE_KNOWLEDGE_MODEL") or "qwen-plus"
MAX_ANSWER_CHARS = 1500
SKIP_KNOWLEDGE_TYPES = {"需求", "问题"}

_EXTRACT_SYSTEM = """你是企业财报问答系统的知识库管理员。

给定一轮「用户问题 + 系统回答 + 引用来源」，抽取其中**可复用的知识**：
可在后续同类问题中直接复用的结论、指标口径、业务事实、注意事项。

要求：
- 只抽取回答里有明确依据的内容；回答是 N/A、拒答或纯推测时返回空列表；
- `knowledge_type` 只能取：事实 / 流程 / 注意 / 需求 / 问题；
- `content` 用一句完整的中文陈述，包含关键数字与单位；
- `keywords` 给 2~5 个检索关键词；
- `confidence` 取 0~1。

只输出 JSON：
{"extracted_knowledge": [{"knowledge_type": "事实", "content": "...", "confidence": 0.9, "keywords": ["..."], "category": "指标类/业务类/风险类/其他"}],
 "conversation_summary": "一句话总结",
 "user_intent": "用户想了解什么"}"""

_MERGE_SYSTEM = """你是知识库管理员，负责合并同一类型的相似知识点。

要求：
- 保留全部有效信息，只消除重复与同义表述；
- 合并同一条事实的多个说法时 `confidence` 取最高值，`frequency` 累加；
- 不要新增原文没有的事实；
- `content` 保持一句完整陈述。

只输出 JSON：
{"merged_knowledge": [{"knowledge_type": "事实", "content": "...", "confidence": 0.9,
  "keywords": ["..."], "category": "...", "frequency": 2}]}"""


def _normalize_content(content: str) -> str:
    return "".join((content or "").split())[:50]


def _load_answers(paths: Iterable[Path]) -> List[Dict]:
    turns: List[Dict] = []
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"跳过无法读取的问答文件 {path}: {exc}")
            continue
        # 仓库里两种落盘格式都有：
        #   {"answers": [{"question_text", "value", "references", ...}], "details": "..."}
        #   或者直接是 [{...}] 列表
        if isinstance(payload, dict):
            items = payload.get("answers") or []
        else:
            items = payload
        if not isinstance(items, list):
            continue
        for index, item in enumerate(items):
            question = (item.get("question_text") or item.get("question") or "").strip()
            answer = (item.get("value") or item.get("final_answer") or "").strip()
            if not question or not answer:
                continue
            if answer.upper().startswith("N/A") or answer == "N/A":
                continue
            turns.append({
                "question": question,
                "answer": answer[:MAX_ANSWER_CHARS],
                "references": item.get("references") or [],
                "source": f"{Path(path).name}#{index}",
            })
    return turns


def extract_knowledge_from_turn(turn: Dict, model: Optional[str] = None) -> Optional[dict]:
    """从单轮问答里抽取知识（返回参考实现同结构的 dict）。"""
    references = turn.get("references") or []
    ref_text = "；".join(
        f"{ref.get('pdf_sha1', '-')} 第{(ref.get('page_index') or 0) + 1}页" for ref in references[:5]
    ) or "（未提供）"
    return chat_json(
        [
            {"role": "system", "content": _EXTRACT_SYSTEM},
            {"role": "user", "content": (
                f"### 用户问题\n{turn['question']}\n\n"
                f"### 系统回答\n{turn['answer']}\n\n"
                f"### 引用来源\n{ref_text}"
            )},
        ],
        model=model or DEFAULT_KNOWLEDGE_MODEL,
    )


def _merge_by_type(items: List[Dict], model: Optional[str], max_items_per_call: int = 25) -> List[Dict]:
    """按 knowledge_type 分组合并（每组一次 LLM 调用，受 max_items_per_call 限制）。"""
    merged: List[Dict] = []
    grouped: Dict[str, List[Dict]] = {}
    for item in items:
        grouped.setdefault(item.get("knowledge_type") or "事实", []).append(item)

    for knowledge_type, group in grouped.items():
        if len(group) == 1:
            merged.append(group[0])
            continue
        for start in range(0, len(group), max_items_per_call):
            batch = group[start:start + max_items_per_call]
            payload = chat_json(
                [
                    {"role": "system", "content": _MERGE_SYSTEM},
                    {"role": "user", "content": json.dumps(
                        {"knowledge_type": knowledge_type, "knowledge": batch},
                        ensure_ascii=False, indent=2,
                    )},
                ],
                model=model or DEFAULT_KNOWLEDGE_MODEL,
            )
            merged.extend((payload or {}).get("merged_knowledge") or batch)
    return merged


def distill_answers(
    answers_dir: Path,
    output_path: Path,
    model: Optional[str] = None,
    max_turns: Optional[int] = None,
    force: bool = False,
    pattern: str = "answers_*.json",
) -> Dict:
    """把历史问答蒸馏成知识库文件，返回统计信息。"""
    answers_dir = Path(answers_dir)
    output_path = Path(output_path)
    paths = sorted(p for p in answers_dir.glob(pattern) if "_debug" not in p.name)
    if not paths:
        raise FileNotFoundError(f"在 {answers_dir} 下没有找到匹配 {pattern} 的问答文件")

    turns = _load_answers(paths)
    if max_turns:
        turns = turns[:max_turns]
    if not turns:
        raise ValueError("没有可用的问答轮次（全部为空或都是 N/A）")

    print(f"读取 {len(paths)} 个问答文件，有效轮次 {len(turns)}")

    raw_items: List[Dict] = []
    for index, turn in enumerate(turns, 1):
        payload = extract_knowledge_from_turn(turn, model=model)
        if not payload:
            print(f"  [{index}/{len(turns)}] 抽取失败，跳过")
            continue
        for item in payload.get("extracted_knowledge") or []:
            if (item.get("knowledge_type") or "") in SKIP_KNOWLEDGE_TYPES:
                continue
            content = (item.get("content") or "").strip()
            if not content:
                continue
            item["content"] = content
            item.setdefault("category", "其他")
            item.setdefault("confidence", 0.5)
            item["sources"] = [turn["source"]]
            raw_items.append(item)
        print(f"  [{index}/{len(turns)}] 抽取 {len(payload.get('extracted_knowledge') or [])} 条")

    if not raw_items:
        raise ValueError("抽取结果为空（可能历史回答都是 N/A）")

    # 参考实现的 knowledge_frequency：同一 (类型, 内容前 50 字) 出现次数即置信度加权
    counter = Counter((item["knowledge_type"], _normalize_content(item["content"])) for item in raw_items)
    merged = _merge_by_type(raw_items, model=model)
    for item in merged:
        key = (item.get("knowledge_type") or "事实", _normalize_content(item.get("content") or ""))
        item["frequency"] = max(int(item.get("frequency") or 1), counter.get(key, 1))
        item["sources"] = sorted({src for src in item.get("sources") or []})

    result = {
        "metainfo": {
            "company_name": "中芯国际",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source_files": sorted({turn["source"].split("#")[0] for turn in turns}),
            "turns": len(turns),
            "raw_items": len(raw_items),
            "merged_items": len(merged),
        },
        "knowledge": merged,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    print(f"已写入 {output_path}（{len(merged)} 条知识）")
    return result


class DialogueKnowledgeStore:
    """把沉淀下来的历史知识做成可检索的上下文，供问答阶段注入。"""

    def __init__(self, knowledge_path: Path, company: Optional[str] = None):
        self.knowledge_path = Path(knowledge_path)
        self.company = company
        self.items: List[Dict] = []
        self._bm25: Optional[BM25Okapi] = None
        self._load()

    def _load(self) -> None:
        if not self.knowledge_path.exists():
            print(f"未找到历史知识库 {self.knowledge_path}，跳过知识注入")
            return
        with open(self.knowledge_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        self.items = [
            item for item in payload.get("knowledge", [])
            if (item.get("content") or "").strip()
        ]
        if self.items:
            corpus = [tokenize_for_bm25(item["content"]) for item in self.items]
            self._bm25 = BM25Okapi(corpus)
            print(f"已加载历史知识 {len(self.items)} 条：{self.knowledge_path}")

    @property
    def is_empty(self) -> bool:
        return self._bm25 is None

    def search(self, query: str, top_k: int = 3) -> List[Dict]:
        if self._bm25 is None:
            return []
        scores = self._bm25.get_scores(tokenize_for_bm25(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        hits = []
        for index in ranked[:top_k]:
            if scores[index] <= 0:
                continue
            hits.append({**self.items[index], "score": float(scores[index])})
        return hits

    def build_context(self, query: str, top_k: int = 3, max_chars: int = 1200) -> str:
        hits = self.search(query, top_k=top_k)
        if not hits:
            return ""
        lines = ["以下是从历史问答中沉淀的知识（供参考，仍以检索到的财报原文为准）："]
        used = 0
        for hit in hits:
            line = f"- [{'/'.join(hit.get('keywords') or []) or hit.get('category', '知识')}] {hit['content']}"
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
        return "\n".join(lines)


def write_knowledge_markdown(knowledge_path: Path, output_path: Optional[Path] = None) -> Path:
    """把知识库 JSON 渲染成便于人工审阅的 Markdown。"""
    knowledge_path = Path(knowledge_path)
    with open(knowledge_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    output_path = Path(output_path) if output_path else knowledge_path.with_suffix(".md")
    lines = ["# 对话知识沉淀", ""]
    metainfo = payload.get("metainfo", {})
    lines.append(f"- 生成时间：{metainfo.get('created_at', '-')}")
    lines.append(f"- 来源文件：{', '.join(metainfo.get('source_files', []))}")
    lines.append(f"- 轮次 {metainfo.get('turns', 0)} / 原始条目 {metainfo.get('raw_items', 0)} / 合并后 {metainfo.get('merged_items', 0)}")
    lines.append("")
    for item in payload.get("knowledge", []):
        lines.append(f"## {item.get('knowledge_type', '知识')} · {item.get('category', '-')}")
        lines.append("")
        lines.append(item.get("content", ""))
        lines.append("")
        lines.append(f"- 置信度：{item.get('confidence')} / 频次：{item.get('frequency', 1)}")
        lines.append(f"- 关键词：{', '.join(item.get('keywords') or [])}")
        lines.append("")
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path
