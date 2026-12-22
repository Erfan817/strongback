---
title: Python 异常类型与 Traceback 栈回溯定位
source: https://docs.python.org/3/tutorial/errors.html
---

# Python 异常类型与 Traceback 栈回溯定位

Python 的 Traceback 从最早的调用帧向下排列到实际抛出异常的最后一帧。排查时应重点查看最后一个属于项目源码的 `File "...", line N, in <func>` 帧，而不是只看异常消息本身。

`ZeroDivisionError` 表示整数或浮点数除以零；`TypeError` 表示操作或函数收到了类型不匹配的参数；`AttributeError` 表示访问了对象上不存在的属性；`KeyError` 表示字典中不存在指定键。

`try ... except` 语句用于捕获异常，`raise` 用于主动抛出异常并保留原始栈回溯。库代码应抛出具体异常类型并附带上下文信息，严禁使用裸 `except: pass` 静默吞掉错误。

在 `except` 块中重新抛出当前异常时，建议使用不带参数的 `raise` 以保留完整的调用栈；`raise ... from exc` 可以显式串联异常因果链，方便定位根因。

断言表达式 `assert condition, message` 在优化模式下会被移除，因此不应用于用户输入校验或必须始终执行的业务逻辑；测试中 `assert` 失败即产生 `AssertionError`。
