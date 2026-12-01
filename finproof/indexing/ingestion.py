import os
import json
import pickle
from typing import List, Union, Dict
from pathlib import Path
from tqdm import tqdm
import hashlib

from dotenv import load_dotenv
from openai import OpenAI
from rank_bm25 import BM25Okapi
from finproof.indexing.tokenization import tokenize_for_bm25
from finproof.chunking.doc2query import build_augmented_text
import faiss
import numpy as np
from tenacity import retry, wait_fixed, stop_after_attempt
import dashscope
from dashscope import TextEmbedding


def _load_reports(all_reports_dir: Path) -> List[dict]:
    """加载目录下所有分块报告 JSON，按文件名排序保证顺序稳定。"""
    reports = []
    for path in sorted(all_reports_dir.glob("*.json")):
        with open(path, 'r', encoding='utf-8') as f:
            reports.append(json.load(f))
    return reports


def _group_reports_by_company(reports: List[dict]) -> Dict[str, List[dict]]:
    """把分块报告按 company_name 分组，一家公司一组。"""
    grouped: Dict[str, List[dict]] = {}
    for report in reports:
        company = report.get("metainfo", {}).get("company_name", "")
        if not company:
            continue
        grouped.setdefault(company, []).append(report)
    # 组内按 sha1 排序，保证合并后的分块顺序稳定
    for company in grouped:
        grouped[company].sort(key=lambda r: r.get("metainfo", {}).get("sha1", ""))
    return grouped


def _merge_company_chunks(reports: List[dict]) -> List[dict]:
    """把一家公司的所有报告分块合并，每个分块标注来源 sha1/file_name。"""
    merged = []
    for report in reports:
        metainfo = report.get("metainfo", {})
        sha1 = metainfo.get("sha1", "")
        file_name = metainfo.get("file_name", "")
        for chunk in report.get("content", {}).get("chunks", []):
            text = chunk.get("text", "")
            if not text.strip():
                continue
            merged.append({
                "sha1": sha1,
                "file_name": file_name,
                "page": chunk.get("page"),
                "lines": chunk.get("lines"),
                "text": text,
                # Doc2Query 生成的提问要跟着分块走，否则增强索引拿不到
                "generated_questions": chunk.get("generated_questions") or [],
            })
    return merged


def _merge_company_pages(reports: List[dict]) -> List[dict]:
    """把一家公司所有报告的整页文本合并（父文档检索 PDR 用）。

    每页带上来源 sha1/file_name：多份报告都有「第 3 页」，只按页码匹配会串号。
    """
    merged = []
    for report in reports:
        metainfo = report.get("metainfo", {})
        sha1 = metainfo.get("sha1", "")
        file_name = metainfo.get("file_name", "")
        for page in report.get("content", {}).get("pages", []):
            text = page.get("text", "")
            if not text.strip():
                continue
            merged.append({
                "sha1": sha1,
                "file_name": file_name,
                "page": page.get("page"),
                "text": text,
            })
    return merged


# BM25Ingestor：BM25索引构建与保存工具
class BM25Ingestor:
    def __init__(self):
        pass

    def create_bm25_index(self, chunks: List[str]) -> BM25Okapi:
        """从文本块列表创建BM25索引"""
        tokenized_chunks = [tokenize_for_bm25(chunk) for chunk in chunks]
        return BM25Okapi(tokenized_chunks)
    
    def process_reports(self, all_reports_dir: Path, output_dir: Path, use_generated_questions: bool = False):
        """
        批量处理所有报告：按 company_name 分组，把一家公司的所有报告分块
        合并后生成一个 BM25 索引（一家公司一个库）。

        `use_generated_questions=True` 时改用 Doc2Query 增强索引：每个文档是
        「原文 + 生成的问题」，文档数仍与 chunk 数严格 1:1，索引落盘为 `{公司}_aug.pkl`。
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        reports = _load_reports(all_reports_dir)
        grouped = _group_reports_by_company(reports)

        for company, company_reports in tqdm(grouped.items(), desc="Processing companies for BM25"):
            merged_chunks = _merge_company_chunks(company_reports)
            if use_generated_questions:
                text_chunks = [build_augmented_text(chunk) for chunk in merged_chunks]
            else:
                text_chunks = [chunk["text"] for chunk in merged_chunks]
            bm25_index = self.create_bm25_index(text_chunks)
            suffix = "_aug" if use_generated_questions else ""
            output_file = output_dir / f"{company}{suffix}.pkl"
            with open(output_file, 'wb') as f:
                pickle.dump(bm25_index, f)

        print(f"Processed {len(grouped)} companies from {len(reports)} reports")

# VectorDBIngestor：向量库构建与保存工具
class VectorDBIngestor:
    def __init__(self):
        # 初始化DashScope API Key
        dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")

    @retry(wait=wait_fixed(20), stop=stop_after_attempt(2))
    def _get_embeddings(self, text: Union[str, List[str]], model: str = "text-embedding-v1") -> List[float]:
        # 获取文本或文本块的嵌入向量，支持重试（使用阿里云DashScope，分批处理）
        if isinstance(text, str) and not text.strip():
            raise ValueError("Input text cannot be an empty string.")
        
        # 保证 input 为一维字符串列表或单个字符串
        if isinstance(text, list):
            text_chunks = text
        else:
            text_chunks = [text]

        # 类型检查，确保每一项都是字符串
        if not all(isinstance(x, str) for x in text_chunks):
            raise ValueError("所有待嵌入文本必须为字符串类型！实际类型: {}".format([type(x) for x in text_chunks]))

        # 过滤空字符串
        text_chunks = [x for x in text_chunks if x.strip()]
        if not text_chunks:
            raise ValueError("所有待嵌入文本均为空字符串！")
        embeddings = []
        MAX_BATCH_SIZE = 25
        LOG_FILE = 'embedding_error.log'
        for i in range(0, len(text_chunks), MAX_BATCH_SIZE):
            batch = text_chunks[i:i+MAX_BATCH_SIZE]
            resp = TextEmbedding.call(
                model=TextEmbedding.Models.text_embedding_v1,
                input=batch
            )
            # 兼容单条和多条输入
            if 'output' in resp and 'embeddings' in resp['output']:
                for emb in resp['output']['embeddings']:
                    if emb['embedding'] is None or len(emb['embedding']) == 0:
                        error_text = batch[emb.text_index] if hasattr(emb, 'text_index') else None
                        with open(LOG_FILE, 'a', encoding='utf-8') as f:
                            f.write(f"DashScope返回的embedding为空，text_index={getattr(emb, 'text_index', None)}，文本内容如下：\n{error_text}\n{'-'*60}\n")
                        raise RuntimeError(f"DashScope返回的embedding为空，text_index={getattr(emb, 'text_index', None)}，文本内容已写入 {LOG_FILE}")
                    embeddings.append(emb['embedding'])
            elif 'output' in resp and 'embedding' in resp['output']:
                if resp['output']['embedding'] is None or len(resp['output']['embedding']) == 0:
                    with open(LOG_FILE, 'a', encoding='utf-8') as f:
                        f.write("DashScope返回的embedding为空，文本内容如下：\n{}\n{}\n".format(batch[0] if batch else None, '-'*60))
                    raise RuntimeError("DashScope返回的embedding为空，文本内容已写入 {}".format(LOG_FILE))
                embeddings.append(resp.output.embedding)
            else:
                raise RuntimeError(f"DashScope embedding API返回格式异常: {resp}")
        return embeddings

    def _create_vector_db(self, embeddings: List[float]):
        # 用faiss构建向量库，采用内积（余弦距离）
        embeddings_array = np.array(embeddings, dtype=np.float32)
        dimension = len(embeddings[0])
        index = faiss.IndexFlatIP(dimension)  # Cosine distance
        index.add(embeddings_array)
        return index
    
    def process_reports(self, all_reports_dir: Path, output_dir: Path, company_docs_dir: Path = None):
        # 批量处理所有报告：按 company_name 分组，合并分块后写合并文档 + 建一个 faiss 向量库
        output_dir.mkdir(parents=True, exist_ok=True)
        reports = _load_reports(all_reports_dir)
        grouped = _group_reports_by_company(reports)

        for company, company_reports in tqdm(grouped.items(), desc="Processing companies for FAISS"):
            merged_chunks = _merge_company_chunks(company_reports)
            merged_pages = _merge_company_pages(company_reports)

            # 写合并后的公司文档（检索时用它把 faiss index 映射回 chunk 及来源 sha1）
            if company_docs_dir is not None:
                company_docs_dir.mkdir(parents=True, exist_ok=True)
                company_doc = {
                    "metainfo": {"company_name": company},
                    "content": {"chunks": merged_chunks, "pages": merged_pages},
                }
                doc_path = company_docs_dir / f"{company}.json"
                with open(doc_path, 'w', encoding='utf-8') as f:
                    json.dump(company_doc, f, ensure_ascii=False, indent=2)

            # 嵌入并建 faiss（文本截断到 2048 字符，与旧逻辑一致）
            text_chunks = [c["text"][:2048] for c in merged_chunks]
            embeddings = self._get_embeddings(text_chunks)
            index = self._create_vector_db(embeddings)
            faiss.write_index(index, str(output_dir / f"{company}.faiss"))

        print(f"Processed {len(grouped)} companies from {len(reports)} reports")