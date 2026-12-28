"""関連情報の添付（WR-03）とプロジェクトの決まり（WR-08）"""
import json

import pytest

from agent_core import Agent, AutoApprover, IndexedContext, ToolError, Tools
from context_index import ContextIndex
from copilot_adapter import ScriptedClient
from project_rules import ProjectRules


def test_extension_is_not_a_match(tmp_path):
    """WR-03-01"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / "other.py").write_text("def noise():\n    pass\n")
    text = IndexedContext(tmp_path).build("calc.py のバグを直して", lambda: "")
    assert "return a - b" in text and "noise" not in text


def test_sent_lines_are_numbered_and_editable(tmp_path):
    """WR-03-04: 添えた行は、読み直さずに変更できる"""
    (tmp_path / "calc.py").write_bytes(b"import os\r\n\r\n\r\ndef add(a, b):\r\n    return a - b\r\n")
    client = ScriptedClient(["[[ACTION edit_lines]]\npath: calc.py\nstart: 5\nend: 5\n```\n    return a + b\n```", "[[DONE]]"])
    tools = Tools(tmp_path, AutoApprover())
    Agent(client, tools).run_task("add を直して")
    assert "5:     return a - b" in client.prompts[0]
    assert (tmp_path / "calc.py").read_bytes().endswith(b"    return a + b\r\n")
    with pytest.raises(ToolError):  # 添えていない行は未読のまま
        tools.edit_lines({"path": "calc.py", "start": "1", "end": "1"}, ["import sys"])


def test_known_lines_are_not_sent_again(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    tools = Tools(tmp_path, AutoApprover())
    tools.read_file({"path": "calc.py"}, [])
    assert IndexedContext(tmp_path, tools=tools).build("add", lambda: "BASE") == "BASE"


def test_dropped_index_is_not_treated_as_read(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    tools = Tools(tmp_path, AutoApprover())
    context = IndexedContext(tmp_path, tools=tools)
    first = context.build("add", lambda: "")
    context.commit(False)
    assert not tools._seen and context.build("add", lambda: "") == first


def test_index_respects_the_room(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    assert IndexedContext(tmp_path).build("add", lambda: "BASE", room=10) == "BASE"


def test_only_recent_history_is_used(tmp_path):
    """WR-03-05"""
    log = tmp_path / "log.jsonl"
    log.write_text("\n".join(json.dumps({"kind": "edit_applied", "path": f"f{i}.py"}) for i in range(500)) + "\n{broken",
                   encoding="utf-8")
    index = ContextIndex(tmp_path)
    assert index.load_history(log) == 199  # 直近200件のうち、壊れた1行を除く
    assert "f499.py" in index.search("f499")["text"] and index.search("f10")["text"] == ""


def test_deleted_files_leave_the_index(tmp_path):
    (tmp_path / "gone.py").write_text("def gone():\n    pass\n")
    context = IndexedContext(tmp_path)
    assert "gone" in context.build("gone", lambda: "")
    (tmp_path / "gone.py").unlink()
    context.reset()
    assert context.build("gone", lambda: "") == ""


def test_rules_are_sent_in_every_new_chat(tmp_path):
    """WR-08-02"""
    ProjectRules(tmp_path).add("テストは pytest で\n書く")
    client = ScriptedClient(["[[DONE]]"] * 3)
    agent = Agent(client, Tools(tmp_path, AutoApprover()))
    for _ in range(2):
        agent.run_task("x")
    agent.new_chat()
    agent.run_task("x")
    assert ["テストは pytest で 書く" in p for p in client.prompts] == [True, False, True]


def test_newer_rules_win_when_too_long(tmp_path):
    """WR-08-03"""
    rules = ProjectRules(tmp_path)
    for i in range(50):
        rules.add(f"rule{i:02d} " + "x" * 80)
    text = rules.load(2000)
    assert len(text) <= 2000 and "rule49" in text and "rule00" not in text and rules.omitted > 0
    events = []
    Agent(ScriptedClient([]), Tools(tmp_path, AutoApprover()), lambda t, **k: events.append(k.get("text", ""))).run_task("x")
    assert any("省略しました" in e for e in events)


def test_rules_file_can_be_edited_by_hand(tmp_path):
    rules = ProjectRules(tmp_path)
    assert rules.load() == ""
    assert rules.add("A") and not rules.add("A")
    rules.path.write_text("- 手書きの決まり", encoding="utf-8-sig")
    rules.add("B")
    assert rules.load().splitlines()[0] == "- 手書きの決まり" and rules.load().endswith(" B")


def test_ai_cannot_change_rules(tmp_path):
    """WR-08-04"""
    with pytest.raises(ToolError):
        Tools(tmp_path, AutoApprover()).run("write_file", {"path": ".sekisho/rules.md"}, ["x"])
