"""命令行入口。

真正的实现位于 ``src/finproof/cli.py``。安装方式（一次即可）::

    pip install -e .

之后在任意工作目录都能 `finproof ...` / `python main.py ...`；
未安装时请先执行上面的命令，脚本不再做 sys.path 魔法。
"""

from finproof.cli import cli

if __name__ == "__main__":
    cli()
