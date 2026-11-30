# tools.py 分析报告

> 面向：要给 Agent 增删工具、调整工具返回格式（截断、错误约定），或排查「模型绕开检索直接编答案」「工具没抛异常却回了 error JSON」「摘要里的 msg-003 怎么取回原话」「方法清单里的 skill 怎么取步骤」的开发者。
> 覆盖：`src/finproof/agent/tools.py`（304 行）
> 最后更新：2026-11-30（新增第 7 个工具 `read_skill`；`recall_memory` 支持按 `msg_id` 回溯原文，hits 带编号）

## 0. 一句话定位

把 `Pipeline` 的「检索 / 整链问答 / 库元信息 / 记忆召回与回溯 / 方法读取 / 体检」包成 7 个带 JSON Schema 的函数，用 `_dump` 把每次结果硬截到 6000 字符、用内部的 `wrap()` 把任何异常转成 `{"error": ...}` JSON，让上层 LLM 可以一步一调用而不会因某个工具挂掉中断规划循环。

```
Pipeline(paths, run_config) ─────┐
MemoryManager（可选） ────────────┴──▶ ToolBox(pipeline, memory)
                                        │ set_session(session_id)（planner.run 注入，106）
                                        │ specs() → [ToolSpec × 7]
                                        │    └ as_openai_schema() → tools=[...]（planner.py:107–108）
模型 tool_call ──▶ wrap(name, fn).runner(**args)
                     ├─ try   fn(**args)：检索 / 整链问答 / 读 company_documents / 召回或按 msg_id 回溯 / 读 skill / 体检
                     ├─ except Exception → _dump({"error": "ExcType: msg"})
                     └─ _record()：_trace += {tool, args, seconds, preview[:400]}
                                        ▼
                          JSON 字符串（≤ MAX_TOOL_CHARS）──▶ role="tool" 回填（planner.py:174）
```

## 1. 模块职责

**是什么**

- **Schema 工厂**：`ToolSpec`（`:19–24`）加 `as_openai_schema`（`:26–34`）把「名字 / 描述 / JSON Schema / 可调用函数」翻译成 OpenAI function-calling 的 `{"type": "function", ...}`，`planner` 直接把它塞进 `tools=`（`src/finproof/agent/planner.py:107–108`）。
- **能力适配层**：7 个工具方法只做参数归一 + 调既有能力 + 结果裁剪，不重新实现检索或生成；`ToolBox` 是 `Pipeline` 的薄封装，不是独立组件。
- **结果稳定器**：字符截断（`:16`、`:37–39`）、异常归一（`:208–209`）、调用留痕（`:84–88`）。这三件事让「工具失败」永远以**模型可读的数据**出现，而不是以异常形式炸掉 `run`。
- **懒加载器**：`retriever` 属性（`:58–73`）在第一次检索时才构造 `HybridRetriever`，因此 `ToolBox` 本身零 IO；只问「有哪些公司」也不会加载 FAISS。`read_skill` 的 `memory.skill` 同样是函数内导入（`:169`）。
- **会话锚点**：`session_id`（`:51`，默认 `"default"`）由 `set_session`（`:53–54`）在每轮 `FinancialAgent.run` 开头注入（`src/finproof/agent/planner.py:106`），`recall_memory` 靠它把 `msg-NNN` 还原成原话。

**不是什么**

- 不实现检索与问答：分别委托 `src/finproof/retrieval/hybrid.py:406`（`retrieve_by_company_name`）和 `src/finproof/pipeline.py:638`（`answer_single_question`）。
- 不做参数校验与重试：`top_k` 只夹到 1–10（`:95`），schema 里的 `required` 只给模型看、不做运行时校验；模型给错字段名要等 `planner.py:164–165` 才变成 `参数错误`，工具侧不重试（重试是 `planner` 的事）。
- 不缓存重结果：`knowledge_health` 每次调用都真跑 3 段 LLM 体检，`answer_question` 每次都新建 `QuestionsProcessor`。
- 不保证 `_dump` 输出是合法 JSON：超过 6000 字符直接切一刀（`:39`），切在对象中间时结果不可解析。

**对外符号**

| 符号 | 行号 | 职责 |
|---|---|---|
| `MAX_TOOL_CHARS` | 16 | 单条工具结果上限 6000 字符 |
| `ToolSpec` | 19–24 | dataclass：`name` / `description` / `parameters` / `func` |
| `ToolSpec.as_openai_schema` | 26–34 | 转 OpenAI `{"type":"function","function":{...}}` |
| `_dump` | 37–39 | `json.dumps` + 6000 字符硬截断 |
| `ToolBox` | 42 | 工具容器，持有 `pipeline` / `memory` / 懒加载 retriever / `session_id` |
| `ToolBox.__init__` | 45–51 | 只存引用，零 IO；`session_id` 默认 `"default"` |
| `ToolBox.set_session` | 53–54 | 注入当前会话 ID（空值回落 `"default"`） |
| `ToolBox.retriever` | 58–73 | 懒加载 `HybridRetriever`，刻意 `llm_reranking=False` |
| `ToolBox.companies` | 75–76 | `company_documents/*.json` 的公司名列表（排序） |
| `ToolBox._pick_company` | 78–82 | 从问题文本猜公司，返回第一个子串命中 |
| `ToolBox._record` | 84–88 | 写 `_trace`（tool/args/seconds/preview） |
| `ToolBox.search_reports` | 91–108 | 单公司 chunk 级检索，回文件/页码/分数/片段 |
| `ToolBox.answer_question` | 110–120 | 走完整 RAG 流水线（重排 + 分题型 + 页码校验） |
| `ToolBox.compare_companies` | 122–130 | 直接 `answer_single_question`，返回字段比 `answer_question` 少 |
| `ToolBox.list_knowledge_base` | 132–140 | 各库存在性 + 每公司报告数/分块数 |
| `ToolBox.recall_memory` | 142–165 | 长期记忆召回（hits 带 `msg_id`）或按编号回溯本轮原文 |
| `ToolBox.read_skill` | 167–182 | 读 `SKILL.md`，回名称/说明/步骤/来源会话；缺失回 `error` |
| `ToolBox.knowledge_health` | 184–199 | 抽样跑覆盖/时效/冲突体检（实测通过，见 §6.5） |
| `ToolBox.specs` | 202–304 | 构造 7 个 `ToolSpec`，用 `wrap` 包异常 |
| `wrap`（`specs` 内闭包） | 203–212 | try/except + `_dump` + `_record`，异常不向上抛 |

## 2. 关键类与函数详解

### 2.1 `ToolSpec` — `:19–34`

```python
@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]
    func: Callable[..., str]
```

- 四个字段就是 function calling 的四要素；`func` 的约定是「关键字参数进、字符串出」，不强制。
- `as_openai_schema()`（`:26–34`）原样透传 `parameters`，不补 `additionalProperties`、不校验 `required`。因此 schema 与实现不一致时不会有启动期报错，只会在调用时变成 `TypeError`，被 `planner.py:164–165` 兜成 `{"error": "参数错误：..."}`。

### 2.2 `_dump(payload) -> str` — `:37–39`

```python
text = json.dumps(payload, ensure_ascii=False, indent=2)
return text[:MAX_TOOL_CHARS] + ("\n…（已截断）" if len(text) > MAX_TOOL_CHARS else "")
```

- `ensure_ascii=False` 让中文报告名、页码不被转义；`indent=2` 用 token 换可读性，对模型定位字段有帮助。
- **截断是硬切**：末尾追加的是普通文本而不是 JSON，所以超限后整条结果既不是合法 JSON、也不是合法 YAML。它只被回填给模型（不 `json.loads`），所以能工作；但任何想二次解析 `steps[*].result` 的代码都要先判断 `…（已截断）`。
- `payload` 里出现 `set`、`Path` 等非 JSON 类型会 `TypeError`，由 `wrap` 兜住（`:208–209`）——这正是异常归一层的兜底价值。

### 2.3 `ToolBox.__init__(pipeline, memory=None)` — `:45–51` 与 `set_session`（`:53–54`）

- 只保存 `pipeline`、`memory`、`_retriever = None`、`_trace = []`、`session_id = "default"`。构造不读盘、不建模型；同一个 `Pipeline` 可以配多个 `ToolBox`（例如不同记忆后端做对比）。
- `session_id` 是 `recall_memory` 按编号回溯时的作用域：`FinancialAgent.run` 每轮开头调 `self.toolbox.set_session(session_id)`（`src/finproof/agent/planner.py:106`），因此 `--session demo` 下产生的 `msg-002` 能被同一个会话取回；直接 new 一个 `ToolBox` 不调用 `set_session` 时是 `"default"`。

### 2.4 `retriever` 属性 — `:58–73`

- 懒 `from retrieval.hybrid import HybridRetriever`（`:60`），参数全部取自 `pipeline.paths` 与 `pipeline.run_config`：`vector_db_dir`、`company_documents_dir`（`:65`，注意不是 `documents_dir`）、`bm25_db_path`、`use_bm25_db`、`use_doc2query`（`:63–72`）。
- **`llm_reranking=False` 是刻意的**（`:68–70`）：重排是串行单条 LLM 调用，开发期实测 28 条候选要 70+ 秒；Agent 会自己读片段决定下一步，重排的边际收益抵不上延迟，关掉后单次检索回到 0.3 秒级。
- 关掉重排不等于「只查 top_k」：`llm_reranking_sample_size` 仍是默认 28（`src/finproof/retrieval/hybrid.py:410`），`recall_n = 28 × 2 = 56`（`src/finproof/retrieval/hybrid.py:437`），向量与 BM25 各召回 56 条 → `_rrf_fuse(..., top_n=28)` 融合后截 28（`src/finproof/retrieval/hybrid.py:460`）→ 最后 `[:top_k]`（`src/finproof/retrieval/hybrid.py:467`）。所以 `top_k=5` 的真实成本是「两路各 56 条召回 + 一次融合」，实测 0.31 秒。
- `use_bm25_db` 跟 `run_config` 走：CLI 的 `agent` / `chat` 用 `configs['max']`（`src/finproof/cli.py:540` / `src/finproof/cli.py:445`，`use_bm25_db=True`）才是真混合检索；直接 `RunConfig()` 是纯向量（`src/finproof/pipeline.py:64`）。

### 2.5 `companies()` / `_pick_company(question)` / `_record(...)`

- `companies()`（`:75–76`）：`company_documents/*.json` 的 stem 排序。公司名 = 合并文档文件名，这就是「知识库里有哪些公司」的唯一真源。
- `_pick_company`（`:78–82`）：按 `companies()` 的顺序做子串匹配，返回第一个命中。问题里出现两家公司时只认排序靠前的那家，`search_reports` 因此只覆盖一家；跨公司必须走 `compare_companies` 或 `answer_question`。
- `_record`（`:84–88`）：`_trace.append({"tool", "args", "seconds": round(..., 2), "preview": result[:400]})` 后原样返回 `result`。trace 只服务于观测（CLI/测试可读），`planner` 不消费它。

### 2.6 `search_reports(query, company="", top_k=5) -> str` — `:91–108`

1. 公司缺省用 `_pick_company(query)` 推断（`:92`）；推断不出直接回 `error` 并附可选公司列表（`:93–94`），让模型自己改参数，而不是抛异常。
2. `top_k` 夹到 `[1, 10]`（`:95`），调 `retrieve_by_company_name(company, query, top_n=top_k)`（`:96`）。**没有**传 `return_parent_pages`，所以返回 chunk 级命中（默认 `False`，`src/finproof/retrieval/hybrid.py:415`），不是整页。
3. 每条命中裁成 `{file, page, score, text}`（`:98–107`）：换行折成空格、正文 `[:900]`。
4. `score` 取自 `doc["distance"]`（`:104`），语义随配置变：走 RRF 时是归一化到 `(0,1]` 的融合分（`src/finproof/retrieval/hybrid.py:395`），纯向量时是内积相似度（`src/finproof/retrieval/hybrid.py:299`），**不是** BM25 原始分。文档解释数字时别写成「BM25 得分」。
5. 返回 `{"company", "query", "hits"}`（`:108`）。`top_k=5` 时五行 × 约 1000 字符仍在 6000 以内；`top_k ≥ 6` 很容易触发 `_dump` 截断（见 §6.7）。

### 2.7 `answer_question(question, kind="string", company="") -> str` — `:110–120`

- `company` 不在问题里时拼到问句前面（`:111`），避免模型重复写公司名。
- 调 `pipeline.answer_single_question(q, kind=kind)`（`:112`；实现见 `src/finproof/pipeline.py:638–653`），返回 `final_answer` / `reasoning_summary` / `relevant_pages` / `references`（`references` 缺失时回退 `relevant_docs`，`:118`）。
- 成本最高：每次都新建 `QuestionsProcessor`，走完整 RAG（LLM 重排 + 分题型提示词 + 页码校验 + 重试）。实测「2024 年毛利率」这一步 74.86 秒，方法库演示里同一工具耗时 81.51 秒。`SYSTEM_PROMPT` 的规则 5（`src/finproof/agent/planner.py:27`）因此把它定位成 `search_reports` 不足时的兜底，而不是默认路径。

### 2.8 `compare_companies(question) -> str` — `:122–130`

- 直接 `answer_single_question(question, kind="string")`（`:123`），返回 `final_answer` / `reasoning_summary` / `relevant_pages`（`:124–129`），**丢掉 `references`**，与 `answer_question` 的字段不完全一致。
- 「对比」不在工具里循环，靠问题文本写明两家公司 + `QuestionsProcessor` 的 `process_comparative_question`（`src/finproof/qa/processor.py:502`，引用汇总 `src/finproof/qa/processor.py:543`、`src/finproof/qa/processor.py:566`）。所以传给它的 `question` 必须自带公司名，否则退化成单公司问答。

### 2.9 `list_knowledge_base() -> str` — `:132–140`

- `pipeline.check_databases()`（`:133`；`src/finproof/pipeline.py:473–482`）只查存在性，返回 `chunked_reports` / `vector_dbs` / `company_documents`（`use_bm25_db=True` 时多一个 `bm25_dbs`）。
- 逐公司 `json.loads` 合并文档（`:136`），统计 `content.chunks` 总数与去重后的 `file_name`（`:137–138`）。
- 当前库实测：1 家公司（中芯国际）、9 份报告、377 个分块——与 `data/stock_data/databases/company_documents/中芯国际.json` 直读一致。
- 描述里写「成本极低」（`:265`），但它是**全量读 JSON**：377 个分块是毫秒级，库大了会变成同步阻塞（没有分页、没有缓存）。

### 2.10 `recall_memory(query="", top_k=3, msg_id="") -> str` — `:142–165`

两种模式，`msg_id` 优先：

- **按编号回溯**（`:145–149`）：`self.memory.get_message(self.session_id, msg_id)`（`:146`）取回该会话的原文；编号不存在回 `error`「会话 {session_id} 中没有编号 {msg_id}」（`:147–148`）；命中则回 `{msg_id, role, text}`（`:149`）——**完整原文**，不再 `[:300]` 截断，这正是「摘要里的结论回原文核对」的入口。
- **关键词召回**（`:150–165`）：`self.memory.store.search(query, top_k=...)`（`:150`）**不传 `session_id`**，即全局跨会话召回（`src/finproof/memory/long_term.py:243` 的 ES 与 `src/finproof/memory/long_term.py:376` 的 SQLite 实现里 `session_id` 都是可选过滤）。这是特性也是风险：别的测试会话聊过的数字会被召回。
- 召回结果每条只回 `msg_id` / `role` / `score`（3 位小数）/ `text[:300]`（`:156–159`），`MemoryHit` 的 `ts` / `session_id` / `meta` 被丢掉（字段见 `src/finproof/memory/long_term.py:83–103`）；顶层再带 `note`（`:163`）：「msg_id 是当时的原文编号，可在会话归档中回溯」，提示模型可以用编号二次取证。
- `memory is None` 时不分模式，直接回 `error`「本次会话未启用长期记忆」（`:143–144`）——工具始终注册，靠返回值告诉模型「这个能力不可用」。
- `msg_id` 来自 ① 摘要块的【原文编号】行（`src/finproof/memory/short_term.py:226–230`）、② 上一轮工具返回的 hits；ES 老索引或升级前写入的 SQLite 行没有编号，此时该字段是空串，模型不该凭空引用。

### 2.11 `read_skill(name) -> str` — `:167–182`

- 函数内 `from memory.skill import load_skill`（`:169`），避免 `agent.tools` 启动时加载提炼模块；`load_skill` 只读盘，不调 LLM。
- `load_skill(name)`（`:171–172`）会解析 `data/stock_data/skills/<name>/SKILL.md`；文件缺失或格式坏时抛 `ValueError`，这里捕获后回：
  `{"error": "...", "hint": "可用 list_skills 查看已有方法"}`（`:173–174`）。
- 成功时只回四个字段：`name` / `description` / `steps` / `source_session`（`:175–182`）。**没有 `title`**；标题只出现在 system prompt 的清单行里（`render_skills_block`），模型拿不到也不影响执行。
- 错误提示里的 `list_skills` 是模块函数，**不是注册给模型的工具**；agent 无法按该提示列目录，这是 §6.14 的文案问题。
- 只捕 `ValueError`；`OSError`（权限、磁盘）会漏到 `wrap` 的通用异常分支，返回 `{"error": "OSError: ..."}`。

### 2.12 `knowledge_health(max_chunks=20) -> str` — `:184–199`

- 懒 import `KnowledgeBaseHealthChecker`、`load_chunks`（`:185`）。
- 抽样：`load_chunks(Path(self.pipeline.paths.documents_dir))[: max(1, int(max_chunks))]`（`:187`）——`documents_dir` 指向 `databases/chunked_reports`（`src/finproof/pipeline.py:39`），`load_chunks` 按文件名字典序读入（`src/finproof/knowledge/health.py:73`），所以取的是「排序在前」的分块，不是随机样本。
- 真正跑体检：`KnowledgeBaseHealthChecker().generate_health_report(chunks, queries=None)`（`:188`），依次跑覆盖 / 时效 / 冲突三段 LLM 检查（`src/finproof/knowledge/health.py:241–264`），每批 40 块（`src/finproof/knowledge/health.py:25`）。**很慢**：`max_chunks=4` 也要 3 次串行请求；`max_chunks=20` 时每段 1 批，仍然是 3 次。
- 回 `overall_health_score` / `health_level` / `coverage_score` / `freshness_score` / `consistency_score` / `recommendations` / `sample_note`（`:189–198`），取值用报告的真实嵌套键（`missing_knowledge.coverage_score` 等，`src/finproof/knowledge/health.py:255–263`），不再有字段是 `None`。
- 实测 `knowledge_health(4)`：`overall_health_score 0.573`（`health_level`「一般」）、覆盖率 0.42、时效 0.35、一致性 1.0、2 条 `recommendations`。
- `sample_note` 明写「仅抽样 N 个分块，非全库体检」（`:197`），避免模型把抽样分当成全库结论。

### 2.13 `specs() -> List[ToolSpec]` — `:202–304`

- 内部 `wrap(name, fn)`（`:203–212`）闭包出 `runner(**kwargs)`：计时（`:205`）→ `try: fn(**kwargs)`（`:206–207`）→ `except Exception` 转 `_dump({"error": f"{type(exc).__name__}: {exc}"})`（`:208–209`）→ `_record`（`:210`）。**异常不向上抛**，规划循环因此不会因工具挂掉而中断。
- 注册的 7 个工具（顺序即模型看到的顺序）：`search_reports`（`:216`）、`answer_question`（`:233`）、`compare_companies`（`:254`）、`list_knowledge_base`（`:265`）、`recall_memory`（`:270`）、`read_skill`（`:286`）、`knowledge_health`（`:296`）。
- `required` 只出现在 `search_reports`（`:228`）、`answer_question`（`:249`）、`compare_companies`（`:259`）、`read_skill`（`:291`）；`list_knowledge_base` 是空 `properties`（`:266`），`recall_memory` 的 `query`/`top_k`/`msg_id` 全部可选（`:275–282`，因为回溯场景不需要 query），`knowledge_health` 只有可选的 `max_chunks`（`:298–301`），三者都不写 `required`。
- `search_reports` 的 description 是「向量 + BM25 + RRF 融合…（不重排，快）」（`:217–220`），与 `:68–70` 的 `llm_reranking=False` 一致（见 §6.6 的修复记录）。
- `recall_memory` 的 description（`:271–274`）明确写了「也可传 msg_id 按编号回溯本轮会话的原文。摘要里出现的 msg-NNN 编号可用它取回原话核对」，这是让模型主动回溯编号的唯一提示，改描述时别丢。
- `read_skill` 的 description（`:287`）写「用户问题与某条方法描述相符时先用它取步骤」，与 `render_skills_block` 的前缀指令（`src/finproof/memory/skill.py:170–173`）配合；两处任意一处被删，模型都可能不再主动读方法。

## 3. 数据流（真实一轮）

五条开发期实测（2026-11-30，`python main.py agent ...`，模型 `qwen-plus`）：

| 问题 | 工具调用 | 关键耗时 | 结果 |
|---|---|---|---|
| 知识库里有哪些公司？各有几份报告？ | `list_knowledge_base` ×1 | 整轮 2.9 s | 中芯国际 1 家公司 / 9 份报告 / 377 个分块 |
| 中芯国际2024年营业收入是多少？ | `search_reports` ×1 | — | 577.96 亿元，引用华泰 p9 / 中原 p2 |
| 中芯国际2024年毛利率是多少？ | `search_reports` + `answer_question` | search 0.31 s，answer_question 74.86 s | 18.6%（全年口径） |
| 方法库演示：按已沉淀的三步法核对毛利率 | `read_skill` + `search_reports` + `answer_question` | read 0.0 s，search 0.29 s，answer_question 81.51 s | 先取步骤，再按步骤检索与作答 |
| 知识库体检（`knowledge_health(4)`） | `knowledge_health` ×1 | 多次串行 LLM（未单独计时） | overall 0.573 / 一般 / 覆盖率 0.42 / 时效 0.35 / 一致性 1.0 / 2 条建议 |

第三行正是设计意图的验证：`search_reports` 拿到的片段可能只覆盖单季口径 → 模型按 `SYSTEM_PROMPT` 规则 5 改用 `answer_question` 走完整流水线 → 得到全年 18.6%（与库内东方证券表 `2024A 毛利率 18.6%` 一致）。

第四行是方法库的端到端验证：system prompt 的方法清单命中后，模型第一步就调 `read_skill({"name": "skill-demo-1130-2212"})`，拿到步骤后才 `search_reports`/`answer_question`；读文件本身几乎不耗时。

一次 `list_knowledge_base` 在 `_trace` 里的形状（`preview` 截断到 400 字符，`seconds` 是工具自身耗时）：

```text
{"tool": "list_knowledge_base", "args": {}, "seconds": <float>, "preview": "{\n  \"databases\": {...}, ..."}
```

完整链路：

```
planner 组装 tools（planner.py:107–109）
  → 模型返回 tool_calls（planner.py:127）
  → tool_map["search_reports"](**{"query": "...", "company": "中芯国际"})（planner.py:163）
  → search_reports：推断公司 → 夹 top_k → HybridRetriever（retrieval/hybrid.py:406）
  → {company, query, hits}（≤5 条）→ _dump 序列化 + 截断
  → wrap 计时并写 _trace → 字符串回填 role="tool"（planner.py:174）
  → 模型基于片段决定继续调 answer_question，或调 recall_memory(msg_id="msg-003") 核对原话
  → 若 system prompt 有方法清单，也可能先调 read_skill(name) 取步骤
```

## 4. 依赖与配置（内部模块 / 第三方 / 环境变量 / 路径）

- **模块级依赖**：只有 `json` / `time` / `dataclasses` / `pathlib` / `typing`（`:10–14`）。重依赖全部函数内懒加载，`import agent.tools` 不会拉起 FAISS 或 openai。
- **内部符号**：
  - `retrieval.hybrid.HybridRetriever`（`:60`；真实签名 `src/finproof/retrieval/hybrid.py:352–360`：`vector_db_dir, documents_dir, bm25_db_dir=None, use_bm25_db=False, llm_reranking=True, use_doc2query=False`）
  - `pipeline.answer_single_question`（`:112`、`:123` → `src/finproof/pipeline.py:638`）
  - `pipeline.check_databases`（`:133` → `src/finproof/pipeline.py:473`）
  - `knowledge.health.load_chunks` / `KnowledgeBaseHealthChecker`（`:185` → `src/finproof/knowledge/health.py:73`、`src/finproof/knowledge/health.py:104`；报告结构 `src/finproof/knowledge/health.py:241–264`）
  - `memory.store.search`（`:150` → `src/finproof/memory/long_term.py:243` / `src/finproof/memory/long_term.py:376`）、`memory.get_message`（`:146` → `src/finproof/memory/manager.py:238`）
  - `memory.skill.load_skill`（`:169` → `src/finproof/memory/skill.py:114`）
- **未直接读环境变量**；`DASHSCOPE_API_KEY`（embedding 与 `answer_question` 的生成，`src/finproof/retrieval/hybrid.py:167–169`）、`ES_URL` / `FINPROOF_MEMORY_INDEX`（`src/finproof/memory/long_term.py:29–30`）都经下游生效。
- **路径**：`data/stock_data/databases/{company_documents,chunked_reports,vector_dbs,bm25_dbs}`，全部经 `pipeline.paths` 取；本文件在 `:76`、`:136` 用 `company_documents_dir` 拼 `*.json`；`read_skill` 走 `src/finproof/memory/skill.py` 的默认目录 `data/stock_data/skills`（无参数可改）。
- **可调项**：`top_k`（1–10，`:95`）、`recall_memory.top_k`（1–8，`:150`）、`max_chunks`（`:184`）、`MAX_TOOL_CHARS`（`:16`，全局，影响所有工具）。

## 5. 调用关系

| 调用方 | 位置 | 方式 |
|---|---|---|
| `FinancialAgent.run` | `src/finproof/agent/planner.py:106` | `self.toolbox.set_session(session_id)`，先于任何工具调用 |
| `FinancialAgent.run` | `src/finproof/agent/planner.py:107–108` | `self.toolbox.specs()` → `as_openai_schema()` |
| `FinancialAgent.run` | `src/finproof/agent/planner.py:156–174` | `tool_map[name](**args)`，结果回填 `role="tool"` |
| `Pipeline.ask_agent` | `src/finproof/pipeline.py:612` | 构造 `HybridAgent(...)` → `FinancialAgent`，间接持有 `ToolBox` |
| CLI `agent` 命令 | `src/finproof/cli.py:527–574` | `pipeline.ask_agent(..., on_step=show)`（`src/finproof/cli.py:553–556`）；`show` 定义在 `542–550`（每步打印工具名/参数/耗时 + 结果前 300 字）；`trace` 见 `src/finproof/cli.py:560–566` |
| Streamlit | `app_streamlit.py:151` | `use_agent` 模式下把 trace 写进 status 再 `render_answer` |
| 包导出 | `src/finproof/agent/__init__.py:10` | `from agent.tools import ToolBox, ToolSpec`，`__all__` 见 `12` |

工具内部的下游：`retriever` → `src/finproof/retrieval/hybrid.py:406`；`list_knowledge_base` → `src/finproof/pipeline.py:473`；`knowledge_health` → `src/finproof/knowledge/health.py:241`；`recall_memory` → `src/finproof/memory/long_term.py:243/376`、`src/finproof/memory/manager.py:238`；`read_skill` → `src/finproof/memory/skill.py:114`。

## 6. 注意事项 / 坑

**已修（保留教训，改代码时别回退）**

1. **构造 `HybridRetriever` 时传了不存在的参数**：第一版传 `reranking_model=` / `api_provider=`，直接 `AttributeError`。现在只传 `vector_db_dir` / `documents_dir`（`company_documents_dir`）/ `bm25_db_dir` / `use_bm25_db` / `llm_reranking` / `use_doc2query`（`:63–72`），与 `src/finproof/retrieval/hybrid.py:352–360` 一一对应。加参数前先看构造函数签名。
2. **工具报错后模型用训练记忆编造**（典型：「2024 年报尚未发布」）：现在两层防线——`SYSTEM_PROMPT` 规则 6 禁止用训练记忆（`src/finproof/agent/planner.py:29`），以及 `planner.py:175–184` 在结果含 `"error"` 时追加 system 提醒「修正参数重试一次…否则回答知识库检索失败，不得使用模型自身记忆作答」。本文件只负责把异常变成 `{"error": ...}`，纠偏逻辑不在工具里。
3. **长期记忆把错误答案带回下一轮**：`planner._system_messages` 给记忆块加了「它是『过去说过的话』，不是知识库事实」的标注（`src/finproof/agent/planner.py:84–95`，措辞在 `89–91`），并清理了测试会话；但失败轮仍会被 `record_turn` 写入（见 `docs/src/agent/planner.md` §6.9）。
4. **第一版 `search_reports` 开着 LLM 重排，单次 77 秒**：关掉后（`:68–70`）回到 0.3 秒级。原因见 §2.4——重排是串行单条调用，28 条候选不可并行。
5. **`knowledge_health` 曾恒失败（两处 bug 叠加，已修）**：旧实现读不存在的 `self.pipeline.paths.chunked_reports_path`，必然 `AttributeError`；键名也写成 `overall` / `coverage` / `freshness` / `consistency`，与报告结构对不上，字段全是 `None`。修法：路径改 `self.pipeline.paths.documents_dir`（`:187`），取值改 `overall_health_score`、`missing_knowledge.coverage_score`、`outdated_knowledge.freshness_score`、`conflicting_knowledge.consistency_score`、`recommendations`（`:191–197`）。`knowledge_health(4)` 实测返回 0.573 / 一般 / 覆盖率 0.42 / 时效 0.35 / 一致性 1.0 / 2 条建议。
6. **`search_reports` 的 description 与实际行为不符（已修）**：旧描述写「LLM 重排」，而 `:68–70` 早已关闭，模型可能误以为拿到的是重排后的页码优先级。现描述为「向量 + BM25 + RRF 融合…（不重排，快）」（`:217–220`），矛盾已消除。

**仍存在**

7. **`top_k ≥ 6` 触发 6000 字符截断**：`search_reports` 的 description 允许 `top_k` 到 10（`:226`），但 6 条 ×（约 900 字正文 + JSON 结构）就可能超限，结果变成非 JSON 文本。要么把上限降到 5，要么把 `text` 再裁短。
8. **`_record` 的 `preview` 只有 400 字符**：排障时看不到完整工具输出；完整结果在 planner 的 `steps[*].result` 里（≤6000 字符/条），两者要分开看。
9. **`recall_memory` 的关键词召回不按会话过滤**（`:150`）：其它会话（包括测试会话）聊过的内容会被召回，且 `max_steps` 内没有「清空记忆」的工具。要隔离必须换 `session_id` 或换后端；`msg_id` 回溯（`:146`）则相反，只查当前 `session_id`。
10. **`_pick_company` 只认第一个公司**：`sorted()` 顺序下「A 公司」永远先于「A 公司B」，多公司问题会被静默降级成单公司检索；对比类问题必须用 `compare_companies`。
11. **`knowledge_health` 的抽样不是随机、且很慢**：`[:max_chunks]` 取的是 `load_chunks` 按文件名字典序返回后的前 N 块（`src/finproof/knowledge/health.py:73`），体检结论只代表排序靠前的几份报告；每次调用还要跑 3 段串行 LLM，不适合放进常规问答循环。
12. **`msg_id` 可能为空串**：ES 老索引没有 `msg_id` 字段（mapping 升级后需重建索引才会写入），SQLite 升级前写入的行也没有 `memory_ids` 旁表记录；此时 hits 里的 `msg_id` 是 `""`（`:156`），模型若据此「回溯」只会在 `:147–148` 拿到「没有编号」的错误。排查时先看 `python main.py memory show <session>` 的【原文编号】。
13. **`recall_memory` 的 schema 全可选**（`:275–282`）：`query` 与 `msg_id` 都不填时，`:150` 会拿空串去检索，多半回空 hits；这是为了「按编号回溯可省 query」做的让步，代价是模型可能两个都不填。
14. **`read_skill` 的错误提示指向不存在的工具**：`:174` 的 `"hint": "可用 list_skills 查看已有方法"`——`list_skills` 是 `src/finproof/memory/skill.py` 的模块函数，没有注册成 agent 工具。模型拿到这个提示也无法列目录，只能在下一轮重新猜名字或放弃。要修就把提示改成「请让用户运行 `python main.py skill list`」或新增一个 `list_skills` 工具。
15. **`read_skill` 不返回标题**：`:175–182` 只回 `name` / `description` / `steps` / `source_session`，没有 `title`。模型在 system prompt 里见过标题，但工具结果里没有；若后续要让模型「按标题引用方法」，需要补字段。
16. **`read_skill` 只捕 `ValueError`**：文件存在但读不了（权限、磁盘错误）会抛 `OSError`，被 `wrap` 的通用分支兜成 `{"error": "OSError: ..."}`，提示里没有「方法不存在」的语义。排障时先区分是「文件缺失」还是「文件读失败」。

## 7. 最小使用示例

```python
from pathlib import Path

from finproof.agent import ToolBox
from finproof.pipeline import Pipeline, configs
from finproof.memory import MemoryManager

pipeline = Pipeline(Path("data/stock_data"), run_config=configs["max"])  # max：use_bm25_db=True
memory = MemoryManager(prefer="auto")
box = ToolBox(pipeline, memory=memory)
box.set_session("demo")                        # 不调则按 "default" 会话回溯

print(box.companies())                         # ['中芯国际']
print(box.list_knowledge_base()[:200])         # databases + 每公司 chunks / reports
print(box.search_reports("2024年营业收入", top_k=3)[:300])
print(box.read_skill("skill-demo-1130-2212")[:300])   # 名称/说明/步骤/来源会话

specs = box.specs()
print([s.name for s in specs])                 # 7 个工具，read_skill 在 knowledge_health 之前
print(specs[0].as_openai_schema()["function"]["name"])   # search_reports

memory.close()
```

`specs()` 返回的 `func` 已经包了 `wrap`，直接调用同样会写 `_trace` 并吞异常——适合做冒烟测试：

```python
print(box.specs()[1].func(question="中芯国际2024年毛利率是多少？")[:200])
print(box.specs()[4].func(msg_id="msg-002")[:300])       # 按编号回溯原话
print(box.specs()[5].func(name="skill-demo-1130-2212")[:300])  # 读方法步骤
```

CLI 等价入口：

```bash
python main.py agent "知识库里有哪些公司？各有几份报告？" --session demo --max-steps 6
python main.py agent "中芯国际2024年毛利率是多少？" --session demo --memory-backend sqlite
python main.py skill list                     # 看有哪些方法（read_skill 的 name 从这里来）
python main.py skill show skill-demo-1130-2212
python main.py memory show demo               # 看摘要与【原文编号】
python main.py memory msg demo msg-002        # 按编号取回完整原话
```

> 复现提示：`search_reports` / `answer_question` 依赖 `data/stock_data/databases/` 的当前产物与 `DASHSCOPE_API_KEY`；`read_skill` 只依赖 `data/stock_data/skills/` 下的文件，不需要 LLM。换索引或换模型耗时会变，但「先 `search_reports`、不够再 `answer_question`、需要核对原话再 `recall_memory(msg_id=...)`、有匹配方法先 `read_skill`」的链路不变。
