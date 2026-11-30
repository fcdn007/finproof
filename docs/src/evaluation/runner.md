# runner.py 分析报告

> 面向：要跑多配置检索对照、读/改评估报告，或要判断「某个配置分数低是检索差还是索引过期」的开发者。
> 覆盖：`src/finproof/evaluation/runner.py`（196 行）
> 最后更新：2026-11-30

## 0. 一句话定位

在同一份评测集上依次跑 6 种「BM25 / 混合 / Doc2Query / LLM 重排」组合，逐条容错地算出页面级指标，再渲染成「汇总表 + 相对基线差值表 + 口径说明」的 Markdown/JSON 报告。

```
eval_set_<N>.json ──load_eval_set──▶ items
        │
        ▼  EvalRunner(top_n=10).run(items, config_names)
  for name: _retriever(name)（进程内缓存，避免重复加载 FAISS）
    bm25 → BM25Retriever(index_variant=content|augmented)
    hybrid → HybridRetriever(use_doc2query, llm_reranking)
  for item: _retrieve → page_key → rank（单条 try/except）
  metrics.aggregate(ks) + failures + elapsed_sec
        │
        ▼  write_report → reports/eval_<stamp>.{json,md}
```

## 1. 模块职责

**是什么**

- **配置矩阵执行器**：`CONFIGS`（`:26–33`）把「检索方式 × 索引变体 × 是否重排」固化成 6 个名字，`run()` 按名字顺序跑。
- **容错与计时外壳**：单条检索异常不中断整轮（`:111–116`），每条配置单独记 `failures` / `elapsed_sec`。
- **报告渲染器**：`write_report`（`:139`）同时写 JSON（完整逐条样本）与 Markdown（汇总 + 差值 + 口径）。

**不是什么**

- 不实现检索（委托 `src/finproof/retrieval/hybrid.py`），不造标注（不 import dataset），不做显著性检验。
- 不上传 LangSmith：那是 `tracing.push_eval_report` 的独立旁路。
- 不建/校验索引：索引过期只会在检索时抛错，被单条 `except` 吞成 `failures`。

对外符号：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_DB_ROOT` | 18 | 常量 | `data/stock_data/databases` |
| `DEFAULT_REPORT_DIR` | 21 | 常量 | `data/stock_data/evaluation/reports` |
| `CONFIGS` | 26 | 常量 dict | 6 个配置名 → 检索参数 |
| `EvalRunner` | 36 | 类 | 执行器 |
| `EvalRunner.__init__` | 37 | 方法 | 解析目录、`top_n`、配置缓存 |
| `EvalRunner._retriever` | 52 | 方法 | 按配置名构造/复用检索器 |
| `EvalRunner._retrieve` | 72 | 方法 | 单条检索（区分 bm25 / hybrid 参数） |
| `EvalRunner.run` | 88 | 方法 | 跑多配置，返回 report dict |
| `EvalRunner.write_report` | 139 | 静态方法 | 落盘 `.json` + `.md` |

## 2. 关键类与函数详解

### 2.1 `CONFIGS` — `:26–33`

| 配置名 | kind | 关键参数 | 实际检索器 |
|---|---|---|---|
| `bm25` | bm25 | `index="content"` | `BM25Retriever(index_variant="content")` |
| `bm25_doc2query` | bm25 | `index="augmented"` | `BM25Retriever(index_variant="augmented")`，读 `*_aug.pkl` |
| `hybrid` | hybrid | `doc2query=False, rerank=False` | 向量 + 原文 BM25 的 RRF 融合，无重排 |
| `hybrid_doc2query` | hybrid | `doc2query=True, rerank=False` | 向量 + 增强 BM25 融合，无重排 |
| `hybrid_rerank` | hybrid | `doc2query=False, rerank=True` | 向量 + 原文 BM25 融合 + LLM 重排 |
| `hybrid_doc2query_rerank` | hybrid | `doc2query=True, rerank=True` | 向量 + 增强 BM25 + LLM 重排 |

> `doc2query` 在 hybrid 里**只改 BM25 那一路的索引变体**（`src/finproof/retrieval/hybrid.py:370–373`），向量库不变；所以 `hybrid_doc2query` 与 `hybrid` 的差异只来自 BM25 候选，不是「重新 embedding 过」。

### 2.2 `__init__(vector_db_dir=None, documents_dir=None, bm25_db_dir=None, top_n=10)` — `:37`

三个目录缺省挂在 `DEFAULT_DB_ROOT` 下（`:44–47`），`top_n` 存实例属性（`:48`），`_cache` 是「配置名 → 检索器实例」的 dict（`:49`）。

`_cache` 不是可有可无的优化：`HybridRetriever.__init__` 会构造 `VectorRetriever`，后者在 `src/finproof/retrieval/hybrid.py:152` 的 `_load_dbs()` 里一次性加载**所有**公司的 FAISS 库。若每条样本都重建，40 条 × 3 配置会把库加载上百次。

### 2.3 `_retriever(config_name)` — `:52–70`

先查缓存（`:53–54`），未命中再构造：bm25 走 `BM25Retriever(self.bm25_db_dir, self.documents_dir, index_variant=cfg["index"])`（`:57–59`）；hybrid 走 `HybridRetriever(..., bm25_db_dir=..., use_bm25_db=True, llm_reranking=cfg["rerank"], use_doc2query=cfg["doc2query"])`（`:61–68`）。

`use_bm25_db=True` 是硬编码的——评测里的 hybrid 一定是「向量 + BM25」，没有纯向量配置；`llm_reranking=False` 时 `HybridRetriever.reranker` 为 `None`，不创建 LLM 客户端（`src/finproof/retrieval/hybrid.py:374`）。

### 2.4 `_retrieve(config_name, company, question)` — `:72–85`

```python
if cfg["kind"] == "bm25":
    return retriever.retrieve_by_company_name(company, question, top_n=self.top_n, return_parent_pages=False)  # :76–78
return retriever.retrieve_by_company_name(
    company, question, llm_reranking_sample_size=max(self.top_n, 28), top_n=self.top_n, return_parent_pages=False)  # :79–85
```

- **`max(top_n, 28)` 的理由**：hybrid 先取 `recall_n` 候选、RRF 融合后截断到 `llm_reranking_sample_size`，最后 `return candidates[:top_n]`（`src/finproof/retrieval/hybrid.py:437–467`）。池子小于 `top_n` 时返回条数会不足；`max` 既保证池子 ≥ 请求条数，又在小 `top_k` 时保留 28 这个调过的默认重排池。代价是 `--top-k 50` 时池子变 50，重排成本上升。
- **`return_parent_pages=False` 是刻意的**：置 `True` 时 BM25 分支会按 `(sha1, page)` 去重（`src/finproof/retrieval/hybrid.py:117–129`），一页只留一条，page 级 Hit@k 会被人为抬高、top-k 顺序也被改写。评测要的是「chunk 排名 → 页 key」的原样映射。

### 2.5 `run(items, config_names, ks=(1, 3, 5, 10), progress=True)` — `:88`

1. 初始化 `report`：`generated_at`、`dataset.n`、`sample_ids`、`top_n`、空 `configs`（`:95–100`）。
2. 每个配置先校验名字，未知抛 `KeyError` 并列出可选项（`:102–103`）——**校验在循环内**，前面已跑完的配置结果还在内存里，但异常会让整个 `run` 抛掉。
3. 每个配置：`samples=[]`、`failures=0`、`started`（`:104–106`）。
4. 逐条：每 20 条打印进度（`:108–109`）；`gold = (str(gold_sha1), int(gold_page))`（`:110`）；`try` 检索，异常则 `failures += 1` + 打印 + `docs=[]`（`:111–116`）；`page_key` 过滤 `None`（`:117`）；append `{id, question, gold, retrieved, rank}`（`:118–126`）。
5. `M.aggregate(samples, ks=ks)`，再塞 `failures` / `elapsed_sec`（`:127–129`），存入 `report["configs"][name]`（`:130`），打印 `Hit@1 / Hit@5 / MRR / 用时 / 失败`（`:131–134`）。
### 2.6 `write_report(report, out_dir=None) -> Dict[str, Path]` — `:139`

- 目录缺省 `DEFAULT_REPORT_DIR`，`mkdir(parents=True, exist_ok=True)`（`:140–141`）；时间戳 `%Y%m%d_%H%M%S`（`:142`），两文件同名不同后缀（`:143–144`），JSON 先写（`:145`）、Markdown 后写（`:195`）。
- Markdown 结构（`:147–194`）：① 标题 + 生成时间 / 样本数 / gold 粒度 / Top-N（`:147–152`）；② **指标汇总表**，列固定 `Hit@1|Hit@3|Hit@5|Hit@10|MRR|NDCG@10|失败|用时(s)`（`:156–158`），逐配置 `m.get(key, 0)` 兜底（`:161–166`）；③ **相对基线差值表**，基线 = `list(report["configs"])[0]`（`:169–172`），只保留 `hit_rate@1` / `hit_rate@5` / `mrr` / `ndcg@10` 四行（`:179`），`relative is None` 渲染成 `—`（`:181`），且只有 ≥2 配置才输出（`:170`）；④ **口径说明**三条（`:187–194`）。
- 返回 `{"json": ..., "markdown": ...}`（`:196`），CLI 用它 echo 路径（`src/finproof/cli.py:521–522`）。

## 3. 数据流（真实一轮）

40 条评测集、`--top-k 10`、三个配置（`data/stock_data/evaluation/reports/eval_20261130_195252.md`）：

| 配置 | Hit@1 | Hit@3 | Hit@5 | Hit@10 | MRR | NDCG@10 | 失败 | 用时(s) |
|---|---|---|---|---|---|---|---|---|
| `bm25` | 55.00% | 85.00% | 85.00% | 95.00% | 0.6952 | 0.7571 | 0 | 0.9 |
| `hybrid` | 17.50% | 37.50% | 47.50% | 57.50% | 0.3003 | 0.3663 | 0 | 7.1 |
| `hybrid_doc2query` | 20.00% | 52.50% | 60.00% | 77.50% | 0.3827 | 0.4768 | 0 | 7.0 |

控制台输出形如（格式见 `:131–134`）：

```
[bm25] Hit@1=55.00% Hit@5=85.00% MRR=0.6952 用时 0.9s 失败 0
```
单独跑的 `bm25_doc2query`（`eval_20261130_195301.md`）Hit@1 97.50% / Hit@10 100.00% / MRR 0.9875 / NDCG@10 0.9908——要结合 dataset.md §6.1 的同源偏差读，**不是泛化能力**。

报告落盘：`data/stock_data/evaluation/reports/eval_20261130_195252.json`（完整 report，含每条 `retrieved` / `rank`）与同名 `.md`（人读版）。

## 4. 依赖与配置

依赖三个检索侧符号：`BM25Retriever`（`:16`、`:57`）、`HybridRetriever`（`:16`、`:61`）与 `metrics as M`（`:15`）。

- **环境**：`bm25*` 完全离线；`hybrid*` 需要 `DASHSCOPE_API_KEY`（`VectorRetriever` 用 dashscope 做 query embedding，`src/finproof/retrieval/hybrid.py:167–169`，`_set_up_llm` 里 `load_dotenv()`）；`*_rerank` 额外需要重排模型可用，每条约 0.5–1.5 秒（模块 docstring `:3–5`）。
- **目录 / 可调项**：向量库 `vector_dbs/`、合并文档 `company_documents/`、BM25 `bm25_dbs/{company}{_aug}.pkl`、报告 `evaluation/reports/`；`top_n`（CLI `--top-k`）、`config_names`（`--config` 可重复）、`with_rerank`（追加两个重排配置）、`ks`（仅 Python 调用可改）。

## 5. 调用关系

| 调用方 | 位置 | 说明 |
|---|---|---|
| CLI `eval run` | `src/finproof/cli.py:502` | 延迟 import `EvalRunner, load_eval_set, push_eval_report` |
| CLI `eval run` | `src/finproof/cli.py:514` | 默认配置 `["bm25","hybrid","hybrid_doc2query"]` |
| CLI `eval run` | `src/finproof/cli.py:515–516` | `--with-rerank` 追加 `hybrid_rerank` / `hybrid_doc2query_rerank` |
| CLI `eval run` | `src/finproof/cli.py:518–520` | `EvalRunner(top_n=top_k)` → `run()` → `write_report()` |
| CLI `eval run` | `src/finproof/cli.py:523` | `--langsmith` 时 `push_eval_report(report)` |
| 包导出 | `src/finproof/evaluation/__init__.py:12` | 导出 `CONFIGS` / `EvalRunner` |

内部：`_retrieve` → `_retriever`（缓存）→ `src/finproof/retrieval/hybrid.py:80`（BM25）或 `:406`（Hybrid）；`run` → `src/finproof/evaluation/metrics.py:62`（`aggregate`，调用点在 `src/finproof/evaluation/runner.py:127`）；`write_report` → `src/finproof/evaluation/metrics.py:88`（`compare_metrics`，调用点在 `src/finproof/evaluation/runner.py:175`）。

## 6. 注意事项 / 坑

1. **基线 = 第一个配置，不是固定的 `bm25`**：`names=list(report["configs"])` 后取 `names[0]`（`:169–172`），而 dict 顺序来自 `config_names`。`--config hybrid --config bm25` 会让 hybrid 当基线，差值符号全反；CLI 默认顺序（`:381`）恰好把 bm25 放第一。
2. **固定表头 + `m.get(..., 0)` 会把「没算」伪装成 0.00%**：表头永远打印 `Hit@10` / `NDCG@10`（`:156–158`），取值用 `m.get('hit_rate@10', 0)`（`:163`）。仓库里 `eval_20261130_195143`（12 条、top-5）的 JSON 只有 `hit_rate@1/3/5`、`ndcg@1/3/5` 这些键，报告却显示 `Hit@5=100.00%` + `Hit@10=0.00%` + `NDCG@10=0.0000`——**那一轮的 `ks` 不含 10**，不是 miss。
3. **失败样本计入分母**：异常时 `docs=[]`，样本仍 append（`:113–126`），`aggregate` 按 `len(samples)` 平均。`failures` 只是附加上报；口径说「失败不计入命中」成立，「失败不计入指标」不成立。
4. **整配置失败会伪装成「检索差」**：BM25 索引与当前分块数量不一致时，检索器抛 `RuntimeError`（`src/finproof/retrieval/hybrid.py:103–108`），runner 逐条 try 住 → 全部样本失败、所有指标 0，进程正常结束。先看 `失败` 列：等于样本数就是索引/环境问题。
5. **`_cache` 让配置在进程内共享检索器**，同配置重复跑不重建；但**同一次进程内改了索引文件不会被感知**，要么重启进程，要么新建 `EvalRunner`（`_cache` 不随 `run()` 清空）。
6. **`return_parent_pages=False` 与 `max(top_n, 28)` 都别随手改**：前者影响 page 级指标定义（父页模式按页去重），后者影响返回条数与重排成本；`top_n` 超过 28 时池子跟着涨，耗时不是线性的。
7. **CLI 默认不跑全部 6 个配置**：默认 3 个（`:381`），`--with-rerank` 只补 2 个重排配置，`bm25_doc2query` 仍需显式 `--config`。
8. **时间戳到秒、`write_report` 是静态方法**：同一秒内跑两次 `write_report` 会覆盖同名文件（`:142–144`）；CLI 用实例调用（`runner.write_report(report)`，`cli.py:520`），docstring 示例用类调用（`__init__.py:7`），两者等价。

## 7. 最小使用示例

```bash
# 1) 先造评测集（见 dataset.md）
python main.py eval build --sample 40 --seed 42
# 2) 跑默认三配置，报告落 evaluation/reports/
python main.py eval run --top-k 10
# 3) 指定评测集与配置（--config 可重复）
python main.py eval run --eval-set data/stock_data/evaluation/eval_set_40.json \
  --config bm25 --config bm25_doc2query --config hybrid --top-k 10
# 4) 额外跑 LLM 重排（每条约 1 秒）
python main.py eval run --with-rerank --top-k 10
```

```python
from finproof.evaluation import EvalRunner, build_eval_set

items = build_eval_set(sample=40, seed=42)
runner = EvalRunner(top_n=10)
report = runner.run(items, ["bm25", "hybrid_doc2query"], ks=(1, 3, 5, 10))
paths = runner.write_report(report)
print(paths["markdown"])           # .../evaluation/reports/eval_<stamp>.md
print(report["configs"]["bm25"]["metrics"]["hit_rate@1"])
```

> 复现性提示：`generated_at` 是墙钟时间，JSON 不含索引/提交版本；要严格对比两轮，除了固定评测集与 `--top-k`，还要保证 `databases/` 没被重建（BM25 `_aug` 与向量库都参与）。
