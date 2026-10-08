# Qwen-Turbo API的基础限流设置为每分钟不超过500次API调用（QPM）。同时，Token消耗限流为每分钟不超过500,000 Tokens
from dataclasses import dataclass
from pathlib import Path
from pyprojroot import here
import logging
import os
import json
import hashlib
import pandas as pd
import shutil
import time

from src.pdf_parsing import PDFParser
from src import pdf_mineru
from src.parsed_reports_merging import PageTextPreparation
from src.text_splitter import TextSplitter
from src.ingestion import VectorDBIngestor
from src.ingestion import BM25Ingestor
from src.questions_processing import QuestionsProcessor
from src.tables_serialization import TableSerializer

@dataclass
class PipelineConfig:
    def __init__(self, root_path: Path, subset_name: str = "subset.csv", questions_file_name: str = "questions.json", pdf_reports_dir_name: str = "pdf_reports", serialized: bool = False, config_suffix: str = ""):
        # 路径配置，支持不同流程和数据目录
        self.root_path = root_path
        suffix = "_ser_tab" if serialized else ""

        self.subset_path = root_path / subset_name
        self.questions_file_path = root_path / questions_file_name
        self.pdf_reports_dir = root_path / pdf_reports_dir_name
        
        self.answers_file_path = root_path / f"answers{config_suffix}.json"       
        self.debug_data_path = root_path / "debug_data"
        self.databases_path = root_path / f"databases{suffix}"
        
        self.vector_db_dir = self.databases_path / "vector_dbs"
        self.documents_dir = self.databases_path / "chunked_reports"
        self.company_documents_dir = self.databases_path / "company_documents"
        self.bm25_db_path = self.databases_path / "bm25_dbs"

        self.parsed_reports_dirname = "01_parsed_reports"
        self.parsed_reports_debug_dirname = "01_parsed_reports_debug"
        self.merged_reports_dirname = f"02_merged_reports{suffix}"
        self.reports_markdown_dirname = f"03_reports_markdown{suffix}"

        self.parsed_reports_path = self.debug_data_path / self.parsed_reports_dirname
        self.parsed_reports_debug_path = self.debug_data_path / self.parsed_reports_debug_dirname
        self.merged_reports_path = self.debug_data_path / self.merged_reports_dirname
        self.reports_markdown_path = self.debug_data_path / self.reports_markdown_dirname

@dataclass
class RunConfig:
    # 运行流程参数配置
    use_serialized_tables: bool = False
    parent_document_retrieval: bool = False
    use_vector_dbs: bool = True
    use_bm25_db: bool = False
    llm_reranking: bool = False
    llm_reranking_sample_size: int = 30
    top_n_retrieval: int = 10
    parallel_requests: int = 1 # 并行的数量，需要限制，否则qwen-turbo会超出阈值
    pipeline_details: str = ""
    submission_file: bool = True
    full_context: bool = False
    api_provider: str = "dashscope" #openai
    answering_model: str = "qwen-turbo" # gpt-4o-mini-2024-07-18 or "gpt-4o-2024-08-06"
    config_suffix: str = ""

class Pipeline:
    def __init__(self, root_path: Path, subset_name: str = "subset.csv", questions_file_name: str = "questions.json", pdf_reports_dir_name: str = "pdf_reports", run_config: RunConfig = RunConfig()):
        # 初始化主流程，加载路径和配置
        self.run_config = run_config
        self.paths = self._initialize_paths(root_path, subset_name, questions_file_name, pdf_reports_dir_name)
        self._convert_json_to_csv_if_needed()

    def _initialize_paths(self, root_path: Path, subset_name: str, questions_file_name: str, pdf_reports_dir_name: str) -> PipelineConfig:
        """根据配置初始化所有路径"""
        return PipelineConfig(
            root_path=root_path,
            subset_name=subset_name,
            questions_file_name=questions_file_name,
            pdf_reports_dir_name=pdf_reports_dir_name,
            serialized=self.run_config.use_serialized_tables,
            config_suffix=self.run_config.config_suffix
        )

    def _convert_json_to_csv_if_needed(self):
        """
        检查是否存在subset.json且无subset.csv，若是则自动转换为CSV。
        """
        json_path = self.paths.root_path / "subset.json"
        csv_path = self.paths.root_path / "subset.csv"
        
        if json_path.exists() and not csv_path.exists():
            try:
                with open(json_path, 'r') as f:
                    data = json.load(f)
                
                df = pd.DataFrame(data)
                
                df.to_csv(csv_path, index=False)
                
            except Exception as e:
                print(f"Error converting JSON to CSV: {str(e)}")

    @staticmethod
    def download_docling_models(): 
        # 下载Docling所需模型，避免首次运行时自动下载
        logging.basicConfig(level=logging.DEBUG)
        parser = PDFParser(output_dir=here())
        parser.parse_and_export(input_doc_paths=[here() / "src/dummy_report.pdf"])

    def parse_pdf_reports_parallel(self, chunk_size: int = 2, max_workers: int = 10):
        """多进程并行解析PDF报告，提升处理效率
        参数：
            chunk_size: 每个worker处理的PDF数
            num_workers: 并发worker数
        """
        logging.basicConfig(level=logging.DEBUG)
        
        pdf_parser = PDFParser(
            output_dir=self.paths.parsed_reports_path,
            csv_metadata_path=self.paths.subset_path
        )
        pdf_parser.debug_data_path = self.paths.parsed_reports_debug_path

        input_doc_paths = list(self.paths.pdf_reports_dir.glob("*.pdf"))
        
        pdf_parser.parse_and_export_parallel(
            input_doc_paths=input_doc_paths,
            optimal_workers=max_workers,
            chunk_size=chunk_size
        )
        print(f"PDF reports parsed and saved to {self.paths.parsed_reports_path}")

    def export_reports_to_markdown(self, file_name):
        """
        使用 pdf_mineru.py，将指定 PDF 文件转换为 markdown，并放到 reports_markdown_dirname 目录下。
        :param file_name: PDF 文件名（如 '【财报】中芯国际：中芯国际2024年年度报告.pdf'）
        """
        print(f"开始处理: {file_name}")
        md_path = pdf_mineru.parse_pdf(file_name)
        if not os.path.exists(md_path):
            print(f"未找到 markdown 文件: {md_path}")
            return
        # 目标目录
        os.makedirs(self.paths.reports_markdown_path, exist_ok=True)
        # 目标文件名为原始 file_name，扩展名改为 .md
        base_name = os.path.splitext(file_name)[0]
        target_path = os.path.join(self.paths.reports_markdown_path, f"{base_name}.md")
        shutil.move(md_path, target_path)
        print(f"已将 {md_path} 移动到 {target_path}")

    def chunk_reports(self):
        """
        将规整后 markdown 报告分块，便于后续向量化和检索
        """
        text_splitter = TextSplitter()
        # 只处理 markdown 文件，输入目录为 reports_markdown_path，输出目录为 documents_dir
        print(f"开始分割 {self.paths.reports_markdown_path} 目录下的 markdown 文件...")
        # 自动传入 subset.csv 路径，便于补充 company_name 字段
        text_splitter.split_markdown_reports(
            all_md_dir=self.paths.reports_markdown_path,
            output_dir=self.paths.documents_dir,
            subset_csv=self.paths.subset_path
        )
        print(f"分割完成，结果已保存到 {self.paths.documents_dir}")

    def create_vector_dbs(self):
        """从分块报告按公司合并，创建向量数据库（一家公司一个库）"""
        input_dir = self.paths.documents_dir
        output_dir = self.paths.vector_db_dir
        company_docs_dir = self.paths.company_documents_dir
        
        vdb_ingestor = VectorDBIngestor()
        vdb_ingestor.process_reports(input_dir, output_dir, company_docs_dir)
        print(f"Vector databases created in {output_dir}")
    
    def create_bm25_db(self):
        """从分块报告创建BM25数据库"""
        input_dir = self.paths.documents_dir
        output_file = self.paths.bm25_db_path
        
        bm25_ingestor = BM25Ingestor()
        bm25_ingestor.process_reports(input_dir, output_file)
        print(f"BM25 database created at {output_file}")
    
    def serialize_tables(self, max_workers: int = 10):
        """对 01_parsed_reports 里的表格调用 LLM 做序列化，结果写回原 JSON 的 tables[].serialized。

        使用 `use_serialized_tables=True`（preprocess_configs['ser_tab']）时，
        PageTextPreparation 会优先拼接序列化后的表格文本，使表格块上下文自洽。
        """
        serializer = TableSerializer()
        serializer.process_directory_parallel(
            input_dir=self.paths.parsed_reports_path,
            max_workers=max_workers
        )
        print(f"Tables serialized in {self.paths.parsed_reports_path}")

    # ---- 增量构建：原始输入数据变化检测 ----

    def _compute_input_signature(self) -> str:
        """计算原始输入数据的指纹：subset.csv + 全部 PDF 的内容哈希。

        只要 PDF 或 subset.csv 任一内容发生变化，指纹就会不同，从而触发重建。
        按文件名排序保证多次运行结果稳定。
        """
        hasher = hashlib.sha256()
        # subset.csv：提供 company_name/sha1 元数据，参与建库
        if self.paths.subset_path.exists():
            hasher.update(b"subset\x00")
            hasher.update(self.paths.subset_path.read_bytes())
            hasher.update(b"\x00")
        # PDF 报告
        for pdf_path in sorted(self.paths.pdf_reports_dir.glob("*.pdf")):
            hasher.update(pdf_path.name.encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update(pdf_path.read_bytes())
            hasher.update(b"\x00")
        return hasher.hexdigest()

    @property
    def _state_path(self) -> Path:
        """状态文件路径：与数据库产物同目录（databases{suffix}），随配置后缀隔离。"""
        return self.paths.databases_path / ".pipeline_state.json"

    def _load_state(self) -> dict:
        if not self._state_path.exists():
            return {}
        try:
            return json.loads(self._state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_state(self, signature: str, stages: dict) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "input_signature": signature,
            "stages": stages,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _update_state(self, signature: str, stage_updates: dict) -> None:
        """合并阶段标记到状态文件；若输入指纹已变化，旧阶段标记全部作废。"""
        state = self._load_state()
        stages = state.get("stages", {}) if state.get("input_signature") == signature else {}
        stages.update(stage_updates)
        self._save_state(signature, stages)

    @staticmethod
    def _output_exists(output_path: Path) -> bool:
        """判断阶段产物是否存在且非空：目录至少有 1 个文件，文件 size>0。"""
        if output_path.is_dir():
            return any(output_path.iterdir())
        return output_path.is_file() and output_path.stat().st_size > 0

    def _stage_is_fresh(self, signature: str, stage_key: str, output_path: Path) -> bool:
        """判断某阶段是否已是最新：输入指纹一致、该阶段已记录完成、产物非空。"""
        state = self._load_state()
        if state.get("input_signature") != signature:
            return False
        if not state.get("stages", {}).get(stage_key):
            return False
        return self._output_exists(output_path)

    def parse_pdf_reports(self, parallel: bool = True, chunk_size: int = 2, max_workers: int = 10, force: bool = False):
        """解析 PDF 报告（支持并行处理）。

        启动时检测原始输入数据：若输入指纹未变化且解析产物已存在，则跳过解析；
        传入 force=True 可强制重新解析。
        """
        signature = self._compute_input_signature()
        if not force and self._stage_is_fresh(signature, "parsed", self.paths.parsed_reports_path):
            print("输入数据无更新，跳过 PDF 解析（force=True 可强制重跑）。")
            return

        if parallel:
            self.parse_pdf_reports_parallel(chunk_size=chunk_size, max_workers=max_workers)
        else:
            # 顺序解析（--sequential）：单进程逐份解析，便于调试
            logging.basicConfig(level=logging.DEBUG)
            pdf_parser = PDFParser(
                output_dir=self.paths.parsed_reports_path,
                csv_metadata_path=self.paths.subset_path
            )
            pdf_parser.debug_data_path = self.paths.parsed_reports_debug_path
            input_doc_paths = list(self.paths.pdf_reports_dir.glob("*.pdf"))
            pdf_parser.parse_and_export(input_doc_paths=input_doc_paths)
            print(f"PDF reports parsed (sequential) and saved to {self.paths.parsed_reports_path}")

        # 重新解析后，下游阶段（markdown/chunk/向量）全部失效
        self._update_state(signature, {"parsed": True, "markdown": False, "chunked": False, "vectorized": False, "bm25": False})

    def export_parsed_reports_to_markdown(self):
        """路径 A（Docling 解析）：把 01_parsed_reports/*.json 规整成 markdown，写到 03_reports_markdown。

        这是 Docling 解析产物与 chunk_reports 之间的桥：chunk_reports 只读 03_reports_markdown，
        而 parse_pdf_reports 只写 01_parsed_reports，此前缺少这一步导致数据流断裂。
        """
        preparation = PageTextPreparation(
            use_serialized_tables=self.run_config.use_serialized_tables,
            serialized_tables_instead_of_markdown=False
        )
        preparation.export_to_markdown(
            reports_dir=self.paths.parsed_reports_path,
            output_dir=self.paths.reports_markdown_path
        )
        print(f"Parsed reports exported to markdown in {self.paths.reports_markdown_path}")

    def process_parsed_reports(self, force: bool = False):
        """
        处理已解析的PDF报告，主要流程：
        1. 把解析结果（01_parsed_reports）规整为 markdown（03_reports_markdown）
        2. 对报告进行分块
        3. 创建向量数据库
        4. （可选，use_bm25_db=True 时）创建 BM25 数据库

        启动时检测原始输入数据：若输入指纹未变化且所需产物（markdown/chunk/向量库，以及
        use_bm25_db=True 时的 BM25 库）均已存在，则跳过整个建库流程；传入 force=True 可强制重建。
        注意：本方法读取 01_parsed_reports；若 PDF 有更新，请先运行 parse-pdfs 再运行本命令。
        """
        signature = self._compute_input_signature()
        use_bm25 = self.run_config.use_bm25_db
        stages_fresh = (
            self._stage_is_fresh(signature, "markdown", self.paths.reports_markdown_path)
            and self._stage_is_fresh(signature, "chunked", self.paths.documents_dir)
            and self._stage_is_fresh(signature, "vectorized", self.paths.vector_db_dir)
            and self._stage_is_fresh(signature, "vectorized", self.paths.company_documents_dir)
            and (not use_bm25 or self._stage_is_fresh(signature, "bm25", self.paths.bm25_db_path))
        )
        if not force and stages_fresh:
            print("输入数据无更新，且建库产物均已存在，跳过建库流程（force=True 可强制重建）。")
            return

        print("开始处理报告流程...")
        
        print("步骤0：解析结果规整为 markdown...")
        self.export_parsed_reports_to_markdown()
        
        print("步骤1：报告分块...")
        self.chunk_reports()
        
        print("步骤2：创建向量数据库...")
        self.create_vector_dbs()

        stage_updates = {"markdown": True, "chunked": True, "vectorized": True}
        if use_bm25:
            print("步骤3：创建 BM25 数据库...")
            self.create_bm25_db()
            stage_updates["bm25"] = True

        self._update_state(signature, stage_updates)
        print("报告处理流程已成功完成！")
        
    def _get_next_available_filename(self, base_path: Path) -> Path:
        """
        获取下一个可用的文件名，如果文件已存在则自动添加编号后缀。
        例如：若answers.json已存在，则返回answers_01.json等。
        """
        if not base_path.exists():
            return base_path
            
        stem = base_path.stem
        suffix = base_path.suffix
        parent = base_path.parent
        
        counter = 1
        while True:
            new_filename = f"{stem}_{counter:02d}{suffix}"
            new_path = parent / new_filename
            
            if not new_path.exists():
                return new_path
            counter += 1

    def process_questions(self):
        # 若启用 BM25 但 BM25 库尚未构建，则先自动构建（process-questions --config max 依赖它）
        if self.run_config.use_bm25_db and not self._output_exists(self.paths.bm25_db_path):
            print("检测到 use_bm25_db=True 但 BM25 库不存在，自动构建 BM25 数据库...")
            self.create_bm25_db()

        # 处理所有问题，生成答案文件
        processor = QuestionsProcessor(
            vector_db_dir=self.paths.vector_db_dir,
            documents_dir=self.paths.company_documents_dir,
            questions_file_path=self.paths.questions_file_path,
            new_challenge_pipeline=True,
            subset_path=self.paths.subset_path,
            parent_document_retrieval=self.run_config.parent_document_retrieval,
            llm_reranking=self.run_config.llm_reranking,
            llm_reranking_sample_size=self.run_config.llm_reranking_sample_size,
            top_n_retrieval=self.run_config.top_n_retrieval,
            parallel_requests=self.run_config.parallel_requests,
            api_provider=self.run_config.api_provider,
            answering_model=self.run_config.answering_model,
            full_context=self.run_config.full_context,
            use_bm25_db=self.run_config.use_bm25_db,
            bm25_db_dir=self.paths.bm25_db_path
        )
        
        output_path = self._get_next_available_filename(self.paths.answers_file_path)
        
        _ = processor.process_all_questions(
            output_path=output_path,
            submission_file=self.run_config.submission_file,
            pipeline_details=self.run_config.pipeline_details
        )
        print(f"Answers saved to {output_path}")

    def answer_single_question(self, question: str, kind: str = "string"):
        """
        单条问题即时推理，返回结构化答案（dict）。
        kind: 支持 'string'、'number'、'boolean'、'names' 等
        """
        t0 = time.time()
        print("[计时] 开始初始化 QuestionsProcessor ...")
        processor = QuestionsProcessor(
            vector_db_dir=self.paths.vector_db_dir,
            documents_dir=self.paths.company_documents_dir,
            questions_file_path=None,  # 单问无需文件
            new_challenge_pipeline=True,
            subset_path=self.paths.subset_path,
            parent_document_retrieval=self.run_config.parent_document_retrieval,
            llm_reranking=self.run_config.llm_reranking,
            llm_reranking_sample_size=self.run_config.llm_reranking_sample_size,
            top_n_retrieval=self.run_config.top_n_retrieval,
            parallel_requests=1,
            api_provider=self.run_config.api_provider,
            answering_model=self.run_config.answering_model,
            full_context=self.run_config.full_context,
            use_bm25_db=self.run_config.use_bm25_db,
            bm25_db_dir=self.paths.bm25_db_path
        )
        t1 = time.time()
        print(f"[计时] QuestionsProcessor 初始化耗时: {t1-t0:.2f} 秒")
        print("[计时] 开始调用 process_single_question ...")
        answer = processor.process_single_question(question, kind=kind)
        t2 = time.time()
        print(f"[计时] process_single_question 推理耗时: {t2-t1:.2f} 秒")
        print(f"[计时] answer_single_question 总耗时: {t2-t0:.2f} 秒")
        return answer

preprocess_configs = {"ser_tab": RunConfig(use_serialized_tables=True),
                      "no_ser_tab": RunConfig(use_serialized_tables=False)}

base_config = RunConfig(
    parallel_requests=10,
    submission_file=True,
    pipeline_details="Custom pdf parsing + vDB + Router + SO CoT; llm = GPT-4o-mini",
    config_suffix="_base"
)

parent_document_retrieval_config = RunConfig(
    parent_document_retrieval=True,
    parallel_requests=20,
    submission_file=True,
    pipeline_details="Custom pdf parsing + vDB + Router + Parent Document Retrieval + SO CoT; llm = GPT-4o",
    answering_model="qwen-turbo",
    config_suffix="_pdr"
)

## 这里
max_config = RunConfig(
    use_serialized_tables=False,
    parent_document_retrieval=True,
    llm_reranking=True,
    use_bm25_db=True,
    parallel_requests=4,
    submission_file=True,
    pipeline_details="Custom pdf parsing + vDB + BM25 hybrid + Router + Parent Document Retrieval + reranking + SO CoT; llm = qwen-turbo",
    answering_model="qwen-turbo",
    config_suffix="_qwen_turbo"
)


configs = {"base": base_config,
           "pdr": parent_document_retrieval_config,
           "max": max_config}


# 你可以直接在本文件中运行任意方法：
# python .\src\pipeline.py
# 只需取消你想运行的方法的注释即可
# 你也可以修改 run_config 以尝试不同的配置
if __name__ == "__main__":
    # 设置数据集根目录
    root_path = here() / "data" / "stock_data"
    print("root_path:", root_path)

    # 初始化主流程，使用推荐的最佳配置
    pipeline = Pipeline(root_path, run_config=max_config)

    # 1) 解析 PDF → 01_parsed_reports（输入无更新时自动跳过）
    pipeline.parse_pdf_reports()

    # 2) 桥接(01→markdown) + 分块 + 建向量库（输入无更新时自动跳过）
    pipeline.process_parsed_reports()

    # 3) 处理问题并生成答案，具体逻辑取决于 run_config（默认 questions.json）
    pipeline.process_questions()

    print("完成")
