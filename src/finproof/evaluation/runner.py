"""评测执行器：在同一份标注集上跑多个检索配置，输出可对比的指标报告。

配置按「是否混合 / 用哪套 BM25 索引 / 是否 LLM 重排」组合，覆盖本项目实际会用到
的几条链路。LLM 重排每条样本都要调模型（约 0.5~1.5 秒），因此默认不跑，需要时
用 ``--with-rerank`` 显式开启。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from finproof.evaluation import metrics as M
from finproof.retrieval.hybrid import BM25Retriever, HybridRetriever

DEFAULT_DB_ROOT = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "databases"
)
DEFAULT_REPORT_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "stock_data" / "evaluation" / "reports"
)

# 配置名 -> 检索参数
CONFIGS: Dict[str, Dict] = {
    "bm25": {"kind": "bm25", "index": "content"},
    "bm25_doc2query": {"kind": "bm25", "index": "augmented"},
    "hybrid": {"kind": "hybrid", "doc2query": False, "rerank": False},
    "hybrid_doc2query": {"kind": "hybrid", "doc2query": True, "rerank": False},
    "hybrid_rerank": {"kind": "hybrid", "doc2query": False, "rerank": True},
    "hybrid_doc2query_rerank": {"kind": "hybrid", "doc2query": True, "rerank": True},
}


class EvalRunner:
    def __init__(
        self,
        vector_db_dir: Optional[Path] = None,
        documents_dir: Optional[Path] = None,
        bm25_db_dir: Optional[Path] = None,
        top_n: int = 10,
    ) -> None:
        db_root = DEFAULT_DB_ROOT
        self.vector_db_dir = Path(vector_db_dir) if vector_db_dir else db_root / "vector_dbs"
        self.documents_dir = Path(documents_dir) if documents_dir else db_root / "company_documents"
        self.bm25_db_dir = Path(bm25_db_dir) if bm25_db_dir else db_root / "bm25_dbs"
        self.top_n = top_n
        self._cache: Dict[str, object] = {}

    # ------------------------------------------------------------------
    def _retriever(self, config_name: str):
        if config_name in self._cache:
            return self._cache[config_name]
        cfg = CONFIGS[config_name]
        if cfg["kind"] == "bm25":
            retriever = BM25Retriever(
                self.bm25_db_dir, self.documents_dir, index_variant=cfg["index"]
            )
        else:
            retriever = HybridRetriever(
                self.vector_db_dir,
                self.documents_dir,
                bm25_db_dir=self.bm25_db_dir,
                use_bm25_db=True,
                llm_reranking=cfg["rerank"],
                use_doc2query=cfg["doc2query"],
            )
        self._cache[config_name] = retriever
        return retriever

    def _retrieve(self, config_name: str, company: str, question: str) -> List[Dict]:
        cfg = CONFIGS[config_name]
        retriever = self._retriever(config_name)
        if cfg["kind"] == "bm25":
            return retriever.retrieve_by_company_name(
                company, question, top_n=self.top_n, return_parent_pages=False
            )
        return retriever.retrieve_by_company_name(
            company,
            question,
            llm_reranking_sample_size=max(self.top_n, 28),
            top_n=self.top_n,
            return_parent_pages=False,
        )

    # ------------------------------------------------------------------
    def run(
        self,
        items: List[Dict],
        config_names: Sequence[str],
        ks: Sequence[int] = (1, 3, 5, 10),
        progress: bool = True,
    ) -> Dict:
        report: Dict = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "dataset": {"n": len(items), "sample_ids": [i["id"] for i in items]},
            "top_n": self.top_n,
            "configs": {},
        }
        for name in config_names:
            if name not in CONFIGS:
                raise KeyError(f"未知配置 {name}，可选：{', '.join(CONFIGS)}")
            samples: List[Dict] = []
            failures = 0
            started = time.time()
            for idx, item in enumerate(items, start=1):
                if progress and idx % 20 == 0:
                    print(f"  [{name}] {idx}/{len(items)} …")
                gold = (str(item["gold_sha1"]), int(item["gold_page"]))
                try:
                    docs = self._retrieve(name, item.get("company") or "", item["question"])
                except Exception as exc:  # noqa: BLE001 - 单条失败不该中断整轮评测
                    failures += 1
                    print(f"  [{name}] 第 {idx} 条检索失败：{type(exc).__name__}: {exc}")
                    docs = []
                retrieved = [k for k in (M.page_key(d) for d in docs) if k is not None]
                samples.append(
                    {
                        "id": item["id"],
                        "question": item["question"],
                        "gold": gold,
                        "retrieved": retrieved,
                        "rank": M.rank_of(gold, retrieved),
                    }
                )
            metrics = M.aggregate(samples, ks=ks)
            metrics["failures"] = failures
            metrics["elapsed_sec"] = round(time.time() - started, 1)
            report["configs"][name] = {"metrics": metrics, "samples": samples}
            print(
                f"[{name}] Hit@1={metrics['hit_rate@1']:.2%} Hit@5={metrics['hit_rate@5']:.2%} "
                f"MRR={metrics['mrr']:.4f} 用时 {metrics['elapsed_sec']}s 失败 {failures}"
            )
        return report

    # ------------------------------------------------------------------
    @staticmethod
    def write_report(report: Dict, out_dir: Optional[Path] = None) -> Dict[str, Path]:
        out_dir = Path(out_dir) if out_dir else DEFAULT_REPORT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        json_path = out_dir / f"eval_{stamp}.json"
        md_path = out_dir / f"eval_{stamp}.md"
        json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        lines = [
            "# RAG 检索效果评估报告",
            "",
            f"- 生成时间：{report['generated_at']}",
            f"- 样本数：{report['dataset']['n']}（gold 粒度：页面 `(sha1, page)`）",
            f"- 每条配置返回 Top-{report['top_n']}",
            "",
            "## 指标汇总",
            "",
            "| 配置 | Hit@1 | Hit@3 | Hit@5 | Hit@10 | MRR | NDCG@10 | 失败 | 用时(s) |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, block in report["configs"].items():
            m = block["metrics"]
            lines.append(
                f"| `{name}` | {m.get('hit_rate@1', 0):.2%} | {m.get('hit_rate@3', 0):.2%} | "
                f"{m.get('hit_rate@5', 0):.2%} | {m.get('hit_rate@10', 0):.2%} | "
                f"{m.get('mrr', 0):.4f} | {m.get('ndcg@10', 0):.4f} | "
                f"{m.get('failures', 0)} | {m.get('elapsed_sec', 0)} |"
            )

        # 两两对比：以第一个配置为基线
        names = list(report["configs"])
        if len(names) >= 2:
            base = names[0]
            lines += ["", f"## 相对基线 `{base}` 的差值", ""]
            lines += ["| 配置 | 指标 | 基线 | 当前 | 差值 | 相对 |", "|---|---|---|---|---|---|"]
            for name in names[1:]:
                rows = M.compare_metrics(
                    report["configs"][base]["metrics"], report["configs"][name]["metrics"]
                )
                for row in rows:
                    if row["metric"] not in ("hit_rate@1", "hit_rate@5", "mrr", "ndcg@10"):
                        continue
                    rel = "—" if row["relative"] is None else f"{row['relative']:+.2%}"
                    lines.append(
                        f"| `{name}` | {row['metric']} | {row['baseline']:.4f} | "
                        f"{row['candidate']:.4f} | {row['delta']:+.4f} | {rel} |"
                    )

        lines += [
            "",
            "## 口径说明",
            "",
            "- gold 来自 Doc2Query：每条问题由某个 chunk 生成，因此该 chunk 的 `(sha1, page)` 即标注。",
            "- 生成问题可能复用原文措辞，BM25 类配置会被高估；**看配置之间的相对差异**更有意义。",
            "- 一轮评测内检索配置与索引版本固定，样本失败会单独计数，不计入命中。",
        ]
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"json": json_path, "markdown": md_path}
