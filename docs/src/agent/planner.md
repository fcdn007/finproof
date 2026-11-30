# planner.py 分析报告

> 面向：要调 Agent 的步数 / 模型 / 温度、改系统提示词，或排查「模型不查库直接答」「工具明明报错却给了答案」「多轮追问答非所问」的开发者。
> 覆盖：`src/agent/planner.py`（199 行）
> 最后更新：2026-11-30

## 0. 一句话定位

用 DashScope 的 OpenAI 兼容端点 + `function calling`，把问题交给 `qwen-plus` 自己决定「查什么、查几次、怎么答」，最多 6 步；每步执行工具并把结果作为 `role="tool"` 消息回填，工具报错追加一条 system 级纠偏提醒，最后连同决策轨迹与记忆统计一起返回。

```
question + session_id
   │
   ├─ _system_messages(): SYSTEM_PROMPT（规则 0–7）+ 记忆块（标注「过去说过的话，不是知识库事实」）
   ▼
for step in 1..max_steps:
   chat.completions.create(model, messages, tools=6, tool_choice="auto")
     ├─ 无 tool_calls → final_text = content；break
     └─ 有 tool_calls → assistant 消息（含 tool_calls）落 messages
           for call: tool_map[name](**json.loads(args))
                       └─ 结果含 "error" → 追加 system「修正参数重试一次…不得用记忆作答」
   ▼
全部工具调用都失败 → final_text 覆盖为「知识库检索失败，无法作答…」
   ▼
record_memory=True 时 record_turn(...) → {final_answer, steps, model, elapsed, memory}
```

## 1. 模块职责

**是什么**

- **规划循环执行器**（`:109–177`）：一次 `create` = 一次决策；有 `tool_calls` 就继续，没有就收尾。没有额外的规划阶段，规划就是模型本身。
- **工具契约的持有者**：`tools` 来自 `ToolBox.specs()`（`:98–99`），`tool_map` 负责名字到函数的派发（`:100`），系统提示词写定工具的使用顺序（`:18–30`）。
- **失败守卫**：结果含 `"error"` 时追加重试提醒（`:166–175`）；整轮全部调用失败时覆盖答案（`:180–184`），避免把「检索失败」伪装成「没有数据」。
- **记忆边界**：开头把记忆块注入 system（`:67–88`），结尾把这一轮写回记忆（`:193–198`）。

**不是什么**

- 不是 Agent 框架：没有工具注册中心、没有 planner/executor 分层、没有反思或重规划、没有并行工具调用、没有流式（不传 `stream=True`）。
- 不实现工具，也不校验业务答案：检索在 `src/agent/tools.py`，页码校验在 `src/qa/processor.py`。
- 不重试 API 调用：`chat.completions.create`（`:110–116`）的任何异常（超时 / 限流 / 鉴权）直接抛给调用方；CLI 只在 `finally` 里关记忆（`src/cli.py:426–427`），Streamlit 兜底成 `answer = {"final_answer": "-"}`（`app_streamlit.py:170–172`）。
- 不是无状态：`_client` 缓存在实例上（`:53`），`steps` 随返回值带走（可能很大，见 §6.14）。

**对外符号**

| 符号 | 行号 | 职责 |
|---|---|---|
| `COMPATIBLE_BASE_URL` | 15 | DashScope 兼容模式端点 |
| `DEFAULT_AGENT_MODEL` | 16 | `DASHSCOPE_CHAT_MODEL` 或 `qwen-plus` |
| `SYSTEM_PROMPT` | 18–30 | 编号 0–7 的 8 条工作规则，决定工具调用策略与口径 |
| `FinancialAgent` | 33 | Agent 主体 |
| `FinancialAgent.__init__` | 36–53 | 模型三级回退、步数夹取、ToolBox/记忆装配 |
| `FinancialAgent.client` | 56–65 | 懒建 `OpenAI` 客户端（`timeout=180`） |
| `FinancialAgent._system_messages` | 67–88 | `SYSTEM_PROMPT` + 带免责声明的记忆块 |
| `FinancialAgent.run` | 91–199 | 规划循环、工具执行、纠偏、记忆写回、返回结果 |

## 2. 关键类与函数详解

### 2.1 常量 — `:15–16`

- `COMPATIBLE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"`（`:15`）：只有兼容模式端点支持 OpenAI SDK 的 `tools` 参数；换成原生 DashScope SDK 的 URL 会 404。
- `DEFAULT_AGENT_MODEL = os.getenv("DASHSCOPE_CHAT_MODEL") or "qwen-plus"`（`:16`）。真实生效链在 `:48`：`model or DASHSCOPE_AGENT_MODEL or DEFAULT_AGENT_MODEL`，即 **参数 > `DASHSCOPE_AGENT_MODEL` > `DASHSCOPE_CHAT_MODEL` > `qwen-plus`**。

### 2.2 `SYSTEM_PROMPT` — `:18–30`

一段总述（`:20`）+ 编号 0–7 的 8 条规则（`:21–30`；从 0 起编号，容易被误记为「7 条」）：

| 规则 | 行 | 内容 | 为什么需要 |
|---|---|---|---|
| 0 | 21 | 取证优先：涉及数字先调工具，**记忆块不能当事实** | 记忆注入后模型最容易犯的错 |
| 1 | 22 | 按问题类型选工具：库里有什么 → `list_knowledge_base`；财务数字/口径/原文 → `search_reports`（必要时 `answer_question`）；多公司对比 → `compare_companies`；问过什么 → `recall_memory` | 6 个工具各有适用面，乱选会浪费步数 |
| 2 | 23 | 不臆造：工具没给的一律「知识库中没有相关信息」 | 与规则 6 配合挡住训练记忆 |
| 3 | 24 | 同一 `query` 最多查一次，别换写法反复调 | 6 步预算很容易被原地打转吃光 |
| 4 | 25–26 | 结论 + 依据（报告/页码）+ 口径；**「2024 年毛利率」≠「4Q24 毛利率」**，22.6% 若出自单季就必须注明；找不到全年口径先补一次针对性检索 | 库里同时有季度与年度口径，实测答错过 |
| 5 | 27–28 | 工具回 `error` 时修正参数重试一次，仍失败答「知识库检索失败：<原因>」；`search` 片段不足（只有单季/无全年）就改用 `answer_question` | 毛利率问题就是靠这条走到 18.6% |
| 6 | 29 | **严禁**用训练记忆代替知识库；点明本库含 9 份中芯国际报告（含 2024 年报、2025 一季报点评），禁止说「某年数据尚未发布」「最新只到 2023 年」 | 训练截止造成的事实性幻觉 |
| 7 | 30 | 最多 6 步，够了就总结 | 与 `max_steps=6` 对齐（但提示词是写死的，见 §6.10） |

注意规则 0 与规则 6 是两道不同防线：规则 0 管「注入的记忆」，规则 6 管「模型自己的参数记忆」。

### 2.3 `__init__(pipeline, model=None, max_steps=6, temperature=0.2, memory=None, toolbox=None)` — `:36–53`

- `:45` 函数内 `from agent.tools import ToolBox`，避免 `agent/__init__.py` 的循环导入。
- `model` 三级回退（`:48`）；`max_steps` 只做下限保护 `max(1, int(max_steps))`（`:49`，没有上限）；`temperature` 原样保存（`:50`），默认 0.2 让工具选择稳定。
- `toolbox` 可注入（`:51`）：测试时传替身即可完全不碰检索；不传则用 `pipeline` + `memory` 现造一个。
- `memory` 回退到 `toolbox.memory`（`:52`），所以 `FinancialAgent(pipeline, memory=m)` 和 `ToolBox(pipeline, memory=m)` 两种写法等价。

### 2.4 `client` 属性 — `:56–65`

- 懒 `from openai import OpenAI`（`:59`）；未装 SDK 时 `ImportError`，未配 key 时 `RuntimeError`（`:61–63`，提示写到项目根目录 `.env`）。
- `OpenAI(base_url=COMPATIBLE_BASE_URL, api_key=api_key, timeout=180)`（`:64`）。180 秒是给 `answer_question` 这类长工具留的余量——实测单步 74.86 秒，约 2.4 倍余量；再放宽会让「卡住」更难暴露。
- 客户端缓存在 `self._client`，同一 `FinancialAgent` 的多次 `run` 复用一个连接池。

### 2.5 `_system_messages(session_id, question) -> List[Dict]` — `:67–88`

- 顺序：`[SYSTEM_PROMPT]`，有记忆时追加第二个 system 块（`:68`、`:77–87`）。
- `memory is None` 直接返回（`:69–70`）；`build_context` 抛异常只打印并退回「无记忆」模式（`:71–75`），不阻断问答。
- `ctx["block"]` 非空时加**显式免责声明**（`:80–85`）：「以下是同一会话的历史对话，仅用于理解指代关系与上下文连续性。它是『过去说过的话』，不是知识库事实：其中的数字可能有误，任何数值结论都必须重新调用工具检索原文后再给出。」这条是踩坑后加的（见 §6.2）。
- `block` 的来源是 `MemoryManager.build_context`：`【对话记忆】` + `【长期记忆（历史对话中检索到的事实）】` 两段（`src/memory/manager.py:131–137`），并在 `stats` 里回报 `injected_tokens` / `naive_tokens`（`src/memory/manager.py:144–156`）。

### 2.6 `run(question, session_id="default", on_step=None, record_memory=True)` — `:91–199`

签名里已没有 `kind`（旧参数从未生效，已删，见 §6.7）；答案形态由模型选择的 `answer_question(kind=...)` 决定。`record_memory` 默认 `True`，控制收尾是否把本轮写进记忆；混合智能体执行子任务时显式传 `False`（见 §6.15）。

1. **准备**（`:98–103`）：`specs = self.toolbox.specs()` → `tools`（schema 列表）→ `tool_map`；`messages = self._system_messages(...) + [{"role": "user", "content": question}]`。
2. **决策**（`:109–116`）：`for step in range(1, self.max_steps + 1)`；`self.client.chat.completions.create(model=self.model, messages=messages, tools=tools, tool_choice="auto", temperature=self.temperature)`。`tool_choice="auto"` 是默认值，显式写上是为了表明「不强制调工具」。
3. **收尾判定**（`:117–122`）：`msg = resp.choices[0].message`；`calls = getattr(msg, "tool_calls", None)`；无 `tool_calls` → `final_text = (msg.content or "").strip()`，`break`。
4. **落 assistant 消息**（`:124–137`）：带 `tool_calls` 的 assistant 消息必须先入 `messages`，否则后面的 `role="tool"` 没有归属，OpenAI 协议会 400。每个 call 记 `{id, type: "function", function: {name, arguments}}`，`arguments` 原样保留（字符串）。
5. **执行工具**（`:139–165`）：逐个 call 串行执行：
   - `raw_args = call.function.arguments`（`:141`）；`json.loads` 失败时退化为 `{}`（`:142–145`），随后大概率以缺参调用 → `TypeError` → error JSON。
   - `elapsed = 0.0` 先置零（`:148`），再 `fn = tool_map.get(name)`；未知工具直接回 `{"error": "未知工具：..."}`（`:149–150`），`seconds` 记 0，不会再出现未绑定变量（见 §6.5）。
   - `try: result = fn(**args)`（`:153–154`）；`TypeError` 单独提示「参数错误」（`:155–156`），其它异常回 `{"error": "ExcType: ..."}`（`:157–158`）。注意工具层 `wrap` 已经把异常吞成 JSON，这里再包一层是因为 `tool_map` 里的函数也可能被替换成未包装版本。
   - `step_info` 保存**完整** `result`、`seconds`（`:161`），并回调 `on_step(step_info)`（`:163–164`）——Streamlit 的实时进度依赖它。
   - `messages.append({"role": "tool", "tool_call_id": call.id, "content": result})`（`:165`）。
6. **纠偏**（`:166–175`）：`'"error"' in result`（子串判断）→ 追加一条 system：「上一步工具调用失败。请修正参数重试一次；若再次失败，直接回答「知识库检索失败：<原因>」，不得使用模型自身记忆作答。」这条消息插在 tool 之后、下一次 `create` 之前，是「模型读到的最后一段话」，权重很高。
7. **步数耗尽**（`:176–177`）：`for...else` 在没有 `break` 时触发，`final_text = final_text or "（达到最大步数仍未得出结论，请缩小问题范围后重试）"`（已有内容则不覆盖）。
8. **全失败覆盖**（`:180–184`）：`succeeded = [s for s in steps if '"error"' not in (s.get("result") or "")]`；`steps` 非空且一个都没成功时，`first_err` 取首条失败结果的前 300 字符（`:181–183`），覆盖 `final_text = f"知识库检索失败，无法作答（全部 {len(steps)} 次工具调用均报错）。\n\n原因：{first_err}"`（`:184`）。这挡住的是「工具全挂但模型仍编一个答案」。
9. **组装返回**（`:186–192`）：`{"final_answer": final_text, "steps": steps, "model": self.model, "elapsed": round(time.time() - started, 2), "memory": None}`。
10. **写回记忆**（`:193–198`）：`self.memory` 存在且 `record_memory=True` 时才 `record_turn(session_id, question, final_text)` + `stats()`（`:195–196`）；写失败只打印，不影响答案。

## 3. 数据流（真实一轮）

开发期实测（2026-11-30，`python main.py agent ...`，`qwen-plus`）：

| 问题 | 工具调用 | 关键耗时 | 结果 |
|---|---|---|---|
| 知识库里有哪些公司？各有几份报告？ | `list_knowledge_base` ×1 | 整轮 2.9 s | 中芯国际 1 家公司 / 9 份报告 / 377 个分块 |
| 中芯国际2024年营业收入是多少？ | `search_reports` ×1 | — | 577.96 亿元，引用华泰 p9 / 中原 p2 |
| 中芯国际2024年毛利率是多少？ | `search_reports` + `answer_question` | search 0.31 s，answer_question 74.86 s | 18.6%（全年口径） |

第三行的 `messages` 增长（关键点：每次工具调用后至少 +2 条）：

```
1 system    SYSTEM_PROMPT（规则 0–7）
2 system    记忆块（若开启长期记忆；含「不是知识库事实」免责声明）
3 user      中芯国际2024年毛利率是多少？
4 assistant tool_calls=[search_reports("2024年毛利率", company="中芯国际")]
5 tool      {"company": ..., "hits": [...]}   ← 可能只有单季口径片段
6 assistant tool_calls=[answer_question("中芯国际2024年毛利率是多少？", kind="string")]
7 tool      {"final_answer": "...18.6%...", "references": [...]}
8 assistant "2024 年全年毛利率为 18.6%…（东方证券 p…）"  ← 无 tool_calls，收尾
```

耗时构成：`elapsed` 从 `:106` 起算，包含所有 `create` 往返与工具执行，所以毛利率那一轮约 75 秒，主要花在 `answer_question`（74.86 秒）而不是模型决策。

## 4. 依赖与配置（内部模块 / 第三方 / 环境变量 / 路径）

- **第三方**：`openai`（`:59` 懒加载，仅用 `OpenAI` 客户端）。其余只有 `json` / `os` / `time` / `typing`（`:10–13`）。
- **内部**：`agent.tools.ToolBox`（`:45`，懒加载）；`Pipeline.answer_single_question` / `check_databases` 经工具间接调用；`MemoryManager` 由 `Pipeline.ask_agent` 传入（`src/pipeline.py:612–635`）。
- **环境变量**：`DASHSCOPE_API_KEY`（必需，`:61–63`）、`DASHSCOPE_AGENT_MODEL`（可选，`:48`）、`DASHSCOPE_CHAT_MODEL`（可选，`:16`）；`ES_URL` / `RAGCY_MEMORY_INDEX` 随记忆后端生效（`src/memory/long_term.py:29–30`）。
- **端点**：写死为 DashScope 兼容模式（`:15`），无法用配置切换到 OpenAI/其它厂商；要换厂商得改常量或加参数。
- **参数面**：`model`、`max_steps`、`temperature`、`session_id`、`on_step`、`record_memory`。`session_id` 同时用于记忆读写（`:102`、`:195`），CLI 默认 `agent-cli`（`src/cli.py:398`）。

## 5. 调用关系

| 调用方 | 位置 | 方式 |
|---|---|---|
| `Pipeline.ask_agent` | `src/pipeline.py:612–636` | 构造 `HybridAgent`（`:630–634`）后调 `agent.run(question, session_id=..., mode=mode, on_step=on_step)`（`:636`，`on_step` 形参在 `:620`）；反应式路径由 `HybridAgent.reactive_node` 调 `FinancialAgent.run`（`src/agent/graph.py:137–141`），深思熟虑子任务调 `run(..., record_memory=False)`（`graph.py:174–179`） |
| CLI `agent` 命令 | `src/cli.py:455–502` | `MemoryManager(prefer=...)` + `Pipeline(_data_root(), run_config=configs['max'])` → `ask_agent(..., mode=mode, on_step=show)`（`481–484`）；`show()` 定义在 `:470–478`，**已接通 on_step**：反应式每次工具调用实时打印（`graph.py:139`），深思熟虑每个子任务完成也回调（`graph.py:183–193`）；结束再在 `:488–494` 逐条打印 `trace` |
| Streamlit | `app_streamlit.py:151–158` | `ask_agent(..., mode=agent_mode)`（`:151–154`），每个 `trace` 写进 `st.status`（`:155–158`） |
| 包导出 | `src/agent/__init__.py:3` | `from agent import FinancialAgent, SYSTEM_PROMPT` |

`run` 内部的调用点：`_system_messages`（`:102`）、`client`（`:110`）、`tool_map[...]`（`:147`）、`on_step`（`:163–164`）、`memory.record_turn`（`:195`）、`memory.stats`（`:196`）。

## 6. 注意事项 / 坑

**已修（保留教训，改代码时别回退）**

1. **工具报错后模型用训练记忆编造**（实测回答「2024 年报尚未发布」）：现在三层——`SYSTEM_PROMPT` 规则 6（`:29`）、error 后的 system 提醒（`:166–175`）、全失败覆盖（`:180–184`）。删掉任何一层，幻觉都会回来。
2. **长期记忆把错误答案带回下一轮**：`_system_messages` 的免责声明（`:80–85`）+ 清理测试会话（`memory.reset_session` / `delete_session`）双管齐下。但失败轮仍会被写入（见 §6.9），所以清理是运维动作，不是代码保证。
3. **`HybridRetriever` 构造参数错误**：第一版给 `reranking_model` / `api_provider` 传参直接 `AttributeError`；现已在 `src/agent/tools.py:58–67` 对齐真实签名。
4. **LLM 重排单次 77 秒**：`tools.py:65` 关掉 `llm_reranking` 后单次检索 0.3 秒级；这是 Agent 能多步迭代的前提。`search_reports` 的 description 也已同步改成「不重排，快」（`tools.py:178–181`）。
5. **未知工具导致 `elapsed` 未绑定（已修）**：旧 `if fn is None` 分支不赋值 `elapsed`，后面的 `step_info` 直接引用——首次即命中未知工具名会 `UnboundLocalError`，若之前有成功调用则沿用上一条耗时。现在 `elapsed = 0.0` 在分支前初始化（`:148`），未知工具只回 error JSON、`seconds` 记 0（`:149–150`）。
6. **`_tool_map` 死代码已删**：旧版有一行 `{s.name: s.func for s in self.toolbox.specs()}` 的辅助方法，而 `run` 自己重算一遍（现 `:98–100`），改错地方不会生效。该方法是纯冗余，已整体删除。
7. **`run()` 的 `kind` 参数已删**：旧签名带 `kind="string"` 却从未读取，容易让人以为外部能控制答案形态；现在签名是 `run(question, session_id="default", on_step=None, record_memory=True)`（`:91–97`），答案形态由模型选 `answer_question(kind=...)` 决定。

**仍存在**

8. **`'"error"' in result` 是子串判断**（`:166`、`:179`）：检索正文里若恰好出现带引号的 `error` 会被误判为失败并触发纠偏；反之工具返回非 JSON 的裸错误文本不会被识别为失败。更稳的做法是让工具统一返回 `{"ok": bool, ...}` 再看字段。
9. **失败轮仍写记忆**（`:193–196`：记忆开启且 `record_memory=True` 时无条件 `record_turn`）：下一轮 `build_context` 会把「知识库检索失败…」带进 system。免责声明缓解了「当事实」，但没有阻止「当上下文」。
10. **提示词写死「最多 6 步」**（`:30`）而 `max_steps` 可配（`:40`、`:49`）：传 `--max-steps 10` 时提示词与循环不一致，模型会在第 6 步后自己收尾。
11. **空回答直接返回空串**：`msg.content` 为空且无 `tool_calls` 时 `final_text = ""` 并 `break`（`:120–122`），不会走 `for...else` 的兜底文案，最终 `final_answer` 是空字符串。
12. **无 API 重试 / 退避**：`:110–116` 的超时、429、401 直接抛出 `run`；调用方要自己兜底（Streamlit `app_streamlit.py:170–172` 就是兜成 `{"final_answer": "-"}`）。
13. **工具串行执行**（`:139`）：同一 assistant 消息里的多个 `tool_calls` 逐个跑，多个失败会连续插入多条相同的 system 提醒，进一步挤占上下文。
14. **`steps` 体积大**：`steps[*].result` 是完整工具输出（≤6000 字符/条，`tools.py:39`），6 步最多约 36k 字符随返回值进前端；CLI 只打印前 300（`src/cli.py:417`），Streamlit 的 `status` 也是短摘要。
15. **`record_memory=False` 供混合智能体的子任务复用，避免一次提问写多条记忆**：判断点在 `:193`（`if self.memory is not None and record_memory`）。`graph.py` 的 `execute` 对每个子任务调 `self.reactive.run(..., record_memory=False)`（`src/agent/graph.py:173–177`），记忆只在 `synthesize` 汇总后写一条（`:205`）；若子任务也写，一次慢路提问会留下 1 + N 条记录，下一轮 `build_context` 会把中间结论当成「过去说过的话」注入。直接调 `FinancialAgent` 时保持默认 `True` 即可。

## 7. 最小使用示例

```python
from pathlib import Path

from agent import FinancialAgent
from memory import MemoryManager
from pipeline import Pipeline, configs

pipeline = Pipeline(Path("data/stock_data"), run_config=configs["max"])
memory = MemoryManager(prefer="sqlite")          # 无 ES 时用 SQLite FTS5
agent = FinancialAgent(
    pipeline,
    model="qwen-plus",
    max_steps=6,
    temperature=0.2,
    memory=memory,
)

def on_step(step):
    print(f"[{step['step']}] {step['tool']} {step['args']} · {step['seconds']}s")

result = agent.run("中芯国际2024年毛利率是多少？", session_id="demo", on_step=on_step)
print(result["final_answer"])
print(result["model"], result["elapsed"], len(result["steps"]))
print(result["memory"])                          # MemoryManager.stats()；无记忆时为 None
memory.close()
```

CLI 等价入口：

```bash
python main.py agent "中芯国际2024年毛利率是多少？" --session demo --max-steps 6 --memory-backend sqlite
python main.py agent "知识库里有哪些公司？各有几份报告？" --session demo
```

> 复现提示：默认 `temperature=0.2` 只降低随机性，不保证每次走同一条工具链；要复现「先 search 再 answer_question」，除固定问题外还要保证知识库产物与模型版本一致。
