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

from finproof.llm.client import chat as llm_chat
from finproof.memory.long_term import MemoryHit, MemoryStore, build_memory_store
from finproof.memory.short_term import ShortTermMemory, Turn, estimate_tokens

DEFAULT_SESSIONS_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "memory" / "sessions"
)


def _user_prefix(session_id: str) -> Optional[str]:
    """多用户场景下，后端把会话 id 改写成 ``{uid}::{session}``；这里拆出 uid。

    没有 ``::`` 的会话（CLI、历史数据）返回 None，保持全局召回，向后兼容。
    """
    if "::" in session_id:
        return session_id.split("::", 1)[0]
    return None

_SUMMARY_SYSTEM = """你在维护一段多轮财报问答的滚动摘要（用于后续提问时快速回忆早期内容）。
输入是「上一版摘要」+「刚离开窗口的早期原文」，每条原文带 [msg-NNN] 编号。

要求：
1. 两句以内，不超过 150 字；
2. 逐字保留关键标识符及其对应对象：公司名、指标名、期间/报告期、绝对数字、单位、页码；
3. 合并重复信息，不要罗列寒暄与工具调用过程；
4. 同一事实出现明确修正时，用最新表述替换旧表述（例如「时间从 14:00 改到 16:00」只保留 16:00）；
5. 待确认事项只记录原文明示「仍待确认」的内容，不要把已答完的问题留成待办；
6. 只输出摘要正文，不要加「摘要：」前缀，也不要输出编号清单（编号由系统附加）。"""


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
        summary_batch: int = 2,
    ) -> None:
        self.store = store if store is not None else build_memory_store(prefer)
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.long_term_top_k = long_term_top_k
        self.summarize = summarize
        self.sessions_dir = Path(sessions_dir) if sessions_dir else DEFAULT_SESSIONS_DIR
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.model = model
        # 攒够多少条被挤出的消息才调一次摘要（逐条折叠会让 8 轮对话触发 12 次调用）
        self.summary_batch = max(1, int(summary_batch))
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
                mem.fold_batch = self.summary_batch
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
        """增量折叠：只把「刚离开窗口」的原文并进上一版摘要。

        参考 ``reference/Agent记忆怎样形成/05_summary_with_sources.py``：请求里只带
        上一版摘要 + 新增早期原文（各自带 ``msg-NNN`` 编号），不重发全部历史，
        因此每次折叠的成本是常量，与对话轮数无关。
        """
        history = "\n".join(
            f"[{t.msg_id or 'msg-???'}] {'用户' if t.role == 'user' else '助手'}：{t.text[:400]}"
            for t in evicted
        )
        prompt = f"【上一版摘要】{old_summary or '（无）'}\n\n【新增早期原文】\n{history}"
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
                prefix = _user_prefix(session_id)
                recalled = self.store.search(
                    question,
                    top_k=self.long_term_top_k,
                    session_prefix=f"{prefix}::" if prefix else None,
                )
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
                "turns_archived": len(session.archive),
                "summary_chars": len(session.summary),
                "source_ids": session.source_ids(),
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
        # 本轮两条消息的原文编号：长期记忆带上它，召回时可回溯短期归档
        user_id, answer_id = (t.msg_id for t in session.last(2))

        indexed = 0
        try:
            indexed = self.store.index_turns(
                session_id,
                [
                    {
                        "role": "user",
                        "text": question,
                        "kind": "turn",
                        "company": company,
                        "msg_id": user_id,
                    },
                    {
                        "role": "assistant",
                        "text": answer,
                        "kind": "turn",
                        "company": company,
                        "msg_id": answer_id,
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
            "turns_archived": len(session.archive),
            "summary": session.summary,
            "msg_ids": [user_id, answer_id],
            "summary_sources": session.source_ids(),
        }

    # ------------------------------------------------------------------
    # 回溯：按原文编号取回原始消息
    # ------------------------------------------------------------------
    def get_message(self, session_id: str, msg_id: str) -> Optional[Dict]:
        """按 ``msg-NNN`` 取回原文；编号不存在返回 None。"""
        turn = self.session(session_id).get_message(msg_id)
        if turn is None:
            return None
        return turn.to_dict()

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
