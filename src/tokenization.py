"""中文友好的 BM25 分词工具。

索引期（ingestion）与查询期（retrieval）必须使用同一个函数，保证 token 一致。
"""
import re
from typing import List

# CJK 统一表意文字区间（含扩展 A），覆盖中文常用字。
_CJK_RUN = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff]+')


def tokenize_for_bm25(text: str) -> List[str]:
    """对文本做 BM25 分词。

    中文无空格，若用空白分词（``str.split``）会把整段连续中文当成一个 token，
    导致查询与文档几乎无法命中。这里改为：

    - 连续 CJK 段切为重叠二元组（单个字则保留该字），如 ``"产能利用率"`` →
      ``["产能", "能利", "利用", "用率"]``；
    - 非 CJK 段（英文 / 数字 / 标点）仍按空白切分。

    这样中文查询与文档能用同一套 token 正确匹配，且无需引入第三方分词库。
    """
    tokens: List[str] = []
    pos = 0
    for m in _CJK_RUN.finditer(text):
        # 两个中文段之间的非中文部分按空白切分
        tokens.extend(text[pos:m.start()].split())
        run = m.group()
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
        pos = m.end()
    tokens.extend(text[pos:].split())
    return tokens
