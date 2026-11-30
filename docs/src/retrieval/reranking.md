# reranking.py 分析报告

> 面向：需要理解「检索候选 → 相关性重排 → 交给生成」这一段、并要排查 LLM 打分质量、JSON 解析与批量切分行为的开发者。
> 覆盖：`src/finproof/retrieval/reranking.py`（共 **385 行**），即检索链路末尾的**重排层**：`JinaReranker`（未接线）+ `LLMReranker`（实际在用）。
> 最后更新：2026-11-30

## 0. 一句话定位

把 `HybridRetriever` 召回的候选块交给 LLM（默认 DashScope，模型由 `DASHSCOPE_RERANK_MODEL` 决定，缺省 `qwen-plus`）打 0–1 相关性分，
再与全部候选**经 min-max 归一化后的 `distance`** 做加权平均（`llm_weight=0.7`）后降序返回。
dashscope 没有 OpenAI 的 `response_format`，因此走「把 Pydantic schema 源码写进 system prompt → 从纯文本里抠 JSON → 解析失败用正则兜底 → 仍拿不到分数就返回 `None`」这条链路；
`rerank_documents` 会把 `None` 换成该块的归一化距离（即退回向量分），并在结果里标记 `rerank_fallback=True`。

```
src/finproof/retrieval/hybrid.py:440/452/460  candidates  # [{text, distance, page, ...}]
src/finproof/retrieval/hybrid.py:466–467      if not llm_reranking: return candidates[:top_n]（不走本模块）
                              │
                              ▼
LLMReranker.rerank_documents (281–385)
   ├─ 293–295  documents 为空直接 return []
   ├─ 304–310  对全部候选的 distance 做 min-max 归一化
   ├─ documents_batch_size == 1 ─► get_rank_for_single_block   (184–222)
   └─ 其他值 ─► 切批 (298) ─────► get_rank_for_multiple_blocks (224–279)
                                   └─ dashscope 分支：_dashscope_chat (149–182)
                                        └─ extract_json_object (55–93) ─► clamp_score (96–102)
                                           └─ 失败时 fallback_score (105–115)，仍无分数则 None
                              ▼
   relevance_score 为 None ─► 退回 normalized_distance，并打 rerank_fallback=True  (320–324 / 361–365)
   combined_score = 0.7*relevance_score + 0.3*normalized_distance   (326–330 / 366–370)，∈ [0,1]
                              ▼
   all_results.sort(desc) (384) ─► src/finproof/retrieval/hybrid.py:480 取 top_n

JinaReranker (14–39) ─► POST https://api.jina.ai/v1/rerank ─► 【全仓无调用方，死代码】
```

## 1. 模块职责

- **是什么**：两个「候选重排器」+ 一组支撑 dashscope 纯文本打分的模块级工具。
  1. `JinaReranker`（14–39）：调用 Jina 托管重排 API（`jina-reranker-v2-base-multilingual`）的薄封装，**未被任何代码使用**；
  2. `LLMReranker`（119–385）：把重排建模成 LLM 结构化打分任务，从 `src/finproof/llm/prompts.py` 取 system prompt 与 Pydantic Schema，
     支持「单块逐个打」与「一批一起打」两种模式，并用加权平均把 LLM 分与归一化后的向量分融合成 `combined_score`；
     `relevance_score` 在运行时是 `Optional` 语义：LLM 没给出可用分数时为 `None`，融合阶段退回该块的向量分；
  3. 模块级常量与函数（41–115）：模型名解析、schema 文本生成、JSON 提取、分数收敛与正则兜底——它们只服务于 dashscope 分支。
- **不是什么**：不做检索/召回（`src/finproof/retrieval/hybrid.py`）、不做 RRF 融合（`src/finproof/retrieval/hybrid.py:377`）、不做 embedding
  （`src/finproof/indexing/ingestion.py`）、不定义提示词文本（`src/finproof/llm/prompts.py`）、不做答案生成（`src/finproof/llm/api.py`）；
  也**不做截断**——本模块始终返回全部文档，`top_n` 由调用方切片（`src/finproof/retrieval/hybrid.py:480`）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_DEFAULT_RERANK_MODEL` | 43 | 常量 | 默认重排模型 `"qwen-plus"` |
| `_rerank_model()` | 46–47 | 函数 | 运行时读 `DASHSCOPE_RERANK_MODEL`，空值回退默认常量 |
| `_schema_source(schema)` | 50–52 | 函数 | `inspect.getsource` + 去 4 空格缩进，把 schema 源码变成提示词文本 |
| `extract_json_object(text)` | 55–93 | 函数 | 剥 json 代码围栏 + 花括号配对，只解析第一个完整 JSON 对象 |
| `clamp_score(value)` | 96–102 | 函数 | 任意输入收敛到 `[0,1]`，非法值按 0.0 |
| `fallback_score(text)` | 105–115 | 函数 | 正则兜底：先找 `relevance_score[:=]x`，再找最后一个 0~1 小数 |
| `JinaReranker` | 14–39 | 类 | Jina rerank API 封装（死代码，无调用方） |
| `LLMReranker` | 119–385 | 类 | LLM 重排器：打分 + 归一化融合 + 降序排序 |

模块顶层只有两个注释分节（`src/finproof/retrieval/reranking.py:13`、`118`）；模块级常量/函数集中在 41–115；无 `if __name__ == "__main__"`。

## 2. 关键类与函数详解

### 2.1 `JinaReranker`（第 14–39 行）

构造 `JinaReranker()`（15–18）：无参数；构造即设置 `self.url`（17）并调用 `self.get_headers()`（18）。

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `get_headers` | 20–26 | `load_dotenv()` 后读 `JINA_API_KEY` 组装请求头 | — | `{'Content-Type', 'Authorization'}` |
| `rerank` | 28–39 | POST 到 Jina rerank 接口 | `query, documents, top_n=10` | Jina 返回的**原始 JSON dict** |

- `src/finproof/retrieval/reranking.py:17` 端点硬编码 `'https://api.jina.ai/v1/rerank'`；`src/finproof/retrieval/reranking.py:31` 模型硬编码 `"jina-reranker-v2-base-multilingual"`。
- `src/finproof/retrieval/reranking.py:37` `requests.post(url=..., headers=self.headers, json=data)` **未传 `timeout`、未检查 `status_code`**；
  `src/finproof/retrieval/reranking.py:39` 直接 `return response.json()`，把 Jina 结果（`results[].relevance_score`）原样透出，无错误分支。
- `src/finproof/retrieval/reranking.py:23` 缺 `JINA_API_KEY` 时 `os.getenv` 返回 `None`，头静默变成 `Bearer None`；
  `src/finproof/retrieval/reranking.py:24–25` 组装 header，不校验 key 是否存在。
- **该类在仓库内无调用点**（见 §5、§6），是整段 41–115 新逻辑之外的遗留代码。

### 2.2 `LLMReranker`（第 119–385 行）

构造 `LLMReranker(provider: str = "dashscope")`（120–135）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `provider` | `"dashscope"` | 选择 LLM 后端，仅支持 `"openai"` / `"dashscope"`；`.lower()` 归一化（122） |

- `src/finproof/retrieval/reranking.py:123` `self.llm = self.set_up_llm()`——构造即建客户端。
- `src/finproof/retrieval/reranking.py:124–125` 从 `prompts.RerankingPrompt` 取两份**原始** system prompt；
  `src/finproof/retrieval/reranking.py:126–127` 取 `RetrievalRankingSingleBlock` / `RetrievalRankingMultipleBlocks` 两个 Pydantic 模型，
  openai 分支用它们作 `response_format`（195 / 241）。
- `src/finproof/retrieval/reranking.py:128–129` 注释说明 dashscope 无法走 `response_format`；
  `src/finproof/retrieval/reranking.py:130–135` 用 `prompts.build_system_prompt(指令, "", _schema_source(schema))` 生成两份**带 schema 的** system prompt
  （`system_prompt_single_block_with_schema` / `system_prompt_multiple_blocks_with_schema`），只给 dashscope 分支用（202 / 248）。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `set_up_llm` | 137–147 | 按 provider 建客户端 | — | `OpenAI` 实例 或 `dashscope` 模块 |
| `_dashscope_chat` | 149–182 | 调 qwen 并返回 assistant 文本 | `messages, retries=4, base_delay=2.0` | `str`；按 `status_code` 分流并对 429/5xx 退避重试 |
| `get_rank_for_single_block` | 184–222 | 单块打分 | `query, retrieved_document` | `{relevance_score, reasoning}`；`relevance_score` 可为 `None`（解析不出可用分数时），否则为 `[0,1]` 浮点 |
| `get_rank_for_multiple_blocks` | 224–279 | 一批块打分 | `query, retrieved_documents: list` | `{block_rankings: [...]}`，条数与入参对齐；缺项或整批无可用分数时对应条目 `relevance_score=None` |
| `rerank_documents` | 281–385 | 归一化 → 切批 → 打分 → 融合 → 排序 | `query, documents, documents_batch_size=4, llm_weight=0.7` | 含 `relevance_score`/`rerank_fallback`/`combined_score` 的文档列表；`documents` 为空返回 `[]` |
| `rerank_documents.process_single_doc`（嵌套） | 313–331 | 单块融合打分（`None` → 向量分） | `doc` | `doc_with_score` |
| `rerank_documents.process_batch`（嵌套） | 338–372 | 整批融合打分（`None` → 向量分） | `batch` | `list[doc_with_score]` |

#### 模块级工具函数（41–115）

这五个符号是 dashscope 路径的基础设施，读代码时应先理解它们：

- `_DEFAULT_RERANK_MODEL = "qwen-plus"`（43）；`_rerank_model()`（46–47）返回
  `os.getenv("DASHSCOPE_RERANK_MODEL") or _DEFAULT_RERANK_MODEL`——即环境变量为空串时也回退到默认值。
- `_schema_source(schema)`（50–52）：`inspect.getsource(schema)` 拿到类定义源码后，用
  `re.sub(r"^ {4}", "", ..., flags=re.MULTILINE)` **只去掉每行前 4 个空格**（缩进 4 空格的类体变平），
  得到的仍是 Python 源码文本（含 docstring 与 `Field(description=...)`），而不是 JSON Schema。
- `extract_json_object(text)`（55–93）：先用「三个反引号 + 可选 `json` 标签」的正则剥掉代码围栏（64–65），
  再从第一个 `{` 起做括号配对（66–88）：`in_string` / `escaped` 两个状态位保证字符串内的 `{`、`}`、`\"` 不被误计数；
  `depth` 归零时才 `json.loads` 这一小段（89–92），任何 `JSONDecodeError` 或缺 `{` 都返回 `None`。
- `clamp_score(value)`（96–102）：`float(value)` 后 `max(0.0, min(1.0, score))`；`TypeError` / `ValueError` 返回 `0.0`。
- `fallback_score(text)`（105–115）：先匹配 `relevance[_\s]*score\s*[:：=]\s*([0-9]*\.?[0-9]+)`，取**最后一个**匹配；
  否则匹配 `(?<![\d.])(0(?:\.\d+)?|1(?:\.0+)?)(?![\d.])`，取**最后一个** 0~1 小数；都没有返回 `None`。
  注意它按「最后一个数字」取值，多块输出被整批兜底时只能得到一个全局分数；一个数字都没有时返回 `None`，
  由调用方把它解释为「退回向量分」（见 §2.2 / §6）。

#### `set_up_llm`（137–147）

- 作用：把「用哪家 LLM」收敛到一处；`src/finproof/retrieval/reranking.py:143` 延迟导入 `dashscope`。
- **输入**：无（读 `self.provider`）。**输出**：`openai.OpenAI` 实例或 `dashscope` **模块本身**。
- `src/finproof/retrieval/reranking.py:139` `load_dotenv()`；`src/finproof/retrieval/reranking.py:140–141` openai 用 `OPENAI_API_KEY`；
  `src/finproof/retrieval/reranking.py:142–145` dashscope 分支：`dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")`——写的是 **dashscope 模块的全局属性**，不是实例状态。
- **异常**：`src/finproof/retrieval/reranking.py:147` 未知 provider 抛 `ValueError(f"不支持的 LLM provider: {self.provider}")`。

#### `_dashscope_chat`（149–182）

- 作用：统一封装 `dashscope.Generation.call`，返回 assistant 文本；这是 dashscope 两条打分路径唯一的出口。
- **输入**：`messages`（OpenAI 风格 `[{"role", "content"}]`）、`retries=4`、`base_delay=2.0`。**输出**：`str`。
- `src/finproof/retrieval/reranking.py:161–166` 发起调用：`model=_rerank_model()`（162，运行时读环境变量）、`temperature=0`（164）、`result_format='message'`（165）。
- **按 `status_code` 分流**（167）：
  - `status == 200`（168–172）：取 `output['choices'][0]['message']['content']`；若 200 却没有 `choices` 则 `RuntimeError`（172）。
    `src/finproof/retrieval/reranking.py:169` 先 `rsp.get('output')` 再判 `isinstance(output, dict) and output.get('choices')`，不再假设 `output` 一定非空。
  - 非 200（173–181）：构造带 `status` / `code` / `message` 的 `RuntimeError`；
    `src/finproof/retrieval/reranking.py:177–180` 仅对 `429` 或 `>=500` 做指数退避（`sleep(base_delay * 2 ** attempt)`，即 2s / 4s / 8s），
    其余状态码（如 400/401）立即抛出（181）；重试耗尽后由 182 抛出最后一次错误。
- **为什么取代旧写法**：旧代码用 `'choices' in rsp['output']` 判断成功。dashscope 的 `GenerationResponse` 是 dict 子类，
  **失败时也会返回对象且 `output` 可能为 `None`**，该写法在限流（429）时会抛
  `TypeError: argument of type 'NoneType' is not iterable`，把真正的 429 信息彻底掩盖。现在的实现直接把 `status_code` 写进错误消息。

#### `get_rank_for_single_block`（184–222）

- 作用：给「一个 query + 一个文本块」打相关性分。
- **输入**：`query`（str）、`retrieved_document`（文本 str，不是 dict）。
  **输出**：`{relevance_score, reasoning}`，其中 `relevance_score` 是 `Optional`：拿不到可用分数时为 `None`，而不是 `0.0`。
  注意 `src/finproof/llm/prompts.py:461` 的 Pydantic 字段仍是 `float`（openai 结构化输出路径不会给 `None`），`Optional` 只体现在 dashscope 返回的 dict 上。
- `src/finproof/retrieval/reranking.py:186` 拼 `user_prompt`，换行是真正的 `\n`（原先的字面量 `/n` 已修正，见 §6）。
- openai 分支（187–199）：`beta.chat.completions.parse(model="gpt-4o-mini", temperature=0, response_format=RetrievalRankingSingleBlock)`
  （188–196），`completion.choices[0].message.parsed`（197）→ `.model_dump()`（198）返回 **dict**（该路径恒有分数）。
- dashscope 分支（200–220）：
  1. `src/finproof/retrieval/reranking.py:202` 使用**带 schema 的** system prompt（`system_prompt_single_block_with_schema`）；
  2. `src/finproof/retrieval/reranking.py:205` `extract_json_object(content)` 从纯文本抠 JSON；
  3. `src/finproof/retrieval/reranking.py:206–210` 若拿到 dict 且含 `relevance_score`：`clamp_score(...)` 收敛分数，
     `reasoning` 取 `str(payload.get("reasoning", "")).strip() or content`（模型没给理由时退回原文）；
  4. 否则（211–220）用 `fallback_score(content)`：
     - `212–217` 若仍为 `None`（一个可用数字都没有），`print` 告警「该块将退回向量分」，并返回
       `{"relevance_score": None, "reasoning": content}`——**不再记 0.0**，避免把该块判成最不相关；
     - `218–220` 若有兜底数字，`print` 告警并返回该分数。
- **异常**：`src/finproof/retrieval/reranking.py:221–222` 未知 provider `ValueError`；openai 分支若 `.parsed is None` 会在 198 行抛 `AttributeError`（未捕获）。

#### `get_rank_for_multiple_blocks`（224–279）

- 作用：把 N 个文本块编号拼进**一个** prompt，一次调用拿 N 个分数。
- **输入**：`query`、`retrieved_documents: list[str]`。**输出**：`{block_rankings: [{relevance_score, reasoning}, ...]}`；
  dashscope 分支长度恒等于入参，缺分数（整批兜底失败、条数不足或该条没有 `relevance_score`）的条目为 `None`。
- `src/finproof/retrieval/reranking.py:226` 各块用 `"\n\n---\n\n"` 分隔、块内套 `"""`、块头 `Block {i+1}:`；
  `src/finproof/retrieval/reranking.py:227–232` 拼 prompt，231 行要求 `You should provide exactly {len(retrieved_documents)} rankings, in order.`
  ——顺序只靠自然语言约束，没有 id 校验。
- openai 分支（233–245）：同单块，`response_format=RetrievalRankingMultipleBlocks`（241），`.parsed.model_dump()`（243–244）。
- dashscope 分支（246–277）：
  1. `src/finproof/retrieval/reranking.py:248` 用 `system_prompt_multiple_blocks_with_schema`；
  2. `src/finproof/retrieval/reranking.py:251–252` `extract_json_object` → 取 `payload["block_rankings"]` 并校验是 list；
  3. **整体解析失败**（253–264）：用 `fallback_score(content)` 得到一个分数（可能为 `None`），`print` 告警
     （255–260，两种文案：有数字→「整批改用兜底分数」，无数字→「整批退回向量分」），
     再把这个值复制给全部入参块（`reasoning` 为原始 `content`，261–264）——即整批同分；若值为 `None`，
     则整批都会在 `rerank_documents` 里退回向量分（排序等于向量序，不会并列 0 分）；
  4. **解析成功**（265–273）：按 `range(len(retrieved_documents))` 遍历，`rankings[index]` 缺失或不是 dict 时用 `{}`，
     `score = item.get("relevance_score")`；`271` 行只在 `score is None` 时保留 `None`，否则 `clamp_score(score)`——
     缺项**记 `None`**（退回向量分），不再是 0.0；返回前若 `len(rankings) != len(retrieved_documents)` 告警「缺失项退回向量分」（274–276）。
     多返回的条目由这个对齐循环直接丢弃，不会越界。
- **异常**：`src/finproof/retrieval/reranking.py:278–279` 未知 provider `ValueError`；openai 分支 `.parsed is None` 在 244 行抛 `AttributeError`。

#### `rerank_documents`（281–385）

- 作用：对外唯一入口。空值守卫 → 归一化 → 切批 → 串行打分 → 加权融合 → 降序排序。
- **输入**：`query: str`；`documents: list`（每项**必须**含 `'text'`，315/340 直接下标；`'distance'` 用 `.get(..., 0.0)` 容错）；
  `documents_batch_size: int = 4`（`== 1` 走单块，否则走多块）；`llm_weight: float = 0.7`（`vector_weight = 1 - llm_weight`，299）。
- **输出**：新列表（每项是 `doc.copy()` 后加 `relevance_score` / `rerank_fallback` / `combined_score`），按 `combined_score` 降序（384）。
  `documents` 为空时直接返回 `[]`（`293–295` 的 `if not documents: return []`），不再走到 `min([])`。
- **distance 归一化**（304–310）：
  `distance` 两种来源量级不同——向量路径是 faiss `IndexFlatIP` 内积（`src/finproof/indexing/ingestion.py:174`，embedding 近归一化，等价余弦相似度，实测落在 0~1）；
  BM25 路径是**未归一化**的原始 BM25 分（`src/finproof/retrieval/hybrid.py:116/126`，实测 13~17）；RRF 融合路径已归一化到 (0,1]（`src/finproof/retrieval/hybrid.py:383`）。
  若直接加权，`0.3*17 ≈ 5.1` 远大于 `0.7*1.0`，排序会退化为「按 distance 排」。
  304 行先收集全部候选的 `raw_distances`，305–306 求 min/max 与 span，307–310 用字典按 `id(doc)` 存 min-max 结果；
  `span <= 1e-9`（全部 distance 相同）时统一取 1.0。
  注意：归一化是**对传入的整份 candidates 一次性做**，不是按 batch 各自做；且最低分的 distance 会被压到 0。
- `bs == 1` 分支（312–335）：`process_single_doc`（313–331）调 `get_rank_for_single_block`（315）；
  `318–324` 取 `llm_score = ranking["relevance_score"]`，为 `None` 时置 `used_fallback=True` 并把 `llm_score` 换成
  `normalized_distance[id(doc)]`，结果里写 `relevance_score`（已替换为向量分）与 `rerank_fallback`；
  `326–330` `combined_score = round(llm_weight*llm_score + vector_weight*normalized_distance[id(doc)], 4)`
  （兜底时两项相同，因此等于归一化距离）；外层 `ThreadPoolExecutor(max_workers=1)`（334–335）。
- `else` 分支（337–381）：`doc_batches` 由 298 行切好；`process_batch`（338–372）先批量打分（341），
  取 `rankings.get('block_rankings', [])`（343）；**仅当返回条数不足**时打印告警并补
  `{"relevance_score": None, "reasoning": "Default ranking due to missing LLM response"}`（345–356，353–356 处已从 `0.0` 改为 `None`）；
  然后 `zip(batch, block_rankings)`（358）配对，`359–365` 与单块路径同样处理 `None`（退回归一化距离并写 `rerank_fallback`），
  `366–370` 算融合分——`zip` **静默截断**到较短一方；外层同样是 `max_workers=1` 的线程池（375–376），最后扁平化（379–381）。
- `src/finproof/retrieval/reranking.py:384` 融合分降序排序即最终顺序，**不做 top_n 截断**（385 行返回）。
- **异常**：doc 缺 `'text'` → `KeyError`；`documents_batch_size <= 0` → 298 行 `range(0, n, 0)` 抛 `ValueError`；
  `documents` 为空已被 293–295 的守卫挡掉（此前会 `min([])` 抛 `ValueError`，见 §6）。

## 3. 数据流

```
query ─┐  candidates: List[Dict] {text, distance, page|lines, sha1, file_name}
       │  （src/finproof/retrieval/hybrid.py:440 向量检索 / 452 BM25 / 460 RRF 融合 / 463 纯向量）
       ▼
LLMReranker.rerank_documents (281) ── 293–295 documents 为空 → return []
       │                           ├─ 298 按 documents_batch_size 切批
       │                           └─ 304–310 全量 distance min-max → normalized_distance
   ├─ bs == 1 ─► process_single_doc (313) ─► get_rank_for_single_block (184)
   │              system prompt: RerankingPrompt.system_prompt_rerank_single_block（prompts.py:416）
   │                             + _schema_source(RetrievalRankingSingleBlock)（prompts.py:458）
   │              dashscope: _dashscope_chat (149) → extract_json_object (55) → clamp_score (96) / fallback_score (105)
   │                          → 仍无分数则 relevance_score=None
   └─ bs > 1  ─► process_batch (338) ─► get_rank_for_multiple_blocks (224)
                  prompt: ..._multiple_blocks（prompts.py:437）+ RetrievalRankingMultipleBlocks（prompts.py:463）
                  返回 block_rankings 按 len(retrieved_documents) 对齐（265–273）；缺项为 None，补位也用 None（345–356）
       ▼
relevance_score is None ─► 换成 normalized_distance[id(doc)]，写 rerank_fallback=True  (320–324 / 361–365)
combined_score = 0.7*relevance_score + 0.3*normalized_distance   (326–330 / 366–370)，两项都在 [0,1]
       ▼
all_results 降序 (384) ─► src/finproof/retrieval/hybrid.py:480 reranked_results[:top_n]
```

实测验证（本次按当前代码复跑，`DASHSCOPE_API_KEY` 来自 `.env`）：

- `get_rank_for_single_block("中芯国际2024年营业收入是多少？", "中芯国际2024年实现营业收入人民币577.96亿元，同比增长27.7%。")`
  → `relevance_score=1.0`（修复前恒为 0.0）。
- 把不相关块「2023年公司资本开支约75亿美元」与上面的正确块一起送 `get_rank_for_multiple_blocks`
  → `[1.0, 0.0]`，正确块拿满分、资本开支块拿 0（修复前两者都是 0.0）。
- **兜底路径**：把 `get_rank_for_multiple_blocks` 替换为恒返回 `relevance_score=None` 后，
  `rerank_documents` 输出 `rerank_fallback=[True, True]`、`combined_score=[1.0, 0.0]`，排序等于向量序——不再被误判成并列 0 分。
- **空候选**：`rerank_documents("q", [], documents_batch_size=4)` 返回 `[]`（修复前 `min([])` 抛 `ValueError`）。
- 8 个候选的排序对比：归一化前 BM25 分最高（17.62）但 LLM 只有 0.5 的块排第 1；归一化后 LLM 满分块升到第 1（`combined=0.878`，即 `0.7*1.0 + 0.3*0.593`）。
- 真实链路问答 5/5 成功，日志无「未解析出 JSON」告警。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 标准库 | `inspect`(1)、`json`(2)、`os`(3)、`re`(4)、`time`(5)、`ThreadPoolExecutor`(10) | `inspect` 取 schema 源码（52）；`json` 解析（90）；`re` 去缩进/剥围栏/正则兜底（52/64/109/112）；`time` 退避（179）；`os` 读环境变量 |
| 第三方库 | `requests==2.32.3` | `requirements.txt:6`；`src/finproof/retrieval/reranking.py:8` 导入，仅 `JinaReranker.rerank`（37）使用 |
| 第三方库 | `openai==1.51.2` | `requirements.txt:5`；`src/finproof/retrieval/reranking.py:7` 导入，`OpenAI(...)`（141）与 `.beta.chat.completions.parse`（188/234）使用 |
| 第三方库 | `python-dotenv==1.0.1` | `requirements.txt:3`；`src/finproof/retrieval/reranking.py:6` 导入，22/139 调 `load_dotenv()` |
| 第三方库（延迟导入） | `dashscope==1.27.7` | `requirements.txt:38`；`src/finproof/retrieval/reranking.py:143` 函数内导入，144/161 使用 |
| 项目内模块 | `from llm import prompts as prompts`（9） | `build_system_prompt`（prompts.py:7–16）、`RerankingPrompt`（prompts.py:415，拆分见 416/437）、`RetrievalRankingSingleBlock`（458）、`RetrievalRankingMultipleBlocks`（463） |
| 环境变量 | `JINA_API_KEY` | `src/finproof/retrieval/reranking.py:23`，仅 `JinaReranker.get_headers` 读 |
| 环境变量 | `OPENAI_API_KEY` | `src/finproof/retrieval/reranking.py:141`，`provider == "openai"` 时 |
| 环境变量 | `DASHSCOPE_API_KEY` | `src/finproof/retrieval/reranking.py:144`，写入 `dashscope.api_key` 全局属性 |
| 环境变量 | `DASHSCOPE_RERANK_MODEL` | `src/finproof/retrieval/reranking.py:47`，覆盖重排模型；缺省/空串回退 `qwen-plus`（43） |
| 配置入口 | `llm_reranking` / `llm_reranking_sample_size` | `src/finproof/pipeline.py:67–68` 默认 `False` / `30`；`src/finproof/pipeline.py:678` 的预设把 `llm_reranking=True` |
| 配置入口 | `documents_batch_size` / `llm_weight` | `src/finproof/retrieval/hybrid.py:412`/`414` 默认 `10` / `0.7`；`QuestionsProcessor`（`src/finproof/qa/processor.py:148–155`）不透传 batch size，因此生产默认走 10 |
| 文件路径 | 无 | 本模块不读写任何文件 |
| 模块级常量 | `_DEFAULT_RERANK_MODEL`（43） | 唯一模块级常量；Jina URL/模型仍硬编码在方法体内（17、31） |
| 硬编码模型 | `jina-reranker-v2-base-multilingual`(31) / `gpt-4o-mini`(189,235) / `qwen-plus`(43 默认) | 重排模型已可通过 `DASHSCOPE_RERANK_MODEL` 覆盖，其余仍需改源码 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/retrieval/hybrid.py:13` `from retrieval.reranking import LLMReranker`——**全仓库唯一的导入点**。
- `src/finproof/retrieval/hybrid.py:374` `self.reranker = LLMReranker() if llm_reranking else None`——provider 用默认 `dashscope`。
- `src/finproof/retrieval/hybrid.py:471–476` `self.reranker.rerank_documents(query=query, documents=candidates, documents_batch_size=documents_batch_size, llm_weight=llm_weight)`。
- `src/finproof/retrieval/hybrid.py:466–467` `if not self.llm_reranking: return candidates[:top_n]`——未开启重排时根本不走本模块。
- 间接触发：`src/finproof/qa/processor.py:5` 导入 `HybridRetriever`，`src/finproof/qa/processor.py:147–155` 构造它并透传 `llm_reranking`；
  `src/finproof/pipeline.py:549–550`（`process_questions`）与 `581–582`（`_build_processor`）把 `llm_reranking` / `llm_reranking_sample_size` 继续往下传。
- `JinaReranker`：**无任何调用点**（`grep -rn "JinaReranker" --include=*.py` 只命中 `src/finproof/retrieval/reranking.py:14`），是死代码。

下游（它调用谁）：

- `prompts.RerankingPrompt.system_prompt_rerank_single_block` / `..._multiple_blocks`（`src/finproof/retrieval/reranking.py:124–125` → `src/finproof/llm/prompts.py:416` / `437`）。
- `prompts.build_system_prompt`（`src/finproof/retrieval/reranking.py:130–135` → `src/finproof/llm/prompts.py:7`），把 schema 源码追加为「你的回答必须是JSON…」段落。
- `prompts.RetrievalRankingSingleBlock`（126 → `src/finproof/llm/prompts.py:458`）作 openai `response_format`（195）；
  `prompts.RetrievalRankingMultipleBlocks`（127 → `src/finproof/llm/prompts.py:463`）作 openai `response_format`（241）。
- `openai.OpenAI(...)`（141）、`client.beta.chat.completions.parse(...)`（188、234）、`dashscope.Generation.call(...)`（161）。
- `requests.post(...)`（37）、`load_dotenv()`（22、139）、`inspect.getsource(...)`（52）、`json.loads(...)`（90）。

## 6. 注意事项 / 坑

### 6.1 已修复：旧报告中的结论已作废

- **dashscope 分数不再恒为 0.0**（原 `src/finproof/retrieval/reranking.py` 的硬编码问题）。现在单块在 200–220 行解析 JSON 并取
  `relevance_score`（配合 `clamp_score`），多块在 246–277 行解析 `block_rankings` 并按入参长度对齐；
  解析失败才退到 `fallback_score`（正则兜底）并 `print` 告警。实测正确块 1.0、不相关块 0.0，默认 `dashscope` 下 LLM 分已真正参与排序，
  不再需要显式 `LLMReranker(provider="openai")`。
- **兜底分数不再是 0 分**：`relevance_score` 现在是 `Optional` 语义——单块（212–217）、整批兜底（253–264）以及多块缺项（271）
  都会返回 `None`，而不是 `0.0`。`rerank_documents` 在 318–324（单块）/ 359–365（批量）检测到 `None` 时，把该块的 LLM 分替换为
  `normalized_distance[id(doc)]`（即退回向量分，`combined_score` 随之等于归一化距离），并在结果里写 `"rerank_fallback": True`。
  缺项补位（353–356）也从 `{"relevance_score": 0.0, ...}` 改成了 `None`。实测把 `get_rank_for_multiple_blocks` 换成全 `None` 后，
  输出 `rerank_fallback=[True, True]`、`combined_score=[1.0, 0.0]`，排序等于向量序，没有被误判成并列 0 分。
- **空候选不再抛异常**：`rerank_documents` 开头新增 `if not documents: return []`（293–295），
  `rerank_documents("q", [], documents_batch_size=4)` 实测返回 `[]`，`min([])` 的 `ValueError` 已消除。
- **单块 prompt 的换行已修正**：`src/finproof/retrieval/reranking.py:186` 现在是真正的 `\n`（`'\nHere is the query:\n"{query}"\n\n...'`），
  不再是把 `/n` 当普通字符发出的坏格式。
- **distance 量级不再压倒 LLM 分**：304–310 行对全部候选做 min-max 归一化，`combined_score` 因此稳定落在 `[0,1]`。
  修复前 BM25 原始分（实测 13~17）会让 `0.3*distance` 压过 `0.7*1.0`，排序退化为按 distance；现在 8 个候选的对比里，
  LLM 满分块升到第 1 名（`combined=0.878`）。
- **429 不再被掩盖成 `TypeError`**：`_dashscope_chat`（149–182）按 `status_code` 分流，429/5xx 最多尝试 4 次（间隔 2s/4s/8s），
  非 200 的错误消息里带 `status` / `code` / `message`，不会再去 `in` 一个 `None`。
- **多块返回条数不再必然缺口**：dashscope 分支用 `range(len(retrieved_documents))` 对齐（265–273），缺项记 `None`
  （退回向量分）并告警；`rerank_documents` 的 345–356 行补位逻辑因此主要对 openai 分支生效。

### 6.2 仍然存在的坑

- `src/finproof/retrieval/reranking.py:206–210` / `271` **解析成功但分数非法时仍会静默归零**：JSON 里 `"relevance_score": "高"` 会进入
  `clamp_score` 得到 0.0，但没有告警。单块路径连显式 `"relevance_score": null` 也会被 `clamp_score(None)` 压成 0.0；
  多块路径（271）则对 `None` 保留 `None`，两者行为不一致。`None` 走的是「退回向量分」的新路径，不可与「0 分」混淆。
  排查「意外 0 分」时要先区分：`clamp_score` 把非法值压成 0、`fallback_score` 抓到错误数字、还是真的解析出 0。
- `src/finproof/retrieval/reranking.py:253–264` **整批兜底只有一个分数**：`fallback_score` 取最后一个 0~1 小数，整批复制同一分数，
  等于这一批内完全无法区分块；一个数字都没有时整批为 `None`（全部退回向量分，排序等于向量序）。
  它还可能抓到 `reasoning` 文本里的数字（例如「2023 年」不会命中，但「0.5 亿」会）。
- `src/finproof/retrieval/reranking.py:358` **多返回时静默截断**：`zip(batch, block_rankings)` 只走到较短一方。dashscope 分支已保证等长，
  但 openai 分支若模型多给 ranking，`batch` 尾部文档会直接丢失（结果列表变短），且只在「不足」时才有告警。
- `src/finproof/retrieval/reranking.py:226–232` **顺序只靠自然语言约束**：prompt 要求按序返回 N 条，但没有任何 id/位置校验；
  模型一旦打乱顺序，分数会**错配到别的文档**且无法察觉。
- `src/finproof/retrieval/reranking.py:197–198` / `243–244` openai 分支 `.parsed is None` 时 `response.model_dump()` 抛 `AttributeError`，
  `process_batch` 内无 try/except，任一批抛错就让 `list(executor.map(...))`（335/376）整体失败，一次检索全废。
- `src/finproof/retrieval/reranking.py:307–310` **全部 distance 相同时距离项失效**：`span <= 1e-9` 时所有块都取 1.0，
  `combined` 只由 LLM 分决定；反过来，min-max 会把最低 distance 压成 0，最低分块完全失去距离信号（仅剩 `0.7*LLM`）。
  若这批又全部 `None`，则所有块 `combined_score` 都是 1.0，退化为原序。
- `src/finproof/retrieval/reranking.py:334–335` / `375–376` **线程池是多余的**：`max_workers=1` 等价于顺序 for 循环（注释已如实写明是为了串行限流）；
  openai 的同步 HTTP 路径（188/234）同样被压成 1 线程，所谓「批内并发」并不存在。
- `src/finproof/retrieval/reranking.py:298` **`documents_batch_size <= 0`** 会在 `range(0, n, 0)` 抛 `ValueError`；
  另 315/340 直接 `doc['text']`，缺 `'text'` 抛 `KeyError`（`'distance'` 已用 `.get` 容错，不再抛）。
- `src/finproof/retrieval/reranking.py:37–39`：`JinaReranker.rerank` 不设 `timeout`、不查 `status_code`、不看 body 里的 `error`，
  失败会以「合法 JSON」形式返回，调用方无法区分成功与报错。
- `src/finproof/retrieval/reranking.py:14–39` + `23` **死代码 + 无效调用**：`JinaReranker` 无调用点，连带 `import requests`（8）与 `JINA_API_KEY` 只为它存在
  （删类可一并去掉 `requests` 依赖）；缺 key 时头是 `Bearer None`，静默发出无效请求。
- `src/finproof/retrieval/reranking.py:144`：`dashscope.api_key = ...` 改的是模块级全局状态，同进程内多个 `LLMReranker` 实例会互相覆盖 key。
- `src/finproof/retrieval/reranking.py:281` vs `src/finproof/retrieval/hybrid.py:412`：默认值不一致——本模块 `documents_batch_size=4`，
  `HybridRetriever.retrieve_by_company_name` 是 `10`；因 `src/finproof/retrieval/hybrid.py:471–476` 总显式传参，本模块默认 4 实际从不生效。
- `src/finproof/retrieval/reranking.py:50–52`：`_schema_source` 依赖 `inspect.getsource`，对交互式/动态定义（`exec` 出来）的 Pydantic 模型会抛 `OSError`；
  另外 schema 源码每轮请求都重复塞进 system prompt，会额外消耗输入 token。

## 7. 最小使用示例

`LLMReranker` 无本地依赖、可直接单测（需 `.env` 中有 `DASHSCOPE_API_KEY`；走 openai 则需 `OPENAI_API_KEY`）：

```python
from finproof.retrieval.reranking import LLMReranker

# 默认 provider="dashscope" 已可用：JSON 解析 + 兜底 + 归一化融合都在类内
reranker = LLMReranker()          # 模型默认 qwen-plus，可用 DASHSCOPE_RERANK_MODEL 覆盖

query = "中芯国际2024年营业收入是多少？"
documents = [
    {"text": "中芯国际2024年实现营业收入人民币577.96亿元，同比增长27.7%。", "distance": 0.91, "page": 12},
    {"text": "2023年公司资本开支约75亿美元。", "distance": 0.55, "page": 3},
]
# documents_batch_size=1 → 单块逐个打分；>1 → 一次多块打分
results = reranker.rerank_documents(query, documents, documents_batch_size=4, llm_weight=0.7)
# 每项 = 原 doc + {"relevance_score": 0~1 或 None,
#                 "rerank_fallback": True/False,
#                 "combined_score": 0.7*relevance + 0.3*minmax(distance)  ∈ [0,1]}
# 实测：第一条 relevance_score=1.0、rerank_fallback=False；第二条 0.0、rerank_fallback=False。
# 若 LLM 没给出可用分数，该条 relevance_score 会被换成归一化距离，rerank_fallback=True，
# combined_score 即等于该归一化距离（退回向量分）。

# 空候选直接返回空列表（不会抛 min([]) 的 ValueError）
reranker.rerank_documents("q", [], documents_batch_size=4)        # []
```

`extract_json_object` 也能处理被 json 代码围栏包住的输出，以及 JSON 前后带解释文字的情况：

```python
from finproof.retrieval.reranking import LLMReranker, extract_json_object, fallback_score, clamp_score

r = LLMReranker()
r.get_rank_for_single_block(query, documents[0]["text"])          # {'relevance_score': 1.0, 'reasoning': ...}
r.get_rank_for_multiple_blocks(query, [d["text"] for d in documents])
# {'block_rankings': [{'relevance_score': 1.0, ...}, {'relevance_score': 0.0, ...}]}
# 解析不出分数时对应条目为 {'relevance_score': None, ...}，由 rerank_documents 退回向量分

extract_json_object('评分如下：{"relevance_score": 0.8} 以上')      # {'relevance_score': 0.8}
fallback_score('relevance_score: 0.8')                            # 0.8（JSON 抠不出时）
clamp_score(1.7)                                                  # 1.0
```

常规入口（走 `src/finproof/retrieval/hybrid.py`，无需直接实例化）：

```bash
python main.py process-questions            # llm_reranking 由 RunConfig 决定（src/finproof/pipeline.py:67/678）
```

对应调度代码：`src/finproof/retrieval/hybrid.py:374` 构造重排器 → `src/finproof/retrieval/hybrid.py:471` 调用 `rerank_documents` → `src/finproof/retrieval/hybrid.py:480` 取 `top_n`。
