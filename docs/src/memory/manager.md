# manager.py 分析报告

> 面向：需要理解「多轮问答的记忆上下文怎么拼出来」「会话文件与元数据落在哪、怎么恢复」「为什么注入 token 比朴素拼接少」「摘要里的结论怎么按编号回溯原话」的开发者，以及要排查「重启后追问丢失公司名」「摘要越写越短」「stats 数字对不上」的人。
> 覆盖：`src/finproof/memory/manager.py`（280 行），即分级记忆的门面：会话缓存、增量摘要、上下文构建、写回、编号回溯、观测与清理。
> 最后更新：2026-11-30

## 0. 一句话定位

把「短期窗口（`ShortTermMemory`）+ 长期召回（`MemoryStore`）」粘成一个对象，对上层只暴露
`build_context` / `record_turn` / `get_message` / `stats` 四个动作，并负责会话 JSON 与 `meta.json` 的落盘与恢复。

```
build_context(sid, q, company)                              record_turn(sid, q, a, refs, company)
  ├─ session(sid) ── load sessions/<safe>.json ──┐            ├─ add("user", q) / add("assistant", a)   (187-188)
  ├─ session.context_block() → 摘要+编号+原文   │            ├─ user_id, answer_id = last(2) 的 msg_id (190)
  ├─ store.search(q, top_k) → List[MemoryHit]    │            ├─ store.index_turns([... msg_id ...])    (194-212)
  │   （不传 session_id → 跨会话召回）            │            ├─ session.save(<safe>.json)              (216)
  └─ 拼 block：【对话记忆】+【长期记忆】；stats：turns_in_window / turns_folded / turns_archived / source_ids / injected_tokens / naive_tokens
        ▼
  {block, recalled, last_company, stats} ──► processor._pending_memory_block（拼进 rag_context）
```

## 1. 模块职责

- **是什么**：分级记忆的编排层与对外门面。维护「每个 `session_id` 一个 `ShortTermMemory`」的进程内缓存与懒加载，
  把短期摘要/窗口与长期命中拼成 `block`，把一轮问答写回三层（短期内存、长期库、会话文件 + 公司元数据），
  按编号回溯原文，统计「朴素全量拼接 vs 实际注入」token，并提供会话重置与关闭落盘。
- **不是什么**：不实现窗口淘汰与折叠（`src/finproof/memory/short_term.py`）；不实现存储与检索（`src/finproof/memory/long_term.py`）；
  不决定 prompt 模板与答案生成（`src/finproof/qa/processor.py:180–183` 只把 block 拼进 `rag_context`）；不做公司名抽取
  （`processor.answer_conversation` 自己抽，`manager` 只提供 `last_company` 兜底）。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_SESSIONS_DIR` | 22–24 | 常量 | 仓库根 `data/stock_data/memory/sessions`（`parents[2]`） |
| `_SUMMARY_SYSTEM` | 26–35 | 常量 | 增量摘要系统提示：≤150 字、逐字保留标识符、修正以最新为准、只输出正文 |
| `MemoryManager` | 38–280 | 类 | 门面：会话管理 + 上下文 + 写回 + 回溯 + 统计 |
| `__init__` | 39–66 | 方法 | 依赖注入（`store`/`prefer`）与全部参数、状态初始化 |
| `_session_path` / `_meta_path` | 71–73 / 75–76 | 方法 | `session_id` 消毒后拼 `<safe>.json` / `<safe>.meta.json`（`with_suffix`） |
| `session` | 78–95 | 方法 | 懒加载会话：读文件、覆写窗口参数与 `fold_batch`、绑定摘要器、恢复公司 |
| `_summarize` | 97–117 | 方法 | 折叠回调：上一版摘要 + 新增早期原文 → `llm_chat` 增量摘要，截 400 字 |
| `build_context` | 122–173 | 方法 | 读路径：短期 block + 长期命中 → `{block, recalled, last_company, stats}` |
| `record_turn` | 178–233 | 方法 | 写路径：两条 `add` + 编号 + 长期入库 + 落盘 + 记公司 |
| `get_message` | 238–243 | 方法 | 按 `msg-NNN` 取回一条原文（dict），不存在返回 `None` |
| `stats` | 248–260 | 方法 | 累计 token 对比与后端计数 |
| `reset_session` / `close` | 262–272 / 274–280 | 方法 | 删会话文件/meta/缓存/长期记录 / 全量落盘后关 store |

## 2. 关键类与函数详解

### 2.1 `MemoryManager(...)`（39–66）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `store` | `None` | 直接注入 `MemoryStore`；为 `None` 时 `build_memory_store(prefer)`（51） |
| `prefer` | `"auto"` | 透传 `build_memory_store`：`auto` / `es` / `sqlite` |
| `max_turns` | `8` | 短期窗口消息条数（每次 `session()` 覆写进会话对象，82） |
| `max_tokens` | `1500` | 短期窗口 token 预算（同上，83） |
| `long_term_top_k` | `3` | 每轮长期召回条数；`<= 0` 关闭召回（137） |
| `summarize` | `True` | 是否用 LLM 折叠；`False` 时 `summarizer=None` → 抽取式 |
| `sessions_dir` | `None` | 会话目录，`None` 时 `DEFAULT_SESSIONS_DIR`（56） |
| `model` | `None` | 透传 `llm_chat` 的模型名；`None` 用 `client.py` 默认 |
| `summary_batch` | `2` | 攒够多少条被挤出的消息才调一次摘要；`session()` 把它写进 `ShortTermMemory.fold_batch`（84） |

- `src/finproof/memory/manager.py:51` `self.store = store if store is not None else build_memory_store(prefer)`——**构造即探活 ES**（`auto` 时），
  离线环境会在这里打印降级提示；测试建议直接注入 `SQLiteMemoryStore`。
- `src/finproof/memory/manager.py:56–57` 构造时 `sessions_dir.mkdir(parents=True, exist_ok=True)`；`60` `summary_batch = max(1, int(...))`（`0`/负数按 1 处理）；
  `61–66` 状态：`_sessions`、`_companies`、`tokens_naive`、`tokens_injected`（后两者是**累计计数器**，只增不减）。
- 注释 `59` 写明了动机：逐条折叠会让 8 轮对话触发 12 次调用，所以引入 `summary_batch` 攒批。

### 2.2 会话定位与懒加载（71–95）

- `src/finproof/memory/manager.py:72–73` `safe = re.sub(r"[^0-9A-Za-z_.-]", "_", session_id)[:80]`（**非 ASCII 字符整体变成下划线**，只保留前 80 字符），
  再拼 `sessions_dir / f"{safe}.json"`；`76` `.with_suffix(".meta.json")` 把 `.json` 换成 `.meta.json`。
- `src/finproof/memory/manager.py:78–95` 进程内只加载一次：`ShortTermMemory.load(...)` 后**强制覆写** `max_turns`/`max_tokens`（文件里的旧值失效，82–83），
  **`fold_batch = self.summary_batch`（84）**，并按 `self.summarize` 绑定 `self._summarize` 或 `None`（85）。
- `src/finproof/memory/manager.py:87–94` 首次加载时读 `meta.json` 恢复 `_companies[session_id]`；`except (OSError, ValueError): pass` 静默忽略损坏文件。
- **缓存无 TTL、无上限**：每个见过的 `session_id` 永久留在 `_sessions`/`_companies`。

### 2.3 `_summarize(old_summary, evicted) -> str`（97–117）

- **是增量折叠，不是全量重写**：`src/finproof/memory/manager.py:98–103` 文档说明只把「刚离开窗口」的原文并进上一版摘要，
  请求里不重发全部历史，因此单次折叠成本与轮数无关（`summary_batch` 让调用次数也降下来）。
- `src/finproof/memory/manager.py:104–107` 被挤出的轮次渲染成 `[{msg_id or 'msg-???'}] 用户/助手：{text[:400]}`，**每条只取前 400 字**，编号缺省用 `msg-???` 占位。
- `src/finproof/memory/manager.py:108` prompt = `【上一版摘要】{old or '（无）'}\n\n【新增早期原文】\n{history}`。
- `src/finproof/memory/manager.py:109–116` `llm_chat([system=_SUMMARY_SYSTEM, user=prompt], model=self.model, temperature=0.2)`；
  `117` 返回 `(text or "").strip()[:400]`，上限 400 字（不是 system 里要求的 150 字）。
- `src/finproof/memory/manager.py:26–35` `_SUMMARY_SYSTEM` 六条要求，其中两条决定「编号 + 事实」的可持续性：
  `31` 要求**逐字保留**公司名、指标名、期间、绝对数字、单位、页码；`33` 要求同一事实出现明确修正时**用最新表述替换旧表述**；
  `35` 要求只输出正文、不输出编号清单（编号由系统附加）。
- 失败语义：异常（如未配 `DASHSCOPE_API_KEY`，`src/finproof/llm/client.py:96–98` 抛 `RuntimeError`）或返回空串时，`ShortTermMemory._fold`
  （`short_term.py:160–163`）**退回抽取式摘要并保留上一版**，同时记录 `last_fold_error`——不会再出现「摘要被清空且无痕迹」。

### 2.4 `build_context(session_id, question, company=None) -> Dict`（122–173）

- `src/finproof/memory/manager.py:132–134` `session(session_id)` → `short_block = session.context_block()` → `short_tokens = estimate_tokens(short_block)`。
- `src/finproof/memory/manager.py:136–142` 只有 `long_term_top_k > 0` 且问题非空才召回；`store.search(question, top_k=...)`
  **不传 `session_id`**（跨会话召回，也是「跨会话保存事实」的本意，但会召回其他用户写入的内容）；召回异常只 `print` 一行并置空。
- `src/finproof/memory/manager.py:144–152` 拼两段：`【对话记忆】\n{short_block}`；有命中时 `【长期记忆（历史对话中检索到的事实）】` +
  每行 `- (MM-DD HH:MM) {hit.text[:200]}`（`when` 用 `localtime`，`ts=0` 时括号内为空）。
- `src/finproof/memory/manager.py:154–158` `block` 为两段 `\n\n` 连接；`injected = estimate_tokens(block)`；
  `naive = sum(t.tokens for t in session.recent()) + short_tokens`——`short_block` 里**已包含窗口原文**，窗口 token 被算了两次；两者累加进计数器。
- `src/finproof/memory/manager.py:159–173` 返回四键：

| 键 | 内容 |
|---|---|
| `block` | 可直接拼进 prompt 的文本（可能为 `""`） |
| `recalled` | `List[MemoryHit.to_dict()]`，含 `text/score/session_id/role/ts/msg_id/meta`（`msg_id` 可回溯短期归档） |
| `last_company` | 该会话最近记录的公司（省略主语的追问靠它补全，`processor.py:594`） |
| `stats` | `session_id`、`turns_in_window`、`turns_folded`、`turns_archived`、`summary_chars`、`source_ids`、`injected_tokens`、`naive_tokens` |

其中 `src/finproof/memory/manager.py:167` `turns_archived = len(session.archive)`（窗口外原文总数）、`169` `source_ids = session.source_ids()`
（摘要覆盖到的编号，前 12 个会出现在 prompt 的【原文编号】里）。

### 2.5 `record_turn(session_id, question, answer, references=None, company=None) -> Dict`（178–233）

- `src/finproof/memory/manager.py:187–188` 先 `add("user", question)` 再 `add("assistant", answer)`；每次 `add` 都可能挤出消息，
  但**只有攒够 `summary_batch` 条（或待折叠超预算）才真正调一次摘要**（见 `short_term.py:126–135`）。
- `src/finproof/memory/manager.py:190` `user_id, answer_id = (t.msg_id for t in session.last(2))`——本轮两条消息的编号；
  该生成器依赖「两次 add 之后归档尾部正好是本轮两条」，这也是 `last` 用归档而非窗口的原因。
- `src/finproof/memory/manager.py:192–212` `store.index_turns(session_id, [user_dict, assistant_dict])`，两条都带 `kind="turn"`、`company` 与 **`msg_id`**（202、209）；
  `except Exception` 只 `print`（213–214），失败不影响后续落盘。
- `src/finproof/memory/manager.py:216` **无论长期写入是否成功**都 `session.save(...)`（非原子写）；`217–224` 有 `company` 时更新 `_companies` 并覆写 `meta.json`。
- `src/finproof/memory/manager.py:225–233` 返回 `indexed`、`turns_in_window`、`turns_folded`、`turns_archived`、`summary`、
  **`msg_ids`（本轮两条编号，231）**、**`summary_sources`（摘要当前覆盖的编号，232）**。
- **`references` 参数接收后从未使用**（签名 183，函数体无引用）——引用来源/页码不会随记忆落盘。

### 2.6 `get_message(session_id, msg_id) -> Optional[Dict]`（238–243）

- `src/finproof/memory/manager.py:240` 委托 `self.session(session_id).get_message(msg_id)`（`short_term.py:196–201` 线性扫描归档）；
  `241–243` 命中返回 `turn.to_dict()`，不含则返回 `None`。
- 这是 `python main.py memory msg <session> msg-002`（`src/finproof/cli.py:413`）与 Agent 工具 `recall_memory` 的「编号 → 原话」通路。
- 注意：它**会触发会话懒加载**；对不存在的会话会先建一个空会话对象再返回 `None`（不会落盘，但会进 `_sessions` 缓存）。

### 2.7 `stats()`（248–260）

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

### 2.8 `reset_session` / `close`（262–280）

- `src/finproof/memory/manager.py:262–272` 删 `<safe>.json`、`<safe>.meta.json`（存在才删），弹出 `_companies` / `_sessions`。
- `src/finproof/memory/manager.py:271–272` `store.delete_session(session_id)`，返回
  `{"removed_session_file": True, "deleted_long_term": deleted}`——**`removed_session_file` 恒为 `True`**，即使文件本来不存在。
- `src/finproof/memory/manager.py:274–280` `close()` 遍历已加载会话逐个 `save`（异常吞掉）后 `store.close()`；不清理 `_sessions`。

## 3. 数据流与磁盘布局

```
data/stock_data/memory/                       (DEFAULT_SESSIONS_DIR 22-24; long_term.py:31-33)
├── long_term.db                              SQLite 兜底后端（含 memory_ids 旁表）
└── sessions/  `<safe>.json` = {
                  max_turns, max_tokens, summary, covered, pending_ids,
                  evicted_count, next_index, archive[], window_ids[]
              }                               (short_term.py:243-254)
               `<safe>.meta.json` = {"company": "中芯国际"}
```

`processor.answer_conversation`（`src/finproof/qa/processor.py:576`）：`build_context`(590) → block 存入 `_pending_memory_block`(591) →
用 `last_company` 补全公司(594) → 检索/生成时在 `processor.py:180–183` 拼进 `rag_context` →
`record_turn`(612) → 结果挂在 `answer["memory"]`(619)。

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库/标准库 | 无直接第三方依赖（LLM 与存储都经项目内封装）；标准库 `json`(12)、`re`(13)、`time`(14)、`pathlib`(15)、`typing`(16) |
| 项目内模块 | `llm.client.chat`（18；`src/finproof/llm/client.py:85`）；`long_term`（19）；`short_term`（20） |
| 环境变量 | `ES_URL` / `FINPROOF_MEMORY_INDEX`（经 `long_term.py:28–29`）；`DASHSCOPE_API_KEY` / `DASHSCOPE_CHAT_MODEL`（经 `src/finproof/llm/client.py:96`、`100`） |
| 文件路径 | `data/stock_data/memory/sessions/<safe>.json`、`<safe>.meta.json`、`data/stock_data/memory/long_term.db` |
| 常量/阈值 | `_SUMMARY_SYSTEM`(26–35)；会话名截 80 字符(72)；每条原文截 400 字(105)；摘要截 400 字(117)；每条长期记忆截 200 字(151)；`temperature=0.2`(115)；`summary_batch=2`(49)；`saved_ratio` 4 位小数(259) |

## 5. 调用关系

- `src/finproof/memory/__init__.py:20` 导出 `MemoryManager`（`__all__` 31）；`src/finproof/qa/processor.py:572` `attach_memory(manager)` 挂载；
  `590` `build_context`；`591` 取 `block`；`612` `record_turn`；`619` 把 `stats + recorded` 挂到答案。
- `src/finproof/pipeline.py:603–605` 与 `631–633`：`memory` 参数为空时默认 `MemoryManager(prefer="auto")`（`answer_conversation` 与 `ask_agent` 各一处）。
- `src/finproof/cli.py:375–377`（`memory show`）、`407–409`（`memory msg`）、`436–438`（`chat`，带全部记忆参数）、`537–539`（`agent`）按 CLI 参数构造。
- `app_streamlit.py:26–27` `get_memory()` 构造带 `max_turns` / `long_term_top_k` 的实例。
- 它调用谁：`build_memory_store`（`long_term.py:460`）、`MemoryStore.search/index_turns/count/delete_session/close`、
  `ShortTermMemory.load/context_block/add/save/get_message/source_ids`、`estimate_tokens`、`llm.client.chat`（`src/finproof/llm/client.py:85`）。

## 6. 注意事项 / 坑

1. **`naive_tokens` 双重计数**：`manager.py:156` 把窗口 token 加上 `short_block`（本身含窗口原文），`saved_ratio` 系统性偏大，不能当真实节省比例对外汇报。
2. **长期召回不带 `session_id`**（139）：`session_id` 只是写入字段，检索是全库的；多用户场景会串记忆。不过命中的 `msg_id` 只在该 `session_id` 的短期归档里有效，跨会话命中不能拿它去 `memory msg` 原会话之外回溯。
3. **`references` 是死参数**（183）：引用页码不进长期库，追问「刚才那份 PDF 第几页」无记忆可用。
4. **构造即探活**（51）：`auto` 下每个新 `MemoryManager()` 都会 `requests.get(ES)`（2s 超时），离线环境尤其慢；测试请注入 `store=`。
5. **摘要失败不再清空，但要主动看 `last_fold_error`**：`_summarize` 抛异常或返回空时，`ShortTermMemory._fold` 退回抽取式并保留上一版（`short_term.py:160–163`）；
   `record_turn` 不会把该字段抛给调用方，只有直接读 `session.last_fold_error` 才能发现降级。
6. **折叠是同步且攒批的**：`summary_batch=2` 时 8 轮对话实测从 12 次 LLM 调用降到 2–4 次；但某次 `add` 恰好凑满一批时，
   `_fold` 仍会在 `record_turn` 内阻塞一次 LLM 请求，叠加检索与生成，`record_turn` 仍是延迟点。
7. **`summary_sources` 只覆盖已折叠前缀**（232）：`_pending` 里的原文（已挤出、未满一批）不在 `source_ids()` 中，
   prompt 的【原文编号】因此可能比【未折叠的早期对话】「旧」一截；两块合起来才是完整历史。
8. **会话名消毒会碰撞**：非 ASCII 统一变 `_` 且截 80 字符，`"用户A"`/`"用户B"` 会共用同一份文件。
9. **`_sessions` 无上限无 TTL**：长驻进程会一直增长，`close()` 也不清理。
10. **`reset_session` 恒报 `removed_session_file: True`**（272），不重置 token 计数器；**`stats()["long_term_records"]` 每次打后端**（254），ES 下每轮多一次 HTTP。
11. **落盘非原子**（`short_term.py:299`、本文件 216）：进程被杀可能留半截 JSON，下次 `ShortTermMemory.load` 直接抛异常。
12. **进程内缓存与磁盘可能不一致**：`session()` 只加载一次，其他进程改写了 meta 也不会重读；`get_message` 也会触发这次加载。

## 7. 最小使用示例

```python
from finproof.memory import MemoryManager
from finproof.memory.long_term import build_memory_store

mgr = MemoryManager(
    store=build_memory_store("sqlite", path="/tmp/finproof_mem.db"),
    max_turns=4, max_tokens=400, long_term_top_k=2,
    summarize=False, sessions_dir="/tmp/finproof_sessions",
    summary_batch=2,          # 攒 2 条再折叠；无需 LLM 时这参数不影响结果
)

ctx = mgr.build_context("user-1", "中芯国际2024年营业收入是多少？")
print(ctx["block"], ctx["stats"])

recorded = mgr.record_turn("user-1", "中芯国际2024年营业收入是多少？",
                           "577.96 亿元，同比增长 27.7%。", company="中芯国际")
print(recorded["msg_ids"], recorded["summary_sources"])   # ['msg-001', 'msg-002'] / []

ctx2 = mgr.build_context("user-1", "那毛利率呢？")
print(ctx2["last_company"], ctx2["block"], mgr.stats())   # 中芯国际 + 上下文 + 累计统计

turn = mgr.get_message("user-1", "msg-002")               # 按编号回溯原话
print(turn["role"], turn["text"])

mgr.reset_session("user-1")
mgr.close()
```
