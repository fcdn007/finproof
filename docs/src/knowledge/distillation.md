# distillation.py 分析报告

> 面向：要理解「历史问答 → 可复用知识 → 回灌问答上下文」这条旁路，或要排查抽取/合并质量、BM25 注入未生效的开发者。
> 覆盖：`src/finproof/knowledge/distillation.py`（共 296 行）及其上下游依赖（`main.py` 的 `distill-dialogue` 命令、`src/finproof/qa/processor.py` 的注入点、`src/finproof/indexing/tokenization.py` 的 `tokenize_for_bm25`）。
> 最后更新：2026-11-30

## 0. 一句话定位

把 `data/stock_data/answers_*.json` 里的历史问答逐轮交给 LLM 抽成知识点、按类型合并去重后落盘成 `dialogue_knowledge.json`，再用 BM25 把命中项拼成一小段文本注入 `rag_context` 的**离线沉淀 + 在线回灌**双段模块。

```
data/stock_data/answers_*.json  （{"answers":[…],"details":…} 或裸 list）
        │
        ├─① _load_answers (68)   兼容两种格式、跳过空答与 N/A、answer 截断 1500 字
        ▼
turns [{question, answer, references, source}]      source = "answers_xxx.json#序号"
        │
        ├─② distill_answers (148)
        │     ├─ extract_knowledge_from_turn (102) 逐轮 ── chat_json(_EXTRACT_SYSTEM)
        │     │     └─ 丢弃 knowledge_type ∈ {需求, 问题} 与空 content  (178–182)
        │     ├─ _merge_by_type (121)  同一 knowledge_type 一次 LLM 合并，>25 条分片
        │     ├─ Counter 回填 frequency、sources 去重  (194–199)
        │     └─ json.dump → dialogue_knowledge.json  (213–214)
        │           └─ write_knowledge_markdown (275) → dialogue_knowledge.md
        ▼
③ DialogueKnowledgeStore (219)  ── tokenize_for_bm25 + BM25Okapi 建索引
        ├─ search (248)        取 top_k 且 score > 0
        └─ build_context (260) → "以下是从历史问答中沉淀的知识…"
                                 拼在 rag_context 前面（src/finproof/qa/processor.py:184–188）
```

## 1. 模块职责

- **是什么**：两条互相独立的能力合在一个文件里。**离线侧**：读历史问答（`_load_answers`）→ 逐轮 LLM 抽取（`extract_knowledge_from_turn`）→ 同类型合并（`_merge_by_type`）→ 双格式落盘（`distill_answers` / `write_knowledge_markdown`）。**在线侧**：`DialogueKnowledgeStore` 用 BM25 给沉淀结果建索引，`build_context` 生成一段带免责声明的短文，供 `QuestionsProcessor` 拼到 `rag_context` 最前面。
- **不是什么**：不写回 `answers_*.json`，不改动任何历史问答原文；不参与 RAG 主链路的向量检索与重排（独立于 `src/finproof/retrieval/hybrid.py`，只用 BM25）；不做跨批次增量合并（重跑即整体覆盖，`force` 参数形参存在但未使用）；不校验抽取内容是否真有引用支撑（`references` 只作为提示词里的文本，不进结果）。

对外符号清单：

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_KNOWLEDGE_MODEL` | 30 | 模块级常量，抽取/合并的默认模型：`os.getenv("DASHSCOPE_KNOWLEDGE_MODEL") or "qwen-plus"` |
| `MAX_ANSWER_CHARS` | 31 | 模块级常量 `1500`，答案进 prompt 前的截断长度 |
| `SKIP_KNOWLEDGE_TYPES` | 32 | 模块级常量 `{"需求", "问题"}`，这两类知识点不入库 |
| `_EXTRACT_SYSTEM` / `_MERGE_SYSTEM` | 34–49 / 51–61 | 两段系统提示词：单轮抽取、同类型合并 |
| `_normalize_content(content)` | 64–65 | 模块级函数，去空白后取前 50 字，用作频次统计的归一化 key |
| `_load_answers(paths)` | 68–99 | 模块级函数，把一批 answers JSON 读成 `turns` 列表 |
| `extract_knowledge_from_turn(turn, model)` | 102–118 | 模块级函数，单轮问答 → LLM 抽取结果（dict 或 `None`） |
| `_merge_by_type(items, model, max_items_per_call=25)` | 121–145 | 模块级函数，按 `knowledge_type` 分组做 LLM 合并，超长分片 |
| `distill_answers(answers_dir, output_path, model=None, max_turns=None, force=False, pattern="answers_*.json")` | 148–216 | 主流程：读 → 抽 → 合并 → 写 JSON，返回完整 result dict |
| `DialogueKnowledgeStore` | 219–272 | 类，BM25 索引 + `search` / `build_context` |
| `write_knowledge_markdown(knowledge_path, output_path=None)` | 275–296 | 模块级函数，把知识 JSON 渲染成人读 Markdown，返回路径 |

**相对参考实现的 3 处改写**（参考 `reference/CASE-知识库处理/2-对话知识沉淀.py`，改写理由见本模块 docstring 1–13 行）：

1. **对话载体不同**：参考实现消费一段 `{"role","content"}` 对话列表；本项目的历史对话都沉在 `answers_*.json` 里（每项 `question_text` / `value` / `references`），一次问答就是一轮。`_load_answers`（68–99 行）直接按文件读，并兼容 `{"answers": [...], "details": ...}` 与裸 list 两种落盘格式，`source` 记成 `<文件名>#<序号>` 以便溯源。
2. **保留「需求 / 问题」过滤**：参考实现是在 `merge_similar_knowledge` 内部剔除这两类；本项目把口径提成模块常量 `SKIP_KNOWLEDGE_TYPES`（32 行），在入库前统一过滤（178–179 行）——它们描述「用户想做什么」，不是可复用的事实。
3. **补上回灌环节**：参考实现止步于「合并后的知识列表」，没有写回检索；本项目新增 `DialogueKnowledgeStore`（219 行，`rank_bm25` 索引 + `build_context`），并用 `--dialogue-knowledge`（`src/finproof/cli.py:123`）把命中的知识块拼在 `rag_context` 前面（`src/finproof/qa/processor.py:184–188`），形成「问答 → 沉淀 → 检索 → 再问答」的闭环。

## 2. 关键类与函数详解

### 2.1 常量与两段提示词（第 30–61 行）

- `DEFAULT_KNOWLEDGE_MODEL`（30）是**模块导入时**求值的：`os.getenv("DASHSCOPE_KNOWLEDGE_MODEL") or "qwen-plus"`。进程启动后再改环境变量不生效，除非 reload 模块。
- `MAX_ANSWER_CHARS = 1500`（31）在 `_load_answers:95` 使用——**读取时**就截断，所以 `turns` 里的答案永远不超过 1500 字，后续 prompt 长度可控（但答案尾部信息直接丢失，且无省略标记）。
- `SKIP_KNOWLEDGE_TYPES = {"需求", "问题"}`（32）对应参考实现的过滤口径：这两类描述「用户想做什么」，不是可复用事实（模块 docstring 第 8–9 行）。过滤在 `distill_answers:178` 执行，**不在** `_merge_by_type` 里，所以绕过 `distill_answers` 直接调 `_merge_by_type` 不会过滤。
- `_EXTRACT_SYSTEM`（34–49）规定输出 `extracted_knowledge[]`（每项 `knowledge_type / content / confidence / keywords / category`）+ `conversation_summary` + `user_intent`；`knowledge_type` 枚举写死为「事实 / 流程 / 注意 / 需求 / 问题」（41）。后两个字段在本模块里**从未被读取**——`distill_answers:177` 只用 `extracted_knowledge`。
- `_MERGE_SYSTEM`（51–61）要求输出 `merged_knowledge[]`，字段多一个 `frequency`；第 55 行明确「`confidence` 取最高值，`frequency` 累加」，但代码在 `distill_answers:198` 又用局部 Counter 覆写 `frequency`（取两者较大值），口径并不完全一致（见 §6）。

### 2.2 `_normalize_content(content)`（第 64–65 行）

```python
def _normalize_content(content: str) -> str:
    return "".join((content or "").split())[:50]
```

- 作用：把一句知识去掉**所有**空白字符（含全角空格、换行）后取前 50 字，作为 `Counter` 的 key（`distill_answers:194`）。
- 它不是模糊匹配：只归一化空白与长度，同义改写、标点差异都算不同 key。所以「频次」实际是「措辞几乎完全相同」的出现次数，跨轮去重主要靠 LLM 合并而不是这个 Counter。

### 2.3 `_load_answers(paths)`（第 68–99 行）

```python
def _load_answers(paths: Iterable[Path]) -> List[Dict]:
```

- **兼容两种落盘格式**（77–83）：`dict` 时取 `payload["answers"]`（`details` 字段被忽略）；`list` 时直接当列表用。两种都不是（或 `answers` 不是 list）则 `continue` 跳过整个文件（84–85）。
- **字段别名**（87–88）：问题取 `question_text` 或 `question`；答案取 `value` 或 `final_answer`。本项目实际数据是 `{"question_text", "kind", "value", "references", "reasoning_process"}`。
- **跳过规则**：问题或答案为空 → `continue`（89–90）；`answer.upper().startswith("N/A")` → `continue`（91–92），所以「N/A」「n/a 无法回答」「N/A（无相关数据）」都会被丢。
- 读取失败（`OSError` / `json.JSONDecodeError`）只 `print` 一行后跳过（74–76），不中断整批。
- 单轮结构（93–98）：`question`、`answer[:MAX_ANSWER_CHARS]`、`references or []`、`source = f"{Path(path).name}#{index}"`。`index` 是该文件内 `answers` 列表的下标，**不是全局轮次号**；跨文件可能出现同名 source 前缀但序号相同，`distill_answers` 的 `source_files` 只取 `#` 前的文件名（205），所以不受影响。
- `references` **不做清洗**：本项目 `answers_qwen_plus_01.json` 里的引用项是 `{"pdf_sha1": "", "page_index": 0}`，`pdf_sha1` 为空串，导致 `extract_knowledge_from_turn` 里拼出的来源退化成「` 第1页`」。

### 2.4 `extract_knowledge_from_turn(turn, model=None)`（第 102–118 行）

```python
def extract_knowledge_from_turn(turn: Dict, model: Optional[str] = None) -> Optional[dict]:
```

- 引用来源只取前 5 条（105–107），格式 `f"{ref.get('pdf_sha1', '-')} 第{(ref.get('page_index') or 0) + 1}页"`，多条用「；」连接；没有引用时写「（未提供）」（107）。
  - 注意 `page_index` 是 0-based，这里 `+1` 转成人类页号；`page_index` 为 `None` 时按 0 处理。
  - `pdf_sha1` 缺失时取 `'-'`，但空串 `""` 会原样进入 prompt（`or` 不生效，因为 `""` 是 falsy 但 `.get` 的默认值只在键不存在时用），实测就是「` 第1页`」。
- user 消息三段固定（111–115）：`### 用户问题` / `### 系统回答` / `### 引用来源`。
- 模型回落顺序：`model or DEFAULT_KNOWLEDGE_MODEL`（117）——**不经过** `src/finproof/llm/client.py` 的 `chat` 的 `DASHSCOPE_CHAT_MODEL` 回落，因为这里永远传了非空字符串。
- 返回值直接是 `chat_json(...)` 的结果：`dict` 或 `None`（LLM 有返回但 JSON 解析失败时）。API 报错则由 `chat` 抛 `RuntimeError`，本函数不捕获。

### 2.5 `_merge_by_type(items, model, max_items_per_call=25)`（第 121–145 行）

```python
def _merge_by_type(items: List[Dict], model: Optional[str], max_items_per_call: int = 25) -> List[Dict]:
```

- 先按 `item.get("knowledge_type") or "事实"` 分组（124–126），缺失类型归到「事实」。
- **单条组不调 LLM**：`if len(group) == 1: merged.append(group[0]); continue`（129–131）——所以同类型只有 1 条时原样保留，包括它原有的 `sources`。
- 多条组按 `max_items_per_call=25` 分片（132–133），每片一次 `chat_json`；user 消息是 `json.dumps({"knowledge_type": ..., "knowledge": batch}, ensure_ascii=False, indent=2)`（137–140）。
- 合并结果回落：`merged.extend((payload or {}).get("merged_knowledge") or batch)`（144）。即 LLM 失败/解析失败/返回空列表时，**整片原样保留**，不会丢数据，但也不会合并。
- **`sources` 在这里丢失**：LLM 返回的条目是按 `_MERGE_SYSTEM` 的输出结构生成的，不含 `sources`；只有走 130 行「单条直通」的条目才保留 `sources`。`distill_answers:199` 只能对合并后的条目做 `sorted({...})`，于是得到空列表（实测 14 条全部 `sources: []`）。

### 2.6 `distill_answers(...)`（第 148–216 行）

```python
def distill_answers(
    answers_dir: Path,
    output_path: Path,
    model: Optional[str] = None,
    max_turns: Optional[int] = None,
    force: bool = False,
    pattern: str = "answers_*.json",
) -> Dict:
```

| 参数 | 用途 | 说明 |
|---|---|---|
| `answers_dir` | 历史问答所在目录 | 只在该目录下 `glob`，非递归 |
| `output_path` | 输出 JSON 路径 | 父目录自动 `mkdir`（212） |
| `model` | 抽取/合并模型 | 一路透传到 `chat_json`，`None` 时用 `DEFAULT_KNOWLEDGE_MODEL` |
| `max_turns` | 最多处理多少轮 | 在 `_load_answers` 汇总**之后**截断（164–165），是全局前 N 轮 |
| `force` | 声明为「强制重跑」 | **实际未使用**，函数体内没有任何读取或判断（见 §6） |
| `pattern` | 文件名通配 | 默认 `answers_*.json`，并额外过滤文件名含 `_debug` 的（159） |

执行顺序：

1. `paths = sorted(p for p in answers_dir.glob(pattern) if "_debug" not in p.name)`（159）。排序保证可复现；`answers_*_debug.json` 被排除，因为它们更大且含 `reasoning_process` 明细。无匹配直接 `raise FileNotFoundError`（160–161）。
2. `turns = _load_answers(paths)`（163）；`max_turns` 截断（164–165）；为空 `raise ValueError("没有可用的问答轮次（全部为空或都是 N/A）")`（166–167）。
3. 打印「读取 N 个问答文件，有效轮次 M」（169）。
4. 逐轮抽取（172–188）：
   - `extract_knowledge_from_turn(turn, model=model)`，返回 `None` 时打印「抽取失败，跳过」（174–176）；
   - 遍历 `payload.get("extracted_knowledge") or []`，命中 `SKIP_KNOWLEDGE_TYPES` 跳过（178–179），`content` 为空跳过（180–182）；
   - 补默认值 `category="其他"`、`confidence=0.5`（184–185）；
   - `item["sources"] = [turn["source"]]`（186）——**每轮先记自己的来源**，供后续合并/直通用；
   - 该轮打印的条数是 LLM 原始返回条数（`len(payload.get("extracted_knowledge") or [])`，188），**包含被过滤掉的「需求/问题」**，所以日志数字大于实际入库数。
5. 抽取结果为空则 `raise ValueError("抽取结果为空（可能历史回答都是 N/A）")`（190–191）。
6. 频次统计（193–194）：`Counter((knowledge_type, _normalize_content(content)))`，注释明确对应参考实现的 `knowledge_frequency`。
7. `merged = _merge_by_type(raw_items, model=model)`（195）。
8. 回填（196–199）：`frequency = max(int(item.get("frequency") or 1), counter.get(key, 1))`——保留 LLM 给的较大频次，否则用同 key 出现次数；`sources = sorted({src for src in item.get("sources") or []})`。
9. 组装 `result`（201–211）：`metainfo` 含 `company_name`（**硬编码** `"中芯国际"`，203）、`created_at`（秒级 ISO）、`source_files`（`#` 前文件名集合，205）、`turns`、`raw_items`、`merged_items`；`knowledge` 是 `merged`。
10. 落盘 `json.dump(..., ensure_ascii=False, indent=2)`（212–214）并打印条数（215），返回 `result`。

实测（`--max-turns 5`）：读取 19 个问答文件、有效轮次 5 → 抽取 16 条 → 合并 14 条（`事实` 12 条、`注意` 2 条），写入 `data/stock_data/databases/knowledge/dialogue_knowledge.json`（`metainfo.turns=5`、`raw_items=16`、`merged_items=14`）。

### 2.7 `DialogueKnowledgeStore`（第 219–272 行）

#### 构造 `DialogueKnowledgeStore(knowledge_path, company=None)`（222–227）

- 构造即 `_load()`（227），**I/O 与建索引都在构造期完成**；`QuestionsProcessor` 一初始化就会触发（`src/finproof/qa/processor.py:43–46`）。
- `company` 只被保存（224），`_load` 与 `search` **都没有使用它**——传了也不会按公司过滤，是未生效参数。

#### `_load()`（229–242）

- 文件不存在：`print(f"未找到历史知识库 {…}，跳过知识注入")` 后 `return`（230–232），不抛异常——`use_dialogue_knowledge=True` 但没跑过 `distill-dialogue` 时是静默降级。
- 只保留 `content` 非空的条目（235–238）。
- 语料 = `[tokenize_for_bm25(item["content"]) for item in self.items]`（240），再 `BM25Okapi(corpus)`（241），`self._bm25` 非空即视为可用；打印条数（242）。
- **索引只用 `content`**，`keywords` 不参与建索引，也不参与查询（见 §6）。

#### `is_empty`（244–246，`@property`）

- 返回 `self._bm25 is None`；全仓库**无调用点**（`grep is_empty` 只命中定义行），实际由 `build_context` 返回空串来表达「没注入」。

#### `search(query, top_k=3)`（248–258）

```python
scores = self._bm25.get_scores(tokenize_for_bm25(query))
ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
```

- 无索引返回 `[]`（249–250）。
- 全量打分后按分数降序取前 `top_k`，并**过滤 `score <= 0`**（254–256）；返回拷贝 `{**self.items[index], "score": float(...)}`（257），不修改原 `items`。
- `top_k` 没做上界裁剪，传 `top_k > len(items)` 时 `ranked[:top_k]` 自动截断，不报错。

#### `build_context(query, top_k=3, max_chars=1200)`（260–272）

- 无命中返回 `""`（262–263），调用方据此跳过注入（`src/finproof/qa/processor.py:186–188`）。
- 首行是固定免责声明：「以下是从历史问答中沉淀的知识（供参考，仍以检索到的财报原文为准）：」（264）。
- 每条渲染成 `- [keywords 用 / 连接，或 category] content`（267）——关键词是**展示用**，不是检索用。
- 预算判断 `if used + len(line) > max_chars: break`（268–269）：超预算就**整体停止**（不是跳过该条继续），`used` 只累加正文行、不含首行标题，所以最终字符串会略超 `max_chars`；`len()` 按字符计，不按 token 计。

### 2.8 `write_knowledge_markdown(knowledge_path, output_path=None)`（第 275–296 行）

- 读 JSON（278–279）；`output_path` 缺省时用 `knowledge_path.with_suffix(".md")`（280），即与 JSON 同目录同名。
- 头部三行来自 `metainfo`：生成时间、来源文件列表、`轮次 / 原始条目 / 合并后` 三个计数（283–285），全部带 `-` 兜底。
- 每条知识渲染为 `## {knowledge_type} · {category}`、正文、`置信度 / 频次`、`关键词`（287–294），字段缺失也只会显示 `None`/空，不抛异常。
- `write_text(..., encoding="utf-8")`（295），返回 `output_path`；CLI 拿到后直接 `click.echo`（`src/finproof/cli.py:158–160`）。

## 3. 数据流

```
data/stock_data/answers_*.json
  ├─ {"answers":[{question_text, value, references[]}], "details": …}
  └─ 或 [{…}]（裸 list）
            │  glob("answers_*.json")、排除 *_debug.json  (159)
            ▼
        _load_answers(68)
          ├─ 跳过：读不出 / 问题或答案空 / answer 以 N/A 开头
          ├─ answer 截断 1500 字          (95)
          └─ source = "answers_xxx.json#i" (97)
            ▼
        turns[]  ── max_turns 全局截断 (164–165)
            │
            ▼
  逐轮 extract_knowledge_from_turn(102) ── chat_json(_EXTRACT_SYSTEM)
            │        references 前 5 条拼成「sha1 第N页」
            ▼
        raw_items[]  （已剔除「需求/问题」与空内容，补 category/confidence/sources）
            │
            ├─ Counter((type, 前50字))  (194)
            ▼
        _merge_by_type(121)  按 type 分组；单条直通；多条每 25 条一次 LLM
            │        失败时回落原 batch (144)
            ▼
        merged[]  ← frequency 回填、sources 去重 (198–199)
            │
            ▼
        dialogue_knowledge.json {metainfo, knowledge[]}  (213–214)
            ├─ write_knowledge_markdown(275) → dialogue_knowledge.md
            │
            └─ DialogueKnowledgeStore(219)  → BM25Okapi(tokenize_for_bm25(content))
                     ├─ search(query, top_k=3)      score>0 的前 top_k
                     └─ build_context(query, 3, 1200)
                              ▼
                     "以下是从历史问答中沉淀的知识…" + 若干 "- [kw] content"
                              ▼
                     rag_context = knowledge_block + "\n\n" + 检索上下文
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 标准库 | `json`(18)、`os`(19)、`datetime`(21)、`pathlib.Path`(22) | `os` 只用于读 `DASHSCOPE_KNOWLEDGE_MODEL`（30） |
| 标准库 | `collections.Counter`(20) | 频次统计（194） |
| 标准库 | `typing.{Dict, Iterable, List, Optional}`(23) | 类型标注 |
| 标准库 | `glob`(17) | **未使用**——`distill_answers:159` 用的是 `Path.glob`，不是 `glob` 模块 |
| 第三方库 | `rank_bm25.BM25Okapi`(25) | 索引（241）、打分（251） |
| 项目内模块 | `llm.client.chat_json`(27) | 定义在 `src/finproof/llm/client.py:137–145`，返回 `Optional[dict]` |
| 项目内模块 | `indexing.tokenization.tokenize_for_bm25`(28) | 定义在 `src/finproof/indexing/tokenization.py:12–36`，CJK 重叠二元组分词；索引与查询必须同函数 |
| 环境变量 | `DASHSCOPE_KNOWLEDGE_MODEL`（可选） | 模块导入时读一次（30），默认 `qwen-plus` |
| 环境变量 | `DASHSCOPE_API_KEY`（间接，必须） | 缺失时 `src/finproof/llm/client.py` 的 `chat` 抛 `RuntimeError` |
| 常量 | `MAX_ANSWER_CHARS=1500`(31)、`SKIP_KNOWLEDGE_TYPES`(32)、`max_items_per_call=25`(121) | 前两个模块级，后者是函数默认参数 |
| 输入路径 | `answers_dir` + `pattern="answers_*.json"`(154) | CLI 默认 `data/stock_data`（`src/finproof/cli.py:146–149`），非递归 |
| 输出路径 | `Pipeline.paths.dialogue_knowledge_path` = `databases/knowledge/dialogue_knowledge.json`（`src/finproof/pipeline.py:55`） | Markdown 由 `with_suffix(".md")` 生成在同目录（280） |
| 消费方 | `src/finproof/qa/processor.py:7` 导入、`:43–46` 构造、`:184–188` 注入 | 开关是 `RunConfig.use_dialogue_knowledge`（`src/finproof/pipeline.py:66`） |

## 5. 调用关系

上游（谁调用它）：

离线侧——只有 `main.py` 的 `distill-dialogue` 命令：

- `src/finproof/cli.py:141` `@cli.command('distill-dialogue')`，选项 `--max-turns` / `--model` / `--answers-dir`（142–144），函数体 `src/finproof/cli.py:145–160`。
- `src/finproof/cli.py:147` 函数内延迟导入：`from knowledge import distillation as dd`。
- `src/finproof/cli.py:151–155` `dd.distill_answers(answers_dir=... , output_path=pipeline.paths.dialogue_knowledge_path, model=model, max_turns=max_turns)`——**没有传 `force`**。
- `src/finproof/cli.py:157` `dd.write_knowledge_markdown(pipeline.paths.dialogue_knowledge_path)`（`output_path` 省略 → 同目录 `.md`）。
- `src/finproof/cli.py:158–160` 打印合并条数、JSON 路径、Markdown 路径。

在线侧——`QuestionsProcessor` 构造与问答：

- `src/finproof/qa/processor.py:7` `from knowledge.distillation import DialogueKnowledgeStore`。
- `src/finproof/qa/processor.py:43–46` `DialogueKnowledgeStore(dialogue_knowledge_path) if use_dialogue_knowledge and dialogue_knowledge_path else None`——构造即读盘建索引。
- `src/finproof/qa/processor.py:184–188` 在 `rag_context` 构造完成后注入：`knowledge_block = self.dialogue_knowledge_store.build_context(question)`，非空才 `rag_context = f"{knowledge_block}\n\n{rag_context}"`，并打印注入字符数。
- 开关链路：`src/finproof/cli.py:123` `--dialogue-knowledge` → `src/finproof/cli.py:133` `replace(run_config, use_dialogue_knowledge=True)` → `src/finproof/pipeline.py:66` 字段 → `src/finproof/pipeline.py:559–560` / `591–592` 传给 `QuestionsProcessor(use_dialogue_knowledge=..., dialogue_knowledge_path=...)`。
- 路径来源：`src/finproof/pipeline.py:55` `self.dialogue_knowledge_path = self.knowledge_path / "dialogue_knowledge.json"`，`knowledge_path` 在 `src/finproof/pipeline.py:54`。

下游（它调用谁）：

- `llm.client.chat_json`：`src/finproof/knowledge/distillation.py:108–117`（抽取）、`:134–143`（合并）→ `src/finproof/llm/client.py:144` `chat(...)`、`:145` `extract_json_object(...)`。
- `indexing.tokenization.tokenize_for_bm25`：`:240`（建索引语料）、`:251`（查询）。
- `rank_bm25.BM25Okapi`：`:241` 构造、`:251` `get_scores(...)`。
- `json.load`（`:73`、`:234`、`:278`）、`json.dump`（`:213–214`）、`Path.mkdir`（`:212`）、`Path.with_suffix`（`:280`）、`Path.write_text`（`:295`）、`print`（`:75`、`:169`、`:175`、`:188`、`:215`、`:231`、`:242`）。
- 模块内部：`distill_answers`(148) → `_load_answers`(163) → `extract_knowledge_from_turn`(173) → `Counter`(194) → `_merge_by_type`(195) → `_normalize_content`(194、197)；`build_context`(260) → `search`(261) → `tokenize_for_bm25` + `get_scores`(251)。

## 6. 注意事项 / 坑

- **`force` 是个空参数**：`distill_answers` 签名里有 `force: bool = False`（153），函数体内从未读取；CLI 也没有暴露 `--force`（`src/finproof/cli.py:142–144`）。所以重跑永远整体重新抽取、直接覆盖 `dialogue_knowledge.json`（213–214），既不能跳过已处理轮次，也没有备份。
- **`metainfo.company_name` 硬编码**：`:203` 写死 `"中芯国际"`。换数据集（其它公司/多公司）时 JSON 与 Markdown 的元信息都会错，而且 `DialogueKnowledgeStore.company`（224）也没被 `_load` / `search` 使用，无法补救。
- **溯源信息在合并后丢失**：`_merge_by_type:144` 用 LLM 返回的 `merged_knowledge` 替换原 batch，而 LLM 输出结构（`_MERGE_SYSTEM:60–61`）不含 `sources`；只有「单条组直通」（130）才保留。实测落盘的 14 条**全部** `sources: []`，Markdown（287–294）也不渲染 sources，知识条目无法回指 `answers_*.json#N`。要修应在 `_merge_by_type` 里把 batch 的 sources 并集回填给合并结果。
- **`frequency` 口径不一致**：`_MERGE_SYSTEM:55` 要求「`frequency` 累加」，代码 `:198` 却是 `max(LLM 返回值, Counter 计数)`。实测 12 条 `frequency=1`、2 条 `frequency=3`，既不是累加也不是纯计数，跨条不可比。
- **BM25 索引不含 `keywords`**：语料只由 `content` 构建（240），查询也只与 `content` 匹配（251）——`keywords` 纯属展示（267）。抽取时精心给的 2~5 个关键词对召回零贡献，同义改写（「晶圆代工」vs「代工」）无法靠关键词兜住。
- **`score <= 0` 会吞掉整条命中**：`:255` 过滤非正分。`BM25Okapi` 的 IDF 在词出现在超过一半文档时为负，本库只有 14 条、「中芯国际」几乎条条都有，于是「中芯国际」这类短查询很可能所有分数 ≤ 0 → `search` 返回空 → `build_context` 返回 `""` → 注入被静默跳过（`src/finproof/qa/processor.py:186–188` 只在非空时注入，且不打日志）。
- **`build_context` 用 `break` 不是 `continue`**：`:268–269` 一旦某条超预算就停止后续所有条目，而不是跳过这一条；首行免责声明（264）不计入 `used`，所以实际输出略超 `max_chars`。预算按**字符**算，不是 token，中文 1 字≈1 token 时约等于 1200 token 的额外上下文。
- **N/A 判断会误杀**：`:91` `answer.upper().startswith("N/A")`——正常回答若以「N/A 表示不适用，本次……」开头会被整轮丢弃。更稳的做法是 `answer.strip().upper() in {"N/A","NA"}` 或长度阈值。
- **引用来源实际为空**：本项目 `answers_*.json` 的 `references` 形如 `{"pdf_sha1": "", "page_index": 0}`；`:106` 的 `ref.get('pdf_sha1', '-')` 对**空串**不生效（键存在），prompt 里只会出现「` 第1页`」，LLM 抽取时没有真实来源锚点，`confidence` 也就失去依据。
- **抽取是逐轮串行的**：`:172–177` 一轮一次 `chat_json`，没有并发、没有重试包装（重试在 `src/finproof/llm/client.py` 的 `chat` 内部）。5 轮 ≈ 5 次抽取 + 2 次合并 = 7 次调用；全量 19 个文件会线性变慢，中途任一次 API 异常（`RuntimeError`）直接中断，已抽的 `raw_items` 全部丢弃（无中间落盘）。
- **`max_turns` 是全局截断**：`:164–165` 在 `_load_answers` 汇总后 `turns[:max_turns]`，而 `turns` 按 `sorted(paths)` 的文件顺序拼接，所以只覆盖排序靠前的文件，不是「每个文件各 N 轮」。
- **`_debug` 过滤靠文件名子串**：`:159` `if "_debug" not in p.name`。命名一旦变化（如 `answers_x_debug2.json` 仍会被排除，但 `answers_debug_x.json` 也会），或把 debug 文件改成别的名字，就会被当正式输入读取（debug 文件含 `reasoning_process`，体积与字段都不同）。
- **现存产物与代码口径不符（数据问题，非代码 bug）**：`data/stock_data/databases/knowledge/dialogue_knowledge.json` 的 `metainfo` 是 `turns=5`、`raw_items=16`、`merged_items=14`，但 `source_files` 列了 19 个文件；按 `:205` 的逻辑它应由 `turns` 推导，5 轮不可能来自 19 个文件。说明该产物可能由更早一版代码（或手工补写元信息）生成，引用这些数字时要留意。
- **`import glob` 未使用**（`:17`）：文件里用的是 `Path.glob`（159），`glob` 模块没有任何引用。
- **`is_empty` 属性无调用者**（244–246）：死代码，判断「是否可用」实际靠 `build_context` 返回空串。
- **构造期同步 I/O**：`DialogueKnowledgeStore.__init__` 立即 `_load()`（227），`QuestionsProcessor` 每实例化一次就重读重索引一次；当前 14 条无感，知识库涨到数千条时会成为启动延迟。
- **Markdown 输出不校验空库**：`write_knowledge_markdown` 对 `knowledge: []` 只产出「头部 + 计数 0」，不会报错，容易被误认为沉淀成功。

## 7. 最小使用示例

命令行（先沉淀，再带开关问答）：

```bash
# 1) 从 data/stock_data/answers_*.json 蒸馏（先小样本试跑 5 轮）
python main.py distill-dialogue --max-turns 5 --model qwen-plus

# 2) 问答时把沉淀结果注入 rag_context
python main.py process-questions --config base --dialogue-knowledge
```

产物：

```
data/stock_data/databases/knowledge/dialogue_knowledge.json   # 机读
data/stock_data/databases/knowledge/dialogue_knowledge.md     # 人读
```

只做离线的库调用：

```python
from pathlib import Path
from finproof.knowledge.distillation import distill_answers, write_knowledge_markdown

out = Path("data/stock_data/databases/knowledge/dialogue_knowledge.json")
result = distill_answers(
    answers_dir=Path("data/stock_data"),
    output_path=out,
    model="qwen-plus",
    max_turns=5,          # 注意是全局前 5 轮
)
print(result["metainfo"])          # turns / raw_items / merged_items
md = write_knowledge_markdown(out) # → dialogue_knowledge.md
print(md)
```

只做在线检索（验证某条问题能否命中沉淀知识）：

```python
from pathlib import Path
from finproof.knowledge.distillation import DialogueKnowledgeStore

store = DialogueKnowledgeStore(Path("data/stock_data/databases/knowledge/dialogue_knowledge.json"))
print(store.is_empty)                                    # False 表示索引可用

hits = store.search("中芯国际在晶圆制造行业中的地位如何？", top_k=3)
for h in hits:
    print(round(h["score"], 3), h["content"])

print(store.build_context("中芯国际在晶圆制造行业中的地位如何？", top_k=3, max_chars=1200))
# → "以下是从历史问答中沉淀的知识（供参考，仍以检索到的财报原文为准）：\n- [中芯国际/晶圆代工/行业地位/中国大陆] 中芯国际是世界领先的……"
```
