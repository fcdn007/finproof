"""从已结束的会话里提炼可复用的「核对方法」，写成单文件 Skill 草稿。

参考 ``reference/Agent记忆怎样形成/06_distill_skill.py``：

- 会话结束后，让模型复盘整段历史，产出 ``description``（一句话适用说明）与
  ``steps``（3–5 条可执行指令）；
- **具体批次号、时刻、数字不写进 skill**，而是改写成「需要查证的字段」——这是
  方法可复用的前提；
- 文件格式（frontmatter、标题、编号）由程序拼，模型只负责内容；
- 提炼结果不合规（说明超长、步骤不足）直接报错，不写半成品。

本项目的差异：财报问答的「方法」天然带口径风险（单季 vs 全年、美元 vs 人民币），
因此提示词要求每条规则写清「依据来自哪类材料、冲突或缺失时怎么处理」，
并把来源会话与原文编号记进 frontmatter，便于回溯到具体哪轮对话。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from finproof.llm.client import chat_json

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SKILLS_DIR = PROJECT_ROOT / "data" / "stock_data" / "skills"

MAX_DESCRIPTION_CHARS = 120
MIN_STEPS = 3
MAX_STEPS = 5

_DISTILL_SYSTEM = """你在复盘一次已经结束的财报问答会话，任务是提炼「下次遇到同类问题时可直接照做的核对方法」。

要求：
1. 只写可复用的方法，不要写本次的具体数字、页码、报告名——把它们改写成需要查证的字段，
   例如「<指标名>」「<报告期>」「<公司>」「<口径：单季/全年>」；
2. 每条规则都要能在会话里找到依据（用户的要求、已确认的结论、踩过的坑）；
3. 必须交代依据从哪来（哪类材料、哪张表、第几页），以及两份材料冲突或缺失时怎么处理；
4. steps 写 3–5 条，纯文本、不加编号，每条只做一件事，按执行顺序排列；
5. description 不超过 120 字，说清「做什么、在什么任务下用」；
6. 用简洁的中文祈使句，不要解释为什么，不要写寒暄。

只输出 JSON：{"title": "标题", "description": "一句话说明", "steps": ["指令1", "指令2", "指令3"]}"""


@dataclass
class Skill:
    """一份从历史会话提炼出来的方法草稿。"""

    name: str
    description: str
    steps: List[str]
    title: str = ""
    source_session: str = ""
    source_msg_ids: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)

    def to_markdown(self) -> str:
        frontmatter = (
            "---\n"
            f"name: {self.name}\n"
            f"description: {json.dumps(self.description, ensure_ascii=False)}\n"
            f"session: {self.source_session}\n"
            f"created: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(self.created_at))}\n"
            f"sources: {json.dumps(self.source_msg_ids, ensure_ascii=False)}\n"
            "---"
        )
        heading = self.title or self.name
        instructions = "\n".join(f"{i}. {step}" for i, step in enumerate(self.steps, 1))
        return f"{frontmatter}\n\n# {heading}\n\n{instructions}\n"

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "steps": list(self.steps),
            "source_session": self.source_session,
            "source_msg_ids": list(self.source_msg_ids),
            "created_at": self.created_at,
        }


def _slugify(text: str, fallback: str = "skill") -> str:
    """把标题折成可用作目录名的 ASCII slug（全中文标题时退回时间戳）。"""
    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    if len(ascii_part) >= 3:
        return ascii_part[:40]
    return f"{fallback}-{time.strftime('%m%d-%H%M')}"


def skills_dir() -> Path:
    return DEFAULT_SKILLS_DIR


def list_skills(directory: Optional[Path] = None) -> List[Skill]:
    """按创建时间倒序列出全部 skill 草稿。"""
    base = Path(directory) if directory else skills_dir()
    if not base.exists():
        return []
    skills: List[Skill] = []
    for path in sorted(base.glob("*/SKILL.md")):
        try:
            skills.append(load_skill(path.parent.name, base))
        except (OSError, ValueError):
            continue
    skills.sort(key=lambda s: s.created_at, reverse=True)
    return skills


def load_skill(name: str, directory: Optional[Path] = None) -> Skill:
    """读取一份 skill；文件缺失或格式不对时抛 ``ValueError``。"""
    base = Path(directory) if directory else skills_dir()
    path = base / name / "SKILL.md"
    if not path.exists():
        raise ValueError(f"skill 不存在：{path}")
    text = path.read_text(encoding="utf-8")
    meta: Dict[str, str] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            raw, body = parts[1], parts[2]
            for line in raw.splitlines():
                if ":" not in line:
                    continue
                key, value = line.split(":", 1)
                meta[key.strip()] = value.strip()
    steps = [
        re.sub(r"^\d+[.、]\s*", "", line).strip()
        for line in body.splitlines()
        if re.match(r"^\d+[.、]\s*\S", line.strip())
    ]
    description = meta.get("description", "")
    try:
        description = json.loads(description)
    except (TypeError, ValueError):
        description = description.strip('"')
    try:
        sources = json.loads(meta.get("sources", "[]"))
    except (TypeError, ValueError):
        sources = []
    title = ""
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    return Skill(
        name=meta.get("name") or name,
        description=description,
        steps=steps,
        title=title,
        source_session=meta.get("session", ""),
        source_msg_ids=sources if isinstance(sources, list) else [],
    )


def render_skills_block(limit: int = 8, directory: Optional[Path] = None) -> str:
    """渲染「已有方法」清单，供 agent 的 system prompt 使用。空目录返回空串。"""
    skills = list_skills(directory)[:limit]
    if not skills:
        return ""
    lines = [
        f"- {s.name}（{s.title}）：{s.description}" if s.title else f"- {s.name}：{s.description}"
        for s in skills
    ]
    return (
        "以下是此前会话沉淀下来的核对方法（Skill）。若当前问题与某条描述相符，"
        "先用 read_skill 取出它的步骤，再按步骤执行：\n" + "\n".join(lines)
    )


def _transcript(turns: List[Dict], max_chars: int = 6000) -> str:
    lines = []
    for turn in turns:
        role = "用户" if turn.get("role") == "user" else "助手"
        msg_id = turn.get("msg_id") or ""
        text = (turn.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"[{msg_id}] {role}：{text[:1200]}")
    transcript = "\n".join(lines)
    return transcript[-max_chars:] if len(transcript) > max_chars else transcript


def distill_skill(
    session_id: str,
    turns: Optional[List[Dict]] = None,
    manager=None,
    model: Optional[str] = None,
    directory: Optional[Path] = None,
    name: Optional[str] = None,
    min_turns: int = 2,
    force: bool = False,
) -> Skill:
    """把一段已结束的会话提炼成 ``SKILL.md``。

    :param turns: 直接给消息列表（每项含 ``role/text/msg_id``）；不给时从 ``manager`` 取归档
    :param manager: ``MemoryManager`` 实例，用于读取该会话的完整归档（含窗口外）
    :param name: 指定目录名；默认由标题生成 slug
    :param force: 同名 skill 已存在时是否覆盖
    """
    if turns is None:
        if manager is None:
            raise ValueError("distill_skill 需要 turns 或 manager 之一")
        session = manager.session(session_id)
        turns = [t.to_dict() for t in session.archive]
    turns = [t for t in turns if (t.get("text") or "").strip()]
    if len(turns) < min_turns:
        raise ValueError(
            f"会话 {session_id} 只有 {len(turns)} 条有效消息，至少要 {min_turns} 条才能提炼方法"
        )

    payload = {
        "会话编号": session_id,
        "消息条数": len(turns),
        "已结束的财报问答会话": _transcript(turns),
    }
    data = chat_json(
        [
            {"role": "system", "content": _DISTILL_SYSTEM},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ],
        model=model,
        temperature=0.1,
    )
    if not data:
        raise ValueError("提炼失败：模型未返回可解析的 JSON")

    title = str(data.get("title") or "").strip()
    description = str(data.get("description") or "").strip()
    steps = [str(s).strip() for s in (data.get("steps") or []) if str(s).strip()]
    # 与参考实现同样的校验：不合规就报错，不写半成品
    if not 1 <= len(description) <= MAX_DESCRIPTION_CHARS:
        raise ValueError(f"提炼结果缺少适用说明或超过 {MAX_DESCRIPTION_CHARS} 字：{description!r}")
    if not MIN_STEPS <= len(steps) <= MAX_STEPS:
        raise ValueError(f"提炼结果的步骤数应为 {MIN_STEPS}–{MAX_STEPS} 条，实际 {len(steps)} 条")
    if not all(steps):
        raise ValueError("提炼结果存在空步骤")

    slug = name or _slugify(title or description, fallback=session_id)
    base = Path(directory) if directory else skills_dir()
    target_dir = base / slug
    if target_dir.exists() and not force:
        raise FileExistsError(f"skill 已存在：{target_dir}（加 force=True 覆盖）")

    skill = Skill(
        name=slug,
        description=description,
        steps=steps,
        title=title,
        source_session=session_id,
        source_msg_ids=[t.get("msg_id") or "" for t in turns if t.get("msg_id")],
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / "SKILL.md"
    # 原子写：半截文件会让 list_skills 解析失败
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(skill.to_markdown(), encoding="utf-8")
    tmp.replace(path)
    return skill
