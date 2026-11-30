# client.py 分析报告

> 面向：要新增「调 qwen 拿结构化 JSON」的模块、或排查 DashScope 429/5xx 重试与 JSON 解析失败的开发者。
> 覆盖：`src/finproof/llm/client.py`（145 行）及其调用方 `src/finproof/chunking/doc2query.py`、`src/finproof/knowledge/health.py`、`src/finproof/knowledge/distillation.py`、`src/finproof/memory/skill.py`、`src/finproof/memory/manager.py`。
> 最后更新：2026-11-30

## 0. 一句话定位

把「调 DashScope 的 qwen 对话接口」和「从模型输出里抠出第一个 JSON 对象」这两件重复劳动收口成几个纯函数，
给 Doc2Query、知识库健康度检查、对话知识沉淀、记忆技能抽取共用同一个重试策略与 JSON 兜底解析。

```
messages (List[Dict])
     │
     ▼
chat (85–134)  ← 先 ensure_env()（幂等加载 .env，95）
     ├─① 读 DASHSCOPE_API_KEY / 选模型 (96–100)
     ├─② dashscope.Generation.call(..., result_format="message") (105–110)
     │      ├─ 网络异常（超时/连接错误）→ 指数退避后重试 (111–118)
     │      ├─ status 200 → response.output.choices[0].message.content (120–124)
     │      ├─ 429 / >=500 → sleep(base_delay * 2**attempt) 后重试 (125–128)
     │      └─ 其它 → RuntimeError(status, code, message) (129–133)
     ▼
content (str)
     │
     ▼
extract_json_object (44–82)
     ├─③ ```json 围栏剥离 (53–54，取第一个围栏块)
     ├─④ 从第一个 '{' 起做括号配对，跳过字符串内括号与转义 (55–77)
     └─⑤ 只对配平片段 json.loads，失败返回 None (78–81)
     ▼
Optional[dict]   ← chat_json (137–145) = chat + extract_json_object 的组合
```

## 1. 模块职责

- **是什么**：DashScope 对话调用的薄封装层。负责 `.env` 幂等加载（`ensure_env`）、API Key 读取与模型选择、
  网络异常与 `429`/`5xx` 的指数退避重试、把 200 / 限流 / 其它错误统一成一个 `RuntimeError` 出口，
  以及把带围栏、带解释文字的模型输出解析成 `dict`。
- **不是什么**：不做 prompt 构造与业务语义（prompt 在各调用方，如 `src/finproof/chunking/doc2query.py:30`）；
  不做流式输出、不做函数调用/tool call、不做 embedding（embedding 走 `src/finproof/indexing/ingestion.py` 的 `dashscope.TextEmbedding`）；
  不写任何文件、不缓存结果、不记账 token 成本；也不做 pydantic 校验（那是 `src/finproof/retrieval/reranking.py` 自己的 schema）。

对外符号清单：

| 符号 | 行号 | 职责 |
|---|---|---|
| `ensure_env` | 25–38 | 幂等加载项目根目录 `.env`，供裸脚本/新入口兜底 |
| `DEFAULT_CHAT_MODEL` | 41 | 默认对话模型常量，值 `"qwen-plus"` |
| `extract_json_object` | 44–82 | 从任意文本里抠第一个完整 JSON 对象，失败返回 `None` |
| `chat` | 85–134 | 调 DashScope 对话接口，返回 assistant 文本，网络异常与 429/5xx 均指数退避 |
| `chat_json` | 137–145 | `chat` + `extract_json_object`，返回 `Optional[dict]` |

## 2. 关键类与函数详解

### 2.1 `DEFAULT_CHAT_MODEL`（第 40–41 行）

```python
# 默认对话模型：qwen-plus（qwen-turbo 在本项目账号下长期 Throttling.RateQuota）
DEFAULT_CHAT_MODEL = "qwen-plus"
```

- 注释记录了选型原因：本账号下 `qwen-turbo` 长期返回 `Throttling.RateQuota`，因此默认用 `qwen-plus`。
- 仅在 `chat` 的模型决议链最后一档生效（`:100`），优先级为：显式 `model` 参数 → `DASHSCOPE_CHAT_MODEL` 环境变量 → 本常量。

### 2.2 `ensure_env()`（第 25–38 行）

- **作用**：保证 `.env` 只加载一次。历史上各模块都在自己的构造函数里 `load_dotenv()`，裸脚本或新增入口一旦漏调，
  `chat()` 就会报「未配置 DASHSCOPE_API_KEY」；`ensure_env` 在真正调用前兜一次，与 `src/finproof/llm/api.py`、`src/finproof/retrieval/hybrid.py` 的做法一致。
- **实现**：模块级 `_ENV_LOADED`（`:22`）做幂等标记；`root = Path(__file__).resolve().parents[2]`（`:35`）定位项目根，
  `load_dotenv(root / ".env")`（`:36`）后再 `load_dotenv()`（`:37`）兼容从项目根目录启动的情况，最后置 `True`（`:38`）。
- **副作用**：导入 `pathlib`、`dotenv`；只写进程环境变量，不返回任何值。
- **注意**：`src/finproof/llm/client.py:3` 的模块 docstring 仍写「原先只在 `src/reranking.py` 内部使用」，是旧路径表述（源码未同步，非本文档笔误）。

### 2.3 `extract_json_object(text: str)`（第 44–82 行）

```python
def extract_json_object(text: str):
```

- **作用**：模型常在 JSON 前后加解释、或用 json 代码围栏包住，整段 `json.loads` 必然失败；本函数只解析「第一个配平的 `{...}`」。
- **输入**：模型返回的原始字符串；`None`/空串直接返回 `None`（`:51–52`）。
- **输出**：`dict` 或 `None`（解析不出、类型不是对象、`json.loads` 抛 `JSONDecodeError` 都返回 `None`）。
- **关键实现要点**：
  - `src/finproof/llm/client.py:53` 正则 `r"```(?:json)?\s*(.*?)```"`（`flags=re.S`）：`json` 标记可有可无，`.*?` 非贪婪 → **只取第一个围栏块**；没有围栏时 `candidate` 就是全文（`:54`）。
  - `src/finproof/llm/client.py:55–57` 从 `candidate` 里 `find("{")`；找不到 `{` 直接 `None`。
  - `src/finproof/llm/client.py:58–60` 三个游标 `depth` / `in_string` / `escaped` 手工做括号配对，不依赖 JSON 解析器。
  - `src/finproof/llm/client.py:63–70` `in_string` 分支里先处理转义（`\` 置 `escaped`），字符串内的 `{`/`}` 完全忽略；反斜杠后的字符不会触发 `"` 收尾。
  - `src/finproof/llm/client.py:73–77` 只在 `depth` 回到 0 时切出 `candidate[start:index+1]`，嵌套对象自然被包含。
  - `src/finproof/llm/client.py:78–81` 只解析切出的这一小段；`JSONDecodeError` 时**立即** `return None`。
  - `src/finproof/llm/client.py:82` 扫到结尾仍没有配平（或没走到 `depth == 0`）也返回 `None`。
- **典型输入输出**：

```python
from finproof.llm.client import extract_json_object

fence = "`" * 3
text = "说明如下：\n" + fence + 'json\n{"score": 0.8, "note": "含 { 号"}\n' + fence + "\n以上。"
print(extract_json_object(text))
# → {'score': 0.8, 'note': '含 { 号'}
```

### 2.4 `chat(messages, model=None, temperature=0.3, retries=4, base_delay=2.0) -> str`（第 85–134 行）

```python
def chat(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    retries: int = 4,
    base_delay: float = 2.0,
) -> str:
```

| 参数 | 默认值 | 用途 |
|---|---|---|
| `messages` | — | OpenAI 风格消息列表，原样透传给 dashscope |
| `model` | `None` | `None` 时按 `DASHSCOPE_CHAT_MODEL` → `DEFAULT_CHAT_MODEL` 决议（`:100`） |
| `temperature` | `0.3` | 透传；项目内偏确定性的取值 |
| `retries` | `4` | **总尝试次数**（不是「重试次数」），`range(retries)` 循环 |
| `base_delay` | `2.0` | 退避基数，第 `attempt` 次失败后睡 `base_delay * 2**attempt` 秒 |

- **作用**：一次同步对话调用，返回 assistant 文本。
- **关键实现要点**：
  - `src/finproof/llm/client.py:93` `import dashscope` 放在函数体内——模块导入时不加载 dashscope，`extract_json_object` 可被无 dashscope 环境单独使用。
  - `src/finproof/llm/client.py:95` 先 `ensure_env()`（见 §2.2），避免入口漏调 `load_dotenv`。
  - `src/finproof/llm/client.py:96–98` 缺 `DASHSCOPE_API_KEY` 立刻 `RuntimeError`，文案明确要求写进项目根目录 `.env`。
  - `src/finproof/llm/client.py:99` `dashscope.api_key = api_key` 是**进程级全局副作用**。
  - `src/finproof/llm/client.py:103` `for attempt in range(retries)`；`:105–110` 固定 `result_format="message"`，因此响应走 `output.choices[0].message.content` 形态。
  - `src/finproof/llm/client.py:111–118` **网络层异常也会重试**：`except Exception` 捕获 `requests.ReadTimeout` / `ConnectionError` 等，
    记 `last_response = f"{type(exc).__name__}: {exc}"`（`:112`）；最后一次（`:113`）直接
    `raise RuntimeError(f"DashScope 调用重试 {retries} 次仍失败：{last_response}") from exc`（`:114`），否则 `print` 告警后 `sleep` 并 `continue`（`:115–118`）。
  - `src/finproof/llm/client.py:119` 用 `getattr(response, "status_code", None)` 取状态，兼容 `GenerationResponse`（dict 子类）。
  - `src/finproof/llm/client.py:120–124` 200 时取文本；取不到（`AttributeError` / `IndexError` / `KeyError`）统一包成 `RuntimeError(f"DashScope 返回结构异常：{response}")`。
  - `src/finproof/llm/client.py:125–128` `429` 或 `status >= 500`（且必须是 `int`）→ 记录 `last_response = response`、`time.sleep`、继续下一轮（**最后一次也会先睡**）。
  - `src/finproof/llm/client.py:129–133` 其余状态码（如 400 参数错、401 鉴权失败）**不重试**，直接抛 `RuntimeError`，带 `status` / `code` / `message`。
  - `src/finproof/llm/client.py:134` 循环正常跑完（全部是可重试错误）→ 抛「重试 `retries` 次仍失败」。

- **抛出的异常**：`RuntimeError` 四种文案（缺 Key、返回结构异常、调用失败、重试耗尽）；`except Exception` 只吞网络异常，
  非网络异常（如 `TypeError`）同样会被当作可重试错误，直到最后一次才以 `RuntimeError ... from exc` 抛出。

### 2.5 `chat_json(messages, model=None, temperature=0.3, retries=4) -> Optional[dict]`（第 137–145 行）

```python
def chat_json(
    messages: List[Dict[str, str]],
    model: Optional[str] = None,
    temperature: float = 0.3,
    retries: int = 4,
) -> Optional[dict]:
```

- **作用**：`chat` 的语法糖，把返回文本喂给 `extract_json_object`（`:144–145`）。
- **注意**：没有 `base_delay` 参数，无法从调用方调整退避节奏；解析失败只返回 `None`，**不重试**——
  「模型没按 JSON 输出」这类失败不会触发 `chat` 里的退避逻辑，由调用方自行兜底（`src/finproof/chunking/doc2query.py:95`、
  `src/finproof/knowledge/health.py:123`、`src/finproof/knowledge/distillation.py:108/134`）。

## 3. 数据流

```
调用方构造 messages（system + user）
        │
        ▼
chat_json(messages, model)                          src/finproof/llm/client.py:137
        │
        ├─► chat(messages, model, temperature, retries)         :144 → :85
        │        │
        │        ├─ ensure_env()                                :95
        │        ├─ os.getenv("DASHSCOPE_API_KEY")  ──缺失──► RuntimeError   :96–98
        │        ├─ model = model or env or "qwen-plus"                     :100
        │        └─ for attempt in range(retries):                          :103
        │                dashscope.Generation.call(...)                     :105–110
        │                ├─ 网络异常 → 退避重试                              :111–118
        │                ├─ 200 → content ─────────────────┐                :120–124
        │                ├─ 429/5xx → sleep(2*2**attempt) ─┘ 重试           :125–128
        │                └─ 其它 → RuntimeError                             :129–133
        │
        ▼
extract_json_object(content)                        :145 → :44
        │
        ├─ 围栏剥离（第一个 ``` 块）                                      :53–54
        ├─ find("{")                                                      :55
        ├─ 括号配对（跳过字符串/转义）                                    :58–77
        └─ json.loads(片段) ──失败──► None                                :78–81
        ▼
Optional[dict]  → 调用方 .get(...) 取字段
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `dashscope==1.27.7` | `requirements.txt:38`；**函数内**延迟导入（`src/finproof/llm/client.py:93`），模块级不依赖 |
| 第三方库 | `python-dotenv==1.0.1` | `requirements.txt:3`；`src/finproof/llm/client.py:20` 导入，`ensure_env` 在 36/37 使用 |
| 标准库 | `json`(13)、`os`(14)、`re`(15)、`time`(16)、`pathlib`(17)、`typing`(18) | 全部实际使用：`re` 用在 `:53`，`time` 用在 `:117/127`，`Path` 用在 `:35` |
| 项目内模块 | 无 | 叶子模块，不 import 任何 `src.*`；被多个上层模块导入 |
| 环境变量 | `DASHSCOPE_API_KEY` | `src/finproof/llm/client.py:96`，**必需**，缺失即 `RuntimeError`；写在项目根 `.env`（`.env:5` 已有） |
| 环境变量 | `DASHSCOPE_CHAT_MODEL` | `src/finproof/llm/client.py:100`，可选，覆盖默认模型；当前 `.env` **未设置**，实际生效 `qwen-plus` |
| 模块级常量 | `_ENV_LOADED = False`（22） / `DEFAULT_CHAT_MODEL = "qwen-plus"`（41） | `ensure_env` 幂等标记 + 默认模型 |
| 函数默认参数 | `temperature=0.3` / `retries=4` / `base_delay=2.0` | `src/finproof/llm/client.py:88–90`；`chat_json` 不透传 `base_delay` |
| 输出路径 | 无 | 纯函数，不读写文件、不落盘 |
| 全局状态 | `dashscope.api_key` | `src/finproof/llm/client.py:99` 进程级赋值，与 `src/finproof/indexing/ingestion.py:130`、`src/finproof/retrieval/hybrid.py:169`、`src/finproof/retrieval/reranking.py:144`、`src/finproof/llm/api.py:677` 的同名赋值共享同一个全局变量 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/chunking/doc2query.py:24` `from llm.client import chat_json` → `src/finproof/chunking/doc2query.py:95` `chat_json(messages, model=self.model)`（Doc2Query 问题生成）
- `src/finproof/knowledge/health.py:23` `from llm.client import chat_json` → `src/finproof/knowledge/health.py:123` `chat_json([...], model=self.model)`（健康度三项体检的唯一出口）
- `src/finproof/knowledge/distillation.py:27` `from llm.client import chat_json` → `src/finproof/knowledge/distillation.py:108`（单轮知识抽取）、`src/finproof/knowledge/distillation.py:134`（按类型合并知识）
- `src/finproof/memory/skill.py:26` `from llm.client import chat_json` → `src/finproof/memory/skill.py:222` `chat_json([...])`（从对话中抽取可复用技能）
- `src/finproof/memory/manager.py:18` `from llm.client import chat as llm_chat` → `src/finproof/memory/manager.py:109` `llm_chat(...)`（长对话溢出摘要）；
  **这是全仓唯一直接使用 `chat` 的上层模块**，其余调用方一律走 `chat_json`
- `extract_json_object` **无外部调用者**：`src/finproof/retrieval/reranking.py` 保留了逐字相同的私有副本（`src/finproof/retrieval/reranking.py:55–93`），
  在 `src/finproof/retrieval/reranking.py:205`、`src/finproof/retrieval/reranking.py:251` 用的是自己那份，不是本模块导出的

下游（它调用谁）：

- `ensure_env` → `load_dotenv(root / ".env")` / `load_dotenv()`（`src/finproof/llm/client.py:36–37`）
- `dashscope.Generation.call(model=..., messages=..., temperature=..., result_format="message")`（`src/finproof/llm/client.py:105`，
  函数内 `import dashscope` 在 `:93`）
- `response.status_code`（`:119`）、`response.output.choices[0].message.content`（`:122`）、`response.code` / `response.message`（`:131–132`）
- `time.sleep(base_delay * (2 ** attempt))`（`:117`、`:127`）
- `re.search` 匹配三反引号围栏（`:53`）、`candidate.find("{")`（`:55`）、`json.loads(...)`（`:79`）
- `os.getenv("DASHSCOPE_API_KEY")`（`:96`）、`os.getenv("DASHSCOPE_CHAT_MODEL")`（`:100`）

内部调用链：

```
doc2query.py:95 ┐
health.py:123   ├─► chat_json (137) ─► chat (85) ─► dashscope.Generation.call (105)
skill.py:222    ┘        └─► extract_json_object (44) ─► json.loads (79)
manager.py:109 ─► chat (85)（仅摘要，跳过 JSON 解析）
```

## 6. 注意事项 / 坑

- `src/finproof/llm/client.py:125–127` **429/5xx 分支最后一次尝试也会 sleep**：`attempt == retries - 1` 时仍先睡 `base_delay * 2**(retries-1)`
  （默认 8 秒）再退出循环到 `:134` 抛错。默认可重试错误最坏累计等待 2+4+8（+8）= 22 秒。
- `src/finproof/llm/client.py:113–114` **网络异常在最后一次不 sleep**：`attempt + 1 >= retries` 时直接 `raise ... from exc`，
  与 429/5xx 分支「先睡再抛」的行为不一致。
- `src/finproof/llm/client.py:111` `except Exception` 覆盖面很大：`TypeError`、`AttributeError` 这类编程错误也会被当成可重试，
  直到最后一次才以 `RuntimeError` 形式暴露，排查时要看 `__cause__`。
- `src/finproof/llm/client.py:89` `retries=4` 是**总尝试次数**，不是「额外重试 4 次」；传 `retries=0` 时循环不执行，
  `:134` 抛 `RuntimeError(f"...重试 0 次仍失败：None")`，文案里的 `None` 来自 `last_response` 初值（`:102`）。
- `src/finproof/llm/client.py:53` 只取**第一个**围栏块：如果模型先给一个「示例 JSON」再给答案，解析到的是示例。
  同理 `:55` 取第一个 `{`，前面的自然语言里若出现 `{` 也会带偏。
- `src/finproof/llm/client.py:55` 只认 `{`：顶层返回 JSON 数组（`[{...}, {...}]`）时**永远返回 `None`**，调用方必须要求模型包一层对象。
- `src/finproof/llm/client.py:78–81` `JSONDecodeError` 时立即 `return None`，不会继续尝试后面出现的 `{`；
  一个畸形对象会掩盖后面的合法对象。
- `src/finproof/llm/client.py:119` `status_code` 取不到（`None`）时落到 `:129` 的「调用失败」分支，不会被当成 5xx 重试。
- `src/finproof/llm/client.py:122` 强绑定 `result_format="message"` 的响应形态；若有人改成 `result_format="text"`，
  这里会 `AttributeError` 并被 `:123–124` 包成 `RuntimeError("DashScope 返回结构异常...")`——报错信息会误导排查方向。
- `src/finproof/llm/client.py:99` 写的是 dashscope 的**全局** `api_key`；`src/finproof/indexing/ingestion.py:130`（`VectorDBIngestor.__init__`）、
  `src/finproof/retrieval/hybrid.py:169`、`src/finproof/retrieval/reranking.py:144`、`src/finproof/llm/api.py:677` 也写同一个全局变量。
  同一进程里若各处 Key 不同（例如切换账号），后初始化的一方会覆盖前者，且不会有任何提示。
- `src/finproof/llm/client.py:105` 未显式传 `request_timeout`，超时行为依赖 dashscope 默认值；长 prompt（如
  `src/finproof/knowledge/health.py` 一批 40 个 chunk）若被服务端挂起，进程会一直阻塞，没有应用层超时保护。
- `src/finproof/llm/client.py:58–77` 手工括号配对只处理 `"` 字符串边界，不校验 JSON 的其他语法；配平但内容非法时依赖
  `:79` 的 `json.loads` 报错返回 `None`。
- `src/finproof/llm/client.py:25–38` `ensure_env` 只在**首次**调用时加载：进程内先设了环境变量再改 `.env` 不会重新读；
  且 `load_dotenv()` 默认不覆盖已存在的环境变量。
- `src/finproof/llm/client.py:44–82` 与 `src/finproof/retrieval/reranking.py:55–93` 是**逐字相同**的两份实现（已 diff 确认）。
  改这里不会影响 `src/finproof/retrieval/reranking.py:205/251` 的重排解析；反之亦然，属于典型的双份维护风险点。
- `src/finproof/llm/client.py:137` `chat_json` 不暴露 `base_delay`，也不对「解析失败」重试；批量任务里模型偶尔输出非 JSON
  只会静默少一条结果，不会触发退避。

## 7. 最小使用示例

纯解析（不联网、不需要 dashscope 与 API Key）：

```python
from finproof.llm.client import extract_json_object

fence = "`" * 3
text = "这里是解释。\n" + fence + 'json\n{"results": [{"chunk_index": 0, "questions": ["2024年营收多少？"]}]}\n' + fence + "\n以上。"
print(extract_json_object(text))
# {'results': [{'chunk_index': 0, 'questions': ['2024年营收多少？']}]}
print(extract_json_object("[1, 2, 3]"))   # None：顶层数组不被支持
```

真实调用（需项目根 `.env` 里有 `DASHSCOPE_API_KEY`；`ensure_env` 会自动加载）：

```python
from finproof.llm.client import chat, chat_json

print(chat([{"role": "user", "content": "用一句话说明什么是 Doc2Query。"}]))

payload = chat_json([
    {"role": "system", "content": '只输出 JSON：{"ok": true, "n": 3}'},
    {"role": "user", "content": "请按上面的格式返回。"},
])
print(payload)          # {'ok': True, 'n': 3}；模型不听话时为 None
```

命令行等价验证（不落盘、不打日志）：

```bash
cd /home/fcnd007/project/finproof && python -c "
from finproof.llm.client import chat_json
print(chat_json([{'role':'user','content':'只输出 JSON：{\"model\":\"qwen-plus\"}'}]))
"
```
