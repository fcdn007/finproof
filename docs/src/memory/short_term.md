# short_term.py 分析报告

> 面向：需要理解「多轮对话为什么没有把历史全塞进 prompt」「窗口怎么挤出旧轮次、挤出后摘要从哪来」「token 预算怎么估」的开发者，以及要排查「追问丢上下文」「摘要越写越短」的人。
> 覆盖：`src/ragcy/memory/short_term.py`（203 行），即分级记忆的短期窗口层：估算、写入、双约束淘汰、折叠、渲染、落盘。
> 最后更新：2026-11-30

## 0. 一句话定位

单会话的「滑动窗口 + 溢出折叠」：最近 N 条消息保留原文，被挤出的消息压进一段滚动摘要，使拼进 prompt 的对话长度与轮数脱钩。

```
add(role, text)                                            estimate_tokens(23)
   │ 空串直接返回 []                                           │ cjk/1.5 + other/4
   ▼                                                          ▼
 _turns.append(Turn)  ── tokens 为 0 时由 __post_init__(45-47) 估算
   │
   ▼
 _evict()  双约束 while (102-104)：len(_turns) > max_turns  或  used_tokens > max_tokens
   │        且 len(_turns) > 1（至少留最后一条）
   ├── evicted: List[Turn] ──► _fold(109)
   │                              ├─ summarizer 非空 ──► summarizer(old_summary, evicted)
   │                              └─ None / 抛异常 ────► _extractive_summary(189)
   ▼                                                          │
 _summary = 折叠结果（赋值而非追加；旧摘要由 _fold 自己并入）  │ 截尾 800 字
   ▼
 context_block(141) = 「【历史对话摘要】…」 + 「【最近对话】\n用户：…\n助手：…」
```

## 1. 模块职责

- **是什么**：短期记忆容器。按「条数上限 + token 预算」维护 FIFO 窗口，把挤出的轮次折叠成滚动摘要，并把「摘要 + 窗口原文」渲染成可拼进 prompt 的文本；同时负责该容器的 JSON 往返。
- **不是什么**：不做长期存储与检索（`src/ragcy/memory/long_term.py`）；不决定摘要用哪个模型、也不写摘要 prompt（LLM 摘要器由 `src/ragcy/memory/manager.py:88` `_summarize` 注入）；不拼最终 prompt（外层「【对话记忆】」与长期记忆由 `MemoryManager.build_context` 加）；不做精确 token 计数。本模块**不 import 任何 `ragcy.*` 模块**，可脱离项目单独测试。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `_CJK` | 20 | 模块常量 | 汉字正则 `[\u3400-\u4dbf\u4e00-\u9fff]`，估算用 |
| `estimate_tokens` | 23–33 | 模块级函数 | 粗估 token：中文 1.5 字/token，其余 4 字符/token，非空至少 1 |
| `Turn` | 36–59 | dataclass | 一条消息 `{role, text, ts, tokens}`，构造时自动补 token |
| `Turn.to_dict` / `from_dict` | 49–50 / 52–59 | 方法 | 单条消息 JSON 往返；`from_dict` 全字段带默认值 |
| `ShortTermMemory` | 62–186 | 类 | 单会话窗口 + 滚动摘要 |
| `__init__` | 71–86 | 方法 | 参数校验与状态初始化（`_turns` / `_summary` / `evicted_count`） |
| `add` | 89–97 | 方法 | 追加消息 → 淘汰 → 折叠，返回本次被挤出的轮次 |
| `_evict` | 99–107 | 方法 | 双约束 FIFO 淘汰，至少留最后一条，累加 `evicted_count` |
| `_fold` | 109–116 | 方法 | 调注入摘要器；无摘要器或抛异常时退回抽取式 |
| `used_tokens` / `summary` | 119–121 / 123–125 | property | 窗口 token 求和（每次重算）/ 滚动摘要只读 |
| `recent` / `render` | 127–128 / 130–139 | 方法 | 取最近 n 条 / 渲染成 `用户：…/助手：…`，支持单条截断 |
| `context_block` | 141–149 | 方法 | 摘要 + 最近对话，带两个中文小标题；空会话返回 `""` |
| `to_dict` / `from_dict` | 152–159 / 161–170 | 方法 | 整体 JSON 往返（不含 `summarizer`） |
| `save` / `load` | 172–177 / 179–186 | 方法 | 落盘/读取；文件不存在时返回默认参数实例 |
| `_extractive_summary` | 189–203 | 模块级函数 | 无 LLM 兜底：保留提问 + 含数字片段，截尾 800 字 |

## 2. 关键类与函数详解

### 2.1 `estimate_tokens(text: str) -> int`（23–33）

- **作用**：为预算控制提供廉价估算，误差容忍度高（文档字符串明确 10% 误差无影响，精确计数由模型服务端做）。
- `src/ragcy/memory/short_term.py:29–30` 空串返回 `0`（唯一 0 出口）。
- `src/ragcy/memory/short_term.py:31–32` `cjk = len(_CJK.findall(text))`、`other = len(text) - cjk`：只有汉字算高密度部分，标点/空格/英文/数字全归 `other` 按 4 字符/token 计。
- `src/ragcy/memory/short_term.py:33` `return max(1, int(cjk / 1.5 + other / 4))`：`1.5` = 一 token 约 1.5 汉字，`int()` 向下取整，`max(1, …)` 保证非空文本至少 1 token。

### 2.2 `Turn`（36–59）

- 字段：`role: str`、`text: str`、`ts: float = time.time()`（42）、`tokens: int = 0`（43）。
- `src/ragcy/memory/short_term.py:45–47` `__post_init__` 只在 `tokens` 为假值时估算，**显式传入 tokens 会保留**（反序列化靠它恢复旧计数）。
- `src/ragcy/memory/short_term.py:53–59` `from_dict` 全字段 `.get` 带默认：`role` 缺省 `"user"`、`ts` 缺省当前时间、`tokens` 缺省 0；`ts=0` 会被当假值替换成当前时间。

### 2.3 `ShortTermMemory(max_turns=8, max_tokens=1500, summarizer=None)`（62–186）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `max_turns` | `8` | 窗口内最多保留多少**条消息**（用户与助手各算一条） |
| `max_tokens` | `1500` | 窗口内 token 预算 |
| `summarizer` | `None` | 折叠函数 `(old_summary, evicted_turns) -> str`；`None` 时用抽取式摘要 |

- `src/ragcy/memory/short_term.py:77–80` 两上限 `< 1` 抛 `ValueError`（`max_turns 必须 >= 1` / `max_tokens 必须 >= 1`）；**不校验类型**，传 `"8"` 会在比较时抛 `TypeError`。
- `src/ragcy/memory/short_term.py:84–86` 状态：`_turns`、`_summary`、`evicted_count`（累计被挤出条数，供统计）。

**`add(role, text) -> List[Turn]`（89–97）**：唯一写入口。`91–92` 空串静默忽略且不淘汰、不折叠；`93` 追加 `Turn`；`94` `evicted = self._evict()`；`95–96` **只在有挤出时** `self._summary = self._fold(evicted)`——赋值而非追加，旧摘要的合并在 `_fold` 内部完成（`_extractive_summary` 192–193 与 `manager._summarize` 的 prompt 都显式带 `old_summary`）。返回本次被挤出并已折叠的轮次，调用方通常忽略。

**`_evict() -> List[Turn]`（99–107）**：

```python
while len(self._turns) > 1 and (
    len(self._turns) > self.max_turns or self.used_tokens > self.max_tokens
):
```

- `src/ragcy/memory/short_term.py:102–104` 轮次超限**或** token 超预算都触发；`len > 1` 是「至少保留最后一条」的硬保护——超长单条不会清空窗口（代价是单条超预算时预算约束失效）。
- `src/ragcy/memory/short_term.py:105` `pop(0)` 严格 FIFO；`106` 每次累加 `evicted_count`，被 `pop` 的不会重复计数。

**`_fold(evicted) -> str`（109–116）**：`111–113` 先试 `self.summarizer(self._summary, evicted)`；`114–115` `except Exception: pass` **吞掉一切异常**（含 LLM 未配 key、超时、返回非 str 后的 `.strip()` 报错），随后落 `116` 行 `_extractive_summary`。记忆层永不阻断问答，代价是 LLM 摘要坏掉时静默降级、无任何日志。

**读取面（119–149）**：
- `src/ragcy/memory/short_term.py:120–121` `used_tokens` 每次 `sum(...)` 无缓存，`_evict` 每轮都读 → 最坏 O(n²)，n 被 `max_turns` 卡住故可忽略。
- `src/ragcy/memory/short_term.py:127–128` `recent(n)`：`n` 为假值（`None`/`0`）返回 `list(self._turns)` 浅拷贝，否则 `[-n:]`。
- `src/ragcy/memory/short_term.py:134` `label = "用户" if turn.role == "user" else "助手"`——**非 `user` 角色全渲染成「助手」**，`system` 会被误标；`136–137` `max_chars=0`（默认）不截断，截断只影响渲染、不降低 `used_tokens`。
- `src/ragcy/memory/short_term.py:143–149` `context_block` 拼 `【历史对话摘要】{_summary}` 与 `【最近对话】\n{render()}`（`\n\n` 连接）；两者皆空返回 `""`，摘要为空时没有占位标题。

**持久化（152–186）**：
- `src/ragcy/memory/short_term.py:153–159` 五个键：`max_turns`、`max_tokens`、`summary`、`evicted_count`、`turns`；**`summarizer` 不序列化**（`manager.session` 72–76 行重新绑定）。
- `src/ragcy/memory/short_term.py:163–169` `from_dict` 用 `int(data.get(...) or 默认)`，`0`/`None` 都回落 8 / 1500。
- `src/ragcy/memory/short_term.py:175–177` `save` 自建父目录、`ensure_ascii=False, indent=2`；**非原子写**，中断留半截 JSON。`184–185` `load` 文件不存在返回 `cls()`，**JSON 损坏直接抛异常**。

### 2.4 `_extractive_summary(old_summary, evicted) -> str`（189–203）

- `src/ragcy/memory/short_term.py:192–193` 旧摘要原样作为第一段，保证滚动性。
- `src/ragcy/memory/short_term.py:196–197` 用户消息 → `问{text[:60]}`（换行先替换成空格）。
- `src/ragcy/memory/short_term.py:199–201` 助手消息 → 正则 `[^。；\n]{0,20}\d[^。；\n]{0,20}` 抓含数字片段取前 2 条，无数字则 `text[:80]`——这是摘要能留下「577.96 亿」这类数字的原因。
- `src/ragcy/memory/short_term.py:202–203` `；` 连接，超 800 字符时 `merged[-800:]` **只保留尾部**，最早的历史先被切掉。

## 3. 数据流

一轮问答会连续调两次 `add`（`src/ragcy/memory/manager.py:170–171`）：

```
record_turn(session, q, a)                        (src/ragcy/memory/manager.py:161)
  ├─ add("user", q)      → Turn(tokens≈汉字数/1.5) → _evict → 可能 _fold
  └─ add("assistant", a) → 同上（第二次淘汰/折叠）
        ▼
   _turns ≤ max_turns 条、总 tokens ≤ max_tokens（只剩 1 条可超）
        ▼
   session.save(sessions/<id>.json)               (src/ragcy/memory/manager.py:190)
        ▼
   下一轮 build_context → session.context_block()  (src/ragcy/memory/manager.py:118)
```

`max_turns=8` 是消息条数，一轮占 2 条 → 窗口内实际约 4 轮。

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库 | 无（刻意不引入 tiktoken，注释见 `src/ragcy/memory/short_term.py:26–27`） |
| 标准库 | `json`(14)、`re`(15)、`time`(16)、`dataclasses`(17)、`typing`(18)；`pathlib.Path` 在 `save`/`load` 内延迟导入（173、181） |
| 项目内模块 | 无（叶子模块，不 import `ragcy.*`） |
| 环境变量 | 无 |
| 文件路径 | 不硬编码，由调用方传 `path`；当前唯一调用方传 `data/stock_data/memory/sessions/<id>.json` |
| 常量/阈值 | `_CJK`(20)；默认 8 / 1500（73–74，164–165 同值兜底）；用户文本截 60 字(197)、助手无数字截 80 字(200)、数字片段前后各 20 字(199)、摘要上限 800(203) |

## 5. 调用关系

- `src/ragcy/memory/__init__.py:21` 重新导出 `ShortTermMemory, Turn, estimate_tokens`（`__all__` 30–32）。
- `src/ragcy/memory/manager.py:20` import；`72` `ShortTermMemory.load`；`74–76` 覆写 `max_turns`/`max_tokens`/`summarizer`；`118` `context_block()`；`150–151` `recent()`/`evicted_count`/`summary`；`170–171` `add`；`190`、`238` `save`。
- `src/ragcy/qa/processor.py:590` 起的多轮链路只与 `MemoryManager` 交互，**不直接 import 本模块**。
- 它调用谁：仅标准库与注入的 `summarizer` 回调（实际为 `src/ragcy/memory/manager.py:88` `MemoryManager._summarize`）。

## 6. 注意事项 / 坑

1. **`max_turns` 数消息不数轮**：一轮问答 = 2 条，`max_turns=8` 只覆盖约 4 轮。
2. **预算不是硬上限**：`len > 1` 保护让单条超长可突破 `max_tokens`。
3. **折叠是同步的**：`add` 内直接调 `summarizer`，经 `MemoryManager` 时即一次 LLM 请求；一轮两条消息都可能触发，最坏一轮 2 次额外 LLM 调用并阻塞 `record_turn`。
4. **`_fold` 吞异常**：无 `DASHSCOPE_API_KEY`、超时、返回 `None` 都静默退化成抽取式，调用方无法感知。
5. **摘要只保留尾部 800 字**：长会话里最早的公司/期间先被砍掉，`evicted_count` 仍增长，看起来「都记住了」其实没有。
6. **`render` 把非 user 一律标「助手」**，`system`/`tool` 消息会误标。
7. **`from_dict` 不恢复 `summarizer`**；`load` 遇损坏 JSON 抛异常，`manager.session` 未捕获，会让整轮问答失败。
8. **无锁**：实例可变，多线程共享同一 session 会串写。

## 7. 最小使用示例

```python
from ragcy.memory.short_term import ShortTermMemory, estimate_tokens

assert estimate_tokens("") == 0
assert estimate_tokens("中芯国际") == 2          # int(4 / 1.5) = 2

mem = ShortTermMemory(max_turns=4, max_tokens=200)
print(mem.add("user", "中芯国际2024年营业收入是多少？"))   # [] 未溢出
mem.add("assistant", "2024年营业收入为 577.96 亿元，同比增长 27.7%。")
mem.add("user", "那毛利率呢？")
mem.add("assistant", "毛利率为 18.6%。")
mem.add("user", "同比变化多少？")
print(mem.evicted_count, mem.used_tokens, len(mem.recent()))

# 自定义摘要器（生产环境由 MemoryManager._summarize 注入 LLM 版本）
mem.summarizer = lambda old, evicted: (old + "；" + "；".join(t.text[:20] for t in evicted)).strip("；")
mem.add("assistant", "同比提升 2.3 个百分点。")

print(mem.context_block())        # 【历史对话摘要】… + 【最近对话】…
mem.save("/tmp/demo_session.json")
same = ShortTermMemory.load("/tmp/demo_session.json")
assert same.used_tokens == mem.used_tokens
```
