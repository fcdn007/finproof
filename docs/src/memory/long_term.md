# long_term.py 分析报告

> 面向：需要理解「跨会话的事实记忆存在哪、怎么召回」「ES 不可用时为什么还能跑」「中文为什么能命中、FTS5 的 token 怎么切」「召回结果怎么带着 `msg-NNN` 编号回到原话」的开发者，以及要排查「ES 建索引失败」「长期记忆搜不到/重复」的人。
> 覆盖：`src/finproof/memory/long_term.py`（483 行），即长期记忆层：`MemoryHit`、`MemoryStore` 抽象、ES 与 SQLite+FTS5 两种后端、编号回填、后端选择与降级。
> 最后更新：2026-11-30

## 0. 一句话定位

把每轮问答原文写进可按关键词召回的外部存储，下一轮按问题取回 top_k 条历史事实；同一接口下两个实现：
ES（生产，IK 分词）与 SQLite+FTS5（零依赖兜底），由 `build_memory_store` 按可用性选一个。两条后端都存 `msg-NNN` 编号，召回结果可回到短期归档。

```
build_memory_store(prefer)  (460)
   "es"/"elasticsearch" ──► ElasticsearchMemoryStore ── available()=False ──► RuntimeError
   "auto" ──► ES.available()? ── yes ──► ES
                     └─ no ── print 降级提示 ──► SQLiteMemoryStore(**kwargs)
   "sqlite" / 其它任意值 ──► SQLiteMemoryStore(**kwargs)

MemoryStore(106)  index_turns(session_id, turns)            search(query, session_id, top_k)
 ├ ElasticsearchMemoryStore(133)  _bulk + _refresh(215/224)  multi_match best_fields(250)
 └ SQLiteMemoryStore(305)         tokenize_for_bm25→INSERT   MATCH "t1 OR t2" ORDER BY bm25(382)
                                   + memory_ids 旁表(333)      └ 无 FTS5 ──► LIKE(395)
                        ▼
             List[MemoryHit] {text, score, session_id, role, ts, msg_id, meta}
```

## 1. 模块职责

- **是什么**：长期记忆的**存储与检索层**。定义统一接口（写一批 turn、按 query 召回、计数、按会话删除、关闭），
  提供 ES 与 SQLite/FTS5 两个实现，并负责「探活 → 建索引/选分词器 → 不可用时降级」；两种实现都把
  `msg_id`（短期归档编号）随原文落库，检索时回填到 `MemoryHit`。
- **不是什么**：不决定何时写、写什么（`MemoryManager.record_turn` 组装 turn dict 并给编号，`src/finproof/memory/manager.py:194`）；
  不拼 prompt、不做摘要（`src/finproof/memory/short_term.py`、`manager.py:97`）；不做 embedding 语义召回（纯词法 `multi_match` / `MATCH`）；
  不管理会话文件；不做 rerank。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_ES_URL` | 29 | 常量 | `os.getenv("ES_URL", "http://localhost:9200")` |
| `DEFAULT_INDEX` | 30 | 常量 | `os.getenv("FINPROOF_MEMORY_INDEX", "finproof_memory")` |
| `DEFAULT_SQLITE_PATH` | 31–33 | 常量 | 仓库根 `data/stock_data/memory/long_term.db`（`parents[2]`） |
| `_epoch_millis` | 35–51 | 模块级函数 | 把秒/毫秒/`datetime`/ISO 字符串统一成 ES `date` 可吃的 epoch 毫秒 |
| `_IK_MAPPING` | 54–72 | 常量 | ES mapping：`text` 用 `ik_max_word` 建、`ik_smart` 查，带 `raw` keyword；**含 `msg_id: keyword`（59）** |
| `_STANDARD_MAPPING` | 74–79 | 常量 | 深拷贝 IK 版后把 `text` 换成 `standard` |
| `MemoryHit` | 82–103 | dataclass | 召回结果 `{text, score, session_id, role, ts, msg_id, meta}`；`to_dict`(94–103) 输出七个键 |
| `MemoryStore` | 106–127 | 抽象基类 | `available/index_turns/search/count/delete_session/close` 六个契约，后四个 `NotImplementedError` |
| `ElasticsearchMemoryStore` | 133–299 | 类 | requests 直连 ES，不依赖官方客户端 |
| `available` / `_ensure_index` | 156–165 / 167–180 | 方法 | 探活 + 建索引；HEAD 存在性检查，IK→standard 顺序 PUT |
| `index_turns` | 191–225 | 方法 | 拼 NDJSON（含 `msg_id`）打 `_bulk` 再 `_refresh`，返回真实写入条数 |
| `search` | 243–275 | 方法 | `multi_match` 查 `text`，可选 `session_id` term 过滤，回填 `msg_id` |
| `count` / `delete_session` | 277–283 / 285–296 | 方法 | `_count` / `_delete_by_query?refresh=true` |
| `SQLiteMemoryStore` | 305–457 | 类 | FTS5 表 + `memory_ids` 编号旁表，建表失败退化为普通表 + LIKE |
| `__init__` / `index_turns` / `search` | 314–336 / 341–374 / 376–415 | 方法 | 建表+旁表；原文切 token 入库并按 rowid 记编号；`MATCH`+`bm25()`，回填编号 |
| `_msg_ids` | 417–428 | 方法 | 批量取 `rowid → msg_id`（编号旁表） |
| `build_memory_store` | 460–483 | 模块级函数 | 按 `prefer` 选后端；`es` 不可用抛错，`auto` 打印降级 |

## 2. 关键类与函数详解

### 2.1 `MemoryHit`（82–103）

`text` 必填；`score=0.0`（87）、`session_id=""`（88）、`role=""`（89）、`ts=0.0`（90）、**`msg_id=""`（91）**、`meta={}`（92，`field(default_factory=dict)`）全有默认值。
`to_dict`（94–103）原样输出七个键，**`msg_id` 在 101 行**；`meta` 与 `msg_id` 一起进 `build_context` 的 `recalled`，上层据此知道「这条事实来自哪条原文」。

### 2.2 `MemoryStore`（106–127）

`name = "base"`（109）；`available()` 默认 `True`（111–112）；`index_turns` / `search` / `count` / `delete_session` 全为 `NotImplementedError`（114–124）；
`close()` 空实现（126–127）。**没有** `update`、按 id 删除、分页、批量召回——接口刻意最小。

### 2.3 `ElasticsearchMemoryStore(url=DEFAULT_ES_URL, index=DEFAULT_INDEX, timeout=5.0)`（133–299）

`__init__`（142–153）：`self.url = url.rstrip("/")`（148）、`index`（149）、`timeout=5.0`（150）、`_ready=False`（151）、`_analyzer="ik_max_word"`（152，默认乐观值）、`_probe_error=""`（153）；**构造不发请求**。

**`available()`（156–165）**
- `src/finproof/memory/long_term.py:158` `requests.get(self.url, timeout=2.0)` 探的是**集群根路径**，不是索引。
- `src/finproof/memory/long_term.py:159–161` `status_code < 500` 就认为「ES 在」，继续 `_ensure_index()` 并返回 `_ready`；**401/403 也会进入建索引流程**，真实原因被覆盖。
- `src/finproof/memory/long_term.py:162–164` `>=500` 记 `HTTP {code}`，异常记 `"{类型名}: {消息}"`，均返回 `False`。

**`_ensure_index()`（167–180）**
- `src/finproof/memory/long_term.py:168–172` `HEAD {url}/{index}`，`200` 直接 `_ready=True` 返回；**不校验索引实际 mapping**，`_analyzer` 仍是 `ik_max_word`，即使索引当初用 standard 建。
- `src/finproof/memory/long_term.py:174–179` 依次 PUT `_IK_MAPPING`、`_STANDARD_MAPPING`（没装 IK 插件时 ES 报 `mapper_parsing_exception`）；`200/201` 视为成功；
  `177` 用 `mapping is _IK_MAPPING` 的对象身份选分词器，`_STANDARD_MAPPING` 是 74 行深拷贝出的独立对象，判断成立。
- `src/finproof/memory/long_term.py:180` 两次都失败时 `_probe_error = f"建索引失败: HTTP {code} {text[:200]}"`。

**`index_turns(session_id, turns) -> int`（191–225）**
- `src/finproof/memory/long_term.py:192–193` `_ready` 为假直接返回 `0`（静默丢弃，不报错）。
- `src/finproof/memory/long_term.py:197–206` 每条组装 `session_id`/`turn_id`/`msg_id`/`ts`/`role`/`kind`/`company`/`text`；`199` `turn_id` 缺省 `f"{session_id}-{int(time.time() * 1000)}-{count}"`；**`200` `msg_id` 直接取 `turn.get("msg_id", "")`**；`201` `ts` 经 `_epoch_millis`。
- `src/finproof/memory/long_term.py:207–208` 空 `text` 跳过；`209–210` 每条塞两行 NDJSON：`{"index": {"_index": ...}}` + 文档。
- `src/finproof/memory/long_term.py:214–220` body 末尾补 `\n`（bulk 协议要求），POST `_bulk`，`timeout * 2`，`Content-Type: application/x-ndjson`。
- `src/finproof/memory/long_term.py:221–222` `>=300` 抛 `RuntimeError("ES 写入失败: HTTP ...")`——**本模块唯一向上抛的写路径**（由 `manager.record_turn` 捕获）。
- `src/finproof/memory/long_term.py:223` `written = self._bulk_ok(res, count)`（见 227–240）；`224` 每批写完立刻 POST `_refresh`（同步刷新），失败不影响返回值；`225` 返回**真实成功条数**。action 为 `"index"` 且**不给 `_id`**，重复提交会累积重复文档。

**`_bulk_ok`（227–240）**：ES 的 `_bulk` 即使全部条目失败也回 200，这里统计 `items[*].index.status`；
`236–239` 成功数不足时打印 `[记忆] ES 写入部分失败：成功 N/M 条；示例原因：…` 并返回真实成功数。

**`search(query, session_id=None, top_k=5)`（243–275）**
- `src/finproof/memory/long_term.py:244–245` `_ready` 为假或 query 去空白为空 → `[]`。
- `src/finproof/memory/long_term.py:246–257` body：`size=top_k` + `bool.must` 的 `multi_match`（`fields=["text"]`、`type="best_fields"`）；传了 `session_id` 才加 `term` filter（`manager.build_context` 不传，故默认跨会话召回）。
- `src/finproof/memory/long_term.py:258–260` `>=300` 返回 `[]`（静默失败，与写入不对称）。
- `src/finproof/memory/long_term.py:262–274` 逐条构造 `MemoryHit`：`score=float(_score or 0.0)`（267）、`ts` 从毫秒 ÷1000 还原成秒（270）、**`msg_id=src.get("msg_id", "")`（271）**、`meta` **只装 `kind`**（272），`company` 丢失。

**`count` / `delete_session` / `close`（277–299）**：`count` 打 `_count`（280），非 200 返回 0；`delete_session` body 为 `{"query": {"term": {"session_id": ...}}}`（288），返回 `deleted`（296）；`close` 空实现。

### 2.4 `SQLiteMemoryStore(path=DEFAULT_SQLITE_PATH)`（305–457）

**`__init__`（314–336）**
- `src/finproof/memory/long_term.py:315–317` `Path(path)`、建父目录、`sqlite3.connect`（默认 `check_same_thread=True`）。
- `src/finproof/memory/long_term.py:320–324` 建 `fts5(tokens, text, session_id UNINDEXED, role UNINDEXED, ts UNINDEXED, kind UNINDEXED, tokenize='unicode61')`：只有 `tokens`、`text` 参与全文索引。
- `src/finproof/memory/long_term.py:325–331` `except sqlite3.OperationalError` → `_fts=False`，改建普通表 `memory(tokens TEXT, text TEXT, session_id TEXT, role TEXT, ts REAL, kind TEXT)`；**任何** OperationalError（含磁盘满、库被锁）都被误判成「没带 FTS5」。
- `src/finproof/memory/long_term.py:332–335` **编号旁表**：`CREATE TABLE IF NOT EXISTS memory_ids (rowid INTEGER PRIMARY KEY, msg_id TEXT)`。
  注释（332）写明原因：**FTS5 虚拟表不支持 `ALTER TABLE ADD COLUMN`**，所以编号不能加进 `memory`，只能按 rowid 挂在旁表。
- `src/finproof/memory/long_term.py:336` 两条 DDL 一起 `commit`。

**`index_turns`（341–374）**
- `src/finproof/memory/long_term.py:347–357` 组装七元组：`tokens`、`text`、`session_id`、`role`、`ts`、`kind`、**`msg_id`**（355）；`344–346` 空文本跳过。
- `src/finproof/memory/long_term.py:362–365` 逐条 `INSERT INTO memory (tokens, text, session_id, role, ts, kind) VALUES (?,?,?,?,?,?)`，只写前六列。
- `src/finproof/memory/long_term.py:366–372` `msg_id = row[6]`；非空时 `INSERT OR REPLACE INTO memory_ids (rowid, msg_id)`，**rowid 取 `cursor.lastrowid`**——编号与原文靠这个 rowid 对齐。
- `src/finproof/memory/long_term.py:373–374` 一次 `commit`，返回写入行数。**不去重、不按 session 覆盖**。

**`search`（376–415）**
- `src/finproof/memory/long_term.py:377–379` 查询同样走 `tokenize_for_bm25`，切不出 token 直接 `[]`。
- FTS 分支 `380–392`：`match = " OR ".join(f'"{t}"' for t in tokens)`——每 token 加引号，避免 `AND/OR/NEAR/*` 被当语法；
  SQL 为 `SELECT rowid, text, session_id, role, ts, kind, bm25(memory) AS s FROM memory WHERE memory MATCH ?`（382），可选 `AND session_id = ?`，末尾 `ORDER BY s LIMIT ?`；
  `389–392` 执行报 `OperationalError` 时 `rows=[]`。
- LIKE 分支 `393–402`：`like = f"%{query[:40]}%"`，只对 `text` 做子串匹配，**不转义 `%`/`_`、不分词**，`score` 恒 0。
- `src/finproof/memory/long_term.py:403` `msg_ids = self._msg_ids([r[0] for r in rows])`——**检索后批量 JOIN 回填编号**。
- `src/finproof/memory/long_term.py:404–415` 统一成 `MemoryHit`，`score=float(-(r[6] or 0.0))`（407）：`bm25()` 返回「越小越相关」的负值，取负变正分；LIKE 分支 `r[6]=0` 故全为 `0.0`；**`msg_id=msg_ids.get(r[0], "")`（411）**，`meta={"kind": r[5]}`（412）。

**`_msg_ids(rowids)`（417–428）**：空列表直接 `{}`；否则 `SELECT rowid, msg_id FROM memory_ids WHERE rowid IN (?,?…)`（423–425）；
`sqlite3.Error` 返回 `{}`（426–427）。用单条 IN 查询而不是逐行查，避免 top_k 条召回打 N 次库。

**`count` / `delete_session` / `close`（430–457）**
- `src/finproof/memory/long_term.py:430–434` `COUNT(*)`，`sqlite3.Error` 返回 0。
- `src/finproof/memory/long_term.py:436–451` `delete_session` 先收集该会话的 rowid（438–443），`DELETE FROM memory WHERE session_id = ?`（444），
  **再按同一批 rowid 清 `memory_ids`（445–447）**，`commit` 后返回 `len(rowids)`（448–449）；`sqlite3.Error` 返回 0。
- `src/finproof/memory/long_term.py:453–457` `close` 吞 `sqlite3.Error`。

### 2.5 `build_memory_store(prefer="auto", **kwargs) -> MemoryStore`（460–483）

- `src/finproof/memory/long_term.py:465` `prefer = (prefer or "auto").lower()`。
- `src/finproof/memory/long_term.py:466–473` `es` / `elasticsearch`：构造 `ElasticsearchMemoryStore(**kwargs)` 并 `available()`，失败抛 `RuntimeError`，消息带 `probe_error` 与「改用 `prefer='sqlite'`」提示——**唯一显式失败的分支**。
- `src/finproof/memory/long_term.py:474–482` `auto`：**构造时不传 kwargs**（`ElasticsearchMemoryStore()`，475），成功即返回；失败 `print` 一行降级提示（478–481，走 stdout，不是 logging），再 `SQLiteMemoryStore(**kwargs)`；提示里写死常量 `DEFAULT_SQLITE_PATH`，kwargs 换了 `path` 也照旧打印旧路径。
- `src/finproof/memory/long_term.py:483` 其余任何值（含拼错的 `"postgres"`）一律返回 `SQLiteMemoryStore(**kwargs)`，**不校验、不告警**。

## 3. 数据流

```
record_turn → index_turns(session_id, [{role,text,kind,company,msg_id}×2])   (manager.py:194)
   ES:     NDJSON(index action, 含 msg_id) → POST _bulk → POST _refresh     (191→209→215→224)
   SQLite: text → tokenize_for_bm25 → INSERT memory(6 列)                   (341→349→362)
                       └─ 非空 msg_id → INSERT memory_ids(rowid, msg_id)     (366→368)

build_context(question) → search(question, top_k=3)                          (manager.py:139)
   ES:     multi_match(text) → hits → MemoryHit(score, msg_id=src.msg_id)    (243→267→271)
   SQLite: tokens → "t1" OR "t2" → MATCH → ORDER BY bm25 ASC                 (376→382→390)
                       └ 回填 memory_ids → msg_id                            (403→411)
                       └ 无 FTS5 → text LIKE %q%                             (393–402)
                     ▼
   List[MemoryHit] → manager 渲染「【长期记忆…】- (MM-DD HH:MM) text[:200]」
```

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库 | `requests`（25，ES 直连；刻意不用 `elasticsearch` 客户端，见 136–137 注释） |
| 标准库 | `json`(16)、`os`(17)、`sqlite3`(18)、`time`(19)、`datetime`(20)、`dataclasses`(21)、`pathlib`(22)、`typing`(23) |
| 项目内模块 | `indexing.tokenization.tokenize_for_bm25`（27；实现 `src/finproof/indexing/tokenization.py:12`，CJK 重叠二元组 + 非 CJK 按空白切） |
| 环境变量 | `ES_URL`(29)、`FINPROOF_MEMORY_INDEX`(30) |
| 文件路径 | `DEFAULT_SQLITE_PATH`(31–33) = `<repo>/data/stock_data/memory/long_term.db`，`__init__` 自动建父目录(316) |
| 常量/阈值 | ES 探活 2.0s(158)、其余 `timeout=5.0`(150)、bulk/删除 `timeout*2`(219/292)；`ik_max_word`+`ik_smart`(66–67)；`raw` keyword `ignore_above: 512`(68)；FTS5 `unicode61`(323)；秒/毫秒分界 `1e11`(45) |

## 5. 调用关系

- `src/finproof/memory/__init__.py:13–19` 重新导出 `ElasticsearchMemoryStore, MemoryHit, MemoryStore, SQLiteMemoryStore, build_memory_store`（`__all__` 32–36）。
- `src/finproof/memory/manager.py:19` import；`51` `build_memory_store(prefer)`；`139` `search(question, top_k=…)`；`194` `index_turns(...)`（turn dict 里带 `msg_id`，`manager.py:202`/`209`）；
  `254` `count()`；`271` `delete_session(...)`；`280` `close()`。
- `src/finproof/qa/processor.py:590` / `:612` 间接经由 `MemoryManager`，不直接 import。
- 它调用谁：`requests`、`sqlite3`、`src/finproof/indexing/tokenization.py:12`。
- 当前仓库无 `tests/`，本模块无测试覆盖。

## 6. 注意事项 / 坑

1. **`auto` 分支吞掉 kwargs**：`src/finproof/memory/long_term.py:475` 是 `ElasticsearchMemoryStore()`，`url=`/`index=` 只对 `prefer="es"` 生效。
2. **降级提示打印常量路径**（480），kwargs 换 `path` 时会误导；用 `print` 而非 logging。
3. **未知 `prefer` 静默当 sqlite**（483），拼错后端名不报错。
4. **`available()` 对 401/403 也继续建索引**（159），原始状态码被 `_probe_error` 覆盖。
5. **`_analyzer` 不可信**：索引已存在（HEAD 200，170–172）时不探测 mapping，一律显示 `ik_max_word`。
6. **ES 写入抛异常、检索静默返回空**（221 vs 259）：问题只在「答案不再引用历史」时暴露。
7. **无 `_id` + 每批 `_refresh`**：重复提交累积重复文档，每轮一次同步 refresh 是写放大。
8. **FTS5 的 `text` 列也被索引**：`MATCH` 同时扫 `tokens` 与 `text`；`unicode61` 把连续中文当一个 token，实际召回主要靠 `tokens` 列。
9. **LIKE 回退不可靠**：`query[:40]`、`%`/`_` 未转义、不分词、`score` 全 0。
10. **SQLite 连接默认 `check_same_thread=True`**：跨线程复用会 `ProgrammingError`；本模块无锁。
11. **`index_turns` 不去重**：同一 session 重放写两遍，`count()` 虚高。
12. **编号靠旁表而不是加列**：FTS5 虚拟表不支持 `ALTER TABLE ADD COLUMN`，所以 `msg_id` 存在 `memory_ids(rowid, msg_id)`（332–335）；
    写入按 `cursor.lastrowid` 记（366–370）、检索按 rowid 批量回填（403、411）、删除会话时同批清理（445–447）。
    若绕过本模块只删 `memory` 行，`memory_ids` 会残留；SQLite 的 rowid 可被复用，此时旧编号可能挂到新消息上——**不要手删主表**。
13. **ES 老索引没有 `msg_id` 字段**：`_ensure_index` 在 HEAD 200 时直接返回（170–172），不会给已存在的索引补 mapping；
    升级前写入的文档召回时 `msg_id` 为空（`271` 取默认值），需要删索引重建或 reindex 才能回溯。
14. ✅（已修复）**时间戳必须是 epoch 毫秒**：原先直接写 `time.time()`（秒级 float），`json.dumps` 会输出 `1.7960431035e+09` 这种科学计数法，ES 的 `date` 字段解析失败并返回 400 → 实测 4 条只落 1 条。现在统一走 `_epoch_millis()`（35）：秒级 float 自动 ×1000，字符串走 `datetime.fromisoformat`，`MemoryHit.ts` 读回时再 ÷1000 还原成秒（270）。
15. ✅（已修复）**bulk 的逐条错误会被 HTTP 200 掩盖**：ES 的 `_bulk` 即使全部条目失败也回 200，原实现只判 HTTP 状态码，数据静默丢失且 `index_turns` 仍返回 `count`。现在 `_bulk_ok()`（227）统计 `items[*].index.status`，成功数不足时打印 `[记忆] ES 写入部分失败：成功 N/M 条；示例原因：…`，并返回真实成功数。

## 7. 最小使用示例

```python
from finproof.memory.long_term import MemoryStore, build_memory_store

store: MemoryStore = build_memory_store("sqlite", path="/tmp/finproof_memory_demo.db")
n = store.index_turns(
    "user-1",
    [
        {"role": "user", "text": "中芯国际2024年营业收入是多少？", "kind": "turn",
         "company": "中芯国际", "msg_id": "msg-001"},
        {"role": "assistant", "text": "2024年营业收入 577.96 亿元，毛利率 18.6%。", "kind": "turn",
         "company": "中芯国际", "msg_id": "msg-002"},
    ],
)
print(n, store.count())                      # 2 2

for hit in store.search("中芯国际 毛利率", top_k=3):
    print(f"{hit.score:.2e}", hit.msg_id, hit.text[:30], hit.meta)
    # bm25 取正后量级很小，勿按 0 处理；msg_id 可直接喂给 `memory msg` 回溯原话

print(store.delete_session("user-1"), store.count())   # 2 0（memory_ids 同步清理）
store.close()

# ES 后端：先起 ES（或设 ES_URL），失败会抛 RuntimeError 而不静默降级
# es = build_memory_store("es", url="http://localhost:9200", index="finproof_memory")
# 老索引升级：mapping 里新增了 msg_id，需重建索引后重新写入旧数据
```
