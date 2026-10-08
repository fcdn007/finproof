import io
import os
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import requests
from PyPDF2 import PdfReader
from dotenv import load_dotenv

load_dotenv()

# MinerU 精准解析服务 token，从项目根目录 .env 的 MINERU_API_KEY 读取，请勿硬编码进代码
api_key = os.getenv('MINERU_API_KEY', '')
OSS_PDF_PREFIX = 'https://vl-image.oss-cn-shanghai.aliyuncs.com/pdf/'
# MinerU 精准解析单次最多 200 页
MAX_PAGES_PER_TASK = 200
# MinerU 产物统一落盘目录（{task_id}.zip + 同名解压目录），避免污染项目根目录
MINERU_OUTPUT_DIR = Path(__file__).resolve().parent.parent / 'data' / 'stock_data' / 'mineru_outputs'


def _auth_header():
    if not api_key:
        raise RuntimeError('未配置 MINERU_API_KEY，请在项目根目录的 .env 中添加该键')
    return {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {api_key}',
    }


def build_pdf_url(file_name):
    # 中文和特殊字符必须编码，否则 MinerU 服务端拉文件会重试失败
    return OSS_PDF_PREFIX + quote(file_name)


def get_page_count(pdf_url):
    res = requests.get(pdf_url, timeout=60)
    res.raise_for_status()
    return len(PdfReader(io.BytesIO(res.content)).pages)


def iter_page_ranges(total_pages):
    start = 1
    while start <= total_pages:
        end = min(start + MAX_PAGES_PER_TASK - 1, total_pages)
        yield f'{start}-{end}'
        start = end + 1


def get_task_id(file_name, page_ranges=None):
    url = 'https://mineru.net/api/v4/extract/task'
    pdf_url = build_pdf_url(file_name)
    # 这份财报是 Word 导出的数字 PDF，不需要 OCR
    data = {
        'url': pdf_url,
        'is_ocr': False,
        'enable_formula': False,
    }
    if page_ranges:
        data['page_ranges'] = page_ranges

    res = requests.post(url, headers=_auth_header(), json=data)
    print(res.status_code)
    print(res.json())
    print(res.json()['data'])
    task_id = res.json()['data']['task_id']
    return task_id


def get_result(task_id):
    url = f'https://mineru.net/api/v4/extract/task/{task_id}'

    while True:
        res = requests.get(url, headers=_auth_header())
        result = res.json()['data']
        print(result)
        state = result.get('state')
        err_msg = result.get('err_msg', '')
        if state in ['pending', 'running']:
            print('任务未完成，等待5秒后重试...')
            time.sleep(5)
            continue
        if err_msg:
            print(f'任务出错: {err_msg}')
            return None
        if state == 'done':
            full_zip_url = result.get('full_zip_url')
            if full_zip_url:
                MINERU_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                local_filename = MINERU_OUTPUT_DIR / f'{task_id}.zip'
                print(f'开始下载: {full_zip_url}')
                r = requests.get(full_zip_url, stream=True)
                with open(local_filename, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                print(f'下载完成，已保存到: {local_filename}')
                extract_dir = unzip_file(local_filename)
                return extract_dir
            print('未找到 full_zip_url，无法下载。')
            return None
        print(f'未知状态: {state}')
        return None


def unzip_file(zip_path, extract_dir=None):
    """
    解压指定的zip文件到目标文件夹。
    :param zip_path: zip文件路径
    :param extract_dir: 解压目标文件夹，默认为zip同名目录
    """
    zip_path = Path(zip_path)
    if extract_dir is None:
        # 去掉 .zip 后缀即为解压目录（原 rstrip('.zip') 会误删结尾的 .zip 字符）
        extract_dir = zip_path.with_suffix('')
    extract_dir = Path(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, 'r') as zip_ref:
        zip_ref.extractall(extract_dir)
    print(f'已解压到: {extract_dir}')
    return extract_dir


def parse_pdf(file_name):
    """
    解析 OSS 上的 PDF。超过 200 页时按官方上限分段提交，再合并 full.md。
    :return: 合并后的 markdown 路径
    """
    pdf_url = build_pdf_url(file_name)
    total_pages = get_page_count(pdf_url)
    print(f'PDF 共 {total_pages} 页: {file_name}')

    md_parts = []
    last_extract_dir = None
    for page_ranges in iter_page_ranges(total_pages):
        print(f'提交解析范围: {page_ranges}')
        task_id = get_task_id(file_name, page_ranges=page_ranges)
        print('task_id:', task_id)
        extract_dir = get_result(task_id)
        if not extract_dir:
            raise RuntimeError(f'页范围 {page_ranges} 解析失败')
        md_path = Path(extract_dir) / 'full.md'
        with open(md_path, 'r', encoding='utf-8') as f:
            md_parts.append(f.read())
        last_extract_dir = extract_dir

    merged_path = Path(last_extract_dir) / 'full.md'
    with open(merged_path, 'w', encoding='utf-8') as f:
        f.write('\n\n'.join(md_parts))
    return merged_path


if __name__ == '__main__':
    file_name = '【财报】中芯国际：中芯国际2024年年度报告.pdf'
    parse_pdf(file_name)
