import json

import click
from dataclasses import replace
from pathlib import Path
from pyprojroot import here
from finproof.pipeline import Pipeline, RunConfig, configs, preprocess_configs
from finproof.chunking.doc2query import augment_reports_dir
from finproof.knowledge.versioning import ChunkVersionManager


def _maybe_trace(flag):
    """--trace 打开 LangSmith 上报；--no-trace 显式关闭；不传则跟随 .env。"""
    from finproof.observability import init_tracing, tracing_enabled
    import os

    if flag is False:
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        return False
    enabled = init_tracing(force=bool(flag))
    if enabled:
        click.echo(
            f"[trace] LangSmith 追踪已开启 → 项目 {os.getenv('LANGSMITH_PROJECT')}"
            f"（endpoint {os.getenv('LANGSMITH_ENDPOINT')}）"
        )
    return enabled


def _data_root() -> Path:
    """数据集根目录：subset.csv / questions.json / pdf_reports 所在目录。

    原先各命令用 Path.cwd()，但数据实际位于 data/stock_data 下，
    从项目根目录运行时会找不到 subset.csv 等文件。
    """
    return here() / "data" / "stock_data"

@click.group()
def cli():
    """Pipeline command line interface for processing PDF reports and questions."""
    pass

@cli.command()
def download_models():
    """Download required docling models."""
    click.echo("Downloading docling models...")
    Pipeline.download_docling_models()

@cli.command()
@click.option('--parser', type=click.Choice(['mineru', 'docling']), default='mineru', help='PDF parsing backend (mineru upload flow or local docling)')
@click.option('--parallel/--sequential', default=True, help='Run parsing in parallel or sequential mode')
@click.option('--chunk-size', default=2, help='Number of PDFs to process in each worker')
@click.option('--max-workers', default=10, help='Number of parallel worker processes')
@click.option('--force', is_flag=True, default=False, help='Force re-parsing even if input data is unchanged')
def parse_pdfs(parser, parallel, chunk_size, max_workers, force):
    """Parse PDF reports into markdown (MinerU by default, Docling as fallback)."""
    root_path = _data_root()
    run_config = RunConfig(pdf_parser=parser)
    pipeline = Pipeline(root_path, run_config=run_config)

    click.echo(f"Parsing PDFs (parser={parser}, parallel={parallel}, chunk_size={chunk_size}, max_workers={max_workers}, force={force})")
    pipeline.parse_pdf_reports(parallel=parallel, chunk_size=chunk_size, max_workers=max_workers, force=force)

@cli.command()
@click.option('--max-workers', default=10, help='Number of workers for table serialization')
def serialize_tables(max_workers):
    """Serialize tables in parsed reports using parallel threading."""
    root_path = _data_root()
    pipeline = Pipeline(root_path)
    
    click.echo(f"Serializing tables (max_workers={max_workers})...")
    pipeline.serialize_tables(max_workers=max_workers)

@cli.command('export-markdown')
@click.argument('pdf', required=False)
def export_markdown(pdf):
    """Export local PDF report(s) to markdown via MinerU (upload link flow, no OSS)."""
    root_path = _data_root()
    pipeline = Pipeline(root_path)

    if pdf:
        targets = [pdf]
    else:
        targets = [p.name for p in sorted(pipeline.paths.pdf_reports_dir.glob('*.pdf'))]
    if not targets:
        click.echo(f"No PDF found in {pipeline.paths.pdf_reports_dir}")
        return

    for name in targets:
        click.echo(f"Exporting {name} to markdown via MinerU...")
        pipeline.export_reports_to_markdown(name)

@cli.command('doc2query')
@click.option('--force', is_flag=True, help='忽略已生成的问题，重新生成')
@click.option('--file', 'only_file', default=None, help='只处理文件名包含该子串的报告')
@click.option('--max-chunks', default=None, type=int, help='最多处理多少个 chunk（便于试跑）')
@click.option('--num-questions', default=5, type=int, help='每个 chunk 生成几个问题')
@click.option('--chunks-per-call', default=5, type=int, help='每次请求塞几个 chunk')
@click.option('--model', default=None, help='LLM 模型，默认 qwen-plus')
def doc2query(force, only_file, max_chunks, num_questions, chunks_per_call, model):
    """用 Doc2Query 为分块生成检索问题，写回 chunked_reports（断点续跑）。"""
    pipeline = Pipeline(_data_root())
    reports_dir = pipeline.paths.documents_dir
    if not reports_dir.exists():
        raise click.ClickException(f"分块报告目录不存在：{reports_dir}，请先运行 process-reports")

    click.echo(f"Generating questions from {reports_dir} "
               f"({num_questions} questions/chunk, {chunks_per_call} chunks/call)...")
    stats = augment_reports_dir(
        reports_dir=reports_dir,
        force=force,
        only_file=only_file,
        max_chunks=max_chunks,
        num_questions=num_questions,
        chunks_per_call=chunks_per_call,
        model=model,
    )
    total = sum(stats.values())
    click.echo(f"Doc2Query 完成：{len(stats)} 份报告，共为 {total} 个 chunk 生成问题")

@cli.command()
@click.option('--config', type=click.Choice(['ser_tab', 'no_ser_tab']), default='no_ser_tab', help='Configuration preset to use')
@click.option('--force', is_flag=True, default=False, help='Force rebuilding databases even if input data is unchanged')
@click.option('--doc2query', is_flag=True, default=False, help='同时构建 Doc2Query「原文+问题」增强 BM25 索引')
def process_reports(config, force, doc2query):
    """Process parsed reports through the pipeline stages."""
    root_path = _data_root()
    run_config = preprocess_configs[config]
    if doc2query:
        run_config = replace(run_config, use_bm25_db=True, use_doc2query=True)
    pipeline = Pipeline(root_path, run_config=run_config)
    
    click.echo(f"Processing parsed reports (config={config}, force={force}, doc2query={doc2query})...")
    pipeline.process_parsed_reports(force=force)

@cli.command()
@click.option('--config', type=click.Choice(['base', 'pdr', 'max']), default='base', help='Configuration preset to use')
@click.option('--model', default=None, help='覆盖回答模型（默认取 config 预设 qwen-plus）')
@click.option('--force', is_flag=True, help='强制重建数据库（默认检测到已存在就跳过）')
@click.option('--doc2query', is_flag=True, help='BM25 使用 Doc2Query「原文+问题」增强索引（需先跑 doc2query 命令）')
@click.option('--dialogue-knowledge', is_flag=True, help='把对话知识沉淀注入 rag_context（需先跑 distill-dialogue）')
@click.option('--trace/--no-trace', default=None,
              help='把本次调用上报 LangSmith Tracing（默认跟随 .env 的 LANGCHAIN_TRACING_V2）')
def process_questions(config, model, force, doc2query, dialogue_knowledge, trace):
    """Process questions using the pipeline."""
    _maybe_trace(trace)
    root_path = _data_root()
    run_config = configs[config]
    if model:
        run_config = replace(run_config, answering_model=model)
    if doc2query:
        run_config = replace(run_config, use_bm25_db=True, use_doc2query=True)
    if dialogue_knowledge:
        run_config = replace(run_config, use_dialogue_knowledge=True)
    pipeline = Pipeline(root_path, run_config=run_config)
    
    click.echo(f"Processing questions (config={config}, model={run_config.answering_model}, "
               f"force={force}, doc2query={doc2query}, dialogue_knowledge={dialogue_knowledge})...")
    pipeline.process_questions(force=force)


@cli.command('distill-dialogue')
@click.option('--max-turns', type=int, default=None, help='最多处理多少轮问答（默认全部）')
@click.option('--model', default=None, help='抽取/合并使用的模型（默认 qwen-plus）')
@click.option('--answers-dir', default=None, help='问答结果目录（默认 data/stock_data）')
def distill_dialogue(max_turns, model, answers_dir):
    """从历史问答（answers_*.json）蒸馏可复用的知识。"""
    from finproof.knowledge import distillation as dd

    root_path = _data_root()
    pipeline = Pipeline(root_path)
    result = dd.distill_answers(
        answers_dir=Path(answers_dir) if answers_dir else root_path,
        output_path=pipeline.paths.dialogue_knowledge_path,
        model=model,
        max_turns=max_turns,
    )
    md_path = dd.write_knowledge_markdown(pipeline.paths.dialogue_knowledge_path)
    click.echo(f"沉淀 {result['metainfo']['merged_items']} 条知识")
    click.echo(f"知识文件：{pipeline.paths.dialogue_knowledge_path}")
    click.echo(f"可读版：{md_path}")


@cli.command('health-check')
@click.option('--company', default=None, help='只检查某个公司（按报告名模糊匹配）')
@click.option('--max-chunks', type=int, default=None, help='最多检查多少个 chunk（默认全部 377 个）')
@click.option('--chunks-per-call', type=int, default=40, help='每次 LLM 调用塞多少个 chunk')
@click.option('--model', default=None, help='检查使用的模型（默认 qwen-plus）')
def health_check(company, max_chunks, chunks_per_call, model):
    """知识库健康度检查：缺失 / 口径时效 / 一致性冲突。"""
    import json
    from finproof.knowledge.health import KnowledgeBaseHealthChecker, load_chunks, write_report

    root_path = _data_root()
    pipeline = Pipeline(root_path)
    chunks = load_chunks(pipeline.paths.documents_dir, company=company)
    if max_chunks:
        chunks = chunks[:max_chunks]
    click.echo(f"待检查 chunk：{len(chunks)}")

    questions = []
    questions_path = root_path / "questions.json"
    if questions_path.exists():
        with open(questions_path, 'r', encoding='utf-8') as handle:
            questions = [item.get('text') or item.get('question') for item in json.load(handle)]

    checker = KnowledgeBaseHealthChecker(model=model, chunks_per_call=chunks_per_call)
    report = checker.generate_health_report(chunks, [q for q in questions if q])
    paths = write_report(report, pipeline.paths.health_report_path)
    click.echo(f"健康度：{report['overall_health_score']}（{report['health_level']}）")
    click.echo(f"报告：{paths['markdown']} / {paths['json']}")


@cli.command('build-bm25')
@click.option('--doc2query', is_flag=True, help='用 Doc2Query 增强文本构建 <公司>_aug.pkl')
@click.option('--config', type=click.Choice(['ser_tab', 'no_ser_tab']), default='no_ser_tab', help='Configuration preset to use')
def build_bm25(doc2query, config):
    """只重建 BM25 索引（不动分块与向量库）。"""
    root_path = _data_root()
    run_config = replace(preprocess_configs[config], use_bm25_db=True, use_doc2query=doc2query)
    pipeline = Pipeline(root_path, run_config=run_config)
    click.echo(f"重建 BM25 索引 (doc2query={doc2query})...")
    pipeline._build_databases(only=['bm25_dbs'])

@cli.group('kb-version')
def kb_version():
    """切片版本管理：创建版本快照、列举版本、A/B 对比。"""
    pass


@kb_version.command('create')
@click.argument('version_id')
@click.option('--chunk-size', default=30, show_default=True, help='每个分块的最大行数')
@click.option('--chunk-overlap', default=5, show_default=True, help='分块重叠行数')
@click.option('--notes', default='', help='版本备注')
@click.option('--force', is_flag=True, help='同名版本已存在时覆盖')
@click.option('--build-vector', is_flag=True, help='同时构建 FAISS 向量库（会产生 embedding 调用）')
def kb_version_create(version_id, chunk_size, chunk_overlap, notes, force, build_vector):
    """按指定切分参数生成一个切片版本快照。"""
    manager = ChunkVersionManager()
    manifest = manager.create(
        version_id,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        notes=notes,
        force=force,
        build_vector=build_vector,
    )
    click.echo(f"版本 {version_id} 已创建：{manifest['stats']['total_chunks']} 个分块")
    click.echo(f"清单：{manager.manifest_path(version_id)}")


@kb_version.command('list')
def kb_version_list():
    """列出所有切片版本。"""
    manager = ChunkVersionManager()
    versions = manager.list_versions()
    if not versions:
        click.echo(f"还没有任何切片版本（目录：{manager.versions_dir}）")
        return
    click.echo(f"{'版本':<16}{'chunk_size':>10}{'overlap':>8}{'分块数':>8}{'平均长度':>10}  创建时间")
    for v in versions:
        c = v["chunking"]
        click.echo(
            f"{v['version_id']:<16}{c['chunk_size']:>10}{c['chunk_overlap']:>8}"
            f"{v['stats']['total_chunks']:>8}{v['stats']['avg_chars']:>10}  {v['created_at']}"
        )


@kb_version.command('compare')
@click.argument('version_a')
@click.argument('version_b')
@click.option('--top-k', default=10, show_default=True, help='对比的检索条数')
@click.option('--company', default='中芯国际', show_default=True, help='检索的公司')
@click.option('--questions', 'questions_path', default=None, help='问题文件（默认 data/stock_data/questions.json）')
@click.option('--skip-retrieval', is_flag=True, help='只对比统计，不做检索对比')
@click.option('--mode', type=click.Choice(['bm25', 'hybrid']), default='bm25', show_default=True,
              help='检索对比走 BM25 单路，还是向量+BM25 的 RRF 混合（hybrid 需要版本带向量库）')
def kb_version_compare(version_a, version_b, top_k, company, questions_path, skip_retrieval, mode):
    """对比两个切片版本（统计 + 检索差异），输出 Markdown/JSON 报告。"""
    import json

    manager = ChunkVersionManager()
    questions = []
    if not skip_retrieval:
        path = Path(questions_path) if questions_path else _data_root() / "questions.json"
        if not path.exists():
            raise click.ClickException(f"问题文件不存在：{path}")
        with open(path, "r", encoding="utf-8") as f:
            items = json.load(f)
        questions = [item.get("text") or item.get("question") for item in items]
        questions = [q for q in questions if q]
        if not questions:
            raise click.ClickException(f"{path} 中没有可用的问题")

    stats_cmp = manager.compare_statistics(version_a, version_b)
    retrieval_cmp = None
    if questions:
        click.echo(f"检索对比：{len(questions)} 个问题 × top-{top_k}（公司={company}, mode={mode}）...")
        retrieval_cmp = manager.compare_retrieval(version_a, version_b, questions, company, top_k, mode)
    paths = manager.write_report(stats_cmp, retrieval_cmp)
    if retrieval_cmp:
        s = retrieval_cmp["summary"]
        click.echo(
            f"页码重叠：{s['avg_page_overlap']:.2%} / 内容重叠：{s['avg_content_overlap']:.2%} / "
            f"Top-1 同页率：{s['top1_agreement_rate']:.2%}"
        )
    click.echo(f"报告：{paths['markdown']}")
    click.echo(f"数据：{paths['json']}")


# ---------------------------------------------------------------------------
# 方法库（Skill：从历史会话提炼可复用的核对方法）
# ---------------------------------------------------------------------------
@cli.group('skill')
def skill_group():
    """从已结束的会话提炼可复用的核对方法（Skill 草稿）。"""


@skill_group.command('distill')
@click.argument('session_id')
@click.option('--name', default=None, help='目录名；默认由标题生成 slug')
@click.option('--model', default=None, help='提炼用的模型，默认取 DASHSCOPE_CHAT_MODEL / qwen-plus')
@click.option('--backend', type=click.Choice(['auto', 'es', 'sqlite']), default="auto", show_default=True)
@click.option('--force', is_flag=True, help='同名 skill 已存在时覆盖')
def skill_distill(session_id, name, model, backend, force):
    """把会话 SESSION_ID 的完整归档提炼成 SKILL.md。"""
    from finproof.memory import MemoryManager
    from finproof.memory.skill import distill_skill

    manager = MemoryManager(prefer=backend)
    try:
        session = manager.session(session_id)
        if not session.archive:
            raise click.ClickException(f"会话 {session_id} 没有任何消息，无法提炼")
        click.echo(f"读取归档 {len(session.archive)} 条消息（已折叠 {session.covered} 条）...")
        try:
            skill = distill_skill(
                session_id, manager=manager, model=model, name=name, force=force
            )
        except (ValueError, FileExistsError) as exc:
            raise click.ClickException(str(exc))
        click.echo(click.style(f"\nSkill 已生成：{skill.name}", fg="green", bold=True))
        click.echo(f"说明：{skill.description}")
        for index, step in enumerate(skill.steps, 1):
            click.echo(f"  {index}. {step}")
        click.echo(f"\n文件：data/stock_data/skills/{skill.name}/SKILL.md")
    finally:
        manager.close()


@skill_group.command('list')
def skill_list():
    """列出已沉淀的方法。"""
    from finproof.memory.skill import list_skills

    skills = list_skills()
    if not skills:
        click.echo("（还没有 skill：先用 skill distill <session> 提炼一个）")
        return
    for skill in skills:
        label = f"{skill.name}（{skill.title}）" if skill.title else skill.name
        click.echo(click.style(f"- {label}", bold=True) + f"：{skill.description}")
        click.echo(f"    {len(skill.steps)} 步 · 来源会话 {skill.source_session or '（未记录）'}")


@skill_group.command('show')
@click.argument('name')
def skill_show(name):
    """打印一份方法的完整步骤。"""
    from finproof.memory.skill import load_skill

    try:
        skill = load_skill(name)
    except ValueError as exc:
        raise click.ClickException(str(exc))
    click.echo(click.style(f"{skill.name}", bold=True) + f"：{skill.description}")
    for index, step in enumerate(skill.steps, 1):
        click.echo(f"  {index}. {step}")
    if skill.source_msg_ids:
        click.echo(click.style("\n原文编号：", fg="cyan") + "、".join(skill.source_msg_ids))


# ---------------------------------------------------------------------------
# 记忆归档（摘要 + 原文编号回溯）
# ---------------------------------------------------------------------------
@cli.group('memory')
def memory_group():
    """查看/回溯某个会话的分级记忆（摘要、原文编号、归档原文）。"""


@memory_group.command('show')
@click.argument('session_id')
@click.option('--backend', type=click.Choice(['auto', 'es', 'sqlite']), default="auto", show_default=True)
@click.option('--full', is_flag=True, help='打印窗口外的全部归档原文')
def memory_show(session_id, backend, full):
    """打印会话摘要、摘要覆盖的原文编号、以及窗口内外的消息。"""
    from finproof.memory import MemoryManager

    manager = MemoryManager(prefer=backend)
    try:
        session = manager.session(session_id)
        click.echo(click.style(f"会话 {session_id}", bold=True))
        click.echo(f"归档 {len(session.archive)} 条 / 窗口 {len(session.recent())} 条 / "
                   f"已折叠 {session.covered} 条")
        if session.summary:
            click.echo(click.style("\n【早期会话摘要】", fg="cyan"))
            click.echo(session.summary)
            ids = session.source_ids()
            click.echo(click.style("\n【原文编号】", fg="cyan") + "、".join(ids))
        else:
            click.echo("（暂无摘要：窗口还没溢出）")
        click.echo(click.style("\n【窗口内对话】", fg="cyan"))
        for turn in session.recent():
            click.echo(f"[{turn.msg_id}] {'用户' if turn.role == 'user' else '助手'}：{turn.text[:200]}")
        if full and session.covered:
            click.echo(click.style("\n【归档原文（窗口外）】", fg="cyan"))
            for turn in session.archive[: session.covered]:
                click.echo(f"[{turn.msg_id}] {'用户' if turn.role == 'user' else '助手'}：{turn.text[:200]}")
    finally:
        manager.close()


@memory_group.command('msg')
@click.argument('session_id')
@click.argument('msg_id')
@click.option('--backend', type=click.Choice(['auto', 'es', 'sqlite']), default="auto", show_default=True)
def memory_msg(session_id, msg_id, backend):
    """按原文编号回溯一条消息（摘要里的结论可据此核对原话）。"""
    from finproof.memory import MemoryManager

    manager = MemoryManager(prefer=backend)
    try:
        turn = manager.get_message(session_id, msg_id)
        if turn is None:
            raise click.ClickException(f"会话 {session_id} 中不存在编号 {msg_id}")
        click.echo(click.style(f"[{turn['msg_id']}] {turn['role']}", fg="cyan"))
        click.echo(turn["text"])
    finally:
        manager.close()


# ---------------------------------------------------------------------------
# 多轮对话（分级记忆）
# ---------------------------------------------------------------------------
@cli.command('chat')
@click.option('--session', 'session_id', default="default", show_default=True, help='会话 ID，不同 ID 的记忆互相隔离')
@click.option('--company', default="中芯国际", show_default=True, help='检索限定公司')
@click.option('--kind', default="string", show_default=True, help='题型：string / number / boolean / names')
@click.option('--max-turns', default=8, show_default=True, help='短期记忆窗口保留的消息条数')
@click.option('--max-tokens', default=1500, show_default=True, help='短期记忆窗口的 token 预算')
@click.option('--long-term-k', default=3, show_default=True, help='每轮从长期记忆召回几条')
@click.option('--memory-backend', type=click.Choice(['auto', 'es', 'sqlite']), default="auto", show_default=True)
@click.option('--no-summary', is_flag=True, help='关闭溢出摘要（用抽取式摘要，不调 LLM）')
@click.option('--trace/--no-trace', default=None,
              help='把本次调用上报 LangSmith Tracing（默认跟随 .env 的 LANGCHAIN_TRACING_V2）')
def chat(session_id, company, kind, max_turns, max_tokens, long_term_k, memory_backend, no_summary, trace):
    """进入交互式多轮对话（短期窗口 + 长期记忆）。输入 exit / quit 退出。"""
    from finproof.memory import MemoryManager
    _maybe_trace(trace)

    memory = MemoryManager(
        prefer=memory_backend,
        max_turns=max_turns,
        max_tokens=max_tokens,
        long_term_top_k=long_term_k,
        summarize=not no_summary,
    )
    pipeline = Pipeline(_data_root(), run_config=configs['max'])
    click.echo(
        f"会话 {session_id}｜记忆后端 {memory.store.name}｜窗口 {max_turns} 条 / {max_tokens} token"
        f"｜长期召回 top-{long_term_k}。输入 exit 退出。"
    )
    try:
        while True:
            question = click.prompt("你", prompt_suffix="> ", default="", show_default=False)
            question = (question or "").strip()
            if not question:
                continue
            if question.lower() in ("exit", "quit", "q"):
                break
            answer = pipeline.answer_conversation(question, session_id=session_id, kind=kind, memory=memory)
            click.echo(f"\n答：{answer.get('final_answer', '')}\n")
            refs = answer.get("references") or []
            if refs:
                click.echo("引用：" + "、".join(f"{r.get('pdf_sha1')}#p{r.get('page_index')}" for r in refs[:6]) + "\n")
            stats = answer.get("memory") or {}
            click.echo(
                f"[记忆] 窗口 {stats.get('turns_in_window', 0)} 条 / 已折叠 {stats.get('turns_folded', 0)} 条 / "
                f"注入 {stats.get('injected_tokens', 0)} token（朴素全量约 {stats.get('naive_tokens', 0)}）\n"
            )
    finally:
        click.echo(f"记忆统计：{memory.stats()}")
        memory.close()


# ---------------------------------------------------------------------------
# 自动化评估流水线
# ---------------------------------------------------------------------------
@cli.group('eval')
def eval_group():
    """RAG 检索效果评估（Hit Rate / MRR / NDCG）。"""


@eval_group.command('build')
@click.option('--sample', default=150, show_default=True, help='抽样条数')
@click.option('--seed', default=42, show_default=True)
@click.option('--per-chunk', default=2, show_default=True, help='每个切片最多取几条生成问题')
def eval_build(sample, seed, per_chunk):
    """从 Doc2Query 生成的问题构建评测集（gold = 来源切片的 sha1+page）。"""
    from finproof.evaluation import build_eval_set, save_eval_set

    items = build_eval_set(sample=sample, seed=seed, per_chunk=per_chunk)
    path = save_eval_set(items)
    click.echo(f"评测集：{len(items)} 条 → {path}")


@eval_group.command('run')
@click.option('--eval-set', 'eval_set_path', default=None, help='评测集 JSON，默认取 evaluation 目录下最新一份')
@click.option('--config', 'config_names', multiple=True, help='要跑的配置，可多次传入；默认 bm25/hybrid/hybrid_doc2query')
@click.option('--top-k', default=10, show_default=True, help='每条返回多少结果')
@click.option('--with-rerank', is_flag=True, help='额外跑带 LLM 重排的配置（每条约 1 秒）')
@click.option('--langsmith', is_flag=True, help='把结果上报 LangSmith（需 LANGSMITH_API_KEY）')
@click.option('--ls-experiment', is_flag=True,
              help='把每个配置跑成 LangSmith Experiment（产生 runs + hit@k/mrr feedback，仪表板才有图）')
def eval_run(eval_set_path, config_names, top_k, with_rerank, langsmith, ls_experiment):
    """在某份评测集上跑检索配置，输出对比报告。"""
    from finproof.evaluation import EvalRunner, load_eval_set, push_eval_report
    from finproof.evaluation.tracing import push_experiment

    from finproof.evaluation.dataset import DEFAULT_EVAL_DIR

    if eval_set_path:
        path = Path(eval_set_path)
    else:
        candidates = sorted(DEFAULT_EVAL_DIR.glob("eval_set_*.json"))
        if not candidates:
            raise click.ClickException("没有评测集，请先运行 `finproof eval build`")
        path = candidates[-1]
    items = load_eval_set(path)
    names = list(config_names) or ["bm25", "hybrid", "hybrid_doc2query"]
    if with_rerank:
        names += [n for n in ("hybrid_rerank", "hybrid_doc2query_rerank") if n not in names]
    click.echo(f"评测集 {path}（{len(items)} 条），配置：{', '.join(names)}")
    runner = EvalRunner(top_n=top_k)
    report = runner.run(items, names)
    paths = runner.write_report(report)
    click.echo(f"报告：{paths['markdown']}")
    click.echo(f"数据：{paths['json']}")
    if langsmith:
        # 显式传 --langsmith 即视为用户要上传：不再要求额外设置 LANGCHAIN_TRACING_V2
        push_eval_report(report, force=True)
    if ls_experiment:
        # 每个配置单独一个 Experiment，仪表板里可按实验对比 hit@k / mrr
        for name in names:
            push_experiment(items, config_name=name, top_k=top_k)


@cli.command('agent')
@click.argument('question')
@click.option('--session', 'session_id', default="agent-cli", show_default=True, help='会话 ID（记忆隔离用）')
@click.option('--model', default=None, help='Agent 规划用的模型，默认取 DASHSCOPE_AGENT_MODEL 或 qwen-plus')
@click.option('--max-steps', default=6, show_default=True, help='最大规划步数')
@click.option('--memory-backend', type=click.Choice(['auto', 'es', 'sqlite']), default="auto", show_default=True)
@click.option('--mode', type=click.Choice(['auto', 'reactive', 'deliberative']), default="auto", show_default=True,
              help='auto=协调层动态路由；reactive=强制即时响应；deliberative=强制多步研究与汇总')
@click.option('--trace/--no-trace', default=None,
              help='把本次调用上报 LangSmith Tracing（默认跟随 .env 的 LANGCHAIN_TRACING_V2）')
def agent_cmd(question, session_id, model, max_steps, memory_backend, mode, trace):
    """Agent 模式提问（三层混合智能体：反应式 / 协调层 / 深思熟虑）。"""
    from finproof.memory import MemoryManager
    _maybe_trace(trace)

    memory = MemoryManager(prefer=memory_backend)
    pipeline = Pipeline(_data_root(), run_config=configs['max'])

    def show(step):
        click.echo(
            click.style(
                f"\n[步骤 {step['step']}] {step['tool']}"
                f"({json.dumps(step['args'], ensure_ascii=False)})  {step['seconds']}s",
                fg="cyan",
            )
        )
        click.echo("  " + step['result'][:300].replace("\n", "\n  "))

    try:
        answer = pipeline.ask_agent(
            question, session_id=session_id, model=model, max_steps=max_steps,
            memory=memory, mode=mode, on_step=show,
        )
    finally:
        memory.close()
    click.echo(click.style(f"\n答：{answer.get('final_answer', '')}", bold=True))
    for item in answer.get("trace") or []:
        click.echo(
            click.style(
                f"  · [{item.get('layer')}] {item.get('node')}：{item.get('detail')}  {item.get('seconds')}s",
                fg="cyan",
            )
        )
    click.echo(
        f"\n[Agent] 模型 {answer.get('model')}｜路由 {answer.get('processing_mode')}"
        f"（{answer.get('query_type')}）｜工具调用 {len(answer.get('steps', []))} 次"
        f"｜耗时 {answer.get('elapsed')}s"
    )
    stats = answer.get("memory") or {}
    if stats:
        click.echo(f"[记忆] {stats}")


if __name__ == '__main__':
    cli()
