# cli.py 分析报告

> 面向：要新增/修改命令行入口、或排查「某个命令为什么这样调流水线」「记忆归档/方法库怎么从命令行看」的开发者。
> 覆盖：`src/finproof/cli.py`（578 行）以及它调用的 `Pipeline` / `ChunkVersionManager` / `MemoryManager` / `skill` / 运维与评估模块。
> 最后更新：2026-11-30（新增 `skill` 命令组；`memory` / `chat` / `agent` 等行号随源码同步）

## 0. 一句话定位

Click 命令层：把 **16 个顶层入口（12 个根命令 + 4 个命令组，组下共 10 个子命令）** 翻译成 `Pipeline` / `ChunkVersionManager` / `MemoryManager` / `skill` 的方法调用，
**自身不含业务逻辑**，只负责参数解析、`RunConfig` 覆写、结果打印。

```
python main.py <command> [options]
   └─ main.py（15 行薄壳：把 src/ 注入 sys.path）
        └─ cli.py:cli (20)                     Click Group
             ├─ 数据准备：download-models (25) / export-markdown (56)
             ├─ parse-pdfs (31)                Pipeline.parse_pdf_reports
             ├─ serialize-tables (46) / process-reports (103) / build-bm25 (193)
             ├─ process-questions (118)        Pipeline.process_questions
             ├─ 运维类：doc2query (75) / distill-dialogue (141) / health-check (163)
             ├─ chat (425)                     Pipeline.answer_conversation（分级记忆）
             ├─ agent (527)                    Pipeline.ask_agent（三层混合智能体）
             ├─ kb-version 组 (204)：create (210) / list (232) / compare (249)
             ├─ skill 组 (294)：distill (299) / list (331) / show (346)
             ├─ memory 组 (366)：show (371) / msg (403)
             └─ eval 组 (476)：build (481) / run (494)
```

## 1. 模块职责

**是什么**
- 唯一的命令行入口；除 `skill` / `memory` / `eval` 走各自模块外，所有命令都以 `_data_root()`（12–18）为数据根（`data/stock_data`）。
- 通过 `dataclasses.replace` 对预设 `RunConfig` 做「不改全局状态」的覆写（`--model` / `--doc2query` / `--dialogue-knowledge`）。
- 参数校验与友好报错（未建分块、问题文件缺失、记忆编号不存在、skill 提炼不合规都用 `ClickException`）。
- **不是**：不含检索、解析、分块、提炼算法；不写业务文件（产物由 `Pipeline` / 各模块负责）；不含记忆、方法库与评估逻辑。

| 符号 | 行号 | 职责 |
|---|---|---|
| `_data_root()` | 12–18 | 返回 `data/stock_data`，规避 `Path.cwd()` 依赖 |
| `cli()` | 20–23 | Click 根分组 |
| `download_models()` | 25–29 | 下载 Docling 模型（仅 `--parser docling` 需要） |
| `parse_pdfs()` | 31–44 | PDF → Markdown，`--parser mineru\|docling` |
| `serialize_tables()` | 46–54 | Docling 通道的表格 LLM 序列化 |
| `export_markdown()` | 56–73 | 单份/全部 PDF 走 MinerU 导出（命令名 `export-markdown`） |
| `doc2query()` | 75–101 | 为分块生成检索问题并写回（命令名 `doc2query`） |
| `process_reports()` | 103–116 | 分块 + 建库 |
| `process_questions()` | 118–138 | 问答主命令 |
| `distill_dialogue()` | 141–160 | 对话知识沉淀（命令名 `distill-dialogue`） |
| `health_check()` | 163–190 | 知识库健康度检查（命令名 `health-check`） |
| `build_bm25()` | 193–202 | 只重建 BM25（命令名 `build-bm25`） |
| `kb_version()` | 204–207 | 切片版本分组 |
| `kb_version_create()` | 210–229 | 创建版本快照 |
| `kb_version_list()` | 232–246 | 列举版本 |
| `kb_version_compare()` | 249–288 | A/B 对比 |
| `skill_group()` | 294–296 | 方法库分组（组名 `skill`） |
| `skill_distill()` | 299–328 | `skill distill <session>`：从归档提炼 `SKILL.md` |
| `skill_list()` | 331–343 | `skill list`：列出已沉淀方法 |
| `skill_show()` | 346–360 | `skill show <name>`：打印完整步骤与来源编号 |
| `memory_group()` | 366–368 | 记忆归档分组（组名 `memory`） |
| `memory_show()` | 371–400 | `memory show <session>`：摘要 + 编号 + 窗口内外消息 |
| `memory_msg()` | 403–419 | `memory msg <session> <msg_id>`：按编号回溯原文 |
| `chat()` | 425–470 | 交互式多轮问答（短期窗口 + 长期记忆） |
| `eval_group()` | 476–478 | 检索效果评估分组 |
| `eval_build()` | 481–491 | 从 Doc2Query 问题构建评测集 |
| `eval_run()` | 494–524 | 在评测集上跑配置对比 |
| `agent_cmd()` | 527–574 | Agent 模式提问（命令名 `agent`） |

## 2. 关键实现

### 2.1 路径引导在 `main.py`，不在本模块

根目录 `main.py` 只有 15 行、逻辑 3 行：`sys.path.insert(0, ROOT/"src")`（`main.py:10`）后 `from cli import cli`（`main.py:12`），
`__main__` 里调用 `cli()`（`main.py:14–15`）。这样无论从哪个工作目录执行 `python main.py`，都能导入 `src` 目录（src-layout）。

```python
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from finproof.cli import cli
```

### 2.2 配置覆写一律用 `replace`

```python
if doc2query:                                                    # process-reports, 111–112
    run_config = replace(run_config, use_bm25_db=True, use_doc2query=True)
```

`process_questions`（118–138）再叠三层：`--model`（128–129）、`--doc2query`（130–131）、`--dialogue-knowledge`（132–133）；
`build_bm25`（199）则从 `preprocess_configs` 副本改 `use_bm25_db` / `use_doc2query`。
`configs` / `preprocess_configs` 是模块级共享 `RunConfig` 实例（`src/finproof/pipeline.py`），直接改字段会污染同进程内其他命令，所以统一 `replace` 出副本。

### 2.3 `kb-version compare` 的两种检索模式

`--mode bm25`（默认）只用 BM25；`--mode hybrid`（`256–257`）用 `HybridRetriever(..., llm_reranking=False)`
**显式关闭 LLM 重排**——重排有随机性，会污染「切分参数差异」的归因；hybrid 还要求版本带向量库（`257` 的 help 明写）。
`--skip-retrieval`（255）只比统计；问题文件默认 `_data_root()/questions.json`（265）。

### 2.4 `skill` 组：`distill` / `list` / `show`

三个子命令都延迟导入 `memory.skill`（307–308、334、350），CLI 启动时不会拉起 `llm.client` / dashscope。

**`skill distill <session_id> [--name] [--model] [--backend] [--force]`（299–328）**

- 299–304 定义参数：`session_id` 位置参数；`--name` 目录名（缺省由标题生成 slug）；`--model` 提炼模型（缺省 `DASHSCOPE_CHAT_MODEL` / `qwen-plus`）；`--backend auto|es|sqlite`；`--force` 同名覆盖。
- 310 `MemoryManager(prefer=backend)`；312 `manager.session(session_id)`；313–314 归档为空直接 `ClickException`（没有任何消息，无从提炼）。
- 315 打印 `读取归档 N 条消息（已折叠 K 条）`——`K` 是 `session.covered`，不是 `archive` 长度。
- 317–319 调 `distill_skill(session_id, manager=manager, model=model, name=name, force=force)`；`min_turns` 用默认 2，CLI 不暴露。
- 320–321 捕获 `ValueError`（说明为空/超 120 字、步骤不在 3–5 条、模型没返回 JSON）与 `FileExistsError`（同名且未 `--force`），统一转 `ClickException`，退出码非 0。
- 322–326 打印 skill 名称、说明、编号步骤和文件路径；路径文案固定为 `data/stock_data/skills/<name>/SKILL.md`（CLI 没有 `--directory` 选项，实际也只会写默认目录）。
- 327–328 `finally` 里 `manager.close()`，异常退出也会释放记忆后端。

**`skill list`（331–343）**

- 334 延迟导入 `list_skills`；336 读默认目录；337–339 空目录提示「先用 skill distill」并返回。
- 341–343 每条打印 `名称（标题）：说明` 与 `N 步 · 来源会话 …`；标题为空时省略括号。
- 列表顺序来自 `list_skills()` 的 `created_at` 倒序，但该字段加载时被重置为当前时间，顺序并不可靠（见 `docs/src/memory/skill.md` §6）。

**`skill show <name>`（346–360）**

- 353 `load_skill(name)`；354–355 文件缺失/格式坏抛 `ClickException`。
- 356 打印名称与说明；357–358 打印编号步骤；359–360 有来源编号时打印 `原文编号：msg-001、msg-002…`。

> `--backend` 只影响 `MemoryManager` 的长期记忆后端；`distill` 读的是短期会话 JSON 的 `archive`，与 ES/SQLite 里存了什么无关。

### 2.5 `memory` 组：`show` 与 `msg`

两个子命令都延迟导入 `MemoryManager`（377、409），在 `finally` 里 `manager.close()`（400、419），报错也会把短期记忆落盘。

**`memory show <session_id> [--backend auto|es|sqlite] [--full]`（371–400）**

- 379 `MemoryManager(prefer=backend)`：`auto` 会探活 ES，不通则打印降级提示并落到 SQLite。
- 382–384 先打一行概览：`归档 N 条 / 窗口 M 条 / 已折叠 K 条`（`len(session.archive)` / `len(session.recent())` / `session.covered`）——三个数各有含义，别再拿「归档 − 窗口」当已折叠数。
- 385–389 有摘要时打 `【早期会话摘要】` + 正文 + `【原文编号】`（`session.source_ids()`，窗口外**已折叠**的编号，最多 12 个 + 「等 N 条」）；
  390–391 无摘要时提示「窗口还没溢出」。
- 392–394 打窗口内消息，每条 `[msg-00N] 用户/助手：正文[:200]`。
- 395–398 `--full` 才打印 `【归档原文（窗口外）】`，取 `session.archive[:session.covered]`，同样截断到 200 字符。

**`memory msg <session_id> <msg_id> [--backend ...]`（403–419）**

- 413 `manager.get_message(...)` 取单条；414–415 编号不存在抛 `ClickException`（`会话 {session_id} 中不存在编号 {msg_id}`）。
- 416–417 打 `[msg_id] role` 两行（第二行是**完整原文**，不截断）——这是核对摘要结论的唯一入口。

### 2.6 `chat`：交互式多轮

426–433 的选项把记忆参数直接透传：`--session`（记忆隔离）、`--max-turns 8`（**消息条数**，用户+助手各算 1）、`--max-tokens 1500`、
`--long-term-k 3`、`--memory-backend`、`--no-summary`（关掉 LLM 摘要，退回抽取式）。
438–444 构造 `MemoryManager`；445 用 `configs['max']`（`use_bm25_db=True`，真混合检索）建 `Pipeline`。
451–467 是读入循环：空行跳过、`exit/quit/q` 退出（456–457）、`pipeline.answer_conversation(...)`（458）、
打完答案与引用（459–462）后打 `[记忆] 窗口 / 已折叠 / 注入 token（朴素全量约 …）`（463–467）；
`finally` 里 `memory.stats()` + `close()`（468–470）。

### 2.7 `agent`：三层混合智能体

529–534 选项：`--session`（默认 `agent-cli`）、`--model`（默认读 `DASHSCOPE_AGENT_MODEL` 或 `qwen-plus`）、`--max-steps 6`、
`--memory-backend`、`--mode auto|reactive|deliberative`。
539–540 构造 `MemoryManager` 与 `configs['max']` 的 `Pipeline`；542–550 定义 `show(step)`：每步实时打印
`[步骤 N] tool({args})  X.XXs` 与结果前 300 字（`550` 的 `result[:300]`）。
553–556 调 `pipeline.ask_agent(..., on_step=show)`（`src/finproof/pipeline.py:612`；`on_step` 形参在 `620`，
内部 `agent.run(..., on_step=on_step)` 在 `636`；`HybridAgent.run` 见 `src/finproof/agent/graph.py:253`，形参 `258`、存入 `_on_step` `262`）。
559 打最终答案；560–566 打 `trace`（层名 / 节点 / 说明 / 秒数）；567–571 打一行汇总（模型、`processing_mode`/`query_type`、工具调用次数、耗时）；
572–574 有记忆统计时再打 `[记忆] {...}`。

> `on_step` 有两条触发路径：反应式节点把 `_on_step` 传给 `FinancialAgent.run`（`src/finproof/agent/graph.py:139`）；深思熟虑路径在每个子任务完成后
> 额外回调一次，`tool` 形如 `"子任务 1/3"`（`src/finproof/agent/graph.py:183–192`，步骤号为 `len(steps)+1`）。所以 `--mode deliberative` 下会先看到
> 若干条「子任务」步骤，步骤号与最终 `steps` 数组下标不一定对齐。

## 3. 数据流

```
参数解析 → _data_root() → configs[config] / preprocess_configs[config] → replace(...) → Pipeline(root, run_config)
                                                               ├─ parse_pdf_reports()
                                                               ├─ process_parsed_reports()
                                                               ├─ process_questions()
                                                               └─ answer_conversation(question, session_id, memory) → answer["memory"]
skill 组：MemoryManager(prefer) → session(id).archive → distill_skill(...) → data/stock_data/skills/<slug>/SKILL.md
          list_skills() → 打印清单；load_skill(name) → 打印步骤与来源编号
memory 组：MemoryManager(prefer) → session(id) → summary / source_ids() / recent() / archive[:covered]
                               └→ get_message(session, msg_id) → {msg_id, role, text, ...}
agent：ask_agent(question, session_id, model, max_steps, memory, mode, on_step) → HybridAgent.run → {final_answer, trace, steps, memory}
```

## 4. 依赖与配置

- 第三方：`click`、`dataclasses.replace`、`pathlib.Path`、`json`（1；546 的 `json.dumps` 供 `show` 打印工具参数，已随 `on_step` 接通）、`pyprojroot.here`（6）。
- 项目内（模块级，7–9）：`pipeline`（`Pipeline` / `RunConfig` / `configs` / `preprocess_configs`）、
  `chunking.doc2query.augment_reports_dir`、`knowledge.versioning.ChunkVersionManager`。
- 延迟导入，避免 CLI 启动就拉起重依赖：`knowledge.distillation`（147）、`knowledge.health`（171）、
  `memory.MemoryManager`（377、409、436、537）、`memory.skill`（307–308、334、350）、
  `evaluation`（487、502、504）、`agent`（在 `pipeline.ask_agent` 内）。
- 环境变量：间接依赖 `MINERU_API_KEY` / `DASHSCOPE_API_KEY` / `ES_URL` / `FINPROOF_MEMORY_INDEX`（由下游模块读取）。
- 路径：`_data_root()`（12–18）固定 `here()/"data"/"stock_data"`；`skill` 的产物默认在 `data/stock_data/skills/`（`src/finproof/memory/skill.py:29`）；`eval` 的评测集默认取 `evaluation` 目录下最新 `eval_set_*.json`（509–512）。

## 5. 调用关系

- 被调用：`main.py`（唯一入口）、`pyproject.toml` 的 `finproof = "cli:cli"` 控制台脚本（23–24）。
- 调用：见上表；每个命令 5–50 行，最多 3 层。
- `chat` / `agent` 都自建 `MemoryManager` 并传给 `Pipeline`；`memory show/msg` 直接读会话 JSON，不建 `Pipeline`（因此不需要 API Key）；
  `skill distill` 需要 `MemoryManager` 读归档，但只有 `distill_skill` 会调 LLM（需要 `DASHSCOPE_API_KEY`），`skill list/show` 只读文件。

## 6. 注意事项 / 坑

1. **命令名与函数名不一致**：`export-markdown`→`export_markdown`、`distill-dialogue`→`distill_dialogue`、`health-check`→`health_check`、
   `build-bm25`→`build_bm25`、`kb-version`→`kb_version`、`skill`→`skill_group`、`memory`→`memory_group`、`agent`→`agent_cmd`；改名时装饰器与函数两处都要动。
2. `distill_dialogue` / `health_check` / `skill_*` / `memory_*` / `eval_*` 用**函数内延迟导入**（147、171、307–308、334、350、377、409、436、487、502、504、537），
   避免 CLI 启动就加载 dashscope / faiss / ES 客户端；新增命令建议沿用。`health_check` 还在 170 重复 `import json`（模块级 1 已有）。
3. `parse_pdfs` 的 `--chunk-size`（34）是「每个 worker 处理几个 PDF」，**不是分块大小**，真正的分块参数在 `kb-version create --chunk-size`（212）。
4. `process-questions` 的 `--force` 只影响数据库重建，不影响答案文件是否覆盖。
5. 所有根命令都从 `_data_root()` 取路径，不从 cwd 取；换数据集要改这个函数或 `PipelineConfig`。
6. `memory show` 的两个截断：窗口内（394）与 `--full` 的归档（398）都是 `text[:200]`；`--full` 只打 `archive[:covered]`——
   **已折叠**的早期原文才在范围内，`covered` 之后、窗口之前的「未折叠早期消息」没有任何命令能整段列出，只能 `memory msg` 逐条取。
7. **`show()` 只打结果前 300 字**（550）：实时输出用于看路径，完整结果仍在 `steps[*].result`（单条最多 6000 字符）；
   `--mode deliberative` 下每个子任务各回调一次（`src/finproof/agent/graph.py:183–192`），步骤会以「子任务 i/N」出现，别拿它和 `steps` 下标对齐。
8. `chat --max-turns 8` 是**消息条数**不是轮数（一问一答占 2 条），`--max-tokens 1500` 是窗口预算；两者都直接进 `ShortTermMemory`。
9. `memory` / `chat` / `agent` 的 `--memory-backend auto` 都会先探活 ES（`src/finproof/memory/manager.py:51`），
   ES 不通时打印降级提示；脚本化场景建议显式 `--memory-backend sqlite`，避免多余的两秒探活与提示。
10. `kb-version compare --mode hybrid`（256–257）要求版本目录里已有向量库，否则 `ChunkVersionManager` 侧会报错。
11. `skill distill` 只吃**会话归档**：会话不存在/归档为空会直接报错；提炼完不会自动删原会话，也不会写回记忆。同名重跑必须显式 `--force`，否则 `FileExistsError` 被转成 `ClickException`。
12. `skill distill` 的 `--name` 不做 slug 校验，直接当目录名；传 `../x` 之类的值会写到默认目录之外（`Path` 拼接所致）。正常用标题/`--name foo` 即可，别从不可信输入取值。
13. `skill list` 的排序不是真实创建时间：`load_skill()` 没有恢复 frontmatter 的 `created`，详见 `docs/src/memory/skill.md` §6。

## 7. 最小使用示例

```bash
python main.py --help
python main.py parse-pdfs --parser mineru
python main.py process-reports --config no_ser_tab --doc2query
python main.py process-questions --config max --model qwen-plus
python main.py kb-version compare v30_5 v60_10 --mode hybrid

# 方法库：从已结束会话提炼，再列出/查看
python main.py skill distill skill-demo --name gross-margin-check
python main.py skill distill skill-demo --force          # 同名覆盖（slug 由标题生成）
python main.py skill list
python main.py skill show gross-margin-check

# 分级记忆：多轮对话后查看归档、回溯某条原文
python main.py chat --session demo --max-turns 8 --memory-backend sqlite
python main.py memory show demo                       # 摘要 + 原文编号 + 窗口内消息
python main.py memory show demo --full --backend sqlite   # 追加窗口外已折叠原文（每条截 200 字）
python main.py memory msg demo msg-002                # 按编号取回完整原话

# Agent 与评估
python main.py agent "中芯国际2024年毛利率是多少？" --session demo --mode auto
# --trace：把本次调用上报 LangSmith Tracing（只要求 LANGSMITH_API_KEY）
python main.py agent "中芯国际2024年营业收入是多少？" --mode reactive --trace
python main.py eval build --sample 150
python main.py eval run --config bm25 --config hybrid
# 显式 --langsmith 即视为要上传：只需 LANGSMITH_API_KEY（不需要 LANGCHAIN_TRACING_V2）
python main.py eval run --eval-set data/stock_data/evaluation/eval_set_40.json --langsmith
# --ls-experiment：每个配置各建一个 LangSmith Experiment（产生 runs + hit@k/mrr feedback，仪表板才有图）
python main.py eval run --eval-set data/stock_data/evaluation/eval_set_40.json \
    --config bm25 --config hybrid_doc2query --ls-experiment
```

`skill list` 的典型输出：

```text
- gross-margin-check（财报毛利率核对三步法）：用于核对公司财报毛利率的标准化流程。
    3 步 · 来源会话 skill-demo
```

`memory show` 的典型输出（行号对应实现见 §2.5）：

```text
会话 demo
归档 12 条 / 窗口 6 条 / 已折叠 6 条

【早期会话摘要】
...（LLM 增量摘要，含 msg-001 等编号）

【原文编号】
msg-001、msg-002、msg-003、msg-004、msg-005、msg-006

【窗口内对话】
[msg-013] 用户：...
[msg-014] 助手：...
```

`memory msg` 只打两行：`[msg-002] assistant` 和完整正文（416–417）。
