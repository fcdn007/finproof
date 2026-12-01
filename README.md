# finproof · 企业级财报智能问答系统

> 仓库：<https://github.com/fcdn007/finproof>　克隆：`git clone https://github.com/fcdn007/finproof.git`

面向 A 股／港股财报与券商研报的检索增强问答系统：把本地 PDF 解析成 Markdown，按公司建混合索引
（BM25 + 向量，RRF 融合），用 LLM 重排后交给「分题型」的 Prompt 生成带页码引用的答案；
在此之上提供 **Agent 自主规划**、**分级记忆**、**方法库（Skill）**、**知识库运维**与**自动化评估**。

- **解析**：MinerU 云端解析（本地 PDF 直传，无需 OSS，>200 页自动本地拆分）；Docling 为可选本地通道
- **检索**：按公司路由到各自的 BM25 / FAISS 库，父页面补全（Small-to-Big），每路召回 60 → RRF 融合 30 → LLM 重排 → Top-10
- **生成**：数值题 / 名称题 / 是非题 / 比值题 / 跨公司对比题分别用不同 Prompt，强制 CoT + 页码引用 + N/A 规则，并有页码幻觉校验
- **Agent**：LangGraph 三层混合智能体（反应式即时响应 / 协调层判模式 / 深思熟虑多步分析），带 7 个知识库工具
- **记忆**：短期窗口（轮次 + token 预算双约束、摘要带 `msg-NNN` 原文编号可回溯）+ 长期记忆（Elasticsearch，自动降级 SQLite FTS5）
- **运维**：Doc2Query 问题扩写、对话知识沉淀、缺失/时效/冲突健康度检查、切片版本 A/B 对比、历史会话提炼方法库
- **评估**：自动构建评估集，持续监控 Hit Rate / MRR / NDCG，可选上报 LangSmith
- **多用户 Auth**：JWT 登录（`/api/v1/auth/*`），前端登录门、后端会话级数据隔离，首个注册用户自动成为管理员

## 数据流

```
pdf_reports/*.pdf
   └─① parse-pdfs        MinerU 云端解析（>200 页自动本地拆分）→ 03_reports_markdown/*.md
   └─② process-reports   分块（页标记）→ company_documents → FAISS 向量库 + BM25 库（按公司）
   └─③ process-questions 混合检索 → RRF 融合 → LLM 重排 → 分题型 Prompt → answers_*.json

叠加能力：doc2query（问题扩写）/ kb-version（切片版本 A/B）/ eval（Hit Rate、MRR）
问答入口：process-questions（固定流水线）/ chat（多轮 + 记忆）/ agent（三层混合）；界面走前后端分离的 Web（FastAPI + Next.js，见下文）
```

## 目录结构

```
finproof/
├── backend/                    # FastAPI 后端（SSE 流式 + JWT 多用户 Auth + 知识库/评估接口）
├── web/                        # Next.js 15 前端（登录门 + 对话页 / 知识库页）
├── docker/                     # Dockerfile（api / web）+ nginx SSE 反代配置
├── docker-compose.yml          # api + web + nginx 一键起
├── pyproject.toml              # 打包元数据（pip install -e . 后可用 finproof 命令）
├── requirements.txt            # 运行依赖
├── .env.example                # 环境变量模板
├── finproof/                   # 唯一的 Python 包（扁平布局，无 sys.path 魔法）
│   ├── __init__.py             # 包版本与分层说明
│   ├── __main__.py             # 包级入口：python -m finproof（免安装）
│   ├── dummy_report.pdf        # 冒烟用样本（2 页）
│   ├── cli.py                  # 12 个顶层命令 + kb-version / skill / memory / eval 命令组
│   ├── pipeline.py             # 流水线编排、RunConfig、数据库检测、增量状态
│   ├── parsing/                # mineru_parser / docling_parser / parsed_merger
│   ├── chunking/               # splitter（页标记→分块）、doc2query（问题扩写）
│   ├── indexing/               # ingestion（向量库/BM25/公司文档）、tokenization
│   ├── retrieval/              # hybrid（双路召回 + RRF + 父页面）、reranking
│   ├── llm/                    # client / prompts / api / parallel
│   ├── qa/                     # processor（问答编排、题型分发、引用校验）
│   ├── knowledge/              # health / distillation / versioning
│   ├── memory/                 # short_term / long_term / manager / skill
│   ├── evaluation/             # metrics / dataset / runner / tracing
│   ├── agent/                  # tools（7 个工具）/ planner（反应式）/ graph（三层混合）
│   └── tables/                 # serializer（Docling 表格 LLM 序列化）
├── docs/
│   ├── pipeline_analysis_report.md   # 全流水线分析报告（含历史 review 问题清单）
│   └── src/                          # 逐模块文档（32 份 + 索引，目录结构与 finproof/ 一致）
├── reference/                  # 外部参考实现（本地对照，已 gitignore，不随仓库分发）
├── start-all.sh / start-all.ps1 # 一键启动全部服务（bash / PowerShell）
├── logs/                       # 各服务运行日志（gitignore，start-all 自动创建）
└── data/stock_data/            # 数据与产物（除 9 份原始 PDF 与题目文件外均已 gitignore）
```

## 快速开始

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e .              # 提供 finproof 命令（入口 finproof/cli.py）

cp .env.example .env        # 必填 MINERU_API_KEY、DASHSCOPE_API_KEY；多用户 Auth 需设 SECRET_KEY（生产必改）

finproof download-models                  # 可选：下载 Docling 模型（仅 --parser docling 需要）
finproof parse-pdfs                       # ① PDF → Markdown（MinerU 默认，断点续跑）
finproof process-reports --config no_ser_tab   # ② 分块 + 向量库 + BM25
finproof process-questions --config max   # ③ 问答，产出 answers_*.json

finproof chat                             # 多轮对话（短期窗口 + 长期记忆）
finproof agent "分析中芯国际2024年盈利能力的变化及原因"   # 自动路由到深思熟虑
```

启动时自动做数据库检测：分块 / 向量库 / 父文档 / BM25 已存在就跳过重建，`--force` 才强制重建。

## 一键启动全部服务（开发环境）

一条命令拉起 Elasticsearch（记忆库，可选）+ FastAPI 后端(:8000) + Next.js 前端(:3000)：

```bash
./start-all.sh            # Linux / WSL / macOS（首次使用先跑 ./start-all.sh --setup）
.\start-all.ps1           # Windows PowerShell（首次使用先跑 .\start-all.ps1 -Setup）
```

- `--setup`：首次使用，创建 `.venv` 并安装后端/前端依赖
- `--prod`：前端改用生产模式（`next build && next start`）
- `--no-es`：跳过 Elasticsearch（长期记忆自动降级 SQLite FTS5）
- 各服务日志写入 `logs/`；按 `Ctrl+C` 一键停止全部

## 主要命令

| 命令 | 作用 |
|---|---|
| `parse-pdfs [--parser mineru\|docling] [--force]` | PDF → Markdown（MinerU 默认，200 页以上自动拆分） |
| `process-reports --config {ser_tab,no_ser_tab} [--doc2query] [--force]` | 分块、建向量库 / BM25 |
| `process-questions --config {base,pdr,max} [--model] [--doc2query] [--dialogue-knowledge] [--force]` | 批量问答 |
| `chat [--session] [--memory-backend]` | 交互式多轮对话（分级记忆） |
| `agent <问题> [--mode auto\|reactive\|deliberative]` | Agent 自主规划 |
| `export-markdown [PDF]` | 单份/全部 PDF 走 MinerU 导出 Markdown |
| `serialize-tables` | Docling 通道：表格 LLM 序列化 |
| `doc2query` / `build-bm25` / `distill-dialogue` / `health-check` | 知识库运维 |
| `kb-version create\|list\|compare` | 切片版本快照与 A/B 对比 |
| `eval build\|run` | 评估集构建与 Hit Rate / MRR / NDCG 评测 |
| `memory show\|msg` | 查看/回溯会话记忆（摘要 + 原文编号 + 归档） |
| `skill distill\|list\|show` | 从历史会话提炼可复用方法 |

## 关键约束

- **MinerU 单文件上限 200 页 / 200MB**（官方文档写的 600 页与实际不符，实测超 200 页报
  `number of pages exceeds limit`），超限由 `_split_pdf_by_pages` 本地拆分后再批量上传。
- 凭证失效会给出明确提示（`MINERU_API_KEY` 过期 → `A0202/A0211`，启动时 `check_credentials()` 只读预检）。
- 融合是 **RRF**（`_rrf_fuse(k=60)`），不是加权求和；`JinaReranker` 为保留实现，主链路只用 LLM 重排。
- 默认模型 `qwen-plus`（`qwen-turbo` 在部分账号下会被限流）。
- 长期记忆用 Elasticsearch（`ES_URL`，IK 分词）；连不上会自动降级到 SQLite FTS5，无需手工切换。

## Web 界面（FastAPI + Next.js，流式）

前后端分离界面（FastAPI 后端 + Next.js 15 前端），支持 **JWT 多用户登录** 与 **SSE 流式输出**（逐字出字 + 工具调用 + 编排轨迹 + 引用）：

- 多用户：首次注册的账号自动成为**管理员**（`/api/v1/users` 管理）；其余用户数据互相隔离（会话按 `用户ID::会话名` 隔离，短期/长期记忆均按用户前缀过滤）。生产环境务必在 `.env` 改 `SECRET_KEY`。
- 后端：`backend/app/`（`core/security.py` JWT、`services/user_store.py` SQLite 用户库、`routes/v1/auth.py` + `users.py`）
- 前端：`web/src/`（`lib/auth.ts` 鉴权封装、`components/AuthGate.tsx` 登录门、`components/Chat.tsx` 对话）

```bash
# 一键启动（推荐）：ES（可选）+ 后端 :8000 + 前端 :3000
./start-all.sh              # Windows: .\start-all.ps1

# 或手动
cd backend && PYTHONPATH=. ../.venv/bin/python -m uvicorn app.main:app --reload --port 8000

# 前端
cd web && npm install && npm run dev   # http://localhost:3000
```

- 对话页 `/`：模式切换（自动路由 / 反应式 / 深思熟虑 / 固定 RAG）、会话记忆、轨迹与引用。
- 知识库页 `/kb`：分块统计、方法库（Skill）、评估报告。
- 生产：`docker compose up`（api + web + nginx，含 SSE 反代配置）；详解见 [docs/web.md](docs/web.md)。

## 文档

- 全流水线、历史 review 问题与实测记录：[`docs/pipeline_analysis_report.md`](docs/pipeline_analysis_report.md)
- 逐模块文档（32 份 + 索引，与 `finproof/` 一一对应）：[`docs/src/README.md`](docs/src/README.md)

## 声明

项目源于 RAG Challenge 竞赛方案的思路与骨架，当前版本已重构为 MinerU 主解析链路、包化目录结构，
并新增 Agent、分级记忆、方法库、知识库运维与评估能力。竞赛专用的 IBM Watson 集成未包含。
仅供学习与研究使用。
