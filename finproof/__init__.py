"""finproof —— 财报智能问答：每个结论都能回到 PDF 页码。

分层（自下而上）：

- ``parsing``        PDF → Markdown（MinerU 云端 / Docling 本地）
- ``chunking``       切片与 Doc2Query 文本增强
- ``indexing``       向量库（FAISS）+ BM25 索引 + 分词
- ``retrieval``      混合检索（向量 ∥ BM25 + RRF）、LLM 重排
- ``llm``            模型调用（DashScope / OpenAI / Gemini / 本地 vLLM）
- ``qa``             分题型 Prompt、多步取证、答案渲染
- ``agent``          三层混合智能体（LangGraph：协调层 + 反应式 + 深思熟虑）
- ``memory``         短期窗口 + 长期记忆（ES / SQLite）+ 方法库（Skill）
- ``knowledge``      知识版本、健康度、蒸馏
- ``evaluation``     检索与忠实度评估流水线
- ``observability``  调用链追踪（LangSmith 可选）

``pipeline.Pipeline`` 把上面这些串成可增量执行的流水线，``cli`` 提供 ``finproof`` 命令。
"""

__version__ = "0.1.0"
