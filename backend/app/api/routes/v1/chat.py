from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse

from app.api.deps import get_memory, get_pipeline, require_token
from app.core.config import get_settings
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.chat_service import stream_answer, stream_events
from app.streaming.sse import SSE_HEADERS, encode

router = APIRouter(tags=["chat"], dependencies=[Depends(require_token)])


@router.post("/chat/stream")
async def chat_stream(
    body: ChatRequest,
    pipeline: Any = Depends(get_pipeline),
    memory: Any = Depends(get_memory),
) -> StreamingResponse:
    """SSE 流式问答：事件类型 meta / trace / tool / token / references / done / error。"""
    settings = get_settings()

    async def gen():
        yield encode(
            "meta",
            {
                "session_id": body.session_id,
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
) -> ChatResponse:
    """非流式版本：聚合完整答案，便于脚本/测试与不支持 SSE 的客户端。"""
    settings = get_settings()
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
