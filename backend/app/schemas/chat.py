"""聊天相关请求体。字段与 CLI/Streamlit 的参数一一对应，方便三个入口行为一致。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Mode = Literal["auto", "reactive", "deliberative", "rag"]


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    session_id: str = Field(default="web", max_length=64)
    mode: Mode = "auto"
    kind: str = "string"
    company: Optional[str] = None
    model: Optional[str] = None
    memory_backend: Literal["auto", "es", "sqlite"] = "auto"
    max_turns: int = Field(default=8, ge=2, le=50)
    long_term_k: int = Field(default=3, ge=0, le=20)
    no_summary: bool = False


class ChatResponse(BaseModel):
    final_answer: str
    steps: list = []
    trace: list = []
    memory: Optional[dict] = None
    processing_mode: Optional[str] = None
    query_type: Optional[str] = None
    model: Optional[str] = None
    elapsed: float = 0.0
