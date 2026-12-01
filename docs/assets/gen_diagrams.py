#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate deep-color tech diagrams for the finproof project (SVG, 1600x1000).

Usage: python3 gen_diagrams.py [outdir]
Outputs: architecture.svg, rag_pipeline.svg, agent_workflow.svg,
         memory.svg, eval_chart.svg
Requires only the Python standard library.
"""
import sys
from pathlib import Path

OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent

W, H = 1600, 1000
BG = "#0B1020"
PANEL = "#121A2F"
PANEL_D = "#0E1526"
BORDER = "#26324F"
CYAN = "#38BDF8"
VIOLET = "#A78BFA"
GREEN = "#34D399"
AMBER = "#FBBF24"
ROSE = "#FB7185"
TXT = "#E6EDF7"
MUT = "#8DA2BC"
FONT = 'Microsoft YaHei, SimHei, DejaVu Sans, sans-serif'
MONO = 'DejaVu Sans Mono, monospace'


def esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def svg_open(grad_defs: str = "") -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
            f'viewBox="0 0 {W} {H}" font-family="{FONT}">\n'
            f'<rect width="{W}" height="{H}" fill="{BG}"/>\n'
            f'<defs>{grad_defs}</defs>\n')


def grad(name, c1, c2) -> str:
    return (f'<linearGradient id="{name}" x1="0" y1="0" x2="1" y2="1">'
            f'<stop offset="0" stop-color="{c1}"/><stop offset="1" stop-color="{c2}"/>'
            f'</linearGradient>')


def rrect(x, y, w, h, r=12, fill=PANEL, stroke=BORDER, sw=1.5, dash=None, opacity=None) -> str:
    o = f' opacity="{opacity}"' if opacity else ""
    d = f' stroke-dasharray="{dash}"' if dash else ""
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d}{o}/>')


def txt(x, y, s, size=16, fill=TXT, weight="normal", anchor="start", font=FONT, ls=None) -> str:
    a = f' text-anchor="{anchor}"' if anchor != "start" else ""
    w = f' font-weight="{weight}"' if weight != "normal" else ""
    l = f' letter-spacing="{ls}"' if ls else ""
    return (f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" '
            f'font-family="{font}"{a}{w}{l}>{esc(s)}</text>')


def box(x, y, w, h, title, sub="", accent=CYAN, tsize=19, ssize=14, fill=PANEL):
    s = rrect(x, y, w, h, fill=fill)
    s += f'<rect x="{x}" y="{y}" width="{w}" height="4" rx="2" fill="{accent}"/>'
    s += txt(x + w / 2, y + 38, title, tsize, TXT, "bold", "middle")
    if sub:
        lines = sub.split("\n")
        yy = y + 64
        for ln in lines:
            s += txt(x + w / 2, yy, ln, ssize, MUT, "normal", "middle")
            yy += 22
    return s


_arrow_id = [0]


def arrow(x1, y1, x2, y2, color=MUT, w=2.5, dash=None) -> str:
    _arrow_id[0] += 1
    mid = _arrow_id[0]
    d = f' stroke-dasharray="{dash}"' if dash else ""
    m = f'<marker id="arr{mid}" viewBox="0 0 10 10" refX="9" refY="5" ' \
        f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">' \
        f'<path d="M0,0 L10,5 L0,10 z" fill="{color}"/></marker>'
    return m + f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" ' \
               f'stroke-width="{w}" marker-end="url(#arr{mid})"{d}/>'


def title(main, sub):
    s = txt(48, 58, main, 38, "#FFFFFF", "bold")
    s += txt(48, 96, sub, 17, MUT)
    return s


def footer(path):
    return txt(W - 48, H - 26, path, 13, "#5B6B84", anchor="end")


# ---------------------------------------------------------------- architecture
def architecture():
    s = svg_open(grad("gcy", CYAN, "#0EA5E9") + grad("gvi", VIOLET, "#7C3AED")
                 + grad("ggr", GREEN, "#10B981"))
    s += title("finproof · 系统架构",
               "企业级财报智能问答系统 —— 前后端分离 · JWT 多用户 · RAG + Agent + 分级记忆 · 可观测")
    LX, LW = 48, 1504
    LBLW = 190          # left label column width
    CX = LX + LBLW + 16  # content start
    CW = LX + LW - CX - 20  # content width

    def row_boxes(y, h, items, gap=14, tsize=18, ssize=13.5):
        n = len(items)
        w = (CW - (n - 1) * gap) / n
        x = CX
        out = ""
        for t_, sub, ac in items:
            out += box(x, y, w, h, t_, sub, ac, tsize, ssize)
            x += w + gap
        return out

    # Layer 1 client
    y = 140; h = 130
    s += rrect(LX, y, LW, h, fill=PANEL_D)
    s += txt(LX + 28, y + 52, "客户端", 26, CYAN, "bold")
    s += txt(LX + 28, y + 78, "Next.js 15 · Tailwind", 14, MUT)
    s += row_boxes(y + 22, h - 44, [
        ("登录门 AuthGate", "JWT 注册 / 登录", CYAN),
        ("对话页  /", "SSE 流式 · 轨迹 · 引用", CYAN),
        ("知识库页  /kb", "统计 · 方法库 · 评估 · 文件管理", CYAN),
        ("鉴权封装 lib/auth.ts", "Bearer 注入 · 401 自动登出", CYAN)])
    # arrow L1 -> L2
    s += arrow(W / 2, y + h + 6, W / 2, y + h + 42, MUT)
    s += txt(W / 2 + 14, y + h + 30, "HTTP · SSE · JWT Bearer", 14, MUT)
    # Layer 2 backend
    y2 = 312; h2 = 130
    s += rrect(LX, y2, LW, h2, fill=PANEL_D)
    s += txt(LX + 28, y2 + 52, "服务层", 26, VIOLET, "bold")
    s += txt(LX + 28, y2 + 78, "FastAPI  :8000", 14, MUT)
    s += row_boxes(y2 + 22, h2 - 44, [
        ("Auth 路由", "/api/v1/auth/*", VIOLET),
        ("用户管理", "/users（管理员）", VIOLET),
        ("对话流", "/chat/stream · SSE", VIOLET),
        ("知识库 / 评估", "/kb · /eval · REST", VIOLET),
        ("KB 文件管理", "上传 / 替换 / 删除 · 重建", VIOLET),
        ("JWT 鉴权中间件", "会话隔离 用户ID::会话", VIOLET)], gap=12, tsize=17)
    s += arrow(W / 2, y2 + h2 + 6, W / 2, y2 + h2 + 42, MUT)
    s += txt(W / 2 + 14, y2 + h2 + 30, "函数调用（pip install -e . → import finproof）", 14, MUT)
    # Layer 3 engine
    y3 = 488; h3 = 280
    s += rrect(LX, y3, LW, h3, fill=PANEL_D)
    s += txt(LX + 28, y3 + 52, "引擎层", 26, GREEN, "bold")
    s += txt(LX + 28, y3 + 78, "finproof 核心包", 14, MUT)
    eboxes = [("解析 parsing", "MinerU / Docling", CYAN),
              ("分块 chunking", "页标记 · Doc2Query", CYAN),
              ("索引 indexing", "向量 + 稀疏索引", CYAN),
              ("检索 retrieval", "双路召回 + RRF + 重排", CYAN),
              ("问答 qa", "分题型 · 引用校验", GREEN),
              ("Agent", "LangGraph 三层混合", GREEN),
              ("记忆 memory", "短期 + 长期 + Skill", GREEN),
              ("运维 knowledge", "健康度 · 蒸馏 · 版本", VIOLET),
              ("评估 evaluation", "Hit@k · MRR · NDCG", VIOLET)]
    n_col = 5
    gap = 12
    bw = (CW - (n_col - 1) * gap) / n_col
    bh = 88
    x0, y0 = CX, y3 + 30
    for i, (t_, sub, ac) in enumerate(eboxes):
        col = i % n_col
        row = i // n_col
        xx = x0 + col * (bw + gap)
        yy = y0 + row * (bh + 16)
        s += box(xx, yy, bw, bh, t_, sub, ac, 17, 13.5)
    # Layer 4 storage
    y4 = 808; h4 = 120
    s += rrect(LX, y4, LW, h4, fill=PANEL_D)
    s += txt(LX + 28, y4 + 50, "存储层", 26, AMBER, "bold")
    s += txt(LX + 28, y4 + 76, "data/stock_data", 14, MUT)
    s += row_boxes(y4 + 24, h4 - 48, [
        ("FAISS", "向量库", CYAN),
        ("BM25", "稀疏索引", CYAN),
        ("Elasticsearch", "长期记忆 · IK 分词", AMBER),
        ("SQLite FTS5", "降级 · 用户库", AMBER),
        ("本地文件", "PDF · Markdown · JSON", MUT)], gap=12, tsize=18)
    s += arrow(W / 2, y3 + h3 + 6, W / 2, y4 - 6, MUT)
    s += txt(W / 2 + 14, y3 + h3 + 34, "读写（索引 / 记忆 / 产物）", 14, MUT)
    s += footer("docs/assets/architecture.svg")
    return s + "</svg>"


# ---------------------------------------------------------------- rag pipeline
def rag_pipeline():
    s = svg_open(grad("gcy", CYAN, "#0EA5E9") + grad("gvi", VIOLET, "#7C3AED")
                 + grad("ggr", GREEN, "#10B981") + grad("gam", AMBER, "#F59E0B"))
    s += title("RAG 数据流水线",
               "本地财报 PDF → 带页码引用的答案 —— 解析 · 分块 · 双路索引 · RRF 融合 · LLM 重排 · 分题型生成")
    stages = [
        ("① 原始财报", "pdf_reports/*.pdf\n9 份年报", CYAN),
        ("② MinerU 解析", "云端精准解析\n>200 页自动本地拆分\n→ 03_reports_markdown", CYAN),
        ("③ 页标记分块", "30 行 / 5 行重叠\nSmall-to-Big", CYAN),
        ("④ 双路索引", "BM25 + FAISS\n按公司路由", GREEN),
        ("⑤ 检索融合", "双路召回 Top-60\nRRF 融合 Top-30", VIOLET),
        ("⑥ 重排 + 生成", "LLM 重排 Top-10\n分题型 Prompt + CoT\n→ 带页码引用答案", AMBER),
    ]
    y = 360; h = 200
    n = len(stages)
    gap = 36
    x0 = 60
    avail = 1600 - x0 * 2
    bw = (avail - (n - 1) * gap) / n
    x = x0
    for i, (t_, sub, ac) in enumerate(stages):
        s += box(x, y, bw, h, t_, sub, ac, 19, 14.5)
        if i < n - 1:
            s += arrow(x + bw + 4, y + h / 2, x + bw + gap - 4, y + h / 2, "#4A5B7A")
        x += bw + gap
    # top branch: doc2query
    s += box(700, 150, 340, 120, "Doc2Query 问题扩写", "为每个 chunk 生成候选问题\n增强稀疏/向量索引", GREEN, 19, 14)
    s += arrow(870, 270, 870, 360, GREEN, dash="6 6")
    s += arrow(700, 210, 640, 210, "#4A5B7A")
    s += arrow(640, 210, 640, 360, "#4A5B7A")
    s += txt(590, 190, "生成问题", 14, MUT)
    # bottom branch: eval
    s += box(1060, 660, 380, 130, "自动化评估 eval", "Hit@1/3/5/10 · MRR · NDCG@10\nLangSmith 可选上报", VIOLET, 19, 14)
    s += arrow(1160, 560, 1160, 660, VIOLET, dash="6 6")
    s += txt(1174, 620, "回灌指标", 14, MUT)
    # entry note
    s += rrect(48, 660, 320, 130, fill=PANEL_D)
    s += txt(72, 700, "三个问答入口", 18, TXT, "bold")
    s += txt(72, 732, "process-questions（批处理）", 14, MUT)
    s += txt(72, 756, "chat（多轮 + 记忆）", 14, MUT)
    s += txt(72, 780, "agent（三层混合智能体）", 14, MUT)
    s += footer("docs/assets/rag_pipeline.svg")
    return s + "</svg>"


# ---------------------------------------------------------------- agent workflow
def agent_workflow():
    s = svg_open(grad("gcy", CYAN, "#0EA5E9") + grad("gvi", VIOLET, "#7C3AED")
                 + grad("ggr", GREEN, "#10B981"))
    s += title("混合 Agent 决策流程",
               "LangGraph 三层架构 —— 协调层路由 · 反应式即时响应 · 深思熟虑多步分析 · 7 个知识库工具")
    # entry
    s += box(48, 180, 220, 90, "用户问题", "自然语言提问", CYAN, 21, 15)
    s += arrow(268, 225, 360, 225, "#4A5B7A")
    # assess diamond
    cx, cy = 560, 225
    s += f'<polygon points="{cx},{cy-85} {cx+110},{cy} {cx},{cy+85} {cx-110},{cy}" fill="{PANEL}" stroke="{VIOLET}" stroke-width="2"/>'
    s += txt(cx, cy - 6, "协调层", 20, VIOLET, "bold", "middle")
    s += txt(cx, cy + 20, "assess 模式判断", 15, TXT, "normal", "middle")
    # reactive branch (top right)
    s += txt(820, 170, "简单 / 即时", 16, MUT, "normal", "middle")
    s += arrow(cx + 110, cy - 40, 830, 160, GREEN)
    s += box(720, 110, 250, 100, "反应式 reactive", "直接工具调用 → 即时回答", GREEN, 20, 14)
    # deliberative branch (bottom right)
    s += arrow(cx + 110, cy + 40, 830, 360, VIOLET)
    s += txt(830, 330, "复杂 / 多步", 16, MUT, "normal", "middle")
    steps = [("plan", "制定计划", 170), ("execute", "执行（调用工具）", 220), ("synthesize", "综合结论", 200)]
    xx = 720
    for i, (t_, sub, w_) in enumerate(steps):
        s += box(xx, 380, w_, 90, t_, sub, VIOLET, 18, 14)
        if i < len(steps) - 1:
            s += arrow(xx + w_, 425, xx + w_ + 36, 425, "#4A5B7A")
        xx += w_ + 36
    # answers converge
    s += arrow(970, 160, 1214, 225, GREEN)
    s += arrow(1282, 380, 1214, 252, VIOLET)
    s += box(1220, 185, 320, 90, "带页码引用答案", "写回会话记忆 · SSE 流式输出", AMBER, 20, 14)
    # tools panel
    s += rrect(48, 600, 1504, 350, fill=PANEL_D)
    s += txt(76, 648, "工具层 · 7 个知识库工具（ToolBox）", 20, CYAN, "bold")
    tools = [("search_reports", "混合检索 · 带页码片段", CYAN),
             ("answer_question", "完整 RAG 问答", CYAN),
             ("compare_companies", "跨公司对比", CYAN),
             ("list_knowledge_base", "枚举索引公司", CYAN),
             ("recall_memory", "召回长期记忆", GREEN),
             ("read_skill", "读取方法库", GREEN),
             ("knowledge_health", "知识库健康度", GREEN)]
    bw, bh = 198, 100
    for i, (t_, sub, ac) in enumerate(tools):
        xx = 76 + (i % 4) * (bw + 16)
        yy = 690 + (i // 4) * (bh + 14)
        s += box(xx, yy, bw, bh, t_, sub, ac, 17, 13.5)
    s += txt(76, 932, "工具失败不中断循环：wrap() 兜底返回 {\"error\": …}，由 planner 决定下一步", 15, MUT)
    s += footer("docs/assets/agent_workflow.svg")
    return s + "</svg>"


# ---------------------------------------------------------------- memory
def memory():
    s = svg_open(grad("gcy", CYAN, "#0EA5E9") + grad("gvi", VIOLET, "#7C3AED")
                 + grad("ggr", GREEN, "#10B981"))
    s += title("分级记忆与上下文构建",
               "短期窗口（双约束折叠） + 长期记忆（ES / SQLite 自动降级） + 方法库（Skill）")
    # turns
    s += box(48, 160, 300, 110, "对话轮次", "user / assistant 逐轮累积", CYAN, 21, 15)
    s += arrow(348, 215, 430, 215, "#4A5B7A")
    # short term
    s += box(430, 140, 340, 150, "短期窗口 short_term", "轮次 + token 双约束淘汰\n摘要折叠 · msg-NNN 原文编号回溯", GREEN, 20, 14.5)
    s += arrow(770, 215, 880, 215, "#4A5B7A")
    # build context
    s += box(880, 140, 360, 150, "build_context 组装", "问题 + 短期窗口 + 长期召回\n+ 方法库块 → 注入 Prompt", VIOLET, 20, 14.5)
    s += arrow(1240, 215, 1320, 215, "#4A5B7A")
    s += box(1320, 160, 230, 110, "LLM 回答", "带引用 · 流式", AMBER, 21, 15)
    # long term
    s += box(560, 400, 480, 160, "长期记忆 long_term", "Elasticsearch（IK 分词）\n连不上自动降级 SQLite FTS5\nsession_id 前缀隔离（多用户）", CYAN, 20, 14.5)
    s += arrow(600, 290, 640, 400, GREEN, dash="6 6")
    s += txt(590, 350, "record_turn 写回", 14, MUT)
    s += arrow(920, 400, 920, 290, "#4A5B7A", dash="6 6")
    s += txt(934, 350, "search 召回", 14, MUT)
    # skill
    s += box(1120, 400, 430, 160, "方法库 Skill", "从历史会话蒸馏可复用方法\nread_skill 注入 · 管理员可管理", GREEN, 20, 14.5)
    s += arrow(1280, 290, 1280, 400, GREEN, dash="6 6")
    s += txt(1294, 350, "distill_skill", 14, MUT)
    s += arrow(1050, 480, 1060, 215, "#4A5B7A", dash="6 6")
    # sessions files
    s += box(560, 640, 480, 130, "会话落盘", "sessions/{session}.json\n多用户按 用户ID::会话 分文件", MUT, 20, 14.5)
    s += arrow(800, 560, 800, 640, "#4A5B7A")
    s += footer("docs/assets/memory.svg")
    return s + "</svg>"


# ---------------------------------------------------------------- eval chart
def eval_chart():
    s = svg_open(grad("gcy", CYAN, "#0EA5E9") + grad("gvi", VIOLET, "#7C3AED")
                 + grad("gam", AMBER, "#F59E0B") + grad("ggr", GREEN, "#10B981"))
    s += title("检索效果评估 · BM25 基线",
               "Top-10 召回 · 40 个 Doc2Query 生成样本 · gold 粒度 (sha1, page) · 2026-11-30")
    hits = [("Hit@1", 55), ("Hit@3", 85), ("Hit@5", 85), ("Hit@10", 95)]
    # axes
    gx, gy, gw, gh = 90, 200, 640, 620
    s += rrect(gx - 16, gy - 16, gw + 32, gh + 32, fill=PANEL_D)
    # grid + y labels
    for pct in (0, 20, 40, 60, 80, 100):
        yy = gy + gh - (pct / 100) * gh
        s += f'<line x1="{gx}" y1="{yy}" x2="{gx + gw}" y2="{yy}" stroke="{BORDER}" stroke-width="1"/>'
        s += txt(gx - 14, yy + 5, f"{pct}%", 15, MUT, "normal", "end")
    bw = 90
    for i, (label, v) in enumerate(hits):
        x0 = gx + 50 + i * 150
        bh = (v / 100) * gh
        s += f'<rect x="{x0}" y="{gy + gh - bh}" width="{bw}" height="{bh}" rx="10" fill="url(#gcy)"/>'
        s += txt(x0 + bw / 2, gy + gh - bh - 14, f"{v}%", 22, CYAN, "bold", "middle")
        s += txt(x0 + bw / 2, gy + gh + 34, label, 19, TXT, "bold", "middle")
    # right panel: MRR / NDCG
    px, py, pw, ph = 820, 200, 700, 620
    s += rrect(px - 16, py - 16, pw + 32, ph + 32, fill=PANEL_D)
    s += txt(px + 20, py + 46, "排序质量指标", 24, TXT, "bold")
    rows = [("MRR", 0.6952, VIOLET, "gvi"), ("NDCG@10", 0.7571, AMBER, "gam")]
    yy = py + 120
    for label, v, color, g in rows:
        s += txt(px + 20, yy + 34, label, 22, TXT, "bold")
        s += f'<rect x="{px + 180}" y="{yy}" width="{int(400 * v)}" height="56" rx="12" fill="url(#{g})"/>'
        s += txt(px + 200 + int(400 * v), yy + 36, f"{v:.4f}", 20, color, "bold")
        yy += 130
    s += txt(px + 20, yy + 30, "样本 40 · 每条返回 Top-10 · 0 失败", 16, MUT)
    s += txt(px + 20, yy + 60, "口径：gold 来自 Doc2Query 生成问题", 15, MUT)
    s += txt(px + 20, yy + 86, "BM25 基线（稀疏检索）", 15, MUT)
    s += footer("docs/assets/eval_chart.svg · 数据源 data/stock_data/evaluation/reports/eval_20261130_231802.md")
    return s + "</svg>"


def main():
    jobs = [
        ("architecture.svg", architecture),
        ("rag_pipeline.svg", rag_pipeline),
        ("agent_workflow.svg", agent_workflow),
        ("memory.svg", memory),
        ("eval_chart.svg", eval_chart),
    ]
    for name, fn in jobs:
        (OUT / name).write_text(fn(), encoding="utf-8")
        print("wrote", OUT / name)


if __name__ == "__main__":
    main()
