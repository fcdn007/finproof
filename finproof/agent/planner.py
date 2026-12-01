"""Agent 规划循环：让 Qwen 自己决定「查什么、查几次、怎么答」。

采用 OpenAI 兼容模式（``https://dashscope.aliyuncs.com/compatible-mode/v1``）的
function calling，不引入 langchain / qwen-agent 之类重依赖，工具执行复用
:mod:`agent.tools` 里对既有 Pipeline 能力的包装。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional

from finproof.observability import traced, tracing_enabled

COMPATIBLE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_AGENT_MODEL = os.getenv("DASHSCOPE_CHAT_MODEL") or "qwen-plus"

SYSTEM_PROMPT = """你是「财报投研助手」智能体，服务对象是二级市场研究员。

工作方式：
0. **取证优先**：只要问题涉及具体数值、年份、口径、公司事实，就必须先调用 `search_reports`（或 `answer_question`）拿原文，再作答。**即使记忆块里已经出现过相同数字，也必须重新调用工具核对**——记忆块不构成证据，跳过工具直接用记忆作答属于严重错误。历史记忆只能帮你理解指代（如「那毛利率呢」指的是上一轮的公司/指标）。
1. 先判断问题类型。问「库里有什么」→ 用 list_knowledge_base；问具体财务数据/口径/原文 → 先 search_reports 定位证据，必要时再 answer_question 产出结论；问多家公司对比 → compare_companies；问「我之前问过什么」→ recall_memory。
2. 调用工具时不要臆造参数；不确定公司名就先 list_knowledge_base。
3. 拿到工具结果后，如果信息足够就直接作答，不要为了流程完整而重复调用同一工具（同一 query 最多检索一次）。
4. 最终回答必须：先给结论，再给依据（报告名 + 页码），再说明口径或不确定性。数字保留原文精度与单位。
   **口径核对**：摘录的数字必须与问题同期间、同币种——「2024 年毛利率」不等于「4Q24 毛利率」，「22.6%」若出自「4Q24 毛利率为 22.6%」就必须写明是单季；找不到全年口径时先补一次针对性检索（如「2024年全年 毛利率 18%」），仍找不到才能说「知识库未给出全年值」。
5. 工具返回 error 时必须修正参数重试一次；重试仍失败就回答「知识库检索失败：<原因>」。
   `search_reports` 返回的片段不足以支撑结论（例如只有单季数据、没有全年口径）时，改用 `answer_question` 再问一遍——它会走完整 RAG 流水线（重排 + 分题型提示词 + 页码校验），通常能补上 search 漏掉的页面。
6. **严禁用你自己的训练记忆代替知识库内容**：本知识库包含 9 份中芯国际报告（含 2024 年年报、2025 年一季报点评）。禁止声称「某年数据尚未发布」「最新只到 2023 年」这类与知识库冲突的话；只要工具没给出原文，就不要写具体数字。
7. 最多 6 步；用中文简洁作答。"""


#: 需要先取证的问题特征：具体数值、指标、期间、比较。命中这些词时第一轮强制调用工具，
#: 避免模型直接拿「记忆块里出现过的数字」当答案（记忆不构成证据）。
_EVIDENCE_HINT = re.compile(
    r"\d|多少|几[个次]?|率|收入|营收|利润|毛利|净利|资产|负债|现金|产能|利用率|研发|资本开支|"
    r"同比|环比|增长|下降|对比|比较|口径|什么时候|哪一年|第几"
)


def needs_evidence(question: str) -> bool:
    """问题是否需要检索取证。用于决定第一轮是否强制 tool_choice=required。"""
    return bool(_EVIDENCE_HINT.search(question or ""))


class FinancialAgent:
    """一次问答 = 一次规划循环。线程内无状态，可被 CLI / Web API 复用。"""

    def __init__(
        self,
        pipeline,
        model: Optional[str] = None,
        max_steps: int = 6,
        temperature: float = 0.2,
        memory=None,
        toolbox=None,
    ):
        from finproof.agent.tools import ToolBox

        self.pipeline = pipeline
        self.model = model or os.getenv("DASHSCOPE_AGENT_MODEL") or DEFAULT_AGENT_MODEL
        self.max_steps = max(1, int(max_steps))
        self.temperature = temperature
        self.toolbox = toolbox or ToolBox(pipeline, memory=memory)
        self.memory = memory or self.toolbox.memory
        self._client = None

    # ---------- 基础设施 ----------
    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI

            api_key = os.getenv("DASHSCOPE_API_KEY")
            if not api_key:
                raise RuntimeError("未配置 DASHSCOPE_API_KEY，请在项目根目录的 .env 中添加该键")
            client = OpenAI(base_url=COMPATIBLE_BASE_URL, api_key=api_key, timeout=180)
            # 开启追踪时用 langsmith 包装，LLM 调用的模型名/token 用量才会出现在 Tracing 里
            if tracing_enabled():
                try:
                    from langsmith.wrappers import wrap_openai

                    client = wrap_openai(client, chat_name="llm.agent")
                except Exception:  # noqa: BLE001 - 打点失败不影响主流程
                    pass
            self._client = client
        return self._client

    def _system_messages(self, session_id: str, question: str) -> List[Dict[str, str]]:
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        try:
            from finproof.memory.skill import render_skills_block

            skills_block = render_skills_block()
        except Exception:  # noqa: BLE001 - 方法库不可用不应阻断问答
            skills_block = ""
        if skills_block:
            messages.append({"role": "system", "content": skills_block})
        if self.memory is None:
            return messages
        try:
            ctx = self.memory.build_context(session_id, question)
        except Exception as exc:  # noqa: BLE001 - 记忆不可用不应阻断问答
            print(f"[agent] 记忆构建失败，跳过：{type(exc).__name__}: {exc}")
            return messages
        if ctx.get("block"):
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "以下是同一会话的历史对话，仅用于理解指代关系与上下文连续性。"
                        "它是「过去说过的话」，不是知识库事实：其中的数字可能有误，"
                        "任何数值结论都必须重新调用工具检索原文后再给出。\n"
                        f"{ctx['block']}"
                    ),
                }
            )
        return messages

    # ---------- 流式主流程 ----------
    def run_stream(
        self,
        question: str,
        session_id: str = "default",
        record_memory: bool = True,
    ):
        """ReAct 循环的流式版本，yield `(event, payload)` 元组。

        event 取值：`token`（文本增量）、`tool`（工具开始/结束）、`done`（最终结果）。
        与 `run()` 的区别只在「读响应」这一段：这里逐帧聚合 delta，工具调用参数
        也是分片到达的，必须按 `index` 累积到流结束后再执行。
        """
        self.toolbox.set_session(session_id)
        specs = self.toolbox.specs()
        tools = [spec.as_openai_schema() for spec in specs]
        tool_map = {spec.name: spec.func for spec in specs}

        messages = self._system_messages(session_id, question)
        messages.append({"role": "user", "content": question})

        steps: List[Dict[str, Any]] = []
        started = time.time()
        final_text = ""

        force_tools = needs_evidence(question)
        for step in range(1, self.max_steps + 1):
            stream = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=tools,
                tool_choice="required" if (step == 1 and force_tools) else "auto",
                temperature=self.temperature,
                stream=True,
            )
            step_text: List[str] = []
            calls: Dict[int, Dict[str, str]] = {}
            for chunk in stream:
                choice = chunk.choices[0] if getattr(chunk, "choices", None) else None
                if choice is None:
                    continue
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                text = getattr(delta, "content", None)
                if text:
                    step_text.append(text)
                    yield ("token", {"delta": text})
                for tc in getattr(delta, "tool_calls", None) or []:
                    slot = calls.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                    if getattr(tc, "id", None):
                        slot["id"] = tc.id
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["args"] += fn.arguments

            content = "".join(step_text).strip()
            if not calls:
                final_text = content
                break

            ordered = [calls[i] for i in sorted(calls)]
            messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": [
                        {
                            "id": c["id"],
                            "type": "function",
                            "function": {"name": c["name"], "arguments": c["args"]},
                        }
                        for c in ordered
                    ],
                }
            )

            for call in ordered:
                name = call["name"]
                raw_args = call["args"] or "{}"
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {}

                yield ("tool", {"name": name, "args": args, "status": "start"})
                fn = tool_map.get(name)
                elapsed = 0.0
                if fn is None:
                    result = json.dumps({"error": f"未知工具：{name}"}, ensure_ascii=False)
                else:
                    t0 = time.time()
                    try:
                        result = fn(**args)
                    except TypeError as exc:
                        result = json.dumps({"error": f"参数错误：{exc}"}, ensure_ascii=False)
                    except Exception as exc:  # noqa: BLE001
                        result = json.dumps(
                            {"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
                        )
                    elapsed = round(time.time() - t0, 2)

                failed = '"error"' in result
                yield (
                    "tool",
                    {"name": name, "status": "end", "seconds": elapsed, "error": failed},
                )
                steps.append(
                    {"step": step, "tool": name, "args": args, "seconds": elapsed, "result": result}
                )
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                if failed:
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "上一步工具调用失败。请修正参数重试一次；若再次失败，"
                                "直接回答「知识库检索失败：<原因>」，不得使用模型自身记忆作答。"
                            ),
                        }
                    )
        else:
            final_text = final_text or "（达到最大步数仍未得出结论，请缩小问题范围后重试）"

        succeeded = [s for s in steps if '"error"' not in (s.get("result") or "")]
        if steps and not succeeded:
            first_err = next(
                (s["result"][:300] for s in steps if '"error"' in (s.get("result") or "")), ""
            )
            final_text = f"知识库检索失败，无法作答（全部 {len(steps)} 次工具调用均报错）。\n\n原因：{first_err}"

        memory_stats = None
        if self.memory is not None and record_memory:
            try:
                self.memory.record_turn(session_id, question, final_text)
                memory_stats = self.memory.stats()
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 记忆写入失败：{type(exc).__name__}: {exc}")

        yield (
            "done",
            {
                "final_answer": final_text,
                "steps": steps,
                "model": self.model,
                "elapsed": round(time.time() - started, 2),
                "memory": memory_stats,
            },
        )

    # ---------- 主流程 ----------
    @traced(run_type="chain", name="agent.react")
    def run(
        self,
        question: str,
        session_id: str = "default",
        on_step: Optional[Callable[[Dict[str, Any]], None]] = None,
        record_memory: bool = True,
    ) -> Dict[str, Any]:
        self.toolbox.set_session(session_id)
        specs = self.toolbox.specs()
        tools = [spec.as_openai_schema() for spec in specs]
        tool_map = {spec.name: spec.func for spec in specs}

        messages = self._system_messages(session_id, question)
        messages.append({"role": "user", "content": question})

        steps: List[Dict[str, Any]] = []
        started = time.time()
        final_text = ""

        force_tools = needs_evidence(question)
        for step in range(1, self.max_steps + 1):
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                tools=tools,
                tool_choice="required" if (step == 1 and force_tools) else "auto",
                temperature=self.temperature,
            )
            msg = resp.choices[0].message
            calls = getattr(msg, "tool_calls", None)

            if not calls:
                final_text = (msg.content or "").strip()
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.function.name, "arguments": c.function.arguments},
                        }
                        for c in calls
                    ],
                }
            )

            for call in calls:
                name = call.function.name
                raw_args = call.function.arguments or "{}"
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except json.JSONDecodeError:
                    args = {}

                fn = tool_map.get(name)
                elapsed = 0.0
                if fn is None:
                    result = json.dumps({"error": f"未知工具：{name}"}, ensure_ascii=False)
                else:
                    t0 = time.time()
                    try:
                        result = fn(**args)
                    except TypeError as exc:  # 参数不符合 schema
                        result = json.dumps({"error": f"参数错误：{exc}"}, ensure_ascii=False)
                    except Exception as exc:  # noqa: BLE001
                        result = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
                    elapsed = round(time.time() - t0, 2)

                step_info = {"step": step, "tool": name, "args": args, "seconds": elapsed, "result": result}
                steps.append(step_info)
                if on_step:
                    on_step(step_info)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                if '"error"' in result:
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "上一步工具调用失败。请修正参数重试一次；若再次失败，"
                                "直接回答「知识库检索失败：<原因>」，不得使用模型自身记忆作答。"
                            ),
                        }
                    )
        else:
            final_text = final_text or "（达到最大步数仍未得出结论，请缩小问题范围后重试）"

        succeeded = [s for s in steps if '"error"' not in (s.get("result") or "")]
        if steps and not succeeded:
            first_err = next(
                (s["result"][:300] for s in steps if '"error"' in (s.get("result") or "")), ""
            )
            final_text = f"知识库检索失败，无法作答（全部 {len(steps)} 次工具调用均报错）。\n\n原因：{first_err}"

        answer = {
            "final_answer": final_text,
            "steps": steps,
            "model": self.model,
            "elapsed": round(time.time() - started, 2),
            "memory": None,
        }
        if self.memory is not None and record_memory:
            try:
                self.memory.record_turn(session_id, question, final_text)
                answer["memory"] = self.memory.stats()
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 记忆写入失败：{type(exc).__name__}: {exc}")
        return answer
