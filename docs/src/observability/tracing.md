# tracing.py 分析报告

> 面向：要让每次问答/Agent 调用都出现在 LangSmith 的开发者与运维
> 覆盖：`src/observability/tracing.py`（151 行）及其在被追踪模块里的接入点、`.env` 配置与投递规则
> 最后更新：2026-11-30

## 0. 一句话定位

给主链路套一层**可关的** `langsmith.trace`：开启后一次问答变成一棵 run 树
（`pipeline → qa/agent → 工具 → LLM`），关闭时所有装饰器退化为直接调用，只多一次环境变量判断。

```
用户提问
  └─ pipeline.answer_single_question / ask_agent      (chain)
       ├─ qa.answer_one                              (chain)
       │    ├─ retriever.hybrid                      (retriever)
       │    ├─ rerank.documents                      (chain)
       │    └─ llm.api / llm.chat / llm.rerank       (llm，带 token 用量)
       └─ agent.hybrid                               (chain)
            ├─ graph.assess / route / plan / execute / synthesize (chain)
            ├─ agent.react                           (chain)
            └─ tool.search_reports …                 (tool)
```

## 1. 模块职责

**是什么**：一层极薄的适配——环境判断、`traced()` 装饰器、`init_tracing()`、投递目标解析、token 用量上报。

**不是什么**：不采集指标、不做采样、不缓存、不上传（上传由 langsmith SDK 的后台线程批量完成）。
也不替用户判断「该投到项目还是投到 agent 环境」——那是 `.env` 的职责，本模块只做互斥保护。

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_PROJECT` | 19 | 未配置项目名时的默认值 `ragcy-prod` |
| `DEFAULT_ENDPOINT` | 20 | 未配置端点时的默认值 `https://api.smith.langchain.com` |
| `agent_metadata()` | 23 | 读 `LANGSMITH_AGENT_ID` / `LANGSMITH_AGENT_ENVIRONMENT` → `{agent_id, environment}` |
| `agent_address()` | 35 | 两者齐备时返回 `AgentAddress`（`{'kind':'AGENT','id':'demo','environment':'LOCAL'}`），否则 `None` |
| `agent_tags()` | 54 | 对应的 `agent:demo` / `env:local` 标签 |
| `tracing_enabled()` | 64 | 有 key **且** `LANGCHAIN_TRACING_V2=true` |
| `init_tracing()` | 71 | 读 `.env`、补默认端点、按投递模式决定是否设置项目名 |
| `traced()` | 95 | 装饰器工厂；用 `trace()` 上下文管理器包住原函数 |
| `trace_llm_usage()` | 132 | 把 token 用量写进当前 run 的 `metadata.usage_metadata` |

## 2. 关键函数详解

### 2.1 投递目标：项目 还是 agent 环境（互斥）

新版 SDK 支持两种投递方式，**只能二选一**，同时设置会被 SDK/服务端拒绝：

| 方式 | 环境变量 | 结果 |
|---|---|---|
| 投到项目 | `LANGSMITH_PROJECT=ragcy-prod` | run 归入项目的 Tracing 页面 |
| 投到 agent 环境 | `LANGSMITH_AGENT_ID=demo` + `LANGSMITH_AGENT_ENVIRONMENT=local` | run 归入 `lrn:agents/demo/environments/local` |

- SDK 报错的原文形如：`A run is addressed by project ('default') or by address (...), not both.`
  早期现象更隐蔽：`LangSmith is not tracing this call: A project (...) and an address (...) are both set`。
- `init_tracing()` 在检测到 `agent_address()` 非空时**主动 `os.environ.pop("LANGSMITH_PROJECT")`**，
  避免「项目名残留 → 整条链路静默不上报」。
- `agent_address()` 对 SDK 版本做了兼容：`langsmith>=0.16` 必须传 `AgentAddress` 对象
  （`from langsmith import agent_address as _mk`），老版本回退成裸字符串 `lrn:agents/{id}/environments/{env}`。

### 2.2 `init_tracing(project=None, force=False)`

1. `llm.client.ensure_env()` 加载 `.env`（`dotenv` 只在调用时生效，导入期读不到）；
2. `force=True`（CLI 的 `--trace`）直接写 `LANGCHAIN_TRACING_V2=true`；
3. `LANGSMITH_ENDPOINT` 用 `setdefault` 补默认值；
4. 有 agent 地址就清掉项目名，否则 `setdefault` 项目名（`LANGSMITH_PROJECT` / `LANGCHAIN_PROJECT`）。

### 2.3 `traced(name=None, run_type="chain", metadata=None)`

为什么用 `trace()` 上下文管理器、而不是 `traceable` 装饰器：**`traceable` 的 metadata 在装饰时求值**，
而 `LANGSMITH_AGENT_ID` / `LANGSMITH_AGENT_ENVIRONMENT` 是运行时才从 `.env` 读到的；
`trace()` 允许每次调用传入 `tags=` / `metadata=` / `address=`，因此：

- run 的 tags 恒为 `["agent:demo", "env:local"]`（便于按标签过滤）；
- metadata 恒含 `{agent_id: "demo", environment: "local"}`（便于按字段筛选与分组）；
- 未启用时直接 `return fn(...)`，零 langsmith 开销。

### 2.4 `trace_llm_usage(prompt_tokens, completion_tokens, model="")`

通过 `get_current_run_tree()` 拿当前 run，写 `extra.metadata.usage_metadata`
= `{input_tokens, output_tokens, total_tokens}` 并补 `ls_model_name`。LangSmith 的
**Cost & Tokens** 图表读的就是它。整段包在 `try/except` 里——打点失败绝不影响回答。

## 3. 数据流

1. CLI 入口 `_maybe_trace(flag)`（`src/cli.py:12`）→ `init_tracing(force=…)`，并打印实际投递目标；
2. `@traced` 包裹的函数进入时创建 run、退出时结束（异常也会标红并 re-raise）；
3. LLM 调用成功后 `trace_llm_usage()` 补 token 用量；
4. SDK 后台线程批量 `POST /runs/multipart`（实测返回 **202**），页面数秒后出现。

## 4. 依赖与配置

| 项 | 值 |
|---|---|
| 第三方 | `langsmith>=0.16.0`（低于此版本不支持 `AgentAddress` 对象）；`langchain-core>=1.6.11`（否则 LangGraph 创建的 run 会带默认项目名、与地址冲突） |
| 必需环境变量 | `LANGSMITH_API_KEY`、`LANGSMITH_ENDPOINT`、`LANGCHAIN_TRACING_V2=true` |
| 投递目标（二选一） | `LANGSMITH_PROJECT` **或** `LANGSMITH_AGENT_ID` + `LANGSMITH_AGENT_ENVIRONMENT`（`local/development/staging/production`） |
| 项目内 | `llm.client.ensure_env`（只在 `init_tracing` 里用） |
| 成本 | 每轮问答 3–12 个 run、1–8 KB 上报；关闭后仅一次 `os.getenv` |

## 5. 调用关系

- 上游：`src/cli.py` 的 `_maybe_trace()`（`--trace / --no-trace`），或脚本里直接 `init_tracing()`。
- 下游：`langsmith.trace`、`langsmith.agent_address`、`langsmith.run_helpers.get_current_run_tree`、`langsmith.wrappers.wrap_openai`。

被装饰的位置（`grep -n "@traced" src/`）：

| 位置 | run_type | 名称 |
|---|---|---|
| `src/pipeline.py` | chain | `pipeline.answer_single_question` / `pipeline.answer_conversation` / `pipeline.ask_agent` |
| `src/qa/processor.py` | chain | `qa.answer_one` / `qa.conversation` |
| `src/retrieval/hybrid.py` | retriever | `retriever.hybrid` |
| `src/retrieval/reranking.py` | chain / llm | `rerank.documents` / `llm.rerank` |
| `src/llm/client.py` | llm | `llm.chat`（并上报 token） |
| `src/llm/api.py` | llm | `llm.api`（并上报 token） |
| `src/agent/planner.py` | chain | `agent.react`（openai 客户端经 `wrap_openai` 包装，LLM 调用自动成 run） |
| `src/agent/tools.py` | tool | `tool.search_reports` 等 7 个 |
| `src/agent/graph.py` | chain | `agent.hybrid` + `graph.assess/route/reactive_node/plan/execute/synthesize` |

## 6. 注意事项 / 坑

1. **项目与 agent 地址互斥**：只配 key 不开开关不上报；同时配项目名与 agent 地址，SDK 直接放弃上报（日志里只有一行 `LangSmith is not tracing this call`），最容易「以为开了其实没数据」。
2. `langsmith<0.16` 传字符串地址会被拒绝（`An address must be an AgentAddress`），必须升级并改用 `agent_address(id, env)`。
3. `langchain-core<1.6.11` 时 LangGraph 节点会给 run 带上默认项目名，与服务端地址冲突（`Address the run by Agent, or by session_id … but not both`），表现为整棵树只在本地、服务器 400。
4. `LANGSMITH_PROJECT` 只在 `init_tracing()` 里处理一次；同进程内改环境变量不会切目标。
5. `wrap_openai` 只能包 OpenAI 客户端；dashscope SDK 路径（`llm/api.py`、`reranking._dashscope_chat`）必须手动装饰，否则那些链路没有 LLM 节点与 token。
6. `trace_llm_usage` 依赖 `get_current_run_tree()`，在非 trace 上下文里是空操作（不报错、也没数据）。
7. langsmith 在 `atexit` 里 flush；用 `timeout` 强杀进程可能丢最后几条 run。
8. 投递到 agent 地址的 run **不出现在项目列表里**，要看 LangSmith 的 Agents / 对应 agent 环境视图；`Client.list_runs` 目前没有按地址过滤的参数。
9. 关闭追踪不会回滚已上报的 run，历史数据仍在。

## 7. 最小使用示例

```bash
# 投到项目（不设 agent 相关变量）
LANGCHAIN_TRACING_V2=true LANGSMITH_PROJECT=ragcy-prod \
  python main.py agent "中芯国际2024年营业收入是多少？" --mode reactive --trace

# 投到 agent 环境（Isolation：与项目名互斥）
LANGSMITH_AGENT_ID=demo LANGSMITH_AGENT_ENVIRONMENT=local \
  python main.py agent "知识库里有哪些公司？" --mode reactive --trace
```

```python
# 脚本里手动初始化
from observability import init_tracing, traced

init_tracing(force=True)

@traced(run_type="chain", name="my.job")
def job(q):
    return q
```
