# __init__.py 分析报告

> 面向：想知道 `src/__init__.py` 为什么是空文件、扁平布局下它到底还起什么作用的人。
> 覆盖：`src/__init__.py`（0 字节、0 行），即 `src` 目录下的初始化文件。
> 最后更新：2026-11-30

## 0. 一句话定位

**空文件，运行期没有任何作用**：当前项目采用**扁平布局**——`main.py` 把 `src/` 注入 `sys.path`（`main.py:10`），所有模块都以顶层名互相导入（如 `src/finproof/retrieval/hybrid.py:5` 的 `from indexing.tokenization import tokenize_for_bm25`），全仓库不存在 `from src.xxx` 写法。因此本文件不是包标记，也不需要存在；保留它只是为了兼容按 src-layout 识别项目的工具与旧引用，删掉也不影响运行。

```
项目根 /home/fcnd007/project/finproof
   ├─ main.py          ← sys.path.insert(0, ".../src")，然后 `from cli import cli`
   └─ src/             ← 被当作「源码根目录」而不是包
        ├─ __init__.py  ← 本文件：0 字节，扁平布局下非必需，仅兼容保留
        ├─ pipeline.py
        ├─ cli.py
        └─ ...（其余模块，彼此以 `from pipeline import ...` 这类顶层名导入）
```

## 1. 模块职责

- **是什么**：一个 0 字节的空文件。Python 导入 `src` 时会执行它，但因为没有任何语句，执行不产生任何副作用。
- **不是什么**：
  - 不是让 `src.` 前缀导入成立的包标记：项目里没有这种导入，`main.py` 靠 `sys.path` 注入让 `pipeline` / `cli` / `agent` 等成为顶层模块。
  - 不做 `__all__` 声明、不预导入子模块、不设置包级常量、不读 `.env`、不初始化日志、不注册 CLI 命令。
  - 不是 namespace package 的替代方案：扁平布局下 `src` 本身不被当作包使用，删掉 `src/__init__.py` 后 `python main.py ...` 的行为不变。

对外符号清单：

| 符号 | 行号 | 类型 | 职责 |
|---|---|---|---|
| （无） | — | — | 文件为空，无任何符号 |

## 2. 关键类与函数详解

无。本文件不含任何定义、语句或注释。

## 3. 数据流

不参与运行期数据流。启动路径是：

1. `python main.py ...` 执行 `main.py`，`:10` 把 `src/` 插到 `sys.path[0]`；
2. `:12` `from cli import cli` 以顶层模块加载 `src/finproof/cli.py`，后续 `cli.py` / `pipeline.py` 内部同样用 `from pipeline import ...`、`from agent import ...` 等扁平导入；
3. 整条链路不会导入 `src`，因此 `src/__init__.py` 通常根本不会被执行。

## 4. 依赖与配置

| 项目 | 值 |
|---|---|
| 第三方依赖 | 无 |
| 项目内依赖 | 无 |
| 环境变量 | 无 |
| 文件路径 | 无 |
| 大小 / 行数 | 0 字节 / 0 行 |

## 5. 调用关系

- **被谁使用**：运行期没有调用方。只有显式 `import src`、或按 src-layout 扫描包的工具（部分 IDE / 打包器）会碰到它。
- **它调用了谁**：无。

## 6. 注意事项 / 坑

1. **不要往这里放包级副作用**：虽然当前链路不导入 `src`，但一旦有人 `import src`，本文件就会执行；放入读 `.env`、初始化 `dashscope.api_key`、`logging.basicConfig`、建客户端等逻辑，会把副作用带进导入期。各模块的初始化仍应留在自己的构造器里（如 `src/finproof/retrieval/hybrid.py:129–130`、`src/finproof/indexing/ingestion.py:97` 的 `dashscope.api_key`）。
2. **不要在 `__init__.py` 里预导入子模块**：`pipeline.py` 会拉起 docling、faiss、dashscope 等重依赖，`from . import pipeline` 会让任何 `import src` 都被迫加载整条重依赖链。
3. **删除本文件不影响运行**：扁平布局只依赖 `main.py:10` 的 `sys.path` 注入；保留它是为了兼容旧引用与工具识别，不是功能需要。若删除，`python -m src.pipeline` 这类以 `src.` 为前缀的用法才会受影响（当前仓库没有这种用法）。
4. 编辑器里的空文件警告可忽略。

## 7. 最小使用示例

无需直接使用。验证它确实是空文件、且不参与导入：

```bash
cd /home/fcnd007/project/finproof
wc -c src/__init__.py          # 0 src/__init__.py
python -c "import src; print(src.__file__, src.__package__)"
# /home/fcnd007/project/finproof/src/__init__.py  →  src
```
