# long_term.py 分析报告

> 面向：需要理解「跨会话的事实记忆存在哪、怎么召回」「ES 不可用时为什么还能跑」「中文为什么能命中、FTS5 的 token 怎么切」的开发者，以及要排查「ES 建索引失败」「长期记忆搜不到/重复」的人。
> 覆盖：`src/memory/long_term.py`（437 行），即长期记忆层：`MemoryHit`、`MemoryStore` 抽象、ES 与 SQLite+FTS5 两种后端、后端选择与降级。
> 最后更新：2026-11-30

## 0. 一句话定位

把每轮问答原文写进可按关键词召回的外部存储，下一轮按问题取回 top_k 条历史事实；同一接口下两个实现：
ES（生产，IK 分词）与 SQLite+FTS5（零依赖兜底），由 `build_memory_store` 按可用性选一个。

```
build_memory_store(prefer)  (378)
   "es"/"elasticsearch" ──► ElasticsearchMemoryStore ── available()=False ──► RuntimeError
   "auto" ──► ES.available()? ── yes ──► ES
                     └─ no ──► print 降级提示 ──► SQLiteMemoryStore(**kwargs)
   "sqlite" / 其它任意值 ──► SQLiteMemoryStore(**kwargs)

MemoryStore(83)  index_turns(session_id, turns)            search(query, session_id, top_k)
 ├ ElasticsearchMemoryStore(110)  _bulk + _refresh(168/199)  multi_match best_fields(203)
 └ SQLiteMemoryStore(264)         tokenize_for_bm25→INSERT   MATCH "t1 OR t2" ORDER BY bm25(321)
                                                              └ 无 FTS5 ──► LIKE(339)
                        ▼
             List[MemoryHit] {text, score, session_id, role, ts, meta}
```

## 1. 模块职责

- **是什么**：长期记忆的**存储与检索层**。定义统一接口（写一批 turn、按 query 召回、计数、按会话删除、关闭），
  提供 ES 与 SQLite/FTS5 两个实现，并负责「探活 → 建索引/选分词器 → 不可用时降级」。
- **不是什么**：不决定何时写、写什么（`MemoryManager.record_turn` 组装 turn dict，`src/memory/manager.py:175`）；
  不拼 prompt、不做摘要（`src/memory/short_term.py`、`manager.py:88`）；不做 embedding 语义召回（纯词法 `multi_match` / `MATCH`）；
  不管理会话文件；不做 rerank。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DEFAULT_ES_URL` | 28 | 常量 | `os.getenv("ES_URL", "http://localhost:9200")` |
| `DEFAULT_INDEX` | 29 | 常量 | `os.getenv("RAGCY_MEMORY_INDEX", "ragcy_memory")` |
| `DEFAULT_SQLITE_PATH` | 30–32 | 常量 | 仓库根 `data/stock_data/memory/long_term.db`（`parents[3]`） |
| `_IK_MAPPING` | 34–51 | 常量 | ES mapping：`text` 用 `ik_max_word` 建、`ik_smart` 查，带 `raw` keyword 子字段 |
| `_STANDARD_MAPPING` | 53–58 | 常量 | 深拷贝 IK 版后把 `text` 换成 `standard` |
| `MemoryHit` | 61–80 | dataclass | 召回结果 `{text, score, session_id, role, ts, meta}`；`to_dict`(72–80) 供上层序列化 |
| `MemoryStore` | 83–104 | 抽象基类 | `available/index_turns/search/count/delete_session/close` 六个契约，后四个 `NotImplementedError` |
| `ElasticsearchMemoryStore` | 110–258 | 类 | requests 直连 ES，不依赖官方客户端 |
| `available` / `_ensure_index` | 133–142 / 144–157 | 方法 | 探活 + 建索引；HEAD 存在性检查，IK→standard 顺序 PUT |
| `index_turns` | 168–200 | 方法 | 拼 NDJSON 打 `_bulk` 再 `_refresh`，返回写入条数 |
| `search` | 203–234 | 方法 | `multi_match` 查 `text`，可选 `session_id` term 过滤 |
| `count` / `delete_session` | 236–242 / 244–255 | 方法 | `_count` / `_delete_by_query?refresh=true` |
| `SQLiteMemoryStore` | 264–375 | 类 | FTS5 表，建表失败退化为普通表 + LIKE |
| `__init__` / `index_turns` / `search` | 273–291 / 296–319 / 321–358 | 方法 | 建表；原文切 token 入库；`MATCH`+`bm25()`，降级 `LIKE` |
| `build_memory_store` | 378–401 | 模块级函数 | 按 `prefer` 选后端；`es` 不可用抛错，`auto` 打印降级 |

## 2. 关键类与函数详解

### 2.1 `MemoryHit`（82–101）

`text` 必填，`score=0.0`、`session_id=""`、`role=""`、`ts=0.0`、`meta={}`（`field(default_factory=dict)`，70）全有默认值；
`to_dict`（72–80）原样输出六个键，`meta` 直接进 `build_context` 的 `recalled`。

### 2.2 `MemoryStore`（103–127）

`name = "base"`（86）；`available()` 默认 `True`（88–89）；`index_turns` / `search` / `count` / `delete_session` 全为 `NotImplementedError`（91–101）；
`close()` 空实现（103–104）。**没有** `update`、按 id 删除、分页、批量召回——接口刻意最小。

### 2.3 `ElasticsearchMemoryStore(url=DEFAULT_ES_URL, index=DEFAULT_INDEX, timeout=5.0)`（130–297）

`__init__`（119–130）：`self.url = url.rstrip("/")`（125）、`_ready=False`、`_analyzer="ik_max_word"`（129，默认乐观值）、`_probe_error=""`；**构造不发请求**。

**`available()`（133–142）**
- `src/memory/long_term.py:135` `requests.get(self.url, timeout=2.0)` 探的是**集群根路径**，不是索引。
- `src/memory/long_term.py:136–138` `status_code < 500` 就认为「ES 在」，继续 `_ensure_index()` 并返回 `_ready`；**401/403 也会进入建索引流程**，真实原因被覆盖。
- `src/memory/long_term.py:139–141` `>=500` 记 `HTTP {code}`，异常记 `"{类型名}: {消息}"`，均返回 `False`。

**`_ensure_index()`（144–157）**
- `src/memory/long_term.py:146–149` `HEAD {url}/{index}`，`200` 直接 `_ready=True` 返回；**不校验索引实际 mapping**，`_analyzer` 仍是 `ik_max_word`，即使索引当初用 standard 建。
- `src/memory/long_term.py:151–156` 依次 PUT `_IK_MAPPING`、`_STANDARD_MAPPING`（没装 IK 插件时 ES 报 `mapper_parsing_exception`）；`200/201` 视为成功；
  `154` 用 `mapping is _IK_MAPPING` 的对象身份选分词器，`_STANDARD_MAPPING` 是 53 行深拷贝出的独立对象，判断成立。
- `src/memory/long_term.py:157` 两次都失败时 `_probe_error = f"建索引失败: HTTP {code} {text[:200]}"`。

**`index_turns(session_id, turns) -> int`（168–200）**
- `src/memory/long_term.py:169–170` `_ready` 为假直接返回 `0`（静默丢弃，不报错）。
- `src/memory/long_term.py:174–182` 每条组装 `session_id`/`turn_id`/`ts`/`role`/`kind`/`company`/`text`；`176` `turn_id` 缺省 `f"{session_id}-{int(time.time() * 1000)}-{count}"`。
- `src/memory/long_term.py:183–186` 空 `text` 跳过；每条塞两行 NDJSON：`{"index": {"_index": ...}}` + 文档。
- `src/memory/long_term.py:190–196` body 末尾补 `\n`（bulk 协议要求），POST `_bulk`，`timeout * 2`，`Content-Type: application/x-ndjson`。
- `src/memory/long_term.py:197–198` `>=300` 抛 `RuntimeError("ES 写入失败: HTTP ...")`——**本模块唯一向上抛的写路径**（由 `manager.record_turn` 捕获）。
- `src/memory/long_term.py:199–200` 每批写完立刻 POST `_refresh`（同步刷新），失败不影响返回值。action 为 `"index"` 且**不给 `_id`**，重复提交会累积重复文档。

**`search(query, session_id=None, top_k=5)`（203–234）**
- `src/memory/long_term.py:204–205` `_ready` 为假或 query 去空白为空 → `[]`。
- `src/memory/long_term.py:206–217` body：`size=top_k` + `bool.must` 的 `multi_match`（`fields=["text"]`、`type="best_fields"`）；传了 `session_id` 才加 `term` filter（`manager.build_context` 不传，故默认跨会话召回）。
- `src/memory/long_term.py:219–233` `>=300` 返回 `[]`（静默失败，与写入不对称）；命中取 `score=float(_score or 0.0)`，`meta` **只装 `kind`**，`company` 丢失。

**`count` / `delete_session` / `close`（236–258）**：`count` 打 `_count`，非 200 返回 0；`delete_session` body 为 `{"query": {"term": {"session_id": ...}}}`，返回 `deleted`；`close` 空实现。

### 2.4 `SQLiteMemoryStore(path=DEFAULT_SQLITE_PATH)`（300–411）

**`__init__`（273–291）**
- `src/memory/long_term.py:274–276` `Path(path)`、建父目录、`sqlite3.connect`（默认 `check_same_thread=True`）。
- `src/memory/long_term.py:279–283` 建 `fts5(tokens, text, session_id UNINDEXED, role UNINDEXED, ts UNINDEXED, kind UNINDEXED, tokenize='unicode61')`：只有 `tokens`、`text` 参与全文索引。
- `src/memory/long_term.py:284–290` `except sqlite3.OperationalError` → `_fts=False`，改建普通表 `memory(tokens TEXT, text TEXT, session_id TEXT, role TEXT, ts REAL, kind TEXT)`；**任何** OperationalError（含磁盘满、库被锁）都被误判成「没带 FTS5」。

**`index_turns`（296–319）**：`304` `" ".join(tokenize_for_bm25(text))` 把原文切成空格分隔 token 存 `tokens` 列，原文另存 `text`；
`302–311` 组装六元组、空文本跳过；`314–318` `executemany INSERT` + `commit`，返回行数。**不去重、不按 session 覆盖**。

**`search`（321–358）**
- `src/memory/long_term.py:322–324` 查询同样走 `tokenize_for_bm25`，切不出 token 直接 `[]`。
- FTS 分支 `326–337`：`match = " OR ".join(f'"{t}"' for t in tokens)`——每 token 加引号，避免 `AND/OR/NEAR/*` 被当语法；
  SQL 为 `SELECT text, session_id, role, ts, kind, bm25(memory) AS s FROM memory WHERE memory MATCH ?`，可选 `AND session_id = ?`，末尾 `ORDER BY s LIMIT ?`；
  `334–337` 执行报 `OperationalError` 时 `rows=[]`。
- LIKE 分支 `339–347`：`like = f"%{query[:40]}%"`，只对 `text` 做子串匹配，**不转义 `%`/`_`、不分词**，`score` 恒 0。
- `src/memory/long_term.py:348–358` 统一成 `MemoryHit`，`score=float(-(r[5] or 0.0))`：`bm25()` 返回「越小越相关」的负值，取负变正分；LIKE 分支 `r[5]=0` 故全为 `0.0`。

**`count` / `delete_session` / `close`（360–375）**：`COUNT(*)`，`sqlite3.Error` 返回 0；删除返回 `rowcount`；关闭吞 `sqlite3.Error`。

### 2.5 `build_memory_store(prefer="auto", **kwargs) -> MemoryStore`（414–437）

- `src/memory/long_term.py:383` `prefer = (prefer or "auto").lower()`。
- `src/memory/long_term.py:384–391` `es` / `elasticsearch`：构造 `ElasticsearchMemoryStore(**kwargs)` 并 `available()`，失败抛 `RuntimeError`，消息带 `probe_error` 与「改用 `prefer='sqlite'`」提示——**唯一显式失败的分支**。
- `src/memory/long_term.py:392–400` `auto`：**构造时不传 kwargs**（`ElasticsearchMemoryStore()`），成功即返回；失败 `print` 一行降级提示（走 stdout，不是 logging），再 `SQLiteMemoryStore(**kwargs)`；提示里写死常量 `DEFAULT_SQLITE_PATH`，kwargs 换了 `path` 也照旧打印旧路径。
- `src/memory/long_term.py:401` 其余任何值（含拼错的 `"postgres"`）一律返回 `SQLiteMemoryStore(**kwargs)`，**不校验、不告警**。

## 3. 数据流

```
record_turn → index_turns(session_id, [{role,text,kind,company}×2])
   ES:     NDJSON(index action) → POST _bulk → POST _refresh        (168→190→199)
   SQLite: text → tokenize_for_bm25 → " ".join → INSERT memory(...)  (296→304→314)

build_context(question) → search(question, top_k=3)
   ES:     multi_match(text) → hits → MemoryHit(score=_score)        (203→222)
   SQLite: tokens → "t1" OR "t2" → MATCH → ORDER BY bm25 ASC         (321→326→332)
                                          └ 无 FTS5 → text LIKE %q%  (339)
                     ▼
   List[MemoryHit] → manager 渲染「【长期记忆…】- (MM-DD HH:MM) text[:200]」
```

## 4. 依赖与配置

| 类别 | 内容 |
|---|---|
| 第三方库 | `requests`（24，ES 直连；刻意不用 `elasticsearch` 客户端，见 112–114 注释） |
| 标准库 | `json`(16)、`os`(17)、`sqlite3`(18)、`time`(19)、`dataclasses`(20)、`pathlib`(21)、`typing`(22) |
| 项目内模块 | `indexing.tokenization.tokenize_for_bm25`（26；实现 `src/indexing/tokenization.py:12`，CJK 重叠二元组 + 非 CJK 按空白切） |
| 环境变量 | `ES_URL`(28)、`RAGCY_MEMORY_INDEX`(29) |
| 文件路径 | `DEFAULT_SQLITE_PATH`(30–32) = `<repo>/data/stock_data/memory/long_term.db`，`__init__` 自动建父目录(275) |
| 常量/阈值 | ES 探活 2.0s(135)、其余 `timeout=5.0`(123)、bulk/删除 `timeout*2`(195/251)；`ik_max_word`+`ik_smart`(45–46)；`raw` keyword `ignore_above: 512`(47)；FTS5 `unicode61`(282) |

## 5. 调用关系

- `src/memory/__init__.py:13–19` 重新导出 `ElasticsearchMemoryStore, MemoryHit, MemoryStore, SQLiteMemoryStore, build_memory_store`（`__all__` 24–29）。
- `src/memory/manager.py:19` import；`45` `build_memory_store(prefer)`；`124` `search(question, top_k=…)`；`175` `index_turns(...)`；`215` `count()`；`232` `delete_session(...)`；`241` `close()`。
- `src/qa/processor.py:590` / `:612` 间接经由 `MemoryManager`，不直接 import。它调用谁：`requests`、`sqlite3`、`src/indexing/tokenization.py:12`。
- 当前仓库无 `tests/`，本模块无测试覆盖。

## 6. 注意事项 / 坑

1. **`auto` 分支吞掉 kwargs**：`src/memory/long_term.py:429` 是 `ElasticsearchMemoryStore()`，`url=`/`index=` 只对 `prefer="es"` 生效。
2. **降级提示打印常量路径**（434），kwargs 换 `path` 时会误导；用 `print` 而非 logging。
3. **未知 `prefer` 静默当 sqlite**（437），拼错后端名不报错。
4. **`available()` 对 401/403 也继续建索引**（153），原始状态码被 `_probe_error` 覆盖。
5. **`_analyzer` 不可信**：索引已存在（HEAD 200）时不探测 mapping，一律显示 `ik_max_word`。
6. **ES 写入抛异常、检索静默返回空**（198 vs 220/337）：问题只在「答案不再引用历史」时暴露。
7. **无 `_id` + 每批 `_refresh`**：重复提交累积重复文档，每轮一次同步 refresh 是写放大。
8. **FTS5 的 `text` 列也被索引**：`MATCH` 同时扫 `tokens` 与 `text`；`unicode61` 把连续中文当一个 token，实际召回主要靠 `tokens` 列。
9. **LIKE 回退不可靠**：`query[:40]`、`%`/`_` 未转义、不分词、`score` 全 0。
10. **SQLite 连接默认 `check_same_thread=True`**：跨线程复用会 `ProgrammingError`；本模块无锁。
11. **`index_turns` 不去重**：同一 session 重放写两遍，`count()` 虚高。
12. ✅（已修复）**时间戳必须是 epoch 毫秒**：原先直接写 `time.time()`（秒级 float），`json.dumps` 会输出 `1.7960431035e+09` 这种科学计数法，ES 的 `date` 字段解析失败并返回 400 → 实测 4 条只落 1 条。现在统一走 `_epoch_millis()`（35）：秒级 float 自动 ×1000，字符串走 `datetime.fromisoformat`，`MemoryHit.ts` 读回时再 ÷1000 还原成秒。
13. ✅（已修复）**bulk 的逐条错误会被 HTTP 200 掩盖**：ES 的 `_bulk` 即使全部条目失败也回 200，原实现只判 HTTP 状态码，数据静默丢失且 `index_turns` 仍返回 `count`。现在 `_bulk_ok()`（224）统计 `items[*].index.status`，成功数不足时打印 `[记忆] ES 写入部分失败：成功 N/M 条；示例原因：…`，并返回真实成功数。

## 7. 最小使用示例

```python
from memory.long_term import MemoryStore, build_memory_store

store: MemoryStore = build_memory_store("sqlite", path="/tmp/ragcy_memory_demo.db")
n = store.index_turns(
    "user-1",
    [
        {"role": "user", "text": "中芯国际2024年营业收入是多少？", "kind": "turn", "company": "中芯国际"},
        {"role": "assistant", "text": "2024年营业收入 577.96 亿元，毛利率 18.6%。", "kind": "turn", "company": "中芯国际"},
    ],
)
print(n, store.count())                      # 2 2

for hit in store.search("中芯国际 毛利率", top_k=3):
    print(f"{hit.score:.2e}", hit.text[:30], hit.meta)   # bm25 取正后量级很小，勿按 0 处理

print(store.delete_session("user-1"), store.count())   # 2 0
store.close()

# ES 后端：先起 ES（或设 ES_URL），失败会抛 RuntimeError 而不静默降级
# es = build_memory_store("es", url="http://localhost:9200", index="ragcy_memory")
```
