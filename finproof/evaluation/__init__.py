"""自动化评估流水线：构建标注集 → 跑多配置检索 → 输出 Hit Rate / MRR 报告。

    from finproof.evaluation import build_eval_set, EvalRunner

    items = build_eval_set(sample=150)
    report = EvalRunner().run(items, ["bm25", "hybrid", "hybrid_doc2query"])
    EvalRunner.write_report(report)
"""

from finproof.evaluation.dataset import build_eval_set, load_eval_set, save_eval_set
from finproof.evaluation.metrics import aggregate, compare_metrics, ndcg_at_k, mrr_at_k
from finproof.evaluation.runner import CONFIGS, EvalRunner
from finproof.evaluation.tracing import langsmith_enabled, push_eval_report

__all__ = [
    "build_eval_set",
    "save_eval_set",
    "load_eval_set",
    "EvalRunner",
    "CONFIGS",
    "aggregate",
    "compare_metrics",
    "mrr_at_k",
    "ndcg_at_k",
    "push_eval_report",
    "langsmith_enabled",
]
