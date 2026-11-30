# parsed_merger.py 分析报告

> 面向：需要理解「解析后的结构化 JSON → 可读 markdown」这一段，并要排查页面块分组、正则清洗、序列化表格拼接问题的开发者。
> 覆盖：`src/finproof/parsing/parsed_merger.py`（435 行），即解析层与分块层之间的**规整/清洗桥**。
> 最后更新：2026-11-30

## 0. 一句话定位

把 `debug_data/01_parsed_reports/*.json`（Docling 装配出的逐页 `content[]` 块 + `tables[]` 段）按页面块类型重排成
标题/表格/列表/脚注分组，用正则修掉 Docling 的 `/zero.pl`、`glyph<…>`、`/A.cap` 之类排版噪声，
输出 `{page, text}` 列表并可写成 markdown——是 `01_parsed_reports` 与 `03_reports_markdown` 之间唯一的桥。

```
src/finproof/pipeline.py:48,51   debug_data/01_parsed_reports/  →  debug_data/03_reports_markdown{_ser_tab}/
        │
        ▼  Pipeline.export_parsed_reports_to_markdown (src/finproof/pipeline.py:374–392)
PageTextPreparation(use_serialized_tables=…)  (src/finproof/parsing/parsed_merger.py:12–15)
        │
        ▼  export_to_markdown (413–435)
{sha1_name}.json ── json.load (423–424) ──► process_report (46–79)   逐页循环 content (55)
        │                                       └─ prepare_page_text (81–96)
        │                                            ├─ _get_page_data         (98–104) 定位同页码页块
        │                                            ├─ _filter_blocks         (106–115) 丢 page_footer/picture
        │                                            └─ _apply_formatting_rules(188–326) 分组成 header/table/list/footnote
        │                                                   ├─ _render_table_group (328–353) ─ _get_table_by_id (381–389)
        │                                                   │                                     └─ _get_serialized_table_text (391–411)
        │                                                   └─ _render_list_group  (355–379)
        └─ _clean_text (117–178)  正则清洗 + 修正计数
        ▼
{"chunks": None, "pages": [{page, text}]}
        ▼  "{sha1_name}.md" (429–435)
debug_data/03_reports_markdown{_ser_tab}/{sha1_name}.md
        ▼  src/finproof/chunking/splitter.py:198 split_markdown_reports → documents{_ser_tab}/*.json
```

## 1. 模块职责

- **是什么**：页面文本后处理器。按 `type` 字段把页内块重新分组（页眉/章节标题/段落/表格组/列表组/脚注/复选框/公式），
  生成 markdown 风格文本，并用正则消除 Docling 输出中的命令式噪声与 `glyph<…>` 残留；可选在表格位置拼接 LLM 序列化文本。
- **不是什么**：不解析 PDF（`src/finproof/parsing/docling_parser.py`、`src/finproof/parsing/mineru_parser.py`）；不做分块（`src/finproof/chunking/splitter.py:198`）、
  不做向量化（`src/finproof/indexing/ingestion.py`）；不生成表格序列化结果（`src/finproof/tables/serializer.py`，本模块只**消费**其写回的 `tables[].serialized`）；
  不重排页序（由 `src/finproof/parsing/docling_parser.py:135` `_normalize_page_sequence` 保证）。
- **一个类，无模块级函数、无模块级常量、无日志器**：状态全挂实例上，诊断信息用 `print`（`68`、`72`）。

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `PageTextPreparation` | 7–435 | 类 | 页面文本规整/清洗器；仓库中唯一实现 |
| `__init__` | 12–15 | 方法 | 记录两个表格渲染开关 |
| `process_reports` | 17–44 | 方法 | 批量读目录/路径列表并落盘；**仓库内无调用点** |
| `process_report` | 46–79 | 方法 | 单份报告逐页规整，返回 `{chunks, pages}` |
| `prepare_page_text` | 81–96 | 方法 | 单页主流程：取页 → 过滤 → 分组 → 拼接 |
| `_get_page_data` | 98–104 | 方法 | 按 `page` 字段线性查页 |
| `_filter_blocks` | 106–115 | 方法 | 丢弃 `page_footer` / `picture` |
| `_clean_text` | 117–178 | 方法 | 正则替换命令式噪声，返回 `(text, 计数, 修正明细)` |
| `_block_ends_with_colon` | 180–186 | 方法 | 判断 4 类块的文本是否以 `:` 结尾（表格/列表表头判据） |
| `_apply_formatting_rules` | 188–326 | 方法 | 核心状态机：块分组与 markdown 前缀生成 |
| `_render_table_group` | 328–353 | 方法 | 渲染「表头 + 表格 + 脚注」组 |
| `_render_list_group` | 355–379 | 方法 | 渲染「表头 + 列表项 + 复选框 + 脚注」组 |
| `_get_table_by_id` | 381–389 | 方法 | 按 `table_id` 取 markdown 或序列化文本 |
| `_get_serialized_table_text` | 391–411 | 方法 | 拼装序列化表格文本（可只输出序列化或 markdown+序列化） |
| `export_to_markdown` | 413–435 | 方法 | 目录级导出 `{sha1_name}.md`（生产入口） |

## 2. 关键类与函数详解

### 2.1 `PageTextPreparation(use_serialized_tables=False, serialized_tables_instead_of_markdown=False)`（第 7–435 行）

构造参数（`12–15`）：

| 参数 | 默认值 | 用途 |
|---|---|---|
| `use_serialized_tables` | `False` | `True` 时表格优先取 `tables[].serialized`，否则恒取 `tables[].markdown` |
| `serialized_tables_instead_of_markdown` | `False` | 仅在上一开关为 `True` 时生效：`True` 只输出序列化文本，`False` 输出 `markdown + 说明 + 序列化文本` |

- `src/finproof/parsing/parsed_merger.py:14–15` 只做赋值，**不做参数合法性校验**：`serialized_tables_instead_of_markdown=True` 而
  `use_serialized_tables=False` 时该标志被静默忽略（唯一读取点是 `386–387` 的 `if self.use_serialized_tables` 分支内）。
  背景提到的 `ValueError("Serialized tables are not available...")` 在当前源码中已不存在（全仓库 grep 无此字符串）。
- `src/finproof/parsing/parsed_merger.py:50` `self.report_data = report_data`：`_get_page_data`（`100`）与 `_get_table_by_id`（`384`）都从
  `self.report_data` 读 → **同一实例不能并发处理两份报告**，也不能交错调用。
- 生产上由 `src/finproof/pipeline.py:384–386` 构造，`serialized_tables_instead_of_markdown` 恒为 `False`。

**`process_report(report_data)`（46–79）**

- **作用/输出**：单份报告逐页规整，返回 `{"chunks": None, "pages": [{"page": int, "text": str}, …]}`（`74–77`）；输入须含 `content` 与 `metainfo.sha1_name`。
- `55` 遍历 `self.report_data["content"]`（键缺失即 `KeyError`），`57` 调 `prepare_page_text(page_number)`；内层 `_get_page_data`（`100–104`）又是全表线性扫描 → 与 `55` 叠加成 **O(页数²)**。
- `61–64` 输出页对象只保留 `page` / `text`，**丢弃** `page_dimensions`（`src/finproof/parsing/docling_parser.py:391–397` 写入的 bbox）。
- `68–71` 打印 `self.report_data['metainfo']['sha1_name']`，**直接下标**：缺键即 `KeyError`，而 `export_to_markdown:433` 对同一字段用 `.get(...) or stem` 回退 → 两处策略不一致。
- `72` `print(corrections_list[:30])` 只展示前 30 条；`total_corrections` 为精确值，但明细列表无上限，超长报告会堆到与噪声量等长。
- `75` `"chunks": None` 恒为空：本模块不产出分块，且 `export_to_markdown` 只取 `pages`，该键从未被读取。

**`prepare_page_text(page_number)`（81–96）**

- **作用/输出**：单页主流程，返回拼接文本；页缺失或页无 `content` 时返回 `""`（`84–85`）。
- `89` 先 `_filter_blocks` 剔 `page_footer` / `picture` 再进分组（`90`）——图片块完全不参与正文，图片内子文本（`src/finproof/parsing/docling_parser.py:530–544` 抽出的）整块丢弃。
- `92–94` 仅对**首块** `lstrip()`、**尾块** `rstrip()`；`96` 用 `"\n".join(...)` 拼接，各分组渲染函数自身已带前后 `\n`（`353`、`379`），组间常出现连续空行（本模块不压缩）。

**`_get_page_data(page_number)`（98–104）**

- `100` 用 `self.report_data.get("content", [])` 容错，`101–102` 用 `page.get("page")` 比对；返回命中的页面 dict，未命中返回 `None`（`104`）→ **重复页码只返回第一个**（正常数据不重复，无碍）。

**`_filter_blocks(blocks)`（106–115）**

- 黑名单式过滤：`108` `ignored_types = {"page_footer", "picture"}`，其余类型透传给 `_apply_formatting_rules`，未知类型会在 `324` 抛 `ValueError`（见 §6）。

**`_clean_text(text)`（117–178）**

- **作用/输出**：清洗 Docling 命令式/字形噪声，返回 `(text, occurrences_amount, corrections)`（`178`）——清洗后文本、修正计数、`[(原串, 替换串), …]`。
- `119–146` `command_mapping` 共 26 项助记名 → 真实字符（`zero`→`0`、`period`→`.`、`slash`→`/` …），另含 `wedge.1_E` → `''`（`145`）；键序即正则交替序（`148` `"|".join(command_mapping.keys())`）。
- `149` 模式 `rf"/({recognized_commands})(\.pl\.tnum|\.tnum\.pl|\.pl|\.tnum|\.case|\.sups)"`：**命令必须带上述后缀之一才命中**；交替序把最长的 `.pl.tnum` 放前面避免短后缀先匹配。
- `151–153` 计数与替换**分离**：先在原文本上 `findall` 统计斜杠命令、`glyph<…>`（`152`）、`/X.cap`（`153`），因此计数是「原始噪声数」，重叠场景下与实际替换数可能有差异。
- `157–172` 三个替换闭包同时向 `corrections` 追加明细；`160–162` 映射缺项时返回原串且不计数；`164–166` `glyph<…>` 替换为空；`168–172` `/A.cap` 只保留大写字母。`174–176` 顺序为斜杠命令 → `glyph` → `.cap`（`.cap` 放最后，避免 `glyph<…>` 内的 `/A.cap` 被提前改写而漏计）。

**`_block_ends_with_colon(block)`（180–186）**

- `184` 仅 `{"text", "caption", "section_header", "paragraph"}` 参与判断，`183` 先 `rstrip()` 再 `endswith(":")`；其它类型恒 `False`。它是表格组/列表组「把上一段当表头」的唯一判据。

**`_apply_formatting_rules(blocks)`（188–326）**

- **作用/输出**：核心状态机，返回字符串块列表 `final_blocks`（`198`），供 `prepare_page_text:96` join。
- `190–196` 预扫描 `blocks[:3]`，用**直接下标** `blk["type"]` 判定 `page_header` / `section_header` 是否在页首三块内（与全文其它位置一律 `.get("type")` 不同，缺 `type` 键即 `KeyError`）。
- 页眉（`210–214`）：`prefix = "\n# " if i < 3 else "\n## "`。章节标题（`216–228`）：`first_section_header_index` 只统计章节标题，仅当「本页首个章节标题 + 位于前三块 + 前三块内无页眉」才用 `# `，否则 `## `（`page_header_in_first_3` 使页眉与首章节标题互斥升级）。
- 段落（`230–240`）：以 `:` 结尾且下一块**不是** `table`/`list_item` → `### {text}`（`234`）；以 `:` 结尾且下一块正是 `table`/`list_item` 时故意不消费，下落到 `243`/`279` 当表头/列表头；不以 `:` 结尾（或已是最后一块）→ `237–240` 也输出 `### {text}`。即**所有 `paragraph` 都变成三级标题**，不会作为普通正文输出。
- 表格组（`243–276`）：触发条件为当前块是 `table`，或当前块以 `:` 结尾且下一块是 `table`（`243–247`）；成组时表头与表格一并入组（`250–260`），`262–268` 容忍「表格后紧跟一个 `text` 再跟 `footnote`」（`text` 仅当下一块确为 `footnote` 才被吸收），`270–272` 连续吞掉所有 `footnote`。
- `262` `footnote_candidates_start = i` 赋值后**全文件再未使用** → 死变量。
- 列表组（`279–305`）：与表格组同构——表头（`285–288`）+ 连续 `list_item`（`290–292`）+ 可选 `text`（`294–297`，判据同样是「下一块是否 footnote」）+ 连续 `footnote`（`299–301`）。
- 普通块（`308–322`）：`text` / `caption` / `footnote` / `checkbox_selected` / `checkbox_unselected` / `formula`；`316–318` 空白文本直接跳过（不产出空行），其余拼 `f"{text}\n"`（`320`）。
- `324` 兜底 `raise ValueError(f"Unknown block type: {block_type}")`——**整份报告处理失败**，无跳过/降级路径。

**`_render_table_group(group_blocks)`（328–353）**

- **输出**：`"\n" + "".join(chunk) + "\n"`（`353`），组前多一个空行。
- `334` 首分支集合已含 `"text"`，故 `347` 的 `elif blk_type == "text"` **永不可达**（死分支）。
- `337–342` 表格块：`table_id is None` 时 `continue` 静默跳过，否则取 `_get_table_by_id(table_id)`；`344–345` 脚注原样拼入（无 `-`/`^` 前缀，与正文难区分）；`350–351` 组内其它类型即 `ValueError(f"Unexpected block type in table group: {blk_type}")`。

**`_render_list_group(group_blocks)`（355–379）**

- `364–365` `list_item` → `- {text}`；`370–374` 复选框 → `[x] ` / `[ ] `（**缺列表符 `-`**，非标准 markdown 任务列表）；
  `376–377` 兜底 `else: chunk.append(f"{blk_text}\n")` 对未知类型**静默降级为纯文本**——与表格组 `351` 抛错不一致。

**`_get_table_by_id(table_id)`（381–389）**

- `384` `self.report_data.get("tables", [])` 容错但**线性查找**（每张表从头扫一遍 → 表多时 O(表数²)）；
  `386–388` `use_serialized_tables` 为真走 `_get_serialized_table_text`，否则 `t.get("markdown", "")`；
  `389` 未命中即 `raise ValueError(f"Table with ID={table_id} not found in report_data!")`（`table_id` 与 `tables[]` 由 `src/finproof/parsing/docling_parser.py:463` 用同一 `self_ref` 末段编号保证一致）。

**`_get_serialized_table_text(table, serialized_tables_instead_of_markdown)`（391–411）**

- `400–401` 无 `serialized` 键（即未跑 `src/finproof/pipeline.py:213` `serialize_tables`）时**回退 markdown**、不报错；
  `403` `info_blocks` 用 `.get(..., [])` 容错，但 `404` `block["information_block"]` 是直接下标 → 缺字段即 `KeyError`（字段定义见 `src/finproof/tables/serializer.py:318`）。
- `406–410` 布尔为真只返回序列化文本，否则返回 `f"{markdown}\nDescription of the table entities:\n{serialized_text}"`——英文说明串硬编码，会进入 markdown 与向量库文本。
- `392–399` docstring 只写了 `table` 一个参数，漏了布尔参数（文档与签名不符）。

**`export_to_markdown(reports_dir, output_dir)`（413–435）**

- **作用/输出**：**生产入口**，`01_parsed_reports/*.json` → `03_reports_markdown{_ser_tab}/*.md`，无返回值。
- `420` `output_dir.mkdir(parents=True, exist_ok=True)`；`422` `reports_dir.glob("*.json")`（不递归）；`reports_dir` 不存在时 glob 为空 → **静默产出 0 个文件、不报错**。
- `429–431` 每页前插 `"\n\n---\n\n# Page {page}\n\n"`（`---` 会成为 `src/finproof/chunking/splitter.py` 分块的天然边界）。
- `433` 文件名 = `metainfo['sha1_name']`，缺失时回退 JSON 文件名 stem；`sha1_name` 由 `src/finproof/parsing/docling_parser.py:283–284` 置为 PDF 文件名去扩展名，与 `src/finproof/chunking/splitter.py:208–227` 的 `file2company` 键（`subset.csv` 的 `file_name` 去扩展名）对齐。
- `426` 复用 `process_report`，故每次导出都会触发 `67–72` 的 `print` 修正统计；本方法**不清理** `output_dir` 旧 `.md`。

## 3. 数据流

```
debug_data/01_parsed_reports/{sha1_name}.json           （目录定义 src/finproof/pipeline.py:48）
        │  json.load                       (424)  ← export_to_markdown(413–435)
        ▼
process_report(report_data)                (46–79)  ← 亦被 process_reports(35) 调用
   │  self.report_data = report_data       (50)
   └─ for page_content in report_data["content"]  (55)
         │  page_number = page_content["page"]    (56)
         ▼
      prepare_page_text(page_number)       (81–96)
         ├─ _get_page_data                 (98–104)  命中页块 / None
         ├─ _filter_blocks                 (106–115) 去掉 page_footer、picture
         ├─ _apply_formatting_rules        (188–326)
         │     ├─ page_header              (210–214) → "# " / "## "
         │     ├─ section_header           (216–228) → "# " / "## "
         │     ├─ paragraph                (230–240) → "### "
         │     ├─ table 组                 (243–276) → _render_table_group(328) → _get_table_by_id(381)
         │     │                                                        → _get_serialized_table_text(391)
         │     ├─ list 组                  (279–305) → _render_list_group(355)
         │     └─ 普通块                   (308–322) → "{text}\n"
         └─ _clean_text                    (117–178) 斜杠命令 / glyph<> / .cap 清洗
         ▼
      {"page": n, "text": cleaned}         (61–65)
         ▼
   {"chunks": None, "pages": [...]}        (74–77)
         ├─ export_to_markdown：按页拼 "---\n\n# Page n\n\n" (429–431)
         │        ▼  f"{sha1_name}.md"     (433–435)
         │  debug_data/03_reports_markdown{_ser_tab}/{sha1_name}.md
         │        ▼  src/finproof/chunking/splitter.py:198 split_markdown_reports → documents{_ser_tab}/*.json
         └─ process_reports(17–44)：{"metainfo", "content":{chunks,pages}} → output_dir/{原文件名}.json (41–42)
                  （仓库内无调用点，属探针/调试路径）
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | 无 | 不导入任何第三方库（不同于 `src/finproof/parsing/docling_parser.py` 的 docling），运行它不需要模型 |
| 标准库 | `re`(1)、`typing.List/Tuple`(2)、`pathlib.Path`(3)、`json`(4) | `re` 用于 `151–153`/`174–176`；`List` 用于 `20`；`Path` 用于 `19–21`/`413` |
| 标准库（未使用） | `typing.Tuple`(2) | 全文件未出现任何 `Tuple[...]` 注解 |
| 项目内模块 | 无 `src.*` 导入 | **叶子模块**，只被 `src/finproof/pipeline.py:16` 导入；序列化数据由 `src/finproof/tables/serializer.py` 另行写回 JSON，本模块只读 |
| 环境变量 | 无 | 无 `os.environ` / `getenv` |
| 文件路径（入） | `reports_dir`(19/413)、`reports_paths`(20) | 生产值 `debug_data/01_parsed_reports`（`src/finproof/pipeline.py:48`） |
| 文件路径（出） | `output_dir`(21/413) | 生产值 `debug_data/03_reports_markdown{_ser_tab}`（`src/finproof/pipeline.py:51`，后缀由 `src/finproof/pipeline.py:28` 依 `serialized` 决定） |
| 模块级常量 | 无 | 无模块级变量；无 `logging`，唯一诊断输出是 `print`（`68`、`72`） |
| 配置开关 | `use_serialized_tables`(12/14/386) | 由 `src/finproof/pipeline.py:385` 从 `RunConfig.use_serialized_tables`（`src/finproof/pipeline.py:61`）透传；预设 `src/finproof/pipeline.py:655–656` `preprocess_configs = {"ser_tab": …True, "no_ser_tab": …False}` |
| 配置开关 | `serialized_tables_instead_of_markdown`(12/15/406) | 唯一读取点 `406`；生产调用恒传 `False`（`src/finproof/pipeline.py:386`）；与上一开关无校验联动 |
| 数据契约 | `content[].content[].{type,text}`、`tables[].{table_id,markdown,serialized}` | 由 `src/finproof/parsing/docling_parser.py:265–274`（`assemble_report`）与 `442–477`（`assemble_tables`）产出 |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:16` `from parsing.parsed_merger import PageTextPreparation`
- `src/finproof/pipeline.py:374–392` `Pipeline.export_parsed_reports_to_markdown`：`384–386` 构造 → `387–390` 调 `export_to_markdown(reports_dir=paths.parsed_reports_path, output_dir=paths.reports_markdown_path)`
- `src/finproof/pipeline.py:427` `process_parsed_reports` 以「步骤0：解析结果规整为 markdown」调用该方法；`src/finproof/pipeline.py:709` `__main__` 调 `pipeline.process_parsed_reports()`（`703–711` 注释即「桥接(01→markdown) + 分块 + 建向量库」）
- `src/finproof/cli.py:103–116` CLI `process_reports`（`python main.py process-reports --config {ser_tab,no_ser_tab}`）→ `pipeline.process_parsed_reports(force=force)`
- `src/finproof/parsing/parsed_merger.py:35` `process_reports` → `process_report`（**类内**唯一调用者）；`426` `export_to_markdown` → `process_report`（生产路径）
- `src/finproof/parsing/parsed_merger.py:387` → `_get_serialized_table_text`（**类内**唯一调用者）；`57/58/89/90/274/303/341` 类内方法互调

下游（它调用谁）：

- `json.load`（`33`、`424`）、`json.dump(..., indent=2, ensure_ascii=False)`（`42`）
- `Path.glob('*.json')`（`29`、`422`）、`Path.mkdir(parents=True, exist_ok=True)`（`40`、`420`）、`open(..., encoding='utf-8')`（`32`、`41`、`423`、`434`）
- `re.findall`（`151–153`）、`re.sub`（`174–176`）、`str.lstrip/rstrip/endswith/join/strip`
- 无跨模块调用：不与 docling / LLM / 向量库直接交互

被谁消费：`src/finproof/chunking/splitter.py:198` `TextSplitter.split_markdown_reports` 读 `03_reports_markdown{_ser_tab}/*.md`（`src/finproof/pipeline.py:183` 传入 `all_md_dir=self.paths.reports_markdown_path`）。

## 6. 注意事项 / 坑

- `src/finproof/parsing/parsed_merger.py:324` **疑似缺陷（必然中断整份报告）**：未列举的块类型直接 `raise ValueError(f"Unknown block type: {block_type}")`。
  块类型来自 Docling 的 `label`（`src/finproof/parsing/docling_parser.py:342–347`），`code`、`document_index`、`empty_value`、`marker` 等一旦出现，该报告既不写 markdown 也不跳过，`export_parsed_reports_to_markdown` 整体崩。
- `src/finproof/parsing/parsed_merger.py:192–196` **风格不一致的定时炸弹**：只有这里用 `blk["type"]` 直接下标，其余全用 `.get("type")`；缺键块被 `_filter_blocks` 放行后，预扫描即 `KeyError`。
- `src/finproof/parsing/parsed_merger.py:347–348` **死代码**：`elif blk_type == "text"` 永不可达（`334` 首分支已含 `"text"`）。
- `src/finproof/parsing/parsed_merger.py:262` **死变量**：`footnote_candidates_start = i` 之后再未被读取。
- `src/finproof/parsing/parsed_merger.py:163` **死分支**：`replacement is not None` 已在 `160–161` 判过，`else match.group(0)` 不可达。
- `src/finproof/parsing/parsed_merger.py:386–387` **配置静默失效**：`serialized_tables_instead_of_markdown=True` 仅在 `use_serialized_tables=True` 时被读取，两者反配时**不报错**；
  背景所述抛 `ValueError` 的那一版校验已从源码消失（全仓库 grep 无命中），即防呆保护当前**不存在**。
- `src/finproof/parsing/parsed_merger.py:404` **疑似缺陷**：`block["information_block"]` 直接下标；LLM 序列化输出若缺该字段（`src/finproof/tables/serializer.py:318` 定义），同一循环其它地方却都用 `.get`。
- `src/finproof/parsing/parsed_merger.py:389` **单表缺失即全盘失败**：表格 ID 对不上就 `ValueError`，无「跳过该表」降级；对照 `339–340`（`table_id` 为 `None` 静默跳过）可见容错策略不统一。
- `src/finproof/parsing/parsed_merger.py:388` 与 `400–401` **静默空表格**：`markdown` 缺失时返回 `""`，正文里不留任何痕迹。
- `src/finproof/parsing/parsed_merger.py:68–71` 与 `433` **同字段两种取法**：前者 `metainfo['sha1_name']` 直接下标（缺键 `KeyError`），后者 `.get('sha1_name') or report_path.stem` 回退；「有修正但元数据不全」的报告会崩在打印语句上。
- `src/finproof/parsing/parsed_merger.py:50` **实例状态污染**：`self.report_data` 被 `process_report` 改写，`_get_page_data`/`_get_table_by_id` 都依赖；并发复用同一实例会取到别人的报告。
- `src/finproof/parsing/parsed_merger.py:55` + `98–104` **O(页数²)**：外层逐页遍历，内层再线性查页；同页重复时只取第一处。
- `src/finproof/parsing/parsed_merger.py:230–240` **语义副作用**：所有 `paragraph` 都被渲染成 `### ` 三级标题（含普通正文），markdown 里出现大量伪标题，并影响 `src/finproof/chunking/splitter.py` 的按行分块语义。
- `src/finproof/parsing/parsed_merger.py:370–374` **伪任务列表**：复选框输出 `[x] text` / `[ ] text`，缺 `- ` 前缀，标准渲染器不识别。
- `src/finproof/parsing/parsed_merger.py:376–377` 与 `350–351` **容错策略不一致**：列表组对未知类型静默降级纯文本，表格组直接抛 `ValueError`。
- `src/finproof/parsing/parsed_merger.py:145` **近似死条目**：`'wedge.1_E': ''` 含未转义 `.`，且仍需 `149` 的后缀组命中才生效，实际几乎不会被替换。
- `src/finproof/parsing/parsed_merger.py:420–435` 不清理旧文件：报告改名后旧 `.md` 残留，而 `Pipeline.process_parsed_reports`（`src/finproof/pipeline.py:394`）的增量判定只看 `_has_files(paths.reports_markdown_path)`（`src/finproof/pipeline.py:409`）与输入指纹，发现不了多余文件。
- `src/finproof/parsing/parsed_merger.py:17–44` `process_reports` **仓库内无调用点**：`29` 用 `reports_dir.glob` 覆盖 `reports_paths`，两者都为 `None` 时 `31` 迭代抛 `TypeError`；`36` 返回的 `"content"` 实际是 `{chunks, pages}` 字典，与 `export_to_markdown` 使用 `content` 的语义不同，易误用。
- `src/finproof/parsing/parsed_merger.py:2` `Tuple` 未使用；`84–85` 缺页/空页返回 `""`，`429–431` 仍写出 `# Page n` 空章节。
- 与 `src/finproof/parsing/docling_parser.py:546–559` 的 `JsonReportProcessor.export_to_markdown` 是**重复实现**：那份调用不存在的 `self.process_report` 必崩（见 `docs/src/parsing/docling_parser.md` §6），且命名用 `metainfo['sha1']` 而非本模块的 `metainfo['sha1_name']`；真正生效的是本文件 `413–435`。

## 7. 最小使用示例

生产路径（推荐，走 Pipeline 的桥 + 增量判定）：

```bash
python main.py process-reports --config no_ser_tab       # 01_parsed_reports/*.json → 03_reports_markdown/*.md → 分块 → 向量库
python main.py process-reports --config ser_tab --force   # 使用已序列化的表格（03_reports_markdown_ser_tab）
```

对应代码（`src/finproof/pipeline.py:384–390`）：

```python
preparation = PageTextPreparation(
    use_serialized_tables=self.run_config.use_serialized_tables,   # src/finproof/pipeline.py:385
    serialized_tables_instead_of_markdown=False                    # src/finproof/pipeline.py:386
)
preparation.export_to_markdown(
    reports_dir=self.paths.parsed_reports_path,      # debug_data/01_parsed_reports
    output_dir=self.paths.reports_markdown_path      # debug_data/03_reports_markdown{_ser_tab}
)
```

只做「JSON → markdown」这一跳（无 docling、无模型依赖，可直接跑）：

```python
from pathlib import Path
from finproof.parsing.parsed_merger import PageTextPreparation

prep = PageTextPreparation(use_serialized_tables=True)   # 要求 tables[].serialized 已由 serialize_tables 写好
prep.export_to_markdown(
    reports_dir=Path("debug_data/01_parsed_reports"),
    output_dir=Path("debug_data/03_reports_markdown_ser_tab"),
)
# → debug_data/03_reports_markdown_ser_tab/{metainfo.sha1_name}.md
#   每页形如 "\n\n---\n\n# Page 1\n\n<清洗后的正文>"
```

只想在内存里看单份报告（不写盘）：

```python
import json
from pathlib import Path
from finproof.parsing.parsed_merger import PageTextPreparation

data = json.loads(Path("debug_data/01_parsed_reports/某某年报.json").read_text(encoding="utf-8"))
report = PageTextPreparation().process_report(data)   # 有修正时会在 stdout 打印统计
print(report["pages"][0]["text"])                     # {"page": 1, "text": "..."}
```
