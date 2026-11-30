# doc2query.py 分析报告

> 面向：要理解「分块 JSON → 每个 chunk 生成提问 → BM25 增强索引」这条 Doc2Query 链路、并要安全重跑批量生成任务的开发者。
> 覆盖：`src/finproof/chunking/doc2query.py`（196 行）及其上下游 `src/finproof/llm/client.py`、`src/finproof/indexing/ingestion.py`、`src/finproof/retrieval/hybrid.py`、`main.py`。
> 最后更新：2026-11-30

## 0. 一句话定位

给 `chunked_reports/*.json` 里的每个 chunk 用 qwen 生成若干「投资者会问、且该段正文能回答」的问题，
就地写回 `generated_questions` 字段，供 BM25 建「原文 + 问题」增强索引（索引文档数与 chunk 数严格 1:1）。

```
data/stock_data/databases/chunked_reports/*.json
      │  report["content"]["chunks"][i] = {page, lines, text, generated_questions?}
      ▼
augment_reports_dir(reports_dir, force, only_file, max_chunks, ...)   (137–196)
      ├─① 逐份读 JSON，取 content.chunks (167–169)；force 时先 pop 本次要重跑 chunk 的旧问题 (180–182)
      ├─② max_chunks 截断（全局限流） (172–178)
      ▼
Doc2QueryGenerator.generate_for_chunks(chunks, progress=True)         (111–134)
      ├─③ 过滤已有 generated_questions 的 chunk（断点续跑） (116)
      ├─④ 按 chunks_per_call=5 分批 → generate_for_batch (120–121)
      │      ├─ _build_messages：每个 chunk 截断 1200 字 + `[i] 来源：xx 第N页` 头 (78–90)
      │      ├─ chat_json(messages) → src/finproof/llm/client.py (95)
      │      └─ 按 chunk_index 回填，越界/非法下标静默丢弃 (99–109)
      ├─⑤ 写回 chunk["generated_questions"] (127)
      ▼
json.dump(report, 同一个文件, ensure_ascii=False, indent=2)           (187–192)
      ▼
src/finproof/indexing/ingestion.py:115  build_augmented_text(chunk) = 原文 + "\n\n相关问题：" + "；".join(问题)
      ▼
bm25_dbs/{公司}_aug.pkl ──► src/finproof/retrieval/hybrid.py:67,372 BM25Retriever(index_variant="augmented")
```

## 1. 模块职责

- **是什么**：Doc2Query 数据增强的生成端。负责「拼 prompt → 调 LLM 批量生成问题 → 回填 chunk 字段 → 写回 JSON」，
  附带一个纯函数 `build_augmented_text`（建索引时把原文与问题拼成一段文本），以及断点续跑与 `max_chunks` 试跑限流。
- **不是什么**：**不建索引**（`src/finproof/indexing/ingestion.py:100` 的 `BM25Ingestor.process_reports` 负责）、**不做分词**
  （切词在 `src/finproof/indexing/tokenization.py:12` 的 `tokenize_for_bm25`，本模块只在 docstring 里解释为何不引 jieba）、
  **不改 chunk 的 `text`/`page`/`lines`**、不写向量库、不校验问题质量（质量评估是 `src/finproof/knowledge/health.py`）、
  也不维护「已处理」状态位（只靠 `generated_questions` 是否为空判断）。

对外符号清单：

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_NUM_QUESTIONS` | 26 | 每个 chunk 默认生成的问题数，值 `5` |
| `DEFAULT_CHUNKS_PER_CALL` | 28 | 单次 LLM 请求塞几个 chunk，值 `5` |
| `MAX_CHUNK_CHARS` | 29 | 送模型前单个 chunk 的截断长度，值 `1200` |
| `SYSTEM_PROMPT` | 31–43 | 问题扩写 system prompt 模板（含 `{num_questions}` 与 `{{...}}` 转义） |
| `USER_PROMPT` | 45–47 | user 消息模板（`{chunks}` 占位） |
| `build_augmented_text` | 50–62 | 把原文与已生成问题拼成建索引用文本 |
| `Doc2QueryGenerator` | 65–134 | 生成器：拼 messages、分批生成、就地回填 |
| `augment_reports_dir` | 137–196 | 目录级批量处理 + 断点续跑 + 写回 |

## 2. 关键类与函数详解

### 2.1 `build_augmented_text(chunk: Dict) -> str`（第 50–62 行）

```python
def build_augmented_text(chunk: Dict) -> str:
```

- **作用**：增强索引的**唯一文本拼接口径**，被建索引侧（`src/finproof/indexing/ingestion.py:115`）调用；生成侧本身不调用它。
- **输入**：chunk dict，读两个键：`text`（默认 `""`）与 `generated_questions`（默认 `[]`）。
- **输出**：无问题 → 原样返回 `text`；有问题 → `f"{text}\n\n相关问题：{joined}"`，`joined` 用全角分号 `；` 连接（`:59`、`:62`）。
- **关键实现要点**：
  - `src/finproof/chunking/doc2query.py:55` `chunk.get("text", "") or ""` 同时兜住「键缺失」与「值为 None」。
  - `src/finproof/chunking/doc2query.py:57–58` 无问题（`[]` 或 `None`）直接退回原文——保证「增强索引」与「普通索引」的文档集合可以互换，
    只是文本不同。
  - `src/finproof/chunking/doc2query.py:59` `str(q).strip()` 过滤空串与纯空白；`if str(q).strip()` 对非字符串元素先转字符串再判空。
  - `src/finproof/chunking/doc2query.py:60–61` 全部问题都是空白时也不拼前缀，避免产生 `"...\n\n相关问题："` 这种悬空前缀。
- **格式契约**：前缀固定为 `"\n\n相关问题："`，分隔符固定为 `；`。改动这个格式会让已建好的 `_aug.pkl` 与
  重建后的索引不一致（BM25 词表/长度归一化都会变），但不会报错。

### 2.2 `Doc2QueryGenerator`（第 65–134 行）

```python
class Doc2QueryGenerator:
    def __init__(
        self,
        model: Optional[str] = None,
        num_questions: int = DEFAULT_NUM_QUESTIONS,
        chunks_per_call: int = DEFAULT_CHUNKS_PER_CALL,
    ):
```

| 参数 | 默认值 | 用途 |
|---|---|---|
| `model` | `None` | 透传给 `chat_json`；`None` 时由 `src/finproof/llm/client.py:100` 决议（`qwen-plus`） |
| `num_questions` | `5` | 写进 system prompt 的问题数，同时用作回填时的截断上限（`:108`） |
| `chunks_per_call` | `5` | 单请求 chunk 数；`src/finproof/chunking/doc2query.py:76` 用 `max(1, ...)` 兜底 0/负数 |

- `src/finproof/chunking/doc2query.py:74–76` 三个属性直接保存，**只有 `chunks_per_call` 做了下限保护**，`num_questions` 不校验。

#### 2.2.1 `_build_messages(batch: Sequence[Dict]) -> List[Dict[str, str]]`（78–90）

```python
def _build_messages(self, batch: Sequence[Dict]) -> List[Dict[str, str]]:
```

- **作用**：把一批 chunk 拼成一条 system + 一条 user 消息。
- **关键实现要点**：
  - `src/finproof/chunking/doc2query.py:81` 每个 chunk 的正文截断到 `MAX_CHUNK_CHARS`（1200 字符）——**只影响 prompt，不影响写回的 chunk**。
  - `src/finproof/chunking/doc2query.py:82–83` 取 `file_name` 与 `page` 作为来源标注，用于让模型带上公司名与年份口径。
  - `src/finproof/chunking/doc2query.py:84` 头部格式 `` f"[{local_index}] 来源：{source} 第{page}页" ``；
    `local_index` 是**批内下标**（`enumerate(batch)`），不是全局 chunk 下标，与 `generate_for_batch` 的回填下标一致。
  - `src/finproof/chunking/doc2query.py:86` `SYSTEM_PROMPT.format(num_questions=self.num_questions)`；模板里的 JSON 示例用双花括号转义（`:42`）。
  - `src/finproof/chunking/doc2query.py:89` 块与块之间用 `"\n\n"` 连接。
- **输出**：`[{"role": "system", ...}, {"role": "user", ...}]`，可直接喂给 `chat_json`。

#### 2.2.2 `generate_for_batch(batch: Sequence[Dict]) -> List[List[str]]`（92–109）

```python
def generate_for_batch(self, batch: Sequence[Dict]) -> List[List[str]]:
```

- **作用**：一次 LLM 调用处理一批 chunk，返回**与 `batch` 等长**的问题列表；任何位置失败都退化为空列表（不抛错）。
- **关键实现要点**：
  - `src/finproof/chunking/doc2query.py:94–95` 组 messages → `chat_json(messages, model=self.model)`（固定 `temperature` 默认 0.3）。
  - `src/finproof/chunking/doc2query.py:96` 先构造 `[[] for _ in batch]`，**保证返回长度恒定**，调用方可以安全 `zip`。
  - `src/finproof/chunking/doc2query.py:97–98` `payload` 为 `None`（模型没输出 JSON / 解析失败）时整批返回空。
  - `src/finproof/chunking/doc2query.py:99` `payload.get("results", []) or []` 兜住 `results: null`。
  - `src/finproof/chunking/doc2query.py:100–103` `chunk_index` 转 `int`；`None`/字符串非数字（`TypeError`/`ValueError`）直接跳过该条。
  - `src/finproof/chunking/doc2query.py:104–105` `0 <= index < len(batch)` 范围校验，越界丢弃（模型串到别的批不会污染本批）。
  - `src/finproof/chunking/doc2query.py:106–108` `questions` 强制转 `str` 并 `strip` 过滤空项，再 `[: self.num_questions]` 截断到目标条数。
- **注意**：同一批内模型可能把 A chunk 的问题写到 B 的 `chunk_index` 上，代码只能校验「下标合法」，无法校验语义归属。

#### 2.2.3 `generate_for_chunks(chunks: Sequence[Dict], progress: bool = True) -> int`（111–134）

```python
def generate_for_chunks(self, chunks: Sequence[Dict], progress: bool = True) -> int:
```

- **作用**：就地给 `chunks` 写入 `generated_questions`，返回**本次实际生成成功的 chunk 数**。
- **关键实现要点**：
  - `src/finproof/chunking/doc2query.py:116` `pending = [chunk for chunk in chunks if not chunk.get("generated_questions")]`——
    **断点续跑的唯一判据**：字段缺失、`None`、`[]` 都算「未生成」，会重新生成。
  - `src/finproof/chunking/doc2query.py:117–118` 全都有问题 → 直接返回 0，一次 API 都不调。
  - `src/finproof/chunking/doc2query.py:120–121` `range(0, len(pending), self.chunks_per_call)` 分批，批内切片。
  - `src/finproof/chunking/doc2query.py:123–126` `zip(batch, questions_per_chunk)` 一一对应；**只有非空结果才写入字段**，
    因此生成失败的 chunk 不会留下 `generated_questions: []`，下次运行仍会被当作 pending 重试。
  - `src/finproof/chunking/doc2query.py:127–129` `progress=True` 时每批打印一次；
    `done = min(start + chunks_per_call, len(pending))` 是**批边界**而不是「成功条数」，与累计成功数 `generated` 可能不等。
- **输入可变性**：`chunks` 是 `List[Dict]` 的引用集合，函数直接改元素，**不返回新列表**——调用方必须把原始
  `report["content"]["chunks"]` 传进来才能生效（`augment_reports_dir:185` 正是这么做的）。

### 2.3 `augment_reports_dir(...) -> Dict[str, int]`（第 137–196 行）

```python
def augment_reports_dir(
    reports_dir: Path,
    force: bool = False,
    only_file: Optional[str] = None,
    max_chunks: Optional[int] = None,
    num_questions: int = DEFAULT_NUM_QUESTIONS,
    chunks_per_call: int = DEFAULT_CHUNKS_PER_CALL,
    model: Optional[str] = None,
) -> Dict[str, int]:
```

| 参数 | 默认值 | 行为 |
|---|---|---|
| `reports_dir` | — | 分块报告目录，`Path` 包装；不存在抛 `FileNotFoundError`（`:155–156`） |
| `force` | `False` | 只清掉**本次要重跑的那些 chunk**（`chunks_to_process`）的 `generated_questions`，再交给生成（`:180–182`） |
| `only_file` | `None` | 文件名**子串**匹配，命中才处理（`:165`） |
| `max_chunks` | `None` | 跨文件的全局 chunk 上限，递减 `remaining`（`:172–178`） |
| `num_questions` / `chunks_per_call` / `model` | 见上 | 原样透传给 `Doc2QueryGenerator`（`:158–160`） |

- **作用**：遍历目录下所有 `*.json`，逐份生成并就地写回，返回 `{报告文件名: 本次生成成功的 chunk 数}`。
- **关键实现要点**：
  - `src/finproof/chunking/doc2query.py:164` `sorted(reports_dir.glob("*.json"))`——**只扫一层**，不递归；排序保证多次运行顺序稳定。
  - `src/finproof/chunking/doc2query.py:167–169` 读 JSON，取 `report["content"]["chunks"]`；结构不符（缺 `content`/`chunks`）得到 `[]` 并跳过该文件（`170–171`）。
  - `src/finproof/chunking/doc2query.py:180–182` `force` 只清 `chunks_to_process`（切片之后），与 `max_chunks` 组合不会误删上限之外 chunk 的旧问题（见 §6）。
  - `src/finproof/chunking/doc2query.py:172–178` `remaining` 先减后判：`chunks_to_process = chunks[:remaining]`，
    若切出空列表则 `break`（`:177–178`），避免继续空转。
  - `src/finproof/chunking/doc2query.py:184–185` 每份文件先打印一行再调 `generate_for_chunks`（默认 `progress=True`）。
  - `src/finproof/chunking/doc2query.py:186` `stats[report_path.name] = generated`——**含 0 值条目**，调用方求和时无影响，但条目数不代表「有产出」。
  - `src/finproof/chunking/doc2query.py:187–192` `if generated:` 才写回；先写 `*.json.tmp` 再 `os.replace` 原子替换，
    写回用 `json.dump(..., ensure_ascii=False, indent=2)`，`generated_questions` 作为 chunk dict 的新键追加在末尾。
  - `src/finproof/chunking/doc2query.py:193–194` 达到 `max_chunks` 上限即 `break`，不会继续检查后续文件。

## 3. 数据流

```
data/stock_data/databases/chunked_reports/*.json     （pipeline.py:39 documents_dir）
        │  结构：{metainfo:{sha1, company_name, file_name}, content:{chunks:[...], pages:[...]}}
        ▼
augment_reports_dir(137)
        │  for report_path in sorted(glob("*.json"))                      :164
        │    ├─ only_file 子串过滤                                        :165
        │    ├─ json.load                                                 :167–168
        │    ├─ chunks = report["content"]["chunks"]                      :169
        │    ├─ force → pop("generated_questions") for chunks_to_process  :180–182
        │    └─ max_chunks → chunks[:remaining]                           :172–178
        ▼
Doc2QueryGenerator.generate_for_chunks(111)
        │  pending = 无 generated_questions 的 chunk                      :116
        │  for batch in 每 5 个 pending:                                  :120–121
        │      _build_messages(batch)                                     :78–90
        │         ├─ chunk["text"][:1200]                                 :81
        │         └─ "[i] 来源：{file_name} 第{page}页"                    :82–84
        │      chat_json(messages, model)  ──► src/finproof/llm/client.py:137       :95
        │      payload["results"][*].{chunk_index, questions}             :99–108
        │      chunk["generated_questions"] = cleaned[:num_questions]     :127
        ▼
同一份 JSON 就地覆盖（若该文件本次 generated > 0）                          :187–192
        ▼
src/finproof/indexing/ingestion.py:100 BM25Ingestor.process_reports(use_generated_questions=True)
        ├─ _merge_company_chunks 保留 generated_questions                  ingestion.py:62
        └─ text_chunks = [build_augmented_text(chunk)]                    ingestion.py:115
        ▼
data/stock_data/databases/bm25_dbs/{company}_aug.pkl                        ingestion.py:119–120
        ▼
src/finproof/retrieval/hybrid.py:67 _index_path() 追加 "_aug" 后缀
src/finproof/retrieval/hybrid.py:372 HybridRetriever(use_doc2query=True) → index_variant="augmented"
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 项目内模块 | `llm.client.chat_json` | `src/finproof/chunking/doc2query.py:24` 唯一 import；间接依赖 `chat`（`src/finproof/llm/client.py:85`）与 dashscope |
| 三方库（间接） | `dashscope==1.27.7` | 本模块不直接 import；由 `src/finproof/llm/client.py:93` 函数内导入，`requirements.txt:38` 钉版 |
| 标准库 | `json`(19)、`os`(20)、`pathlib.Path`(21)、`typing.{Dict,List,Optional,Sequence}`(22) | `os` 仅用于 `os.replace` 原子替换；本模块不做时间与正则 |
| 环境变量（间接） | `DASHSCOPE_API_KEY` | 必需，`src/finproof/llm/client.py:96` 读取；缺失时第一条 `chat` 就抛 `RuntimeError` |
| 环境变量（间接） | `DASHSCOPE_CHAT_MODEL` | 可选，`src/finproof/llm/client.py:100` 读取；被 `--model` 显式传参覆盖 |
| 模块级常量 | `DEFAULT_NUM_QUESTIONS=5` / `DEFAULT_CHUNKS_PER_CALL=5` / `MAX_CHUNK_CHARS=1200` | `src/finproof/chunking/doc2query.py:26`、`:28`、`:29` |
| 模块级常量 | `SYSTEM_PROMPT`（31–43）/ `USER_PROMPT`（45–47） | prompt 与代码同文件，改 prompt 即改行为 |
| 输入路径 | `data/stock_data/databases/chunked_reports/*.json` | 由 `src/finproof/pipeline.py:39` 的 `PipelinePaths.documents_dir` 定义；`src/finproof/cli.py:85` 传入 |
| 输出路径 | **同一批 JSON**（就地覆盖 `generated_questions`） | `src/finproof/chunking/doc2query.py:187–192`；无独立输出目录、无备份文件 |
| 下游产物 | `data/stock_data/databases/bm25_dbs/{company}_aug.pkl` | `src/finproof/indexing/ingestion.py:119–120`；本模块**不生成**，需另跑 build-bm25/process-reports |
| CLI 入口 | `python main.py doc2query` | `src/finproof/cli.py:75–100`，参数名见 §7 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/cli.py:8` `from chunking.doc2query import augment_reports_dir`——**全仓唯一的 `augment_reports_dir` 调用方**
- `src/finproof/cli.py:75–101` `doc2query` 命令：`src/finproof/cli.py:85` `reports_dir = pipeline.paths.documents_dir`（即 `chunked_reports`）；
  `src/finproof/cli.py:92–98` 传 `force` / `only_file` / `max_chunks` / `num_questions` / `chunks_per_call` / `model`；
  `src/finproof/cli.py:100–101` 用 `sum(stats.values())` 汇总并打印
- `src/finproof/cli.py:86–87` 目录不存在时先抛 `click.ClickException`，因此 `augment_reports_dir:155–156` 的 `FileNotFoundError` 在 CLI 路径下走不到
- `src/finproof/indexing/ingestion.py:13` `from chunking.doc2query import build_augmented_text` →
  `src/finproof/indexing/ingestion.py:115` `text_chunks = [build_augmented_text(chunk) for chunk in merged_chunks]`（仅 `use_generated_questions=True` 分支）
- `src/finproof/pipeline.py:199–211` `create_bm25_db` → `src/finproof/pipeline.py:209` `process_reports(..., use_generated_questions=use_generated_questions)`；
  三个触发点：`src/finproof/pipeline.py:438`（`process_parsed_reports`）、`src/finproof/pipeline.py:495`（`_build_databases` 的 `bm25_dbs`）、
  `src/finproof/pipeline.py:539`（`_bm25_is_stale()` 时补建）
- `src/finproof/cli.py:193–202` `build-bm25 --doc2query` → `replace(..., use_doc2query=doc2query)`（`src/finproof/cli.py:199`）→ `pipeline._build_databases(only=['bm25_dbs'])`（`src/finproof/cli.py:202`）
- 检索侧**不 import 本模块**，只读产物：`src/finproof/retrieval/hybrid.py:67` `suffix = "_aug" if self.index_variant == "augmented"`、
  `src/finproof/retrieval/hybrid.py:372` `index_variant="augmented" if use_doc2query else "content"`
- `Doc2QueryGenerator` 无外部调用者，只在 `src/finproof/chunking/doc2query.py:158` 被 `augment_reports_dir` 实例化

下游（它调用谁）：

- `src/finproof/llm/client.py:137` `chat_json(messages, model=...)`（`src/finproof/chunking/doc2query.py:95`）→ 内部 `src/finproof/llm/client.py:85` `chat` → `dashscope.Generation.call`（`src/finproof/llm/client.py:105`）
- `json.load(handle)`（`:167`）、`json.dump(report, handle, ensure_ascii=False, indent=2)`（`:191`）、`os.replace(tmp_path, report_path)`（`:192`）
- `Path.glob("*.json")`（`:164`）、`Path.exists()`（`:155`）、`Path.name`（`:165`、`:186`）
- `print`（`:133` 进度、`:184` 文件头）

内部调用链：

```
src/finproof/cli.py:92 ─► augment_reports_dir (137)
                    ├─► Doc2QueryGenerator(...)          :158
                    ├─► generate_for_chunks (111)         :185
                    │        └─► generate_for_batch (92)  :123
                    │                 ├─► _build_messages (78)  :94
                    │                 └─► chat_json (llm/client.py:137)  :95
                    └─► json.dump（就地写回）              :191

ingestion.py:115 ─► build_augmented_text (50) ─► BM25Ingestor.create_bm25_index (ingestion.py:95)
```

## 6. 注意事项 / 坑

- **`force=True` 与 `max_chunks` 组合曾会永久丢数据（已修复）**：旧实现对**整份文件的所有 chunk** `pop("generated_questions")`，
  再只把前 `remaining` 个放进 `chunks_to_process`，却把**整份 report** 写回——超出 `max_chunks` 的 chunk 旧问题被删掉、
  又没有重新生成。现在的顺序是「先切片 → 只清理 `chunks_to_process` → 写回」；实测对一份 5 chunk 的报告跑
  `force=True, max_chunks=2`：前 2 个被重写，第 3–5 个仍保留原有的 5 个问题。
- **写回已改为原子操作**：先写 `report_path.with_suffix(".json.tmp")` 再 `os.replace`，进程在 dump 中途被 Ctrl-C / OOM
  杀掉不会留下半截 JSON（这份 JSON 同时是分块、向量化、BM25 的输入源，损坏后整条链路都要重跑）。
  当前仓库已完成全量生成：9 份报告 **377 个 chunk 全部带 `generated_questions`**，`中芯国际_aug.pkl` 由
  `python main.py build-bm25 --doc2query` 重建。
- `src/finproof/chunking/doc2query.py:84` `page` 可能为 `None`：头部会拼成 `第None页`。当前 `chunked_reports` 的 chunk 都带 `page`
  （`content.chunks[i] = {page, lines, text, generated_questions?}`），但代码不校验，换分块实现后容易踩到。
- `src/finproof/chunking/doc2query.py:81` `MAX_CHUNK_CHARS=1200` **只截 prompt、不截写回文本**：长 chunk 的后半段不会产生任何问题，
  而 `build_augmented_text` 仍会把完整原文拼进去；即「原文全量 + 前半段视角的问题」这种不对称。
- `src/finproof/chunking/doc2query.py:97–108` **失败全静默**：`payload` 为 `None`、`chunk_index` 非法、`results` 缺失都只是让对应位置留空，
  不抛异常、不重试、不打 warning。批量跑 377 个 chunk 时，唯一信号是 `stats` 里的数字偏小与 `:133` 的「累计生成 N 个」。
- `src/finproof/chunking/doc2query.py:116` **断点续跑的判据是「字段非空」**：`generated_questions: []` 与「没生成过」不可区分，
  因此模型稳定地对某些 chunk 返回空时，这些 chunk 每次重跑都会被再调一遍 API，且永远不会被标记为「已尝试」。
- `src/finproof/chunking/doc2query.py:75` / `:108` `num_questions` **无上下界校验**：`--num-questions 0` 时 `questions[:0]` 恒为 `[]`，
  但每一批仍然照常发请求（白烧配额）；负数同理。`chunks_per_call` 至少有 `:76` 的 `max(1, ...)` 兜底。
- `src/finproof/chunking/doc2query.py:76` / `:120` 单请求文本量约 `chunks_per_call × MAX_CHUNK_CHARS = 5 × 1200 = 6000` 字符，
  再叠加 system prompt；调大 `--chunks-per-call` 时没有长度保护，可能超模型上下文或明显拉高延迟。
- `src/finproof/chunking/doc2query.py:101–105` 只能校验 `chunk_index` 的类型与范围，**不能校验语义归属**：一批 5 个 chunk 时，
  模型把第 2 段的问题写到第 3 段的下标上，代码会照单全收，问题与原文错配后 `build_augmented_text` 会把错配也建进索引。
- `src/finproof/chunking/doc2query.py:62` 固定前缀 `"\n\n相关问题："` 会被 `src/finproof/indexing/tokenization.py:12–36` 的 CJK 二元切分切成
  `相关` / `关问` / `问题` 等 token，并出现在**每一篇**增强文档里：这些 token 的 IDF 被拉低（几乎无害），
  但每篇文档长度都被加了固定量，BM25 的长度归一化会对所有增强文档产生系统性偏移。改动前缀（或分隔符 `；`）
  会让新旧 `_aug.pkl` 不可比，必须整体重建索引。
- `src/finproof/chunking/doc2query.py:156` 目录不存在抛 `FileNotFoundError`；但**空目录**（或全是无 chunk 的文件）返回 `{}` 且不报错，
  CLI 会打印「0 份报告，共为 0 个 chunk 生成问题」——排查时容易误判为「跑过了」。
- `src/finproof/chunking/doc2query.py:165` `only_file` 是**子串**匹配文件名：`--file 中芯国际` 会同时命中多份含该词的研究报告，
  不是精确匹配。
- `src/finproof/chunking/doc2query.py:186` `stats` 里保留 0 值条目（文件被访问但一个都没生成），`src/finproof/cli.py:100` 的 `len(stats)`
  统计的是「被处理过的文件数」，不是「有产出的文件数」。
- 本模块**只改 JSON、不建索引**：跑完 `doc2query` 后必须执行 `python main.py build-bm25 --doc2query`
  （`src/finproof/cli.py:193–202`）或带 `--doc2query` 的 `process-reports`（`src/finproof/cli.py:103–116`）才会生成 `{公司}_aug.pkl`；
  否则 `src/finproof/retrieval/hybrid.py:67` 找不到 `_aug.pkl`（当前仓库 `bm25_dbs/` 只有 `中芯国际.pkl`，**尚无任何 `_aug.pkl`**）。
  另外 `src/finproof/pipeline.py:497` 的 `_bm25_is_stale()`（`src/finproof/pipeline.py:537` 处调用）只看 `bm25_dbs` 与 `chunked_reports` 的 mtime，
  重跑 doc2query 改了 JSON 后确实会触发补建，但只补 `use_doc2query` 为真的配置。
- 全程**串行、无并发**：一份报告内按批顺序调用，377 个 chunk 约需 76 次请求；单次失败不重试，也没有断点日志。
- `src/finproof/chunking/doc2query.py:191` 写回时 `generated_questions` 作为新键**追加在 chunk dict 末尾**，`indent=2` 也会重排缩进；
  文件字节会变化（`text_splitter` 侧的 mtime 缓存 / 增量判断会被触发），这是预期但需知悉的副作用。

## 7. 最小使用示例

试跑（只处理 5 个 chunk，验证 prompt 与产出质量）：

```bash
cd /home/fcnd007/project/finproof
python main.py doc2query --max-chunks 5
# → [Doc2Query] 【上海证券】...json（5 个 chunk）
#   Doc2Query 进度：5/5 个 chunk，累计生成 5 个
```

单份报告强制重生成（**不要**同时加 `--max-chunks`，见 §6 第一条）：

```bash
python main.py doc2query --file 中芯国际 --force --num-questions 5 --chunks-per-call 5
```

常规全量 + 重建增强索引 + 用增强索引检索：

```bash
python main.py doc2query                       # 断点续跑，跳过已有 generated_questions 的 chunk
python main.py build-bm25 --doc2query          # 生成 data/stock_data/databases/bm25_dbs/{公司}_aug.pkl
python main.py process-questions --doc2query   # HybridRetriever 走 index_variant="augmented"
```

库调用（不经过 CLI，便于在脚本里只处理一个目录/只跑一次）：

```python
from pathlib import Path
from finproof.chunking.doc2query import augment_reports_dir, build_augmented_text

stats = augment_reports_dir(
    Path("data/stock_data/databases/chunked_reports"),
    only_file="中芯国际",
    max_chunks=10,
    num_questions=5,
    chunks_per_call=5,
)
print(stats)   # {'【上海证券】中芯国际深度研究报告：....json': 10}

print(build_augmented_text({
    "text": "2024年营业收入578.2亿元，同比增长27.7%。",
    "generated_questions": ["中芯国际2024年营业收入是多少？", "营收同比增速多少？"],
}))
# 2024年营业收入578.2亿元，同比增长27.7%。
#
# 相关问题：中芯国际2024年营业收入是多少？；营收同比增速多少？
```

单独重拼增强文本（不重新生成，用于校验索引侧口径）：

```python
import json
from finproof.chunking.doc2query import build_augmented_text

report = json.load(open("data/stock_data/databases/chunked_reports/"
                        "【上海证券】中芯国际深度研究报告：晶圆制造龙头，领航国产芯片新征程.json", encoding="utf-8"))
chunk = next(c for c in report["content"]["chunks"] if c.get("generated_questions"))
print(build_augmented_text(chunk)[:400])
```
