# pipeline.py 分析报告

> 面向：需要理解「PDF 年报 → 解析 → markdown → 分块/建库 → 问答」全流程编排、增量状态机制与配置预设的开发者。
> 覆盖：`src/finproof/pipeline.py`（共 714 行），即流水线的**门面/编排层**（`Pipeline` + 路径与运行配置 + 对话知识/健康报告路径）。
> 最后更新：2026-11-30

## 0. 一句话定位

`Pipeline` 是整条 RAG 流水线的**唯一编排入口**：把「路径派生（`PipelineConfig`）→ 运行参数（`RunConfig`）→
PDF 解析（MinerU 直出 markdown / Docling 先解析再规整）→ 分块 → 向量库/BM25 建库 → 问答」串成三段可独立调用的方法，
并用 `_has_files` / `check_databases` 的**产物存在性检测**实现启动跳过（sha256 输入指纹只用于变化提示与 MinerU 断点续跑）；
本文件自身不含任何解析、分块、检索或 LLM 逻辑，全部委托给 `src/` 下的专职模块。

```
data/stock_data/{subset.json, subset.csv, questions.json, pdf_reports/*.pdf}
        │
        ▼
Pipeline.__init__ (80) ─► _initialize_paths (86) ─► PipelineConfig (24–56)
        │                    suffix = "_ser_tab" if serialized else ""   (28)
        │                    _convert_json_to_csv_if_needed (97)  subset.json → subset.csv
        ▼
① parse-pdfs    Pipeline.parse_pdf_reports (295)  ← 按 run_config.pdf_parser 分发
      ├─ "mineru"（默认，77）──► parse_pdf_reports_mineru(force) (332)   … 306–308 直接 return
      │      ├─ _compute_input_signature (228)    sha256(subset.csv + 全部 *.pdf)
      │      ├─ pending = force / input_changed / 缺 markdown 的 PDF (350–353)  ← 断点续跑
      │      ├─ pdf_mineru.check_credentials() (359)  只读预检，不消耗解析配额
      │      ├─ 逐个 pdf_mineru.parse_pdf (366) ─► shutil.move (368)
      │      │      └─► debug_data/03_reports_markdown{suffix}/{pdf_stem}.md
      │      └─ _update_state (371): parsed=True, markdown=True, 下游三项=False
      └─ "docling"（回退）
             ├─ _stage_is_fresh(sig, "parsed", parsed_reports_path) (311) ──命中则 return
             ├─ 并行分支 parse_pdf_reports_parallel (123) → PDFParser.parse_and_export_parallel
             │  顺序分支 (318–327)                        → PDFParser.parse_and_export
             │      └─► debug_data/01_parsed_reports/*.json  (无 suffix，两套配置共用)
             └─ _update_state(sig, {parsed:True, markdown/chunked/vectorized/bm25:False}) (330)
        ▼
② process-reports  Pipeline.process_parsed_reports (394)
      ├─ products_ok = 5 个 _has_files (408–414) 全真则跳过 (415–422)   force=True 强制重建
      │       签名变化只打印提示 (417–419)，不再自动重建
      ├─ 步骤0 export_parsed_reports_to_markdown (374)
      │        mineru: 打印「跳过 Docling 规整步骤」并 return (381–383)
      │        docling: PageTextPreparation.export_to_markdown → 03_reports_markdown{suffix}/*.md
      ├─ 步骤1 chunk_reports (174)  → TextSplitter.split_markdown_reports → databases{suffix}/chunked_reports/
      ├─ 步骤2 create_vector_dbs (189) → VectorDBIngestor.process_reports
      │        → databases{suffix}/vector_dbs/ + databases{suffix}/company_documents/
      ├─ 步骤3 create_bm25_db (199)  → BM25Ingestor.process_reports → databases{suffix}/bm25_dbs/  (仅 use_bm25_db)
      └─ _update_state(sig, {markdown/chunked/vectorized[/bm25]:True}) (441)
        ▼
③ process-questions  Pipeline.process_questions (518)
      ├─ force=True ─► _build_databases() 全量重建 (520–522)
      ├─ check_databases() (524) ─ 全在 ─► 打印「数据库检测通过…」并跳过 (533–535)
      │        └─ 陈旧 BM25（_bm25_is_stale，537）→ create_bm25_db() 自愈 (537–539)
      ├─ 缺产物 ─► 缺 markdown 则报错 (526–530)；否则 _build_databases(only=missing) (532)
      ├─ QuestionsProcessor(...) (542–561)
      ├─ _get_next_available_filename(answers{config_suffix}.json) (563 → 444)
      └─ process_all_questions(...) → data/stock_data/answers{config_suffix}[_NN].json

旁路（路径 B / 单文件 MinerU 导出，不经状态机）：
  src/finproof/cli.py:56 export-markdown → Pipeline.export_reports_to_markdown (146)
      → pdf_mineru.parse_pdf(pdf_path) (163) → shutil.move → 03_reports_markdown{suffix}/{pdf_stem}.md (170–172)

## 1. 模块职责

- **是什么**：流程编排与状态管理层。负责（a）由 `root_path` 派生全部输入/输出路径；（b）保存运行参数预设；
  （c）按三段式（解析 / 建库 / 问答）调用各专职模块，并按 `RunConfig.pdf_parser`(77) 在 MinerU（默认）与
  Docling（回退）两个解析后端间分发；（d）用产物存在性（`_has_files` / `check_databases`）+ 阶段标记决定是否跳过，`--force` 强制重建；
  （e）作为 CLI（`main.py`）与 Web UI（`app_streamlit.py`）共用的稳定 API 面。
- **不是什么**：不实现 PDF 解析（`src/finproof/parsing/docling_parser.py`、`src/finproof/parsing/mineru_parser.py`）；不做 markdown 规整（`src/finproof/parsing/parsed_merger.py`）；
  不做分块（`src/finproof/chunking/splitter.py`）；不做向量化/BM25 建库（`src/finproof/indexing/ingestion.py`）；不做表格序列化（`src/finproof/tables/serializer.py`）；
  不做检索与生成（`src/finproof/qa/processor.py`）；不定义提示词。除 `_get_next_available_filename`、`_bm25_is_stale`
  与状态读写外，本文件几乎没有独立业务逻辑（MinerU 的断点续跑 `pending` 判定是新增的一处编排逻辑）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `PipelineConfig` | 24–56 | 类（带 `@dataclass`，但用自定义 `__init__`） | 从 `root_path` 派生全部输入/输出路径（含对话知识/健康报告） |
| `RunConfig` | 59–77 | `@dataclass`（装饰器在 58，字段 61–77 均带默认值） | 运行参数：序列化表、父文档检索、BM25、重排、模型、并发、后缀、解析后端、对话知识 |
| `Pipeline` | 79–653 | 类 | 门面：解析 → markdown → 分块 → 建库 → 问答 + 启动检测/增量状态 |
| `preprocess_configs` | 655–656 | `dict[str, RunConfig]` | 建库预设：`ser_tab` / `no_ser_tab` |
| `base_config` | 658–663 | `RunConfig` | `base` 预设（`parallel_requests=10`，`config_suffix="_base"`） |
| `parent_document_retrieval_config` | 665–672 | `RunConfig` | `pdr` 预设（父文档检索，`parallel_requests=20`，`qwen-plus`） |
| `max_config` | 675–685 | `RunConfig` | `max` 预设（PDR + 重排 + BM25，`parallel_requests=4`，`qwen-plus`） |
| `configs` | 688–690 | `dict[str, RunConfig]` | 问答预设：`base` / `pdr` / `max` |
| `if __name__ == "__main__"` | 697–714 | 脚本入口 | 用 `max_config` 连跑三段 |

## 2. 关键类与函数详解

### 2.1 `PipelineConfig`（第 24–56 行）

自定义构造 `__init__(self, root_path, subset_name="subset.csv", questions_file_name="questions.json",
pdf_reports_dir_name="pdf_reports", serialized=False, config_suffix="")`（25）。

| 属性 | 行号 | 取值 |
|---|---|---|
| `root_path` | 27 | 入参原值 |
| `subset_path` | 30 | `root_path / subset_name` |
| `questions_file_path` | 31 | `root_path / questions_file_name` |
| `pdf_reports_dir` | 32 | `root_path / pdf_reports_dir_name` |
| `answers_file_path` | 34 | `root_path / f"answers{config_suffix}.json"` |
| `debug_data_path` | 35 | `root_path / "debug_data"` |
| `databases_path` | 36 | `root_path / f"databases{suffix}"` |
| `vector_db_dir` | 38 | `databases_path / "vector_dbs"` |
| `documents_dir` | 39 | `databases_path / "chunked_reports"` |
| `company_documents_dir` | 40 | `databases_path / "company_documents"` |
| `bm25_db_path` | 41 | `databases_path / "bm25_dbs"` |
| `knowledge_path` | 54 | `databases_path / "knowledge"`（对话知识与健康报告的统一父目录） |
| `dialogue_knowledge_path` | 55 | `knowledge_path / "dialogue_knowledge.json"`（`distill-dialogue` 的产物） |
| `health_report_path` | 56 | `knowledge_path / "health_reports"`（`health-check` 的产物目录） |
| `parsed_reports_dirname` | 43 | `"01_parsed_reports"`（**无 suffix**） |
| `parsed_reports_debug_dirname` | 44 | `"01_parsed_reports_debug"`（**无 suffix**） |
| `merged_reports_dirname` | 45 | `f"02_merged_reports{suffix}"` |
| `reports_markdown_dirname` | 46 | `f"03_reports_markdown{suffix}"` |
| `parsed_reports_path` | 48 | `debug_data_path / parsed_reports_dirname` |
| `parsed_reports_debug_path` | 49 | `debug_data_path / parsed_reports_debug_dirname` |
| `merged_reports_path` | 50 | `debug_data_path / merged_reports_dirname` |
| `reports_markdown_path` | 51 | `debug_data_path / reports_markdown_dirname` |

关键实现要点：

- `src/finproof/pipeline.py:28` `suffix = "_ser_tab" if serialized else ""`——**只**影响 `databases_path`(36)、
  `merged_reports_dirname`(45)、`reports_markdown_dirname`(46) 三处（`knowledge_path`(54) 挂在 `databases_path` 下，
  因此间接随后缀变化）；`01_parsed_reports`(43) 与
  `parsed_reports_path`(48) 不带后缀，所以 `ser_tab` / `no_ser_tab` 两套配置在 Docling 模式下**共用同一份解析 JSON**
  （MinerU 模式不产 `01_parsed_reports`，产物是 46 行那个带后缀的 markdown 目录）。
- `config_suffix`(25) 只影响 `answers_file_path`(34)，不参与任何数据库目录命名。
- 构造参数里只有 `root_path` 被原样保存（27）；`subset_name` / `questions_file_name` / `pdf_reports_dir_name` /
  `serialized` / `config_suffix` 都**不保留为属性**，只能通过派生路径间接观察。
- `src/finproof/pipeline.py:23` 的 `@dataclass` 是**装饰性残留**：类体没有任何带注解的字段，且类内自定义了 `__init__`(25)，
  因此 dataclass **不会**生成也不覆盖 `__init__`（真正生效的是自定义那个），但会基于**空字段元组**生成 `__eq__` / `__repr__`
  → 任意两个 `PipelineConfig` 实例互相相等，`repr()` 恒为 `PipelineConfig()`，调试时看不到任何路径。
- `src/finproof/pipeline.py:58–59` `RunConfig` 现在是**真正的 `@dataclass`**（装饰器 58、类 59），61–77 的字段各自带默认值，
  `RunConfig()` 实例持有独立副本；模块级预设（658/665/675）只覆盖自己显式传的字段，未覆盖的（如 `max_config.full_context`）
  取 dataclass 默认值，**不再**在预设之间共享同一份可变状态。
- 位置参数顺序即 `(root_path, subset_name, questions_file_name, pdf_reports_dir_name, serialized, config_suffix)`，
  调用方（`src/finproof/pipeline.py:88–95`）全部用关键字传参，避免顺序踩坑。

### 2.2 `RunConfig`（第 59–77 行）

| 字段 | 行号 | 默认值 | 实际消费点 |
|---|---|---|---|
| `use_serialized_tables` | 61 | `False` | `src/finproof/pipeline.py:93` → `PipelineConfig.serialized`；`src/finproof/pipeline.py:385` 传给 `PageTextPreparation`（仅 Docling 模式） |
| `parent_document_retrieval` | 62 | `False` | `src/finproof/pipeline.py:548`、`580` → `QuestionsProcessor` |
| `use_vector_dbs` | 63 | `True` | **无任何读取点**（全仓库仅此定义行，疑似死字段） |
| `use_bm25_db` | 64 | `False` | `src/finproof/pipeline.py:407`、`480`、`493`、`521`、`535`、`537`、`556`、`588` |
| `use_doc2query` | 65 | `False` | `src/finproof/pipeline.py:438`、`495`、`539`、`558`、`590`；传给 `create_bm25_db(use_generated_questions=...)` 与 `QuestionsProcessor` |
| `use_dialogue_knowledge` | 66 | `False` | `src/finproof/pipeline.py:559`、`591` → `QuestionsProcessor(use_dialogue_knowledge=...)` |
| `llm_reranking` | 67 | `False` | `src/finproof/pipeline.py:549`、`581` |
| `llm_reranking_sample_size` | 68 | `30` | `src/finproof/pipeline.py:550`、`582` |
| `top_n_retrieval` | 69 | `10` | `src/finproof/pipeline.py:551`、`583` |
| `parallel_requests` | 70 | `1` | `src/finproof/pipeline.py:552`；注意 `answer_single_question` 硬编码为 `1`（584） |
| `pipeline_details` | 71 | `""` | `src/finproof/pipeline.py:568` |
| `submission_file` | 72 | `True` | `src/finproof/pipeline.py:567` |
| `full_context` | 73 | `False` | `src/finproof/pipeline.py:555`、`587` |
| `api_provider` | 74 | `"dashscope"` | `src/finproof/pipeline.py:553`、`585` |
| `answering_model` | 75 | `"qwen-plus"` | `src/finproof/pipeline.py:554`、`586`；`src/finproof/cli.py:129` 可用 `--model` 覆盖 |
| `config_suffix` | 76 | `""` | `src/finproof/pipeline.py:94` → `PipelineConfig.answers_file_path` |
| `pdf_parser` | 77 | `"mineru"` | `src/finproof/pipeline.py:306`、`381`；`src/finproof/cli.py:32` 由 `--parser` 注入 |

关键实现要点：

- `src/finproof/pipeline.py:70` 注释「并行的数量，需要限制，否则 qwen-plus 会超出阈值」，与文件首行注释（1，QPM 500 / 500K TPM）呼应；
  默认值因此是 `1`，而预设里手工放大到 10 / 20 / 4。
- `src/finproof/pipeline.py:77` **`pdf_parser: str = "mineru"`，默认解析器是 MinerU**；它是 `RunConfig` 中除
  `use_serialized_tables` 外**唯一在解析阶段就被读取**的字段（306 分发、381 跳过规整），因此换默认值会直接改变整条数据流。
- `use_serialized_tables`(61) 是**唯一**被 `PipelineConfig` 消费的字段（93）；其余字段只影响建库之后的问答阶段或路径后缀。
- `src/finproof/pipeline.py:80` 的默认参数 `run_config: RunConfig = RunConfig()` 仍在**函数定义时（导入时）求值一次**，
  整个进程共享同一个实例；若调用方原地修改它，会串到后续所有未显式传参的 `Pipeline`。
- `answering_model`(75) 默认值已从 `qwen-turbo` 改为 `qwen-plus`；`parent_document_retrieval_config`(665) 与
  `max_config`(675) 也显式设为 `qwen-plus`，`base_config` 未覆盖、走默认值，因此三个预设实际都用 `qwen-plus`。
- 模块级预设 `base_config`(658) / `parent_document_retrieval_config`(665) / `max_config`(675) 同样是进程级单例，
  经 `src/finproof/cli.py:103–116`、`src/finproof/cli.py:118–138` 直接注入 `Pipeline`；`src/finproof/cli.py:128–129` 用 `dataclasses.replace` 生成一个只改
  `answering_model` 的**副本**（不改单例），所以 `--model` 只影响当次问答。

### 2.3 `Pipeline`（第 79–653 行）

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `__init__` | 80–84 | 保存 `run_config`、初始化路径、必要时转换 subset | `root_path, subset_name, questions_file_name, pdf_reports_dir_name, run_config` | — |
| `_initialize_paths` | 86–95 | 构造 `PipelineConfig`，透传 `serialized` / `config_suffix` | 四个名称参数 | `PipelineConfig` |
| `_convert_json_to_csv_if_needed` | 97–114 | `subset.json` 存在且 `subset.csv` 缺失时转换一次 | — | 无（写 `subset.csv`） |
| `download_docling_models`（`@staticmethod`） | 117–121 | 用 `src/finproof/dummy_report.pdf` 预热 Docling 模型 | — | 无（写 `here()/dummy_report.json`） |
| `parse_pdf_reports_parallel` | 123–144 | 多进程并行解析全部 PDF（仅 Docling 分支） | `chunk_size=2, max_workers=10` | 无（写 `01_parsed_reports`） |
| `export_reports_to_markdown` | 146–172 | 调 MinerU 解析**本地** PDF 并搬 markdown（单文件旁路） | `file_name`（PDF 名或本地路径） | 无（写 `03_reports_markdown`） |
| `chunk_reports` | 174–187 | markdown → 分块 JSON | — | 无（写 `databases{suffix}/chunked_reports`） |
| `create_vector_dbs` | 189–197 | 按公司建 FAISS 向量库 | — | 无（写 `vector_dbs` + `company_documents`） |
| `create_bm25_db` | 199–211 | 按公司建 BM25 索引（`use_generated_questions=True` 时另建 `{公司}_aug.pkl`） | `use_generated_questions=False` | 无（写 `bm25_dbs`） |
| `serialize_tables` | 213–224 | 调 LLM 序列化表格并**回写原 JSON** | `max_workers=10` | 无（原地改 `01_parsed_reports/*.json`） |
| `_compute_input_signature` | 228–246 | sha256(subset.csv + 全部 PDF 内容) | — | `str`（64 位十六进制） |
| `_state_path`（`@property`） | 248–251 | 状态文件路径 | — | `databases{suffix}/.pipeline_state.json` |
| `_load_state` | 253–259 | 读状态，损坏/缺失返回 `{}` | — | `dict` |
| `_save_state` | 261–270 | 写状态（含 `updated_at`） | `signature, stages` | 无 |
| `_update_state` | 272–277 | 合并阶段标记；指纹变了则旧标记全废 | `signature, stage_updates` | 无 |
| `_output_exists`（`@staticmethod`） | 279–284 | 目录非空 / 文件非空 | `output_path` | `bool` |
| `_stage_is_fresh` | 286–293 | 指纹一致 + 阶段已标记 + 产物非空 | `signature, stage_key, output_path` | `bool` |
| `parse_pdf_reports` | 295–330 | ① 解析 PDF，按 `pdf_parser` 分发（可跳过） | `parallel=True, chunk_size=2, max_workers=10, force=False` | 无（MinerU→markdown / Docling→JSON） |
| `parse_pdf_reports_mineru` | 332–372 | ①' MinerU 云端解析，直接产出 markdown，支持断点续跑 | `force=False` | 无（写 `03_reports_markdown`） |
| `export_parsed_reports_to_markdown` | 374–392 | 桥接：`01_parsed_reports` → `03_reports_markdown`（MinerU 模式跳过） | — | 无 |
| `process_parsed_reports` | 394–442 | ② markdown + 分块 + 向量库 (+BM25)；产物存在即跳过 | `force=False` | 无 |
| `_get_next_available_filename` | 444–463 | 已存在则加 `_NN` 后缀 | `base_path` | `Path` |
| `_has_files`（`@staticmethod`） | 466–471 | 目录存在且非空（存在性检测的最小单元） | `path` | `bool` |
| `check_databases` | 473–482 | 检测 `chunked_reports` / `vector_dbs` / `company_documents`（+`bm25_dbs`）是否齐全 | — | `Dict[str, bool]` |
| `_build_databases` | 484–495 | 按 `only` 指定阶段（缺省全部）重建数据库；`only=['bm25_dbs']` 时**只**重建 BM25 | `only=None` | 无 |
| `_bm25_is_stale` | 497–516 | BM25 库是否落后于最新分块（mtime 比较；无 pkl 即过期） | — | `bool` |
| `process_questions` | 518–570 | ③ 检测/补齐数据库后批量问答并落盘（构造器注入对话知识开关） | `force=False` | 无（写 `answers*.json`） |
| `_build_processor` | 572–593 | 按 `run_config` 组装 `QuestionsProcessor`（单问 / 多轮共用，`parallel_requests=1`） | — | `QuestionsProcessor` |
| `answer_conversation` | 595–610 | 多轮问答：挂载分级记忆后调 `processor.answer_conversation` | `question, session_id, kind, memory` | `dict` |
| `ask_agent` | 612–636 | 三层混合智能体问答（`mode=auto/reactive/deliberative`） | `question, session_id, model, max_steps, memory, mode, on_step` | `dict` |
| `answer_single_question` | 638–653 | 单问题即时推理 + 计时日志（同样注入对话知识开关） | `question, kind="string"` | `dict` |

关键实现要点：

**初始化与路径**

- `src/finproof/pipeline.py:82–84`：`__init__` 保存 `run_config`、建 `self.paths`，再调 `_convert_json_to_csv_if_needed()`——即每次构造
  `Pipeline` 都可能触发一次 `subset.json` 读取与 CSV 转换。
- `src/finproof/pipeline.py:104` 转换条件是 `json_path.exists() and not csv_path.exists()`，一旦 CSV 存在就永不再同步；
  `src/finproof/pipeline.py:113–114` 转换异常被 `print` 吞掉后继续运行，后续会在找不到 `subset.csv` 时才暴露。

**① 解析阶段**

- `src/finproof/pipeline.py:306–308` **先分发**：`run_config.pdf_parser == "mineru"`（默认，77）时调 `parse_pdf_reports_mineru(force=force)`
  后直接 `return`，下面整段 Docling 逻辑不执行；`parallel` / `chunk_size` / `max_workers` 三个形参只对 Docling 分支有效。
- `src/finproof/pipeline.py:310` 先算指纹；`src/finproof/pipeline.py:311–313` 用 `_stage_is_fresh(sig, "parsed", parsed_reports_path)` 判断跳过
  （跳过文案见 312）。这一段是 **Docling 分支专有**。
- `src/finproof/pipeline.py:315–316` 默认并行：`parse_pdf_reports_parallel(chunk_size, max_workers)`
  （123–144：`PDFParser(output_dir=parsed_reports_path, csv_metadata_path=subset_path)` + `debug_data_path`，再 `glob("*.pdf")`）。
- `src/finproof/pipeline.py:318–327` 顺序分支：`--sequential`，重建 `PDFParser` 后调 `parse_and_export`（326），便于单进程调试。
- `src/finproof/pipeline.py:330`：Docling 分支解析成功后一次性把 `parsed=True` 与全部下游标记置 `False`，保证「重新解析 → 下游全部失效」。
- 注意 `src/finproof/pipeline.py:311` 的跳过分支**不刷新**下游标记，因此解析被跳过时下游是否新鲜完全由 ② 自己判断。
- **MinerU 分支（332–372）**：`341–344` 先算指纹并 `sorted(glob("*.pdf"))`，一份 PDF 都没有时直接 `FileNotFoundError`；
  `src/finproof/pipeline.py:348` 用状态里的 `input_signature` 与新指纹比较得到 `input_changed`；`350–353` 组装 `pending`
  （`force` / 输入变化 / 目标 md 不存在）。**`pending` 为空时只补 `parsed`+`markdown` 标记并 return（354–357），
  重跑不会重复消耗 MinerU 配额**；否则 `src/finproof/pipeline.py:359` 先 `pdf_mineru.check_credentials()` 只读预检
  （`src/finproof/parsing/mineru_parser.py:77`，只发一次探测请求、不消耗解析配额；key 缺失/过期立即抛 `RuntimeError`），`361` 建目录，
  `363–369` 逐份 `pdf_mineru.parse_pdf`(366) 后 `shutil.move`(368) 到 `{pdf_stem}.md`，最后 `src/finproof/pipeline.py:371` 写
  `parsed=True, markdown=True, chunked/vectorized/bm25=False`。

**② 建库阶段**

- `src/finproof/pipeline.py:408–414` `products_ok` 由 5 个 `_has_files` 与/或组成：markdown(409)、文档目录(410)、向量库(411)、
  公司文档(412)、BM25(413，仅 `use_bm25_db=True` 时要求)；`415–422` 命中即打印「建库产物均已存在…」并 return，
  输入指纹变了也只打印提示（417–419），**不再自动重建**；`force=True` 才走完整重建。
- `src/finproof/pipeline.py:426–427` 步骤0：`export_parsed_reports_to_markdown`
  （374–392：**MinerU 模式在 `381–383` 直接打印「MinerU 模式下 markdown 已在解析阶段由 MinerU 直接生成，跳过 Docling 规整步骤。」并 return**；
  Docling 模式才 `PageTextPreparation(use_serialized_tables=..., serialized_tables_instead_of_markdown=False)`(384–387)，
  再 `export_to_markdown(reports_dir=parsed_reports_path, output_dir=reports_markdown_path)`(388–391)）。
- `src/finproof/pipeline.py:429–430` 步骤1：`chunk_reports`（174–187）→ `TextSplitter.split_markdown_reports(all_md_dir=reports_markdown_path,
  output_dir=documents_dir, subset_csv=subset_path)`。
- `src/finproof/pipeline.py:432–433` 步骤2：`create_vector_dbs`（189–197）→ `VectorDBIngestor.process_reports(input_dir,
  output_dir=vector_db_dir, company_docs_dir=company_documents_dir)`。
- `src/finproof/pipeline.py:435–439` 步骤3（可选）：`use_bm25_db=True` 时 `create_bm25_db(use_generated_questions=self.run_config.use_doc2query)`（438）→
  `BM25Ingestor.process_reports(input_dir=documents_dir, output_file=bm25_db_path)`，同时 `stage_updates["bm25"]=True`（439）。
- `src/finproof/pipeline.py:441` 一次写回全部阶段标记；四个 `print` 步骤（426 / 429 / 432 / 437）与人读顺序一致。

**③ 问答阶段**

- `src/finproof/pipeline.py:520–522` 启动检测：`force=True` 先打印「强制重建数据库（force=True）…」再 `_build_databases()` 全量重建；
  否则 `check_databases()`(524) 求 `missing`（525），缺失时先确认 markdown 存在（526–530，缺失直接 `FileNotFoundError` 提示先跑
  parse-pdfs），再 `_build_databases(only=missing)`(532)；全部存在则打印「数据库检测通过…」跳过重建（533–535）。
- `src/finproof/pipeline.py:537–539`：即使检测通过，`use_bm25_db=True` 且 `_bm25_is_stale()` 为真时仍**就地补建** BM25 库
  （538 是「早于最新分块」文案），但**不更新状态文件**（见 §6）。
- `src/finproof/pipeline.py:542–561` 构造 `QuestionsProcessor`：18 个参数全部来自 `paths` + `run_config`；
  `new_challenge_pipeline=True` 硬编码（546）；`use_dialogue_knowledge` / `dialogue_knowledge_path` 在 559–560。
- `src/finproof/pipeline.py:563` 输出文件名永远经 `_get_next_available_filename`（444–463）取「下一个可用名」，
  即 `answers_qwen_plus.json` 已存在时写 `answers_qwen_plus_01.json`，**从不覆盖**。
- `src/finproof/pipeline.py:584` 在 `answer_single_question` 中把 `parallel_requests` 硬编码为 `1`，
  忽略 `run_config.parallel_requests`；该方法还输出三段 `[计时]` 日志（647、651、652）。

**启动时数据库检测（466–516）**

- `_has_files(path)`（466–471，`@staticmethod`）：`path.exists() and any(path.iterdir())`，`OSError` 时返回 `False`；
  只看「目录存在且非空」，不看内容、不看输入签名。
- `check_databases()`（473–482）：返回 `{chunked_reports, vector_dbs, company_documents[, bm25_dbs]: bool}`，
  仅 `use_bm25_db=True` 时才把 `bm25_dbs` 纳入检测（480–481）。
- `_build_databases(only=None)`（484–495）：`only` 缺省为 `{chunked_reports, vector_dbs, bm25_dbs}`；
  含 `chunked_reports` → 分块（487–489）；含 `vector_dbs` 或 `company_documents` → 建向量库（490–492）；
  含 `bm25_dbs` 且开关打开 → 建 BM25（493–495）。因此只缺 `company_documents` 也会触发整个向量库重建。
  **`only=['bm25_dbs']` 时只走 493–495**，这正是新 CLI `build-bm25`（`src/finproof/cli.py:193–202`，调用点 `src/finproof/cli.py:202`）
  的实现方式：不动分块与向量库，仅重建 `{公司}.pkl`；其中 `use_generated_questions=self.run_config.use_doc2query`（495）
  决定是否同时产出 `{公司}_aug.pkl`。
- 两个消费点：`process_parsed_reports` 用 5 个 `_has_files` 组合成 `products_ok`（408–414）做「产物存在即跳过」；
  `process_questions` 先 `check_databases()` 再 `_build_databases(only=missing)` 补齐（524–532），`force=True` 时全量重建（520–522）。

**增量状态机制（228–293）**

- `_compute_input_signature`（228–246）：`hashlib.sha256()` 依次喂入 `b"subset\x00"` + `subset.csv` 字节 + `b"\x00"`
  （236–239，仅当 CSV 存在），再按 `sorted(glob("*.pdf"))` 顺序喂入 `pdf_path.name`(242) + 文件全字节(244)；
  文件名参与哈希，所以 PDF 改名也会触发重建。
- `_state_path`（248–251）：`databases{suffix}/.pipeline_state.json`——**随配置后缀隔离**，
  `ser_tab` 与 `no_ser_tab` 各有一份状态。
- `_load_state`（253–259）：文件不存在或 `json.JSONDecodeError` / `OSError` 时返回 `{}`（`except` 在 258）。
- `_save_state`（261–270）：先 `mkdir(parents=True, exist_ok=True)`(262)，写入
  `{"input_signature": str, "stages": {阶段名: bool}, "updated_at": "%Y-%m-%d %H:%M:%S"}`（263–270）。
- `_update_state`（272–277）：`src/finproof/pipeline.py:275` 若旧 `input_signature` 与新值不同则 `stages = {}`（旧标记全作废），
  再 `update(stage_updates)`(276) 并落盘。
- `_output_exists`（279–284）：目录 → `any(output_path.iterdir())`（有任何条目即算存在，283）；文件 → `size > 0`（284）。
- `_stage_is_fresh`（286–293）：三道闸——指纹一致(289)、`stages[stage_key]` 为真(291)、产物非空(293)。
- 实际落盘的阶段键共有 5 个：`parsed`、`markdown`、`chunked`、`vectorized`、`bm25`，写入点为 330、356、371、435–441。
  其中只有 `parsed` 仍被 `_stage_is_fresh` 消费（Docling 分支 311）；`process_parsed_reports` 的启动跳过已改为
  `_has_files` 存在性检测（408–414），**不再读这些阶段标记**。MinerU 分支在 371 就写入 `markdown=True`。
- 磁盘样本 `data/stock_data/databases/.pipeline_state.json` 当前 `stages` 含 5 键且 `bm25` 为 `false`——
  因为 `process_questions` 的 BM25 补建/`--force` 重建路径都没有调用 `_update_state`，`bm25` 标记一直没被写上。

### 2.4 对话知识与健康报告路径（2026-11-30 新增）

- `src/finproof/pipeline.py:54–56` 在 `PipelineConfig.__init__` 末尾新增三个属性：`knowledge_path = databases_path / "knowledge"`、
  `dialogue_knowledge_path = knowledge_path / "dialogue_knowledge.json"`、`health_report_path = knowledge_path / "health_reports"`。
  它们挂在 `databases_path` 下，因此只随 `serialized` 后缀变化（`databases` / `databases_ser_tab`），**不随 `config_suffix` 变化**。
- `src/finproof/pipeline.py:66` `RunConfig.use_dialogue_knowledge: bool = False` 紧跟在 `use_doc2query` 之后，默认关闭。
- `src/finproof/pipeline.py:559–560`（`process_questions`）与 `src/finproof/pipeline.py:591–592`（`_build_processor`，单问 / 多轮共用）两处
  `QuestionsProcessor(...)` 构造都显式传入 `use_dialogue_knowledge=self.run_config.use_dialogue_knowledge` 与
  `dialogue_knowledge_path=self.paths.dialogue_knowledge_path`，因此开不开、读哪个文件完全由 `RunConfig` + 路径派生决定。
- 生产/消费闭环：`src/finproof/cli.py:141–160` 的 `distill-dialogue` 把历史问答蒸馏结果写到
  `pipeline.paths.dialogue_knowledge_path`（`src/finproof/cli.py:153`），并渲染同名 `.md`（`src/finproof/cli.py:157`）；`src/finproof/cli.py:163–190` 的 `health-check` 把报告写到
  `pipeline.paths.health_report_path`（`src/finproof/cli.py:188`）。两者都用 `Pipeline(root_path)` 默认配置（`serialized=False`），
  即默认读写 `databases/knowledge/`。
- 问答侧真正读取该文件的是 `QuestionsProcessor`：构造时按 `use_dialogue_knowledge and dialogue_knowledge_path` 创建
  `DialogueKnowledgeStore`，并在 `get_answer_for_company` 里把 `build_context(question)` 的前缀拼到 `rag_context` 前面
  （`src/finproof/qa/processor.py:43–46`、`184–186`，详见 `docs/src/questions_processing.md` §2.11）。

## 3. 数据流

```
root_path ──PipelineConfig(24–56)──► 全部路径（subset/questions/pdf_reports/debug_data/databases）

subset.csv ──_compute_input_signature(236–239)──┐
pdf_reports/*.pdf ──(241–245)───────────────────┴──► signature(sha256)

   ┌──────────────────────── ① parse-pdfs (295–330) ────────────────────────┐
   │ pdf_parser == "mineru" (306) ─► parse_pdf_reports_mineru(332–372)      │
   │   pending(350–353) 非空 ─► check_credentials(359) ─► parse_pdf(366)    │
   │                          ─► shutil.move(368) ─► 03_reports_markdown/   │
   │   pending 为空 ─► return（不烧配额，354–357）                            │
   │ pdf_parser == "docling"                                                 │
   │   signature ──_stage_is_fresh(311)── 命中 ─► return（不碰下游）          │
   │   未命中 ─► parse_pdf_reports_parallel(123–144) 或顺序分支(318–327)      │
   │            └─► 01_parsed_reports/{stem}.json (+01_parsed_reports_debug/) │
   │ _update_state：MinerU 371（markdown=True）/ Docling 330（markdown=False）│
   └─────────────────────────────────────────────────────────────────────────┘
                                        ▼
   ┌─────────────────── ② process-reports (394–442) ─────────────────────────┐
   │ 5×_has_files(408–414) 全真 ─► return（415–422；签名变了只提示 417–419） │
   │ export_parsed_reports_to_markdown(374)                                   │
   │     mineru：打印跳过提示 return(381–383)（markdown 已由 ① 产出）        │
   │     docling：01_parsed_reports/*.json ─► 03_reports_markdown/{sha1_name}.md│
   │ chunk_reports(174)   ─► databases{suffix}/chunked_reports/*.json         │
   │ create_vector_dbs(189)──► databases{suffix}/vector_dbs/*  + company_documents/*.json
   │ create_bm25_db(199)  ─► databases{suffix}/bm25_dbs/{company}.pkl  (可选) │
   │ _update_state(441)                                                       │
   └─────────────────────────────────────────────────────────────────────────┘
                                        ▼
   ┌─────────────────── ③ process-questions (518–570) ───────────────────────┐
   │ force=True ─► _build_databases() 全量重建 (520–522)                      │
   │ check_databases(524) ─ 全在 ─► 打印检测通过、跳过重建 (533–535)           │
   │     └─ _bm25_is_stale(497) ─► create_bm25_db(537–539)  (use_bm25_db 时)  │
   │ 缺失 ─► 无 markdown 报错(526–530)；否则 _build_databases(only=missing)(532)│
   │ questions.json ─► QuestionsProcessor(542–561) ─► process_all_questions   │
   │                    └─ 读 vector_db_dir + company_documents_dir (+bm25_db) │
   │ answers{config_suffix}.json ──已存在──► _get_next_available_filename(444)│
   │                    └─► answers{config_suffix}_NN.json                    │
   └─────────────────────────────────────────────────────────────────────────┘

旁路（不经状态机、不写 .pipeline_state.json）：
  MinerU: PDF 路径 ─export_reports_to_markdown(146)─► pdf_mineru.parse_pdf(163)
          ─shutil.move(171)─► 03_reports_markdown{pdf_stem}.md   ← 与 ① 的 MinerU 产物同目录、同命名规则
```

对话知识/健康报告是**独立于三段主流程的旁路**：`distill-dialogue`（`src/finproof/cli.py:141–160`）从 `answers_*.json` 蒸馏出
`databases/knowledge/dialogue_knowledge.json`（`src/finproof/cli.py:153`）；`health-check`（`src/finproof/cli.py:163–190`）扫描
`databases/chunked_reports` 后在 `databases/knowledge/health_reports/` 下写 markdown + JSON（`src/finproof/cli.py:188`）。
问答阶段只有显式打开 `RunConfig.use_dialogue_knowledge`（`src/finproof/pipeline.py:66`）时，`QuestionsProcessor` 才会把
`DialogueKnowledgeStore.build_context(question)` 的文本前置拼进 `rag_context`（`src/finproof/qa/processor.py:184–186`），
不改变任何向量库 / BM25 产物。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 标准库 | `logging`(6)、`os`(7)、`json`(8)、`hashlib`(9)、`shutil`(11)、`time`(12)、`pathlib.Path`(3)、`dataclasses.dataclass`(2)、`typing.Dict`(4) | `os` 仅用于 `os.makedirs`(168、361) |
| 第三方库 | `pandas`(10) | 仅 `_convert_json_to_csv_if_needed` 的 `pd.DataFrame`(109) / `to_csv`(111) |
| 第三方库 | `pyprojroot.here`(5) | 项目根定位；用于 `download_docling_models`(120–121) 与 `__main__`(700) |
| 项目内模块 | `PDFParser`(14)、`pdf_mineru`(15)、`PageTextPreparation`(16)、`TextSplitter`(17)、`VectorDBIngestor`(18)、`BM25Ingestor`(19)、`QuestionsProcessor`(20)、`TableSerializer`(21) | 全部为**模块级 import**，任一下游依赖缺失会导致本模块导入失败 |
| 环境变量（间接） | `HF_ENDPOINT` | Docling 模型下载镜像，见 `.env:3`（`src/finproof/parsing/docling_parser.py` 侧使用） |
| 环境变量（间接） | `MINERU_API_KEY` | MinerU 解析必需：`parse_pdf_reports_mineru` 的 `check_credentials`(359) 与 `export_reports_to_markdown` → `parse_pdf`(163) 都会用到，见 `.env:12` |
| 文件/目录 | `subset.json`/`subset.csv`(101–104)、`pdf_reports/*.pdf`(137,241,325,342)、`answers*.json`(34,563)、`01_parsed_reports`(48)、`03_reports_markdown{suffix}`(51)、`databases{suffix}`(36)、`.pipeline_state.json`(251) | 全部由 `PipelineConfig`(24–56) 派生 |
| 文件/目录（对话知识） | `databases{suffix}/knowledge/dialogue_knowledge.json`(55)、`databases{suffix}/knowledge/health_reports/`(56) | `distill-dialogue` / `health-check` 的产物；问答侧由 `use_dialogue_knowledge`(66) 决定是否读取 |
| 状态文件 | `databases{suffix}/.pipeline_state.json` | 结构 `{input_signature, stages{5 键}, updated_at}`（261–270） |
| 模块级全局 | `preprocess_configs`(655)、`base_config`(658)、`parent_document_retrieval_config`(665)、`max_config`(675)、`configs`(688) | 导入即构造的 `RunConfig` 单例 |
| 启动副作用 | `logging.basicConfig(level=logging.DEBUG)`（119、129、319） | 会抬高整个进程的日志级别 |
| 依赖声明 | `requirements.txt` | `pandas==2.2.3`、`pyprojroot==0.3.0`、`click==8.1.7`、`dashscope==1.27.7` 等；`docling` 系列钉版注释见该文件 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/cli.py:7` `from pipeline import Pipeline, RunConfig, configs, preprocess_configs`
- `src/finproof/cli.py:25` `download_models` 命令 → `Pipeline.download_docling_models()`
- `src/finproof/cli.py:32` `--parser [mineru|docling]`（`default='mineru'`）→ `src/finproof/cli.py:40` `RunConfig(pdf_parser=parser)`；
  `src/finproof/cli.py:44` → `pipeline.parse_pdf_reports(parallel, chunk_size, max_workers, force)`
- `src/finproof/cli.py:47–48` + `src/finproof/cli.py:51` 定义 `serialize-tables` 命令 → `Pipeline(root_path)` + `pipeline.serialize_tables(max_workers)`（调用点 `src/finproof/cli.py:54`）
- `src/finproof/cli.py:56` + `src/finproof/cli.py:66` + `src/finproof/cli.py:73` `export-markdown` 命令 → 无参数时 `pipeline.paths.pdf_reports_dir.glob('*.pdf')`(66)，
  逐个 `pipeline.export_reports_to_markdown(name)`(73)
- `src/finproof/cli.py:103–105` + `src/finproof/cli.py:116` `process_reports` 命令 → `preprocess_configs[config]` → `pipeline.process_parsed_reports(force)`
- `src/finproof/cli.py:120` `--model`（`default=None`）→ `src/finproof/cli.py:129` `replace(run_config, answering_model=model)` 覆盖
  `RunConfig.answering_model`（默认仍取 config 预设）；`src/finproof/cli.py:121` 新增 `--force`；`src/finproof/cli.py:124–133` + `src/finproof/cli.py:138`
  `process_questions` 命令 → `configs[config]` → `pipeline.process_questions(force=force)`
- `src/finproof/cli.py:118–138` `process-questions` 另新增 `--dialogue-knowledge`（`src/finproof/cli.py:123`），置位时
  `replace(run_config, use_dialogue_knowledge=True)`（`src/finproof/cli.py:132–133`）再交给 `pipeline.process_questions`。
- `src/finproof/cli.py:193–202` `build-bm25` 命令 → `preprocess_configs[config]` + `use_bm25_db=True`（`src/finproof/cli.py:199`）→
  `pipeline._build_databases(only=['bm25_dbs'])`（`src/finproof/cli.py:202`）；`--doc2query` 经 `use_doc2query` 最终变成
  `create_bm25_db(use_generated_questions=True)`。
- `src/finproof/cli.py:141–160` `distill-dialogue` 命令 → `dialogue_distillation.distill_answers(..., output_path=pipeline.paths.dialogue_knowledge_path)`
  （`src/finproof/cli.py:153`），再用 `write_knowledge_markdown` 生成同名 `.md`（`src/finproof/cli.py:157`）。
- `src/finproof/cli.py:163–190` `health-check` 命令 → `KnowledgeBaseHealthChecker.generate_health_report` →
  `write_report(report, pipeline.paths.health_report_path)`（`src/finproof/cli.py:188`）。
- `app_streamlit.py:181` `pipeline.answer_single_question(user_question, kind="string")`（本仓库中该方法的唯一调用点）
- `src/finproof/pipeline.py:697–714` `__main__`：`Pipeline(root_path, run_config=max_config)`(703) → `parse_pdf_reports()`(706)
  → `process_parsed_reports()`(709) → `process_questions()`(712)

下游（它调用谁）：

- `src/finproof/pipeline.py:14` → `PDFParser`；调用点：`120`（下载模型）、`131–134` + `139–143`（并行）、`320–326`（顺序）
- `src/finproof/pipeline.py:15` → `pdf_mineru`；调用点：`check_credentials`(359)、`parse_pdf`(163 单文件旁路 / 366 批量主路径)
- `src/finproof/pipeline.py:16` → `PageTextPreparation`；调用点：`384–387` 构造、`388–391` `export_to_markdown`
  （目标方法定义在 `src/finproof/parsing/parsed_merger.py:413`）；**仅 `pdf_parser="docling"` 时执行**
- `src/finproof/pipeline.py:17` → `TextSplitter`；`src/finproof/pipeline.py:178` 构造、`182–186` `split_markdown_reports`
  （定义在 `src/finproof/chunking/splitter.py:198`；其内部调 `split_markdown_pages`(180) 产出整页 `pages`）
- `src/finproof/pipeline.py:18` → `VectorDBIngestor`；`src/finproof/pipeline.py:195` 构造、`196` `process_reports`
  （定义在 `src/finproof/indexing/ingestion.py:188`；`_merge_company_pages`(67) 把各报告页合并进 `content.pages`）
- `src/finproof/pipeline.py:19` → `BM25Ingestor`；`src/finproof/pipeline.py:208` 构造、`209` `process_reports`
  （定义在 `src/finproof/indexing/ingestion.py:100`）
- `src/finproof/pipeline.py:20` → `QuestionsProcessor`；`src/finproof/pipeline.py:542–561`（批量）、`574–593`（单问 / 多轮）；
  下游方法 `process_all_questions`（`src/finproof/qa/processor.py:493`）、`process_single_question`（`src/finproof/qa/processor.py:622`）
- `src/finproof/pipeline.py:21` → `TableSerializer`；`src/finproof/pipeline.py:219` 构造、`220–223` `process_directory_parallel`
  （定义在 `src/finproof/tables/serializer.py:256`；其 `process_file`（`src/finproof/tables/serializer.py:221`）在
  `src/finproof/tables/serializer.py:246–247` 把结果**写回原 JSON**）
- 文件系统：`shutil.move`（`src/finproof/pipeline.py:171`、`368`）、`os.makedirs`（168、361）、`Path.glob`（137、241、325、342）、
  `json`（107、257、269）
- PDR 下游：`src/finproof/chunking/splitter.py:180` `split_markdown_pages` 聚出整页文本，`split_markdown_reports`(198) 落盘
  `{"content": {"chunks": [...], "pages": [...]}}`；`src/finproof/indexing/ingestion.py:64` `_merge_company_pages` 把各报告页合并进
  `company_documents/*.json` 的 `content.pages`；`src/finproof/retrieval/hybrid.py:21` `find_parent_page` 按 `page` + `sha1` 取父页。

## 6. 注意事项 / 坑

- `src/finproof/pipeline.py:306–308` **MinerU 模式下并行参数全部失效**：只要 `pdf_parser == "mineru"` 就直接
  `parse_pdf_reports_mineru(force)` 并 `return`，`parallel` / `chunk_size` / `max_workers` 三个形参(295)被静默忽略；
  `src/finproof/cli.py:44` 仍照传、`src/finproof/cli.py:43` 还会把这三个值打印出来，容易误以为 MinerU 走了并行分片。
- `src/finproof/pipeline.py:350–353` **断点续跑只补缺失的 md**：`pending` 由 `force or input_changed or not self._output_exists(targets[pdf])`
  决定，所以中途失败后重跑不会重复消耗 MinerU 配额；但 `src/finproof/pipeline.py:348` 的 `input_changed` 取自状态文件里的
  `input_signature`，**状态文件被删/损坏时会被视为「输入已变」→ 全量重解析**。
- `src/finproof/pipeline.py:359` **凭证预检不烧配额**：`pdf_mineru.check_credentials()`（`src/finproof/parsing/mineru_parser.py:77`）只发一次只读请求
  （`/extract-results/batch/credential-probe`），`MINERU_API_KEY` 缺失或已过期（HTTP 401/403、`A0202`/`A0211`）时立即抛
  `RuntimeError` 并提示更新 `.env`，不会传了一半才失败。
- `src/finproof/pipeline.py:381–383` **MinerU 模式下 markdown 规整是空操作**：`export_parsed_reports_to_markdown` 直接打印
  「MinerU 模式下 markdown 已在解析阶段由 MinerU 直接生成，跳过 Docling 规整步骤。」并 `return`。连带后果是
  MinerU 流程**不产出 `01_parsed_reports`**，`serialize_tables`(213–224) 的表格序列化结果无人消费——
  `preprocess_configs['ser_tab']` 在 MinerU 默认流程里**不影响 markdown 内容**（要吃到序列化表格必须 `--parser docling`）。
- `src/finproof/pipeline.py:330`、`371` **`parsed` 标记语义随解析器漂移**：Docling 分支表示「`01_parsed_reports` 已就绪」，
  MinerU 分支表示「`03_reports_markdown` 已就绪」并把 `markdown` 一并置真；因为 MinerU 在 306 就 return，
  `_stage_is_fresh(..., "parsed", parsed_reports_path)`(311) 根本不会执行，同一个键的含义取决于上次用的解析器。
- `src/finproof/pipeline.py:537–539` **BM25 自愈仍不写状态**：`process_questions` 里补建 BM25 后**没有调用 `_update_state`**，
  于是 `.pipeline_state.json` 不会出现 `bm25: true`。但跳过判断已改为 `process_parsed_reports` 的 `_has_files`
  存在性检测（408–414），**不会再出现「每次 process_reports 都重建 BM25」**，影响仅剩状态文件可读性。磁盘样本
  `data/stock_data/databases/.pipeline_state.json` 的 `stages` 含 5 键但 `bm25` 恒为 `false`，正好印证。
- `src/finproof/pipeline.py:497–516` **`_bm25_is_stale` 只看 mtime**：任一 `chunked_reports/*.json` 比最老的 `bm25_dbs/*.pkl` 新
  即判过期（514–516），不比较条目数；若分块被还原成更旧时间戳、或分块数相同而内容不同，mtime 判据仍会漏判。
  数量层面的兜底在 `src/finproof/retrieval/hybrid.py:102–113`：加载时校验 `len(scores) != len(chunks)` 直接抛 `RuntimeError`；
  否则 `src/finproof/retrieval/hybrid.py:113` 的 `chunk = chunks[index]` 会抛 `IndexError: list index out of range`
  （换解析器后分块总数由 650 变 352，旧索引即触发此问题）。
- `src/finproof/pipeline.py:146` **命名与语义不符**：形参叫 `file_name`，但 docstring（147–152）已改为「本地 PDF 路径」，
  且 `src/finproof/pipeline.py:163` 传给 `pdf_mineru.parse_pdf(pdf_path)` 的是完整 `Path`（`src/finproof/parsing/mineru_parser.py:325–326` 要求真实存在的文件）。
  路径解析顺序（153–156）是「绝对路径 → `pdf_reports_dir/相对路径`（存在才用）→ `cwd/相对路径`」，
  传错名字时会落到 `cwd` 再抛 `FileNotFoundError`（157–160）。
- `src/finproof/pipeline.py:164–166` **静默失败**：MinerU 返回的 markdown 路径不存在时只 `print` 后 `return`，
  不抛异常；`src/finproof/cli.py:71–73` 的批量循环因此不会中断，也不会报告哪份失败。
- `src/finproof/pipeline.py:146` 与 `src/finproof/pipeline.py:374` **两条 MinerU 通道分工不同**：`export_reports_to_markdown` 是单文件旁路
  （命名 `{pdf_stem}.md`，170），`parse_pdf_reports_mineru` 是批量主路径（同样 `{pdf_stem}.md`，366–368）。
  Docling 分支仍写 `{sha1_name}.md`（`src/finproof/parsing/parsed_merger.py:434`）；MinerU 模式下 374 已跳过，
  两种命名不会同时产出，但**混用 `--parser docling` 与 export-markdown 旁路时**仍会同目录混排、同名覆盖，
  且旁路不写状态、不使 `markdown` 阶段失效。
- `src/finproof/pipeline.py:213–224` `serialize_tables` **改产物但不改状态**：`src/finproof/tables/serializer.py:161`、`213` 把
  `tables[].serialized` 原地写回 `01_parsed_reports/*.json`，而该目录无 suffix（43），`ser_tab` 与 `no_ser_tab`
  共用；状态文件里的 `parsed` 标记与 `input_signature` 都不变，序列化对状态机**完全不可见**。
- `src/finproof/pipeline.py:228–246` **性能陷阱**：`_compute_input_signature` 逐份 `read_bytes()` 读全部 PDF，
  且 `parse_pdf_reports_mineru`(341)、`parse_pdf_reports`(310) 与 `process_parsed_reports`(406) 各调一次——
  年报体积大、份数多时，「检查是否需要干活」的成本接近「全量读盘」，增量跳过省的是解析/嵌入，不是 IO。
- `src/finproof/pipeline.py:80` **可变默认参数**：`run_config: RunConfig = RunConfig()` 在模块导入时构造一次并被所有
  未传参的 `Pipeline` 共享；配合模块级单例预设（655/658/665/675/688），原地修改会跨实例串味。
- `src/finproof/pipeline.py:101–102` **与 `subset_name` 不一致**：`PipelineConfig` 用 `subset_name`（25、30）派生 `subset_path`，
  但 `_convert_json_to_csv_if_needed` 硬编码 `"subset.json"` / `"subset.csv"`；自定义 `subset_name` 时永不触发转换。
  同时 `src/finproof/pipeline.py:113–114` 把转换异常 `print` 掉继续跑。
- `src/finproof/pipeline.py:23` **装饰器残留**：`@dataclass` 加在没有任何字段注解的 `PipelineConfig` 上，
  生成的 `__init__`/`__repr__`/`__eq__` 与实际状态无关（自定义 `__init__` 生效），易误导读者当成 dataclass 使用。
- `src/finproof/pipeline.py:63` **死字段**：`RunConfig.use_vector_dbs` 全仓库只有定义行，无任何读取点；
  `process_parsed_reports`(394) 无条件建向量库，无法通过该开关关闭。
- `src/finproof/pipeline.py:279–284` **新鲜度误判**：`_output_exists` 只要求目录里「有任意条目」，
  陈旧/残留/空产物同样算非空；`_has_files`(466–471) 与 `check_databases`(473–482) 更进一步把「存在即跳过」用于 ②/③，
  报告改名、删除或只建了一半的库都不会触发重建（同类问题亦见 `docs/src/parsed_reports_merging.md` 里对 `_output_exists` 的说明）。
- `src/finproof/pipeline.py:408–414` **「产物存在即跳过」会漏掉数据更新**：5 个目录非空就直接 return（415–422），输入指纹变化
  只在 417–419 打印提示、**不重建**；改了 PDF 或 `subset.csv` 后必须 `--force`，否则继续用旧库。
- `src/finproof/pipeline.py:520–522` **`process_questions --force` 只重建数据库**：不重跑 ①、不重做步骤0 的 markdown 规整
  （Docling 流程沿用旧 `03_reports_markdown` 重新分块），也不写状态；MinerU 流程下 markdown 由 ① 产出，通常无感。
- `src/finproof/pipeline.py:444–463` **无上限循环 + TOCTOU**：`_get_next_available_filename` 的 `while True` 没有计数器上限；
  且「检查存在 → 之后写入」之间存在竞态，两个 `process-questions` 并发会写到同一个 `_NN` 文件。
- `src/finproof/pipeline.py:563` **答案文件只增不减**：`answers{config_suffix}.json` 存在即改用 `_01`、`_02`……
  每跑一次问答就多一个文件（`data/stock_data/` 下已可见 `answers_qwen_plus.json`、`_01` 及历史 `answers_qwen_turbo*.json` 与配套 `_debug` 文件）。
- `src/finproof/pipeline.py:584` **配置不一致**：`answer_single_question` 硬编码 `parallel_requests=1`，
  完全忽略 `run_config.parallel_requests`（与 `process_questions` 的 552 行行为不同）。
- `src/finproof/pipeline.py:384–387` **固定 `serialized_tables_instead_of_markdown=False`**：即使
  `use_serialized_tables=True`（`preprocess_configs['ser_tab']`），也只是「优先拼接序列化表格文本」，
  不会用序列化文本取代 markdown（对照 `src/finproof/parsing/parsed_merger.py:12` 的 `__init__` 语义）。
- `src/finproof/pipeline.py:119`、`129`、`319` **日志副作用**：三处 `logging.basicConfig(level=logging.DEBUG)`
  会把整个进程（含第三方库）日志级别抬到 DEBUG，且 `basicConfig` 只在首次调用生效、后续调用静默无效。
- `src/finproof/pipeline.py:1` **游离注释**：文件首行是 DashScope Qwen-Plus 限流说明（QPM 500 / TPM 500,000），
  与紧随其后的 import 无关，唯一呼应点是 `RunConfig.parallel_requests` 的注释（70）。
- `src/finproof/pipeline.py:117–121` `download_docling_models` 强依赖存在的样本文件 `src/finproof/dummy_report.pdf`
  （仓库内已存在，268,963 字节），且 `src/finproof/parsing/docling_parser.py:178–183` 只要有一份失败就整批抛 `RuntimeError`。
- `src/finproof/pipeline.py:318–327` 顺序分支与并行分支**参数不一致**：顺序分支不接受 `chunk_size` / `max_workers`，
  所以 CLI 的 `--chunk-size` / `--max-workers` 在 `--sequential` 下被静默忽略（`src/finproof/cli.py:44` 仍照传）——
  与 MinerU 模式下三个参数一并失效是同一类问题。
- `src/finproof/pipeline.py:524` 起 `process_questions` 已有 `check_databases()` 预检，但 `answer_single_question`(638) 没有，
  Web UI 路径（`app_streamlit.py:181`）未建库时仍会把错误抛给 `QuestionsProcessor` 内部。
- `src/finproof/pipeline.py:123–144` **docstring 与签名不符**：参数说明写 `num_workers`，实际形参名是 `max_workers`(123)；
  而 `src/finproof/pipeline.py:318–327` 的顺序分支根本不接收这两个参数（上文已述），文档读者容易被双重误导。
- `src/finproof/pipeline.py:661`、`669`、`682` **`pipeline_details` 文案与实际模型仍不完全一致**：分别写 `llm = GPT-4o-mini` /
  `llm = GPT-4o` / `llm = qwen-plus`；`answering_model` 在 670、683 都是 `"qwen-plus"`（默认值 75 也是 `qwen-plus`），
  所以 `max_config` 前后一致，但 `pdr` 的 details 仍写 GPT-4o、`base` 的 details 写 GPT-4o-mini 而模型实际是 `qwen-plus`
  → 这两个字符串只会被写进答案文件（568）当作说明，内容不可靠。
- `src/finproof/pipeline.py:435–441` **旧 BM25 标记不会被清除**：只有 `use_bm25=True` 时 `stage_updates` 才含 `"bm25": True`；
  由于 276 行是 `stages.update(...)` 而非重建，上一次开启 BM25 留下的 `bm25: true` 会一直保留——
  与 537–539 的「补建不写状态」是两个方向的偏差；不过跳过判断已不看这些标记（408–414），影响限于状态文件可读性。
- `src/finproof/pipeline.py:236` **元数据段指纹静默缺失**：`if self.paths.subset_path.exists()` 为假时直接跳过 `subset.csv` 的字节，
  所以 `subset.csv` 缺失（或 105–113 的转换失败）期间的任何元数据修正都不会改变指纹、不会触发重建。
- `src/finproof/pipeline.py:674` 遗留标注注释 `## 这里`（位于 `max_config` 定义之前），无任何作用，属清理遗漏。
- `src/finproof/cli.py:129` **`--model` 不落盘**：`dataclasses.replace` 只生成当次运行的副本，`configs[...]` 单例与
  `answers*.json` 里的 `pipeline_details` 都不会反映新模型，事后无法从答案文件判断用了哪个模型（只有 CLI 回显 136–137 行）。

### 6.1 对话知识 / build-bm25（2026-11-30 新增）

- **知识注入默认关闭，且失败是静默的**：`RunConfig.use_dialogue_knowledge` 默认 `False`（66），只有 CLI 显式
  `--dialogue-knowledge` 才会 `replace` 成 `True`。即便打开，`DialogueKnowledgeStore` 在文件不存在时也只打印
  「未找到历史知识库 …，跳过知识注入」并返回空（`src/finproof/knowledge/distillation.py:229–242`），问答照常继续——
  日志里看不到 `[对话知识] 注入历史知识 N 字符` 就说明既没知识文件、也没命中。
- **注入发生在每个 `get_answer_for_company` 调用内**（`src/finproof/qa/processor.py:184–186`）：比较题会先给
  每家公司生成子问题并各自调用它（`519–536`），因此分答同样带知识块；但最终的比较汇总调用（`557–562`）
  只接收各公司答案 dict，**不再**额外注入。
- **知识库目录按 `serialized` 后缀隔离、不按 `config_suffix`**：`knowledge_path` 挂在 `databases_path` 下（54–56），
  所以 `ser_tab` 建的 `databases_ser_tab/knowledge/` 与问答默认配置读的 `databases/knowledge/` 不是同一份；
  `distill-dialogue` / `health-check` 用 `Pipeline(root_path)` 默认 `serialized=False`，跨预设运行时要人工对齐。
- **`build-bm25` 只补 BM25、且不写状态**：它调用 `_build_databases(only=['bm25_dbs'])`（`src/finproof/cli.py:202`），
  只走 493–495 的 bm25 分支，**前提是 `chunked_reports/` 已存在**（`create_bm25_db` 直接读分块产物）；
  单独在新目录跑 `build-bm25` 会建出空库或报错。建完同样不调用 `_update_state`，`.pipeline_state.json` 的
  `bm25` 标记不会变真。`--doc2query` 只决定是否额外产出 `{公司}_aug.pkl`（`use_generated_questions`，495），
  不会改变基础 `{公司}.pkl`。
- **两套“自愈”入口不等价**：`process_questions` 的 `_bm25_is_stale()` 只在“所有库都存在”的分支触发（537–539），
  且要求 `use_bm25_db=True`；`build-bm25` 则是无条件重建一次，不比较 mtime。索引条目数与分块数不一致时
  （换解析器后常见），后者才是可靠的修复手段。

## 7. 最小使用示例

库内调用（Python）：

```python
from pathlib import Path
from finproof.pipeline import Pipeline, RunConfig, max_config, preprocess_configs

root = Path("data/stock_data")

# 建库：默认 MinerU（解析阶段直接产出 03_reports_markdown/{pdf_stem}.md）
pipe = Pipeline(root, run_config=preprocess_configs["no_ser_tab"])
pipe.parse_pdf_reports(force=False)        # ① 只补缺失的 md（断点续跑）→ 03_reports_markdown
pipe.process_parsed_reports(force=False)   # ② markdown 已就绪 → 分块 + 向量库（+BM25）

# 想走 Docling（01_parsed_reports → markdown 规整）时显式指定解析器：
pipe = Pipeline(root, run_config=RunConfig(pdf_parser="docling"))
pipe.parse_pdf_reports(force=False)        # ① 输入指纹没变就跳过 → 01_parsed_reports

# 问答（max 预设：PDR + LLM 重排 + BM25，answers 写 answers_qwen_plus[_NN].json）
pipe = Pipeline(root, run_config=max_config)
pipe.process_questions()

# 对话知识注入：先 `python main.py distill-dialogue` 生成 json，再打开开关
from dataclasses import replace
pipe = Pipeline(root, run_config=replace(max_config, use_dialogue_knowledge=True))
pipe.process_questions()
```

CLI（推荐入口，命令与选项见 `main.py`）：

```bash
python main.py download-models                          # 预热 Docling 模型（src/finproof/cli.py:25–29）
python main.py parse-pdfs                               # MinerU 解析（默认，src/finproof/cli.py:31–44）
python main.py parse-pdfs --parser docling              # 回退到本地 Docling 解析
python main.py parse-pdfs --sequential --force          # Docling 顺序 + 强制重解析
python main.py serialize-tables --max-workers 10        # 回写 tables[].serialized（src/finproof/cli.py:46–54）
python main.py export-markdown "【财报】xxx.pdf"          # MinerU 单文件旁路 → 03_reports_markdown（src/finproof/cli.py:56–73）
python main.py process_reports --config no_ser_tab      # ② 建库（src/finproof/cli.py:103–116）
python main.py process_questions --config max           # ③ 问答（src/finproof/cli.py:118–138）
python main.py process_questions --config max --force   # 强制重建数据库（src/finproof/cli.py:121）
python main.py process_questions --config max --model qwen-plus   # 覆盖 answering_model（src/finproof/cli.py:120、128–129）
python main.py process_questions --config max --dialogue-knowledge # 注入历史对话知识（src/finproof/cli.py:123、132–133）
python main.py build-bm25 --config max                  # 只重建 BM25，不动分块/向量库（src/finproof/cli.py:193–202）
python main.py distill-dialogue                         # answers → databases/knowledge/dialogue_knowledge.json（src/finproof/cli.py:141–160）
python main.py health-check                             # 健康报告 → databases/knowledge/health_reports/（src/finproof/cli.py:163–190）
```

实测（2026-11-30，`max_config`，MinerU 产物）：

- 重建后 `chunked_reports` 共 377 个 chunk（9 份报告），`company_documents/中芯国际.json` 为 377 chunks + 290 页。
- 批量问答 5/5 成功（`Errors: 0`、`N/A answers: 0`），答案写到 `answers_qwen_plus.json` / `answers_qwen_plus_01.json`。
- 不带 `--force`：首行打印「数据库检测通过：分块 / 向量库 / 父文档 / BM25 均已存在，跳过重建（--force 可强制重建）。」。
- 带 `--force`：依次打印「强制重建数据库（force=True）：分块 + 向量库 + BM25 ...」「步骤1：报告分块...」
  「步骤2：创建向量数据库...」「步骤3：创建 BM25 数据库...」。

Web UI：`app_streamlit.py` 在页面加载时构造 `Pipeline`，点击「生成答案」调用
`pipeline.answer_single_question(question, kind="string")`（`app_streamlit.py:181`），读取返回 dict 的
`step_by_step_analysis` / `reasoning_summary` / `relevant_lines` / `relevant_pages` / `final_answer`。

也可直接运行本文件（`if __name__ == "__main__"`，697–714）：以 `max_config` 连跑
`parse_pdf_reports()`(706) → `process_parsed_reports()`(709) → `process_questions()`(712)；
MinerU 模式下 ① 已把 `markdown` 置真，② 只会真正执行分块/建库，输入未变时整段跳过。
