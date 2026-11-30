# manager.py 分析报告

> 面向：需要理解「多轮问答的记忆上下文怎么拼出来」「会话文件与元数据落在哪、怎么恢复」「为什么注入 token 比朴素拼接少」的开发者，以及要排查「重启后追问丢失公司名」「摘要被清空」「stats 数字对不上」的人。
> 覆盖：`src/ragcy/memory/manager.py`（241 行），即分级记忆的门面：会话缓存、上下文构建、写回、观测与清理。
> 最后更新：2026-11-30

## 0. 一句话定位

把「短期窗口（`ShortTermMemory`）+ 长期召回（`MemoryStore`）」粘成一个对象，对上层只暴露
`build_context` / `record_turn` / `stats` 三个动作，并负责会话 JSON 与 `meta.json` 的落盘与恢复。

```
build_context(sid, q, company)                              record_turn(sid, q, a, refs, company)
  ├─ session(sid) ── load sessions/<safe>.json ──┐            ├─ add("user", q) / add("assistant", a)   (170-171)
  ├─ session.context_block() → 摘要+最近对话     │            ├─ store.index_turns([user, assistant])  (175)
  ├─ store.search(q, top_k) → List[MemoryHit]    │            ├─ session.save(<safe>.json)             (190)
  │   （不传 session_id → 跨会话召回）            │            └─ company → <safe>.meta.json          (194)
  └─ 拼 block：【对话记忆】+【长期记忆】；stats：turns_in_window / turns_folded / summary_chars / injected_tokens / naive_tokens
        ▼
  {block, recalled, last_company, stats} ──► processor._pending_memory_block（拼进 rag_context）
```

## 1. 模块职责

- **是什么**：分级记忆的编排层与对外门面。维护「每个 `session_id` 一个 `ShortTermMemory`」的进程内缓存与懒加载，
  把短期摘要/窗口与长期命中拼成 `block`，把一轮问答写回三层（短期内存、长期库、会话文件 + 公司元数据），
  统计「朴素全量拼接 vs 实际注入」token，并提供会话重置与关闭落盘。
- **不是什么**：不实现窗口淘汰与折叠（`src/ragcy/memory/short_term.py`）；不实现存储与检索（`src/ragcy/memory/long_term.py`）；
  不决定 prompt 模板与答案生成（`src/ragcy/qa/processor.py:180–183` 只把 block 拼进 `rag_context`）；不做公司名抽取
  （`processor.answer_conversation` 自己抽，`manager` 只提供 `last_company` 兜底）。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_SESSIONS_DIR` | 22–24 | 常量 | 仓库根 `data/stock_data/memory/sessions`（`parents[3]`） |
| `_SUMMARY_SYSTEM` | 26–30 | 常量 | 摘要系统提示：≤150 字，保留公司/指标/期间/数字/未解决追问，不加前缀 |
| `MemoryManager` | 33–241 | 类 | 门面：会话管理 + 上下文 + 写回 + 统计 |
| `__init__` | 34–58 | 方法 | 依赖注入（`store`/`prefer`）与全部参数、状态初始化 |
| `_session_path` / `_meta_path` | 63–65 / 67–68 | 方法 | `session_id` 消毒后拼 `<safe>.json` / `<safe>.meta.json`（`with_suffix`） |
| `session` | 70–86 | 方法 | 懒加载会话：读文件、覆写窗口参数、绑定摘要器、恢复公司 |
| `_summarize` | 88–102 | 方法 | 折叠回调：调 `ragcy.llm.client.chat` 生成滚动摘要，截 400 字 |
| `build_context` | 107–156 | 方法 | 读路径：短期 block + 长期命中 → `{block, recalled, last_company, stats}` |
| `record_turn` | 161–204 | 方法 | 写路径：两条 `add` + 长期入库 + 落盘 + 记公司 |
| `stats` | 209–221 | 方法 | 累计 token 对比与后端计数 |
| `reset_session` / `close` | 223–233 / 235–240 | 方法 | 删会话文件/meta/缓存/长期记录 / 全量落盘后关 store |

## 2. 关键类与函数详解

### 2.1 `MemoryManager(...)`（34–58）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `store` | `None` | 直接注入 `MemoryStore`；为 `None` 时 `build_memory_store(prefer)`（45） |
| `prefer` | `"auto"` | 透传 `build_memory_store`：`auto` / `es` / `sqlite` |
| `max_turns` | `8` | 短期窗口消息条数（每次 `session()` 覆写进会话对象，74） |
| `max_tokens` | `1500` | 短期窗口 token 预算（同上，75） |
| `long_term_top_k` | `3` | 每轮长期召回条数；`<= 0` 关闭召回（122） |
| `summarize` | `True` | 是否用 LLM 折叠；`False` 时 `summarizer=None` → 抽取式 |
| `sessions_dir` | `None` | 会话目录，`None` 时 `DEFAULT_SESSIONS_DIR` |
| `model` | `None` | 透传 `llm_chat` 的模型名；`None` 用 `client.py` 默认 |

- `src/ragcy/memory/manager.py:45` `self.store = store if store is not None else build_memory_store(prefer)`——**构造即探活 ES**（`auto` 时），
  离线环境会在这里打印降级提示；测试建议直接注入 `SQLiteMemoryStore`。
- `src/ragcy/memory/manager.py:51` 构造时 `sessions_dir.mkdir(parents=True, exist_ok=True)`；`53–58` 状态：`_sessions`、`_companies`、
  `tokens_naive`、`tokens_injected`（后两者是**累计计数器**，只增不减）。

### 2.2 会话定位与懒加载（63–86）

- `src/ragcy/memory/manager.py:64–65` `safe = re.sub(r"[^0-9A-Za-z_.-]", "_", session_id)[:80]`（**非 ASCII 字符整体变成下划线**，只保留前 80 字符），
  再拼 `sessions_dir / f"{safe}.json"`；`68` `.with_suffix(".meta.json")` 把 `.json` 换成 `.meta.json`。
- `src/ragcy/memory/manager.py:71–77` 进程内只加载一次：`ShortTermMemory.load(...)` 后**强制覆写** `max_turns`/`max_tokens`（文件里的旧值失效），
  并按 `self.summarize` 绑定 `self._summarize` 或 `None`。
- `src/ragcy/memory/manager.py:78–85` 首次加载时读 `meta.json` 恢复 `_companies[session_id]`；`except (OSError, ValueError): pass` 静默忽略损坏文件。
- **缓存无 TTL、无上限**：每个见过的 `session_id` 永久留在 `_sessions`/`_companies`。

### 2.3 `_summarize(old_summary, evicted) -> str`（88–102）

- `src/ragcy/memory/manager.py:90–92` 被挤出的轮次渲染成 `用户：…/助手：…`，**每条只取前 400 字**。
- `src/ragcy/memory/manager.py:93` prompt = `【已有摘要】{old_summary or '（无）'}\n\n【新增对话】\n{history}`。
- `src/ragcy/memory/manager.py:94–101` `llm_chat([system=_SUMMARY_SYSTEM, user=prompt], model=self.model, temperature=0.2)`；
  `102` 返回 `(text or "").strip()[:400]`，上限 400 字（不是 system 里要求的 150 字）。
- 返回空串时 `ShortTermMemory._fold` 会**把空串直接赋给 `_summary`**（`short_term.py:113` 只在异常时兜底）→ 摘要被清空。
- 异常（如未配 `DASHSCOPE_API_KEY`，`src/ragcy/llm/client.py:74–76` 抛 `RuntimeError`）冒泡到 `ShortTermMemory._fold` 的
  `except Exception`，静默退化为抽取式摘要。

### 2.4 `build_context(session_id, question, company=None) -> Dict`（107–156）

- `src/ragcy/memory/manager.py:117–119` `session(session_id)` → `short_block = session.context_block()` → `short_tokens = estimate_tokens(short_block)`。
- `src/ragcy/memory/manager.py:121–127` 只有 `long_term_top_k > 0` 且问题非空才召回；`store.search(question, top_k=...)`
  **不传 `session_id`**（跨会话召回，也是「跨会话保存事实」的本意，但会召回其他用户写入的内容）；召回异常只 `print` 一行并置空。
- `src/ragcy/memory/manager.py:129–137` 拼两段：`【对话记忆】\n{short_block}`；有命中时 `【长期记忆（历史对话中检索到的事实）】` +
  每行 `- (MM-DD HH:MM) {hit.text[:200]}`（`when` 用 `localtime`，`ts=0` 时括号内为空）。
- `src/ragcy/memory/manager.py:139–143` `block` 为两段 `\n\n` 连接；`injected = estimate_tokens(block)`；
  `naive = sum(t.tokens for t in session.recent()) + short_tokens`——`short_block` 里**已包含窗口原文**，窗口 token 被算了两次；两者累加进计数器。
- `src/ragcy/memory/manager.py:144–156` 返回四键：

| 键 | 内容 |
|---|---|
| `block` | 可直接拼进 prompt 的文本（可能为 `""`） |
| `recalled` | `List[MemoryHit.to_dict()]`（含 `text/score/session_id/role/ts/meta`） |
| `last_company` | 该会话最近记录的公司（省略主语的追问靠它补全，`processor.py:593`） |
| `stats` | `session_id`、`turns_in_window`、`turns_folded`、`summary_chars`、`injected_tokens`、`naive_tokens` |

### 2.5 `record_turn(session_id, question, answer, references=None, company=None) -> Dict`（161–204）

- `src/ragcy/memory/manager.py:170–171` 先 `add("user", question)` 再 `add("assistant", answer)`；**每次 `add` 都可能触发一次淘汰+一次 LLM 折叠**，
  即一轮最多 2 次额外 LLM 调用，全部在 `record_turn` 内同步完成。
- `src/ragcy/memory/manager.py:173–186` `store.index_turns(session_id, [user_dict, assistant_dict])`，两条都带 `kind="turn"` 与 `company`；
  `except Exception` 只 `print`，失败不影响后续落盘。
- `src/ragcy/memory/manager.py:190` **无论长期写入是否成功**都 `session.save(...)`（非原子写）；`191–198` 有 `company` 时更新 `_companies` 并覆写 `meta.json`。
- `src/ragcy/memory/manager.py:199–204` 返回 `indexed`、`turns_in_window`、`turns_folded`、`summary`。
- **`references` 参数接收后从未使用**（签名 166，函数体无引用）——引用来源/页码不会随记忆落盘。

### 2.6 `stats()`（209–221）

| 字段 | 定义 |
|---|---|
| `backend` | `self.store.name`（`elasticsearch` / `sqlite`） |
| `long_term_records` | `self.store.count()`——**每次调用都打一次后端**（ES 是一次 `_count` HTTP） |
| `sessions` | `len(self._sessions)`，只数**本进程已加载**的会话，不是磁盘会话总数 |
| `tokens_naive` | 累计「朴素全量拼接」token（含 2.4 的双重计数） |
| `tokens_injected` | 累计实际注入 token |
| `tokens_saved` | `max(0, naive - injected)`，保证不为负 |
| `saved_ratio` | `round(saved / naive, 4)`，`naive == 0` 时 `0.0` |

计数器**永不清零**：`reset_session` 不重置它们，多次 `stats()` 之间也是累计值。

### 2.7 `reset_session` / `close`（223–240）

- `src/ragcy/memory/manager.py:224–231` 删 `<safe>.json`、`<safe>.meta.json`（存在才删），弹出 `_companies` / `_sessions`。
- `src/ragcy/memory/manager.py:232–233` `store.delete_session(session_id)`，返回
  `{"removed_session_file": True, "deleted_long_term": deleted}`——**`removed_session_file` 恒为 `True`**，即使文件本来不存在。
- `src/ragcy/memory/manager.py:235–240` `close()` 遍历已加载会话逐个 `save`（异常吞掉）后 `store.close()`；不清理 `_sessions`。

## 3. 数据流与磁盘布局

```
data/stock_data/memory/                       (DEFAULT_SESSIONS_DIR 22-24; long_term.py:30-32)
├── long_term.db                              SQLite 兜底后端
└── sessions/  `<safe>.json` = {max_turns, max_tokens, summary, evicted_count, turns[]}
               `<safe>.meta.json` = {"company": "中芯国际"}
```

`processor.answer_conversation`（`src/ragcy/qa/processor.py:576`）：`build_context`(590) → block 存入 `_pending_memory_block`(591) →
用 `last_company` 补全公司(593–604) → 检索/生成时在 `processor.py:180–183` 拼进 `rag_context` →
`record_turn`(612) → 结果挂在 `answer["memory"]`(619)。

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库/标准库 | 无直接第三方依赖（LLM 与存储都经项目内封装）；标准库 `json`(12)、`re`(13)、`time`(14)、`pathlib`(15)、`typing`(16) |
| 项目内模块 | `ragcy.llm.client.chat`（18；`src/ragcy/llm/client.py:64`）；`long_term`（19）；`short_term`（20） |
| 环境变量 | `ES_URL` / `RAGCY_MEMORY_INDEX`（经 `long_term.py:28–29`）；`DASHSCOPE_API_KEY` / `DASHSCOPE_CHAT_MODEL`（经 `src/ragcy/llm/client.py:74–78`） |
| 文件路径 | `data/stock_data/memory/sessions/<safe>.json`、`<safe>.meta.json`、`data/stock_data/memory/long_term.db` |
| 常量/阈值 | `_SUMMARY_SYSTEM`(26–30)；会话名截 80 字符(64)；单轮截 400 字(91)；摘要截 400 字(102)；每条长期记忆截 200 字(136)；`temperature=0.2`(100)；`saved_ratio` 4 位小数(220) |

## 5. 调用关系

- `src/ragcy/memory/__init__.py:20` 导出 `MemoryManager`（`__all__` 24）；`src/ragcy/qa/processor.py:572` `attach_memory(manager)` 挂载；
  `590` `build_context`；`591` 取 `block`；`612` `record_turn`；`619` 把 `stats + recorded` 挂到答案。
- `src/ragcy/pipeline.py:605` `MemoryManager(prefer="auto")`（未传 memory 时的默认构造）；`pipeline.py:595` `answer_conversation` 是入口。
- `src/ragcy/cli.py:305–312` 按 CLI 参数构造；`325` 每轮传入 `pipeline.answer_conversation`；`330–335` 打印窗口/token；`336` `stats()`；`337` `close()`。
- 它调用谁：`build_memory_store`（`long_term.py:378`）、`MemoryStore.search/index_turns/count/delete_session/close`、`ShortTermMemory.load/context_block/add/save`、`estimate_tokens`、`ragcy.llm.client.chat`（`src/ragcy/llm/client.py:64`）。

## 6. 注意事项 / 坑

1. **`naive_tokens` 双重计数**：`manager.py:141` 把窗口 token 加上 `short_block`（本身含窗口原文），`saved_ratio` 系统性偏大，不能当真实节省比例对外汇报。
2. **长期召回不带 `session_id`**（124）：`session_id` 只是写入字段，检索是全库的；多用户场景会串记忆。
3. **`references` 是死参数**（166）：引用页码不进长期库，追问「刚才那份 PDF 第几页」无记忆可用。
4. **构造即探活**（45）：`auto` 下每个新 `MemoryManager()` 都会 `requests.get(ES)`（2s 超时），离线环境尤其慢；测试请注入 `store=`。
5. **摘要可能被清空**：`_summarize` 返回 `""` 时 `_summary` 被直接赋空且无日志（见 2.3）；**折叠同步且一轮最多 2 次**（170–171），叠加检索与生成，`record_turn` 是明显延迟点。
6. **会话名消毒会碰撞**：非 ASCII 统一变 `_` 且截 80 字符，`"用户A"`/`"用户B"` 会共用同一份文件。
7. **`_sessions` 无上限无 TTL**：长驻进程会一直增长，`close()` 也不清理。
8. **`reset_session` 恒报 `removed_session_file: True`**（233），不重置 token 计数器；**`stats()["long_term_records"]` 每次打后端**（215），ES 下每轮多一次 HTTP。
9. **落盘非原子**（`short_term.py:177`、本文件 194）：进程被杀可能留半截 JSON，下次 `ShortTermMemory.load` 直接抛异常。
10. **进程内缓存与磁盘可能不一致**：`session()` 只加载一次，其他进程改写了 meta 也不会重读。

## 7. 最小使用示例

```python
from ragcy.memory import MemoryManager
from ragcy.memory.long_term import build_memory_store

mgr = MemoryManager(
    store=build_memory_store("sqlite", path="/tmp/ragcy_mem.db"),
    max_turns=4, max_tokens=400, long_term_top_k=2,
    summarize=False, sessions_dir="/tmp/ragcy_sessions",
)

ctx = mgr.build_context("user-1", "中芯国际2024年营业收入是多少？")
print(ctx["block"], ctx["stats"])

mgr.record_turn("user-1", "中芯国际2024年营业收入是多少？",
                "577.96 亿元，同比增长 27.7%。", company="中芯国际")
ctx2 = mgr.build_context("user-1", "那毛利率呢？")
print(ctx2["last_company"], ctx2["block"], mgr.stats())   # 中芯国际 + 上下文 + 累计统计

mgr.reset_session("user-1")
mgr.close()
```
