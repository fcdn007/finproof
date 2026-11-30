"""分级记忆系统：短期窗口 + 长期召回。

对外只需要 ``MemoryManager``：

    from ragcy.memory import MemoryManager

    memory = MemoryManager()
    ctx = memory.build_context("user-1", "中芯国际2024年营业收入是多少？")
    ...  # 把 ctx["block"] 拼进 prompt
    memory.record_turn("user-1", question, answer)
"""

from ragcy.memory.long_term import (
    ElasticsearchMemoryStore,
    MemoryHit,
    MemoryStore,
    SQLiteMemoryStore,
    build_memory_store,
)
from ragcy.memory.manager import MemoryManager
from ragcy.memory.short_term import ShortTermMemory, Turn, estimate_tokens

__all__ = [
    "MemoryManager",
    "MemoryStore",
    "MemoryHit",
    "ElasticsearchMemoryStore",
    "SQLiteMemoryStore",
    "build_memory_store",
    "ShortTermMemory",
    "Turn",
    "estimate_tokens",
]
