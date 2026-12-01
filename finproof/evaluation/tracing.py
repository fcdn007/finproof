"""可选：把评估结果上报 LangSmith（不装、不配也能跑）。

参考实现（``reference/CASE-投顾AI助手（效果评估）``）用的是 LangSmith 的
``create_dataset`` + ``evaluate``。那套依赖云端账号与 ``LANGSMITH_API_KEY``，
所以这里做成「有就上传，没有就跳过」：本地指标报告始终是第一产出。

启用条件：

- 命令行显式传 ``--langsmith``（等价于 ``push_eval_report(..., force=True)``）：
  只要求 ``LANGSMITH_API_KEY`` 已配置；
- 或代码里不传 force 时，需要 ``LANGSMITH_API_KEY`` **且** ``LANGCHAIN_TRACING_V2=true``。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Dict, List, Optional

DATASET_PREFIX = "finproof-retrieval-eval"


def langsmith_enabled() -> bool:
    return bool(os.getenv("LANGSMITH_API_KEY")) and (
        os.getenv("LANGCHAIN_TRACING_V2", "").lower() == "true"
    )


def _client():
    try:
        from langsmith import Client  # 延迟导入：没装 langsmith 也不影响本地评测
    except ImportError as exc:  # pragma: no cover - 依赖可选
        raise RuntimeError(
            "未安装 langsmith，无法上传评估结果。可执行 `pip install langsmith`，"
            "或忽略此步骤（本地报告已生成）。"
        ) from exc
    return Client()


def push_eval_report(
    report: Dict,
    dataset_name: str = "",
    force: bool = False,
) -> Optional[str]:
    """把一轮评测上传成 LangSmith 数据集 + 实验结果。

    每条样本写成 ``{"inputs": {"question": ..., "company": ...},
    "outputs": {"gold_sha1": ..., "gold_page": ...}}``，实验里附带每条配置的
    ``retrieved`` 与命中名次，方便在面板上按配置对比。
    """
    if not force and not langsmith_enabled():
        print(
            "[langsmith] 未启用（需要 LANGSMITH_API_KEY 且 LANGCHAIN_TRACING_V2=true），跳过上报。"
        )
        return None

    client = _client()
    name = dataset_name or f"{DATASET_PREFIX}-{report['generated_at'][:10]}"
    try:
        dataset = client.create_dataset(dataset_name=name, description="finproof 检索效果评测集")
    except Exception:  # noqa: BLE001 - 已存在时直接复用
        datasets = list(client.list_datasets(dataset_name=name))
        if not datasets:
            raise
        dataset = datasets[0]

    # 样本复用第一套配置的逐条结果（各配置样本集相同）
    # 同一份评测集反复上报时只补新增，避免把数据集撑成 40→80→120 的重复样本
    existing = set()
    try:
        for ex in client.list_examples(dataset_id=dataset.id, limit=None):
            q = (ex.inputs or {}).get("question")
            if q:
                existing.add(q)
    except Exception:  # noqa: BLE001 - 读不到就退回全量写入
        existing = set()

    first = next(iter(report["configs"].values()))
    created = skipped = 0
    for sample in first["samples"]:
        if sample["question"] in existing:
            skipped += 1
            continue
        client.create_example(
            dataset_id=dataset.id,
            inputs={"question": sample["question"]},
            outputs={"gold_sha1": sample["gold"][0], "gold_page": sample["gold"][1]},
        )
        created += 1
    print(f"[langsmith] 样本写入：新增 {created} 条，已存在跳过 {skipped} 条（数据集当前 {len(existing) + created} 条）")

    for config_name, block in report["configs"].items():
        metrics = block["metrics"]
        print(f"[langsmith] 配置 {config_name} 指标：{metrics}")
    print(f"[langsmith] 数据集名：{name}（数据集 id={dataset.id}）")
    return name


def push_experiment(
    eval_items: List[Dict],
    config_name: str = "bm25",
    top_k: int = 10,
    dataset_name: str = "",
    experiment_prefix: str = "finproof-retrieval",
    max_concurrency: int = 2,
) -> Optional[str]:
    """把一次检索评测跑成 LangSmith **Experiment**（产生 runs + feedback）。

    ``push_eval_report`` 只写数据集样本（examples），仪表板里点开是空的；
    仪表板要出图，图表的数据源得能读到 runs/feedback。这个函数用
    ``langsmith.evaluate`` 把每条样本的检索结果记成 run，并把
    hit@1 / hit@3 / hit@5 / mrr 记成 feedback，于是可以在
    「Dashboards → 数据源选 Datasets → 指标选 Feedback score」里按实验对比。
    """
    if not os.getenv("LANGSMITH_API_KEY"):
        print("[langsmith] 缺少 LANGSMITH_API_KEY，跳过实验上报。")
        return None

    try:
        from langsmith import evaluate  # 延迟导入
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("未安装 langsmith，无法上报实验。") from exc

    from finproof.evaluation import metrics as M
    from finproof.evaluation.runner import EvalRunner

    client = _client()
    name = dataset_name or f"{DATASET_PREFIX}-{time.strftime('%Y-%m-%d')}"

    # 数据集必须存在且有样本：没有就用 eval_items 现建
    datasets = list(client.list_datasets(dataset_name=name))
    if datasets:
        dataset = datasets[0]
        existing = len(list(client.list_examples(dataset_id=dataset.id, limit=1000)))
    else:
        dataset = client.create_dataset(dataset_name=name, description="finproof 检索效果评测集")
        existing = 0
    def _gold_of(item: Dict):
        if item.get("gold"):
            return item["gold"][0], item["gold"][1]
        return item.get("gold_sha1", ""), item.get("gold_page", -1)

    if existing == 0:
        for item in eval_items:
            sha1, page = _gold_of(item)
            client.create_example(
                dataset_id=dataset.id,
                inputs={"question": item["question"], "company": item.get("company") or ""},
                outputs={"gold_sha1": sha1, "gold_page": page},
            )

    runner = EvalRunner(top_n=top_k)
    # 数据集里的样本可能只存了 question（早期 push_eval_report 写入口径），
    # 缺 company 时退回到库里唯一的公司名，避免 retrieve_by_company_name 直接抛错。
    _companies = sorted(p.stem for p in Path(runner.documents_dir).glob("*.json"))
    _fallback_company = _companies[0] if len(_companies) == 1 else ""

    def target(inputs: Dict) -> Dict:
        company = inputs.get("company") or _fallback_company
        docs = runner._retrieve(config_name, company, inputs["question"])
        return {"retrieved": [f"{k[0]}#{k[1]}" for k in (M.page_key(d) for d in docs)]}

    def _gold(example) -> str:
        g = example.outputs or {}
        return f"{g.get('gold_sha1')}#{g.get('gold_page')}"

    def make_hit(k: int):
        def _eval(run, example):  # noqa: ANN001
            got = (run.outputs or {}).get("retrieved") or []
            return {"key": f"hit@{k}", "score": 1.0 if _gold(example) in got[:k] else 0.0}

        return _eval

    def _mrr(run, example):  # noqa: ANN001
        got = (run.outputs or {}).get("retrieved") or []
        gold = _gold(example)
        rank = got.index(gold) + 1 if gold in got else None
        return {"key": "mrr", "score": (1.0 / rank) if rank else 0.0}

    stamp = time.strftime("%m%d-%H%M")
    results = evaluate(
        target,
        data=name,
        evaluators=[make_hit(1), make_hit(3), make_hit(5), _mrr],
        experiment_prefix=f"{experiment_prefix}-{config_name}-{stamp}",
        metadata={"config": config_name, "top_k": top_k},
        max_concurrency=max_concurrency,
        client=client,
    )
    exp = getattr(results, "experiment_name", None) or getattr(results, "_experiment_name", "") or "?"
    print(f"[langsmith] 实验已创建：{exp}（数据集 {name}，配置 {config_name}）")
    return exp
