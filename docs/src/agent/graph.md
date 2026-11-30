# graph.py 分析报告 · 三层混合智能体编排

> 面向：要调路由判定、改三条提示词、给状态图加节点，或排查「该走深思熟虑却走了快路」「执行轨迹里少了一个节点」「深思熟虑一次要等五六分钟」的开发者。
> 覆盖：`src/finproof/agent/graph.py`（286 行）里的 `HybridState`、`HybridAgent` 与 LangGraph 装配；被调用的 `FinancialAgent` 只讲对外契约（细节见 `docs/src/agent/planner.md`）。
> 最后更新：2026-11-30

## 0. 一句话定位

把「快问快答」的 `FinancialAgent` 与「拆任务 → 逐个取证 → 写报告」的慢流程拼成一张 LangGraph 状态图：入口 `assess` 先用一次轻量 JSON 调用判断该走哪条路，`route` 据此分叉到单节点 `reactive` 或四段链路 `plan → execute → synthesize`，两条路都汇入 `END`，最后由 `run` 把路由结论、逐节点轨迹与工具调用一起返回。

```
question + session_id + mode
              │
              ▼
┌──────────────────────────────┐
│ assess（协调层）              │  auto：1 次 JSON LLM 调用
│ 读 mode，写 processing_mode   │  reactive/deliberative：跳过 LLM（:103–109）
└──────────────┬───────────────┘
               │ route() 只认 processing_mode == "deliberative"（:130）
        ┌──────┴─────────────────────────┐
        │ reactive                       │ deliberative
        ▼                                ▼
  reactive_node                     plan（拆 2–3 个子任务，超出截断 :157）
  FinancialAgent.run()                   │
        │                                ▼
        │                          execute（每子任务一次 ReAct，:178–182）
        │                                │
        │                                ▼
        │                          synthesize（报告 + 1 条记忆，:220）
        │                                │
        └────────────► END ◄─────────────┘
```

## 1. 模块职责

### 1.1 是什么

- **三层编排器**（`HybridAgent`，`:82`）：协调层（`assess` + `route`）、反应式（`reactive_node`）、深思熟虑（`plan` / `execute` / `synthesize`）三层共用一张状态图，节点之间只通过 `HybridState` 交换数据。
- **状态契约**（`HybridState`，`:52–64`）：12 个字段、`total=False`，每个节点只返回自己负责的那几个键。
- **路由判定**（`assess`，`:101–128`）：一次 `response_format={"type": "json_object"}` 调用，输出 `query_type` / `processing_mode` / `reason`，非法 `processing_mode` 一律回落 `reactive`（`:114–115`）。
- **三次 LLM 调用的提示词**（`:23–49`）：`ASSESS_PROMPT` 定路由、`PLAN_PROMPT` 定子任务、`SYNTH_PROMPT` 定报告小节，全部是常量，改口径只需改这三段字符串。
- **轨迹记录器**（`_trace`，`:97–98`）：统一产出 `{"layer", "node", "detail", "seconds"}`，CLI 与 Streamlit 直接逐条渲染。
- **对外唯一入口**（`run`，`:253–286`）：把 LangGraph 的流式块累积成一个扁平 dict 返回。

### 1.2 不是什么

- 不是工具层，也不是新的检索实现：文件里没有 `from agent.tools import ...`，工具全部由 `FinancialAgent` 持有的 `ToolBox` 提供（`self.toolbox` 在 `:93` 从反应式实例抄过来）。
- 不是独立的深思熟虑算法：`execute` 里每个子任务就是一次 `self.reactive.run(...)`（`:178–182`），没有单独的规划-反思-重规划循环，也没有子任务之间的依赖调度。
- 不做并发、不做流式：`execute` 是串行 `for`（`:174`），`synthesize` 是一次非流式的 `chat.completions.create`（`:207–211`）。
- 不自建客户端、模型或记忆：`self.model` / `self.client` / `self.toolbox` 三行全部取自 `self.reactive`（`:91–93`）；`memory` 由调用方注入（`src/finproof/pipeline.py:634–635`）。
- 不校验子任务质量：`plan` 只做 `subtasks[:3]`（`:157`）的长度截断，不检查子任务是否可检索、是否重复。

### 1.3 对外符号一览

| 符号 | 行号 | 职责 |
|---|---|---|
| `MODES` | 21 | 合法模式三元组 `("auto", "reactive", "deliberative")`，`run` 用它做校验 |
| `ASSESS_PROMPT` | 23–32 | 协调层判定口径与 JSON 输出格式 |
| `PLAN_PROMPT` | 34–39 | 把任务拆成 2–3 个可独立取证的子任务 |
| `SYNTH_PROMPT` | 41–49 | 结论先行的四段式报告模板（结论 / 数据支撑 / 口径与风险 / 数据缺口） |
| `HybridState` | 52–64 | 图的状态定义（`TypedDict`，全部字段可选） |
| `_chat_json` | 67–79 | JSON 模式单次调用，失败返回 `{}` |
| `HybridAgent` | 82 | 对外入口类，持有反应式实例、提示词与编译后的图 |
| `HybridAgent.__init__` | 85–94 | 造 `FinancialAgent`、继承模型与客户端、编译图 |
| `HybridAgent._trace` | 97–98 | 生成一条轨迹记录（秒数保留两位） |
| `HybridAgent.assess` | 101–128 | 协调层节点：强制模式直通，auto 走 LLM |
| `HybridAgent.route` | 130–131 | 条件边函数，返回 `"reactive"` 或 `"deliberative"` |
| `HybridAgent.reactive_node` | 134–150 | 反应式节点：一次 ReAct 循环 |
| `HybridAgent.plan` | 153–168 | 出计划、拆子任务（最多 3 个） |
| `HybridAgent.execute` | 170–197 | 串行执行子任务，收集答案与工具轨迹 |
| `HybridAgent.synthesize` | 199–229 | 汇总成研究报告，并写一条记忆 |
| `HybridAgent._build_graph` | 232–250 | 组装并编译 LangGraph 状态图 |
| `HybridAgent.run` | 253–286 | 对外方法：校验 mode、流式执行、累积状态、返回结果 |

## 2. 关键函数与类详解

### 2.1 `HybridState` — `:52–64`

`TypedDict` + `total=False`，字段全部可选，因此任何节点都可以只返回自己改动的那部分；作用是把图的数据契约定成类型，输入是各节点函数的 `state` 参数，输出是各节点返回 dict 的合法键集合。字段归属：

| 字段 | 类型 | 写入节点 | 说明 |
|---|---|---|---|
| `question` | `str` | `run`（`:267`） | 用户原问题，全程只读 |
| `session_id` | `str` | `run`（`:267`） | 透传给 `FinancialAgent.run` 与记忆 |
| `mode` | `str` | `run`（`:267`） | 三档之一，`assess` 读它决定是否跳过 LLM |
| `query_type` | `str` | `assess`（`:119`） | `emergency` / `informational` / `analytical`，直接透传模型输出，不校验枚举 |
| `processing_mode` | `str` | `assess`（`:105`、`:118`） | 只有 `reactive` / `deliberative` 两个合法值 |
| `reason` | `str` | `assess`（`:107`、`:120`） | 一句话理由，展示在 CLI 与 Streamlit 的路由说明里 |
| `plan` | `Dict` | `plan`（`:159`）、`execute`（`:197`） | 计划原文（含 `analysis_goal`）；`execute` 把 `results` 合并进来 |
| `subtasks` | `List` | `plan`（`:160`） | 子任务列表，每项形如 `{"goal": "..."}` |
| `final_answer` | `str` | `reactive_node`（`:145`）、`synthesize`（`:225`） | 两条路各自产出，互不覆盖（同一轮只会走一条） |
| `steps` | `List` | `reactive_node`（`:146`）、`execute`（`:197`） | 工具调用轨迹，每条额外带 `layer` 字段 |
| `trace` | `List` | 五个节点都写 | 逐节点追加，见 §6① |
| `memory` | `Optional[Dict]` | `reactive_node`（`:147`）、`synthesize`（`:226`） | `MemoryManager.stats()`，无记忆时为 `None` |

### 2.2 `_chat_json(client, model, system, user, temperature=0.1)` — `:67–79`

- 作用：给协调层与规划层共用的一次性 JSON 调用，省掉两处重复的请求拼装。
- 输入：已构造好的 `client`（不是 `HybridAgent`，因此可单测）、模型名、system、user，温度默认 `0.1`。
- 输出：解析后的 `dict`；任何异常都返回 `{}`。
- 关键实现：`:74` 传 `response_format={"type": "json_object"}` 强制 JSON；`:76` `json.loads(resp.choices[0].message.content or "{}")` 让空内容也有兜底；`:77–79` 捕获 `Exception`、打印 `[hybrid] JSON 调用失败：...` 后返回 `{}`。函数里没有重试、没有 `max_tokens`，非 JSON 文本会以 `JSONDecodeError` 落进同一个 `except`。

### 2.3 `HybridAgent.__init__(pipeline, model=None, memory=None, max_steps=6)` — `:85–94`

- 作用：装配反应式引擎与状态图，构造完成即可 `run`（无返回值，副作用是建好 `self.graph`）。
- 输入：`pipeline`（检索/生成能力）、`model`（None 时走 `planner.py:48` 的三级回退）、`memory`（可为 None）、`max_steps`（传给 `FinancialAgent`）。
- 关键实现：`:90` 先造 `FinancialAgent(pipeline, model=model, max_steps=max_steps, memory=memory)`；`:91–93` 再把它解析好的 `model` / `client` / `toolbox` 抄成自己的属性——所以模型解析逻辑只有一份；`:94` 立刻 `self._build_graph()` 编译图。`langgraph` 是在 `_build_graph` 内部才 import 的（`:233`），缺依赖时异常发生在构造阶段而不是模块导入阶段。

### 2.4 `assess(state)` — `:101–128`

- 作用：协调层节点，决定本轮走快路还是慢路，并留下第一条轨迹。
- 输入：`state`，实际只读 `mode`（`:102`）与 `question`（`:112`）。
- 输出：`{processing_mode, query_type, reason, trace}`。
- 关键实现：
  - 强制模式直通（`:103–109`）：`mode in ("reactive", "deliberative")` 时直接返回，`query_type` 由模式硬映射（`:106`，`deliberative → analytical`、`reactive → informational`），`reason` 固定为 `用户指定 {mode} 模式`（`:107`），轨迹秒数写死 `0.0`（`:108`），**不发起 LLM 调用**。
  - auto 分支（`:111–128`）：`:112` `_chat_json(self.client, self.model, ASSESS_PROMPT, state["question"])`；`:113` 缺 `processing_mode` 时默认 `reactive`；`:114–115` 值不在两个合法值里也回落 `reactive`；返回的 `trace` 把判定结果与理由拼成一句话（`:121–127`）。
- 注意：`self.client` 在进入 `_chat_json` 之前求值，缺 `DASHSCOPE_API_KEY` 时 `RuntimeError` 会直接抛出（`planner.py:61–63`），不在 `_chat_json` 的 `try` 保护范围内。

### 2.5 `route(state)` — `:130–131`

- 作用：条件边函数，把状态翻译成下一个节点名（输入 `state`，输出 `"reactive"` 或 `"deliberative"`）。
- 实现：`return "deliberative" if state.get("processing_mode") == "deliberative" else "reactive"`。只有**精确等值**才走慢路，`None`、缺字段、拼写错误的模式值全部进快路，与 `assess` 的兜底方向一致。

### 2.6 `reactive_node(state)` — `:134–150`

- 作用：反应式路径的唯一节点，把问题交给 `FinancialAgent.run` 完成一次完整 ReAct。
- 输入：`state["question"]` 与 `session_id`（缺省 `"default"`）。
- 输出：`{final_answer, steps, memory, trace}`。
- 关键实现：`:136` `self.reactive.run(state["question"], session_id=...)` —— 这里**没有**传 `record_memory`，即用默认的 `True`，记忆在这一步写（`planner.py:202–207`）；`:141–143` 给每条 `step` 打上 `layer="反应式"`；`:148–149` 轨迹用 `list(state["trace"]) + [新条目]` 追加。
- 输出形状：`steps` 的每条仍是 `{"step", "tool", "args", "seconds", "result"}` 加 `layer`，前端无需区分两条路。

### 2.7 `plan(state)` — `:153–168`

- 作用：出计划并把问题拆成最多 3 个子任务。
- 输入：`state["question"]`。
- 输出：`{plan, subtasks, trace}`。
- 关键实现：`:155` `_chat_json(..., PLAN_PROMPT, ...)`；`:156` 拿不到 `subtasks` 时退化为 `[{"goal": question}]`，保证后续节点永远有活干；`:157` `subtasks[:3]` 静默丢弃第 4 个以后的子任务；`:161–167` 轨迹 detail 把全部 goal 用「；」拼成一行，便于 CLI 一次打印。
- 局限：`plan` 里模型给出的 `analysis_goal` 被原样存进 `state["plan"]`，但 `synthesize` 从不读它（只读 `results`），所以「一句话研究目标」目前只是记录。

### 2.8 `execute(state)` — `:170–197`

- 作用：逐个执行子任务，收集每个子任务的最终答案与该子任务的工具轨迹。
- 输入：`state["subtasks"]`、`state["question"]`、`session_id`。
- 输出：`{plan, steps, trace}`，其中 `plan` 被更新为「原计划 + `results`」。
- 关键实现：
  - `:173` 先 `trace = list(state.get("trace") or [])`，循环内 `trace.append(...)`（`:196`），最后一次返回——避免每次循环都重建列表。
  - `:174` 串行 `for index, subtask in enumerate(...)`，`:175` 子任务缺 `goal` 时回退主问题。
  - `:178–182` 子任务问题带 `[子任务 i/N]` 前缀，并显式 `record_memory=False`，防止一次提问写多条记忆（见 §6⑤）。
  - `:193` 只保留 `{"goal", "answer"}` 进 `results`；子任务的完整 `steps` 则逐条转存（`:194–195`），`layer` 写成 `深思熟虑·子任务{index}`。
  - `:197` 返回时用 `{**(state.get("plan") or {}), "results": results}`，保留 `analysis_goal` 等原字段。

### 2.9 `synthesize(state)` — `:199–229`

- 作用：把各子任务答案汇总成结论先行的研究报告，并写一条记忆。
- 输入：`state["plan"]["results"]`、`state["question"]`、`session_id`。
- 输出：`{final_answer, memory, trace}`。
- 关键实现：`:202–204` 用 `### 子任务 i：{goal}\n{answer}` 拼证据；`:205` 的 user 消息是「用户问题 + 取证材料」；`:207–211` 的调用**不传** `response_format`、`temperature=0.3`（比协调层的 0.1 更放开）；`:213–215` 汇总异常时把 evidence 原样拼进答案，保证「拿不到综述也不丢取证结果」；`:217–223` 有记忆时 `record_turn` + `stats()`，写失败只打印；`:224–229` 返回最终答案与收尾轨迹。

### 2.10 `_build_graph()` — `:232–250`

- 作用：把 5 个方法装配成 LangGraph 状态图并编译（无输入，输出 `g.compile()` 得到的编译图）。
- 关键实现：`:233` 函数内 `from langgraph.graph import END, StateGraph`（懒加载，缩小 import 面）；`:235` `StateGraph(HybridState)`；`:236–240` 依次 `add_node` 五个节点（`assess` / `reactive` / `plan` / `execute` / `synthesize`），其中 `reactive` 与 `plan` 必须与 `route` 的映射目标同名；`:242` `set_entry_point("assess")`；`:243–245` 条件边挂在 `assess` 上，映射表是 `{"reactive": "reactive", "deliberative": "plan"}`；`:246–249` 四条普通边：`reactive → END`、`plan → execute`、`execute → synthesize`、`synthesize → END`；`:250` `compile()`。
- 结构约束：`route` 的返回值必须在映射表的键里，否则 LangGraph 会在运行时抛「找不到目标节点」；新增节点必须同时补 `add_node` 与至少一条边。

### 2.11 `run(question, session_id="default", mode="auto", on_step=None)` — `:253–286`

- 作用：唯一对外方法，跑完一整张图并摊平成结果 dict。
- 输入：问题、会话 ID、模式、可选 `on_step` 回调（每个子任务执行时触发）。
- 输出：11 个键的 dict（`:274–286`）：`final_answer`、`steps`、`trace`、`mode`、`processing_mode`、`query_type`、`reason`、`subtasks`、`model`、`elapsed`、`memory`。中间变量 `final` 里另有 `last_node`（`:272`），但不对外返回。
- 关键实现：`:260–261` 非法模式静默改成 `auto`（不报错，CLI 的 `click.Choice` 才拦得住手滑）；`:262` 保存 `on_step` 回调；`:263` 起计时；`:266–268` `graph.stream(初始状态)`，初始状态显式带 `"trace": [], "steps": []`，这是各节点能安全 `list(state["trace"])` 的前提；`:269–272` 逐块 `final.update(update)`（见 §6②），空 update 跳过；`:274–286` 按白名单取值返回，`elapsed` 是整轮墙钟时间（含全部 LLM 往返）。

## 3. 数据流

### 3.1 一次 auto 调用的完整时序

1. **入口**（`run`，`:253–268`）：校验 mode → 计时 → 以 `{"question", "session_id", "mode", "trace": [], "steps": []}` 起流。
2. **协调层**（`assess`，`:101–128`）：auto 下发起 1 次 JSON 调用（`:112`），写入 `processing_mode` / `query_type` / `reason`，并在 `trace` 里留下第一条 `{layer: "协调层", node: "assess", ...}`。
3. **分叉**（`route`，`:130–131`）：读 `processing_mode`，走 `reactive` 或 `plan`。
4. **快路**（`reactive_node`，`:134–150`）：`FinancialAgent.run` 跑完一次完整 ReAct，回填 `final_answer` / `steps` / `memory`，`trace` 追加第二条。
5. **慢路·规划**（`plan`，`:153–168`）：1 次 JSON 调用 → `plan`（含 `analysis_goal`）+ `subtasks`（≤3），`trace` 追加一条。
6. **慢路·执行**（`execute`，`:170–197`）：对每个子任务各调一次 `reactive.run`（每次都是一整轮 ReAct），把 `{"goal","answer"}` 收进 `plan["results"]`，子任务的工具轨迹逐条并入 `steps`，`trace` 每子任务追加一条。
7. **慢路·汇总**（`synthesize`，`:199–229`）：拼证据 → 1 次普通 chat 调用 → 写 `final_answer`（失败则拼原始证据）、写 `memory`、`trace` 追加收尾一条。
8. **收尾**（`run`，`:269–286`）：把每个节点的 update 依次 `update` 进 `final`，再按白名单摊平返回。

状态字段的填充时机：

| 阶段 | 新增/更新的字段 | 后续谁读 |
|---|---|---|
| `run` 起流（`:267`） | `question`、`session_id`、`mode`、`trace=[]`、`steps=[]` | 所有节点 |
| `assess`（`:117–128`） | `processing_mode`、`query_type`、`reason`、`trace[0]` | `route`、`run` 的返回值 |
| `reactive_node`（`:144–150`） | `final_answer`、`steps`、`memory`、`trace[1]` | `run` |
| `plan`（`:158–168`） | `plan`、`subtasks`、`trace[1]` | `execute`、`synthesize` |
| `execute`（`:197`） | `plan["results"]`、`steps`、`trace[2..2+N]` | `synthesize`、`run` |
| `synthesize`（`:224–229`） | `final_answer`、`memory`、`trace[2+N]` | `run` |

### 3.2 两条路径对照

| 维度 | reactive（快路） | deliberative（慢路） |
|---|---|---|
| 节点链 | `assess → reactive → END` | `assess → plan → execute → synthesize → END` |
| LLM 调用 | `assess` 1 次 + ReAct 每步 1 次 | `assess` 1 次 + `plan` 1 次 + 每个子任务的 ReAct 多次 + `synthesize` 1 次 |
| 工具调用（实测） | 1 次 | 9 次（3 个子任务） |
| 子任务数 | 无 | 1–3 个（`subtasks[:3]`，`:157`） |
| `steps[*].layer` | `反应式` | `深思熟虑·子任务1/2/3` |
| `final_answer` 来源 | ReAct 收尾文本（`:145`） | `SYNTH_PROMPT` 生成的四段式报告（`:225`） |
| 记忆写入点 | `planner.py:202–207`（`reactive_node` 未传 `record_memory`） | `synthesize` 的 `record_turn`（`:220`），子任务关闭（`:181`） |
| `trace` 条数 | 2（assess + react） | `3 + 子任务数`（assess + plan + N×execute + synthesize） |
| 实测耗时 | 6.95 s | 397.18 s（三个子任务合计约 372 s） |
| 失败兜底 | `planner.py:188–193` 全失败覆盖 | `synthesize` 异常时拼原始证据（`:213–215`） |

## 4. 依赖与配置

- **编排框架**：`langgraph`，只在 `_build_graph` 内 import（`:233`）。当前 venv 实测版本 `1.2.14`；`requirements.txt` 与 `pyproject.toml` 里**没有声明**这个依赖（全文只有 `langchain` 系列），换环境部署时需要自行 `pip install langgraph`，否则 `HybridAgent(...)` 构造即 `ImportError`。
- **内部模块**：只依赖 `agent.planner.FinancialAgent`（`:19`），且该依赖在模块顶层 import——所以 `graph.py` 被 import 时就会连带加载 `planner`（但不加载 `openai`，客户端是懒建的）。
- **标准库**：`json` / `time` / `typing`（`:15–17`），无其它第三方 import。
- **提示词常量**：`ASSESS_PROMPT`（`:23–32`）、`PLAN_PROMPT`（`:34–39`）、`SYNTH_PROMPT`（`:41–49`）。三者都是写死的，改路由口径 / 子任务粒度 / 报告结构只能改源码；`ASSESS_PROMPT` 的输出字段名必须与 `assess` 的 `verdict.get(...)` 键一致。
- **模式枚举**：`MODES`（`:21`）是唯一权威；`src/finproof/cli.py:533` 的 `click.Choice` 与 `app_streamlit.py:109–110` 的 `AGENT_MODES` 是两份副本，新增模式要三处同改。
- **模型来源**：`model or DASHSCOPE_AGENT_MODEL or DASHSCOPE_CHAT_MODEL or "qwen-plus"`（`src/finproof/agent/planner.py:48`）；兼容模式端点是 `https://dashscope.aliyuncs.com/compatible-mode/v1`（`planner.py:15`），`assess` / `plan` / `synthesize` 都复用它。
- **采样温度**：`_chat_json` 默认 `0.1`（`:67`），`synthesize` 单独用 `0.3`（`:210`）。
- **记忆**：`HybridAgent` 自己不造 `MemoryManager`；`Pipeline.ask_agent` 未传时造 `MemoryManager(prefer="auto")`（`src/finproof/pipeline.py:634`）。CLI 在 `finally` 里 `close()`（`src/finproof/cli.py:468–470`）。
- **步数预算**：`max_steps`（`:85`）只影响反应式 ReAct 的单轮步数；深思熟虑下每个子任务各自拥有 `max_steps` 的预算，没有「全局总步数」上限。

## 5. 调用关系

| 调用方 | 位置 | 方式 |
|---|---|---|
| `Pipeline.ask_agent` | `src/finproof/pipeline.py:612–636` | `on_step=None` 形参（`:620`）→ `from agent import HybridAgent`（`:631`）→ `HybridAgent(...)`（`:635`）→ `agent.run(..., on_step=on_step)`（`:636`） |
| CLI `agent` 命令 | `src/finproof/cli.py:527–574` | `agent_cmd(...)` 定义在 `:535`；`:553–556` 调 `ask_agent(..., mode=mode, on_step=show)`；`show(step)` 定义在 `:542–550`（每步打印工具名/参数/耗时 + 结果前 300 字）；`:559–566` 打印 `trace`；`:567–571` 打印模型/路由/工具数/耗时；`:572–574` 打印记忆统计 |
| Streamlit | `app_streamlit.py:43–57`、`:103–110`、`:142–164` | `render_trace` 渲染三层轨迹（`:43–57`）；侧栏四档（Agent 自动 / 反应式 / 深思熟虑 / 固定流水线）映射成 `agent_mode`（`:103–110`）；`:151–154` 调 `ask_agent(..., mode=agent_mode)`，`:155–158` 把每个 trace 写进 `st.status` |
| 包导出 | `src/finproof/agent/__init__.py:8`、`:12` | `from agent.graph import MODES, HybridAgent`，并把两者放进 `__all__` |

图内部与反应式引擎之间的调用点：

| 调用点 | 位置 | 说明 |
|---|---|---|
| `FinancialAgent(...)` | `src/finproof/agent/graph.py:90` | 构造反应式实例，注入同一 `pipeline` / `memory` |
| `self.reactive.run` | `:136` | 快路整轮执行（默认写记忆） |
| `self.reactive.run` | `:178–182` | 慢路逐子任务执行（`record_memory=False`） |
| `self.memory.record_turn` | `:220` | 慢路唯一一次记忆写入 |
| `self.memory.stats` | `:221` | 回填 `memory` 字段供前端展示 |

## 6. 注意事项 / 坑

**6.0b 流式分支里 `state = self.assess(state)` 会丢字段**

`run_stream()` 里的 `state` 是普通 dict，不像 LangGraph 的 `invoke()` 会把节点返回值**合并**进状态。`assess` 只返回 `processing_mode / query_type / reason / trace`，若整体替换就会把 `question`、`session_id` 丢掉，`plan` 节点随后 `state["question"]` 直接 `KeyError: 'question'`。手动模式不走 `assess`，所以当时只有 `mode=auto` 会炸。正确写法是 `state.update(self.assess(state))`（`src/finproof/agent/graph.py:267`）。

**6.0 长任务的「看起来卡住」：子任务工具事件透传 + 前端计时**

深思熟虑模式下 `execute` 节点原先用 `self.reactive.run()` 同步跑子任务（每个 100–130 秒），期间只有「开始/完成」两条 trace，UI 看上去是死的。现在 `execute` 改用 `self.reactive.run_stream(...)` 并**转发它的 `tool` 事件**（`subtask` 字段标记归属），子答案正文仍不转发（避免污染最终报告）；`done` 载荷新增 `findings: [{goal, answer}]`，前端轨迹面板可逐条展开子任务结论。前端 `Trace.tsx` 在 `running` 时以 1 秒粒度自增计时，并显示当前正在跑的工具名。

1. **节点返回的 `trace` 必须追加到 `state["trace"]` 上，不能只返回本节点的新条目**（实现时真实踩到的 bug）。LangGraph 的 updates 模式会用节点返回的键值**替换**同名 state 字段，因此 `reactive_node`（`:148–149`）、`plan`（`:161–167`）、`synthesize`（`:227–228`）都写成 `list(state.get("trace") or []) + [新条目]`，`execute` 则先在 `:173` 取本地副本、循环内 `append`（`:196`）、最后整体返回（`:197`）。若写成 `"trace": [新条目]`，后续节点的轨迹会把协调层的判定记录整段覆盖，前端只剩最后一条。自检方法：跑一次 deliberative，`len(result["trace"])` 应为 `3 + 子任务数`（实测 3 个子任务时为 6 条）。
2. **`graph.stream` 默认是 updates 模式，必须 `final.update(update)` 才能累积**（`:266–272`）。每一块形如 `{节点名: 该节点的返回}`，`update` 只含本节点改过的键；`:270` 的 `if update:` 过滤空返回，`:271` 才真正 `final.update(update)`，避免 `None` 把已有字段冲掉。若改成 `final = update` 或只保留最后一块，`final_answer` / `subtasks` / `memory` 都会缺字段，且不会报错。
3. **深思熟虑的每个子任务都是一次完整 ReAct 循环，单子任务可能 100 秒以上**（`:178–182`）。实测三个子任务分别 `134.22 s` / `121.8 s` / `116.18 s`，合计约 `372 s`；整轮（含 `plan` 4.78 s 与 `synthesize` 18.16 s）`397.18 s`、9 次工具调用。慢的主因是子任务里的 `answer_question` 会走完整 RAG（含 LLM 重排），单次 80–95 秒。Streamlit 用 `st.status` 逐条刷 trace（`app_streamlit.py:148–164`）所以有过程反馈，CLI 只在全部结束后打印，等待期完全静默；对外暴露时要配超时或进度提示。
4. **`_chat_json` 失败时返回 `{}`，链路静默退回反应式，这是有意设计**（`:77–79`）。`assess` 拿不到 `processing_mode` 就默认 `reactive`（`:113`），`plan` 拿不到 `subtasks` 就退化成单子任务（`:156`），问答不会因为协调层挂掉而中断；代价是「本该走慢路的问题被静默快答」，且返回值里没有任何降级标记。要发现降级只能看 stderr 的 `[hybrid] JSON 调用失败：...`（`:78`）或 trace 里缺失的 `plan` / `execute` 节点。
5. **子任务调用 `reactive.run(..., record_memory=False)`，记忆只在主问题记一条**（`:181`）。若不传该参数，每个子任务都会在 `src/finproof/agent/planner.py:202–207` 各写一条 `record_turn`，一次提问产生 3 条记忆、下一轮 `build_context` 被自己的中间结论污染。反应式路径相反：`reactive_node`（`:136`）故意不传，让 planner 用默认 `True` 写入；所以两条路都恰好只写一条，写入口分别落在 `planner.py:203` 与 `graph.py:220`。
6. **强制模式（reactive / deliberative）会跳过协调层 LLM 调用**（`:103–109`）。此时 `processing_mode` 直接等于 `mode`，`query_type` 由模式硬映射（`:106`：deliberative → `analytical`，reactive → `informational`），`reason` 固定为「用户指定 X 模式」，trace 的 `seconds` 恒为 `0.0`（`:108`）。这省掉一次往返（也省掉一次路由失败的可能），但 trace 里那条「判定」不再是模型的真实判断；做效果归因时不要把强制模式的 trace 当作路由依据，也不要用它评估协调层准确率。

## 7. 最小使用示例

### 7.1 auto 跑一个简单问题

```python
from pathlib import Path

from finproof.pipeline import Pipeline, configs

pipeline = Pipeline(Path("data/stock_data"), run_config=configs["max"])
result = pipeline.ask_agent(
    "知识库里有哪些公司？各有几份报告？",
    session_id="demo",
    mode="auto",
)

print(result["processing_mode"], result["query_type"], "|", result["reason"])
for item in result["trace"]:
    print(f"[{item['layer']}] {item['node']}：{item['detail']} · {item['seconds']}s")
print(result["final_answer"])
print(result["model"], result["elapsed"], len(result["steps"]))
```

实测（2026-11-30，`qwen-plus`）：协调层判定 `reactive`，`elapsed=6.95`，`steps` 只有 1 条工具调用；`trace` 共 2 条（`assess` 一条判定、`react` 一条「1 次工具调用」），没有 `plan` / `execute` / `synthesize`。

### 7.2 强制深思熟虑一个复杂问题

```python
result = pipeline.ask_agent(
    "分析中芯国际2023年到2024年盈利能力变化的原因，并结合产能利用率与产品结构给出解释",
    session_id="delib-demo",
    mode="deliberative",
)

print(result["processing_mode"], result["query_type"])      # deliberative analytical
print(len(result["subtasks"]), result["elapsed"], len(result["steps"]))
for item in result["trace"]:
    print(item["node"], item["seconds"])
print(result["final_answer"])
```

实测（`--mode deliberative`，`qwen-plus`）：`reason` 为「需整合利润表数据、产能利用率指标，并跨报告进行归因分析」，`plan` 拆出 3 个子任务——① 2024/2023 利润表的归母净利润、毛利率、营业利润率；② 两个年度的整体产能利用率；③ 年报「管理层讨论与分析」里的毛利率变动归因。`execute` 三段分别 `134.22 s` / `121.8 s` / `116.18 s`，`synthesize` 18.16 s，整轮 `elapsed=397.18`、`steps` 9 条。`trace` 6 条：

```
[协调层] assess      强制 deliberative · 0.0s
[深思熟虑] plan       3 个子任务：… · 4.78s
[深思熟虑] execute#1 … · 134.22s
[深思熟虑] execute#2 … · 121.8s
[深思熟虑] execute#3 … · 116.18s
[深思熟虑] synthesize 汇总为研究报告 · 18.16s
```

最终报告严格按 `SYNTH_PROMPT` 的四节展开（`:43–47`）：**结论**（方向 + 量级，实测「盈利能力显著承压：归母净利润同比 −23.3%、毛利率 −3.3pct、营业利润率 −4.4pct」）、**数据支撑**（逐条「数值 + 报告名 + 页码」，可回指 PDF 页）、**口径与风险**（期间 / 币种 / IFRS 与 A 股口径 / 样本局限）、**数据缺口**（折旧金额、ASP 同比等知识库没覆盖的点显式写明，不编数）。

CLI 等价入口：

```bash
python main.py agent "分析中芯国际2023年到2024年盈利能力变化的原因，并结合产能利用率与产品结构给出解释" \
  --session delib-demo --mode deliberative --max-steps 6 --memory-backend sqlite
```

## 8. 变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-30 | 首次实现：新增 `src/finproof/agent/graph.py`，把 `FinancialAgent` 包成「协调层 + 反应式 + 深思熟虑」三层架构；用 LangGraph 的 `StateGraph` 编排 5 个节点（`assess` / `reactive` / `plan` / `execute` / `synthesize`）；`run` 提供 `mode` 三档（`auto` / `reactive` / `deliberative`），强制两档跳过协调层 LLM 调用；`trace` 与 `steps` 分轨返回，分别承载节点轨迹与工具轨迹 |
| 2026-11-30 | 配套改动：`Pipeline.ask_agent` 增加 `mode` 参数并改调 `HybridAgent`（`src/finproof/pipeline.py:612–636`）；CLI `agent` 增加 `--mode`（`src/finproof/cli.py:533`）；Streamlit 侧栏四档（`app_streamlit.py:103–110`）；`FinancialAgent.run` 增加 `record_memory`，供子任务关闭记忆写入（`src/finproof/agent/planner.py:99–106`、`:203`） |
