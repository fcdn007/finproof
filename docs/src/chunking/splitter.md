# splitter.py 分析报告

> 面向：需要理解「markdown 年报 → 分块 JSON」这一段、并要排查页码错位、表格未插入、sha1 缺失、父文档检索（PDR）整页缺失问题的开发者。
> 覆盖：`src/finproof/chunking/splitter.py`（252 行），即预处理层的「文本分块」环节。
> 最后更新：2026-11-30

## 0. 一句话定位

把 `debug_data/03_reports_markdown{_ser_tab}/*.md` 按 **行** 切开、把 `# Page N` 标记翻译成真实 PDF 页码，
同时把同一份 markdown 按 `# Page N` 聚合成**整页文本**（父文档检索用），
再从 `subset.csv` 补上 `sha1` / `company_name`，产出 `databases{_ser_tab}/chunked_reports/{报告名}.json`。

```
debug_data/03_reports_markdown{_ser_tab}/*.md      data/stock_data/subset.csv (sha1,file_name,company_name)
            │                                                  │
            │                                    split_markdown_reports 208–230 建映射
            │                                                  ▼
            │                                   file2company / file2sha1 = {md_stem: 值}
            ▼  split_markdown_reports(198) ── glob("*.md") 232
       ├─ split_markdown_file(150) 逐文件（小块）
       │     ├─ _build_page_line_map(133)  正则 ^#\s*Page\s+(\d+)  → page_of_line[]
       │     └─ 行窗口切分 166–177         i += 30 - 5 = 25
       │           ▼
       │     [{page, lines:[start,end], text}]  (172–176)
       └─ split_markdown_pages(180) 逐文件（整页，PDR）
             ├─ _build_page_line_map(188) 同一套页码映射
             ├─ 页码标记行剔除 193–194
             └─ 按页聚合 + 升序输出 191–196
                   ▼
             [{page, text}]  ── 追加来源 sha1/file_name 243–248 → pages[{page, sha1, file_name, text}]
            ▼
databases{_ser_tab}/chunked_reports/{md_stem}.json   (249–250)
       {"metainfo":{sha1,company_name,file_name}, "content":{"chunks":[...], "pages":[...]}}
            ▼
       src/finproof/indexing/ingestion.py:195 合并 chunks、src/finproof/indexing/ingestion.py:196 合并 pages
            ▼
       company_documents/{公司}.json（含 pages）→ 检索侧 find_parent_page 按 (sha1,page) 取整页
```

> 注意：`split_all_reports`（94–130）这一条「读 JSON 报告 + 插入序列化表格」的支线是**无调用者的死代码**，
> 详见 §2.2 与 §6。图中的实际数据流只有 markdown 一条。

## 1. 模块职责

- **是什么**：`TextSplitter` 一个类，三类能力——(a) 已废弃的「按页切 JSON 报告并插入序列化表格」（94–130）；
  (b) 现行的「按行切 markdown、解析 `# Page N` 得到 PDF 页码、拼装 metainfo」（133–252）；
  (c) PDR 新增的「按 `# Page N` 聚合整页文本」（180–196）。三者共用同一个页码映射 `_build_page_line_map`。
- **不是什么**：不生成 markdown（那是 `src/finproof/parsing/parsed_merger.py`，见 `docs/src/parsing/parsed_merger.md`）；
  不做嵌入与建库（`src/finproof/indexing/ingestion.py`）；不解析 PDF（`src/finproof/parsing/docling_parser.py`）；不做表格的 LLM 序列化（`src/finproof/tables/serializer.py`）。
  **它完全不调用 tiktoken 统计真实分块 token 数**——活路径按「行数」而非「token 数」切分（见 §6）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 | 是否有调用者 |
|---|---|---|---|---|
| `TextSplitter` | 11–252 | 类 | 分块器，无 `__init__`，纯无状态工具类 | 是 |
| `_get_serialized_tables_by_page` | 12–35 | 方法 | 已序列化表格按页分组 | 否（死代码） |
| `_split_report` | 37–67 | 方法 | 按页切 JSON 报告 + 插表格块 | 否（死代码） |
| `count_tokens` | 69–74 | 方法 | tiktoken 计数 | 仅被死代码 32/88 调用 |
| `_split_page` | 76–91 | 方法 | 单页 token 级切分 | 否（死代码） |
| `split_all_reports` | 94–130 | 方法 | JSON 报告批量分块入口 | **否（死代码）** |
| `_build_page_line_map` | 133–148 | `@staticmethod` | `# Page N` → 行→页码映射 | 是（162、188） |
| `split_markdown_file` | 150–178 | 方法 | 单个 md 分块（小块） | 是（235） |
| `split_markdown_pages` | 180–196 | 方法 | 单个 md 聚合成整页文本（PDR） | 是（246） |
| `split_markdown_reports` | 198–252 | 方法 | md 批量分块 + 整页 + metainfo | 是（`src/finproof/pipeline.py:182`） |

## 2. 关键类与函数详解

### 2.1 `TextSplitter`（第 11–252 行）

无 `__init__`、无实例属性，所有方法可直接以实例调用；`src/finproof/pipeline.py:178` 每次 `chunk_reports`（174–186）都新建一个实例（无成本）。

#### 2.2 已废弃支线：`split_all_reports` / `_split_report` / `_split_page` / `_get_serialized_tables_by_page`

这 4 个方法互相调用形成**闭环**（唯一的入口 `split_all_reports` 全仓库无调用者），整体是死代码：

```
split_all_reports(94) ──► _split_report(37) ──┬─► _get_serialized_tables_by_page(12)
                                              └─► _split_page(76) ──► count_tokens(69)
```

`split_all_reports(all_report_dir: Path, output_dir: Path, serialized_tables_dir: Optional[Path] = None)`（94–130）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `all_report_dir` | — | 待分块 JSON 报告目录（`glob("*.json")`，105） |
| `output_dir` | — | 输出目录，`mkdir(parents=True, exist_ok=True)`（123） |
| `serialized_tables_dir` | `None` | 序列化表格目录；非空时按**同名文件**匹配（112） |

关键实现要点：

- `src/finproof/chunking/splitter.py:105` 只取顶层 `*.json`，不递归。
- `src/finproof/chunking/splitter.py:112` 用 `serialized_tables_dir / report_path.name`（同名匹配）定位表格文件；
  `src/finproof/chunking/splitter.py:113–114` 文件不存在时**只 print 警告**，而 `serialized_tables_path` 仍是非 `None` 的无效路径，
  随后 121 行照旧传进 `_split_report` → `src/finproof/chunking/splitter.py:45` `open()` 抛 `FileNotFoundError`（**疑似缺陷**）。
- `src/finproof/chunking/splitter.py:121` 分块结果原地写回 `report_data` 后整体 `json.dump(..., indent=2, ensure_ascii=False)`（127），
  输出文件名 = 输入文件名（126），即 `chunked_reports/{报告名}.json` 的**历史写法**（与实际活路径 236 行的 `md_path.stem + ".json"` 等价）。
- `src/finproof/chunking/splitter.py:130` 统计的是「被遍历的文件数」而非成功数，`print` 而非 `_log`（本模块全文件无 `logging`）。

`_split_report(file_content, serialized_tables_report_path=None)`（37–67）实现要点：

- `src/finproof/chunking/splitter.py:43–47` 仅当路径非 `None` 时才 `json.load` 并调 `_get_serialized_tables_by_page(parsed_report.get('tables', []))`。
- `src/finproof/chunking/splitter.py:49` 遍历 `file_content['content']['pages']`（依赖 `03_merged_reports` 那种 `content.pages` 结构，非 md 路径的 `chunks`）。
- `src/finproof/chunking/splitter.py:51–56` 先 `_split_page(page)`，再给每个 chunk 打 `id`（从 0 自增）与 `type='content'`。
- `src/finproof/chunking/splitter.py:59–64` 页内表格块**追加在正文 chunk 之后**，`type='serialized_table'`、共用一个自增 `chunk_id`；
  表格块字段只有 `page` / `text` / `table_id` / `length_tokens`（28–33），**没有 `lines`**，与 content chunk 的结构不一致
  （下游 `src/finproof/indexing/ingestion.py:58` `chunk.get("lines")` 会拿到 `None`）。
- `src/finproof/chunking/splitter.py:66` 结果写进 `file_content['content']['chunks']` 并返回**同一个 dict**（原地修改入参）。

`_get_serialized_tables_by_page(tables)`（12–35）实现要点：

- `src/finproof/chunking/splitter.py:16–17` 只跳过缺 `'serialized'` 键的表；`src/finproof/chunking/splitter.py:19` 直接取 `table['page']`，缺 `page` 键即 `KeyError`。
- `src/finproof/chunking/splitter.py:23–26` 把 `table["serialized"]["information_blocks"]` 里每个 block 的 `information_block` 用 `\n` 拼成表格文本。
- `src/finproof/chunking/splitter.py:32` 用 `count_tokens` 记录 `length_tokens`（按 token，注意与活路径不同）。

`_split_page(page, chunk_size=300, chunk_overlap=50)`（76–91）实现要点：

- `src/finproof/chunking/splitter.py:78–82` `RecursiveCharacterTextSplitter.from_tiktoken_encoder(model_name="gpt-4o", chunk_size=300, chunk_overlap=50)`
  —— 这是**唯一**真正按 token 切分的地方，默认阈值 300 / 重叠 50，但该方法是死代码。
- `src/finproof/chunking/splitter.py:83` `split_text(page['text'])`，`page['text']` 缺失即 `KeyError`。
- `src/finproof/chunking/splitter.py:86–90` 每个 chunk 记 `page`（87）/ `length_tokens`（88，再调 `count_tokens`）/ `text`（89）；一次切分同时用了 splitter 内部计数与外部 `count_tokens` 两遍编码。

#### 2.3 现行支线：`split_markdown_reports` → `split_markdown_file` + `split_markdown_pages`

`split_markdown_reports(all_md_dir: Path, output_dir: Path, chunk_size: int = 30, chunk_overlap: int = 5, subset_csv: Path = None)`（198–252）

| 参数 | 默认值 | 用途 |
|---|---|---|
| `all_md_dir` | — | 输入 `*.md` 目录（`glob("*.md")`，232，不递归） |
| `output_dir` | — | 输出目录，`mkdir(parents=True, exist_ok=True)`（233） |
| `chunk_size` | `30` | 每个分块的最大**行数** |
| `chunk_overlap` | `5` | 分块重叠**行数** |
| `subset_csv` | `None` | 元数据表；非 `None` 且文件存在时建 `file2company` / `file2sha1` |

关键实现要点：

- `src/finproof/chunking/splitter.py:210` `if subset_csv is not None and os.path.exists(subset_csv)`——**路径不存在时静默跳过**，之后所有 metainfo 退化为空串，不报错。
- `src/finproof/chunking/splitter.py:212–216` 先试 `encoding='utf-8'`，捕 `UnicodeDecodeError` 后打印警告改用 `gbk`。
- `src/finproof/chunking/splitter.py:218–223` 主键列优先用 `file_name`：`os.path.splitext(str(row['file_name']))[0]` 去扩展名作键；
  `src/finproof/chunking/splitter.py:222` `if 'sha1' in row` 依赖 `DataFrame.iterrows()` 返回的 Series 其 **index 恰为列名** 这一实现细节
  （在 pandas 2.2.3 + 真实 `subset.csv` 上实测 sha1 列全部填充成功；语义上更稳的写法是 `'sha1' in df.columns`）。
- `src/finproof/chunking/splitter.py:224–228` 无 `file_name` 列时退回用 `sha1` 作键（`file2company[sha1] = company_name`），此时 `metainfo.file_name` 仍是 md 名。
- `src/finproof/chunking/splitter.py:221` / `227` 直接取 `row['company_name']`，**未校验该列存在**；230 行的 `ValueError` 只覆盖 `file_name` 与 `sha1` 都缺的情况，缺 `company_name` 会抛裸 `KeyError`。
- `src/finproof/chunking/splitter.py:235` 每个文件调一次 `split_markdown_file(md_path, chunk_size, chunk_overlap)`；`src/finproof/chunking/splitter.py:236` 输出文件名 = `md_path.stem + ".json"`。
- `src/finproof/chunking/splitter.py:239–240` 用 `md_path.stem` 查映射，与 220 行的去扩展名键对齐（pdf stem == md stem）。
- `src/finproof/chunking/splitter.py:241–242` `metainfo` 固定三字段 `{"sha1", "company_name", "file_name"}`，其中 `file_name` 是 **md 文件名带扩展名**（`md_path.name`）。
- `src/finproof/chunking/splitter.py:243–248` **PDR 整页落盘**：`pages = [{**page, "sha1": sha1, "file_name": md_path.name} for page in self.split_markdown_pages(md_path) if page["text"].strip()]`——
  给每一页补上来源 `sha1`/`file_name`（同一公司多份报告都从第 1 页开始，只按页码会串号），并丢掉纯空白页。
- `src/finproof/chunking/splitter.py:250` 落盘 `json.dump({"metainfo": metainfo, "content": {"chunks": chunks, "pages": pages}}, ensure_ascii=False, indent=2)`；
  251–252 用 `print` 报进度。**`content` 现在同时有 `chunks` 与 `pages` 两个键**（PDR 之前只有 `chunks`）。
- 传入 `chunk_size` / `chunk_overlap` 时原样转给 235 行的 `split_markdown_file`；但 `src/finproof/pipeline.py:182–186` **没有传**，所以线上实际用默认 30 / 5。

`split_markdown_pages(self, md_path: Path) -> List[Dict]`（180–196，PDR 新增）

- **作用**：把一份 markdown 按 `# Page N` 标记聚合成整页文本，供父文档检索在命中 chunk 后换回所属整页。
- **输入**：markdown 路径；**输出**：`[{"page": N, "text": 该页正文}]`，按页码升序（`src/finproof/chunking/splitter.py:196`）。
- **关键实现要点**：
  - `src/finproof/chunking/splitter.py:186–187` `f.readlines()` 全量读入（与 `split_markdown_file` 一样不流式）。
  - `src/finproof/chunking/splitter.py:188` 复用 `_build_page_line_map(lines)`——**与分块用的是同一套页码映射**，因此页号与 chunk 的 `page` 语义一致（都来自 `# Page N`）。
  - `src/finproof/chunking/splitter.py:189–190` `if not page_of_line: return []`——“整份文件没有页码标记”时返回**空列表**，
    调用方（`split_markdown_reports`）因此写出 `"pages": []`，检索侧 `find_parent_page` 拿到空列表后返回 `None`，PDR 安全退化为返回小块。
  - `src/finproof/chunking/splitter.py:191` `grouped: Dict[int, List[str]]` 按页累积行；`src/finproof/chunking/splitter.py:193–194` 用与映射表同一条正则
    `^#\s*Page\s+\d+` 判断并 `continue`——**页码标记行本身不计入正文**。
  - `src/finproof/chunking/splitter.py:195` `grouped.setdefault(page, []).append(line)`：首个标记之前的行由 `_build_page_line_map` 归到第一页，故不会丢。
  - `src/finproof/chunking/splitter.py:196` 只输出 `{"page", "text"}` 两个键；`sha1` / `file_name` 由调用方 `243–248` 手动补（因为本方法拿不到 metainfo）。
  - **不写盘**：本方法纯计算，落盘统一在 `split_markdown_reports:250`。

`split_markdown_file(md_path, chunk_size=30, chunk_overlap=5)`（150–178）实现要点：

- `src/finproof/chunking/splitter.py:160` `f.readlines()` 全量读入内存（不流式）。
- `src/finproof/chunking/splitter.py:162` `page_of_line = self._build_page_line_map(lines)`；`src/finproof/chunking/splitter.py:171`
  `page = page_of_line[start] if page_of_line is not None else start_line`
  —— **无 `# Page N` 标记时 `page` 字段回落成 markdown 行号**，1-based，可能远大于真实页数。
- `src/finproof/chunking/splitter.py:166–177` 滑动窗口：`chunk_size = 30` 行，窗口前进 `i += chunk_size - chunk_overlap` = **25 行**；
  `src/finproof/chunking/splitter.py:168` `end = min(i + chunk_size, total_lines)`，最后一块可能不足 30 行。
- `src/finproof/chunking/splitter.py:172–176` 每个 chunk 三字段：`page`（真实 PDF 页码）/ `lines`（`[start_line, end]`，两端 **1-based 闭区间**）/ `text`。
- **无参数校验**：`chunk_overlap >= chunk_size` 时 `i` 不前进 → 死循环（见 §6）。
- 返回 `[{page, lines, text}]`，无 `length_tokens`（与死支线 86–90 的字段不同）。

`_build_page_line_map(lines)`（133–148，`@staticmethod`）实现要点：

- `src/finproof/chunking/splitter.py:141` 正则 `^#\s*Page\s+(\d+)`（对 `line.strip()` 匹配）——与写入端 `src/finproof/parsing/parsed_merger.py:430`
  的 `# Page {page['page']}` 严格对应；`split_markdown_pages:193` 用的是同一条正则，两处**必须一起改**。
- `src/finproof/chunking/splitter.py:140–144` 逐行推进 `current_page`，`page_of_line` 与 `lines` 等长，元素为该行的 PDF 页码。
- `src/finproof/chunking/splitter.py:145–146` 整份文件**一个标记都没有**（`current_page is None`）才返回 `None`。
- `src/finproof/chunking/splitter.py:147–148` 首个标记之前的行统一归到第一个标记页（`first_page`）；因 145 行已保证至少一个非 `None`，
  147 行的 `, 1)` 兜底实际不可达。

### 2.4 `count_tokens(string, encoding_name="o200k_base")`（69–74）

- `src/finproof/chunking/splitter.py:71` `tiktoken.get_encoding(encoding_name)` → `src/finproof/chunking/splitter.py:72` `encode` → `src/finproof/chunking/splitter.py:73` 取 `len`。
- 默认编码 `o200k_base` 与 `_split_page` 里 `from_tiktoken_encoder(model_name="gpt-4o")` 内部编码一致。
- **活路径（`split_markdown_file` / `split_markdown_pages` / `split_markdown_reports`）完全不调用它**，故线上 `chunked_reports/*.json` 里没有任何 token 字段。
- 传 `None` 或非字符串会直接抛 tiktoken/py 异常，无类型校验。

## 3. 数据流

```
subset.csv ──read_csv(213/216)──► df ──iterrows(219/225)──► file2company / file2sha1
                                                                  │
03_reports_markdown{_ser_tab}/*.md ──glob(232)──┐                 │
                                                ▼                 │
                          split_markdown_reports(198) 循环 234     │
                                                ▼                 ▼
                          split_markdown_file(235→150)      metainfo(241–242)
                              ├─ readlines(160)                    │
                              ├─ _build_page_line_map(162→133) → page_of_line
                              └─ 窗口切分 25 行 → chunks[{page, lines, text}]
                                                │
                          split_markdown_pages(246→180)（PDR）      │
                              ├─ _build_page_line_map(188)
                              └─ 按页聚合 → [{page, text}]（剔除标记行 193–194）
                                                │
                                补 sha1/file_name + 剔空页（243–248）
                                                ▼
                          json.dump(250) → databases{_ser_tab}/chunked_reports/{md_stem}.json
                          {"metainfo":..., "content": {"chunks": [...], "pages": [...]}}
                                                ▼
              src/finproof/indexing/ingestion.py:195 合并 chunks → vector_dbs/{公司}.faiss / bm25_dbs/*.pkl
              src/finproof/indexing/ingestion.py:196 合并 pages  → company_documents/{公司}.json 的 content.pages
                                                ▼
              src/finproof/retrieval/hybrid.py find_parent_page(21) 按 (sha1,page) 取整页（return_parent_pages=True）
```

输出 JSON 结构（`chunked_reports/{报告名}.json`，即 md 的 stem）：

```json
{
  "metainfo": { "sha1": "stock_10001", "company_name": "中芯国际", "file_name": "【财报】中芯国际：中芯国际2024年年度报告.md" },
  "content": {
    "chunks": [ { "page": 1, "lines": [1, 30], "text": "..." } ],
    "pages":  [ { "page": 1, "sha1": "stock_10001", "file_name": "【财报】中芯国际：中芯国际2024年年度报告.md", "text": "整页正文…" } ]
  }
}
```

- 页码字段名是 **`page`**（1-based PDF 页码，来自 `# Page N`），**不是 `page_idx`**；
  0-based 的 `page_index` 只出现在下游提交/评测环节，本模块不产出。
- `content.pages` 是 PDR 新增的整页列表，每项 `{page, sha1, file_name, text}`；`sha1`/`file_name` 冗余存在**每一页**里，
  因为同一公司多份报告页码会重叠，检索侧必须用 `(sha1, page)` 才能唯一定位。实测 `company_documents/中芯国际.json`：377 chunk / 290 页，唯一 `(sha1,page)` 也是 290。
- 无 `length_tokens`、无 `id`、无 `type`（那三个字段只在死支线 28–33 / 53–54 / 61–62 里出现）。
- 死支线若被启用，输出是 `{"metainfo":..., "content": {"pages":[...], "chunks":[{id,type,page,text|table_id,length_tokens}, ...]}}`（66）。

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `tiktoken==0.8.0` | `src/finproof/chunking/splitter.py:3`；`requirements.txt:2` 钉版；仅死支线用到 |
| 第三方库 | `pandas==2.2.3` | `src/finproof/chunking/splitter.py:7`（`read_csv`，213/216）；`requirements.txt:20` 钉版 |
| 第三方库 | `langchain>=1.0.0` / `langchain-text-splitters>=1.0.0` | `src/finproof/chunking/splitter.py:6`；`requirements.txt:22–23` **未钉死小版本**，`RecursiveCharacterTextSplitter.from_tiktoken_encoder` 仅在死支线 |
| 标准库 | `json`(1)、`re`(2，141/193 用)、`pathlib.Path`(4)、`typing.{List,Dict,Optional}`(5，12/37/76/94/133/180/191 用)、`os`(8，210/220/226 用) | 无未使用导入 |
| 项目内模块 | 无 `src.*` 导入（叶子模块） | 被 `src/finproof/pipeline.py:17` 导入 |
| 输入路径 | `all_md_dir`、`subset_csv` | 由 `src/finproof/pipeline.py:30/51` 的 `PipelineConfig` 派生：`debug_data/03_reports_markdown{_ser_tab}`、`data/stock_data/subset.csv` |
| 输出路径 | `output_dir` | `src/finproof/pipeline.py:39` `databases{_ser_tab}/chunked_reports`；后缀 `_ser_tab` 由 `PipelineConfig(serialized=True)`（`src/finproof/pipeline.py:25,28`）决定 |
| 输入文件约定 | markdown 内含 `# Page N` 行 | 由 `src/finproof/parsing/parsed_merger.py:430` 写入；缺失则 `page` 退化为行号、`pages` 为空列表 |
| CLI/配置开关 | 无独立参数 | `chunk_size=30` / `chunk_overlap=5` 目前**无法**从 `main.py` / `pipeline.py` 调整（未透传） |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:17` `from chunking.splitter import TextSplitter`
- `src/finproof/pipeline.py:178` `text_splitter = TextSplitter()`（`Pipeline.chunk_reports`，174–186）
- `src/finproof/pipeline.py:182–186` `split_markdown_reports(all_md_dir=self.paths.reports_markdown_path, output_dir=self.paths.documents_dir, subset_csv=self.paths.subset_path)`
- 内部调用：`src/finproof/chunking/splitter.py:235` → `split_markdown_file`；`src/finproof/chunking/splitter.py:246` → `split_markdown_pages`；
  `src/finproof/chunking/splitter.py:162` / `188` → `_build_page_line_map`；
  `src/finproof/chunking/splitter.py:121` → `_split_report`（死）；`src/finproof/chunking/splitter.py:47` → `_get_serialized_tables_by_page`（死）；
  `src/finproof/chunking/splitter.py:51` → `_split_page`（死）；`src/finproof/chunking/splitter.py:32/88` → `count_tokens`（死）。
- **无其他调用者**：`split_all_reports`（94）全仓库零命中（`src/`、`main.py`、`docs/`、`tests/` 均无）。

下游（它调用谁）：

- `pandas.read_csv`（213、216）、`DataFrame.iterrows`（219、225）
- `tiktoken.get_encoding`（71）；`RecursiveCharacterTextSplitter.from_tiktoken_encoder`（78）、`.split_text`（83）
- `json.load`（46、118）、`json.dump`（127、250）
- `re.match`（141、193）、`Path.glob`（105、232）、`Path.mkdir`（123、233）、`os.path.splitext`（220）、`os.path.exists`（210）
- 产物消费者：`src/finproof/indexing/ingestion.py:51` `report.get("content", {}).get("chunks", [])`，读 `page`(58) / `lines`(59) / `text`(52)；
  `src/finproof/indexing/ingestion.py:77` `report.get("content", {}).get("pages", [])` 读整页（PDR）；`src/finproof/indexing/ingestion.py:34/49/50` 读 `metainfo.company_name` / `sha1` / `file_name`。

## 6. 注意事项 / 坑

- `src/finproof/chunking/splitter.py:94–130`、`37–67`、`12–35`、`76–91` **死代码闭环**：`split_all_reports` 无任何调用者，
  连带 `_split_report`、`_split_page`、`_get_serialized_tables_by_page`、以及 `count_tokens` 的全部调用点都不可达。
  「按页分块 + 表格插入」这条能力线上**实际不存在**。
- `src/finproof/chunking/splitter.py:10` **源码与注释不符**：类注释写「支持按页分块、表格插入、token统计等」，
  但活路径按**行**分块、**不插表格**、**不统计 token**（`count_tokens` 仅死代码调用）。
- **`include_serialized_tables` 参数已不在源码中**：源码里 grep 零命中，仅作为历史参数残留在文档 `docs/pipeline_analysis_report.md`（§6.4）与 `docs/src/README.md`。
  现行对应物是 `split_all_reports` 的 `serialized_tables_dir`（94）与 `_split_report` 的 `serialized_tables_report_path`（37）。
  即使把 `include_serialized_tables=True` 传给 `split_markdown_reports`，也只会被 `**kwargs` 语义之外的多余实参 `TypeError` 拒绝——
  **活路径没有任何表格插入开关**。
- `src/finproof/chunking/splitter.py:112–114` **疑似缺陷**：表格文件不存在只打印警告，仍把无效路径传给 `_split_report`，
  在 `src/finproof/chunking/splitter.py:45` `open()` 处抛 `FileNotFoundError`（应为「找不到就置 `None` 跳过」）。
- `src/finproof/chunking/splitter.py:113` 只做 `print` 警告不置空，是上一条的根因。
- `src/finproof/chunking/splitter.py:177` **疑似缺陷**：`i += chunk_size - chunk_overlap`，若调用方传 `chunk_overlap >= chunk_size` → 死循环；
  方法内无任何参数校验（`split_markdown_reports:235` 也不校验）。
- `src/finproof/chunking/splitter.py:171` **语义坑**：无 `# Page N` 标记时 `page` 被赋成 **markdown 行号**，
  字段名却叫 `page`；`src/finproof/indexing/ingestion.py:58` 原样透传后，`src/finproof/qa/processor.py:107` 记 `page_index = page`、`:449` 提交时再 `-1`，会得到离谱页码。
  注意 PDR 的 `split_markdown_pages:189–190` 在这种文件上返回 `[]`，**不会**产生错误的整页——两条路径对「无标记文件」的处理不一致，属已知取舍。
- `src/finproof/chunking/splitter.py:19` `table['page']` 无保护（16 行只判 `'serialized'`），缺 `page` 键即 `KeyError`。
- `src/finproof/chunking/splitter.py:59–64` 表格 chunk 结构缺 `lines`，与 content chunk 不一致；
  且插在页内正文 chunk **之后**，丢失表格在页内的原始位置。
- `src/finproof/chunking/splitter.py:222` `if 'sha1' in row` 依赖 `iterrows()` 的 Series index == 列名；当前 pandas 下取值正确（已实测），
  但语义脆弱，应写 `'sha1' in df.columns`。
- `src/finproof/chunking/splitter.py:221/227` `row['company_name']` 未校验列存在；230 行的友好报错不覆盖这种情况（抛裸 `KeyError`）。
- `src/finproof/chunking/splitter.py:210` `subset_csv` 路径不存在时**静默**跳过元数据，产出 `sha1=""` / `company_name=""` 的 JSON，
  下游 `src/finproof/indexing/ingestion.py:34` 会按空公司名分组。
- `src/finproof/chunking/splitter.py:243–248` **PDR 的字段契约**：`pages` 每页都带 `sha1`/`file_name`，且 `if page["text"].strip()` 丢掉空白页；
  这意味着 `pages` 条数一般小于 `chunks` 条数（实测中芯国际 290 页 / 377 chunk），**不要用页数去校验 chunk 数**。
  另外 `md_path.name` 是带扩展名的文件名，与 `metainfo.file_name` 同值。
- `src/finproof/chunking/splitter.py:190` **无标记即空页表**：`split_markdown_pages` 返回 `[]` 时 `content.pages` 为空，
  检索侧 `find_parent_page` 只能返回 `None`，`return_parent_pages=True` 会静默退回小块——不报错，但也没有整页。
- `src/finproof/chunking/splitter.py:193` **标记行剔除与映射表共用一条正则**：若有人改了 `141` 行的正则而漏改 `193` 行，
  页码标记行就会混进整页正文（或反之），两处必须同步修改。
- `src/finproof/chunking/splitter.py:95–103` docstring 称「对每个报告进行文本分块」，但实际是**原地修改**输入 dict（66）并另写文件（126）。
- `src/finproof/chunking/splitter.py:105/232` 均只 glob 顶层，不递归；子目录里的报告会被静默漏掉。
- `src/finproof/chunking/splitter.py:130/251/252` 全部用 `print`（本模块未引入 `logging`），无法被 `src/finproof/pipeline.py` 的日志体系收敛。
- `src/finproof/chunking/splitter.py:150/198` `chunk_size` / `chunk_overlap` 虽可传参，但 `src/finproof/pipeline.py:182–186` 未透传，
  线上锁死 30 行 / 5 行重叠；改分块粒度必须改源码。
- `src/finproof/chunking/splitter.py:88` 与 `src/finproof/chunking/splitter.py:32` 的 `length_tokens` 只存在于死支线，
  消费方 `src/finproof/indexing/ingestion.py:51–59` 也未读取该字段——**不要假设 `chunked_reports/*.json` 里有 token 统计**。

## 7. 最小使用示例

直接对一批 md 分块（不依赖 pipeline）：

```python
from pathlib import Path
from finproof.chunking.splitter import TextSplitter

ts = TextSplitter()
ts.split_markdown_reports(
    all_md_dir=Path("debug_data/03_reports_markdown"),
    output_dir=Path("databases/chunked_reports"),
    subset_csv=Path("data/stock_data/subset.csv"),   # 补 sha1 / company_name
)
# → databases/chunked_reports/【财报】中芯国际：中芯国际2024年年度报告.json
#    content = {"chunks": [...], "pages": [{page, sha1, file_name, text}, ...]}
```

单文件 + 自定义粒度（注意 `chunk_overlap < chunk_size`，否则 177 行死循环）：

```python
chunks = ts.split_markdown_file(
    Path("debug_data/03_reports_markdown/xxx.md"), chunk_size=30, chunk_overlap=5
)
print(chunks[0])   # {'page': 1, 'lines': [1, 30], 'text': '...'}

pages = ts.split_markdown_pages(Path("debug_data/03_reports_markdown/xxx.md"))
print(pages[0])    # {'page': 1, 'text': '整页正文…'}（无 # Page N 标记时是 []）
```

常规入口（含上游 markdown 生成）：

```bash
python main.py parse-pdfs                 # 解析 PDF → 01_parsed_reports
python main.py process-reports            # 步骤0 出 markdown，步骤1 调 chunk_reports → databases/chunked_reports
python main.py process-reports --config ser_tab   # 走 databases_ser_tab / 03_reports_markdown_ser_tab
python main.py process-reports --force    # 输入指纹未变时强制重建
```

`main.py` 没有 `chunk-reports` 子命令，分块只能通过 `process-reports` 触发（`src/finproof/cli.py:107` `process_reports`
→ `src/finproof/pipeline.py:394` `process_parsed_reports` → `src/finproof/pipeline.py:430` `self.chunk_reports()`）。

对应调度代码：`src/finproof/pipeline.py:174` `chunk_reports` → `src/finproof/pipeline.py:182` `split_markdown_reports`。
