"""Copilotモードの調査（WR-13）"""
import time

import pytest

from agent_core import Agent, AutoApprover, ToolError, Tools
from copilot_adapter import ScriptedClient
from investigator import extract_terms, investigate
from reply_parser import ReplyParser


@pytest.fixture
def root(tmp_path):
    (tmp_path / "web").mkdir()
    (tmp_path / "web/app.js").write_text("const a = 1;\nfunction calcTax(x) {\n  return x * RATE;\n}\n")
    (tmp_path / "config.json").write_text('{\n  "RATE": 0.08\n}\n')
    (tmp_path / "手順.md").write_text("# 手順\n\n消費税は8%で計算する。\n", encoding="utf-8")
    return tmp_path


def ask(root, text, replies=("[[DONE]]",)):
    client, events = ScriptedClient(list(replies)), []
    tools = Tools(root, AutoApprover())
    agent = Agent(client, tools, lambda t, **k: events.append((t, k)))
    agent.run_task(text)
    return client, tools, events


def test_terms():
    assert extract_terms("「消費税」を web/app.js の calcTax で修正して。エラーを確認") == ["消費税", "web/app.js", "calcTax"]
    assert extract_terms("こんにちは。ありがとう") == []


def test_relevant_lines_are_attached_before_the_first_reply(root):
    """WR-13-01, WR-13-04: Python 以外のファイルも対象にし、画面に表示する"""
    client, tools, events = ask(root, "calcTax の消費税を直して")
    assert "2: function calcTax(x) {" in client.prompts[0] and "3: 消費税は8%で計算する。" in client.prompts[0]
    step = next(k for t, k in events if t == "step")
    assert step["name"] == "事前調査" and "web/app.js" in step["params"]["添えたファイル"]


def test_named_file_is_attached_and_editable(root):
    """WR-13-01, WR-13-02"""
    edit = "[[ACTION edit_lines]]\npath: config.json\nstart: 2\nend: 2\n```\n  \"RATE\": 0.1\n```"
    client, _, _ = ask(root, "config.json の税率を10%にして", [edit, "[[DONE]]"])
    assert '2:   "RATE": 0.08' in client.prompts[0] and "0.1\n" in (root / "config.json").read_text()


def test_unattached_lines_stay_unread(root):
    _, tools, _ = ask(root, "calcTax を直して")
    with pytest.raises(ToolError):
        tools.run("edit_lines", {"path": "web/app.js", "start": "1", "end": "1"}, ["x"])


def test_common_words_and_greetings_add_nothing(root):
    """WR-13-01, WR-03-01"""
    (root / "many.txt").write_text("value\n" * 100)
    assert investigate(Tools(root, AutoApprover()), "value", 4000) == []
    assert "【関連シンボル" not in ask(root, "こんにちは")[0].prompts[0]


def test_same_lines_are_not_sent_twice(root):
    client = ScriptedClient(["[[DONE]]", "[[DONE]]"])
    agent = Agent(client, Tools(root, AutoApprover()))
    agent.run_task("calcTax を直して")
    agent.run_task("calcTax を直して")
    assert "function calcTax" not in client.prompts[1]


def test_claude_with_native_read_investigates_by_itself(root):
    client = ScriptedClient(["[[DONE]]"])
    client.native_read = True
    Agent(client, Tools(root, AutoApprover())).run_task("calcTax を直して")
    assert "function calcTax" not in client.prompts[0]


def test_investigation_is_fast_and_bounded(tmp_path):
    """WR-13-01"""
    for i in range(1500):
        (tmp_path / f"f{i}.txt").write_text(f"line {i}\n" * 50 + ("needle_word\n" if i % 100 == 0 else ""))
    started = time.monotonic()
    found = investigate(Tools(tmp_path, AutoApprover()), "needle_word を調べて", 800)
    assert time.monotonic() - started < 3 and sum(len(c.text) + 2 for c in found) <= 800


def test_search_with_glob_and_context(root):
    """WR-13-02"""
    tools = Tools(root, AutoApprover())
    r = ReplyParser().parse("[[ACTION search]]\npattern: RATE\nglob: *.js\ncontext: 1", [])
    assert tools.run("search", r.actions[0].params, []).splitlines() == [
        "web/app.js-2- function calcTax(x) {", "web/app.js:3:   return x * RATE;", "web/app.js-4- }"]
    assert "書き込み完了" in tools.run("edit_lines", {"path": "web/app.js", "start": "3", "end": "3"}, ["  return x;"])
    with pytest.raises(ToolError):
        tools.run("edit_lines", {"path": "web/app.js", "start": "1", "end": "1"}, ["x"])


def test_long_or_dropped_lines_are_not_treated_as_read(root):
    """WR-13-02"""
    (root / "long.txt").write_text("key " + "x" * 500 + "\n" + "key\n" * 30)
    tools = Tools(root, AutoApprover())
    out = tools.run("search", {"pattern": "key", "path": "long.txt"}, [], 600)
    shown = {int(x.split(":")[1]) for x in out.splitlines() if x.startswith("long.txt:")}
    assert len(out) <= 600 and "打ち切り" in out and 1 in shown
    assert tools._seen[root / "long.txt"][1] == shown - {1}


def test_list_files_with_glob(root):
    """WR-13-02"""
    tools = Tools(root, AutoApprover())
    assert tools.run("list_files", {"glob": "**/*.js"}, []) == "web/app.js"
    assert tools.run("list_files", {"path": "web", "glob": "*.md"}, []) == "(ファイルなし)"
