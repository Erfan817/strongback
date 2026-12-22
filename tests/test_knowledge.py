"""SQLite FTS5 知识库单元测试：Frontmatter 校验、建库、BM25 召回与 CLI 子命令。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from strongback.cli import main as cli_main
from strongback.knowledge import (
    KnowledgeBase,
    KnowledgeError,
    parse_markdown_document,
    tokenize_for_fts,
)

REPO_KNOWLEDGE_ROOT = Path(__file__).resolve().parents[1] / "knowledge"

# (查询, 期望命中的文档 doc_id)，对应 docs/05-测试文档.md 的 10 条召回用例
RECALL_QUERIES: list[tuple[str, str]] = [
    ("ZeroDivisionError 除零异常", "python-exceptions-and-tracebacks"),
    ("Traceback 栈回溯 最后一帧", "python-exceptions-and-tracebacks"),
    ("裸 except 静默吞异常 raise from", "python-exceptions-and-tracebacks"),
    ("pytest --collect-only 收集错误 conftest.py", "pytest-failures-and-collection"),
    ("pytest.raises match 断言抛出异常", "pytest-failures-and-collection"),
    ("pytest.approx 浮点数比较 断言失败", "pytest-failures-and-collection"),
    ("git diff --staged 暂存区差异", "git-diff-and-safe-directory"),
    ("dubious ownership safe.directory", "git-diff-and-safe-directory"),
    ("ModuleNotFoundError No module named sys.path", "python-module-imports-and-venv"),
    ("PYTHONPATH src 布局 venv 虚拟环境", "python-module-imports-and-venv"),
]


@pytest.fixture()
def indexed_kb(tmp_path: Path) -> KnowledgeBase:
    kb = KnowledgeBase(REPO_KNOWLEDGE_ROOT, tmp_path / "knowledge.db")
    stats = kb.index()
    assert stats["documents"] == 4
    assert stats["chunks"] >= 8
    return kb


def test_repo_knowledge_docs_each_have_title_source_and_chunks() -> None:
    kb = KnowledgeBase(REPO_KNOWLEDGE_ROOT)
    docs = kb.discover_documents()
    assert len(docs) == 4
    for path in docs:
        title, source, paragraphs = parse_markdown_document(path)
        assert title
        assert source.startswith(("http://", "https://"))
        assert len(paragraphs) >= 2


def test_parse_document_rejects_missing_or_invalid_source(tmp_path: Path) -> None:
    no_source = tmp_path / "no_source.md"
    no_source.write_text("---\ntitle: t\n---\n\n正文\n", encoding="utf-8")
    with pytest.raises(KnowledgeError, match="source"):
        parse_markdown_document(no_source)

    bad_source = tmp_path / "bad_source.md"
    bad_source.write_text("---\ntitle: t\nsource: not-a-url\n---\n\n正文\n", encoding="utf-8")
    with pytest.raises(KnowledgeError, match="source"):
        parse_markdown_document(bad_source)

    no_frontmatter = tmp_path / "plain.md"
    no_frontmatter.write_text("# 只有标题\n\n正文\n", encoding="utf-8")
    with pytest.raises(KnowledgeError):
        parse_markdown_document(no_frontmatter)

    empty_body = tmp_path / "empty.md"
    empty_body.write_text("---\ntitle: t\nsource: https://example.com\n---\n\n", encoding="utf-8")
    with pytest.raises(KnowledgeError, match="正文为空"):
        parse_markdown_document(empty_body)


def test_index_stats_and_rebuild_are_idempotent(indexed_kb: KnowledgeBase) -> None:
    first = indexed_kb.index()
    second = indexed_kb.index()
    assert first["documents"] == second["documents"] == 4
    assert first["chunks"] == second["chunks"]
    assert Path(first["db_path"]).is_file()


def test_bm25_recall_top3_at_least_8_of_10_with_source(indexed_kb: KnowledgeBase) -> None:
    matched = 0
    for query, expected_doc in RECALL_QUERIES:
        hits = indexed_kb.search(query, k=3)
        assert hits, f"查询应至少命中一条: {query}"
        assert len(hits) <= 3
        for hit in hits:
            assert hit.source.startswith("http")
            assert hit.snippet
            assert hit.title
        # BM25 分数越小越相关
        scores = [hit.score for hit in hits]
        assert scores == sorted(scores)
        if any(hit.doc_id == expected_doc for hit in hits):
            matched += 1
    assert matched >= 8, f"Top-3 召回率不足: {matched}/{len(RECALL_QUERIES)}"


def test_no_hit_and_edge_queries_return_empty(indexed_kb: KnowledgeBase) -> None:
    assert indexed_kb.search("zzzzqqqxyz", k=3) == []
    assert indexed_kb.search("", k=3) == []
    assert indexed_kb.search("   ", k=3) == []
    assert indexed_kb.search("git diff", k=0) == []
    assert indexed_kb.search("git diff", k=-2) == []
    assert "未检索到" in indexed_kb.format_hits([])


def test_search_auto_indexes_when_db_missing(tmp_path: Path) -> None:
    kb = KnowledgeBase(REPO_KNOWLEDGE_ROOT, tmp_path / "nested" / "auto.db")
    assert not kb.db_path.exists()
    hits = kb.search("git diff --staged", k=2)
    assert hits
    assert kb.db_path.exists()
    assert hits[0].doc_id == "git-diff-and-safe-directory"


def test_format_hits_contains_source_url(indexed_kb: KnowledgeBase) -> None:
    hits = indexed_kb.search("dubious ownership safe.directory", k=1)
    rendered = indexed_kb.format_hits(hits)
    assert hits[0].source in rendered
    assert "safe.directory" in rendered


def test_tokenize_splits_cjk_and_keeps_ascii_tokens() -> None:
    tokens = tokenize_for_fts("pytest.raises 捕获 ZeroDivisionError 异常").split()
    assert "pytest.raises" in tokens
    assert "zerodivisionerror" in tokens
    assert "异" in tokens and "常" in tokens


def test_cli_knowledge_rebuild_and_query(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "cli.db"
    base_args = ["knowledge", "--knowledge-dir", str(REPO_KNOWLEDGE_ROOT), "--db", str(db_path)]

    assert cli_main([*base_args, "--rebuild", "--json"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["documents"] == 4

    assert cli_main([*base_args, "--query", "git diff --staged", "--k", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hits"]
    assert payload["hits"][0]["doc_id"] == "git-diff-and-safe-directory"
    assert payload["hits"][0]["source"].startswith("https://")

    assert cli_main([*base_args, "--query", "pytest.raises", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hits"]

    # 文本输出模式同样包含 source
    assert cli_main([*base_args, "--query", "git diff --staged", "--k", "1"]) == 0
    assert "https://git-scm.com/docs/git-diff" in capsys.readouterr().out

    # 非法知识目录（缺少 source）返回非 0
    bad_dir = tmp_path / "bad-knowledge"
    bad_dir.mkdir()
    (bad_dir / "bad.md").write_text("---\ntitle: t\n---\n\n正文\n", encoding="utf-8")
    assert cli_main(["knowledge", "--knowledge-dir", str(bad_dir), "--db", str(tmp_path / "b.db"), "--rebuild"]) == 1
    capsys.readouterr()
