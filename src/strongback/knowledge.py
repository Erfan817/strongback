"""Strongback 本地知识库（Markdown 分段 → SQLite FTS5 建库 → BM25 检索，强制返回 source）。

设计要点：
- 每篇 ``knowledge/*.md`` 顶部 Frontmatter 必须声明 ``source: <URL>``，缺失或非法时拒绝入库；
- 按空行切分为独立段落（chunk）写入 SQLite FTS5 虚拟表，使用内置 ``bm25()`` 排序；
- 中文查询采用“CJK 逐字拆分为独立 token + 短语匹配”的方式，避免 unicode61 分词器把整段中文并成一个词；
- 命中结果始终携带非空 ``source`` 与段落摘要 ``snippet``；无命中或空查询返回空列表，不抛异常。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strongback.skills import SkillError, default_knowledge_root, parse_frontmatter

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_SOURCE_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)


class KnowledgeError(RuntimeError):
    """知识文档缺少合法 source、数据库不可用或建库失败时抛出的异常。"""


@dataclass(frozen=True, slots=True)
class KnowledgeChunk:
    """单篇知识文档切分后的段落实体。"""

    doc_id: str
    title: str
    source: str
    chunk_index: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "source": self.source,
            "chunk_index": self.chunk_index,
            "text": self.text,
        }


@dataclass(frozen=True, slots=True)
class KnowledgeHit:
    """单条检索命中结果。"""

    doc_id: str
    title: str
    source: str
    snippet: str
    score: float
    chunk_index: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "source": self.source,
            "snippet": self.snippet,
            "score": self.score,
            "chunk_index": self.chunk_index,
        }


def tokenize_for_fts(text: str) -> str:
    """将文本转为 FTS5 可索引的 token 序列：ASCII 词保持整体，CJK 逐字拆分。"""
    return " ".join(_TOKEN_RE.findall(text.lower()))


def _build_query_tokens(query: str) -> list[str]:
    """提取查询中的检索 token，顺序去重。"""
    tokens: list[str] = []
    seen: set[str] = set()
    for token in _TOKEN_RE.findall(query.lower()):
        if token in seen:
            continue
        seen.add(token)
        tokens.append(token)
    return tokens


def _tokenize_cjk_separated(text: str) -> str:
    """将 CJK 字符与相邻 ASCII 之间补空格，便于逐字短语匹配。"""
    text = _CJK_RE.sub(lambda m: f" {m.group(0)} ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_markdown_document(path: Path) -> tuple[str, str, list[str]]:
    """解析单篇知识文档，返回 (title, source, 按空行切分的段落列表)。"""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KnowledgeError(f"无法读取知识文档 {path}: {exc}") from exc

    try:
        meta, body = parse_frontmatter(raw, origin=str(path))
    except SkillError as exc:
        raise KnowledgeError(str(exc)) from exc

    source = meta.get("source", "").strip()
    if not source or _SOURCE_PREFIX_RE.match(source) is None:
        raise KnowledgeError(f"知识文档 {path} 缺少合法的 source URL（必须以 http:// 或 https:// 开头）")

    title = meta.get("title", "").strip()
    if not title:
        heading = _HEADING_RE.search(body)
        if heading is None:
            raise KnowledgeError(f"知识文档 {path} 缺少 title 且无一级标题")
        title = heading.group(1).strip()

    paragraphs = [chunk.strip() for chunk in re.split(r"\n\s*\n", body) if chunk.strip()]
    if not paragraphs:
        raise KnowledgeError(f"知识文档正文为空：{path}")
    return title, source, paragraphs


def _make_snippet(paragraph: str, tokens: list[str], *, max_chars: int = 160) -> str:
    """从原始段落中截取围绕首个命中词的可读摘要。"""
    lowered = paragraph.lower()
    position = -1
    for token in tokens:
        idx = lowered.find(token)
        if idx != -1 and (position == -1 or idx < position):
            position = idx
    if position == -1:
        position = 0
    start = max(0, position - 40)
    end = min(len(paragraph), start + max_chars)
    snippet = paragraph[start:end].replace("\n", " ").strip()
    if start > 0:
        snippet = f"...{snippet}"
    if end < len(paragraph):
        snippet = f"{snippet}..."
    return snippet


class KnowledgeBase:
    """基于 SQLite FTS5 的本地知识库。"""

    def __init__(
        self,
        knowledge_dir: Path | str | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        self.knowledge_dir = (
            Path(knowledge_dir) if knowledge_dir is not None else default_knowledge_root()
        )
        self.db_path = (
            Path(db_path) if db_path is not None else self.knowledge_dir / ".index" / "knowledge.db"
        )

    def discover_documents(self) -> list[Path]:
        """列出知识目录下的全部 Markdown 文档，按文件名排序。"""
        if not self.knowledge_dir.is_dir():
            return []
        return sorted(
            (p for p in self.knowledge_dir.glob("*.md") if p.is_file()),
            key=lambda p: p.name,
        )

    def collect_chunks(self) -> list[KnowledgeChunk]:
        """解析全部知识文档并按空行切分为段落实体。"""
        chunks: list[KnowledgeChunk] = []
        for path in self.discover_documents():
            title, source, paragraphs = parse_markdown_document(path)
            doc_id = path.stem
            for idx, paragraph in enumerate(paragraphs):
                chunks.append(
                    KnowledgeChunk(
                        doc_id=doc_id,
                        title=title,
                        source=source,
                        chunk_index=idx,
                        text=paragraph,
                    )
                )
        return chunks

    def index(self) -> dict[str, Any]:
        """重建 SQLite FTS5 索引并返回统计信息（文档数、段落数、数据库路径）。"""
        chunks = self.collect_chunks()
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path)
        except (OSError, sqlite3.Error) as exc:
            raise KnowledgeError(f"无法打开知识库数据库 {self.db_path}: {exc}") from exc

        try:
            with conn:
                conn.execute("DROP TABLE IF EXISTS knowledge_fts")
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE knowledge_fts USING fts5(
                        doc_id UNINDEXED,
                        title,
                        title_tokens,
                        body,
                        body_tokens,
                        source UNINDEXED,
                        chunk_index UNINDEXED,
                        tokenize = 'unicode61'
                    )
                    """
                )
                rows = [
                    (
                        chunk.doc_id,
                        chunk.title,
                        _tokenize_cjk_separated(chunk.title.lower()),
                        chunk.text,
                        tokenize_for_fts(chunk.text),
                        chunk.source,
                        chunk.chunk_index,
                    )
                    for chunk in chunks
                ]
                conn.executemany(
                    """
                    INSERT INTO knowledge_fts
                        (doc_id, title, title_tokens, body, body_tokens, source, chunk_index)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
        except sqlite3.Error as exc:
            raise KnowledgeError(f"知识库建库失败: {exc}") from exc
        finally:
            conn.close()

        doc_ids = {chunk.doc_id for chunk in chunks}
        return {
            "documents": len(doc_ids),
            "chunks": len(chunks),
            "db_path": str(self.db_path),
        }

    def _open_index(self) -> sqlite3.Connection:
        """打开已有索引；若尚未建库则自动执行一次 ``index()``。"""
        if not self.db_path.exists():
            self.index()
        try:
            return sqlite3.connect(self.db_path)
        except sqlite3.Error as exc:
            raise KnowledgeError(f"无法打开知识库数据库 {self.db_path}: {exc}") from exc

    def search(self, query: str, k: int = 3) -> list[KnowledgeHit]:
        """BM25 检索 Top-k 段落；空查询、无命中或 k<=0 均返回空列表。"""
        if k <= 0 or not query or not query.strip():
            return []
        tokens = _build_query_tokens(query)
        if not tokens:
            return []

        match_expr = " OR ".join(f'"{token}"' for token in tokens)
        conn = self._open_index()
        try:
            cursor = conn.execute(
                """
                SELECT doc_id, title, source, body, chunk_index,
                       bm25(knowledge_fts, 0.0, 5.0, 4.0, 0.0, 1.0, 0.0, 0.0) AS rank
                FROM knowledge_fts
                WHERE knowledge_fts MATCH ?
                ORDER BY rank ASC
                LIMIT ?
                """,
                (match_expr, int(k)),
            )
            rows = cursor.fetchall()
        except sqlite3.Error as exc:
            raise KnowledgeError(f"知识库检索失败: {exc}") from exc
        finally:
            conn.close()

        hits: list[KnowledgeHit] = []
        for doc_id, title, source, body, chunk_index, rank in rows:
            hits.append(
                KnowledgeHit(
                    doc_id=str(doc_id),
                    title=str(title),
                    source=str(source),
                    snippet=_make_snippet(str(body), tokens),
                    score=float(rank),
                    chunk_index=int(chunk_index),
                )
            )
        return hits

    def format_hits(self, hits: list[KnowledgeHit]) -> str:
        """将命中结果格式化为回喂模型的可读文本（始终包含 source URL）。"""
        if not hits:
            return "知识库未检索到相关内容。"
        lines: list[str] = []
        for idx, hit in enumerate(hits, start=1):
            lines.append(
                f"[{idx}] {hit.title} (source: {hit.source})\n    {hit.snippet}"
            )
        return "\n".join(lines)

    def stats(self) -> dict[str, Any]:
        """返回知识库统计信息，供 Sidecar ``/api/capabilities`` 使用。"""
        docs = self.discover_documents()
        return {
            "documents": len(docs),
            "doc_ids": [p.stem for p in docs],
            "db_path": str(self.db_path),
            "indexed": self.db_path.exists(),
        }
