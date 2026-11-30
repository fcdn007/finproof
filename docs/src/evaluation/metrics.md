# metrics.py 分析报告

> 面向：要给检索链路加指标、或要解释「Hit@5 85% / MRR 0.6952 到底怎么算的」的开发者。
> 覆盖：`src/finproof/evaluation/metrics.py`（105 行）
> 最后更新：2026-11-30

## 0. 一句话定位

把「每条检索结果是一串 chunk」归一成「gold 页排在第几名」，再把逐条名次聚合成 Hit@k / MRR@k / NDCG@k 的纯函数指标库——**只做算术，不做检索**。

```
评测样本 {gold: (sha1, page), retrieved: [doc, ...]}
        │
        │  page_key(doc)  →  (sha1|file_name, page)；无 page 返回 None
        ▼
   retrieved_keys = [(sha1, page), ...]   （保持检索顺序）
        │
        │  rank_of(gold, keys) → 1-based 名次 / None
        ▼
  ┌─────────────┬────────────┬─────────────┬──────────────┐
  │ hit_at_k 33 │ mrr_at_k 38│ ndcg_at_k 44│ recall_at_k 52│
  └─────────────┴────────────┴─────────────┴──────────────┘
        │  aggregate(ks=(1,3,5,10)) → {n, hit_rate@k, mrr@k, ndcg@k, mrr}
        ▼  compare_metrics → 差值行
```

## 1. 模块职责

**是什么**

- 一个**页面级归一化层**：`page_key` 把两种来源的 dict（评测样本用 `gold_sha1` / `gold_page`，检索结果用 `sha1` / `page`）压成同一个 `(str, int)`，让指标与数据来源解耦。
- 一个**逐条指标 + 聚合器**：`hit_at_k` / `mrr_at_k` / `ndcg_at_k` / `recall_at_k` 都是「单条样本」函数，`aggregate` 只负责求均值与四舍五入。
- 一个**对照表生成器**：`compare_metrics` 按指标名对齐两套结果，给出绝对差与相对差，供 runner 渲染成 Markdown。

**不是什么**

- 不跑检索、不读文件、不读环境变量：全模块只依赖 `math` / `typing`，没有任何 IO。
- 不做统计显著性：没有置信区间、没有配对检验、没有 bootstrap；`n` 只作为样本数记录。
- 不处理多 gold：`recall_at_k` 现在直接等于 `hit_at_k`（`:52–54`），单条样本只有一个 gold。
- 不算多级相关性：NDCG 是二值相关性（见 §2.4），不是排序学习里的 graded NDCG。

对外符号：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `Key` | 13 | 类型别名 | `Tuple[str, int]` = `(sha1, page)` |
| `page_key(doc)` | 16 | 函数 | 从检索结果 / 样本里取页面 key，无 `page` 返回 `None` |
| `rank_of(gold, retrieved)` | 25 | 函数 | gold 在序列中的 1-based 名次，未召回 `None` |
| `hit_at_k(gold, retrieved, k)` | 33 | 函数 | top-k 命中记 1，否则 0 |
| `mrr_at_k(gold, retrieved, k)` | 38 | 函数 | 单条 reciprocal rank，未命中 0 |
| `ndcg_at_k(gold, retrieved, k)` | 44 | 函数 | 二值 NDCG@k，IDCG=1 |
| `recall_at_k(gold, retrieved, k)` | 52 | 函数 | 当前等价于 `hit_at_k`，留作多 gold 扩展 |
| `average(values)` | 57 | 函数 | 空序列返回 0.0 的均值 |
| `aggregate(samples, ks)` | 62 | 函数 | 逐 k 聚合三类指标 + 全量 MRR |
| `compare_metrics(baseline, candidate)` | 88 | 函数 | 生成 `delta` / `relative` 行 |

## 2. 关键类与函数详解

### 2.1 `page_key(doc: Dict) -> Optional[Key]` — `src/finproof/evaluation/metrics.py:16`

```python
page = doc.get("page")
if page is None:
    return None
sha1 = doc.get("sha1") or doc.get("gold_sha1") or doc.get("file_name") or doc.get("gold_file") or ""
return (str(sha1), int(page))
```

- 取键顺序：`sha1` → `gold_sha1` → `file_name` → `gold_file` → `""`（`:21`）。评测样本（dataset.py:90–92）走 `gold_sha1`，检索结果（`src/finproof/retrieval/hybrid.py:137`）走 `sha1`，两边落到同一 `(sha1, page)`。
- `page is None` 直接返回 `None`，调用方（runner.py:117）用 `if k is not None` 过滤——没有页码的结果不会伪造成 `("", 0)` 参与排名。
- `int(page)` 是硬转换：`page` 为 `"3"` 这类字符串也能对齐；为 `""` / 非数字会抛 `ValueError`，而不是静默跳过。

### 2.2 `rank_of(gold, retrieved) -> Optional[int]` — `:25`

线性扫描 `retrieved`，返回第一个相等 key 的 1-based 下标（`enumerate(..., start=1)`，`:27`），没有则 `None`。复杂度 O(k)，k 就是 top-N，量级可忽略。**同页多 chunk 时取最靠前的那个**——页级指标不关心是第几个 chunk。

### 2.3 `hit_at_k` / `mrr_at_k` — `:33` / `:38`

两者都先 `retrieved[:k]` 截断再 `rank_of`，区别只在打分：

| 函数 | 命中时 | 未命中 | 例：gold 在 rank 3 |
|---|---|---|---|
| `hit_at_k` | `1.0` | `0.0` | `1.0`（k≥3） |
| `mrr_at_k` | `1.0 / rank` | `0.0` | `0.3333`（k≥3） |

`1.0 / rank if rank else 0.0`（`:41`）用 `rank` 的 truthiness 兜住 `None`；`rank=0` 不可能出现（从 1 开始）。

### 2.4 `ndcg_at_k(gold, retrieved, k) -> float` — `:44`

只有 gold 一条相关文档、相关性二值，所以理想排序的 DCG = 1（gold 排第 1 时 `1/log2(2)=1`），于是：

```
NDCG@k = 1 / log2(rank + 1)      # rank ≤ k
       = 0                        # 未命中
```

折扣值：rank 1→1.0000，2→0.6309，3→0.5000，5→0.3869，10→0.2890。**它本质是「带对数折扣的 MRR」**，比 MRR 更惩罚后排命中；由于 IDCG 恒为 1，实现里不需要构造理想序列（`:45–49`）。

### 2.5 `recall_at_k` — `:52`

`return hit_at_k(gold, retrieved, k)`。单 gold 下召回率与命中率定义重合，保留函数名是为了将来 `samples` 支持多 gold 时只改这一处。**读报告时不要把 Recall@10 当成独立指标**。

### 2.6 `aggregate(samples, ks=(1, 3, 5, 10)) -> Dict[str, float]` — `:62`

输入每项 `{"gold": (sha1, page), "retrieved": [(sha1, page), ...]}`（docstring `:66–68`）。

- 先写 `out["n"] = len(samples)`（`:70`）；再对每个 k 算 `hit_rate@k` / `mrr@k` / `ndcg@k`，各自 `round(..., 4)`（`:71–80`）。
- 额外算一个**不截断**的 `mrr`：`mrr_at_k(..., len(s["retrieved"]) or 1)`（`:82–84`），即用每条样本自己的结果长度做 k，等价于看全序列的 reciprocal rank。`or 1` 兜住空列表（空列表时 k=1，结果仍是 0）。
- 没有 `retrieved` 长度校验：短于 k 时 `retrieved[:k]` 不会报错，`hit@10` 会等于 `hit@实际长度`。这是有意为之（截断语义），但报告里要说明。

### 2.7 `compare_metrics(baseline, candidate) -> List[Dict]` — `:88`

对 `sorted(set(baseline) | set(candidate))` 取并集（`:91`），跳过 `n`（`:92–93`），缺失键按 `0.0` 处理（`:94–95`），输出：

| 字段 | 算法 | 备注 |
|---|---|---|
| `metric` | 指标名 | 排序后输出，表格稳定 |
| `baseline` / `candidate` | 原值 | 不再 round |
| `delta` | `round(b - a, 4)` | 绝对差 |
| `relative` | `round((b - a) / a, 4) if a else None` | 基线为 0 时 `None`，runner 渲染成 `—` |

## 3. 数据流

40 条评估集、`top_n=10`、4 个配置的实测结果（`data/stock_data/evaluation/reports/eval_20261130_195252.md`、`eval_20261130_195301.md`）：

| 配置 | Hit@1 | Hit@5 | MRR | NDCG@10 |
|---|---|---|---|---|
| `bm25` | 55.00% | 85.00% | 0.6952 | 0.7571 |
| `hybrid` | 17.50% | 47.50% | 0.3003 | 0.3663 |
| `hybrid_doc2query` | 20.00% | 60.00% | 0.3827 | 0.4768 |
| `bm25_doc2query` | 97.50% | 100.00% | 0.9875 | 0.9908 |

```
gold = ("stock_10006", 1)
retrieved = [("stock_10002", 3), ("stock_10006", 1), ...]
  → page_key 后 rank_of = 2
  → hit@1 = 0.0, hit@3 = 1.0
  → mrr@3 = 0.5, ndcg@10 = 1/log2(3) = 0.6309
聚合 40 条：hit_rate@1 = 22/40 = 55.00%，hit_rate@5 = 34/40 = 85.00%
```

## 4. 依赖与配置

只依赖标准库 `math.log2`（NDCG 折扣）与 `typing`（`Key` / 签名）；无第三方依赖、无环境变量、无路径常量、无配置项。唯一「配置」是 `aggregate(ks=...)` 的默认 `(1, 3, 5, 10)`（`:64`）——runner 透传，CLI 不暴露。

## 5. 调用关系

| 调用方 | 位置 | 说明 |
|---|---|---|
| runner | `src/finproof/evaluation/runner.py:15` | `from evaluation import metrics as M` |
| runner | `src/finproof/evaluation/runner.py:117` | `M.page_key(d)` 把每条检索结果转 key，过滤 `None` |
| runner | `src/finproof/evaluation/runner.py:124` | `M.rank_of(gold, retrieved)` 记逐条名次 |
| runner | `src/finproof/evaluation/runner.py:127` | `M.aggregate(samples, ks=ks)` |
| runner | `src/finproof/evaluation/runner.py:175` | `M.compare_metrics(...)` 生成差值表 |
| 包导出 | `src/finproof/evaluation/__init__.py:11` | 导出 `aggregate` / `compare_metrics` / `ndcg_at_k` / `mrr_at_k` |

## 6. 注意事项 / 坑

1. **页码级对齐是本项目刻意选的宽松口径**。`chunk_size=30` 时一页会被切成多个块（v30_5 实测 377 块 / 240 页），如果 gold 做到 chunk 级，任何切分参数变化都会让 gold 失效；做到页级后**同页任意 chunk 命中都算对**，指标才能跨切分版本比较。代价是检索到同页「不相关的那一段」也算命中，Hit 会略偏高。
2. **`page_key` 的 `or` 链会静默换键**。若某条检索结果没有 `sha1`（老数据 / 未合并文档）但有 `file_name`，它用 `file_name` 作键；而 gold 用 `sha1`。两边都不报错，只是永远不相等 → Hit 记 0。排查「指标异常低」时先打印两侧 key（`src/finproof/retrieval/hybrid.py:137` 的 `chunk.get("sha1", "")` 是常见空值来源）。
3. **NDCG 是二值、IDCG=1**：没有「相关度分级」，也没有「多个相关文档」；不要拿它和 sklearn / 排序学习里的 `ndcg_score` 直接比数值。
4. **Recall@k 目前 == Hit@k**：单 gold 下这是定义退化，不是实现偷懒；多 gold 需要同时改 `samples` 结构和 `aggregate`。
5. **失败样本仍进分母**：runner 把检索异常记成 `retrieved=[]` 并照常 append（`src/finproof/evaluation/runner.py:113–126`），`aggregate` 的分母是 `len(samples)`。所以「失败不计入命中」只对分子成立；失败多时 MRR / Hit 会被拉低，需同时看 `failures`。
6. **`aggregate` 的 k 可以大于结果长度**：`top_n=5` 时 `hit@10` 仍会被算出来，值等于 `hit@5`。报告若显示 `Hit@10=0.00%` 而同轮 `Hit@5=100%`，那不是 miss，而是该轮 `ks` 里根本没有 10（runner 用 `m.get(..., 0)` 兜底，见 runner.md §6）。另外浮点只在小数点后 4 位对齐：`aggregate` 先 round 再进报告，`compare_metrics` 的 `relative` 用未 round 的原值算，手工复算会有 ±0.01% 尾差。

## 7. 最小使用示例

```python
from finproof.evaluation import aggregate, compare_metrics

samples = [
    {"gold": ("stock_10006", 1), "retrieved": [("stock_10006", 1), ("stock_10002", 3)]},
    {"gold": ("stock_10002", 5), "retrieved": [("stock_10002", 2), ("stock_10002", 5)]},
]
print(aggregate(samples, ks=(1, 3, 5)))
# {'n': 2, 'hit_rate@1': 0.5, 'mrr@1': 0.5, 'ndcg@1': 0.5,
#  'hit_rate@3': 1.0, 'mrr@3': 0.75, 'ndcg@3': 0.8155, ...}
```

> 手算校验：第 2 条 gold 在 rank 2，`ndcg@3 = 1/log2(3) = 0.6309`；两条平均 `(1 + 0.6309)/2 = 0.8155`。两套结果对比用 `compare_metrics(a, b)`，逐行返回 `metric / baseline / candidate / delta / relative`。
