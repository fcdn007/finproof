"""命令行入口。

真正的实现位于 ``src/ragcy/cli.py``，这里只做 src-layout 的路径引导，
保证在任意工作目录下执行 ``python main.py ...`` 都能找到 ``ragcy`` 包。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from ragcy.cli import cli  # noqa: E402  （必须在 sys.path 调整之后导入）

if __name__ == "__main__":
    cli()
