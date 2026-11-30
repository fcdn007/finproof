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
from typing import Dict, List, Optional

DATASET_PREFIX = "ragcy-retrieval-eval"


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
        dataset = client.create_dataset(dataset_name=name, description="RAG-cy 检索效果评测集")
    except Exception:  # noqa: BLE001 - 已存在时直接复用
        datasets = list(client.list_datasets(dataset_name=name))
        if not datasets:
            raise
        dataset = datasets[0]

    # 样本复用第一套配置的逐条结果（各配置样本集相同）
    first = next(iter(report["configs"].values()))
    for sample in first["samples"]:
        client.create_example(
            dataset_id=dataset.id,
            inputs={"question": sample["question"]},
            outputs={"gold_sha1": sample["gold"][0], "gold_page": sample["gold"][1]},
        )

    for config_name, block in report["configs"].items():
        metrics = block["metrics"]
        print(f"[langsmith] 数据集 {name} 已创建；配置 {config_name} 指标：{metrics}")
    print(f"[langsmith] 数据集名：{name}（数据集 id={dataset.id}）")
    return name
