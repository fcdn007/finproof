"""检索效果指标：Hit Rate / MRR / NDCG / Recall。

统一口径：一条评测样本的「正确结果」是它来源切片的 ``(sha1, page)``；检索结果
按返回顺序转成同样的 key 序列后比较。分块粒度不同（chunk_size=30 vs 60）时页面
key 仍可比，所以指标跨切分版本也成立。
"""

from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

Key = Tuple[str, int]


def page_key(doc: Dict) -> Optional[Key]:
    """从检索结果 / 评测样本里取出可比较的页面 key。"""
    page = doc.get("page")
    if page is None:
        return None
    sha1 = doc.get("sha1") or doc.get("gold_sha1") or doc.get("file_name") or doc.get("gold_file") or ""
    return (str(sha1), int(page))


def rank_of(gold: Key, retrieved: Sequence[Key]) -> Optional[int]:
    """gold 在检索结果中的名次（1-based），未召回返回 None。"""
    for idx, key in enumerate(retrieved, start=1):
        if key == gold:
            return idx
    return None


def hit_at_k(gold: Key, retrieved: Sequence[Key], k: int) -> float:
    rank = rank_of(gold, retrieved[:k])
    return 1.0 if rank is not None else 0.0


def mrr_at_k(gold: Key, retrieved: Sequence[Key], k: int) -> float:
    """单条样本的 reciprocal rank（未命中记 0）。"""
    rank = rank_of(gold, retrieved[:k])
    return 1.0 / rank if rank else 0.0


def ndcg_at_k(gold: Key, retrieved: Sequence[Key], k: int) -> float:
    """二值相关性的 NDCG@k（只有 gold 一条相关，IDCG=1）。"""
    rank = rank_of(gold, retrieved[:k])
    if rank is None:
        return 0.0
    return 1.0 / math.log2(rank + 1)


def recall_at_k(gold: Key, retrieved: Sequence[Key], k: int) -> float:
    """单条 gold 场景下与 Hit@k 等价，保留以便多 gold 扩展。"""
    return hit_at_k(gold, retrieved, k)


def average(values: Iterable[float]) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def aggregate(
    samples: List[Dict],
    ks: Sequence[int] = (1, 3, 5, 10),
) -> Dict[str, float]:
    """把逐条结果聚合成指标字典。

    ``samples`` 每项形如 ``{"gold": (sha1, page), "retrieved": [(sha1, page), ...]}``。
    """
    out: Dict[str, float] = {"n": len(samples)}
    for k in ks:
        out[f"hit_rate@{k}"] = round(
            average(hit_at_k(s["gold"], s["retrieved"], k) for s in samples), 4
        )
        out[f"mrr@{k}"] = round(
            average(mrr_at_k(s["gold"], s["retrieved"], k) for s in samples), 4
        )
        out[f"ndcg@{k}"] = round(
            average(ndcg_at_k(s["gold"], s["retrieved"], k) for s in samples), 4
        )
    # 全量 MRR（不截断），方便和只报一个数的场景对比
    out["mrr"] = round(
        average(mrr_at_k(s["gold"], s["retrieved"], len(s["retrieved"]) or 1) for s in samples), 4
    )
    return out


def compare_metrics(baseline: Dict[str, float], candidate: Dict[str, float]) -> List[Dict]:
    """生成两套指标的差值表，按指标名对齐。"""
    rows = []
    for key in sorted(set(baseline) | set(candidate)):
        if key == "n":
            continue
        a = baseline.get(key, 0.0)
        b = candidate.get(key, 0.0)
        rows.append(
            {
                "metric": key,
                "baseline": a,
                "candidate": b,
                "delta": round(b - a, 4),
                "relative": round((b - a) / a, 4) if a else None,
            }
        )
    return rows
