"""SSE 编码：把 (event, data) 序列化成 text/event-stream 帧。

不依赖 sse-starlette，手写 40 行即可，避免为了一个 5 行的协议再加依赖。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Iterable

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    # 关键：告诉 nginx 不要缓冲，否则前端会一次性收到全部内容
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream; charset=utf-8",
}


def encode(event: str, data: Any, event_id: str | None = None) -> str:
    """单帧：event\ndata: json\n\n（data 里不允许裸换行）。"""
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    lines = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    for line in payload.splitlines() or [""]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def comment(text: str = "ping") -> str:
    """心跳帧：以冒号开头，浏览器不会派发事件，只用于保活。"""
    return f": {text}\n\n"


async def sse_stream(events: Iterable[dict] | AsyncIterator[dict]) -> AsyncIterator[str]:
    """把服务层产出的 dict 事件（{event, data, id}）编码成 SSE 文本流。"""
    if hasattr(events, "__aiter__"):
        async for item in events:  # type: ignore[union-attr]
            yield encode(item["event"], item.get("data"), item.get("id"))
    else:
        for item in events:  # type: ignore[union-attr]
            yield encode(item["event"], item.get("data"), item.get("id"))
