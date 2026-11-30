# ingestion.py 分析报告

> 面向：需要理解「分块报告 → 向量库 / BM25 库」这一段、并要排查 DashScope embedding 调用、按公司建库命名、Doc2Query 增强索引与索引↔文档一致性的开发者。
> 覆盖：`src/finproof/indexing/ingestion.py`（共 215 行；末行无换行符，故 `wc -l` 报 214），即建库层「向量化 + 稀疏检索索引」。
> 最后更新：2026-11-30（新增 Doc2Query 增强 BM25 索引：`chunk.generated_questions` 透传 + `use_generated_questions=True` 写 `{公司}_aug.pkl`）

## 0. 一句话定位

从 `chunked_reports/*.json` 读入已分块报告，按 `metainfo.company_name` 分组、把一家公司的所有分块合并成一个扁平 chunk 列表，
同时把分块产物里的整页文本 `content.pages` 合并成扁平整页列表（父文档检索 PDR 用），
然后**一家公司一个库**地落盘两种索引：DashScope `text-embedding-v1` 嵌入 + `faiss.IndexFlatIP` 向量库（另存映射用公司文档 JSON，
其 `content` 同时含 `chunks` 与 `pages`），以及中文二元组分词的 `BM25Okapi` 稀疏索引（pickle）。

```
databases{suffix}/chunked_reports/*.json        ← src/finproof/pipeline.py:39（chunk_reports 产物，src/finproof/pipeline.py:174–187）
   metainfo{sha1, company_name, file_name}      ← src/finproof/chunking/splitter.py:242
   content.chunks[{text, page, lines, generated_questions?}] ← src/finproof/chunking/splitter.py:172–176；generated_questions 由 doc2query 命令写回
   content.pages[{page, sha1, file_name, text}] ← src/finproof/chunking/splitter.py:243–248（PDR 整页，每页带来源）
          │
          │  _load_reports (21–27)                    sorted(glob("*.json"))，全量入内存
          │  _group_reports_by_company (30–41)       {company: [report…]}，组内按 sha1 排序 (40)
          ▼
   _merge_company_chunks (44–64) → merged_chunks [{sha1, file_name, page, lines, text, generated_questions}]
   _merge_company_pages  (67–87) → merged_pages  [{sha1, file_name, page, text}]
          │
          ├──► BM25Ingestor.process_reports (100–124)
          │      create_bm25_index (95–98): tokenize_for_bm25（src/finproof/indexing/tokenization.py:12）→ BM25Okapi
          │      use_generated_questions=False：索引文本 = chunk["text"]（117）
          │      use_generated_questions=True ：索引文本 = build_augmented_text(chunk)（src/finproof/chunking/doc2query.py:49–61）（115）
          │      pickle.dump → databases{suffix}/bm25_dbs/{company}.pkl（content，120–122）
          │                   → databases{suffix}/bm25_dbs/{company}_aug.pkl（augmented，119–122）
          │
          └──► VectorDBIngestor.process_reports (188–215)
                 ├─ 写 databases{suffix}/company_documents/{company}.json (199–207)
                 │     content = {"chunks": merged_chunks, "pages": merged_pages} (203)
                 ├─ text[:2048] (210) → _get_embeddings (133–178): dashscope TextEmbedding
                 │     model=TextEmbedding.Models.text_embedding_v1，MAX_BATCH_SIZE=25 (153–160)
                 ├─ _create_vector_db (180–186): np.float32 → faiss.IndexFlatIP (182–185)
                 └─ faiss.write_index → databases{suffix}/vector_dbs/{company}.faiss (213)
          ▼
src/finproof/retrieval/hybrid.py  BM25Retriever (58–143) 读 .pkl（_index_path 66–68 按 index_variant 选 {company}.pkl / {company}_aug.pkl）+ company_documents/*.json
                  VectorRetriever (147–349) 读 .faiss + 同一批 json（含 content.pages）
                  查询期同模型：src/finproof/retrieval/hybrid.py:184–187（text-embedding-v1）
```

## 1. 模块职责

- **是什么**：建库（ingestion）阶段的全部逻辑。负责加载分块报告 JSON、按公司分组，把一家公司的分块合并成扁平 `chunks`（同时透传 Doc2Query 的 `generated_questions`）、
  把整页文本合并成扁平 `pages`，构建公司级中文 BM25 索引并 pickle 持久化（可选 `use_generated_questions=True` 时用「原文 + 生成问题」建增强索引），构建公司级向量索引（DashScope 批式嵌入 + faiss 内积索引），
  并把 `{company}.pkl`（或增强版 `{company}_aug.pkl`）/ `{company}.faiss` / `{company}.json` 按公司名落盘。
- **不是什么**：不做 PDF 解析（`src/finproof/parsing/docling_parser.py` / `src/finproof/parsing/mineru_parser.py`）；不做 markdown 规整（`src/finproof/parsing/parsed_merger.py`）；
  不做分块本身（`src/finproof/chunking/splitter.py`，本模块只消费其产物，包括 `chunks` 与 `pages`）；不生成 Doc2Query 问题（问题生成在 `src/finproof/chunking/doc2query.py`，本模块只消费 `generated_questions`）；不做检索（`src/finproof/retrieval/hybrid.py` 只读本模块的产物）；
  不提供增量/去重（`src/finproof/pipeline.py:406–414` 的 freshness 判定在调用方）。
- **无状态**：两个类都不持有跨调用状态（`BM25Ingestor.__init__` 是 `pass`），每次 `process_reports` 都是全量重建（同名文件直接覆盖）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_load_reports` | 21–27 | 模块级函数 | 按文件名排序加载目录下全部 JSON |
| `_group_reports_by_company` | 30–41 | 模块级函数 | 按 `company_name` 分组，组内按 `sha1` 排序 |
| `_merge_company_chunks` | 44–64 | 模块级函数 | 一家公司的所有 chunk 合并为扁平列表，标注来源并透传 `generated_questions` |
| `_merge_company_pages` | 67–87 | 模块级函数 | 一家公司的所有整页合并为扁平列表，每页带 `sha1`/`file_name`（PDR） |
| `BM25Ingestor` | 91–124 | 类 | 一家公司一个 `BM25Okapi`（content 或 augmented），pickle 落 `.pkl` |
| `VectorDBIngestor` | 127–215 | 类 | 一家公司一个 faiss 索引 + 一份公司文档 JSON（`chunks` + `pages`） |

## 2. 关键类与函数详解

### 2.1 模块级辅助函数（第 21–87 行）

`_load_reports(all_reports_dir: Path) -> List[dict]`（第 21–27 行）

- **作用**：把建库输入目录下的分块报告全部读入内存。
- **输入**：`databases{suffix}/chunked_reports` 目录；**输出**：`List[dict]`，顺序 = 文件名 `sorted()`（`src/finproof/indexing/ingestion.py:24`）。
- **关键实现要点**：`src/finproof/indexing/ingestion.py:24` `sorted(all_reports_dir.glob("*.json"))`——只扫一层、不递归、不排序 `page`；
  遍历顺序只影响后面的分组顺序（分组结果本身与输入顺序无关）。
- **异常**：无 `try/except`，任一文件损坏/非法 JSON 直接向上抛 `json.JSONDecodeError`，**整批建库失败**（`src/finproof/indexing/ingestion.py:25–26`）。

`_group_reports_by_company(reports: List[dict]) -> Dict[str, List[dict]]`（第 30–41 行）

- **作用**：把报告按公司名聚合，形成「一家公司一组」的建库单位。
- **输入**：`_load_reports` 的结果；**输出**：`{company_name: [report, …]}`。
- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:34` 公司名取 `report.get("metainfo", {}).get("company_name", "")`；`src/finproof/indexing/ingestion.py:35–36` **空公司名整份报告被静默丢弃**（既不建库也不计数）。
  - `src/finproof/indexing/ingestion.py:40` 组内按 `metainfo.sha1` 升序排序——只是让跨报告顺序**可复现**，并非页序/时间序；缺失 `sha1` 的报告（`""`）排最前，同 `sha1` 内的 chunk 顺序仍由各自报告的文件内顺序决定。
  - `Dict` 保留插入序，`grouped` 的键顺序 = 首次出现的文件名顺序。

`_merge_company_chunks(reports: List[dict]) -> List[dict]`（第 44–64 行）

- **作用**：把一家公司的多份报告打平成一个 chunk 列表，给每个 chunk 贴上来源 `sha1` / `file_name`，并把 `generated_questions` 一起带下去。
- **输入**：一家公司的报告列表；**输出**：`[{"sha1", "file_name", "page", "lines", "text", "generated_questions"}]`（`src/finproof/indexing/ingestion.py:55–63`）。
- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:51` `report.get("content", {}).get("chunks", [])`——要求分块 JSON 的 `content` 是**含 `chunks` 的 dict**（分块产物格式），不是解析层的四段式结构。
  - `src/finproof/indexing/ingestion.py:53–54` `if not text.strip(): continue`——**空/纯空白 chunk 在此被剔除**，因此下游 embedding 的条数==chunk 条数（前提是调用方不绕过本函数）。
  - `src/finproof/indexing/ingestion.py:58–59` `page` / `lines` 原样透传，缺失即 `None`；`src/finproof/chunking/splitter.py:172–176` 写的是 `page`（`# Page N` 真实页码）+ `lines`（markdown 行号区间）+ `text`，
    所以 markdown 链路下 `lines` **不再是 `None`**（Docling 旧链路才可能缺）。
  - `src/finproof/indexing/ingestion.py:61–62` **Doc2Query 透传（新增）**：`"generated_questions": chunk.get("generated_questions") or []`——问题由 `doc2query` 命令写回 `chunked_reports/*.json`，
    这里必须原样带进合并后的 `chunks`，否则 `BM25Ingestor` 的增强分支（115）拿不到问题、`{公司}_aug.pkl` 会退化成普通索引；缺失时统一为 `[]`，下游 `build_augmented_text` 因此不必再判 `None`。
  - 产出的列表顺序 = faiss 向量下标顺序 = 公司文档 JSON 的 `chunks` 顺序，这是检索侧「下标回映射」的唯一依据。

`_merge_company_pages(reports: List[dict]) -> List[dict]`（第 67–87 行，PDR 新增）

- **作用**：把一家公司各报告 `content.pages` 里的整页文本打平成一个列表，供检索侧命中 chunk 后换回所属整页（父文档检索）。
- **输入**：一家公司的报告列表；**输出**：`[{"sha1", "file_name", "page", "text"}]`（`src/finproof/indexing/ingestion.py:81–86`）。
- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:75–76` 先取该报告的 `metainfo.sha1` / `metainfo.file_name`，给本次追加的每一页贴上来源。
  - `src/finproof/indexing/ingestion.py:77` `report.get("content", {}).get("pages", [])`——旧分块产物（无 `pages` 键）被当作 0 页，不报错，PDR 随之退化为返回小块。
  - `src/finproof/indexing/ingestion.py:79–80` `if not text.strip(): continue`——空/纯空白页被剔除，与 `_merge_company_chunks` 的空 chunk 剔除同策略。
  - **为什么每页要带 `sha1` / `file_name`**：同一公司有多份报告、每份都从第 1 页开始，只按页码找整页会把 A 报告的「第 3 页」匹配成 B 报告的「第 3 页」；
    `(sha1, page)` 才能唯一定位。实测 `company_documents/中芯国际.json`：377 个 chunk、290 页，唯一 `(sha1, page)` 组合也是 290。
  - 顺序 = 报告顺序（`_group_reports_by_company` 已按 `sha1` 排序）→ 每份报告内部的页序；页数与 chunk 数**不要求相等**（一页通常对应多个 chunk，实测 290 页 / 377 chunk）。

### 2.2 `BM25Ingestor`（第 91–124 行）

构造 `BM25Ingestor()`（92–93）：`def __init__(self): pass`，无参数、无状态。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `create_bm25_index` | 95–98 | 分词后建 BM25 索引 | `List[str]` | `BM25Okapi` |
| `process_reports` | 100–124 | 按公司建库并 pickle 落盘（可选 Doc2Query 增强） | `all_reports_dir: Path`, `output_dir: Path`, `use_generated_questions: bool = False` | 无（写盘 + `print`） |

`create_bm25_index(self, chunks: List[str]) -> BM25Okapi`（第 95–98 行）

- **关键实现要点**：`src/finproof/indexing/ingestion.py:97` `[tokenize_for_bm25(chunk) for chunk in chunks]`，随即 `BM25Okapi(tokenized_chunks)`（98）。
  分词函数定义在 `src/finproof/indexing/tokenization.py:12`：连续 CJK 段切**重叠二元组**（`"产能利用率"` → `["产能","能利","利用","用率"]`，`src/finproof/indexing/tokenization.py:33`），
  单字段落保留单字（`src/finproof/indexing/tokenization.py:30–31`），非 CJK 段按空白切分；文件头注释明确「索引期（ingestion）与查询期（retrieval）必须使用同一个函数」（`src/finproof/indexing/tokenization.py:3`）。
- **异常**：`chunks` 为空列表时 `BM25Okapi([])` 在 `.venv/lib/python3.12/site-packages/rank_bm25.py:101` 抛 `ZeroDivisionError: division by zero`（实测确认，`average_idf = idf_sum / len(self.idf)` 分母为 0）；单元素 `[[]]` 同样如此。

`process_reports(self, all_reports_dir: Path, output_dir: Path, use_generated_questions: bool = False)`（第 100–124 行）

- **作用**：一家公司一个 BM25 库的批处理入口；`use_generated_questions=True` 时改建成 Doc2Query 增强索引。
- **输入**：`all_reports_dir` = `databases{suffix}/chunked_reports`；`output_dir` = `databases{suffix}/bm25_dbs`（`src/finproof/pipeline.py:39,41`）；**输出**：无返回值，写盘 + 进度条。
- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:108` `output_dir.mkdir(parents=True, exist_ok=True)`——目录由本模块自建，无需调用方先建。
  - `src/finproof/indexing/ingestion.py:112` `tqdm(grouped.items(), desc="Processing companies for BM25")`——进度粒度是**公司**，不是 chunk。
  - `src/finproof/indexing/ingestion.py:114–117` **索引文本的二选一（新增）**：`use_generated_questions=True` 时 `text_chunks = [build_augmented_text(chunk) for chunk in merged_chunks]`（115），
    否则仍是 `[chunk["text"] for chunk in merged_chunks]`（117）。`build_augmented_text` 定义在 `src/finproof/chunking/doc2query.py:49–61`：
    没有 `generated_questions` 的 chunk 原样返回 `text`（56–57），有问题时拼成 `f"{text}\n\n相关问题：{'；'.join(questions)}"`（58–61）——
    **文档数仍与 chunk 数严格 1:1**，只是单个文档变长，检索侧 `chunks[index]` 的下标映射不被破坏。
  - `src/finproof/indexing/ingestion.py:119–120` **落盘文件名（新增）**：`suffix = "_aug" if use_generated_questions else ""`，`output_file = output_dir / f"{company}{suffix}.pkl"`；
    即增强索引写 `{公司}_aug.pkl`，普通索引仍是 `{公司}.pkl`，两套索引可共存、由检索侧 `index_variant` 选择。
  - `src/finproof/indexing/ingestion.py:121–122` `open(..., 'wb')` + `pickle.dump(bm25_index, f)`——无协议版本参数，无覆盖保护。
  - `src/finproof/indexing/ingestion.py:124` 只用 `print` 汇总 `Processed {公司数} companies from {报告数} reports`；本模块**不定义 logger**（对比 `src/finproof/parsing/docling_parser.py:16` 的 `_log`）。

### 2.3 `VectorDBIngestor`（第 127–215 行）

构造 `VectorDBIngestor()`（128–130）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| — | — | 无参构造；唯一动作是 `src/finproof/indexing/ingestion.py:130` `dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")` |

- `src/finproof/indexing/ingestion.py:130` 写的是 **dashscope 模块级全局属性**，与 `src/finproof/llm/api.py:677`、`src/finproof/retrieval/hybrid.py:169`、`src/finproof/retrieval/reranking.py:144` 共享同一全局，构造顺序会影响谁的值生效（后构造者覆盖）。
- 本文件**没有调用** `load_dotenv()`（第 9 行虽然 `from dotenv import load_dotenv`，全文件未使用），因此 `.env:5` 的 key 只有在进程内先被别处 `load_dotenv()` 载入后才可见；`src/finproof/pipeline.py` 未直接调用 `load_dotenv`，实际生效与否取决于导入链上的其它模块。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_get_embeddings`（带 `@retry`） | 133–178 | 调 DashScope 取向量，25 条/批，含空值与格式校验 | `text: Union[str, List[str]]`, `model: str = "text-embedding-v1"`（未使用） | `List[List[float]]`（注解误写为 `List[float]`） |
| `_create_vector_db` | 180–186 | 建内积 faiss 索引并灌入向量 | `embeddings`（实为二维） | `faiss.IndexFlatIP` |
| `process_reports` | 188–215 | 写公司文档 JSON（`chunks` + `pages`）+ 建/写 faiss 索引 | `all_reports_dir`, `output_dir`, `company_docs_dir: Path = None` | 无（写盘 + `print`） |

`_get_embeddings(self, text, model="text-embedding-v1")`（第 133–178 行）

- **作用**：把一段文本或一批文本块转成向量列表；是全文唯一的外部 API 调用点。
- **装饰器**：`src/finproof/indexing/ingestion.py:132` `@retry(wait=wait_fixed(20), stop=stop_after_attempt(2))`——最多 2 次尝试、间隔固定 20 秒；tenacity 未指定重试条件时**对所有 `Exception` 生效**，因此 `ValueError`/`RuntimeError` 这类确定性错误也会白等 20 秒重试一次。
- **输入校验与预处理**：
  - `src/finproof/indexing/ingestion.py:135–136` 入参是 `str` 且 `not text.strip()` → `ValueError("Input text cannot be an empty string.")`。
  - `src/finproof/indexing/ingestion.py:139–142` 非 list 统一包成单元素列表。
  - `src/finproof/indexing/ingestion.py:145–146` 逐项 `isinstance(x, str)` 校验，失败抛 `ValueError("所有待嵌入文本必须为字符串类型！实际类型: …")`。
  - `src/finproof/indexing/ingestion.py:149` `text_chunks = [x for x in text_chunks if x.strip()]`——**过滤空串会改变列表长度**（不补位），与入参 chunks 的下标对位关系被破坏；`src/finproof/indexing/ingestion.py:150–151` 全空时抛 `ValueError`。
- **批处理与调用**：`src/finproof/indexing/ingestion.py:153` `MAX_BATCH_SIZE = 25`；`src/finproof/indexing/ingestion.py:155–156` 按 25 切片；
  `src/finproof/indexing/ingestion.py:157–160` `TextEmbedding.call(model=TextEmbedding.Models.text_embedding_v1, input=batch)`——
  **签名里的 `model` 参数从未被使用**，实际模型写死为枚举 `text_embedding_v1`（即 `text-embedding-v1`），传参改模型无效。
- **返回格式兼容（两条分支）**：
  - `src/finproof/indexing/ingestion.py:162–169` `resp['output']['embeddings']` 分支：逐条取 `emb['embedding']`；`src/finproof/indexing/ingestion.py:164` 空向量时写日志并抛 `RuntimeError`；
    但 `src/finproof/indexing/ingestion.py:165` / `167` 用 `emb.text_index` / `hasattr(emb, 'text_index')` 访问 **dict**，`hasattr` 恒为 `False` → 日志里的文本恒为 `None`（应写成 `emb['text_index']`，对比 `src/finproof/retrieval/hybrid.py:193` 用的是 `emb.get('text_index', None)`）。
  - `src/finproof/indexing/ingestion.py:170–175` 单条格式分支：`171` 用 `resp['output']['embedding']` 判断，`175` 却用 `resp.output.embedding` 取值——同一函数内两种访问方式混用，而 `src/finproof/retrieval/hybrid.py:188` 的注释明确写了「不能用 `resp.output`，需用 `resp['output']`」。
  - `src/finproof/indexing/ingestion.py:176–177` 两种形状都不匹配时抛 `RuntimeError(f"DashScope embedding API返回格式异常: {resp}")`。
- **文件副作用**：`src/finproof/indexing/ingestion.py:154` `LOG_FILE = 'embedding_error.log'` 是**相对路径**，落点是进程 CWD；`166–168`、`172–174` 两处以追加模式写失败文本（正文可能很长）。

`_create_vector_db(self, embeddings: List[float])`（第 180–186 行）

- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:182` `np.array(embeddings, dtype=np.float32)`——faiss 只接受 `float32`。
  - `src/finproof/indexing/ingestion.py:183` `dimension = len(embeddings[0])`——空列表会 `IndexError`（但上游 `_get_embeddings` 已保证非空）。
  - **维度**：源码**不写死维度**（无 1536 之类常量），维度由 DashScope 返回的向量长度在运行时推断（183），因此换模型/换维度无需改代码；代价是**没有任何索引维度一致性校验**，若 DashScope 调整输出维度，旧 `.faiss` 与查询期新向量会在 `index.add`/`search` 处才报维度错。
  - `src/finproof/indexing/ingestion.py:184` `faiss.IndexFlatIP(dimension)`——**内积**索引；`src/finproof/indexing/ingestion.py:181` 注释写「采用内积（余弦距离）」，只有向量已 L2 归一化时内积才等价余弦，本函数**不做归一化**、也未校验 DashScope 输出是否已归一化。
  - `src/finproof/indexing/ingestion.py:185` `index.add(embeddings_array)` 直接在构造时入库。

`process_reports(self, all_reports_dir, output_dir, company_docs_dir=None)`（第 188–215 行）

- **作用**：向量库主入口：写「索引↔原文」映射文档（含 PDR 整页）+ 建 faiss 索引。
- **输入**：`all_reports_dir` = `chunked_reports`；`output_dir` = `vector_dbs`；`company_docs_dir` = `company_documents`（`src/finproof/pipeline.py:38–41`，`src/finproof/pipeline.py:191–193` 三参全传）；**输出**：无返回值。
- **关键实现要点**：
  - `src/finproof/indexing/ingestion.py:196` `merged_pages = _merge_company_pages(company_reports)`——与 `merged_chunks`（195）同一批报告、同一循环内产出。
  - `src/finproof/indexing/ingestion.py:199–207` `company_docs_dir is not None` 才写映射文档；`src/finproof/indexing/ingestion.py:201–204` 组装
    `{"metainfo": {"company_name": company}, "content": {"chunks": merged_chunks, "pages": merged_pages}}`（203），
    落盘 `company_docs_dir / f"{company}.json"`（205），`ensure_ascii=False, indent=2`（207）。
  - **`content` 现在同时含 `chunks` 与 `pages`**（`src/finproof/indexing/ingestion.py:203` 是全文唯一的公司文档落盘点）：`metainfo` 仍只有 `company_name`；
    `chunks` 每项带 `sha1/file_name/page/lines/text/generated_questions`；`pages` 每项带 `sha1/file_name/page/text`。
    这是 `docs/src/retrieval.md` §2.1 `find_parent_page(pages, chunk)`（`src/finproof/retrieval/hybrid.py:21–40`）能按 `(sha1, page)` 命中整页的前提：
    PDR 修复前这里只有 `chunks`，检索侧 `document["content"].get("pages", [])`（`src/finproof/retrieval/hybrid.py:100`、`src/finproof/retrieval/hybrid.py:285`）恒为空，
    `return_parent_pages=True` 静默退化为返回分块，`src/finproof/retrieval/hybrid.py:338` 的 `document["content"]["pages"]` 还会直接 `KeyError: 'pages'`。
    整页文本来自分块期产物 `src/finproof/chunking/splitter.py:243–248`，本模块不再丢弃它。
  - `src/finproof/indexing/ingestion.py:210` `text_chunks = [c["text"][:2048] for c in merged_chunks]`——**嵌入用文本截断到 2048 字符**，而 `207` 落盘的映射文档保存**完整**文本：长 chunk 的向量只代表前 2048 字（注释自认「与旧逻辑一致」，未解释 2048 的来源）。注意增强 BM25 用的是「原文 + 问题」（115），**向量库仍只用原文**，`use_doc2query` 不影响向量侧。
  - `src/finproof/indexing/ingestion.py:211–212` 先嵌入再建库；`src/finproof/indexing/ingestion.py:213` `faiss.write_index(index, str(output_dir / f"{company}.faiss"))`——公司名同样直接进文件名。
  - **两侧顺序一致性**：`merged_chunks`（195）同时决定向量下标（210–213）与 JSON `chunks` 顺序（203），检索侧靠 `faiss` 第 i 行 ↔ JSON `chunks[i]` 对应（`src/finproof/retrieval/hybrid.py:216–247`）。
  - `src/finproof/indexing/ingestion.py:215` 结尾 `print(f"Processed {len(grouped)} companies from {len(reports)} reports")`，与 BM25 侧（124）同文案。

## 3. 数据流

```
chunked_reports/*.json ──_load_reports(21)──► [report…]
                                                 │
                       _group_reports_by_company(30) ──► {company: [report…]}   (空公司名被丢弃, 35–36)
                                                 │
        ┌────────────────────────────────────────┴─────────────────────────────────────────┐
        ▼ chunk 分支                                                                        ▼ page 分支（PDR）
_merge_company_chunks(44) ──► merged_chunks                                      _merge_company_pages(67) ──► merged_pages
 [{sha1,file_name,page,lines,text,generated_questions}]                              [{sha1,file_name,page,text}]
        │                                                                                    │
        ├────────────────────────────────┬───────────────────────────────────────────────────┘
        ▼ BM25 分支                       ▼ 向量分支
 create_bm25_index(95)                company_docs_dir/{company}.json (199–207)
   tokenize_for_bm25(src/finproof/indexing/tokenization.py:12)   content = {chunks: merged_chunks, pages: merged_pages} (203)
   BM25Okapi(tokenized) (98)                        │
        │                                      text[:2048] (210) ──► _get_embeddings(133)
        ▼                                            │  25 条/批 (153–160)
 bm25_dbs/{company}.pkl (120–122)                    ▼
 bm25_dbs/{company}_aug.pkl (119–122)         _create_vector_db(180): IndexFlatIP(184)
        │                                            │  np.float32 (182)
        │                                            ▼
        │                                     vector_dbs/{company}.faiss (213)
        ▼                                            ▼
 BM25Retriever (src/finproof/retrieval/hybrid.py:58–143)   VectorRetriever._load_dbs (src/finproof/retrieval/hybrid.py:216–247)
        └────────────────────► HybridRetriever (src/finproof/retrieval/hybrid.py:352–480) ◄────────────┘
```

- 两个分支共享同一份报告集合，因此 `{company}.pkl`（或增强版 `{company}_aug.pkl`）/ `{company}.faiss` / `{company}.json` 三者必须**成对存在**；
  检索侧对缺失只记 warning 并跳过（`src/finproof/retrieval/hybrid.py:93`、`src/finproof/retrieval/hybrid.py:233–235`），不会报错。
- 索引的单位是「公司」，不是「报告」：同一公司的历史年报被合并进一个库，检索命中的 chunk 靠 `sha1` / `file_name` 回溯来源（`src/finproof/indexing/ingestion.py:56–57`），
  整页同理（`src/finproof/indexing/ingestion.py:75–76`）。也正因为一家公司多份报告都从第 1 页开始，整页必须靠 `(sha1, page)` 而不是单独 `page` 区分。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `faiss-cpu==1.9.0.post1` | `requirements.txt:21`；`src/finproof/indexing/ingestion.py:14` 导入；182/184/185/213 使用 |
| 第三方库 | `rank-bm25==0.2.2` | `requirements.txt:8`；`src/finproof/indexing/ingestion.py:11` 导入；98 建索引 |
| 第三方库 | `dashscope==1.27.7` | `requirements.txt:37`（注明「原文件缺失，代码实际依赖」）；`src/finproof/indexing/ingestion.py:17–18` 导入；130 设 key、153–160 调用 |
| 第三方库 | `tqdm==4.66.5` | `requirements.txt:7`；`src/finproof/indexing/ingestion.py:6` 导入；112/194 进度条 |
| 第三方库 | `python-dotenv==1.0.1` | `requirements.txt:3`；`src/finproof/indexing/ingestion.py:9` 导入 `load_dotenv`，**全文件未调用** |
| 第三方库 | `openai==1.51.2` | `requirements.txt:5`；`src/finproof/indexing/ingestion.py:10` 导入 `OpenAI`，**全文件未使用**（本模块**没有 OpenAI embedding 分支**，嵌入只走 DashScope；`text-embedding-3-large` 与 `embedding_provider` 切换在 `src/finproof/retrieval/hybrid.py:160–166`） |
| 隐式依赖 | `numpy`（实测 2.5.3）、`tenacity`（实测 9.1.4） | **requirements.txt 未直接钉版**：numpy 由 `faiss-cpu` 传递（`faiss_cpu-1.9.0.post1.dist-info/METADATA:25`：`numpy<3.0,>=1.25.0`），tenacity 由 `langchain-core` 传递（`langchain_core-1.6.7.dist-info/METADATA:34`：`tenacity!=8.4.0,<10.0.0,>=8.1.0`；dashscope 仅在 `extra == "rl"` 下要求，`dashscope-1.27.7.dist-info/METADATA:64`）；`src/finproof/indexing/ingestion.py:15–16` 直接 import，模块直接依赖未声明版本 |
| 标准库 | `os`(1)、`json`(2)、`pickle`(3)、`typing`(4)、`pathlib`(5)、`hashlib`(7) | `hashlib` 全文件**未使用** |
| 项目内模块 | `indexing.tokenization.tokenize_for_bm25` | `src/finproof/indexing/ingestion.py:12`；定义 `src/finproof/indexing/tokenization.py:12`；查询期 `src/finproof/retrieval/hybrid.py:5,86` 复用同一函数（一致性由注释约定，无测试保障） |
| 项目内模块 | `chunking.doc2query.build_augmented_text` | `src/finproof/indexing/ingestion.py:13` 导入；定义 `src/finproof/chunking/doc2query.py:50–62`；仅在 `use_generated_questions=True` 分支（115）使用 |
| 环境变量 | `DASHSCOPE_API_KEY` | `src/finproof/indexing/ingestion.py:130`；值在 `.env:5`；写 `dashscope.api_key` 全局，与 `src/finproof/llm/api.py:677`、`src/finproof/retrieval/hybrid.py:169`、`src/finproof/retrieval/reranking.py:144` 共享 |
| 输入路径 | `databases{suffix}/chunked_reports/*.json` | `src/finproof/pipeline.py:39` 派生为 `documents_dir`；由 `src/finproof/pipeline.py:174–187` 的 `chunk_reports` 生成 |
| 输出路径 | `databases{suffix}/vector_dbs/{company}.faiss`、`databases{suffix}/company_documents/{company}.json`、`databases{suffix}/bm25_dbs/{company}.pkl`、`databases{suffix}/bm25_dbs/{company}_aug.pkl` | `src/finproof/pipeline.py:38,40,41`；`databases{suffix}` 的后缀 `_ser_tab` 由 `serialized` 开关决定（`src/finproof/pipeline.py:25,28`）；`_aug.pkl` 仅在 `use_generated_questions=True` 时生成（119–120） |
| 日志文件 | `embedding_error.log`（154） | **相对路径**，落在进程 CWD，与 `output_dir` 无关 |
| 模块级常量 | `MAX_BATCH_SIZE = 25`（153） | DashScope `text-embedding-v1` 单批条数；写死，不可配置 |
| 缺失 | 无 logger、无配置类、无 `if __name__ == "__main__"` | 参数全部由 `src/finproof/pipeline.py` 的 `PipelineConfig` 派生后传入 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:18` `from indexing.ingestion import VectorDBIngestor`；`src/finproof/pipeline.py:19` `from indexing.ingestion import BM25Ingestor`
- `src/finproof/pipeline.py:189–197` `create_vector_dbs`：`input_dir = documents_dir`(191)、`output_dir = vector_db_dir`(192)、`company_docs_dir = company_documents_dir`(193)
  → `src/finproof/pipeline.py:195–196` `VectorDBIngestor().process_reports(input_dir, output_dir, company_docs_dir)`（**三参全传**，映射文档因此一定会写）
- `src/finproof/pipeline.py:199–210` `create_bm25_db(use_generated_questions: bool = False)`：`input_dir = documents_dir`(205)、`output_file = bm25_db_path`(206)
  → `src/finproof/pipeline.py:208–209` `BM25Ingestor().process_reports(input_dir, output_file, use_generated_questions=use_generated_questions)`
- 流程编排：`src/finproof/pipeline.py:484–495` `_build_databases`——步骤1 `chunk_reports`(489)；步骤2 `create_vector_dbs`(493)；步骤3 仅当 `run_config.use_bm25_db` 为真才 `create_bm25_db(use_generated_questions=self.run_config.use_doc2query)`(494–495)；
  `src/finproof/pipeline.py:429–439` `process_parsed_reports` 同一套步骤（BM25 在 436–439）；`src/finproof/pipeline.py:537–539` `process_questions` 在 `use_bm25_db=True` 且 `_bm25_is_stale()` 为真时自动补建 BM25（同样透传 `use_doc2query`）
- Doc2Query 串联：`src/finproof/pipeline.py:65` `RunConfig.use_doc2query`（注释「需先跑 doc2query 命令」）→ `src/finproof/pipeline.py:558` 透传给 `QuestionsProcessor`；`src/finproof/cli.py:75–101` `doc2query` 命令把问题写回 `chunked_reports`，`src/finproof/cli.py:193–203` `build-bm25 --doc2query` 只重建 BM25 增强索引
- 增量判定：`src/finproof/pipeline.py:408–414` 把 `reports_markdown`、`chunked_reports`、`vector_dbs`、`company_documents`、`bm25_db_path` 五个产物纳入 freshness，
  `--force` 可绕过（`src/finproof/pipeline.py:394` 的 `force` 参数 → `415`）
- CLI：`src/finproof/cli.py:107` `def process_reports(config, force, doc2query)` → `111–112` `replace(run_config, use_bm25_db=True, use_doc2query=True)` → `pipeline.process_parsed_reports(force=force)`
- 模块内互调：`src/finproof/indexing/ingestion.py:118` → `create_bm25_index`；`src/finproof/indexing/ingestion.py:196` → `_merge_company_pages`；`src/finproof/indexing/ingestion.py:211` → `_get_embeddings`；`src/finproof/indexing/ingestion.py:212` → `_create_vector_db`

下游（谁消费其产物 / 它调用谁）：

- `src/finproof/retrieval/hybrid.py:4` `from rank_bm25 import BM25Okapi`、`src/finproof/retrieval/hybrid.py:6` `import pickle`、`src/finproof/retrieval/hybrid.py:8` `import faiss`
- `src/finproof/retrieval/hybrid.py:66–68` `BM25Retriever._index_path` 按 `index_variant` 选 `{company}.pkl`（content）或 `{company}_aug.pkl`（augmented）；`src/finproof/retrieval/hybrid.py:89–96` 读回 pickle，缺库只 `_log.warning(...), continue`（92–94）
- `src/finproof/retrieval/hybrid.py:70–78` `BM25Retriever._find_matching_reports` 扫 `documents_dir/*.json` 用 `metainfo.company_name` 匹配（即本模块 199–207 行产出的公司文档）
- `src/finproof/retrieval/hybrid.py:216–247` `VectorRetriever._load_dbs`：取 `metainfo.company_name`(228) → 拼 `f"{company}.faiss"`(232) → `faiss.read_index`(237)，并把 `document` 与 `vector_db` 一起存进 `report` 供下标回映射
- `src/finproof/retrieval/hybrid.py:21–40` `find_parent_page` / `src/finproof/retrieval/hybrid.py:100,285` 读本模块写入的 `content.pages`，是 PDR 的唯一数据来源
- `src/finproof/retrieval/hybrid.py:184–187` 查询期嵌入与本文档 153–160 **同模型同接口**：`dashscope.TextEmbedding.call(model="text-embedding-v1", input=[text])`；若两侧模型/归一化不一致，内积排序即失效
- `src/finproof/retrieval/hybrid.py:370–373` / `src/finproof/qa/processor.py:145–152` `HybridRetriever(..., bm25_db_dir=..., use_bm25_db=..., use_doc2query=...)`、`documents_dir=self.paths.company_documents_dir` 把两类库组合使用；`use_doc2query=True` 时内部 `BM25Retriever` 选 augmented 变体
- **不相关的同名接口（排查时勿混淆）**：`src/finproof/llm/api.py:120` `get_embeddings(texts, model_id="ibm/granite-embedding-278m-multilingual")` 是 IBM HTTP embedding，与本文档无调用关系；本模块的两个消费者都走 DashScope
- 本模块调用的外部符号：`dashscope.TextEmbedding.call`(157)、`TextEmbedding.Models.text_embedding_v1`(158)、`BM25Okapi`(98)、`faiss.IndexFlatIP`(184)、`faiss.write_index`(213)、`np.array`(182)、`tokenize_for_bm25`(97)、`build_augmented_text`(115)、`json.dump`(207)、`pickle.dump`(122)

## 6. 注意事项 / 坑

- `src/finproof/indexing/ingestion.py:165`、`167` **疑似缺陷**：`emb` 是 `resp['output']['embeddings']` 里的 **dict**，`hasattr(emb, 'text_index')` 恒 `False`，`emb.text_index` 永不求值 → 写进 `embedding_error.log` 的文本恒为 `None`，排障时看不到出问题的原文；应写 `emb['text_index']`（`src/finproof/retrieval/hybrid.py:193` 的正确写法是 `emb.get('text_index', None)`）。
- `src/finproof/indexing/ingestion.py:175` **疑似缺陷**：`embeddings.append(resp.output.embedding)` 与同分支 `171` 行的 `resp['output']['embedding']` 不一致，而 `src/finproof/retrieval/hybrid.py:188` 注释明确「不能用 `resp.output`，需用 `resp['output']`」→ 命中单条格式分支时可能 `AttributeError`（该分支在 `input=batch` 时通常不触发，属潜伏 bug）。
- `src/finproof/indexing/ingestion.py:133` **源码与文档不符**：`_get_embeddings(..., model: str = "text-embedding-v1")` 的 `model` 参数**从未被使用**，实际模型写死在 `src/finproof/indexing/ingestion.py:158` 的 `TextEmbedding.Models.text_embedding_v1`；调用方以为能换模型，实际无效。
- `src/finproof/indexing/ingestion.py:132` **重试策略过宽**：`@retry(wait=wait_fixed(20), stop=stop_after_attempt(2))` 未限定异常类型，tenacity 默认对所有 `Exception` 重试 → `ValueError`（空文本/类型错，`136`/`146`/`151`）与格式异常 `RuntimeError`（`168`/`174`/`177`）也会白等 20 秒重试一次；同时 `149` 行过滤空串后条数变少，**返回值与入参 chunks 不再一一对应**（直接调用 `_get_embeddings` 时下标会错位；`process_reports` 路径因 53–54 已剔除空文本而不触发）。
- `src/finproof/indexing/ingestion.py:119–120`、`205`、`213` **路径注入/健壮性**：`{company}.pkl` / `{company}.json` / `{company}.faiss` 直接拼接公司名，公司名若含 `/`、`..`、`\0` 等会写错目录或直接失败；`company_documents` 下的 JSON 也不例外。公司名来自 `subset.csv`，无白名单校验。
- `src/finproof/indexing/ingestion.py:119–120` **增强索引命名可能撞名**：增强文件名只是给公司名追加 `_aug`，没有转义或标记。若某公司名本身以 `_aug` 结尾（如 `中芯国际_aug`），它的 content 索引 `{company}.pkl` 会与 `中芯国际` 的 augmented 索引 `{company}_aug.pkl` 落到同一路径，后写覆盖先写；普通产物不会出现这种公司名，但属于潜在冲突。
- `src/finproof/indexing/ingestion.py:53–54` + `src/finproof/indexing/ingestion.py:97–98` **疑似缺陷**：若某公司所有 chunk 文本均为空白（全部被 53–54 剔除），`text_chunks = []`，`BM25Okapi([])` 在 `.venv/lib/python3.12/site-packages/rank_bm25.py:101`（`average_idf = idf_sum / len(self.idf)`）抛 `ZeroDivisionError: division by zero`，本模块无捕获 → 整个建库流程中断。
- `src/finproof/indexing/ingestion.py:114–117` **`_aug.pkl` 可能悄悄等于普通库**：增强分支只改索引文本，不校验 `generated_questions` 是否真的存在；若跳过 `doc2query` 命令直接 `build-bm25 --doc2query`，所有 chunk 的 `generated_questions` 都是 `[]`（62），`build_augmented_text` 原样返回 `text`（`src/finproof/chunking/doc2query.py:56–57`），产出的 `_aug.pkl` 与 `content` 库内容一致——不报错，只是增强检索没有效果。检索侧若在 `use_doc2query=True` 时找不到 `_aug.pkl`，只会 warning 后跳过该公司（`src/finproof/retrieval/hybrid.py:92–94`），最终可能以「No relevant context found」收场。
- `src/finproof/indexing/ingestion.py:149–151` **下标一致性隐患**：过滤空串后不补位，`VectorDBIngestor.process_reports` 若未来放宽 53–54 的过滤条件，faiss 下标与 `company_documents/*.json` 的 `chunks` 下标会静默错位（检索会返回错误的原文）。
- `src/finproof/indexing/ingestion.py:181` **注释与实现不符**：写「采用内积（余弦距离）」，但 `IndexFlatIP` 只是内积，代码不做 L2 归一化、也不校验输入是否已归一化；若 DashScope 更换输出规范，排序语义会随之改变。
- `src/finproof/indexing/ingestion.py:133`、`180` **类型注解错误**：`_get_embeddings` 实际返回 `List[List[float]]` 却注解为 `List[float]`；`_create_vector_db(self, embeddings: List[float])` 实收二维数组，`182` 行按二维使用。
- `src/finproof/indexing/ingestion.py:210` **向量与原文语义不完全一致**：嵌入用的是 `text[:2048]`，而 `207` 行落盘/返回的是完整文本，长 chunk 的向量只覆盖前 2048 字符；2048 是硬编码魔数，无配置项、无注释说明依据。
- `src/finproof/indexing/ingestion.py:188` **默认参数陷阱**：`company_docs_dir: Path = None` 时只写 `.faiss` 不写映射 JSON，而 `src/finproof/retrieval/hybrid.py:216–247` 只按 `documents_dir` 里的 JSON 建映射 → 该公司的向量库会被 `src/finproof/retrieval/hybrid.py:233–235` 静默跳过（仅 warning）。`src/finproof/pipeline.py:195–196` 显式传了第三个参数，所以正式流程不受影响。
- `src/finproof/indexing/ingestion.py:67–87` + `src/finproof/indexing/ingestion.py:203` **PDR 的落盘契约（已修复，但仍有边界）**：公司文档 `content` 现在同时有 `chunks` 与 `pages`，`find_parent_page` 才能按 `(sha1, page)` 换回整页；
  但 `metainfo` 仍只有 `company_name`，且 `pages` 只来自分块期的 `src/finproof/chunking/splitter.py:243–248` —— **旧分块产物（无 `pages`）或非 markdown 链路产出的报告，PDR 仍会静默退化为返回小块**（不是报错）。
  文档体积也随 `pages` 整页文本一起翻倍（`chunks` 里已有同一段正文，属有意冗余）。
- `src/finproof/indexing/ingestion.py:79–80` **页数 ≠ chunk 数**：`_merge_company_pages` 与 `split_markdown_pages` 都会丢掉空白页，因此 `content.pages` 的条数通常小于 `content.chunks`（实测中芯国际 290 页 / 377 chunk）；一页对应多个 chunk 是正常现象，不要把「页数==chunk 数」当成一致性校验。
- `src/finproof/indexing/ingestion.py:40` **顺序语义**：组内按 `sha1` 字典序排序，既不是页码序也不是时间序；`sha1` 缺失（`""`）的报告排最前。顺序本身稳定（可复现），但「哪份报告的 chunk 排在前面」对人不可预测。
- `src/finproof/indexing/ingestion.py:21–27` **无容错与全量入内存**：任一坏 JSON 抛 `JSONDecodeError` 终止整批；`glob("*.json")` 不递归，也不校验必需字段（`metainfo.company_name` 缺失的报告在 35–36 被静默丢弃，`content.chunks` 缺失则按空报告处理，不报错）。
- `src/finproof/indexing/ingestion.py:58–59` **字段来源要看清**：`page` / `lines` 从输入透传；markdown 链路下 `src/finproof/chunking/splitter.py:172–176` 会写 `page`（`# Page N` 真实页码）与 `lines`（markdown 行号区间），所以 `lines` 现在有值、可用来回原文件；Docling 旧链路的分块未必带这两个键。
- `src/finproof/indexing/ingestion.py:130` **不自行加载 `.env`**：`load_dotenv` 在第 9 行导入却从未调用，脚本/测试单独运行本模块时 `dashscope.api_key` 可能是 `None`，失败信息在远端（鉴权错误），不在本模块。
- `src/finproof/indexing/ingestion.py:154`、`166`、`172` **相对路径日志**：`embedding_error.log` 落在进程 CWD，若 CWD 不可写则异常路径上再抛 `OSError`，掩盖原始错误；且用异常流程记录可能很长的正文。
- `src/finproof/indexing/ingestion.py:124`、`215` **日志方式不统一**：全文只用 `print`，无 `logging`（对比 `src/finproof/parsing/docling_parser.py:16` 的 `_log`）。
- `src/finproof/indexing/ingestion.py:7`、`9`、`10` **未使用导入**：`hashlib`、`load_dotenv`、`OpenAI` 全文件均无使用点（`hashlib`/`OpenAI` 疑为旧版本残留）。
- `src/finproof/indexing/ingestion.py:92–93` **空构造**：`BM25Ingestor.__init__` 只有 `pass`，与 `VectorDBIngestor.__init__` 不对称，可整体删除。
- `src/finproof/indexing/ingestion.py:146` **风格不一致（轻微）**：异常文案用中文全角「！」，与同文件 `136`/`151` 无叹号、`168`/`174` 中英混排的写法不一致。
- `src/finproof/indexing/ingestion.py:215` **文件末尾无换行符**：`wc -l` 报 214 而实际有 215 行（`grep -n`/编辑器显示第 215 行），引用行号时以此为准。

## 7. 最小使用示例

可独立运行（需 `.env` 中 `DASHSCOPE_API_KEY`，且建 BM25 时需中文分块已存在）：

```python
from pathlib import Path
from dotenv import load_dotenv          # 注意：ingestion.py 自身不调用它

load_dotenv()                           # 让 src/finproof/indexing/ingestion.py:130 的 os.getenv 拿到 key
from finproof.indexing.ingestion import BM25Ingestor, VectorDBIngestor
from finproof.chunking.doc2query import augment_reports_dir

root = Path("data/stock_data")
in_dir   = root / "databases/chunked_reports"        # 对应 src/finproof/pipeline.py:39
out_vec  = root / "databases/vector_dbs"             # 对应 src/finproof/pipeline.py:38
out_docs = root / "databases/company_documents"      # 对应 src/finproof/pipeline.py:40
out_bm25 = root / "databases/bm25_dbs"               # 对应 src/finproof/pipeline.py:41

VectorDBIngestor().process_reports(in_dir, out_vec, out_docs)
# → databases/vector_dbs/{公司}.faiss + databases/company_documents/{公司}.json（含 chunks 与 pages）

BM25Ingestor().process_reports(in_dir, out_bm25)
# → databases/bm25_dbs/{公司}.pkl（分词：src/finproof/indexing/tokenization.py:12）

augment_reports_dir(in_dir)             # 先给 chunk 写 generated_questions（src/finproof/chunking/doc2query.py:137–196）
BM25Ingestor().process_reports(in_dir, out_bm25, use_generated_questions=True)
# → databases/bm25_dbs/{公司}_aug.pkl（索引文本 = build_augmented_text，见 src/finproof/chunking/doc2query.py:50–62）
```

常规入口（含 freshness 跳过、Doc2Query 与 BM25 开关）：

```bash
python main.py process-reports --config no_ser_tab           # 向量库 + （按 run_config.use_bm25_db）BM25 库
python main.py process-reports --config ser_tab --force      # 强制重建（跳过 freshness，src/finproof/pipeline.py:415）
python main.py doc2query                                     # 生成问题并写回 chunked_reports（断点续跑）
python main.py build-bm25 --doc2query                        # 只重建 {公司}_aug.pkl（src/finproof/cli.py:193–203）
python main.py process-questions --config max --doc2query    # use_doc2query=True，BM25 库陈旧时自动补建（src/finproof/pipeline.py:537–539）
```

> 顺序不能颠倒：检索侧 `use_doc2query=True` 时只读 `{公司}_aug.pkl`（`src/finproof/retrieval/hybrid.py:66–68`），
> 所以必须先跑 `doc2query` 生成问题，再跑 `build-bm25 --doc2query`（或 `process-reports --doc2query`）产出增强索引；否则建出的 `_aug.pkl` 只是普通索引的副本，或索引根本不存在。

对应调度代码：`src/finproof/pipeline.py:493`（向量库）、`src/finproof/pipeline.py:495`（BM25 库，带 `use_generated_questions`）、`src/finproof/cli.py:193–203`（`build-bm25`）。
