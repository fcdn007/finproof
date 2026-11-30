# short_term.py 分析报告

> 面向：需要理解「多轮对话为什么没有把历史全塞进 prompt」「窗口怎么挤出旧轮次、挤出后什么时候折叠成摘要」「每条消息的 `msg-NNN` 编号从哪来、怎么回溯原话」的开发者，以及要排查「追问丢上下文」「摘要越写越短」「摘要里提到的原文找不到」的人。
> 覆盖：`src/finproof/memory/short_term.py`（325 行），即分级记忆的短期窗口层：估算、写入、双约束淘汰、批量折叠、编号回溯、渲染、落盘。
> 最后更新：2026-11-30

## 0. 一句话定位

单会话的「滑动窗口 + 批量溢出折叠 + 原文归档」：最近 N 条消息保留原文窗口，被挤出的消息先攒够 `fold_batch` 条再压进一段滚动摘要；所有消息（含窗口外）都带 `msg-NNN` 编号存进 `_archive`，摘要与 prompt 都引用这些编号，因此「摘要里的结论」随时能回溯到原话。

```
add(role, text)                                       estimate_tokens(26–36)
   │ 空串直接返回 []（114–115）                          │ 汉字/1.5 + 其他/4，至少 1
   ▼                                                     ▼
 Turn(..., msg_id="msg-NNN")（116）──► _turns + _archive（118–119）
   │
   ▼
 _evict()（137–145）双约束 while（140–142）：条数 > max_turns 或 tokens > max_tokens
   │        且 len(_turns) > 1（至少留最后一条）
   ├── evicted: List[Turn]
   ▼
 _pending.extend(evicted)（122）──► _flush_pending()（126–135）
                                      ├─ 攒够 fold_batch 条 → _fold(batch)（128–131）
                                      └─ 剩余待折叠已超 max_tokens → 立即 _fold（132–135）
   ▼
 _fold()（147–165）：summarizer(old, batch) ── 失败/为空 ──► _extractive_summary(old, batch)（311–325）
   ▼                 _summary 更新（164）、covered += len(batch)（165）
 context_block()（221–240）= 【早期会话摘要】+【原文编号】+【未折叠的早期对话】+【最近对话】
```

## 1. 模块职责

- **是什么**：短期记忆容器。按「条数上限 + token 预算」维护 FIFO 窗口，把挤出的轮次**攒批**折叠成滚动摘要，同时保留全部原文归档（`_archive`）与编号索引，供对话记忆渲染和 `memory msg` 回溯；负责该容器的 JSON 往返与旧存档兼容。
- **不是什么**：不做长期存储与检索（`src/finproof/memory/long_term.py`）；不决定摘要用哪个模型、也不写摘要 prompt（LLM 摘要器由 `src/finproof/memory/manager.py:97` `_summarize` 注入）；不拼最终 prompt（外层「【对话记忆】」与长期记忆由 `MemoryManager.build_context` 加）；不做精确 token 计数。本模块**不 import 任何项目内模块**，可脱离项目单独测试。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_CJK` | 23 | 模块常量 | 汉字正则 `[\u3400-\u4dbf\u4e00-\u9fff]`，估算用 |
| `estimate_tokens` | 26–36 | 模块级函数 | 粗估 token：中文 1.5 字/token，其余 4 字符/token，非空至少 1 |
| `Turn` | 40–70 | dataclass | 一条消息 `{role, text, ts, tokens, msg_id}`，构造时自动补 token |
| `Turn.to_dict` / `from_dict` | 53–60 / 63–70 | 方法 | 单条消息 JSON 往返；`from_dict` 全字段带默认值 |
| `ShortTermMemory` | 73–308 | 类 | 单会话窗口 + 批量折叠摘要 + 原文归档 |
| `__init__` | 87–109 | 方法 | 参数校验与状态初始化（窗口 / 归档 / 待折叠 / 覆盖度） |
| `add` | 112–124 | 方法 | 编号 → 追加窗口与归档 → 淘汰 → 攒批折叠，返回被挤出的轮次 |
| `_flush_pending` | 126–135 | 方法 | 待折叠队列攒够 `fold_batch` 或超预算时调用 `_fold` |
| `_evict` | 137–145 | 方法 | 双约束 FIFO 淘汰，至少留最后一条，累加 `evicted_count` |
| `_fold` | 147–165 | 方法 | 调注入摘要器；失败/为空退回抽取式并记 `last_fold_error` |
| `used_tokens` / `summary` | 168–170 / 172–174 | property | 窗口 token 求和（每次重算）/ 滚动摘要只读 |
| `archive` / `pending` / `covered` | 176–179 / 181–184 / 186–189 | property | 全部历史原文 / 已挤出未折叠 / 已折叠条数 |
| `source_ids` / `get_message` / `last` | 191–194 / 196–201 / 203–204 | 方法 | 摘要覆盖的编号 / 按编号回溯原文 / 归档尾部 n 条 |
| `recent` / `render` | 206–207 / 209–219 | 方法 | 取窗口内最近 n 条 / 渲染成带编号的 `用户：…/助手：…` |
| `context_block` | 221–240 | 方法 | 摘要 + 编号 + 未折叠原文 + 最近对话；空会话返回 `""` |
| `to_dict` / `from_dict` | 243–254 / 256–292 | 方法 | 整体 JSON 往返（不含 `summarizer`），兼容旧存档 |
| `save` / `load` | 294–299 / 301–308 | 方法 | 落盘/读取；文件不存在时返回默认参数实例 |
| `_extractive_summary` | 311–325 | 模块级函数 | 无 LLM 兜底：保留旧摘要 + 提问 + 含数字片段，截尾 800 字 |

## 2. 关键类与函数详解

### 2.1 `estimate_tokens(text: str) -> int`（26–36）

- **作用**：为预算控制提供廉价估算，误差容忍度高（文档字符串明确 10% 误差无影响，精确计数由模型服务端做）。
- `src/finproof/memory/short_term.py:32–33` 空串返回 `0`（唯一 0 出口）。
- `src/finproof/memory/short_term.py:34–35` `cjk = len(_CJK.findall(text))`、`other = len(text) - cjk`：只有汉字算高密度部分，标点/空格/英文/数字全归 `other` 按 4 字符/token 计。
- `src/finproof/memory/short_term.py:36` `return max(1, int(cjk / 1.5 + other / 4))`：`1.5` = 一 token 约 1.5 汉字，`int()` 向下取整，`max(1, …)` 保证非空文本至少 1 token。

### 2.2 `Turn`（40–70）

- 字段：`role: str`（43）、`text: str`（44）、`ts: float = time.time()`（45）、`tokens: int = 0`（46）、**`msg_id: str = ""`（47）**。
- `src/finproof/memory/short_term.py:49–51` `__post_init__` 只在 `tokens` 为假值时估算，**显式传入 tokens 会保留**（反序列化靠它恢复旧计数）。
- `src/finproof/memory/short_term.py:53–60` `to_dict` 输出五个键，`msg_id` 在 `55` 行；`63–70` `from_dict` 全字段 `.get` 带默认：`role` 缺省 `"user"`、`ts` 缺省当前时间、`tokens` 缺省 0、`msg_id` 缺省空串；`ts=0` 会被当假值替换成当前时间。
- 空 `msg_id` 不会长期存在：`ShortTermMemory.from_dict` 载入旧存档时按归档位置补发编号（`274–276`），保证「编号 ↔ 原文」一一对应。

### 2.3 `ShortTermMemory(max_turns=8, max_tokens=1500, summarizer=None, fold_batch=2)`（73–308）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `max_turns` | `8` | 窗口内最多保留多少**条消息**（用户与助手各算一条） |
| `max_tokens` | `1500` | 窗口内 token 预算 |
| `summarizer` | `None` | 折叠函数 `(old_summary, evicted_turns) -> str`；`None` 时用抽取式摘要 |
| `fold_batch` | `2` | 攒够多少条被挤出的消息才调一次摘要器（`80–84` 行说明，`107` 行保证 ≥1） |

- `src/finproof/memory/short_term.py:94–97` 两上限 `< 1` 抛 `ValueError`（`max_turns 必须 >= 1` / `max_tokens 必须 >= 1`）；**不校验类型**，传 `"8"` 会在比较时抛 `TypeError`。
- `src/finproof/memory/short_term.py:98–109` 状态：`_turns`（窗口，101）、**`_archive`（全部原文，102）**、`_summary`（103）、**`_pending`（已挤出、未满一批，104）**、**`_covered`（已折叠条数，105）**、`_next_index`（下一个编号，106）、`fold_batch`（107）、`evicted_count`（累计挤出条数，108）、**`last_fold_error`（最近一次折叠失败原因，109）**。
- **为什么有 `fold_batch`**：逐条折叠会让 8 轮对话触发 12 次 LLM 调用（实测），攒批后降到 2–4 次；`_pending` 就是「已挤出但还不想为它单独付一次摘要调用」的缓冲区。

### 2.4 `add(role, text) -> List[Turn]`（112–124）

唯一写入口，一次调用做五件事：

1. `src/finproof/memory/short_term.py:114–115` 空串静默忽略且不淘汰、不折叠、不占编号。
2. `src/finproof/memory/short_term.py:116` 生成编号 `msg-{_next_index:03d}`（三位零填充，`msg-001` 起）；`117` 自增。编号**单调递增不回收**，持久化后继续沿用。
3. `src/finproof/memory/short_term.py:118–119` 同一条 `Turn` 同时进窗口 `_turns` 与全量归档 `_archive`——归档是「回溯原文」的唯一数据源，窗口只是它的尾部切片。
4. `src/finproof/memory/short_term.py:120` `evicted = self._evict()`。
5. `src/finproof/memory/short_term.py:121–123` 有挤出才 `_pending.extend(evicted)` 并 `_flush_pending()`；`124` 返回本次被挤出的轮次（**注意返回的是「已挤出」，不等于「已折叠」**，没攒够一批时摘要还没变）。

**`_flush_pending() -> None`（126–135）**：批量折叠的全部逻辑。

```python
while len(self._pending) >= self.fold_batch:      # 128
    batch = self._pending[: self.fold_batch]      # 129
    del self._pending[: self.fold_batch]          # 130
    self._fold(batch)                             # 131
if self._pending and sum(t.tokens for t in self._pending) > self.max_tokens:  # 132
    batch = list(self._pending)                   # 133
    self._pending.clear()                         # 134
    self._fold(batch)                             # 135
```

- `src/finproof/memory/short_term.py:128–131` 正常路径：每攒够 `fold_batch` 条折叠一次，一次 `_fold` 覆盖多条。
- `src/finproof/memory/short_term.py:132–135` 兜底路径：分批没攒够、但剩余待折叠的 token 已超过 `max_tokens`，立即整批折叠——否则待折叠原文会一直滞留、prompt 反而变长。
- 待折叠的原文不会丢：它们在 `_archive` 里，且 `context_block` 会把 `_pending` 渲染成「【未折叠的早期对话】」（231–236）。

**`_evict() -> List[Turn]`（137–145）**：

```python
while len(self._turns) > 1 and (
    len(self._turns) > self.max_turns or self.used_tokens > self.max_tokens
):
```

- `src/finproof/memory/short_term.py:140–142` 轮次超限**或** token 超预算都触发；`len > 1` 是「至少保留最后一条」的硬保护——超长单条不会清空窗口（代价是单条超预算时预算约束失效）。
- `src/finproof/memory/short_term.py:143` `pop(0)` 严格 FIFO；`144` 每次累加 `evicted_count`，被 `pop` 的不会重复计数。

### 2.5 `_fold(evicted: List[Turn]) -> None`（147–165）

- `src/finproof/memory/short_term.py:148–151` docstring 明确「失败时保留上一版摘要，并记下 `last_fold_error` 供上层提示」。
- `src/finproof/memory/short_term.py:153–159` 先取旧摘要，`summarizer` 非空时 `new = (self.summarizer(old, evicted) or "").strip()`；异常只记 `last_fold_error = f"{type(exc).__name__}: {exc}"`，不抛出。
- `src/finproof/memory/short_term.py:160–163` `new` 为空（无摘要器 / 摘要器返回空 / 抛异常）时退回 `_extractive_summary(old, evicted)`；若此前没有异常记录，补记 `摘要为空，已退回抽取式摘要`。
- `src/finproof/memory/short_term.py:164–165` 写回 `_summary`，并把 `_covered += len(evicted)`——**覆盖度是显式计数**，不再用「归档条数 − 窗口条数」推导；窗口外但仍在 `_pending` 的消息不计入 `covered`。
- 行为差异：旧版 `except Exception: pass` 后可能用空摘要覆盖旧摘要且无任何痕迹；现在最坏情况是「旧摘要 + 抽取式片段」，`last_fold_error` 让上层（如 CLI/日志）能发现摘要降级。

### 2.6 读取面（168–240）

- `src/finproof/memory/short_term.py:168–170` `used_tokens` 每次 `sum(...)` 无缓存，`_evict` 每轮都读 → 最坏 O(n²)，n 被 `max_turns` 卡住故可忽略。
- `src/finproof/memory/short_term.py:176–179` `archive` 返回**列表拷贝**（`list(self._archive)`，按写入顺序），但元素是原 `Turn` 对象，改 `turn.text` 会影响渲染与落盘。
- `src/finproof/memory/short_term.py:181–184` `pending` 同上返回拷贝：已挤出、未攒够一批的消息。
- `src/finproof/memory/short_term.py:186–189` `covered` 返回显式计数 `_covered`；`285–288` 载入时若存档带 `covered` 就恢复并夹到 `[0, len(archive)]`。
- `src/finproof/memory/short_term.py:191–194` `source_ids(limit=0)`：`upto = covered if not limit else min(limit, covered)`，返回归档前缀里非空 `msg_id`。这是摘要「覆盖到哪」与「能回溯哪些编号」的唯一依据。
- `src/finproof/memory/short_term.py:196–201` `get_message(msg_id)`：线性扫描 `_archive`，命中返回 `Turn`，否则 `None`（`MemoryManager.get_message` 在 `manager.py:238–243` 把它转成 dict）。
- `src/finproof/memory/short_term.py:203–204` `last(n)`：`_archive[-n:] if n else []`；`n=0` 返回空列表，与 `recent(0)` 返回全窗口的语义**相反**。
- `src/finproof/memory/short_term.py:206–207` `recent(n)`：`n` 为假值（`None`/`0`）返回窗口拷贝，否则 `[-n:]`。
- `src/finproof/memory/short_term.py:209–219` `render(max_chars=0)`：逐条 `[{msg_id}] 用户/助手：{text}`（`217` 行拼编号）；`213` 非 `user` 角色一律标「助手」；`215–216` `max_chars` 只截显示、不改 `tokens`。
- `src/finproof/memory/short_term.py:221–240` `context_block()` 最多四段，`\n\n` 连接，全空返回 `""`：
  - `【早期会话摘要】{summary}`（224–225）；
  - `【原文编号】` + 前 12 个编号（`、` 连接），超过 12 个追加 ` 等 N 条`，末尾固定 `（可用编号回溯原话）`（226–230）；
  - `【未折叠的早期对话】` + 每条 `[{msg_id}] 用户/助手：{text[:240]}`（231–236）；
  - `【最近对话】` + `render()`（237–239）。

### 2.7 持久化（243–308）

- `src/finproof/memory/short_term.py:243–254` `to_dict` 输出**九个键**：`max_turns`(245)、`max_tokens`(246)、`summary`(247)、**`covered`(248)**、**`pending_ids`(249)**、`evicted_count`(250)、**`next_index`(251)**、**`archive`(252，全量原文)**、**`window_ids`(253，窗口内编号)**。`summarizer` 不序列化（`manager.session` 每次重新绑定）。
- `src/finproof/memory/short_term.py:256–292` `from_dict` 的兼容逻辑：
  - `258–262` 重建实例，`fold_batch` 缺省回落 2；`263–264` 恢复摘要与 `evicted_count`。
  - `265–271` **旧存档兼容**：没有 `archive` 键时退回读 `turns`，并把它的 `msg_id` 当作 `window_ids`；有 `archive` 时读 `window_ids`。
  - `272` 重建归档；`274–276` 给缺编号的旧消息按位置补发 `msg-{index:03d}`。
  - `277–281` 优先按 `window_ids` 从归档里恢复窗口；匹配不到（旧存档无编号/编号缺失）时退化为「归档最后 `max_turns` 条」。
  - `282–284` `_next_index = max(存档值, len(archive)+1)`，防止旧存档编号冲突。
  - `285–288` 有 `covered` 键：恢复覆盖度（夹到归档长度）与 `pending_ids`。
  - `289–291` **旧存档兼容**：没有 `covered` 键时把窗口外全部视为已折叠，`_covered = max(0, len(archive) - len(window))`；这样旧存档不会把已折叠内容重复显示成「未折叠」。
- `src/finproof/memory/short_term.py:294–299` `save` 自建父目录、`ensure_ascii=False, indent=2`；**非原子写**，中断留半截 JSON。`301–308` `load` 文件不存在返回 `cls()`，**JSON 损坏直接抛异常**。

### 2.8 `_extractive_summary(old_summary, evicted) -> str`（311–325）

- `src/finproof/memory/short_term.py:314–315` 旧摘要原样作为第一段，保证滚动性与「失败不丢旧摘要」。
- `src/finproof/memory/short_term.py:318–319` 用户消息 → `问{text[:60]}`（换行先替换成空格）。
- `src/finproof/memory/short_term.py:321–323` 助手消息 → 正则 `[^。；\n]{0,20}\d[^。；\n]{0,20}` 抓含数字片段取前 2 条（`答` 前缀），无数字则 `text[:80]`——这是摘要能留下「577.96 亿」这类数字的原因。
- `src/finproof/memory/short_term.py:324–325` `；` 连接，超 800 字符时 `merged[-800:]` **只保留尾部**，最早的历史先被切掉。

## 3. 数据流

一轮问答会连续调两次 `add`（`src/finproof/memory/manager.py:187–188`），是否触发 LLM 摘要取决于 `_pending` 是否攒够一批：

```
record_turn(session, q, a)                        (src/finproof/memory/manager.py:178)
  ├─ add("user", q)      → Turn(msg-0NN) → _evict → _pending；够 fold_batch 条才 _fold
  └─ add("assistant", a) → 同上（第二次淘汰/折叠）
        ▼
   _turns ≤ max_turns 条、总 tokens ≤ max_tokens（至少留 1 条）；_archive 保留全量原文
        ▼
   session.save(sessions/<id>.json)               (src/finproof/memory/manager.py:216)
        ▼
   下一轮 build_context → session.context_block()  (src/finproof/memory/manager.py:133)
```

`max_turns=8` 是消息条数，一轮占 2 条 → 窗口内实际约 4 轮。折叠是「按批」而不是「按轮」：`fold_batch=2` 时通常每挤出 2 条才付一次摘要调用；示例中的 8 轮对话实测从逐条折叠的 12 次降到 2–4 次。

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库 | 无（刻意不引入 tiktoken，注释见 `src/finproof/memory/short_term.py:26–27`） |
| 标准库 | `json`(17)、`re`(18)、`time`(19)、`dataclasses`(20)、`typing`(21)；`from __future__ import annotations`(15)；`pathlib.Path` 在 `save`/`load` 内延迟导入（295、303） |
| 项目内模块 | 无（叶子模块，不 import `*`） |
| 环境变量 | 无 |
| 文件路径 | 不硬编码，由调用方传 `path`；当前唯一调用方传 `data/stock_data/memory/sessions/<id>.json` |
| 常量/阈值 | `_CJK`(23)；默认 8 / 1500（89–90，259–260 同值兜底）；`fold_batch=2`（92，261 同值兜底）；用户文本截 60 字(319)、助手无数字截 80 字(322)、数字片段前后各 20 字(321)、摘要上限 800(325)、未折叠原文渲染截 240 字(233) |

## 5. 调用关系

- `src/finproof/memory/__init__.py:21` 重新导出 `ShortTermMemory, Turn, estimate_tokens`（`__all__` 37–39）。
- `src/finproof/memory/manager.py:20` import；`80` `ShortTermMemory.load`；`82–84` 覆写 `max_turns`/`max_tokens`/**`fold_batch = summary_batch`**；`85` 绑定摘要器；`133` `context_block()`；`156` `recent()`；`165–168` `evicted_count`/`summary`；`187–188` `add`；`216` `save`；`277` `close()` 内再 `save`。
- `src/finproof/memory/manager.py:238–243` 的 `get_message` 只是本类 `get_message` 的薄封装（转 dict）。
- `src/finproof/qa/processor.py:590` 起的多轮链路只与 `MemoryManager` 交互，**不直接 import 本模块**。
- `src/finproof/cli.py:383–399` 的 `memory show` 读取 `archive`/`recent()`/`covered`/`summary`/`source_ids()`；`src/finproof/cli.py:413` 的 `memory msg` 经 `MemoryManager.get_message` 回溯单条原文。
- 它调用谁：仅标准库与注入的 `summarizer` 回调（实际为 `src/finproof/memory/manager.py:97` `MemoryManager._summarize`）。

## 6. 注意事项 / 坑

1. **`max_turns` 数消息不数轮**：一轮问答 = 2 条，`max_turns=8` 只覆盖约 4 轮。
2. **预算不是硬上限**：`len > 1` 保护让单条超长可突破 `max_tokens`。
3. **折叠是同步的，但不是每轮都发生**：`add` 内只把消息塞进 `_pending`，攒够 `fold_batch` 或待折叠超预算才在 `_flush_pending`（126–135）里同步调 `summarizer`。
4. **逐条折叠会让 8 轮对话触发 12 次 LLM 调用**（实测）：每挤出一条就调一次摘要器，延迟与成本随轮数线性上涨；攒批（`fold_batch=2`）后同样的 8 轮降到 2–4 次，这是新增 `_pending`/`_flush_pending` 的直接原因。
5. **`_fold` 不再静默换空摘要**：摘要器抛异常或返回空时退回抽取式（旧摘要作为第一段保留），并写 `last_fold_error`（`158–163`）；但记忆层仍不阻断问答，调用方要主动读该字段才能发现降级。
6. **摘要只保留尾部 800 字**：长会话里最早的公司/期间先被砍掉，`evicted_count` 仍增长，看起来「都记住了」其实没有。
7. **`add` 的返回值是「已挤出」不是「已折叠」**：没攒够一批时摘要没变，只会在 `context_block` 的【未折叠的早期对话】里出现；不要用返回值判断摘要是否更新。
8. **`render` 把非 user 一律标「助手」**，`system`/`tool` 消息会误标。
9. **FTS5 虚拟表不能 `ALTER`，所以长期层用旁表存 `msg_id`**：本模块负责发号与归档，`src/finproof/memory/long_term.py` 的 SQLite 后端用 `memory_ids(rowid, msg_id)` 旁表按 rowid 记录编号，检索时 JOIN 回填；ES 侧则直接在 mapping 里加 `msg_id: keyword`。改编号格式（如 `msg-1` 改 `msg-0001`）会同时影响归档回溯与长期检索。
10. **旧存档兼容逻辑**：`from_dict`（265–291）在没有 `archive` 时退回 `turns`，在没有 `covered` 时把窗口外全部当已折叠、并按位置补发编号——升级后旧会话不会报错，但旧存档里「窗口外但未折叠」的信息无法恢复（升级前就没有这个概念）。
11. **`from_dict` 不恢复 `summarizer`**；`load` 遇损坏 JSON 抛异常，`manager.session` 未捕获，会让整轮问答失败。另：`save` 非原子（294–299），进程被杀可能留半截 JSON。
12. **无锁**：实例可变，多线程共享同一 session 会串写。

## 7. 最小使用示例

```python
from finproof.memory.short_term import ShortTermMemory, estimate_tokens

assert estimate_tokens("") == 0
assert estimate_tokens("中芯国际") == 2          # int(4 / 1.5) = 2

mem = ShortTermMemory(max_turns=4, max_tokens=200, fold_batch=2)
print(mem.add("user", "中芯国际2024年营业收入是多少？"))   # [] 未溢出
mem.add("assistant", "2024年营业收入为 577.96 亿元，同比增长 27.7%。")
mem.add("user", "那毛利率呢？")
mem.add("assistant", "毛利率为 18.6%。")
mem.add("user", "同比变化多少？")

print(mem.evicted_count, mem.used_tokens, len(mem.recent()))
print(mem.pending)                     # 已挤出、还没攒够一批的消息
print(mem.covered, mem.source_ids())   # 已折叠条数 / 摘要覆盖的编号

# 自定义摘要器（生产环境由 MemoryManager._summarize 注入 LLM 增量版）
mem.summarizer = lambda old, evicted: (old + "；" + "；".join(t.text[:20] for t in evicted)).strip("；")
mem.add("assistant", "同比提升 2.3 个百分点。")

print(mem.context_block())        # 摘要 + 原文编号 + 未折叠原文 + 【最近对话】
hit = mem.get_message("msg-001")
assert hit is not None and hit.text.startswith("中芯国际")

mem.save("/tmp/demo_session.json")
same = ShortTermMemory.load("/tmp/demo_session.json")
assert same.used_tokens == mem.used_tokens
assert same.source_ids() == mem.source_ids()
```
