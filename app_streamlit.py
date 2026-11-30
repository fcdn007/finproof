import sys
from pathlib import Path

import streamlit as st

# src-layout：把 src/ 加入搜索路径，保证 `streamlit run app_streamlit.py` 能找到 ragcy
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from ragcy.pipeline import Pipeline, max_config

# 你可以让 root_path 固定，也可以让用户输入
root_path = Path("data/stock_data")
pipeline = Pipeline(root_path, run_config=max_config)

st.set_page_config(page_title="RAG Challenge 2", layout="wide")

# 页面标题
st.markdown("""
<div style='background: linear-gradient(90deg, #7b2ff2 0%, #f357a8 100%); padding: 20px 0; border-radius: 12px; text-align: center;'>
    <h2 style='color: white; margin: 0;'>🚀 RAG Challenge 2</h2>
    <div style='color: #fff; font-size: 16px;'>基于深度RAG系统，由RTX 5080 GPU加速 | 支持多公司年报问答 | 向量检索+LLM推理+GPT-4o</div>
</div>
""", unsafe_allow_html=True)

# 左侧输入区
with st.sidebar:
    st.header("查询设置")
    # 仅单问题输入
    user_question = st.text_area("输入问题", "请简要总结公司2022年主营业务的主要内容。", height=80)
    submit_btn = st.button("生成答案", use_container_width=True)

# 右侧主内容区
st.markdown("<h3 style='margin-top: 24px;'>检索结果</h3>", unsafe_allow_html=True)

if submit_btn and user_question.strip():
    with st.spinner("正在生成答案，请稍候..."):
        try:
            answer = pipeline.answer_single_question(user_question, kind="string")
            step_by_step = answer.get("step_by_step_analysis", "-")
            reasoning_summary = answer.get("reasoning_summary", "-")
            relevant_lines = answer.get("relevant_lines") or []
            relevant_pages = answer.get("relevant_pages", [])
            final_answer = answer.get("final_answer", "-")
            st.markdown("**分步推理：**")
            st.info(step_by_step)
            st.markdown("**推理摘要：**")
            st.success(reasoning_summary)
            if any(relevant_lines):
                locations = [f"{item[0]}-{item[1]}行" for item in relevant_lines if item]
                st.markdown("**相关位置：** " + "、".join(locations))
            else:
                st.markdown("**相关页面：** " + "、".join(f"第{page}页" for page in relevant_pages))
            st.markdown("**最终答案：**")
            st.markdown(f"<div style='background:#f6f8fa;padding:16px;border-radius:8px;font-size:18px;'>{final_answer}</div>", unsafe_allow_html=True)
        except Exception as e:
            st.error(f"生成答案时出错: {e}")
else:
    st.info("请在左侧输入问题并点击【生成答案】") 