"""未読部分の上書き防止・新規作成の自動承認・検証コマンドの承認・承認待ち中の操作のテスト。"""
import queue

import pytest

from agent_core import Agent, ToolError, Tools
from copilot_adapter import ScriptedClient
from project_orchestrator import ProjectOrchestrator
from server import JsonApprover
from task_verifier import TaskVerifier


class Recorder:
    def __init__(self, ok=True):
        self.ok, self.edits, self.commands = ok, [], []

    def approve_edit(self, rel, old, new, is_new):
        self.edits.append(rel)
        return self.ok, ""

    def approve_command(self, cmd, cwd):
        self.commands.append(cmd)
        return self.ok, ""


BIG = "".join(f"def f{i}():\n    return {i}\n" for i in range(300))  # 600行


@pytest.fixture
def big(tmp_path):
    (tmp_path / "big.py").write_text(BIG, encoding="utf-8")
    return Tools(tmp_path, Recorder())


def test_prefetch_does_not_allow_overwriting_unsent_lines(big):
    ProjectOrchestrator(ScriptedClient([]), big)._prefetch_context({"artifacts": ["big.py"]})
    with pytest.raises(ToolError):
        big.write_file({"path": "big.py"}, ["x = 1"])
    with pytest.raises(ToolError):
        big.edit_lines({"path": "big.py", "start": "599", "end": "600"}, ["x = 1"])
    big.edit_lines({"path": "big.py", "start": "2", "end": "2"}, ["    return -1"])
    assert (big.root / "big.py").read_text(encoding="utf-8").count("\n") == 600


def test_read_file_marks_only_lines_actually_sent(big):
    out = big.read_file({"path": "big.py", "start": "1", "end": "600"}, [])
    assert len(out) <= big.max_chars
    sent = sum(1 for line in out.split("\n") if line.split(":")[0].isdigit())
    assert big._seen[big.root / "big.py"][1] == set(range(1, sent + 1))
    with pytest.raises(ToolError):
        big.write_file({"path": "big.py"}, ["x = 1"])


def test_full_read_in_pages_allows_overwrite(big):
    for start in range(1, 601, 100):
        big.read_file({"path": "big.py", "start": str(start), "end": str(start + 99)}, [])
    assert big.write_file({"path": "big.py"}, ["x = 1"]).startswith("書き込み完了")


def test_line_numbers_follow_edits(big):
    big.read_file({"path": "big.py", "start": "1", "end": "10"}, [])
    big.edit_lines({"path": "big.py", "start": "1", "end": "0"}, ["# a\n# b"])
    assert big._seen[big.root / "big.py"][1] == set(range(1, 13))


def test_new_chat_forgets_reads(big):
    big.read_file({"path": "big.py"}, [])
    Agent(ScriptedClient([]), big).new_chat()
    with pytest.raises(ToolError):
        big.edit_lines({"path": "big.py", "start": "1", "end": "1"}, ["x = 1"])


def test_omitted_prefetch_is_not_treated_as_read(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    tools = Tools(tmp_path, Recorder())
    client = ScriptedClient(["[[DONE]]"])
    agent = Agent(client, tools)
    prefetch = ProjectOrchestrator(client, tools)._prefetch_context({"artifacts": ["a.py"]})
    tail = "\n【前回までの作業】\nKEEP"
    limit = agent.profile.send_chars  # WR-02-05: 上限は ClientProfile に集約
    assert len(prefetch) > 90
    agent._send("A" * (limit - len(tail) - 90) + prefetch + tail)  # 事前収集を外せば収まる長さ
    assert "x = 1" not in client.prompts[0] and client.prompts[0].endswith("KEEP")
    assert not tools._seen


def test_only_new_files_are_auto_approved(tmp_path):
    approver, created = Recorder(ok=False), []
    tools = Tools(tmp_path, approver)
    tools.on_created = created.append
    tools.write_file({"path": "pkg/new.py"}, ["x = 1"])
    assert created == ["pkg/new.py"] and approver.edits == []
    assert "却下" in tools.write_file({"path": "pkg/new.py"}, ["x = 2"])
    assert "却下" in tools.write_file({"path": ".vscode/tasks.json"}, ["{}"])
    assert approver.edits == ["pkg/new.py", ".vscode/tasks.json"]
    assert (tmp_path / "pkg/new.py").read_text() == "x = 1\n"


@pytest.mark.parametrize("cmd", ["pip install requests", "python -m pip install x", "del a.txt"])
def test_risky_verify_command_needs_approval(tmp_path, cmd):
    approver = Recorder(ok=False)
    result = TaskVerifier(tmp_path, approver).run_command(cmd)
    assert approver.commands == [cmd] and result["rejected"]


@pytest.mark.parametrize("cmd", ["python ../outside.py", "python C:\\tools\\x.py"])
def test_verify_command_outside_is_denied(tmp_path, cmd):
    """WR-12-02: 範囲外を指すコマンドは、承認を求めずに拒否する"""
    approver = Recorder(ok=True)
    result = TaskVerifier(tmp_path, approver).run_command(cmd)
    assert approver.commands == [] and not result["ok"] and "許可していない場所" in result["detail"]


def test_plain_test_command_also_requires_approval(tmp_path):
    (tmp_path / "test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    approver = Recorder(ok=False)
    result = TaskVerifier(tmp_path, approver).run_command("python -m pytest -q test_ok.py")
    assert not result["ok"] and result["rejected"]

def test_messages_during_approval_are_kept():
    inbox = queue.Queue()
    for m in ({"type": "new_chat"}, {"type": "approval_result", "id": 1, "approved": True}):
        inbox.put(m)
    assert JsonApprover(lambda m: None, inbox).approve_command("x", ".")[0]
    assert inbox.get_nowait() == {"type": "new_chat"} and inbox.empty()


def test_verify_command_never_runs_without_approval(tmp_path):
    marker = tmp_path / "ran.txt"
    (tmp_path / "test_m.py").write_text(
        "from pathlib import Path\ndef test_m():\n    Path('ran.txt').write_text('x')\n", encoding="utf-8")
    result = TaskVerifier(tmp_path).run_command("python -m pytest -q test_m.py")
    assert not result["ok"] and not marker.exists()
