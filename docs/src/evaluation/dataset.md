# dataset.py 分析报告

> 面向：要造评测集、换抽样口径，或要解释「为什么 bm25_doc2query 的 97.5% 不能对外当准确率」的开发者。
> 覆盖：`finproof/evaluation/dataset.py`（138 行）
> 最后更新：2026-11-30

## 0. 一句话定位

把 Doc2Query 阶段「看着某个 chunk 写出来的问题」回收成 `(question, gold_sha1, gold_page)` 标注，按报告分层配额抽样并全局去重，落成一份可复现的 JSON 评测集。

```
data/stock_data/databases/chunked_reports/*.json
  content.chunks[].generated_questions  ─┐
  content.chunks[].page                 ─┤  逐 chunk 取问题
  content.pages[]: page → sha1/file_name ─┘  用页码反查 sha1
        │  questions[:per_chunk] + 长度过滤 + _norm 去重
        ▼
  pools[报告名] = [样本, ...]
        │  quota = max(1, round(sample * len(items) / total))
        ▼
  chosen → shuffle → [:sample] → 编号 q0001… → eval_set_<N>.json
```

## 1. 模块职责

**是什么**

- **弱监督标注生成器**：gold 不是人工标，而是「生成该问题的 chunk 所在页」——问题与来源天然同源。
- **分层抽样器**：抽样单位是**报告**（`pools` 的 key 是 `path.stem`），按各报告候选数占比分配名额，避免一份 296 chunk 的年报把 40 条配额吃光。
- **评测集格式定义者**：`save_eval_set` 写 `n` / `gold_granularity` / `source` / `items` 四个顶层字段，下游 `load_eval_set` 与 runner 都依赖这个形状。

**不是什么**

- 不是人工金标，也不校验答案正确性：只检查问题长度与重复，不验证「问题能否被该页回答」。
- 不是检索器 / 指标库（不 import `runner` / `metrics`），也不是公司均衡采样器：`company` 参数在签名里（`:46`）但函数体从未引用（见 §6.6）。

对外符号：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_REPORTS_DIR` | 23 | 常量 | `data/stock_data/databases/chunked_reports` |
| `DEFAULT_EVAL_DIR` | 30 | 常量 | `data/stock_data/evaluation` |
| `_norm(text)` | 35 | 函数 | 去所有空白 + 转小写，用于去重 |
| `build_eval_set(...)` | 39 | 函数 | 抽样构建评测样本列表 |
| `save_eval_set(items, path)` | 123 | 函数 | 写 `eval_set_<N>.json` |
| `load_eval_set(path)` | 136 | 函数 | 读回 `items` |

## 2. 关键类与函数详解

### 2.1 路径常量 — `:23–32`

`Path(__file__).resolve().parents[3]`：`dataset.py` 在 `finproof/evaluation/` 下，`parents[0..3]` 依次是 `evaluation` / `finproof` / 仓库根 / 上级目录……更准确地说，`parents[3]` 即仓库根（`dataset.py → evaluation → finproof → 仓库根`），所以两个默认目录都锚在仓库根，**与当前工作目录无关**（`finproof` 是正式包，`pip install -e .` 后 `import finproof` 成立）。`DEFAULT_EVAL_DIR` 同时被 CLI 用来找「最新一份评测集」（`finproof/cli.py:509`）。

### 2.2 `build_eval_set(reports_dir=None, sample=150, seed=42, per_chunk=2, min_chars=8, max_chars=80, company=None)` — `:39`

**输入**：分块产物目录、目标条数、随机种子、每 chunk 取几条、问题长度上下界、公司（未使用）。**输出**：`List[Dict]`：

| 字段 | 来源 | 说明 |
|---|---|---|
| `question` | `chunk["generated_questions"][:per_chunk]` | `.strip()` 后过长度过滤 |
| `company` | `metainfo.company_name` | 报告级，不是 chunk 级 |
| `gold_sha1` | `chunk.sha1` → `page.sha1` → `""` | 原始 chunk 无 `sha1`，实际走 page（`:76`） |
| `gold_page` | `chunk["page"]` | `int`（`:91`） |
| `gold_file` | `chunk.file_name` → `page.file_name` → `path.stem` | 文件名（`:77`） |
| `report` | `path.stem` | 报告名，也是分层 key |
| `chunk_preview` | `chunk["text"][:160]` | 人工抽查用 |

**执行步骤**

1. `glob("*.json")` 并按文件名排序（`:50–52`），空目录抛 `FileNotFoundError`。
2. 逐份读 `metainfo` / `content.pages` / `content.chunks`（`:57–66`），建 `page_index: {int(page): page_dict}`（`:62–65`）。这是 gold 能落到 sha1 的关键：`chunked_reports` 的 chunk 只有 `page` / `lines` / `text` / `generated_questions`，**没有 `sha1` / `file_name`**；这两个字段在 `content.pages[]` 上（实测 9 份报告均如此）。
3. 每个有问题的 chunk：取 `questions[:per_chunk]`（`:78`）→ `strip` → 长度 `8 ≤ len ≤ 80`（`:80–81`）→ `_norm` 后查全局 `seen`（`:82–85`）。
4. 报告级 `pools[path.stem]`，只保留有样本的报告（`:97–98`）；`pools` 为空抛 `RuntimeError("所有分块都没有 generated_questions，请先运行 finproof doc2query")`（`:100–101`）。
5. 抽样（§2.3）→ 补 `id`（`q0001` …，`:118–119`）。

> 长度过滤按**字符数**（不是 token）：中文 8 字大约是一个短问句的下限；`max_chars=80` 挡掉「请根据以下材料总结……」这类超长模板题。

### 2.3 分层配额与去重 — `:103–116`

```python
total = sum(len(v) for v in pools.values())
if sample and sample < total:
    rng = random.Random(seed)
    chosen = []
    for name, items in sorted(pools.items()):
        quota = max(1, round(sample * len(items) / total))   # :109
        rng.shuffle(items)
        chosen.extend(items[:quota])
    rng.shuffle(chosen)
    chosen = chosen[:sample]                                  # :113
else:
    chosen = [item for items in pools.values() for item in items]
    random.Random(seed).shuffle(chosen)                       # :114–116
```

- 配额按候选数**比例**分配，每份报告至少 1 条（`max(1, ...)`）。各报告 quota 之和可能大于 `sample`（四舍五入 + 最小 1），最后 `[:sample]` 截断，所以**小报告会被相对高估**（1 条 / 5 条候选 = 20%，而它占总量的比例可能只有 2%）。
- `seed` 只控制 `shuffle` 与抽样顺序，**不控制**文件遍历顺序（`sorted` 固定），因此同 seed + 同数据可复现。
- 去重发生在抽样**之前**且是全局的：同一问题出现在两份报告时，只保留 `sorted` 后先遍历到的那份；`_norm` 去空白 + 小写，不做同义 / 近义合并。

### 2.4 `save_eval_set(items, path=None) -> Path` — `:123`

默认路径 `DEFAULT_EVAL_DIR / f"eval_set_{len(items)}.json"`（`:124`），父目录自动建（`:125`）。payload 为 `{"n", "gold_granularity": "page", "source": "doc2query/generated_questions", "items"}`（`:126–131`），`ensure_ascii=False` + `indent=2`（`:132`），中文可读、diff 友好。**同一条数重复构建会覆盖同名文件**（两次 `--sample 40` 都写 `eval_set_40.json`）。

### 2.5 `load_eval_set(path)` — `:136`

`return data.get("items", data if isinstance(data, list) else [])`（`:138`）。`data` 是 `dict` 时，默认值里的 `isinstance(data, list)` 永远为假；传一个**顶层就是 list** 的文件会在 `data.get` 处 `AttributeError`。只支持 `save_eval_set` 写出的对象格式。

## 3. 数据流（真实产物）

当前仓库 `data/stock_data/evaluation/eval_set_40.json`：

```
n = 40, gold_granularity = "page", source = "doc2query/generated_questions"
items[0] = {
  "question": "中芯国际2025年5月9日港股收盘价是多少港元？",
  "company": "中芯国际",
  "gold_sha1": "stock_10006",
  "gold_page": 1,
  "gold_file": "【兴证国际】季度盈利低于预期，看好国产芯片长期空间.md",
  "id": "q0001"
}
```

上游：`data/stock_data/databases/chunked_reports/` 9 份报告 / 377 个 chunk（每 chunk 最多 5 条 `generated_questions`，`per_chunk=2` 截断）。下游：`EvalRunner.run(items, ...)` 只读 `question` / `company` / `gold_sha1` / `gold_page` / `id`；`report` / `chunk_preview` 供人工排查。

## 4. 依赖与配置

只用标准库 `json` / `random` / `re` / `pathlib`，无第三方依赖、无 API key、无环境变量。可调参数全部经 `build_eval_set` 入参，CLI 只暴露三个（`finproof/cli.py:482–484`）：`--sample`（默认 150）、`--seed`（42）、`--per-chunk`（2）；`min_chars` / `max_chars` / `company` 只能从 Python 调用。

## 5. 调用关系

| 调用方 | 位置 | 说明 |
|---|---|---|
| CLI `eval build` | `finproof/cli.py:487` / `:489` / `:490` | import → `build_eval_set(...)` → `save_eval_set(items)` 并 echo 路径 |
| CLI `eval run` | `finproof/cli.py:509` | 用 `DEFAULT_EVAL_DIR` 找最新 `eval_set_*.json` |
| 包导出 | `finproof/evaluation/__init__.py:10` | 导出 `build_eval_set` / `save_eval_set` / `load_eval_set` |

**不被 Pipeline 调用**：评测集是离线实验产物，不参与主链路增量判定。

## 6. 注意事项 / 坑

1. **gold 的已知偏差（最重要）**：问题是 LLM **看着该 chunk** 生成的，词面与来源 chunk 天然重叠（实体名、日期、数字常被原样复用）。BM25 只要词面匹配就能命中，所以 `bm25_doc2query` 实测 Hit@1 **97.50%** / MRR **0.9875** 是「同源泄漏 + 增强索引」下的上限，**不能当成泛化能力**，也不能对外当准确率。正确读法是看**配置间相对差异**：`bm25` 55.00% → `bm25_doc2query` 97.50% 说明增强索引在这批题上极强，但不说明它能回答用户真实提问。
2. **增强索引是第二条捷径**：`bm25_doc2query` 把生成的问句本身也建进索引（`index_variant="augmented"`，`finproof/retrieval/hybrid.py:67`），等于把题干写进被检索文档。它测的是「用问题找问题」，与「用问题找答案」不是一回事。
3. **页级 gold 偏宽松**：同一页有多个 chunk 时，命中任意一块都算对；`chunk_preview` 只截 160 字符，人工复核时看不到完整上下文。
4. **长度过滤会系统性丢题**：`8 ≤ len ≤ 80` 直接丢掉「营收多少？」（5 字）这类极短问句和长模板问句，评测集不代表真实提问分布。
5. **配额截断让小报告被高估**：`max(1, round(...))` + 末尾 `[:sample]`，5 条候选的小报告也能拿 1 条（20%），而它可能只占语料 2%。要严格比例应改成最大余数法并去掉 `max(1, ...)`。
6. **`company` 参数是死参数**：`:46` 声明、函数体未引用。想要单公司评测只能在 `build_eval_set` 之后手动过滤 `items`，或自己包一层。
7. **去重口径是字符级**：`_norm` 只去空白 + 小写；「中芯国际营收是多少」与「中芯国际的营业收入是多少」算两条，跨报告的同义重复不会被合并。
8. **同名覆盖 + 不支持裸 list**：`save_eval_set` 默认文件名只带条数，两次不同 seed / per_chunk 的 40 条会互相覆盖，要留档请显式传 `path`；`load_eval_set` 见 §2.5。

## 7. 最小使用示例

```bash
# 从现有 chunk 产物抽 40 条（seed 固定，可复现）
finproof eval build --sample 40 --seed 42 --per-chunk 2
# 评测集：40 条 → data/stock_data/evaluation/eval_set_40.json
```

```python
from finproof.evaluation import build_eval_set, save_eval_set, load_eval_set

items = build_eval_set(sample=40, seed=42, per_chunk=2)
print(len(items), items[0]["gold_sha1"], items[0]["gold_page"])

path = save_eval_set(items, "data/stock_data/evaluation/eval_set_40.json")
same = load_eval_set(path)
assert [i["id"] for i in same] == [i["id"] for i in items]
```

> 换 seed 会换一批题但 gold 分布不变；换 `per_chunk=1` 会把同 chunk 的重复度再降一半，代价是可用题量变少（377 chunk × 1 ≈ 377 条上限）。
