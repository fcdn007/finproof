# health.py 分析报告

> 面向：要跑「知识库体检」、读懂三项评分与冲突明细，或要调整体检 prompt / 分批策略的开发者。
> 覆盖：`src/finproof/knowledge/health.py`（共 321 行）及其上下游依赖（`src/finproof/llm/client.py` 的 `chat_json`、`main.py` 的 `health-check` 命令、`src/finproof/pipeline.py` 的路径常量）。
> 最后更新：2026-11-30

## 0. 一句话定位

把 `chunked_reports/*.json` 摊平成 chunk 列表，分批发 3 段独立 prompt 让 LLM 给「覆盖率 / 时效口径 / 一致性」三项打分，再按 `0.4 / 0.3 / 0.3` 加权成一个总分并落盘 JSON + Markdown 的**知识库体检器**——只负责体检，不负责修库。

```
data/stock_data/databases/chunked_reports/*.json
        │
        │  ① load_chunks (73)  按 metainfo 补 company/sha1/file_name，摊平 content.chunks
        ▼
[{id, company, file_name, page, text}]  (id = 公司|sha1前8位|p页码|#序号)
        │
        │  ② KnowledgeBaseHealthChecker.generate_health_report (241)
        │      ├─ _batches (119)  每 40 块一批（DEFAULT_CHUNKS_PER_CALL）
        │      ├─ check_missing_knowledge (129)   ── chat_json(_MISSING_SYSTEM)    → coverage_score
        │      ├─ check_outdated_knowledge (153)  ── chat_json(_OUTDATED_SYSTEM)  → freshness_score
        │      ├─ check_conflicting_knowledge (177) ── 先按公司分组，再分批 ── chat_json(_CONFLICT_SYSTEM) → consistency_score
        │      └─ calculate_overall_health_score (206)  覆盖率×0.4 + 时效×0.3 + 一致性×0.3
        ▼
report dict {overall_health_score, health_level, 三段明细, recommendations, chunk_count, check_date}
        │
        │  ③ write_report (311)  文件名带 %Y%m%d_%H%M%S 时间戳
        ▼
data/stock_data/databases/knowledge/health_reports/
        ├─ health_report_<YYYYmmdd_HHMMSS>.json
        └─ health_report_<YYYYmmdd_HHMMSS>.md   ← _report_to_markdown (267)
```

## 1. 模块职责

- **是什么**：一个只读的「知识库质量审计」脚本库。它负责——把分块 JSON 读成统一 chunk 结构（`load_chunks`）、给每一批 chunk 打三项 LLM 分并聚合（`check_*` 三个方法）、按固定权重算总分与等级（`calculate_overall_health_score` / `get_health_level`）、把明细渲染成可读报告并双份落盘（`_report_to_markdown` / `write_report`）。
- **不是什么**：不改知识库（不重写 chunk、不补内容、不删冲突条目，所有「建议」都只是文本）；不做检索或向量化（不导入 `src.retrieval` / `src.ingestion`）；不自己发 HTTP 请求（全部经 `src/finproof/llm/client.py` 的 `chat_json`）；没有 `if __name__ == "__main__"`，也不是独立的 `python -m` 入口（唯一入口是 `main.py` 的 `health-check` 命令）。

对外符号清单：

| 符号 | 行号 | 职责 |
|---|---|---|
| `DEFAULT_CHUNKS_PER_CALL` | 25 | 模块级常量，每批送进 prompt 的 chunk 数，默认 `40` |
| `MAX_CHUNK_CHARS` | 26 | 模块级常量，单个 chunk 进 prompt 前的硬截断长度，`700` |
| `_MISSING_SYSTEM` / `_OUTDATED_SYSTEM` / `_CONFLICT_SYSTEM` | 28–35 / 37–47 / 49–57 | 三段系统提示词，分别规定输出 JSON 的字段与打分口径 |
| `_clamp(value)` | 60–65 | 模块级函数，把任意输入转成 `[0.0, 1.0]` 的 float，转换失败返回 `0.0` |
| `_chunk_id(company, chunk, index)` | 68–70 | 模块级函数，生成稳定 chunk id：`f"{company}|{sha1[:8]}|p{page}|#{index}"`（70） |
| `load_chunks(reports_dir, company=None)` | 73–101 | 模块级函数，读 `chunked_reports/*.json` 并摊平成带 `id`/`company` 的 chunk 列表 |
| `KnowledgeBaseHealthChecker` | 104–264 | 类，体检主体：三项检查 + 加权评分 + 报告组装 |
| `_report_to_markdown(report)` | 267–308 | 模块级函数，把 report dict 渲染成 Markdown 文本 |
| `write_report(report, output_dir)` | 311–321 | 模块级函数，写 `health_report_<时间戳>.json` 与 `.md`，返回两条路径 |

**相对参考实现的 3 处改写**（参考 `reference/CASE-知识库处理/3-知识库健康度检查.py`，改写理由见本模块 docstring 1–14 行）：

1. **必须分批**：参考实现把整库塞进一个 prompt（示例仅 5 条）；本项目 9 份报告摊平后 377 个 chunk，远超单次上下文，于是按 `self.chunks_per_call`（默认 `DEFAULT_CHUNKS_PER_CALL = 40`）切批（`_batches`，119–120 行），再对各批分数取平均（149 / 173 / 200 行）。
2. **「过期」改为财报口径**：参考实现按 `last_updated` 时间戳判断「数据太旧」；财报是历史快照，不存在「今天是否过期」。`_OUTDATED_SYSTEM`（39–42 行）改判三类口径/期次问题：跨报告数值或口径不一致、最新期位置仍是旧期、同比基期未标明。分数键名仍沿用 `freshness_score`，所以本项目的「时效」是**口径时效**，不是**时间戳时效**。
3. **chunk 必须有稳定 id**：参考实现直接读 `chunk['id']`；本项目 chunk 只有 `page / lines / text`，于是 `_chunk_id`（68–70 行）用 `公司|sha1 前 8 位|页码|序号` 组合出稳定 id，供 prompt 里的 `[chunk_id=...]` 回指（116 行）。

## 2. 关键类与函数详解

### 2.1 三段提示词与两个常量（第 25–57 行）

- `DEFAULT_CHUNKS_PER_CALL = 40`（25）、`MAX_CHUNK_CHARS = 700`（26）是本模块仅有的两个可调阈值；前者是构造参数 `chunks_per_call` 的默认值，后者在 `_format_chunks` 里硬编码使用，**没有**开放成参数。
- `_MISSING_SYSTEM`（28–35）要求 LLM 输出 `missing_knowledge[]` + `coverage_score` + `completeness_analysis`；`missing_knowledge` 每项的键是 `query / missing_aspect / importance / suggested_content / category`（33）。
- `_OUTDATED_SYSTEM`（37–47）是**本项目改写过的口径**：第 39–42 行明确「财报是历史快照，『过期』不等于『日期旧』」，并把时效问题限定为三类——跨报告/期次数值或口径不一致、本应是最新期却停留在旧期、有「同比」但基期未标注。输出 `outdated_knowledge[]` + `freshness_score` + `update_recommendations`。
- `_CONFLICT_SYSTEM`（49–57）要求在同一公司内找「数值冲突 / 口径冲突 / 单位冲突」，输出 `conflicting_knowledge[]`（含 `chunk_ids` 双 id）+ `consistency_score` + `conflict_analysis`。
- 三段 prompt 的输出键名与三个 `check_*` 方法的取值键**一一对应**；改名只改一边会静默退化成 `0.0` 分 + 空明细（见 §6）。

### 2.2 `_clamp(value)`（第 60–65 行）

```python
def _clamp(value) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, score))
```

- 作用：把 LLM 可能返回的 `0.82` / `"0.82"` / `1.3` / `-0.2` / `"较高"` 统一成合法分数。
- 关键点：`float("nan")` 能通过 `float()`，而 `min/max` 对 NaN 的比较恒为 False，实际会返回 `nan`（再进 `round(sum/len, 4)` 会污染整批均值）；正常 LLM 输出不会出现，但 `_clamp` 并不真正防御 NaN。
- 转换失败时返回 `0.0` 而不是 `None`——这会让「LLM 没给分」与「LLM 给了 0 分」在聚合时无法区分（见 §6）。

### 2.3 `_chunk_id(company, chunk, index)`（第 68–70 行）

```python
def _chunk_id(company: str, chunk: Dict, index: int) -> str:
    sha1 = (chunk.get("sha1") or "")[:8]
    return f"{company}|{sha1}|p{chunk.get('page')}|#{index}"
```

- 作用：给没有 `id` 字段的 chunk 造一个稳定标识，让 LLM 在 `outdated_knowledge[].chunk_id` / `conflicting_knowledge[].chunk_ids` 里回指原文。
- `chunk` 形参实际只用到 `sha1` 与 `page` 两个键（`load_chunks:95` 传的是临时 dict `{"sha1": sha1, "page": page}`），不是完整 chunk。
- `index` 是**文件内**的 chunk 序号（`load_chunks:89` 的 `enumerate`），不是全局序号，所以 id 的唯一性依赖 `(company, sha1, page, index)` 四元组。
- 实测 id 形如 `中芯国际|stock_10|p2|#2`——`sha1` 在本项目数据里其实是 `stock_10002` 这类业务主键，前 8 位是 `stock_10`，**同一公司的所有报告都截成同一个前缀**（见 §6）。

### 2.4 `load_chunks(reports_dir, company=None)`（第 73–101 行）

```python
def load_chunks(reports_dir: Path, company: Optional[str] = None) -> List[Dict]:
```

- 作用：把 `chunked_reports/` 下每份报告的 `content.chunks` 摊平成一个列表，并补上 chunk 本身没有的 `company` / `sha1` / `file_name`。
- 目录不存在直接 `raise FileNotFoundError(f"分块报告目录不存在：{reports_dir}")`（76–77），不返回空列表。
- 遍历顺序是 `sorted(reports_dir.glob("*.json"))`（79），**非递归**；子目录里的分块文件不会被读到。
- 元数据来源（86 行注释写明了原因）：`chunked_reports` 的 chunk 只有 `page / lines / text`，`sha1` 与 `file_name` 在 `metainfo` 里——
  - `name = metainfo.get("company_name") or path.stem`（83），缺失时退化成文件名；
  - `sha1 = metainfo.get("sha1") or ""`（87）；
  - `file_name` 取 `metainfo["file_name"]`，再 `rsplit(".md", 1)[0]` 去掉 `.md`（88），兜底是 JSON 文件名。
- `company` 过滤是**子串模糊匹配**：`if company and company not in name: continue`（84），传 `"中芯"` 也能命中「中芯国际」。
- 空文本 chunk 被跳过（90–92）；`page` 原样透传（可能为 `None`）；`chunk.get("file_name")` 恒为 `None`（chunk 没这个键），所以实际总是用报告级的 `file_name`（97）。
- 返回项结构固定为 `{id, company, file_name, page, text}`（94–100），下游 `_format_chunks` / `check_*` 只依赖这 5 个键。

### 2.5 `KnowledgeBaseHealthChecker`（第 104–264 行）

#### 构造 `KnowledgeBaseHealthChecker(model=None, chunks_per_call=40)`（107–109）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `model` | `None` | 透传给 `chat_json`；`None` 时由 `src/finproof/llm/client.py` 的 `chat`（`src/finproof/llm/client.py:85`）回落到 `DASHSCOPE_CHAT_MODEL` 环境变量或 `DEFAULT_CHAT_MODEL` |
| `chunks_per_call` | `DEFAULT_CHUNKS_PER_CALL`（40） | 每次 LLM 调用塞多少 chunk，构造时经 `max(1, ...)` 兜底（109） |

- 构造器**不发请求、不读文件**，只存两个字段；真正的 I/O 在 `generate_health_report` 里。
- 没有 `__init__` 之外的实例状态，三个 `check_*` 方法互不共享中间结果，可任意单独调用。

#### 工具方法（111–126）

| 方法 | 行号 | 作用 |
|---|---|---|
| `_format_chunks`（`@staticmethod`） | 112–117 | chunk 列表 → prompt 文本，每行 `[id] file_name 第N页：text` |
| `_batches` | 119–120 | 按 `chunks_per_call` 切片，`[chunks[i:i+n] for i in range(0, len, n)]` |
| `_ask` | 122–126 | 组装 system+user 两条 message 调 `chat_json`，无 temperature 覆盖（走默认 0.3） |

- `_format_chunks:115` 是 `text[:MAX_CHUNK_CHARS].replace("\n", " ")`——**先截断再压平**，700 字符之后的内容既不进 prompt 也没有省略标记；单行长度因此约 700 + id/文件名/页码的前缀开销。
- `_ask` 返回 `Optional[dict]`：`chat_json` 在「LLM 有返回但 JSON 解析不出来」时返回 `None`；「API 报错」则由 `src/finproof/llm/client.py` 的 `chat` 直接 `raise RuntimeError`，不会被 `_ask` 吞掉。

#### 2.6 三项检查

**① `check_missing_knowledge(chunks, queries)`（129–151）**

```python
def check_missing_knowledge(self, chunks: List[Dict], queries: List[str]) -> Dict:
```

- `queries` 为空的兜底文案是「（未提供，按通用财务问题评估）」（134）。
- 每一批都**重新送一遍全部问题**（136–139），逐批拿 `coverage_score`，最后取算术平均（149）；`missing_knowledge` 明细是全批 `extend` 拼接（142），不分批去重。
- `completeness_analysis` 只保留前 5 条批结论用「；」拼接（150）。
- 返回 `{missing_knowledge, coverage_score, completeness_analysis}`。

**② `check_outdated_knowledge(chunks)`（153–175）**

- 结构与 ① 同构，但 user 消息额外注入 `datetime.now()` 格式化的当前时间（162），并且**没有** `queries` 参数——它只按 prompt 里的三条口径自查。
- 返回 `{outdated_knowledge, freshness_score, update_recommendations}`，评分取各批平均（173）。

**③ `check_conflicting_knowledge(chunks)`（177–202）**

- 唯一做了**分组**的检查：先 `by_company.setdefault(chunk["company"], []).append(chunk)`（182–184），再对每个公司的 chunk 列表分批（186），所以 prompt 里既有「公司」也有「第 N 批」（189）。
- 冲突因此只可能在同一公司内部被发现；跨公司（例如两家不同公司的毛利率口径）永远检不出来。
- 批次编号 `batch_no` 在每家公司内部重新从 1 开始，报告里不带公司名（只有 `conflict_analysis` 文本可能提到）。
- 返回 `{conflicting_knowledge, consistency_score, conflict_analysis}`，评分仍是各批平均（200）。

三项检查的共同点：`if not payload: continue`（140 / 164 / 191）——**JSON 解析失败的那一批被完全跳过**，既不计分也不计问题；如果所有批都失败，`scores` 为空，方法返回 `0.0`（149 / 173 / 200），上层无法与「真的 0 分」区分。

#### 2.7 评分与报告

**`calculate_overall_health_score(missing, outdated, conflicting)`（206–213，`@staticmethod`）**

```python
return round(
    _clamp(missing.get("coverage_score", 0)) * 0.4
    + _clamp(outdated.get("freshness_score", 0)) * 0.3
    + _clamp(conflicting.get("consistency_score", 0)) * 0.3,
    4,
)
```

- 权重沿用参考实现：覆盖率 0.4 / 时效 0.3 / 一致性 0.3（见模块 docstring 第 13 行）。
- 三项都再 `_clamp` 一次，所以即使传入超界值也只贡献 `1.0 × 权重`；`round(..., 4)` 是 4 位小数。
- 参数是三个「结果 dict」，不是分数本身——传入结构不对（缺键）会静默按 `0` 处理。

**`get_health_level(score)`（216–223，`@staticmethod`）**

| 区间 | 返回值 |
|---|---|
| `>= 0.8` | `优秀` |
| `>= 0.6` 且 `< 0.8` | `良好` |
| `>= 0.4` 且 `< 0.6` | `一般` |
| `< 0.4` | `需要改进` |

边界是左闭右开；负数或 `nan` 会落到 `需要改进`（`nan` 的所有比较为 False，直接走最后一行）。

**`generate_recommendations(missing, outdated, conflicting)`（226–239，`@staticmethod`）**

- 纯计数模板，不调 LLM：缺失 → 「补充 N 个缺失知识点，提高覆盖率」（230）；时效 → 「核对 N 处口径/期次不一致，确保可比性」（233）；冲突 → 「解决 N 处数值冲突，提高一致性」（236）。
- 三条都为空时给固定兜底「知识库状态良好，建议定期维护」（237–238）。
- 注意：**建议文案不含具体条目**，只含条数；具体条目在 Markdown 的「明细」小节里。

**`generate_health_report(chunks, queries)`（241–264）**

- 串行跑三项检查，中间用 `print` 报进度（243–252），不返回提前退出的路径。
- 组装 8 个顶层键（255–264）：`overall_health_score`、`health_level`、三段明细、`recommendations`、`chunk_count`、`check_date`（`datetime.now().isoformat(timespec="seconds")`）。
- `chunk_count` 是**传入的 chunk 数**（`--max-chunks` 截断后的数量），不是全库数量——报告里看到的「参与检查的分块数」就是它（272）。

#### 2.8 `_report_to_markdown(report)`（第 267–308 行）

- 固定头部：总分 + 等级（271）、分块数（272）、检查时间（273）。
- 「三项评分」表按 `覆盖率 0.4 / 时效口径 0.3 / 一致性 0.3` 写死权重（279–281），与 `calculate_overall_health_score` 的权重是**两处独立硬编码**，改权重必须同时改。
- 明细小节按「冲突 → 时效 → 缺失」顺序输出（288–307），字段全部 `item.get(..., '-')` 兜底，所以 LLM 少给字段只会显示 `-`，不会抛异常。
- 冲突行把 `conflicting_content` 用 `"; ".join(map(str, ...))` 拼起来（293），**不展示 `chunk_ids`**；时效行展示 `chunk_id`（299）。
- 末尾统一补一个换行（308）。

#### 2.9 `write_report(report, output_dir)`（第 311–321 行）

```python
def write_report(report: Dict, output_dir: Path) -> Dict[str, Path]:
```

- `mkdir(parents=True, exist_ok=True)`（314）建目录；时间戳 `"%Y%m%d_%H%M%S"`（315）同时用于两个文件名（316–317）。
- JSON 用 `ensure_ascii=False, indent=2`（319），中文可读；Markdown 由 `_report_to_markdown` 渲染后 `write_text(..., encoding="utf-8")`（320）。
- 返回 `{"json": json_path, "markdown": md_path}`，CLI 直接打印这两个路径（`src/finproof/cli.py:190`）。
- 时间戳精度只到秒：同一秒内连跑两次会**互相覆盖**。

## 3. 数据流

```
chunked_reports/{报告名}.json
  └─ metainfo {sha1, company_name, file_name}
  └─ content.chunks[] {page, lines, text}
            │
            ▼
load_chunks(73) ── 过滤空 text、company 子串过滤、补 id
            ▼
chunks[] {id, company, file_name, page, text}
            │
   ┌────────┼──────────────────────────────┐
   ▼        ▼                              ▼
_missing   _outdated                     _conflict（先按 company 分组）
每 40 块   每 40 块                       每公司每 40 块
   │        │（user 里带 datetime.now）    │
   ▼        ▼                              ▼
chat_json → payload {missing_knowledge, coverage_score, ...}
            │        │                     │
            ▼        ▼                     ▼
        scores 列表 逐批平均 → coverage 0.8 / freshness 0.32 / consistency 0.68
            │
            ▼
calculate_overall_health_score(206) → 0.62
get_health_level(216)              → 良好
generate_recommendations(226)      → 3 条（按条数生成）
            ▼
report dict
            ▼
write_report(311) → health_reports/health_report_20261130_171112.{json,md}
```

实测（`--max-chunks 40`，文档所述的那次运行）：覆盖率 `0.8`、时效 `0.32`、一致性 `0.68` → 总分 `0.62`（良好），缺失 2 条、时效/口径 4 条、冲突 4 条，产物为 `data/stock_data/databases/knowledge/health_reports/health_report_20261130_171112.json` / `.md`。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 标准库 | `json`(18)、`datetime`(19)、`pathlib.Path`(20)、`typing.{Dict, Iterable, List, Optional}`(21) | 无 `logging`，全部输出走 `print`（243–252） |
| 项目内模块 | `from llm.client import chat_json`（23） | 唯一项目内依赖；`chat_json` 定义在 `src/finproof/llm/client.py:137–145`，内部 `chat` + `extract_json_object` |
| 第三方库 | 无直接导入 | DashScope SDK 只在 `src/finproof/llm/client.py` 的 `chat` 内部 `import dashscope` |
| 环境变量 | `DASHSCOPE_API_KEY`（间接，必须） | 缺失时 `src/finproof/llm/client.py` 的 `chat` 抛 `RuntimeError("未配置 DASHSCOPE_API_KEY ...")` |
| 环境变量 | `DASHSCOPE_CHAT_MODEL`（间接，可选） | `model=None` 时的回落顺序：`DASHSCOPE_CHAT_MODEL` → `DEFAULT_CHAT_MODEL` |
| 常量 | `DEFAULT_CHUNKS_PER_CALL=40`(25)、`MAX_CHUNK_CHARS=700`(26) | 前者可被构造参数覆盖，后者写死 |
| 输入路径 | `Pipeline.paths.documents_dir` = `databases/chunked_reports`（`src/finproof/pipeline.py:39`） | CLI 传 `pipeline.paths.documents_dir`（`src/finproof/cli.py:175`） |
| 输入路径（问题） | `data/stock_data/questions.json`（`src/finproof/cli.py:181`） | 只取 `text` 或 `question` 字段（`src/finproof/cli.py:184`） |
| 输出路径 | `Pipeline.paths.health_report_path` = `databases/knowledge/health_reports`（`src/finproof/pipeline.py:56`） | `write_report` 自己再 `mkdir`（314） |
| 输出文件名 | `health_report_<YYYYmmdd_HHMMSS>.json` / `.md`（316–317） | 秒级时间戳，不覆盖旧报告，但同秒会撞名 |

## 5. 调用关系

上游（谁调用它）——全仓库只有 `main.py` 的 `health-check` 命令一个入口，没有测试或其它模块引用：

- `src/finproof/cli.py:163` `@cli.command('health-check')`，选项 `--company` / `--max-chunks` / `--chunks-per-call` / `--model`（164–167），函数体在 `src/finproof/cli.py:168–190`。
- `src/finproof/cli.py:171` 函数内延迟导入：`from knowledge.health import KnowledgeBaseHealthChecker, load_chunks, write_report`。
- `src/finproof/cli.py:174` `Pipeline(root_path)` → `src/finproof/cli.py:175` `load_chunks(pipeline.paths.documents_dir, company=company)`。
- `src/finproof/cli.py:176–177` 若给了 `--max-chunks`，`chunks = chunks[:max_chunks]`（截断发生在 `load_chunks` 之后）。
- `src/finproof/cli.py:180–184` 读 `questions.json`，`[item.get('text') or item.get('question') for item in ...]`。
- `src/finproof/cli.py:186` `KnowledgeBaseHealthChecker(model=model, chunks_per_call=chunks_per_call)`；`src/finproof/cli.py:187` `generate_health_report(chunks, [...])`；`src/finproof/cli.py:188` `write_report(report, pipeline.paths.health_report_path)`。

下游（它调用谁）：

- `llm.client.chat_json`（`src/finproof/knowledge/health.py:123–126` 的 `_ask`）→ `src/finproof/llm/client.py:144` `chat(...)`、`src/finproof/llm/client.py:145` `extract_json_object(content)`。
- `json.dump(report, handle, ensure_ascii=False, indent=2)`（318–319）、`Path.mkdir(parents=True, exist_ok=True)`（314）、`Path.write_text`（320）。
- 模块内部：`generate_health_report`(241) → `check_missing_knowledge`(245) / `check_outdated_knowledge`(248) / `check_conflicting_knowledge`(251) → 各自 `_batches`(120) → `_format_chunks`(116) → `_ask`(122) → `chat_json`；回到 241 → `calculate_overall_health_score`(254) / `get_health_level`(257) / `generate_recommendations`(261)。
- `write_report`(311) → `_report_to_markdown`(320 调用，定义 267)。

## 6. 注意事项 / 坑

- **覆盖率不是「全库覆盖率」**：`check_missing_knowledge` 把**全部问题**塞进每一批（136–139），LLM 只能看到当前 40 块，报出的「缺失」是「这 40 块里没有」；最后再对各批分数取平均（149）。批数（≈ `chunk 数 / 40`）直接决定分数，`--max-chunks` 一改分数就不可比。
- **JSON 解析失败被静默吞掉**：`if not payload: continue`（140 / 164 / 191）。某一批 `chat_json` 返回 `None` 时该批既不计分也不计问题；若所有批都失败，`scores` 为空 → 返回 `0.0`（149 / 173 / 200），最终报告会写成「健康度 0.0 / 需要改进」，看起来像知识库极差，实则是解析故障。
- **API 异常则会整体中断**：`src/finproof/llm/client.py` 的 `chat` 在 429 重试耗尽或非 2xx 时 `raise RuntimeError`，`_ask`(122–126) 不捕获，`generate_health_report`(241) 也没有 `try`——已经跑完的批结果全部丢失，没有断点续跑或缓存。
- **时效检查不可复现**：`check_outdated_knowledge` 把 `datetime.now()` 写进 prompt（162）。同一份知识库在不同日期跑，`freshness_score` 会变；本次 `0.32` 的直接原因就是系统时间 `2026-11-30` 时知识库里最新数据只到 2025Q1（详见产物里的「时效/口径明细」）。
- **冲突只做公司内**：`check_conflicting_knowledge` 按 `chunk["company"]` 分组（182–184），跨公司的同名指标（如两家公司的毛利率口径）永远不会被放在同一个 prompt 里。
- **分批会把冲突切散**：`_batches`（119–120）按列表顺序硬切，同一指标 A 报告与 B 报告若恰好落在相邻两批，冲突检不出来；`load_chunks` 的排序（79）决定切点，换文件名可能换结论。
- **chunk id 的前缀会退化**：`_chunk_id:69` 取 `sha1[:8]`，本项目 `metainfo.sha1` 实际是 `stock_10002` 这类主键，前 8 位恒为 `stock_10`，所以 id 的唯一性实际只靠 `page` 与文件内 `index`（89）。若同一份报告被放进两个 JSON（sha1 相同），会产生重复 id，且 `item["company"]` 也相同，报告里无法区分。
- **`--company` 是子串匹配**：`if company and company not in name`（84），传 `中芯` 会同时命中「中芯国际」和任何名字含「中芯」的其它主体，没有精确匹配选项。
- **700 字符硬截断无标记**：`_format_chunks:115` `text[:MAX_CHUNK_CHARS]` 直接切，既不加省略号也不告诉 LLM「后面还有」。财报表格类 chunk 的关键数字常在 700 字符之后，这类内容在体检中等于不存在；同一个常量也意味着检查成本与 chunk 实际长度无关。
- **权重两处硬编码**：`calculate_overall_health_score`（209–211）与 `_report_to_markdown` 的表头（279–281）各写一份 `0.4 / 0.3 / 0.3`，改权重要同步改两处，否则 Markdown 里显示的权重与实际总分不符。
- **LLM 幻觉的 id 不做校验**：`outdated_knowledge[].chunk_id` / `conflicting_knowledge[].chunk_ids` 原样进报告，没有与输入 chunk 的 id 集合比对；Markdown 的冲突小节（291–293）甚至不展示 `chunk_ids`，只展示 `conflicting_content`，无法回查。
- **同秒重跑互相覆盖**：`write_report:315` 时间戳只到秒，同一秒内调用两次会覆盖前一份 JSON/Markdown（旧报告不会被清理，目录会持续堆积）。
- **`_clamp` 不防 NaN**：`float("nan")` 能通过转换，`max(0.0, min(1.0, nan))` 返回 `nan`，再参与 `sum/len` 会污染整批均值；`get_health_level(nan)` 的所有比较为 False，会落到「需要改进」。
- **`--max-chunks` 不是抽样**：`src/finproof/cli.py:176–177` 只是 `chunks[:max_chunks]`，而 `chunks` 按文件名排序，所以永远只覆盖靠前的几份报告，不能代表全库。
- **无 logging**：进度全部 `print`（243–252），作为库被调用时无法静音或重定向；与项目其它模块的 `logging` 风格不一致。

## 7. 最小使用示例

命令行（唯一正式入口，注意要在项目根目录、且 `.env` 里有 `DASHSCOPE_API_KEY`）：

```bash
# 全库体检（377 个 chunk，约 30 次 LLM 调用）
python main.py health-check

# 快速试跑：只取前 40 块，一次调用塞 40 块
python main.py health-check --max-chunks 40 --chunks-per-call 40

# 只查某家公司 + 指定模型
python main.py health-check --company 中芯国际 --model qwen-plus
```

产物：

```
data/stock_data/databases/knowledge/health_reports/health_report_<YYYYmmdd_HHMMSS>.md
data/stock_data/databases/knowledge/health_reports/health_report_<YYYYmmdd_HHMMSS>.json
```

作为库调用（不经过 `Pipeline`，自己给路径）：

```python
from pathlib import Path
from finproof.knowledge.health import KnowledgeBaseHealthChecker, load_chunks, write_report

chunks = load_chunks(Path("data/stock_data/databases/chunked_reports"))[:40]
queries = ["中芯国际2024年营业收入和毛利率是多少？",
           "中芯国际在晶圆制造行业中的地位如何？"]

checker = KnowledgeBaseHealthChecker(model="qwen-plus", chunks_per_call=40)
report = checker.generate_health_report(chunks, queries)
paths = write_report(report, Path("data/stock_data/databases/knowledge/health_reports"))

print(report["overall_health_score"], report["health_level"])   # 0.62 良好
print(paths["markdown"])
```

只跑单项（不发完整报告，便于调试 prompt）：

```python
from finproof.knowledge.health import KnowledgeBaseHealthChecker, load_chunks

chunks = load_chunks(Path("data/stock_data/databases/chunked_reports"))[:40]
checker = KnowledgeBaseHealthChecker(chunks_per_call=40)
conflicts = checker.check_conflicting_knowledge(chunks)   # 只看一致性
print(conflicts["consistency_score"], len(conflicts["conflicting_knowledge"]))
```
