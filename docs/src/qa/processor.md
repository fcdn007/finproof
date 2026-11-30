# processor.py 分析报告

> 面向：需要理解「问题集 → 检索/重排 → LLM 作答 → 提交格式 JSON」这一段，并要排查答案缺失、引用页码错乱、并发串数据、输出文件命名问题的开发者。
> 覆盖：`src/ragcy/qa/processor.py`（共 595 行），即问答层：唯一对外类 `QuestionsProcessor`。
> 最后更新：2026-11-30

## 0. 一句话定位

`QuestionsProcessor` 是 RAG 流水线的**收口层**：读 `questions.json` → 从问题文本抽公司名 → 按 `RunConfig` 选 `VectorRetriever`/`HybridRetriever` 检索 → 拼 RAG 上下文调 `APIProcessor` 生成结构化答案 → 线程池按批处理 → 每批覆写「提交文件 + debug 文件」。

```
data/stock_data/questions.json  [{text, kind}, ...]
        │  QuestionsProcessor.__init__ (16–64) → _load_questions (66–71)
        ▼
process_all_questions (486–493)
        └─ process_questions_list (276–312)        批次 = parallel_requests
              ├─ 单线程: for + tqdm (285–291)
              └─ 多线程: ThreadPoolExecutor + executor.map (292–304)
                    └─ _process_single_question (314–366)
                          ├─ 抽公司名: _extract_companies_from_subset (203–224)  [new_challenge_pipeline=True]
                          └─ process_question (226–241)
                                ├─ 1 家 → get_answer_for_company (141–201)
                                │     ├─ VectorRetriever   (154–157)   [无 rerank 且无 BM25]
                                │     ├─ HybridRetriever   (144–152)   [llm_reranking 或 use_bm25_db]
                                │     ├─ _format_retrieval_results (73–91)
                                │     ├─ DialogueKnowledgeStore.build_context (177–181)  [use_dialogue_knowledge]
                                │     ├─ APIProcessor.get_answer_from_rag_context (184–189) → src/ragcy/llm/api.py:413
                                │     └─ new_challenge_pipeline 分支: _validate_page_references (107–139)
                                │            + _extract_references (93–105) → relevant_pages / references
                                └─ ≥2 家 → process_comparative_question (495–560)
                                      ├─ get_rephrased_questions (503–506) → src/ragcy/llm/api.py:503
                                      ├─ 内层 ThreadPoolExecutor 逐公司作答 (525–541)  [schema 硬编码 "number"]
                                      └─ 再调 get_answer_from_rag_context(schema="comparative") (551–556)
        ▼
_save_progress (461–484)  每批覆写
   ├─ answers_qwen_plus_0N_debug.json  ← {questions, answer_details, statistics}   (466–474)
   └─ answers_qwen_plus_0N.json        ← {answers:[...], details}（submission_file=True）(476–484)
        ▼
_calculate_statistics (256–274)  总数 / 错误 / N-A / 成功
```

## 1. 模块职责

- **是什么**：问答编排层。把「问题集 + 向量库目录 + 公司文档目录 + 运行配置」组装成可批量执行的对象；负责公司名抽取、多公司比较题拆解、检索结果转 RAG 上下文文本、页码引用校验与 1-based→0-based 转换、答案详情（`answer_details`）内联、异常吞掉并降级为 `error`/`N/A`、每批落盘与统计打印。
- **不是什么**：不做向量化 / 建库（`src/ragcy/indexing/ingestion.py`）；不做检索实现（`src/ragcy/retrieval/hybrid.py`，本文件只按 flag 选择 retriever 子类）；不做重排算法（`src/ragcy/retrieval/reranking.py`，由 `HybridRetriever` 内部调用）；不拼 prompt、不发 HTTP（`src/ragcy/llm/prompts.py` + `src/ragcy/llm/api.py`）；不做答案质量评审或打分。
- **日志风格**：**没有模块级 logger**，所有计时/警告/错误都走 `print`（121、136、159、172、181、183、191、200、212、263–267、385–388、540、568–593），与 `src/ragcy/parsing/docling_parser.py` 的 `_log` 风格不一致。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `QuestionsProcessor` | 15–594 | 类（唯一） | 问答编排的全部逻辑，无模块级函数/常量 |

方法一览：

| 方法 | 行号 | 可见性 | 作用 |
|---|---|---|---|
| `__init__` | 16–64 | 公开 | 读问题集、建 `APIProcessor`、可选建 `DialogueKnowledgeStore` |
| `_load_questions` | 66–71 | 私有 | `json.load` 问题文件 |
| `_format_retrieval_results` | 73–91 | 私有 | 检索结果 → 带 `---` 分隔的上下文文本 |
| `_extract_references` | 93–105 | 私有 | 页码列表 → `[{pdf_sha1, page_index}]` |
| `_validate_page_references` | 107–139 | 私有 | 剔除幻觉页码、补足最小页数、截断超限 |
| `get_answer_for_company` | 141–201 | 公开 | 单公司：选检索器 → 检索 → 拼上下文（含对话知识）→ LLM → 引用后处理 |
| `_extract_companies_from_subset` | 203–224 | 私有 | 用 `subset.csv` 的 `company_name` 做长名优先包含匹配 |
| `process_question` | 226–241 | 公开 | 单问分流：单公司直答 / 多公司转比较 |
| `_create_answer_detail_ref` | 243–254 | 私有 | 写 `answer_details[i]` 并返回 `#/answer_details/i` |
| `_calculate_statistics` | 256–274 | 私有 | 统计与百分比打印 |
| `process_questions_list` | 276–312 | 公开 | 批量入口（串行/并行 + 每批落盘） |
| `_process_single_question` | 314–366 | 私有 | 单条问题包装（结构输出 + 异常兜底） |
| `_handle_processing_error` | 368–406 | 私有 | 异常 → 错误详情 + `error` 字段结果 |
| `_post_process_submission_answers` | 408–459 | 私有 | 提交 schema 归一化 + 页码 0-based |
| `_save_progress` | 461–484 | 私有 | 写 debug 文件与 submission 文件 |
| `process_all_questions` | 486–493 | 公开 | 用构造期加载的 `self.questions` 调批量入口 |
| `process_comparative_question` | 495–560 | 公开 | 多公司：改写 → 并行分答 → 汇总比较 |
| `process_single_question` | 562–594 | 公开 | 外部单问 API（`answer-single` 用），带计时代打 |

## 2. 关键类与函数详解

### 2.1 构造 `QuestionsProcessor(...)`（第 16–64 行）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `vector_db_dir` | `'./vector_dbs'` | 向量库根目录，透传 retriever |
| `documents_dir` | `'./documents'` | 分块文档目录，透传 retriever |
| `questions_file_path` | `None` | 问题 JSON；为 `None` 时 `self.questions = []`（单问模式） |
| `new_challenge_pipeline` | `False` | 切换字段命名与公司名抽取方式（见下表） |
| `subset_path` | `None` | `subset.csv`，仅 `new_challenge_pipeline=True` 时需要 |
| `parent_document_retrieval` | `False` | 存为 `self.return_parent_pages`（40），透传给检索器 |
| `llm_reranking` | `False` | 选 `HybridRetriever` 且让重排生效 |
| `llm_reranking_sample_size` | `5` | 首轮候选数（与 `RunConfig` 默认 30 不同，见 §6） |
| `top_n_retrieval` | `10` | 最终返回条数 |
| `parallel_requests` | `10` | **批次大小 = 线程数**（`<=1` 走串行） |
| `api_provider` | `"dashscope"` | 透传 `APIProcessor(provider=...)` |
| `answering_model` | `"qwen-plus"` | 作答模型名 |
| `full_context` | `False` | `True` 走 `retrieve_all`，整份报告进上下文 |
| `use_bm25_db` | `False` | 选 `HybridRetriever` 并融合 BM25 |
| `bm25_db_dir` | `None` | BM25 库目录（`use_bm25_db=True` 时必需） |
| `use_doc2query` | `False` | 透传给 `HybridRetriever`：BM25 检索改用 `{公司}_aug.pkl`（`src/ragcy/qa/processor.py:151`） |
| `use_dialogue_knowledge` | `False` | 是否注入历史对话知识；仅当它为真**且** `dialogue_knowledge_path` 非空时才建 store（43–46） |
| `dialogue_knowledge_path` | `None` | `dialogue_knowledge.json` 路径；为 `None` 时即使开关打开也不建 store |

关键实现要点：

- `src/ragcy/qa/processor.py:38` `self.questions = self._load_questions(questions_file_path)`——**构造期即读盘**，文件不存在 / 非法 JSON 直接抛 `FileNotFoundError` / `JSONDecodeError`。
- `src/ragcy/qa/processor.py:43–46` `self.dialogue_knowledge_store = DialogueKnowledgeStore(dialogue_knowledge_path) if use_dialogue_knowledge and dialogue_knowledge_path else None`——**只在这里构造一次**，后续所有问答线程共享同一个 store（详见 §2.11）。
- `src/ragcy/qa/processor.py:56` `self.openai_processor = APIProcessor(provider=api_provider)`——全文件所有 LLM 调用都经它；本文件不直接 import `openai`/`dashscope`。
- `src/ragcy/qa/processor.py:62–64` `answer_details=[]`、`detail_counter=0`、`_lock=threading.Lock()`。`answer_details` 会在 281 行被重写为定长列表；`detail_counter` **全仓无任何读取点**（死字段）；`_lock` 只保护 `answer_details[i]` 的写入（246、382）。
- `src/ragcy/qa/processor.py:49` 构造参数名 `parent_document_retrieval` 与实例属性名 `return_parent_pages` 不一致。
- `src/ragcy/qa/processor.py:192`、`557` 把 `self.openai_processor.response_data` 复制到实例属性 `self.response_data`——**跨线程共享的单槽可变属性**（见 §6）。

`new_challenge_pipeline` 开关切换的两套命名（贯穿全文件）：

| 位置 | `True`（本项目硬编码，`src/ragcy/pipeline.py:546`） | `False`（遗留路径） |
|---|---|---|
| 问题字段 | `text` / `kind`（318–319） | `question` / `schema`（321–322） |
| 公司名来源 | `_extract_companies_from_subset`（229） | `re.findall(r'"([^"]*)"', question)`（231） |
| 输出字段 | `question_text` / `kind` / `value`（333–340、350–357） | `question` / `schema` / `answer`（342–348、359–364） |
| 页码引用 | 有 `references` 与校验（193–199） | 无（`references` 缺席） |

### 2.2 检索与作答：`get_answer_for_company`（141–201）

- `src/ragcy/qa/processor.py:144–152` 判据 `llm_reranking or use_bm25_db` → `HybridRetriever(vector_db_dir, documents_dir, bm25_db_dir, use_bm25_db, llm_reranking, use_doc2query)`；两者皆假 → `VectorRetriever(vector_db_dir, documents_dir)`（154–157）。retriever **每次调用内新建**，嵌套线程下不共享。
- `src/ragcy/qa/processor.py:160–161` `full_context=True` → `retriever.retrieve_all(company_name)`，**不传 query**，整份报告全量进上下文（token 成本最高）。
- `src/ragcy/qa/processor.py:164–170` 常规路径 `retrieve_by_company_name(company_name, query=question, llm_reranking_sample_size=self.llm_reranking_sample_size, top_n=self.top_n_retrieval, return_parent_pages=self.return_parent_pages)`——**query 用整条问题原文**，无查询改写。
- `src/ragcy/qa/processor.py:173–174` 检索为空即 `raise ValueError("No relevant context found")`，由上层 `_handle_processing_error` 记为该题 error。
- `src/ragcy/qa/processor.py:176–181` **对话知识注入（2026-11-30 新增）**：先 `rag_context = self._format_retrieval_results(retrieval_results)`（176）；若 `self.dialogue_knowledge_store is not None`，调用 `knowledge_block = self.dialogue_knowledge_store.build_context(question)`（178），非空时 `rag_context = f"{knowledge_block}\n\n{rag_context}"`（180）并 `print(f"[对话知识] 注入历史知识 {len(knowledge_block)} 字符")`（181）。空知识块不拼接、不打印（`build_context` 无命中返回 `""`）。
- `src/ragcy/qa/processor.py:184–189` LLM 调用携带 `schema`（问题集里的 `kind`）与 `model=self.answering_model`。
- `src/ragcy/qa/processor.py:193–199` 仅 `new_challenge_pipeline=True` 时：取 `answer_dict["relevant_pages"]` → `_validate_page_references` → 写回 `relevant_pages`，并衍生 `relevant_lines`（198，`page_to_lines` 映射）与 `references`（199）。
- `src/ragcy/qa/processor.py:143–200` 用 `time.time()` 打 5 处中文计时日志（检索器初始化 159 / 检索 172 / 上下文 183 / LLM 191 / 总计 200），全部 `print`。

`_format_retrieval_results`（73–91）三级回退：

- `src/ragcy/qa/processor.py:83–85` `page is not None` → `Text retrieved from page {page}:`（注释说明 page 是经 markdown `# Page N` 解析出的真实 PDF 页码，优先展示）。
- `src/ragcy/qa/processor.py:86–87` 无 `page` 但有 `lines` → `Text retrieved from lines {l0}-{l1}:`。
- `src/ragcy/qa/processor.py:88–89` 两者都无 → `Text retrieved from:`。
- `src/ragcy/qa/processor.py:91` 各块以 `\n\n---\n\n` 拼接；空列表返回 `""`（75–76）。

引用后处理（仅 new challenge 路径使用）：

- `_extract_references`（93–105）：先用 `result.get("sha1", "")` 建 `page → sha1` 映射（95–100 只保留首见），再按 `pages_list` 顺序输出 `{"pdf_sha1", "page_index"}`（102–105）。
- `_validate_page_references`（107–139）：`retrieved_pages` 取自 `result['page']`（115，**直接下标**）；剔除不在检索结果里的页码并 `print` 警告（119–121）；不足 `min_pages=2` 时按检索顺序补页（123–133）；超过 `max_pages=8` 时截断（135–137）。参数 `min_pages`/`max_pages` 只在函数签名给出（107），调用点（195）用默认值。

### 2.3 公司名抽取：`_extract_companies_from_subset`（203–224）

- `src/ragcy/qa/processor.py:205` 用 `hasattr(self, 'companies_df')` 做**无锁懒加载**；多线程首次并发进入可能重复读盘（幂等，仅浪费 I/O）。
- `src/ragcy/qa/processor.py:206–207` `subset_path is None` → `raise ValueError("subset_path must be provided to use subset extraction")`。
- `src/ragcy/qa/processor.py:209–213` 先试 `utf-8`，`UnicodeDecodeError` 时打印警告并回退 `gbk`。
- `src/ragcy/qa/processor.py:216` `sorted(df['company_name'].unique(), key=len, reverse=True)`——**长名优先**，避免「中芯国际」抢先匹配掉更长的全称。
- `src/ragcy/qa/processor.py:220–222` 命中的公司名会从 `question_text` 中 `replace(company, '')` 剔除，防止同一家重复计入；副作用是**可能吃掉问题里的其他语义信息**。

### 2.4 单问分流：`process_question`（226–241）

- `src/ragcy/qa/processor.py:228–231` 两套公司名抽取；`src/ragcy/qa/processor.py:231` 遗留路径用 `re.findall(r'"([^"]*)"', question)`，公司名**必须带英文双引号**才被识别。
- `src/ragcy/qa/processor.py:233–234` 抽不到公司名 → `raise ValueError("No company name found in the question.")`。
- `src/ragcy/qa/processor.py:236–239` 恰 1 家 → `get_answer_for_company`；`src/ragcy/qa/processor.py:240–241` ≥2 家 → `process_comparative_question`。
- `src/ragcy/qa/processor.py:227` 注释写「支持多公司比较」，实际比较逻辑在 241 行委托给 `process_comparative_question`（495–560）。

### 2.5 批量与并发：`process_questions_list`（276–312）

- `src/ragcy/qa/processor.py:280` 给每题注入 `_question_index`（`{**q, "_question_index": i}`），用于 `answer_details` 定位。
- `src/ragcy/qa/processor.py:281` `self.answer_details = [None] * total_questions` **重新预分配**（丢弃构造期的 `[]`），长度恒等于输入题数（含比较题，比较题只占 1 项）。
- `src/ragcy/qa/processor.py:285–291` `parallel_requests <= 1` → 顺序 `for` + `tqdm`，**每题**都 `_save_progress`（写盘最频繁）。
- `src/ragcy/qa/processor.py:294–304` 并行：外层按 `parallel_requests` 切批（295–296），**每批新建一个** `ThreadPoolExecutor(max_workers=parallel_threads)`（297），`executor.map` 保证批内顺序与输入一致（298 注释），整批结果 `extend` 后落盘一次（302–303），`pbar.update` 按批推进（304）。
- **同步屏障**：第 N 批全部返回后才开第 N+1 批、才落盘；单题慢会拖住整批。
- `src/ragcy/qa/processor.py:306` 结束后 `_calculate_statistics(..., print_stats=True)`，返回 `{"questions", "answer_details", "statistics"}`（308–312）。
- 无重试、无失败题重跑、无输入去重：同一问题在文件里出现两次会被独立处理两次（`_question_index` 不同，答案各写一份）。

### 2.6 单题包装与错误降级：`_process_single_question`（314–366）/ `_handle_processing_error`（368–406）

- `src/ragcy/qa/processor.py:323–366` 用 `try/except Exception` 包住 `process_question`（324），**任何异常都不外抛**，转为一条 `error` 结果 → 批量处理不因单题失败中断。
- `src/ragcy/qa/processor.py:326–348` `answer_dict` 含 `"error"` 键时也走错误分支，写一份全 `None` 的 `answer_details`（327–331）。
- `src/ragcy/qa/processor.py:349` 成功时 `_create_answer_detail_ref(answer_dict, question_index)` 写 `answer_details[question_index]`，包含 `step_by_step_analysis` / `reasoning_summary` / `relevant_pages` / `response_data` / `self`（247–253）——四个键都是**直接下标**，缺键即 `KeyError`（会被外层 `except` 吃掉，该题变 error）。
- `src/ragcy/qa/processor.py:368–406` `_handle_processing_error`：`import traceback` 在函数内（373），打印 4 行错误信息（385–388，**会刷屏**），写 `answer_details[i] = {"error_traceback", "self"}`，返回 `error` 文案 `f"{type(err).__name__}: {error_message}"`（396、404）。

### 2.7 统计与提交格式：`_calculate_statistics`（256–274）/ `_post_process_submission_answers`（408–459）

- `src/ragcy/qa/processor.py:259` `error_count = sum(1 for q in processed_questions if "error" in q)`——**以键存在判定**，任何带 `error` 字段的题都算失败。
- `src/ragcy/qa/processor.py:260` N/A 判定兼容两套命名：`(q.get("value") if "value" in q else q.get("answer")) == "N/A"`；而 `_handle_processing_error` 返回的 `value` 是 `None`（394）、`_post_process` 才把它映射为 `"N/A"`（421），所以 `na_count` 在批量路径里通常为 0，成功率会被**高估**。
- `src/ragcy/qa/processor.py:261–267` `success_count = total - error - na`，`print_stats=True` 时打印三行百分比；`total_questions == 0` 时除法 `ZeroDivisionError`。
- `src/ragcy/qa/processor.py:421` 提交值：有 `error` 键 → `"N/A"`，否则取 `value`/`answer`。
- `src/ragcy/qa/processor.py:422–432` 从 `answer_details.$ref` 反解索引取 `step_by_step_analysis`；`ValueError/IndexError` 静默忽略（431–432）。
- `src/ragcy/qa/processor.py:435–445` `value == "N/A"` → `references = []`；否则 `page_index - 1`（**1-based → 0-based**，注释 438 说明竞赛要求 0-based、调试用 1-based）。
- `src/ragcy/qa/processor.py:447–457` 输出固定四字段 `{question_text, kind, value, references}`，`step_by_step_analysis` 非空时才追加 `reasoning_process`——提交文件里**没有** `reasoning_summary`。

### 2.8 落盘：`_save_progress`（461–484）

- `src/ragcy/qa/processor.py:472` debug 文件名 = 主输出 `stem + "_debug" + 后缀`（如 `answers_qwen_plus.json` → `answers_qwen_plus_debug.json`）；473–474 `ensure_ascii=False, indent=2`。
- `src/ragcy/qa/processor.py:476–484` `submission_file=True` 时才写主输出，结构 `{"answers": [...], "details": pipeline_details}`。
- **每批覆写同一文件**：无临时文件、无原子替换，进程被 kill 时可能留下半截 JSON（见 §6）。

### 2.9 多公司比较：`process_comparative_question`（495–560）

- `src/ragcy/qa/processor.py:503–506` 调 `APIProcessor.get_rephrased_questions(original_question, companies)`（`src/ragcy/llm/api.py:503`）得 `{公司名: 子问题}`。
- `src/ragcy/qa/processor.py:512–523` 内层函数 `process_company_question`：取不到子问题即 `raise ValueError`（515–516）；**schema 硬编码 `"number"`**（521），与外部传入的 `schema` 无关。
- `src/ragcy/qa/processor.py:525–541` 内层 `ThreadPoolExecutor()` **不设 `max_workers`**（默认 `min(32, cpu+4)`），与外层批量线程叠加；`as_completed` 收集（531），**任一公司失败即 `print` 后 `raise`**（538–541）→ 整道比较题作废。
- `src/ragcy/qa/processor.py:544–548` 用 `(pdf_sha1, page_index)` 去重引用。
- `src/ragcy/qa/processor.py:551–556` 汇总调用 `get_answer_from_rag_context(question=question, rag_context=individual_answers, schema="comparative")`——`rag_context` 传的是 **dict**（各公司答案结构），而正常路径传字符串；prompt 侧 `.format(context=rag_context)` 会把它 `str()` 化（`src/ragcy/llm/api.py:424`）。
- `src/ragcy/qa/processor.py:559` 用聚合引用**覆盖** `comparative_answer["references"]`，最终引用取自各公司分答，而非比较 LLM 的页码输出。

### 2.10 对外单问入口：`process_single_question`（562–594）

- `src/ragcy/qa/processor.py:562` 签名 `(question: str, kind: str = "string")`；docstring 说 `kind` 支持 `'string'`/`'number'`/`'boolean'`/`'names'`（565），实际原样透传为 `schema` 给 prompt 构建（`src/ragcy/llm/api.py:458` 起的分支）。
- `src/ragcy/qa/processor.py:570–577` 与 `process_question` 重复实现公司名抽取 + 空判；562–594 单公司直答 / 多公司比较，附带中文计时日志。
- 与 `process_question`（226–241）**逻辑几乎完全重复**，唯一差别是计时打印；改一处忘另一处是风险点。

### 2.11 对话知识注入：`DialogueKnowledgeStore`（2026-11-30 新增）

- `src/ragcy/qa/processor.py:7` 新增 `from src.dialogue_distillation import DialogueKnowledgeStore`——**模块级 import**，`dialogue_distillation` 缺失会导致本模块整体导入失败。
- `src/ragcy/qa/processor.py:43–46` 构造 `self.dialogue_knowledge_store = DialogueKnowledgeStore(dialogue_knowledge_path) if use_dialogue_knowledge and dialogue_knowledge_path else None`。两个条件缺一不可：开关为 `False` 或路径为 `None` 时 store 恒为 `None`。
- `DialogueKnowledgeStore.__init__`（`src/ragcy/knowledge/distillation.py:222–227`）会**立刻 `_load()`**：文件不存在时打印「未找到历史知识库 …，跳过知识注入」并直接 `return`（230–232），不抛异常；但文件存在而 JSON 损坏时 `json.load` 会抛 `JSONDecodeError`（233–234），**整个 `QuestionsProcessor` 构造随之失败**，与“跳过注入”不是一回事。
- 注入发生在 `get_answer_for_company`（`src/ragcy/qa/processor.py:176–181`）：`knowledge_block = self.dialogue_knowledge_store.build_context(question)`（178）→ 非空则 `rag_context = f"{knowledge_block}\n\n{rag_context}"`（180）→ `print(f"[对话知识] 注入历史知识 {len(knowledge_block)} 字符")`（181）。`build_context`（`src/ragcy/knowledge/distillation.py:260–272`）默认 `top_k=3`、`max_chars=1200`，无命中返回 `""`，因此 179 的 `if` 为假时既不拼接也不打印。
- 注入的 query 就是**整条问题原文**（与检索 query 相同），不经过改写/重排；知识块永远拼在财报检索上下文**前面**，prompt 里仍要求「以检索到的财报原文为准」（`src/ragcy/knowledge/distillation.py:264`）。
- 适用范围：所有走 `get_answer_for_company` 的路径都会注入，包括 `process_comparative_question` 为每家公司生成的子问题（`src/ragcy/qa/processor.py:518–522`）；但比较题的最终汇总调用（551–556）不再额外注入。开关关闭时 store 为 `None`，177 的判断直接跳过，无额外读盘开销。


## 3. 数据流

```
data/stock_data/questions.json ──(38) _load_questions──► self.questions
      │
      ▼
process_all_questions(486) ──► process_questions_list(276)
      │  注入 _question_index(280) / 重置 answer_details(281)
      ├─ parallel_requests<=1 ──► for + tqdm(287) ────────────┐
      └─ 否则 分批(295) ──► ThreadPoolExecutor.map(297–299) ──┤
                                                              ▼
                                             _process_single_question(314)
                                               ├─ question_text/kind 取值(318–322)
                                               ├─ process_question(226)
                                               │    ├─ _extract_companies_from_subset(203) ──► subset.csv (210/213)
                                               │    ├─ get_answer_for_company(141)
                                               │    │    ├─ VectorRetriever / HybridRetriever(144–157)
                                               │    │    │        └── src/ragcy/retrieval/hybrid.py →（重排时）src/ragcy/retrieval/reranking.py
                                               │    │    ├─ _format_retrieval_results(73) ──► rag_context 文本
                                               │    │    ├─ DialogueKnowledgeStore.build_context(178)  [可选注入]
                                               │    │    ├─ APIProcessor.get_answer_from_rag_context(184)
                                               │    │    │        └── src/ragcy/llm/api.py:413 → src/ragcy/llm/prompts.py
                                               │    │    └─ _validate_page_references(107) + _extract_references(93)
                                               │    └─ process_comparative_question(495)
                                               │         ├─ get_rephrased_questions(503)
                                               │         ├─ 内层线程逐公司 get_answer_for_company(schema="number")(518)
                                               │         └─ get_answer_from_rag_context(schema="comparative")(551)
                                               ├─ 成功 → _create_answer_detail_ref(243) → answer_details[i]
                                               └─ 异常 → _handle_processing_error(368) → answer_details[i] = traceback
                                                              ▼
                             _save_progress(461)  每批覆写两个文件
                               ├─ ..._debug.json  {questions, answer_details, statistics}(466–474)
                               └─ answers*.json   {answers, details}（submission_file=True）(476–484)
                                      └─ _post_process_submission_answers(408)
                                             ├─ page_index - 1（1-based→0-based）(439–445)
                                             └─ N/A → references=[](435–436)
                                                              ▼
                                    _calculate_statistics(256) → stdout 统计 + 返回值
```

引用数据的三种形态（易混）：

| 形态 | 产生处 | 字段 | 页码基准 | 落盘位置 |
|---|---|---|---|---|
| 内部引用 | `_extract_references`（93–105） | `{pdf_sha1, page_index}` | 1-based | `_debug.json` 的 `questions[].references` |
| 提交引用 | `_post_process_submission_answers`（439–445） | `{pdf_sha1, page_index}` | 0-based（减 1） | 主 `answers*.json` |
| 答案详情 | `_create_answer_detail_ref`（243–254） | `step_by_step_analysis` / `reasoning_summary` / `relevant_pages` / `response_data` / `self` | 1-based | `_debug.json` 的 `answer_details[i]` |

## 4. 依赖与配置

### 4.1 导入清单（`src/ragcy/qa/processor.py:1–12`）

| 类别 | 导入 | 行号 | 用途 |
|---|---|---|---|
| 标准库 | `json` | 1 | 读写 `questions.json` / 答案 / `_debug.json` |
| 标准库 | `typing.Union, Dict, List, Optional` | 2 | 全部类型标注 |
| 标准库 | `re` | 3 | 公司名抽取（`228–231`、`570–577`） |
| 标准库 | `pathlib.Path` | 4 | 所有路径统一用 `Path` |
| 标准库 | `threading` | 10 | `self._lock = threading.Lock()`（62） |
| 标准库 | `concurrent.futures` | 11 | 批量并发的 `ThreadPoolExecutor`（297、525） |
| 标准库 | `time` | 12 | 计时日志（`process_single_question`） |
| 项目内 | `VectorRetriever, HybridRetriever` | 5 | 检索器（`144–157` 构造） |
| 项目内 | `APIProcessor` | 6 | 唯一的 LLM 出口（Qwen / GPT / Gemini / IBM 统一封装） |
| 项目内 | `DialogueKnowledgeStore` | 7 | 对话知识注入（43–46 构造，178 使用；2026-11-30 新增） |
| 第三方 | `tqdm` | 8 | 进度条（287、294） |
| 第三方 | `pandas` | 9 | 读 `subset.csv`（`210`、`219`） |

> 本模块**不直接导入任何 LLM SDK**（无 `dashscope` / `openai`），所有模型调用都经 `src/ragcy/llm/api.py`，
> 这是它与 `src/ragcy/retrieval/hybrid.py`（直接 `import dashscope`，`src/ragcy/retrieval/hybrid.py:129`）在分层上的关键差别。

### 4.2 第三方依赖（`requirements.txt`）

| 包 | 钉版 | 用在哪 |
|---|---|---|
| `pandas` | `2.2.3`（`requirements.txt:20`） | `subset.csv` → 公司名映射 |
| `tqdm` | `4.66.5`（`requirements.txt:7`） | 批量问答进度 |
| `dashscope` / `openai` | 见 `requirements.txt` | **间接**依赖：由 `src/ragcy/llm/api.py` 与 `src/ragcy/retrieval/hybrid.py` 使用 |

### 4.3 构造参数与默认值（`16–64`）

| 参数 | 默认值 | 落到的属性 | 作用 |
|---|---|---|---|
| `vector_db_dir` | `'./vector_dbs'` | `self.vector_db_dir`（40） | FAISS 向量库目录 |
| `documents_dir` | `'./documents'` | `self.documents_dir`（39） | 合并后的公司文档 JSON 目录（**注意不是** `chunked_reports`） |
| `questions_file_path` | `None` | 直接喂 `_load_questions`（38） | `None` 时问题列表为空（`_load_questions` 返回 `[]`） |
| `new_challenge_pipeline` | `False` | `self.new_challenge_pipeline`（48） | 提交格式开关 |
| `subset_path` | `None` | `self.subset_path`（41） | `subset.csv`，公司名抽取依赖它 |
| `parent_document_retrieval` | `False` | `self.return_parent_pages`（49） | 父文档/整页检索（见 §6 第 3 条：当前恒失效） |
| `llm_reranking` | `False` | `self.llm_reranking`（50） | 是否启用 LLM 重排（`144` 的条件之一） |
| `llm_reranking_sample_size` | `5` | `self.llm_reranking_sample_size`（51） | 重排候选池大小 |
| `top_n_retrieval` | `10` | `self.top_n_retrieval`（52） | 检索返回条数 |
| `parallel_requests` | `10` | `self.parallel_requests`（54） | 并发题数；`<=1` 时走串行分支（287） |
| `api_provider` | `'dashscope'` | `self.api_provider` + `APIProcessor(provider=...)`（55–56） | 默认走通义千问 |
| `answering_model` | `'qwen-plus'` | `self.answering_model`（53） | 作答模型（GPT-4o 走 `api_provider="openai"`） |
| `full_context` | `False` | `self.full_context`（57） | 用整份报告当上下文（见 §6 第 3 条） |
| `use_bm25_db` | `False` | `self.use_bm25_db`（58） | 启用混合检索（`144` 的条件之一） |
| `bm25_db_dir` | `None` | `self.bm25_db_dir`（59） | BM25 库目录；`use_bm25_db=True` 时**必传**，否则 `src/ragcy/retrieval/hybrid.py:324–325` 抛 `ValueError` |
| `use_doc2query` | `False` | `self.use_doc2query`（60） | 透传给 `HybridRetriever`，BM25 改用 `{公司}_aug.pkl` |
| `use_dialogue_knowledge` | `False` | `self.dialogue_knowledge_store`（43–46） | 与下一参数同时给足才建 store，否则为 `None` |
| `dialogue_knowledge_path` | `None` | 同上 | `dialogue_knowledge.json` 路径；仅参与 store 构造 |

### 4.4 环境变量

本模块**一个都不读**。`DASHSCOPE_API_KEY` 由 `src/ragcy/retrieval/hybrid.py:129–130` 与 `src/ragcy/llm/api.py` 自行读取，
`OPENAI_API_KEY` / `GEMINI_API_KEY` 等由 `src/ragcy/llm/api.py` 读取。因此问题排查时「模型报鉴权错」应去那两个文件，
不是这里。

### 4.5 落盘路径

| 产物 | 位置 | 说明 |
|---|---|---|
| 主答案文件 | `output_path`（`process_all_questions`，默认 `'questions_with_answers.json'`，`486`） | `submission_file=True` 时写 `{answers, details}`（476–484） |
| 调试文件 | `output_file.stem + "_debug" + output_file.suffix`（`471–472`） | 每批**覆写**，含 `questions` / `answer_details` / `statistics`（466–474） |
| 问题输入 | 由调用方传入（`src/ragcy/pipeline.py` 传 `questions.json`） | `_load_questions`（66–71） |
| 元数据 | `subset.csv`（`210`、`219`） | 仅用于公司名抽取，支持 utf-8，失败回退 gbk（`213`） |

## 5. 调用关系

### 5.1 上游（谁调它）

| 位置 | 调用 |
|---|---|
| `src/ragcy/cli.py:115–135` | CLI 命令 `process-questions`（`--config base\|pdr\|max`，可选 `--dialogue-knowledge`、`--doc2query`、`--model`） |
| `src/ragcy/pipeline.py:542–561` | 批量构造 `QuestionsProcessor(...)` → `process_all_questions`（565–569） |
| `src/ragcy/pipeline.py:579–598` | `Pipeline.answer_single_question` 构造 → `process_single_question`（602） |
| `app_streamlit.py:32` | `pipeline.answer_single_question(question, kind="string")`（Web UI） |

> 本模块的方法在 `src/ragcy/pipeline.py` 中被构造为 `QuestionsProcessor(...)`（`src/ragcy/pipeline.py:542–561`、`579–598`），
> 参数取自 `RunConfig` 预设；`--config` 三个档位的差异正是通过 `parent_document_retrieval` / `llm_reranking` / `use_bm25_db`
> 三个布尔值传到本模块构造器；`use_doc2query` 与 `use_dialogue_knowledge` / `dialogue_knowledge_path` 也在这里透传。

### 5.2 下游（它调谁）

| 被调方 | 位置 | 用途 |
|---|---|---|
| `VectorRetriever` | `154–157` 构造，`get_answer_for_company` 内使用 | 向量检索 |
| `HybridRetriever` | `144–152` 构造（`llm_reranking or use_bm25_db` 时） | RRF 混合检索，`use_doc2query` 决定 BM25 索引变体 |
| `DialogueKnowledgeStore.build_context` | `178` | 取历史知识块拼到 `rag_context` 前（2026-11-30 新增） |
| `APIProcessor.get_answer_from_rag_context` | `184`、`551` | 唯一 LLM 调用入口 |
| `APIProcessor.get_rephrased_questions` | `503` | 比较题的子问题改写 |
| `pandas.read_csv` | `210`、`213` | 读 `subset.csv`（utf-8 → gbk 回退） |

### 5.3 无 CLI 直接入口的方法

`process_single_question`（562）、`process_comparative_question`（495）只被本模块内部调用；
`main.py` 的 6 个命令里没有单问命令，想单独跑一题需写 Python 脚本直接实例化 `QuestionsProcessor`。

## 6. 注意事项 / 坑

1. **`schema` 形参被忽略（`521`）**：`process_comparative_question` 给每个子问题硬编码 `schema="number"`，
   调用方传进来的 `schema` 不起作用 → 所有比较题的子答案都按数值 schema 生成。
2. **`self.response_data` 跨线程共享单槽（写：`192`、`557`；读：`251`）**：
   `parallel_requests > 1` 时并发线程互相覆盖，`answer_details[i].response_data` 可能记录**别题**的原始 LLM 响应，
   导致 `_debug.json` 不可信。`self._lock`（62）只在 `answer_details[i]` 写入附近使用（246、382），保护不到这个槽。
3. **`full_context` / 父页路径下引用字段恒空**：`src/ragcy/retrieval/hybrid.py:288–293`、`84–89`、`259–261` 产出的结果只有
   `distance`/`page`/`text`，没有 `sha1`/`lines`，于是 `98`、`104`、`197` 处取的 `pdf_sha1` 恒为 `""`、
   `relevant_lines` 恒为 `None`（根因在 `src/ragcy/retrieval/hybrid.py` 与 `src/ragcy/indexing/ingestion.py:171` 的文档结构，见 `docs/src/retrieval.md` §6）。
4. **凭空补页（`123–133`）**：LLM 返回空引用时 `_validate_page_references` 会补足 `min_pages=2` 页，
   与 `src/ragcy/llm/prompts.py:364`「比较题 relevant_pages 应为空列表」的要求直接冲突，补出的假页会留在 `answer_details.relevant_pages`。
5. **日志与事实不符（`472–474` + `src/ragcy/pipeline.py:570`）**：`submission_file=False` 时提交文件根本不生成，
   但 `Pipeline` 仍无条件打印 `"Answers saved to {output_path}"`。
6. **`N/A` 判定过窄（`421`、`435–445`）**：只有字符串 `"N/A"` 才会清空引用并跳过 0-based 转换；
   `value=None` 的成功路径仍会被 `-1` 改写，且 `259–261` 把它算作成功答案。
7. **空输入除零（`265–267`）**：`total_questions == 0` 且 `print_stats=True` 时 `_calculate_statistics` 抛 `ZeroDivisionError`。
8. **直接下标取键（`248–250`）**：`answer_dict['step_by_step_analysis'/'reasoning_summary'/'relevant_pages']` 缺键即 `KeyError`，
   会被 `365–366` 的 `except Exception` 吞成「错误答案」，表面看只是这题失败。
9. **比较路径线程数不受控（`525`、`531–541`、`544–548`）**：`ThreadPoolExecutor` 未传 `max_workers`，
   `as_completed` 完成顺序不定 → 聚合并发引用时顺序不可复现（只靠 key 去重保序）。
10. **页码字段无保护（`115`、`127`）**：同文件他处一律用 `.get`，这两处直接 `result['page']`，缺键即 `KeyError`；
    且 `page` 为 `None` 时也能通过校验。
11. **公司名抽取两份拷贝（`228–231` 与 `570–573`）**：逻辑重复，改一处必须同步改另一处；
    且只认英文直引号 `"`，中文引号 `“”` 抽不到（`subset.csv` 若用中文引号标注公司名会静默失败）。
12. **死字段（`63`）**：`self.detail_counter` 定义后全文件无读取点；`62` 的 `answer_details = []` 会在 `281` 被覆盖。
13. **行数口径**：`wc -l` 报 594，但 `read` 显示 595 行——第 595 行是仅含空格的空行且无结尾换行符。
14. **对话知识注入的坑（2026-11-30 新增）**：
    - **开关与路径缺一不可**（`43–46`）：只置 `use_dialogue_knowledge=True` 而不给 `dialogue_knowledge_path`（或给 `None`）时
      store 恒为 `None`，注入静默不生效。
    - **文件缺失与文件损坏行为不同**（`src/ragcy/knowledge/distillation.py:229–234`）：缺失只 `print` 后跳过；
      JSON 损坏会在 `QuestionsProcessor.__init__` 阶段抛 `JSONDecodeError`，**整个问答启动失败**。
    - **无命中完全静默**：`build_context` 返回 `""`（`src/ragcy/knowledge/distillation.py:262–263`）时既不拼接也不打印；
      排查「为什么没注入」要先看构造时有没有打印「已加载历史知识 N 条」。
    - **知识路径按 `serialized` 后缀隔离**：`databases{suffix}/knowledge/dialogue_knowledge.json`（`src/ragcy/pipeline.py:54–55`），
      `ser_tab` 与 `no_ser_tab` 不是同一份；用错预设会读不到文件。
    - **比较题会双重受益/双重污染**：每家公司子问题都会注入一次（`518–522`），最终比较答案（`551–556`）不再注入；
      知识若有公司特定偏差，会先影响各公司分答再被汇总。
    - **`top_k=3` / `max_chars=1200` 硬编码在 `build_context` 默认值**（`src/ragcy/knowledge/distillation.py:260`），
      本文件没有透传开关，想调只能在构造器调用处改（当前未暴露参数）。

## 7. 最小使用示例

```python
from pathlib import Path
from src.questions_processing import QuestionsProcessor

proc = QuestionsProcessor(
    vector_db_dir=Path("data/stock_data/databases/vector_dbs"),
    documents_dir=Path("data/stock_data/databases/company_documents"),
    questions_file_path=Path("data/stock_data/questions.json"),
    subset_path=Path("data/stock_data/subset.csv"),
    parent_document_retrieval=False,   # ⚠️ True 时见 §6 第 3 条，当前恒失效
    llm_reranking=True,                # 会构造 HybridRetriever（144）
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

最省事的等价方式（走 CLI，参数由 `RunConfig` 预设提供）：

```bash
python main.py process-questions --config max
python main.py process-questions --config max --dialogue-knowledge   # 注入历史对话知识
```
