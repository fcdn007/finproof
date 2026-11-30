# tracing.py 分析报告

> 面向：要把本地评测结果同步到 LangSmith、或要排查「为什么加了 `--langsmith` 却什么都没上传」的开发者。
> 覆盖：`src/finproof/evaluation/tracing.py`（193 行）
> 最后更新：2026-11-30

## 0. 一句话定位

一个**可选旁路**：本地 `EvalRunner` 报告已经落盘后，若环境满足「有 key + 开了 tracing」，就把评测样本写成 LangSmith dataset + examples；否则打印一行「跳过」并返回 `None`，绝不阻塞本地流程。

```
条件：`force=True`（CLI 的 `--langsmith`）只需 LANGSMITH_API_KEY；否则需 LANGSMITH_API_KEY 且 LANGCHAIN_TRACING_V2=="true"
                       │
        ┌──────────────┴──────────────┐
     False                          True / force=True
        ▼                              ▼
 print "[langsmith] 未启用…"      _client() :27（延迟 import langsmith）
 return None                              ▼
                        create_dataset :58 ─失败→ list_datasets 复用 :60–63
                                          ▼
                        first samples → create_example :67–72 → return name :78
```

## 1. 模块职责

**是什么**

- **条件开关**：`langsmith_enabled()` 用两个环境变量决定是否上报；`force=True` 可绕过。
- **数据集同步**：把「问题 → gold (sha1, page)」写成 LangSmith dataset 的 examples，供云端复用 / 标注。
- **本地优先的降级层**：没装 `langsmith`、没配 key、key 配了但没开 tracing，三种情况都只是少一步上传，本地 `.md` / `.json` 报告不受影响。

**不是什么**

- 不是 LangSmith `evaluate()` 的封装：**没有** `create_run` / `create_experiment` / `evaluate` 调用，也没有把每个配置的 `retrieved` / `rank` 传上去。docstring（`:43–47`）说「实验里附带每条配置的 retrieved 与命中名次」，实现里并没有——只有 dataset + examples + 控制台打印。
- 不是必需依赖：`langsmith` 不在 `requirements.txt` 里，且是延迟 import（`:29`）。
- **幂等同步**：同名 dataset 复用，推送前先 `list_examples` 拉出已有 `question` 集合，只补新增样本；重复推送不会再产生重复样本。

对外符号：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| `DATASET_PREFIX` | 18 | 常量 | 默认数据集名前缀 `finproof-retrieval-eval` |
| `langsmith_enabled()` | 21 | 函数 | 两个环境变量的与判断 |
| `_client()` | 27 | 函数 | 延迟 import 并返回 `langsmith.Client` |
| `push_eval_report(report, dataset_name="", force=False)` | 41 | 函数 | 上传数据集与样本，返回数据集名或 `None` |

## 2. 关键函数详解

### 2.1 `langsmith_enabled() -> bool` — `:21–24`

```python
return bool(os.getenv("LANGSMITH_API_KEY")) and (
    os.getenv("LANGCHAIN_TRACING_V2", "").lower() == "true"
)
```

两个条件**都必须满足**：

1. `LANGSMITH_API_KEY` 非空（`bool(...)`，任意非空字符串都算）；
2. `LANGCHAIN_TRACING_V2` 小写后**精确等于** `"true"`。

`"1"` / `"yes"` / `"TRUE "`（带空格）都不通过：第二个值只做了 `.lower()`，没有 `.strip()`。与参考实现（`reference/CASE-投顾AI助手（效果评估）/3-run_langsmith_evaluation_example(1).py:38`）的判断完全一致。

### 2.2 `_client() -> Client` — `:27–35`

```python
try:
    from langsmith import Client   # :29 延迟导入
except ImportError as exc:
    raise RuntimeError("未安装 langsmith，无法上传评估结果。可执行 `pip install langsmith`，或忽略此步骤（本地报告已生成）。") from exc
return Client()
```

- **为什么延迟 import**：模块被 `__init__.py:13` 无条件导入，若顶层 `import langsmith`，没装该包的环境连 `import evaluation` 都会失败——本地评测（占绝大多数场景）会被一个可选依赖绑架。
- `Client()` 自己读 `LANGSMITH_API_KEY` / `LANGSMITH_ENDPOINT` 等环境变量；本模块不显式传 key。
- 异常信息带修复建议，且明确「本地报告已生成」，避免用户以为评测失败。

### 2.3 `push_eval_report(report, dataset_name="", force=False) -> Optional[str]` — `:41–98`

**输入**：`EvalRunner.run()` 返回的 report（`generated_at` / `dataset` / `top_n` / `configs`）。
**输出**：数据集名字符串；未启用返回 `None`；其余异常向上抛。

执行顺序：

1. **开关检查**（`:49–53`）：`not force and not langsmith_enabled()` → 打印 `[langsmith] 未启用（需要 LANGSMITH_API_KEY 且 LANGCHAIN_TRACING_V2=true），跳过上报。`，返回 `None`。**不抛异常**（返回 `None`）。注意：CLI 的 `--langsmith` 传的是 `force=True`，会跳过这个开关，缺 key 时由 `Client()` 直接报错——显式传参即显式要求上传。
2. `_client()`（`:55`）。
3. 数据集名：`dataset_name or f"{DATASET_PREFIX}-{report['generated_at'][:10]}"`（`:56`）→ 如 `finproof-retrieval-eval-2026-11-30`，按天分组。
4. `create_dataset(dataset_name=name, description="finproof 检索效果评测集")`（`:58`）；任何异常都当作「可能已存在」，`list_datasets(dataset_name=name)` 查同名（`:60`），查到就复用 `datasets[0]`，查不到把原异常重新抛出（`:61–62`）。
5. 取**第一套配置**的 samples（`:66`，`next(iter(report["configs"].values()))`）——注释说明各配置样本集相同，所以只写一遍。
6. 去重：先 `client.list_examples(dataset_id=..., limit=None)` 收集已有 `question` 集合（失败则退回全量写入）。
7. 每条新增样本 `create_example`：`inputs={"question": ...}`，`outputs={"gold_sha1": ..., "gold_page": ...}`；已存在的跳过。
8. 打印「样本写入：新增 N 条，已存在跳过 M 条」。
9. 遍历所有配置打印 metrics，最后打印数据集名与 id，返回 `name`。

> `i/o` 的实际形状与 docstring（`:45–47`）不一致：docstring 写 inputs 里还有 `company`，实现只传 `question`；docstring 说附带 `retrieved` 与命中名次，实现完全没有。以代码为准。

## 3. 数据流

```
EvalRunner.run() → report {
  "generated_at": "2026-11-30 19:52:37", "top_n": 10,
  "dataset": {"n": 40, "sample_ids": ["q0001", ...]},
  "configs": {
    "bm25": {"metrics": {...}, "samples": [
        {"id": "q0001", "question": "...", "gold": ["stock_10006", 1],
         "retrieved": [...], "rank": 1}, ...]},
    "hybrid": {"metrics": {...}, "samples": [...]}
  }
}
        │  push_eval_report(report)
        ▼
  dataset "finproof-retrieval-eval-2026-11-30"
    ├── example: inputs={question}, outputs={gold_sha1, gold_page}
    └── 只来自第一套配置（40 条，非 120 条）→ return name
```

真实一轮（`data/stock_data/evaluation/reports/eval_20261130_195252.json`）有 3 个配置 × 40 条样本；上传时只会写 40 条 example，而不是 120 条——因为 `first` 只取一套配置。

## 4. 依赖与配置

| 依赖 / 变量 | 用途 |
|---|---|
| `os` / `typing` | 标准库 |
| `langsmith`（可选，未在 requirements.txt） | `Client`，仅 `push_eval_report` 实际调用时 import |
| `LANGSMITH_API_KEY` | 非空即满足条件 1；`Client()` 用它鉴权 |
| `LANGCHAIN_TRACING_V2` | 必须为 `"true"`（不区分大小写）才满足条件 2 |

**注意 `.env` 不会被本模块加载**：`tracing.py` 只调 `os.getenv`，没有 `load_dotenv`。若本次进程里跑过 hybrid，`VectorRetriever._set_up_llm` 会 `load_dotenv()`（`src/finproof/retrieval/hybrid.py:159`），`.env` 才间接生效；只跑 `bm25` 时必须在 shell 里显式 `export`。

CLI 入口：`--langsmith` 标志（`src/finproof/cli.py:499`），在报告落盘之后调用（`:523–524`）；`push_eval_report` 内部的 `_client()` / `create_dataset` 异常没有兜底，会直接抛到 CLI。

## 5. 调用关系

| 调用方 | 位置 | 说明 |
|---|---|---|
| CLI `eval run` | `src/finproof/cli.py:502` | 与 `EvalRunner` 一起延迟 import |
| CLI `eval run` | `src/finproof/cli.py:523–524` | `if langsmith: push_eval_report(report)` |
| 包导出 | `src/finproof/evaluation/__init__.py:13` | 导出 `langsmith_enabled` / `push_eval_report` |
| 外部调用 | `push_eval_report(report, force=True)` | 只配 key、没开 `LANGCHAIN_TRACING_V2` 时强制上传；CLI 未暴露该参数 |

`langsmith_enabled()` 目前没有内部调用方（`push_eval_report` 直接用），导出它是给外部脚本做前置判断用。

## 6. 注意事项 / 坑

1. **`--force-upload` 不存在**：docstring `:10` 说「只配 key 时用 `--force-upload` 也能传」，但 `src/finproof/cli.py` 里没有这个选项，`push_eval_report` 的 `force` 参数也没被 CLI 透传。当前 CLI 只能靠两个环境变量都满足才会上传。
2. **只创建 dataset，不创建 experiment**：没有 `client.create_run` / `evaluate`，LangSmith 面板上看到的是「一堆 example」，**没有每个配置的指标曲线 / 对比实验**。指标只打到本地控制台（`:76`）和本地 `.md`。
3. **上传内容比 docstring 少**：inputs 只有 `question`（无 `company`），outputs 只有 `gold_sha1` / `gold_page`（无 `retrieved` / `rank`）。想在云端复算 Hit@k 需要自己扩展 `create_example`。
4. ~~重复推送会产生重复 example~~ **已修复**：实测同一天连推两次把数据集撑到 80 条（40 唯一问题 ×2），现已改为推送前按 `question` 去重；再推一次打印「新增 0 条，已存在跳过 40 条」。已把历史重复的 40 条用 `delete_examples(..., hard_delete=True)` 清掉。
5. **`force=True` 只跳过开关，不跳过依赖**：没装 `langsmith` 时仍会在 `_client()` 抛 `RuntimeError`；开关检查和依赖检查是两层。
6. **空 `configs` 会 `StopIteration`**：`:66` 的 `next(iter(...))` 没有默认值；正常 `EvalRunner.run` 至少跑一个配置，但手工构造 report 调这个函数会炸在这里。
7. **重名复用靠异常驱动**：`create_dataset` 抛任何异常（网络、权限、重名）都会走 `list_datasets`；如果是权限错误且恰好有同名数据集，会被静默复用——排查时先确认 `LANGSMITH_API_KEY` 的项目权限。
8. **返回值常被忽略**：CLI 不接收返回值；要记录 dataset 名只能看 stdout 的 `[langsmith] 数据集名：...` 行。

## 7. 最小使用示例

```bash
# 两个条件都满足才自动上传
export LANGSMITH_API_KEY="lsv2_pt_..."
export LANGCHAIN_TRACING_V2=true

python main.py eval run --eval-set data/stock_data/evaluation/eval_set_40.json \
  --config bm25 --top-k 10 --langsmith
# [langsmith] 数据集 finproof-retrieval-eval-2026-11-30 已创建；配置 bm25 指标：{...}
# [langsmith] 数据集名：finproof-retrieval-eval-2026-11-30（数据集 id=...）
```

```python
import os
from finproof.evaluation import EvalRunner, load_eval_set, push_eval_report

items = load_eval_set("data/stock_data/evaluation/eval_set_40.json")
report = EvalRunner(top_n=10).run(items, ["bm25", "bm25_doc2query"])

if os.getenv("LANGSMITH_API_KEY"):
    name = push_eval_report(report, dataset_name="finproof-eval-20261130", force=True)
    print("uploaded:", name)   # 未装 langsmith 会抛 RuntimeError，本地报告不受影响
else:
    print("跳过：本地报告已生成")
```

> 反例：只 `export LANGSMITH_API_KEY=...` 而不设 `LANGCHAIN_TRACING_V2`，`--langsmith` 会打印「未启用…跳过上报」并返回 `None`——这是设计行为，不是 bug；要强制上传只能用 Python 调 `force=True`。

## 附：`push_experiment()` —— 让仪表板有图

`push_eval_report()` 只写数据集样本（examples），**不产生 runs/feedback**，所以仪表板里点开是空的。
`push_experiment()`（`:84–177`）用 `langsmith.evaluate()` 把每条样本的检索结果记成 run，并把
`hit@1 / hit@3 / hit@5 / mrr` 记成 feedback：

```python
push_experiment(items, config_name="bm25", top_k=10)   # items 来自 load_eval_set()["items"]
```

- 数据集不存在时按 `items` 现建；已存在则复用（不会重复写 example）。
- `target()` 调 `EvalRunner._retrieve(config_name, company, question)`；样本缺 `company` 时退回到库内唯一公司名（`:118–121`）。
- 实验名形如 `finproof-retrieval-<config>-<mmdd-HHMM>-<hash>`，附 `metadata={"config", "top_k"}`，便于在仪表板按 config 分组。
- CLI 入口：`main.py eval run … --ls-experiment`，对每个 `--config` 各建一个实验。

对应的仪表板建法：**Datasets → Feedback score → hit@1 / hit@5 / mrr**（不要选 Tracing 源：本项目没有 agent environment，也没有打点 runs）。
