"""Doc2Query：为每个 chunk 生成投资者可能提出的问题，用于增强 BM25 检索。

参考 `reference/CASE-知识库处理/1-知识库问题生成与检索优化-BM25.py`，做了三处必要改写：

1. **不引入 jieba**：分词统一用项目自带的 `finproof/indexing/tokenization.py::tokenize_for_bm25`，
   否则新索引与既有 BM25 库的切词方式不一致，检索分数不可比。
2. **不做「独立的问题索引」**：参考实现把每个问题当成一篇独立文档建 BM25
   （文档数 = chunk 数 × 问题数），而 `finproof/retrieval/hybrid.py` 用**同一下标**取
   `chunks[index]`，索引文档数一旦不等于 chunk 数就会 `IndexError`。
   这里改成把「原文 + 生成的问题」拼进同一个文档，索引与 chunk 严格 1:1。
3. **可断点续跑**：问题写回 `chunked_reports/*.json` 的 `generated_questions` 字段，
   已生成的 chunk 再次运行时会跳过，避免重复消耗配额。

典型用法见 `finproof doc2query` 命令。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from finproof.llm.client import chat_json

DEFAULT_NUM_QUESTIONS = 5
# 一次请求塞进几个 chunk：太小浪费调用次数，太大容易让模型串味/超长
DEFAULT_CHUNKS_PER_CALL = 5
MAX_CHUNK_CHARS = 1200

SYSTEM_PROMPT = """你是投研知识库的问题扩写器（Doc2Query）。

给定若干段财报/研报正文，为每一段生成 {num_questions} 个「投资者会问、且这段正文足够回答」的问题。

要求：
1. 问法要多样：直接问数值、问同比/环比变化、问原因、问趋势、条件假设问、对比问。
2. 每个问题都必须能在对应正文里找到答案，不允许引外部知识、不允许「本文」「该段」这类指代。
3. 问题要像真实投资者提问，可带公司名（如「中芯国际」）与时间口径（如「2024年」）。
4. 同一段内的问题不要互相重复。

只输出 JSON，不要任何解释：
{{"results": [{{"chunk_index": 0, "questions": ["问题1", "问题2"]}}]}}
`chunk_index` 必须与输入的编号一致，`questions` 必须是字符串数组。"""

USER_PROMPT = """{chunks}

请按要求返回 JSON。"""


def build_augmented_text(chunk: Dict) -> str:
    """把「原文 + 已生成的问题」拼成一段用于建索引的文本。

    没有生成过问题的 chunk 直接退回原文，保证增强索引与普通索引可以互换。
    """
    text = chunk.get("text", "") or ""
    questions = chunk.get("generated_questions") or []
    if not questions:
        return text
    joined = "；".join(str(q).strip() for q in questions if str(q).strip())
    if not joined:
        return text
    return f"{text}\n\n相关问题：{joined}"


class Doc2QueryGenerator:
    """为 chunk 批量生成问题。"""

    def __init__(
        self,
        model: Optional[str] = None,
        num_questions: int = DEFAULT_NUM_QUESTIONS,
        chunks_per_call: int = DEFAULT_CHUNKS_PER_CALL,
    ):
        self.model = model
        self.num_questions = num_questions
        self.chunks_per_call = max(1, chunks_per_call)

    def _build_messages(self, batch: Sequence[Dict]) -> List[Dict[str, str]]:
        blocks = []
        for local_index, chunk in enumerate(batch):
            text = (chunk.get("text") or "")[:MAX_CHUNK_CHARS]
            source = chunk.get("file_name") or ""
            page = chunk.get("page")
            header = f"[{local_index}] 来源：{source} 第{page}页"
            blocks.append(f"{header}\n{text}")
        system = SYSTEM_PROMPT.format(num_questions=self.num_questions)
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": USER_PROMPT.format(chunks="\n\n".join(blocks))},
        ]

    def generate_for_batch(self, batch: Sequence[Dict]) -> List[List[str]]:
        """为一批 chunk 生成问题，返回与 batch 等长的列表（失败位置为空列表）。"""
        messages = self._build_messages(batch)
        payload = chat_json(messages, model=self.model)
        result: List[List[str]] = [[] for _ in batch]
        if not payload:
            return result
        for item in payload.get("results", []) or []:
            try:
                index = int(item.get("chunk_index"))
            except (TypeError, ValueError):
                continue
            if not 0 <= index < len(batch):
                continue
            questions = item.get("questions") or []
            cleaned = [str(q).strip() for q in questions if str(q).strip()]
            result[index] = cleaned[: self.num_questions]
        return result

    def generate_for_chunks(self, chunks: Sequence[Dict], progress: bool = True) -> int:
        """就地给 chunks 写入 `generated_questions`，返回本次实际生成的 chunk 数。

        已经带 `generated_questions` 的 chunk 会跳过（断点续跑）。
        """
        pending = [chunk for chunk in chunks if not chunk.get("generated_questions")]
        if not pending:
            return 0
        generated = 0
        for start in range(0, len(pending), self.chunks_per_call):
            batch = pending[start:start + self.chunks_per_call]
            try:
                questions_per_chunk = self.generate_for_batch(batch)
            except Exception as exc:  # 单批失败不拖垮整份报告，下次重跑会续上
                print(f"  Doc2Query 第 {start // self.chunks_per_call + 1} 批失败（{type(exc).__name__}: {exc}），跳过")
                questions_per_chunk = [[] for _ in batch]
            for chunk, questions in zip(batch, questions_per_chunk):
                if questions:
                    chunk["generated_questions"] = questions
                    generated += 1
            if progress:
                done = min(start + self.chunks_per_call, len(pending))
                print(f"  Doc2Query 进度：{done}/{len(pending)} 个 chunk，累计生成 {generated} 个")
        return generated


def augment_reports_dir(
    reports_dir: Path,
    force: bool = False,
    only_file: Optional[str] = None,
    max_chunks: Optional[int] = None,
    num_questions: int = DEFAULT_NUM_QUESTIONS,
    chunks_per_call: int = DEFAULT_CHUNKS_PER_CALL,
    model: Optional[str] = None,
) -> Dict[str, int]:
    """遍历分块报告目录，为其中的 chunk 生成问题并就地写回。

    - `force=True`：忽略已有 `generated_questions` 重新生成。
    - `only_file`：只处理文件名包含该子串的报告，便于单份试跑。
    - `max_chunks`：全局限流，便于先用少量 chunk 验证效果。

    返回 `{报告文件名: 本次生成问题的 chunk 数}`。
    """
    reports_dir = Path(reports_dir)
    if not reports_dir.exists():
        raise FileNotFoundError(f"分块报告目录不存在：{reports_dir}")

    generator = Doc2QueryGenerator(
        model=model, num_questions=num_questions, chunks_per_call=chunks_per_call
    )
    stats: Dict[str, int] = {}
    remaining = max_chunks

    for report_path in sorted(reports_dir.glob("*.json")):
        if only_file and only_file not in report_path.name:
            continue
        with open(report_path, "r", encoding="utf-8") as handle:
            report = json.load(handle)
        chunks = report.get("content", {}).get("chunks", [])
        if not chunks:
            continue
        if remaining is not None:
            chunks_to_process = chunks[:remaining]
            remaining -= len(chunks_to_process)
        else:
            chunks_to_process = chunks
        if not chunks_to_process:
            break
        # 只清理本次真正要重跑的 chunk；以前对整份文件 pop 会把 max_chunks 之外的旧问题一起抹掉。
        if force:
            for chunk in chunks_to_process:
                chunk.pop("generated_questions", None)

        print(f"[Doc2Query] {report_path.name}（{len(chunks_to_process)} 个 chunk）")
        generated = generator.generate_for_chunks(chunks_to_process)
        stats[report_path.name] = generated
        if generated:
            # 先写临时文件再原子替换：中途被杀不会留下半截 JSON（这份文件是分块/向量/BM25 的共同输入源）。
            tmp_path = report_path.with_suffix(".json.tmp")
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(report, handle, ensure_ascii=False, indent=2)
            os.replace(tmp_path, report_path)
        if remaining is not None and remaining <= 0:
            break

    return stats
