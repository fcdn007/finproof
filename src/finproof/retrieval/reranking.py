import inspect
import json
import os
import re
import time
from dotenv import load_dotenv
from openai import OpenAI
from finproof.observability import traced
import requests
from finproof.llm import prompts as prompts
from concurrent.futures import ThreadPoolExecutor


# JinaReranker：基于Jina API的重排器，适用于多语言场景
class JinaReranker:
    def __init__(self):
        # 初始化Jina重排API地址和请求头
        self.url = 'https://api.jina.ai/v1/rerank'
        self.headers = self.get_headers()
        
    def get_headers(self):
        # 加载Jina API密钥，组装请求头
        load_dotenv()
        jina_api_key = os.getenv("JINA_API_KEY")    
        headers = {'Content-Type': 'application/json',
                   'Authorization': f'Bearer {jina_api_key}'}
        return headers
    
    def rerank(self, query, documents, top_n = 10):
        # 调用Jina API进行重排，返回top_n相关文档
        data = {
            "model": "jina-reranker-v2-base-multilingual",
            "query": query,
            "top_n": top_n,
            "documents": documents
        }

        response = requests.post(url=self.url, headers=self.headers, json=data)

        return response.json()

# 重排用的 qwen 模型：运行时读取 DASHSCOPE_RERANK_MODEL，便于 .env 里覆盖
# （默认 qwen-plus；如需换模型可用 DASHSCOPE_RERANK_MODEL 覆盖）
_DEFAULT_RERANK_MODEL = "qwen-plus"


def _rerank_model() -> str:
    return os.getenv("DASHSCOPE_RERANK_MODEL") or _DEFAULT_RERANK_MODEL


def _schema_source(schema) -> str:
    """把 pydantic 模型的源码当作 schema 文本写进 system prompt。"""
    return re.sub(r"^ {4}", "", inspect.getsource(schema), flags=re.MULTILINE)


def extract_json_object(text: str):
    """从 LLM 输出里抠出第一个完整的 JSON 对象。

    dashscope 只返回字符串，模型常会在 JSON 前后加解释、或用 ```json 围栏包住，
    因此不能直接 json.loads 整段文本。这里先剥围栏，再从第一个 '{' 开始做括号配对
    （跳过字符串里的括号与转义），配对成功后只解析这一小段。
    """
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(candidate)):
        char = candidate[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(candidate[start:index + 1])
                except json.JSONDecodeError:
                    return None
    return None


def clamp_score(value) -> float:
    """把任意输入收敛到 [0, 1]，非法值按 0 处理。"""
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, score))


def fallback_score(text: str):
    """JSON 解析失败时的兜底：优先找 relevance_score 字段，其次找最后一个 0~1 小数。"""
    if not text:
        return None
    matches = re.findall(r'relevance[_\s]*score\s*[:：=]\s*([0-9]*\.?[0-9]+)', text, flags=re.I)
    if matches:
        return clamp_score(matches[-1])
    decimals = re.findall(r'(?<![\d.])(0(?:\.\d+)?|1(?:\.0+)?)(?![\d.])', text)
    if decimals:
        return clamp_score(decimals[-1])
    return None


# LLMReranker：基于大模型的重排器，支持单条和批量重排
class LLMReranker:
    def __init__(self, provider: str = "dashscope"):
        # 支持 openai/dashscope，默认 dashscope
        self.provider = provider.lower()
        self.llm = self.set_up_llm()
        self.system_prompt_rerank_single_block = prompts.RerankingPrompt.system_prompt_rerank_single_block
        self.system_prompt_rerank_multiple_blocks = prompts.RerankingPrompt.system_prompt_rerank_multiple_blocks
        self.schema_for_single_block = prompts.RetrievalRankingSingleBlock
        self.schema_for_multiple_blocks = prompts.RetrievalRankingMultipleBlocks
        # dashscope 不能像 openai 那样走结构化输出（response_format），
        # 只能把 schema 写进 system prompt，再从纯文本里解析 JSON。
        self.system_prompt_single_block_with_schema = prompts.build_system_prompt(
            self.system_prompt_rerank_single_block, "", _schema_source(self.schema_for_single_block)
        )
        self.system_prompt_multiple_blocks_with_schema = prompts.build_system_prompt(
            self.system_prompt_rerank_multiple_blocks, "", _schema_source(self.schema_for_multiple_blocks)
        )
      
    def set_up_llm(self):
        # 根据 provider 初始化 LLM 客户端
        load_dotenv()
        if self.provider == "openai":
            return OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        elif self.provider == "dashscope":
            import dashscope
            dashscope.api_key = os.getenv("DASHSCOPE_API_KEY")
            return dashscope
        else:
            raise ValueError(f"不支持的 LLM provider: {self.provider}")
    
    @traced(run_type="llm", name="llm.rerank")
    def _dashscope_chat(self, messages, retries: int = 4, base_delay: float = 2.0) -> str:
        """调用 dashscope qwen 模型，返回 assistant 文本。

        dashscope 的 GenerationResponse 是 dict 子类，**调用失败时也会返回对象**：
        status_code != 200，且 output 可能为 None。因此不能直接用
        `'choices' in rsp['output']` 判断——那会在限流时抛
        `TypeError: argument of type 'NoneType' is not iterable`，
        把真正的 429 限流错误彻底掩盖掉。这里按 status_code 分流，
        并对 429/5xx 做指数退避重试。
        """
        last_err = None
        for attempt in range(retries):
            rsp = self.llm.Generation.call(
                model=_rerank_model(),
                messages=messages,
                temperature=0,
                result_format='message'
            )
            status = getattr(rsp, 'status_code', None)
            if status == 200:
                output = rsp.get('output') if hasattr(rsp, 'get') else None
                if isinstance(output, dict) and output.get('choices'):
                    return output['choices'][0]['message']['content']
                raise RuntimeError(f"DashScope 返回格式异常（status=200 但没有 choices）: {rsp}")
            last_err = RuntimeError(
                f"DashScope 调用失败：status={status}, code={getattr(rsp, 'code', None)}, "
                f"message={getattr(rsp, 'message', None)}"
            )
            if status == 429 or (isinstance(status, int) and status >= 500):
                if attempt < retries - 1:
                    time.sleep(base_delay * (2 ** attempt))
                continue
            raise last_err
        raise last_err

    def get_rank_for_single_block(self, query, retrieved_document):
        # 针对单个文本块，调用LLM进行相关性评分
        user_prompt = f'\nHere is the query:\n"{query}"\n\nHere is the retrieved text block:\n"""\n{retrieved_document}\n"""\n'
        if self.provider == "openai":
            completion = self.llm.beta.chat.completions.parse(
                model="gpt-4o-mini",
                temperature=0,
                messages=[
                    {"role": "system", "content": self.system_prompt_rerank_single_block},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=self.schema_for_single_block
            )
            response = completion.choices[0].message.parsed
            response_dict = response.model_dump()
            return response_dict
        elif self.provider == "dashscope":
            content = self._dashscope_chat([
                {"role": "system", "content": self.system_prompt_single_block_with_schema},
                {"role": "user", "content": user_prompt},
            ])
            payload = extract_json_object(content)
            if isinstance(payload, dict) and "relevance_score" in payload:
                return {
                    "relevance_score": clamp_score(payload.get("relevance_score")),
                    "reasoning": str(payload.get("reasoning", "")).strip() or content,
                }
            score = fallback_score(content)
            if score is None:
                # 一个可用数字都没有：不要把块判成 0 分（那等于把它们排到最后），
                # 返回 None 表示「LLM 没给出信息」，由 rerank_documents 退回向量分。
                print(f"[LLMReranker] 警告：单块评分未解析出 JSON 也无可识别分数，"
                      f"该块将退回向量分；原始输出前 200 字：{content[:200]}")
                return {"relevance_score": None, "reasoning": content}
            print(f"[LLMReranker] 警告：单块评分未解析出 JSON，改用兜底分数 {score}；"
                  f"原始输出前 200 字：{content[:200]}")
            return {"relevance_score": score, "reasoning": content}
        else:
            raise ValueError(f"不支持的 LLM provider: {self.provider}")

    def get_rank_for_multiple_blocks(self, query, retrieved_documents):
        # 针对多个文本块，批量调用LLM进行相关性评分
        formatted_blocks = "\n\n---\n\n".join([f'Block {i+1}:\n\n"""\n{text}\n"""' for i, text in enumerate(retrieved_documents)])
        user_prompt = (
            f"Here is the query: \"{query}\"\n\n"
            "Here are the retrieved text blocks:\n"
            f"{formatted_blocks}\n\n"
            f"You should provide exactly {len(retrieved_documents)} rankings, in order."
        )
        if self.provider == "openai":
            completion = self.llm.beta.chat.completions.parse(
                model="gpt-4o-mini",
                temperature=0,
                messages=[
                    {"role": "system", "content": self.system_prompt_rerank_multiple_blocks},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=self.schema_for_multiple_blocks
            )
            response = completion.choices[0].message.parsed
            response_dict = response.model_dump()
            return response_dict
        elif self.provider == "dashscope":
            content = self._dashscope_chat([
                {"role": "system", "content": self.system_prompt_multiple_blocks_with_schema},
                {"role": "user", "content": user_prompt},
            ])
            payload = extract_json_object(content)
            rankings = payload.get("block_rankings") if isinstance(payload, dict) else None
            if not isinstance(rankings, list):
                fallback = fallback_score(content)
                if fallback is None:
                    print(f"[LLMReranker] 警告：多块评分未解析出 JSON 也无可识别分数，"
                          f"整批退回向量分；原始输出前 200 字：{content[:200]}")
                else:
                    print(f"[LLMReranker] 警告：多块评分未解析出 JSON，整批改用兜底分数 "
                          f"{fallback}；原始输出前 200 字：{content[:200]}")
                return {"block_rankings": [
                    {"relevance_score": fallback, "reasoning": content}
                    for _ in retrieved_documents
                ]}
            results = []
            for index in range(len(retrieved_documents)):
                item = rankings[index] if index < len(rankings) and isinstance(rankings[index], dict) else {}
                score = item.get("relevance_score")
                results.append({
                    # 缺分数时给 None（退回向量分），而不是 0 分把该块直接判死
                    "relevance_score": None if score is None else clamp_score(score),
                    "reasoning": str(item.get("reasoning", "")).strip(),
                })
            if len(rankings) != len(retrieved_documents):
                print(f"[LLMReranker] 警告：模型返回 {len(rankings)} 条评分，期望 "
                      f"{len(retrieved_documents)} 条，缺失项退回向量分。")
            return {"block_rankings": results}
        else:
            raise ValueError(f"不支持的 LLM provider: {self.provider}")

    @traced(run_type="chain", name="rerank.documents")
    def rerank_documents(self, query: str, documents: list, documents_batch_size: int = 4, llm_weight: float = 0.7):
        """
        对多个文档分批重排（dashscope 下按 max_workers=1 串行调用，避免 QPS 超限）。
        结合向量相似度和LLM相关性分数，采用加权平均融合。
        参数：
            query: 查询语句
            documents: 待重排的文档列表，每个元素需包含'text'和'distance'
            documents_batch_size: 每批送入LLM的文档数
            llm_weight: LLM分数权重（0-1），其余为向量分数权重
        返回：
            按融合分数降序排序的文档列表
        """
        # 空候选直接返回，避免下面的 min()/max() 对空序列抛 ValueError
        if not documents:
            return []

        # 按batch分组
        doc_batches = [documents[i:i + documents_batch_size] for i in range(0, len(documents), documents_batch_size)]
        vector_weight = 1 - llm_weight

        # distance 的来源并不统一：向量路径是 1/(1+cos) ∈ (0,1]，BM25 路径却是未归一化的原始分（实测能到 17）。
        # 直接与 [0,1] 的 LLM 分数加权时，距离项会压倒 LLM 项（0.3*17=5.1 远大于 0.7*1.0），
        # 排序重新退化为「按距离排」。这里对本批候选做 min-max 归一化，让两项落在同一量级。
        raw_distances = [float(doc.get("distance", 0.0) or 0.0) for doc in documents]
        distance_min, distance_max = min(raw_distances), max(raw_distances)
        distance_span = distance_max - distance_min
        normalized_distance = {
            id(doc): (1.0 if distance_span <= 1e-9 else (float(doc.get("distance", 0.0) or 0.0) - distance_min) / distance_span)
            for doc in documents
        }
        
        if documents_batch_size == 1:
            def process_single_doc(doc):
                # 单文档重排
                ranking = self.get_rank_for_single_block(query, doc['text'])
                
                # LLM 没给出分数时退回向量分：既不让该块被误判为最不相关，也不假装 LLM 有判断
                llm_score = ranking["relevance_score"]
                used_fallback = llm_score is None
                if used_fallback:
                    llm_score = normalized_distance[id(doc)]
                doc_with_score = doc.copy()
                doc_with_score["relevance_score"] = llm_score
                doc_with_score["rerank_fallback"] = used_fallback
                # 计算融合分数：归一化后的距离（越大越相关）与 LLM 分数同向加权
                doc_with_score["combined_score"] = round(
                    llm_weight * llm_score +
                    vector_weight * normalized_distance[id(doc)],
                    4
                )
                return doc_with_score

            # 线程池包装，max_workers=1 保证 dashscope LLM 串行调用，避免 QPS 超限
            with ThreadPoolExecutor(max_workers=1) as executor:
                all_results = list(executor.map(process_single_doc, documents))
                
        else:
            def process_batch(batch):
                # 批量重排
                texts = [doc['text'] for doc in batch]
                rankings = self.get_rank_for_multiple_blocks(query, texts)
                results = []
                block_rankings = rankings.get('block_rankings', [])
                
                if len(block_rankings) < len(batch):
                    print(f"\nWarning: Expected {len(batch)} rankings but got {len(block_rankings)}")
                    for i in range(len(block_rankings), len(batch)):
                        doc = batch[i]
                        print(f"Missing ranking for document on page {doc.get('page', 'unknown')}:")
                        print(f"Text preview: {doc['text'][:100]}...\n")
                    
                    for _ in range(len(batch) - len(block_rankings)):
                        block_rankings.append({
                            "relevance_score": None,  # 缺分数 → 退回向量分
                            "reasoning": "Default ranking due to missing LLM response"
                        })
                
                for doc, rank in zip(batch, block_rankings):
                    llm_score = rank.get("relevance_score")
                    used_fallback = llm_score is None
                    if used_fallback:
                        llm_score = normalized_distance[id(doc)]
                    doc_with_score = doc.copy()
                    doc_with_score["relevance_score"] = llm_score
                    doc_with_score["rerank_fallback"] = used_fallback
                    doc_with_score["combined_score"] = round(
                        llm_weight * llm_score +
                        vector_weight * normalized_distance[id(doc)],
                        4
                    )
                    results.append(doc_with_score)
                return results

            # 线程池包装，max_workers=1 保证 dashscope LLM 串行调用，避免 QPS 超限
            with ThreadPoolExecutor(max_workers=1) as executor:
                batch_results = list(executor.map(process_batch, doc_batches))
            
            # 扁平化结果
            all_results = []
            for batch in batch_results:
                all_results.extend(batch)
        
        # 按融合分数降序排序
        all_results.sort(key=lambda x: x["combined_score"], reverse=True)
        return all_results
