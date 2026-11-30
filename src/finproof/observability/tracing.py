"""LangSmith 链路追踪（可选，不装不配也不影响主流程）。

只做一件事：把「一次问答」拆成一棵 run 树送到 LangSmith，供 Tracing 仪表板出图。

启用方式（任一即可）：

- ``.env`` 里写 ``LANGCHAIN_TRACING_V2=true`` 与 ``LANGSMITH_PROJECT=finproof-prod``
- 或命令行加 ``--trace``（等价于设置上面两个变量）

投递目标固定为 ``LANGSMITH_PROJECT``，不使用 SDK 的 agent 地址（``LANGSMITH_AGENT_*``）。

关闭时所有 ``@traced`` 装饰的函数都走原实现，零额外开销（只多一次环境变量判断）。
"""

from __future__ import annotations

import functools
import os
from typing import Any, Callable, Optional

DEFAULT_PROJECT = "finproof-prod"
DEFAULT_ENDPOINT = "https://api.smith.langchain.com"


def tracing_enabled() -> bool:
    """是否要把 trace 发到 LangSmith。"""
    if not os.getenv("LANGSMITH_API_KEY"):
        return False
    return os.getenv("LANGCHAIN_TRACING_V2", "").strip().lower() == "true"


def init_tracing(project: Optional[str] = None, force: bool = False) -> bool:
    """读 .env、规整环境变量，返回最终是否启用。

    ``force=True``（CLI 的 ``--trace``）会打开 ``LANGCHAIN_TRACING_V2``，
    这样用户不必改 .env。
    """
    from finproof.llm.client import ensure_env

    ensure_env()
    if force:
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
    name = project or os.getenv("LANGSMITH_PROJECT") or DEFAULT_PROJECT
    os.environ.setdefault("LANGSMITH_ENDPOINT", DEFAULT_ENDPOINT)
    os.environ.setdefault("LANGSMITH_PROJECT", name)
    os.environ.setdefault("LANGCHAIN_PROJECT", name)
    os.environ.setdefault("LANGCHAIN_TRACING_V2", os.getenv("LANGCHAIN_TRACING_V2", "false"))
    return tracing_enabled()


def traced(
    name: Optional[str] = None,
    run_type: str = "chain",
    metadata: Optional[dict] = None,
) -> Callable:
    """按 ``langsmith.traceable`` 语义打点；未启用时等价于空装饰器。"""

    def decorator(fn: Callable) -> Callable:
        wrapped: Optional[Callable] = None

        @functools.wraps(fn)
        def inner(*args: Any, **kwargs: Any) -> Any:
            nonlocal wrapped
            if not tracing_enabled():
                return fn(*args, **kwargs)
            if wrapped is None:
                from langsmith import traceable

                wrapped = traceable(
                    run_type=run_type, name=name or fn.__name__, metadata=metadata or {}
                )(fn)
            return wrapped(*args, **kwargs)

        return inner

    return decorator


def trace_llm_usage(prompt_tokens: int, completion_tokens: int, model: str = "") -> None:
    """把 token 用量挂到当前 run 上（LangSmith 的 Cost & Tokens 图表读这个）。"""
    if not tracing_enabled():
        return
    try:
        from langsmith.run_helpers import get_current_run_tree

        run = get_current_run_tree()
        if run is None:
            return
        meta = run.extra.setdefault("metadata", {})
        meta["usage_metadata"] = {
            "input_tokens": int(prompt_tokens),
            "output_tokens": int(completion_tokens),
            "total_tokens": int(prompt_tokens) + int(completion_tokens),
        }
        if model:
            meta.setdefault("ls_model_name", model)
    except Exception:  # noqa: BLE001 - 打点失败绝不影响主流程
        pass
