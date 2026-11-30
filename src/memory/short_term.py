"""短期记忆：滑动窗口 + token 预算 + 溢出折叠。

多轮对话的直接做法是把历史全量拼进 prompt，轮数一多就会撞上下文上限、成本也线性上涨。
这里用「窗口 + 折叠」两级控制：

- 窗口内（最近 ``max_turns`` 轮、且总 token 不超过 ``max_tokens``）保留原文；
- 被挤出的轮次不直接丢弃，而是压成一段摘要（``fold``）继续携带关键实体与结论。

两者叠加后，上下文占用是「常量级」，与对话轮数无关。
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

    def __post_init__(self) -> None:
        if not self.tokens:
            self.tokens = estimate_tokens(self.text)

    def to_dict(self) -> Dict:
        return {"role": self.role, "text": self.text, "ts": self.ts, "tokens": self.tokens}

    @classmethod
    def from_dict(cls, data: Dict) -> "Turn":
        return cls(
            role=data.get("role", "user"),
            text=data.get("text", ""),
            ts=float(data.get("ts") or time.time()),
            tokens=int(data.get("tokens") or 0),
        )


class ShortTermMemory:
    """单个会话的短期记忆。

    :param max_turns: 窗口内最多保留多少条消息（用户+助手各算一条）
    :param max_tokens: 窗口内总 token 预算
    :param summarizer: 折叠函数，签名 ``(old_summary, evicted_turns) -> str``；
                       传入 None 时退化为「抽取式摘要」（保留最近提问与数字片段）
    """

    def __init__(
        self,
        max_turns: int = 8,
        max_tokens: int = 1500,
        summarizer: Optional[Callable[[str, List[Turn]], str]] = None,
    ) -> None:
        if max_turns < 1:
            raise ValueError("max_turns 必须 >= 1")
        if max_tokens < 1:
            raise ValueError("max_tokens 必须 >= 1")
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.summarizer = summarizer
        self._turns: List[Turn] = []
        self._summary: str = ""
        self.evicted_count: int = 0

    # ---------- 写入 ----------
    def add(self, role: str, text: str) -> List[Turn]:
        """追加一条消息，返回本次被挤出窗口并已折叠的轮次。"""
        if not text:
            return []
        self._turns.append(Turn(role=role, text=text))
        evicted = self._evict()
        if evicted:
            self._summary = self._fold(evicted)
        return evicted

    def _evict(self) -> List[Turn]:
        evicted: List[Turn] = []
        # 至少保留最后一条：否则一句超长回答会把窗口清空
        while len(self._turns) > 1 and (
            len(self._turns) > self.max_turns or self.used_tokens > self.max_tokens
        ):
            evicted.append(self._turns.pop(0))
        self.evicted_count += len(evicted)
        return evicted

    def _fold(self, evicted: List[Turn]) -> str:
        """把被挤出的轮次并入滚动摘要。"""
        if self.summarizer is not None:
            try:
                return self.summarizer(self._summary, evicted)
            except Exception:  # noqa: BLE001 - 摘要失败不能阻断对话
                pass
        return _extractive_summary(self._summary, evicted)

    # ---------- 读取 ----------
    @property
    def used_tokens(self) -> int:
        return sum(t.tokens for t in self._turns)

    @property
    def summary(self) -> str:
        return self._summary

    def recent(self, n: Optional[int] = None) -> List[Turn]:
        return self._turns[-n:] if n else list(self._turns)

    def render(self, max_chars: int = 0) -> str:
        """把窗口内对话渲染成可直接塞进 prompt 的文本。"""
        lines = []
        for turn in self._turns:
            label = "用户" if turn.role == "user" else "助手"
            text = turn.text
            if max_chars and len(text) > max_chars:
                text = text[:max_chars] + "…"
            lines.append(f"{label}：{text}")
        return "\n".join(lines)

    def context_block(self) -> str:
        """摘要 + 最近对话，供 prompt 拼接。空会话返回空串。"""
        parts = []
        if self._summary:
            parts.append(f"【历史对话摘要】{self._summary}")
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
            "evicted_count": self.evicted_count,
            "turns": [t.to_dict() for t in self._turns],
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "ShortTermMemory":
        mem = cls(
            max_turns=int(data.get("max_turns") or 8),
            max_tokens=int(data.get("max_tokens") or 1500),
        )
        mem._summary = data.get("summary") or ""
        mem.evicted_count = int(data.get("evicted_count") or 0)
        mem._turns = [Turn.from_dict(t) for t in data.get("turns") or []]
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
