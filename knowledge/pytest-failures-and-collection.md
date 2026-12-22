---
title: pytest 运行、收集错误与断言失败排查
source: https://docs.pytest.org/en/stable/how-to/failures.html
---

# pytest 运行、收集错误与断言失败排查

使用 `python -m pytest` 运行测试可以确保使用当前解释器对应的 pytest；在仓库根目录设置 `PYTHONPATH=src` 或配置 `pythonpath = ["src"]` 可以让 `src` 布局项目正常导入。

`pytest --collect-only -q` 只执行测试收集阶段，用于快速定位 `ERROR collecting` 收集错误；`conftest.py` 导入失败会导致其所在目录及其子目录下所有测试无法被收集。

`pytest -x` 在第一个失败用例后停止，`pytest --maxfail=1` 与 `--lf` 只重跑上次失败的用例，`pytest -k "keyword"` 按名称表达式筛选用例。

`pytest.raises(ExpectedError, match="正则")` 断言代码块内抛出了指定异常；`pytest.mark.parametrize` 可以将同一测试逻辑参数化为多组输入。

断言失败时 pytest 会展示左右两侧表达式的实际值（assertion introspection）。当返回值是浮点数时比较应使用 `pytest.approx`，比较异常消息时应核对大小写与完整文本。

使用 `pytest --fixtures` 查看可用夹具，`pytest -v` 输出每个用例的完整名称，`pytest --tb=short` 可缩短回溯信息以便在长输出中快速定位首个项目源码帧。
