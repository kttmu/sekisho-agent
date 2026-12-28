"""T07: シンボリック索引のオフライン検証。"""
import json

import pytest

from context_index import ContextIndex


def test_ast_symbols_and_references(tmp_path):
    source = tmp_path / "sample.py"
    source.write_text(
        "def helper():\n    return 1\n\n"
        "class Worker:\n"
        "    def execute(self):\n"
        "        return helper()\n\n"
        "async def fetch():\n"
        "    return helper()\n",
        encoding="utf-8",
    )
    index = ContextIndex(tmp_path)
    assert index.update_file("sample.py")
    symbols = index.files["sample.py"][2]
    assert [(s.name, s.kind, s.line) for s in symbols] == [
        ("helper", "function", 1),
        ("Worker", "class", 4),
        ("execute", "function", 5),
        ("fetch", "async_function", 8),
    ]
    assert symbols[2].qualified_name == "Worker.execute"
    assert "helper" in symbols[2].references
    assert symbols[2].end_line == 6


def test_incremental_update_and_delete(tmp_path):
    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("def alpha():\n    pass\n", encoding="utf-8")
    second.write_text("def beta():\n    pass\n", encoding="utf-8")
    index = ContextIndex(tmp_path)
    assert index.refresh(["second.py", "first.py"]) == ()
    assert set(index.files) == {"first.py", "second.py"}
    assert index.parse_count == 2
    index.refresh(["first.py", "second.py"])
    assert index.parse_count == 2
    first.write_text("def changed():\n    return 1\n", encoding="utf-8")
    index.refresh(["first.py", "second.py"])
    assert index.parse_count == 3
    assert index.files["second.py"][2][0].name == "beta"
    first.unlink()
    assert index.update_file("first.py")
    assert "first.py" not in index.files


def test_existing_jsonl_history(tmp_path):
    (tmp_path / "module.py").write_text(
        "def calculate():\n    return 42\n", encoding="utf-8"
    )
    log = tmp_path / "log.jsonl"
    records = [
        {"time": "2026-12-23 12:00:00", "kind": "edit_applied",
         "path": "module.py", "new": False},
        {"time": "2026-12-23 12:01:00", "kind": "command_run",
         "cmd": "python -m pytest calculate", "code": 0},
    ]
    log.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records),
        encoding="utf-8",
    )
    index = ContextIndex(tmp_path)
    index.update_file("module.py")
    assert index.load_history(log) == 2
    assert index.conversations[0].paths == ("module.py",)
    assert "calculate" in index.conversations[1].symbols
    assert index.conversations[0].kind == "edit_applied"


def test_deterministic_relevance_and_limit(tmp_path):
    (tmp_path / "a.py").write_text(
        "def unrelated():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "b.py").write_text(
        "def target():\n    return 2\n", encoding="utf-8"
    )
    index = ContextIndex(tmp_path)
    index.refresh(["b.py", "a.py"])
    first = index.search("target", max_chars=1000)
    second = index.search("target", max_chars=1000)
    assert first == second
    assert first["selected"][0].startswith("symbol:b.py:")
    assert first["characters"] <= 1000
    assert index.search("target", max_chars=0)["text"] == ""
    assert index.search("target", max_chars=40)["characters"] <= 40
    with pytest.raises(ValueError):
        index.search("target", max_chars=-1)


def test_reject_path_escape_and_invalid_syntax(tmp_path):
    index = ContextIndex(tmp_path)
    with pytest.raises(ValueError):
        index.update_file("../outside.py")
    broken = tmp_path / "broken.py"
    broken.write_text("def broken(\n", encoding="utf-8")
    with pytest.raises(SyntaxError):
        index.update_file("broken.py")
    assert "broken.py" not in index.files
