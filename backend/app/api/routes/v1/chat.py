from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.api.deps import get_current_user, get_memory, get_pipeline
from app.core.config import get_settings
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.chat_service import stream_answer, stream_events
from app.streaming.sse import SSE_HEADERS, encode

router = APIRouter(tags=["chat"], dependencies=[Depends(get_current_user)])


def _scope_session(user_id: str, session_id: str) -> str:
    """会话 id 挂到用户命名空间（uid::session），短期/长期记忆按用户隔离。"""
    return f"{user_id}::{session_id}"


@router.post("/chat/stream")
async def chat_stream(
    body: ChatRequest,
    pipeline: Any = Depends(get_pipeline),
    memory: Any = Depends(get_memory),
    user: Any = Depends(get_current_user),
) -> StreamingResponse:
    """SSE 流式问答：事件类型 meta / trace / tool / token / references / done / error。"""
    settings = get_settings()
    client_session_id = body.session_id
    body.session_id = _scope_session(user.id, client_session_id)

    async def gen():
        yield encode(
            "meta",
            {
                "session_id": client_session_id,
                "user": {"id": user.id, "email": user.email, "role": user.role},
                "mode": body.mode,
                "model": body.model or settings.default_model,
            },
        )
        try:
            async for event, payload in stream_events(pipeline, memory, body, settings):
                if event == "ping":
                    yield ": ping\n\n"
                    continue
                yield encode(event, payload)
        except Exception as exc:  # noqa: BLE001 - SSE 已开始，只能以事件形式报告
            yield encode("error", {"code": type(exc).__name__, "message": str(exc)})

    return StreamingResponse(
        gen(), media_type="text/event-stream; charset=utf-8", headers=SSE_HEADERS
    )


@router.post("/chat", response_model=ChatResponse)
async def chat_once(
    body: ChatRequest,
    pipeline: Any = Depends(get_pipeline),
    memory: Any = Depends(get_memory),
    user: Any = Depends(get_current_user),
) -> ChatResponse:
    """非流式版本：聚合完整答案，便于脚本/测试与不支持 SSE 的客户端。"""
    settings = get_settings()
    body.session_id = _scope_session(user.id, body.session_id)
    final: dict = {}
    for event, payload in stream_answer(pipeline, memory, body, settings):
        if event == "done":
            final = payload
    return ChatResponse(
        final_answer=final.get("final_answer", ""),
        steps=final.get("steps") or [],
        trace=final.get("trace") or [],
        memory=final.get("memory"),
        processing_mode=final.get("processing_mode"),
        query_type=final.get("query_type"),
        model=final.get("model"),
        elapsed=final.get("elapsed", 0.0),
    )
