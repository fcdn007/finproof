# RAG-cy · 企业级财报智能问答系统

面向 A 股／港股财报与券商研报的检索增强问答系统：把本地 PDF 解析成 Markdown，按公司建混合索引
（BM25 + 向量，RRF 融合），用 LLM 重排后交给「分题型」的 Prompt 生成带页码引用的答案。

- **解析**：MinerU 云端解析（本地 PDF 直传，无需 OSS）；Docling 作为可选本地解析通道
- **检索**：按公司路由到各自的 BM25 / FAISS 库，父页面补全（Small-to-Big），粗召回 60 → RRF 30 → 重排 → Top-10
- **生成**：数值题 / 名称题 / 是非题 / 比值题 / 跨公司对比题分别用不同 Prompt，强制 CoT + 页码引用 + N/A 规则，并有页码幻觉校验
- **知识库运维**：Doc2Query 问题扩写、对话知识沉淀、缺失/时效/冲突健康度检查、切片版本 A/B 对比

## 数据流

```
pdf_reports/*.pdf
   └─① parse-pdfs        MinerU 云端解析（>200 页自动本地拆分）→ 03_reports_markdown/*.md
   └─② process-reports   分块 → company_documents → FAISS 向量库 + BM25 库（按公司）
   └─③ process-questions 混合检索 → RRF 融合 → LLM 重排 → 分题型 Prompt → answers_*.json
```

## 目录结构

```
RAG-cy/
├── main.py                     # CLI 入口（薄壳，仅做 src-layout 路径引导）
├── app_streamlit.py            # Streamlit 演示界面
├── pyproject.toml              # 打包元数据（pip install -e . 后可用 rag-cy 命令）
├── requirements.txt            # 运行依赖（含 docling 版本钉定说明）
├── .env.example                # 环境变量模板
├── src/ragcy/                  # 真正的包
│   ├── cli.py                  # 所有 CLI 命令
│   ├── pipeline.py             # 流水线编排、RunConfig、增量/状态管理
│   ├── parsing/                # docling_parser / mineru_parser / parsed_merger
│   ├── chunking/               # splitter（页标记→分块）、doc2query
│   ├── indexing/               # ingestion（向量库/BM25/公司文档）、tokenization
│   ├── retrieval/              # hybrid（双路召回 + RRF + 父页面）、reranking
│   ├── llm/                    # client / prompts / api / parallel
│   ├── qa/                     # processor（问答编排、题型分发、引用校验）
│   ├── knowledge/              # health / distillation / versioning
│   └── tables/                 # serializer（Docling 表格 LLM 序列化）
├── docs/
│   ├── pipeline_analysis_report.md   # 全流水线分析报告（含 review 问题清单）
│   ├── src/                          # 逐模块文档，目录结构与 src/ragcy 一致
│   └── assets/                       # 界面截图
└── data/stock_data/                  # 数据与产物（多数已在 .gitignore）
```

## 快速开始

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # 填入 MINERU_API_KEY 与 DASHSCOPE_API_KEY

python main.py download-models                  # 可选：下载 Docling 模型（仅 --parser docling 需要）
python main.py parse-pdfs                       # ① PDF → Markdown（MinerU 默认，断点续跑）
python main.py process-reports --config no_ser_tab   # ② 分块 + 向量库 + BM25
python main.py process-questions --config max   # ③ 问答，产出 answers_*.json
```

启动前会做数据库检测：已存在就跳过重建，`--force` 才会强制重建。

## 主要命令

| 命令 | 作用 |
|---|---|
| `parse-pdfs [--parser mineru\|docling] [--force]` | PDF → Markdown（MinerU 默认） |
| `process-reports --config {ser_tab,no_ser_tab} [--doc2query] [--force]` | 分块、建库 |
| `process-questions --config {base,pdr,max} [--model] [--doc2query] [--dialogue-knowledge] [--force]` | 问答 |
| `export-markdown [PDF]` | 单份/全部 PDF 走 MinerU 导出 Markdown |
| `serialize-tables` | Docling 通道：表格 LLM 序列化 |
| `doc2query` / `build-bm25` / `distill-dialogue` / `health-check` | 知识库运维 |
| `kb-version create\|list\|compare` | 切片版本快照与 A/B 对比 |

## 关键约束

- **MinerU 单文件上限 200 页 / 200MB**（官方文档写的 600 页与实际不符，实测超 200 页报
  `number of pages exceeds limit`），超限由 `_split_pdf_by_pages` 本地拆分后再批量上传。
- 凭证失效会给出明确提示（`MINERU_API_KEY` 过期 → `A0202/A0211`，启动时 `check_credentials()` 只读预检）。
- 融合是 **RRF**（`_rrf_fuse(k=60)`），不是加权求和；`JinaReranker` 为保留实现，主链路只用 LLM 重排。
- 默认模型 `qwen-plus`（`qwen-turbo` 在部分账号下会被限流）。

## 文档

- 全流水线与历史 review 问题：[`docs/pipeline_analysis_report.md`](docs/pipeline_analysis_report.md)
- 逐模块文档（20 份，与包结构一一对应）：[`docs/src/README.md`](docs/src/README.md)

## 声明

项目源于 RAG Challenge 竞赛方案的思路与骨架，当前版本已重构为 MinerU 主解析链路、包化目录结构，
并新增知识库运维与版本对比能力。竞赛专用的 IBM Watson 集成未包含。仅供学习与研究使用。
