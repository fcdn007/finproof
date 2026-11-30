# versioning.py 分析报告

> 面向：要换切分参数（块大小 / 重叠）却担心「改了会不会让检索变差」、或需要向别人证明「这个参数是量过的」的开发者。
> 覆盖：`src/finproof/knowledge/versioning.py`（共 468 行）+ `src/finproof/cli.py` 的 `kb-version` 命令组（204–290），即**知识库切片版本管理与 A/B 对比**。
> 最后更新：2026-11-30

## 0. 一句话定位

把「一套切分参数作用在同一批 markdown 报告上」固化成一个**可复现的版本快照**（分块 + 公司合并文档 + BM25 索引，可选 FAISS），
再对两个版本跑**统计层 + 检索层**的对照，回答一个问题：*换切片参数之后，召回的东西变了多少、上下文贵了多少。*

```
03_reports_markdown/*.md（主链路产物，与 Pipeline 共用）
   │
   ▼  ChunkVersionManager.create(version_id, chunk_size, chunk_overlap)
   ├── TextSplitter.split_markdown_reports   (src/finproof/knowledge/versioning.py:144)
   │      └─→ versions/<id>/chunked_reports/*.json
   ├── _build_company_documents              (218)
   │      └─→ versions/<id>/company_documents/{公司}.json   ← 检索入口
   ├── _build_bm25 → BM25Ingestor            (232)
   │      └─→ versions/<id>/bm25_dbs/{公司}.pkl
   ├── _build_vector（可选，--build-vector）  (235)
   │      └─→ versions/<id>/vector_dbs/{公司}.faiss
   └── manifest.json（参数 + 统计 + 产物清单）  (178–179)
                    │
                    ▼  compare(a, b)
        compare_statistics (262)  ──→ 分块数 / 平均长度 / 覆盖页数
        compare_retrieval  (324)  ──→ 页码重叠 / 内容重叠 / Top-1 同页率
                    └─→ write_report (397) → versions/comparisons/ab_<A>_vs_<B>_<时间>.md/.json
```

> 提示：这个模块**不 produce 新的检索能力**，它只做「版本化 + 对照」。线上问答仍然读 `data/stock_data/databases/` 下的主链路产物，
> 版本目录是旁挂的实验区，删掉不影响主流程。

## 1. 模块职责

**是什么**

- 一个「切分参数 → 可复现快照」的注册表：版本目录自带 `manifest.json`，记录 `chunk_size` / `chunk_overlap` / 创建时间 / 统计 / 产物路径。
- 一个 A/B 对照器：同公司、同问题集，在两个版本上各跑一次检索，输出可读的 Markdown 报告。
- 一个「参数取舍」的证据来源：报告里同时给出**分块数量**与**top-k 上下文总字符数**，这两者正是切分粒度的核心 trade-off。

**不是什么**

- 不是准确率评测器。仓库的 `data/stock_data/questions.json` 只有题目（`{"text", "kind"}`）**没有 gold chunk**，
  任何「准确率 / Hit@k」都需要标注数据，硬算出来的数字是编的——所以本模块只报「两个版本的检索结果差异」，不报「谁更准」。
- 不是索引迁移工具。它不会把 `vector_dbs` / `bm25_dbs` 的主链路产物换成某个版本；要切主链路请改 `RunConfig` / `TextSplitter` 的默认参数后重跑 pipeline。
- 不做版本间的 git 语义（diff / revert）。版本目录就是一份普通快照，`--force` 直接覆盖。

对外符号清单：

| 符号 | 行号 | 职责 |
|---|---|---|
| `ChunkVersionManager` | 84 | 唯一的类，创建 / 列举 / 对比 |
| `DEFAULT_VERSIONS_DIR` | 45 | `data/stock_data/databases/versions` |
| `DEFAULT_REPORTS_MARKDOWN_DIR` | 46 | `data/stock_data/debug_data/03_reports_markdown` |
| `DEFAULT_CHUNK_SIZE` / `DEFAULT_CHUNK_OVERLAP` | 48 / 49 | 30 / 5（与主链路一致） |
| `_ngrams` / `_ngram_jaccard` | 57 / 66 | 字符 3-gram Jaccard，跨切分边界比内容相似度 |
| `_page_key` | 75 | `(sha1, page)`，跨版本对齐「命中了哪一页」 |

## 2. 关键函数详解

### 2.1 `create(version_id, ..., chunk_size=30, chunk_overlap=5, force=False, build_bm25=True, build_vector=False)` — `src/finproof/knowledge/versioning.py:98`

**输入**：版本 id、可选报告目录 / `subset.csv`、切分参数、是否建向量库。
**输出**：写盘的 manifest dict。

**前置校验**（`:118–121`）：

- `chunk_size <= 0` → `ValueError("chunk_size 必须为正整数")`；
- `chunk_overlap < 0 or chunk_overlap >= chunk_size` → `ValueError`（`chunk_overlap >= chunk_size` 会让 `split_markdown_file` 的步长 `chunk_size - chunk_overlap` 变成 0 或负数 → 死循环，必须挡在入口）；
- 报告目录不存在 / 目录下没有 `.md` → `FileNotFoundError`；
- 同名版本已存在且没给 `force` → `FileExistsError`，带修复提示「加 --force 覆盖」。

**执行顺序**：`rm -rf`（仅 force）→ `split_markdown_reports` → `_compute_stats` → `_build_company_documents` → 可选 `_build_bm25` / `_build_vector` → 写 `manifest.json`。

**关键设计**：`_build_company_documents` **必须**先于 BM25 构建——`BM25Retriever` 的 `documents_dir` 指向 `company_documents/`，
`bm25_index.get_scores()` 的返回长度必须与该公司合并后的 chunk 数一致（`src/finproof/retrieval/hybrid.py:105` 有一致性校验，不一致直接 `RuntimeError`）。

### 2.2 `_compute_stats(chunk_dir)` — `src/finproof/knowledge/versioning.py:188`

逐份读取 `chunked_reports/*.json`，产出：

| 字段 | 含义 |
|---|---|
| `total_reports` / `total_chunks` | 报告份数 / 分块总数 |
| `total_pages` | `{(sha1, page)}` 的去重页数（**只统计「有分块落上」的页**，纯图片页不计） |
| `avg_chars` / `median_chars` / `max_chars` / `min_chars` | 分块字符长度分布 |
| `per_report` | 每份报告的 `chunks` / `avg_chars` / `max_chars` / `pages` |

> 用中位数而不只看平均值：年报里表格页会产生上万字符的异常块（v30_5 实测 `max_chars=44267`），均值会被拉偏。

### 2.3 `compare_statistics(a, b)` — `src/finproof/knowledge/versioning.py:262`

读两个 manifest，输出 `metrics[]`（指标 / A / B / 差值 / 百分比变化）与 `per_report` 对照表。
差值统一 `round(..., 2)` 后再算百分比，避免浮点尾数（早期版本会把 `2312.9999999999995` 写进报告表格）。

对照的 6 个指标：报告份数、分块总数、覆盖页数、平均字符数、中位字符数、最大字符数。

### 2.4 `compare_retrieval(a, b, questions, company, top_k=10, mode="bm25")` — `src/finproof/knowledge/versioning.py:324`

对每个问题在两个版本上各检索一次，算三组数：

| 指标 | 算法 | 为什么这样算 |
|---|---|---|
| `page_overlap` | `{(sha1, page)}` 集合的 Jaccard | 切分边界变了但「命中的页」可能没变，这是最稳的对齐单位 |
| `content_overlap` | top-k 全文拼接后的**字符 3-gram Jaccard** | 块边界不同 → 文本永不逐字相等；n-gram 才能衡量「内容重叠」 |
| `top1_same` | 两版 Top-1 是否落在同一 `(sha1, page)` | 一句话回答「头号证据换没换」 |

**踩过的坑（重要）**：第一版用的是「分块文本 sha1 集合的 Jaccard」，结果恒为 **0.00%** ——
因为 `chunk_size=30` 与 `chunk_size=60` 切出来的块文本永远不相等，连 Top-1 明明是同一页同一段也被判成「不同」。
换成 n-gram 后同一组数据从 0% 变成 **52.08%**，Top-1 同页率 60%。**跨切分粒度的相似度不能用精确匹配。**

`mode` 两档：

- `bm25`（默认）：`BM25Retriever`，零成本、可复现，适合快速迭代参数；
- `hybrid`：`HybridRetriever(use_bm25_db=True, llm_reranking=False)`，走真实的向量 + BM25 RRF 融合；
  要求该版本建过向量库（`--build-vector`），否则 `RuntimeError` 提示。**显式关掉 LLM 重排**——A/B 要看检索差异，不该混入重排器的随机性。

### 2.5 `write_report(statistics_cmp, retrieval_cmp, output_dir=None)` — `src/finproof/knowledge/versioning.py:397`

输出一对文件到 `versions/comparisons/`：`ab_<A>_vs_<B>_<YYYYmmdd_HHMMSS>.json` 与同名 `.md`。
Markdown 四节：统计对比表 / 分报告分块数表 / 检索对比表 / 「怎么读这份报告」。

## 3. 数据流（对比阶段的实测样例）

```
$ python main.py kb-version create v30_5  --chunk-size 30 --chunk-overlap 5  --build-vector
[版本 v30_5] 完成：377 个分块 / 9 份报告 / 覆盖 240 页
$ python main.py kb-version create v60_10 --chunk-size 60 --chunk-overlap 10 --build-vector
[版本 v60_10] 完成：190 个分块 / 9 份报告 / 覆盖 180 页

$ python main.py kb-version compare v30_5 v60_10 --top-k 10 --mode hybrid
页码重叠：30.10% / 内容重叠：47.46% / Top-1 同页率：60.00%
```

对照结果（真实跑出来的数）：

| 指标 | v30_5 | v60_10 | 变化 |
|---|---|---|---|
| 分块总数 | 377 | 190 | −49.6% |
| 平均字符数 | 2282.4 | 4595.4 | +101.3% |
| 覆盖页数 | 240 | 180 | −25.0% |
| top-10 上下文总字符 | 20198 | 36972 | +83% |
| Top-k 页码重叠 | — | — | 30.1% |
| Top-k 内容重叠 | — | — | 47.5% |

> 读法：块放大一倍后，分块数腰斩、单块字符翻倍，**同一个 top-10 塞进 prompt 的字符数从 2 万涨到 3.7 万**（约 +83% token），
> 而命中的页只重叠 30%——说明「块更大 = 更全」的直觉要用成本换，而且换来的证据有 2/3 是不同的。

## 4. 依赖与配置

| 依赖 | 用途 |
|---|---|
| `src.text_splitter.TextSplitter` | 复用主链路的分块实现（含 `# Page N` → 整页聚合） |
| `src.ingestion.BM25Ingestor` / `_merge_company_chunks` / `_merge_company_pages` | 建索引与公司合并文档，**不重复实现** |
| `retrieval.hybrid.BM25Retriever` / `HybridRetriever` | 对比时的检索器 |
| `src.ingestion.VectorDBIngestor` | 仅 `--build-vector` 时延迟导入（会拉 `dashscope` 并产生 embedding 调用） |

路径与常量（`src/finproof/knowledge/versioning.py:45–49`）：

```
data/stock_data/databases/versions/          # DEFAULT_VERSIONS_DIR，整个目录被 .gitignore 忽略
  ├── <version_id>/{manifest.json,chunked_reports,company_documents,bm25_dbs,vector_dbs}
  └── comparisons/ab_*_vs_*_*.{md,json}
data/stock_data/debug_data/03_reports_markdown/   # 输入（主链路 MinerU 产物）
data/stock_data/subset.csv                        # file_name → company_name / sha1
```

不需要任何 API key（`mode=bm25` 时）；`--build-vector` 需要 `DASHSCOPE_API_KEY`。

## 5. 调用关系

| 调用方 | 位置 | 说明 |
|---|---|---|
| CLI `kb-version create` | `src/finproof/cli.py:210` / `src/finproof/cli.py:217` | 生成快照 |
| CLI `kb-version list` | `src/finproof/cli.py:232` / `src/finproof/cli.py:233` | 表格列出所有版本 |
| CLI `kb-version compare` | `src/finproof/cli.py:249` / `src/finproof/cli.py:258` | 统计 + 检索对比，写报告 |

**没有被 `Pipeline` 调用**：版本对比是运维 / 实验动作，不进主流水线，也不参与 `_compute_input_signature` 的增量判定。

## 6. 注意事项 / 坑

1. **跨切分粒度不能用精确匹配做相似度**（见 §2.4）：同页同段在两个版本里文本不同，sha1 集合 Jaccard 恒为 0。这是本模块开发时真实踩到的第一个坑。
2. **`chunk_overlap >= chunk_size` 必须挡在入口**：`TextSplitter.split_markdown_file` 的步长是 `chunk_size - chunk_overlap`，等于 0 会死循环。`create()` 已经校验并抛 `ValueError`。
3. **`company_documents` 必须先建、再建 BM25**：`BM25Retriever` 用 `documents_dir/*.json` 找公司文档，索引条目数必须等于合并后 chunk 数，否则 `src/finproof/retrieval/hybrid.py:105` 抛「BM25 索引与分块数量不一致」。
4. **`total_pages` 是「有分块覆盖的页」**，不等于 PDF 总页数：v30_5 覆盖 240 页，而 9 份报告的父文档页数是 290——差的部分是没有正文的空白页 / 纯图片页。
5. **hybrid 模式会关掉 LLM 重排**（`llm_reranking=False`）是刻意的：否则 A/B 的差异里混进重排模型的不确定性，无法归因到切分参数。
6. **版本目录整体在 `.gitignore` 里**（`data/stock_data/databases/`），不会随仓库分发；换机器要重新 `create`。
7. **不做清理**：每建一个版本就落一份分块（v30_5 约 5 MB），长期实验记得手动删旧的 `data/stock_data/databases/versions/<id>/`。
8. **不报准确率**：没有 gold chunk，报告里只出现「重叠度 / Top-1 同页率 / 上下文长度」，不要被误读成「质量分」。

## 7. 最小使用示例

```bash
# 1) 建两个版本（BM25 必建，向量可选）
python main.py kb-version create v30_5  --chunk-size 30 --chunk-overlap 5  --notes "主链路默认"
python main.py kb-version create v60_10 --chunk-size 60 --chunk-overlap 10 --notes "粗粒度" --build-vector

# 2) 看看有哪些版本
python main.py kb-version list

# 3) 对比（默认 BM25 单路；带向量库的版本可以 --mode hybrid）
python main.py kb-version compare v30_5 v60_10 --top-k 10 --mode hybrid

# 4) 只比统计、不跑检索
python main.py kb-version compare v30_5 v60_10 --skip-retrieval

# 5) 换一批问题 / 换个公司
python main.py kb-version compare v30_5 v60_10 --company 中芯国际 --questions path/to/questions.json
```

Python 里直接用：

```python
from finproof.knowledge.versioning import ChunkVersionManager

manager = ChunkVersionManager()
manager.create("v20_4", chunk_size=20, chunk_overlap=4, notes="更细的块")
stats = manager.compare_statistics("v30_5", "v20_4")
retrieval = manager.compare_retrieval("v30_5", "v20_4", ["2024年营业收入是多少？"], "中芯国际", top_k=10)
print(manager.write_report(stats, retrieval))
```
