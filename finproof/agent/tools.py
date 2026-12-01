"""Agent 可调用的工具集（Function Calling 的 Python 侧实现）。

每个工具都是「名字 + 描述 + JSON Schema + 可调用函数」，由 ``planner.FinancialAgent``
注册给 LLM。工具本身不调 LLM（``answer_question`` 除外——它是把整条 RAG 流水线当成
一个原子工具来用），返回值统一是字符串，便于直接塞进 tool 消息。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from finproof.observability import traced

MAX_TOOL_CHARS = 6000  # 单个工具结果回填给 LLM 的最大字符数，防止撑爆上下文


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]
    func: Callable[..., str]

    def as_openai_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _dump(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    return text[:MAX_TOOL_CHARS] + ("\n…（已截断）" if len(text) > MAX_TOOL_CHARS else "")


class ToolBox:
    """把 Pipeline 的能力包装成一组工具。检索器按需懒加载，避免冷启动变慢。"""

    def __init__(self, pipeline, memory=None):
        self.pipeline = pipeline
        self.memory = memory
        self._retriever = None
        self._trace: List[Dict[str, Any]] = []
        # 当前会话：由 FinancialAgent.run 注入，供 recall_memory 按 msg-NNN 回溯原文
        self.session_id = "default"

    def set_session(self, session_id: Optional[str]) -> None:
        self.session_id = session_id or "default"

    # ---------- 内部 ----------
    @property
    def retriever(self):
        if self._retriever is None:
            from finproof.retrieval.hybrid import HybridRetriever

            cfg = self.pipeline.run_config
            self._retriever = HybridRetriever(
                vector_db_dir=self.pipeline.paths.vector_db_dir,
                documents_dir=self.pipeline.paths.company_documents_dir,
                bm25_db_dir=self.pipeline.paths.bm25_db_path,
                use_bm25_db=cfg.use_bm25_db,
                # Agent 会自己读片段并决定下一步，这里关掉 LLM 重排：
                # 重排是串行单条调用（实测 28 条候选要 70+ 秒），对「先看证据再答」的 agent 不划算。
                llm_reranking=False,
                use_doc2query=cfg.use_doc2query,
            )
        return self._retriever

    def companies(self) -> List[str]:
        return sorted(p.stem for p in Path(self.pipeline.paths.company_documents_dir).glob("*.json"))

    def _pick_company(self, question: str) -> Optional[str]:
        for name in self.companies():
            if name and name in question:
                return name
        return None

    def _record(self, name: str, args: Dict[str, Any], result: str, seconds: float) -> str:
        self._trace.append(
            {"tool": name, "args": args, "seconds": round(seconds, 2), "preview": result[:400]}
        )
        return result

    # ---------- 工具实现 ----------
    @traced(run_type="tool", name="tool.search_reports")
    def search_reports(self, query: str, company: str = "", top_k: int = 5) -> str:
        company = company or self._pick_company(query) or ""
        if not company:
            return _dump({"error": f"未能从问题中识别公司，可选：{self.companies()}"})
        top_k = max(1, min(int(top_k), 10))
        hits = self.retriever.retrieve_by_company_name(company, query, top_n=top_k)
        chunks = []
        for doc in hits:
            text = (doc.get("text") or "").strip().replace("\n", " ")
            chunks.append(
                {
                    "file": doc.get("file_name", ""),
                    "page": doc.get("page"),
                    "score": doc.get("distance"),
                    "text": text[:900],
                }
            )
        return _dump({"company": company, "query": query, "hits": chunks})

    @traced(run_type="tool", name="tool.answer_question")
    def answer_question(self, question: str, kind: str = "string", company: str = "") -> str:
        q = f"{company} {question}" if company and company not in question else question
        answer = self.pipeline.answer_single_question(q, kind=kind)
        return _dump(
            {
                "final_answer": answer.get("final_answer"),
                "reasoning_summary": answer.get("reasoning_summary"),
                "relevant_pages": answer.get("relevant_pages"),
                "references": answer.get("references") or answer.get("relevant_docs"),
            }
        )

    @traced(run_type="tool", name="tool.compare_companies")
    def compare_companies(self, question: str) -> str:
        answer = self.pipeline.answer_single_question(question, kind="string")
        return _dump(
            {
                "final_answer": answer.get("final_answer"),
                "reasoning_summary": answer.get("reasoning_summary"),
                "relevant_pages": answer.get("relevant_pages"),
            }
        )

    @traced(run_type="tool", name="tool.list_knowledge_base")
    def list_knowledge_base(self) -> str:
        databases = self.pipeline.check_databases()
        reports = {}
        for company in self.companies():
            payload = json.loads((Path(self.pipeline.paths.company_documents_dir) / f"{company}.json").read_text(encoding="utf-8"))
            chunks = payload.get("content", {}).get("chunks", [])
            files = sorted({c.get("file_name", "") for c in chunks if c.get("file_name")})
            reports[company] = {"chunks": len(chunks), "reports": files}
        return _dump({"databases": databases, "companies": reports})

    @traced(run_type="tool", name="tool.recall_memory")
    def recall_memory(self, query: str = "", top_k: int = 3, msg_id: str = "") -> str:
        if self.memory is None:
            return _dump({"error": "本次会话未启用长期记忆"})
        if msg_id:
            turn = self.memory.get_message(self.session_id, msg_id)
            if turn is None:
                return _dump({"error": f"会话 {self.session_id} 中没有编号 {msg_id}"})
            return _dump({"msg_id": msg_id, "role": turn.get("role"), "text": turn.get("text")})
        hits = self.memory.store.search(query, top_k=max(1, min(int(top_k), 8)))
        return _dump(
            {
                "query": query,
                "hits": [
                    {
                        "msg_id": h.msg_id,
                        "role": h.role,
                        "score": round(h.score, 3),
                        "text": h.text[:300],
                    }
                    for h in hits
                ],
                "note": "msg_id 是当时的原文编号，可在会话归档中回溯",
            }
        )

    @traced(run_type="tool", name="tool.read_skill")
    def read_skill(self, name: str) -> str:
        """取出历史会话沉淀的核对方法（Skill），按步骤执行。"""
        from finproof.memory.skill import load_skill

        try:
            skill = load_skill(name)
        except ValueError as exc:
            return _dump({"error": str(exc), "hint": "可用 list_skills 查看已有方法"})
        return _dump(
            {
                "name": skill.name,
                "description": skill.description,
                "steps": skill.steps,
                "source_session": skill.source_session,
            }
        )

    @traced(run_type="tool", name="tool.knowledge_health")
    def knowledge_health(self, max_chunks: int = 20) -> str:
        from finproof.knowledge.health import KnowledgeBaseHealthChecker, load_chunks

        chunks = load_chunks(Path(self.pipeline.paths.documents_dir))[: max(1, int(max_chunks))]
        report = KnowledgeBaseHealthChecker().generate_health_report(chunks, queries=None)
        return _dump(
            {
                "overall_health_score": report.get("overall_health_score"),
                "health_level": report.get("health_level"),
                "coverage_score": report.get("missing_knowledge", {}).get("coverage_score"),
                "freshness_score": report.get("outdated_knowledge", {}).get("freshness_score"),
                "consistency_score": report.get("conflicting_knowledge", {}).get("consistency_score"),
                "recommendations": report.get("recommendations"),
                "sample_note": f"仅抽样 {len(chunks)} 个分块，非全库体检",
            }
        )

    # ---------- 注册 ----------
    def specs(self) -> List[ToolSpec]:
        def wrap(name: str, fn: Callable[..., str]) -> Callable[..., str]:
            def runner(**kwargs) -> str:
                t0 = time.time()
                try:
                    result = fn(**kwargs)
                except Exception as exc:  # noqa: BLE001 - 工具异常要回填给模型而不是中断
                    result = _dump({"error": f"{type(exc).__name__}: {exc}"})
                return self._record(name, kwargs, result, time.time() - t0)

            return runner

        return [
            ToolSpec(
                name="search_reports",
                description=(
                    "在财报知识库中做混合检索（向量 + BM25 + RRF 融合），返回带页码的原文片段（不重排，快）。"
                    "适合查具体数字、口径、原文表述。只能检索已在库中的报告。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索式，尽量包含指标名和时间范围"},
                        "company": {"type": "string", "description": "公司名，可留空由系统从 query 推断"},
                        "top_k": {"type": "integer", "description": "返回片段数，1-10，默认 5"},
                    },
                    "required": ["query"],
                },
                func=wrap("search_reports", self.search_reports),
            ),
            ToolSpec(
                name="answer_question",
                description=(
                    "跑完整的 RAG 问答流水线（检索 + 分题型提示词 + 页码校验），直接产出带引用的最终答案。"
                    "适合可以直接回答的问题；成本比 search_reports 高。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "要回答的问题"},
                        "kind": {
                            "type": "string",
                            "enum": ["string", "number", "boolean", "names"],
                            "description": "期望答案形态，默认 string",
                        },
                        "company": {"type": "string", "description": "公司名，可留空"},
                    },
                    "required": ["question"],
                },
                func=wrap("answer_question", self.answer_question),
            ),
            ToolSpec(
                name="compare_companies",
                description="跨公司对比问答（同一问题分别对多家公司作答再合并）。问题里需写明要对比的公司。",
                parameters={
                    "type": "object",
                    "properties": {"question": {"type": "string", "description": "对比问题"}},
                    "required": ["question"],
                },
                func=wrap("compare_companies", self.compare_companies),
            ),
            ToolSpec(
                name="list_knowledge_base",
                description="列出知识库里有哪些公司、每家公司入库的报告文件与分块数，以及各类索引是否就绪。元信息查询，成本极低。",
                parameters={"type": "object", "properties": {}},
                func=wrap("list_knowledge_base", self.list_knowledge_base),
            ),
            ToolSpec(
                name="recall_memory",
                description=(
                    "从长期记忆（历史对话）召回相关片段；也可传 msg_id 按编号回溯本轮会话的原文。"
                    "摘要里出现的 msg-NNN 编号可用它取回原话核对。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索式（按 msg_id 回溯时可省略）"},
                        "top_k": {"type": "integer", "description": "返回条数，默认 3"},
                        "msg_id": {"type": "string", "description": "原文编号，如 msg-003"},
                    },
                },
                func=wrap("recall_memory", self.recall_memory),
            ),
            ToolSpec(
                name="read_skill",
                description="读取历史会话沉淀的核对方法（Skill）的完整步骤。用户问题与某条方法描述相符时先用它取步骤。",
                parameters={
                    "type": "object",
                    "properties": {"name": {"type": "string", "description": "方法名（见 system prompt 的方法清单）"}},
                    "required": ["name"],
                },
                func=wrap("read_skill", self.read_skill),
            ),
            ToolSpec(
                name="knowledge_health",
                description="知识库健康度抽样体检（覆盖/时效/冲突三项评分）。很慢（会发起多次 LLM 调用），仅在用户明确要求体检时使用。",
                parameters={
                    "type": "object",
                    "properties": {"max_chunks": {"type": "integer", "description": "抽样分块数，默认 20"}},
                },
                func=wrap("knowledge_health", self.knowledge_health),
            ),
        ]
