"""コマンドの終了コードと承認（WR-01-01/02, WR-07）"""
import os
import sys

import pytest

from agent_core import AutoApprover, ToolError, Tools
from command_policy import CommandClass, classify
from command_runner import CommandRunner, exec_command

PY = f'& "{sys.executable}"' if os.name == "nt" else f'"{sys.executable}"'


class Recorder(AutoApprover):
    def __init__(self, ok=True, reason=""):
        self.ok, self.reason, self.commands = ok, reason, []

    def approve_command(self, cmd, cwd):
        self.commands.append(cmd)
        return self.ok, self.reason


@pytest.mark.parametrize("command, code", [
    ("no_such_tool --check", 127),
    (f'{PY} -c "print(1)"; no_such_tool', 127),
    (f'{PY} -c "print(1)"', 0),
    (f'{PY} -c "import sys; sys.exit(3)"', 3),
    (f'{PY} -c "import sys; sys.stderr.write(\'w\')" 2>&1', 0),
])
def test_exit_code(tmp_path, command, code):
    """WR-01-01, WR-01-02"""
    assert exec_command(command, tmp_path)[0] == code


@pytest.mark.skipif(os.name != "nt", reason="PowerShellのみ")
@pytest.mark.parametrize("command, code", [("Get-Item nope.txt", 1), ("Get-Location", 0), ("echo ok # comment", 0)])
def test_exit_code_of_cmdlets(tmp_path, command, code):
    """WR-01-02"""
    assert exec_command(command, tmp_path)[0] == code


@pytest.mark.parametrize("command", [
    "git status", "git status --short", "git diff --stat HEAD~1", "git log --oneline -5", "git diff -- src/a.py",
    "ls", "ls src", "dir", "pwd"])
def test_auto(tmp_path, command):
    """WR-07-01"""
    assert classify(command, tmp_path) is CommandClass.AUTO


@pytest.mark.parametrize("command", [
    "git checkout .", "git commit -m x", "git diff --output=x", "git diff --ext-diff", "git -c a=b status",
    "git log (Remove-Item a.txt)", "ls $(rm a)", "ls; del a.txt", "git status\ndel a.txt", "ls ..", "ls C:/", "ls ~",
    "ls env:", "ls {a}", "git diff `whoami`", "echo hi", "python a.py", "python -m pytest -q", "del a.txt",
    "pip install x", "git add .", "del a.txt; del b.txt", ""])
def test_everything_else_needs_approval(tmp_path, command):
    """WR-07-01, WR-12-03: 判定できないものと、範囲外の一覧は個別承認"""
    assert classify(command, tmp_path) is CommandClass.ASK


@pytest.mark.parametrize("command", ["rm -rf /", "git push origin main", "curl http://x", "Remove-Item a -Recurse"])
def test_deny_even_if_in_the_plan(tmp_path, command):
    assert classify(command, tmp_path, {command}) is CommandClass.DENY


@pytest.mark.parametrize("command, expected", [
    ("python -m pytest -q tests/test_a.py", True), ("pytest -q", True), ("python -m unittest", True),
    ("npm test", False), ("cargo test", False), ("git commit -m x", False), ("git add .", False),
    ("pip install x", False), ("python -m pip install x", False), ("npm install", False), ("npx jest", False),
    ("npm exec jest", False), ("cargo install x", False), ("del a.txt", False), ("python ../x.py", False),
    ("python C:/x.py", False), ("python a.py; del b", False), ("python a.py (del b)", False)])
def test_plan_preapproval_excludes_risky_commands(tmp_path, command, expected):
    """WR-07-03"""
    assert (classify(command, tmp_path, {command}) is CommandClass.PLAN_APPROVED) == expected
    assert classify(command + " extra", tmp_path, {command}) is not CommandClass.PLAN_APPROVED  # 完全一致のみ


@pytest.mark.parametrize("mode, asked", [("strict", 1), ("plan", 0)])
def test_modes(tmp_path, mode, asked):
    """WR-07-02, WR-07-07"""
    cmd, approver, autos, logs = "python -m compileall -q .", Recorder(), [], []
    runner = CommandRunner(tmp_path, lambda: approver, mode)
    runner.approved.add(cmd)
    runner.on_auto = lambda *a: autos.append(a)
    runner.log = lambda kind, **kw: logs.append((kind, kw.get("auto")))
    assert runner.run(cmd).code == 0
    assert len(approver.commands) == asked
    assert autos == ([] if asked else [(cmd, 0, "計画で許可")])
    assert logs == [("command_run", None if asked else "計画で許可")]


def test_auto_command_runs_without_asking(tmp_path):
    """WR-07-01, WR-07-07"""
    tools, autos = Tools(tmp_path, Recorder(ok=False)), []
    tools.runner.on_auto = lambda *a: autos.append(a)
    assert "終了コード: 0" in tools.run("run_command", {}, ["pwd"])
    assert tools.approver.commands == [] and autos == [("pwd", 0, "自動")]
    assert '"auto": "自動"' in (tmp_path / ".sekisho/log.jsonl").read_text(encoding="utf-8")


def test_rejection_reason_reaches_the_ai(tmp_path):
    """WR-07-05"""
    tools = Tools(tmp_path, Recorder(ok=False, reason="本番に接続するため"))
    assert "本番に接続するため" in tools.run("run_command", {}, ["echo hi"])
    assert tools.commands_run == []


def test_existing_file_always_needs_approval(tmp_path):
    """WR-07-06"""
    class NoEdit(Recorder):
        def approve_edit(self, *a):
            return False, "だめ"
    (tmp_path / "a.txt").write_text("old\n")
    tools = Tools(tmp_path, NoEdit(), approval_mode="plan")
    tools.read_file({"path": "a.txt"}, [])
    assert "だめ" in tools.write_file({"path": "a.txt"}, ["new"])
    assert (tmp_path / "a.txt").read_text() == "old\n"


def test_no_approver_never_runs(tmp_path):
    with pytest.raises(ToolError):
        Tools(tmp_path, None).run("run_command", {}, ["echo hi"])
