"""dashscope 调用与 LLM 文本解析的公共工具。

`extract_json_object` 原先只在 `finproof/retrieval/reranking.py` 内部使用；Doc2Query、健康度检查、
对话知识沉淀都要做「剥掉 ```json 围栏 → 括号配对 → 只解析配平片段」这一套，
因此集中到这里，避免每个新模块各写一份。

`chat()` 把 dashscope 的三种响应形态（200 / 429 / 其他错误）统一成一个异常出口，
调用方不需要再关心 `GenerationResponse` 是 dict 子类这件事。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

from finproof.observability import traced, trace_llm_usage

from dotenv import load_dotenv

_ENV_LOADED = False


def ensure_env() -> None:
    """确保项目根目录的 .env 已载入（幂等）。

    各模块历史上都是在自己的构造函数里 `load_dotenv()`，裸脚本/新增入口一旦漏调，
    `chat()` 就会报「未配置 DASHSCOPE_API_KEY」。这里在真正调用前兜一次，
    与 `finproof/llm/api.py`、`finproof/retrieval/hybrid.py` 的做法一致。
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    root = Path(__file__).resolve().parents[3]
    load_dotenv(root / ".env")
    load_dotenv()  # 兼容从项目根目录启动的情况
    _ENV_LOADED = True

# 默认对话模型：qwen-plus（qwen-turbo 在本项目账号下长期 Throttling.RateQuota）
DEFAULT_CHAT_MODEL = "qwen-plus"


def extract_json_object(text: str):
    """从 LLM 输出里抠出第一个完整的 JSON 对象。

    dashscope 只返回字符串，模型常会在 JSON 前后加解释、或用 ```json 围栏包住，
    因此不能直接 json.loads 整段文本。这里先剥围栏，再从第一个 '{' 开始做括号配对
    （跳过字符串里的括号与转义），配对成功后只解析这一小段。
    """
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(candidate)):
        char = candidate[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(candidate[start:index + 1])
                except json.JSONDecodeError:
                    return None
    return None


@traced(run_type="llm", name="llm.chat")
def chat(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    retries: int = 4,
    base_delay: float = 2.0,
) -> str:
    """调用 dashscope 的 qwen 模型，返回 assistant 文本；429 / 5xx 指数退避重试。"""
    import dashscope

    ensure_env()
    api_key = os.getenv("DASHSCOPE_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，请在项目根目录的 .env 中添加该键")
    dashscope.api_key = api_key
    model = model or os.getenv("DASHSCOPE_CHAT_MODEL") or DEFAULT_CHAT_MODEL

    last_response = None
    for attempt in range(retries):
        try:
            response = dashscope.Generation.call(
                model=model,
                messages=messages,
                temperature=temperature,
                result_format="message",
            )
        except Exception as exc:  # 网络层异常：requests.ReadTimeout / ConnectionError 等
            last_response = f"{type(exc).__name__}: {exc}"
            if attempt + 1 >= retries:
                raise RuntimeError(f"DashScope 调用重试 {retries} 次仍失败：{last_response}") from exc
            delay = base_delay * (2 ** attempt)
            print(f"DashScope 请求异常（{type(exc).__name__}），{delay:.0f}s 后重试（{attempt + 1}/{retries}）")
            time.sleep(delay)
            continue
        status = getattr(response, "status_code", None)
        if status == 200:
            try:
                text = response.output.choices[0].message.content
            except (AttributeError, IndexError, KeyError) as exc:
                raise RuntimeError(f"DashScope 返回结构异常：{response}") from exc
            usage = getattr(response, "usage", None)
            if usage is not None:  # 给 LangSmith 的 Cost & Tokens 图表提供用量
                try:
                    trace_llm_usage(
                        getattr(usage, "input_tokens", 0) or 0,
                        getattr(usage, "output_tokens", 0) or 0,
                        model,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return text
        if status == 429 or (isinstance(status, int) and status >= 500):
            last_response = response
            time.sleep(base_delay * (2 ** attempt))
            continue
        raise RuntimeError(
            f"DashScope 调用失败：status={status}, "
            f"code={getattr(response, 'code', None)}, "
            f"message={getattr(response, 'message', None)}"
        )
    raise RuntimeError(f"DashScope 调用重试 {retries} 次仍失败：{last_response}")


COMPATIBLE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def stream_chat(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    timeout: float = 180.0,
):
    """流式调用 qwen（OpenAI 兼容端点），逐段 yield 文本增量。

    与 `chat()` 的分工：`chat()` 走 dashscope SDK、要完整 JSON；流式场景只需要
    纯文本增量，用 openai SDK 更直接（`stream=True` 直接给 delta 迭代器）。
    """
    from openai import OpenAI

    ensure_env()
    api_key = os.getenv("DASHSCOPE_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 DASHSCOPE_API_KEY，请在项目根目录的 .env 中添加该键")
    model = model or os.getenv("DASHSCOPE_CHAT_MODEL") or DEFAULT_CHAT_MODEL

    client = OpenAI(base_url=COMPATIBLE_BASE_URL, api_key=api_key, timeout=timeout)
    stream = client.chat.completions.create(
        model=model,
        messages=messages,
        temperature=temperature,
        stream=True,
        # 让服务端在最后一帧带上 usage，便于统计 token（部分模型忽略该参数）
        stream_options={"include_usage": True},
    )
    for chunk in stream:
        choices = getattr(chunk, "choices", None)
        if not choices:
            continue
        delta = choices[0].delta
        text = getattr(delta, "content", None)
        if text:
            yield text


def chat_json(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    retries: int = 4,
) -> Optional[dict]:
    """调用 LLM 并把返回文本解析成 JSON 对象；解析不出来返回 None。"""
    content = chat(messages, model=model, temperature=temperature, retries=retries)
    return extract_json_object(content)
