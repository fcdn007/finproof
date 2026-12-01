"""包级入口：`python -m finproof` 等价于 `finproof` 命令。

免安装用法（在仓库根目录执行即可，import finproof 落在当前目录的包上）::

    python -m finproof --help
"""

from finproof.cli import cli

if __name__ == "__main__":
    cli()
