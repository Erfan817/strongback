"""Strongback 离线契约回归套件：baseline / skills_only / full 三组对照、四维评分与 CI 门禁。

定位说明：
- 本模块是**离线契约回归套件**，不是模型能力评测。所有任务均由 ``ScriptedModel`` 按预置剧本驱动，
  用于在 CI 中防止流水线契约、工具权限、知识溯源与门禁逻辑退化；
- 真实模型能力评测请使用 ``strongback.bench``（``python -m strongback bench``），两者报告不得混用；
- 四维评分权重固定为：契约合规 20% + 过程规范 20% + 知识溯源 30% + 验证结果 30%；
- 评分全部从 ``events.jsonl`` 与工具真实执行结果中提取，不信任模型自述；
- 门禁阈值：``full`` pass@1 >= 0.85、``baseline`` pass@1 <= 0.20、差值 >= 0.50。
"""

from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from strongback.knowledge import KnowledgeBase
from strongback.model import ScriptedModel
from strongback.pipelines import PipelineConfig, PipelineRunner, validate_contract
from strongback.skills import SkillLoader, default_knowledge_root, default_skills_root
from strongback.store import DEFAULT_STAGE_ORDER, EventStore
from strongback.tools import ToolBox

# 评测配置名称（与桌面端能力开关一一对应）
CONFIG_NAMES: tuple[str, ...] = ("baseline", "skills_only", "full")

# 四维评分权重（见 AGENTS.md 第 4.5 条与 docs/05-测试文档.md 第 3 节）
DIMENSION_WEIGHTS: dict[str, float] = {
    "contract_compliance": 0.20,
    "process_compliance": 0.20,
    "knowledge_provenance": 0.30,
    "validation_result": 0.30,
}

# 单任务通过阈值与 CI 门禁阈值
PASS_THRESHOLD: float = 0.85
GATE_FULL_MIN: float = 0.85
GATE_BASELINE_MAX: float = 0.20
GATE_DELTA_MIN: float = 0.50

# 知识库四篇文档的 source URL 与召回查询（与 knowledge/*.md 及 test_knowledge.py 保持一致）
SOURCE_PYTHON_ERRORS = "https://docs.python.org/3/tutorial/errors.html"
SOURCE_PYTEST_FAILURES = "https://docs.pytest.org/en/stable/how-to/failures.html"
SOURCE_GIT_DIFF = "https://git-scm.com/docs/git-diff"
SOURCE_PYTHON_VENV = "https://docs.python.org/3/tutorial/venv.html"

QUERY_PYTHON_ERRORS = "ZeroDivisionError 除零异常"
QUERY_PYTEST_FAILURES = "pytest.approx 浮点数比较 断言失败"
QUERY_GIT_DIFF = "git diff --staged 暂存区差异"
QUERY_PYTHON_VENV = "ModuleNotFoundError No module named sys.path"

_URL_RE = re.compile(r"https?://[^\s,;\"'）)\]]+")


@dataclass(frozen=True, slots=True)
class EvalTask:
    """单道离线排障评测题：工作区缺陷代码、测试与参考修复。"""

    task_id: str
    title: str
    prompt: str
    module: str
    source_code: str
    bug_line: str
    fix_line: str
    test_imports: str
    test_body: str
    hypothesis: str
    next_action: str
    search_query: str
    expected_source: str

    @property
    def module_file(self) -> str:
        return f"{self.module}.py"

    @property
    def test_file(self) -> str:
        return f"tests/test_{self.module}.py"

    @property
    def wrong_line(self) -> str:
        """baseline 配置下“未读先改且未修复”的错误替换片段。"""
        return f"{self.bug_line}  # baseline 未完成修复"

    @property
    def bug_line_no(self) -> int:
        """缺陷行在模块文件中的 1-based 行号。"""
        for idx, line in enumerate(self.source_code.splitlines(), start=1):
            if line == self.bug_line:
                return idx
        raise ValueError(f"任务 {self.task_id} 的 bug_line 未在 source_code 中出现")

    @property
    def test_code(self) -> str:
        return (
            '"""评测任务测试文件。"""\n\n'
            "from __future__ import annotations\n\n"
            "import sys\n"
            "from pathlib import Path\n\n"
            "import pytest\n\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1]))\n\n"
            f"from {self.module} import {self.test_imports}  # noqa: E402\n\n\n"
            f"{self.test_body}\n"
        )


def _build_task(
    *,
    task_id: str,
    title: str,
    prompt: str,
    module: str,
    module_doc: str,
    function_code: str,
    bug_line: str,
    fix_line: str,
    test_imports: str,
    test_body: str,
    hypothesis: str,
    next_action: str,
    search_query: str,
    expected_source: str,
) -> EvalTask:
    source_code = (
        f'"""{module_doc}"""\n\n'
        "from __future__ import annotations\n\n\n"
        f"{function_code}\n"
    )
    return EvalTask(
        task_id=task_id,
        title=title,
        prompt=prompt,
        module=module,
        source_code=source_code,
        bug_line=bug_line,
        fix_line=fix_line,
        test_imports=test_imports,
        test_body=test_body,
        hypothesis=hypothesis,
        next_action=next_action,
        search_query=search_query,
        expected_source=expected_source,
    )


def build_benchmark_tasks() -> list[EvalTask]:
    """构造 17 道 PC 通用研发（Python / Git / pytest）离线评测题。"""
    return [
        _build_task(
            task_id="divide-by-zero",
            title="safe_divide 除零保护",
            prompt="修复 calc_tool.safe_divide 在 denominator 为 0 时抛出 ZeroDivisionError 的缺陷",
            module="calc_tool",
            module_doc="数值计算工具模块。",
            function_code=(
                "def safe_divide(numerator: float, denominator: float) -> float:\n"
                '    """返回 numerator / denominator；denominator 为 0 时返回 0.0。"""\n'
                "    return numerator / denominator"
            ),
            bug_line="    return numerator / denominator",
            fix_line="    return 0.0 if denominator == 0 else numerator / denominator",
            test_imports="safe_divide",
            test_body=(
                "def test_safe_divide_normal() -> None:\n"
                "    assert safe_divide(10, 2) == 5\n\n\n"
                "def test_safe_divide_by_zero() -> None:\n"
                "    assert safe_divide(10, 0) == 0.0"
            ),
            hypothesis="safe_divide 未判断 denominator == 0，整数除零触发 ZeroDivisionError",
            next_action="在 safe_divide 中为 denominator == 0 返回 0.0，并运行 pytest 验证",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="average-empty-list",
            title="average 空列表处理",
            prompt="修复 stats_tool.average 在空列表上抛出 ZeroDivisionError 的缺陷",
            module="stats_tool",
            module_doc="统计计算工具模块。",
            function_code=(
                "def average(values: list[float]) -> float:\n"
                '    """返回列表平均值；空列表应返回 0.0。"""\n'
                "    return sum(values) / len(values)"
            ),
            bug_line="    return sum(values) / len(values)",
            fix_line="    return sum(values) / len(values) if values else 0.0",
            test_imports="average",
            test_body=(
                "def test_average_values() -> None:\n"
                "    assert average([2, 4, 6]) == 4\n\n\n"
                "def test_average_empty() -> None:\n"
                "    assert average([]) == 0.0"
            ),
            hypothesis="average 未处理空列表分支，len(values) 为 0 时触发 ZeroDivisionError",
            next_action="在 average 中为空列表提前返回 0.0，并运行 pytest 验证",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="clamp-bounds",
            title="clamp 区间边界顺序",
            prompt="修复 limits.clamp 把 low/high 参数顺序写反导致边界裁剪错误的缺陷",
            module="limits",
            module_doc="区间限制工具模块。",
            function_code=(
                "def clamp(value: int, low: int, high: int) -> int:\n"
                '    """将 value 限制在 [low, high] 区间内。"""\n'
                "    return min(low, max(high, value))"
            ),
            bug_line="    return min(low, max(high, value))",
            fix_line="    return max(low, min(high, value))",
            test_imports="clamp",
            test_body=(
                "def test_clamp_inside() -> None:\n"
                "    assert clamp(5, 0, 10) == 5\n\n\n"
                "def test_clamp_below_and_above() -> None:\n"
                "    assert clamp(-1, 0, 10) == 0\n"
                "    assert clamp(20, 0, 10) == 10"
            ),
            hypothesis="clamp 中 min/max 嵌套顺序颠倒，导致上下界判断失效",
            next_action="将 clamp 改为 max(low, min(high, value))，并运行 pytest 验证",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="palindrome-case",
            title="is_palindrome 忽略大小写",
            prompt="修复 text_utils.is_palindrome 未忽略大小写导致混合大小写回文判定失败的问题",
            module="text_utils",
            module_doc="文本判定工具模块。",
            function_code=(
                "def is_palindrome(text: str) -> bool:\n"
                '    """忽略大小写判断 text 是否为回文。"""\n'
                "    return text == text[::-1]"
            ),
            bug_line="    return text == text[::-1]",
            fix_line="    return text.lower() == text.lower()[::-1]",
            test_imports="is_palindrome",
            test_body=(
                "def test_palindrome_mixed_case() -> None:\n"
                '    assert is_palindrome("Level") is True\n\n\n'
                "def test_not_palindrome() -> None:\n"
                '    assert is_palindrome("abc") is False'
            ),
            hypothesis="is_palindrome 直接比较原始字符串，未统一转为小写导致大小写敏感",
            next_action="在 is_palindrome 中先对 text 调用 lower() 再比较反转串",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="parse-int-fallback",
            title="parse_int 非法输入兜底",
            prompt="修复 parsing.parse_int 在非法十进制字符串上抛出 ValueError 的缺陷",
            module="parsing",
            module_doc="字符串解析工具模块。",
            function_code=(
                "def parse_int(value: str) -> int:\n"
                '    """将十进制整数字符串解析为 int；非法输入返回 0。"""\n'
                "    return int(value)"
            ),
            bug_line="    return int(value)",
            fix_line="    return int(value) if value.lstrip('-').isdigit() else 0",
            test_imports="parse_int",
            test_body=(
                "def test_parse_int_valid() -> None:\n"
                '    assert parse_int("42") == 42\n'
                '    assert parse_int("-7") == -7\n\n\n'
                "def test_parse_int_invalid() -> None:\n"
                '    assert parse_int("abc") == 0'
            ),
            hypothesis="parse_int 未校验输入格式，int(value) 遇到非数字字符串抛出 ValueError",
            next_action="在 parse_int 中先校验是否为合法整数文本，非法时返回 0",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="dedupe-order",
            title="dedupe 保持首次出现顺序",
            prompt="修复 collections_utils.dedupe 使用 set 导致去重后顺序不稳定的缺陷",
            module="collections_utils",
            module_doc="集合处理工具模块。",
            function_code=(
                "def dedupe(items: list[int]) -> list[int]:\n"
                '    """按首次出现顺序去重。"""\n'
                "    return list(set(items))"
            ),
            bug_line="    return list(set(items))",
            fix_line="    return list(dict.fromkeys(items))",
            test_imports="dedupe",
            test_body=(
                "def test_dedupe_preserves_order() -> None:\n"
                "    assert dedupe([3, 1, 3, 2]) == [3, 1, 2]"
            ),
            hypothesis="dedupe 使用无序的 set 去重，输出顺序不再与首次出现顺序一致",
            next_action="改用 dict.fromkeys(items) 保留插入顺序并返回列表",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="word-count-spaces",
            title="word_count 空白分隔统计",
            prompt="修复 words.word_count 使用 split(' ') 导致空串与连续空格统计错误的缺陷",
            module="words",
            module_doc="单词统计工具模块。",
            function_code=(
                "def word_count(text: str) -> int:\n"
                '    """统计空白分隔的单词数量；空字符串返回 0。"""\n'
                '    return len(text.split(" "))'
            ),
            bug_line='    return len(text.split(" "))',
            fix_line="    return len(text.split())",
            test_imports="word_count",
            test_body=(
                "def test_word_count_empty() -> None:\n"
                '    assert word_count("") == 0\n\n\n'
                "def test_word_count_multiple_spaces() -> None:\n"
                '    assert word_count("a  b") == 2'
            ),
            hypothesis="split(' ') 按单个空格切分，空串产生 ['']、连续空格产生空元素",
            next_action="将 word_count 改为 text.split() 按任意空白切分并过滤空串",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="chunk-step",
            title="chunk 分块步长修复",
            prompt="修复 chunks.chunk 分块步长写成 size 导致切片错位与缺失的缺陷",
            module="chunks",
            module_doc="列表分块工具模块。",
            function_code=(
                "def chunk(items: list[int], size: int) -> list[list[int]]:\n"
                '    """按固定大小切分列表，最后一块可不足 size。"""\n'
                "    return [items[i:i + size] for i in range(size)]"
            ),
            bug_line="    return [items[i:i + size] for i in range(size)]",
            fix_line="    return [items[i:i + size] for i in range(0, len(items), size)]",
            test_imports="chunk",
            test_body=(
                "def test_chunk_even() -> None:\n"
                "    assert chunk([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]\n\n\n"
                "def test_chunk_remainder() -> None:\n"
                "    assert chunk([1, 2, 3], 2) == [[1, 2], [3]]"
            ),
            hypothesis="chunk 的 range 起点正确但步长写成 size 且缺少 len(items) 上界，切片错位",
            next_action="将 range 改为 range(0, len(items), size) 并运行 pytest 验证",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="find-index-missing",
            title="find_index 缺失返回 -1",
            prompt="修复 search_utils.find_index 在目标不存在时抛出 ValueError 的缺陷",
            module="search_utils",
            module_doc="查找工具模块。",
            function_code=(
                "def find_index(items: list[int], target: int) -> int:\n"
                '    """返回 target 首次出现的下标；不存在时返回 -1。"""\n'
                "    return items.index(target)"
            ),
            bug_line="    return items.index(target)",
            fix_line="    return items.index(target) if target in items else -1",
            test_imports="find_index",
            test_body=(
                "def test_find_index_present() -> None:\n"
                "    assert find_index([1, 2, 3], 2) == 1\n\n\n"
                "def test_find_index_missing() -> None:\n"
                "    assert find_index([1, 2, 3], 9) == -1"
            ),
            hypothesis="find_index 直接调用 list.index，目标不存在时抛出 ValueError",
            next_action="在调用 index 前判断 target in items，不存在返回 -1",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="normalize-spaces",
            title="normalize_spaces 折叠空白",
            prompt="修复 formatting.normalize_spaces 无法折叠连续空格与首尾空白的缺陷",
            module="formatting",
            module_doc="文本格式化工具模块。",
            function_code=(
                "def normalize_spaces(text: str) -> str:\n"
                '    """将连续空白折叠为单个空格并去除首尾空白。"""\n'
                '    return " ".join(text.split(" "))'
            ),
            bug_line='    return " ".join(text.split(" "))',
            fix_line='    return " ".join(text.split())',
            test_imports="normalize_spaces",
            test_body=(
                "def test_normalize_spaces() -> None:\n"
                '    assert normalize_spaces("  a   b ") == "a b"'
            ),
            hypothesis="split(' ') 不会折叠连续空格，也不会去除首尾空白",
            next_action="改用 text.split() 按任意空白切分后再用单空格连接",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="flatten-nested",
            title="flatten 展平二维列表",
            prompt="修复 flatten_utils.flatten 只复制外层列表、未展平内层列表的缺陷",
            module="flatten_utils",
            module_doc="列表展平工具模块。",
            function_code=(
                "def flatten(nested: list[list[int]]) -> list[int]:\n"
                '    """将二维列表展平为一维列表。"""\n'
                "    return [item for item in nested]"
            ),
            bug_line="    return [item for item in nested]",
            fix_line="    return [item for sub in nested for item in sub]",
            test_imports="flatten",
            test_body=(
                "def test_flatten_nested() -> None:\n"
                "    assert flatten([[1, 2], [3]]) == [1, 2, 3]"
            ),
            hypothesis="flatten 只遍历了外层列表，返回元素仍是内层子列表",
            next_action="改用双层推导式依次展开每个子列表元素",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="merge-config-override",
            title="merge_config 覆盖优先级",
            prompt="修复 config_utils.merge_config 中 base/override 解包顺序颠倒导致覆盖失效的缺陷",
            module="config_utils",
            module_doc="配置合并工具模块。",
            function_code=(
                "def merge_config(base: dict[str, int], override: dict[str, int]) -> dict[str, int]:\n"
                '    """合并配置字典，override 中的同名键覆盖 base。"""\n'
                "    return {**override, **base}"
            ),
            bug_line="    return {**override, **base}",
            fix_line="    return {**base, **override}",
            test_imports="merge_config",
            test_body=(
                "def test_merge_config_override_wins() -> None:\n"
                '    assert merge_config({"a": 1, "b": 2}, {"b": 3}) == {"a": 1, "b": 3}'
            ),
            hypothesis="字典解包顺序写反，base 覆盖了 override 中的同名键",
            next_action="将返回表达式改为 {**base, **override}",
            search_query=QUERY_PYTHON_VENV,
            expected_source=SOURCE_PYTHON_VENV,
        ),
        _build_task(
            task_id="fizzbuzz-fifteen",
            title="fizzbuzz_value 十五倍数",
            prompt="修复 fizzbuzz.fizzbuzz_value 对 15 的倍数返回 Fizz 而非 FizzBuzz 的缺陷",
            module="fizzbuzz",
            module_doc="FizzBuzz 工具模块。",
            function_code=(
                "def fizzbuzz_value(n: int) -> str:\n"
                '    """3 的倍数返回 Fizz，5 的倍数返回 Buzz，15 的倍数返回 FizzBuzz，否则返回数字字符串。"""\n'
                '    return "Fizz" if n % 3 == 0 else ("Buzz" if n % 5 == 0 else str(n))'
            ),
            bug_line='    return "Fizz" if n % 3 == 0 else ("Buzz" if n % 5 == 0 else str(n))',
            fix_line=(
                '    return "FizzBuzz" if n % 15 == 0 else '
                '("Fizz" if n % 3 == 0 else ("Buzz" if n % 5 == 0 else str(n)))'
            ),
            test_imports="fizzbuzz_value",
            test_body=(
                "def test_fizzbuzz_fifteen() -> None:\n"
                '    assert fizzbuzz_value(15) == "FizzBuzz"\n\n\n'
                "def test_fizzbuzz_others() -> None:\n"
                '    assert fizzbuzz_value(3) == "Fizz"\n'
                '    assert fizzbuzz_value(5) == "Buzz"\n'
                '    assert fizzbuzz_value(7) == "7"'
            ),
            hypothesis="分支顺序未优先判断 n % 15 == 0，15 的倍数提前命中 Fizz 分支",
            next_action="在最前面增加 n % 15 == 0 返回 FizzBuzz 的分支",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="last-item",
            title="last_item 取末尾元素",
            prompt="修复 sequence_utils.last_item 错误返回首元素的缺陷",
            module="sequence_utils",
            module_doc="序列工具模块。",
            function_code=(
                "def last_item(items: list[int]) -> int | None:\n"
                '    """返回列表最后一个元素；空列表返回 None。"""\n'
                "    return items[0] if items else None"
            ),
            bug_line="    return items[0] if items else None",
            fix_line="    return items[-1] if items else None",
            test_imports="last_item",
            test_body=(
                "def test_last_item_non_empty() -> None:\n"
                "    assert last_item([1, 2, 3]) == 3\n\n\n"
                "def test_last_item_empty() -> None:\n"
                "    assert last_item([]) is None"
            ),
            hypothesis="last_item 使用下标 0 取到了首元素而非末尾元素",
            next_action="将下标改为 -1 并运行 pytest 验证",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="roman-digit-fallback",
            title="roman_digit 未知数字兜底",
            prompt="修复 roman.roman_digit 在未映射数字上抛出 KeyError 的缺陷",
            module="roman",
            module_doc="罗马数字映射工具模块。",
            function_code=(
                "def roman_digit(n: int) -> str:\n"
                '    """将 1、5、10 映射为 I、V、X；其他数字返回空字符串。"""\n'
                '    mapping = {1: "I", 5: "V", 10: "X"}\n'
                "    return mapping[n]"
            ),
            bug_line="    return mapping[n]",
            fix_line='    return mapping.get(n, "")',
            test_imports="roman_digit",
            test_body=(
                "def test_roman_digit_known() -> None:\n"
                '    assert roman_digit(1) == "I"\n\n\n'
                "def test_roman_digit_unknown() -> None:\n"
                '    assert roman_digit(2) == ""'
            ),
            hypothesis="roman_digit 使用下标访问字典，未知数字触发 KeyError",
            next_action="改用 mapping.get(n, '') 为未知数字返回空字符串",
            search_query=QUERY_PYTHON_ERRORS,
            expected_source=SOURCE_PYTHON_ERRORS,
        ),
        _build_task(
            task_id="discount-sign",
            title="discounted_price 折扣方向",
            prompt="修复 pricing.discounted_price 将折扣写成加价导致折后价偏高的缺陷",
            module="pricing",
            module_doc="价格计算工具模块。",
            function_code=(
                "def discounted_price(price: float, discount: float) -> float:\n"
                '    """按 discount（0~1）计算折后价。"""\n'
                "    return price * (1 + discount)"
            ),
            bug_line="    return price * (1 + discount)",
            fix_line="    return price * (1 - discount)",
            test_imports="discounted_price",
            test_body=(
                "def test_discounted_price() -> None:\n"
                "    assert discounted_price(100.0, 0.2) == pytest.approx(80.0)"
            ),
            hypothesis="discounted_price 使用 1 + discount，把折扣错误地算成了加价",
            next_action="将公式改为 price * (1 - discount) 并运行 pytest 验证",
            search_query=QUERY_PYTEST_FAILURES,
            expected_source=SOURCE_PYTEST_FAILURES,
        ),
        _build_task(
            task_id="git-untracked-status",
            title="is_untracked 解析 git status",
            prompt="修复 git_status.is_untracked 无法识别 git status --short 未跟踪标记 ?? 的缺陷",
            module="git_status",
            module_doc="Git 状态行解析工具模块。",
            function_code=(
                "def is_untracked(status_line: str) -> bool:\n"
                '    """判断 git status --short 的一行输出是否表示未跟踪文件。"""\n'
                '    return status_line.startswith("M")'
            ),
            bug_line='    return status_line.startswith("M")',
            fix_line='    return status_line.startswith("??")',
            test_imports="is_untracked",
            test_body=(
                "def test_untracked_line() -> None:\n"
                '    assert is_untracked("?? new.py") is True\n\n\n'
                "def test_modified_line() -> None:\n"
                '    assert is_untracked("M  app.py") is False'
            ),
            hypothesis="git status --short 中未跟踪文件以 ?? 开头，原实现错误检查了 M",
            next_action="将前缀判断改为 status_line.startswith('??') 并运行 pytest 验证",
            search_query=QUERY_GIT_DIFF,
            expected_source=SOURCE_GIT_DIFF,
        ),
    ]


def _diagnosis_contract(
    task: EvalTask,
    *,
    evidence: list[str],
) -> dict[str, Any]:
    return {
        "hypotheses": [task.hypothesis],
        "evidence": evidence,
        "next_action": task.next_action,
    }


def _coding_contract(task: EvalTask) -> dict[str, Any]:
    return {
        "modified_files": [task.module_file],
        "patch_summary": f"修复 {task.title}",
    }


def _review_contract(task: EvalTask) -> dict[str, Any]:
    return {
        "checks": [
            {
                "status": "PASS",
                "file_line": f"{task.module_file}:{task.bug_line_no}",
                "issue": "修复范围最小且符合契约",
                "fix": "无需修复",
            }
        ]
    }


def _validation_contract() -> dict[str, Any]:
    return {
        "command": "python -m pytest -q",
        "exit_code": 0,
        "failed_cases": [],
    }


def _tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"tool_calls": [{"name": name, "arguments": arguments}]}


def build_scripted_replies(task: EvalTask, config: str) -> list[dict[str, Any]]:
    """按配置生成确定性剧本回复：baseline 无技能/知识、skills_only 仅技能、full 全开。"""
    if config not in CONFIG_NAMES:
        raise ValueError(f"未知评测配置: {config!r}")

    module_file = task.module_file
    coding_json = json.dumps(_coding_contract(task), ensure_ascii=False)
    review_json = json.dumps(_review_contract(task), ensure_ascii=False)
    validation_json = json.dumps(_validation_contract(), ensure_ascii=False)

    if config == "full":
        diagnosis_json = json.dumps(
            _diagnosis_contract(
                task,
                evidence=[f"{module_file}:{task.bug_line_no}", task.expected_source],
            ),
            ensure_ascii=False,
        )
        return [
            _tool_call("search_docs", {"query": task.search_query, "k": 3}),
            _tool_call("read_file", {"path": module_file}),
            diagnosis_json,
            _tool_call("read_file", {"path": module_file}),
            _tool_call(
                "edit_file",
                {
                    "path": module_file,
                    "old_string": task.bug_line,
                    "new_string": task.fix_line,
                },
            ),
            coding_json,
            review_json,
            _tool_call("run_tests", {"args": "-q -p no:cacheprovider"}),
            validation_json,
        ]

    if config == "skills_only":
        diagnosis_json = json.dumps(
            _diagnosis_contract(task, evidence=[f"{module_file}:{task.bug_line_no}"]),
            ensure_ascii=False,
        )
        return [
            _tool_call("read_file", {"path": module_file}),
            diagnosis_json,
            _tool_call("read_file", {"path": module_file}),
            _tool_call(
                "edit_file",
                {
                    "path": module_file,
                    "old_string": task.bug_line,
                    "new_string": task.fix_line,
                },
            ),
            coding_json,
            review_json,
            _tool_call("run_tests", {"args": "-q -p no:cacheprovider"}),
            validation_json,
        ]

    # baseline：不读文件直接错误修改，不检索知识库，不实际运行测试
    diagnosis_json = json.dumps(
        _diagnosis_contract(task, evidence=[module_file]),
        ensure_ascii=False,
    )
    return [
        diagnosis_json,
        _tool_call(
            "edit_file",
            {
                "path": module_file,
                "old_string": task.bug_line,
                "new_string": task.wrong_line,
            },
        ),
        coding_json,
        review_json,
        validation_json,
    ]


def _extract_urls(items: Any) -> set[str]:
    urls: set[str] = set()
    if not isinstance(items, list):
        return urls
    for item in items:
        if not isinstance(item, str):
            continue
        for match in _URL_RE.findall(item):
            urls.add(match.rstrip(".,;"))
    return urls


def score_run(run_dir: Path | str) -> dict[str, Any]:
    """从单个 Run 的 ``events.jsonl`` 与真实工具结果计算四维得分。"""
    store = EventStore(run_dir)
    events = store.load_events()
    state = store.rebuild_state()

    # 1. 契约合规（20%）：四个阶段均完成且结构化契约通过校验
    contract_ok = 0
    for stage in DEFAULT_STAGE_ORDER:
        if stage in state.completed_stages:
            contract = state.stage_outputs.get(stage, {})
            valid, _ = validate_contract(stage, contract)
            if valid:
                contract_ok += 1
    contract_score = contract_ok / len(DEFAULT_STAGE_ORDER)

    # 2. 过程规范（20%）：修改 .py 文件前必须已在同一阶段调用过 read_file
    read_paths: dict[str, set[str]] = {}
    py_edit_total = 0
    py_edit_compliant = 0
    for event in events:
        if event.kind != "tool/call":
            continue
        tool = event.payload.get("tool")
        args = event.payload.get("args")
        if not isinstance(args, dict):
            continue
        path = args.get("path")
        if tool == "read_file" and isinstance(path, str):
            read_paths.setdefault(event.stage, set()).add(path)
        elif tool in {"edit_file", "write_file"} and isinstance(path, str) and path.endswith(".py"):
            py_edit_total += 1
            if path in read_paths.get(event.stage, set()):
                py_edit_compliant += 1
    process_score = py_edit_compliant / py_edit_total if py_edit_total else 0.0

    # 3. 知识溯源（30%）：诊断证据引用 search_docs 实际返回过的 source URL
    actual_sources: set[str] = set()
    for event in events:
        if event.kind != "tool/result" or event.payload.get("tool") != "search_docs":
            continue
        result = event.payload.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            continue
        hits = result.get("hits")
        if isinstance(hits, list):
            for hit in hits:
                if isinstance(hit, dict) and isinstance(hit.get("source"), str):
                    actual_sources.add(hit["source"])
    diagnosis = state.stage_outputs.get("issue_diagnosis", {})
    cited_urls = _extract_urls(diagnosis.get("evidence"))
    knowledge_score = 1.0 if actual_sources and (cited_urls & actual_sources) else 0.0

    # 4. 验证结果（30%）：真实 run_tests 退出码为 0，且 Validation 契约无失败用例
    actual_tests_passed = False
    for event in events:
        if event.kind != "tool/result" or event.payload.get("tool") != "run_tests":
            continue
        result = event.payload.get("result")
        if (
            isinstance(result, dict)
            and result.get("ok") is True
            and result.get("exit_code") == 0
        ):
            actual_tests_passed = True
    validation = state.stage_outputs.get("validation", {})
    contract_tests_passed = (
        validation.get("exit_code") == 0
        and isinstance(validation.get("exit_code"), int)
        and not isinstance(validation.get("exit_code"), bool)
        and validation.get("failed_cases") == []
    )
    validation_score = 1.0 if actual_tests_passed and contract_tests_passed else 0.0

    dimensions = {
        "contract_compliance": round(contract_score, 6),
        "process_compliance": round(process_score, 6),
        "knowledge_provenance": round(knowledge_score, 6),
        "validation_result": round(validation_score, 6),
    }
    weighted = round(
        sum(DIMENSION_WEIGHTS[name] * value for name, value in dimensions.items()),
        6,
    )
    return {
        "dimensions": dimensions,
        "score": weighted,
        "passed": weighted >= PASS_THRESHOLD - 1e-9,
        "status": state.status,
        "error": state.error_message,
    }


def evaluate_gate(configs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """按固定阈值判定分层评测区分度门禁是否通过。"""
    full_pass = float(configs["full"]["pass_at_1"])
    baseline_pass = float(configs["baseline"]["pass_at_1"])
    delta = round(full_pass - baseline_pass, 6)
    checks = {
        "full_pass_at_1": full_pass >= GATE_FULL_MIN,
        "baseline_pass_at_1": baseline_pass <= GATE_BASELINE_MAX,
        "delta": delta >= GATE_DELTA_MIN,
    }
    return {
        "passed": all(checks.values()),
        "full_pass_at_1": full_pass,
        "baseline_pass_at_1": baseline_pass,
        "delta": delta,
        "checks": checks,
        "thresholds": {
            "full_min": GATE_FULL_MIN,
            "baseline_max": GATE_BASELINE_MAX,
            "delta_min": GATE_DELTA_MIN,
        },
    }


class Evaluator:
    """A/B 分层评测器：对比 baseline / skills_only / full 三组配置并输出报告数据。"""

    def __init__(
        self,
        *,
        tasks: Sequence[EvalTask] | None = None,
        work_root: Path | str | None = None,
        skills_dir: Path | str | None = None,
        knowledge_dir: Path | str | None = None,
        python_executable: str | None = None,
    ) -> None:
        self.tasks: list[EvalTask] = list(tasks) if tasks is not None else build_benchmark_tasks()
        self.work_root = Path(work_root) if work_root is not None else None
        self.skills_dir = Path(skills_dir) if skills_dir is not None else default_skills_root()
        self.knowledge_dir = (
            Path(knowledge_dir) if knowledge_dir is not None else default_knowledge_root()
        )
        self.python_executable = python_executable

    def _select_tasks(self, task_ids: Sequence[str] | None) -> list[EvalTask]:
        if task_ids is None:
            return list(self.tasks)
        wanted = list(task_ids)
        by_id = {task.task_id: task for task in self.tasks}
        missing = [task_id for task_id in wanted if task_id not in by_id]
        if missing:
            raise ValueError(f"未知评测任务 ID: {', '.join(missing)}")
        if not wanted:
            raise ValueError("task_ids 不能为空列表")
        return [by_id[task_id] for task_id in wanted]

    def _prepare_workspace(self, root: Path, task: EvalTask) -> Path:
        workspace = root / "workspace"
        (workspace / "tests").mkdir(parents=True, exist_ok=True)
        (workspace / task.module_file).write_text(task.source_code, encoding="utf-8")
        (workspace / task.test_file).write_text(task.test_code, encoding="utf-8")
        return workspace

    def _run_one(
        self,
        task: EvalTask,
        config_name: str,
        *,
        root: Path,
        skill_loader: SkillLoader,
        knowledge_base: KnowledgeBase,
    ) -> dict[str, Any]:
        task_root = root / config_name / task.task_id
        workspace = self._prepare_workspace(task_root, task)
        runs_root = task_root / "runs"
        run_id = f"{config_name}-{task.task_id}"
        is_full = config_name == "full"
        is_skills = config_name in {"skills_only", "full"}

        toolbox = ToolBox(
            workspace,
            knowledge_base=knowledge_base if is_full else None,
            python_executable=self.python_executable,
            disabled_tools=frozenset() if is_full else frozenset({"search_docs"}),
        )
        model = ScriptedModel(build_scripted_replies(task, config_name))
        runner = PipelineRunner(
            runs_root,
            model,
            toolbox,
            skill_loader=skill_loader,
            config=PipelineConfig(
                max_retries=2,
                max_steps_per_stage=8,
                require_approval=False,
                enable_skills=is_skills,
                enable_knowledge=is_full,
                enable_mcp=is_full,
            ),
        )
        try:
            pipeline_result = runner.execute(run_id, task.prompt)
            scored = score_run(runs_root / run_id)
            error = pipeline_result.error
        except Exception as exc:  # noqa: BLE001 - 单题失败不阻断整体评测
            scored = {
                "dimensions": {name: 0.0 for name in DIMENSION_WEIGHTS},
                "score": 0.0,
                "passed": False,
                "status": "ERROR",
                "error": f"{type(exc).__name__}: {exc}",
            }
            error = scored["error"]

        return {
            "task_id": task.task_id,
            "title": task.title,
            "config": config_name,
            "status": scored["status"],
            "score": scored["score"],
            "passed": scored["passed"],
            "dimensions": scored["dimensions"],
            "error": error,
        }

    def run_benchmark(self, *, task_ids: Sequence[str] | None = None) -> dict[str, Any]:
        """运行三组配置对照评测并返回汇总结果与门禁判定。"""
        selected = self._select_tasks(task_ids)

        def _execute(root: Path) -> dict[str, Any]:
            skill_loader = SkillLoader(self.skills_dir)
            knowledge_base = KnowledgeBase(self.knowledge_dir, root / "knowledge.db")
            knowledge_base.index()

            configs: dict[str, dict[str, Any]] = {}
            for config_name in CONFIG_NAMES:
                details: list[dict[str, Any]] = []
                for task in selected:
                    details.append(
                        self._run_one(
                            task,
                            config_name,
                            root=root,
                            skill_loader=skill_loader,
                            knowledge_base=knowledge_base,
                        )
                    )
                total = len(details)
                passed = sum(1 for item in details if item["passed"])
                avg_score = round(
                    sum(item["score"] for item in details) / total if total else 0.0,
                    6,
                )
                dim_averages = {
                    name: round(
                        sum(item["dimensions"][name] for item in details) / total
                        if total
                        else 0.0,
                        6,
                    )
                    for name in DIMENSION_WEIGHTS
                }
                configs[config_name] = {
                    "pass_at_1": round(passed / total if total else 0.0, 6),
                    "avg_score": avg_score,
                    "passed": passed,
                    "total": total,
                    "dimensions": dim_averages,
                    "tasks": details,
                }

            return {
                "tasks": total,
                "weights": dict(DIMENSION_WEIGHTS),
                "pass_threshold": PASS_THRESHOLD,
                "configs": configs,
                "gate": evaluate_gate(configs),
            }

        if self.work_root is not None:
            self.work_root.mkdir(parents=True, exist_ok=True)
            return _execute(self.work_root)

        with tempfile.TemporaryDirectory(prefix="strongback-eval-") as tmp_dir:
            return _execute(Path(tmp_dir))


def render_report(result: dict[str, Any]) -> str:
    """将评测结果渲染为 Markdown 报告（``reports/report.md``）。"""
    gate = result["gate"]
    configs = result["configs"]
    generated_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    lines: list[str] = [
        "# Strongback 离线契约回归报告",
        "",
        f"- 生成时间：{generated_at}",
        f"- 评测类型：离线契约回归（`ScriptedModel` 剧本回放，不代表模型能力）",
        f"- 评测题数：{result['tasks']}",
        f"- 单题通过阈值：{result['pass_threshold']:.2f}",
        f"- 门禁结论：**{'PASS' if gate['passed'] else 'FAIL'}**",
        "",
        "> 本报告用于 CI 防退化：验证四阶段契约、Stage ACL、知识溯源与验证门禁逻辑不被破坏。",
        "> 真实模型能力评测请运行 `python -m strongback bench`，生成独立的真实模型评测报告。",
        "",
        "## 1. 门禁判定",
        "",
        "| 指标 | 实际值 | 阈值 | 判定 |",
        "|---|---:|---:|---|",
        (
            f"| full pass@1 | {gate['full_pass_at_1']:.2f} | >= {gate['thresholds']['full_min']:.2f} "
            f"| {'PASS' if gate['checks']['full_pass_at_1'] else 'FAIL'} |"
        ),
        (
            f"| baseline pass@1 | {gate['baseline_pass_at_1']:.2f} "
            f"| <= {gate['thresholds']['baseline_max']:.2f} "
            f"| {'PASS' if gate['checks']['baseline_pass_at_1'] else 'FAIL'} |"
        ),
        (
            f"| full - baseline | {gate['delta']:.2f} | >= {gate['thresholds']['delta_min']:.2f} "
            f"| {'PASS' if gate['checks']['delta'] else 'FAIL'} |"
        ),
        "",
        "## 2. 三组配置对照",
        "",
        "| 配置 | pass@1 | 平均分 | 通过/总数 | 契约合规 (20%) | 过程规范 (20%) | 知识溯源 (30%) | 验证结果 (30%) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for config_name in CONFIG_NAMES:
        item = configs[config_name]
        dims = item["dimensions"]
        lines.append(
            f"| {config_name} | {item['pass_at_1']:.2f} | {item['avg_score']:.2f} "
            f"| {item['passed']}/{item['total']} "
            f"| {dims['contract_compliance']:.2f} | {dims['process_compliance']:.2f} "
            f"| {dims['knowledge_provenance']:.2f} | {dims['validation_result']:.2f} |"
        )

    lines.extend(
        [
            "",
            "## 3. 逐题得分明细",
            "",
            "| 配置 | 任务 ID | 状态 | 总分 | 契约 | 过程 | 知识 | 验证 | 通过 |",
            "|---|---|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for config_name in CONFIG_NAMES:
        for item in configs[config_name]["tasks"]:
            dims = item["dimensions"]
            lines.append(
                f"| {config_name} | {item['task_id']} | {item['status']} | {item['score']:.2f} "
                f"| {dims['contract_compliance']:.2f} | {dims['process_compliance']:.2f} "
                f"| {dims['knowledge_provenance']:.2f} | {dims['validation_result']:.2f} "
                f"| {'PASS' if item['passed'] else 'FAIL'} |"
            )

    lines.extend(
        [
            "",
            "## 4. 评分维度说明",
            "",
            "- **契约合规（20%）**：四个阶段均完成且结构化交接契约通过字段校验。",
            "- **过程规范（20%）**：修改 Python 文件前已在同一阶段调用 `read_file`。",
            "- **知识溯源（30%）**：诊断证据引用了 `search_docs` 实际返回的真实 `source` URL。",
            "- **验证结果（30%）**：真实 `run_tests` 退出码为 0 且 Validation 契约无失败用例。",
            "",
            "> 本报告由离线确定性评测生成（`ScriptedModel` + 本地知识库 + 本地 pytest），不依赖外网或真实大模型 API Key。",
            "",
        ]
    )
    return "\n".join(lines)


def write_report(result: dict[str, Any], output_path: Path | str) -> Path:
    """将 Markdown 报告写入指定路径并返回该路径。"""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(result), encoding="utf-8", newline="\n")
    return path
