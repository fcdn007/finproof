"""三层混合智能体：反应式（快）＋ 协调层（路由）＋ 深思熟虑（慢）。

用 LangGraph 编排，节点顺序：

    assess(协调层) ─┬─ reactive ──────────────────────► END
                    └─ plan ─► execute ─► synthesize ──► END

- **反应式**：一个问题、1–3 次工具调用就答完，对应 ``FinancialAgent``（原 ReAct 循环）。
- **协调层**：一次轻量 LLM 调用判断 ``query_type`` 与 ``processing_mode``，决定走哪条路。
- **深思熟虑**：先出计划（拆子任务）→ 逐个子任务取证（各自仍走工具循环）→ 汇总成研究报告。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, TypedDict

from finproof.agent.planner import FinancialAgent
from finproof.observability import traced

MODES = ("auto", "reactive", "deliberative")

ASSESS_PROMPT = """你是财报问答系统的调度器。判断用户问题该走哪条处理链，只输出 JSON。

判定口径：
- reactive（即时响应）：单一事实查询、指标取值、口径解释、知识库元信息询问。
  例：「2024年营业收入是多少」「库里有几家公司」「毛利率是什么口径」
- deliberative（深思熟虑）：需要多步取证、跨报告交叉验证、趋势/因果分析、投资判断、多公司对比、写研究报告。
  例：「分析中芯国际近三年盈利能力变化的原因」「结合产能与资本开支判断 2025 年毛利率走势」

输出格式（不要多余文字）：
{"query_type": "emergency|informational|analytical", "processing_mode": "reactive|deliberative", "reason": "一句话理由"}"""

PLAN_PROMPT = """你是财报研究主管。把用户任务拆成 2–3 个可独立检索取证的子任务，只输出 JSON。

要求：
- 每个子任务聚焦一个可验证的问题（具体指标 + 期间 + 口径）。
- 子任务之间不要重复，按「先取数 → 再比较/归因」排序。
- 输出格式：{"analysis_goal": "一句话", "subtasks": [{"goal": "子任务描述"}]}"""

SYNTH_PROMPT = """你是财报分析师。下面是围绕用户问题收集到的多步取证结果。请写一份结论先行的分析。

结构（用 Markdown 小标题）：
## 结论
## 数据支撑（逐条给出数值 + 报告名 + 页码）
## 口径与风险（期间、币种、IFRS/A股口径差异、样本局限）
## 数据缺口（哪些点知识库没有覆盖）

硬性要求：只用下面材料里出现过的数字，不要补充你自己的记忆；材料没有的写「知识库未覆盖」。"""


class HybridState(TypedDict, total=False):
    question: str
    session_id: str
    mode: str
    query_type: str
    processing_mode: str
    reason: str
    plan: Dict[str, Any]
    subtasks: List[Dict[str, Any]]
    final_answer: str
    steps: List[Dict[str, Any]]
    trace: List[Dict[str, Any]]
    memory: Optional[Dict[str, Any]]


def _chat_json(client, model: str, system: str, user: str, temperature: float = 0.1) -> Dict[str, Any]:
    """一次 JSON 模式调用，失败返回空 dict（路由失败就按反应式处理）。"""
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            temperature=temperature,
            response_format={"type": "json_object"},
        )
        return json.loads(resp.choices[0].message.content or "{}")
    except Exception as exc:  # noqa: BLE001 - 协调失败不应阻断问答
        print(f"[hybrid] JSON 调用失败：{type(exc).__name__}: {exc}")
        return {}


class HybridAgent:
    """三层混合智能体的对外入口。"""

    def __init__(self, pipeline, model: Optional[str] = None, memory=None, max_steps: int = 6):
        self.pipeline = pipeline
        self.memory = memory
        self.max_steps = max_steps
        self._on_step: Optional[Callable] = None
        self.reactive = FinancialAgent(pipeline, model=model, max_steps=max_steps, memory=memory)
        self.model = self.reactive.model
        self.client = self.reactive.client
        self.toolbox = self.reactive.toolbox
        self.graph = self._build_graph()

    # ---------- 工具 ----------
    def _trace(self, layer: str, node: str, detail: str, seconds: float) -> Dict[str, Any]:
        return {"layer": layer, "node": node, "detail": detail, "seconds": round(seconds, 2)}

    # ---------- 节点：协调层 ----------
    @traced(run_type="chain", name="graph.assess")
    def assess(self, state: HybridState) -> Dict[str, Any]:
        mode = state.get("mode") or "auto"
        if mode in ("reactive", "deliberative"):
            return {
                "processing_mode": mode,
                "query_type": "analytical" if mode == "deliberative" else "informational",
                "reason": f"用户指定 {mode} 模式",
                "trace": [self._trace("协调层", "assess", f"强制 {mode}", 0.0)],
            }

        t0 = time.time()
        verdict = _chat_json(self.client, self.model, ASSESS_PROMPT, state["question"])
        mode_out = verdict.get("processing_mode", "reactive")
        if mode_out not in ("reactive", "deliberative"):
            mode_out = "reactive"
        reason = verdict.get("reason", "")
        return {
            "processing_mode": mode_out,
            "query_type": verdict.get("query_type", "informational"),
            "reason": reason,
            "trace": [
                self._trace(
                    "协调层", "assess",
                    f"判定 {mode_out}（{verdict.get('query_type', '?')}）：{reason}",
                    time.time() - t0,
                )
            ],
        }

    @traced(run_type="chain", name="graph.route")
    def route(self, state: HybridState) -> str:
        return "deliberative" if state.get("processing_mode") == "deliberative" else "reactive"

    # ---------- 节点：反应式 ----------
    @traced(run_type="chain", name="graph.reactive_node")
    def reactive_node(self, state: HybridState) -> Dict[str, Any]:
        t0 = time.time()
        result = self.reactive.run(
            state["question"],
            session_id=state.get("session_id", "default"),
            on_step=self._on_step,
        )
        steps = [
            {"layer": "反应式", **s} for s in result.get("steps", [])
        ]
        return {
            "final_answer": result.get("final_answer", ""),
            "steps": steps,
            "memory": result.get("memory"),
            "trace": list(state.get("trace") or [])
            + [self._trace("反应式", "react", f"{len(steps)} 次工具调用", time.time() - t0)],
        }

    # ---------- 节点：深思熟虑 ----------
    @traced(run_type="chain", name="graph.plan")
    def plan(self, state: HybridState) -> Dict[str, Any]:
        t0 = time.time()
        plan = _chat_json(self.client, self.model, PLAN_PROMPT, state["question"])
        subtasks = plan.get("subtasks") or [{"goal": state["question"]}]
        subtasks = subtasks[:3]
        return {
            "plan": plan,
            "subtasks": subtasks,
            "trace": list(state.get("trace") or []) + [
                self._trace(
                    "深思熟虑", "plan",
                    f"{len(subtasks)} 个子任务：" + "；".join(s.get("goal", "") for s in subtasks),
                    time.time() - t0,
                )
            ],
        }

    @traced(run_type="chain", name="graph.execute")
    def execute(self, state: HybridState) -> Dict[str, Any]:
        results: List[Dict[str, Any]] = []
        steps: List[Dict[str, Any]] = []
        trace = list(state.get("trace") or [])
        for index, subtask in enumerate(state.get("subtasks") or [], start=1):
            goal = subtask.get("goal") or state["question"]
            t0 = time.time()
            # 子任务各自走一次工具循环；不写记忆（记忆按主问题记一条）
            sub = self.reactive.run(
                f"[子任务 {index}/{len(state.get('subtasks') or [])}] {goal}",
                session_id=state.get("session_id", "default"),
                record_memory=False,
            )
            if self._on_step is not None:
                self._on_step(
                    {
                        "step": len(steps) + 1,
                        "tool": f"子任务 {index}/{len(state.get('subtasks') or [])}",
                        "args": {"goal": goal},
                        "seconds": round(time.time() - t0, 2),
                        "result": sub.get("final_answer", ""),
                    }
                )
            results.append({"goal": goal, "answer": sub.get("final_answer", "")})
            for s in sub.get("steps", []):
                steps.append({"layer": f"深思熟虑·子任务{index}", **s})
            trace.append(self._trace("深思熟虑", f"execute#{index}", goal, time.time() - t0))
        return {"plan": {**(state.get("plan") or {}), "results": results}, "steps": steps, "trace": trace}

    @traced(run_type="chain", name="graph.synthesize")
    def synthesize(self, state: HybridState) -> Dict[str, Any]:
        t0 = time.time()
        results = (state.get("plan") or {}).get("results") or []
        evidence = "\n\n".join(
            f"### 子任务 {i}：{r['goal']}\n{r['answer']}" for i, r in enumerate(results, start=1)
        )
        user = f"用户问题：{state['question']}\n\n取证材料：\n{evidence}"
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": SYNTH_PROMPT}, {"role": "user", "content": user}],
                temperature=0.3,
            )
            answer = (resp.choices[0].message.content or "").strip()
        except Exception as exc:  # noqa: BLE001 - 汇总失败时拼原始材料，别丢结果
            print(f"[hybrid] 汇总失败：{type(exc).__name__}: {exc}")
            answer = "（汇总调用失败，以下为各子任务原始结论）\n\n" + evidence

        memory_stats = None
        if self.memory is not None:
            try:
                self.memory.record_turn(state.get("session_id", "default"), state["question"], answer)
                memory_stats = self.memory.stats()
            except Exception as exc:  # noqa: BLE001
                print(f"[hybrid] 记忆写入失败：{type(exc).__name__}: {exc}")
        return {
            "final_answer": answer,
            "memory": memory_stats,
            "trace": list(state.get("trace") or [])
            + [self._trace("深思熟虑", "synthesize", "汇总为研究报告", time.time() - t0)],
        }

    # ---------- 流式编排 ----------
    def run_stream(
        self,
        question: str,
        session_id: str = "default",
        mode: str = "auto",
    ):
        """三层编排的流式版本，yield `(event, payload)`。

        事件与 LangGraph 的节点边界对齐：
        `trace`（协调层/规划/子任务推进）、`token`（文本增量）、`tool`（工具调用）、
        `done`（最终答案 + 轨迹）。反应式直接透传 `FinancialAgent.run_stream`，
        深思熟虑则「子任务同步执行 + 最终汇总流式输出」——子任务的 ReAct 循环内部
        仍然会调工具，但只有汇总阶段对用户逐字输出。
        """
        import time as _time

        started = _time.time()
        traces: List[Dict[str, Any]] = []
        mode = (mode or "auto").strip().lower()
        if mode not in MODES:
            mode = "auto"

        # ---- 1. 协调层：判定处理模式 ----
        t0 = _time.time()
        state: Dict[str, Any] = {"question": question, "session_id": session_id, "mode": mode}
        if mode == "auto":
            # 注意：node 只返回自己产出的键，这里是普通 dict（不是 LangGraph 的合并语义），
            # 必须 update 而不是整体替换，否则 question / session_id 会被丢掉。
            state.update(self.assess(state))  # type: ignore[arg-type]
            traces.extend(state.get("trace") or [])
        else:
            state["processing_mode"] = "deliberative" if mode == "deliberative" else "reactive"
            state["query_type"] = "manual"
            state["reason"] = f"用户显式指定 {mode}"
            traces.append(self._trace("协调", "assess", f"用户显式指定 {mode}", _time.time() - t0))
        yield (
            "trace",
            {
                "node": "assess",
                "label": f"{state.get('processing_mode')} / {state.get('query_type')}：{state.get('reason')}",
                "seconds": round(_time.time() - t0, 2),
            },
        )
        yield (
            "meta",
            {
                "mode": mode,
                "processing_mode": state.get("processing_mode"),
                "query_type": state.get("query_type"),
                "reason": state.get("reason"),
            },
        )

        # ---- 2. 反应式：直接透传子 Agent 的流 ----
        if state.get("processing_mode") != "deliberative":
            final: Dict[str, Any] = {}
            for event, payload in self.reactive.run_stream(
                question, session_id=session_id, record_memory=True
            ):
                if event == "done":
                    final = payload
                    continue  # 反应式的 done 由外层统一发，避免重复
                yield (event, payload)
            yield (
                "done",
                {
                    "final_answer": final.get("final_answer", ""),
                    "steps": final.get("steps") or [],
                    "trace": state.get("trace") or [],
                    "memory": final.get("memory"),
                    "processing_mode": "reactive",
                    "query_type": state.get("query_type"),
                    "elapsed": round(_time.time() - started, 2),
                    "model": self.model,
                },
            )
            return

        # ---- 3. 深思熟虑：规划 → 逐个子任务取证 → 流式汇总 ----
        t_plan = _time.time()
        planned = self.plan(state)  # type: ignore[assignment]
        state.update(planned)  # type: ignore[arg-type]
        traces = state.get("trace") or traces
        subtasks = (state.get("plan") or {}).get("subtasks") or []
        yield (
            "trace",
            {
                "node": "plan",
                "label": "拆解为 %d 个子任务：%s"
                % (len(subtasks), "；".join(t["goal"] for t in subtasks)),
                "seconds": round(_time.time() - t_plan, 2),
            },
        )
        yield ("plan", {"subtasks": [t["goal"] for t in subtasks]})

        results: List[Dict[str, Any]] = []
        for index, task in enumerate(subtasks, start=1):
            goal = task["goal"]
            t_sub = _time.time()
            yield ("trace", {"node": f"execute[{index}]", "label": f"开始：{goal}"})
            try:
                # 走子 Agent 的流式版本：把它的工具调用实时透出去，用户能看到
                # 「检索 → 计算 → 复核」的推进；子答案的正文不转发（避免污染最终报告）。
                answer: Dict[str, Any] = {}
                for event, payload in self.reactive.run_stream(
                    goal, session_id=session_id, record_memory=False
                ):
                    if event == "tool":
                        yield ("tool", {**payload, "subtask": index})
                    elif event == "done":
                        answer = payload
                results.append(
                    {
                        "goal": goal,
                        "answer": answer.get("final_answer", ""),
                        "steps": answer.get("steps") or [],
                    }
                )
                yield (
                    "trace",
                    {
                        "node": f"execute[{index}]",
                        "label": "完成：%s" % goal,
                        "seconds": round(_time.time() - t_sub, 2),
                        "steps": len(answer.get("steps") or []),
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 单个子任务失败不拖垮整体
                results.append({"goal": goal, "answer": f"（子任务失败：{type(exc).__name__}: {exc}）"})
                yield (
                    "trace",
                    {
                        "node": f"execute[{index}]",
                        "label": f"失败：{type(exc).__name__}",
                        "seconds": round(_time.time() - t_sub, 2),
                    },
                )

        evidence = "\n\n".join(
            f"### 子任务 {i}：{r['goal']}\n{r['answer']}" for i, r in enumerate(results, start=1)
        )
        user = f"用户问题：{question}\n\n取证材料：\n{evidence}"
        t_syn = _time.time()
        yield ("trace", {"node": "synthesize", "label": "汇总为研究报告（流式输出）"})

        from finproof.llm.client import stream_chat

        parts: List[str] = []
        try:
            for piece in stream_chat(
                [{"role": "system", "content": SYNTH_PROMPT}, {"role": "user", "content": user}],
                model=self.model,
                temperature=0.3,
            ):
                parts.append(piece)
                yield ("token", {"delta": piece})
        except Exception as exc:  # noqa: BLE001
            fallback = f"（汇总调用失败：{type(exc).__name__}: {exc}）\n\n{evidence}"
            parts = [fallback]
            yield ("token", {"delta": fallback})
        answer_text = "".join(parts).strip()

        memory_stats = None
        if self.memory is not None:
            try:
                self.memory.record_turn(session_id, question, answer_text)
                memory_stats = self.memory.stats()
            except Exception as exc:  # noqa: BLE001
                print(f"[hybrid] 记忆写入失败：{type(exc).__name__}: {exc}")

        traces.append(self._trace("深思熟虑", "synthesize", "汇总为研究报告", _time.time() - t_syn))
        yield (
            "done",
            {
                "final_answer": answer_text,
                "steps": [s for r in results for s in (r.get("steps") or [])],
                "trace": traces,
                "memory": memory_stats,
                "processing_mode": "deliberative",
                "query_type": state.get("query_type"),
                "subtasks": [t["goal"] for t in subtasks],
                "findings": [
                    {"goal": r["goal"], "answer": r.get("answer", "")} for r in results
                ],
                "elapsed": round(_time.time() - started, 2),
                "model": self.model,
            },
        )

    # ---------- 编排 ----------
    def _build_graph(self):
        from langgraph.graph import END, StateGraph

        g = StateGraph(HybridState)
        g.add_node("assess", self.assess)
        g.add_node("reactive", self.reactive_node)
        g.add_node("plan", self.plan)
        g.add_node("execute", self.execute)
        g.add_node("synthesize", self.synthesize)

        g.set_entry_point("assess")
        g.add_conditional_edges(
            "assess", self.route, {"reactive": "reactive", "deliberative": "plan"}
        )
        g.add_edge("reactive", END)
        g.add_edge("plan", "execute")
        g.add_edge("execute", "synthesize")
        g.add_edge("synthesize", END)
        return g.compile()

    # ---------- 对外 ----------
    @traced(run_type="chain", name="agent.hybrid")
    def run(
        self,
        question: str,
        session_id: str = "default",
        mode: str = "auto",
        on_step: Optional[Callable] = None,
    ) -> Dict[str, Any]:
        if mode not in MODES:
            mode = "auto"
        self._on_step = on_step
        t0 = time.time()
        final: Dict[str, Any] = {}

        for chunk in self.graph.stream(
            {"question": question, "session_id": session_id, "mode": mode, "trace": [], "steps": []}
        ):
            for node, update in chunk.items():
                if update:
                    final.update(update)
                final["last_node"] = node

        return {
            "final_answer": final.get("final_answer", ""),
            "steps": final.get("steps", []),
            "trace": final.get("trace", []),
            "mode": mode,
            "processing_mode": final.get("processing_mode"),
            "query_type": final.get("query_type"),
            "reason": final.get("reason"),
            "subtasks": final.get("subtasks") or [],
            "model": self.model,
            "elapsed": round(time.time() - t0, 2),
            "memory": final.get("memory"),
        }
