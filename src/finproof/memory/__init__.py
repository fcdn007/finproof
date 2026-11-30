"""分级记忆系统：短期窗口 + 长期召回。

对外只需要 ``MemoryManager``：

    from finproof.memory import MemoryManager

    memory = MemoryManager()
    ctx = memory.build_context("user-1", "中芯国际2024年营业收入是多少？")
    ...  # 把 ctx["block"] 拼进 prompt
    memory.record_turn("user-1", question, answer)
"""

from finproof.memory.long_term import (
    ElasticsearchMemoryStore,
    MemoryHit,
    MemoryStore,
    SQLiteMemoryStore,
    build_memory_store,
)
from finproof.memory.manager import MemoryManager
from finproof.memory.short_term import ShortTermMemory, Turn, estimate_tokens
from finproof.memory.skill import (
    Skill,
    distill_skill,
    list_skills,
    load_skill,
    render_skills_block,
)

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
    "Skill",
    "distill_skill",
    "list_skills",
    "load_skill",
    "render_skills_block",
]
