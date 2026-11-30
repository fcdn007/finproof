"""Agent 层：三层混合智能体（反应式 / 协调层 / 深思熟虑）。

- ``agent.tools``：把知识库能力包装成 function-calling 工具。
- ``agent.planner``：反应式 ReAct 循环。
- ``agent.graph``：LangGraph 编排的三层混合智能体（协调层动态路由）。
"""

from finproof.agent.graph import MODES, HybridAgent  # noqa: F401
from finproof.agent.planner import FinancialAgent, SYSTEM_PROMPT  # noqa: F401
from finproof.agent.tools import ToolBox, ToolSpec  # noqa: F401

__all__ = ["HybridAgent", "FinancialAgent", "ToolBox", "ToolSpec", "SYSTEM_PROMPT", "MODES"]
