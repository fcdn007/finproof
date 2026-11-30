"""切片版本管理（Knowledge Base Chunk Versioning）与 A/B 对比。

一个「切片版本」= 一套固定的切分参数（chunk_size / chunk_overlap）作用在同一批
markdown 报告上产出的知识库快照，包含：

    databases/versions/<version_id>/
    ├── manifest.json          # 参数 + 统计 + 产物清单
    ├── chunked_reports/       # 分块产物（与主链路同格式）
    ├── company_documents/     # 按公司合并后的文档（检索入口）
    └── bm25_dbs/              # 按公司 BM25 索引（可选 vector_dbs/）

A/B 对比做两层：

1. 统计层：分块数量、平均/最大字符数、覆盖页数、重叠比例；
2. 检索层：同一批问题在两个版本的 top-k 检索结果的重叠度与 Top-1 一致率，
   以及 top-k 上下文总长度——这是切分粒度最直接的取舍（块越大上下文越全，
   但引用精度越低、噪声越多）。

不做「准确率」：本项目 `questions.json` 只有题目没有 gold chunk，
任何准确率数字都会是编造的（参考实现 `1-知识库问题生成与检索优化-BM25.py` 的
evaluate_retrieval_methods 依赖标注数据，迁移不过来）。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import statistics
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from finproof.indexing.ingestion import (
    BM25Ingestor,
    _group_reports_by_company,
    _load_reports,
    _merge_company_chunks,
    _merge_company_pages,
)
from finproof.retrieval.hybrid import BM25Retriever, HybridRetriever
from finproof.chunking.splitter import TextSplitter

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_VERSIONS_DIR = PROJECT_ROOT / "data" / "stock_data" / "databases" / "versions"
DEFAULT_REPORTS_MARKDOWN_DIR = PROJECT_ROOT / "data" / "stock_data" / "debug_data" / "03_reports_markdown"
DEFAULT_SUBSET_CSV = PROJECT_ROOT / "data" / "stock_data" / "subset.csv"
DEFAULT_CHUNK_SIZE = 30
DEFAULT_CHUNK_OVERLAP = 5


def _chunk_key(text: str) -> str:
    """分块内容指纹：不同版本的 chunk id 不可比，用文本指纹做跨版本对齐。"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _ngrams(text: str, n: int = 3) -> set:
    """字符 n-gram 集合：切分边界不同时，块级文本不会逐字相等，
    用字符 n-gram 才能衡量「检索到的内容是否重叠」。"""
    text = " ".join(text.split())
    if len(text) < n:
        return {text} if text else set()
    return {text[i:i + n] for i in range(len(text) - n + 1)}


def _ngram_jaccard(text_a: str, text_b: str) -> float:
    ga, gb = _ngrams(text_a), _ngrams(text_b)
    if not ga and not gb:
        return 1.0
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _page_key(doc: Dict) -> tuple:
    return (doc.get("sha1") or doc.get("file_name"), doc.get("page"))


def _preview(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


class ChunkVersionManager:
    """切片版本的创建、列举与 A/B 对比。"""

    def __init__(self, versions_dir: Optional[Path] = None):
        self.versions_dir = Path(versions_dir) if versions_dir else DEFAULT_VERSIONS_DIR

    # ------------------------------------------------------------------ 路径
    def version_dir(self, version_id: str) -> Path:
        return self.versions_dir / version_id

    def manifest_path(self, version_id: str) -> Path:
        return self.version_dir(version_id) / "manifest.json"

    # ------------------------------------------------------------ 创建版本
    def create(
        self,
        version_id: str,
        reports_markdown_dir: Optional[Path] = None,
        subset_csv: Optional[Path] = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
        notes: str = "",
        force: bool = False,
        build_bm25: bool = True,
        build_vector: bool = False,
    ) -> Dict:
        """按指定切分参数生成一个切片版本快照。

        :param version_id: 版本标识（如 `v30_5`），同名已存在时必须 force=True
        :param reports_markdown_dir: markdown 报告目录，默认主链路的 03_reports_markdown
        :param chunk_size: 每个分块的最大行数
        :param chunk_overlap: 分块重叠行数
        :param build_vector: 是否额外构建 FAISS（会产生 DashScope embedding 调用）
        """
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须为正整数")
        if chunk_overlap < 0 or chunk_overlap >= chunk_size:
            raise ValueError(f"chunk_overlap 必须大于等于 0 且小于 chunk_size={chunk_size}")

        reports_dir = Path(reports_markdown_dir) if reports_markdown_dir else DEFAULT_REPORTS_MARKDOWN_DIR
        subset = Path(subset_csv) if subset_csv else DEFAULT_SUBSET_CSV
        if not reports_dir.exists():
            raise FileNotFoundError(f"markdown 报告目录不存在：{reports_dir}")
        md_files = sorted(reports_dir.glob("*.md"))
        if not md_files:
            raise FileNotFoundError(f"{reports_dir} 下没有 .md 报告")

        out_dir = self.version_dir(version_id)
        if out_dir.exists() and not force:
            raise FileExistsError(f"版本 {version_id} 已存在：{out_dir}（加 --force 覆盖）")
        if out_dir.exists():
            shutil.rmtree(out_dir)

        chunk_dir = out_dir / "chunked_reports"
        chunk_dir.mkdir(parents=True)

        print(f"[版本 {version_id}] 切分 {len(md_files)} 份报告（chunk_size={chunk_size}, chunk_overlap={chunk_overlap}）...")
        TextSplitter().split_markdown_reports(
            all_md_dir=reports_dir,
            output_dir=chunk_dir,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            subset_csv=subset,
        )

        stats = self._compute_stats(chunk_dir)
        stats["chunking"] = {"chunk_size": chunk_size, "chunk_overlap": chunk_overlap}

        company_docs_dir = out_dir / "company_documents"
        self._build_company_documents(chunk_dir, company_docs_dir)

        manifest = {
            "version_id": version_id,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "notes": notes,
            "reports_dir": str(reports_dir),
            "subset_csv": str(subset),
            "chunking": stats.pop("chunking"),
            "stats": stats,
            "artifacts": {
                "chunked_reports": str(chunk_dir),
                "company_documents": str(company_docs_dir),
                "bm25": None,
                "vector": None,
            },
        }

        if build_bm25:
            self._build_bm25(chunk_dir, out_dir / "bm25_dbs")
            manifest["artifacts"]["bm25"] = str(out_dir / "bm25_dbs")
        if build_vector:
            self._build_vector(chunk_dir, out_dir / "vector_dbs", company_docs_dir)
            manifest["artifacts"]["vector"] = str(out_dir / "vector_dbs")

        with open(self.manifest_path(version_id), "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        print(
            f"[版本 {version_id}] 完成：{stats['total_chunks']} 个分块 / "
            f"{stats['total_reports']} 份报告 / 覆盖 {stats['total_pages']} 页 → {out_dir}"
        )
        return manifest

    # -------------------------------------------------------------- 统计层
    def _compute_stats(self, chunk_dir: Path) -> Dict:
        per_report: Dict[str, Dict] = {}
        all_lengths: List[int] = []
        total_pages = set()
        for path in sorted(chunk_dir.glob("*.json")):
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            chunks = doc.get("content", {}).get("chunks", [])
            lengths = [len(c.get("text", "")) for c in chunks]
            all_lengths.extend(lengths)
            pages = {(doc.get("metainfo", {}).get("sha1", ""), c.get("page")) for c in chunks}
            total_pages |= pages
            per_report[path.stem] = {
                "chunks": len(chunks),
                "avg_chars": round(statistics.mean(lengths), 1) if lengths else 0,
                "max_chars": max(lengths) if lengths else 0,
                "pages": len(pages),
            }
        return {
            "total_reports": len(per_report),
            "total_chunks": sum(r["chunks"] for r in per_report.values()),
            "total_pages": len(total_pages),
            "avg_chars": round(statistics.mean(all_lengths), 1) if all_lengths else 0,
            "median_chars": statistics.median(all_lengths) if all_lengths else 0,
            "max_chars": max(all_lengths) if all_lengths else 0,
            "min_chars": min(all_lengths) if all_lengths else 0,
            "per_report": per_report,
        }

    # -------------------------------------------------------------- 产物构建
    def _build_company_documents(self, chunk_dir: Path, company_docs_dir: Path) -> None:
        company_docs_dir.mkdir(parents=True, exist_ok=True)
        grouped = _group_reports_by_company(_load_reports(chunk_dir))
        for company, reports in grouped.items():
            doc = {
                "metainfo": {"company_name": company},
                "content": {
                    "chunks": _merge_company_chunks(reports),
                    "pages": _merge_company_pages(reports),
                },
            }
            with open(company_docs_dir / f"{company}.json", "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, indent=2)

    def _build_bm25(self, chunk_dir: Path, bm25_dir: Path) -> None:
        BM25Ingestor().process_reports(chunk_dir, bm25_dir)

    def _build_vector(self, chunk_dir: Path, vector_dir: Path, company_docs_dir: Path) -> None:
        # 延迟导入：VectorDBIngestor 会拉 dashscope，只用 BM25 对比时不必加载
        from finproof.indexing.ingestion import VectorDBIngestor

        VectorDBIngestor().process_reports(chunk_dir, vector_dir, company_docs_dir)

    # -------------------------------------------------------------- 版本查询
    def list_versions(self) -> List[Dict]:
        if not self.versions_dir.exists():
            return []
        items = []
        for path in sorted(self.versions_dir.iterdir()):
            manifest = path / "manifest.json"
            if not manifest.exists():
                continue
            with open(manifest, "r", encoding="utf-8") as f:
                items.append(json.load(f))
        return items

    def load_manifest(self, version_id: str) -> Dict:
        path = self.manifest_path(version_id)
        if not path.exists():
            raise FileNotFoundError(f"版本 {version_id} 不存在：{path}")
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    # -------------------------------------------------------------- 对比层
    def compare_statistics(self, a: str, b: str) -> Dict:
        ma, mb = self.load_manifest(a), self.load_manifest(b)
        sa, sb = ma["stats"], mb["stats"]

        def row(name: str, va, vb) -> Dict:
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                delta = round(vb - va, 2)
                pct = round(delta / va * 100, 1) if va else None
            else:
                delta, pct = None, None
            return {"metric": name, "a": va, "b": vb, "delta": delta, "delta_pct": pct}

        return {
            "a": {"version_id": a, "chunking": ma["chunking"], "created_at": ma["created_at"]},
            "b": {"version_id": b, "chunking": mb["chunking"], "created_at": mb["created_at"]},
            "metrics": [
                row("报告份数", sa["total_reports"], sb["total_reports"]),
                row("分块总数", sa["total_chunks"], sb["total_chunks"]),
                row("覆盖页数", sa["total_pages"], sb["total_pages"]),
                row("平均字符数", sa["avg_chars"], sb["avg_chars"]),
                row("中位字符数", sa["median_chars"], sb["median_chars"]),
                row("最大字符数", sa["max_chars"], sb["max_chars"]),
            ],
            "per_report": {
                name: {
                    "chunks_a": sa["per_report"].get(name, {}).get("chunks"),
                    "chunks_b": sb["per_report"].get(name, {}).get("chunks"),
                    "avg_chars_a": sa["per_report"].get(name, {}).get("avg_chars"),
                    "avg_chars_b": sb["per_report"].get(name, {}).get("avg_chars"),
                }
                for name in sorted(set(sa["per_report"]) | set(sb["per_report"]))
            },
        }

    def _retrieve(self, version_id: str, company: str, query: str, top_k: int, mode: str = "bm25") -> List[Dict]:
        vdir = self.version_dir(version_id)
        manifest = self.load_manifest(version_id)
        if not manifest["artifacts"].get("bm25"):
            raise RuntimeError(f"版本 {version_id} 没有 BM25 索引，无法做检索对比")
        company_docs = vdir / "company_documents"
        if mode == "hybrid":
            if not manifest["artifacts"].get("vector"):
                raise RuntimeError(
                    f"版本 {version_id} 没有向量库（创建时加 --build-vector），无法做 hybrid 对比"
                )
            # 关掉 LLM 重排：A/B 要看的是「检索差异」，不是重排器的随机性
            retriever = HybridRetriever(
                vector_db_dir=vdir / "vector_dbs",
                documents_dir=company_docs,
                bm25_db_dir=vdir / "bm25_dbs",
                use_bm25_db=True,
                llm_reranking=False,
            )
        else:
            retriever = BM25Retriever(vdir / "bm25_dbs", company_docs)
        return retriever.retrieve_by_company_name(company, query, top_n=top_k)

    @staticmethod
    def _result_doc(item: Dict) -> Dict:
        """兼容 `{'document': chunk}` 与直接 chunk 两种返回形态。"""
        return item.get("document", item)

    def compare_retrieval(
        self,
        a: str,
        b: str,
        questions: List[str],
        company: str,
        top_k: int = 10,
        mode: str = "bm25",
    ) -> Dict:
        """同一批问题在两个版本上的 top-k 检索差异。"""
        per_question = []
        page_overlaps, content_overlaps = [], []
        top1_same = 0
        len_a, len_b, ctx_a, ctx_b = [], [], [], []

        for question in questions:
            ra = self._retrieve(a, company, question, top_k, mode)
            rb = self._retrieve(b, company, question, top_k, mode)
            docs_a = [self._result_doc(x) for x in ra]
            docs_b = [self._result_doc(x) for x in rb]

            # 1) 页码层重叠：切分边界变了但「命中的页」是否一样
            pages_a = {_page_key(d) for d in docs_a}
            pages_b = {_page_key(d) for d in docs_b}
            union = pages_a | pages_b
            page_overlap = len(pages_a & pages_b) / len(union) if union else 0.0

            # 2) 内容层重叠：字符 n-gram Jaccard，跨切分边界也能比
            text_a = "\n".join(d.get("text", "") for d in docs_a)
            text_b = "\n".join(d.get("text", "") for d in docs_b)
            content_overlap = _ngram_jaccard(text_a, text_b)

            same_top1 = bool(docs_a and docs_b and _page_key(docs_a[0]) == _page_key(docs_b[0]))

            page_overlaps.append(page_overlap)
            content_overlaps.append(content_overlap)
            top1_same += int(same_top1)
            len_a.append(len(docs_a))
            len_b.append(len(docs_b))
            ctx_a.append(len(text_a))
            ctx_b.append(len(text_b))

            per_question.append({
                "question": question,
                "page_overlap": round(page_overlap, 4),
                "content_overlap": round(content_overlap, 4),
                "top1_same": same_top1,
                "pages_a": sorted({f"{p[1]}" for p in pages_a}),
                "pages_b": sorted({f"{p[1]}" for p in pages_b}),
                "a_top1": {"file": docs_a[0].get("file_name"), "page": docs_a[0].get("page"),
                           "preview": _preview(docs_a[0].get("text", ""))} if docs_a else None,
                "b_top1": {"file": docs_b[0].get("file_name"), "page": docs_b[0].get("page"),
                           "preview": _preview(docs_b[0].get("text", ""))} if docs_b else None,
                "context_chars": {"a": ctx_a[-1], "b": ctx_b[-1]},
            })

        n = len(questions) or 1
        return {
            "a": a, "b": b, "company": company, "top_k": top_k, "mode": mode,
            "summary": {
                "questions": len(questions),
                "avg_page_overlap": round(sum(page_overlaps) / n, 4),
                "avg_content_overlap": round(sum(content_overlaps) / n, 4),
                "top1_agreement_rate": round(top1_same / n, 4),
                "avg_results_a": round(sum(len_a) / n, 2),
                "avg_results_b": round(sum(len_b) / n, 2),
                "avg_context_chars_a": round(sum(ctx_a) / n, 1),
                "avg_context_chars_b": round(sum(ctx_b) / n, 1),
            },
            "per_question": per_question,
        }

    # -------------------------------------------------------------- 报告输出
    def write_report(self, statistics_cmp: Dict, retrieval_cmp: Optional[Dict] = None,
                     output_dir: Optional[Path] = None) -> Dict[str, str]:
        out_dir = Path(output_dir) if output_dir else self.versions_dir / "comparisons"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        a, b = statistics_cmp["a"]["version_id"], statistics_cmp["b"]["version_id"]
        base = out_dir / f"ab_{a}_vs_{b}_{stamp}"

        payload = {"statistics": statistics_cmp, "retrieval": retrieval_cmp}
        json_path = base.with_suffix(".json")
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        ca, cb = statistics_cmp["a"]["chunking"], statistics_cmp["b"]["chunking"]
        lines = [
            f"# 切片版本 A/B 对比：{a} vs {b}",
            "",
            f"- A = `{a}`：chunk_size={ca['chunk_size']} / chunk_overlap={ca['chunk_overlap']}（{statistics_cmp['a']['created_at']}）",
            f"- B = `{b}`：chunk_size={cb['chunk_size']} / chunk_overlap={cb['chunk_overlap']}（{statistics_cmp['b']['created_at']}）",
            "",
            "## 1. 统计对比",
            "",
            "| 指标 | A | B | 差值 | 变化 |",
            "| --- | --- | --- | --- | --- |",
        ]
        for m in statistics_cmp["metrics"]:
            delta = "—" if m["delta"] is None else m["delta"]
            pct = "—" if m["delta_pct"] is None else f"{m['delta_pct']:+.1f}%"
            lines.append(f"| {m['metric']} | {m['a']} | {m['b']} | {delta} | {pct} |")

        lines += ["", "## 2. 分报告分块数", "", "| 报告 | A 分块 | B 分块 | A 均长 | B 均长 |", "| --- | --- | --- | --- | --- |"]
        for name, r in statistics_cmp["per_report"].items():
            lines.append(f"| {name} | {r['chunks_a']} | {r['chunks_b']} | {r['avg_chars_a']} | {r['avg_chars_b']} |")

        if retrieval_cmp:
            s = retrieval_cmp["summary"]
            lines += [
                "",
                "## 3. 检索对比",
                "",
                f"- 公司：{retrieval_cmp['company']}，top-k = {retrieval_cmp['top_k']}，"
                f"问题数 {s['questions']}，检索模式 {retrieval_cmp.get('mode', 'bm25')}",
                f"- Top-k 页码重叠（Jaccard，命中的页是否一样）：**{s['avg_page_overlap']:.2%}**",
                f"- Top-k 内容重叠（字符 3-gram Jaccard，跨切分边界）：**{s['avg_content_overlap']:.2%}**",
                f"- Top-1 一致率（Top-1 落在同一页）：**{s['top1_agreement_rate']:.2%}**",
                f"- 平均返回条数：A {s['avg_results_a']} / B {s['avg_results_b']}",
                f"- 平均 top-k 上下文长度：A {s['avg_context_chars_a']:.0f} 字符 / B {s['avg_context_chars_b']:.0f} 字符",
                "",
                "| 问题 | 页码重叠 | 内容重叠 | Top-1 同页 | A Top-1 | B Top-1 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            for q in retrieval_cmp["per_question"]:
                ta = f"{q['a_top1']['file']} p{q['a_top1']['page']}" if q["a_top1"] else "—"
                tb = f"{q['b_top1']['file']} p{q['b_top1']['page']}" if q["b_top1"] else "—"
                lines.append(
                    f"| {q['question']} | {q['page_overlap']:.0%} | {q['content_overlap']:.0%} | "
                    f"{'✅' if q['top1_same'] else '—'} | {ta} | {tb} |"
                )

            lines += [
                "",
                "## 4. 怎么读这份报告",
                "",
                "- **重叠度高**：切分参数改动对召回影响小，优先选上下文更短（更省 token）的版本。",
                "- **重叠度低但 Top-1 一致率也低**：两个版本给你的是不同的证据，需要人工抽查哪个更贴题。",
                "- **上下文长度**是切分粒度最直接的取舍：块越大上下文越全，但同一 top-k 塞进 prompt 的噪声也越多。",
                "- 本报告**不报准确率**：仓库里的 `questions.json` 没有 gold chunk 标注，任何准确率都会是编造的。",
            ]

        md_path = base.with_suffix(".md")
        md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"json": str(json_path), "markdown": str(md_path)}
