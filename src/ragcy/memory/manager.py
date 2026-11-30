"""分级记忆管理器：短期窗口 + 长期召回 + 溢出折叠，组合成一段可注入 prompt 的上下文。

设计目标（也是验收口径）：

1. **上下文不丢**：窗口外的历史被压成摘要继续携带；跨会话的事实进长期库，按问题召回。
2. **token 可控**：送进 prompt 的记忆长度与对话轮数无关——只与 ``max_tokens`` 和
   ``long_term_top_k`` 有关。``stats()`` 会给出「朴素全量拼接」与「分级记忆」的对比。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

from ragcy.llm.client import chat as llm_chat
from ragcy.memory.long_term import MemoryHit, MemoryStore, build_memory_store
from ragcy.memory.short_term import ShortTermMemory, Turn, estimate_tokens

DEFAULT_SESSIONS_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "memory" / "sessions"
)

_SUMMARY_SYSTEM = """你是对话摘要器。把给定的历史对话压缩成不超过 150 字的中文摘要。
要求：
1. 保留用户关注的公司、指标、期间、具体数字与结论；
2. 保留尚未解决的追问意图；
3. 只输出摘要正文，不要加「摘要：」之类前缀。"""


class MemoryManager:
    def __init__(
        self,
        store: Optional[MemoryStore] = None,
        prefer: str = "auto",
        max_turns: int = 8,
        max_tokens: int = 1500,
        long_term_top_k: int = 3,
        summarize: bool = True,
        sessions_dir: Optional[Path] = None,
        model: Optional[str] = None,
    ) -> None:
        self.store = store if store is not None else build_memory_store(prefer)
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.long_term_top_k = long_term_top_k
        self.summarize = summarize
        self.sessions_dir = Path(sessions_dir) if sessions_dir else DEFAULT_SESSIONS_DIR
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.model = model
        self._sessions: Dict[str, ShortTermMemory] = {}
        # 每个会话最近一次讨论的公司：用于解析「那毛利率呢？」这类省略主语的追问
        self._companies: Dict[str, str] = {}
        # 统计：朴素历史 token / 实际注入 token
        self.tokens_naive = 0
        self.tokens_injected = 0

    # ------------------------------------------------------------------
    # 会话对象
    # ------------------------------------------------------------------
    def _session_path(self, session_id: str) -> Path:
        safe = re.sub(r"[^0-9A-Za-z_.-]", "_", session_id)[:80]
        return self.sessions_dir / f"{safe}.json"

    def _meta_path(self, session_id: str) -> Path:
        return self._session_path(session_id).with_suffix(".meta.json")

    def session(self, session_id: str) -> ShortTermMemory:
        if session_id not in self._sessions:
            mem = ShortTermMemory.load(self._session_path(session_id))
            if isinstance(mem, ShortTermMemory):
                mem.max_turns = self.max_turns
                mem.max_tokens = self.max_tokens
                mem.summarizer = self._summarize if self.summarize else None
            self._sessions[session_id] = mem
            meta = self._meta_path(session_id)
            if meta.exists():
                try:
                    data = json.loads(meta.read_text(encoding="utf-8"))
                    if data.get("company"):
                        self._companies[session_id] = str(data["company"])
                except (OSError, ValueError):
                    pass
        return self._sessions[session_id]

    def _summarize(self, old_summary: str, evicted: List[Turn]) -> str:
        """用 LLM 把被挤出的轮次折进滚动摘要（失败时退回抽取式）。"""
        history = "\n".join(
            f"{'用户' if t.role == 'user' else '助手'}：{t.text[:400]}" for t in evicted
        )
        prompt = f"【已有摘要】{old_summary or '（无）'}\n\n【新增对话】\n{history}"
        text = llm_chat(
            [
                {"role": "system", "content": _SUMMARY_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            model=self.model,
            temperature=0.2,
        )
        return (text or "").strip()[:400]

    # ------------------------------------------------------------------
    # 读：构建上下文
    # ------------------------------------------------------------------
    def build_context(
        self,
        session_id: str,
        question: str,
        company: Optional[str] = None,
    ) -> Dict:
        """返回本轮的记忆上下文。

        ``block`` 可直接拼进 prompt；``recalled`` 是长期记忆命中；``stats`` 用于观测。
        """
        session = self.session(session_id)
        short_block = session.context_block()
        short_tokens = estimate_tokens(short_block)

        recalled: List[MemoryHit] = []
        if self.long_term_top_k > 0 and question.strip():
            try:
                recalled = self.store.search(question, top_k=self.long_term_top_k)
            except Exception as exc:  # noqa: BLE001 - 记忆召回失败不应阻断问答
                print(f"[memory] 长期记忆召回失败：{type(exc).__name__}: {exc}")
                recalled = []

        blocks = []
        if short_block:
            blocks.append(f"【对话记忆】\n{short_block}")
        if recalled:
            lines = []
            for hit in recalled:
                when = time.strftime("%m-%d %H:%M", time.localtime(hit.ts)) if hit.ts else ""
                lines.append(f"- ({when}) {hit.text[:200]}")
            blocks.append("【长期记忆（历史对话中检索到的事实）】\n" + "\n".join(lines))

        block = "\n\n".join(blocks)
        injected = estimate_tokens(block)
        naive = sum(t.tokens for t in session.recent()) + short_tokens  # 全量拼接的等价量
        self.tokens_naive += naive
        self.tokens_injected += injected
        return {
            "block": block,
            "recalled": [h.to_dict() for h in recalled],
            "last_company": self._companies.get(session_id, ""),
            "stats": {
                "session_id": session_id,
                "turns_in_window": len(session.recent()),
                "turns_folded": session.evicted_count,
                "summary_chars": len(session.summary),
                "injected_tokens": injected,
                "naive_tokens": naive,
            },
        }

    # ------------------------------------------------------------------
    # 写：记录一轮
    # ------------------------------------------------------------------
    def record_turn(
        self,
        session_id: str,
        question: str,
        answer: str,
        references: Optional[List[Dict]] = None,
        company: Optional[str] = None,
    ) -> Dict:
        session = self.session(session_id)
        session.add("user", question)
        session.add("assistant", answer)

        indexed = 0
        try:
            indexed = self.store.index_turns(
                session_id,
                [
                    {"role": "user", "text": question, "kind": "turn", "company": company},
                    {
                        "role": "assistant",
                        "text": answer,
                        "kind": "turn",
                        "company": company,
                    },
                ],
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[memory] 长期记忆写入失败：{type(exc).__name__}: {exc}")

        session.save(self._session_path(session_id))
        if company:
            self._companies[session_id] = company
            try:
                self._meta_path(session_id).write_text(
                    json.dumps({"company": company}, ensure_ascii=False), encoding="utf-8"
                )
            except OSError:
                pass
        return {
            "indexed": indexed,
            "turns_in_window": len(session.recent()),
            "turns_folded": session.evicted_count,
            "summary": session.summary,
        }

    # ------------------------------------------------------------------
    # 观测 / 维护
    # ------------------------------------------------------------------
    def stats(self) -> Dict:
        naive = self.tokens_naive
        injected = self.tokens_injected
        saved = max(0, naive - injected)
        return {
            "backend": self.store.name,
            "long_term_records": self.store.count(),
            "sessions": len(self._sessions),
            "tokens_naive": naive,
            "tokens_injected": injected,
            "tokens_saved": saved,
            "saved_ratio": round(saved / naive, 4) if naive else 0.0,
        }

    def reset_session(self, session_id: str) -> Dict:
        path = self._session_path(session_id)
        if path.exists():
            path.unlink()
        meta = self._meta_path(session_id)
        if meta.exists():
            meta.unlink()
        self._companies.pop(session_id, None)
        self._sessions.pop(session_id, None)
        deleted = self.store.delete_session(session_id)
        return {"removed_session_file": True, "deleted_long_term": deleted}

    def close(self) -> None:
        for sid, mem in self._sessions.items():
            try:
                mem.save(self._session_path(sid))
            except Exception:  # noqa: BLE001
                pass
        self.store.close()
