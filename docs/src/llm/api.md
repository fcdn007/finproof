# api.py 分析报告

> 面向：需要理解「RAG 问答答案从哪来、为什么结构对不上」这一段，并要排查多 provider 行为差异、结构化输出兜底、异步批量调用的开发者。
> 覆盖：`src/finproof/llm/api.py`（共 751 行），即问答层的**大模型调用与结构化输出层**。
> 最后更新：2026-11-30

## 0. 一句话定位

把「RAG 上下文 + 问题 + schema 名」组装成 prompt，屏蔽 OpenAI / IBM / Gemini / DashScope 四家
API 的差异，统一返回结构化 `dict`（不合格就兜底），并额外提供一个基于 JSONL 中转的异步批量结构化输出处理器；
是整个问答流水线**唯一的大模型出口**。

```
schema 字符串                     qa.processor.QuestionsProcessor
  │                                     │
  │                     APIProcessor(provider=api_provider)  (374)
  │                                     │  工厂：openai/ibm/gemini/dashscope → 四个 Base*Processor
  ▼                                     ▼
APIProcessor._build_rag_context_prompts (464–501)   prompts.py 里的 *Prompt 类
  │  → (system_prompt, AnswerSchema, user_prompt)
  ▼
APIProcessor.get_answer_from_rag_context (413–461)
  │      user_prompt.format(context=rag_context, question=question)
  ▼
processor.send_message(is_structured=True, response_format=AnswerSchema)
  ├─ BaseOpenaiProcessor.send_message   (36)  → openai  .beta.chat.completions.parse
  ├─ BaseIBMAPIProcessor.send_message   (140) → requests POST /text_generation + repair_json
  ├─ BaseGeminiProcessor.send_message   (333) → genai + tenacity(3 次, 20s)
  └─ BaseDashscopeProcessor.send_message(680) → dashscope.Generation.call + 剥 ``` 代码块
  ▼
answer_dict ──(425–460 兜底校验)──► {step_by_step_analysis, reasoning_summary, relevant_pages, final_answer}

异步批量（表格序列化专用）：
queries ──AsyncOpenaiProcessor.process_structured_ouputs_requests (534)──► requests.jsonl
   ──llm.parallel.process_api_requests_from_file (602)──► results.jsonl
   ──回读 + json.loads + Pydantic 校验 (618–653)──► [{'question', 'answer'}]（按 original_index 排序）
           ▼
   src/finproof/tables/serializer.py:192（唯一调用点）
```

## 1. 模块职责

- **是什么**：多 provider 的 LLM 同步调用抽象层 + 一个异步批量结构化输出器。提供统一的
  `send_message(model, temperature, seed, system_content, human_content, is_structured, response_format, **kwargs)`
  契约，以及把 schema 名映射到 `src/finproof/llm/prompts.py` 中 prompt 类的路由逻辑；所有 provider 结果最终被规训成 dict。
- **不是什么**：不写 prompt 正文（全部在 `src/finproof/llm/prompts.py`，本文件只引用其类属性）；不实现限速、令牌桶、
  并发与重试调度（那是 `src/finproof/llm/parallel.py`）；不做检索（`src/finproof/retrieval/hybrid.py`）、
  不做重排（`src/finproof/retrieval/reranking.py`）、不做向量化（`src/finproof/indexing/ingestion.py`）；不做分块（`src/finproof/chunking/splitter.py`）；
  不校验答案语义正确性，只校验**结构**并在缺字段时给空壳。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `BaseOpenaiProcessor` | 20–85 | 类 | OpenAI 同步客户端：结构化/非结构化输出、tiktoken 计数 |
| `BaseOpenaiProcessor.count_tokens` | 79–85 | 静态方法 | 以 `o200k_base` 统计 token 数（被 `TableSerializer` 继承复用） |
| `BaseIBMAPIProcessor` | 89–239 | 类 | IBM 网关 REST：余额、模型列表、嵌入、文本生成 + JSON 修复重解析 |
| `BaseGeminiProcessor` | 242–370 | 类 | Google Gemini：tenacity 重试 + 结构化解析 + 二次重解析 |
| `APIProcessor` | 373–518 | 类 | provider 工厂 + `send_message` 路由 + RAG 问答 + 比较问题重写 |
| `AsyncOpenaiProcessor` | 521–671 | 类 | 异步批量结构化输出：JSONL 请求/结果中转 + 进度回调 |
| `BaseDashscopeProcessor` | 674–751 | 类 | 通义千问 DashScope：messages 拼接、markdown 代码块剥离、JSON 兜底 |

## 2. 关键类与函数详解

### 2.1 `BaseOpenaiProcessor`（第 20–85 行）

构造 `BaseOpenaiProcessor()`（21–24）：无参数。

| 属性 | 行号 | 值 |
|---|---|---|
| `self.llm` | 22 | `set_up_llm()` 返回的 `OpenAI` 客户端 |
| `self.default_model` | 23 | `'gpt-4o-2024-08-06'`（24 行注释掉了 `gpt-4o-mini-2024-07-18`） |

方法一览：

| 方法 | 行号 | 作用 | 输入 | 输出 |
|---|---|---|---|---|
| `set_up_llm` | 26–34 | 装配 OpenAI 客户端 | — | `OpenAI` |
| `send_message` | 36–76 | 发一条对话并解析结构化输出 | 见下表 | `str` 或 `dict` |
| `count_tokens`（`@staticmethod`） | 79–85 | tiktoken 计数 | `string, encoding_name="o200k_base"` | `int` |

`send_message` 参数（36–45）：`model=None, temperature=0.5, seed=None, system_content='You are a helpful assistant.', human_content='Hello!', is_structured=False, response_format=None`。

关键实现要点：

- `src/finproof/llm/api.py:28` `load_dotenv()` 在 `set_up_llm` 内调用，是**全模块第一个 dotenv 加载点**；
  `src/finproof/llm/api.py:29–33` `OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=None, max_retries=2)`——
  `timeout=None` 意味着单次调用可无限悬挂。
- `src/finproof/llm/api.py:59` `if "o3-mini" not in model:` —— 用**子串**判断模型是否支持 `temperature`，
  只在名字里含 `"o3-mini"` 时跳过该参数（见 §6）。
- `src/finproof/llm/api.py:63` 非结构化走 `self.llm.chat.completions.create(**params)`；`src/finproof/llm/api.py:68`
  结构化走 `self.llm.beta.chat.completions.parse(**params)` 并取 `completion.choices[0].message.parsed`。
- `src/finproof/llm/api.py:71` `content = response.dict()` —— pydantic v2 已弃用 `.dict()`（同文件其它路径用 `model_dump()`，见 §6）。
- `src/finproof/llm/api.py:73–74` 计费三元组写入 `self.response_data` 并 `print`；**计费属性是实例级**，
  被 `APIProcessor.get_answer_from_rag_context`（423）透传出去。
- **异常**：`send_message` 全程无 `try/except`，SDK 异常（认证、限流、超时、schema 校验失败）直接冒泡到调用方。

### 2.2 `BaseIBMAPIProcessor`（第 89–239 行）

构造 `BaseIBMAPIProcessor()`（90–94）：

| 属性 | 行号 | 值 |
|---|---|---|
| `self.api_token` | 92 | `os.getenv("IBM_API_KEY")`（91 行 `load_dotenv()`） |
| `self.base_url` | 93 | `"https://rag.timetoact.at/ibm"`（硬编码） |
| `self.default_model` | 94 | `'meta-llama/llama-3-3-70b-instruct'` |

方法一览：

| 方法 | 行号 | 作用 | HTTP | 输出 |
|---|---|---|---|---|
| `check_balance` | 95–106 | 查余额 | `GET /balance`（Bearer） | `dict` 或 `None` |
| `get_available_models` | 108–118 | 列出基础模型 | `GET /foundation_model_specs`（**无鉴权头**） | `dict` 或 `None` |
| `get_embeddings` | 120–138 | 文本向量化 | `POST /embeddings` | `dict` 或 `None` |
| `send_message` | 140–224 | 文本生成 + 结构化解析 | `POST /text_generation` | `str` / `dict` / `None` |
| `_reparse_response` | 226–239 | 调模型修 JSON | 递归 `send_message` | `str` |

关键实现要点：

- `src/finproof/llm/api.py:120` 默认 `model_id="ibm/granite-embedding-278m-multilingual"`；
  `src/finproof/llm/api.py:127–130` payload 只有 `{"inputs": texts, "model_id": model_id}`。
- `send_message` 参数（143–152）比 OpenAI 版多 `max_new_tokens=5000`、`min_new_tokens=1` 与 `**kwargs`；
  `src/finproof/llm/api.py:170–176` 组装 `parameters = {temperature, random_seed, max_new_tokens, min_new_tokens, **kwargs}`
  —— `**kwargs` 会**覆盖**前面同名键。
- `src/finproof/llm/api.py:189` `content = completion.get("results")[0].get("generated_text")`：
  `results` 缺失为 `None` → `TypeError`，为空列表 → `IndexError`，都未被捕获。
- 结构化三分支（192–218）：
  1. `repair_json` → `json.loads` → `response_format.model_validate` → `model_dump()` 返回（194–197）；
  2. 失败则 `_reparse_response(content, system_content)` 让模型重写，再 repair+validate，成功返回 `model_dump()`（204–210），
     **validate 仍失败则返回未校验的裸 `reparsed_dict`**（212–213）；
  3. 整体失败返回原始 `content`（218）——**是字符串，不是 dict**，直接触发 `APIProcessor` 的兜底分支。
- `src/finproof/llm/api.py:228–231` `_reparse_response` 用 `prompts.AnswerSchemaFixPrompt`（`src/finproof/llm/prompts.py:390`）拼修 schema 的 prompt，
  `system_prompt=system_content`（即把**原 system prompt** 塞进修复 prompt 的占位符）。
- **异常**：三个 REST 辅助方法只捕获 `requests.HTTPError`（104/116/136），`ConnectionError` / `Timeout` 会冒泡；
  `send_message` 的 HTTPError 分支返回 `None`（222–224），不抛。

### 2.3 `BaseGeminiProcessor`（第 242–370 行）

构造（243–246）：`self.llm = self._set_up_llm()`（返回的是 **`genai` 模块本身**，不是模型实例）；
`self.default_model = 'gemini-2.0-flash-001'`（246 行注释掉了 `gemini-2.0-flash-thinking-exp-01-21`）。

| 方法 | 行号 | 作用 |
|---|---|---|
| `_set_up_llm` | 248–252 | `load_dotenv()` + `genai.configure(api_key=os.getenv("GEMINI_API_KEY"))`，返回 `genai` |
| `list_available_models` | 254–264 | 打印支持 `generateContent` 的模型及其输入/输出 token 上限 |
| `_log_retry_attempt` | 266–270 | tenacity `before_sleep` 钩子，打印异常与「等 20 秒」 |
| `_generate_with_retry` | 272–287 | 装饰器包裹的 `model.generate_content` |
| `_parse_structured_response` | 289–299 | `repair_json` → `model_validate` → `model_dump()`，失败转 `_reparse_response` |
| `_reparse_response` | 301–331 | 让模型重写 JSON，三级失败回退 |
| `send_message` | 333–370 | 对外入口，返回 `str` / `dict` / `None` |

关键实现要点：

- `src/finproof/llm/api.py:272–276` `@retry(wait=wait_fixed(20), stop=stop_after_attempt(3), before_sleep=_log_retry_attempt)`
  —— 三次尝试、固定 20 秒退避，是全模块**唯一**带重试的同步 provider。
- `src/finproof/llm/api.py:266` `_log_retry_attempt` **没有 `@staticmethod` 装饰器**；`275` 行在类体内引用的是裸函数对象，
  因此 tenacity 单参数调用可用，但类字典里它是一个普通方法（见 §6）。
- `src/finproof/llm/api.py:285` `if getattr(e, '_attempt_number', 0) == 3:` —— **死判断**：`_attempt_number` 是
  tenacity `RetryCallState` 的属性，不在异常对象上，恒为 0，因此「Retry failed」永不打印（见 §6）。
- `src/finproof/llm/api.py:310` `_reparse_response` 里 `model="gemini-2.0-flash-001"` 是**硬编码**，
  忽略调用方传入的 `model` 与 `self.default_model`。
- `src/finproof/llm/api.py:348` `prompt = f"{system_content}\n\n---\n\n{human_content}"`：Gemini 无 system role，
  故 system 文本被拼进单体 prompt；`src/finproof/llm/api.py:350–353` 每次调用都新建 `GenerativeModel`。
- `src/finproof/llm/api.py:358–362` `response_data` 取自 `response.model_version` / `usage_metadata.*_token_count`。
- `src/finproof/llm/api.py:365–366` 结构化分支只传 `response.text` 给 `_parse_structured_response`；
  `src/finproof/llm/api.py:369–370` 任何异常都被重新包成 `Exception(f"API request failed after retries: {str(e)}")`
  —— **丢失原始异常类型**（tenacity 的 `RetryError` 被吞）。

### 2.4 `APIProcessor`（第 373–518 行）

构造 `APIProcessor(provider: Literal["openai", "ibm", "gemini", "dashscope"] = "dashscope")`（374–383）：
按 provider 小写后实例化对应 `Base*Processor` 存入 `self.processor`。**没有 `else` 分支也没有校验**（见 §6）。

| 方法 | 行号 | 作用 | 输出 |
|---|---|---|---|
| `send_message` | 385–411 | 纯路由：把参数与 `**kwargs` 透传给 `self.processor.send_message` | provider 原返回值 |
| `get_answer_from_rag_context` | 413–461 | RAG 问答主入口（结构化 + 兜底） | 四字段 `dict` |
| `_build_rag_context_prompts` | 464–501 | schema 名 → prompts 三元组 | `(system_prompt, response_format, user_prompt)` |
| `get_rephrased_questions` | 503–518 | 比较问题拆解为各公司子问题 | `{company_name: question}` |

`get_answer_from_rag_context(question, rag_context, schema, model)`（413–461）关键要点：

- `src/finproof/llm/api.py:414` 先取 `(system_prompt, response_format, user_prompt)`；
  `src/finproof/llm/api.py:419` `user_prompt.format(context=rag_context, question=question)`
  —— 模板里必须同时有 `{context}` 与 `{question}` 占位符，否则 `KeyError`。
- `src/finproof/llm/api.py:420–421` 固定 `is_structured=True`，把 `AnswerSchema` 作为 `response_format` 传下去。
  对 DashScope 而言该参数被忽略（见 2.6），结构化只靠 prompt 描述 + 事后 JSON 解析。
- `src/finproof/llm/api.py:423` `self.response_data = self.processor.response_data` —— 计费信息透传给上层。
- 兜底链（425–460）：条件为 `not isinstance(answer_dict, dict) or 'step_by_step_analysis' not in answer_dict`。
  - `src/finproof/llm/api.py:433–436` 若 `final_answer` 是 `{` 开头的字符串，则 `json.loads` 覆盖 `answer_dict`（**不再二次校验**）；
  - `src/finproof/llm/api.py:437–444` JSON 解析失败 → 用原字段 `get(..., 默认)` 拼四字段空壳；
  - `src/finproof/llm/api.py:447–452` `final_answer` 非 JSON 字符串 → 同样拼空壳；
  - `src/finproof/llm/api.py:455–460` 完全非预期（如 `None`、字符串、list）→ 全空 + `final_answer="N/A"`。
- **异常**：`_build_rag_context_prompts` 的 `ValueError`（500）不被捕获，未知 schema 直接崩。

`_build_rag_context_prompts(schema)`（464–501）关键要点：

- `src/finproof/llm/api.py:466` `use_schema_prompt = True if self.provider == "ibm" or self.provider == "gemini" else False`
  —— IBM/Gemini 走 `system_prompt_with_schema`，OpenAI 靠 `beta...parse` 原生约束，DashScope 两者都拿不到原生校验。
- schema → prompt 类映射（`src/finproof/llm/prompts.py` 行号为对应类定义处）：

| schema | prompt 类 | `src/finproof/llm/prompts.py` |
|---|---|---|
| `"name"` | `AnswerWithRAGContextNamePrompt` | 93 |
| `"number"` | `AnswerWithRAGContextNumberPrompt` | 139 |
| `"boolean"` | `AnswerWithRAGContextBooleanPrompt` | 235 |
| `"names"` | `AnswerWithRAGContextNamesPrompt` | 277 |
| `"comparative"` | `ComparativeAnswerPrompt` | 332 |
| `"string"` | `AnswerWithRAGContextStringPrompt` | 469 |
| 其它 | `raise ValueError(f"Unsupported schema: {schema}")` | `src/finproof/llm/api.py:500` |

`get_rephrased_questions(original_question, companies)`（503–518）关键要点：

- `src/finproof/llm/api.py:509` `companies=", ".join([f'"{company}"' for company in companies])` 逐个加引号；
- `src/finproof/llm/api.py:511–512` 结构化输出 `prompts.RephrasedQuestionsPrompt.RephrasedQuestions`（`src/finproof/llm/prompts.py:18`）；
- `src/finproof/llm/api.py:516` `{item["company_name"]: item["question"] for item in answer_dict["questions"]}`
  —— **没有任何兜底**，provider 返回字符串或字段名不符会直接 `TypeError` / `KeyError`（见 §6）。

### 2.5 `AsyncOpenaiProcessor`（第 521–671 行）

| 方法 | 行号 | 作用 |
|---|---|---|
| `_get_unique_filepath` | 523–532 | 路径已存在则返回 `{base}_{n}{ext}`（`n` 从 1 递增） |
| `process_structured_ouputs_requests` | 534–671 | 异步批量结构化输出（注意方法名 `ouputs` **少一个 t**） |

`process_structured_ouputs_requests` 参数（534–553）：

| 参数 | 默认值 | 说明 |
|---|---|---|
| `model` | `"gpt-4o-mini"` | — |
| `temperature` / `seed` | `0.5` / `None` | — |
| `system_content` | `"You are a helpful assistant."` | — |
| `queries` | `None` | 待处理问题列表（`None` 时 `556` 行 `enumerate` 直接 `TypeError`） |
| `response_format` | `None` | Pydantic 模型类 |
| `requests_filepath` / `save_filepath` | `./temp_async_llm_requests.jsonl` / `./temp_async_llm_results.jsonl` | JSONL 中转文件 |
| `preserve_requests` / `preserve_results` | `False` / `True` | 是否保留中转文件 |
| `request_url` | `https://api.agicto.cn/v1/chat/completions` | **第三方 OpenAI 中转站** |
| `max_requests_per_minute` / `max_tokens_per_minute` | `3_500` / `3_500_000` | 交给下游限速器 |
| `token_encoding_name` | `"o200k_base"` | — |
| `max_attempts` / `logging_level` | `5` / `20` | — |
| `progress_callback` | `None` | 每新增一条结果调一次 |

关键实现要点：

- `src/finproof/llm/api.py:557–567` 每条请求为
  `{model, temperature, seed, messages[system,user], response_format: type_to_response_format_param(response_format), metadata: {'original_index': idx}}`；
  `src/finproof/llm/api.py:565` 的 `type_to_response_format_param` 来自 `openai.lib._parsing`（**私有 API**）。
- `src/finproof/llm/api.py:571–578` 先 `_get_unique_filepath` 避免覆盖历史文件，再把请求逐行写 JSONL。
- `src/finproof/llm/api.py:583–598` `monitor_progress` 协程：每 0.1 秒统计 `save_filepath` 行数，
  按与 `last_count` 的差额循环调 `progress_callback()`；`current_count >= total_requests` 才 `break`；
  文件不存在时 `FileNotFoundError` 静默 `pass`（596–597）。**没有任何超时或取消条件**（见 §6）。
- `src/finproof/llm/api.py:601–614` `process_with_progress` = `asyncio.gather(process_api_requests_from_file(...), monitor_progress())`；
  `src/finproof/llm/api.py:606` `api_key=os.getenv("OPENAI_API_KEY")` 但 URL 指向 agicto 中转，凭证与端点必须彼此匹配。
- 结果回读（618–653）：`src/finproof/llm/api.py:630` `result[1]['choices'][0].get('finish_reason', '')`
  —— 结果行是三段数组 `[request, response, metadata]`；`finish_reason != "stop"` 仅打印 warning（631–632）不丢弃；
  `src/finproof/llm/api.py:636–641` `message.content` → `json.loads` → `response_format(**answer_parsed).model_dump()`，
  失败时 `answer = ""` 并继续（**不抛、不重试**）。
- `src/finproof/llm/api.py:650–653` 按 `r['index']['original_index']` 排序，产出 `[{'question', 'answer'}]`。
- `src/finproof/llm/api.py:655–659` 按 `preserve_*` 决定 `os.remove`；`src/finproof/llm/api.py:660–669` 的 `else` 分支
  把结果文件**重读、排序后原地覆盖**，`664` 行同样依赖 `x[2]['original_index']` 的行结构。
- **异常**：JSON 解码失败只打印并 `continue`（626–627），因此返回列表长度可能**少于** `queries` 长度；
  `src/finproof/tables/serializer.py:206` 用 `zip(table_indices, results)` 对齐，行数不齐会静默错配。

### 2.6 `BaseDashscopeProcessor`（第 674–751 行）

构造（675–678）：`dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")`（**写模块级全局**，无 `load_dotenv()`）；
`self.default_model = 'qwen-plus'`。

`send_message(model="qwen-plus", temperature=0.1, seed=None, system_content=..., human_content=..., is_structured=False, response_format=None, **kwargs)`（680–751）：

- **签名与其它 provider 不一致**：`model` 默认不是 `None` 而是 `"qwen-plus"`，`temperature` 默认 `0.1`（其它为 `0.5`）；
  `src/finproof/llm/api.py:684` 注释自陈 `seed` 是「兼容参数，暂不使用」，`src/finproof/llm/api.py:693` 文档串自陈「暂不支持结构化输出」
  —— `is_structured` / `response_format` 传入后被**完全忽略**。
- `src/finproof/llm/api.py:698–702` 拼接 messages，`system_content` 为空则不加 system 项（与其它 provider 必定发 system 不同）。
- `src/finproof/llm/api.py:710–715` `dashscope.Generation.call(model, messages, temperature, result_format='message')`
  —— **无 try/except、无重试**（与 Gemini 的 tenacity、IBM 的 print 兜底风格不一致）。
- `src/finproof/llm/api.py:719–722` 取内容：有 `response.output.choices` 则取 `...message.content`，否则 `str(response)`
  —— 后者会把整个响应对象字符串化当作答案。
- `src/finproof/llm/api.py:724` `response_data` 用三层 `hasattr` 兜底，缺失时为 `None`。
- 结构化尝试（728–750）：`src/finproof/llm/api.py:731–743` 剥离 markdown ``` 围栏（含跳过语言标识行）；
  `src/finproof/llm/api.py:746` `json.loads`；成功返回 `parsed_content`（**可能是 list**，会命中 425 行的兜底），
  失败 `src/finproof/llm/api.py:751` 返回 `{"final_answer": content, "step_by_step_analysis": "", "reasoning_summary": "", "relevant_pages": []}`。

## 3. 数据流

**同步问答路径**（`schema in {name, number, boolean, names, comparative, string}`）：

```
src/finproof/qa/processor.py:56  QuestionsProcessor(api_provider)
        │
        ▼
APIProcessor.__init__(374) ──► self.processor = Base{Openai,IBM,Gemini,Dashscope}Processor
        │
get_answer_from_rag_context(413)
        ├─ _build_rag_context_prompts(464) ──► (system_prompt, AnswerSchema, user_prompt)   ← src/finproof/llm/prompts.py
        ├─ user_prompt.format(context=rag_context, question=question)          (419)
        ├─ processor.send_message(is_structured=True, response_format=...)     (416)
        │     ├─ OpenAI   : beta.chat.completions.parse → message.parsed.dict()      (68–71)
        │     ├─ IBM      : POST /text_generation → repair_json → model_validate     (185–218)
        │     ├─ Gemini   : generate_content(重试 3×20s) → repair_json → model_validate (356–366)
        │     └─ DashScope: Generation.call → 剥 ``` → json.loads → dict             (710–751)
        ├─ self.response_data = processor.response_data                        (423)
        └─ 兜底校验（缺 step_by_step_analysis 才补空壳）                        (425–460)
        ▼
{step_by_step_analysis, reasoning_summary, relevant_pages, final_answer}
        ▼
src/finproof/qa/processor.py:206 → 上层补 "references"（comparative 路径为 566）
```

**异步批量路径**（表格序列化）：

```
TableSerializer.serialize_tables (src/finproof/tables/serializer.py:192)
        │  queries = [HTML 表 + 前后文]
        ▼
AsyncOpenaiProcessor.process_structured_ouputs_requests(534)
        ├─ type_to_response_format_param(response_format)   (565)
        ├─ _get_unique_filepath → 写 requests.jsonl          (571–578)
        ├─ asyncio.gather(                                   (601–614)
        │     process_api_requests_from_file(...)  ← src/finproof/llm/parallel.py:58
        │     monitor_progress()  每 0.1s 数结果行数 → progress_callback  (583–598)
        │  )
        ├─ 回读 results.jsonl：finish_reason 检查 → json.loads → Pydantic 校验  (618–647)
        ├─ 按 metadata.original_index 排序                    (650–653)
        └─ preserve_requests/results 决定 os.remove / 原地重写 (655–669)
        ▼
[{'question': [...messages...], 'answer': dict|""}]  → 按 table_id 回填 json_report
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `openai==1.51.2` | `src/finproof/llm/api.py:5`；`68` 用 `beta.chat.completions.parse`、`8` 用私有路径 `openai.lib._parsing` |
| 第三方库 | `tiktoken==0.8.0` | `src/finproof/llm/api.py:9`；`81` `get_encoding("o200k_base")` |
| 第三方库 | `python-dotenv==1.0.1` | `src/finproof/llm/api.py:3`；调用点 `28`、`91`、`249`（DashScope 无） |
| 第三方库 | `pydantic==2.9.2` | `src/finproof/llm/api.py:13`；但 `71` 用了 v1 风格的 `.dict()` |
| 第三方库 | `requests==2.32.3` | `src/finproof/llm/api.py:11`；`101`、`113`、`133`、`185` |
| 第三方库 | `json_repair==0.35.0` | `src/finproof/llm/api.py:12`；`194`、`204`、`291`、`317` |
| 第三方库 | `google-generativeai==0.8.4` | `src/finproof/llm/api.py:14`；`251`、`259`、`350` |
| 第三方库 | `dashscope==1.27.7` | `src/finproof/llm/api.py:17`；`710`。`requirements.txt` 注释标注「原文件缺失，但代码实际依赖」 |
| 第三方库 | `tenacity` | `src/finproof/llm/api.py:16`；`requirements.txt` **未列出**，靠 `google-generativeai` 间接引入 → 隐式依赖 |
| 标准库 | `os`(1)、`json`(2)、`asyncio`(6)、`typing`(4) | `Union/List/Dict/Type/Optional/Literal` 均被使用（341–342、374、503） |
| 标准库（未使用） | `from copy import deepcopy`（15） | 全文件无第二处出现 → 冗余导入 |
| 项目内模块 | `from llm.parallel import process_api_requests_from_file`（7） | 唯一调用点 `602`；其定义在 `src/finproof/llm/parallel.py:58` |
| 项目内模块 | `from llm import prompts as prompts`（10） | 用于 `AnswerSchemaFixPrompt`(228/234/303/311)、6 个 RAG prompt 类(469–498)、`RephrasedQuestionsPrompt`(506/512) |
| 环境变量 | `OPENAI_API_KEY` | `src/finproof/llm/api.py:30`（同步）、`606`（异步批量，但端点是第三方中转） |
| 环境变量 | `IBM_API_KEY` | `src/finproof/llm/api.py:92` |
| 环境变量 | `GEMINI_API_KEY` | `src/finproof/llm/api.py:250` |
| 环境变量 | `DASHSCOPE_API_KEY` | `src/finproof/llm/api.py:677`；`dashscope.api_key` 是**模块级全局**，与 `src/finproof/indexing/ingestion.py:130`、`src/finproof/retrieval/hybrid.py:169` 共享 |
| 外部端点 | `https://rag.timetoact.at/ibm` | `src/finproof/llm/api.py:93`（硬编码 base_url） |
| 外部端点 | `https://api.agicto.cn/v1/chat/completions` | `src/finproof/llm/api.py:546`（第三方 OpenAI 中转，默认值） |
| 文件路径 | `requests_filepath` / `save_filepath` | 默认 `./temp_async_llm_requests.jsonl` / `./temp_async_llm_results.jsonl`（542–543）；实际由 `src/finproof/tables/serializer.py:192–203` 传入 |
| 模块级常量 | **无** | 没有 `logging.getLogger`、没有模块级常量；全文件使用 `print`（74、191、269、286、296、326、330、363、716、725、750 等） |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/qa/processor.py:6` `from llm.api import APIProcessor`
- `src/finproof/qa/processor.py:56` `self.openai_processor = APIProcessor(provider=api_provider)`
  —— `api_provider` 由 `src/finproof/pipeline.py:74`（`api_provider: str = "dashscope"`）经 `src/finproof/pipeline.py:553`、`src/finproof/pipeline.py:585` 传入
- `src/finproof/qa/processor.py:191–196` `get_answer_from_rag_context(question=..., rag_context=..., schema=..., model=self.answering_model)`；
  `src/finproof/qa/processor.py:206` 写 `answer_dict["references"]`
- `src/finproof/qa/processor.py:510–513` `get_rephrased_questions(original_question=..., companies=...)`
- `src/finproof/qa/processor.py:558–566` `get_answer_from_rag_context(..., schema="comparative", ...)`，
  `src/finproof/qa/processor.py:566` 紧接着 `comparative_answer["references"] = aggregated_references`（要求返回 dict）
- `src/finproof/tables/serializer.py:9` `from llm.api import BaseOpenaiProcessor, AsyncOpenaiProcessor`
- `src/finproof/tables/serializer.py:34` `class TableSerializer(BaseOpenaiProcessor)` —— 继承以复用 `count_tokens`
- `src/finproof/tables/serializer.py:123` `self.send_message(model='gpt-4o-mini', temperature=0, is_structured=True, ...)`
  —— 解析到继承来的 `BaseOpenaiProcessor.send_message`（`src/finproof/llm/api.py:36`）
- `src/finproof/tables/serializer.py:133–134` `self.count_tokens(...)` → `src/finproof/llm/api.py:79`
- `src/finproof/tables/serializer.py:192–203` `await AsyncOpenaiProcessor().process_structured_ouputs_requests(...)`

下游（它调用谁）：

- `openai.OpenAI(...)`（29）、`self.llm.chat.completions.create`（63）、`self.llm.beta.chat.completions.parse`（68）
- `openai.lib._parsing.type_to_response_format_param`（8 导入，565 调用）
- `tiktoken.get_encoding`（81）
- `genai.configure`（251）、`genai.list_models`（259）、`genai.GenerativeModel`（350）
- `dashscope.Generation.call`（710）
- `requests.get`（101、113）、`requests.post`（133、185）
- `repair_json`（194、204、291、317）
- `prompts.AnswerSchemaFixPrompt`（228/234 IBM、303/311 Gemini）、6 个 RAG prompt 类（469–498）、`prompts.RephrasedQuestionsPrompt`（506/512）
- `process_api_requests_from_file`（602）→ `src/finproof/llm/parallel.py:58`
- `asyncio.gather`（601）、`asyncio.sleep`（598）、`json.dumps`（577、668）、`json.loads`（195/205/292/318/435/624/637/662/746）、
  `os.remove`（656、659）、`os.path.exists`（525、530）

无任何调用点的成员（死代码）：

- `APIProcessor.send_message`（385–411）—— 两个业务方法（416、505）都直接走 `self.processor.send_message`，从未经过此路由层
- `BaseIBMAPIProcessor.check_balance`（95–106）、`get_available_models`（108–118）、`get_embeddings`（120–138）
- `BaseGeminiProcessor.list_available_models`（254–264）

## 6. 注意事项 / 坑

- `src/finproof/llm/api.py:374–383` **疑似缺陷**：`APIProcessor.__init__` 的 provider 分支没有 `else`/校验。
  传入 `"anthropic"` 等未支持值时会**静默不赋值** `self.processor`，直到第一次调用才以 `AttributeError: 'APIProcessor' object has no attribute 'processor'` 崩溃，错误信息与真实原因不符。
- `src/finproof/llm/api.py:385–411` **死代码**：`APIProcessor.send_message` 无任何调用点，
  而它恰是唯一实现 `model=None → self.processor.default_model` 兜底（400–401）的地方，因此该统一入口形同虚设。
- `src/finproof/llm/api.py:59` **疑似缺陷**：`if "o3-mini" not in model:` 用子串判断「是否支持 temperature」。
  只对名字里恰好含 `o3-mini` 的模型跳过该参数；`o1-mini`、`o3`、`o1-preview` 等不支持 temperature 的模型仍会带上它 → 400 报错。
- `src/finproof/llm/api.py:285` **源码与意图不符**：`getattr(e, '_attempt_number', 0) == 3` 期望拿到 tenacity 的尝试次数，
  但 `_attempt_number` 是 `RetryCallState` 的属性、不在异常对象上，判断恒为 `False`，「Retry failed」分支永不执行。
- `src/finproof/llm/api.py:71` **重复实现不一致**：`response.dict()` 是 pydantic v1 API（v2.9.2 下已弃用，未来版本移除）；
  同文件 IBM(197/209)、Gemini(294/322)、Async(638) 都正确使用 `model_dump()`。
- `src/finproof/llm/api.py:226–239` 与 `src/finproof/llm/api.py:301–331` **重复实现**：IBM 与 Gemini 的 `_reparse_response` 逻辑
  （`AnswerSchemaFixPrompt` → 调模型 → `repair_json` → `model_validate` → 失败回退）几乎逐行等价，可抽成公共函数。
- `src/finproof/llm/api.py:310` **硬编码**：Gemini 的重解析固定用 `model="gemini-2.0-flash-001"`，
  忽略调用方传入的 `model`（`self.default_model` 已是该值，但换模型后此处不会跟随）。
- `src/finproof/llm/api.py:266` `_log_retry_attempt` 缺 `@staticmethod`。`275` 行在类体内取到的是裸函数对象，所以 tenacity 可用，
  但任何 `instance._log_retry_attempt(state)` 的调用都会多绑一个 `self` 而 `TypeError`。
- `src/finproof/llm/api.py:583–598` **死锁风险**：`monitor_progress` 只有 `current_count >= total_requests` 才 `break`，
  没有超时。只要下游 `process_api_requests_from_file` 有任意一条请求最终失败（结果文件少一行），
  该协程会永久 `await asyncio.sleep(0.1)`，而 `601–614` 的 `asyncio.gather` 会一直等它 → 整个 await 永不返回。
- `src/finproof/llm/api.py:67–68` 结构化输出依赖 `openai` 的 `beta.chat.completions.parse` 与私有模块 `openai.lib._parsing`（8、565）；
  这两个接口在 openai SDK 升级时最容易先破。
- `src/finproof/llm/api.py:636–641` 单条结果解析失败只置 `answer = ""` 且不重试；`626–627` JSON 行损坏则 `continue`，
  于是返回列表长度可能小于 `queries`，而 `src/finproof/tables/serializer.py:203` 的 `zip` 会**静默错配**表格与答案。
- `src/finproof/llm/api.py:630` / `664` 依赖结果行是三段数组 `[request, response, metadata]`（`result[2]['original_index']`），
  这是 `src/finproof/llm/parallel.py` 的隐式输出契约，未做长度校验。
- `src/finproof/llm/api.py:660–669` **语义可疑**：`preserve_results=True` 分支把结果文件重读、排序后又**原地覆盖**写回，
  与 `618–653` 的解析完全重复；`662` 行 `[json.loads(line) for line in f]` 会一次性把整个文件读进内存。
- `src/finproof/llm/api.py:675–678` `BaseDashscopeProcessor` **没有 `load_dotenv()`**（其它三个 provider 有：28、91、249），
  而 `APIProcessor` 的默认 provider 恰是 `"dashscope"`（374）。裸进程里 `APIProcessor()` 会拿到 `api_key=None`；
  实际能跑通是因为 `src/finproof/retrieval/hybrid.py:159`、`src/finproof/retrieval/hybrid.py:208`、`src/finproof/retrieval/reranking.py:139` 更早调过 `load_dotenv()` —— 隐式顺序依赖。
- `src/finproof/llm/api.py:677` 直接写模块级全局 `dashscope.api_key`；`src/finproof/indexing/ingestion.py:130`、`src/finproof/retrieval/hybrid.py:169` 也写同一全局，
  多处竞争赋值（值相同时无害，一旦有一处传别的 key 就会互相污染）。
- `src/finproof/llm/api.py:680–690` **接口不一致**：DashScope 的 `model` 默认是 `"qwen-plus"` 而非 `None`，
  `temperature` 默认 `0.1` 而非 `0.5`；`is_structured` / `response_format` 被完全忽略（`693` 自陈「暂不支持结构化输出」），
  结构化完全靠 `731–746` 的事后 `json.loads`。
- `src/finproof/llm/api.py:710–715` DashScope 调用**无 try/except、无重试**，与 Gemini 的 tenacity 重试、IBM 的 `print` 兜底形成三种风格。
- `src/finproof/llm/api.py:721–722` 响应结构异常时 `content = str(response)`，会把整个响应对象当答案返回，
  随后 `748` 的 JSON 解析失败 → 返回 `final_answer` 为整段对象字符串的兜底 dict。
- `src/finproof/llm/api.py:503–518` `get_rephrased_questions` **没有兜底**：`516` 行直接 `answer_dict["questions"]` 与 `item["company_name"]`；
  若 provider 走到「解析失败返回字符串」路径（IBM 218、Gemini 328）会 `TypeError`/`KeyError` 崩溃，而 `get_answer_from_rag_context` 有 425–460 的兜底。
- `src/finproof/llm/api.py:426` 兜底条件只看 `'step_by_step_analysis' not in answer_dict`：
  若 provider 恰好返回含该键但缺 `final_answer` / `relevant_pages` 的 dict，**不会被补全**，缺字段直接漏给下游。
- `src/finproof/llm/api.py:113` `get_available_models` 请求不带 `Authorization` 头，与同类方法（98、123–126）不一致，很可能 401；该方法目前无调用点。
- `src/finproof/llm/api.py:189` / `190` 连续两次 `completion.get("results")[0]`：`results` 为 `None` → `TypeError`，为空列表 → `IndexError`，均未捕获。
- `src/finproof/llm/api.py:29–33` `timeout=None` 使同步 OpenAI 调用可无限悬挂（异步路径的超时由下游 `aiohttp` 决定）。
- 整文件级别的问题（共 751 行）：全文件 **零日志框架**，只有 `print`；`logging_level=20` 参数（551）只是转交给下游限速器，
  本模块自身无法被统一日志级别控制。
- `src/finproof/llm/api.py:534` 方法名拼写为 `ouputs`（缺 `t`），全仓库调用点沿用同一拼写；改名会破坏 `src/finproof/tables/serializer.py:192`。

## 7. 最小使用示例

同步问答（最常用路径，provider 显式指定以便与 `.env` 中的 key 匹配）：

```python
from finproof.llm.api import APIProcessor

proc = APIProcessor(provider="dashscope")        # 或 "openai" / "ibm" / "gemini"
answer = proc.get_answer_from_rag_context(
    question="中芯国际2024年营业收入是多少？",
    rag_context="...检索回来的上下文...",
    schema="number",                              # name|number|boolean|names|comparative|string
    model="qwen-plus",                           # 各 provider 用自己的模型名
)
print(proc.response_data)                         # {'model', 'input_tokens', 'output_tokens'}
# → {'step_by_step_analysis': ..., 'reasoning_summary': ..., 'relevant_pages': [...], 'final_answer': ...}
```

比较类问题拆解（用于 `comparative` 前置步骤）：

```python
questions = proc.get_rephrased_questions(
    original_question="比较中芯国际与台积电2024年的营收",
    companies=["中芯国际", "台积电"],
)
# → {"中芯国际": "...", "台积电": "..."}
```

直接用底层 provider（绕过 schema 路由，注意 `BaseOpenaiProcessor` 默认 `temperature=0.5`）：

```python
from finproof.llm.api import BaseOpenaiProcessor
p = BaseOpenaiProcessor()
text = p.send_message(human_content="用一句话解释毛利率", is_structured=False)
```

异步批量结构化输出（由 `src/finproof/tables/serializer.py:192` 实际驱动）：

```python
import asyncio
from finproof.llm.api import AsyncOpenaiProcessor
from pydantic import BaseModel

class Blocks(BaseModel):
    text: str = ""
    analysis: str = ""

results = asyncio.run(AsyncOpenaiProcessor().process_structured_ouputs_requests(
    model="gpt-4o-mini",
    temperature=0,
    system_content="You are a helpful assistant.",
    queries=["<table HTML 1>", "<table HTML 2>"],
    response_format=Blocks,
    preserve_requests=False,
    preserve_results=False,
    requests_filepath="temp_async_llm_requests.jsonl",
    save_filepath="temp_async_llm_results.jsonl",
    logging_level=20,
))
# results: [{'question': [...messages...], 'answer': {...}|""}, ...]，已按 metadata.original_index 排序
```

CLI 入口（provider 由 `src/finproof/pipeline.py:74` 决定，默认 dashscope）：

```bash
python main.py process-questions --config base --model qwen-plus
```
