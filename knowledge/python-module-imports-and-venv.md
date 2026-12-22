---
title: Python 模块导入路径、src 布局与虚拟环境排查
source: https://docs.python.org/3/tutorial/venv.html
---

# Python 模块导入路径、src 布局与虚拟环境排查

`ModuleNotFoundError: No module named 'xxx'` 通常意味着 `xxx` 不在当前解释器的 `sys.path` 中。使用 `python -c "import sys; print(sys.executable); print(sys.path)"` 可以确认实际解释器与模块搜索路径。

`src` 布局把包放在 `src/<package>/` 下，需要在仓库根目录设置 `PYTHONPATH=src`，或者在 `pyproject.toml` 中配置 `[tool.pytest.ini_options] pythonpath = ["src"]`，否则导入会失败或误导入其他目录的同名包。

虚拟环境由 `python -m venv .venv` 创建；Windows 下用 `.venv\Scripts\python.exe`，Linux 与 macOS 下用 `.venv/bin/python` 运行命令，避免裸 `pytest` 指向全局环境。

判断一个缺失模块是第三方依赖还是项目内模块：检查 `pyproject.toml` 的 `dependencies` 与 `requirements.txt` 是否声明，项目内模块则检查文件名与包目录下是否存在 `__init__.py`。

使用 `python -m strongback --version` 这类模块入口可以验证 `PYTHONPATH` 是否正确设置；若在 `src` 目录内部运行测试，顶层包导入可能错位，应回到仓库根目录再执行。
