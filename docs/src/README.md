# `src/` 模块文档索引

> 面向：第一次接触本仓库、或要改动 `src/` 下某个模块的开发者。
> 覆盖：`src/` 下全部 32 个功能模块（另有 13 个 `__init__.py`），共 45 个 Python 文件 / 11182 行，每个模块一份独立分析文档（33 份，含 `__init__.md`）+ 1 份索引（本文件），共 34 份。
> 最后更新：2026-11-30（全量复核：按当前源码逐份校对符号表与行号；新增 `memory/skill.py` 与 `agent/` / `evaluation/` / `memory/` 文档）

> Web 层（`backend/` FastAPI + `web/` Next.js）不在本目录的模块索引范围内，见 [../web.md](../web.md)。
本目录是「一个脚本一个 md」的产物：每份文档只讲一个模块，骨架统一为
**§0 一句话定位（含 ASCII 数据流图）→ §1 模块职责 → §2 关键类与函数详解 → §3 数据流 → §4 依赖与配置 → §5 调用关系 → §6 注意事项 / 坑 → §7 最小使用示例**。
更宏观的一体化视角请见上级目录的 [`../pipeline_analysis_report.md`](../pipeline_analysis_report.md)（全流水线报告）。

## 模块清单

| 模块 | 行数 | 一句话定位 | 文档 |
|---|---|---|---|
| `src/__init__.py` | 0 | 包标记，使 `from xxx import yyy` 成立 | [__init__.md](__init__.md) |
| `src/finproof/cli.py` | 578 | Click 命令层：16 个顶层命令 + `kb-version` 3 / `eval` 2 / `memory` 2 / `skill` 3 个子命令，只做参数解析与配置覆写 | [cli.md](cli.md) |
| `src/finproof/pipeline.py` | 714 | 总编排：`PipelineConfig` 路径派生 + 数据库检测 + 增量状态机 + 各阶段方法 | [pipeline.md](pipeline.md) |
| `src/finproof/parsing/mineru_parser.py` | 385 | **解析主链路**：MinerU 云端解析（本地 PDF 直传、无 OSS、200 页以上本地拆分、content_list 补页码） | [parsing/mineru_parser.md](parsing/mineru_parser.md) |
| `src/finproof/parsing/docling_parser.py` | 559 | 解析备用通道：Docling 本地解析 PDF → 结构化 JSON（`--parser docling`） | [parsing/docling_parser.md](parsing/docling_parser.md) |
| `src/finproof/parsing/parsed_merger.py` | 435 | 把 `01_parsed_reports/*.json` 规整成 markdown（仅 Docling 通道） | [parsing/parsed_merger.md](parsing/parsed_merger.md) |
| `src/finproof/chunking/splitter.py` | 252 | 按 `# Page N` 页标记切 chunk（tiktoken 计数），并输出整页文本供父页面补全 | [chunking/splitter.md](chunking/splitter.md) |
| `src/finproof/chunking/doc2query.py` | 196 | 为每个 chunk 生成投资者问题，写回 `generated_questions` 供增强 BM25 索引 | [chunking/doc2query.md](chunking/doc2query.md) |
| `src/finproof/tables/serializer.py` | 338 | Docling 通道的表格 LLM 序列化（`gpt-4o-mini` 把表格转自然语言，仅 `--config ser_tab` 用） | [tables/serializer.md](tables/serializer.md) |
| `src/finproof/indexing/ingestion.py` | 214 | 建公司级索引：FAISS 向量库 + BM25 库（content / Doc2Query 增强）+ 合并后的 `company_documents` | [indexing/ingestion.md](indexing/ingestion.md) |
| `src/finproof/indexing/tokenization.py` | 36 | BM25 中文友好分词（CJK 重叠二元组），索引/查询共用 | [indexing/tokenization.md](indexing/tokenization.md) |
| `src/finproof/retrieval/hybrid.py` | 480 | 混合检索：向量 / BM25 双路召回 + 召回放大 + RRF 融合 + 父页面补全 | [retrieval/hybrid.md](retrieval/hybrid.md) |
| `src/finproof/retrieval/reranking.py` | 385 | 检索结果重排：LLM 打分（JSON 解析 + 兜底）+ distance 归一化加权 | [retrieval/reranking.md](retrieval/reranking.md) |
| `src/finproof/observability/tracing.py` | 98 | LangSmith 链路追踪：可关的 `@traced` 装饰器 + `init_tracing` + token 用量上报 | [observability/tracing.md](observability/tracing.md) |
| `src/finproof/qa/processor.py` | 654 | 问答主循环：检索 → 分题型生成 → 页码校验 → 落盘；多轮入口 `answer_conversation` | [qa/processor.md](qa/processor.md) |
| `src/finproof/llm/client.py` | 145 | 公共底座：DashScope `chat()` / `chat_json()` + `extract_json_object()` + 幂等 `ensure_env()` | [llm/client.md](llm/client.md) |
| `src/finproof/llm/api.py` | 751 | OpenAI 同步 / 异步批量请求封装（问答与序列化的底层调用） | [llm/api.md](llm/api.md) |
| `src/finproof/llm/parallel.py` | 398 | 异步请求并发处理器（限流 / 重试 / 断点续传） | [llm/parallel.md](llm/parallel.md) |
| `src/finproof/llm/prompts.py` | 508 | 所有 LLM 结构化输出 Schema 与提示词模板（含五套分题型 Prompt） | [llm/prompts.md](llm/prompts.md) |
| `src/finproof/knowledge/health.py` | 321 | 知识库健康度体检：缺失 / 时效 / 冲突三项 + 加权评分 | [knowledge/health.md](knowledge/health.md) |
| `src/finproof/knowledge/distillation.py` | 296 | 对话知识沉淀：历史问答 → 可复用知识 → 回灌 `rag_context` | [knowledge/distillation.md](knowledge/distillation.md) |
| `src/finproof/knowledge/versioning.py` | 468 | 切片版本快照（分块 + 索引）与 A/B 对比（统计 + 检索差异） | [knowledge/versioning.md](knowledge/versioning.md) |
| `src/finproof/memory/short_term.py` | 325 | 短期记忆：轮次窗口 + token 预算双约束；超限折叠成摘要，摘要带 `msg-NNN` 原文编号可回溯 | [memory/short_term.md](memory/short_term.md) |
| `src/finproof/memory/long_term.py` | 483 | 长期记忆：Elasticsearch / SQLite FTS5 双后端，ES 不可用自动降级 | [memory/long_term.md](memory/long_term.md) |
| `src/finproof/memory/manager.py` | 280 | 记忆编排：短期 + 长期 + 会话持久化，产出注入块与 token 账本 | [memory/manager.md](memory/manager.md) |
| `src/finproof/memory/skill.py` | 264 | 方法库：会话结束后提炼可复用的核对方法，写成 `SKILL.md`（占位符化 + 步骤 3–5 条 + 来源编号） | [memory/skill.md](memory/skill.md) |
| `src/finproof/evaluation/metrics.py` | 105 | 检索指标：Hit@k / MRR / NDCG / Recall，页码级对齐 | [evaluation/metrics.md](evaluation/metrics.md) |
| `src/finproof/evaluation/dataset.py` | 138 | 评估集构建：从 Doc2Query 问题分层抽样，gold 用 `(sha1, page)` | [evaluation/dataset.md](evaluation/dataset.md) |
| `src/finproof/evaluation/runner.py` | 196 | 评估执行器：6 种检索配置对比，产出 Markdown + JSON 报告 | [evaluation/runner.md](evaluation/runner.md) |
| `src/finproof/evaluation/tracing.py` | 193 | 可选 LangSmith 上报：数据集幂等写入 + 实验回传（未配置时静默跳过） | [evaluation/tracing.md](evaluation/tracing.md) |
| `src/finproof/agent/tools.py` | 304 | Agent 工具集：7 个知识库工具，包装成 function-calling schema | [agent/tools.md](agent/tools.md) |
| `src/finproof/agent/planner.py` | 208 | 反应式 ReAct 循环：DashScope 兼容模式 function calling，多步取证 + 失败重试 + 记忆与方法清单注入 | [agent/planner.md](agent/planner.md) |
| `src/finproof/agent/graph.py` | 286 | **三层混合智能体**：协调层路由 + 反应式快答 + 深思熟虑（拆子任务 → 逐个取证 → 汇总报告），LangGraph 编排 | [agent/graph.md](agent/graph.md) |
> 行数为 `wc -l` 口径，与本轮源码逐一对齐（32 份模块合计 10780 行，加 12 个 `__init__.py` 共 10872 行）。文档中所有 `src/xxx.py:行号` 引用均经脚本校验未越界。

## 建议阅读顺序（按数据流）

```
① PDF → Markdown   parsing/mineru_parser.py（默认；Docling 备用）
② markdown → 分块  chunking/splitter.py
③ 问题增强（可选）  chunking/doc2query.py  ←→  llm/client.py（公共底座）
④ 建索引           indexing/ingestion.py  ←→  indexing/tokenization.py
⑤ 检索             retrieval/hybrid.py  →  retrieval/reranking.py
⑥ 问答             qa/processor.py  ←→  llm/prompts.py
⑦ 运维与增强       knowledge/health.py ／ distillation.py ／ versioning.py
⑧ 多轮与记忆       memory/short_term.py → long_term.py → manager.py → skill.py
⑨ 效果评估         evaluation/dataset.py → runner.py → metrics.py（可选 tracing.py）
⑩ Agent 模式       agent/tools.py → agent/planner.py → agent/graph.py ← pipeline.ask_agent(mode=)
⑪ 底层与编排       llm/api.py ／ llm/parallel.py ／ tables/serializer.py ／ pipeline.py ／ cli.py
```

## 跨模块交叉验证过的重点问题

以下问题在**多个模块的文档中被独立指出并相互印证**（行号均已核对），按影响面排序。它们是「文档的结论」而非改动清单，修与不修由需求决定。

### A. 「LLM 重排」相关（**已修复主体问题**，剩余为调优项）

| 位置 | 状态 | 说明 |
|---|---|---|
| `src/finproof/retrieval/reranking.py` 的 `get_rank_for_single_block` / `get_rank_for_multiple_blocks` | ✅ 已修复 | dashscope 两条路径原先把 `relevance_score` 硬编码为 `0.0`，默认配置下 `combined_score = 0.3 * distance`，LLM 分数完全不参与排序。现在改用「带 JSON Schema 的提示词 + `extract_json_object()` 解析 + `fallback_score()` 兜底」，实测相关块 1.0、无关块 0.0 |
| `src/finproof/retrieval/reranking.py` 的 `rerank_documents` | ✅ 已修复 | `distance` 在 BM25 路径是未归一化原始分（13~17），与 `[0,1]` 的 LLM 分加权会压倒 LLM 项；现在先做 min-max 归一化再融合，融合分落在 `[0,1]` |
| PDR 整页结果的来源字段 | ✅ 已修复 | 整页分支（BM25 / 向量两条）原来只返回 `{distance, page, text}`，现在补 `sha1` / `file_name`；`seen_pages` 去重键也从「页码」改为「`(sha1, page)`」，避免同一公司多份报告的第 1 页互相覆盖 |
| 重排候选池 | ✅ 已修复 | 原来两路召回各取 `llm_reranking_sample_size` 条、融合后又截断到同一个数，候选池就是「两路 top-N 的交集」。现新增 `recall_expansion=2`：各取 `2N` 条再融合，仍截断到 `N` 送去重排，LLM 调用次数不变 |
| 兜底分数 | ✅ 已修复 | 模型不吐 JSON 时原来整批判 0 分（等于直接排到最后）。现在返回 `None`，由 `rerank_documents` 退回归一化向量分，并打 `rerank_fallback: True` 标记 + 告警 |
| `src/finproof/retrieval/hybrid.py:343` | ⚠️ 仍在 | `retrieve_all` 把每条结果的 `"distance"` 硬编码为 `0.5`；归一化时 span=0 会统一取 1.0，对排序无影响但语义仍误导 |

### B. 父页 / 全文检索分支（**主体已修复**，仅剩 `retrieve_all` 的健壮性）

| 位置 | 状态 | 说明 |
|---|---|---|
| `company_documents` 缺 `pages` | ✅ 已修复 | 原先合并文档只写 `content.chunks`，`pages` 一直是空的 → PDR 形同虚设。现在 `src/finproof/chunking/splitter.py` 的 `split_markdown_pages()` + `src/finproof/indexing/ingestion.py` 的 `_merge_company_pages()` 会写入整页文本，实测 290 页、唯一 `(sha1,page)` 组合 290 |
| `src/finproof/retrieval/hybrid.py` 的父页匹配 | ✅ 已修复 | 新增 `find_parent_page()`，按 `(sha1, page)` 匹配（原来只比页码，同一公司多份报告会串号） |
| 整页结果缺 `sha1`/`file_name` | ✅ 已修复 | 两条 PDR 分支现在都带来源字段，`references[*].pdf_sha1` 不再恒为空（实测 5 题全部非空） |
| `retrieve_all` 的 `["pages"]` | ⚠️ 仍在 | 直接 `document["content"]["pages"]`（无默认值），旧产物（没有 pages 字段）会 `KeyError`；`full_context=True` 时才会走到 |

### C. 表格序列化会静默丢表、且不可重复运行

| 位置 | 问题 |
|---|---|
| `src/finproof/tables/serializer.py:206` | `zip(table_indices, results)` 在 `results` 变短（`src/finproof/llm/api.py:627` 解析失败会 `continue`）时静默截断，末尾若干表格的 `serialized` 永不写入 |
| `src/finproof/tables/serializer.py:246–247` | 直接以 `'w'` 覆盖 `01_parsed_reports/*.json`：无备份、无幂等保护 → 中断留下半截 JSON，重复运行重复计费 |
| `src/finproof/tables/serializer.py:66–70`、`src/finproof/tables/serializer.py:87–88` | `current_table_position` 为 `-1` 时 `context_before = page_content[0:-1]`，整页被塞进提示词 |

### D. 分块层的「死代码闭环」

| 位置 | 问题 |
|---|---|
| `src/finproof/chunking/splitter.py:94–130` | `split_all_reports` 全仓零调用者，连带 `_split_report`(37–67)、`_get_serialized_tables_by_page`(12–35)、`_split_page`(76–91) 全不可达 → 类注释 `src/finproof/chunking/splitter.py:10` 宣称的「按页分块、表格插入、token 统计」实际都不生效；活路径 `split_markdown_reports`(180) 按**行**切、不插表格 |
| `src/finproof/chunking/splitter.py:177` | `i += chunk_size - chunk_overlap`，当 `chunk_overlap >= chunk_size` 时死循环（无参数校验） |
| `src/finproof/chunking/splitter.py:171` | 原文无 `# Page N` 标记时 `page` 字段回落为 **markdown 行号**，字段名却叫 `page` → 评测页码错乱 |
| `src/finproof/chunking/splitter.py:204` | `if 'sha1' in row` 依赖 `iterrows()` 的 Series index；语义脆弱，应写 `'sha1' in df.columns` |

### E. 建库 / 状态机的静默失败

| 位置 | 问题 |
|---|---|
| `src/finproof/indexing/ingestion.py:53–54` + `src/finproof/indexing/ingestion.py:98` | 某公司全为空白 chunk 时 `text_chunks=[]` → `BM25Okapi([])` 在 `rank_bm25.py:101` 抛 `ZeroDivisionError`（已实测），本模块无捕获 |
| `src/finproof/indexing/ingestion.py:133` | `model="text-embedding-v1"` 参数从未被使用，实际写死 `src/finproof/indexing/ingestion.py:158` 的枚举 → 换模型无效 |
| `src/finproof/indexing/ingestion.py:181` | 注释称「内积（余弦距离）」，但 `faiss.IndexFlatIP` 未做 L2 归一化 |
| `src/finproof/indexing/ingestion.py:114–120` + `src/finproof/retrieval/hybrid.py:66–68` | **BM25 有 content / augmented 两套索引**（`{公司}.pkl` 与 `{公司}_aug.pkl`）：使用 `--doc2query` 时必须先跑 `doc2query` 命令再跑 `build-bm25 --doc2query`，否则会因为找不到 `_aug.pkl` 报错（读侧只 warning 后跳过，最终表现为 `No relevant context found`） |
| `src/finproof/pipeline.py:438` | 补建 BM25 后不调 `_update_state`，`stages` 里永远没有 `bm25` 键；而 `src/finproof/pipeline.py:344` 凭该键判新鲜 → `process_reports --config max` 每次都重建 BM25 |
| `src/finproof/pipeline.py:71` | 默认参数 `run_config=RunConfig()` 在导入期求值，被所有未显式传参的实例**共享**（配合 `src/finproof/pipeline.py:458/461/478/491` 的模块级单例预设，原地修改会串味） |
| `src/finproof/pipeline.py:171` vs `src/finproof/parsing/parsed_merger.py:433` | 两个产出方写同一目录 `03_reports_markdown`，但命名规则不同（`{pdf_stem}.md` vs `{sha1_name}.md`），且前者不更新状态 |

### F. 问答层的并发与计数

| 位置 | 问题 |
|---|---|
| `src/finproof/qa/processor.py:176`／`:541` 写、`:235` 读 | `self.response_data` 是跨线程共享的单槽 → `parallel_requests > 1` 时 `answer_details[i].response_data` 会串入别题的原始响应 |
| `src/finproof/qa/processor.py:505` | `process_comparative_question` 的 `schema` 形参被忽略，子问题硬编码 `schema="number"` |
| `src/finproof/qa/processor.py:113–123` | LLM 返回空引用时凭空补足 `min_pages=2` 页，与 `src/finproof/llm/prompts.py:364`「比较题要求空列表」冲突 |
| `src/finproof/qa/processor.py:265–274` | `total_questions == 0` 时 `print_stats=True` 触发 `ZeroDivisionError` |
| `src/finproof/qa/processor.py:456–458` + `src/finproof/pipeline.py:570` | `submission_file=False` 时不生成提交文件，`Pipeline` 仍打印 "Answers saved to ..." |

### G. MinerU 客户端（`src/finproof/parsing/mineru_parser.py`，本轮刚去 OSS 重写）

| 位置 | 问题 |
|---|---|
| `src/finproof/parsing/mineru_parser.py:34` vs `:333` | 注释写「≤ 200 页」（曾误标 600，已修正），但仍**只校验页数、不校验文件大小**（官方限制 200MB） |
| `src/finproof/parsing/mineru_parser.py:340` | `shutil.rmtree(tmp_dir)` 假定 `tmp_dir` 非 `None`；仅因 `:333` 未拆分时 `upload_paths=[pdf_path]` 才不炸，把 `MAX_FILES_PER_BATCH` 调小即 `TypeError` |
| `src/finproof/parsing/mineru_parser.py:191` | 完成判定用 `len(done) >= expected_count`，而非「本批 `data_id` 全部 done」 |
| `src/finproof/parsing/mineru_parser.py:239–241` | 归位回退是**全量替换**而非填补空缺，MinerU 改名即静默丢片 |
| `src/finproof/parsing/mineru_parser.py:354` | 只校验 `full_zip_url` 非空，**不校验 `state`** |
| `src/finproof/parsing/mineru_parser.py:215` | `extractall` 无 zip-slip 防护 |
| `src/finproof/parsing/mineru_parser.py:31` | `api_key` 在模块导入时求值，key 轮换不生效；`src/finproof/parsing/mineru_parser.py:51` 的 `MINERU_OUTPUT_DIR` 硬编码，不跟随 `PipelineConfig.root_path` |

### H. 死代码与死参数（清理收益，非缺陷）

- `src/finproof/retrieval/reranking.py:10–35`：`JinaReranker` 全仓零调用点（唯一导入点是 `src/finproof/retrieval/hybrid.py:13` 的 `LLMReranker`）；删除可一并去掉 `requests` 依赖与 `JINA_API_KEY`。
- `src/finproof/retrieval/hybrid.py:250`：`VectorRetriever.get_strings_cosine_similarity` 无调用点。
- `src/finproof/tables/serializer.py:151`（`serialize_tables`，与 `src/finproof/pipeline.py:199` 的同类同名方法无关）与 `:108`（`_send_serialization_request`）无调用点；`:35/:37` 的 `preserve_temp_files` 为死参数；`:132–134` 的 token 统计为死代码。
- `src/finproof/pipeline.py:63`：`RunConfig.use_vector_dbs` 只有定义行，无任何读取点。
- `src/finproof/retrieval/hybrid.py:14/15/3`：`hashlib`、`pandas`、`Union` 未使用；`src/finproof/indexing/ingestion.py:7/9/10`：`hashlib`、`load_dotenv`、`OpenAI` 未使用。
- `src/finproof/chunking/splitter.py`：`include_serialized_tables` 参数在当前源码中**已无痕迹**（全仓 grep 零命中，仅残留于 [`../pipeline_analysis_report.md`](../pipeline_analysis_report.md) 第 206 行）。
- `src/__init__.py` 为 0 字节，`src/finproof/qa/processor.py:53` 的 `detail_counter` 定义后无读取点。

### I. 切片版本对比（`src/finproof/knowledge/versioning.py`）

| 位置 | 问题 |
|---|---|
| `src/finproof/knowledge/versioning.py:66` | 内容重叠用字符 3-gram Jaccard——**不能换回「分块文本 sha1 集合」**：不同 `chunk_size` 切出的块文本永不相等，早期版本因此恒报 0.00% |
| `src/finproof/knowledge/versioning.py:120–121` | `chunk_overlap >= chunk_size` 会让 `TextSplitter.split_markdown_file` 的步长变 0 而**死循环**，已在入口用 `ValueError` 挡住 |
| `src/finproof/knowledge/versioning.py:218` | `company_documents` 必须先于 BM25 构建：`BM25Retriever` 的索引条目数要与合并后 chunk 数严格相等，否则 `src/finproof/retrieval/hybrid.py:73` 抛 `RuntimeError` |
| `src/finproof/knowledge/versioning.py:324` | 只报「重叠度 / Top-1 同页率 / 上下文长度」，**不报准确率**——`questions.json` 无 gold chunk 标注 |
| 版本目录 | 整体位于 `data/stock_data/databases/versions/`，被 `.gitignore` 忽略；每个版本约 5 MB，长期实验需手动清理 |

## 文档维护约定

1. 每份文档只描述**一个**模块，标题固定 `# <模块名>.py 分析报告`，紧随三行 `>` blockquote（面向 / 覆盖 / 最后更新）。
2. **行号必须真实**：改动源码后请同步更新受影响小节的行号，区间用 `123–145`、单点用 `src/模块名.py:123`。
3. §6「注意事项 / 坑」记录的是**源码与注释不符**或**已核实的疑似缺陷**，请注明行号与触发条件；不要写成待办清单。
4. 新增模块时按同一骨架补一份文档，并在上面的「模块清单」表中加一行。
5. `reference/CASE-知识库处理/` 是本地对照用的外部参考实现，已列入 `.gitignore`、不随仓库分发；文档中出现的该路径只作设计来源说明。
6. `src/` 直接位于 `sys.path`：`tables` 与 PyTables 同名（当前无影响），若将来引入 PyTables 请改名 `table_serialization`。
