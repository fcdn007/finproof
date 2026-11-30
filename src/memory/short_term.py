"""短期记忆：滑动窗口 + token 预算 + 带编号的滚动摘要。

多轮对话的直接做法是把历史全量拼进 prompt，轮数一多就会撞上下文上限、成本也线性上涨。
这里用「窗口 + 折叠」两级控制：

- 窗口内（最近 ``max_turns`` 轮、且总 token 不超过 ``max_tokens``）保留原文；
- 被挤出的轮次不直接丢弃，而是压成一段摘要（``fold``）继续携带关键实体与结论。

**原文编号（参考 ``reference/Agent记忆怎样形成/05_summary_with_sources.py``）**：
每条消息在写入时按会话内追加顺序分配 ``msg-001``、``msg-002``……，摘要块里同时带
``【原文编号】``，完整原文留存在 ``archive`` 中。这样摘要只是「索引」，任何时候都能
用编号把摘要里的结论回溯到原话——既不丢信息，也不用把全文塞进 prompt。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

_CJK = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]')


def estimate_tokens(text: str) -> int:
    """粗估 token 数：中文约 1.5 字 / token，其余约 4 字符 / token。

    不引入 tiktoken 之类的依赖：这里的用途只是「预算控制」，10% 的误差无影响，
    真正送进模型的仍是原文，模型侧的精确计数由服务端完成。
    """
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    other = len(text) - cjk
    return max(1, int(cjk / 1.5 + other / 4))


@dataclass
class Turn:
    """一轮消息（用户提问或助手回答）。"""

    role: str
    text: str
    ts: float = field(default_factory=time.time)
    tokens: int = 0
    msg_id: str = ""

    def __post_init__(self) -> None:
        if not self.tokens:
            self.tokens = estimate_tokens(self.text)

    def to_dict(self) -> Dict:
        return {
            "msg_id": self.msg_id,
            "role": self.role,
            "text": self.text,
            "ts": self.ts,
            "tokens": self.tokens,
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "Turn":
        return cls(
            role=data.get("role", "user"),
            text=data.get("text", ""),
            ts=float(data.get("ts") or time.time()),
            tokens=int(data.get("tokens") or 0),
            msg_id=str(data.get("msg_id") or ""),
        )


class ShortTermMemory:
    """单个会话的短期记忆。

    :param max_turns: 窗口内最多保留多少条消息（用户+助手各算一条）
    :param max_tokens: 窗口内总 token 预算
    :param summarizer: 折叠函数，签名 ``(old_summary, evicted_turns) -> str``；
                       传入 None 时退化为「抽取式摘要」（保留最近提问与数字片段）
    :param fold_batch: 攒够多少条被挤出的消息才真正调用一次摘要（默认 2）。
                       逐条折叠会让 8 轮对话触发 12 次 LLM 调用，攒批后减半。

    被挤出窗口、但还没攒够 ``fold_batch`` 的消息留在 ``pending`` 里，仍会以
    【未折叠的早期对话】出现在 prompt 中——既省调用，也不丢信息。
    """

    def __init__(
        self,
        max_turns: int = 8,
        max_tokens: int = 1500,
        summarizer: Optional[Callable[[str, List[Turn]], str]] = None,
        fold_batch: int = 2,
    ) -> None:
        if max_turns < 1:
            raise ValueError("max_turns 必须 >= 1")
        if max_tokens < 1:
            raise ValueError("max_tokens 必须 >= 1")
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.summarizer = summarizer
        self._turns: List[Turn] = []
        self._archive: List[Turn] = []
        self._summary: str = ""
        self._pending: List[Turn] = []
        self._covered: int = 0
        self._next_index: int = 1
        self.fold_batch = max(1, int(fold_batch))
        self.evicted_count: int = 0
        self.last_fold_error: str = ""

    # ---------- 写入 ----------
    def add(self, role: str, text: str) -> List[Turn]:
        """追加一条消息，返回本次被挤出窗口并已折叠的轮次。"""
        if not text:
            return []
        turn = Turn(role=role, text=text, msg_id=f"msg-{self._next_index:03d}")
        self._next_index += 1
        self._turns.append(turn)
        self._archive.append(turn)
        evicted = self._evict()
        if evicted:
            self._pending.extend(evicted)
            self._flush_pending()
        return evicted

    def _flush_pending(self) -> None:
        """攒够一批（或待折叠内容已超预算）才调用一次摘要。"""
        while len(self._pending) >= self.fold_batch:
            batch = self._pending[: self.fold_batch]
            del self._pending[: self.fold_batch]
            self._fold(batch)
        if self._pending and sum(t.tokens for t in self._pending) > self.max_tokens:
            batch = list(self._pending)
            self._pending.clear()
            self._fold(batch)

    def _evict(self) -> List[Turn]:
        evicted: List[Turn] = []
        # 至少保留最后一条：否则一句超长回答会把窗口清空
        while len(self._turns) > 1 and (
            len(self._turns) > self.max_turns or self.used_tokens > self.max_tokens
        ):
            evicted.append(self._turns.pop(0))
        self.evicted_count += len(evicted)
        return evicted

    def _fold(self, evicted: List[Turn]) -> None:
        """把被挤出的轮次并入滚动摘要。

        失败时**保留上一版摘要**（而不是换成半截/空摘要），并记下 ``last_fold_error``
        供上层提示——摘要坏了不能连累对话，但也不能静默丢掉。
        """
        old = self._summary
        new = ""
        if self.summarizer is not None:
            try:
                new = (self.summarizer(old, evicted) or "").strip()
            except Exception as exc:  # noqa: BLE001 - 摘要失败不能阻断对话
                self.last_fold_error = f"{type(exc).__name__}: {exc}"
        if not new:
            new = _extractive_summary(old, evicted)
            if not self.last_fold_error:
                self.last_fold_error = "摘要为空，已退回抽取式摘要"
        self._summary = new
        self._covered += len(evicted)

    # ---------- 读取 ----------
    @property
    def used_tokens(self) -> int:
        return sum(t.tokens for t in self._turns)

    @property
    def summary(self) -> str:
        return self._summary

    @property
    def archive(self) -> List[Turn]:
        """全部历史原文（含已在窗口外的），按写入顺序。"""
        return list(self._archive)

    @property
    def pending(self) -> List[Turn]:
        """已挤出窗口、但还没攒够 ``fold_batch`` 的消息。"""
        return list(self._pending)

    @property
    def covered(self) -> int:
        """已折叠进摘要的消息条数（= 归档下标前缀长度）。"""
        return self._covered

    def source_ids(self, limit: int = 0) -> List[str]:
        """摘要覆盖到的原文编号（``msg-001``…）。"""
        upto = self.covered if not limit else min(limit, self.covered)
        return [t.msg_id for t in self._archive[:upto] if t.msg_id]

    def get_message(self, msg_id: str) -> Optional[Turn]:
        """按编号回溯原文。"""
        for turn in self._archive:
            if turn.msg_id == msg_id:
                return turn
        return None

    def last(self, n: int) -> List[Turn]:
        return self._archive[-n:] if n else []

    def recent(self, n: Optional[int] = None) -> List[Turn]:
        return self._turns[-n:] if n else list(self._turns)

    def render(self, max_chars: int = 0) -> str:
        """把窗口内对话渲染成可直接塞进 prompt 的文本（带原文编号）。"""
        lines = []
        for turn in self._turns:
            label = "用户" if turn.role == "user" else "助手"
            text = turn.text
            if max_chars and len(text) > max_chars:
                text = text[:max_chars] + "…"
            tag = f"[{turn.msg_id}] " if turn.msg_id else ""
            lines.append(f"{tag}{label}：{text}")
        return "\n".join(lines)

    def context_block(self) -> str:
        """摘要（带原文编号）+ 最近对话，供 prompt 拼接。空会话返回空串。"""
        parts = []
        if self._summary:
            parts.append(f"【早期会话摘要】{self._summary}")
            ids = self.source_ids()
            if ids:
                head = "、".join(ids[:12])
                more = f" 等 {len(ids)} 条" if len(ids) > 12 else ""
                parts.append(f"【原文编号】{head}{more}（可用编号回溯原话）")
        if self._pending:
            lines = "\n".join(
                f"[{t.msg_id}] {'用户' if t.role == 'user' else '助手'}：{t.text[:240]}"
                for t in self._pending
            )
            parts.append(f"【未折叠的早期对话】\n{lines}")
        recent = self.render()
        if recent:
            parts.append(f"【最近对话】\n{recent}")
        return "\n\n".join(parts)

    # ---------- 持久化 ----------
    def to_dict(self) -> Dict:
        return {
            "max_turns": self.max_turns,
            "max_tokens": self.max_tokens,
            "summary": self._summary,
            "covered": self.covered,
            "pending_ids": [t.msg_id for t in self._pending],
            "evicted_count": self.evicted_count,
            "next_index": self._next_index,
            "archive": [t.to_dict() for t in self._archive],
            "window_ids": [t.msg_id for t in self._turns],
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "ShortTermMemory":
        mem = cls(
            max_turns=int(data.get("max_turns") or 8),
            max_tokens=int(data.get("max_tokens") or 1500),
            fold_batch=int(data.get("fold_batch") or 2),
        )
        mem._summary = data.get("summary") or ""
        mem.evicted_count = int(data.get("evicted_count") or 0)
        archive = data.get("archive")
        if archive is None:
            # 兼容旧格式：只存了窗口内的 turns
            archive = data.get("turns") or []
            window_ids = [t.get("msg_id") for t in archive]
        else:
            window_ids = list(data.get("window_ids") or [])
        mem._archive = [Turn.from_dict(t) for t in archive]
        # 老存档没有编号：按位置补发，保证「编号 ↔ 原文」一一对应
        for index, turn in enumerate(mem._archive, start=1):
            if not turn.msg_id:
                turn.msg_id = f"msg-{index:03d}"
        if window_ids:
            wanted = set(window_ids)
            mem._turns = [t for t in mem._archive if t.msg_id in wanted]
        if not mem._turns:
            mem._turns = mem._archive[-mem.max_turns:]
        mem._next_index = max(
            int(data.get("next_index") or 0), len(mem._archive) + 1
        )
        if "covered" in data:
            mem._covered = min(int(data.get("covered") or 0), len(mem._archive))
            pending_ids = set(data.get("pending_ids") or [])
            mem._pending = [t for t in mem._archive if t.msg_id in pending_ids]
        else:
            # 旧存档没有覆盖度字段：窗口外的都视为已折叠
            mem._covered = max(0, len(mem._archive) - len(mem._turns))
        return mem

    def save(self, path) -> None:
        from pathlib import Path

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path) -> "ShortTermMemory":
        from pathlib import Path

        path = Path(path)
        if not path.exists():
            return cls()
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))


def _extractive_summary(old_summary: str, evicted: List[Turn]) -> str:
    """无 LLM 时的退化摘要：保留用户问句 + 含数字的片段。"""
    pieces: List[str] = []
    if old_summary:
        pieces.append(old_summary)
    for turn in evicted:
        text = turn.text.strip().replace("\n", " ")
        if turn.role == "user":
            pieces.append(f"问{text[:60]}")
        else:
            digits = re.findall(r"[^。；\n]{0,20}\d[^。；\n]{0,20}", text)
            take = digits[:2] if digits else [text[:80]]
            pieces.append("答" + "；".join(p.strip() for p in take))
    merged = "；".join(p for p in pieces if p)
    return merged[-800:] if len(merged) > 800 else merged
