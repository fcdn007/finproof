# pipeline.py 分析报告 · 快速上手指南

> 面向：需要快速理解本项目「PDF 年报 → RAG 问答」流水线、并能动手运行/修改的开发者。
> 覆盖：`src/pipeline.py`（主调度器，**507 行**）及其调用的上下游模块、CLI、配置、数据流、密钥依赖，以及 review 发现的缺陷与当前修复状态（见 §6）。
> 最后更新：跑通全流程（parse → process → questions）并修复 3 个测试中新发现的 bug 之后。

---

## 0. 项目定位（一句话）

一个面向 A 股年报的 **RAG 问答系统**：输入「PDF 年报 + 问题清单」，输出「带引用（页码 + 来源 sha1）的结构化答案 JSON」。
代码源自 RAG Challenge 获胜方案（Ilya Abdullin），被改造成中芯国际场景（`data/stock_data/`）。

整体链路（当前为一**家公司一个库**架构）：

```
PDF 年报
  └─① 解析成文本 ──┬─ 路径A Docling 本地解析 → debug_data/01_parsed_reports/*.json
                   │      └─ export_parsed_reports_to_markdown() → 03_reports_markdown/*.md ✅
                   └─ 路径B MinerU OSS 解析   → debug_data/03_reports_markdown/*.md
  └─② 文本分块     → databases/chunked_reports/*.json（按报告，metainfo 带 sha1/company_name）
  └─③ 建库（按公司合并）→ vector_dbs/{公司}.faiss + company_documents/{公司}.json + bm25_dbs/{公司}.pkl
  └─④ 检索 + LLM   → answers*.json（向量 + BM25 混合 RRF + LLM 重排，引用带来源 sha1）
```

---

## 1. pipeline.py 是什么、不是什么

- **是什么**：一个「路径 + 参数 + 阶段调度」的编排层。它不实现任何算法，只把 `src/` 下各模块按顺序串起来。
- **不是**：不包含解析/分块/向量化/问答的具体逻辑，那些分别在 `pdf_parsing.py`、`text_splitter.py`、`ingestion.py`、`retrieval.py`、`questions_processing.py` 等模块里。

文件内一共 **3 个类 + 2 个配置字典**：

| 符号 | 行号 | 职责 |
|---|---|---|
| `PipelineConfig` | 23–51 | 派生所有目录路径 |
| `RunConfig`（`@dataclass`） | 52–68 | 运行参数（检索/重排/模型/并发等） |
| `Pipeline` | 70–446 | 调度器，暴露各阶段方法 |
| `preprocess_configs` | 448–449 | 预处理预设 `ser_tab` / `no_ser_tab` |
| `configs` | 481–483 | 问答预设 `base` / `pdr` / `max` |

CLI 入口是 `main.py`（73 行），用 `click` 包装 5 个命令（见 §5）。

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
| `parallel_requests` | `1` | 并发请求数（qwen-turbo 限流，勿调太高） |
| `pipeline_details` | `""` | 写进提交文件的说明文字 |
| `submission_file` | `True` | 是否产出提交格式答案 |
| `full_context` | `False` | 整份报告全量塞进上下文 |
| `api_provider` | `"dashscope"` | `openai`/`ibm`/`gemini`/`dashscope` |
| `answering_model` | `"qwen-turbo"` | 回答模型 |
| `config_suffix` | `""` | 拼进答案文件名 |

### 2.3 `Pipeline`（调度器，70–446）

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `__init__` | 71 | 建路径 + `subset.json→csv` 自动转换 | — | — |
| `download_docling_models`（static） | 108 | 预热 Docling 模型（跑一次 dummy PDF） | `src/dummy_report.pdf` | HF 缓存 |
| `parse_pdf_reports_parallel` | 114 | Docling 解析 PDF（多进程） | `pdf_reports/*.pdf` | `01_parsed_reports/*.json` |
| `export_reports_to_markdown` | 137 | **MinerU OSS 解析**（路径 B） | OSS 上的 PDF 名 | `03_reports_markdown/*.md` |
| `chunk_reports` | 155 | markdown 分块 | `03_reports_markdown/*.md` | `chunked_reports/*.json` |
| `create_vector_dbs` | 170 | 按公司合并分块 → 嵌入 + faiss | `chunked_reports/*.json` | `vector_dbs/{公司}.faiss` + `company_documents/{公司}.json` |
| `create_bm25_db` | 180 | 按公司合并分块 → BM25 建库 | `chunked_reports/*.json` | `bm25_dbs/{公司}.pkl` |
| `serialize_tables` | 189 | 表格 LLM 序列化（写回 `tables[].serialized`） | `01_parsed_reports/*.json` | 原地写回 |
| `parse_pdf_reports` | 271 | Docling 解析入口（parallel/sequential，含增量跳过） | — | — |
| `export_parsed_reports_to_markdown` | 299 | **路径 A 的桥**：`01_parsed_reports` → `03_reports_markdown` | `01_parsed_reports/*.json` | `03_reports_markdown/*.md` |
| `process_parsed_reports` | 315 | = 桥 + 分块 + 建向量库（+ BM25），含增量跳过 | — | — |
| `process_questions` | 381 | 批量问答（含 BM25 自动构建兜底） | `questions.json` | `answers*.json` |
| `answer_single_question` | 415 | 单条即时问答（含计时日志） | 一个问题 | dict |

**增量构建机制**（204–269）：`_compute_input_signature`（204，对 subset.csv + 全部 PDF 内容做 sha256）→ 状态存于 `databases{suffix}/.pipeline_state.json`（`_state_path` 225 / `_load_state` 229 / `_save_state` 237 / `_update_state` 248），每阶段产物是否存在用 `_output_exists`（256）判断，是否最新用 `_stage_is_fresh`（262）。输入指纹变化时旧阶段标记自动作废。

---

## 3. 两条「文本化」路径 + 一家公司一个库

分块(`chunk_reports`)只认 **`03_reports_markdown` 里的 `.md`**。要得到它，有两条互斥的路：

### 路径 A：Docling 本地解析（离线、免费、走 GPU）

```
parse_pdf_reports → PDFParser(docling) → debug_data/01_parsed_reports/*.json
```
产出 docling 的结构化 JSON（`{metainfo, content:[...]}`），**不是 markdown**。

### 路径 B：MinerU 云端解析（在线、按量、需 token）

```
export_reports_to_markdown(文件名) → pdf_mineru.parse_pdf() → debug_data/03_reports_markdown/*.md
```
`pdf_mineru` 把 PDF **上传过的 OSS 对象**交给 MinerU API，返回 markdown，再 `shutil.move` 到 `03_reports_markdown`。**注意参数是「文件名」不是「路径」**（`build_pdf_url = OSS_PDF_PREFIX + quote(file_name)`，`quote` 默认不编码斜杠，传路径会拼出错误 URL）。

### ✅ 两条路中间的桥已接通

`01_parsed_reports`（路径 A 产物）→ `03_reports_markdown`（下游要的）之间的转换，由 `PageTextPreparation.export_to_markdown` 完成，现已由 `Pipeline.export_parsed_reports_to_markdown()`（`src/pipeline.py:299`）调用，并作为 `process_parsed_reports()` 的「步骤0」自动执行。

配套修复了两处根因：
1. `assemble_metainfo`（`src/pdf_parsing.py`）原只认 `data['origin']['sha1']`，但 docling 的 `origin` 只有 `filename/mimetype/binary_hash`，导致解析产物 `metainfo` 永远为空、`sha1_name` 缺失；现改为按「文件名去扩展名」匹配 `subset.csv` 补全 `sha1`/`sha1_name`/`company_name`。
2. `export_to_markdown`（`src/parsed_reports_merging.py`）在 `sha1_name` 缺失时回退到 JSON 文件名 stem。

### 一家公司一个库（建库阶段，170–187）

`subset.csv` 里 9 行报告都属同一公司「中芯国际」（`sha1` 是**每份报告 ID**，不是公司 ID）。原先按报告建库会产出 9 个 faiss/pkl，检索时需跨库合并。现改为：

- `VectorDBIngestor.process_reports` 把同一公司的所有报告分块**合并**，写一个 `company_documents/{公司}.json`（每个 chunk 标注 `sha1/file_name/page/lines/text`）和**一个** `vector_dbs/{公司}.faiss`。
- `BM25Ingestor.process_reports` 同样按公司合并，写**一个** `bm25_dbs/{公司}.pkl`。
- 检索侧 `_load_dbs`/`_find_matching_reports` 按 `company_name` 精确匹配单个库，检索结果里每个 chunk 都带 `sha1`/`file_name`，问答引用阶段据此映射多 sha1（见 §4）。

---

## 4. 完整问答链路（`process_questions` → `QuestionsProcessor`）

`Pipeline.process_questions`（381）做：若 `use_bm25_db=True` 但 BM25 库缺失则**先自动构建**（兜底）→ new 一个 `QuestionsProcessor` → 用 `_get_next_available_filename` 找不冲突的输出名 → 调 `process_all_questions`。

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

**中文 BM25 分词**（`src/tokenization.py`）：中文无空格，若用空白分词会把整段连续中文当成一个 token 导致几乎无法命中。`tokenize_for_bm25` 改为「连续 CJK 段切重叠二元组（单字保留） + 非 CJK 段按空白切」，如 `"产能利用率"` → `["产能","能利","利用","用率"]`。索引期（`ingestion.py:71`）与查询期（`retrieval.py:58`）共用同一函数，无需第三方分词库。

---

## 5. CLI 命令 ↔ Pipeline 方法映射（`main.py`）

| 命令 | 方法 | 状态 |
|---|---|---|
| `download-models` | `Pipeline.download_docling_models()` | ✅ 可用（首次需 `HF_ENDPOINT`，见 §7） |
| `parse-pdfs` | `pipeline.parse_pdf_reports(parallel, chunk_size, max_workers, force)` | ✅ 支持 `--parallel/--sequential`、`--chunk-size`、`--max-workers`、`--force` |
| `serialize-tables` | `pipeline.serialize_tables(max_workers)` | ✅ 调 `TableSerializer.process_directory_parallel`。会调 `gpt-4o-mini`，需 `OPENAI_API_KEY` |
| `process-reports` | `pipeline.process_parsed_reports(force)` | ✅ 路径 A 桥 + 分块 + 建向量库；`--config {ser_tab,no_ser_tab}`、`--force` |
| `process-questions` | `pipeline.process_questions()` | ✅ `--config {base,pdr,max}`（依赖向量库已建好；BM25 缺失会自动补建） |

> 所有命令的数据根目录已从 `Path.cwd()` 改为 `here()/"data"/"stock_data"`（`main.py:7` `_data_root()`），修复了从项目根目录运行时找不到 `subset.csv` 的问题。

> 命令名是**连字符**（click 自动把 `parse_pdfs` 转成 `parse-pdfs`），写成下划线会报 `No such command`。

---

## 6. Review 发现的问题（按严重程度，均含修复状态）

### 6.1 ✅（已修复）数据流断桥：Docling 解析结果无法进入分块
原状：`PageTextPreparation` 只 import 未实例化，`parse-pdfs` 产出的 `01_parsed_reports/*.json` 无法自动变成 `chunk_reports` 需要的 `03_reports_markdown/*.md`。
修复：新增 `Pipeline.export_parsed_reports_to_markdown()`（`src/pipeline.py:299`）并接入 `process_parsed_reports()` 的「步骤0」；同时修复 `assemble_metainfo`、`export_to_markdown` 的 sha1 补齐与回退（见 §3）。

### 6.2 ✅（已修复）CLI 死命令：`serialize-tables` 必崩
原状：`main.py` 调 `pipeline.serialize_tables(...)`，但 `Pipeline` 无此方法 → `AttributeError`。
修复：新增 `Pipeline.serialize_tables(max_workers=10)`（`src/pipeline.py:189`），调 `TableSerializer.process_directory_parallel`，写回 `tables[].serialized`（需 `OPENAI_API_KEY`）。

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
修复：补上顺序解析分支（`src/pipeline.py:284-294`），用 `PDFParser.parse_and_export` 逐份解析。

### 6.8 ✅（本次发现并修复）CLI `process-questions --config` 列出 9 个选项但只有 3 个存在
原状：`main.py:62` 的 `click.Choice` 列出 `base/pdr/max/max_no_ser_tab/max_nst_o3m/max_st_o3m/ibm_llama70b/ibm_llama8b/gemini_thinking`，但 `configs` 字典只有 `base/pdr/max`，选后 6 个会直接 `KeyError`。
修复：`main.py:62` 收敛为 `['base','pdr','max']`。

### 6.9 ✅（本次发现并修复）CLI 流程无法构建 BM25
原状：`process-reports` 只暴露 `ser_tab/no_ser_tab`（两者 `use_bm25_db=False`），而 `process-questions --config max` 需要 BM25，按文档顺序跑会「静默缺少 BM25」。
修复：`process_questions`（381）在 `use_bm25_db=True` 且 BM25 库缺失时自动 `create_bm25_db()`。

### 6.10 ✅（已修复）引用页码是「行号」而非「PDF 页码」
分块时 chunk 的 `page` 字段原本存 markdown 的**行号**（`text_splitter.py` 的 `start_line`），不是 PDF 页码；真正的 PDF 页码以 `# Page N` 文本标记藏在 markdown 内容里。后果：
- 最终答案的 `page_index` 指向行号，对读者无意义；
- LLM 返回的 PDF 页码与检索结果的「行号」对不上，被 `_validate_page_references` 当作「幻觉页码」移除（测试中可见 `Removed N hallucinated page references` 日志）。

**修复**（两处，已重建 + 端到端验证）：
1. `src/text_splitter.py` 新增 `_build_page_line_map`：解析 markdown 的 `# Page N` 标记，建立「行索引 → PDF 页码」映射；`split_markdown_file` 据此把 chunk 的 `page` 字段设为真实 PDF 页码（首个标记前的行归第一页；整份文件无标记时回退到行号）。`lines` 字段仍保留 markdown 行号，仅供调试定位。
2. `src/questions_processing.py` `_format_retrieval_results`：RAG 上下文从「Text retrieved from lines X-Y」改为「Text retrieved from page N」（PDF 页码），让 LLM 按真实页码引用。

验证：重建后 chunked_reports / company_documents 的 `page` 范围 = [1, 222]（各报告真实页数）；检索返回 PDF 页码（如 `page=2`、`lines=[176,205]`、`sha1=stock_10003`）；`_format_retrieval_results` 输出 `Text retrieved from page 2`。最终 `page_index` = PDF 页码 − 1（0-based，提交格式）。

---

## 7. 环境与密钥依赖（本机已排查）

| 依赖 | 用途 | 状态 |
|---|---|---|
| `DASHSCOPE_API_KEY` | **embedding(`text-embedding-v1`) + qwen-turbo 回答 + LLM 重排** 共用 | ✅ 已在 `.env` |
| `MINERU_API_KEY` | MinerU 云端解析（路径 B） | ✅ 已在 `.env`（且 PDF 需先传到 OSS，9 份已验 HTTP 200） |
| `OPENAI_API_KEY` / `GEMINI_API_KEY` | 可选 provider | ✅ 在 `.env` |
| `JINA_API_KEY` | Jina 重排（`JinaReranker`） | ✅ 在 `.env` |
| `HF_ENDPOINT=https://hf-mirror.com` | 下载 Docling 模型 | 需在 shell 导出（见下） |
| `docling==2.14.0` 及钉版 | `requirements.txt` 已钉定 | ✅ 详见下方 |

**关于 `.env` 的加载**：只有 `pdf_mineru.py` 在模块顶层调用了 `load_dotenv()`，而 `pipeline.py` import 它，所以「只要 import `src.pipeline`，`.env` 就会被载入」。这是隐式依赖——建议在入口显式 `from dotenv import load_dotenv; load_dotenv()`。

**关于 docling 版本**：`docling==2.14.0` 必须搭配同期 `docling-core==2.12.1` / `docling-ibm-models==3.1.0` / `docling-parse==3.0.0`。升到 `docling-core>=2.83.0` 会因 `legacy_doc.BoundingBox` 被移除而让 `from docling.document_converter import DocumentConverter` 直接 ImportError。`requirements.txt` 里已钉定并写了注释。

**GPU**：WSL2 + RTX 4070 SUPER，`torch.cuda.is_available()` 为 True，Docling 转换走 `cuda:0`。

---

## 8. 快速上手（可复制的步骤）

```bash
cd ~/project/RAG-cy && source .venv/bin/activate
export HF_ENDPOINT=https://hf-mirror.com          # 关键，否则模型下载被重置

# 0) 确保 .env 有 DASHSCOPE_API_KEY（embedding + 回答 + 重排必需）

# 1) 首次：下载 Docling 模型（GPU 上约 15s，首次含下载约 4 分钟）
python main.py download-models

# 2) 解析 PDF → 01_parsed_reports（路径 A，Docling 本地解析；输入无更新时自动跳过）
python main.py parse-pdfs

# 3) 桥接(01→03 markdown) + 分块 + 建向量库（一家公司一个库；输入无更新时自动跳过）
python main.py process-reports

# 4) 问答（max = 向量 + BM25 混合 + LLM 重排 + 父文档检索 + qwen-turbo；BM25 缺失会自动补建）
python main.py process-questions --config max
```

> 路径 B（MinerU OSS 解析）备选：跳过步骤 2，改为对每个 PDF 调用
> `Pipeline.export_reports_to_markdown(文件名)`（注意传「文件名」不是「路径」，见 §3），
> 其余步骤不变。

Notebook 里单条试跑：

```python
from src.pipeline import Pipeline, configs
from pyprojroot import here

p = Pipeline(here()/"data"/"stock_data", run_config=configs["max"])
ans = p.answer_single_question("中芯国际2024年的营收是多少？", kind="number")
print(ans)
```

---

## 9. 关键代码位置索引

| 关注点 | 位置 |
|---|---|
| 路径派生 | `src/pipeline.py:23-51` |
| 运行参数默认值 | `src/pipeline.py:52-68` |
| 各阶段方法 | `src/pipeline.py:70-446` |
| 增量构建机制 | `src/pipeline.py:204-269` |
| 配置预设 | `src/pipeline.py:448-483` |
| `__main__` 一键跑通 | `src/pipeline.py:490-507` |
| CLI | `main.py:5-70` |
| Docling 解析 | `src/pdf_parsing.py`（`PDFParser`、`parse_and_export`、`parse_and_export_parallel`、`assemble_metainfo`） |
| MinerU 解析 | `src/pdf_mineru.py`（`parse_pdf`） |
| 分块 | `src/text_splitter.py`（`TextSplitter.split_markdown_reports`） |
| 中文 BM25 分词 | `src/tokenization.py`（`tokenize_for_bm25`） |
| 嵌入 + faiss（按公司合并） | `src/ingestion.py`（`VectorDBIngestor.process_reports`） |
| BM25（按公司合并） | `src/ingestion.py`（`BM25Ingestor.process_reports`） |
| 检索（向量/BM25/混合 RRF） | `src/retrieval.py`（`VectorRetriever`、`BM25Retriever`、`HybridRetriever`） |
| 重排 | `src/reranking.py`（`JinaReranker`、`LLMReranker`） |
| 问答主逻辑 | `src/questions_processing.py`（`QuestionsProcessor`，`get_answer_for_company` 127、`_extract_references` 79） |
| Prompt / Schema | `src/prompts.py` |
| API 封装 | `src/api_requests.py`（`APIProcessor`、`BaseDashscopeProcessor`） |
| 报告规整（已接线） | `src/parsed_reports_merging.py`（`PageTextPreparation.export_to_markdown`） |
| 表格序列化（已接线） | `src/tables_serialization.py`（`TableSerializer.process_directory_parallel`） |

---

## 10. 上手优先级建议

1. 读 §3 理解「两条文本化路径 + 一家公司一个库」——这是本项目数据流的核心。
2. 跑一遍 §8 的流程，确认 `parse-pdfs → process-reports → process-questions --config max` 链通（本次已实测 5/5 题全通过）。
3. 需要切换表格序列化时用 `process-reports --config ser_tab`（先跑 `serialize-tables`），注意其建库目录是 `databases_ser_tab/`，与 `max` 的 `databases/` 隔离。
4. 历史 review 问题已全部闭环（§6 各项均标 ✅）。另注一处未触发隐患：`full_context=True` 时 `VectorRetriever.retrieve_all`（`src/retrieval.py:296`）仍按 Docling 的 `content.pages` 读取，对 markdown 分块产物会 KeyError——当前三个 config 均未启用 `full_context`，本次未动。
