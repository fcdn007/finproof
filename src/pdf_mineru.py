"""MinerU 精准解析 API 客户端（本地文件上传版）。

流程（官方 /api/v4/file-urls/batch「批量文件上传解析」）：

    1. 申请上传链接：POST /api/v4/file-urls/batch  ->  batch_id + file_urls
    2. 把本地文件 PUT 到 file_urls（上传时官方要求不要带 Content-Type）
    3. 平台会自动扫描已上传文件并提交解析任务，轮询
       GET /api/v4/extract-results/batch/{batch_id}
    4. 下载 full_zip_url -> 解压 -> 取 full.md

不再依赖阿里云 OSS：文件直接从本地磁盘传到 MinerU 自己的存储。
"""

import json
import os
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

import requests
from PyPDF2 import PdfReader, PdfWriter
from dotenv import load_dotenv

load_dotenv()

# MinerU 精准解析服务 token，从项目根目录 .env 的 MINERU_API_KEY 读取，请勿硬编码进代码
api_key = os.getenv('MINERU_API_KEY', '')

API_BASE = 'https://mineru.net/api/v4'
# 官方限制：单文件 ≤ 200 页（实测超过会返回 -60006 / "number of pages exceeds limit"）
# / ≤ 200MB，单次批量 ≤ 200 个文件。超页文档在本地切片后再批量上传。
MAX_PAGES_PER_TASK = 200
MAX_FILES_PER_BATCH = 200
# 模型版本：pipeline（默认）/ vlm / MinerU-HTML
MODEL_VERSION = 'pipeline'
# 这批财报是 Word 导出的数字 PDF，不需要 OCR，也不需要公式识别
IS_OCR = False
ENABLE_FORMULA = False
ENABLE_TABLE = True
LANGUAGE = 'ch'
# 结果轮询参数
POLL_INTERVAL_SECONDS = 5
POLL_TIMEOUT_SECONDS = 3600
# MinerU 产物统一落盘目录（{batch_id}.zip + 同名解压目录），避免污染项目根目录
MINERU_OUTPUT_DIR = Path(__file__).resolve().parent.parent / 'data' / 'stock_data' / 'mineru_outputs'


def _auth_header(with_json=False):
    if not api_key:
        raise RuntimeError('未配置 MINERU_API_KEY，请在项目根目录的 .env 中添加该键')
    headers = {'Authorization': f'Bearer {api_key}'}
    if with_json:
        headers['Content-Type'] = 'application/json'
    return headers


# 凭证失效相关错误码：A0202 无效 token、A0211 token 已过期
CREDENTIAL_ERROR_CODES = ('A0202', 'A0211')


def _is_credential_error(res, payload):
    """判断响应是否属于「凭证无效 / 已过期」。"""
    return res.status_code in (401, 403) or payload.get('code') in CREDENTIAL_ERROR_CODES


def _credential_error_message(res, payload):
    return (
        f'MinerU 凭证已失效/过期（HTTP {res.status_code}，code={payload.get("code")}，'
        f'msg={payload.get("msg")}）：请更新项目根目录 .env 中的 MINERU_API_KEY 后重试'
    )


def check_credentials(timeout=30):
    """预检 MINERU_API_KEY 是否可用（只发一次只读请求，不消耗解析配额）。

    有效返回 True；未配置或已失效/过期时抛 RuntimeError 并提示更新 .env。
    """
    if not api_key:
        raise RuntimeError('未配置 MINERU_API_KEY，请在项目根目录的 .env 中添加该键')
    res = requests.get(
        f'{API_BASE}/extract-results/batch/credential-probe',
        headers=_auth_header(),
        timeout=timeout,
    )
    try:
        payload = res.json()
    except ValueError:
        raise RuntimeError(f'凭证校验失败：HTTP {res.status_code}，响应不是 JSON：{res.text[:200]}')
    if _is_credential_error(res, payload):
        raise RuntimeError(_credential_error_message(res, payload))
    return True


def _check_response(res, action):
    """校验 MinerU 统一响应格式 {code, msg, data}，返回 data。"""
    try:
        payload = res.json()
    except ValueError:
        raise RuntimeError(f'{action}失败：HTTP {res.status_code}，响应不是 JSON：{res.text[:200]}')
    if _is_credential_error(res, payload):
        raise RuntimeError(_credential_error_message(res, payload))
    if res.status_code != 200 or payload.get('code') != 0:
        raise RuntimeError(
            f'{action}失败：HTTP {res.status_code}，code={payload.get("code")}，msg={payload.get("msg")}'
        )
    return payload.get('data') or {}


def get_page_count(pdf_path):
    """读取本地 PDF 页数（用于判断是否需要按页拆分）。"""
    return len(PdfReader(str(pdf_path)).pages)


def _split_pdf_by_pages(pdf_path, pages_per_part=MAX_PAGES_PER_TASK):
    """把超过单任务页数上限的 PDF 拆成临时分片。

    上传接口不支持 page_ranges，因此超限文档改为在本地按页切片后再上传。
    :return: (临时目录, [分片路径...])，分片按页码升序
    """
    pdf_path = Path(pdf_path)
    reader = PdfReader(str(pdf_path))
    tmp_dir = Path(tempfile.mkdtemp(prefix='mineru_split_'))
    parts = []
    for start in range(0, len(reader.pages), pages_per_part):
        end = min(start + pages_per_part, len(reader.pages))
        writer = PdfWriter()
        for page in reader.pages[start:end]:
            writer.add_page(page)
        part_path = tmp_dir / f'{pdf_path.stem}.p{start + 1}-{end}.pdf'
        with open(part_path, 'wb') as f:
            writer.write(f)
        parts.append(part_path)
    return tmp_dir, parts


def apply_upload_urls(file_names, data_ids=None):
    """申请上传链接。返回 (batch_id, [upload_url, ...])，顺序与入参一致。"""
    files = []
    for index, name in enumerate(file_names):
        item = {'name': name, 'is_ocr': IS_OCR}
        if data_ids:
            item['data_id'] = data_ids[index]
        files.append(item)

    data = {
        'enable_formula': ENABLE_FORMULA,
        'enable_table': ENABLE_TABLE,
        'language': LANGUAGE,
        'model_version': MODEL_VERSION,
        'files': files,
    }
    res = requests.post(
        f'{API_BASE}/file-urls/batch', headers=_auth_header(with_json=True), json=data, timeout=60
    )
    payload = _check_response(res, '申请上传链接')
    batch_id = payload.get('batch_id')
    urls = payload.get('file_urls') or []
    if not batch_id or len(urls) != len(file_names):
        raise RuntimeError(f'申请上传链接返回异常：batch_id={batch_id}，file_urls={urls}')
    return batch_id, urls


def upload_file(upload_url, local_path):
    """PUT 本地文件到申请到的上传链接。官方要求此时不要带 Content-Type，requests 默认不带。"""
    with open(local_path, 'rb') as f:
        res = requests.put(upload_url, data=f, timeout=600)
    if res.status_code != 200:
        raise RuntimeError(f'上传 {Path(local_path).name} 失败：HTTP {res.status_code}，{res.text[:200]}')
    print(f'已上传: {Path(local_path).name}')


def wait_for_batch(batch_id, expected_count, timeout=POLL_TIMEOUT_SECONDS):
    """轮询批量解析结果，直到 expected_count 个文件全部 done 或出现 failed。"""
    url = f'{API_BASE}/extract-results/batch/{batch_id}'
    deadline = time.time() + timeout
    while True:
        res = requests.get(url, headers=_auth_header(), timeout=60)
        payload = _check_response(res, '查询批量解析结果')
        results = payload.get('extract_result') or []

        failed = [r for r in results if r.get('state') == 'failed']
        if failed:
            detail = '; '.join(f'{r.get("file_name")}: {r.get("err_msg")}' for r in failed)
            raise RuntimeError(f'解析失败：{detail}')

        done = [r for r in results if r.get('state') == 'done']
        if len(done) >= expected_count:
            return results

        if time.time() > deadline:
            states = [r.get('state') for r in results]
            raise TimeoutError(f'等待批量任务 {batch_id} 超时（{timeout}s），当前状态：{states}')

        print(f'任务未完成（{len(done)}/{expected_count}），{POLL_INTERVAL_SECONDS}s 后重试...')
        time.sleep(POLL_INTERVAL_SECONDS)


def unzip_file(zip_path, extract_dir=None):
    """
    解压指定的 zip 文件到目标文件夹。
    :param zip_path: zip 文件路径
    :param extract_dir: 解压目标文件夹，默认为 zip 同名目录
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


def download_and_extract(zip_url, key):
    """下载解析结果 zip 并解压，返回解压目录。"""
    MINERU_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    local_zip = MINERU_OUTPUT_DIR / f'{key}.zip'
    print(f'开始下载: {zip_url}')
    with requests.get(zip_url, stream=True, timeout=600) as res:
        res.raise_for_status()
        with open(local_zip, 'wb') as f:
            for chunk in res.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
    print(f'下载完成，已保存到: {local_zip}')
    return unzip_file(local_zip)


def _ordered_results(results, data_ids, upload_paths):
    """把批量结果按提交顺序归位（优先用 data_id，缺失时回退文件名）。"""
    by_data_id = {r.get('data_id'): r for r in results if r.get('data_id')}
    ordered = [by_data_id.get(data_id) for data_id in data_ids]
    if any(r is None for r in ordered):
        by_name = {r.get('file_name'): r for r in results}
        ordered = [by_name.get(p.name) for p in upload_paths]
    return ordered


def _page_offset_from_name(pdf_path):
    """从分片文件名 `{stem}.p{start}-{end}.pdf` 推算页码偏移（0-based）。

    未拆分的整份 PDF 返回 0；第 2 片（p201-222）返回 200，这样它的第 1 页
    才能映射回原 PDF 的第 201 页。
    """
    match = re.search(r'\.p(\d+)-\d+$', Path(pdf_path).stem)
    return int(match.group(1)) - 1 if match else 0


def _page_blocks_from_content_list(extract_dir):
    """读取 MinerU 产物里的 `*_content_list.json`，返回 [(1-based 页码, 文本块)]（保持阅读顺序）。

    MinerU 的 full.md **不含页码**，只有 content_list.json 的 `page_idx` 记录每个内容块属于哪一页。
    下游 `text_splitter._build_page_line_map` 依赖 markdown 里的 `# Page N` 标记才能把 chunk 映射
    成真实 PDF 页码，所以这里把它取出来用于补标记。
    """
    candidates = sorted(Path(extract_dir).glob('*_content_list.json'))
    if not candidates:
        return []
    try:
        items = json.loads(candidates[0].read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    blocks = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = (item.get('text') or '').strip()
        page_idx = item.get('page_idx')
        if not text or not isinstance(page_idx, int):
            continue
        blocks.append((page_idx + 1, text))
    return blocks


def _inject_page_markers(markdown, blocks, page_offset=0):
    """按 content_list 的阅读顺序，在 markdown 里插入 `# Page N` 行（只插入，不改动原内容）。

    找不到的文本块（表格/公式/图片等被 MinerU 重新渲染过）直接跳过；页码在下一个能匹配到的
    块前面补上，因此不会出现「整份没有页码」。
    """
    if not blocks:
        return markdown

    inserts = []          # [(插入位置, 页码)]，位置单调递增
    cursor = 0
    current_page = None
    for page_no, text in blocks:
        pos = markdown.find(text, cursor)
        if pos < 0:
            continue
        cursor = pos + len(text)
        page_no += page_offset
        if page_no != current_page:
            line_start = markdown.rfind('\n', 0, pos) + 1
            inserts.append((line_start, page_no))
            current_page = page_no

    if not inserts:
        return markdown

    pieces = []
    previous = 0
    for pos, page_no in inserts:
        pos = max(pos, previous)
        pieces.append(markdown[previous:pos])
        if pieces[-1] and not pieces[-1].endswith('\n'):
            pieces.append('\n\n')
        pieces.append(f'# Page {page_no}\n\n')
        previous = pos
    pieces.append(markdown[previous:])
    return ''.join(pieces)


def parse_pdf(pdf_path):
    """用 MinerU 解析本地 PDF，返回包含完整内容的 markdown 路径。

    超过 MAX_PAGES_PER_TASK 页时在本地按页拆分，一次性上传全部分片，再按页序合并 full.md。
    """
    pdf_path = Path(pdf_path).expanduser().resolve()
    if not pdf_path.is_file():
        raise FileNotFoundError(f'PDF 不存在: {pdf_path}')

    total_pages = get_page_count(pdf_path)
    print(f'PDF 共 {total_pages} 页: {pdf_path.name}')

    tmp_dir = None
    if total_pages > MAX_PAGES_PER_TASK:
        tmp_dir, upload_paths = _split_pdf_by_pages(pdf_path)
        print(f'超过单任务 {MAX_PAGES_PER_TASK} 页上限，已拆分为 {len(upload_paths)} 个分片')
    else:
        upload_paths = [pdf_path]

    if len(upload_paths) > MAX_FILES_PER_BATCH:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise RuntimeError(f'分片数 {len(upload_paths)} 超过单次批量上限 {MAX_FILES_PER_BATCH}')

    run_id = uuid.uuid4().hex[:8]
    data_ids = [f'{run_id}-{index:03d}' for index in range(len(upload_paths))]

    try:
        batch_id, urls = apply_upload_urls([p.name for p in upload_paths], data_ids=data_ids)
        print(f'batch_id: {batch_id}')
        for url, part_path in zip(urls, upload_paths):
            upload_file(url, part_path)

        results = wait_for_batch(batch_id, expected_count=len(upload_paths))
        ordered = _ordered_results(results, data_ids, upload_paths)
        if any(r is None or not r.get('full_zip_url') for r in ordered):
            raise RuntimeError(f'批量任务 {batch_id} 返回结果不完整：{results}')

        md_parts = []
        for index, result in enumerate(ordered):
            extract_dir = download_and_extract(result['full_zip_url'], f'{batch_id}_{index:03d}')
            md_path = Path(extract_dir) / 'full.md'
            if not md_path.is_file():
                raise RuntimeError(f'解析产物缺少 full.md: {extract_dir}')
            text = md_path.read_text(encoding='utf-8')
            # MinerU 的 full.md 不带页码，用 content_list.json 的 page_idx 补 `# Page N`，
            # 否则下游 text_splitter 只能把行号当页码
            blocks = _page_blocks_from_content_list(extract_dir)
            md_parts.append(_inject_page_markers(text, blocks, _page_offset_from_name(upload_paths[index])))

        merged_path = MINERU_OUTPUT_DIR / f'{batch_id}.md'
        merged_path.write_text('\n\n'.join(md_parts), encoding='utf-8')
        print(f'合并完成: {merged_path}')
        return merged_path
    finally:
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == '__main__':
    import sys

    default_pdf = (
        Path(__file__).resolve().parent.parent
        / 'data' / 'stock_data' / 'pdf_reports' / '【财报】中芯国际：中芯国际2024年年度报告.pdf'
    )
    parse_pdf(Path(sys.argv[1]) if len(sys.argv) > 1 else default_pdf)
