# prompts.py 分析报告

> 面向：需要修改问答行为、调整 LLM 输出结构、或新增一种 `kind` 的 RAG 开发者；也是排查「模型为什么不按格式回答」时的第一站。
> 覆盖：`src/finproof/llm/prompts.py`（共 508 行）。全部为模块级**常量定义**（类属性 + Pydantic Schema），没有任何运行时控制流。
> 最后更新：2026-11-30

---

## 0. 一句话定位

`prompts.py` 是**全项目提示词与结构化输出 Schema 的唯一集中定义处**：它把「指令文本（instruction）」「输出示例（example）」「Pydantic Schema（response_format）」三类素材拼装成 system prompt，供 `src/finproof/llm/api.py` 在问答 / 比较 / 重写问题时取用，供 `src/finproof/retrieval/reranking.py` 在重排打分时取用。

```
src/finproof/llm/prompts.py（本模块：纯常量）
        │  class XxxPrompt.instruction / user_prompt / system_prompt[_with_schema]
        │  class XxxPrompt.AnswerSchema（Pydantic BaseModel）
        ▼
src/finproof/llm/api.py ── _build_rag_context_prompts() :464
        │   schema ∈ {name, number, boolean, names, comparative, string}
        ▼
src/finproof/qa/processor.py :168 / :487 / :535
        │
        ▼
DashScope / OpenAI / IBM  → 结构化 JSON 答案

src/finproof/llm/prompts.py ── RerankingPrompt + RetrievalRanking* ──▶ src/finproof/retrieval/reranking.py :43–46 ──▶ 相关性分数
src/finproof/llm/prompts.py ── AnswerSchemaFixPrompt ──▶ src/finproof/llm/api.py :228 / :303（JSON 修复兜底）
```

---

## 1. 模块职责

- **是什么**：一个「文案 + Schema」库。每个 `XxxPrompt` 类都以类属性的形式给出该场景的 instruction、示例、用户模板，并在类定义时（import 时）就调用 `build_system_prompt()` 把前三者拼成可直接塞给 LLM 的 `system_prompt` / `system_prompt_with_schema` 字符串。
- **不是什么**：不发起任何 API 调用、不做路径/配置解析、不含业务逻辑分支。它唯一的函数 `build_system_prompt()` 只做字符串拼接。它也不负责把 schema 传给 provider——那是 `src/finproof/llm/api.py` 的事。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `build_system_prompt(instruction, example, pydantic_schema)` | 7–16 | 函数 | 用 `\n\n---\n\n` 分隔符拼接 instruction + schema + example |
| `RephrasedQuestionsPrompt` | 18–68 | 常量类 | 比较类问题拆分：把 1 个比较问题拆成每公司 1 个子问题 |
| `AnswerWithRAGContextSharedPrompt` | 71–91 | 常量类 | 4 个 `AnswerWithRAGContext*Prompt` 共享的 instruction / user_prompt |
| `AnswerWithRAGContextNamePrompt` | 93–135 | 常量类 | `kind="name"`：公司名 / 人名 / 产品名类回答 |
| `AnswerWithRAGContextNumberPrompt` | 139–231 | 常量类 | `kind="number"`：数值型指标回答（含单位换算规则） |
| `AnswerWithRAGContextBooleanPrompt` | 235–273 | 常量类 | `kind="boolean"`：是 / 否回答 |
| `AnswerWithRAGContextNamesPrompt` | 277–330 | 常量类 | `kind="names"`：多实体 / 名单类回答 |
| `ComparativeAnswerPrompt` | 332–387 | 常量类 | `kind="comparative"`：基于各公司独立答案给最终比较结论 |
| `AnswerSchemaFixPrompt` | 390–410 | 常量类 | JSON 修复兜底：把非法 LLM 原始输出格式化为合法 JSON |
| `RerankingPrompt` | 415–456 | 常量类 | 重排打分 system prompt（单块 / 多块两版） |
| `RetrievalRankingSingleBlock` | 458–461 | Pydantic 模型 | 单块打分结构：`reasoning` + `relevance_score` |
| `RetrievalRankingMultipleBlocks` | 463–467 | Pydantic 模型 | 多块打分结构：`block_rankings: List[RetrievalRankingSingleBlock]` |
| `AnswerWithRAGContextStringPrompt` | 469–508 | 常量类 | `kind="string"`：开放性文本总结类回答 |

> 注意：`AnswerWithRAGContextSharedPrompt` 自身**没有** `AnswerSchema`，它只是被其余 5 个类用类属性赋值（`instruction = ...`、`user_prompt = ...`）共享引用，见 `src/finproof/llm/prompts.py:94-95`、`140-141`、`236-237`、`278-279`、`470-471`。

---

## 2. 关键类与函数详解

### 2.1 `build_system_prompt(instruction="", example="", pydantic_schema="") -> str`（第 7–16 行）

- **作用**：把三类素材按固定顺序拼成一个 system prompt 字符串。
- **输入**：`instruction`（任务指令）、`example`（few-shot 示例）、`pydantic_schema`（Schema 的源码文本）。
- **输出**：`str`。
- **关键实现要点**：
  - 分隔符固定为三横线段落：`delimiter = "\n\n---\n\n"`（`src/finproof/llm/prompts.py:8`）。
  - schema 段落带固定前缀：`f"你的回答必须是JSON，并严格遵循如下Schema，字段顺序需保持一致：\n```\n{pydantic_schema}\n```"`（`src/finproof/llm/prompts.py:9`）——「字段顺序需保持一致」是给模型的对齐要求。
  - 拼接顺序是 **instruction → schema → example**：`system_prompt = instruction.strip() + schema + example`（`src/finproof/llm/prompts.py:15`），即示例永远在最后。
  - `example = delimiter + example.strip()`（`src/finproof/llm/prompts.py:11`）与 `schema = delimiter + schema.strip()`（`src/finproof/llm/prompts.py:13`）都做了 strip 并前置分隔符。
- **抛出的异常**：无。空串入参不会报错，只是产出更短的 prompt。

> ⚠ 隐含约束：只有 `instruction` 会被 `strip()`；`example` 与 `pydantic_schema` 命中 `if example:` / `if schema:` 判断后才会被处理。由于第 9 行已经把 `schema` 赋成非空 f-string，第 12 行 `if schema:` **恒为真**——该判断是死分支（详见 §6）。

### 2.2 `RephrasedQuestionsPrompt`（第 18–68 行）

- 用途：比较类问题在多公司场景下，先由 LLM 拆解成「每公司一个自洽子问题」。
- 输出 Schema 为嵌套两层：`RephrasedQuestions.questions: List[RephrasedQuestionsPrompt.RephrasedQuestion]`（`src/finproof/llm/prompts.py:32`）。

| 成员 | 行号 | 说明 |
|---|---|---|
| `instruction` | 19–23 | 「问题重写系统」，要求子问题自洽、保持原意与指标 |
| `RephrasedQuestion` | 25–28 | `company_name` + `question` 两个字段 |
| `RephrasedQuestions` | 30–32 | `questions` 列表容器 |
| `pydantic_schema` | 34–43 | **手写字符串**（非 `inspect.getsource`），与上面两个模型的定义重复 |
| `example` | 45–64 | 中文示例：苹果 / 微软 2022 营收比较 |
| `user_prompt` | 66 | `"原始比较问题：'{question}'\n\n涉及公司：{companies}"` |
| `system_prompt` | 67 | `build_system_prompt(instruction, example)`，**不含 schema** |
| `system_prompt_with_schema` | 68 | 含 schema |

- 关键点：该类的 `pydantic_schema`（34–43）是**独立硬编码的字符串**，与第 25–32 行真实模型定义是两份内容——改模型时容易漏改 schema 文本（详见 §6）。

### 2.3 `AnswerWithRAGContextSharedPrompt`（第 71–91 行）

- 只定义两段共享文案：
  - `instruction`（72–79）：RAG 问答系统，**仅基于检索到的年报页面**回答；要求「分步思考，尤其关注问题措辞」。
  - `user_prompt`（81–91）：`"{context}"` + `---` + `"{question}"` 两段式模板。
- 它是 `name/number/boolean/names/string` 五个 Prompt 类的共同父级素材来源，本身不可直接调用。

### 2.4 五个 RAG 回答 Prompt 对比

每个类结构一致：`instruction` / `user_prompt`（共享引用）→ 内嵌 `AnswerSchema` → `pydantic_schema` → `example` → `system_prompt` / `system_prompt_with_schema`。

| 类 | 行号 | `AnswerSchema` 行号 | `example` 行号 | `final_answer` 类型 | 场景要点 |
|---|---|---|---|---|---|
| `AnswerWithRAGContextNamePrompt` | 93–135 | 97–114 | 118–132 | `Union[str, Literal["N/A"]]` | 公司名须与问题一致、人名用全名、产品名与上下文一致 |
| `AnswerWithRAGContextNumberPrompt` | 139–231 | 143–195 | 199–227 | `Union[float, int, Literal['N/A']]` | 强调**严格指标匹配**；含百分比 / 负数括号 / 千单位换算 / 币种不符返回 N/A 的规则 |
| `AnswerWithRAGContextBooleanPrompt` | 235–273 | 239–254 | 256–269 | `Union[bool]` | 问「是否发生」，有信息但未发生返回 False |
| `AnswerWithRAGContextNamesPrompt` | 277–330 | 281–308 | 312–326 | `Union[List[str], Literal["N/A"]]` | 职位 / 姓名 / 新产品名单；职位去重且用单数 |
| `AnswerWithRAGContextStringPrompt` | 469–508 | 473–487 | 491–505 | `str` | 开放性文本总结，**上下文无信息时不返回 N/A 而是说明未找到** |

- 共同字段（几乎所有 RAG Schema 都有）：
  - `step_by_step_analysis: str`——要求至少 5 步、150 字以上；
  - `reasoning_summary: str`——约 50 字；
  - `relevant_pages: List[int]`——「仅包含直接用于回答问题的页面编号，至少一个」。
- 差异点：
  - `AnswerWithRAGContextNumberPrompt.AnswerSchema.step_by_step_analysis`（144–157）内嵌了 5 条严格匹配规则，是本文件信息密度最高的一段 description。
  - `AnswerWithRAGContextStringPrompt.AnswerSchema.relevant_pages`（478–483）是本文件中**唯一**允许「行号或页码」的 schema（`"填写上下文标题中的起始行号或页码"`），其余都写「页面编号」。
  - `AnswerWithRAGContextNamesPrompt.AnswerSchema`（282）与 `ComparativeAnswerPrompt.AnswerSchema`（359）带类 docstring，其余类的 `AnswerSchema` 无 docstring——这会通过 `inspect.getsource` 体现到 schema 文本里。

### 2.5 `ComparativeAnswerPrompt`（第 332–387 行）

- **作用**：`kind="comparative"`，输入是「各公司独立答案的拼接」，输出最终比较结论。
- `instruction`（333–344）给出 4 条比较规则：答案公司名须与原问题一致、币种不符排除、全被排除返回 `'N/A'`、仅剩一家直接返回该公司。
- `user_prompt`（346–356）：与共享模板同结构，但变量语义是「单个公司的回答」（`{context}`）。
- `AnswerSchema`（358–366）：`relevant_pages` 的 description 明确写 **「保持为空列表」**（第 364 行），与其他 Schema 要求至少一页相反——因为比较结论不来自检索页面。
- `final_answer: Union[str, Literal["N/A"]]`（366）——只能是一个公司名或 `'N/A'`。

### 2.6 `AnswerSchemaFixPrompt`（第 390–410 行）

- 唯一**不通过** `build_system_prompt` 构造的 Prompt：`system_prompt`（391–396）与 `user_prompt`（398–410）都是直接赋值的原始字符串。
- 用途：JSON 修复兜底。`system_prompt` 要求回答「必须以 `{` 开头、以 `}` 结尾，只能包含 JSON 字符串」。
- `user_prompt` 有两个占位符：`{system_prompt}`（原本期望的格式说明）与 `{response}`（需要修复的原始输出）——调用方在 `src/finproof/llm/api.py:228` 与 `src/finproof/llm/api.py:303`（含 `:304`）分别 format。

### 2.7 `RerankingPrompt`（第 415–456 行）

- 两个纯文本 system prompt，内容高度重复（只差「一个文本块」与「若干文本块」）：
  - `system_prompt_rerank_single_block`（416–435）
  - `system_prompt_rerank_multiple_blocks`（437–456）
- 两者都定义了 0–1、步长 0.1 的 11 级评分标尺（`0 = 完全无关` … `1 = 完全匹配`），并要求「只基于内容客观评价，不做假设」。
- 消费方：`src/finproof/retrieval/reranking.py:124-125` 将其绑定到 `LLMReranker` 实例。

### 2.8 `RetrievalRankingSingleBlock` / `RetrievalRankingMultipleBlocks`（第 458–467 行）

- `RetrievalRankingSingleBlock`（458–461）：`reasoning: str`（460）+ `relevance_score: float`（461）。
- `RetrievalRankingMultipleBlocks`（463–467）：`block_rankings: List[RetrievalRankingSingleBlock]`（465–467）。
- 这两个是**模块级** Pydantic 模型（不带 `Prompt` 后缀），不属于任何 Prompt 类；被 `src/finproof/retrieval/reranking.py:126-127` 用作 `response_format`（openai 分支）与 `_schema_source(...)` 的输入（dashscope 分支，130–135）。

---

## 3. 数据流

```
用户在 src/finproof/qa/processor.py 提出比较问题
        │
        ▼
src/finproof/qa/processor.py:510  APIProcessor.get_rephrased_questions()
        │           使用 RephrasedQuestionsPrompt.system_prompt (prompts.py:67)
        │                + user_prompt (prompts.py:66) + RephrasedQuestions (prompts.py:30)
        ▼
拆分后的单公司问题 ──▶ src/finproof/qa/processor.py:191 get_answer_from_rag_context()
        │
        ▼
src/finproof/llm/api.py:464 _build_rag_context_prompts(schema)
        │   schema="name"      → prompts.py:93–135  (NamePrompt)
        │   schema="number"    → prompts.py:139–231 (NumberPrompt)
        │   schema="boolean"   → prompts.py:235–273 (BooleanPrompt)
        │   schema="names"     → prompts.py:277–330 (NamesPrompt)
        │   schema="comparative"→ prompts.py:332–387 (ComparativePrompt)
        │   schema="string"    → prompts.py:469–508 (StringPrompt)
        │   provider=="ibm"/"gemini" 时取 system_prompt_with_schema，否则取 system_prompt
        ▼
LLM ──非法 JSON──▶ src/finproof/llm/api.py:228/303 AnswerSchemaFixPrompt (prompts.py:390–410) ──▶ 合法 JSON

另路：src/finproof/retrieval/reranking.py:124–127 ◀── RerankingPrompt (prompts.py:415–456) + RetrievalRanking* (prompts.py:458–467)
```

---

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库（导入） | `pydantic==2.9.2`（`BaseModel`, `Field`） | `src/finproof/llm/prompts.py:1` |
| 第三方库（导入） | `typing`（`Literal`, `List`, `Union`） | `src/finproof/llm/prompts.py:2`；`Union[bool]` 等价于 `bool` |
| 标准库 | `inspect` | `src/finproof/llm/prompts.py:3`，仅用于 `inspect.getsource(AnswerSchema)` 抓 Schema 源码 |
| 标准库 | `re` | `src/finproof/llm/prompts.py:4`，仅用于 `re.sub(r"^ {4}", "", ...)` 去掉 4 空格缩进 |
| 项目内模块 | **无** | prompts.py 是叶子依赖，不 import `src/` 下任何模块 |
| 环境变量 | **无** | 纯常量，不读环境 |
| 文件/目录路径 | **无** | 不读写磁盘 |
| 模块级常量 | `delimiter`（函数局部变量，第 8 行） | 唯一局部常量 |

**Schema 生成的统一手法**（出现在第 116、197、255、310、368、489 行）：

```python
pydantic_schema = re.sub(r"^ {4}", "", inspect.getsource(AnswerSchema), flags=re.MULTILINE)
```

即「把自己刚定义的 Pydantic 类源码抓出来、去掉一层 4 空格缩进」作为 Schema 文本给 LLM。**例外**是 `RephrasedQuestionsPrompt.pydantic_schema`（34–43），它是手写字符串。

---

## 5. 调用关系

### 上游（谁调用它）

| 调用点 | 内容 |
|---|---|
| `src/finproof/llm/api.py:10` | `from llm import prompts as prompts`（唯一的项目内导入方之一） |
| `src/finproof/llm/api.py:228`, `:234` | `AnswerSchemaFixPrompt.user_prompt.format(...)` / `.system_prompt` |
| `src/finproof/llm/api.py:303`, `:304`, `:311` | 同上（另一条修复路径） |
| `src/finproof/llm/api.py:413–422` | `get_answer_from_rag_context` → 调 `_build_rag_context_prompts` 取 system/user prompt |
| `src/finproof/llm/api.py:464–501` | `_build_rag_context_prompts`：按 schema 字符串映射到 `NamePrompt:469`、`NumberPrompt:474`、`BooleanPrompt:479`、`NamesPrompt:484`、`ComparativePrompt:489`、`StringPrompt:495`（均取 `.system_prompt[_with_schema]` / `.AnswerSchema` / `.user_prompt`） |
| `src/finproof/llm/api.py:503–518` | `get_rephrased_questions` 用 `RephrasedQuestionsPrompt`（`:506` system、`:507` user、`:512` response_format） |
| `src/finproof/retrieval/reranking.py:9` | `from llm import prompts as prompts` |
| `src/finproof/retrieval/reranking.py:124–125` | 绑定 `RerankingPrompt.system_prompt_rerank_single_block` / `_multiple_blocks` |
| `src/finproof/retrieval/reranking.py:126–127` | 绑定 `RetrievalRankingSingleBlock` / `RetrievalRankingMultipleBlocks` |
| 间接上游 | `src/finproof/qa/processor.py:191`（单公司问答）、`:510`（比较问题重写）、`:558`（比较结论）——它们调的是 `APIProcessor`，不是直接 import prompts |

### 下游（它调用谁）

- `pydantic.BaseModel` / `pydantic.Field`——所有 `AnswerSchema` 与 `RetrievalRanking*` 的基类与字段声明。
- `inspect.getsource`——第 116、197、255、310、368、489 行。
- `re.sub`——与 `inspect.getsource` 同行出现。

> 本模块**不调用**任何 `src/` 内模块，因此不存在循环导入风险。

---

## 6. 注意事项 / 坑

- **`RephrasedQuestionsPrompt.pydantic_schema` 与真实模型是两份定义**（`src/finproof/llm/prompts.py:34-43` vs `:25-32`）：改了 `RephrasedQuestion`/`RephrasedQuestions` 字段后，若不同步改手写字符串，发给 LLM 的 schema 文本会与实际 `response_format` 不一致。
- **`build_system_prompt` 第 12 行 `if schema:` 是死分支**（`src/finproof/llm/prompts.py:9` 已把 `schema` 赋为非空 f-string，故第 12 行恒真）；同理当 `pydantic_schema=""` 时仍会拼出一个「空 Schema」段落，而不是省略。
- **Schema 文本靠 `inspect.getsource` 抓取源码**（`:116`、`:197`、`:255`、`:310`、`:368`、`:489`）：若这些类经 `exec`、动态生成或打包后源码不可得，`inspect.getsource` 会抛 `OSError`；目前均为普通类定义，安全。
- **`Union[bool]` 是冗余写法**（`src/finproof/llm/prompts.py:251`）：`Union` 单成员等价于 `bool`，不构成 bug 但语义上会误导读者以为存在多种类型。
- **`Union[float, int, ...]` 的类型顺序风险**（`src/finproof/llm/prompts.py:169`）：`float` 在前，Pydantic v2 智能联合可能把整数答案保留为 `int`，但对 `18500342000` 这类大整数若被转成 float 会丢精度；实际示例（`:210`）用的是 `int` 字面量，未观察到问题，但值得注意。
- **同一段 `relevant_pages` description 在 5 处逐字重复**（`:100-106`、`:161-167`、`:244-250`、`:478-483`、`:287-293`）：属复制粘贴，改一处需改多处。
- **两个重排 system prompt 内容几乎完全重复**（`:416-435` vs `:437-456`），仅「一个 / 若干」措辞不同。
- **`AnswerWithRAGContextStringPrompt` 与其它 Prompt 的 N/A 语义不一致**：string 类在无信息时**不返回 `'N/A'`**，而是返回一段「未找到答案」的文本（`:484-487`），下游若按 `final_answer == "N/A"` 判空会漏判。
- **`AnswerWithRAGContextStringPrompt.relevant_pages` 同时接受行号与页码**（`:478-483`），而项目在 `pipeline_analysis_report.md` §6.10 中已把 RAG 上下文统一为「page N」；保留行号分支是为兼容旧格式（如 `"Text retrieved from lines 226-255"`）。
- **`ComparativeAnswerPrompt.relevant_pages` 要求空列表**（`:364`），与所有其它 Schema 的「至少一页」相反；如有通用校验代码假设非空会出错。
- 无未实现占位符。文件末行 `:508` 之后无内容。

---

## 7. 最小使用示例

可独立导入（无副作用、无网络、无磁盘、无密钥）：

```python
from finproof.llm.prompts import AnswerWithRAGContextNumberPrompt as P
from finproof.llm.api import APIProcessor  # 仅示范真实链路

# 1) 直接取拼好的 system prompt（不含 Schema，dashscope 默认路径）
print(P.system_prompt[:80])

# 2) 取 Schema 类，交给 provider 做结构化输出
print(P.AnswerSchema.model_json_schema()["properties"].keys())

# 3) 走真实问答链路的等价调用
processor = APIProcessor(provider="dashscope")
answer = processor.get_answer_from_rag_context(
    question="中芯国际2024年营收是多少？",
    rag_context='Text retrieved from page 12:\n"""..."""',
    schema="number",
    model="qwen-plus",
)
```

或者直接用 `build_system_prompt` 拼一个自定义 prompt：

```python
from finproof.llm.prompts import build_system_prompt
sp = build_system_prompt("你是助手。", "示例：{...}", "class X(BaseModel): ...")
```

不可独立运行的部分：本模块没有 `if __name__ == "__main__"`，也没有任何实际问答入口——真正的调用入口是 `src/finproof/llm/api.py`（`_build_rag_context_prompts`、`get_rephrased_questions`）与 `src/finproof/retrieval/reranking.py`（`LLMReranker`）。
