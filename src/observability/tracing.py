"""LangSmith 链路追踪（可选，不装不配也不影响主流程）。

只做一件事：把「一次问答」拆成一棵 run 树送到 LangSmith，供 Tracing 仪表板出图。

启用方式（任一即可）：

- ``.env`` 里写 ``LANGCHAIN_TRACING_V2=true`` 与 ``LANGSMITH_PROJECT=ragcy-prod``
- 或命令行加 ``--trace``（等价于设置上面两个变量）

关闭时所有 ``@traced`` 装饰的函数都走原实现，零额外开销（只多一次环境变量判断）。
"""

from __future__ import annotations

import functools
import os
from typing import Any, Callable, Optional

DEFAULT_PROJECT = "ragcy-prod"
DEFAULT_ENDPOINT = "https://api.smith.langchain.com"


def agent_metadata() -> dict:
    """身份标签：agent id 与运行环境，作为 metadata 打进每条 run。"""
    meta = {}
    agent_id = (os.getenv("LANGSMITH_AGENT_ID") or "").strip()
    environment = (os.getenv("LANGSMITH_AGENT_ENVIRONMENT") or "").strip()
    if agent_id:
        meta["agent_id"] = agent_id
    if environment:
        meta["environment"] = environment
    return meta


def agent_address():
    """``LANGSMITH_AGENT_ID`` + ``LANGSMITH_AGENT_ENVIRONMENT`` → LangSmith 地址。

    新版 SDK 支持把 runs 直接送到「agent / 环境」而不是项目里。注意两点：
    ``langsmith>=0.16`` 要求传 ``AgentAddress`` 对象（``ls.agent_address(...)``），
    不再接受裸字符串；且**地址与项目互斥**，同时设置会被 SDK/服务端拒绝。
    """
    agent_id = (os.getenv("LANGSMITH_AGENT_ID") or "").strip()
    environment = (os.getenv("LANGSMITH_AGENT_ENVIRONMENT") or "").strip().lower()
    if not agent_id or not environment:
        return None
    try:
        from langsmith import agent_address as _mk

        return _mk(agent_id, environment)
    except Exception:  # noqa: BLE001 - 老版本 SDK 回退到字符串地址
        return f"lrn:agents/{agent_id}/environments/{environment}"


def agent_tags() -> list:
    """与 metadata 对应的 tags，便于在 Tracing 页面按 tag 过滤。"""
    tags = []
    if (os.getenv("LANGSMITH_AGENT_ID") or "").strip():
        tags.append(f"agent:{os.environ['LANGSMITH_AGENT_ID'].strip()}")
    if (os.getenv("LANGSMITH_AGENT_ENVIRONMENT") or "").strip():
        tags.append(f"env:{os.environ['LANGSMITH_AGENT_ENVIRONMENT'].strip()}")
    return tags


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
    from llm.client import ensure_env

    ensure_env()
    if force:
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
    name = project or os.getenv("LANGSMITH_PROJECT") or DEFAULT_PROJECT
    os.environ.setdefault("LANGSMITH_ENDPOINT", DEFAULT_ENDPOINT)
    if agent_address():
        # 地址与项目互斥：配了 agent 地址就不能再写 LANGSMITH_PROJECT，否则 SDK 直接不上报
        os.environ.pop("LANGSMITH_PROJECT", None)
        os.environ.pop("LANGCHAIN_PROJECT", None)
    else:
        os.environ.setdefault("LANGSMITH_PROJECT", name)
        os.environ.setdefault("LANGCHAIN_PROJECT", name)
    os.environ.setdefault("LANGCHAIN_TRACING_V2", os.getenv("LANGCHAIN_TRACING_V2", "false"))
    return tracing_enabled()


def traced(
    name: Optional[str] = None,
    run_type: str = "chain",
    metadata: Optional[dict] = None,
) -> Callable:
    """给函数套一层 LangSmith run；未启用时等价于空装饰器。

    用 ``trace()`` 上下文管理器而不是 ``traceable``，是为了让
    ``LANGSMITH_AGENT_ID`` / ``LANGSMITH_AGENT_ENVIRONMENT`` 这类**运行时**信息
    能作为 metadata + tags 打进每条 run（``traceable`` 的 metadata 在装饰时求值）。
    """

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def inner(*args: Any, **kwargs: Any) -> Any:
            if not tracing_enabled():
                return fn(*args, **kwargs)
            from langsmith import trace

            merged = dict(metadata or {})
            merged.update(agent_metadata())
            address = agent_address()
            kwargs_trace = {"address": address} if address else {}
            with trace(
                name=name or fn.__name__,
                run_type=run_type,
                tags=agent_tags(),
                metadata=merged,
                **kwargs_trace,
            ):
                return fn(*args, **kwargs)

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
