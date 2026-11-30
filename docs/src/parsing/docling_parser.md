# docling_parser.py 分析报告

> 面向：需要理解「PDF 年报 → 结构化 JSON」这一段、并要排查 Docling 配置、元数据匹配、页序问题的开发者。
> 覆盖：`src/finproof/parsing/docling_parser.py`（559 行），即解析层「路径 A」（本地 Docling 解析）。
> 最后更新：2026-11-30

## 0. 一句话定位

用 Docling（`DoclingParseV2DocumentBackend` + TableFormer 表格结构识别）把 PDF 年报转成
`{metainfo, content[], tables[], pictures[]}` 结构的 JSON，支持多进程并行与页号补洞；是整个 RAG 流水线**数据流的起点**。

```
data/stock_data/pdf_reports/*.pdf          data/stock_data/subset.csv (sha1,file_name,company_name)
          │                                           │
          │                                  PDFParser._parse_csv_metadata (54–77)
          │                                           ▼
          │                          metadata_lookup = {stem: {sha1, company_name}}
          ▼                                           │
PDFParser.convert_documents (104–106) → docling DocumentConverter（EasyOCR + TableFormer ACCURATE, 79–102）
          ▼
PDFParser.process_documents (108–133)
   ├─ _normalize_page_sequence (135–164)   补空洞页，保证 page 连续
   ├─ JsonReportProcessor.assemble_report (265–274)
   │     ├─ assemble_metainfo  (276–289)   ↓
   │     ├─ assemble_content   (363–440)   │ 装配结果
   │     ├─ assemble_tables    (442–477)   │
   │     └─ assemble_pictures  (504–528)   │
   └─ JsonReportProcessor.debug_data (295–302) → 原始 docling dict
          ▼
debug_data/01_parsed_reports/{stem}.json      debug_data/01_parsed_reports_debug/{name}.json
          ▼
parsed_merger.PageTextPreparation（下游：规整成 markdown，见 docs/src/parsing/parsed_merger.md）
```

## 1. 模块职责

- **是什么**：Docling 的封装层。负责 PDF→docling 文档对象→自定义 JSON 的转换、CSV 元数据（sha1/company_name）注入、
  页号连续化、表格渲染成 markdown/HTML、图片块子文本提取，以及顺序/多进程两种运行方式。
- **不是什么**：不做 markdown 规整与清洗（那是 `src/finproof/parsing/parsed_merger.py`）；不做分块（`src/finproof/chunking/splitter.py`）、
  不做向量化（`src/finproof/indexing/ingestion.py`）；不下载模型（下载由 `src/finproof/pipeline.py:117` 的 `download_docling_models` 触发）；
  不调用 MinerU（那是 `src/finproof/parsing/mineru_parser.py`，走路径 B）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_process_chunk` | 18–30 | 模块级函数 | 进程池 worker：在子进程内重建 `PDFParser` 并解析一批 PDF |
| `PDFParser` | 32–257 | 类 | 解析器：CSV 元数据、Docling 转换、页序规整、落盘 |
| `JsonReportProcessor` | 260–559 | 类 | 结果装配器：从 docling dict 抽 `content` / `tables` / `pictures` |

## 2. 关键类与函数详解

### 2.1 `_process_chunk(pdf_paths, pdf_backend, output_dir, num_threads, metadata_lookup, debug_data_path)`（第 18–30 行）

- **作用**：`ProcessPoolExecutor` 的 worker 入口。跨进程不共享对象，所以必须在子进程里重新构造解析器。
- **输入**：一批 PDF 路径 + 构造 `PDFParser` 所需的全部参数（都是可 pickle 的）。
- **输出**：字符串 `f"Processed {len(pdf_paths)} PDFs."`。
- **关键实现要点**：
  - `src/finproof/parsing/docling_parser.py:21–26` 构造时传 `csv_metadata_path=None`，避免每个子进程重复读 CSV；元数据由父进程算好后整块传进来。
  - `src/finproof/parsing/docling_parser.py:27–28` 用属性赋值手工注入 `metadata_lookup` 与 `debug_data_path`（构造器没有对应参数）。
  - `src/finproof/parsing/docling_parser.py:30` 返回值是**给父进程做字符串解析用的协议**（见 250 行）。
- **抛出的异常**：`parser.parse_and_export` 在任一份 PDF 失败时抛 `RuntimeError`（183），异常经 future 回传父进程。

### 2.2 `PDFParser`（第 32–257 行）

#### 构造 `PDFParser(pdf_backend=DoclingParseV2DocumentBackend, output_dir=Path("./parsed_pdfs"), num_threads=None, csv_metadata_path=None)`（33–51）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `pdf_backend` | `DoclingParseV2DocumentBackend` | docling 的 PDF 后端实现 |
| `output_dir` | `Path("./parsed_pdfs")` | 解析 JSON 的输出目录 |
| `num_threads` | `None` | 写入环境变量 `OMP_NUM_THREADS`；为 `None` 时**不设置** |
| `csv_metadata_path` | `None` | `subset.csv`；非空时立即解析为 `metadata_lookup` |

- `src/finproof/parsing/docling_parser.py:42` `self.doc_converter = self._create_document_converter()`——构造即初始化 Docling 转换器，较重（会加载后端）。
- `src/finproof/parsing/docling_parser.py:45` `self.debug_data_path = None`，由调用方构造后赋值（`src/finproof/pipeline.py:135`、`src/finproof/pipeline.py:324`）。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_parse_csv_metadata`（`@staticmethod`） | 54–77 | 读 `subset.csv` 建 lookup | csv 路径 | `{stem: {sha1, company_name}}` |
| `_create_document_converter` | 79–102 | 构建 `DocumentConverter` | — | `DocumentConverter` |
| `convert_documents` | 104–106 | 调 `convert_all`（惰性） | `List[Path]` | `Iterable[ConversionResult]` |
| `process_documents` | 108–133 | 逐结果装配 + 写 JSON | conv_results | `(success_count, failure_count)` |
| `_normalize_page_sequence` | 135–164 | 用空页填页码空洞 | docling dict | 规整后 dict |
| `parse_and_export` | 166–185 | 顺序解析入口 | 路径列表或目录 | 无（写盘） |
| `parse_and_export_parallel` | 187–257 | 多进程解析入口 | 路径列表/目录/workers/chunk | 无（写盘） |

关键实现要点：

- 元数据键是**文件名去扩展名**：`src/finproof/parsing/docling_parser.py:70` `stem = os.path.splitext(file_name)[0].strip()`，兼容 `subset.csv` 中
  `file_name` 带或不带 `.pdf`；`src/finproof/parsing/docling_parser.py:68` 同时兼容新旧列名 `company_name` / `name`，并 strip 掉引号。
- Docling 配置（`src/finproof/parsing/docling_parser.py:86–92`）：`pipeline_options.do_ocr = True`、`EasyOcrOptions(lang=['en'], force_full_page_ocr=False)`、
  `do_table_structure = True`、`table_structure_options.do_cell_matching = True`、`table_structure_options.mode = TableFormerMode.ACCURATE`。
  注意 OCR 语言是 **en**，不是中文（见 §6）。
- `src/finproof/parsing/docling_parser.py:104–106` `convert_documents` 是**惰性**的：`convert_all` 返回生成器，真正转换发生在 `process_documents` 迭代时。
- `src/finproof/parsing/docling_parser.py:117` 每份文档 new 一个 `JsonReportProcessor` 并注入 `metadata_lookup` / `debug_data_path`。
- `src/finproof/parsing/docling_parser.py:120–121` 先 `export_to_dict()` 再 `_normalize_page_sequence`，然后才装配。
- `src/finproof/parsing/docling_parser.py:124` 输出文件名 = `conv_res.input.file.stem`（**不含扩展名**，与 lookup 键一致）。
- `src/finproof/parsing/docling_parser.py:126–127` 落盘 `json.dump(..., indent=2, ensure_ascii=False)`；`output_dir` 为 `None` 时跳过写盘但仍计数（125）。

`_normalize_page_sequence`（135–164）实现要点：

- `src/finproof/parsing/docling_parser.py:144` `existing_pages = {page['page'] for page in data['content']}`；
- `src/finproof/parsing/docling_parser.py:145` `max_page = max(existing_pages)`——`content` 为空时直接 `ValueError`（未捕获）。
- `src/finproof/parsing/docling_parser.py:148–151` 空页模板 `{"content": [], "page_dimensions": {}}`；`src/finproof/parsing/docling_parser.py:159` 才补上 `"page": page_num` 键。
- `src/finproof/parsing/docling_parser.py:137–138` `'content'` 不存在时原样返回，不报错。

`parse_and_export`（166–185）实现要点与异常：

- `src/finproof/parsing/docling_parser.py:168–169` 只传 `doc_dir` 时 glob `*.pdf`（不递归）。
- `src/finproof/parsing/docling_parser.py:178–183` 只要 `failure_count > 0` 就整体抛
  `RuntimeError(f"Failed converting {failure_count} out of {total_docs} documents.")`，**不支持部分成功**。
- `src/finproof/parsing/docling_parser.py:180` 打印的 `failed_docs` 实为**全部**输入路径，不是失败路径（日志与语义不符）。
- `input_doc_paths` 与 `doc_dir` 都为 `None` 时，`src/finproof/parsing/docling_parser.py:171` `len(None)` 抛 `TypeError`。

`parse_and_export_parallel`（187–257）实现要点：

- `src/finproof/parsing/docling_parser.py:214–215` `optimal_workers=None` → `min(cpu_count, total_pdfs)`；显式传入时不做上界校验。
- `src/finproof/parsing/docling_parser.py:217–219` `chunk_size = max(1, total_pdfs // optimal_workers)`，再按 chunk 切段（222–225）。
- `src/finproof/parsing/docling_parser.py:231–244` `ProcessPoolExecutor(max_workers=optimal_workers)` + `executor.submit(_process_chunk, ...)`。
- `src/finproof/parsing/docling_parser.py:250` `processed_count += int(result.split()[1])`——从 `"Processed 3 PDFs."` 里取第 2 段，
  改 worker 返回文案就会静默算错进度。
- `src/finproof/parsing/docling_parser.py:252–254` 任一 chunk 抛错即 `_log.error` 后 `raise`，整个并行任务中断（无跳过/重试）。
- 与顺序版不同，此方法**不检查** `failure_count`，失败与否只由异常决定。

### 2.3 `JsonReportProcessor`（第 260–559 行）

构造 `JsonReportProcessor(metadata_lookup=None, debug_data_path=None)`（261–263）：`self.metadata_lookup = metadata_lookup or {}`；
无 CSV 解析职责（CSV 由 `PDFParser._parse_csv_metadata` 解析后传入）。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `assemble_report` | 265–274 | 总装四段 | `conv_result, normalized_data` | `{metainfo, content, tables, pictures}` |
| `assemble_metainfo` | 276–289 | 文件名匹配补 `sha1` / `company_name` | `data` | `dict` |
| `process_table` | 291–293 | **空壳**，恒返回常量字符串 | `table_data` | `'processed_table_content'` |
| `debug_data` | 295–302 | 原始 docling dict 落盘 | `data` | 无 |
| `expand_groups` | 304–330 | 展开 `groups` 引用并注入分组元信息 | `body_children, groups` | `list` |
| `_process_text_reference` | 332–361 | `data['texts'][i]` → content item | `ref_num, data` | `dict` |
| `assemble_content` | 363–440 | 按页归并 texts/tables/pictures | `data` | `[{page, content, page_dimensions}]` |
| `assemble_tables` | 442–477 | docling 表 → markdown/html/json | `tables, data` | `list` |
| `_table_to_md` | 479–502 | grid → GitHub markdown | `table` | `str` |
| `assemble_pictures` | 504–528 | 图片块 → bbox + 子文本 | `data` | `list` |
| `_process_picture_block` | 530–544 | 提取图片内 texts 子块 | `picture, data` | `list` |
| `export_to_markdown` | 546–559 | **死代码且已损坏**（见 §6） | `reports_dir, output_dir` | — |

关键实现要点：

- `src/finproof/parsing/docling_parser.py:269–272` 四段结构 `metainfo` / `content` / `tables` / `pictures`；
  `src/finproof/parsing/docling_parser.py:273` `self.debug_data(data)` 写的是**原始 docling dict**（不是装配结果）。
- `src/finproof/parsing/docling_parser.py:280–288` `assemble_metainfo`：`origin.get('filename') or data.get('name')` → stem → `metainfo['sha1_name']`；
  仅当 stem 命中 `metadata_lookup` 时才补 `sha1` 与 `company_name`（285–288）。**未命中时 `sha1` 键不存在**，下游只能靠 `sha1_name` 回退。
- `src/finproof/parsing/docling_parser.py:298` `doc_name = data['name']`——debug 落盘强依赖 docling dict 顶层 `name` 键。
- `src/finproof/parsing/docling_parser.py:304–330` `expand_groups`：`src/finproof/parsing/docling_parser.py:310` `ref_type, ref_num = ref.split('/')[-2:]`；
  仅对 `groups` 展开，把 `group['children']` 逐条 `copy()` 后注入 `group_id` / `group_name` / `group_label`（320–323）；
  非 groups 的 `$ref` 原样保留（325–326），留给 `assemble_content` 处理。**只展开一层**，嵌套分组不会被递归展开。
- `src/finproof/parsing/docling_parser.py:342–359` `_process_text_reference`：产出 `text` / `type`（取 docling 的 `label`）/ `text_id`；
  `orig` 仅在不同于 `text` 时写入（351–353）；`enumerated` / `marker` 存在才透传（356–359）。
- `src/finproof/parsing/docling_parser.py:388–399` 页面对象只在**首次**遇到该页块时创建，`page_dimensions` 取该块的 `prov[0]['bbox']`，同页后续块不覆盖。
- `src/finproof/parsing/docling_parser.py:401–418` table 块、`src/finproof/parsing/docling_parser.py:420–437` picture 块在 `content` 里只留 `table_id` / `picture_id`，正文在 `tables` / `pictures` 段。
- `src/finproof/parsing/docling_parser.py:439` 返回按 `page` 升序排序的列表。
- `src/finproof/parsing/docling_parser.py:444–449` `assemble_tables` 用 `enumerate(tables)` 的下标去索引 `data['tables'][i]`，
  **假设** docling 的 `document.tables` 与 `export_to_dict()` 的 `data['tables']` 同序同长。
- `src/finproof/parsing/docling_parser.py:463` `ref_num = int(table_data['self_ref'].split('/')[-1])` → `table_id`，与 `assemble_content` 中 `$ref` 编号一致。
- `src/finproof/parsing/docling_parser.py:452–457` bbox 从 `{l,t,r,b}` 归一为列表 `[l, t, r, b]`。
- `src/finproof/parsing/docling_parser.py:487–498` `_table_to_md` 以首行作表头、`tablefmt="github"`；捕获 `ValueError` 后用
  `disable_numparse=True` 重试，仍失败则继续向上抛；`len(table_data) <= 1` 时（499–500）整表当数据渲染。
- `src/finproof/parsing/docling_parser.py:509–519` `assemble_pictures` 同样把 `self_ref` 末段解析为 `picture_id`。
- `src/finproof/parsing/docling_parser.py:530–544` `_process_picture_block` 只收集 `$ref` 指向 `texts` 的子项，其它类型静默跳过。

## 3. 数据流

```
subset.csv ──_parse_csv_metadata(54)──► metadata_lookup
                                            │
pdf_reports/*.pdf ──┐                       │
                    ▼                       ▼
   parse_and_export_parallel(187) ──► _process_chunk(18) ──► PDFParser(21)
   parse_and_export(166) ──────────────────────────────────────┤
                                                               ▼
                                          convert_documents(104) ── docling ──► conv_results
                                                               ▼
                                          process_documents(108)
                                             ├─ export_to_dict()   (120)
                                             ├─ _normalize_page_sequence(135)  (121)
                                             ├─ JsonReportProcessor.assemble_report(265)  (123)
                                             └─ json.dump → output_dir/{stem}.json  (126)
                                                               ▼
                                          debug_data/01_parsed_reports/{stem}.json
                                                               ▼
                                   parsed_merger.PageTextPreparation.export_to_markdown
                                                               ▼
                                          debug_data/03_reports_markdown/{sha1_name}.md
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `docling==2.14.0` | `src/finproof/parsing/docling_parser.py:11–14`、`81–84`；`requirements.txt` 钉版 |
| 第三方库 | `docling-core[chunking]==2.12.1` / `docling-ibm-models==3.1.0` / `docling-parse==3.0.0` | `requirements.txt` 注明三者须与 docling 2.14.0 同期，升 `docling-core>=2.83.0` 会 ImportError |
| 第三方库 | `tabulate==0.9.0` | `src/finproof/parsing/docling_parser.py:6` 导入，489/493/500 使用 |
| 标准库 | `os`(1)、`time`(2)、`logging`(3)、`re`(4)、`json`(5)、`pathlib`(7)、`typing`(8) | `re` 全文件**未使用**（唯一疑似命中 249 行是 `future.result()`） |
| 标准库（函数内延迟导入） | `csv`(61)、`multiprocessing`(201)、`concurrent.futures`(202) | 减少模块导入开销 |
| 项目内模块 | 无 `src.*` 导入；被 `src/finproof/pipeline.py` 导入 | 见 §5 |
| 环境变量 | `OMP_NUM_THREADS` | `src/finproof/parsing/docling_parser.py:51`，仅 `num_threads is not None` 时设置 |
| 环境变量（间接） | `HF_ENDPOINT` | Docling 模型下载走 HF 镜像，由 `.env` 提供 |
| 文件/目录 | `csv_metadata_path`(64) / `output_dir`(110,126) / `debug_data_path`(299) | 实际路径由 `src/finproof/pipeline.py:24–56` 的 `PipelineConfig` 派生：`01_parsed_reports`、`01_parsed_reports_debug`、`subset.csv` |
| 模块级常量 | `_log = logging.getLogger(__name__)`（16） | 全部日志走 `_log`，无 `print` |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:14` `from parsing.docling_parser import PDFParser`
- `src/finproof/pipeline.py:117–121` `download_docling_models`：`PDFParser(output_dir=here())` + `parse_and_export(input_doc_paths=[here()/"src/finproof/dummy_report.pdf"])`
- `src/finproof/pipeline.py:123–144` `parse_pdf_reports_parallel`：`PDFParser(output_dir=self.paths.parsed_reports_path, csv_metadata_path=self.paths.subset_path)` → `parse_and_export_parallel(...)`
- `src/finproof/pipeline.py:317–327` `parse_pdf_reports(parallel=False)` 分支：`PDFParser(...)` → `parse_and_export(...)`
- `src/finproof/parsing/docling_parser.py:234` `executor.submit(_process_chunk, ...)`（内部）
- `src/finproof/parsing/docling_parser.py:29` `_process_chunk` → `parser.parse_and_export(pdf_paths)`（内部）
- `JsonReportProcessor` 无外部调用点，只被 `src/finproof/parsing/docling_parser.py:117` 实例化
- `JsonReportProcessor.export_to_markdown`（546）**无任何调用点**

下游（它调用谁）：

- `docling.document_converter.{DocumentConverter, FormatOption}`（`src/finproof/parsing/docling_parser.py:81`）
- `docling.datamodel.pipeline_options.{PdfPipelineOptions, TableFormerMode, EasyOcrOptions}`（82）
- `docling.datamodel.base_models.{InputFormat, ConversionStatus}`（13、83）
- `docling.pipeline.standard_pdf_pipeline.StandardPdfPipeline`（84）
- `docling.backend.docling_parse_v2_backend.DoclingParseV2DocumentBackend`（11）
- `conv_res.document.export_to_dict()`（120、267）、`document.tables`（271）
- `table.model_dump()`（445）、`table.export_to_html()`（447）
- `tabulate(...)`（489、493、500）
- `json.dump(...)`（127、302）

## 6. 注意事项 / 坑

- `src/finproof/parsing/docling_parser.py:551` **疑似缺陷（必然崩）**：`JsonReportProcessor.export_to_markdown` 调 `self.process_report(report_data)`，
  但 `JsonReportProcessor` **没有** `process_report` 方法（全仓库仅 `src/finproof/parsing/parsed_merger.py:46` 定义）→ 一执行即 `AttributeError`。
  该方法无调用点，是 `src/finproof/parsing/parsed_merger.py:413–435` 的**重复实现**，且文件名规则不同（`src/finproof/parsing/docling_parser.py:557` 用 `metainfo['sha1']`，
  `src/finproof/parsing/parsed_merger.py:433` 用 `metainfo['sha1_name']`）。建议直接删除。
- `src/finproof/parsing/docling_parser.py:144–145` **疑似缺陷**：`max(existing_pages)` 在 `data['content']` 为空时抛 `ValueError`（未捕获）。
- `src/finproof/parsing/docling_parser.py:180` **源码与语义不符**：`failed_docs` 打印全部输入路径，而非失败文档。
- `src/finproof/parsing/docling_parser.py:291–293` **死代码**：`process_table` 恒返回常量 `'processed_table_content'`，无调用者，也没接入 `assemble_tables`。
- `src/finproof/parsing/docling_parser.py:250` 进度统计依赖 worker 返回字符串的格式，改文案即静默算错。
- `src/finproof/parsing/docling_parser.py:449–451` 依赖 `document.tables` 与 `data['tables']` 同序；docling 版本升级/顺序变化会错位。
- `src/finproof/parsing/docling_parser.py:88` `EasyOcrOptions(lang=['en'])` 与中文年报不匹配：`force_full_page_ocr=False` 时通常走文本层，
  但扫描页会用英文识别。若需中文应改 `lang=['ch_sim','en']`。
- `src/finproof/parsing/docling_parser.py:178–183` 与 `parse_and_export_parallel` 的失败策略不一致：顺序版整批抛错，并行版靠 future 异常中断但无汇总。
- `src/finproof/parsing/docling_parser.py:4` `import re` 未使用（`re` 也未在文件内任何正则场景出现）。
- `src/finproof/parsing/docling_parser.py:285` stem 未命中 `metadata_lookup` 时 `metainfo` 里**没有** `sha1` 键，
  下游 `src/finproof/parsing/parsed_merger.py:433` 只能回退到 JSON 文件名 stem 作 markdown 名。
- `src/finproof/parsing/docling_parser.py:310` / `536` 用 `ref.split('/')[-2:]` 解析 `$ref`，依赖 docling 的 `#/texts/3` 这种两段格式。
- `src/finproof/parsing/docling_parser.py:342` / `378` / `402` / `421` 直接下标 `data['texts'][ref_num]` 等，越界会 `IndexError` 而非友好报错。
- `src/finproof/parsing/docling_parser.py:508`、`533` 假设 `picture['children']` 键一定存在。

## 7. 最小使用示例

可独立运行（只需 Docling 与一个本地 PDF）：

```python
from pathlib import Path
from finproof.parsing.docling_parser import PDFParser

parser = PDFParser(
    output_dir=Path("debug_data/01_parsed_reports"),
    csv_metadata_path=Path("data/stock_data/subset.csv"),   # 提供 sha1/company_name
)
parser.debug_data_path = Path("debug_data/01_parsed_reports_debug")
parser.parse_and_export(input_doc_paths=[Path("data/stock_data/pdf_reports/【财报】中芯国际：中芯国际2024年年度报告.pdf")])
# → debug_data/01_parsed_reports/【财报】中芯国际：中芯国际2024年年度报告.json
```

常规入口（含增量跳过与并行）：

```bash
python main.py parse-pdfs                 # 并行（默认）
python main.py parse-pdfs --sequential    # 顺序，便于调试
python main.py download-models            # 首次下载 Docling 模型
```

对应调度代码：`src/finproof/pipeline.py:295` `parse_pdf_reports` → `src/finproof/pipeline.py:316`（并行）或 `src/finproof/pipeline.py:326`（顺序）。
