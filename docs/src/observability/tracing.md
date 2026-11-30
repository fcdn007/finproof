# tracing.py 分析报告

> 面向：想让每次问答都出现在 LangSmith Tracing 里的开发者 / 运维
> 覆盖：`src/observability/tracing.py`（94 行）及其在被追踪模块里的接入点
> 最后更新：2026-11-30

## 0. 一句话定位

给主链路套一层**可关的** `langsmith.traceable`：开启后一次问答变成一棵 run 树（`pipeline → qa/agent → 工具 → LLM`），
关闭时所有装饰器退化为空壳，只多一次环境变量判断。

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

**是什么**：一个极薄的适配层——环境判断、`traced()` 装饰器、`init_tracing()`、`trace_llm_usage()`。

**不是什么**：不采集指标、不做采样、不缓存、不负责上传（上传由 langsmith SDK 的后台线程完成）。

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_PROJECT` | 19 | 未配置 `LANGSMITH_PROJECT` 时的项目名 `ragcy-prod` |
| `tracing_enabled()` | 22 | 是否需要上报：`LANGSMITH_API_KEY` 非空**且** `LANGCHAIN_TRACING_V2=="true"` |
| `init_tracing()` | 29 | 读 `.env`、按需打开开关、设定项目名；返回最终是否启用 |
| `traced()` | 47 | 装饰器工厂；未启用时直接调用原函数 |
| `trace_llm_usage()` | 75 | 把 token 用量挂到当前 run 的 `metadata.usage_metadata` |

## 2. 关键函数详解

### 2.1 `tracing_enabled()`

两个条件缺一不可：有 key、且开关为 `true`（大小写不敏感，`strip()` 后比较）。只配 key 不会产生任何上报——
避免用户不想上报却被静默上传。

### 2.2 `init_tracing(project=None, force=False)`

- `force=True`（CLI 的 `--trace`）直接写 `os.environ["LANGCHAIN_TRACING_V2"]="true"`，用户不必改 `.env`。
- `LANGSMITH_PROJECT` / `LANGCHAIN_PROJECT` 用 `setdefault`，不覆盖用户已有配置。
- 先调 `llm.client.ensure_env()`，保证 `.env` 已加载（`dotenv` 只在调用时生效，导入期读不到）。

### 2.3 `traced(name=None, run_type="chain", metadata=None)`

延迟创建包装函数（`wrapped` 惰性初始化），所以：

1. 模块导入期不会 import langsmith（没装也不报错）；
2. 每次调用先判 `tracing_enabled()`，关闭时零 langsmith 开销；
3. `functools.wraps` 保留签名与 docstring，CLI/文档里的行号不受影响。

### 2.4 `trace_llm_usage(prompt_tokens, completion_tokens, model="")`

通过 `get_current_run_tree()` 拿到当前 run，往 `extra["metadata"]["usage_metadata"]` 写
`{input_tokens, output_tokens, total_tokens}`，并补 `ls_model_name`。LangSmith 的
**Cost & Tokens** 图表读的就是这个字段。整段包在 `try/except` 里——打点失败绝不影响回答。

## 3. 数据流

1. CLI 入口调 `_maybe_trace(flag)`（`src/cli.py:12`）→ `init_tracing(force=…)`；
2. 主链路函数被 `@traced` 包裹，进入时若启用则创建 run，退出时结束 run；
3. LLM 调用成功后 `trace_llm_usage()` 补充 token 用量；
4. langsmith SDK 后台批量 POST 到 `api.smith.langchain.com`，Tracing 页面按项目聚合。

## 4. 依赖与配置

| 项 | 值 |
|---|---|
| 第三方 | `langsmith>=0.1.0`（可选，缺失时功能自动关闭） |
| 环境变量 | `LANGSMITH_API_KEY`（必需）、`LANGCHAIN_TRACING_V2=true`、`LANGSMITH_PROJECT`（默认 `ragcy-prod`）、可选 `LANGSMITH_ENDPOINT` |
| 项目内 | `llm.client.ensure_env`（只在 `init_tracing` 里用） |
| 成本 | 每轮问答约 3–12 个 run、1–8 KB 上报量；关闭后仅一次 `os.getenv` |

## 5. 调用关系

- 上游：`src/cli.py` 的 `_maybe_trace()`（`--trace / --no-trace`），以及任何直接调 `init_tracing()` 的脚本。
- 下游：`langsmith.traceable`、`langsmith.run_helpers.get_current_run_tree`、`langsmith.wrappers.wrap_openai`。

被装饰的位置（`grep -n "@traced" src/`）：

| 位置 | run_type | 名称 |
|---|---|---|
| `src/pipeline.py` | chain | `pipeline.answer_single_question` / `pipeline.answer_conversation` / `pipeline.ask_agent` |
| `src/qa/processor.py:145` / `:581` | chain | `qa.answer_one` / `qa.conversation` |
| `src/retrieval/hybrid.py:82` | retriever | `retriever.hybrid` |
| `src/retrieval/reranking.py:283` / `:298` | chain / llm | `rerank.documents` / `llm.rerank` |
| `src/llm/client.py:87` | llm | `llm.chat`（并上报 token） |
| `src/llm/api.py`（`BaseDashscopeProcessor.send_message`） | llm | `llm.api`（并上报 token） |
| `src/agent/planner.py:100` | chain | `agent.react`（openai client 用 `wrap_openai` 包装，LLM 调用自动成 run） |
| `src/agent/tools.py` | tool | `tool.search_reports` 等 7 个 |
| `src/agent/graph.py` | chain | `agent.hybrid` + `graph.assess/route/reactive_node/plan/execute/synthesize` |

## 6. 注意事项 / 坑

1. **只配 key 不开开关不会上报**——这是刻意的（见 2.1）；想一次生效用 `--trace`。
2. `LANGSMITH_PROJECT` 只在首次 `init_tracing()` 时 `setdefault`，同一进程内改环境变量不会换项目。
3. `wrap_openai` 只能包 OpenAI 客户端；dashscope SDK（`llm/api.py`、`reranking._dashscope_chat`）必须手动装饰，
   否则那几条链路在 Tracing 里没有 LLM 节点、也没有 token。
4. `trace_llm_usage` 依赖 `get_current_run_tree()`，**在非 trace 上下文里调用是空操作**（不会报错，也不会有数据）。
5. langsmith 在 `atexit` 里 flush；CLI 里用 `timeout` 强杀进程可能丢最后几条 run。
6. 上报是**后台线程 + 批量**，页面有数秒延迟，`main.py` 跑完立刻刷页面可能还看不到。
7. 关闭追踪不会回滚已上报的 run，历史数据仍在。

## 7. 最小使用示例

```bash
# 1) 让 CLI 上报（等价于设置 LANGCHAIN_TRACING_V2=true）
python main.py agent "中芯国际2024年营业收入是多少？" --mode reactive --trace
python main.py chat --session demo --trace

# 2) 或在 .env 里常开
echo 'LANGCHAIN_TRACING_V2=true' >> .env
echo 'LANGSMITH_PROJECT=ragcy-prod' >> .env
```

```python
# 3) 代码里手动初始化（脚本场景）
from observability import init_tracing, traced

init_tracing(force=True)

@traced(run_type="chain", name="my.job")
def job(q):
    return q
```
