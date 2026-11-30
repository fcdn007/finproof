# skill.py 分析报告

> 面向：要给智能体增加「从历史会话提炼可复用方法」能力、或排查 `SKILL.md` 生成与注入问题的开发者。  
> 覆盖：`src/finproof/memory/skill.py`（264 行）的数据类、文件格式、`distill_skill()` 提炼流程、`render_skills_block()` 注入块，以及 CLI 与 agent 两侧的接入点。  
> 最后更新：2026-11-30

## 0. 一句话定位

`skill.py` 把「会话结束后的复盘」固化成一条离线流水线：整段归档 → 一次低温 LLM 提炼 → 程序校验并拼装 Markdown → 原子写入 `data/stock_data/skills/<slug>/SKILL.md`；之后每轮问答由 `render_skills_block()` 提供方法清单，agent 通过 `read_skill(name)` 按需取步骤。

```
会话归档（Turn×N，带 msg-NNN）
      │  _transcript()：每条截 1200 字，整体只留尾部 6000 字
      ▼
distill_skill()
      │  chat_json(_DISTILL_SYSTEM + payload, temperature=0.1)
      │  模型只返回 {"title","description","steps":[...]}
      ▼
程序校验：1 ≤ len(description) ≤ 120、3 ≤ len(steps) ≤ 5、步骤非空
      │  不合规 → ValueError，不落盘
      ▼
Skill.to_markdown()：程序拼 frontmatter、标题、1./2./3. 编号
      │  原子写：SKILL.md.tmp → replace()
      ▼
data/stock_data/skills/<slug>/SKILL.md
      │
      ├─ CLI：skill list / skill show <name>
      └─ Agent：render_skills_block() → system prompt 第 2 条
                 → read_skill(name) → load_skill() → 按步骤执行
```

## 1. 模块职责

**是什么**

- **离线提炼器**：`distill_skill()` 读取会话归档（或调用方直接传入的 `turns`），让模型复盘并产出「一句话适用说明 + 3–5 条执行步骤」。
- **方法文件存储层**：用 `Skill` 数据类承载内容，`to_markdown()` 负责拼 frontmatter/标题/编号，`to_dict()` 供 CLI/API 返回；写入采用 `*.md.tmp` + `Path.replace()` 的原子替换。
- **方法清单读取层**：`list_skills()` 扫描目录，`load_skill()` 解析单份文件，`render_skills_block()` 把清单渲染成可直接塞进 system prompt 的文本。
- **可复用性约束**：提示词要求把本次的具体数字、页码、报告名改写成 `<指标名>` `<报告期>` `<公司>` `<口径：单季/全年>` 这类「需要查证的字段」，避免方法只对某一次问答有效。

**不是什么**

- 不是在线记忆：不参与短期窗口折叠、摘要、长期记忆召回，也不修改会话 JSON；它只在会话结束后读归档。
- 不是会话归档本身：原文仍由 `src/finproof/memory/short_term.py` 的 `msg-NNN` 保存，Skill 只在 frontmatter 里记录来源编号，不复制原文。
- 不是 agent 工具本体：对模型暴露的 `read_skill` 包装在 `src/finproof/agent/tools.py:167–182`，本模块只提供 `load_skill()`。
- 不做版本管理或去重：同一目录只靠「目录是否存在 + `force`」判断，没有 diff、合并、回滚。
- 不校验占位符是否真的替换了数字：程序只校验说明长度、步骤条数与非空；「不得出现本次具体数值」完全依赖提示词和模型自觉。
- 不解析 frontmatter 的 `created` 回读：`load_skill()` 没有恢复 `created_at`，所以 `list_skills()` 的「按创建时间倒序」并不是真实创建时间（见 §6）。

| 符号 | 行号 | 职责 |
| --- | --- | --- |
| `PROJECT_ROOT` | 28 | 仓库根目录（`Path(__file__).resolve().parents[2]`） |
| `DEFAULT_SKILLS_DIR` | 29 | 默认存储目录 `data/stock_data/skills` |
| `MAX_DESCRIPTION_CHARS` | 31 | 适用说明上限 120 字 |
| `MIN_STEPS` / `MAX_STEPS` | 32–33 | 步骤数下/上限 3 / 5 |
| `_DISTILL_SYSTEM` | 35–46 | 提炼提示词：只写方法、改写成待查字段、输出 JSON |
| `Skill` | 50–84 | 方法数据类（名称、说明、步骤、标题、来源、创建时间） |
| `Skill.to_markdown()` | 61–73 | 拼 frontmatter + `# 标题` + 编号步骤 |
| `Skill.to_dict()` | 75–84 | 转成 CLI/API 使用的字典 |
| `_slugify()` | 87–92 | 标题转目录名；全中文时退回 `fallback-月日-时分` |
| `skills_dir()` | 95–96 | 返回默认存储目录 |
| `list_skills()` | 99–111 | 扫描 `*/SKILL.md`，跳过坏文件，按 `created_at` 倒序 |
| `load_skill()` | 114–158 | 解析单份 `SKILL.md`；缺失/格式错抛 `ValueError` |
| `render_skills_block()` | 161–173 | 渲染「已有方法」清单，空目录返回空串 |
| `_transcript()` | 176–186 | 把归档压成一次请求的文本（尾部截断） |
| `distill_skill()` | 189–264 | 提炼主流程：取归档 → LLM → 校验 → 写盘 |

## 2. 关键类与函数详解

### 2.1 模块常量与目录（28–33）

```python
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = PROJECT_ROOT / "data" / "stock_data" / "skills"

MAX_DESCRIPTION_CHARS = 120
MIN_STEPS = 3
MAX_STEPS = 5
```

- `parents[2]` 从 `src/finproof/memory/skill.py` 上溯三层得到仓库根目录，因此无论从项目根还是 `src/` 下启动，路径都稳定。
- 目录固定为 `data/stock_data/skills`，已在 `.gitignore:196–197` 中忽略；提炼结果是本地草稿，不进版本库。
- 三个阈值同时被提示词（`_DISTILL_SYSTEM` 的第 4、5 条）和程序校验（237–240）使用，改阈值时两处会一起生效，但提示词里的「3–5 条」「120 字」是硬编码文字，改常量不会自动改提示词，需要同步修改 42–43 行。

### 2.2 提炼提示词 `_DISTILL_SYSTEM`（35–46）

提示词要求模型：

1. 只写可复用方法，不写本次具体数字、页码、报告名，改写成 `「<指标名>」「<报告期>」「<公司>」「<口径：单季/全年>」` 等待查字段（38–39）；
2. 每条规则都能在会话里找到依据（40）；
3. 交代依据来自哪类材料/哪张表/第几页，以及冲突或缺失时怎么处理（41）；
4. `steps` 写 3–5 条纯文本、不加编号、按执行顺序、每条只做一件事（42）；
5. `description` 不超过 120 字，说清「做什么、在什么任务下用」（43）；
6. 用简洁中文祈使句，不解释原因、不寒暄（44）。

最后一行限定只输出 `{"title", "description", "steps"}` 的 JSON（46）。提示词是「软约束」：程序不会检查产出的步骤里是否还残留 `577.96` 这类具体数值，也不会检查是否引用了页码。

### 2.3 `Skill` 数据类与 Markdown 序列化（50–84）

字段（53–59）：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `name` | 必填 | 目录名/slug，同时是 frontmatter 的 `name` |
| `description` | 必填 | 一句话适用说明，≤120 字 |
| `steps` | 必填 | 3–5 条纯文本步骤 |
| `title` | `""` | 展示标题；为空时标题退回 `name` |
| `source_session` | `""` | 来源会话 ID |
| `source_msg_ids` | `[]` | 来源原文编号，如 `msg-001` |
| `created_at` | `time.time()` | 写入时格式化为本地时间字符串 |

`to_markdown()`（61–73）的输出结构固定为：

```markdown
---
name: gross-margin-check
description: "用于核对公司财报毛利率的标准化流程。"
session: skill-demo
created: 2026-11-30 22:12:15
sources: ["msg-001", "msg-002"]
---

# 财报毛利率核对三步法

1. 第一步……
2. 第二步……
3. 第三步……
```

- `description` 和 `sources` 用 `json.dumps(..., ensure_ascii=False)` 包裹（65、68），因此说明里出现冒号、引号、换行也不会破坏 frontmatter 的 `key: value` 解析。
- `created` 用 `time.localtime()` 格式化成本地时间（67），不带时区。
- 标题取 `title or name`（71），步骤统一从 1 开始编号（72），文件末尾补一个换行（73）。
- `to_dict()`（75–84）返回 7 个键，`created_at` 保留原始 float；它只用于进程内/JSON 输出，不落盘。

### 2.4 `_slugify()`：从标题到目录名（87–92）

```python
ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
if len(ascii_part) >= 3:
    return ascii_part[:40]
return f"{fallback}-{time.strftime('%m%d-%H%M')}"
```

- 只保留 ASCII 字母数字，其他字符折叠成 `-`，再转小写；连续 40 字符截断。
- 中文标题的 `ascii_part` 为空，退回 `fallback-月日-时分`。`distill_skill()` 传入的 `fallback` 是 `session_id`（244），所以 `skill-demo` 会话在 11 月 30 日 22:12 会得到 `skill-demo-1130-2212`。
- 退化名只精确到分钟，同一会话同一分钟内重复提炼会撞名；此时需要 `force=True`，否则 `FileExistsError`（247–248）。

### 2.5 `list_skills()` / `load_skill()`：读盘与容错（99–158）

`list_skills(directory=None)`（99–111）：

1. 目录不存在直接返回 `[]`（102–103）；
2. `sorted(base.glob("*/SKILL.md"))` 保证遍历顺序稳定（105）；
3. 逐份调用 `load_skill(path.parent.name, base)`，捕获 `OSError` 与 `ValueError` 后 `continue`（106–109）——格式坏的文件被静默跳过；
4. 按 `created_at` 倒序（110）。由于 `load_skill()` 未恢复真实的 `created_at`，每份对象都在加载时拿到 `time.time()`，排序结果并不可靠（见 §6）。

`load_skill(name, directory=None)`（114–158）：

- 路径固定为 `<base>/<name>/SKILL.md`，不存在抛 `ValueError`（117–119）。
- frontmatter 只在文本以 `---` 开头时解析：`text.split("---", 2)` 取中间段，逐行按**第一个冒号**切 `key/value`（123–131）。值本身可以含冒号，但**不能含换行**；手写多行说明会破坏 `key: value` 结构。自产文件用 JSON 字符串包住，换行会被转义，不受影响。
- 步骤用正则 `^\d+[.、]\s*\S` 识别，去掉 `1.` / `1、` 前缀（132–136）。手改成 `-` 列表后步骤会读不到。
- `description` 先尝试 `json.loads`，失败则去掉首尾引号（137–141）；`sources` 解析失败回 `[]`（142–145）。
- 标题取正文中第一行 `# `（146–150）；构造 `Skill` 时 `name` 可被 frontmatter 覆盖，`source_msg_ids` 非 list 则丢弃（151–158）。
- 没有恢复 `created_at`，也没有校验 `description`/`steps` 的数量——手写的 SKILL.md 可以绕过提炼时的全部校验。

### 2.6 `render_skills_block()`：给 agent 的方法清单（161–173）

- 取 `list_skills(directory)[:limit]`，默认最多 8 条（163）。
- 空目录返回空串（164–165），`planner._system_messages` 据此决定是否追加 system 消息。
- 每条一行：`- name（title）：description`；没有标题时退化为 `- name：description`（166–169）。
- 前缀固定为：

  > 以下是此前会话沉淀下来的核对方法（Skill）。若当前问题与某条描述相符，先用 read_skill 取出它的步骤，再按步骤执行：

  这段文字是模型「先读方法再执行」的唯一指令来源（170–173）。
- 只读盘、不调 LLM，开销是若干次小文件读取；每轮问答都会调用一次（`planner.py:69–76`）。

### 2.7 `_transcript()`：把归档压成一次请求（176–186）

- 每条消息渲染为 `[msg-001] 用户：正文` 或 `[msg-001] 助手：正文`（179–184）。
- 单条正文先 `strip()`，空消息跳过（181–183），再截断到 1200 字（184）。
- 全部拼完后，如果超过 `max_chars`（默认 6000），**只保留尾部**（186）。这意味着长会话的早期需求、最初的口径约定可能被截掉；提炼前若明确知道关键轮次，直接传裁剪后的 `turns` 更稳妥。
- 截断按字符而非行，可能从半行开始；模型仍能理解，但来源编号可能缺失。

### 2.8 `distill_skill()`：提炼主流程（189–264）

签名：

```python
def distill_skill(
    session_id: str,
    turns: Optional[List[Dict]] = None,
    manager=None,
    model: Optional[str] = None,
    directory: Optional[Path] = None,
    name: Optional[str] = None,
    min_turns: int = 2,
    force: bool = False,
) -> Skill:
```

流程与行号：

1. **取消息**（206–211）：`turns` 为空时要求 `manager`，否则 `ValueError`；随后 `manager.session(session_id).archive` 逐条 `to_dict()`。取的是**归档**而不是窗口，因此窗口外被折叠的早期消息也能进入提炼。最后过滤正文为空的消息（211）。
2. **数量门槛**（212–215）：有效消息少于 `min_turns`（默认 2）直接 `ValueError`，并带上会话 ID、实际条数与最低要求。
3. **组装 payload**（217–221）：`会话编号`、`消息条数`、`已结束的财报问答会话`（`_transcript` 的结果）。payload 用 `json.dumps(ensure_ascii=False)` 作为 user 消息（225）。
4. **调用模型**（222–229）：system 为 `_DISTILL_SYSTEM`，`temperature=0.1`，`model` 为 `None` 时由 `llm.client.chat()` 回退到 `DASHSCOPE_CHAT_MODEL` 或 `qwen-plus`（`src/finproof/llm/client.py:100`）。
5. **解析失败**（230–231）：`chat_json` 返回 `None`（模型没给出可解析 JSON）时抛 `ValueError`，不写盘。
6. **字段清洗**（233–235）：`title`/`description` 去空白；`steps` 逐条转字符串、去空白并**丢弃空串**。
7. **合规校验**（237–242）：
   - `description` 长度必须在 1–120（237–238）；
   - `steps` 条数必须在 3–5（239–240）；
   - `all(steps)` 防空步骤（241–242）。注意：235 已经过滤掉空串，这一分支实际不可达；模型给的空步骤会被静默丢弃，通常表现为「步骤数不足」而不是「存在空步骤」。
8. **决定目录**（244–248）：`name` 优先；否则用 `title or description` 生成 slug。目标目录已存在且未传 `force=True` 时抛 `FileExistsError`，避免覆盖人工改过的 skill。
9. **构造对象**（250–257）：`source_msg_ids` 只收集非空 `msg_id`，顺序与归档一致。
10. **原子写**（258–263）：先 `mkdir(parents=True, exist_ok=True)`；临时文件为 `SKILL.md.tmp`（`path.with_suffix(".md.tmp")`），写完 `tmp.replace(path)`。同目录 rename 保证读者不会看到半截文件；但写 tmp 过程中异常会留下 `.md.tmp`。
11. **返回**（264）：返回内存中的 `Skill`，CLI 再打印名称、说明、步骤与路径。

异常契约：

| 异常 | 触发条件 | 是否已写盘 |
| --- | --- | --- |
| `ValueError` | 缺 `turns`/`manager`、有效消息不足、模型无 JSON、说明为空/超 120 字、步骤不在 3–5 条 | 否 |
| `FileExistsError` | 目标目录已存在且 `force=False` | 否 |
| `OSError` | `mkdir`/写 tmp/replace 失败 | 可能留下 `.md.tmp` |
| `RuntimeError` | `chat()` 重试耗尽或 DashScope 返回非 200 | 否 |

## 3. 数据流

### 3.1 提炼（离线，一次）

```
MemoryManager.session(session_id).archive
        │  Turn.to_dict() → [{role, text, msg_id, ...}]
        ▼
turns 过滤空正文（211）
        ▼
_transcript(turns)（176–186）
        │  [msg-001] 用户：…\n[msg-002] 助手：…（尾部 6000 字）
        ▼
chat_json(system=_DISTILL_SYSTEM, user=payload, temperature=0.1)（222–229）
        ▼
{"title","description","steps"} → 清洗（233–235）→ 校验（237–242）
        ▼
Skill(...) → to_markdown()（61–73）
        ▼
data/stock_data/skills/<slug>/SKILL.md
```

### 3.2 读取与注入（每轮问答）

```
data/stock_data/skills/*/SKILL.md
        │  list_skills()：glob + load_skill()（99–111）
        ▼
render_skills_block(limit=8)（161–173）
        │  "以下是此前会话沉淀下来的核对方法…"
        ▼
FinancialAgent._system_messages()（planner.py:67–96）
        │  追加为第 2 条 system 消息（有方法时）
        ▼
LLM 判断当前问题是否匹配 → 调用 read_skill(name)
        ▼
ToolBox.read_skill()（tools.py:167–182）→ load_skill()
        ▼
{"name","title","description","steps","source_session"}
```

### 3.3 一次实际生成的文件

`data/stock_data/skills/skill-demo-1130-2212/SKILL.md`（节选）：

```markdown
---
name: skill-demo-1130-2212
description: "用于准确提取并验证公司财报中毛利率数值的标准化操作流程。"
session: skill-demo
created: 2026-11-30 22:12:15
sources: ["msg-001", "msg-002", "msg-003", "msg-004", "msg-005", "msg-006", "msg-007", "msg-008"]
---

# 财报毛利率核对三步法

1. 确认用户所问<指标名>的口径：明确是<报告期>的<口径：单季/全年>，以及币种（<币种：美元/人民币>）；依据来自用户原始提问及[msg-006]中关于口径混淆的警示。
2. 定位<公司><报告期><口径：单季/全年>利润表，提取「营业收入」和「营业成本」字段，用公式（营业收入－营业成本）÷ 营业收入计算毛利率；依据来自[msg-004]中华泰证券研报第9页利润表的实操路径。
3. 交叉核对至少一份独立研报或财报原文中同口径的毛利率数值；若两份材料不一致，以财报原文为准，研报数据仅作参考；若任一材料缺失该口径数据，标注‘待确认’；依据来自[msg-008]的明确指令及[msg-002][msg-004]中对单源数据风险的规避实践。
```

具体数值 `577.96`、`18.0%`、`22.6%` 都被替换成了 `<…>` 占位符；文件名中的 `1130-2212` 来自 `_slugify` 的退化时间戳。注意提示词虽然要求不写报告名/页码，实际产出的第 2 条仍保留了「华泰证券研报第9页」——程序不校验这类残留（见 §6 第 6 条）。

## 4. 依赖与配置

| 类别 | 内容 |
| --- | --- |
| 标准库 | `json`（19）、`re`（20）、`time`（21）、`dataclasses.dataclass/field`（22）、`pathlib.Path`（23）、`typing.Dict/List/Optional`（24） |
| 项目内模块 | `llm.client.chat_json`（26）；不直接 import `MemoryManager`，`manager` 按鸭子类型使用 `session(id).archive` |
| 环境变量 | 本模块不直接读取；`chat_json` → `chat()` 会 `load_dotenv()` 并读取 `DASHSCOPE_API_KEY`；模型回退顺序为 `model` → `DASHSCOPE_CHAT_MODEL` → `qwen-plus`（`src/finproof/llm/client.py:100`） |
| 文件路径 | 默认 `data/stock_data/skills/<slug>/SKILL.md`；可用 `directory` 参数覆盖（测试用临时目录） |
| 常量阈值 | `MAX_DESCRIPTION_CHARS=120`、`MIN_STEPS=3`、`MAX_STEPS=5`（31–33） |
| 版本库 | 存储目录已加入 `.gitignore:196–197`，不入库 |

## 5. 调用关系

### 5.1 上游调用方

| 调用方 | 位置 | 用途 |
| --- | --- | --- |
| `skill distill` 命令 | `src/finproof/cli.py:299–328` | 读会话归档 → `distill_skill(...)` → 打印结果与路径；捕获 `ValueError`/`FileExistsError` 转 `ClickException` |
| `skill list` 命令 | `src/finproof/cli.py:331–343` | `list_skills()` → 打印名称、标题、步骤数、来源会话 |
| `skill show` 命令 | `src/finproof/cli.py:346–360` | `load_skill(name)` → 打印完整说明与步骤 |
| `FinancialAgent._system_messages` | `src/finproof/agent/planner.py:69–76` | `render_skills_block()` → 第 2 条 system 消息 |
| `ToolBox.read_skill` | `src/finproof/agent/tools.py:167–182` | 模型调用 `read_skill(name)` → `load_skill(name)` |

### 5.2 下游依赖

| 被依赖方 | 位置 | 用途 |
| --- | --- | --- |
| `llm.client.chat_json` | `src/finproof/llm/client.py:137–145` | 一次提炼调用；内部 `chat()` 负责重试与环境加载 |
| `MemoryManager.session` | `src/finproof/memory/manager.py:78–95` | `distill_skill` 通过 manager 取 `archive` |
| `ShortTermMemory.archive` | `src/finproof/memory/short_term.py` | 提供窗口外的 `Turn` 列表 |

`skill.py` 不反向依赖 CLI 或 agent；`memory/__init__.py:22–28` 会重新导出 `Skill`/`distill_skill`/`list_skills`/`load_skill`/`render_skills_block`（`__all__` 40–44），因此既可 `from memory import ...`，也可显式 `from memory.skill import ...`（CLI 与 planner 都采用延迟导入）。

## 6. 注意事项 / 坑

1. **空步骤校验实际不可达**。235 行先做了 `if str(s).strip()` 过滤，241–242 的 `all(steps)` 永远不会为假。模型若返回 3 条中 1 条为空，结果是只剩 2 条并触发 239 的「步骤数」错误，错误信息不会指出「有空步骤」。
2. **`created` 只写不读**。`load_skill()` 构造 `Skill` 时没有解析 frontmatter 的 `created`，`created_at` 取默认的当前时间；`list_skills()` 的「按创建时间倒序」名不副实，多份 skill 的顺序接近目录遍历顺序。前端要按创建时间排序时应自己解析文件或用文件 mtime。
3. **长会话只保留尾部**。`_transcript()` 每条截 1200 字、整体只留最后 6000 字。若关键口径在会话开头（例如用户最初说「只看单季、人民币」），可能被截掉；需要精确控制时传裁剪后的 `turns`。
4. **slug 会撞名**。全中文标题退化成 `<session_id>-月日-时分`，只精确到分钟；同一分钟重复提炼、或两个 ASCII 标题前 40 字符相同，都会得到同一目录。已有目录必须显式 `--force` 才会覆盖。
5. **所谓原子写只覆盖 rename 阶段**。`tmp.write_text()` 期间进程被杀会留下 `SKILL.md.tmp`；下一次同目录写入会覆盖它，但不会自动清理其他残留。没有 `fsync`，断电场景不保证落盘。
6. **不校验占位符**。提示词要求把 `577.96`、`18.0%`、`22.6%` 这类本次数值换成 `<指标名>` 等字段，但程序不检查残留数字，也不检查报告名/页码。实测 8 条消息的演示会话里三个数值都被正确替换，但第 2 条仍写了「华泰证券研报第9页」——这依赖模型自觉；批量生成后建议抽检：

   ```bash
   grep -nE '[0-9]{2,}' data/stock_data/skills/*/SKILL.md
   ```

7. **`read_skill` 的错误提示指向不存在的工具**。`tools.py:173–174` 返回 `"hint": "可用 list_skills 查看已有方法"`，但 agent 工具集里没有 `list_skills` 工具（只有 CLI `skill list` 和模块函数），模型无法按提示自救。排查时应改看 CLI 或直接检查目录。
8. **手写/手改文件容易绕过校验**。`load_skill()` 不检查 description 长度和 steps 条数；frontmatter 是逐行 `key: value`，说明里带换行会破坏结构（自产文件用 JSON 转义，不受影响）；步骤只认 `1.`/`1、` 前缀，改成 `-` 列表会读不到。自产文件不受影响，手工维护时需按格式来。
9. **坏文件被静默跳过**。`list_skills()` 捕获 `OSError`/`ValueError` 后 `continue`，注入清单里会少一条但不报错；怀疑漏方法时用 `skill show <name>` 或直接 `load_skill()` 复现具体异常。
10. **提炼失败仍可能产生费用**。校验发生在 LLM 调用之后，`ValueError` 只保证不写盘，不保证不扣 token；批量重试前先确认提示词/模型是否稳定返回 JSON。
11. **实测端到端行为**：从一段 8 条消息的 `skill-demo` 会话提炼出「财报毛利率核对三步法」，`577.96`、`18.0%`、`22.6%` 均被替换成占位符。agent 一次运行中第一步就是 `read_skill({"name": "skill-demo-1130-2212"}) 0.0s`，随后才检索与作答（`[步骤 2] search_reports ... 0.29s`、`[步骤 3] answer_question ... 81.51s`），说明「清单注入 → 模型自选 read_skill → 按步骤执行」链路可用；耗时主要来自最后的回答生成，读 skill 本身可忽略。

## 7. 最小使用示例

### 7.1 从会话提炼

```python
from finproof.memory.manager import MemoryManager
from finproof.memory.skill import distill_skill

manager = MemoryManager()          # 默认读 data/stock_data/sessions/*.json
try:
    skill = distill_skill(
        "skill-demo",
        manager=manager,
        name="gross-margin-check",  # 不传则用标题生成 slug
    )
    print(skill.name, skill.description)
    for i, step in enumerate(skill.steps, 1):
        print(i, step)
finally:
    manager.close()
```

等价 CLI：

```bash
python main.py skill distill skill-demo --name gross-margin-check
python main.py skill list
python main.py skill show gross-margin-check
```

### 7.2 直接传入消息（测试/离线复盘）

```python
from finproof.memory.skill import distill_skill

turns = [
    {"role": "user", "text": "帮我核对中芯国际 2025Q3 的毛利率", "msg_id": "msg-001"},
    {"role": "assistant", "text": "单季毛利率 22.6%，数据来自利润表……", "msg_id": "msg-002"},
]
skill = distill_skill("adhoc-demo", turns=turns, name="gross-margin-check")
print(skill.to_dict())
```

`turns` 至少要有 `min_turns`（默认 2）条非空消息，否则抛 `ValueError`。

### 7.3 读取并注入

```python
from finproof.memory.skill import list_skills, load_skill, render_skills_block

print(render_skills_block(limit=8))   # 直接作为 system prompt 的一段
skill = load_skill("gross-margin-check")
print(skill.title, skill.steps)
print(list_skills())                  # 按 created_at 倒序（见 §6 第 2 条）
```

### 7.4 走 agent 工具

```python
from finproof.agent.tools import ToolBox

box = ToolBox(pipeline)               # pipeline 为已构建的 Pipeline
box.set_session("skill-demo")
result = box.read_skill("gross-margin-check")
# {"name": "...", "title": "...", "description": "...", "steps": [...], "source_session": "..."}
```
