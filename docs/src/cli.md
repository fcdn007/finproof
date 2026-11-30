# cli.py 分析报告

> 面向：要新增/修改命令行入口、或排查「某个命令为什么这样调流水线」的开发者。
> 覆盖：`src/ragcy/cli.py`（289 行）以及它调用的 `Pipeline` / `ChunkVersionManager` / 运维模块。
> 最后更新：2026-11-30（重构为 `src/ragcy/cli.py`，根目录 `main.py` 只做路径引导）

## 0. 一句话定位

Click 命令层：把 12 个用户命令翻译成 `Pipeline` / `ChunkVersionManager` 的方法调用，**自身不含业务逻辑**，
只负责参数解析、`RunConfig` 覆写、日志打印。

```
python main.py <command> [options]
   └─ main.py（6 行薄壳：把 src/ 注入 sys.path）
        └─ cli.py:cli (18)            Click Group
             ├─ parse-pdfs (29)       Pipeline.parse_pdf_reports
             ├─ process-reports (101) Pipeline.process_parsed_reports
             ├─ process-questions (116) Pipeline.process_questions
             ├─ 运维类：doc2query (73) / build-bm25 (191) / distill-dialogue (139) / health-check (161)
             └─ kb-version 组 (202)：create (208) / list (230) / compare (247)
```

## 1. 模块职责

**是什么**
- 唯一的命令行入口；所有命令都以 `_data_root()`（10）为数据根（`data/stock_data`）。
- 通过 `dataclasses.replace` 对预设 `RunConfig` 做「不改全局状态」的覆写（`--model` / `--doc2query` / `--dialogue-knowledge`）。
- 参数校验与友好报错（如未建分块时 `ClickException`）。
- **不是**：不含检索、解析、分块算法；不写业务文件（产物由 `Pipeline` / 各模块负责）。

| 符号 | 行号 | 职责 |
|---|---|---|
| `_data_root()` | 10–16 | 返回 `data/stock_data`，规避 `Path.cwd()` 依赖 |
| `cli()` | 18–20 | Click 根分组 |
| `download_models()` | 23–27 | 下载 Docling 模型（仅 `--parser docling` 需要） |
| `parse_pdfs()` | 29–42 | PDF → Markdown，`--parser mineru\|docling` |
| `serialize_tables()` | 44–53 | Docling 通道的表格 LLM 序列化 |
| `export_markdown()` | 54–72 | 单份/全部 PDF 走 MinerU 导出 |
| `doc2query()` | 73–100 | 为分块生成检索问题并写回 |
| `process_reports()` | 101–115 | 分块 + 建库 |
| `process_questions()` | 116–138 | 问答主命令 |
| `distill_dialogue()` | 139–160 | 对话知识沉淀 |
| `health_check()` | 161–190 | 知识库健康度检查 |
| `build_bm25()` | 191–201 | 只重建 BM25 |
| `kb_version()` | 202–206 | 切片版本分组 |
| `kb_version_create()` | 208–229 | 创建版本快照 |
| `kb_version_list()` | 230–246 | 列举版本 |
| `kb_version_compare()` | 247–289 | A/B 对比 |

## 2. 关键实现

### 2.1 路径引导在 `main.py`，不在本模块

根目录 `main.py` 只有 6 行有效代码：`sys.path.insert(0, ROOT/"src")` 后 `from ragcy.cli import cli`。
这样无论从哪个工作目录执行 `python main.py`，都能导入 `ragcy` 包（src-layout）。

```python
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from ragcy.cli import cli
```

### 2.2 配置覆写一律用 `replace`

```python
if model:
    run_config = replace(run_config, answering_model=model)
if doc2query:
    run_config = replace(run_config, use_bm25_db=True, use_doc2query=True)
```

`configs` / `preprocess_configs` 是模块级共享 `RunConfig` 实例（`ragcy/pipeline.py`），
直接改字段会污染同进程内其他命令，所以统一 `replace` 出副本。

### 2.3 `kb-version compare` 的两种检索模式

`--mode bm25`（默认）只用 BM25；`--mode hybrid` 用 `HybridRetriever(..., llm_reranking=False)`
**显式关闭 LLM 重排**——重排有随机性，会污染「切分参数差异」的归因。

## 3. 数据流

```
参数解析 → _data_root() → configs[config] → replace(...) → Pipeline(root, run_config)
                                                              ├─ parse_pdf_reports()
                                                              ├─ process_parsed_reports()
                                                              └─ process_questions()
```

## 4. 依赖与配置

- 第三方：`click`、`dataclasses.replace`、`pathlib`。
- 项目内：`ragcy.pipeline`（Pipeline / RunConfig / configs / preprocess_configs）、
  `ragcy.chunking.doc2query.augment_reports_dir`、`ragcy.knowledge.versioning.ChunkVersionManager`，
  运维命令内部延迟导入 `ragcy.knowledge.health` / `ragcy.knowledge.distillation`。
- 环境变量：间接依赖 `MINERU_API_KEY` / `DASHSCOPE_API_KEY`（由下游模块读取）。

## 5. 调用关系

- 被调用：`main.py`（唯一入口）、`pyproject.toml` 的 `rag-cy = "ragcy.cli:cli"` 控制台脚本。
- 调用：见上表；每个命令 5–15 行，最多 3 层。

## 6. 注意事项 / 坑

1. **命令名与函数名不一致**：`export-markdown`→`export_markdown`、`kb-version`→`kb_version`；
   改名时两处都要动。
2. `distill_dialogue` / `health_check` 用**函数内延迟导入**（131–137、164–170 附近），
   避免 CLI 启动就加载 dashscope 等重依赖；新增命令建议沿用。
3. `parse_pdfs` 的 `--chunk-size`（34）是「每个 worker 处理几个 PDF」，**不是分块大小**，
   真正的分块参数在 `kb-version create --chunk-size`。
4. `process-questions` 的 `--force` 只影响数据库重建，不影响答案文件是否覆盖。
5. 所有命令都从 `_data_root()` 取路径，不从 cwd 取；换数据集要改这个函数或 `PipelineConfig`。

## 7. 最小使用示例

```bash
python main.py --help
python main.py parse-pdfs --parser mineru
python main.py process-reports --config no_ser_tab
python main.py process-questions --config max --model qwen-plus
python main.py kb-version compare v30_5 v60_10 --mode hybrid
```
