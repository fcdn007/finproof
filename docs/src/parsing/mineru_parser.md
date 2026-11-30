# mineru_parser.py 分析报告

> 面向：需要理解「本地 PDF → MinerU 云端 → 合并 full.md」这一段、并要排查上传/轮询/分片/归位问题的开发者。
> 覆盖：`src/finproof/parsing/mineru_parser.py`（385 行），即解析层「路径 B」（MinerU 精准解析 API 客户端，本地文件上传版）。
> 最后更新：2026-11-30

## 0. 一句话定位

不再依赖阿里云 OSS，直接把本地 PDF 通过「批量申请上传链接 → PUT 上传到 MinerU 自己的存储 → 轮询批量结果 → 下载 `full_zip_url` 解压取 `full.md`」的 MinerU v4 接口转成 markdown，超过 200 页的文档先用 PyPDF2 本地按页拆分再按序合并；合并时会用 `content_list.json` 的 `page_idx` 给每段补上 `# Page N` 页码标记（`full.md` 自身不带页码）。

```
data/stock_data/pdf_reports/*.pdf
          │
          ├─ check_credentials (77–95)                   ← 可选只读预检（src/finproof/pipeline.py:359），不消耗配额
          ▼
   parse_pdf (320–375)
     ├─ get_page_count (113–115)                    ← PyPDF2 读页数
     ├─ 页数 > MAX_PAGES_PER_TASK(200) ─► _split_pdf_by_pages (118–137) → tmp_dir/{stem}.p{a}-{b}.pdf
     │                                     否则 upload_paths = [pdf_path] (337)
     ├─ data_ids = f'{run_id}-{i:03d}'  (343–344，run_id = uuid4().hex[:8])
     ├─ apply_upload_urls (140–164)  POST {API_BASE}/file-urls/batch ─► batch_id + file_urls
     ├─ upload_file (167–173)        PUT file_urls[i]（不带 Content-Type）
     ├─ wait_for_batch (176–199)     GET  {API_BASE}/extract-results/batch/{batch_id}（5s 轮询，3600s 超时）
     ├─ _ordered_results (235–242)   按 data_id（缺失则回退 file_name）归位
     ├─ download_and_extract (220–232) × N   下载 full_zip_url → unzip_file (202–217)
     │                                       取 {extract_dir}/full.md
     ├─ _page_blocks_from_content_list (255–278) → _inject_page_markers (281–317)
     │     用 content_list.json 的 page_idx 补 `# Page N`；偏移由 _page_offset_from_name (245–252) 按分片名给出
     └─ '\n\n'.join(md_parts) → MINERU_OUTPUT_DIR/{batch_id}.md  (369–370)
          ▼
   src/finproof/pipeline.py:163 取得路径后 shutil.move（src/finproof/pipeline.py:171）→ debug_data/03_reports_markdown/{pdf_stem}.md
```

## 1. 模块职责

- **是什么**：MinerU v4「批量文件上传解析」接口的薄封装。负责鉴权头构造、统一响应校验（`{code,msg,data}`）、上传链接申请、文件 PUT、结果轮询、zip 下载解压、多分片结果按 `data_id` 归位、用 `content_list.json` 补页码标记并按页序合并 `full.md`，以及所有 MinerU 产物的落盘。
- **不是什么**：不做 Docling 本地解析（那是 `src/finproof/parsing/docling_parser.py`，路径 A）；不做 markdown 规整/清洗（`src/finproof/parsing/parsed_merger.py`）；不做分块与向量化（`src/finproof/chunking/splitter.py`、`src/finproof/indexing/ingestion.py`）；**不再有任何阿里云 OSS 代码**（`OSS_PDF_PREFIX`、`build_pdf_url` 已从仓库删除，`src/` 内全仓库 grep 无残留）；不做 markdown 到 `03_reports_markdown` 的搬运（搬运在 `src/finproof/pipeline.py:171`）。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `api_key` | 31 | 模块级常量 | 从 `.env` 读 `MINERU_API_KEY`，模块导入时求值 |
| `API_BASE` | 33 | 常量 | `https://mineru.net/api/v4` |
| `MAX_PAGES_PER_TASK` | 36 | 常量 | 单文件页数上限 **200**（实测官方上限，超限报 `number of pages exceeds limit (200 pages)`） |
| `MAX_FILES_PER_BATCH` | 37 | 常量 | 单次批量文件数上限 200 |
| `MODEL_VERSION` / `IS_OCR` / `ENABLE_FORMULA` / `ENABLE_TABLE` / `LANGUAGE` | 39 / 41 / 42 / 43 / 44 | 常量 | 解析参数：`'pipeline'` / `False` / `False` / `True` / `'ch'` |
| `POLL_INTERVAL_SECONDS` / `POLL_TIMEOUT_SECONDS` | 46 / 47 | 常量 | 轮询间隔 5s / 总超时 3600s |
| `MINERU_OUTPUT_DIR` | 49 | 常量 | 产物目录，硬编码为 `<repo>/data/stock_data/mineru_outputs` |
| `_auth_header` | 52–58 | 模块级函数 | 构造 `Authorization: Bearer` 头，可选加 `Content-Type: application/json` |
| `CREDENTIAL_ERROR_CODES` | 62 | 常量 | 凭证失效错误码元组 `('A0202', 'A0211')`（61 行注释：无效 token / token 已过期） |
| `_is_credential_error` | 65–67 | 模块级函数 | HTTP 401/403 或 `code` 命中错误码元组即判定为凭证问题 |
| `_credential_error_message` | 70–74 | 模块级函数 | 拼装「凭证已失效/过期…请更新 .env 中的 MINERU_API_KEY」文案 |
| `check_credentials` | 77–95 | 模块级函数 | 只读探针预检 key 是否可用；有效返回 `True`，失效抛 `RuntimeError` |
| `_check_response` | 98–110 | 模块级函数 | 先判凭证错误，再校验 HTTP 200 且 `code == 0`，返回 `data` |
| `get_page_count` | 113–115 | 模块级函数 | PyPDF2 读本地 PDF 页数 |
| `_split_pdf_by_pages` | 118–137 | 模块级函数 | 超限 PDF 按页切成临时分片 |
| `apply_upload_urls` | 140–164 | 模块级函数 | `POST /file-urls/batch`，返回 `(batch_id, urls)` |
| `upload_file` | 167–173 | 模块级函数 | `PUT` 本地文件到上传链接 |
| `wait_for_batch` | 176–199 | 模块级函数 | 轮询批量结果直到全 `done` 或出现 `failed` |
| `unzip_file` | 202–217 | 模块级函数 | 解压 zip 到同名目录 |
| `download_and_extract` | 220–232 | 模块级函数 | 流式下载 `full_zip_url` 并解压 |
| `_ordered_results` | 235–242 | 模块级函数 | 结果按提交顺序归位 |
| `_page_offset_from_name` | 245–252 | 模块级函数 | 从分片名 `{stem}.p{start}-{end}.pdf` 解析页码偏移（start-1） |
| `_page_blocks_from_content_list` | 255–278 | 模块级函数 | 读 `*_content_list.json`，返回 `[(1-based 页码, 文本块)]` |
| `_inject_page_markers` | 281–317 | 模块级函数 | 在 markdown 里插入 `# Page N`（只插入，不改原文） |
| `parse_pdf` | 320–375 | 模块级函数 | **唯一对外主入口**：全流程编排，返回合并后的 md 路径 |

## 2. 关键类与函数详解

### 2.1 `_auth_header(with_json=False)`（第 52–58 行）

- **作用**：统一生成请求头，顺带做「未配置 key」的快速失败。
- **输入**：`with_json`（是否需要 JSON 请求体头）。**输出**：`dict` 头。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:53–54` `if not api_key:` 直接抛 `RuntimeError('未配置 MINERU_API_KEY，请在项目根目录的 .env 中添加该键')`。
  - `src/finproof/parsing/mineru_parser.py:55` 固定 `{'Authorization': f'Bearer {api_key}'}`。
  - `src/finproof/parsing/mineru_parser.py:56–57` 仅当 `with_json=True` 才加 `Content-Type: application/json`。
  - 该函数**只用于 MinerU 的 API**；上传用的签名 URL 不能带 `Authorization`，所以 `upload_file` 不调用它（正确）。
- **抛出的异常**：`RuntimeError`（key 缺失）。

### 2.2 凭证预检：`CREDENTIAL_ERROR_CODES` / `_is_credential_error` / `_credential_error_message` / `check_credentials`（第 62–95 行）

- **作用**：在真正上传前用一次**只读**请求确认 `MINERU_API_KEY` 仍然有效，避免跑完整条上传 + 轮询链路后才发现 401，白耗带宽又拿不到结果。
- **输入**：`check_credentials(timeout=30)` 的超时秒数。**输出**：`True`（有效）；未配置或失效直接抛 `RuntimeError`。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:62` `CREDENTIAL_ERROR_CODES = ('A0202', 'A0211')`——A0202 无效 token、A0211 token 已过期（见 `src/finproof/parsing/mineru_parser.py:61` 注释）。
  - `src/finproof/parsing/mineru_parser.py:65–67` `_is_credential_error(res, payload)` 判定式：`res.status_code in (401, 403) or payload.get('code') in CREDENTIAL_ERROR_CODES`——HTTP 层与业务码层任一命中即算凭证问题。
  - `src/finproof/parsing/mineru_parser.py:70–74` `_credential_error_message(res, payload)` 统一文案：带出 `HTTP {status}`、`code`、`msg`，并以「请更新项目根目录 .env 中的 MINERU_API_KEY 后重试」收尾。
  - `src/finproof/parsing/mineru_parser.py:82–83` 未配置 key 时**先于网络请求**抛 `RuntimeError`，不发无意义的请求。
  - `src/finproof/parsing/mineru_parser.py:84–88` 探针地址 `GET {API_BASE}/extract-results/batch/credential-probe`（`headers=_auth_header()`、`timeout=30`）：故意指向一个**不存在的 batch_id**，只为触发鉴权校验，**不消耗解析配额**。
  - `src/finproof/parsing/mineru_parser.py:89–92` 响应不是 JSON（如网关返回 HTML）时抛「凭证校验失败：…响应不是 JSON」，只截前 200 字符。
  - `src/finproof/parsing/mineru_parser.py:93–95` 命中凭证错误即抛；否则返回 `True`。⚠️ **探针返回 200 且业务码为 `-60012 task not found or expire` 属正常结果**——说明鉴权已通过、只是 batch 不存在，`check_credentials` 只判 `_is_credential_error`，不会因此报错。
  - 也就是说：该函数只把「401/403 或 A0202/A0211」视为失败（响应必须是 JSON，否则在 89–92 行先报错），但不强断言 `code == 0`——`-60012 task not found or expire` 这类业务码会被当作「探针正常返回」。
- **调用点**：`src/finproof/pipeline.py:359` `parse_pdf_reports_mineru` 在批量解析前调用一次；`parse_pdf`（320）**自身不调用**，单文件入口不会自动预检。
- **抛出的异常**：`RuntimeError`（未配置 / 非 JSON / 凭证失效）、`requests` 网络异常。

### 2.3 `_check_response(res, action)`（第 98–110 行）

- **作用**：把 MinerU 统一响应 `{code, msg, data}` 收敛成 `data`，失败即抛错。
- **输入**：`requests.Response`、`action`（用于错误文案的动作名）。**输出**：`data`（dict）。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:100–103` `res.json()` 失败（`ValueError`）→ `RuntimeError`，只截取响应前 200 字符，避免把 HTML 错误页刷屏。
  - `src/finproof/parsing/mineru_parser.py:104–105` **先判凭证错误**：`_is_credential_error` 命中即抛 `_credential_error_message`，报错文案直接指向「更新 .env 中的 MINERU_API_KEY」，不会被后面含糊的 `code != 0` 分支吞掉。
  - `src/finproof/parsing/mineru_parser.py:106` 通用判定条件是 **`res.status_code != 200 or payload.get('code') != 0`**，两者任一不满足即失败。
  - `src/finproof/parsing/mineru_parser.py:110` `return payload.get('data') or {}`——`data` 为 `null` 时归一成空 dict，调用方不必判空。
- **抛出的异常**：`RuntimeError`。

### 2.4 `get_page_count(pdf_path)`（第 113–115 行）

- **作用**：本地读页数，只用于「是否需要拆分」的决策。
- **输入**：pdf 路径。**输出**：`int`。
- **关键实现要点**：`src/finproof/parsing/mineru_parser.py:115` `len(PdfReader(str(pdf_path)).pages)`——全量解析 xref，不做懒加载。
- **抛出的异常**：PyPDF2 对损坏/加密 PDF 会抛 `PdfReadError`/`FileNotDecryptedError`，此处**未捕获**。

### 2.5 `_split_pdf_by_pages(pdf_path, pages_per_part=MAX_PAGES_PER_TASK)`（第 118–137 行）

- **作用**：把超过单任务页数上限的 PDF 在本地切成临时分片（上传接口不支持 `page_ranges`，见 `src/finproof/parsing/mineru_parser.py:121` 注释）。
- **输入**：pdf 路径、每片页数（默认 200）。**输出**：`(tmp_dir, [分片路径...])`，分片按页码升序。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:126` `tempfile.mkdtemp(prefix='mineru_split_')`——落在系统临时目录，调用方负责清理。
  - `src/finproof/parsing/mineru_parser.py:128–129` `range(0, len(reader.pages), pages_per_part)` + `end = min(start + pages_per_part, len(pages))`，最后一片可能不满。
  - `src/finproof/parsing/mineru_parser.py:130–132` 每片新建 `PdfWriter`，逐页 `add_page`。
  - `src/finproof/parsing/mineru_parser.py:133` 分片命名 **`f'{pdf_path.stem}.p{start + 1}-{end}.pdf'`**，页码是 **1-based 闭区间**，例如 `报告.p1-200.pdf`、`报告.p201-400.pdf`（222 页的年报会被切成 `p1-200` + `p201-222` 两片）；这个名字同时会作为上传接口的 `name`，所以天然唯一。
  - `pages_per_part` 参数无外部覆盖点（`src/finproof/parsing/mineru_parser.py:334` 只传 1 个实参）。
- **抛出的异常**：PyPDF2 读/写异常向上抛；`mkdtemp` 失败抛 `OSError`。

### 2.6 `apply_upload_urls(file_names, data_ids=None)`（第 140–164 行）

- **作用**：`POST /api/v4/file-urls/batch` 申请批量上传链接，同时把解析参数（OCR/公式/表格/语言/模型版本）带上去。
- **输入**：文件名列表（**纯文件名**，不是路径）、可选的 `data_ids`。**输出**：`(batch_id, [upload_url, ...])`，顺序与入参一致。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:142–147` 逐项构造 `{'name': name, 'is_ocr': IS_OCR}`，仅当 `data_ids` 为**真值**时才写 `item['data_id'] = data_ids[index]`（空列表等价于不传）。
  - `src/finproof/parsing/mineru_parser.py:149–155` 顶层参数直接取常量：`enable_formula=False`、`enable_table=True`、`language='ch'`、`model_version='pipeline'`、`files=files`。
  - `src/finproof/parsing/mineru_parser.py:156–158` `requests.post(..., headers=_auth_header(with_json=True), json=data, timeout=60)`；`src/finproof/parsing/mineru_parser.py:159` 交给 `_check_response(res, '申请上传链接')` 统一校验（含凭证错误）。
  - `src/finproof/parsing/mineru_parser.py:162–163` 强校验：**`batch_id` 必须非空且 `len(urls) == len(file_names)`**，否则抛错——这是「URL 与文件错位」的第一道防线。
- **抛出的异常**：`RuntimeError`（key 缺失 / 响应码错误 / 凭证失效 / 返回数量不符）、`requests` 网络异常。

### 2.7 `upload_file(upload_url, local_path)`（第 167–173 行）

- **作用**：把一个本地文件 `PUT` 到签名上传链接。
- **输入**：上传 URL、本地路径。**输出**：无（打印 `已上传: {name}`）。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:170` `requests.put(upload_url, data=f, timeout=600)`——**不传 `headers`，因此不带 `Content-Type`，也不带 `Authorization`**，这正是官方要求（见 `src/finproof/parsing/mineru_parser.py:168` 注释）。
  - `src/finproof/parsing/mineru_parser.py:171–172` 只接受 **HTTP 200**，其它状态码抛 `RuntimeError` 并附带响应前 200 字符。
  - `data=f` 传文件对象时 requests 通过 fstat 得到长度并设置 `Content-Length`（不会走 `files=` 的 multipart 分支，因而不会自动加 `Content-Type`）。
- **抛出的异常**：`RuntimeError`、`OSError`（本地文件不可读）、`requests` 异常。

### 2.8 `wait_for_batch(batch_id, expected_count, timeout=POLL_TIMEOUT_SECONDS)`（第 176–199 行）

- **作用**：轮询批量解析结果，直到 `expected_count` 个文件全 `done`，或任一 `failed` 立即抛错，或总超时。
- **输入**：`batch_id`、期望完成数、超时秒数（默认 3600）。**输出**：原始 `extract_result` 列表。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:178` 轮询地址 `f'{API_BASE}/extract-results/batch/{batch_id}'`；`src/finproof/parsing/mineru_parser.py:181` 单次 GET `timeout=60`，每轮都重新构造鉴权头。
  - `src/finproof/parsing/mineru_parser.py:182` 复用 `_check_response(res, '查询批量解析结果')` 校验（含凭证失效判定）；`src/finproof/parsing/mineru_parser.py:183` 结果字段名是 **`extract_result`**（不是 `data`），已由 `_check_response` 剥掉外层。
  - `src/finproof/parsing/mineru_parser.py:185–188` **失败优先**：只要有一个 `state == 'failed'`，立刻把 `file_name: err_msg` 拼成一句抛 `RuntimeError`，不等其它文件。
  - `src/finproof/parsing/mineru_parser.py:190–191` 完成判定是 **`len(done) >= expected_count`**（`>=` 而非 `==`）。
  - `src/finproof/parsing/mineru_parser.py:179` 与 `src/finproof/parsing/mineru_parser.py:194` 用 `deadline` 做总超时；超时抛 `TimeoutError`，并把当前各文件 `state` 列表带进文案。
  - `src/finproof/parsing/mineru_parser.py:198–199` 每轮打印进度后 `time.sleep(POLL_INTERVAL_SECONDS)`——日志略吵，但便于观察长任务。
- **抛出的异常**：`RuntimeError`（解析失败 / 凭证失效）、`TimeoutError`（超时）、`requests` 异常。

### 2.9 `unzip_file(zip_path, extract_dir=None)`（第 202–217 行）

- **作用**：解压 zip 到「去掉 `.zip` 后缀的同名目录」。
- **输入**：zip 路径、可选目标目录。**输出**：`Path`（解压目录）。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:211` `extract_dir = zip_path.with_suffix('')`；`src/finproof/parsing/mineru_parser.py:210` 注释明确记录了历史上的坑：**原 `rstrip('.zip')` 会按字符集误删结尾字符**（例如 `a.piz.zip` 这类名字），改用 `with_suffix` 才是按后缀截断。
  - `src/finproof/parsing/mineru_parser.py:213` `mkdir(parents=True, exist_ok=True)`，允许重复解压覆盖。
  - `src/finproof/parsing/mineru_parser.py:214–215` `zipfile.ZipFile(...).extractall(...)`，**未做 zip-slip（`../` 路径穿越）校验**，仅因来源是 MinerU 官方产物才可接受。
  - `extract_dir` 参数在仓库内**无任何调用方传入**（`src/finproof/parsing/mineru_parser.py:232` 只用默认值），属于预留参数。
- **抛出的异常**：`zipfile.BadZipFile`、`OSError`。

### 2.10 `download_and_extract(zip_url, key)`（第 220–232 行）

- **作用**：流式下载解析结果 zip 落盘后解压。
- **输入**：`full_zip_url`、作为本地文件名的 `key`。**输出**：解压目录 `Path`。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:222–223` 产物固定写进 `MINERU_OUTPUT_DIR / f'{key}.zip'`；`parse_pdf` 传的 key 是 `f'{batch_id}_{index:03d}'`（`src/finproof/parsing/mineru_parser.py:359`），因此同一批次的分片各自独立。
  - `src/finproof/parsing/mineru_parser.py:225–230` `stream=True` + `iter_content(8192)`，先 `raise_for_status()` 再写盘；写入用 `'wb'` 截断，重跑不会残留半包。
  - `src/finproof/parsing/mineru_parser.py:232` 直接返回 `unzip_file(local_zip)` 的结果（默认同名目录）。
  - 下载 URL 是预签名地址，**不需要 `Authorization`**，与实现一致。
- **抛出的异常**：`requests.HTTPError`（`raise_for_status`）、`requests` 网络异常、下游 `BadZipFile`。

### 2.11 `_ordered_results(results, data_ids, upload_paths)`（第 235–242 行）

- **作用**：把批量接口返回的顺序（不保证与提交顺序一致）还原成提交顺序，供按页合并。
- **输入**：`results`、提交时的 `data_ids`、本地上传路径列表。**输出**：与 `data_ids` 等长的列表，元素可能为 `None`。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:237–238` 首选按 `data_id` 建索引并归位——这是**主路径**，也是 `data_id` 不能含中文（用十六进制 `run_id` + 三位序号）的原因。
  - `src/finproof/parsing/mineru_parser.py:239–241` 只要有一个槽位为 `None`，就整体**回退**到按 `r.get('file_name')` 与 `p.name` 匹配；回退是「全量替换」而不是「填补空缺」。
  - 归位失败不会被这里发现，交给调用方 `src/finproof/parsing/mineru_parser.py:354` 统一报错。
- **抛出的异常**：无（纯函数）。

### 2.12 `_page_offset_from_name(pdf_path)`（第 245–252 行）

- **作用**：从分片文件名反推该分片在原 PDF 中的页码偏移，供补 `# Page N` 时把「分片内第几页」还原成「原 PDF 第几页」。
- **输入**：分片路径（路径或字符串）。**输出**：`int`，即 `起始页 - 1`；未拆分的整份 PDF 返回 `0`。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:251` `re.search(r'\.p(\d+)-\d+$', Path(pdf_path).stem)`——只认以 `.p{start}-{end}` 结尾的 stem，与 `_split_pdf_by_pages` 的命名规则（`src/finproof/parsing/mineru_parser.py:133`）严格对应。
  - `src/finproof/parsing/mineru_parser.py:252` `return int(match.group(1)) - 1 if match else 0`。第 2 片 `p201-222.pdf` 返回 `200`，于是它页内的第 1 页加上偏移就是原 PDF 第 201 页。
  - 手动改过名的分片匹配不到正则，会**静默返回 0**（页码从 1 重新计），不会报错。
- **抛出的异常**：无。

### 2.13 `_page_blocks_from_content_list(extract_dir)`（第 255–278 行）

- **作用**：从 MinerU 解压目录里读 `*_content_list.json`，取出「内容块 → 所在页」，作为往 `full.md` 插 `# Page N` 的定位依据——因为 `full.md` 本身完全不含页码。
- **输入**：解压目录。**输出**：`[(1-based 页码, 文本块)]`，保持 MinerU 的阅读顺序；没有 json、解析失败或没有有效块时返回 `[]`。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:262–264` `sorted(Path(extract_dir).glob('*_content_list.json'))`，没有候选文件直接返回 `[]`（只取第一个文件）。
  - `src/finproof/parsing/mineru_parser.py:266–268` `json.loads(...read_text(encoding='utf-8'))`，`OSError/ValueError` 一律吞掉返回 `[]`——**容错优先**，不会因为产物缺 json 就让整次解析失败。
  - `src/finproof/parsing/mineru_parser.py:270–277` 逐项过滤：非 dict 跳过；`text = (item.get('text') or '').strip()`，**空文本、或 `page_idx` 不是 int 的块跳过**；`blocks.append((page_idx + 1, text))`——MinerU 的 `page_idx` 是 0-based，这里统一转成 1-based。
  - 表格/公式/图片块的 `text` 常是 MinerU 重新渲染后的 html/latex，**与 `full.md` 里的文本不一定逐字一致**，所以注入时按 `find(text)` 匹配、匹配不到就跳过（见 2.14）。
- **抛出的异常**：无（全部内部捕获）。

### 2.14 `_inject_page_markers(markdown, blocks, page_offset=0)`（第 281–317 行）

- **作用**：把 `# Page N` 行插进 `full.md` 文本，使下游 `text_splitter._build_page_line_map` 能把 chunk 映射到真实 PDF 页码。**只插入、不改写原文**。
- **输入**：markdown 文本、`blocks`（2.13 的输出）、页码偏移（2.12 的输出）。**输出**：新的 markdown 字符串。
- **关键实现要点**：
  - `src/finproof/parsing/mineru_parser.py:287–288` `blocks` 为空时原样返回——**没有块就等于没有页码**，下游只能退回按行号当页码。
  - `src/finproof/parsing/mineru_parser.py:290–302` 第一遍只收集插入点（`[(行首位置, 页码)]`）：`cursor` 单调前进，`markdown.find(text, cursor)` 未命中就跳过（295–296），命中后 `cursor = pos + len(text)`（297）；页码 `page_no += page_offset`（298）；只有页码变化时才记录 `line_start = markdown.rfind('\n', 0, pos) + 1`（300–301），即插在该块所在行的行首。
  - `src/finproof/parsing/mineru_parser.py:304–305` 一个插入点都没收集到（全文匹配不上）就原样返回。
  - `src/finproof/parsing/mineru_parser.py:307–317` 第二遍一次性拼接：按位置切片，`pos = max(pos, previous)`（310）保证不倒退；前一段不以 `\n` 结尾时补 `'\n\n'`（312–313），再插 `f'# Page {page_no}\n\n'`（314）。
  - 匹配不到的块（表格/公式/图片等被重渲染过的）直接跳过，页码顺延补在**下一个能匹配的块**前，所以不会出现「整份没有页码」；但若连续多页都匹配不到，页码会一次跳到后面某页，呈现稀疏。
  - 离线注入测试：去掉插入的 `# Page N` 后与原文逐字符一致（只插入，不删不改）。
- **抛出的异常**：无。

### 2.15 `parse_pdf(pdf_path)`（第 320–375 行）

- **作用**：模块唯一主入口，编排「页数判断 → 拆分 → 申请链接 → 上传 → 轮询 → 归位 → 下载解压 → 补页码标记 → 按序合并」。
- **输入**：本地 PDF 路径（支持 `~` 与相对路径）。**输出**：`Path`，指向 `MINERU_OUTPUT_DIR/{batch_id}.md`。
- **关键实现要点 / 控制流**：
  - `src/finproof/parsing/mineru_parser.py:325` `Path(pdf_path).expanduser().resolve()` 先归一化；`src/finproof/parsing/mineru_parser.py:326–327` 非文件则抛 `FileNotFoundError(f'PDF 不存在: {pdf_path}')`。
  - `src/finproof/parsing/mineru_parser.py:329–330` 打印总页数；`src/finproof/parsing/mineru_parser.py:332–337` `tmp_dir = None`，**`total_pages > MAX_PAGES_PER_TASK`（严格大于，见 333 行）** 才拆分，正好 200 页不拆；不拆时 `upload_paths = [pdf_path]`（337）。
  - `src/finproof/parsing/mineru_parser.py:339–341` 分片数超过 `MAX_FILES_PER_BATCH(200)` 时先清理临时目录再抛 `RuntimeError`。
  - `src/finproof/parsing/mineru_parser.py:343–344` `run_id = uuid.uuid4().hex[:8]`，`data_ids = [f'{run_id}-{index:03d}']`——**纯 ASCII**，满足 `data_id` 不能含中文的限制；`run_id` 每次调用都不同，天然避免批次间产物互撞。
  - `src/finproof/parsing/mineru_parser.py:346` 起进入 `try`；`finally`（373–375）只负责删拆分临时目录，**不影响上传/下载产物**。
  - `src/finproof/parsing/mineru_parser.py:347` 用 `[p.name for p in upload_paths]` 作为上传名；`src/finproof/parsing/mineru_parser.py:349–350` 按 `zip(urls, upload_paths)` 逐个 PUT（顺序与申请时一致）。
  - `src/finproof/parsing/mineru_parser.py:352–353` 轮询后立即归位；`src/finproof/parsing/mineru_parser.py:354–355` **完整性双检**：任一结果为 `None` 或缺 `full_zip_url` 即抛错并回显原始 `results`。
  - `src/finproof/parsing/mineru_parser.py:357–363` 逐片 `download_and_extract(result['full_zip_url'], f'{batch_id}_{index:03d}')`（359），要求 `{extract_dir}/full.md` **必须存在**（361–362 抛错），以 `utf-8` 读入全文（363）。`src/finproof/parsing/mineru_parser.py:366–367` **补页码**：先 `_page_blocks_from_content_list(extract_dir)` 拿到块与页码，再 `_inject_page_markers(text, blocks, _page_offset_from_name(upload_paths[index]))` 把 `# Page N` 插进去，结果才 append 到 `md_parts`——**偏移按分片各自计算**，所以多分片合并后页码仍是连续的 1..N。
  - `src/finproof/parsing/mineru_parser.py:369–370` 合并文件名为 `f'{batch_id}.md'`，内容用 **`'\n\n'.join(md_parts)`** 拼接（分片间空一行），打印后返回。
- **抛出的异常**：`FileNotFoundError`、`RuntimeError`（批量上限 / 结果不完整 / 缺 `full.md`）、`TimeoutError`（轮询超时）、`requests` 与 PyPDF2 的异常。

### 2.16 `__main__` 自测入口（第 378–385 行）

- **作用**：`python -m src.parsing.mineru_parser [pdf]` 直接跑单文件。
- **关键实现要点**：`src/finproof/parsing/mineru_parser.py:379` 在块内 `import sys`；`src/finproof/parsing/mineru_parser.py:381–384` 默认 PDF 硬编码为 `data/stock_data/pdf_reports/【财报】中芯国际：中芯国际2024年年度报告.pdf`（用 `Path(__file__).resolve().parents[2]` 定位仓库根）；`src/finproof/parsing/mineru_parser.py:385` 有参数则用参数。

## 3. 数据流

```
.env ──load_dotenv()(28)──► api_key(31)
                                 │
                                 ├─ check_credentials(77) ── GET .../credential-probe
                                 │      只读预检，不消耗解析配额（调用方 pipeline.py:359）
                                 │      失效 → RuntimeError「凭证已失效/过期…更新 .env」
                                 ▼
pdf_reports/*.pdf ──► parse_pdf(320)
                        │
                        ├─ get_page_count(113) ────► total_pages
                        │                            │
                        │        >200 ──► _split_pdf_by_pages(118) ──► tmp_dir/*.pdf ─┐
                        │        ≤200 ─────────────────────────────────────────────► upload_paths
                        │                                                            │
                        ├─ run_id = uuid4().hex[:8] (343) ──► data_ids=[f'{run_id}-{i:03d}']
                        │                                                            │
                        ▼                                                            ▼
        apply_upload_urls(140) ── POST /file-urls/batch ──► (batch_id, urls)
                        ▼
        upload_file(167) × N ── PUT urls[i]（无 Content-Type）
                        ▼
        wait_for_batch(176) ── GET /extract-results/batch/{batch_id}（5s / 3600s）
                        ▼  extract_result[{state, data_id, file_name, full_zip_url, err_msg}]
        _ordered_results(235) ── by_data_id，缺失则 by file_name ──► ordered
                        ▼
        download_and_extract(220) × N ──► mineru_outputs/{batch_id}_{i:03d}.zip
                                          └─ unzip_file(202) ──► 同名目录/full.md
                        ▼
        _page_blocks_from_content_list(255) → _inject_page_markers(281)
                  按 content_list.json 的 page_idx 插 `# Page N`，偏移由 _page_offset_from_name(245) 给出
                        ▼
        '\n\n'.join(md_parts) ──► mineru_outputs/{batch_id}.md (369–370)
                        ▼
        src/finproof/pipeline.py:163 ──► src/finproof/pipeline.py:171 shutil.move
                        ▼
        debug_data/03_reports_markdown/{pdf_stem}.md
```

## 4. 依赖与配置

| 类别 | 内容 | 说明 |
|---|---|---|
| 第三方库 | `requests==2.32.3` | `src/finproof/parsing/mineru_parser.py:24`；`requirements.txt:6` 钉版 |
| 第三方库 | `PyPDF2==3.0.1` | `src/finproof/parsing/mineru_parser.py:25`（`PdfReader`、`PdfWriter`）；`requirements.txt:19` 钉版。注意 PyPDF2 3.x 已停止演进、官方建议迁移 `pypdf` |
| 第三方库 | `python-dotenv==1.0.1` | `src/finproof/parsing/mineru_parser.py:26`（`load_dotenv`）；`requirements.txt:3` 钉版 |
| 标准库 | `json`(14)、`os`(15)、`re`(16)、`shutil`(17)、`tempfile`(18)、`time`(19)、`uuid`(20)、`zipfile`(21)、`pathlib.Path`(22) | `shutil` 仅用于 `rmtree`；`tempfile` 仅用于拆分目录；`json`/`re` 仅服务于页码补全 |
| 项目内模块 | **无 `src.*` 导入**（本模块自洽），仅被 `src/finproof/pipeline.py:14` 导入 | 见 §5 |
| 环境变量 | `MINERU_API_KEY` | `src/finproof/parsing/mineru_parser.py:31` 在**导入时**求值；`load_dotenv()`(28) 先执行，所以 `.env` 必须早于首次 import 存在 |
| 文件/目录 | `MINERU_OUTPUT_DIR`（49，`<repo>/data/stock_data/mineru_outputs`） | 存放 `{batch_id}_{i:03d}.zip`、同名解压目录、合并后的 `{batch_id}.md` |
| 文件/目录 | 拆分临时目录 | `tempfile.mkdtemp(prefix='mineru_split_')`(126)，`parse_pdf` 的 `finally`(373–375) 删除 |
| 远程接口 | `POST {API_BASE}/file-urls/batch`(157)、上传签名 URL `PUT`(170)、`GET {API_BASE}/extract-results/batch/{batch_id}`(178)、`GET full_zip_url`(224)、凭证探针 `GET {API_BASE}/extract-results/batch/credential-probe`(85) | 全部 `https://mineru.net/api/v4`(33) |
| 模块级常量 | `MAX_PAGES_PER_TASK=200`(36)、`MAX_FILES_PER_BATCH=200`(37)、`MODEL_VERSION='pipeline'`(39)、`IS_OCR=False`(41)、`ENABLE_FORMULA=False`(42)、`ENABLE_TABLE=True`(43)、`LANGUAGE='ch'`(44)、`POLL_INTERVAL_SECONDS=5`(46)、`POLL_TIMEOUT_SECONDS=3600`(47) | 请求超时另在代码内硬编码：API 60s(157/181)、上传 600s(170)、下载 600s(224)、凭证探针 30s(87) |

## 5. 调用关系

上游（谁调用它）：

- `src/finproof/pipeline.py:14` `from src import pdf_mineru`（模块级导入，顺带触发 `load_dotenv()`）。
- `src/finproof/pipeline.py:146–172` `Pipeline.export_reports_to_markdown(file_name)`：先把 `file_name` 相对 `self.paths.pdf_reports_dir` 解析成本地路径（`src/finproof/pipeline.py:153–160`），再 `src/finproof/pipeline.py:163` `md_path = Path(pdf_mineru.parse_pdf(pdf_path))`，最后 `src/finproof/pipeline.py:171` `shutil.move` 到 `reports_markdown_path/{pdf_path.stem}.md`。
- `src/finproof/pipeline.py:332–372` `Pipeline.parse_pdf_reports_mineru(force=False)`（MinerU 批量路径）：解析前先 `src/finproof/pipeline.py:359` `pdf_mineru.check_credentials()` 做只读预检，再对每个待解析 PDF 调 `src/finproof/pipeline.py:366` `pdf_mineru.parse_pdf(pdf_path)`、`src/finproof/pipeline.py:368` `shutil.move` 到 `03_reports_markdown`。
- `src/finproof/cli.py:56–73` `@cli.command('export-markdown')` → `src/finproof/cli.py:73` `pipeline.export_reports_to_markdown(name)`；`src/finproof/cli.py:66` 无参数时遍历 `pdf_reports_dir.glob('*.pdf')`。**这是 `parse_pdf` 经 CLI 的实际调用链**（`docs/pipeline_analysis_report.md` 的「路径 A/B」与 CLI 覆盖表有对应描述）；另一条是上一行的 `parse_pdf_reports_mineru`（由 `src/finproof/cli.py:44` `pipeline.parse_pdf_reports()` 间接进入）。
- `src/finproof/parsing/mineru_parser.py:385` `__main__` 自测直接调 `parse_pdf`。
- 除 `check_credentials`（`src/finproof/pipeline.py:359` 直接调用）外，其余函数（`apply_upload_urls` / `upload_file` / `wait_for_batch` / `unzip_file` / `_ordered_results` / `get_page_count` / `_split_pdf_by_pages` / `_check_response` / `_auth_header` / `_is_credential_error` / `_credential_error_message` / `download_and_extract` / `_page_offset_from_name` / `_page_blocks_from_content_list` / `_inject_page_markers`）**没有模块外调用点**，全部只经 `parse_pdf` 串联。

下游（它调用谁）：

- `requests.post`（`src/finproof/parsing/mineru_parser.py:156`）、`requests.put`（170）、`requests.get`（181、225；凭证探针 84–85）。
- `PyPDF2.PdfReader`（`src/finproof/parsing/mineru_parser.py:115`、125）、`PdfWriter`（130）。
- `pathlib.Path` / `with_suffix` / `read_text` / `write_text`（209、212、363、370）。
- `zipfile.ZipFile.extractall`（215）、`tempfile.mkdtemp`（126）、`shutil.rmtree`（340、375）。
- `time.time` / `time.sleep`（179、194、199）、`uuid.uuid4`（343）、`os.getenv`（31）。

## 6. 注意事项 / 坑

- `src/finproof/parsing/mineru_parser.py:34–35` **注释与实现对不齐（仍是缺陷）**：注释已改为「单文件 ≤ 200 页 / **≤ 200MB** / 单次批量 ≤ 200 个文件」，页数检查在 `src/finproof/parsing/mineru_parser.py:333`，但**没有任何文件大小校验**。一个 100 页、300MB 的 PDF 会走到 `apply_upload_urls` 才在服务端被拒绝（或 `upload_file` 阶段失败），报错点离根因很远。补一个 `pdf_path.stat().st_size` 判断即可。
- ⚠️ **「文档/口口相传写 600 页、实际只有 200 页」**：`src/finproof/parsing/mineru_parser.py:36` 的 `MAX_PAGES_PER_TASK` 是 **200**，超限时服务端返回 `number of pages exceeds limit (200 pages), please split the file and try again`（`src/finproof/parsing/mineru_parser.py:34` 注释把该错误记为 `-60006`）。历史上按「600 页上限」处理时，222 页的年报整份上传**直接失败**；改成按 200 页拆分后（`p1-200.pdf` + `p201-222.pdf`）才成功。凡是看到旧文档写 600 页，一律按 200 页理解，并依赖 `src/finproof/parsing/mineru_parser.py:333` 的自动拆分。
- ⚠️ **MinerU 的 `full.md` 本身不含 `# Page N`**：不补标记时，下游 `text_splitter._build_page_line_map` 只能把 markdown 行号当页码（实测一份年报的 page 范围是 **1–6951** 而不是 1–222，chunk 页码全错）。所以 `parse_pdf` 在合并前会先用 `_page_blocks_from_content_list`（255–278）从 `content_list.json` 取 `page_idx`、再用 `_inject_page_markers`（281–317）插入 `# Page N`，并用 `_page_offset_from_name`（245–252）把分片页码映射回整份 PDF。验证：9 份补过标记的 md 页码区间分别为 **29 / 6 / 5 / 8 / 5 / 12 / 6 / 222 / 22** 页；离线注入测试去掉标记后与原文逐字符一致。
- `src/finproof/parsing/mineru_parser.py:339–341` **潜在缺陷**：`shutil.rmtree(tmp_dir, ignore_errors=True)` 假定此时 `tmp_dir` 一定非 `None`。当前之所以安全，只是因为未拆分时 `upload_paths == [pdf_path]`（337）恒为 1，不可能大于 200；一旦 `MAX_FILES_PER_BATCH` 被调小到 1 以下或将来支持多文件上传，这里会先因 `rmtree(None)` 抛 `TypeError` 而掩盖真正的错误信息。
- `src/finproof/parsing/mineru_parser.py:191` **疑似缺陷（提前收敛）**：完成判定用 `len(done) >= expected_count` 而不是「我提交的这批 `data_id` 全部 done」。批接口若返回了陈旧/多余结果（同一个 `batch_id` 被复用、或返回包含历史条目），会在本批次还有文件在跑时提前返回，随后由 `src/finproof/parsing/mineru_parser.py:354` 的完整性检查兜底抛错——错误信息会变成「结果不完整」而非「轮询提前退出」，定位成本偏高。
- `src/finproof/parsing/mineru_parser.py:354–355` 是最后一道防线，但**它只校验 `full_zip_url` 非空，不校验 `state`**：轮询返回的全部结果理论上都是 `done`（failed 已在 `src/finproof/parsing/mineru_parser.py:185–188` 拦截），因此这个不校验目前无害，但它把「状态正确」这一前提完全外包给了 `wait_for_batch`。
- `src/finproof/parsing/mineru_parser.py:239–241` **回退策略是「全量替换」**：只要有任意一个 `data_id` 匹配不上，就整体改用 `file_name` 匹配。若 MinerU 返回的 `file_name` 与提交的 `name` 存在任何裁剪/重命名（例如对 `报告.p201-400.pdf` 做了处理），回退会静默返回一片 `None`，最终以「结果不完整」的形式暴露。
- `src/finproof/parsing/mineru_parser.py:360` 硬依赖 zip 内布局：**`full.md` 必须在解压根目录**。MinerU 若把 `full.md` 放进子目录（或改名为 `full.md` 之外的名字），会在 `src/finproof/parsing/mineru_parser.py:361–362` 直接抛 `解析产物缺少 full.md`。
- `src/finproof/parsing/mineru_parser.py:214–215` **无 zip-slip 防护**：`extractall` 未过滤 `../` 条目。当前 zip 来源是 MinerU 官方接口，风险可接受，但这是「信任上游」的隐式假设。
- `src/finproof/parsing/mineru_parser.py:202`、`209–211` `unzip_file` 的 `extract_dir` 参数在仓库内无任何调用方使用，属预留/死参数。
- `src/finproof/parsing/mineru_parser.py:31` `api_key` **在模块导入时求值**：若 `.env` 在进程启动后才写入、或 key 被轮换，已 import 的模块不会重新读取，`_auth_header` 会一直用旧值（甚至空值直接抛 `RuntimeError`）。`check_credentials`（77）同样只读模块级 `api_key`，不会帮你重载 `.env`。
- `src/finproof/parsing/mineru_parser.py:49` **产物目录硬编码**：`MINERU_OUTPUT_DIR` 由 `Path(__file__).resolve().parent.parent` 推导，恒为 `<repo>/data/stock_data/mineru_outputs`，**不跟随 `PipelineConfig.root_path`**（`src/finproof/pipeline.py:27`）。默认运行下两者恰好一致（`src/finproof/cli.py:10–16` `_data_root()` 也返回 `<repo>/data/stock_data`），但一旦用别的 `root_path` 构造 `Pipeline`，PDF 会从新目录取、产物却仍落在旧目录——迁移数据目录时会踩。
- **无重试/无断点续传**：`apply_upload_urls`、`upload_file`、`download_and_extract` 都是一次性调用，任何一次网络抖动都会让整批（含已上传成功的分片）作废；`parse_pdf` 也没有「已下载分片复用」逻辑，重跑必然重新上传全部文件。
- **失败残留**：`parse_pdf` 的 `finally`（373–375）只清临时拆分目录，**不清理已经下载的 zip/解压目录**（可能消耗数百 MB）；同时合并 md 只在全部成功后写入（370），所以不会产生半截 markdown。
- `src/finproof/parsing/mineru_parser.py:115` `get_page_count` 对**加密 PDF** 会抛 PyPDF2 异常且未捕获；而 `PdfReader` 解析本身对大文件是 O(全量)，对超大 PDF 会额外吃一次内存/IO。
- `src/finproof/parsing/mineru_parser.py:198` 每 5 秒打印一行进度：3600 秒超时理论上可刷出 700+ 行日志，长任务日志较吵。
- `src/finproof/parsing/mineru_parser.py:359` 下载产物不按 PDF 名隔离，只按 `{batch_id}_{index:03d}`：好处是不会重名，代价是**产物无法从文件名反推来源 PDF**，只能靠 `03_reports_markdown` 里的移动结果。
- `src/finproof/parsing/mineru_parser.py:320` `parse_pdf` **不做凭证预检**：只有 `src/finproof/pipeline.py:359` 的批量入口会先调 `check_credentials`；直接调用 `parse_pdf`（`__main__` 自测或 `export_reports_to_markdown`）时，过期 key 要等到 `apply_upload_urls` 才由 `_check_response`（104–105）抛出凭证错误——文案仍指向 .env，但已经晚了一步，前面的拆分与上传准备都白做。

## 7. 最小使用示例

直接调用主入口（需 `.env` 中有 `MINERU_API_KEY`，需要联网）：

```python
from pathlib import Path
from finproof.parsing.mineru_parser import parse_pdf

md_path = parse_pdf("data/stock_data/pdf_reports/【财报】中芯国际：中芯国际2024年年度报告.pdf")
print(md_path)   # → data/stock_data/mineru_outputs/<batch_id>.md
```

命令行自测（默认 PDF 已硬编码，可传参覆盖）：

```bash
python -m src.parsing.mineru_parser                        # 用 385 行处的默认中芯国际年报
python -m src.parsing.mineru_parser "/abs/path/to/other.pdf"  # 指定 PDF
```

走仓库正式入口（含搬运到 `03_reports_markdown`）：

```bash
python main.py export-markdown                             # 遍历 pdf_reports/*.pdf
python main.py export-markdown '【财报】中芯国际：中芯国际2024年年度报告.pdf'
```

对应调度代码：`src/finproof/cli.py:73` → `src/finproof/pipeline.py:163`（`parse_pdf`）→ `src/finproof/pipeline.py:171`（`shutil.move` 到 `debug_data/03_reports_markdown/{pdf_stem}.md`）。
