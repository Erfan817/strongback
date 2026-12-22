# demo_py_workspace

Strongback 的演示排障工作区：一个真实可运行 `pytest` 的小型 Python 工程。

## 初始状态

- `calc.safe_divide(10, 0)` 会抛出 `ZeroDivisionError`。
- `tests/test_calc.py::test_safe_divide_by_zero_returns_zero` 因此失败，其余 3 个用例通过。

## 运行测试

```powershell
Set-Location D:\Strongback\examples\demo_py_workspace
python -m pytest -q
```

## 预期修复

在 `calc.py` 的 `safe_divide` 中加入 `if denominator == 0: return 0.0`，修复后 `python -m pytest -q` 应输出 `4 passed`。

> 说明：该工作区中的 `safe_divide` 缺陷是 Strongback 四阶段闭环演示用例的输入；修复后如需反复演示，请还原 `calc.py`。
