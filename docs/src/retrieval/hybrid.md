# hybrid.py 分析报告

> 面向：需要理解「用户提问 → 命中公司报告 → 召回文本块 → 融合/重排 → 交给 LLM 作答」这一段、并要排查召回质量、FAISS/BM25 索引映射、Doc2Query 增强索引选择、重排候选集、父文档检索（PDR）整页还原问题的开发者。
> 覆盖：`src/finproof/retrieval/hybrid.py`（共 480 行），即检索层的全部三种检索器与结果定位工具。
> 最后更新：2026-11-30（新增 Doc2Query 增强索引接入：`BM25Retriever` 增加 `index_variant` 与 `_index_path`，`HybridRetriever` 增加 `use_doc2query`）

## 0. 一句话定位

在「一家公司一个库」的离线产物上做在线召回：`VectorRetriever` 用 FAISS 内积索引做语义召回，
`BM25Retriever` 用 pickle 化的 `BM25Okapi` 做词法召回（可选 `{公司}_aug.pkl` 增强索引），`HybridRetriever` 把两路结果做 RRF 融合后交给
`LLMReranker` 重排——是整个 RAG 流水线**在线问答阶段的入口**。
两路检索都支持「父文档检索（PDR）」：命中分块后用 `find_parent_page` 按 `(sha1, page)` 换回该分块所属的**整页文本**，
并在整页结果里保留 `sha1` / `file_name` 来源字段。

```
databases{suffix}/company_documents/{company}.json            databases{suffix}/vector_dbs/{company}.faiss
        │  metainfo.company_name / content.chunks / content.pages    │  faiss.IndexFlatIP + 截断 2048 的 embedding
        │  （chunks 与 pages 都由 PDR 修复后的 ingestion 写入）        │
        ▼                                                             ▼
VectorRetriever.__init__(148) ── _load_dbs(216) ──► all_dbs = [{name, vector_db, document}]
        │                                                             │
        │                       databases{suffix}/bm25_dbs/{company}.pkl
        │                       或 {company}_aug.pkl（use_doc2query=True）
        ▼                                                             ▼
VectorRetriever.retrieve_by_company_name(269)     BM25Retriever.retrieve_by_company_name(80)
   └─ _get_embedding(174) → dashscope/openai → vector_db.search(k=top_n)(287)
        │                                                             │
        └────────────► HybridRetriever.retrieve_by_company_name(406) ◄───────────┘
                              ├─ _rrf_fuse(377)        两路倒数排名融合，distance 归一到 (0,1]
                              └─ LLMReranker.rerank_documents(471)   LLM 相关性 × llm_weight + 向量分 × (1-llm_weight)
                                        ▼
                              [{distance, page, lines, text, sha1, file_name, relevance_score, combined_score}]
                                        ▼
                              qa.processor.QuestionsProcessor.get_answer_for_company
                              （src/finproof/qa/processor.py:147–173）

PDR 路径：两路在 116 / 293 行调用 find_parent_page(21) — 从 content.pages 里按 (sha1, page) 取整页
        ▼
[{distance, page, text, sha1, file_name}]（整页；不再有 lines，但保留来源字段）
```

## 1. 模块职责

- **是什么**：检索层。负责加载「一家公司一个」的 FAISS 索引 / BM25 索引（content 或 Doc2Query 增强版）与合并分块文档、把 query 编码成 embedding、
  按公司名跨报告召回 top_n、用 RRF 融合词法+语义两路结果、调用 LLM 重排、并把分块还原出 `page` / `lines` / `sha1` / `file_name`
  定位信息；`return_parent_pages=True` 时再通过 `find_parent_page` 按 `(sha1, page)` 把分块换成整页；
  `full_context` 模式下支持直接吐回该公司全部页面。
- **不是什么**：不建索引（建索引起点在 `src/finproof/indexing/ingestion.py:95` `BM25Ingestor.create_bm25_index` 与
  `src/finproof/indexing/ingestion.py:180` `_create_vector_db`）；不做分块（`src/finproof/chunking/splitter.py`）；不生成 Doc2Query 问题（`src/finproof/chunking/doc2query.py`，本模块只按 `index_variant` 选索引）；不做回答生成与 Schema 校验
  （`src/finproof/qa/processor.py`、`src/finproof/llm/api.py`）；不解析 PDF（`src/finproof/parsing/docling_parser.py`）。
  文件内也没有任何写索引 / 写文档的代码，是**只读消费者**。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `find_parent_page` | 21–40 | 模块级函数 | PDR：按 `(sha1, page)` 从整页列表里找分块所属页，sha1 缺失时退化为只比页码 |
| `chunk_location` | 43–55 | 模块级函数 | 从分块取 `{page, lines}` 定位信息，兼容 Docling 页号与 MinerU 行号两种来源 |
| `BM25Retriever` | 58–143 | 类 | 词法检索：pickle 加载 `BM25Okapi`（content 或 augmented），按公司名召回 |
| `VectorRetriever` | 147–349 | 类 | 语义检索：启动时加载全部 FAISS 库与合并文档，query embedding 召回 |
| `HybridRetriever` | 352–480 | 类 | 组合检索：向量（可选 +BM25，可选增强索引）→ RRF 融合 → 可选 LLM 重排 |

## 2. 关键类与函数详解

### 2.1 `find_parent_page` / `chunk_location`：结果定位（第 21–55 行）

#### `find_parent_page(pages: List[Dict], chunk: Dict) -> Optional[Dict]`（21–40，PDR 新增）

- **作用**：给定一家公司的整页列表与一个命中的分块，返回该分块所属的整页 dict；`return_parent_pages=True` 时两路检索拿它换回整页文本。
- **输入**：`pages` 是 `content.pages`，每项 `{page, sha1, file_name, text}`（由 `src/finproof/indexing/ingestion.py:67` `_merge_company_pages` 合并、`src/finproof/chunking/splitter.py:243–248` 补 sha1/file_name）；`chunk` 是分块 dict，含 `page` / `sha1`。
- **输出**：整页 dict 或 `None`。
- **关键实现要点**：
  - `src/finproof/retrieval/hybrid.py:27–28` `pages` 为空直接返回 `None`——无整页产物时 PDR 安全退化为返回分块。
  - `src/finproof/retrieval/hybrid.py:29–30` `target_page = chunk.get("page")`、`target_sha1 = chunk.get("sha1")`，两者都用 `.get`，不抛 `KeyError`。
  - `src/finproof/retrieval/hybrid.py:32–37` 先按 `page` 号过滤（`33`），再要求 `sha1` 相等（`36`）——**必须同时匹配 sha1**：同一公司有多份报告、每份都从第 1 页开始，只按页码会取到别的报告的同一页（这正是 PDR 修复前「串号」的原因之一）。
  - `src/finproof/retrieval/hybrid.py:36` 的 `not target_sha1 or not page_sha1` 是只比页码的退化分支：老产物没有 `sha1` 时仍能工作。
  - `src/finproof/retrieval/hybrid.py:38–39` 记住「页码相同但 sha1 不同」的第一页作 `fallback`，`40` 行兜底返回——这是「宁可错页也不丢结果」的取舍，`sha1` 两端都齐全时不会走到。
- **实测**：重建后 `company_documents/中芯国际.json` 377 个 chunk、290 页，唯一 `(sha1,page)` 组合也是 290，因此同公司多报告的页号碰撞只能靠 sha1 区分。

#### `chunk_location(chunk: Dict) -> Dict`（43–55）

- **作用**：把分块统一成下游能消费的定位信息。Docling 路径的分块带 `page`，MinerU markdown 路径的分块带 `lines`（行号区间）。
- **输入**：分块 dict，可能含 `page`（int）和/或 `lines`（list）。
- **输出**：`{"page": ..., "lines": ...}`。
- **关键实现要点**：
  - `src/finproof/retrieval/hybrid.py:48` 先取 `lines = chunk.get("lines")`，`None` 安全。
  - `src/finproof/retrieval/hybrid.py:49–52` **优先**用 `chunk["page"]`；只有没有 `page` 且有 `lines` 时才用 `lines[0]` 兜底当页号。
- **异常**：两者都缺失时 `src/finproof/retrieval/hybrid.py:54` 抛 `ValueError("分块缺少 page 和 lines，无法定位来源")`（唯一显式异常）。

### 2.2 `BM25Retriever`（第 58–143 行）

构造 `BM25Retriever(bm25_db_dir: Path, documents_dir: Path, index_variant: str = "content")`（59–64）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `bm25_db_dir` | 无（必填） | BM25 pickle 库目录；具体文件名由 `_index_path` 按变体拼接（66–68） |
| `documents_dir` | 无（必填） | 合并公司文档目录，glob `*.json` 找同名公司（73） |
| `index_variant` | `"content"` | `"augmented"` 时读 `{company}_aug.pkl`（Doc2Query 增强索引），其余值一律读 `{company}.pkl` |

> 注：`__init__`（59–64）**只保存了三个属性，不加载任何索引**，索引在每次检索时线程内即时 `pickle.load`（96）。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_index_path` | 66–68 | 按 `index_variant` 拼出 `{company}.pkl` / `{company}_aug.pkl` | `company` | `Path` |
| `_find_matching_reports` | 70–78 | 全量扫描 `documents_dir/*.json`，按 `metainfo.company_name` 精确匹配 | `company_name` | `List[dict]` |
| `retrieve_by_company_name` | 80–143 | 逐报告加载 BM25 索引打分，跨报告合并取全局 top_n | `company_name, query, top_n, return_parent_pages` | `List[Dict]` |

关键实现要点：

- `src/finproof/retrieval/hybrid.py:66–68` **索引变体选择（新增）**：`suffix = "_aug" if self.index_variant == "augmented" else ""`（67），
  `return self.bm25_db_dir / f"{company}{suffix}.pkl"`（68）。`index_variant` **不做合法性校验**——拼错成 `"aug"`/`"Augmented"` 会静默退回 content 索引。
  与 `src/finproof/indexing/ingestion.py:119–120` 的落盘命名严格对应：`content` ↔ `{公司}.pkl`，`augmented` ↔ `{公司}_aug.pkl`。
- `src/finproof/retrieval/hybrid.py:73–77` 每次都把 `documents_dir` 下**所有** JSON 完整读一遍再比对公司名，无索引缓存，O(公司数) 次 JSON 解析。
- `src/finproof/retrieval/hybrid.py:91` 索引路径用 `document["metainfo"]["company_name"]` 拼（与入参同值，等于用文档里的名字而非调用方传的名字）。
- `src/finproof/retrieval/hybrid.py:92–94` 索引缺失时 `_log.warning` 后 `continue`——**不报错、静默少召回**；若该公司所有报告都缺索引，返回空列表（调用方拿到的是空结果而非异常）。日志文案里带 `variant={self.index_variant}`，可据此区分是 content 还是 `_aug.pkl` 缺失。
- `src/finproof/retrieval/hybrid.py:98–101` `chunks = document["content"]["chunks"]`、`pages = document["content"].get("pages", [])`（100）、
  `scores = bm25_index.get_scores(tokenized_query)`（101）。
- `src/finproof/retrieval/hybrid.py:99` 的注释仍写着「markdown 分块产物只有 content.chunks」——**已过时**：PDR 修复后 `chunked_reports/*.json` 与 `company_documents/*.json` 都带 `content.pages`。
- `src/finproof/retrieval/hybrid.py:103–109` **索引一致性校验（PDR 修复时新增）**：`if len(scores) != len(chunks)` 直接抛
  `RuntimeError("BM25 索引与分块数量不一致（索引 N 条 / 当前分块 M 条），公司 X 的 BM25 库已过期，请重建后再试…")`。
  这是把原来「静默错位/`IndexError`」变成「可操作报错」；`src/finproof/pipeline.py:497–516` 的 `_bm25_is_stale` 会在启动时按 mtime 自动重建，双保险。
- `src/finproof/retrieval/hybrid.py:110` `actual_top_n = min(top_n, len(scores))` 用**分数数组长度**做上界，`111` 行 `sorted(..., reverse=True)[:actual_top_n]` 是 BM25 分数降序取头部；
  校验（103–109）保证 `scores` 与 `chunks` 等长，因此 `chunks[index]`（113）不会再越界。
- `src/finproof/retrieval/hybrid.py:112` `score = round(float(scores[index]), 4)`，被塞进返回结果的 **`distance`** 键——注意该键在此处语义是
  「分数」而非距离（越大越相关），与名字相反；`VectorRetriever` 里 FAISS 的 `distance` 也是内积（越大越相似）。
- `src/finproof/retrieval/hybrid.py:114–116` `parent_page = None`；`if pages:` 时 `parent_page = find_parent_page(pages, chunk)`——
  用 `(sha1, page)` 匹配，而不是只比页码。
- `src/finproof/retrieval/hybrid.py:117–129` `return_parent_pages=True` 且有 `parent_page` 时返回整页
  `{distance, page, text, sha1, file_name}`（122–128），并用 `seen_pages` 去重。
  - `src/finproof/retrieval/hybrid.py:119` 去重键为 `page_key = (parent_page.get("sha1") or chunk.get("sha1", ""), parent_page["page"])`，
    即 **`(sha1, page)`**，`120–121` 判存在并登记。这样同一公司 9 份报告各自的「第 1 页」会作为 9 个不同 key 全部保留。
  - `src/finproof/retrieval/hybrid.py:126–127` `sha1` / `file_name` 先取整页对象上的值，页对象没有时回退到命中 chunk 上的值（`or` 短路）；
    这是 `references` 能拿到非空 `pdf_sha1` 的直接原因。
- `src/finproof/retrieval/hybrid.py:130–140` `else` 分支返回分块 `{distance, page, lines, text, sha1, file_name}`——**默认路径**，未改行为。
- `src/finproof/retrieval/hybrid.py:141–143` 跨报告合并后按 `distance` 降序，再切**全局** `top_n`——所以每份报告各自的 `actual_top_n` 之和可能远大于最终 `top_n`。

### 2.3 `VectorRetriever`（第 147–349 行）

构造 `VectorRetriever(vector_db_dir: Path, documents_dir: Path, embedding_provider: str = "dashscope")`（148–155）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `vector_db_dir` | 无（必填） | FAISS 索引目录，按 `{company_name}.faiss` 拼路径（232） |
| `documents_dir` | 无（必填） | 合并公司文档目录，构造时立即全量加载（152） |
| `embedding_provider` | `"dashscope"` | `openai` 或 `dashscope`，决定 LLM 客户端与 embedding 模型 |

- `src/finproof/retrieval/hybrid.py:152` `self.all_dbs = self._load_dbs()`——**构造即把目录下所有 JSON 与所有 FAISS 索引读进内存**，初始化很重。
- `src/finproof/retrieval/hybrid.py:154–155` provider 统一 `.lower()`；`self.llm = self._set_up_llm()`（openai 客户端或 `None`）。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_set_up_llm` | 157–172 | 按 provider 初始化客户端（openai 实例 / dashscope 设 key 并返回 `None`） | — | `OpenAI \| None` |
| `_get_embedding` | 174–203 | 把单条文本编码成向量，兼容 dashscope 两种返回结构 | `text` | `List[float]` |
| `set_up_llm`（`@staticmethod`） | 205–214 | 独立初始化一个 OpenAI 客户端（供静态余弦相似度用） | — | `OpenAI` |
| `_load_dbs` | 216–247 | 全量加载文档 + FAISS，建立 `{name, vector_db, document}` 列表 | — | `List[dict]` |
| `get_strings_cosine_similarity`（`@staticmethod`） | 249–258 | 用 OpenAI embedding 算两串余弦相似度 | `str1, str2` | `float` |
| `_find_matching_reports` | 260–267 | 在**已加载**的 `all_dbs` 中按 `company_name` 过滤（不再读盘） | `company_name` | `List[dict]` |
| `retrieve_by_company_name` | 269–319 | query embedding + FAISS search，跨报告合并取全局 top_n | `company_name, query, llm_reranking_sample_size, top_n, return_parent_pages` | `List[Dict]` |
| `retrieve_all` | 321–349 | `full_context` 模式：返回该公司全部页面 | `company_name` | `List[Dict]` |

关键实现要点与异常：

- `src/finproof/retrieval/hybrid.py:159` `load_dotenv()` 在**每次构造**时调用，用于读 `OPENAI_API_KEY` / `DASHSCOPE_API_KEY`（162、169、210）。
- `src/finproof/retrieval/hybrid.py:161–165` / `209–213` OpenAI 客户端固定 `timeout=None`（不限时）、`max_retries=2`；**未指定 base_url**。
- `src/finproof/retrieval/hybrid.py:172` / `203` provider 非 `openai` / `dashscope` 时抛 `ValueError(f"不支持的 embedding provider: ...")`。
- `src/finproof/retrieval/hybrid.py:176–181` OpenAI 走 `text-embedding-3-large`；`src/finproof/retrieval/hybrid.py:182–201` dashscope 走 `text-embedding-v1`，
  且 **dashscope 在函数内 `import`**（168、183），属于可选依赖的延迟导入。
- `src/finproof/retrieval/hybrid.py:188–201` dashscope 响应**同时兼容 `rsp['output']['embeddings'][0]['embedding']`（批量结构，189–194）与
  `rsp['output']['embedding']`（单条结构，195–199）**；注释（188）特别说明「不能用 `resp.output`，需用 `resp['output']`」。
  两条分支都检查 embedding 是否为空（192、197），空则抛 `RuntimeError`；结构都不匹配时 `src/finproof/retrieval/hybrid.py:201` 抛
  `RuntimeError(f"DashScope embedding API返回格式异常: {rsp}")`——注意异常消息里会**原样带上整个响应对象**。
  注意 OpenAI 分支（176–181）**没有**空值检查，与 dashscope 分支不对称。
- `src/finproof/retrieval/hybrid.py:169` 直接 `import dashscope` 后赋值 `dashscope.api_key`，用的是**模块级全局状态**，多实例/多线程共享同一 key。
- `src/finproof/retrieval/hybrid.py:216–247` `_load_dbs` 的三重容错：JSON 读失败 `_log.error` + `continue`（224–226）；缺 `company_name`
  `_log.warning` + `continue`（229–231）；FAISS 文件不存在 `_log.warning` + `continue`（233–235）；FAISS 读失败 `_log.error` + `continue`（238–240）。
  **全部失败都只降级为「该公司不在 all_dbs 里」，不会在启动时报错**。
- `src/finproof/retrieval/hybrid.py:232` 索引文件名是 `f"{company}.faiss"`，与 `src/finproof/indexing/ingestion.py:213` 写盘名一致；`src/finproof/indexing/ingestion.py:205` 的
  合并文档文件名同样是 `{company}.json`，三方靠 **company_name 字符串**对齐（含空格/斜杠/中文的公司名会直接进文件名）。
- `src/finproof/retrieval/hybrid.py:269` 签名里的 `llm_reranking_sample_size` **在方法体内从未使用**——它是 `HybridRetriever` 调下来的透传参数，
  这里只认 `top_n`。`HybridRetriever` 现在改为把放大后的条数通过 `top_n` 传下来（见 §2.4），该参数仍只是为兼容共享调用点而保留。
- `src/finproof/retrieval/hybrid.py:272–275` 公司未命中时 `_log.error` **并且**抛 `ValueError(f"No report found with '{company_name}' company name.")`。
- `src/finproof/retrieval/hybrid.py:277–278` embedding 转 `np.float32` 并 `reshape(1, -1)`；`src/finproof/retrieval/hybrid.py:286` `actual_top_n = min(top_n, len(chunks))`
  （此处用分块数做上界），`src/finproof/retrieval/hybrid.py:287` `vector_db.search(x=..., k=actual_top_n)`。
- `src/finproof/retrieval/hybrid.py:285` `pages = document["content"].get("pages", [])`；`291–293` `parent_page = None` → `if pages: parent_page = find_parent_page(pages, chunk)`；
  `294–304` PDR 分支返回整页 `{distance, page, text, sha1, file_name}`：
  - `src/finproof/retrieval/hybrid.py:295` 去重键与 BM25 路一致，为 `(parent_page.get("sha1") or chunk.get("sha1", ""), parent_page["page"])`；
    `296–297` 判存在并登记，`seen_pages` 在 `280` 行初始化。
  - `src/finproof/retrieval/hybrid.py:302–303` `sha1` / `file_name` 同样先取整页、再回退 chunk，保证两路 PDR 结果的来源字段一致。
  - `306–315` `else` 分支返回分块 `{distance, page, lines, text, sha1, file_name}`。
- `src/finproof/retrieval/hybrid.py:318–319` 按 `distance` **降序**排序后 `[:top_n]`。这与 `src/finproof/indexing/ingestion.py:184` 用 `faiss.IndexFlatIP`（内积）建库一致——
  内积越大越相似，方向正确；但若索引改成 L2 索引，这里会**完全取反**（见 §6）。
- `src/finproof/retrieval/hybrid.py:338` `retrieve_all` 用 `document["content"]["pages"]`（**不带 `.get` 默认值**）——PDR 修复后 `company_documents`
  必带 `pages`，正常产物不再 `KeyError`，但修复前建的旧产物仍会炸（见 §6）；`src/finproof/retrieval/hybrid.py:341` 按 `p["page"]` 升序。
- `src/finproof/retrieval/hybrid.py:343` 每条结果的 `distance` 被**硬编码为 `0.5`**，仅作为占位分让下游重排流程不崩。

### 2.4 `HybridRetriever`（第 352–480 行）

构造 `HybridRetriever(vector_db_dir, documents_dir, bm25_db_dir=None, use_bm25_db=False, llm_reranking=True, use_doc2query=False)`（353–374）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `vector_db_dir` | 无（必填） | 透传给内部 `VectorRetriever`（363） |
| `documents_dir` | 无（必填） | 透传给内部两个子检索器（363、371） |
| `bm25_db_dir` | `None` | BM25 pickle 目录；`use_bm25_db=True` 时为必填 |
| `use_bm25_db` | `False` | 是否启用第二路词法召回（364、367） |
| `llm_reranking` | `True` | 是否构建 `LLMReranker` 并做重排（365、374） |
| `use_doc2query` | `False` | BM25 是否使用 Doc2Query 增强索引（370–373）；只影响 `index_variant`，不影响向量侧 |

- `src/finproof/retrieval/hybrid.py:363` 内部**无条件**构造 `VectorRetriever`（意味着必然有 FAISS 全量加载 + embedding 客户端初始化）。
- `src/finproof/retrieval/hybrid.py:367–369` `use_bm25_db=True` 却未给 `bm25_db_dir` 时抛 `ValueError("use_bm25_db=True 时必须提供 bm25_db_dir")`。
- `src/finproof/retrieval/hybrid.py:370–373` **增强索引接线（新增）**：内部 `BM25Retriever(bm25_db_dir, documents_dir, index_variant="augmented" if use_doc2query else "content")`。
  也就是说 `use_doc2query` 不是独立的一路检索，只是把 BM25 的读文件后缀切到 `_aug.pkl`（`src/finproof/retrieval/hybrid.py:66–68`）。
- `src/finproof/retrieval/hybrid.py:374` `self.reranker = LLMReranker() if llm_reranking else None`——**重排器也在构造时初始化**（其内部同样会建 LLM 客户端）。
- **注意**：内部 `VectorRetriever` 用默认 `embedding_provider="dashscope"`（363），`HybridRetriever` **没有暴露 provider 参数**，无法切到 OpenAI embedding。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_rrf_fuse`（`@staticmethod`） | 377–400 | 多路结果倒数排名融合，分数归一到 `(0,1]` | `*result_lists, k=60, top_n=None` | `List[Dict]` |
| `retrieve_all` | 402–404 | `full_context` 模式直通向量检索器 | `company_name` | `List[Dict]` |
| `retrieve_by_company_name` | 406–480 | 向量（+BM25）→ RRF → LLM 重排 | 见下 | `List[Dict]` |

`_rrf_fuse` 实现要点：

- `src/finproof/retrieval/hybrid.py:384–388` 遍历每路结果，`rank` 从 0 起；去重键是 `(page, tuple(lines or []), text)`（386），
  **以文本内容+位置为身份**，因此同一分块在向量与 BM25 两路里会命中同一 key 被累加：`scores[key] += 1.0 / (k + rank + 1)`（387），
  而 `docs[key] = doc`（388）**后写覆盖先写**——两路都命中时保留的是最后一路（BM25）那份 doc。
- `src/finproof/retrieval/hybrid.py:389–390` 全空时返回 `[]`。
- `src/finproof/retrieval/hybrid.py:391` `max_score = max(scores.values())`，`src/finproof/retrieval/hybrid.py:395` `merged["distance"] = round(rrf_score / max_score, 4)`——
  文档字符串（378–381）明确说明这一步把 distance 归一到 `(0,1]` 作为「相似度」。
- `src/finproof/retrieval/hybrid.py:397–399` 按归一化 `distance` 降序（与「越大越相似」的约定一致），`top_n` 非 `None` 时截断。

`retrieve_by_company_name` 实现要点：

- 签名（406–416）：`company_name, query, llm_reranking_sample_size=28, recall_expansion=2, documents_batch_size=10, top_n=6, llm_weight=0.7, return_parent_pages=False`
  （各参数含义见 417–433 的 docstring）。
- `src/finproof/retrieval/hybrid.py:434` `t0 = time.time()` 起计时，全流程用**裸 `print`** 而非 `_log`（439、447、451、459、461、470、478、479）。
- `src/finproof/retrieval/hybrid.py:437` **召回放大**：
  `recall_n = max(llm_reranking_sample_size, llm_reranking_sample_size * max(1, recall_expansion))`。
  `max(1, ...)` 防止传入 0/负数把候选池清空；`max(sample_size, ...)` 保证只放大不缩小。
- `src/finproof/retrieval/hybrid.py:439` 日志打印放大倍数与实际条数：`开始向量检索（召回放大 x2，取 60 条）...`（默认 30 × 2 = 60）。
- `src/finproof/retrieval/hybrid.py:440–445` 第一路向量检索，`top_n=recall_n`（443），并把 `return_parent_pages` 透传下去（444）。
- `src/finproof/retrieval/hybrid.py:452–457` 启用 BM25 时同样以 `recall_n` 为 `top_n` 取第二路（455，并透传 `return_parent_pages`，456）。
- `src/finproof/retrieval/hybrid.py:460` `candidates = self._rrf_fuse(vector_results, bm25_results, top_n=llm_reranking_sample_size)`——
  **融合后立刻截断回重排池大小**，`461` 打印 `RRF融合后候选数`（默认 30）。
- `src/finproof/retrieval/hybrid.py:462–463` 未启用 BM25 时 `candidates = vector_results[:llm_reranking_sample_size]`——显式截断，
  因为此时 `vector_results` 最多有 `recall_n` 条，不截断会把 60 条全部送进重排（与「LLM 调用次数不变」的设计不符）。
- **放大只作用于召回、不作用于重排**：两路各取 `recall_n` 条，RRF 合并后去重，最终**仍只截断到 `llm_reranking_sample_size` 条**送 `rerank_documents`。
  `documents_batch_size` 决定每批送多少条进 LLM，因此**重排的 LLM 调用次数与放大前相同**；收益是原本在某一路排到第 30 名之后的块，
  现在能进入融合池并有翻盘机会。
- `src/finproof/retrieval/hybrid.py:466–467` `if not self.llm_reranking: return candidates[:top_n]`——不重排时直接从候选池切最终条数。
- `src/finproof/retrieval/hybrid.py:471–476` `self.reranker.rerank_documents(query=..., documents=candidates, documents_batch_size=..., llm_weight=...)`，
  返回的每条 doc 会多出 `relevance_score` 与 `combined_score`（见 `src/finproof/retrieval/reranking.py:326–330`、`366–370`），
  融合公式为 `llm_weight * relevance_score + (1-llm_weight) * doc['distance']`。
- `src/finproof/retrieval/hybrid.py:480` 最终 `return reranked_results[:top_n]`——重排返回的是**按 combined_score 降序**的列表，此处再切 `top_n`。
- `src/finproof/retrieval/hybrid.py:434–479` 的五段计时（向量 / BM25 / RRF 候选数 / 重排 / 总耗时）是排查性能的主要抓手。

## 3. 数据流

```
databases{suffix}/company_documents/{company}.json ──┬─► VectorRetriever._load_dbs(216) ──► all_dbs(152)
databases{suffix}/vector_dbs/{company}.faiss ────────┘        （构造期一次性加载，之后不再读盘）
                                                          │
query ──► _get_embedding(174) ──► np.float32 reshape(1,-1) (278)
                                   │
                                   ▼
                     vector_db.search(k=min(top_n, len(chunks))) (286–287)
                                   │  distances/indices
                                   ▼
                     chunks[index] (290) ──► chunk_location(43) ──► {page, lines}（仅默认分支）
                                   │
                                   │        content.pages(285) ──► find_parent_page(293) ──► 整页
                                   ▼
             [{distance, page, lines, text, sha1, file_name}]（308–315，按 distance 降序）
             或 PDR 模式 [{distance, page, text, sha1, file_name}]（298–304，按 (sha1,page) 去重）

documents_dir/*.json ──► BM25Retriever._find_matching_reports(70)   （每次检索全量读盘）
bm25_dbs/{company}.pkl 或 {company}_aug.pkl ──► _index_path(66) ──► pickle.load(96) ──► BM25Okapi.get_scores(101) ──► 长度校验(103–109)
                                   ▼
             [{distance=BM25分, page, lines, text, sha1, file_name}]（130–140，按 distance 降序）
             或 PDR 模式 [{distance, page, text, sha1, file_name}]（122–128，按 (sha1,page) 去重）

       以上两路 ──► HybridRetriever._rrf_fuse(377) ──► candidates（distance 归一到 (0,1]）
                                   │  两路各取 recall_n = sample_size × recall_expansion（437、443、455）
                                   │  融合后截断回 llm_reranking_sample_size（460 / 463）
                                   ▼
             LLMReranker.rerank_documents(471) ──► +relevance_score / combined_score
                                   ▼
             reranked_results[:top_n]（480）──► qa.processor.QuestionsProcessor
                                                  .get_answer_for_company（src/finproof/qa/processor.py:147–173）
                                   ▼
             src/finproof/llm/api.py 拼 prompt → LLM 作答 → Schema 校验
```

> 注：最终 `answers*.json` 里的 `page_index` 是 **0-based**——`src/finproof/qa/processor.py:449` 把内部 1-based 页号做了 `-1`。
> 因此 `page_index: 0` 表示报告第 1 页，属正常值，不是缺页或缺陷。
> BM25 侧的 `.pkl` 文件名由 `index_variant` 决定：`content` → `{公司}.pkl`，`augmented` → `{公司}_aug.pkl`（`src/finproof/retrieval/hybrid.py:66–68`）。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `faiss-cpu==1.9.0.post1` | `src/finproof/retrieval/hybrid.py:8`、`237` 读索引；索引由 `src/finproof/indexing/ingestion.py:184` `faiss.IndexFlatIP` 建（内积=余弦，前提是 embedding 已归一化） |
| 第三方库 | `rank-bm25==0.2.2` | `src/finproof/retrieval/hybrid.py:4` `BM25Okapi`；索引是 pickle 产物（`src/finproof/indexing/ingestion.py:122`） |
| 第三方库 | `openai==1.51.2` | `src/finproof/retrieval/hybrid.py:9`；`_set_up_llm`(161)/`set_up_llm`(209)/`get_strings_cosine_similarity`(252) 三处建客户端 |
| 第三方库 | `dashscope==1.27.7` | `src/finproof/retrieval/hybrid.py:168`、`183` **函数内延迟导入**；`requirements.txt:37` 并注明原先漏列、缺了会 ImportError |
| 第三方库 | `python-dotenv==1.0.1` | `src/finproof/retrieval/hybrid.py:10` `load_dotenv`；在 159、208 调用 |
| 第三方库 | `numpy` | `src/finproof/retrieval/hybrid.py:12`；278 转 `float32` 并 reshape，256 算余弦 |
| 标准库 | `json`(1)、`logging`(2)、`typing`(3)、`pickle`(6)、`pathlib`(7)、`os`(11)、`hashlib`(14)、`time`(16) | `hashlib`（14）与 `import pandas as pd`（15）在本文件**完全未使用**（见 §6） |
| 项目内模块 | `indexing.tokenization`(5) `tokenize_for_bm25` | BM25 query 与索引必须用**同一个**分词器，索引侧在 `src/finproof/indexing/ingestion.py:12` 导入同一函数 |
| 项目内模块 | `retrieval.reranking`(13) `LLMReranker` | `src/finproof/retrieval/hybrid.py:374` 构造，471 调 `rerank_documents` |
| 运行期约定 | `bm25_dbs/{company}.pkl` / `{company}_aug.pkl` | 由 `src/finproof/indexing/ingestion.py:119–122` 写出；`index_variant` 决定读哪一套（66–68）。`{company}_aug.pkl` 需先跑 `main.py doc2query` 再跑 `build-bm25 --doc2query` |
| 环境变量 | `DASHSCOPE_API_KEY` | `src/finproof/retrieval/hybrid.py:169`（dashscope 默认 provider 的唯一 key 来源）；`.env:5` 提供 |
| 环境变量 | `OPENAI_API_KEY` | `src/finproof/retrieval/hybrid.py:162`、`210`；`.env:4` 提供 |
| 环境变量 | 未读取的 provider 开关 | 代码**不读** `EMBEDDING_PROVIDER` 之类环境变量，provider 只能由构造参数传入（默认 `dashscope`，154） |
| 文件/目录 | `vector_db_dir/{company_name}.faiss` | `src/finproof/retrieval/hybrid.py:232`；由 `src/finproof/pipeline.py:38` 的 `databases{suffix}/vector_dbs` 派生 |
| 文件/目录 | `documents_dir/*.json` | 73（BM25，每次检索全量读）与 219（向量，构造时全量读）；对应 `src/finproof/pipeline.py:40` `databases{suffix}/company_documents`（BM25 侧也指向同一目录，见 `src/finproof/pipeline.py:544`） |
| 文件/目录 | `bm25_db_dir/{company_name}.pkl` 或 `{company_name}_aug.pkl` | `src/finproof/retrieval/hybrid.py:66–68`；`src/finproof/pipeline.py:41` `databases{suffix}/bm25_dbs` |
| 模块级常量 | `_log = logging.getLogger(__name__)`（18） | 该 logger **只用于 7 处错误/告警**（93、225、230、234、239、274、334），**所有计时输出走裸 `print`**（439、447、451、459、461、470、478、479），无统一日志开关 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/qa/processor.py:5` `from retrieval.hybrid import VectorRetriever, HybridRetriever`
- `src/finproof/qa/processor.py:147–155` `llm_reranking or use_bm25_db` 时构造 `HybridRetriever(vector_db_dir=..., documents_dir=..., bm25_db_dir=..., use_bm25_db=..., llm_reranking=..., use_doc2query=...)`（`use_doc2query` 在 154）
- `src/finproof/qa/processor.py:157–160` 两者都为假时构造 `VectorRetriever(vector_db_dir=..., documents_dir=...)`
- `src/finproof/qa/processor.py:161` `full_context` 分支 → `retriever.retrieve_all(company_name)`
- `src/finproof/qa/processor.py:167–173` 常规分支 → `retriever.retrieve_by_company_name(company_name=..., query=..., llm_reranking_sample_size=..., top_n=..., return_parent_pages=...)`
  ——**注意这是 `VectorRetriever`/`HybridRetriever` 的共享调用点**：`HybridRetriever` 有该参数，`VectorRetriever` 虽接受但**不使用** sample_size（见 §6）。
  该调用点不传 `recall_expansion`，因此走默认值 2。
- `src/finproof/pipeline.py:542–561` `process_questions` 构造 `QuestionsProcessor` 并注入 `vector_db_dir=self.paths.vector_db_dir`(543)、`bm25_db_dir=self.paths.bm25_db_path`(557)、
  `use_doc2query=self.run_config.use_doc2query`(558)，其中 `548` 行透传 `parent_document_retrieval=self.run_config.parent_document_retrieval`（PDR 的总开关）。
- `src/finproof/pipeline.py:572–593` `_build_processor` 构造 `QuestionsProcessor`，供 `answer_single_question`（638，645 调用）与 `answer_conversation` 复用同一条注入路径（574–593，`use_doc2query` 透传位于 590）。
- `BM25Retriever` **没有外部直接调用点**，只由 `src/finproof/retrieval/hybrid.py:370–373` 在 `HybridRetriever` 内部实例化（`index_variant` 由 `use_doc2query` 决定）
- `VectorRetriever.set_up_llm`（205）只被本文件的 `get_strings_cosine_similarity`（252）调用
- `VectorRetriever.get_strings_cosine_similarity`（250）在全仓库**无任何调用点**（`grep -rn` 仅命中定义与 `src/finproof/retrieval/hybrid.py:252` 内部）→ 死代码

下游（它调用谁）：

- `indexing.tokenization.tokenize_for_bm25(query)`（86）
- `retrieval.reranking.LLMReranker()`（374）与 `.rerank_documents(...)`（471）
- `rank_bm25.BM25Okapi` 实例的 `.get_scores(tokenized_query)`（101）
- `faiss.read_index(str(faiss_path))`（237）、`faiss.Index.search(x=..., k=...)`（287）
- `dashscope.api_key` 赋值（169）、`dashscope.TextEmbedding.call(model=..., input=[text])`（184–187）
- `OpenAI(...)`（161、209）、`llm.embeddings.create(input=..., model="text-embedding-3-large")`（177、253）
- `pathlib.Path.glob("*.json")`（73、219）、`open(...)`（74、95、222）、`pickle.load`（96）
- `json.load`（75、223）、`json.dump` **不在本文件**（检索层不落盘）
- 标准库 `time.time()`（434、446、458、469、477）、`hashlib`/`pandas` **无调用**

## 6. 注意事项 / 坑

**已修复（对照旧结论）**

- **PDR 曾静默失效（已修复）**：修复前 `src/finproof/indexing/ingestion.py` 写出的 `company_documents/{company}.json` 只有
  `{"metainfo": {...}, "content": {"chunks": [...]}}`，**没有 `pages` 键**，于是 `pages = document["content"].get("pages", [])` 恒为空、
  `parent_page` 恒 `None`、`if return_parent_pages and parent_page` 恒假——`return_parent_pages=True` 实际返回分块，
  配置项 `parent_document_retrieval=True`（`src/finproof/pipeline.py:666`、`677`）形同虚设。
  修复后：`src/finproof/indexing/ingestion.py:67–87` 合并 `content.pages` 并写入 `src/finproof/indexing/ingestion.py:203`，检索侧新增
  `find_parent_page`（21–40）按 `(sha1, page)` 匹配，两路各在 116 / 293 行调用。
  **同公司多报告时只比页码会串号**（每份报告都从第 1 页开始），sha1 匹配才是唯一性来源。
- **PDR 整页结果缺来源字段（已修复）**：原 BM25 分支（旧 111–119）与向量分支（旧 284–292）只返回 `{distance, page, text}`，
  下游 `_extract_references`（`src/finproof/qa/processor.py:96–108`）按 `result.get("sha1", "")` 取值只能拿到空串，
  于是 `answers*.json` 的 `references[].pdf_sha1` 为空。现在两路整页结果都带 `sha1` / `file_name`：
  `src/finproof/retrieval/hybrid.py:122–128`（BM25）与 `298–304`（向量），值为 `parent_page.get("sha1") or chunk.get("sha1", "")`、
  整页 `file_name` 缺失时同样回退到 chunk。**实测**：两路 PDR 结果都带回 `sha1`（如 `stock_10001`）与
  `file_name`（如 `【财报】中芯国际：中芯国际2024年年度报告.md`）；问答 5/5 成功，`answers_qwen_plus_04.json` 里
  5 道题的 `references` 全部带非空 `pdf_sha1`。
- **PDR 去重只按页码（已修复）**：原两处 `seen_pages`（旧 112–113、285–286）存的是 `parent_page["page"]`，
  同一公司 9 份报告每份都从第 1 页开始，后到的同号页会被丢弃，PDR 结果**变少但不串号**。
  现在 `src/finproof/retrieval/hybrid.py:119` / `295` 统一为
  `page_key = (parent_page.get("sha1") or chunk.get("sha1", ""), parent_page["page"])`，
  `seen_pages` 在 `88` / `280` 行初始化，「同页不同报告」会作为不同 key 全部保留。
  只有整页与 chunk 的 `sha1` 都为空时才会退化成只按页码去重（老产物场景）。
- **重排候选池没有放大（已修复）**：原实现里两路检索的 `top_n` 都直接等于 `llm_reranking_sample_size`，
  RRF 后再 `[:llm_reranking_sample_size]`，候选池只有 sample_size 条，`_rrf_fuse` 只能给两路都命中的 doc 叠分，**引入不了新候选**。
  现在 `retrieve_by_company_name` 新增 `recall_expansion: int = 2`（411），`437` 行算
  `recall_n = max(llm_reranking_sample_size, llm_reranking_sample_size * max(1, recall_expansion))`，
  向量（443）与 BM25（455）两路都用 `recall_n`；RRF 融合后仍截断到 `llm_reranking_sample_size`（460），
  `use_bm25_db=False` 分支也显式 `[:llm_reranking_sample_size]`（463）。**LLM 调用次数不变**，只是进入重排池的候选来源更宽。
  **实测**：日志先出现 `开始向量检索（召回放大 x2，取 60 条）`，再出现 `RRF融合后候选数: 30`。

**仍需注意**

- `src/finproof/retrieval/hybrid.py:59` + `66–68` **`index_variant` 没有合法性校验（新增注意）**：只有精确等于 `"augmented"` 才读 `_aug.pkl`，其它任何字符串（含大小写/拼写错误）都静默读 `{company}.pkl`。
  且这是**读侧选择**：`use_doc2query=True` 但库中只有 content 索引时，`src/finproof/retrieval/hybrid.py:92–94` 只 `_log.warning` 后 `continue`，
  最终由 `src/finproof/qa/processor.py:177` 抛 `ValueError("No relevant context found")`，报错信息完全看不出「是 `_aug.pkl` 缺失」。
- `src/finproof/retrieval/hybrid.py:370–373` **`use_doc2query` 的建库顺序（新增注意）**：它只切 BM25 的读文件后缀，不会自动建索引。
  正确顺序是先 `python main.py doc2query`（把问题写回 `chunked_reports/*.json`），再 `python main.py build-bm25 --doc2query`（或 `process-reports --doc2query`）生成 `_aug.pkl`；
  顺序颠倒或跳过第一步时，`build_augmented_text` 拿不到问题、`_aug.pkl` 只是普通索引的副本（`src/finproof/indexing/ingestion.py:114–117` 不报错）。
  另外 `src/finproof/pipeline.py:497–516` 的 `_bm25_is_stale` 只看 `bm25_dbs/*.pkl` 的**最早** mtime 与 chunk mtime，不区分 content/augmented，
  两套库新旧不一致时可能判断不出来，需要手动 `build-bm25 --doc2query` 或在重建时删除旧 pkl。
- `src/finproof/retrieval/hybrid.py:36` + `38–40` **兜底可能串号（边缘场景）**：块或页任一侧 `sha1` 缺失时函数退化为只比页码；
  若 `sha1` 齐全但都对不上，`38–39` 记住的第一个同号页会被 `40` 行返回——那是**别的报告的同一页**。
  正常重建后的产物 `sha1` 完整，不会走到该分支；只有新旧产物混用/手工改 JSON 时才需要留意。
- `src/finproof/retrieval/hybrid.py:103–109` **已把越界改为显式报错**：旧版 `actual_top_n = min(top_n, len(scores))` + `chunks[index]` 在
  BM25 库与 chunks 数量不一致时会静默错位或 `IndexError`；现在直接抛 `RuntimeError` 并提示「删除 pkl 后重跑」。
  仍要注意：该校验只在**检索时**触发，`src/finproof/pipeline.py:497–516` 的 mtime 自愈只能覆盖「BM25 早于分块」这一种情况。
- `src/finproof/retrieval/hybrid.py:338` **仍未加默认值**：`retrieve_all` 用 `document["content"]["pages"]`，PDR 修复后新产物都带 `pages`，
  但**修复前建的旧 `company_documents`** 会让 `full_context=True`（`src/finproof/qa/processor.py:163–164`）直接 `KeyError: 'pages'`；重建数据库即可。
- `src/finproof/retrieval/hybrid.py:343` **语义可疑**：`retrieve_all` 给每条结果硬编码 `"distance": 0.5`，
  下游 `src/finproof/retrieval/reranking.py:326–330` 的 `combined_score = llm_weight*s + (1-llm_weight)*distance` 会因此把 0.5 当成真实向量相似度参与加权。
- `src/finproof/retrieval/hybrid.py:112` / `289` **命名与语义相反**：字段叫 `distance`，实际存的是「越大越相关」的分（BM25 分 / FAISS 内积）。
  所有排序都按 `reverse=True`（111、318），说明约定是相似度；新读者极易误读。注意 `src/finproof/retrieval/reranking.py:325` 的注释现在也写成
  「归一化后的距离（越大越相关）」，与本文件的用法一致，**只剩字段名有误导性**。
- `src/finproof/retrieval/hybrid.py:269` **签名与实现不符**：返回类型标注 `List[Tuple[str, float]]`，实际返回 `List[Dict]`（298–315）；
  参数 `llm_reranking_sample_size: int = None` 在方法体内**完全未使用**（默认值还是 `None` 而非整数）。
  由于 `src/finproof/qa/processor.py:167–173` 是 `VectorRetriever`/`HybridRetriever` 的共享调用点，
  **当 `llm_reranking=False and use_bm25_db=False` 时 `top_n=self.top_n_retrieval`**（`src/finproof/qa/processor.py:171`），
  即向 `VectorRetriever.retrieve_by_company_name` 的 `top_n` 传 `top_n_retrieval`，最终只返回这么多条候选，**不做重排**。
- `src/finproof/retrieval/hybrid.py:460` **RRF 截断位置**：融合结果按归一化 RRF 分降序后取前 `llm_reranking_sample_size` 条；
  两路各 60 条的池子去重后通常多于 30，所以「第 31–60 名」的块确实可能挤进重排池，这也是放大真正生效的地方。
- `src/finproof/retrieval/hybrid.py:388` `docs[key] = doc` **后写覆盖**：向量路与 BM25 路命中同一 key 时，
  保留的是**后传入的那一路**（调用处顺序为 vector, bm25，故保留 BM25 的 doc，其 `distance` 会被 395 行覆盖为归一化 RRF 分）。
- `src/finproof/retrieval/hybrid.py:386` **RRF 去重键依赖文本原文**：`(page, tuple(lines or []), text)` 中 `text` 是全文字符串；
  同一分块若两路返回的 `text` 有空白差异，会被当成两个不同的 key 重复计分。
  PDR 模式下两路返回的是**整页** `{page, text, sha1, file_name}`（无 `lines`），RRF 的 key 就退化为 `(page, (), 整页文本)`；
  页的去重已经在各自检索器内按 `(sha1, page)` 做过，RRF 这里不再看 sha1。
- `src/finproof/retrieval/hybrid.py:73–77` **性能坑**：`BM25Retriever._find_matching_reports` 每次调用都 `glob` + 全量 `json.load` 整个
  `documents_dir`（一家公司一份大 JSON，PDR 后还多了 290 页整页文本，单文件更大）；`QuestionsProcessor` 每问答一题都新建检索器
  （`src/finproof/qa/processor.py:144–158`），因此是**每问题一次全量扫描**，且与 `VectorRetriever._load_dbs`（构造期加载）不对称。
- `src/finproof/retrieval/hybrid.py:152` **内存/耗时坑**：`VectorRetriever.__init__` 即加载目录下全部 JSON 与全部 FAISS 索引，
  再叠加 `src/finproof/retrieval/reranking.py:120–135` 的 reranker 初始化（内含 dashscope key 赋值）；`src/finproof/pipeline.py:647` 用 `[计时] QuestionsProcessor 初始化耗时` 观测。
- `src/finproof/retrieval/hybrid.py:92–94` **静默降级**：BM25 索引缺失只 `_log.warning` 并 `continue`，
  最终可能返回空列表；调用方 `src/finproof/qa/processor.py:177` 才抛 `ValueError("No relevant context found")`，
  **报错信息丢失了「到底缺哪个索引（content 还是 `_aug`）」这一关键线索**（日志里的 `variant=` 是唯一线索）。
- `src/finproof/retrieval/hybrid.py:224–240` 同样静默降级：JSON/FAISS 任一步失败都只记日志后 `continue`，
  公司不在 `all_dbs` 里时表现为 272–275 行的 `No report found`，**误导排查方向**（真实原因是索引损坏/公司名不一致）。
- `src/finproof/retrieval/hybrid.py:386` 与 `43–55` **两条定位路线不一致**：`_rrf_fuse` 用 `lines` 做身份的一部分，
  而 `chunk_location` 在 Docling 路径下返回的 `lines` 可能是 `None`；MinerU 路径则永远没有 `page`（此时 `page` 回落成行号，语义已偏）。
- `src/finproof/retrieval/hybrid.py:201` **异常消息过长**：`RuntimeError(f"...: {rsp}")` 会把完整 API 响应对象塞进异常（可能包含 key/大 payload）。
- `src/finproof/retrieval/hybrid.py:169` **全局状态副作用**：dashscope 的 API key 写在模块全局上，
  与 `src/finproof/indexing/ingestion.py:130`、`src/finproof/retrieval/reranking.py:144`、`src/finproof/llm/api.py:677` 共享同一全局；多 provider 混用时会互相覆盖。
- `src/finproof/retrieval/hybrid.py:14` / `15` / `3` **未使用导入**：`import hashlib` 与 `import pandas as pd` 在本文件零引用（§4 已核实），
  `Union`（3）同样未使用（`Optional` 已被 `find_parent_page` 使用，不再多余）。
- `src/finproof/retrieval/hybrid.py:363` **不可配置 embedding**：`HybridRetriever` 内部 `VectorRetriever` 用默认 `dashscope`，
  无法通过 `HybridRetriever` 切到 OpenAI embedding；而 `src/finproof/qa/processor.py:144–158` 在
  `llm_reranking=True` 或 `use_bm25_db=True` 时只会用 `HybridRetriever`（`src/finproof/pipeline.py:542–561` 的配置即如此），**OpenAI embedding 永远走不到**。
- `src/finproof/retrieval/hybrid.py:434` 起全部用 `print` 输出计时，无 `_log` 与级别控制，批量问答复用时日志会与并发输出交错。
- `src/finproof/retrieval/hybrid.py:456` BM25 路同样透传 `return_parent_pages`，PDR 修复后**这条参数真正生效**（此前 `pages` 恒空所以无效）。
- **不是缺陷**：`references` 里的 `page_index` 是 0-based（`src/finproof/qa/processor.py:449` 做了 `-1`），
  出现 `page_index: 0` 是正常的报告第 1 页，不要按「缺页」排查。

## 7. 最小使用示例

向量检索（需要已建好 `databases{suffix}/vector_dbs/{company}.faiss` 与 `databases{suffix}/company_documents/{company}.json`，
且 `.env` 里有 `DASHSCOPE_API_KEY`）：

```python
from pathlib import Path
from finproof.retrieval.hybrid import VectorRetriever

r = VectorRetriever(
    vector_db_dir=Path("data/stock_data/databases/vector_dbs"),
    documents_dir=Path("data/stock_data/databases/company_documents"),
    embedding_provider="dashscope",   # 或 "openai"（需 OPENAI_API_KEY）
)
hits = r.retrieve_by_company_name(company_name="中芯国际", query="2024年营业收入是多少", top_n=3)
# → [{"distance": 0.83, "page": 12, "lines": None, "text": "...", "sha1": "...", "file_name": "..."}, ...]

pages = r.retrieve_by_company_name(
    company_name="中芯国际", query="2024年营业收入是多少", top_n=3, return_parent_pages=True
)
# → [{"distance": 0.83, "page": 1, "text": "<华泰研报第 1 页全文，实测 3605 字符（对应小块 2471 字符）>",
#      "sha1": "stock_10001", "file_name": "【财报】中芯国际：中芯国际2024年年度报告.md"}, ...]
```

混合检索 + LLM 重排（需要额外存在 `databases{suffix}/bm25_dbs/{company}.pkl`；若 `use_doc2query=True`，则需要 `{company}_aug.pkl`）：

```python
from pathlib import Path
from finproof.retrieval.hybrid import HybridRetriever

retriever = HybridRetriever(
    vector_db_dir=Path("data/stock_data/databases/vector_dbs"),
    documents_dir=Path("data/stock_data/databases/company_documents"),
    bm25_db_dir=Path("data/stock_data/databases/bm25_dbs"),
    use_bm25_db=True,
    llm_reranking=True,
    use_doc2query=False,            # True 时 BM25Retriever 改读 {公司}_aug.pkl（src/finproof/retrieval/hybrid.py:370–373）
)
results = retriever.retrieve_by_company_name(
    company_name="中芯国际",
    query="2024年营业收入是多少",
    llm_reranking_sample_size=28,   # 送重排的候选池大小（融合后截断到该数）
    recall_expansion=2,             # 召回放大：两路各取 28*2=56 条再融合
    documents_batch_size=10,        # 每次送 LLM 的文档数
    top_n=6,                        # 最终返回条数
    llm_weight=0.7,                 # LLM 分权重
    return_parent_pages=False,
)
# 每条含 distance / relevance_score / combined_score，按 combined_score 降序
```

> `use_doc2query=True` 前必须先建增强索引：`python main.py doc2query` → `python main.py build-bm25 --doc2query`。
> 找不到 `{公司}_aug.pkl` 时 BM25 路只会 warning 后跳过（`src/finproof/retrieval/hybrid.py:92–94`），不会自动回退到 content 索引。

常规入口（走 `QuestionsProcessor`，它会按配置自动择 `HybridRetriever` 或 `VectorRetriever`）：

```bash
python main.py process-questions --config pdr   # 对应 src/finproof/pipeline.py:665–672 的 RunConfig（parent_document_retrieval=True）
python main.py process-questions --config max --doc2query   # use_bm25_db=True + use_doc2query=True（src/finproof/cli.py:119、122）
```

> 注：`answer_single_question`（`src/finproof/pipeline.py:638`）**没有对应的 CLI 子命令**（`main.py` 的批量子命令是
> `parse-pdfs`、`serialize-tables`、`export-markdown`、`doc2query`、`process-reports`、`process-questions`、
> `build-bm25`，交互式入口 `chat` 走 `answer_conversation`、`agent` 走 `ask_agent`），只能以 Python 方式调用。

对应调度代码：`src/finproof/pipeline.py:518–570` → `src/finproof/qa/processor.py:147–173` → `src/finproof/retrieval/hybrid.py:406–480`。
