# tracing.py 分析报告

> 面向：要让每次问答/Agent 调用都出现在 LangSmith Tracing 里的开发者与运维
> 覆盖：`src/finproof/observability/tracing.py`（98 行）及其在被追踪模块里的接入点、`.env` 配置
> 最后更新：2026-11-30

## 0. 一句话定位

给主链路套一层**可关的** `langsmith.traceable`：开启后一次问答变成一棵 run 树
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

**是什么**：一层极薄的适配——环境判断、`traced()` 装饰器、`init_tracing()`、`trace_llm_usage()`。

**不是什么**：不采集指标、不做采样、不缓存、不上传（上传由 langsmith SDK 后台线程批量完成）。
也不管理投递目标之外的任何东西：**固定投到 `LANGSMITH_PROJECT`**，不使用 SDK 的 agent 地址投递
（`LANGSMITH_AGENT_*` 一律不读、不设）。

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_PROJECT` | 21 | 未配置项目名时的默认值 `finproof-prod` |
| `DEFAULT_ENDPOINT` | 22 | 未配置端点时的默认值 `https://api.smith.langchain.com` |
| `tracing_enabled()` | 25 | 是否需要上报：`LANGSMITH_API_KEY` 非空**且** `LANGCHAIN_TRACING_V2=="true"` |
| `init_tracing()` | 32 | 读 `.env`、补默认端点与项目名、按 `force` 打开开关 |
| `traced()` | 51 | 装饰器工厂；未启用时直接调用原函数 |
| `trace_llm_usage()` | 79 | 把 token 用量写进当前 run 的 `metadata.usage_metadata` |

## 2. 关键函数详解

### 2.1 `tracing_enabled()`

两个条件缺一不可：有 key、且开关为 `true`（大小写不敏感）。只配 key 不会产生任何上报——
避免用户不想上报却被静默上传。

### 2.2 `init_tracing(project=None, force=False)`

1. `llm.client.ensure_env()` 加载 `.env`（`dotenv` 只在调用时生效，导入期读不到）；
2. `force=True`（CLI 的 `--trace`）直接写 `os.environ["LANGCHAIN_TRACING_V2"]="true"`，用户不必改 `.env`；
3. `LANGSMITH_ENDPOINT` 用 `setdefault` 补默认值；
4. `LANGSMITH_PROJECT` / `LANGCHAIN_PROJECT` 用 `setdefault`，不覆盖已有配置。

### 2.3 `traced(name=None, run_type="chain", metadata=None)`

延迟创建包装函数（`wrapped` 惰性初始化），因此：

1. 模块导入期不会 import langsmith（没装也不报错）；
2. 每次调用先判 `tracing_enabled()`，关闭时零 langsmith 开销；
3. `functools.wraps` 保留签名与 docstring，CLI/文档里的行号不受影响。

### 2.4 `trace_llm_usage(prompt_tokens, completion_tokens, model="")`

通过 `get_current_run_tree()` 拿当前 run，写 `extra.metadata.usage_metadata`
= `{input_tokens, output_tokens, total_tokens}`，并补 `ls_model_name`。LangSmith 的
**Cost & Tokens** 图表读的就是该字段。整段包在 `try/except` 里——打点失败绝不影响回答。

## 3. 数据流

1. CLI 入口 `_maybe_trace(flag)`（`src/finproof/cli.py:12`）→ `init_tracing(force=…)`，打印项目与端点；
2. `@traced` 包裹的函数进入时创建 run、退出时结束 run（异常也会标红并 re-raise）；
3. LLM 调用成功后 `trace_llm_usage()` 补 token 用量；
4. SDK 后台批量 `POST /runs/multipart`（实测 202），页面数秒后出现。

## 4. 依赖与配置

| 项 | 值 |
|---|---|
| 第三方 | `langsmith>=0.16.0`（可选，缺失时功能自动关闭） |
| 必需环境变量 | `LANGSMITH_API_KEY`、`LANGSMITH_ENDPOINT`、`LANGCHAIN_TRACING_V2=true` |
| 项目名 | `LANGSMITH_PROJECT`（默认 `finproof-prod`） |
| 不使用的变量 | `LANGSMITH_AGENT_ID` / `LANGSMITH_AGENT_ENVIRONMENT`（SDK 会把它们当 agent 地址，与项目投递互斥，本项目不用） |
| 项目内 | `llm.client.ensure_env`（只在 `init_tracing` 里用） |
| 成本 | 每轮问答 3–12 个 run、1–8 KB 上报；关闭后仅一次 `os.getenv` |

## 5. 调用关系

- 上游：`src/finproof/cli.py` 的 `_maybe_trace()`（`--trace / --no-trace`），或脚本里直接 `init_tracing()`。
- 下游：`langsmith.traceable`、`langsmith.run_helpers.get_current_run_tree`、`langsmith.wrappers.wrap_openai`。

被装饰的位置（`grep -n "@traced" src/`）：

| 位置 | run_type | 名称 |
|---|---|---|
| `src/finproof/pipeline.py` | chain | `pipeline.answer_single_question` / `pipeline.answer_conversation` / `pipeline.ask_agent` |
| `src/finproof/qa/processor.py` | chain | `qa.answer_one` / `qa.conversation` |
| `src/finproof/retrieval/hybrid.py` | retriever | `retriever.hybrid` |
| `src/finproof/retrieval/reranking.py` | chain / llm | `rerank.documents` / `llm.rerank` |
| `src/finproof/llm/client.py` | llm | `llm.chat`（并上报 token） |
| `src/finproof/llm/api.py` | llm | `llm.api`（并上报 token） |
| `src/finproof/agent/planner.py` | chain | `agent.react`（openai 客户端经 `wrap_openai` 包装，LLM 调用自动成 run） |
| `src/finproof/agent/tools.py` | tool | `tool.search_reports` 等 7 个 |
| `src/finproof/agent/graph.py` | chain | `agent.hybrid` + `graph.assess/route/reactive_node/plan/execute/synthesize` |

## 6. 注意事项 / 坑

1. **只配 key 不开开关不会上报**——这是刻意的（见 2.1）；想一次生效用 `--trace`。
2. `LANGSMITH_PROJECT` 只在首次 `init_tracing()` 时 `setdefault`，同进程内改环境变量不会换项目。
3. **不要设置 `LANGSMITH_AGENT_ID` / `LANGSMITH_AGENT_ENVIRONMENT`**：新版 SDK 会把它们解析成
   `lrn:agents/{id}/environments/{env}` 地址，与项目投递互斥，结果是 `LangSmith is not tracing this call`
   ——界面空着但代码不报错，最容易误判「追踪已开」。
4. `wrap_openai` 只能包 OpenAI 客户端；dashscope SDK 路径（`llm/api.py`、`reranking._dashscope_chat`）必须手动装饰，否则没有 LLM 节点与 token。
5. `trace_llm_usage` 依赖 `get_current_run_tree()`，在非 trace 上下文里是空操作（不报错、也没数据）。
6. langsmith 在 `atexit` 里 flush；用 `timeout` 强杀进程可能丢最后几条 run。
7. 上报是后台线程 + 批量，页面有数秒延迟。
8. 关闭追踪不会回滚已上报的 run，历史数据仍在。

## 7. 最小使用示例

```bash
# 常开：.env 里配好三件套
#   LANGSMITH_API_KEY / LANGSMITH_ENDPOINT / LANGCHAIN_TRACING_V2=true
# 临时打开 / 关闭
python main.py agent "中芯国际2024年营业收入是多少？" --mode reactive --trace
python main.py chat --session demo --no-trace
```

```python
# 脚本里手动初始化
from finproof.observability import init_tracing, traced

init_tracing(force=True)

@traced(run_type="chain", name="my.job")
def job(q):
    return q
```
