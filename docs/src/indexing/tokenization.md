# tokenization.py 分析报告

> 面向：需要理解 BM25 检索为什么能命中中文、或要调整分词粒度（二元组 / 单字 / 大小写）的开发者。
> 覆盖：`src/finproof/indexing/tokenization.py`（共 36 行），即 RAG 流水线中**唯一的 BM25 分词实现**。
> 最后更新：2026-11-30

## 0. 一句话定位

一个**零第三方依赖**的中文友好分词函数：把连续 CJK 段切成重叠二元组、把非 CJK 段按空白切分，
供索引期（`src/finproof/indexing/ingestion.py`）与查询期（`src/finproof/retrieval/hybrid.py`）**共用同一套 token 规则**，从而让 `rank_bm25.BM25Okapi` 在无空格的中文上可用。

```
建库期（索引）                                    问答期（查询）
company_documents/*.json                         用户 query
   │ chunk["text"]                                   │
   ▼                                                 ▼
src/finproof/indexing/ingestion.py:113 text_chunks              src/finproof/retrieval/hybrid.py:86
   └─ BM25Ingestor.create_bm25_index (95)         └─ tokenized_query = tokenize_for_bm25(query)
        └─ src/finproof/indexing/ingestion.py:97                         ▼
             [tokenize_for_bm25(chunk) for ...]   bm25_index.get_scores(tokenized_query)
             ▼                                          （src/finproof/retrieval/hybrid.py:101）
        BM25Okapi(tokenized_chunks)               → scores[] → 排序取 top_n
        （src/finproof/indexing/ingestion.py:98）
             ▼
        pickle.dump → databases/bm25_dbs/{company}.pkl
        （src/finproof/indexing/ingestion.py:121 / src/finproof/pipeline.py:41）
```

> 提示：索引侧与查询侧**必须**调用同一个 `tokenize_for_bm25`，否则 token 空间不重叠，BM25 分数恒为 0。
> 本文件的模块 docstring（`src/finproof/indexing/tokenization.py:3`）就把这条约束写在了显眼处。

## 1. 模块职责

- **是什么**：`text -> List[str]` 的纯函数式分词器；只做「CJK 二元组 + 非 CJK 空白切分」这一件事，
  不接触文件、网络、全局状态，因此天然可重入、可在任意进程/线程中调用。
- **不是什么**：不做英文词干还原（stemming）、不做大小写归一、不做停用词过滤、不引入 jieba/HanLP 等
  第三方分词库（这正是不装新依赖的取舍）；不负责建索引（`src/finproof/indexing/ingestion.py:95–98`）、不负责打分与排序
  （`src/finproof/retrieval/hybrid.py:101` 的 `BM25Okapi.get_scores` 调用）；也不参与向量检索/embedding 那条链路。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_CJK_RUN` | 9 | 模块级常量（已编译正则） | 匹配一段连续 CJK 表意文字（含扩展 A 区） |
| `tokenize_for_bm25` | 12–36 | 模块级函数 | 把任意文本切成 BM25 用的 token 列表 |

整个模块只有这 2 个符号，`re`（第 5 行）与 `typing.List`（第 6 行）是仅有的两个导入。

## 2. 关键函数详解

### 2.1 `tokenize_for_bm25(text: str) -> List[str]`（第 12–36 行）

- **作用**：把文本切成 token 列表。核心动机写在模块 docstring（`src/finproof/indexing/tokenization.py:1–4`，约束在 3 行）：
  中文没有空格，若直接 `str.split()`，整段连续中文会变成**一个** token，查询与文档几乎无法命中。
- **输入**：任意字符串（`src/finproof/indexing/ingestion.py:97` 传 chunk 全文，`src/finproof/retrieval/hybrid.py:86` 传用户 query）。
- **输出**：`List[str]`，顺序即出现顺序，**不去重、不排序、不做任何归一化**。
- **关键实现要点**（逐行）：

| 行号 | 代码 | 说明 |
|---|---|---|
| 24 | `tokens: List[str] = []` | 结果累积列表 |
| 25 | `pos = 0` | 扫描游标：指向「上一个 CJK 段结束」的位置 |
| 26 | `for m in _CJK_RUN.finditer(text)` | 逐个切出连续 CJK 段 |
| 28 | `tokens.extend(text[pos:m.start()].split())` | CJK 段之前的非中文部分，按空白切分 |
| 29 | `run = m.group()` | 当前这段连续中文 |
| 30–31 | `if len(run) == 1: tokens.append(run)` | 单字段**保留该字本身**，否则二元组会为空 |
| 33 | `tokens.extend(run[i:i + 2] for i in range(len(run) - 1))` | 重叠二元组（bigram，步长 1） |
| 34 | `pos = m.end()` | 游标推进 |
| 35 | `tokens.extend(text[pos:].split())` | 处理最后一个 CJK 段之后的尾部（也覆盖**全文无 CJK**的情况） |

- **分词实例**：

| 输入 | 输出 token |
|---|---|
| `产能利用率` | `['产能', '能利', '利用', '用率']`（5 字 → 4 个 bigram） |
| `良率` | `['良率']` |
| `率` | `['率']`（单字段走 30–31 行） |
| `中芯国际 2024 年年报` | `['中芯', '芯国', '国际', '2024', '年年', '年报']` |
| `SMIC net profit` | `['SMIC', 'net', 'profit']` |

- **复杂度**：`finditer` 只扫一遍原文，bigram 生成是 `len(run) - 1` 次切片；
  chunk 文本会产出约 `len(text)` 量级的 token（中文每字约 1 个 bigram），无去重故 tf 计数偏高但两侧一致。
- **不抛异常**：空串 / `None` 之外的任何字符串都安全；空串走 35 行返回 `[]`。

## 3. 数据流

1. **建库期**：`src/finproof/pipeline.py:199 create_bm25_db` → `src/finproof/indexing/ingestion.py:100` 的 `BM25Ingestor.process_reports`（100–124）
   → `src/finproof/indexing/ingestion.py:113` 取出每家公司的全部 chunk 文本 → `src/finproof/indexing/ingestion.py:97` 逐个 `tokenize_for_bm25`
   → `src/finproof/indexing/ingestion.py:98` `BM25Okapi(tokenized_chunks)` → `src/finproof/indexing/ingestion.py:121` pickle 到 `databases/bm25_dbs/{company}.pkl`。
2. **问答期**：`src/finproof/retrieval/hybrid.py:86` `tokenized_query = tokenize_for_bm25(query)`
   → `src/finproof/retrieval/hybrid.py:96` 反序列化 `.pkl` → `src/finproof/retrieval/hybrid.py:101` `bm25_index.get_scores(tokenized_query)`。
3. **两侧对齐的前提**：`src/finproof/indexing/ingestion.py:97` 对 `text_chunks` 中**每一个** chunk 都无条件 tokenize
   （不跳过、不重排），所以 BM25 分数数组下标与 `chunks` 列表下标一一对应——
   `src/finproof/retrieval/hybrid.py:110–113` 的 `chunks[index]` 正是依赖这一点（该处无显式校验，属下游隐患）。

## 4. 依赖与配置

| 依赖 | 位置 | 说明 |
|---|---|---|
| `re` | `src/finproof/indexing/tokenization.py:5` | 标准库，编译出 `_CJK_RUN`（第 9 行） |
| `typing.List` | `src/finproof/indexing/tokenization.py:6` | 仅用于类型标注 |
| `rank_bm25` | `requirements.txt:8`（`rank-bm25==0.2.2`） | **本模块不导入**，由调用方 `src/finproof/indexing/ingestion.py:11` / `src/finproof/retrieval/hybrid.py:4` 使用 |

- **无环境变量、无文件路径、无 API Key、无模型**：本模块是整条流水线里依赖最轻的一个。
- CJK 区间：`\u3400-\u4dbf`（扩展 A）+ `\u4e00-\u9fff`（基本区），见 `src/finproof/indexing/tokenization.py:8` 注释与第 9 行正则。

## 5. 调用关系

| 方向 | 位置 | 调用形式 |
|---|---|---|
| 导入 | `src/finproof/indexing/ingestion.py:12` | `from indexing.tokenization import tokenize_for_bm25` |
| 导入 | `src/finproof/retrieval/hybrid.py:5` | `from indexing.tokenization import tokenize_for_bm25` |
| 索引侧调用 | `src/finproof/indexing/ingestion.py:97` | `tokenized_chunks = [tokenize_for_bm25(chunk) for chunk in chunks]` |
| 索引侧使用 | `src/finproof/indexing/ingestion.py:98` | `BM25Okapi(tokenized_chunks)` |
| 查询侧调用 | `src/finproof/retrieval/hybrid.py:86` | `tokenized_query = tokenize_for_bm25(query)` |
| 查询侧使用 | `src/finproof/retrieval/hybrid.py:101` | `scores = bm25_index.get_scores(tokenized_query)` |

检索链路只有这两处调用点；另有 `src/finproof/memory/long_term.py:27`（调用 349、377）与 `src/finproof/knowledge/distillation.py:28`（调用 240、251）复用同一函数。本模块不反向依赖任何项目内模块（叶子节点）。

## 6. 注意事项 / 坑

1. **大小写不做归一**（`src/finproof/indexing/tokenization.py:35` 的 `.split()` 保留原样）：
   `deepseek` 与文档中的 `DeepSeek` 是两个不同 token，查询大小写与原文不一致即无法命中。
   索引期与查询期一致调用同一函数并不解决这个问题——它对两侧做的是同样的「不归一」。
2. **标点会成为独立 token**：`产能，利用` 中间的 `，` 落在两个 CJK 段之间，被 28 行 `split()` 成 `['，']`；
   中文全角标点不会被丢弃，会进入 BM25 词表（好在两侧一致，影响有限）。
3. **英文按空白切分，不做词形处理**：`utilization` / `utilizations` 视为不同词；
   `abc,def`（无空格）会成为一个 token。
4. **无去重**：同一 bigram 在长文本中重复出现，BM25 的 tf 会被放大——因两侧规则一致故不致错配，
   但会让 `k1`/`b` 的默认饱和曲线（`BM25Okapi` 默认 `k1=1.5, b=0.75`）作用点偏离常见英文语料经验。
5. **单字 CJK 段无 bigram**（30–31 行）：单字查询（如 `率`）只有 1 个 token，召回面窄；
   而 `良率` 查询是 bigram，二者不可互相命中，短查询存在天然召回缺口。
6. **token 数量约为原文字符数**（中文），内存与 `get_scores` 耗时随 chunk 长度线性增长；
   BM25 索引以 `pickle` 保存整个 `BM25Okapi` 对象（`src/finproof/indexing/ingestion.py:89`），
   故 `.pkl` 体积与本模块产出的 token 总量直接相关。
7. **下游强依赖「下标对齐」**（见 §3 第 3 条）：本模块本身无此问题，但
   `src/finproof/retrieval/hybrid.py:110–113` 用 BM25 分数数组下标去索引 `chunks` 列表，一旦调用方将来在 97 行跳过空 chunk，
   这里不会有任何报错提示，只会静默错位。
8. **改分词规则必须重建 BM25 库**：`.pkl` 里存的是用旧规则切好的 token 序列，
   只改 `src/finproof/indexing/tokenization.py` 而不跑 `python main.py process-reports --config ... --force`（或删除 `databases/bm25_dbs/`）
   会造成索引侧旧规则、查询侧新规则，检索结果直接失真。

## 7. 最小使用示例

```python
from finproof.indexing.tokenization import tokenize_for_bm25

tokenize_for_bm25("产能利用率")
# ['产能', '能利', '利用', '用率']

tokenize_for_bm25("中芯国际 2024 年年报")
# ['中芯', '芯国', '国际', '2024', '年年', '年报']

tokenize_for_bm25("SMIC net profit")
# ['SMIC', 'net', 'profit']

tokenize_for_bm25("")
# []
```

端到端（建库 + 查询，规则自动一致）：

```python
from rank_bm25 import BM25Okapi
from finproof.indexing.tokenization import tokenize_for_bm25

docs = ["公司产能利用率显著提升", "公司毛利率同比下降"]
bm25 = BM25Okapi([tokenize_for_bm25(d) for d in docs])

scores = bm25.get_scores(tokenize_for_bm25("产能利用率"))
# docs[0] 得分明显高于 docs[1]
```
