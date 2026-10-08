import click
from pathlib import Path
from pyprojroot import here
from src.pipeline import Pipeline, configs, preprocess_configs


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
@click.option('--parallel/--sequential', default=True, help='Run parsing in parallel or sequential mode')
@click.option('--chunk-size', default=2, help='Number of PDFs to process in each worker')
@click.option('--max-workers', default=10, help='Number of parallel worker processes')
@click.option('--force', is_flag=True, default=False, help='Force re-parsing even if input data is unchanged')
def parse_pdfs(parallel, chunk_size, max_workers, force):
    """Parse PDF reports with optional parallel processing."""
    root_path = _data_root()
    pipeline = Pipeline(root_path)
    
    click.echo(f"Parsing PDFs (parallel={parallel}, chunk_size={chunk_size}, max_workers={max_workers}, force={force})")
    pipeline.parse_pdf_reports(parallel=parallel, chunk_size=chunk_size, max_workers=max_workers, force=force)

@cli.command()
@click.option('--max-workers', default=10, help='Number of workers for table serialization')
def serialize_tables(max_workers):
    """Serialize tables in parsed reports using parallel threading."""
    root_path = _data_root()
    pipeline = Pipeline(root_path)
    
    click.echo(f"Serializing tables (max_workers={max_workers})...")
    pipeline.serialize_tables(max_workers=max_workers)

@cli.command()
@click.option('--config', type=click.Choice(['ser_tab', 'no_ser_tab']), default='no_ser_tab', help='Configuration preset to use')
@click.option('--force', is_flag=True, default=False, help='Force rebuilding databases even if input data is unchanged')
def process_reports(config, force):
    """Process parsed reports through the pipeline stages."""
    root_path = _data_root()
    run_config = preprocess_configs[config]
    pipeline = Pipeline(root_path, run_config=run_config)
    
    click.echo(f"Processing parsed reports (config={config}, force={force})...")
    pipeline.process_parsed_reports(force=force)

@cli.command()
@click.option('--config', type=click.Choice(['base', 'pdr', 'max']), default='base', help='Configuration preset to use')
def process_questions(config):
    """Process questions using the pipeline."""
    root_path = _data_root()
    run_config = configs[config]
    pipeline = Pipeline(root_path, run_config=run_config)
    
    click.echo(f"Processing questions (config={config})...")
    pipeline.process_questions()

if __name__ == '__main__':
    cli()