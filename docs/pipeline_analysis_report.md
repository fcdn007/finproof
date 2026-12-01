# pipeline.py 分析报告 · 快速上手指南

> 面向：需要快速理解本项目「PDF 年报 → RAG 问答」流水线、并能动手运行/修改的开发者。
> 覆盖：`finproof/pipeline.py`（主调度器，**714 行**）及其调用的上下游模块、CLI、配置、数据流、密钥依赖，以及 review 发现的缺陷与当前修复状态（见 §6）。
> 最后更新：2026-11-30，新增**方法库（Skill）**：会话结束后把历史提炼成可复用的 `SKILL.md`（具体数值改写为占位符，步骤 3–5 条），agent 通过 `read_skill` 复用，见 §6.29；记忆升级为**带原文编号的摘要**（参考 `reference/Agent记忆怎样形成/05_summary_with_sources.py`：摘要只当索引、`msg-NNN` 可回溯归档原文，见 §6.28）；此前已完成三层混合智能体（§6.26 / §6.27）、目录重构、切片版本 A/B 对比、分级记忆与自动化评估。

---

## 0. 项目定位（一句话）

一个面向 A 股年报的 **RAG 问答系统**：输入「PDF 年报 + 问题清单」，输出「带引用（页码 + 来源 sha1）的结构化答案 JSON」。
代码源自 RAG Challenge 获胜方案（Ilya Abdullin），被改造成中芯国际场景（`data/stock_data/`）。

整体链路（当前为一**家公司一个库**架构）：

```
PDF 年报
  └─① 解析成文本 ──┬─ 路径A MinerU 云端解析（**默认**；本地 PDF 直传，官方上限 200 页，超限本地拆分）
                   │      → debug_data/03_reports_markdown/*.md（含 `# Page N` 页码标记）
                   └─ 路径B Docling 本地解析（`--parser docling`）
                          → 01_parsed_reports/*.json → export_parsed_reports_to_markdown()
  └─② 文本分块     → databases/chunked_reports/*.json（按报告，metainfo 带 sha1/company_name）
  └─③ 建库（按公司合并）→ vector_dbs/{公司}.faiss + company_documents/{公司}.json + bm25_dbs/{公司}.pkl
  └─④ 检索 + LLM   → answers*.json（向量 + BM25 混合 RRF + LLM 重排，引用带来源 sha1）
```

---

## 1. pipeline.py 是什么、不是什么

- **是什么**：一个「路径 + 参数 + 阶段调度」的编排层。它不实现任何算法，只把 `finproof/` 下各模块按顺序串起来。
- **不是**：不包含解析/分块/向量化/问答的具体逻辑，那些分别在 `pdf_parsing.py`、`text_splitter.py`、`ingestion.py`、`retrieval.py`、`questions_processing.py` 等模块里。

文件内一共 **3 个类 + 2 个配置字典**：

| 符号 | 行号 | 职责 |
|---|---|---|
| `PipelineConfig` | 23–51 | 派生所有目录路径 |
| `RunConfig`（`@dataclass`） | 52–68 | 运行参数（检索/重排/模型/并发等） |
| `Pipeline` | 71–581 | 调度器，暴露各阶段方法 |
| `preprocess_configs` | 448–449 | 预处理预设 `ser_tab` / `no_ser_tab` |
| `configs` | 481–483 | 问答预设 `base` / `pdr` / `max` |

CLI 入口是 `pip install -e .` 提供的 `finproof` 命令（`finproof/cli.py:7` 的 `finproof.cli:cli`，612 行），用 `click` 包装 12 个顶层命令 + `kb-version` 3 / `skill` 3 / `memory` 2 / `eval` 2 个子命令（见 §5）。等价写法 `python -m finproof`。

---

## 2. 三个类详解

### 2.1 `PipelineConfig`（路径，23–51）

构造函数 `__init__(root_path, subset_name="subset.csv", questions_file_name="questions.json", pdf_reports_dir_name="pdf_reports", serialized=False, config_suffix="")`。

关键路径派生规则（`root_path` 默认是 `data/stock_data`）：

| 属性 | 值 | 用途 |
|---|---|---|
| `pdf_reports_dir` | `root/pdf_reports` | 源 PDF |
| `subset_path` | `root/subset.csv` | 公司名↔sha1 映射（每行一份报告） |
| `questions_file_path` | `root/questions.json` | 问题清单 |
| `answers_file_path` | `root/answers{config_suffix}.json` | 答案输出 |
| `debug_data_path` | `root/debug_data` | 中间产物根 |
| `parsed_reports_path` | `debug_data/01_parsed_reports` | Docling 解析 JSON |
| `parsed_reports_debug_path` | `debug_data/01_parsed_reports_debug` | 解析调试输出 |
| `merged_reports_path` | `debug_data/02_merged_reports{suffix}` | 规整后报告 |
| `reports_markdown_path` | `debug_data/03_reports_markdown{suffix}` | 分块前的 markdown |
| `databases_path` | `root/databases{suffix}` | `databases` 或 `databases_ser_tab` |
| `documents_dir` | `databases/chunked_reports` | 分块结果（按报告） |
| `company_documents_dir` | `databases/company_documents` | **按公司合并的分块文档**（检索用） |
| `vector_db_dir` | `databases/vector_dbs` | faiss 向量库（一家公司一个） |
| `bm25_db_path` | `databases/bm25_dbs` | BM25 索引（一家公司一个 pkl） |

> `serialized=True` 时 `suffix="_ser_tab"`，`databases`、`02_merged_reports`、`03_reports_markdown` 目录名都会带该后缀。`config_suffix` 只影响答案文件名，不影响建库目录。

### 2.2 `RunConfig`（运行参数，52–68，`@dataclass`）

| 字段 | 默认 | 说明 |
|---|---|---|
| `use_serialized_tables` | `False` | 是否用「表格序列化」产物（决定 `_ser_tab` 后缀） |
| `parent_document_retrieval` | `False` | 父文档检索（返回整页而非分块） |
| `use_vector_dbs` / `use_bm25_db` | `True` / `False` | 用哪个检索库（`use_bm25_db=True` 时走向量+BM25 混合） |
| `llm_reranking` | `False` | 是否 LLM 重排 |
| `llm_reranking_sample_size` | `30` | 重排前的候选数 |
| `top_n_retrieval` | `10` | 最终取回条数 |
| `parallel_requests` | `1` | 并发请求数（DashScope 限流，勿调太高） |
| `pipeline_details` | `""` | 写进提交文件的说明文字 |
| `submission_file` | `True` | 是否产出提交格式答案 |
| `full_context` | `False` | 整份报告全量塞进上下文 |
| `api_provider` | `"dashscope"` | `openai`/`ibm`/`gemini`/`dashscope` |
| `answering_model` | `"qwen-plus"` | 回答模型（原为 qwen-turbo，见 6.13） |
| `config_suffix` | `""` | 拼进答案文件名 |

### 2.3 `Pipeline`（调度器，71–581）

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `__init__` | 71 | 建路径 + `subset.json→csv` 自动转换 | — | — |
| `download_docling_models`（static） | 108 | 预热 Docling 模型（跑一次 dummy PDF） | `finproof/dummy_report.pdf` | HF 缓存 |
| `parse_pdf_reports_parallel` | 115 | Docling 解析 PDF（多进程，`--parser docling` 时使用） | `pdf_reports/*.pdf` | `01_parsed_reports/*.json` |
| `export_reports_to_markdown` | 138 | **MinerU 云端解析单份 PDF（本地上传）** | `pdf_reports/` 下的 PDF 名或任意本地 PDF 路径 | `03_reports_markdown/*.md` |
| `chunk_reports` | 166 | markdown 分块 | `03_reports_markdown/*.md` | `chunked_reports/*.json` |
| `create_vector_dbs` | 181 | 按公司合并分块 → 嵌入 + faiss | `chunked_reports/*.json` | `vector_dbs/{公司}.faiss` + `company_documents/{公司}.json` |
| `create_bm25_db` | 191 | 按公司合并分块 → BM25 建库 | `chunked_reports/*.json` | `bm25_dbs/{公司}.pkl` |
| `serialize_tables` | 200 | 表格 LLM 序列化（写回 `tables[].serialized`，仅 Docling 产物有 tables） | `01_parsed_reports/*.json` | 原地写回 |
| `parse_pdf_reports` | 282 | **解析入口**：按 `run_config.pdf_parser` 分发到 MinerU（默认）或 Docling | — | — |
| `parse_pdf_reports_mineru` | 319 | **MinerU 解析全部 PDF**（凭证预检 + 断点续跑，只补缺失的 md） | `pdf_reports/*.pdf` | `03_reports_markdown/*.md` |
| `export_parsed_reports_to_markdown` | 361 | **Docling 路径的桥**：`01_parsed_reports` → `03_reports_markdown`（MinerU 模式下自动跳过） | `01_parsed_reports/*.json` | `03_reports_markdown/*.md` |
| `process_parsed_reports` | 381 | = 桥（MinerU 下为 no-op）+ 分块 + 建向量库（+ BM25），含增量跳过 | — | — |
| `_bm25_is_stale` | 447 | 判断 BM25 库是否早于最新分块（或不存在） | — | bool |
| `process_questions` | 468 | 批量问答（BM25 缺失**或过期**时自动重建） | `questions.json` | `answers*.json` |
| `answer_single_question` | 506 | 单条即时问答（含计时日志） | 一个问题 | dict |

**增量构建机制**（204–269）：`_compute_input_signature`（204，对 subset.csv + 全部 PDF 内容做 sha256）→ 状态存于 `databases{suffix}/.pipeline_state.json`（`_state_path` 225 / `_load_state` 229 / `_save_state` 237 / `_update_state` 248），每阶段产物是否存在用 `_output_exists`（256）判断，是否最新用 `_stage_is_fresh`（262）。输入指纹变化时旧阶段标记自动作废。

---

## 3. 两条「文本化」路径 + 一家公司一个库

分块(`chunk_reports`)只认 **`03_reports_markdown` 里的 `.md`**。要得到它，有两条互斥的路，
由 `RunConfig.pdf_parser`（`finproof/pipeline.py:69`，**默认 `"mineru"`**）选择：

### 路径 A：MinerU 云端解析（默认，在线、按量、需 token）

```
parse_pdf_reports → parse_pdf_reports_mineru → pdf_mineru.parse_pdf(本地 PDF) → 03_reports_markdown/*.md
```

### 路径 B：Docling 本地解析（`--parser docling`，离线、免费、走 GPU）

```
parse_pdf_reports → PDFParser(docling) → 01_parsed_reports/*.json
→ export_parsed_reports_to_markdown → 03_reports_markdown/*.md
```
产出 docling 的结构化 JSON（`{metainfo, content:[...]}`），**不是 markdown**，必须再走一次桥接。
它也是 `serialize_tables`（依赖 `01_parsed_reports` 里的 `tables`）唯一能用的路径。

`pdf_mineru` 走官方「批量文件上传解析」流程：`POST /api/v4/file-urls/batch` 申请上传链接 → `PUT` 把本地 PDF 传到 MinerU 自己的存储（**不需要带 Content-Type**）→ 平台自动提交解析任务 → 轮询 `GET /api/v4/extract-results/batch/{batch_id}` → 下载 `full_zip_url` 解压取 `full.md` → `shutil.move` 落到 `03_reports_markdown`。**已完全去掉阿里云 OSS 依赖**（原 `build_pdf_url = OSS_PDF_PREFIX + quote(file_name)` 已删除）。

实测约束（比官方文档更严）：**单文件 200 页上限**，超过会返回 `number of pages exceeds limit (200 pages), please split the file and try again`，因此 `MAX_PAGES_PER_TASK = 200`；上传接口不支持 `page_ranges`，超限的 PDF 由 `_split_pdf_by_pages` 在本地用 PyPDF2 切片（222 页年报 = 200 + 22 两片）、一次性批量上传后按页序合并 `full.md`。单批最多 200 个文件。

解析前先调 `check_credentials()` 做一次只读预检（`GET /extract-results/batch/credential-probe`，不消耗配额），凭证缺失或过期（HTTP 401/403、`A0202`、`A0211`）会立刻抛错并提示更新 `.env` 里的 `MINERU_API_KEY`。`parse_pdf_reports_mineru` 是**断点续跑**的：只解析 `03_reports_markdown` 里缺失的 md，输入指纹（PDF + subset.csv）不变就不会重解析，因此中途失败重跑不会重复烧配额。

### ✅ 两条路中间的桥已接通

`01_parsed_reports`（路径 A 产物）→ `03_reports_markdown`（下游要的）之间的转换，由 `PageTextPreparation.export_to_markdown` 完成，现已由 `Pipeline.export_parsed_reports_to_markdown()`（`finproof/pipeline.py:299`）调用，并作为 `process_parsed_reports()` 的「步骤0」自动执行。

配套修复了两处根因：
1. `assemble_metainfo`（`finproof/parsing/docling_parser.py`）原只认 `data['origin']['sha1']`，但 docling 的 `origin` 只有 `filename/mimetype/binary_hash`，导致解析产物 `metainfo` 永远为空、`sha1_name` 缺失；现改为按「文件名去扩展名」匹配 `subset.csv` 补全 `sha1`/`sha1_name`/`company_name`。
2. `export_to_markdown`（`finproof/parsing/parsed_merger.py`）在 `sha1_name` 缺失时回退到 JSON 文件名 stem。

### 一家公司一个库（建库阶段，181–198）

`subset.csv` 里 9 行报告都属同一公司「中芯国际」（`sha1` 是**每份报告 ID**，不是公司 ID）。原先按报告建库会产出 9 个 faiss/pkl，检索时需跨库合并。现改为：

- `VectorDBIngestor.process_reports` 把同一公司的所有报告分块**合并**，写一个 `company_documents/{公司}.json`（每个 chunk 标注 `sha1/file_name/page/lines/text`）和**一个** `vector_dbs/{公司}.faiss`。
- `BM25Ingestor.process_reports` 同样按公司合并，写**一个** `bm25_dbs/{公司}.pkl`。
- 检索侧 `_load_dbs`/`_find_matching_reports` 按 `company_name` 精确匹配单个库，检索结果里每个 chunk 都带 `sha1`/`file_name`，问答引用阶段据此映射多 sha1（见 §4）。

---

## 4. 完整问答链路（`process_questions` → `QuestionsProcessor`）

`Pipeline.process_questions`（468）做：若 `use_bm25_db=True` 且 BM25 库**缺失或早于最新分块**则先自动重建（兜底）→ new 一个 `QuestionsProcessor` → 用 `_get_next_available_filename` 找不冲突的输出名 → 调 `process_all_questions`。

`QuestionsProcessor`（`questions_processing.py`，574 行）内部：

1. **公司名抽取**：`_extract_companies_from_subset`（从 `subset.csv` 的 `company_name` 里匹配问题里出现的公司）。
2. **选检索器**（`get_answer_for_company`）：
   - `llm_reranking=False 且 use_bm25_db=False` → `VectorRetriever`
   - 否则 → `HybridRetriever`（= 向量 + BM25 用 **RRF 倒数排名融合** + 可选 LLM 重排，真正的「混合」）
3. **检索**：`retrieve_by_company_name(company, query, top_n, return_parent_pages)`。向量检索用 dashscope `text-embedding-v1` 嵌入 query，faiss `IndexFlatIP`（内积≈余弦）；BM25 用 `tokenize_for_bm25` 分词（见下）。
4. **（可选）LLM 重排**：`LLMReranker.rerank_documents`，LLM 给候选块打分，与向量分加权（`llm_weight=0.7`）。
5. **构造 RAG 上下文**：`_format_retrieval_results`，拼成 `Text retrieved from page X:"""..."""`。
6. **LLM 结构化回答**：`api_requests.APIProcessor.get_answer_from_rag_context`，按 `kind`（`string/number/boolean/names`）返回结构化 JSON。
7. **引用校验**：`_validate_page_references`——去掉 LLM 幻觉出的、不在检索结果里的页码，不足 2 页则补、超过 8 页则裁。
8. **多 sha1 引用**：`_extract_references(pages_list, retrieval_results)` 从检索结果建「page → 来源 sha1」映射，同一答案可引用多份报告（不再只取 subset.csv 第一行）。
9. **比较类问题**：多公司时走 `process_comparative_question`——先重写成单公司子问题，并行各算一遍，再汇总比较。

**中文 BM25 分词**（`finproof/indexing/tokenization.py`）：中文无空格，若用空白分词会把整段连续中文当成一个 token 导致几乎无法命中。`tokenize_for_bm25` 改为「连续 CJK 段切重叠二元组（单字保留） + 非 CJK 段按空白切」，如 `"产能利用率"` → `["产能","能利","利用","用率"]`。索引期（`ingestion.py:71`）与查询期（`retrieval.py:58`）共用同一函数，无需第三方分词库。

---

## 5. CLI 命令 ↔ Pipeline 方法映射（`finproof/cli.py`）

| 命令 | 方法 | 状态 |
|---|---|---|
| `download-models` | `Pipeline.download_docling_models()` | ✅ 可用（首次需 `HF_ENDPOINT`，见 §7） |
| `parse-pdfs` | `pipeline.parse_pdf_reports(parallel, chunk_size, max_workers, force)` | ✅ 支持 `--parallel/--sequential`、`--chunk-size`、`--max-workers`、`--force`、`--parser [mineru\|docling]`（默认 `mineru`） |
| `serialize-tables` | `pipeline.serialize_tables(max_workers)` | ✅ 调 `TableSerializer.process_directory_parallel`。会调 `gpt-4o-mini`，需 `OPENAI_API_KEY` |
| `export-markdown` | `pipeline.export_reports_to_markdown(PDF)` | ✅ 新增。走 MinerU 上传链接流程解析**本地** PDF；`finproof export-markdown [PDF]`，省略参数则遍历 `pdf_reports/` 下全部 PDF。会消耗 MinerU 配额 |
| `doc2query` | `chunking.doc2query.augment_reports_dir(...)` | ✅ 新增。为 `chunked_reports/*.json` 的每个 chunk 生成问题并写回 `generated_questions`（已生成则跳过，断点续跑）；`--force`、`--file`、`--max-chunks`、`--num-questions`、`--chunks-per-call`、`--model` |
| `process-reports` | `pipeline.process_parsed_reports(force)` | ✅ 路径 A 桥 + 分块 + 建向量库；`--config {ser_tab,no_ser_tab}`、`--force`、`--doc2query`（同时建 `{公司}_aug.pkl` 增强索引） |
| `build-bm25` | `pipeline._build_databases(only=['bm25_dbs'])` | ✅ 新增。只重建 BM25（不动分块与向量库）；`--doc2query` 用「原文+问题」建增强索引，`--config {ser_tab,no_ser_tab}` |
| `process-questions` | `pipeline.process_questions()` | ✅ `--config {base,pdr,max}`（依赖向量库已建好；BM25 缺失会自动补建）、`--doc2query`（用增强索引）、`--dialogue-knowledge`（注入历史知识）、`--force` |
| `distill-dialogue` | `knowledge.distillation.distill_answers(...)` | ✅ 新增。从 `answers_*.json` 抽取并合并知识，写 `knowledge/dialogue_knowledge.json/.md`；`--max-turns`、`--model`、`--answers-dir` |
| `health-check` | `KnowledgeBaseHealthChecker.generate_health_report` + `write_report` | ✅ 新增。缺失 / 时效-口径 / 冲突三项体检 + 加权评分，报告写 `knowledge/health_reports/`；`--company`、`--max-chunks`、`--chunks-per-call`、`--model` |
| `kb-version create/list/compare` | `knowledge.versioning.ChunkVersionManager`（不进 Pipeline） | ✅ 新增。切片版本管理：`create <id> --chunk-size/--chunk-overlap [--build-vector]` 生成快照；`list` 列出；`compare <A> <B> [--top-k] [--company] [--mode bm25\|hybrid] [--skip-retrieval]` 输出统计 + 检索差异报告到 `databases/versions/comparisons/` |
| `chat` | `Pipeline.answer_conversation` + `MemoryManager` | ✅ 新增。多轮对话（分级记忆）：`--session/--company/--kind/--max-turns/--max-tokens/--long-term-k/--memory-backend [auto\|es\|sqlite]/--no-summary`，交互式 REPL，每轮打印「窗口 / 折叠 / 注入 token（朴素全量约 N）」与引用 |
| `eval build` | `evaluation.dataset.build_eval_set` | ✅ 新增。从 Doc2Query 问题分层抽样构建评估集（`--sample/--seed/--per-chunk/--company`），gold 为来源页 `(sha1, page)` |
| `memory show/msg` | `MemoryManager.session` / `get_message` | ✅ 新增。`memory show <session> [--backend] [--full]` 打印摘要、摘要覆盖的原文编号与窗口内外消息；`memory msg <session> msg-002` 按编号回溯一条原文 |
| `agent <question>` | `Pipeline.ask_agent` → `agent.HybridAgent`（LangGraph 三层编排） | ✅ 新增。`--mode auto|reactive|deliberative`：auto 由协调层判定走快路还是慢路；reactive 强制 1–3 次工具调用即答；deliberative 强制拆子任务 → 逐个取证 → 汇总研究报告。另有 `--session`、`--model`、`--max-steps`、`--memory-backend`，逐节点打印执行轨迹 |
| `skill distill/list/show` | `memory.skill.distill_skill` / `list_skills` / `load_skill` | ✅ 新增。`skill distill <session> [--name] [--model] [--backend] [--force]` 把会话归档提炼成 `SKILL.md`；`skill list` 列出；`skill show <name>` 打印步骤与来源编号 |
| `eval run` | `evaluation.runner.EvalRunner` | ✅ 新增。多配置对比 Hit@k / MRR / NDCG / Recall（`--config` 可重复、`--top-k`、`--with-rerank`、`--langsmith`），报告落 `data/stock_data/evaluation/reports/` |

> 所有命令的数据根目录已从 `Path.cwd()` 改为 `here()/"data"/"stock_data"`（`finproof/cli.py:12` `_data_root()`），修复了从项目根目录运行时找不到 `subset.csv` 的问题。

> 命令名是**连字符**（click 自动把 `parse_pdfs` 转成 `parse-pdfs`），写成下划线会报 `No such command`。

---

## 6. Review 发现的问题（按严重程度，均含修复状态）

> 说明：下文多处提到 `reference/CASE-知识库处理/*.py`，那是本地对照用的外部参考实现，已列入 `.gitignore`、**不随仓库分发**，路径仅用于标注设计来源。

### 6.1 ✅（已修复）数据流断桥：Docling 解析结果无法进入分块
原状：`PageTextPreparation` 只 import 未实例化，`parse-pdfs` 产出的 `01_parsed_reports/*.json` 无法自动变成 `chunk_reports` 需要的 `03_reports_markdown/*.md`。
修复：新增 `Pipeline.export_parsed_reports_to_markdown()`（`finproof/pipeline.py:299`）并接入 `process_parsed_reports()` 的「步骤0」；同时修复 `assemble_metainfo`、`export_to_markdown` 的 sha1 补齐与回退（见 §3）。

### 6.2 ✅（已修复）CLI 死命令：`serialize-tables` 必崩
原状：`finproof/cli.py` 调 `pipeline.serialize_tables(...)`，但 `Pipeline` 无此方法 → `AttributeError`。
修复：新增 `Pipeline.serialize_tables(max_workers=10)`（`finproof/pipeline.py:189`），调 `TableSerializer.process_directory_parallel`，写回 `tables[].serialized`（需 `OPENAI_API_KEY`）。

### 6.3 ✅（已修复）BM25 组件完全未接线
原状：`create_bm25_db`/`BM25Ingestor`/`use_bm25_db` 都在，但无流程调用，`HybridRetriever` 实为「向量 + LLM 重排」不含 BM25。
修复：`process_parsed_reports` 在 `use_bm25_db=True` 时执行「步骤3 创建 BM25 库」；`HybridRetriever` 增加向量+BM25 的 RRF 融合；`process_questions` 增加「BM25 库缺失时自动构建」兜底；`max_config` 设 `use_bm25_db=True`。

### 6.4 ✅（已修复）`chunk_reports` 的 `include_serialized_tables` 是死参数
签名（155）接收该参数但函数体从未使用，已删除。

### 6.5 ✅（已修复）调试残留
`ingestion.py` 的 `print('11111111')`、`'22222222'`、`'33333333'`、`'start embedding ===='` 及注释掉的 debug 块已清除。

### 6.6 ✅（已修复）`pipeline.py` 的 `__main__` 块逻辑重复
原 360–385 里 `process_parsed_reports()` 之后又重复调 `chunk_reports()` + `create_vector_dbs()`。已清理为 `parse_pdf_reports → process_parsed_reports → process_questions` 三行（490–507）。

### 6.7 ✅（本次全流程测试发现并修复）`--sequential` 是死开关
原状：`parse_pdf_reports` 只处理 `parallel=True` 分支，`--sequential` 时不解析任何 PDF 却仍把 `parsed` 标记为 True，后续会错误跳过。
修复：补上顺序解析分支（`finproof/pipeline.py:284-294`），用 `PDFParser.parse_and_export` 逐份解析。

### 6.8 ✅（本次发现并修复）CLI `process-questions --config` 列出 9 个选项但只有 3 个存在
原状：`finproof/cli.py:119` 的 `click.Choice` 列出 `base/pdr/max/max_no_ser_tab/max_nst_o3m/max_st_o3m/ibm_llama70b/ibm_llama8b/gemini_thinking`，但 `configs` 字典只有 `base/pdr/max`，选后 6 个会直接 `KeyError`。
修复：`finproof/cli.py:119` 收敛为 `['base','pdr','max']`。

### 6.9 ✅（本次发现并修复）CLI 流程无法构建 BM25
原状：`process-reports` 只暴露 `ser_tab/no_ser_tab`（两者 `use_bm25_db=False`），而 `process-questions --config max` 需要 BM25，按文档顺序跑会「静默缺少 BM25」。
修复：`process_questions`（468）在 `use_bm25_db=True` 时先经 `_bm25_is_stale()` 判断，库缺失**或早于最新分块**都会自动 `create_bm25_db()`（见 6.11）。

### 6.10 ✅（已修复）引用页码是「行号」而非「PDF 页码」
分块时 chunk 的 `page` 字段原本存 markdown 的**行号**（`text_splitter.py` 的 `start_line`），不是 PDF 页码；真正的 PDF 页码以 `# Page N` 文本标记藏在 markdown 内容里。后果：
- 最终答案的 `page_index` 指向行号，对读者无意义；
- LLM 返回的 PDF 页码与检索结果的「行号」对不上，被 `_validate_page_references` 当作「幻觉页码」移除（测试中可见 `Removed N hallucinated page references` 日志）。

**修复**（两处，已重建 + 端到端验证）：
1. `finproof/chunking/splitter.py` 新增 `_build_page_line_map`：解析 markdown 的 `# Page N` 标记，建立「行索引 → PDF 页码」映射；`split_markdown_file` 据此把 chunk 的 `page` 字段设为真实 PDF 页码（首个标记前的行归第一页；整份文件无标记时回退到行号）。`lines` 字段仍保留 markdown 行号，仅供调试定位。
2. `finproof/qa/processor.py` `_format_retrieval_results`：RAG 上下文从「Text retrieved from lines X-Y」改为「Text retrieved from page N」（PDF 页码），让 LLM 按真实页码引用。

验证：重建后 chunked_reports / company_documents 的 `page` 范围 = [1, 222]（各报告真实页数）；检索返回 PDF 页码（如 `page=2`、`lines=[176,205]`、`sha1=stock_10003`）；`_format_retrieval_results` 输出 `Text retrieved from page 2`。最终 `page_index` = PDF 页码 − 1（0-based，提交格式）。

### 6.11 ✅（本次全链路测试发现并修复）BM25 库陈旧 → HybridRetriever `IndexError`
现象：`finproof process-questions --config max` 5/5 题全失败，`IndexError: list index out of range`，栈顶在 `finproof/retrieval/hybrid.py:78 chunk = chunks[index]`。
根因：换解析器（Docling → MinerU）后分块数从 650 变成 352，而 `bm25_dbs/中芯国际.pkl` 还是用旧分块建的；`process_questions` 原本只在「BM25 目录不存在」时重建，于是拿 650 条旧索引去索引 352 个新 chunk，必然越界。
修复：
1. `finproof/pipeline.py:447` 新增 `_bm25_is_stale()`——比较 `bm25_dbs/*.pkl` 与 `chunked_reports/*.json` 的 mtime，只要有 chunk 比最老的 pkl 新就判定过期；`process_questions`（468）据此重建，日志会打印「检测到 BM25 库早于最新分块产物，重建 BM25 数据库...」。
2. `finproof/retrieval/hybrid.py:73` 增加一致性校验：索引条数 ≠ chunks 条数时直接抛可读错误，而不是越界崩溃。

### 6.12 ✅（本次发现并修复）DashScope 429 被降级成 `TypeError`
现象：修好 BM25 后仍 5/5 失败，报 `TypeError: argument of type 'NoneType' is not iterable`（`finproof/retrieval/reranking.py:137`）。
根因：dashscope 的 `GenerationResponse` 是 **dict 子类，限流时同样返回对象**——`status_code=429`、`output=None`。原代码只判 `not rsp or not isinstance(rsp, dict)`（都能通过），随后执行 `'choices' in rsp['output']` 对 `None` 做成员判断，于是真正的 429 被完全掩盖。
修复：新增 `LLMReranker._dashscope_chat()`，按 `status_code` 分流——200 才取 choices；429/5xx 指数退避重试 4 次；其余直接抛带 `code`/`message` 的 RuntimeError。单块与多块两条路径都改为调它。

### 6.13 ✅（已解决：默认模型改为 qwen-plus）原 qwen-turbo 被限流
`qwen-turbo` 持续返回 `Throttling.RateQuota`（间隔 75s 再试仍 429），而同一 key 的 `qwen-plus` 立刻返回 200。**现已把全项目默认模型改为 `qwen-plus`**（`finproof/pipeline.py:75` 的 `RunConfig.answering_model`、`max`/`pdr` 预设、`finproof/qa/processor.py:29`、`finproof/llm/api.py:678/682`、`finproof/retrieval/reranking.py:43`），输出文件名后缀也随之变为 `_qwen_plus`（`answers_qwen_plus.json`）。仍保留两个覆盖入口：
- 回答模型：`finproof process-questions --config max --model qwen-plus`
- 重排模型：环境变量 `DASHSCOPE_RERANK_MODEL`（默认 `qwen-plus`）
用 `qwen-plus` 实测：**5/5 全部成功、0 错误、0 N/A**。

### 6.14 ✅（本次发现并修复）MinerU 的 `full.md` 不含 `# Page N`，6.10 的页码修复被静默废掉
现象：换成 MinerU 后 `chunked_reports/【财报】…年报.json` 的 `page` 范围是 **1–6951**（真实应为 1–222）——MinerU 输出的 `full.md` 里 `# Page` 出现 0 次，`finproof/chunking/splitter.py:141` 的页码映射拿不到标记，自动回退成行号，于是 `page_index` 又变回行号，`_validate_page_references` 会把 LLM 给的页码全当幻觉删掉。
修复（`finproof/parsing/mineru_parser.py`）：MinerU 的解压目录里有 `*_content_list.json`，每个内容块带 `page_idx`（0-based）。解析时用三个新函数把页码补回 markdown：
1. `_page_blocks_from_content_list(extract_dir)`：读出 `[(页码, 文本块)]`（保持阅读顺序）；
2. `_inject_page_markers(markdown, blocks, page_offset)`：按顺序在块所在行的行首插入 `# Page N`（只插入、不改写原文，找不到的表格/公式块跳过）；
3. `_page_offset_from_name(pdf_path)`：从分片名 `{stem}.p201-222.pdf` 推出页码偏移 200，保证第 2 片的第 1 页映射回原 PDF 第 201 页。

验证：对 8 页的券商研报做离线注入 → 8 个标记、页码 1–8、去掉标记后与原文**逐字符一致**；再用 `TextSplitter.split_markdown_file` 分块 → `page` 范围变回 1–8（此前是行号）。

### 6.15 ✅（本次修复）父文档检索（PDR）静默失效：`company_documents` 里没有 `pages`
现象：`max` 预设 `parent_document_retrieval=True`，但 `data/stock_data/databases/company_documents/中芯国际.json` 只有 `content.chunks`；`finproof/retrieval/hybrid.py` 里 `pages = document["content"].get("pages", [])` 恒为空 → `parent_page` 恒 `None` → 永远退回小块，「父文档检索」形同虚设（配置开了等于没开）。
根因：`pages` 原本由 Docling 的 parsed 阶段产出（`finproof/parsing/parsed_merger.py:76`），换成 MinerU 后该阶段被跳过，只有 markdown 分块落盘。
修复（三处）：
1. `finproof/chunking/splitter.py` 新增 `split_markdown_pages()`——按 `# Page N` 把 markdown 聚合成整页文本；`split_markdown_reports` 改为写 `content: {chunks, pages}`，每页带 `sha1` / `file_name`。
2. `finproof/indexing/ingestion.py` 新增 `_merge_company_pages()`——把各报告的页合并进 `company_documents/*.json` 的 `content.pages`。
3. `finproof/retrieval/hybrid.py` 新增 `find_parent_page()`——按 `(sha1, page)` 匹配父页面。**同一家公司有 9 份报告，每份都从第 1 页开始，只比页码会串到别的报告**，这是原实现的第二个隐患。

验证：`company_documents/中芯国际.json` 由 0 页变为 **290 页**（唯一 `(sha1, page)` 组合也是 290，无串号）；`BM25Retriever.retrieve_by_company_name(..., return_parent_pages=True)` 返回整页文本（华泰第 1 页 3605 字符，对应小块 2471 字符），`return_parent_pages=False` 仍返回小块；问答 5/5 成功。

### 6.16 ✅（本次新增）启动时数据库检测：已存在就不重建
- `finproof process-reports` / `process-questions` 启动时先调 `Pipeline.check_databases()` 检查 `chunked_reports` / `vector_dbs` / `company_documents` / `bm25_dbs` 是否存在且非空：全都存在就打印「数据库检测通过…跳过重建」直接进问答。
- 缺哪个补哪个（`Pipeline._build_databases(only=[...])`）；`--force` 强制全量重建（`process-questions` 的 `--force` 是本次新增开关）。
- `process_parsed_reports` 也改为「产物存在即跳过」：输入指纹变化只打印提示，不再自动重建（想用新 PDF 重建请加 `--force`）。
- 唯一例外：BM25 索引比最新分块还旧时仍然自愈重建，否则 `HybridRetriever` 会拿旧下标越界。

### 6.17 ✅（本次修复）LLM 重排的分数被硬编码成 `0.0`，等于没重排
现象：`LLMReranker` 默认 `provider="dashscope"`，而 dashscope 分支把 `relevance_score` 直接写成 `0.0`（单块 `get_rank_for_single_block`、多块 `get_rank_for_multiple_blocks`，原注释「dashscope 只返回字符串，暂不做结构化解析」）。
后果：`combined_score = 0.7*0 + 0.3*distance`，排序完全由向量距离决定，LLM 分数被丢弃——「LLM 重排」形同虚设，还白花 qwen-plus 配额（默认 `documents_batch_size=4` 走的正是多块这条路径）。
修复：
1. `LLMReranker.__init__` 用 `prompts.build_system_prompt(instruction, "", _schema_source(schema))` 生成**带 JSON Schema 的 system prompt**——dashscope 没有 openai 的 `response_format`，只能靠提示词约束输出格式。
2. `_schema_source(schema)`：`inspect.getsource` + 去掉 4 空格缩进，把 `RetrievalRankingSingleBlock` / `RetrievalRankingMultipleBlocks` 的源码当 schema 写进提示词。
3. `extract_json_object(text)`：先剥 ```json 围栏，再从第一个 `{` 开始做括号配对（跳过字符串内括号与转义），只解析配平的那一小段——容忍模型在 JSON 前后加解释。
4. `clamp_score()` 把分数收敛到 `[0,1]`；`fallback_score()` 在 JSON 解析失败时正则兜底（先找 `relevance_score: x`，再找最后一个 0~1 小数），并 `print` 警告，**不再静默降级**。
5. 多块路径按条数对齐：模型少返回几条就按 0 分补齐并告警。
6. 顺带修掉单块 `user_prompt` 里换行被写成字面量 `/n` 的老 bug（提示词格式此前实际是损坏的）。
7. **距离归一化**：`distance` 的来源并不统一——向量路径是 `1/(1+cos)∈(0,1]`，BM25 路径却是未归一化的原始分（实测 13~17）。直接与 `[0,1]` 的 LLM 分数加权，距离项会压倒 LLM 项（`0.3*17=5.1` 远大于 `0.7*1.0`），排序照样退化成「按距离排」。`rerank_documents` 现在先对本批候选做 **min-max 归一化**再融合，两项才同量级。

验证：
- `get_rank_for_single_block("中芯国际2024年营业收入是多少？", "中芯国际2024年实现营业收入人民币577.96亿元，同比增长27.7%。")` → `relevance_score=1.0`；同批的「2023 年资本开支」块 → `0.0`（此前两个都是 0.0）。
- 归一化前，8 个候选里 BM25 分最高（17.62）但 LLM 只给 0.5 的块排第 1；归一化后 LLM 给 1.0 的块升到第 1（`combined=0.878`），融合分重新落在 `[0,1]`。
- 问答链路仍 5/5 成功，且日志里没有任何「未解析出 JSON」的告警。

### 6.18 ✅（本次修复）重排链路的三个遗留问题
1. **PDR 结果缺 `sha1` / `file_name`**：`retrieve_by_company_name(return_parent_pages=True)` 的整页分支只返回 `{distance, page, text}`，导致答案 `references` 里 `pdf_sha1` 是空串。现已补上两个字段（页对象里没有时回退到 chunk 上的值）；同时把 `seen_pages` 去重键从「页码」改成「`(sha1, page)`」——同一公司 9 份报告都从第 1 页开始，只按页码去重会误删其他报告的同一页。
2. **重排候选池没有召回放大**：原先向量/BM25 各自只取 `llm_reranking_sample_size` 条，RRF 融合后又截断到同一个数，重排池实际上就是「两路 top-N 的交集」，排在 N 名之后的块永远没有翻盘机会。现在新增 `recall_expansion: int = 2` 参数：两路各取 `sample_size × 倍数` 条再融合，最后仍截断到 `sample_size` 送去重排，**LLM 调用次数不变**。
3. **兜底分数仍是 0 分**：模型不吐 JSON 时整批被判 0 分，等于把这些块直接排到最后。现在解析不出分数时返回 `None`，由 `rerank_documents` **退回归一化向量分**（`combined_score = 归一化距离`），并在结果里打 `rerank_fallback: True` 标记、打印告警——排序退化为「按距离排」，而不是被随机打成 0 分。

实测：BM25/向量两条 PDR 路径都返回 `sha1` + `file_name`（如 `stock_10001` / `【财报】中芯国际：中芯国际2024年年度报告.md`）；日志出现「开始向量检索（召回放大 x2，取 56 条）」；问答 5/5 成功。

### 6.19 ✅（本次新增）Doc2Query：三处「照搬」翻车点与对策
参考实现 `reference/CASE-知识库处理/1-知识库问题生成与检索优化-BM25.py` 的逻辑能跑通，但直接搬进本项目有三处会坏：

1. **独立「问题索引」→ 必然 `IndexError`**：参考实现把每个生成问题当成一篇独立文档建 BM25，文档数 = chunk 数 × 问题数（默认 5 倍）。本项目 `BM25Retriever` 用**与 chunk 相同的下标**取原文（`finproof/retrieval/hybrid.py:113` 的 `chunk = chunks[index]`，向量路径同理在 `finproof/retrieval/hybrid.py:290`），索引条数与 `chunks` 条数一旦不等就会越界。对策：`build_augmented_text(chunk)`（`finproof/chunking/doc2query.py:50`）把「原文 + `\n\n相关问题：` + 问题」拼回**同一个文档**，索引与 chunk 严格 1:1；`finproof/retrieval/hybrid.py:103` 另加了「索引条数 ≠ chunks 条数」的可读报错，不再裸越界。
2. **分词口径必须一致**：参考实现用 jieba，本项目索引期（`finproof/indexing/ingestion.py`）与查询期（`finproof/retrieval/hybrid.py`）都走 `finproof/indexing/tokenization.py:12` 的 `tokenize_for_bm25`。混用会让新索引与既有 BM25 库的切词方式不同、检索分数不可比，因此 `finproof/chunking/doc2query.py` 只做问题扩写，**不引入 jieba**。
3. **没有断点续跑 → 重复烧配额**：`Doc2QueryGenerator.generate_for_chunks`（`finproof/chunking/doc2query.py:111`）先过滤掉已带 `generated_questions` 的 chunk，只处理待生成部分；单批失败在 `finproof/chunking/doc2query.py:123` 被捕获后只跳过该批并打印批次号，下次重跑会自然续上，不会让整份报告前功尽弃。

落盘与切换：增强索引单独写成 `{公司}_aug.pkl`（`BM25Ingestor.process_reports(..., use_generated_questions=True)`，`finproof/indexing/ingestion.py:100`），**不覆盖**原 `content` 索引；检索侧 `BM25Retriever(index_variant="augmented")`（`finproof/retrieval/hybrid.py:59`）读它，`HybridRetriever(use_doc2query=True)`（`finproof/retrieval/hybrid.py:352`）切换。默认关闭：`RunConfig.use_doc2query: bool = False`（`finproof/pipeline.py:65`），需显式跑 `doc2query` + `build-bm25 --doc2query` 再用 `process-questions --doc2query`。

**实测（全量跑完）**：`finproof doc2query --file 财报` 为年报 296 个 chunk 生成 1475 个问题（4~6 秒/chunk，途中 `ReadTimeout` 由 `finproof/llm/client.py` 的重试兜住），补跑其余 8 份后 **377/377 个 chunk 全部带问题**；`build-bm25 --doc2query` 重建 `中芯国际_aug.pkl`（2.33 MB），`process-questions --config max --doc2query` 端到端 **5/5 成功、0 报错**（`answers_qwen_plus_06.json`），答案与页码引用正常。
**效果评估要诚实**：在 5 个手写问题（营收 / 毛利率 / 研发 / 产能利用率 / 资本开支，用「关键字首次出现排名」作代理指标）上，`content` 与 `augmented` 的 Hit@5 均为 5/5，MRR 分别 1.00 / 0.90；单题对比里也出现过 augmented 把「2024年营业收入」首位从工艺平台表（15.77）换成损益表（27.31）的正例。结论：链路正确、检索结果确实发生变化，但**没有标注数据就无法证明整体增益**——这正是参考实现的「准确率评估」在本项目不可复现的原因。
**顺手修掉两个会毁数据的缺陷**：`augment_reports_dir` 的 `force=True` 以前会对整份文件 `pop("generated_questions")` 再只重跑前 `max_chunks` 个，导致其余 chunk 的问题被永久删除（已改为只清理本次处理的切片，实测 5 chunk 报告跑 `force+max_chunks=2` 后第 3–5 个仍保留）；写回改为「临时文件 + `os.replace`」原子替换，中途被杀不会留下半截 JSON。

### 6.20 ✅（本次新增）对话知识沉淀：载体改写与「需求/问题」过滤
参考实现 `reference/CASE-知识库处理/2-对话知识沉淀.py` 的输入是一段 `role/content` 对话列表，本项目的「对话」实际是 `data/stock_data/answers_*.json` 里的历史问答，因此 `finproof/knowledge/distillation.py` 做了三处改写：

1. **按文件读轮次**：`_load_answers`（`finproof/knowledge/distillation.py:68`）同时兼容 `{"answers": [...]}` 与裸列表两种落盘格式，把每条 `question_text/question` + `value/final_answer` + `references` 当作一轮；`N/A` 回答直接丢弃，回答截断到 1500 字符。
2. **保留「需求 / 问题」过滤口径**：`SKIP_KNOWLEDGE_TYPES = {"需求", "问题"}`（`finproof/knowledge/distillation.py:32`），`distill_answers`（`finproof/knowledge/distillation.py:148`）在入库前按 `knowledge_type` 丢弃这两类——它们描述的是「用户想做什么」，不是可复用的财报事实。保留的类型只有 事实 / 流程 / 注意。
3. **补上回灌环节**：`_merge_by_type`（`finproof/knowledge/distillation.py:121`）按类型分组让 LLM 合并去重，并用 `(类型, 内容前 50 字)` 的频次给 `confidence/frequency` 加权；产物写 `knowledge/dialogue_knowledge.json` 与可读版 `.md`（`finproof/knowledge/distillation.py:275`）。`DialogueKnowledgeStore`（`finproof/knowledge/distillation.py:219`）用 BM25 检索，`build_context`（`finproof/knowledge/distillation.py:260`）把命中知识拼到 `rag_context` 前面（上限 1200 字符）。

接入点：`QuestionsProcessor.get_answer_for_company`（`finproof/qa/processor.py:144`）在 `rag_context` 构造后注入，日志打印 `[对话知识] 注入历史知识 N 字符`（`finproof/qa/processor.py:181`）；构造参数 `use_dialogue_knowledge / dialogue_knowledge_path`（`finproof/qa/processor.py:34-35`），由 `RunConfig.use_dialogue_knowledge`（`finproof/pipeline.py:66`）和 CLI `process-questions --dialogue-knowledge` 打开。实测 `distill-dialogue --max-turns 5`：抽取 16 条、合并后 14 条。

### 6.21 ✅（本次新增）健康度检查：必须分批 + 财报口径的「过期」
参考实现 `reference/CASE-知识库处理/3-知识库健康度检查.py` 把整个知识库塞进一个 prompt（示例只有 5 条）。本项目 9 份报告共 **377 个 chunk**，单 prompt 既超长又会让模型漏检，因此 `finproof/knowledge/health.py` 必须改写：

1. **强制分批**：`DEFAULT_CHUNKS_PER_CALL = 40`（`finproof/knowledge/health.py:25`），`_batches`（`finproof/knowledge/health.py:119`）按批切分，三项检查各自对分批结果聚合——覆盖率/时效/一致性取各批分数的平均值，明细则合并去重；`_format_chunks`（`finproof/knowledge/health.py:112`）每块截断到 700 字符，并带上稳定 `chunk_id`。
2. **稳定 chunk id**：本项目 chunk 没有 `id` 字段，参考实现直接取 `chunk['id']` 会 `KeyError`。`_chunk_id`（`finproof/knowledge/health.py:68`）用「公司 | `sha1` 前 8 位 | 页码 | 序号」拼出可回查原文的 id。
3. **「过期」改判为「口径/期次不一致」**：财报是历史快照，不存在「按今天日期过期」。`_OUTDATED_SYSTEM`（`finproof/knowledge/health.py:37`）把时效定义为：同一指标在不同报告/不同期次数值或口径不一致（GAAP vs Non-GAAP、单位不同）、本应出现最新期数据的位置仍是旧期、或「同比」未标基期导致结论不可验证。

评分沿用参考实现权重：`覆盖率*0.4 + 时效*0.3 + 一致性*0.3`（`calculate_overall_health_score`，`finproof/knowledge/health.py:206`）；`get_health_level`（`finproof/knowledge/health.py:216`）分档为 ≥0.8 优秀 / ≥0.6 良好 / ≥0.4 一般 / 其余需要改进。`write_report`（`finproof/knowledge/health.py:311`）把 JSON + Markdown 写到 `data/stock_data/databases/knowledge/health_reports/health_report_{时间戳}.json/.md`。实测 `health-check --max-chunks 40`：覆盖率 0.8 / 时效 0.32 / 一致性 0.68，总分 **0.62（良好）**，检出 4 处冲突。

### 6.22 ✅（本次新增）切片版本 A/B：跨粒度相似度不能用精确匹配

「切片版本 A/B 对比」把一套切分参数固化成快照（`databases/versions/<id>/`，含分块 + 公司合并文档 + BM25，可选 FAISS），再对两个版本做统计与检索对照。落地时踩到两个必须先解决的问题：

1. **相似度算法**：第一版用「分块文本 sha1 集合的 Jaccard」算 top-k 重叠，结果恒为 **0.00%** —— `chunk_size=30` 与 `chunk_size=60` 切出的块文本永不相等，连 Top-1 明明是同一页同一段也判成「不同」。改用**字符 3-gram Jaccard**（`finproof/knowledge/versioning.py:66`）后同组数据变为 **52.08%**，Top-1 同页率 60%。跨切分粒度只能比 n-gram，不能比精确文本。
2. **参数守卫**：`chunk_overlap >= chunk_size` 会让 `TextSplitter.split_markdown_file` 的步长 `chunk_size - chunk_overlap` 变成 0 而**死循环**，`create()` 入口（`finproof/knowledge/versioning.py:117–120`）直接 `ValueError`。

对照口径：页码重叠（`{(sha1, page)}` Jaccard）、内容重叠（3-gram Jaccard）、Top-1 同页率、top-k 上下文总字符数。`--mode hybrid` 走真实 RRF 混合但**显式关闭 LLM 重排**（`llm_reranking=False`），避免把重排随机性混进切分参数的归因。**不报准确率**：`questions.json` 没有 gold chunk 标注。

实测 v30_5 vs v60_10：分块 377 → 190（−49.6%）、平均字符 2282 → 4595（+101.3%）、top-10 上下文 20198 → 36972 字符（+83%）、页码重叠 30.1%、内容重叠 47.5%、Top-1 同页率 60%。

### 6.23 ✅（本次新增）分级记忆：短期窗口 + 长期检索引擎，以及「追问补全」

**短期记忆**（`finproof/memory/short_term.py`）是**轮次窗口 + token 预算双约束**：`ShortTermMemory(max_turns=8, max_tokens=1500)` 每轮 `add()` 后判断是否超限，超限则从最老的轮次折叠（`_fold`）进摘要，且**至少保留最后一条**。没有 LLM 时用 `_extractive_summary`（保留用户问句 + 含数字的片段）兜底，避免摘要这一步再花一次调用。

**长期记忆**（`finproof/memory/long_term.py`）是 ES 与 SQLite FTS5 的双后端：`ElasticsearchMemoryStore` 用 requests 直连（不引官方客户端），索引 `text` 字段用 `ik_max_word`、检索用 `ik_smart`，**建索引失败自动退回 `standard` 分析器**；`SQLiteMemoryStore` 把原文用 `indexing.tokenization.tokenize_for_bm25`（CJK 重叠二元组）切成空格 token 写进 FTS5，检索用 `MATCH "t1 OR t2"` + `bm25()` 排序，FTS5 不可用时退化成 LIKE。`build_memory_store(prefer="auto")` 先探活 ES（2s 超时），不通就打印降级提示走 SQLite。

> ⚠️ **本沙箱起不了 ES**，这一点值得记下来：`docker info` 正常（`29.7.2`），但 `docker run` 起不来容器（`hello-world` 也无输出）、`sudo` 被拒（`The "no new privileges" flag is set`）、`vm.max_map_count` 固定 65530 无法调大。所以「长期记忆用 ES」在本机是以 **ES 适配器写全 + 自动降级** 的方式交付的：宿主上起好 ES 再跑，代码会自动切过去。

**上下文丢失的真正解法**在 `qa/processor.py` 的 `answer_conversation`：先 `build_context` 拿注入块与 `last_company`，若当前问句里没有公司名（例如「那毛利率呢？」），就用上一轮的公司补全成 `f"{company_name} {question}"` 再检索。实测两轮：

| 轮次 | 问 | 记忆动作 | 答 |
|---|---|---|---|
| 1 | 中芯国际2024年营业收入是多少？ | — | **577.96 亿元人民币**（引用 page 1、23） |
| 2 | 那毛利率呢？ | 打印 `[记忆] 追问补全：那毛利率呢？ → 中芯国际 那毛利率呢？`，注入 49 字符 | **18.0%**（推理里明确写「由于用户前一问是…本问自然承接，应理解为 2024 年全年毛利率」） |

token 账本：第 2 轮 `tokens_naive=33 / tokens_injected=24`，省 27%（`MemoryManager.stats()` 的 `saved_ratio`）；窗口越大、折叠越多，节省比例越明显。

> 🔧 **接上真 ES 后立刻踩到的两个 bug（已修）**：① ES `date` 字段不吃秒级 float 的科学计数法（`time.time()` → `1.7960431035e+09`），4 条 bulk 只成功 1 条；改成 `_epoch_millis()` 统一写毫秒、读回时 ÷1000。② ES 的 `_bulk` 即使逐条失败也返回 HTTP 200，原实现只看状态码 → 数据静默丢失；新增 `_bulk_ok()` 统计 `items[*].index.status` 并在不足时打印原因。实测修复后 `indexed=4 / count=4`，「毛利率」能召回 2 条（IK 生效）。

会话状态落 `data/stock_data/memory/sessions/<id>.json`（含公司侧车 `<id>.meta.json`），长期库落 `data/stock_data/memory/long_term.db`，均已在 `.gitignore` 中忽略。

### 6.24 ✅（本次新增）自动化评估流水线：Hit Rate / MRR 怎么算、以及一个反直觉结论

评估链路：`eval build` 从每个 chunk 的 `generated_questions` 抽问题、用 `content.pages` 把页码映射成 `sha1` 作 gold → `eval run` 对多种检索配置跑同一批题 → `metrics.py` 算 **Hit@1/3/5/10、MRR、NDCG@10、Recall@10**（页码级二值相关性，`page_key = (sha1, page)`）。报告是 Markdown 汇总表 + 「相对基线差值」表，落 `data/stock_data/evaluation/reports/`；配好 `LANGSMITH_API_KEY` + `LANGCHAIN_TRACING_V2=true` 时 `tracing.py` 还会把结果推进 LangSmith：`push_eval_report` 按 `question` 去重写数据集、`push_experiment` 用 `langsmith.evaluate` 回传 `hit@1/@3/@5/mrr` 四个 feedback（未配置则静默跳过）。

**口径必须先说清**：这份 gold 的问题由 LLM 依据该 chunk 生成，词面天然与来源 chunk 重叠，所以绝对分数偏高、且**不利于向量/混合检索**。40 条评估集实测（`top_k=10`）：

| 配置 | Hit@1 | Hit@5 | MRR | NDCG@10 | 耗时 |
|---|---|---|---|---|---|
| `bm25` | 55.00% | 85.0% | 0.6952 | 0.7571 | 0.9s |
| `hybrid`（RRF） | 17.50% | 47.5% | 0.3003 | 0.3663 | 7.1s |
| `hybrid_doc2query` | 20.00% | 60.0% | 0.3827 | 0.4768 | 7.0s |
| `bm25_doc2query` | **97.50%** | **100%** | **0.9875** | — | 1.0s |

结论要冷静看：在这份**词面高度重叠**的 gold 上，纯 BM25 明显优于 RRF 混合——混合检索会把语义相近但并非问题来源页的块排上来，这在「找到出题的那一页」这个口径下是扣分的。这不代表混合检索在真实问答里更差（真实问题不携带原文词面，语义通道的价值恰在此处），而是说明**评估集必须同时具备词面型与语义型问题**才能指导策略。这条结论已写进报告与 `docs/src/evaluation/` 各文档。

### 6.25 ✅（历史重构记录）取消 `finproof/` 中间层：模块直接放在 `src/` 下

> 📌 本节是 2026-11-30 的历史变更记录。2026-12-01 已再次改为**正式包布局**：`finproof/` 位于仓库根，`pip install -e .` 提供 `finproof` 命令（入口 `finproof.cli:cli`），删除了根目录 `main.py` 与 `app_streamlit.py`，模块内路径常量恢复 `parents[3]`。当前结构以 `docs/src/README.md` 为准。

原结构是 `finproof/{cli,pipeline}.py + 9 个子包`，导入写成 `from finproof.parsing.mineru_parser import ...`，多一层没有带来隔离收益。现在扁平化为：

```
src/
  __init__.py
  cli.py  pipeline.py
  parsing/  chunking/  indexing/  retrieval/  llm/  qa/  knowledge/  tables/  memory/  evaluation/
```

配套改动：全部 `finproof.xxx` 导入改为 `xxx`；`main.py` 与 `app_streamlit.py` 保持 `sys.path.insert(0, ROOT/"src")` 后 `from finproof.cli import cli`；模块内 `Path(__file__).resolve().parents[3]`（原来按 `finproof/<pkg>/<mod>.py` 数层级）统一改成 `parents[2]`；`pyproject.toml` 改为 `[project.scripts] finproof = "cli:cli"` + `py-modules = ["cli","pipeline"]`。

> ⚠️ **扁平化的代价**：`src/` 直接进 `sys.path` 后，`parsing` / `chunking` / `tables` / `llm` 这些名字会出现在顶层命名空间。风险最大的是 `tables`——**它与 PyTables 同名**，一旦将来有依赖 `import tables`，拿到的是本项目的空 `__init__`。已实测 `docling` 构建 `DocumentConverter` 不需要 PyTables，当前无影响；若日后引入 PyTables，应把 `finproof/tables/` 改名为 `src/table_serialization/`。

验证：38 个文件全部 `py_compile` 通过、27 个模块逐个 `importlib` 导入零失败；`main.py --help`、`kb-version list`（读到 v30_5 / v60_10）、`eval build` 正常；`MINERU_OUTPUT_DIR` / `DEFAULT_EVAL_DIR` / `DEFAULT_SQLITE_PATH` / `PROJECT_ROOT` / `DEFAULT_SESSIONS_DIR` 五个路径常量全部指向真实存在的仓库路径；多轮问答端到端复测：Q1「中芯国际2024年营业收入是多少？」→ **577.96 亿元**，Q2「那毛利率呢？」触发追问补全 → **18.0%**；文档 30 份共 1999 处 `src/*.py:行号` 引用全部落在文件行数内。

### 6.26 ✅（本次新增）Agent 模式：把知识库能力交给模型自主编排

**动机**：固定流水线（检索 → 重排 → 生成）对「中芯国际 2024 年营业收入是多少」这类问题很有效，但对「知识库里有什么」「我上次问过什么」「帮我看下知识库健康度」无能为力——它们需要不同的工具，而不是更长的提示词。参考 `reference/10-Agent的自主规划与工具开发` 的三种范式（反应式 / 混合式 / 深思熟虑式）后，本项目采用**反应式 ReAct + function calling**：工具少而准，模型在 1–3 步内收敛。

**实现**（新增 `finproof/agent/`，共 462 行）：
- `finproof/agent/tools.py`：把既有能力包装成 7 个工具 —— `search_reports`（混合检索，返回带页码片段）、`answer_question`（跑完整 RAG）、`compare_companies`、`list_knowledge_base`、`recall_memory`、`read_skill`、`knowledge_health`。每个工具用 `wrap()` 兜住异常，失败也返回 `{"error": …}` 而不是中断循环。
- `finproof/agent/planner.py`：走 DashScope 的 OpenAI 兼容端点（`https://dashscope.aliyuncs.com/compatible-mode/v1`）做 function calling，不引入 langchain / qwen-agent。循环最多 `max_steps` 步，工具结果以 `role="tool"` 回填。
- 入口：`Pipeline.ask_agent(mode=...)`、`finproof/cli.py` 的 `agent --mode` 命令、前端 `web/src/components/Chat.tsx:14` 的手动模式三档（反应式 / 深思熟虑 / 固定 RAG）+ 三层执行轨迹展开。

**三个必须靠真实运行才暴露的问题**（都已修）：
1. **工具报错后模型改用训练记忆编造**：第一次 `search_reports` 因参数错误（`RunConfig` 没有 `reranking_model`）失败，模型直接答「2024 年报尚未发布，最新只到 2023 年 453.06 亿」——把自带预训练知识当成知识库在答。修法三件套：system prompt 写明「严禁用训练记忆代替知识库内容」、工具结果含 `error` 时追加 system 提醒要求修正参数重试、**所有**工具调用都失败时用「知识库检索失败」覆盖最终答案。
2. **长期记忆把错误答案带回下一轮**：错误回答被 `record_turn` 写进 ES，下一轮召回后模型直接采信，甚至 0 次工具调用就作答。修法：记忆块显式标注「这是过去说过的话，不是知识库事实，数值必须重新检索」，并把「取证优先」提为第 0 条规则。
3. **口径串台**：问「2024 年毛利率」，检索首位命中研报里的「4Q24 毛利率 22.6%」，模型把单季当全年。修法：prompt 增加口径核对规则（4Q24 ≠ 2024 全年、美元 ≠ 人民币），并要求 `search_reports` 片段不足以支撑结论时改用 `answer_question` 再问一遍。修后实测：「2024 年毛利率」→ 先 `search_reports`（0.31s）再 `answer_question`（74.86s）→ **18.6%**（全年口径），与研报的 4Q24 22.6% 区分开。

**性能取舍**：`ToolBox` 的检索器刻意关掉 LLM 重排——重排是串行单条调用，28 条候选实测 77 秒，而 Agent 只把片段当证据读，关掉后检索降到 0.3 秒。重排的价值保留在 `answer_question` 工具内部（走完整流水线）。

### 6.27 ✅（本次新增）三层混合智能体：协调层动态切换「快路 / 慢路」

**动机**：6.26 的反应式 Agent 对所有问题都用同一种节奏——简单事实题浪费在工具循环里，复杂分析题又因为 `max_steps` 截断而答得浅。参考 `reference/10-Agent的自主规划与工具开发/CASE-投顾AI助手（混合式）/hybrid_wealth_advisor_langgraph.py`（`WealthAdvisorState` 里 `query_type: Literal["emergency","informational","analytical"]` 与 `processing_mode: Literal["reactive","deliberative"]` 两个字段），本项目用 LangGraph 把 Agent 拆成三层。

**架构**（新增 `finproof/agent/graph.py`，264 行）：

```
assess（协调层：1 次 JSON 调用判定 query_type / processing_mode）
  ├─ reactive ────────────────────────────────────────► END      快：1–3 次工具调用
  └─ deliberative ─► plan（拆 2–3 个子任务）─► execute（逐个取证）─► synthesize（汇总报告）─► END
```

- **协调层** `assess`：只输出 `{"query_type","processing_mode","reason"}`；判定口径写死在提示词里——单指标取值 / 口径解释 / 库元信息 → `reactive`，跨报告交叉验证 / 归因 / 趋势 / 投资判断 → `deliberative`。用户显式指定 `--mode` 时跳过这次 LLM 调用。
- **反应式** 直接复用 6.26 的 `FinancialAgent`（工具集、提示词、记忆注入都不变）。
- **深思熟虑**：`plan` 拆子任务 → `execute` 让每个子任务各跑一次完整 ReAct 循环（`record_memory=False`，记忆只在主问题记一条）→ `synthesize` 把三份取证件汇总成「## 结论 / ## 数据支撑 / ## 口径与风险 / ## 数据缺口」四段式报告，并硬性要求「只用材料里出现过的数字」。

**实测**：
- 简单题「中芯国际2024年营业收入是多少？」→ 协调层判定 `reactive / informational`，1 次工具调用，**6.95 秒**，答案 577.96 亿元（华泰 p9 + 中原 p2 双源）。
- 复杂题「分析中芯国际2024年盈利能力的变化及原因，并结合产能利用率说明」→ 判定 `deliberative / analytical`，自动拆出 3 个子任务（利润表三项指标 / 年度产能利用率 / 管理层讨论的毛利率归因），逐个子任务耗时 134s / 122s / 116s，汇总 18s，产出一份带口径说明与 7 条数据缺口的报告，结论「归母净利润同比 −23.3%、毛利率 −3.3pct，产能利用率虽升 3pct 但被折旧与产品结构抵消」——这些数字全部来自检索到的页码，不是模型记忆。

**实现时踩到的坑**：节点返回 `"trace": [...]` 会**整体覆盖** `state["trace"]`，导致协调层的判定记录在后续节点消失（第一版只有「反应式」一条轨迹）。修法是每个节点都 `list(state.get("trace") or []) + [新条目]`。另一处是 `graph.stream()` 默认 `updates` 模式，必须逐块 `final.update(update)` 累积，否则拿不到最终答案。

**代价**：深思熟虑一次提问约 6 分钟、十几个 LLM 调用（大部分耗在子任务里的 `answer_question`）。因此默认 `mode=auto`，只有协调层判定为分析型才走慢路；界面与 CLI 都允许强制指定。


**实测三例**：①「知识库里有哪些公司？各有几份报告？」→ 1 次 `list_knowledge_base`、2.9s、答出「中芯国际 1 家 / 9 份 / 377 分块」；②「中芯国际 2024 年营业收入是多少？」→ 1 次 `search_reports`、答 577.96 亿元并引用华泰 p9、中原 p2；③ 毛利问题见上。

---

### 6.28 ✅（本次新增）记忆摘要带「原文编号」，摘要只当索引

**动机**：6.23 的折叠摘要是「有损压缩」——一旦某条结论被压掉或压错，就再也查不回来。参考 `reference/Agent记忆怎样形成/05_summary_with_sources.py` 的做法：给每条消息分配会话内编号 `msg-001`、`msg-002`…，摘要里带上「原文编号」，完整原文留在归档里，需要时按编号回溯。

**改动**（`finproof/memory/short_term.py` 203 → 325 行）：
- `Turn` 新增 `msg_id`（第 47 行），写入时按追加顺序发号（`add()` 里 `f"msg-{self._next_index:03d}"`）。
- `archive` 保留**全部**历史原文；`covered` 是显式计数器（已折叠条数），`pending` 是「已挤出窗口但还没攒够一批」的消息。
- `context_block()` 渲染成三块：`【早期会话摘要】` → `【原文编号】msg-001、msg-002…（可用编号回溯原话）` → `【最近对话】[msg-005] 用户：…`，中间还可有 `【未折叠的早期对话】`。
- 新增 `source_ids()`（191）、`get_message(msg_id)`（196）、`last(n)`；持久化增加 `covered` / `pending_ids` / `fold_batch` / `archive`，并兼容旧存档（无 `covered` 键时把窗口外全视为已折叠）。
- `_fold` 失败时**保留上一版摘要**并记 `last_fold_error`，不再静默换成空摘要。

**顺手修掉的两个效率问题**：
1. 逐条折叠：8 轮对话实测触发 **12 次 LLM 调用**（每挤出 1 条消息调 1 次）。新增 `fold_batch`（默认 2，`ShortTermMemory.__init__` 第 92 行）与 `_flush_pending()`（126）：攒够 2 条才调一次，实测降到 **2 次**；攒批期间的消息以《未折叠的早期对话》留在 prompt 里，不丢信息。
2. `finproof/llm/client.py` 的 `chat()` 之前完全依赖调用方提前 `load_dotenv()`，裸脚本/新入口一漏调就报「未配置 DASHSCOPE_API_KEY」（本次就是先踩到、摘要静默退回抽取式）。新增 `ensure_env()`（第 25 行，幂等），`chat()` 内部调用（95），三条入口（CLI / Streamlit / 裸脚本）都不再需要各自记得加载。

**长期记忆也带上了编号**（`finproof/memory/long_term.py` 401 → 483 行）：`MemoryHit.msg_id` 字段，ES mapping 加 `msg_id: keyword`，写入与检索都带；SQLite 侧因 **FTS5 虚拟表不能 `ALTER TABLE ADD COLUMN`**，改为旁表 `memory_ids(rowid INTEGER PRIMARY KEY, msg_id TEXT)` 按 rowid 关联（`delete_session` 同步清理）。

**新增 CLI**（`finproof/cli.py` 447 → 506 行）：`memory show <session> [--backend] [--full]`（294）、`memory msg <session> <msg_id>`（335）。Agent 的 `recall_memory` 工具（`finproof/agent/tools.py:137`）返回也带 `msg_id`（146）。

**实测**：
- 摘要质量：4 轮对话后摘要为「中芯国际2024年营业收入为578.0亿元人民币，来源华泰证券第9页利润表。」——**只保留最新修正值**（原 577.96 已被替换）、标识符（公司/指标/数字/页码）逐字保留。
- 编号回溯：`source_ids()` = `msg-001…msg-004`，`memory msg src-demo msg-002` 打回原文「577.96亿元人民币，来自华泰证券第9页。」
- 攒批：4 轮 8 条消息、`fold_batch=2` → 摘要调用 **2 次**（`[['msg-001','msg-002'], ['msg-003','msg-004']]`）。
- 持久化往返：`covered` / `pending` / `archive` 全部一致。
- 端到端两轮（`ask_agent`，reactive）：Q1「2024年营业收入？」→ 57,796 百万元（577.96 亿元）；Q2「那毛利率呢？」→ **18.0%**，追问补全与记忆注入正常。
- 8 轮真实对话（`max_turns=4`）：token 累计 **970 → 796，省 17.9%**（答案越短省得越少，长回答场景收益更明显）；摘要已把 12 条原文压成一句话且纠正后的 578.0 覆盖了旧的 577.96。
- Agent 侧可回溯：`ToolBox.recall_memory(msg_id="msg-001")` 直接取回原话（`finproof/agent/tools.py:137`，session 由 `FinancialAgent.run` 注入）；不传 `msg_id` 时仍走长期记忆检索。

### 6.29 ✅（本次新增）从历史提炼「方法」（Skill），让 agent 复用而不是每次重新摸索

**动机**：6.28 之后历史能回溯了，但每轮问答的方法论仍从零开始——同一个口径陷阱（单季 22.6% vs 全年 18.0%）每遇到一次就要重新踩一遍。参考 `reference/Agent记忆怎样形成/06_distill_skill.py`：**会话结束后**复盘整段历史，把「这次是怎么查对的」沉淀成一份可复用的方法草稿。

**提炼的三条硬规则**（`finproof/memory/skill.py`，264 行）：
1. **具体值必须占位符化**——577.96、18.0%、第 9 页都改写成 `<指标名>` `<报告期>` `<口径：单季/全年>` `<币种>`，否则方法只能用于这一次；
2. **每条规则要有着落**——依据来自哪类材料、冲突或缺失时怎么处理，都要写进步骤；
3. **格式由程序拼**：模型只产出 `title` / `description` / `steps`，frontmatter、标题、编号、落盘全部由代码完成。

**校验与落盘**（与参考实现一致）：`description` 必须在 1–120 字、`steps` 必须 3–5 条且非空，否则抛 `ValueError` **不写半成品**；`distill_skill` 还要求会话至少 2 条有效消息。输出到 `data/stock_data/skills/<slug>/SKILL.md`，frontmatter 带 `name/description/session/created/sources`（`sources` 就是 6.28 的 `msg-NNN`，方法可逐条回溯到原话）；写入走 `*.md.tmp` + `replace` 原子替换。目录已 gitignore。

**复用链路**：`FinancialAgent._system_messages` 把 `render_skills_block()` 作为一条 system 消息注入（只给 name + title + description，避免占上下文），模型判断相符时调 `read_skill(name)` 取步骤再执行——`ToolBox` 的第 7 个工具。

**实测**：
- 从一段 8 条消息的会话提炼出「财报毛利率核对三步法」，步骤里自动出现 `<口径：单季/全年>` `<币种：美元/人民币>` 占位符，并写明「用另一份独立研报交叉验证；不一致就标待确认并说明差异来源」。
- agent 端到端一次运行：`[步骤 1] read_skill({"name": "skill-demo-1130-2212"}) 0.0s` → `[步骤 2] search_reports(...) 0.29s` → `[步骤 3] answer_question(...) 81.51s`，即**先取方法再执行**，不是先检索再补理由。

**已知局限**：方法库只在 system prompt 里列 name + description，条数多时会被 `render_skills_block(limit=8)` 截断，需要手动清理低价值 skill；`load_skill` 只认自家格式的 frontmatter，手写 YAML 的复杂结构（多行 description）可能解析失败。

## 7. 环境与密钥依赖（本机已排查）

| 依赖 | 用途 | 状态 |
|---|---|---|
| `DASHSCOPE_API_KEY` | **embedding(`text-embedding-v1`) + qwen-plus 回答 + LLM 重排** 共用；Doc2Query / 健康度检查也走它 | ✅ 已在 `.env` |
| `DASHSCOPE_CHAT_MODEL` | Doc2Query、健康度检查等公共 `chat()` 的对话模型 | 可选，默认 `qwen-plus`（`finproof/llm/client.py:78`） |
| `DASHSCOPE_KNOWLEDGE_MODEL` | 对话知识沉淀的抽取/合并模型 | 可选，默认 `qwen-plus`（`finproof/knowledge/distillation.py:30`） |
| `MINERU_API_KEY` | MinerU 云端解析（**默认解析器**） | ✅ 已在 `.env`。本地 PDF 直传 MinerU 存储（`POST /api/v4/file-urls/batch` 取上传链接 → `PUT` 上传），**不再需要 OSS**；单文件上限 **200 页**，超限由 `pdf_mineru._split_pdf_by_pages` 本地拆分；解析前由 `pdf_mineru.check_credentials()` 预检，凭证过期直接报错提示更新 |
| `OPENAI_API_KEY` / `GEMINI_API_KEY` | 可选 provider | ✅ 在 `.env` |
| `JINA_API_KEY` | Jina 重排（`JinaReranker`） | ✅ 在 `.env` |
| `HF_ENDPOINT=https://hf-mirror.com` | 下载 Docling 模型 | ✅ 在 `.env` |
| `ES_URL` | 长期记忆 Elasticsearch 地址 | 可选，默认 `http://localhost:9200`（`finproof/memory/long_term.py`） |
| `FINPROOF_MEMORY_INDEX` | ES 长期记忆索引名 | 可选，默认 `finproof_memory` |
| `SECRET_KEY` | JWT 签名密钥（多用户 Auth）；**生产必须覆盖** | 默认 `finproof-dev-secret-key-change-me-in-prod`（`backend/app/core/config.py:45`） |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | JWT 有效期 | 默认 `10080`（7 天，`backend/app/core/config.py:48`） |
| `docling==2.14.0` 及钉版 | `requirements.txt` 已钉定 | ✅ 详见下方 |

**关于 `.env` 的加载**：只有 `pdf_mineru.py` 在模块顶层调用了 `load_dotenv()`，而 `pipeline.py` import 它，所以「只要 import `finproof.pipeline`，`.env` 就会被载入」。这是隐式依赖——建议在入口显式 `from dotenv import load_dotenv; load_dotenv()`。

**关于 docling 版本**：`docling==2.14.0` 必须搭配同期 `docling-core==2.12.1` / `docling-ibm-models==3.1.0` / `docling-parse==3.0.0`。升到 `docling-core>=2.83.0` 会因 `legacy_doc.BoundingBox` 被移除而让 `from docling.document_converter import DocumentConverter` 直接 ImportError。`requirements.txt` 里已钉定并写了注释。

**GPU**：WSL2 + RTX 4070 SUPER，`torch.cuda.is_available()` 为 True，Docling 转换走 `cuda:0`。

---

## 8. 快速上手（可复制的步骤）

```bash
cd ~/project/finproof && source .venv/bin/activate

# 0) 确保 .env 有 DASHSCOPE_API_KEY（embedding + 回答 + 重排必需）与 MINERU_API_KEY（默认解析器必需）

# 1) 解析 PDF → 03_reports_markdown（默认 MinerU 云端解析：本地 PDF 直传，无需 OSS。
#    已存在的 md 会跳过，只补缺失的，因此中途失败重跑不会重复消耗配额）
finproof parse-pdfs

# 2) 分块 + 建向量库（一家公司一个库）
finproof process-reports --config no_ser_tab

# 3) 问答（max = 向量 + BM25 混合 + LLM 重排 + 父文档检索 + qwen-plus；启动时先检测数据库，已存在则跳过重建）
finproof process-questions --config max
```

> 改用 Docling（离线、免费、需 GPU）时：先 `finproof download-models`，再
> `finproof parse-pdfs --parser docling`，后续两步不变（此时才会执行 `01_parsed_reports → 03_reports_markdown`
> 的桥接，并且只有这条路能用 `serialize_tables` 的表格序列化）。
> 想单独重解析某一份 PDF：`finproof export-markdown [PDF]`（不带参数则遍历 `pdf_reports/`）。

### 可选：知识库运维

前三步跑通后，按需开启以下能力（均默认关闭，不跑不影响原有链路）。

**A. Doc2Query 问题扩写 → 增强 BM25**

```bash
# 1) 为 chunk 生成问题并写回 chunked_reports（先小样本验证，再全量）
finproof doc2query --max-chunks 20
finproof doc2query                 # 全量；已生成的 chunk 会跳过

# 2) 只重建 BM25 增强索引（不动分块与向量库）
finproof build-bm25 --doc2query

# 3) 问答时选用增强索引
finproof process-questions --config max --doc2query
```

**B. 对话知识沉淀 → 注入问答上下文**

```bash
# 从历史 answers_*.json 抽知识（--max-turns 控制轮次，便于先试）
finproof distill-dialogue --max-turns 5
finproof distill-dialogue           # 全量历史问答

# 问答时把命中的历史知识拼到 rag_context 前面
finproof process-questions --config max --dialogue-knowledge
```

**C. 知识库健康度检查**

```bash
# 先抽 40 个 chunk 试跑，再全量（全量 377 个 chunk 会按 40 块/批多次调用）
finproof health-check --max-chunks 40
finproof health-check
# 指定公司：finproof health-check --company 中芯国际
```

> 产物都在 `data/stock_data/databases/knowledge/` 下：`dialogue_knowledge.json/.md` 与 `health_reports/health_report_*.json/.md`；Doc2Query 的问题则直接写回 `chunked_reports/*.json` 的 `generated_questions` 字段。


Notebook 里单条试跑：

```python
from finproof.pipeline import Pipeline, configs
from pyprojroot import here

p = Pipeline(here()/"data"/"stock_data", run_config=configs["max"])
ans = p.answer_single_question("中芯国际2024年的营收是多少？", kind="number")
print(ans)
```

---

## 9. 关键代码位置索引

| 关注点 | 位置 |
|---|---|
| 路径派生 | `finproof/pipeline.py:23-51` |
| 运行参数默认值 | `finproof/pipeline.py:59-75` |
| 各阶段方法 | `finproof/pipeline.py:71-581` |
| 增量构建机制 | `finproof/pipeline.py:204-269` |
| 配置预设 | `finproof/pipeline.py:448-483` |
| `__main__` 一键跑通 | `finproof/pipeline.py:490-507` |
| CLI | `finproof/cli.py:18-506`（含 `kb-version`、`chat`、`eval`、`agent`、`memory` 组：`show` 303 / `msg` 335） |
| Docling 解析 | `finproof/parsing/docling_parser.py`（`PDFParser`、`parse_and_export`、`parse_and_export_parallel`、`assemble_metainfo`） |
| MinerU 解析（默认，本地 PDF 上传，无 OSS） | `finproof/parsing/mineru_parser.py`（`parse_pdf`、`check_credentials`、`apply_upload_urls`、`upload_file`、`wait_for_batch`、`_split_pdf_by_pages`）；调度在 `finproof/pipeline.py` 的 `parse_pdf_reports` / `parse_pdf_reports_mineru` |
| 分块 | `finproof/chunking/splitter.py`（`TextSplitter.split_markdown_reports`） |
| 中文 BM25 分词 | `finproof/indexing/tokenization.py`（`tokenize_for_bm25`） |
| 嵌入 + faiss（按公司合并） | `finproof/indexing/ingestion.py`（`VectorDBIngestor.process_reports`） |
| BM25（按公司合并） | `finproof/indexing/ingestion.py`（`BM25Ingestor.process_reports`） |
| 检索（向量/BM25/混合 RRF） | `finproof/retrieval/hybrid.py`（`VectorRetriever`、`BM25Retriever`、`HybridRetriever`） |
| 重排 | `finproof/retrieval/reranking.py`（`JinaReranker`、`LLMReranker`） |
| 问答主逻辑 | `finproof/qa/processor.py`（`QuestionsProcessor`，`answer_conversation` 576、`get_answer_for_company` 127、`_extract_references` 79） |
| Prompt / Schema | `finproof/llm/prompts.py` |
| API 封装 | `finproof/llm/api.py`（`APIProcessor`、`BaseDashscopeProcessor`） |
| 报告规整（已接线） | `finproof/parsing/parsed_merger.py`（`PageTextPreparation.export_to_markdown`） |
| 表格序列化（已接线） | `finproof/tables/serializer.py`（`TableSerializer.process_directory_parallel`） |
| Doc2Query 问题扩写 | `finproof/chunking/doc2query.py`（`Doc2QueryGenerator`、`build_augmented_text`、`generate_for_chunks`、`augment_reports_dir`）；详见 `docs/src/chunking/doc2query.md` |
| LLM 公共底座 | `finproof/llm/client.py`（`chat`、`chat_json`、`extract_json_object`）；详见 `docs/src/llm/client.md` |
| 对话知识沉淀 | `finproof/knowledge/distillation.py`（`extract_knowledge_from_turn`、`_merge_by_type`、`distill_answers`、`DialogueKnowledgeStore`）；详见 `docs/src/knowledge/distillation.md` |
| 知识库健康度检查 | `finproof/knowledge/health.py`（`load_chunks`、`KnowledgeBaseHealthChecker`、`get_health_level`、`write_report`）；详见 `docs/src/knowledge/health.md` |
| 切片版本 A/B 对比 | `finproof/knowledge/versioning.py`（`ChunkVersionManager.create` 98、`compare_statistics` 262、`compare_retrieval` 324、`write_report` 397）；CLI 在 `finproof/cli.py:202-289`；详见 `docs/src/knowledge/versioning.md` |
| 分级记忆（短期） | `finproof/memory/short_term.py`（`ShortTermMemory`、`_evict`、`_flush_pending` 126、`_fold`、`source_ids` 191、`get_message` 196、`_extractive_summary`）；摘要带 `msg-NNN` 原文编号，可回溯 `archive`；详见 `docs/src/memory/short_term.md` |
| 分级记忆（长期） | `finproof/memory/long_term.py`（`ElasticsearchMemoryStore`、`SQLiteMemoryStore`、`build_memory_store`）；详见 `docs/src/memory/long_term.md` |
| 方法库（Skill） | `finproof/memory/skill.py`（`distill_skill` 189、`load_skill` 114、`render_skills_block` 161、`Skill.to_markdown` 61）；CLI 在 `finproof/cli.py` 的 `skill` 组；agent 侧 `read_skill` 工具与 `_system_messages` 注入 |
| 分级记忆（编排） | `finproof/memory/manager.py`（`MemoryManager.build_context`、`record_turn`、`stats`）；多轮入口 `finproof/qa/processor.py` 的 `answer_conversation`、`finproof/pipeline.py` 的 `answer_conversation`、`finproof/cli.py` 的 `chat` |
| 自动化评估 | `finproof/evaluation/`（`metrics.hit_at_k`、`dataset.build_eval_set`、`runner.EvalRunner`、`tracing.push_eval_report`）；详见 `docs/src/evaluation/` |
| Agent 模式 | `finproof/agent/tools.py`（`ToolBox`、7 个工具）、`finproof/agent/planner.py`（反应式 `FinancialAgent.run`）、`finproof/agent/graph.py`（**三层混合智能体** `HybridAgent`：协调层 `assess` / 反应式 / 深思熟虑 `plan→execute→synthesize`）；入口 `Pipeline.ask_agent(mode=)`、`agent --mode` 命令（`finproof/cli.py:396-447`）、前端 `web/src/components/Chat.tsx` 手动模式三档；详见 `docs/src/agent/` |

---

## 10. 上手优先级建议

1. 读 §3 理解「两条文本化路径 + 一家公司一个库」——这是本项目数据流的核心。
2. 跑一遍 §8 的流程，确认 `parse-pdfs → process-reports → process-questions --config max` 链通。本次已用 MinerU 重新解析 9 份 PDF（含 222 页年报拆片）、重建 352 个 chunk 与向量库，问答 **5/5 全部成功**（qwen-plus；qwen-turbo 当时被限流，见 6.13）。
3. 需要切换表格序列化时用 `process-reports --config ser_tab`（先跑 `serialize-tables`），注意其建库目录是 `databases_ser_tab/`，与 `max` 的 `databases/` 隔离。
4. 历史 review 问题已全部闭环（§6 各项均标 ✅，6.13 为环境配额问题）。另注一处未触发隐患：`full_context=True` 时 `VectorRetriever.retrieve_all`（`finproof/retrieval/hybrid.py:296`）仍按 Docling 的 `content.pages` 读取，对 markdown 分块产物会 KeyError——当前三个 config 均未启用 `full_context`，本次未动。

### 6.30 ✅ 可观测性：把每次问答送进 LangSmith Tracing

`finproof/observability/tracing.py`（98 行）提供可关的 `@traced` 装饰器、`init_tracing()`、`trace_llm_usage()`；投递目标固定为 `LANGSMITH_PROJECT`（不使用 SDK 的 agent 地址，两者同设会被静默放弃上报）；
开启条件 = `LANGSMITH_API_KEY` 非空 **且** `LANGCHAIN_TRACING_V2=true`，CLI 的 `--trace` 可临时打开。

接入点（`grep -n "@traced" finproof/`）：`pipeline.{answer_single_question,answer_conversation,ask_agent}`、
`qa.{answer_one,conversation}`（chain）、`retriever.hybrid`（retriever）、`rerank.documents`（chain）、
`llm.chat / llm.api / llm.rerank`（llm，附 token 用量）、`tool.*`（7 个 tool）、
`agent.hybrid` 与 `graph.assess/route/reactive_node/plan/execute/synthesize`、`agent.react`（openai 客户端用
`wrap_openai` 包装，LLM 调用自动成 run）。

实测（项目 `finproof-prod`）：
- agent 路径 `pipeline.ask_agent → agent.hybrid → LangGraph → assess/route → reactive_node → agent.react → tool.list_knowledge_base`，根 run 7.36s / 6768 tokens，LLM 两跳 5.00s(4926 tokens) + 1.86s(1842 tokens)。
- QA 路径 `pipeline.answer_single_question → qa.answer_one → llm.api`，15.07s / 15899 tokens。
- 关闭时所有装饰器退化为直接调用，只多一次 `os.getenv`。

**投递目标固定为项目**：`LANGSMITH_PROJECT=finproof-prod`。不要设置 `LANGSMITH_AGENT_ID` /
`LANGSMITH_AGENT_ENVIRONMENT`——新版 SDK 会把它们解析成 agent 地址 `lrn:agents/{id}/environments/{env}`，
与项目投递互斥，结果是 `LangSmith is not tracing this call`（**静默不上报，代码不报错**）。
