"""把同步的 RAG/Agent 内核桥接成 async 事件流。

内核（`finproof/`）全是同步阻塞代码（requests / dashscope / openai SDK），
直接在事件循环里跑会卡住所有请求，因此统一丢到工作线程，用 `asyncio.Queue`
回传；队列读超时就发一个心跳，避免长任务（如 answer_question 75s）被代理断开。
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, AsyncIterator, Dict, Iterator, Optional, Tuple

from app.core.config import Settings

Event = Tuple[str, Dict[str, Any]]


async def _pump(sync_gen: Iterator[Event], heartbeat: float) -> AsyncIterator[Event]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=200)

    def worker() -> None:
        try:
            for item in sync_gen:
                asyncio.run_coroutine_threadsafe(queue.put(item), loop).result()
        except Exception as exc:  # noqa: BLE001 - 异常变成事件，别让线程静默死掉
            asyncio.run_coroutine_threadsafe(
                queue.put(("error", {"code": type(exc).__name__, "message": str(exc)})), loop
            ).result()
        finally:
            asyncio.run_coroutine_threadsafe(queue.put(None), loop).result()

    threading.Thread(target=worker, name="finproof-stream", daemon=True).start()

    while True:
        try:
            item = await asyncio.wait_for(queue.get(), timeout=heartbeat)
        except asyncio.TimeoutError:
            yield ("ping", {"ts": round(time.time(), 3)})
            continue
        if item is None:
            return
        yield item


def stream_answer(pipeline: Any, memory: Any, request: Any, settings: Settings) -> Iterator[Event]:
    """同步生成器：把一次问答拆成统一事件序列（供 `_pump` 消费）。"""
    model = request.model or settings.default_model
    started = time.time()

    if request.mode == "rag":
        # 固定 RAG 流水线走结构化 JSON 输出，无法逐字流；改为「阶段事件 + 一次性答案」
        yield ("trace", {"node": "rag", "label": "固定 RAG 流水线：检索 → 重排 → 结构化作答"})
        try:
            answer = pipeline.answer_single_question(
                request.question, kind=request.kind, company_name=request.company
            )
        except TypeError:
            answer = pipeline.answer_single_question(request.question, kind=request.kind)
        final = answer.get("final_answer") or "N/A"
        yield ("token", {"delta": final})
        yield (
            "references",
            {
                "items": [
                    {
                        "pdf_sha1": r.get("pdf_sha1"),
                        "page_index": r.get("page_index"),
                        "file_name": r.get("file_name"),
                    }
                    for r in (answer.get("references") or [])
                ]
            },
        )
        yield (
            "done",
            {
                "final_answer": final,
                "steps": [],
                "trace": [],
                "memory": answer.get("memory"),
                "processing_mode": "rag",
                "elapsed": round(time.time() - started, 2),
                "model": model,
            },
        )
        return

    if memory is not None:
        try:
            memory.max_turns = request.max_turns
            memory.long_term_top_k = request.long_term_k
            memory.summarize = not request.no_summary
        except Exception:  # noqa: BLE001
            pass

    from finproof.agent.graph import HybridAgent

    agent = HybridAgent(pipeline, model=model, memory=memory, max_steps=6)
    yield ("trace", {"node": "agent", "label": f"混合智能体启动（mode={request.mode}）"})
    for event, payload in agent.run_stream(
        request.question, session_id=request.session_id, mode=request.mode
    ):
        if event == "done":
            payload = {**payload, "elapsed": round(time.time() - started, 2), "model": model}
        yield (event, payload)


async def stream_events(
    pipeline: Any, memory: Any, request: Any, settings: Settings
) -> AsyncIterator[Event]:
    async for item in _pump(stream_answer(pipeline, memory, request, settings), settings.sse_heartbeat_seconds):
        yield item
