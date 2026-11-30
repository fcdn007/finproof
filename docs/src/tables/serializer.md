# serializer.py 分析报告

> 面向：需要理解「已解析报告的表格 → LLM 结构化成上下文自洽信息块」这一段、并要排查 OpenAI 结构化输出、并发写回、序列化 Schema 问题的开发者。
> 覆盖：`src/finproof/tables/serializer.py`（338 行），即表格序列化层（`gpt-4o-mini` + 异步批处理）。
> 最后更新：2026-11-30

## 0. 一句话定位

从 `01_parsed_reports/*.json` 读出每张表格的 `html` 及其同页前后文本作为上下文，调用 `gpt-4o-mini`
按 `TableSerialization.TableBlocksCollection` Schema 把表格拆成「上下文独立的信息块」，把结果以
`{"information_blocks": [...], ...}` 的形式**原地写回**同一份 JSON 的 `tables[].serialized`；
是文本分块（`src/finproof/chunking/splitter.py`）与表格文本渲染（`src/finproof/parsing/parsed_merger.py`）的**上游生产者**。

```
debug_data/01_parsed_reports/*.json （tables[]: {table_id, page, html, markdown, bbox}）
          │
          ▼
TableSerializer.process_directory_parallel (256–303)   ← ThreadPoolExecutor(max_workers)
   │  glob("*.json") (265)
   ▼
TableSerializer.process_file (221–254)   ← 每个文件一个线程，内部新建 asyncio 事件循环
   │  json.load (223–224)
   ▼
TableSerializer.async_serialize_tables (164–219)   ← async，逐表构造 query
   │   ├─ _get_table_context (51–106)   同页前后各最多 3 块文本
   │   ├─ table_info["html"] (180)      表本体
   │   ▼
   │  AsyncOpenaiProcessor.process_structured_ouputs_requests (src/finproof/llm/api.py:534–671)
   │     model='gpt-4o-mini' (193)，response_format=TableBlocksCollection (197)，
   │     preserve_requests=False / preserve_results=False (198–199)
   │     → temp/async_llm_requests_{thread_id}.jsonl → …results_{thread_id}.jsonl → 删除 (241–242)
   ▼
results[] ──zip(table_indices, results) (206)──► table["serialized"] = result["answer"] (213)
   ▼
json.dump(indent=2, ensure_ascii=False) 回写同一路径 (246–247)
   ▼
debug_data/01_parsed_reports/*.json（新增 tables[].serialized）
   ▼
src/finproof/parsing/parsed_merger.py:391 _get_serialized_table_text（消费 information_blocks）
src/finproof/chunking/splitter.py:12 _get_serialized_tables_by_page（按页产出 serialized_table 分块）
```

## 1. 模块职责

- **是什么**：LLM 表格序列化层。负责表格上下文抽取（同页相邻块）、提示词拼装、结构化输出请求
  （同步单条 / 异步批量两条路径）、结果写回 `tables[].serialized`、目录级多线程调度与进度条、
  以及日志到 `tqdm.write` 的转发。
- **不是什么**：不做 PDF 解析与表格 HTML 生成（`src/finproof/parsing/docling_parser.py` 的 `assemble_tables` 产出 `html`/`markdown`）；
  不做文本分块（`src/finproof/chunking/splitter.py`）；不做 markdown 规整（`src/finproof/parsing/parsed_merger.py`）；
  不做向量化与检索（`src/finproof/indexing/ingestion.py`、`src/finproof/retrieval/hybrid.py`）；不自己实现 API 重试/限流
  （复用 `src/finproof/llm/api.py` 的 `process_api_requests_from_file`）。
- **关键前提**：只处理 `json_report["tables"]` 中的 `html` 字段，因此依赖上游已按 `assemble_tables` 写出 `html`；
  若 `tables` 里缺 `html` 键会直接 `KeyError`（`src/finproof/tables/serializer.py:143`）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `message_queue` | 18 | 模块级变量 | 线程安全队列，中转日志文本给主线程的 `tqdm.write` |
| `TqdmLoggingHandler` | 20–26 | 类 | 把 `logging` 记录塞进 `message_queue`，避免与进度条抢占 stderr |
| `process_messages` | 28–31 | 模块级函数 | 主线程排空 `message_queue` 并 `tqdm.write` |
| `TableSerializer` | 34–303 | 类 | 序列化器：上下文抽取、LLM 调用、写回、并发调度 |
| `TableSerialization` | 306–338 | 类（容器） | 提示词与结构化输出 Schema 的命名空间 |

## 2. 关键类与函数详解

### 2.1 日志桥接：`TqdmLoggingHandler`（20–26）与 `process_messages`（28–31）

- `src/finproof/tables/serializer.py:24` handler 不直接写流，而是 `message_queue.put((record.levelno, msg))`；
  真正的输出发生在主线程 `process_messages`（`src/finproof/tables/serializer.py:31` `tqdm.write(msg)`）。
- 设计目的：`tqdm` 进度条占用 stderr，任何直接 `logging` 输出都会破坏进度条渲染；入队 + 主线程写出可保证顺序与不串行。
- **坑**：`src/finproof/tables/serializer.py:24` `put` 时丢掉了 `record.levelno` 之外的所有信息，但取用方
  `src/finproof/tables/serializer.py:30` 解包的 `level` **从未被使用**——日志级别实际上被丢弃。
- **坑**：`process_messages` 只在 `process_directory_parallel` 的轮询循环（286）与收尾（302）被调用；
  若在别处直接调用 `TableSerializer`（如 `serialize_tables` / `async_serialize_tables`），
  队列**不会**被排空，消息会一直堆在 `message_queue` 里。

### 2.2 `TableSerializer`（34–303）

#### 构造 `TableSerializer(preserve_temp_files: bool = True)`（35–49）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `preserve_temp_files` | `True` | 仅保存在 `self.preserve_temp_files`（37），**全文件无任何读取点** |

- `src/finproof/tables/serializer.py:36` 调 `BaseOpenaiProcessor.__init__`（`src/finproof/llm/api.py:21`）：
  立即 `load_dotenv()` 并构造 `OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=None, max_retries=2)`
  （`src/finproof/llm/api.py:26–34`）——**构造即要求 `OPENAI_API_KEY` 存在**，否则 client 初始化失败。
- `src/finproof/tables/serializer.py:38` `os.makedirs('./temp', exist_ok=True)`：相对路径，依赖**进程工作目录**；
  从项目根运行时为 `<repo>/temp`。该目录用于放异步请求/结果 JSONL，但本文件的异步路径
  （`process_file:227–228`）用的是 `./temp/async_llm_requests_{thread_id}.jsonl`，确实落在此目录。
- `src/finproof/tables/serializer.py:40–49` 自建 logger `'TableSerializer'`：`setLevel(INFO)`、
  `handlers.clear()`（清掉外部配置的 handler）、`propagate = False`（不向 root 冒泡）、
  唯一 handler 是 `TqdmLoggingHandler`，格式 `'%(levelname)s: %(message)s'`。
  副作用：进程内重复构造会互相 `handlers.clear()`，但因为是新建 logger 对象引用（`logging.getLogger` 同名返回同一实例），
  **多个 `TableSerializer` 实例共享同一 logger**，最后构造者生效。

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `_get_table_context` | 51–106 | 取表格同页前后文本 | `json_report, target_table_index` | `(context_before, context_after)` |
| `_send_serialization_request` | 108–137 | **同步**单表 LLM 调用 | `table, context_before, context_after` | `dict`（Pydantic dump） |
| `_serialize_table` | 139–149 | 同步单表序列化封装 | `json_report, target_table_index` | `dict` |
| `serialize_tables` | 151–162 | **同步**批量，原地写回 | `json_report` | 同一 `json_report` |
| `async_serialize_tables` | 164–219 | **异步**批量，走 JSONL 批处理 | `json_report, requests_filepath, results_filepath` | 同一 `json_report` |
| `process_file` | 221–254 | 单文件：读→异步序列化→写回 | `json_path: Path` | `None`（写盘） |
| `process_directory_parallel` | 256–303 | 目录级线程池调度 + 进度条 | `input_dir: Path, max_workers=5` | `None` |

##### `_get_table_context(json_report, target_table_index)`（51–106）

- `src/finproof/tables/serializer.py:53` 用 `next(...)` 找 `table_id == target_table_index`，找不到抛 **`StopIteration`**（非友好异常）。
- `src/finproof/tables/serializer.py:56–59` 在 `json_report["content"]`（按页列表）里找 `page == table_info["page"]` 的页面，
  取不到时默认 `[]`，并在 `src/finproof/tables/serializer.py:61–63` 打 warning 后返回 `("", "")`。
- `src/finproof/tables/serializer.py:66–70` 在页内 `content` 块中定位 `type == "table"` 且 `table_id` 匹配的下标
  `current_table_position`；**找不到时保持 `-1`**（见 §6 缺陷）。
- `src/finproof/tables/serializer.py:72–84` 分别向前/向后找最近的另一个表格块，得到
  `previous_table_position` / `next_table_position`（找不到为 `-1`）。
- `src/finproof/tables/serializer.py:87–88` 上边界：有前表则从其后一位开始，否则从 0 开始——**表格前上下文可覆盖整页开头**。
- `src/finproof/tables/serializer.py:91–101` 下边界三态：
  - 无后表：`page_content[current+1 : current+4]`，即**最多 3 块**；
  - 有后表且 `blocks_between > 3`：同样只取 3 块；
  - 有后表且 `1 < blocks_between <= 3`：取到后表之前（`blocks_between` 块）——注意此处 `blocks_between == 1`
    时**不取值**（条件为 `> 1`），即夹在两表之间仅剩 1 块时该块被静默丢弃。
- `src/finproof/tables/serializer.py:103–104` 只保留含 `"text"` 键的块并用 `\n` 连接（表格块无 `text`，天然被过滤）。

##### `_send_serialization_request(table, context_before, context_after)`（108–137）

- 提示词结构（`src/finproof/tables/serializer.py:112–118`）：可选前文 → 表格 HTML → 可选后文，三段都用
  `"""..."""` 包裹；模型 `'gpt-4o-mini'`、`temperature=0`（124–125）。
- `src/finproof/tables/serializer.py:120–121` 从 `TableSerialization` 取 `system_prompt` 与
  `TableBlocksCollection`，随后 `src/finproof/tables/serializer.py:123–130`
  `self.send_message(..., is_structured=True, response_format=reponse_schema)`。
- 下游实现（`src/finproof/llm/api.py:56–71`）：`is_structured` 分支走
  `self.llm.beta.chat.completions.parse(**params)`，取 `completion.choices[0].message.parsed.dict()`
  作为返回值，并把 `response_data` 覆盖写入 `{model, input_tokens, output_tokens}` 后 `print` 出来（`src/finproof/llm/api.py:73–75`）。
  注意：这里的 `print(self.response_data)` 是**直接 stdout 打印**，绕过 logger/tqdm 桥，会打乱进度条渲染。
- `src/finproof/tables/serializer.py:132–134` 统计 `input_tokens` / `output_tokens` 并**赋给局部变量**，
  函数体再无引用（`src/finproof/tables/serializer.py:136` 只返回 `answer_dict`）——**纯死代码**（见 §6）。
  另注：`input_message` 把 `user_prompt + system_prompt + str(schema)` 直接字符串相加，且未分隔，统计值本就偏大。

##### `serialize_tables(json_report)`（151–162）

- 同步路径：遍历 `json_report["tables"]`，对每个 `table_id` 调 `_serialize_table`，把返回值写入
  `src/finproof/tables/serializer.py:161` `table["serialized"] = serialization_result`——**原地修改并返回同一对象**。
- `src/finproof/tables/serializer.py:142` `_serialize_table` 内部**再次**用 `next(...)` 查同一张表取 `html`，
  与 `_get_table_context:53` 的查找重复（两次线性扫描）。
- 该方法是**逐表串行**的，无并发、无进度条、无异常隔离：任一表失败（网络/解析）即整份报告中断。
- **全仓库无调用点**（`grep -rn "serialize_tables" src/ main.py` 只命中定义 151、`src/finproof/pipeline.py:213` 同名但不同类的方法）。

##### `async_serialize_tables(json_report, requests_filepath, results_filepath)`（164–219）

- 构造阶段 `src/finproof/tables/serializer.py:174–190`：对每表记录 `table_indices`，逐个调 `_get_table_context`，
  再重复查表取 `html`（179），拼出与同步版**逐字重复**的 query（184–188）——提示词模板在两处各写一份。
- `src/finproof/tables/serializer.py:192–203` 一次提交整批：
  `AsyncOpenaiProcessor().process_structured_ouputs_requests(model='gpt-4o-mini', temperature=0, ...)`，
  并强制 `preserve_requests=False, preserve_results=False`（198–199）。方法内部实现见
  `src/finproof/llm/api.py:534–671`：先把请求写成 JSONL、用 `process_api_requests_from_file` 并发跑、
  连同一个 `monitor_progress` 协程轮询结果文件行数。
- 该底层每次调用会 `self._get_unique_filepath(...)`（`src/finproof/llm/api.py:571–572`），
  即传进来的文件名可能被加后缀去重；因此 `process_file` 收尾的 `os.remove(requests_filepath)`
  只能删掉**原文件名**，被去重的副本会残留（见 §6）。
- 结果解析（`src/finproof/llm/api.py:621–648`）：逐行 `json.loads`，失败只 `print` 并 `continue`；
  `finish_reason != "stop"` 只 `[WARNING]`；`answer` 解析失败时置为**字符串 `""`**（不是 dict）。
- 回填（`src/finproof/tables/serializer.py:206–217`）：`zip(table_indices, results)` 按序配对；
  `src/finproof/tables/serializer.py:209–213` 重建 `new_table`，在遇到 `key == "html"` 的**同时**插入
  `new_table["serialized"] = result["answer"]`——即 `serialized` 键的**位置紧跟 `html` 之后**；
  随后 `src/finproof/tables/serializer.py:215–217` 按下标替换回 `json_report["tables"][i]`。
- **关键错配**：底层返回的元素是 `{'question': ..., 'answer': ...}`（`src/finproof/llm/api.py:650–653`），
  所以写回的是**整个 `{question, answer}` 字典**，而 `serialize_tables`（161）写回的是 `send_message` 的
  返回值（即 Pydantic `model_dump()` 的结果，含 `information_blocks` 等）。
  两条路径产出的 `tables[].serialized` **结构不同**，下游 `src/finproof/parsing/parsed_merger.py:403`
  与 `src/finproof/chunking/splitter.py:25` 都按 `table["serialized"]["information_blocks"]` 取值（见 §6）。

##### `process_file(json_path)`（221–254）

- `src/finproof/tables/serializer.py:223–224` 读 JSON；**无任何备份**，后续直接覆盖原文件。
- `src/finproof/tables/serializer.py:226–228` 用 `threading.get_ident()` 派生**按线程唯一**的临时文件名，
  避免 `ThreadPoolExecutor` 内多线程写同一 JSONL 互相覆盖。
- `src/finproof/tables/serializer.py:230–231` `asyncio.new_event_loop()` + `asyncio.set_event_loop(loop)`，
  在 `run_until_complete` 后 `finally` 中 `loop.close()`（238–239）。**在子线程里新建事件循环**是异步版能被线程池复用的原因。
- `src/finproof/tables/serializer.py:240–244` 尝试删除两个临时文件，只捕获 `FileNotFoundError`；
  其它异常（权限/占用）会向上冒。
- `src/finproof/tables/serializer.py:246–247` 原地写回：`json.dump(updated_report, f, indent=2, ensure_ascii=False)`——
  **直接 `'w'` 打开同一路径**，不是「写临时文件再原子替换」。写盘中途被中断会留下**半截 JSON**。
- 幂等性：**没有任何检查**是否已存在 `serialized`（对比 `src/finproof/chunking/splitter.py:16` 的 `if 'serialized' not in table: continue`），
  重复运行会重新计费并覆盖旧结果。
- `src/finproof/tables/serializer.py:249–254` 异常策略：`json.JSONDecodeError` 与其它 `Exception` 都是
  `logger.error(...)` 后 `raise`——异常最终被 `process_directory_parallel` 的 `future.result()` 捕获。

##### `process_directory_parallel(input_dir, max_workers=5)`（256–303）

- `src/finproof/tables/serializer.py:265` `input_dir.glob("*.json")` 非递归；空目录时
  `src/finproof/tables/serializer.py:267–269` 打 warning 并**直接返回**（不是异常）。
- `src/finproof/tables/serializer.py:271` `ThreadPoolExecutor(max_workers=max_workers)`——**线程池**而非进程池
  （`src/finproof/pipeline.py` 与 `main.py` 默认传 `max_workers=10`；`src/finproof/cli.py:44` 的 CLI 默认值也是 10）。
- `src/finproof/tables/serializer.py:272–278` `tqdm(total=len(json_files), desc="Processing files", mininterval=1.0, maxinterval=5.0, smoothing=0.3)`。
- `src/finproof/tables/serializer.py:279–283` 一次性提交**全部**文件（无节流，`futures` 列表随文件数线性增长），
  并 `future.add_done_callback(lambda p: pbar.update(1))`——**回调在 worker 线程里执行**，
  与主线程的 `tqdm` 状态存在并发更新；`lambda` 捕获的是循环外的 `pbar`（本例安全，但写法脆弱）。
- `src/finproof/tables/serializer.py:285–300` 主线程轮询循环：每轮先 `process_messages()` 刷新日志队列，
  再用 `future.done()` 扫描 + `future.result()` 收集异常（292–295，异常仅 `logger.error(str(e))`，
  **不重试、不中断**），然后从 `futures` 移除已完成项，`time.sleep(0.1)`（300）。
- 轮询写法（`done()` 扫描 + `sleep`）等价于对每个 future 做串行 `done` 检查，**未使用 `as_completed`**；
  `max_workers=10`、每文件内部还有一次 API 批处理，实际并发受 API 限流
  （`src/finproof/llm/api.py:547–548` `max_requests_per_minute=3_500`、`max_tokens_per_minute=3_500_000`）约束。
- `src/finproof/tables/serializer.py:302–303` 收尾排空日志队列并打印 `"Table serialization completed!"`——
  **无论有多少文件失败**都会打印这句成功文案。

### 2.3 `TableSerialization`（306–338）：提示词与结构化输出 Schema

- `src/finproof/tables/serializer.py:308–312` `system_prompt`：角色是 table serialization agent，要求产出
  「contextually independent blocks」，理由写明「这些块会作为**独立 chunk** 写入数据库」。
- `src/finproof/tables/serializer.py:314–330` `SerializedInformationBlock`（`BaseModel`）：
  - `subject_core_entity: str`（317）：块主题，通常取行表头；相邻行不可分割时可合并。
  - `information_block: str`（318–330）：详细内容，字段描述里用编号清单强约束必须包含
    「相关表头」「单位及其说明」「Total 必须补充其含义」「表名/脚注/币种/金额呈现方式」等，
    并以 `SKIPPING ANY VALUABLE INFORMATION WILL BE HEAVILY PENALIZED!` 收尾。
- `src/finproof/tables/serializer.py:332–338` `TableBlocksCollection`（`BaseModel`）：
  - `subject_core_entities_list: List[str]`（335）：完整核心实体清单（含空表头的解释）。
  - `relevant_headers_list: List[str]`（336）：所有相关表头，用作每个信息块的键。
  - `information_blocks: List["TableSerialization.SerializedInformationBlock"]`（338）：
    前向引用字符串，指向**外层类的嵌套类**——该写法依赖 Pydantic v2 的延迟解析，
    而 `src/finproof/llm/api.py:196` 用的是 `response_format.model_validate(...)` / `(**answer_parsed)`
    的即时构造路径，Schema 重建发生的时机见 §6。
- 该类的两个嵌套模型**不在 `src/finproof/llm/prompts.py`**，而是就地定义；`src/finproof/llm/prompts.py` 与表格序列化无关。

## 3. 数据流

```
01_parsed_reports/*.json
   │  每份 report: {metainfo, content[{page, content[{type,text/table_id/picture_id}]}],
   │                tables[{table_id, page, html, markdown, bbox}], pictures[]}
   ▼
input_dir.glob("*.json")                        (265)
   ▼
ThreadPoolExecutor.submit(process_file, f)      (281)
   ▼
process_file (221)
   ├─ json.load                                  (223–224)
   ├─ thread_id = threading.get_ident()          (226)
   ├─ asyncio.new_event_loop() + set_event_loop  (230–231)
   └─ run_until_complete(async_serialize_tables) (233–237)
          ├─ for table in tables:  _get_table_context (178)
          │      ├─ json_report["tables"] 找 table_id、取 page      (53–54)
          │      ├─ json_report["content"] 找同页 blocks            (56–59)
          │      ├─ 定位 current/previous/next 表格块下标            (66–84)
          │      └─ 上方全部文本 + 下方最多 3 块文本                 (87–104)
          ├─ query = before? + html + after?                        (183–190)
          └─ process_structured_ouputs_requests                     (192–203)
                 ├─ 写 JSONL 请求文件                                (src/finproof/llm/api.py:571–579)
                 ├─ process_api_requests_from_file + monitor_progress (src/finproof/llm/api.py:602–617)
                 ├─ 逐行解析 answers，按 original_index 排序          (src/finproof/llm/api.py:618–653)
                 └─ 删临时文件（preserve_*=False）                    (src/finproof/llm/api.py:655–659)
          ▼
      zip(table_indices, results) → new_table["serialized"] = result["answer"]   (206–213)
   ▼
json.dump(..., indent=2, ensure_ascii=False) 原地覆盖同一文件  (246–247)
   ▼
01_parsed_reports/*.json  ← 新增 tables[].serialized
   ▼
├─ src/finproof/parsing/parsed_merger.py:391 _get_serialized_table_text
│     → table["serialized"].get("information_blocks", []) → block["information_block"]
└─ src/finproof/chunking/splitter.py:12 _get_serialized_tables_by_page
      → table["serialized"]["information_blocks"] → 按页输出 type="serialized_table" 分块
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `openai==1.51.2` | `src/finproof/tables/serializer.py:8`（`from openai import OpenAI`）+ `src/finproof/llm/api.py:21–34`；结构化输出依赖 `beta.chat.completions.parse` |
| 第三方库 | `pydantic==2.9.2` | `src/finproof/tables/serializer.py:7`、314–338；前向引用 `List["..."]` 依赖 v2 语义 |
| 第三方库 | `tiktoken==0.8.0` | `src/finproof/tables/serializer.py:10` 导入；本文件唯一使用处是 133–134 的 `self.count_tokens`（`src/finproof/llm/api.py:79–85`，`o200k_base`），**结果未被使用** |
| 第三方库 | `tqdm==4.66.5` | `src/finproof/tables/serializer.py:11`；进度条（272–278）与 `process_messages` 的 `tqdm.write`（31） |
| 第三方库 | `python-dotenv==1.0.1` | `src/finproof/tables/serializer.py:5` `load_dotenv`（本文件导入但**未直接调用**）；实际调用在 `src/finproof/llm/api.py:27` 的 `set_up_llm` |
| 标准库 | `os`(1)、`json`(2)、`asyncio`(3)、`pathlib`(4)、`typing`(6)、`logging`(12)、`threading`(13)、`concurrent.futures`(14)、`queue`(15)、`time`(16) | `Literal`（6）与 `Union`、`Optional` 一并导入但本文件**均未使用** |
| 项目内模块 | `llm.api`：`BaseOpenaiProcessor`(9)、`AsyncOpenaiProcessor`(9) | 见 §5 |
| 环境变量 | `OPENAI_API_KEY` | 由 `src/finproof/llm/api.py:30`（同步）与 `src/finproof/llm/api.py:606`（异步）读取；`.env` 提供；同文件其它 Processor 也会间接使用 |
| 环境变量（间接） | `DASHSCOPE_API_KEY`、`IBM_API_KEY` | 仅在同文件其它 Processor 使用，与本模块无关 |
| 路径 | `./temp/`（38）、`./temp/async_llm_requests_{thread_id}.jsonl`（227）、`./temp/async_llm_results_{thread_id}.jsonl`（228） | 相对**工作目录**；`./temp` 在构造时创建，两个 JSONL 在 `process_file` 的 `finally` 中被删除（241–242） |
| 路径 | `input_dir` | `src/finproof/pipeline.py:220–223` 传 `self.paths.parsed_reports_path`，即 `debug_data/01_parsed_reports`（`src/finproof/pipeline.py:48`） |
| 请求端点 | `https://api.agicto.cn/v1/chat/completions` | 默认值在 `src/finproof/llm/api.py:547`；本模块**未覆盖**该参数 → 异步路径实际走 agicto 中转，而非 `api.openai.com` |
| 模块级常量 | 无 logger 常量；每个实例自建 `'TableSerializer'` logger（40） | `propagate=False`，不写入根 logger |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:21` `from tables.serializer import TableSerializer`
- `src/finproof/pipeline.py:213–224` `Pipeline.serialize_tables(max_workers=10)`：
  `TableSerializer()` 后调 `serializer.process_directory_parallel(input_dir=self.paths.parsed_reports_path, max_workers=max_workers)`，
  最后 `print(f"Tables serialized in {self.paths.parsed_reports_path}")`。
- `src/finproof/cli.py:46–54` CLI 命令 `serialize_tables`：`@click.option('--max-workers', default=10)`，
  `root_path = _data_root()`（`src/finproof/cli.py:50`，函数定义在 `src/finproof/cli.py:12`，返回 `here()/"data"/"stock_data"`）→ `Pipeline(root_path).serialize_tables(max_workers=max_workers)`（`src/finproof/cli.py:54`）。
  对应命令行：`python main.py serialize-tables --max-workers 10`（Click 把函数名 `serialize_tables` 转成 `serialize-tables`）。
- 开关联动：`src/finproof/pipeline.py:25` `PipelineConfig(serialized=...)` 由 `src/finproof/pipeline.py:61`
  `RunConfig.use_serialized_tables`（默认 `False`）驱动，决定 `02_merged_reports` / `03_reports_markdown`
  目录名是否加 `_ser_tab` 后缀（`src/finproof/pipeline.py:28`、`src/finproof/pipeline.py:45–46`）——
  即**序列化与下游消费必须同一开关**，否则读到的目录不同。

下游（它调用谁）：

- `src/finproof/tables/serializer.py:9` `from llm.api import BaseOpenaiProcessor, AsyncOpenaiProcessor`
- `src/finproof/llm/api.py:21–34` `BaseOpenaiProcessor.__init__` / `set_up_llm`（父类构造、OpenAI client）
- `src/finproof/llm/api.py:36–76` `BaseOpenaiProcessor.send_message`（同步结构化路径，`beta.chat.completions.parse`）
- `src/finproof/llm/api.py:79–85` `BaseOpenaiProcessor.count_tokens`（133–134，结果丢弃）
- `src/finproof/llm/api.py:534–671` `AsyncOpenaiProcessor.process_structured_ouputs_requests`（192–203）
- `asyncio.new_event_loop / set_event_loop / run_until_complete / close`（230–239）
- `concurrent.futures.ThreadPoolExecutor`（271）、`future.add_done_callback`（282）、`future.result`（293）
- `tqdm(...)`（272）、`tqdm.write(...)`（31）、`time.sleep(0.1)`（300）
- `json.load`（224）、`json.dump`（247）、`input_dir.glob`（265）、`os.makedirs`（38）、`os.remove`（241–242）

被间接调用（本模块**不**直接 import）：

- `src/finproof/parsing/parsed_merger.py:391–411` `_get_serialized_table_text` 消费 `tables[].serialized`
- `src/finproof/chunking/splitter.py:12–35` `_get_serialized_tables_by_page` 消费 `tables[].serialized`
- 未被调用的方法：`TableSerializer.serialize_tables`（151）与 `_send_serialization_request`（108）
  全仓库无调用点（`grep -rn "serialize_tables" src/ main.py` 仅命中定义与 `src/finproof/pipeline.py:213` 的**同名不同类**方法）。

## 6. 注意事项 / 坑

- `src/finproof/tables/serializer.py:206–213` **疑似缺陷（类型不一致）**：异步路径写
  `table["serialized"] = result["answer"]`，而 `result["answer"]` 正常路径下是
  `response_format(**answer_parsed).model_dump()`（`src/finproof/llm/api.py:636–638`，含
  `subject_core_entities_list` / `relevant_headers_list` / `information_blocks`，与同步路径 161 行写
  `send_message` 的 `message.parsed.dict()` 同构）；但一旦 `answer_content` 不是合法 JSON，
  `src/finproof/llm/api.py:639–641` 把 `answer` 置为**字符串 `""`** 并照样 append —— 此时
  `tables[].serialized` 是 `""`，下游 `src/finproof/parsing/parsed_merger.py:403` / `src/finproof/chunking/splitter.py:25`
  取 `["information_blocks"]` 会 `TypeError`（字符串不可下标）；写回侧只 `print` 该错误（`src/finproof/llm/api.py:640`），
  不抛异常，`process_file` 的 `except`（252–254）也捕获不到。
- `src/finproof/tables/serializer.py:206` **疑似缺陷（静默丢表）**：`zip(table_indices, results)` 长度不等时
  以**较短者**为准。底层解析失败的行会 `continue`（`src/finproof/llm/api.py:624–627`）或把 `answer` 置为
  `""`（`src/finproof/llm/api.py:639–641`），但 `validated_data_list` 仍逐条 append，
  一旦有行解析失败被 `continue` 跳过，`len(results) < len(table_indices)`，
  末尾若干表格的 `serialized` **不会被写入**，且无任何告警。
- `src/finproof/tables/serializer.py:66–70` + `87–88` **疑似缺陷（无匹配表格时上下文爆炸）**：
  若 `current_table_position` 保持 `-1`（页内没有该 `table_id` 的 table 块），
  则 `previous_table_position` 循环起点 `range(-2, -1, -1)` 为空、保持 `-1`，
  `start_position = 0`、`context_before = page_content[0:-1]`——**整页除最后一块全部**被塞进提示词；
  同时 `next_table_position` 会命中页内**第一个**表格块。该分支只在 `_get_table_context` 内 warning 一次，随后照样发请求。
- `src/finproof/tables/serializer.py:100` **逻辑疑点**：`elif blocks_between > 1` 使 `blocks_between == 1`
  时 `context_after` 为空——夹在两表之间唯一的文本块被静默丢弃。
- `src/finproof/tables/serializer.py:35,37` **死参数 / 死目录**：`preserve_temp_files` 全程无读取点，
  与底层 `preserve_requests=False, preserve_results=False`（198–199）语义重复且不一致；
  `./temp` 在 38 行创建，但异步路径实际写 `./temp/...`（227–228）——目录创建与使用分离，
  若工作目录不可写会在构造期 `os.makedirs` 直接抛 `OSError`。
- `src/finproof/tables/serializer.py:132–134` **死代码**：`input_tokens` / `output_tokens` 计算后未使用，
  代价是每次同步请求多做两次 `tiktoken` 编码（`input_message` 还做了字符串拼接放大）。
- `src/finproof/tables/serializer.py:240–244` **临时文件泄漏**：只捕获 `FileNotFoundError`；
  且底层 `src/finproof/llm/api.py:571–572` `_get_unique_filepath`（定义在 `src/finproof/llm/api.py:523`）会给重名文件加后缀，
  因此被去重的 `*_1.jsonl` 之类副本不会被这两行删除。
- `src/finproof/tables/serializer.py:246–247` **无幂等保护、无备份**：直接 `'w'` 覆盖原 JSON，
  重复执行会对同一批表格重复调用 LLM（重复计费）；中断会留下损坏的半截 JSON，
  上游 `01_parsed_reports` 没有备份保护。对比 `src/finproof/chunking/splitter.py:16` 的
  `if 'serialized' not in table: continue` 说明下游是**宽容**的，本层却没有 `if "serialized" in table: continue`。
- `src/finproof/tables/serializer.py:53`/`142`/`179`/`207` 全部用裸 `next(...)`：`table_id` 不存在抛
  **`StopIteration`**（在生成器上下文中还可能被 PEP 479 改写为 `RuntimeError`），报错信息不友好。
- `src/finproof/tables/serializer.py:282` 进度条回调 `lambda p: pbar.update(1)` 在 **worker 线程**执行，
  且失败文件同样 `pbar.update(1)`——进度条显示「完成数」而非「成功数」；最终日志
  `src/finproof/tables/serializer.py:303` 也是无条件成功文案。
- `src/finproof/tables/serializer.py:285–300` 轮询式等待：`time.sleep(0.1)` + 每轮重新构建 `done_futures`
  并 `list.remove`（297–298，O(n) 且依赖 future 可比较），文件数很大时调度开销与内存（`futures` 全量持有）都会上升；
  同时 `future.result()` 的异常只 `logger.error(str(e))`（295），**丢弃原始 traceback**。
- `src/finproof/tables/serializer.py:24,30` 日志级别被丢弃（`level` 解包后未使用）；
  `process_messages` 仅在 `process_directory_parallel` 内被调用，直接用
  `serialize_tables` / `async_serialize_tables` 时日志会积压在 `message_queue` 中不输出。
- `src/finproof/llm/api.py:75` `print(self.response_data)`（同步路径）绕过 tqdm 桥接，
  在进度条运行时会打出乱行；异步底层同样有多处 `print`（`src/finproof/llm/api.py:626`、`src/finproof/llm/api.py:630–632`）。
- `src/finproof/tables/serializer.py:308–312` `system_prompt` 末尾缺少句号且不是完整指令模板，
  实为「角色 + 任务」两段；真正的输出约束全部塞在 Pydantic `Field(description=...)`（317–338）里，
  改动 Schema 描述即等于改提示词，容易与 `system_prompt` 产生语义漂移。
- `src/finproof/tables/serializer.py:338` 前向引用 `List["TableSerialization.SerializedInformationBlock"]`
  依赖**外层类在模块加载完成后再解析**该注解；`BaseModel.model_rebuild()` 在本文件中**未显式调用**，
  一旦该类被单独隔离导入（例如测试中只 import 该嵌套类）就可能 `PydanticUndefinedAnnotation`。
- `src/finproof/tables/serializer.py:153` 遍历 `json_report["tables"]` 时假定键一定存在且为列表；
  若报告来自未接入表格的旧格式（缺 `tables`），抛 `KeyError` 而非友好提示。

## 7. 最小使用示例

单份报告（同步逐表，便于调试：能看到每张表的调用顺序与日志）：

```python
import json
from pathlib import Path
from finproof.tables.serializer import TableSerializer  # 需 .env 中 OPENAI_API_KEY

path = Path("debug_data/01_parsed_reports/【财报】中芯国际：中芯国际2024年年度报告.json")
report = json.loads(path.read_text(encoding="utf-8"))

serializer = TableSerializer()                    # 构造即初始化 OpenAI client，并 ./temp 目录
updated = serializer.serialize_tables(report)     # 逐表串行；写回 updated["tables"][i]["serialized"]
path.write_text(json.dumps(updated, indent=2, ensure_ascii=False), encoding="utf-8")
```

目录级批量（异步 + 线程池，与生产路径一致）：

```python
from pathlib import Path
from finproof.tables.serializer import TableSerializer

serializer = TableSerializer()
serializer.process_directory_parallel(
    input_dir=Path("debug_data/01_parsed_reports"),   # 原地写回 tables[].serialized
    max_workers=10,
)
```

常规入口（CLI）：

```bash
python main.py serialize-tables --max-workers 10   # → src/finproof/pipeline.py:213 Pipeline.serialize_tables
# 消费侧需同时打开开关：RunConfig.use_serialized_tables=True（src/finproof/pipeline.py:61），
# 使目录名带 _ser_tab 后缀（src/finproof/pipeline.py:28,45–46），下游才读取序列化表格文本。
```
