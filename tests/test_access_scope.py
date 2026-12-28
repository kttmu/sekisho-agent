"""アクセスできる範囲（WR-12）と、実行中の監視（WR-07-08, WR-12-04）"""
import os
from pathlib import Path

import pytest

from access_scope import AccessScope, glob_match, outside_paths
from agent_core import Agent, AutoApprover, ToolError, Tools
from command_policy import CommandClass, classify
from command_runner import CommandRunner
from copilot_adapter import ScriptedClient

windows = pytest.mark.skipif(os.name != "nt", reason="Windowsのみ")


class Recorder(AutoApprover):
    def __init__(self, *answers):
        self.answers, self.asked, self.edits = list(answers), [], []

    def approve_command(self, cmd, cwd, note=""):
        self.asked.append((cmd, note))
        return (self.answers.pop(0) if self.answers else True), ""

    def approve_edit(self, rel, old, new, is_new):
        self.edits.append(rel)
        return True, ""


@pytest.fixture
def place(tmp_path):
    """tmp_path/w が作業フォルダ、shared が登録するフォルダ、other は登録しないフォルダ"""
    for name in ("w", "shared dir", "other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "a.txt").write_text(f"{name}\n")
    (tmp_path / "secret.txt").write_text("SECRET\n")
    return tmp_path


# ---------- 登録 ----------
def test_parent_and_drive_cannot_be_registered(place):
    """WR-12-01"""
    root = place / "w"
    scope = AccessScope(root, [str(place), Path(root.anchor), "relative", str(place / "none"), str(place / "shared dir"), ""])
    assert scope.extra == [place / "shared dir"]
    assert len(scope.problems) == 4 and "親" in scope.problems[0]


# ---------- ファイル操作 ----------
@pytest.mark.parametrize("path", ["../secret.txt", "..", "../other/a.txt", "{top}/secret.txt", "../w2/x"])
@pytest.mark.parametrize("action", ["read_file", "list_files", "search", "write_file", "edit_lines"])
def test_file_actions_never_leave_the_scope(place, path, action):
    """WR-12-02"""
    tools = Tools(place / "w", Recorder(), allowed_paths=[place / "shared dir"])
    with pytest.raises(ToolError, match="作業フォルダ外"):
        tools.run(action, {"path": path.format(top=place.as_posix()), "pattern": "S", "start": "1", "end": "1"}, ["x"])
    assert (place / "secret.txt").read_text() == "SECRET\n"


def test_registered_folder_can_be_read_and_changed_with_approval(place):
    """WR-12-01, WR-12-05"""
    approver = Recorder()
    tools = Tools(place / "w", approver, allowed_paths=[place / "shared dir"])
    path = (place / "shared dir/a.txt").as_posix()
    assert "1: shared dir" in tools.run("read_file", {"path": path}, [])
    assert path in tools.run("list_files", {"path": (place / "shared dir").as_posix()}, [])
    tools.run("write_file", {"path": path}, ["changed"])
    tools.run("write_file", {"path": path.replace("a.txt", "new.txt")}, ["x"])  # 新規でも承認する
    assert approver.edits == [path, path.replace("a.txt", "new.txt")]
    backups = [p.read_text() for p in (place / "w/.sekisho/backups").rglob("a.txt")]
    assert backups == ["shared dir\n"] and (place / "shared dir/a.txt").read_text() == "changed\n"


def test_ai_is_told_about_registered_folders(place):
    client = ScriptedClient(["[[DONE]]"])
    Agent(client, Tools(place / "w", Recorder(), allowed_paths=[place / "shared dir"])).run_task("x")
    assert (place / "shared dir").as_posix() in client.prompts[0]


# ---------- コマンドの文字列 ----------
@pytest.mark.parametrize("command", [
    "python ../x.py", "type ..\\secret.txt", "cat ../secret.txt", "cd ..", "cd..; dir", "Get-Content '../secret.txt'",
    'type "{top}/secret.txt"', "python a.py --out=../x", "git -C .. status", "Copy-Item a.txt -Destination:../b",
    "type ~/x.txt", "type $HOME/x", "type $env:USERPROFILE\\x", "ls ..; del a.txt", "ls .. | Out-File a", "ls -recurse .. > a",
    'python -c "open(\'../secret.txt\')"', "type .`./secret.txt", "pip install ../pkg", "pytest --rootdir=.."])
def test_commands_outside_are_denied(place, command):
    """WR-12-02: 承認を求めずに拒否する"""
    command = command.format(top=place.as_posix())
    assert classify(command, AccessScope(place / "w"), {command}) is CommandClass.DENY


@windows
@pytest.mark.parametrize("command", ["type C:\\Users\\x.txt", "type \\\\server\\share\\x", "cd \\", "type C:x.txt", "cmd /c type %USERPROFILE%\\x"])
def test_windows_paths_outside_are_denied(place, command):
    assert classify(command, AccessScope(place / "w")) is CommandClass.DENY


@pytest.mark.parametrize("command", [
    "git log main..dev", "git diff HEAD~1", "python -m pytest tests/a.py -k 'x/y'", "pip install https://example.com/a/b.whl",
    "npm test", "git commit -m 'a/b をやめる'", "dir /s"] if os.name == "nt" else ["git log main..dev", "npm test"])
def test_ordinary_commands_are_not_mistaken_for_outside(place, command):
    assert outside_paths(command, AccessScope(place / "w")) == []


@pytest.mark.parametrize("command", ["ls ..", "dir ../other", 'ls "{top}/other"', "ls ~", "Get-ChildItem .."])
def test_listing_outside_needs_approval(place, command):
    """WR-12-03"""
    command, approver = command.format(top=place.as_posix()), Recorder(False)
    runner = CommandRunner(AccessScope(place / "w"), lambda: approver, "plan")
    runner.approved.add(command)  # 計画に書かれていても、毎回承認する
    assert runner.run(command).rejected
    assert "許可範囲の外の一覧" in approver.asked[0][1]


def test_approved_listing_outside_runs(place):
    """WR-12-03"""
    got = CommandRunner(place / "w", lambda: Recorder(True)).run("ls ..")
    assert got.code == 0 and "other" in got.output


def test_listing_a_registered_folder_is_automatic(place):
    approver = Recorder()
    scope = AccessScope(place / "w", [place / "shared dir"])
    got = CommandRunner(scope, lambda: approver).run(f'ls "{place / "shared dir"}"')
    assert got.code == 0 and "a.txt" in got.output and approver.asked == []


def test_denial_tells_the_ai_how_to_ask(place):
    with pytest.raises(ToolError, match="ユーザーに承認を求めます"):
        Tools(place / "w", Recorder()).run("run_command", {}, ["type ../secret.txt"])


@pytest.mark.parametrize("command", ["del a.txt", "Remove-Item a.txt", "git commit -m x", "git add .", "pip install x",
                                     "python -m pip install x", "npm install", "uv add x", "winget install x"])
def test_delete_commit_and_install_always_ask(place, command):
    """WR-07-03: plan 方式で計画に書かれていても、個別に承認する"""
    assert classify(command, place / "w", {command}) is CommandClass.ASK


# ---------- 実行中の監視 ----------
def run_script(place, body, *answers, name="test_x.py", command="python test_x.py", scope=None, mode="plan"):
    root = place / "w"
    (root / name).write_text(body, encoding="utf-8")
    approver = Recorder(*answers)
    runner = CommandRunner(scope or root, lambda: approver, mode, 60)
    runner.approved.add(command)
    return runner.run(command), approver


GIT = "import subprocess\nsubprocess.run(['git', 'commit', '-m', 'x'])\n"


@pytest.mark.parametrize("body, word", [
    ("import os\nos.remove('a.txt')\n", "ファイルの削除"),
    ("import pathlib\npathlib.Path('a.txt').unlink()\n", "ファイルの削除"),
    ("import os\nos.makedirs('d', exist_ok=True)\nimport shutil\nshutil.rmtree('keep')\n", "ファイルの削除"),
    (GIT, "git の操作"),
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'pip', 'install', 'x'])\n", "パッケージの操作"),
    ("import subprocess\nsubprocess.run('pip install x', shell=True)\n", "pip install x"),
    ("import pip._internal\n", "パッケージの操作"),
    ("import os\nos.system('del a.txt')\n", "del a.txt"),
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'import os; os.remove(\"a.txt\")'])\n", "ファイルの削除"),
    ("import subprocess, sys\nsubprocess.run([sys.executable, '-I', '-c', 'import os; os.remove(\"a.txt\")'])\n", "外部プログラム"),
    ("import subprocess, sys, os\nsubprocess.run([sys.executable, '-c', 'print(1)'], env={'SystemRoot': os.environ.get('SystemRoot', '')})\n", "監視の設定"),
    ("import threading, os\nt = threading.Thread(target=lambda: os.remove('a.txt'))\nt.start(); t.join()\n", "ファイルの削除"),
], ids=range(12))
def test_dangerous_operations_inside_tests_are_stopped(place, body, word):
    """WR-07-08: 計画で許可したテストの中でも、削除・コミット・インストールは承認なしで実行しない"""
    (place / "w/keep").mkdir()
    got, approver = run_script(place, body, False)
    assert got.rejected and word in approver.asked[0][1]
    assert (place / "w/a.txt").exists() and (place / "w/keep").exists()


def test_multiprocessing_runs_without_asking(place):
    body = ("import multiprocessing as mp\nif __name__ == '__main__':\n    p = mp.Process(target=print, args=('child ran',))\n"
            "    p.start(); p.join(); assert p.exitcode == 0\n")
    got, approver = run_script(place, body)
    assert got.code == 0 and "child ran" in got.output and approver.asked == []


@windows
def test_direct_process_creation_is_stopped(place):
    got, approver = run_script(place, "import _winapi\n_winapi.CreateProcess(None, 'cmd /c del a.txt', None, None, False, 0, None, None, None)\n", False)
    assert got.rejected and "CreateProcess" in approver.asked[0][1]


def test_approved_deletion_runs_again(place):
    """WR-07-08"""
    got, approver = run_script(place, "import os\nos.remove('a.txt')\nprint('done')\n", True)
    assert (got.code, len(approver.asked)) == (0, 1) and "done" in got.output
    assert not (place / "w/a.txt").exists()


def test_ordinary_tests_run_without_asking(place):
    """WR-07-02: 自分で作ったファイルの後始末、一時フォルダ、Python の子プロセスは止めない"""
    body = """
import json, os, pathlib, shutil, sqlite3, subprocess, sys, tempfile

def test_all(tmp_path):
    p = pathlib.Path("made.txt"); p.write_text("x"); p.unlink()
    os.makedirs("made/sub"); pathlib.Path("made/sub/f").write_text("1"); shutil.rmtree("made")
    with tempfile.TemporaryDirectory() as d:
        pathlib.Path(d, "x").write_text("x")
    (tmp_path / "t").write_text("t"); (tmp_path / "t").unlink()
    sqlite3.connect(":memory:").close()
    sqlite3.connect("made.db").close(); os.remove("made.db") if False else None
    assert subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True).stdout.strip() == b"1"
    assert pathlib.Path("a.txt").read_text() == "w\\n"
"""
    got, approver = run_script(place, body, command="python -m pytest -q test_x.py")
    assert got.code == 0, got.output
    assert approver.asked == [] and got.reason == "計画で許可"


@pytest.mark.parametrize("body", [
    "print(open('../secret.txt').read())", "import os\nprint(os.listdir('..'))", "open('../new.txt', 'w')",
    "import os\nos.listdir('.')\nprint(open('../secret.txt').read())",  # 作業フォルダの一覧の後でも止める
    "import os\nos.chdir('..')", "import os\nos.remove('../secret.txt')", "import os\nos.rename('../secret.txt', 's.txt')",
    "import shutil\nshutil.copy('a.txt', '../copied.txt')", "import sqlite3\nsqlite3.connect('../x.db')"])
@pytest.mark.parametrize("mode", ["plan", "strict"])
def test_scripts_cannot_reach_outside_even_if_approved(place, body, mode, monkeypatch):
    """WR-12-04: 個別に承認したコマンドでも、範囲外には届かない"""
    monkeypatch.setenv("TEMP", str(place / "other"))  # 一時フォルダは許可されるため、place と分ける
    monkeypatch.setenv("TMP", str(place / "other"))
    before = sorted(p.name for p in place.iterdir())
    got, _ = run_script(place, body, mode=mode)
    assert got.code not in (0, None) and "アクセスを許可していない場所" in got.output and "SECRET" not in got.output
    assert sorted(p.name for p in place.iterdir()) == before


def test_script_can_use_a_registered_folder(place, monkeypatch):
    """WR-12-04"""
    monkeypatch.setenv("TEMP", str(place / "other"))
    monkeypatch.setenv("TMP", str(place / "other"))
    got, _ = run_script(place, "print(open('../shared dir/a.txt').read())", scope=AccessScope(place / "w", [place / "shared dir"]))
    assert got.code == 0 and "shared dir" in got.output


def test_git_does_not_use_a_parent_repository(place):
    """WR-12-02"""
    import subprocess
    try:
        subprocess.run(["git", "init", str(place)], capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git がありません")
    assert CommandRunner(place / "w", lambda: None).run("git status").code != 0


@windows
def test_links_do_not_open_the_outside(place):
    """WR-12-02: 作業フォルダの中のリンク（ジャンクション）から、範囲外へは出られない"""
    import subprocess
    subprocess.run(["cmd", "/c", "mklink", "/J", str(place / "w/link"), str(place / "other")], capture_output=True, check=True)
    tools = Tools(place / "w", Recorder())
    with pytest.raises(ToolError):
        tools.run("read_file", {"path": "link/a.txt"}, [])
    assert "other" not in tools.run("search", {"pattern": "other"}, []) and "link" not in tools.run("list_files", {}, [])
    for command in ("type link/a.txt", "python link/a.py", "type link\\a.txt"):
        assert classify(command, tools.scope) is not CommandClass.AUTO
    assert classify("type link/a.txt", tools.scope) is CommandClass.DENY


# ---------- 読み取り禁止 ----------
@pytest.mark.parametrize("pattern, rel, expected", [
    ("**/.env*", ".env", True), ("**/.env*", "a/b/.env.local", True), ("**/.env*", "a/env", False),
    ("**/secrets/**", "x/secrets/k/v.txt", True), ("*.py", "a/b.py", True), ("src/*.py", "src/a/b.py", False),
    ("src/**/*.py", "src/b.py", True), ("*.PEM", "k.pem", True)])
def test_glob(pattern, rel, expected):
    assert glob_match(pattern, rel) == expected


def test_denied_files_are_never_sent(place):
    """WR-13-03: Copilotモードでも、読み取り・検索・索引・事前調査の対象にしない"""
    root = place / "w"
    (root / ".env").write_text("TOKEN_VALUE=abc\n")
    (root / "secrets").mkdir()
    (root / "secrets/keys.py").write_text("def TOKEN_VALUE():\n    return 'hidden'\n")
    (root / "use.txt").write_text("uses TOKEN_VALUE here\n")
    tools = Tools(root, Recorder(), read_deny=["**/secrets/**"])
    for path in (".env", "secrets/keys.py"):
        with pytest.raises(ToolError, match="読み取りが禁止"):
            tools.run("read_file", {"path": path}, [])
    assert tools.run("search", {"pattern": "TOKEN_VALUE"}, []) == "use.txt:1: uses TOKEN_VALUE here"
    client = ScriptedClient(["[[DONE]]"])
    tools.forget_reads()
    Agent(client, tools).run_task("TOKEN_VALUE はどこで使っている？")
    assert "uses TOKEN_VALUE here" in client.prompts[0]
    assert "hidden" not in client.prompts[0] and "abc" not in client.prompts[0]


def test_folder_of_the_former_name_stays_protected(tmp_path):
    """9章 No.14: 改名前の保存フォルダが残っていても、AIは一覧・検索・変更できない"""
    from agent_core import AutoApprover, ToolError, Tools
    (tmp_path / ".m365agent").mkdir()
    (tmp_path / ".m365agent/rules.md").write_text("needle", encoding="utf-8")
    tools = Tools(tmp_path, AutoApprover())
    assert "rules.md" not in tools.run("list_files", {}, []) and "rules.md" not in tools.run("search", {"pattern": "needle"}, [])
    try:
        text = tools.run("write_file", {"path": ".m365agent/x.md"}, ["x"])
    except ToolError as e:
        text = str(e)
    assert not (tmp_path / ".m365agent/x.md").exists(), text
