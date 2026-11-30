# processor.py 分析报告

> 面向：需要理解「问题集 → 检索/重排 → LLM 作答 → 提交格式 JSON」这一段，并要排查答案缺失、引用页码错乱、并发串数据、输出文件命名问题的开发者。
> 覆盖：`src/finproof/qa/processor.py`（共 654 行），即问答层：唯一对外类 `QuestionsProcessor`。
> 最后更新：2026-11-30

## 0. 一句话定位

`QuestionsProcessor` 是 RAG 流水线的**收口层**：读 `questions.json` → 从问题文本抽公司名 → 按 `RunConfig` 选 `VectorRetriever`/`HybridRetriever` 检索 → 拼 RAG 上下文（分级记忆 + 对话知识 + 财报原文）调 `APIProcessor` 生成结构化答案 → 线程池按批处理 → 每批覆写「提交文件 + debug 文件」。

```
data/stock_data/questions.json  [{text, kind}, ...]
        │  QuestionsProcessor.__init__ (16–67) → _load_questions (69–74)
        ▼
process_all_questions (493–500)
        └─ process_questions_list (283–319)        批次 = parallel_requests
              ├─ 单线程: for + tqdm (292–298)
              └─ 多线程: ThreadPoolExecutor + executor.map (299–311)
                    └─ _process_single_question (321–373)
                          ├─ 抽公司名: _extract_companies_from_subset (210–231)  [new_challenge_pipeline=True]
                          └─ process_question (233–248)
                                ├─ 1 家 → get_answer_for_company (144–208)
                                │     ├─ VectorRetriever   (157–160)   [无 rerank 且无 BM25]
                                │     ├─ HybridRetriever   (148–155)   [llm_reranking 或 use_bm25_db]
                                │     ├─ _format_retrieval_results (76–94)
                                │     ├─ 记忆块注入 (180–183)  [attach_memory 后，多轮路径]
                                │     ├─ DialogueKnowledgeStore.build_context (184–188)  [use_dialogue_knowledge]
                                │     ├─ APIProcessor.get_answer_from_rag_context (191–196) → src/finproof/llm/api.py:413
                                │     └─ new_challenge_pipeline 分支: _validate_page_references (110–142)
                                │            + _extract_references (96–108) → relevant_pages / references
                                └─ ≥2 家 → process_comparative_question (502–567)
                                      ├─ get_rephrased_questions (510–513) → src/finproof/llm/api.py:503
                                      ├─ 内层 ThreadPoolExecutor 逐公司作答 (532–548)  [schema 硬编码 "number"]
                                      └─ 再调 get_answer_from_rag_context(schema="comparative") (558–563)
        ▼
_save_progress (468–491)  每批覆写
   ├─ answers_qwen_plus_0N_debug.json  ← {questions, answer_details, statistics}   (473–481)
   └─ answers_qwen_plus_0N.json        ← {answers:[...], details}（submission_file=True）(483–491)
        ▼
_calculate_statistics (263–281)  总数 / 错误 / N-A / 成功
```

## 1. 模块职责

- **是什么**：问答编排层。把「问题集 + 向量库目录 + 公司文档目录 + 运行配置」组装成可批量执行的对象；负责公司名抽取、多公司比较题拆解、检索结果转 RAG 上下文文本、页码引用校验与 1-based→0-based 转换、答案详情（`answer_details`）内联、异常吞掉并降级为 `error`/`N/A`、每批落盘与统计打印。
- **不是什么**：不做向量化 / 建库（`src/finproof/indexing/ingestion.py`）；不做检索实现（`src/finproof/retrieval/hybrid.py`，本文件只按 flag 选择 retriever 子类）；不做重排算法（`src/finproof/retrieval/reranking.py`，由 `HybridRetriever` 内部调用）；不拼 prompt、不发 HTTP（`src/finproof/llm/prompts.py` + `src/finproof/llm/api.py`）；不做答案质量评审或打分。
- **日志风格**：**没有模块级 logger**，所有计时/警告/错误都走 `print`（124、139、162、175、183、188、190、198、207、219、270–274、392–395、547、606、628、635、640、644–645、648、652–653），与 `src/finproof/parsing/docling_parser.py` 的 `_log` 风格不一致。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `QuestionsProcessor` | 15–654 | 类（唯一） | 问答编排的全部逻辑，无模块级函数/常量 |

方法一览：

| 方法 | 行号 | 可见性 | 作用 |
|---|---|---|---|
| `__init__` | 16–67 | 公开 | 读问题集、建 `APIProcessor`、可选建 `DialogueKnowledgeStore` |
| `_load_questions` | 69–74 | 私有 | `json.load` 问题文件 |
| `_format_retrieval_results` | 76–94 | 私有 | 检索结果 → 带 `---` 分隔的上下文文本 |
| `_extract_references` | 96–108 | 私有 | 页码列表 → `[{pdf_sha1, page_index}]` |
| `_validate_page_references` | 110–142 | 私有 | 剔除幻觉页码、补足最小页数、截断超限 |
| `get_answer_for_company` | 144–208 | 公开 | 单公司：选检索器 → 检索 → 拼上下文（记忆 + 对话知识）→ LLM → 引用后处理 |
| `_extract_companies_from_subset` | 210–231 | 私有 | 用 `subset.csv` 的 `company_name` 做长名优先包含匹配 |
| `process_question` | 233–248 | 公开 | 单问分流：单公司直答 / 多公司转比较 |
| `_create_answer_detail_ref` | 250–261 | 私有 | 写 `answer_details[i]` 并返回 `#/answer_details/i` |
| `_calculate_statistics` | 263–281 | 私有 | 统计与百分比打印 |
| `process_questions_list` | 283–319 | 公开 | 批量入口（串行/并行 + 每批落盘） |
| `_process_single_question` | 321–373 | 私有 | 单条问题包装（结构输出 + 异常兜底） |
| `_handle_processing_error` | 375–413 | 私有 | 异常 → 错误详情 + `error` 字段结果 |
| `_post_process_submission_answers` | 415–466 | 私有 | 提交 schema 归一化 + 页码 0-based |
| `_save_progress` | 468–491 | 私有 | 写 debug 文件与 submission 文件 |
| `process_all_questions` | 493–500 | 公开 | 用构造期加载的 `self.questions` 调批量入口 |
| `process_comparative_question` | 502–567 | 公开 | 多公司：改写 → 并行分答 → 汇总比较 |
| `attach_memory` | 572–574 | 公开 | 挂载 `memory.MemoryManager`（`answer-conversation` 用） |
| `answer_conversation` | 576–620 | 公开 | 多轮问答：取上下文 → 复用单问逻辑 → 记录本轮，返回里带 `memory` |
| `process_single_question` | 622–654 | 公开 | 外部单问 API（`answer-single` 用），带计时打印 |

## 2. 关键类与函数详解

### 2.1 构造 `QuestionsProcessor(...)`（第 16–67 行）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `vector_db_dir` | `'./vector_dbs'` | 向量库根目录，透传 retriever |
| `documents_dir` | `'./documents'` | 分块文档目录，透传 retriever |
| `questions_file_path` | `None` | 问题 JSON；为 `None` 时 `self.questions = []`（单问模式） |
| `new_challenge_pipeline` | `False` | 切换字段命名与公司名抽取方式（见下表） |
| `subset_path` | `None` | `subset.csv`，仅 `new_challenge_pipeline=True` 时需要 |
| `parent_document_retrieval` | `False` | 存为 `self.return_parent_pages`（49），透传给检索器 |
| `llm_reranking` | `False` | 选 `HybridRetriever` 且让重排生效 |
| `llm_reranking_sample_size` | `5` | 首轮候选数（与 `RunConfig` 默认 30 不同，见 §6） |
| `top_n_retrieval` | `10` | 最终返回条数 |
| `parallel_requests` | `10` | **批次大小 = 线程数**（`<=1` 走串行） |
| `api_provider` | `"dashscope"` | 透传 `APIProcessor(provider=...)` |
| `answering_model` | `"qwen-plus"` | 作答模型名 |
| `full_context` | `False` | `True` 走 `retrieve_all`，整份报告进上下文 |
| `use_bm25_db` | `False` | 选 `HybridRetriever` 并融合 BM25 |
| `bm25_db_dir` | `None` | BM25 库目录（`use_bm25_db=True` 时必需） |
| `use_doc2query` | `False` | 透传给 `HybridRetriever`：BM25 检索改用 `{公司}_aug.pkl`（`src/finproof/qa/processor.py:154`） |
| `use_dialogue_knowledge` | `False` | 是否注入历史对话知识；仅当它为真**且** `dialogue_knowledge_path` 非空时才建 store（43–46） |
| `dialogue_knowledge_path` | `None` | `dialogue_knowledge.json` 路径；为 `None` 时即使开关打开也不建 store |

关键实现要点：

- `src/finproof/qa/processor.py:38` `self.questions = self._load_questions(questions_file_path)`——**构造期即读盘**，文件不存在 / 非法 JSON 直接抛 `FileNotFoundError` / `JSONDecodeError`。
- `src/finproof/qa/processor.py:43–46` `self.dialogue_knowledge_store = DialogueKnowledgeStore(dialogue_knowledge_path) if use_dialogue_knowledge and dialogue_knowledge_path else None`——**只在这里构造一次**，后续所有问答线程共享同一个 store（详见 §2.11）。
- `src/finproof/qa/processor.py:56` `self.openai_processor = APIProcessor(provider=api_provider)`——全文件所有 LLM 调用都经它；本文件不直接 import `openai`/`dashscope`。
- `src/finproof/qa/processor.py:62–67` `self.memory_manager = None`、`self._pending_memory_block = ""`、`answer_details=[]`、`detail_counter=0`、`_lock=threading.Lock()`。`answer_details` 会在 288 行被重写为定长列表；`detail_counter` **全仓无任何读取点**（死字段）；`_lock` 只保护 `answer_details[i]` 的写入（253、389）。
- `src/finproof/qa/processor.py:49` 构造参数名 `parent_document_retrieval` 与实例属性名 `return_parent_pages` 不一致。
- `src/finproof/qa/processor.py:199`、`564` 把 `self.openai_processor.response_data` 复制到实例属性 `self.response_data`——**跨线程共享的单槽可变属性**（见 §6）。

`new_challenge_pipeline` 开关切换的两套命名（贯穿全文件）：

| 位置 | `True`（本项目硬编码，`src/finproof/pipeline.py:546`） | `False`（遗留路径） |
|---|---|---|
| 问题字段 | `text` / `kind`（325–326） | `question` / `schema`（328–329） |
| 公司名来源 | `_extract_companies_from_subset`（236） | `re.findall(r'"([^"]*)"', question)`（238） |
| 输出字段 | `question_text` / `kind` / `value`（340–347、357–364） | `question` / `schema` / `answer`（349–355、365–371） |
| 页码引用 | 有 `references` 与校验（200–206） | 无（`references` 缺席） |

### 2.2 检索与作答：`get_answer_for_company`（144–208）

- `src/finproof/qa/processor.py:148–155` 判据 `llm_reranking or use_bm25_db` → `HybridRetriever(vector_db_dir, documents_dir, bm25_db_dir, use_bm25_db, llm_reranking, use_doc2query)`；两者皆假 → `VectorRetriever(vector_db_dir, documents_dir)`（157–160）。retriever **每次调用内新建**，嵌套线程下不共享。
- `src/finproof/qa/processor.py:163–164` `full_context=True` → `retriever.retrieve_all(company_name)`，**不传 query**，整份报告全量进上下文（token 成本最高）。
- `src/finproof/qa/processor.py:167–173` 常规路径 `retrieve_by_company_name(company_name, query=question, llm_reranking_sample_size=self.llm_reranking_sample_size, top_n=self.top_n_retrieval, return_parent_pages=self.return_parent_pages)`——**query 用整条问题原文**，无查询改写。
- `src/finproof/qa/processor.py:176–177` 检索为空即 `raise ValueError("No relevant context found")`，由上层 `_handle_processing_error` 记为该题 error。
- `src/finproof/qa/processor.py:179–183` **分级记忆注入（2026-11-30 新增）**：先 `rag_context = self._format_retrieval_results(retrieval_results)`（179）；若 `self._pending_memory_block` 非空（180，由 `answer_conversation` 在检索前置入），则 `rag_context = f"{self._pending_memory_block}\n\n{rag_context}"`（182）并 `print(f"[记忆] 注入对话记忆 {len(self._pending_memory_block)} 字符")`（183）。单轮批量路径没有挂 `MemoryManager`，该字段恒为空，行为与旧版一致。
- `src/finproof/qa/processor.py:184–188` **对话知识注入（2026-11-30 新增）**：若 `self.dialogue_knowledge_store is not None`，调用 `knowledge_block = self.dialogue_knowledge_store.build_context(question)`（185），非空时 `rag_context = f"{knowledge_block}\n\n{rag_context}"`（187）并 `print(f"[对话知识] 注入历史知识 {len(knowledge_block)} 字符")`（188）。空知识块不拼接、不打印（`build_context` 无命中返回 `""`）。两种注入都发生在财报检索上下文**之前**，顺序是：记忆块 → 对话知识块 → 财报原文。
- `src/finproof/qa/processor.py:191–196` LLM 调用携带 `schema`（问题集里的 `kind`）与 `model=self.answering_model`。
- `src/finproof/qa/processor.py:200–206` 仅 `new_challenge_pipeline=True` 时：取 `answer_dict.get("relevant_pages", [])` → `_validate_page_references` → 写回 `relevant_pages`，并衍生 `relevant_lines`（205，`page_to_lines` 映射）与 `references`（206）。
- `src/finproof/qa/processor.py:144–208` 用 `time.time()` 打 5 处中文计时日志（检索器初始化 162 / 检索 175 / 上下文 190 / LLM 198 / 总计 207），全部 `print`。

`_format_retrieval_results`（76–94）三级回退：

- `src/finproof/qa/processor.py:86–88` `page is not None` → `Text retrieved from page {page}:`（注释说明 page 是经 markdown `# Page N` 解析出的真实 PDF 页码，优先展示）。
- `src/finproof/qa/processor.py:89–90` 无 `page` 但有 `lines` → `Text retrieved from lines {l0}-{l1}:`。
- `src/finproof/qa/processor.py:91–92` 两者都无 → `Text retrieved from:`。
- `src/finproof/qa/processor.py:94` 各块以 `\n\n---\n\n` 拼接；空列表返回 `""`（78–79）。

引用后处理（仅 new challenge 路径使用）：

- `_extract_references`（96–108）：先用 `result.get("sha1", "")` 建 `page → sha1` 映射（98–103 只保留首见），再按 `pages_list` 顺序输出 `{"pdf_sha1", "page_index"}`（105–108）。
- `_validate_page_references`（110–142）：`retrieved_pages` 取自 `result['page']`（118，**直接下标**）；剔除不在检索结果里的页码并 `print` 警告（122–124）；不足 `min_pages=2` 时按检索顺序补页（126–136）；超过 `max_pages=8` 时截断（138–140）。参数 `min_pages`/`max_pages` 只在函数签名给出（110），调用点（202）用默认值。

### 2.3 公司名抽取：`_extract_companies_from_subset`（210–231）

- `src/finproof/qa/processor.py:212` 用 `hasattr(self, 'companies_df')` 做**无锁懒加载**；多线程首次并发进入可能重复读盘（幂等，仅浪费 I/O）。
- `src/finproof/qa/processor.py:213–214` `subset_path is None` → `raise ValueError("subset_path must be provided to use subset extraction")`。
- `src/finproof/qa/processor.py:216–220` 先试 `utf-8`，`UnicodeDecodeError` 时打印警告并回退 `gbk`。
- `src/finproof/qa/processor.py:223` `sorted(df['company_name'].unique(), key=len, reverse=True)`——**长名优先**，避免「中芯国际」抢先匹配掉更长的全称。
- `src/finproof/qa/processor.py:227–229` 命中的公司名会从 `question_text` 中 `replace(company, '')` 剔除，防止同一家重复计入；副作用是**可能吃掉问题里的其他语义信息**。

### 2.4 单问分流：`process_question`（233–248）

- `src/finproof/qa/processor.py:235–238` 两套公司名抽取；`src/finproof/qa/processor.py:238` 遗留路径用 `re.findall(r'"([^"]*)"', question)`，公司名**必须带英文双引号**才被识别。
- `src/finproof/qa/processor.py:240–241` 抽不到公司名 → `raise ValueError("No company name found in the question.")`。
- `src/finproof/qa/processor.py:243–246` 恰 1 家 → `get_answer_for_company`；`src/finproof/qa/processor.py:247–248` ≥2 家 → `process_comparative_question`。
- `src/finproof/qa/processor.py:234` 注释写「支持多公司比较」，实际比较逻辑在 248 行委托给 `process_comparative_question`（502–567）。

### 2.5 批量与并发：`process_questions_list`（283–319）

- `src/finproof/qa/processor.py:287` 给每题注入 `_question_index`（`{**q, "_question_index": i}`），用于 `answer_details` 定位。
- `src/finproof/qa/processor.py:288` `self.answer_details = [None] * total_questions` **重新预分配**（丢弃构造期的 `[]`），长度恒等于输入题数（含比较题，比较题只占 1 项）。
- `src/finproof/qa/processor.py:292–298` `parallel_requests <= 1` → 顺序 `for` + `tqdm`，**每题**都 `_save_progress`（写盘最频繁）。
- `src/finproof/qa/processor.py:301–311` 并行：外层按 `parallel_requests` 切批（302–303），**每批新建一个** `ThreadPoolExecutor(max_workers=parallel_threads)`（304），`executor.map` 保证批内顺序与输入一致（305 注释），整批结果 `extend` 后落盘一次（309–310），`pbar.update` 按批推进（311）。
- **同步屏障**：第 N 批全部返回后才开第 N+1 批、才落盘；单题慢会拖住整批。
- `src/finproof/qa/processor.py:313` 结束后 `_calculate_statistics(..., print_stats=True)`，返回 `{"questions", "answer_details", "statistics"}`（315–319）。
- 无重试、无失败题重跑、无输入去重：同一问题在文件里出现两次会被独立处理两次（`_question_index` 不同，答案各写一份）。

### 2.6 单题包装与错误降级：`_process_single_question`（321–373）/ `_handle_processing_error`（375–413）

- `src/finproof/qa/processor.py:330–373` 用 `try/except Exception` 包住 `process_question`（331），**任何异常都不外抛**，转为一条 `error` 结果 → 批量处理不因单题失败中断。
- `src/finproof/qa/processor.py:333–355` `answer_dict` 含 `"error"` 键时也走错误分支，写一份全 `None` 的 `answer_details`（334–338）。
- `src/finproof/qa/processor.py:356` 成功时 `_create_answer_detail_ref(answer_dict, question_index)` 写 `answer_details[question_index]`，包含 `step_by_step_analysis` / `reasoning_summary` / `relevant_pages` / `response_data` / `self`（254–260）——四个键都是**直接下标**，缺键即 `KeyError`（会被外层 `except` 吃掉，该题变 error）。
- `src/finproof/qa/processor.py:375–413` `_handle_processing_error`：`import traceback` 在函数内（380），打印 4 行错误信息（392–395，**会刷屏**），写 `answer_details[i] = {"error_traceback", "self"}`，返回 `error` 文案 `f"{type(err).__name__}: {error_message}"`（403、411）。

### 2.7 统计与提交格式：`_calculate_statistics`（263–281）/ `_post_process_submission_answers`（415–466）

- `src/finproof/qa/processor.py:266` `error_count = sum(1 for q in processed_questions if "error" in q)`——**以键存在判定**，任何带 `error` 字段的题都算失败。
- `src/finproof/qa/processor.py:267` N/A 判定兼容两套命名：`(q.get("value") if "value" in q else q.get("answer")) == "N/A"`；而 `_handle_processing_error` 返回的 `value` 是 `None`（401）、`_post_process` 才把它映射为 `"N/A"`（428），所以 `na_count` 在批量路径里通常为 0，成功率会被**高估**。
- `src/finproof/qa/processor.py:268–274` `success_count = total - error - na`，`print_stats=True` 时打印三行百分比；`total_questions == 0` 时除法 `ZeroDivisionError`。
- `src/finproof/qa/processor.py:428` 提交值：有 `error` 键 → `"N/A"`，否则取 `value`/`answer`。
- `src/finproof/qa/processor.py:429–439` 从 `answer_details.$ref` 反解索引取 `step_by_step_analysis`；`ValueError/IndexError` 静默忽略（438–439）。
- `src/finproof/qa/processor.py:442–452` `value == "N/A"` → `references = []`；否则 `page_index - 1`（**1-based → 0-based**，注释 445 说明竞赛要求 0-based、调试用 1-based）。
- `src/finproof/qa/processor.py:454–464` 输出固定四字段 `{question_text, kind, value, references}`，`step_by_step_analysis` 非空时才追加 `reasoning_process`——提交文件里**没有** `reasoning_summary`。

### 2.8 落盘：`_save_progress`（468–491）

- `src/finproof/qa/processor.py:479` debug 文件名 = 主输出 `stem + "_debug" + 后缀`（如 `answers_qwen_plus.json` → `answers_qwen_plus_debug.json`）；480–481 `ensure_ascii=False, indent=2`。
- `src/finproof/qa/processor.py:483–491` `submission_file=True` 时才写主输出，结构 `{"answers": [...], "details": pipeline_details}`。
- **每批覆写同一文件**：无临时文件、无原子替换，进程被 kill 时可能留下半截 JSON（见 §6）。

### 2.9 多公司比较：`process_comparative_question`（502–567）

- `src/finproof/qa/processor.py:510–513` 调 `APIProcessor.get_rephrased_questions(original_question, companies)`（`src/finproof/llm/api.py:503`）得 `{公司名: 子问题}`。
- `src/finproof/qa/processor.py:519–530` 内层函数 `process_company_question`：取不到子问题即 `raise ValueError`（522–523）；**schema 硬编码 `"number"`**（528），与外部传入的 `schema` 无关。
- `src/finproof/qa/processor.py:532–548` 内层 `ThreadPoolExecutor()` **不设 `max_workers`**（默认 `min(32, cpu+4)`），与外层批量线程叠加；`as_completed` 收集（538），**任一公司失败即 `print` 后 `raise`**（545–548）→ 整道比较题作废。
- `src/finproof/qa/processor.py:551–555` 用 `(pdf_sha1, page_index)` 去重引用。
- `src/finproof/qa/processor.py:558–563` 汇总调用 `get_answer_from_rag_context(question=question, rag_context=individual_answers, schema="comparative")`——`rag_context` 传的是 **dict**（各公司答案结构），而正常路径传字符串；prompt 侧 `.format(context=rag_context)` 会把它 `str()` 化（`src/finproof/llm/api.py:419`）。
- `src/finproof/qa/processor.py:566` 用聚合引用**覆盖** `comparative_answer["references"]`，最终引用取自各公司分答，而非比较 LLM 的页码输出。

### 2.10 对外单问入口：`process_single_question`（622–654）

- `src/finproof/qa/processor.py:622` 签名 `(question: str, kind: str = "string")`；docstring 说 `kind` 支持 `'string'`/`'number'`/`'boolean'`/`'names'`（625），实际原样透传为 `schema` 给 prompt 构建（`src/finproof/llm/api.py:468–493` 的分支）。
- `src/finproof/qa/processor.py:630–637` 与 `process_question` 重复实现公司名抽取 + 空判；622–654 单公司直答 / 多公司比较，附带中文计时日志。
- 与 `process_question`（233–248）**逻辑几乎完全重复**，唯一差别是计时打印；改一处忘另一处是风险点。

### 2.11 对话知识注入：`DialogueKnowledgeStore`（2026-11-30 新增）

- `src/finproof/qa/processor.py:7` `from knowledge.distillation import DialogueKnowledgeStore`——**模块级 import**，`knowledge.distillation` 缺失会导致本模块整体导入失败。
- `src/finproof/qa/processor.py:43–46` 构造 `self.dialogue_knowledge_store = DialogueKnowledgeStore(dialogue_knowledge_path) if use_dialogue_knowledge and dialogue_knowledge_path else None`。两个条件缺一不可：开关为 `False` 或路径为 `None` 时 store 恒为 `None`。
- `DialogueKnowledgeStore.__init__`（`src/finproof/knowledge/distillation.py:222–227`）会**立刻 `_load()`**：文件不存在时打印「未找到历史知识库 …，跳过知识注入」并直接 `return`（230–232），不抛异常；但文件存在而 JSON 损坏时 `json.load` 会抛 `JSONDecodeError`（233–234），**整个 `QuestionsProcessor` 构造随之失败**，与“跳过注入”不是一回事。
- 注入发生在 `get_answer_for_company`（`src/finproof/qa/processor.py:184–188`）：`knowledge_block = self.dialogue_knowledge_store.build_context(question)`（185）→ 非空则 `rag_context = f"{knowledge_block}\n\n{rag_context}"`（187）→ `print(f"[对话知识] 注入历史知识 {len(knowledge_block)} 字符")`（188）。`build_context`（`src/finproof/knowledge/distillation.py:260–272`）默认 `top_k=3`、`max_chars=1200`，无命中返回 `""`，因此 186 的 `if` 为假时既不拼接也不打印。
- 注入的 query 就是**整条问题原文**（与检索 query 相同），不经过改写/重排；知识块永远拼在财报检索上下文**前面**，prompt 里仍要求「以检索到的财报原文为准」（`src/finproof/knowledge/distillation.py:264`）。
- 适用范围：所有走 `get_answer_for_company` 的路径都会注入，包括 `process_comparative_question` 为每家公司生成的子问题（`src/finproof/qa/processor.py:525–529`）；但比较题的最终汇总调用（558–563）不再额外注入。开关关闭时 store 为 `None`，184 的判断直接跳过，无额外读盘开销。

### 2.12 分级记忆：`attach_memory`（572–574）/ `answer_conversation`（576–620）（2026-11-30 新增）

- `attach_memory(manager)` 只做一件事：`self.memory_manager = manager`（574）。未挂载时 `answer_conversation` 立刻 `raise RuntimeError("未挂载记忆管理器，请先调用 attach_memory(MemoryManager())")`（589），不会静默降级。
- `answer_conversation(question, session_id="default", kind="string", company=None)`（576–582）是唯一的多轮入口：先 `ctx = self.memory_manager.build_context(session_id, question, company=company)`（590），把 `ctx["block"]` 写进 `self._pending_memory_block`（591），再复用 `get_answer_for_company`（607–609）走同一套检索/LLM/引用逻辑。
- 追问补全（593–606）：优先用入参 `company`，否则用 `ctx["last_company"]`；公司名不在问题原文里时重新抽取，并用 `query = f"{company_name} {question}"` 再检索（604），同时打印「[记忆] 追问补全」（606）。`try/finally` 保证 `_pending_memory_block` 在作答后清空（610–611），不会泄漏到下一轮。
- 写回（612–618）：`record_turn(session_id, question, answer["final_answer"], references=..., company=...)` 同时更新短期窗口与长期库；返回 `recorded` 布尔/结构。最终 `answer["memory"] = {**ctx["stats"], "recorded": recorded}`（619）——`build_context` 的 `stats` 与写回结果一起挂到答案上，供 CLI/UI 展示。
- 与 `process_single_question` 的差别只有两点：检索前注入记忆块、生成后写回记忆；**它不注入 `DialogueKnowledgeStore` 的那份历史知识以外的额外内容**，也不会重复调用 `process_single_question`（避免二次抽公司名）。

## 3. 数据流

```
data/stock_data/questions.json ──(38) _load_questions──► self.questions
      │
      ▼
process_all_questions(493) ──► process_questions_list(283)
      │  注入 _question_index(287) / 重置 answer_details(288)
      ├─ parallel_requests<=1 ──► for + tqdm(294) ────────────┐
      └─ 否则 分批(302) ──► ThreadPoolExecutor.map(304–306) ──┤
                                                              ▼
                                             _process_single_question(321)
                                               ├─ question_text/kind 取值(325–329)
                                               ├─ process_question(233)
                                               │    ├─ _extract_companies_from_subset(210) ──► subset.csv (217/220)
                                               │    ├─ get_answer_for_company(144)
                                               │    │    ├─ VectorRetriever / HybridRetriever(148–160)
                                               │    │    │        └── src/finproof/retrieval/hybrid.py →（重排时）src/finproof/retrieval/reranking.py
                                               │    │    ├─ _format_retrieval_results(76) ──► rag_context 文本
                                               │    │    ├─ 记忆块注入(182)  [answer_conversation 路径]
                                               │    │    ├─ DialogueKnowledgeStore.build_context(185)  [可选注入]
                                               │    │    ├─ APIProcessor.get_answer_from_rag_context(191)
                                               │    │    │        └── src/finproof/llm/api.py:413 → src/finproof/llm/prompts.py
                                               │    │    └─ _validate_page_references(110) + _extract_references(96)
                                               │    └─ process_comparative_question(502)
                                               │         ├─ get_rephrased_questions(510)
                                               │         ├─ 内层线程逐公司 get_answer_for_company(schema="number")(525)
                                               │         └─ get_answer_from_rag_context(schema="comparative")(558)
                                               ├─ 成功 → _create_answer_detail_ref(250) → answer_details[i]
                                               └─ 异常 → _handle_processing_error(375) → answer_details[i] = traceback
                                                              ▼
                             _save_progress(468)  每批覆写两个文件
                               ├─ ..._debug.json  {questions, answer_details, statistics}(473–481)
                               └─ answers*.json   {answers, details}（submission_file=True）(483–491)
                                      └─ _post_process_submission_answers(415)
                                             ├─ page_index - 1（1-based→0-based）(446–452)
                                             └─ N/A → references=[](442–443)
                                                              ▼
                                    _calculate_statistics(263) → stdout 统计 + 返回值
```

引用数据的三种形态（易混）：

| 形态 | 产生处 | 字段 | 页码基准 | 落盘位置 |
|---|---|---|---|---|
| 内部引用 | `_extract_references`（96–108） | `{pdf_sha1, page_index}` | 1-based | `_debug.json` 的 `questions[].references` |
| 提交引用 | `_post_process_submission_answers`（442–452） | `{pdf_sha1, page_index}` | 0-based（减 1） | 主 `answers*.json` |
| 答案详情 | `_create_answer_detail_ref`（250–261） | `step_by_step_analysis` / `reasoning_summary` / `relevant_pages` / `response_data` / `self` | 1-based | `_debug.json` 的 `answer_details[i]` |

## 4. 依赖与配置

### 4.1 导入清单（`src/finproof/qa/processor.py:1–12`）

| 类别 | 导入 | 行号 | 用途 |
|---|---|---|---|
| 标准库 | `json` | 1 | 读写 `questions.json` / 答案 / `_debug.json` |
| 标准库 | `typing.Union, Dict, List, Optional` | 2 | 全部类型标注 |
| 标准库 | `re` | 3 | 公司名抽取（`235–238`、`630–637`） |
| 标准库 | `pathlib.Path` | 4 | 所有路径统一用 `Path` |
| 标准库 | `threading` | 10 | `self._lock = threading.Lock()`（67） |
| 标准库 | `concurrent.futures` | 11 | 批量并发的 `ThreadPoolExecutor`（304、532） |
| 标准库 | `time` | 12 | 计时日志（`process_single_question`） |
| 项目内 | `VectorRetriever, HybridRetriever` | 5 | 检索器（`148–160` 构造） |
| 项目内 | `APIProcessor` | 6 | 唯一的 LLM 出口（Qwen / GPT / Gemini / IBM 统一封装） |
| 项目内 | `DialogueKnowledgeStore` | 7 | 对话知识注入（43–46 构造，185 使用；2026-11-30 新增） |
| 第三方 | `tqdm` | 8 | 进度条（294、301） |
| 第三方 | `pandas` | 9 | 读 `subset.csv`（`217`、`220`） |

> 本模块**不直接导入任何 LLM SDK**（无 `dashscope` / `openai`），所有模型调用都经 `src/finproof/llm/api.py`，
> 这是它与 `src/finproof/retrieval/hybrid.py`（直接 `import dashscope`，`src/finproof/retrieval/hybrid.py:129`）在分层上的关键差别。

### 4.2 第三方依赖（`requirements.txt`）

| 包 | 钉版 | 用在哪 |
|---|---|---|
| `pandas` | `2.2.3`（`requirements.txt:20`） | `subset.csv` → 公司名映射 |
| `tqdm` | `4.66.5`（`requirements.txt:7`） | 批量问答进度 |
| `dashscope` / `openai` | 见 `requirements.txt` | **间接**依赖：由 `src/finproof/llm/api.py` 与 `src/finproof/retrieval/hybrid.py` 使用 |

### 4.3 构造参数与默认值（`16–67`）

| 参数 | 默认值 | 落到的属性 | 作用 |
|---|---|---|---|
| `vector_db_dir` | `'./vector_dbs'` | `self.vector_db_dir`（40） | FAISS 向量库目录 |
| `documents_dir` | `'./documents'` | `self.documents_dir`（39） | 合并后的公司文档 JSON 目录（**注意不是** `chunked_reports`） |
| `questions_file_path` | `None` | 直接喂 `_load_questions`（38） | `None` 时问题列表为空（`_load_questions` 返回 `[]`） |
| `new_challenge_pipeline` | `False` | `self.new_challenge_pipeline`（48） | 提交格式开关 |
| `subset_path` | `None` | `self.subset_path`（41） | `subset.csv`，公司名抽取依赖它 |
| `parent_document_retrieval` | `False` | `self.return_parent_pages`（49） | 父文档/整页检索（见 §6 第 3 条：当前恒失效） |
| `llm_reranking` | `False` | `self.llm_reranking`（50） | 是否启用 LLM 重排（`148` 的条件之一） |
| `llm_reranking_sample_size` | `5` | `self.llm_reranking_sample_size`（51） | 重排候选池大小 |
| `top_n_retrieval` | `10` | `self.top_n_retrieval`（52） | 检索返回条数 |
| `parallel_requests` | `10` | `self.parallel_requests`（54） | 并发题数；`<=1` 时走串行分支（294） |
| `api_provider` | `'dashscope'` | `self.api_provider` + `APIProcessor(provider=...)`（55–56） | 默认走通义千问 |
| `answering_model` | `'qwen-plus'` | `self.answering_model`（53） | 作答模型（GPT-4o 走 `api_provider="openai"`） |
| `full_context` | `False` | `self.full_context`（57） | 用整份报告当上下文（见 §6 第 3 条） |
| `use_bm25_db` | `False` | `self.use_bm25_db`（58） | 启用混合检索（`148` 的条件之一） |
| `bm25_db_dir` | `None` | `self.bm25_db_dir`（59） | BM25 库目录；`use_bm25_db=True` 时**必传**，否则 `src/finproof/retrieval/hybrid.py:369` 抛 `ValueError` |
| `use_doc2query` | `False` | `self.use_doc2query`（60） | 透传给 `HybridRetriever`，BM25 改用 `{公司}_aug.pkl` |
| `use_dialogue_knowledge` | `False` | `self.dialogue_knowledge_store`（43–46） | 与下一参数同时给足才建 store，否则为 `None` |
| `dialogue_knowledge_path` | `None` | 同上 | `dialogue_knowledge.json` 路径；仅参与 store 构造 |

### 4.4 环境变量

本模块**一个都不读**。`DASHSCOPE_API_KEY` 由 `src/finproof/retrieval/hybrid.py:169` 与 `src/finproof/llm/api.py` 自行读取，
`OPENAI_API_KEY` / `GEMINI_API_KEY` 等由 `src/finproof/llm/api.py` 读取。因此问题排查时「模型报鉴权错」应去那两个文件，
不是这里。

### 4.5 落盘路径

| 产物 | 位置 | 说明 |
|---|---|---|
| 主答案文件 | `output_path`（`process_all_questions`，默认 `'questions_with_answers.json'`，`493`） | `submission_file=True` 时写 `{answers, details}`（483–491） |
| 调试文件 | `output_file.stem + "_debug" + output_file.suffix`（`478–479`） | 每批**覆写**，含 `questions` / `answer_details` / `statistics`（473–481） |
| 问题输入 | 由调用方传入（`src/finproof/pipeline.py` 传 `questions.json`） | `_load_questions`（69–74） |
| 元数据 | `subset.csv`（`217`、`220`） | 仅用于公司名抽取，支持 utf-8，失败回退 gbk（`220`） |

## 5. 调用关系

### 5.1 上游（谁调它）

| 位置 | 调用 |
|---|---|
| `src/finproof/cli.py:118–138` | CLI 命令 `process-questions`（`--config base\|pdr\|max`，可选 `--dialogue-knowledge`、`--doc2query`、`--model`） |
| `src/finproof/pipeline.py:542–561` | 批量构造 `QuestionsProcessor(...)` → `process_all_questions`（565–569） |
| `src/finproof/pipeline.py:572–593` | `Pipeline._build_processor`：为单问 / 多轮构造 `QuestionsProcessor`（`parallel_requests=1`） |
| `src/finproof/pipeline.py:638–652` | `Pipeline.answer_single_question` 构造 → `process_single_question`（649） |
| `src/finproof/pipeline.py:595–614` | `Pipeline.answer_conversation` → `attach_memory`（607）→ `answer_conversation`（608） |
| `app_streamlit.py:166` / `app_streamlit.py:181` | Web UI 的多轮 / 单问入口 |

> 本模块的方法在 `src/finproof/pipeline.py` 中被构造为 `QuestionsProcessor(...)`（`src/finproof/pipeline.py:542–561`、`572–593`），
> 参数取自 `RunConfig` 预设；`--config` 三个档位的差异正是通过 `parent_document_retrieval` / `llm_reranking` / `use_bm25_db`
> 三个布尔值传到本模块构造器；`use_doc2query` 与 `use_dialogue_knowledge` / `dialogue_knowledge_path` 也在这里透传。

### 5.2 下游（它调谁）

| 被调方 | 位置 | 用途 |
|---|---|---|
| `VectorRetriever` | `157–160` 构造，`get_answer_for_company` 内使用 | 向量检索 |
| `HybridRetriever` | `148–155` 构造（`llm_reranking or use_bm25_db` 时） | RRF 混合检索，`use_doc2query` 决定 BM25 索引变体 |
| `MemoryManager.build_context` / `record_turn` | `590` / `612` | 多轮记忆的读 / 写（2026-11-30 新增） |
| `DialogueKnowledgeStore.build_context` | `185` | 取历史知识块拼到 `rag_context` 前（2026-11-30 新增） |
| `APIProcessor.get_answer_from_rag_context` | `191`、`558` | 唯一 LLM 调用入口 |
| `APIProcessor.get_rephrased_questions` | `510` | 比较题的子问题改写 |
| `pandas.read_csv` | `217`、`220` | 读 `subset.csv`（utf-8 → gbk 回退） |

### 5.3 无 CLI 直接入口的方法

`process_single_question`（622）、`process_comparative_question`（502）、`answer_conversation`（576）只被本模块内部 / `Pipeline` 调用；
`main.py` 的 6 个命令里没有单问命令，想单独跑一题需写 Python 脚本直接实例化 `QuestionsProcessor`。

## 6. 注意事项 / 坑

1. **`schema` 形参被忽略（`528`）**：`process_comparative_question` 给每个子问题硬编码 `schema="number"`，
   调用方传进来的 `schema` 不起作用 → 所有比较题的子答案都按数值 schema 生成。
2. **`self.response_data` 跨线程共享单槽（写：`199`、`564`；读：`258`）**：
   `parallel_requests > 1` 时并发线程互相覆盖，`answer_details[i].response_data` 可能记录**别题**的原始 LLM 响应，
   导致 `_debug.json` 不可信。`self._lock`（67）只在 `answer_details[i]` 写入附近使用（253、389），保护不到这个槽。
3. **`full_context` / 父页路径下引用字段恒空**：`src/finproof/retrieval/hybrid.py:288–293`、`84–89`、`259–261` 产出的结果只有
   `distance`/`page`/`text`，没有 `sha1`/`lines`，于是 `101`、`107`、`204` 处取的 `pdf_sha1` 恒为 `""`、
   `relevant_lines` 恒为 `None`（根因在 `src/finproof/retrieval/hybrid.py` 与 `src/finproof/indexing/ingestion.py:171` 的文档结构，见 `docs/src/retrieval.md` §6）。
4. **凭空补页（`126–136`）**：LLM 返回空引用时 `_validate_page_references` 会补足 `min_pages=2` 页，
   与 `src/finproof/llm/prompts.py:364`「比较题 relevant_pages 应为空列表」的要求直接冲突，补出的假页会留在 `answer_details.relevant_pages`。
5. **日志与事实不符（`479–481` + `src/finproof/pipeline.py:570`）**：`submission_file=False` 时提交文件根本不生成，
   但 `Pipeline` 仍无条件打印 `"Answers saved to {output_path}"`。
6. **`N/A` 判定过窄（`428`、`442–452`）**：只有字符串 `"N/A"` 才会清空引用并跳过 0-based 转换；
   `value=None` 的成功路径仍会被 `-1` 改写，且 `266–268` 把它算作成功答案。
7. **空输入除零（`272–274`）**：`total_questions == 0` 且 `print_stats=True` 时 `_calculate_statistics` 抛 `ZeroDivisionError`。
8. **直接下标取键（`255–257`）**：`answer_dict['step_by_step_analysis'/'reasoning_summary'/'relevant_pages']` 缺键即 `KeyError`，
   会被 `372–373` 的 `except Exception` 吞成「错误答案」，表面看只是这题失败。
9. **比较路径线程数不受控（`532`、`538–548`、`551–555`）**：`ThreadPoolExecutor` 未传 `max_workers`，
   `as_completed` 完成顺序不定 → 聚合并发引用时顺序不可复现（只靠 key 去重保序）。
10. **页码字段无保护（`118`、`130`）**：同文件他处一律用 `.get`，这两处直接 `result['page']`，缺键即 `KeyError`；
    且 `page` 为 `None` 时也能通过校验。
11. **公司名抽取两份拷贝（`235–238` 与 `630–633`）**：逻辑重复，改一处必须同步改另一处；
    且只认英文直引号 `"`，中文引号 `“”` 抽不到（`subset.csv` 若用中文引号标注公司名会静默失败）。
12. **死字段（`66`）**：`self.detail_counter` 定义后全文件无读取点；`65` 的 `answer_details = []` 会在 `288` 被覆盖。
13. **行数口径**：`wc -l` 与 `read` 都是 654 行，文件末尾有换行符；第 654 行是 `process_single_question` 的 `return answer_dict`。
14. **对话知识注入的坑（2026-11-30 新增）**：
    - **开关与路径缺一不可**（`43–46`）：只置 `use_dialogue_knowledge=True` 而不给 `dialogue_knowledge_path`（或给 `None`）时
      store 恒为 `None`，注入静默不生效。
    - **文件缺失与文件损坏行为不同**（`src/finproof/knowledge/distillation.py:229–234`）：缺失只 `print` 后跳过；
      JSON 损坏会在 `QuestionsProcessor.__init__` 阶段抛 `JSONDecodeError`，**整个问答启动失败**。
    - **无命中完全静默**：`build_context` 返回 `""`（`src/finproof/knowledge/distillation.py:262–263`）时既不拼接也不打印；
      排查「为什么没注入」要先看构造时有没有打印「已加载历史知识 N 条」。
    - **知识路径按 `serialized` 后缀隔离**：`databases{suffix}/knowledge/dialogue_knowledge.json`（`src/finproof/pipeline.py:54–55`），
      `ser_tab` 与 `no_ser_tab` 不是同一份；用错预设会读不到文件。
    - **比较题会双重受益/双重污染**：每家公司子问题都会注入一次（`525–529`），最终比较答案（`558–563`）不再注入；
      知识若有公司特定偏差，会先影响各公司分答再被汇总。
    - **`top_k=3` / `max_chars=1200` 硬编码在 `build_context` 默认值**（`src/finproof/knowledge/distillation.py:260`），
      本文件没有透传开关，想调只能在构造器调用处改（当前未暴露参数）。
15. **记忆写回在 `finally` 之后（`610–618`）**：`_pending_memory_block` 在 `finally` 里清空，但 `record_turn` 在 `try/finally` 之后调用；
    若 `record_turn` 抛异常，本轮答案已经生成却不会返回，且短期窗口可能只写了一半（取决于 `MemoryManager` 实现）。
16. **`answer_conversation` 的 `company` 只影响记忆与检索（`594`）**：未显式给 `company` 时会用 `ctx["last_company"]` 兜底；
    如果记忆里也没有公司且问题里抽不到，直接 `ValueError`（603），不会退化成「无公司检索」。

## 7. 最小使用示例

```python
from pathlib import Path
from finproof.qa.processor import QuestionsProcessor

proc = QuestionsProcessor(
    vector_db_dir=Path("data/stock_data/databases/vector_dbs"),
    documents_dir=Path("data/stock_data/databases/company_documents"),
    questions_file_path=Path("data/stock_data/questions.json"),
    subset_path=Path("data/stock_data/subset.csv"),
    parent_document_retrieval=False,   # ⚠️ True 时见 §6 第 3 条，当前恒失效
    llm_reranking=True,                # 会构造 HybridRetriever（148）
    llm_reranking_sample_size=10,
    top_n_retrieval=10,
    parallel_requests=10,
    api_provider="dashscope",          # 或 "openai"
    answering_model="qwen-plus",      # 或 "gpt-4o-2024-08-06"
    use_bm25_db=True,                  # True 时必须给 bm25_db_dir
    bm25_db_dir=Path("data/stock_data/databases/bm25_dbs"),
    use_doc2query=False,               # True 时 BM25 用 {公司}_aug.pkl（需先跑 main.py doc2query）
    use_dialogue_knowledge=True,       # 2026-11-30 新增：注入历史对话知识
    dialogue_knowledge_path=Path("data/stock_data/databases/knowledge/dialogue_knowledge.json"),
)

proc.process_all_questions(
    output_path="data/stock_data/debug_data/answers_qwen_plus.json",
    submission_file=True,
    pipeline_details="llm = qwen-plus",
)
# 同时产出 ..._debug.json（每批覆写）与主答案文件（含 0-based page_index）
```

多轮用法（分级记忆）：

```python
from finproof.memory import MemoryManager

proc.attach_memory(MemoryManager(prefer="auto"))
ans = proc.answer_conversation("中芯国际 2024 年毛利率多少？", session_id="u1")
ans2 = proc.answer_conversation("那净利率呢？", session_id="u1")   # 自动补全公司名
print(ans2["memory"])   # {..., "recorded": ...}
```

最省事的等价方式（走 CLI，参数由 `RunConfig` 预设提供）：

```bash
python main.py process-questions --config max
python main.py process-questions --config max --dialogue-knowledge   # 注入历史对话知识
```
