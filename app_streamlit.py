"""Streamlit 前端：多轮对话（分级记忆）+ 单题问答。

启动：`streamlit run app_streamlit.py`
"""
import sys
from pathlib import Path

import streamlit as st

# src-layout：把 src/ 加入搜索路径，保证 `streamlit run app_streamlit.py` 能找到 pipeline / memory 等模块
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from pipeline import Pipeline, max_config
from memory import MemoryManager

ROOT_PATH = Path("data/stock_data")


@st.cache_resource
def get_pipeline() -> Pipeline:
    return Pipeline(ROOT_PATH, run_config=max_config)


@st.cache_resource
def get_memory(backend: str, max_turns: int, long_term_k: int) -> MemoryManager:
    return MemoryManager(prefer=backend, max_turns=max_turns, long_term_top_k=long_term_k)


def render_answer(answer:dict) -> None:
    final_answer = answer.get("final_answer", "-")
    st.markdown(
        f"<div style='background:#f6f8fa;padding:14px;border-radius:8px;font-size:17px;'>{final_answer}</div>",
        unsafe_allow_html=True,
    )
    with st.expander("分步推理 / 推理摘要 / 引用"):
        st.markdown("**分步推理：**")
        st.info(answer.get("step_by_step_analysis") or "-")
        st.markdown("**推理摘要：**")
        st.success(answer.get("reasoning_summary") or "-")
        pages = answer.get("relevant_pages") or []
        if pages:
            st.markdown("**相关页面：** " + "、".join(f"第{p}页" for p in pages))
        memory = answer.get("memory") or {}
        if memory:
            st.markdown(
                f"**记忆：** 窗口 {memory.get('turns_in_window', 0)} 轮 / 折叠 {memory.get('turns_folded', 0)} 轮 / "
                f"注入 {memory.get('injected_tokens', 0)} token（朴素全量约 {memory.get('naive_tokens', 0)}）"
            )


st.set_page_config(page_title="RAG-cy 财报问答", layout="wide")

st.markdown("""
<div style='background: linear-gradient(90deg, #7b2ff2 0%, #f357a8 100%); padding: 18px 0; border-radius: 12px; text-align: center;'>
    <h2 style='color: white; margin: 0;'>📊 RAG-cy 企业财报智能问答</h2>
    <div style='color: #fff; font-size: 15px;'>MinerU 解析 · 混合检索(RRF) · LLM 重排 · 分级记忆 · 页码引用</div>
</div>
""", unsafe_allow_html=True)

with st.sidebar:
    st.header("会话设置")
    session_id = st.text_input("会话 ID", value="default")
    backend = st.selectbox("长期记忆后端", ["auto", "sqlite", "es"], index=0, help="auto：优先 Elasticsearch，不可用则降级 SQLite FTS5")
    max_turns = st.slider("短期记忆窗口（轮）", 2, 20, 8)
    long_term_k = st.slider("长期记忆召回条数", 0, 8, 3)
    if st.button("清空当前会话", use_container_width=True):
        get_memory(backend, max_turns, long_term_k).reset_session(session_id)
        st.session_state.pop("messages", None)
        st.success("已清空会话（短期 + 长期）")
    st.caption("省略主语的追问（如「那毛利率呢？」）会自动沿用上一轮的公司。")

pipeline = get_pipeline()
memory = get_memory(backend, max_turns, long_term_k)

tab_chat, tab_single = st.tabs(["💬 多轮对话", "📄 单题问答"])

with tab_chat:
    messages = st.session_state.setdefault("messages", [])
    for item in messages:
        with st.chat_message(item["role"]):
            if item["role"] == "assistant":
                render_answer(item["answer"])
            else:
                st.markdown(item["content"])

    question = st.chat_input("输入问题，例如：中芯国际2024年营业收入是多少？")
    if question:
        messages.append({"role": "user", "content": question})
        with st.chat_message("user"):
            st.markdown(question)
        with st.chat_message("assistant"):
            with st.spinner("检索 + 生成中..."):
                try:
                    answer = pipeline.answer_conversation(
                        question, session_id=session_id, kind="string", memory=memory
                    )
                except Exception as exc:  # noqa: BLE001 - 前端兜底
                    st.error(f"生成答案时出错：{exc}")
                    answer = {"final_answer": "-"}
            render_answer(answer)
        messages.append({"role": "assistant", "answer": answer})

with tab_single:
    user_question = st.text_area("输入问题", "请简要总结中芯国际2024年主营业务的主要内容。", height=90)
    if st.button("生成答案", use_container_width=True) and user_question.strip():
        with st.spinner("正在生成答案，请稍候..."):
            try:
                single = pipeline.answer_single_question(user_question, kind="string")
                render_answer(single)
            except Exception as exc:  # noqa: BLE001
                st.error(f"生成答案时出错：{exc}")
