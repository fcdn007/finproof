import json
import logging
from typing import List, Tuple, Dict, Optional, Union
from rank_bm25 import BM25Okapi
from finproof.indexing.tokenization import tokenize_for_bm25
from finproof.observability import traced
import pickle
from pathlib import Path
import faiss
from openai import OpenAI
from dotenv import load_dotenv
import os
import numpy as np
from finproof.retrieval.reranking import LLMReranker
import hashlib
import pandas as pd
import time

_log = logging.getLogger(__name__)


def find_parent_page(pages: List[Dict], chunk: Dict) -> Optional[Dict]:
    """在整页文本里找 chunk 所属的那一页（父文档检索 PDR 用）。

    必须同时匹配 sha1：同一家公司有多份报告，每份都从第 1 页开始，
    只按页码匹配会取到别的报告的同一页。
    """
    if not pages:
        return None
    target_page = chunk.get("page")
    target_sha1 = chunk.get("sha1")
    fallback = None
    for page in pages:
        if page.get("page") != target_page:
            continue
        page_sha1 = page.get("sha1")
        if not target_sha1 or not page_sha1 or page_sha1 == target_sha1:
            return page
        if fallback is None:
            fallback = page
    return fallback


def chunk_location(chunk: Dict) -> Dict:
    """
    从分块取出定位信息。
    Docling 路径有 page；MinerU markdown 路径只有 lines。
    """
    lines = chunk.get("lines")
    if "page" in chunk:
        page = chunk["page"]
    elif lines:
        page = lines[0]
    else:
        raise ValueError("分块缺少 page 和 lines，无法定位来源")
    return {"page": page, "lines": lines}


class BM25Retriever:
    def __init__(self, bm25_db_dir: Path, documents_dir: Path, index_variant: str = "content"):
        # 初始化BM25检索器，指定BM25索引和文档目录
        self.bm25_db_dir = bm25_db_dir
        self.documents_dir = documents_dir
        # content：只用原文建的索引；augmented：Doc2Query「原文 + 生成问题」建的增强索引
        self.index_variant = index_variant

    def _index_path(self, company: str) -> Path:
        suffix = "_aug" if self.index_variant == "augmented" else ""
        return self.bm25_db_dir / f"{company}{suffix}.pkl"
        
    def _find_matching_reports(self, company_name: str) -> List[dict]:
        # 返回 company_name 匹配的合并文档（一家公司一个库，通常只有一份）
        matches = []
        for path in self.documents_dir.glob("*.json"):
            with open(path, 'r', encoding='utf-8') as f:
                doc = json.load(f)
            if doc.get("metainfo", {}).get("company_name") == company_name:
                matches.append(doc)
        return matches

    @traced(run_type="retriever", name="retriever.hybrid")
    def retrieve_by_company_name(self, company_name: str, query: str, top_n: int = 3, return_parent_pages: bool = False) -> List[Dict]:
        # 按公司名检索相关文本块，返回BM25分数最高的top_n个块
        # 检索该公司名下所有报告，跨报告合并后按分数取全局 top_n
        documents = self._find_matching_reports(company_name)
        if not documents:
            raise ValueError(f"No report found with '{company_name}' company name.")
        tokenized_query = tokenize_for_bm25(query)
        all_results = []
        seen_pages = set()
        for document in documents:
            company = document["metainfo"]["company_name"]
            bm25_path = self._index_path(company)
            if not bm25_path.exists():
                _log.warning(f"No BM25 index found for company ({company}, variant={self.index_variant}), skip")
                continue
            with open(bm25_path, 'rb') as f:
                bm25_index = pickle.load(f)
            # 获取文档内容和BM25索引
            chunks = document["content"]["chunks"]
            # markdown 分块产物只有 content.chunks（无 content.pages），这里与 VectorRetriever 保持一致做容错
            pages = document["content"].get("pages", [])
            scores = bm25_index.get_scores(tokenized_query)
            # 索引条目数必须与 chunks 对齐，否则下面 chunks[index] 会越界（旧 BM25 库 + 新分块的典型症状）
            if len(scores) != len(chunks):
                raise RuntimeError(
                    f"BM25 索引与分块数量不一致（索引 {len(scores)} 条 / 当前分块 {len(chunks)} 条），"
                    f"公司 {company} 的 BM25 库已过期，请重建后再试"
                    f"（删除 {bm25_path} 后重跑 process-reports 或 process-questions）"
                )
            actual_top_n = min(top_n, len(scores))
            top_indices = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)[:actual_top_n]
            for index in top_indices:
                score = round(float(scores[index]), 4)
                chunk = chunks[index]
                parent_page = None
                if pages:
                    parent_page = find_parent_page(pages, chunk)
                if return_parent_pages and parent_page:
                    # 同一公司有多份报告，每份都从第 1 页开始，去重与来源标注都必须带上 sha1
                    page_key = (parent_page.get("sha1") or chunk.get("sha1", ""), parent_page["page"])
                    if page_key not in seen_pages:
                        seen_pages.add(page_key)
                        result = {
                            "distance": score,
                            "page": parent_page["page"],
                            "text": parent_page["text"],
                            "sha1": parent_page.get("sha1") or chunk.get("sha1", ""),
                            "file_name": parent_page.get("file_name") or chunk.get("file_name", ""),
                        }
                        all_results.append(result)
                else:
                    loc = chunk_location(chunk)
                    result = {
                        "distance": score,
                        "page": loc["page"],
                        "lines": loc["lines"],
                        "text": chunk["text"],
                        "sha1": chunk.get("sha1", ""),
                        "file_name": chunk.get("file_name", ""),
                    }
                    all_results.append(result)
        # 跨报告合并：按 BM25 分数降序，取全局 top_n
        all_results.sort(key=lambda r: r["distance"], reverse=True)
        return all_results[:top_n]



class VectorRetriever:
    def __init__(self, vector_db_dir: Path, documents_dir: Path, embedding_provider: str = "dashscope"):
        # 初始化向量检索器，加载所有向量库和文档
        self.vector_db_dir = vector_db_dir
        self.documents_dir = documents_dir
        self.all_dbs = self._load_dbs()
        # 默认使用 dashscope 作为 embedding provider
        self.embedding_provider = embedding_provider.lower()
        self.llm = self._set_up_llm()

    def _set_up_llm(self):
        # 根据 embedding_provider 初始化对应的 LLM 客户端
        load_dotenv()
        if self.embedding_provider == "openai":
            llm = OpenAI(
                api_key=os.getenv("OPENAI_API_KEY"),
                timeout=None,
                max_retries=2
            )
            return llm
        elif self.embedding_provider == "dashscope":
            import dashscope
            dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")
            return None  # dashscope 不需要 client 对象
        else:
            raise ValueError(f"不支持的 embedding provider: {self.embedding_provider}")

    def _get_embedding(self, text: str):
        # 根据 embedding_provider 获取文本的向量表示
        if self.embedding_provider == "openai":
            embedding = self.llm.embeddings.create(
                input=text,
                model="text-embedding-3-large"
            )
            return embedding.data[0].embedding
        elif self.embedding_provider == "dashscope":
            import dashscope
            rsp = dashscope.TextEmbedding.call(
                model="text-embedding-v1",
                input=[text]
            )
            # 兼容 dashscope 返回格式，不能用 resp.output，需用 resp['output']
            if 'output' in rsp and 'embeddings' in rsp['output']:
                # 多条输入（本处只有一条）
                emb = rsp['output']['embeddings'][0]
                if emb['embedding'] is None or len(emb['embedding']) == 0:
                    raise RuntimeError(f"DashScope返回的embedding为空，text_index={emb.get('text_index', None)}")
                return emb['embedding']
            elif 'output' in rsp and 'embedding' in rsp['output']:
                # 兼容单条输入格式
                if rsp['output']['embedding'] is None or len(rsp['output']['embedding']) == 0:
                    raise RuntimeError("DashScope返回的embedding为空")
                return rsp['output']['embedding']
            else:
                raise RuntimeError(f"DashScope embedding API返回格式异常: {rsp}")
        else:
            raise ValueError(f"不支持的 embedding provider: {self.embedding_provider}")

    @staticmethod
    def set_up_llm():
        # 静态方法，初始化OpenAI LLM
        load_dotenv()
        llm = OpenAI(
            api_key=os.getenv("OPENAI_API_KEY"),
            timeout=None,
            max_retries=2
        )
        return llm

    def _load_dbs(self):
        # 加载所有向量库和对应文档（一家公司一个库），建立映射
        all_dbs = []
        all_documents_paths = list(self.documents_dir.glob('*.json'))
        for document_path in all_documents_paths:
            try:
                with open(document_path, 'r', encoding='utf-8') as f:
                    document = json.load(f)
            except Exception as e:
                _log.error(f"Error loading JSON from {document_path.name}: {e}")
                continue
            # 用 metainfo['company_name'] 拼接 faiss 文件名
            company = document.get('metainfo', {}).get('company_name', None)
            if not company:
                _log.warning(f"No company_name found in metainfo for document {document_path.name}")
                continue
            faiss_path = self.vector_db_dir / f"{company}.faiss"
            if not faiss_path.exists():
                _log.warning(f"No matching vector DB found for document {document_path.name} (company={company})")
                continue
            try:
                vector_db = faiss.read_index(str(faiss_path))
            except Exception as e:
                _log.error(f"Error reading vector DB for {document_path.name}: {e}")
                continue
            report = {
                "name": company,
                "vector_db": vector_db,
                "document": document
            }
            all_dbs.append(report)
        return all_dbs

    @staticmethod
    def get_strings_cosine_similarity(str1, str2):
        # 计算两个字符串的余弦相似度（通过嵌入）
        llm = VectorRetriever.set_up_llm()
        embeddings = llm.embeddings.create(input=[str1, str2], model="text-embedding-3-large")
        embedding1 = embeddings.data[0].embedding
        embedding2 = embeddings.data[1].embedding
        similarity_score = np.dot(embedding1, embedding2) / (np.linalg.norm(embedding1) * np.linalg.norm(embedding2))
        similarity_score = round(similarity_score, 4)
        return similarity_score

    def _find_matching_reports(self, company_name: str) -> List[dict]:
        # 返回 company_name 匹配的合并文档（一家公司一个库，通常只有一份）
        matches = []
        for report in self.all_dbs:
            metainfo = report.get("document", {}).get("metainfo", {})
            if metainfo.get("company_name") == company_name:
                matches.append(report)
        return matches

    def retrieve_by_company_name(self, company_name: str, query: str, llm_reranking_sample_size: int = None, top_n: int = 3, return_parent_pages: bool = False) -> List[Tuple[str, float]]:
        # 按公司名检索相关文本块，返回向量距离最近的top_n个块
        # 检索该公司名下所有报告，跨报告合并后按相似度取全局 top_n
        target_reports = self._find_matching_reports(company_name)
        if not target_reports:
            _log.error(f"No report found with '{company_name}' company name.")
            raise ValueError(f"No report found with '{company_name}' company name.")
        # 获取 query 的 embedding，支持 openai/dashscope
        embedding = self._get_embedding(query)
        embedding_array = np.array(embedding, dtype=np.float32).reshape(1, -1)
        all_results = []
        seen_pages = set()
        for report in target_reports:
            document = report["document"]
            vector_db = report["vector_db"]
            chunks = document["content"]["chunks"]
            pages = document["content"].get("pages", [])
            actual_top_n = min(top_n, len(chunks))
            distances, indices = vector_db.search(x=embedding_array, k=actual_top_n)
            for distance, index in zip(distances[0], indices[0]):
                distance = round(float(distance), 4)
                chunk = chunks[index]
                parent_page = None
                if pages:
                    parent_page = find_parent_page(pages, chunk)
                if return_parent_pages and parent_page:
                    page_key = (parent_page.get("sha1") or chunk.get("sha1", ""), parent_page["page"])
                    if page_key not in seen_pages:
                        seen_pages.add(page_key)
                        result = {
                            "distance": distance,
                            "page": parent_page["page"],
                            "text": parent_page["text"],
                            "sha1": parent_page.get("sha1") or chunk.get("sha1", ""),
                            "file_name": parent_page.get("file_name") or chunk.get("file_name", ""),
                        }
                        all_results.append(result)
                else:
                    loc = chunk_location(chunk)
                    result = {
                        "distance": distance,
                        "page": loc["page"],
                        "lines": loc["lines"],
                        "text": chunk["text"],
                        "sha1": chunk.get("sha1", ""),
                        "file_name": chunk.get("file_name", ""),
                    }
                    all_results.append(result)
        # 跨报告合并：按相似度（内积越大越相似）降序，取全局 top_n
        all_results.sort(key=lambda r: r["distance"], reverse=True)
        return all_results[:top_n]

    def retrieve_all(self, company_name: str) -> List[Dict]:
        # 检索公司所有文本块，返回全部内容
        target_report = None
        for report in self.all_dbs:
            document = report.get("document", {})
            metainfo = document.get("metainfo")
            if not metainfo:
                continue
            if metainfo.get("company_name") == company_name:
                target_report = report
                break
        
        if target_report is None:
            _log.error(f"No report found with '{company_name}' company name.")
            raise ValueError(f"No report found with '{company_name}' company name.")
        
        document = target_report["document"]
        pages = document["content"]["pages"]
        
        all_pages = []
        for page in sorted(pages, key=lambda p: p["page"]):
            result = {
                "distance": 0.5,
                "page": page["page"],
                "text": page["text"]
            }
            all_pages.append(result)
            
        return all_pages


class HybridRetriever:
    def __init__(
        self,
        vector_db_dir: Path,
        documents_dir: Path,
        bm25_db_dir: Path = None,
        use_bm25_db: bool = False,
        llm_reranking: bool = True,
        use_doc2query: bool = False,
    ):
        # 混合检索器：向量检索（可选 +BM25 检索融合）+ 可选 LLM 重排
        self.vector_retriever = VectorRetriever(vector_db_dir, documents_dir)
        self.use_bm25_db = use_bm25_db
        self.llm_reranking = llm_reranking
        self.use_doc2query = use_doc2query
        if use_bm25_db:
            if bm25_db_dir is None:
                raise ValueError("use_bm25_db=True 时必须提供 bm25_db_dir")
            self.bm25_retriever = BM25Retriever(
                bm25_db_dir, documents_dir,
                index_variant="augmented" if use_doc2query else "content",
            )
        self.reranker = LLMReranker() if llm_reranking else None

    @staticmethod
    def _rrf_fuse(*result_lists: List[List[Dict]], k: int = 60, top_n: int = None) -> List[Dict]:
        """多路检索结果倒数排名融合（Reciprocal Rank Fusion）。

        融合后每个文档的 distance 被归一化到 (0,1]，作为「相似度」供后续 LLM 重排使用。
        """
        scores: Dict[tuple, float] = {}
        docs: Dict[tuple, Dict] = {}
        for results in result_lists:
            for rank, doc in enumerate(results):
                key = (doc.get("page"), tuple(doc.get("lines") or []), doc.get("text", ""))
                scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
                docs[key] = doc
        if not scores:
            return []
        max_score = max(scores.values())
        fused = []
        for key, rrf_score in scores.items():
            merged = dict(docs[key])
            merged["distance"] = round(rrf_score / max_score, 4)
            fused.append(merged)
        fused.sort(key=lambda d: d["distance"], reverse=True)
        if top_n is not None:
            fused = fused[:top_n]
        return fused

    def retrieve_all(self, company_name: str) -> List[Dict]:
        # full_context 模式：返回公司全部页面，不做混合检索/重排
        return self.vector_retriever.retrieve_all(company_name)

    def retrieve_by_company_name(
        self, 
        company_name: str, 
        query: str, 
        llm_reranking_sample_size: int = 28,
        recall_expansion: int = 2,
        documents_batch_size: int = 10,
        top_n: int = 6,
        llm_weight: float = 0.7,
        return_parent_pages: bool = False
    ) -> List[Dict]:
        """
        使用混合检索方法进行检索和重排。

        参数：
            company_name: 需要检索的公司名称
            query: 检索查询语句
            llm_reranking_sample_size: 进入 LLM 重排的候选池大小（融合后再截断到这个数）
            recall_expansion: 召回放大倍数。向量/BM25 各自先取 sample_size*倍数 的候选再 RRF 融合，
                否则重排池只是各链路 top-N 的交集，排在 N 之后的候选永远没有翻盘机会
            documents_batch_size: 每次送入LLM重排的文档数
            top_n: 最终返回的重排结果数量
            llm_weight: LLM分数权重（0-1）
            return_parent_pages: 是否返回完整页面（而非分块）

        返回：
            经过重排的文档字典列表，包含分数
        """
        t0 = time.time()
        # 召回放大：两条链路各自多取一些候选，融合后再截断到重排池大小，
        # 这样只在某一路召回里排到 N 名之后的块也有机会进入重排。
        recall_n = max(llm_reranking_sample_size, llm_reranking_sample_size * max(1, recall_expansion))
        # 首先用向量检索器获取初步结果
        print(f"[计时] [HybridRetriever] 开始向量检索（召回放大 x{max(1, recall_expansion)}，取 {recall_n} 条）...")
        vector_results = self.vector_retriever.retrieve_by_company_name(
            company_name=company_name,
            query=query,
            top_n=recall_n,
            return_parent_pages=return_parent_pages
        )
        t1 = time.time()
        print(f"[计时] [HybridRetriever] 向量检索耗时: {t1-t0:.2f} 秒")

        # 可选：融合 BM25 检索结果（真正的「混合」检索）
        if self.use_bm25_db:
            print("[计时] [HybridRetriever] 开始BM25检索 ...")
            bm25_results = self.bm25_retriever.retrieve_by_company_name(
                company_name=company_name,
                query=query,
                top_n=recall_n,
                return_parent_pages=return_parent_pages
            )
            t2 = time.time()
            print(f"[计时] [HybridRetriever] BM25检索耗时: {t2-t1:.2f} 秒")
            candidates = self._rrf_fuse(vector_results, bm25_results, top_n=llm_reranking_sample_size)
            print(f"[计时] [HybridRetriever] RRF融合后候选数: {len(candidates)}")
        else:
            candidates = vector_results[:llm_reranking_sample_size]

        # 可选：LLM 重排
        if not self.llm_reranking:
            return candidates[:top_n]

        rerank_start = time.time()
        print("[计时] [HybridRetriever] 开始LLM重排 ...")
        reranked_results = self.reranker.rerank_documents(
            query=query,
            documents=candidates,
            documents_batch_size=documents_batch_size,
            llm_weight=llm_weight
        )
        rerank_end = time.time()
        print(f"[计时] [HybridRetriever] LLM重排耗时: {rerank_end-rerank_start:.2f} 秒")
        print(f"[计时] [HybridRetriever] 总耗时: {rerank_end-t0:.2f} 秒")
        return reranked_results[:top_n]
