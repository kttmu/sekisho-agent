"""Python ASTと既存JSONL履歴の差分コンテキスト索引。外部通信なし。"""
from __future__ import annotations

import ast
import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


HISTORY_LIMIT = 200
# 指示に「calc.py」とあっても、拡張子の py は一致とみなさない
EXTENSIONS = {"py", "json", "md", "txt", "js", "ts", "toml", "yml", "yaml", "html", "css", "csv"}


def tokens(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z_][A-Za-z_0-9]*|[\u3040-\u30ff\u3400-\u9fff]+", text.lower()))


@dataclass(frozen=True)
class Symbol:
    path: str
    name: str
    kind: str
    line: int
    end_line: int
    references: tuple[str, ...]
    parent: str = ""

    @property
    def qualified_name(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name


@dataclass(frozen=True)
class ConversationEntry:
    number: int
    kind: str
    text: str
    paths: tuple[str, ...]
    symbols: tuple[str, ...]


@dataclass(frozen=True)
class Chunk:
    """AIに添える1かたまり。シンボルの場合は、ファイル名と行の範囲を持つ"""
    key: str
    text: str
    path: str = ""
    start: int = 0
    end: int = 0


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str):
        self.path = path
        self.scope: list[str] = []
        self.symbols: list[Symbol] = []

    def _visit_definition(self, node: ast.AST, kind: str) -> None:
        refs = set()
        for child in ast.walk(node):
            if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load):
                refs.add(child.id)
            elif isinstance(child, ast.Attribute) and isinstance(child.ctx, ast.Load):
                refs.add(child.attr)
        self.symbols.append(Symbol(
            self.path, node.name, kind, node.lineno,
            getattr(node, "end_lineno", node.lineno),
            tuple(sorted(refs)), ".".join(self.scope),
        ))
        self.scope.append(node.name)
        for child in node.body:
            self.visit(child)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_definition(node, "class")

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_definition(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_definition(node, "async_function")


class ContextIndex:
    """変更ファイルのみ再解析する独立コンポーネント。"""

    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.files: dict[str, tuple[str, str, tuple[Symbol, ...]]] = {}
        self.conversations: list[ConversationEntry] = []
        self.parse_count = 0

    def _path(self, path: str | Path) -> tuple[str, Path]:
        absolute = (self.root / path).resolve()
        if absolute != self.root and self.root not in absolute.parents:
            raise ValueError("作業フォルダ外は索引化できません")
        return absolute.relative_to(self.root).as_posix(), absolute

    def update_file(self, path: str | Path) -> bool:
        relative, absolute = self._path(path)
        if not absolute.exists():
            return self.files.pop(relative, None) is not None
        if not absolute.is_file() or absolute.suffix != ".py":
            raise ValueError("Pythonファイルのみ対応")
        data = absolute.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if relative in self.files and self.files[relative][0] == digest:
            return False
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        tree = ast.parse(text, filename=relative)
        visitor = _Visitor(relative)
        visitor.visit(tree)
        self.files[relative] = (digest, text, tuple(visitor.symbols))
        self.parse_count += 1
        return True

    def refresh(self, paths: Iterable[str | Path]) -> tuple[str, ...]:
        """索引を paths に合わせる。解析できないファイルだけを除き、その一覧を返す（WR-03-02）"""
        wanted, skipped = set(), []
        for path in sorted(paths, key=str):
            relative = Path(path).as_posix()
            try:
                self.update_file(path)
                wanted.add(relative)
            except (SyntaxError, ValueError, OSError, RecursionError):  # UnicodeError は ValueError の一種
                skipped.append(relative)
        for stale in set(self.files) - wanted:
            del self.files[stale]
        return tuple(skipped)

    def load_history(self, source: str | Path | Iterable[dict], limit: int = HISTORY_LIMIT) -> int:
        """agent_core.pyの.sekisho/log.jsonlまたは同形式の辞書列。新しいものから limit 件だけを使う（WR-03-05）"""
        if isinstance(source, (str, Path)):
            with Path(source).open(encoding="utf-8", errors="replace") as stream:
                records = []
                for line in deque((x for x in stream if x.strip()), maxlen=limit):
                    try:
                        records.append(json.loads(line))
                    except ValueError:
                        continue  # 書き込み途中で切れた行など
        else:
            records = list(source)[-limit:]
        names: dict[str, set[str]] = {}
        for _, _, symbols in self.files.values():
            for s in symbols:
                names.setdefault(s.name.lower(), set()).add(s.name)
        entries = []
        for number, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            text = json.dumps(record, ensure_ascii=False, sort_keys=True)
            explicit = str(record.get("path", "")).replace("\\", "/")
            related_paths = {p for p in self.files if p in text}
            if explicit:
                related_paths.add(explicit)
            related_names = {n for word in tokens(text) & names.keys() for n in names[word]}
            entries.append(ConversationEntry(
                number, str(record.get("kind", "")), text,
                tuple(sorted(related_paths)), tuple(sorted(related_names)),
            ))
        self.conversations = entries
        return len(entries)

    def search(self, question: str, max_chars: int = 4000) -> dict:
        """シンボル名かファイル名が question の語と一致したものだけを、関連の強い順に返す（WR-03-01）"""
        if max_chars < 0:
            raise ValueError("max_charsは0以上")
        query = tokens(question) - EXTENSIONS
        candidates = []
        for path, (_, text, symbols) in sorted(self.files.items()):
            stem_hit = Path(path).stem.lower() in query
            for symbol in symbols:
                name_hit = symbol.name.lower() in query
                if not (name_hit or stem_hit):
                    continue
                score = 10 * name_hit + 4 * stem_hit + 2 * len(query & {r.lower() for r in symbol.references})
                candidates.append((score, f"symbol:{path}:{symbol.line:09d}", symbol))
        for item in self.conversations:
            score = 5 * sum(Path(p).stem.lower() in query for p in item.paths)
            score += 5 * sum(s.lower() in query for s in item.symbols)
            if score:
                candidates.append((score - 5, f"history:{item.number:09d}", item))
        candidates.sort(key=lambda row: (-row[0], row[1]))

        chunks: list[Chunk] = []
        covered: dict[str, set[int]] = {}
        used = 0
        for _, key, item in candidates:
            if isinstance(item, Symbol):
                lines = range(item.line, item.end_line + 1)
                if set(lines) <= covered.get(item.path, set()):
                    continue  # 先に選んだクラスなどに含まれている
                source = self.files[item.path][1].split("\n")
                body = "\n".join(f"{n}: {source[n - 1]}" for n in lines)  # 行番号付き（WR-03-04）
                chunk = Chunk(key, f"[symbol] {item.path} {item.kind} {item.qualified_name}\n{body}",
                              item.path, item.line, item.end_line)
            else:
                chunk = Chunk(key, f"[history] {item.kind}\n{item.text}")
            size = len(chunk.text) + (2 if chunks else 0)
            if used + size <= max_chars:
                chunks.append(chunk)
                used += size
                if chunk.path:
                    covered.setdefault(chunk.path, set()).update(range(chunk.start, chunk.end + 1))
        text = "\n\n".join(c.text for c in chunks)
        return {
            "text": text, "selected": tuple(c.key for c in chunks), "chunks": tuple(chunks),
            "characters": len(text),
        }
