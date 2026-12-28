"""Claudeモードの読み取り専用ツール（WR-10）。偽のCLIを使い、Claudeには接続しない"""
import time

import pytest

from agent_core import AutoApprover, ToolError, Tools
from copilot_adapter import connect_native_reads, make_agent_client, shown_lines
from test_claude_mode import calls, cli, mod  # noqa: F401  （cli はフィクスチャ）

STREAM_CLI = r'''
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True})); sys.exit(0)
prompt = sys.stdin.buffer.read().decode("utf-8")
with open(here / "calls.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd()}) + "\n")
def out(o):
    sys.stdout.buffer.write((json.dumps(o, ensure_ascii=False) + "\n").encode("utf-8")); sys.stdout.flush()
def tool(i, name, inp, result, err=False):
    out({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": result, "is_error": err}]}})
if prompt == "crash":
    sys.stderr.write("boom"); sys.exit(1)
out({"type": "system", "subtype": "init"})
if prompt == "sleep":
    time.sleep(30)
tool("1", "Read", {"file_path": str(Path("calc.py").resolve())}, [{"type": "text", "text": "     1\tdef add(a, b):\n     2\t    return a - b\n"}])
out({"type": "system", "subtype": "permission_denied", "message": "Denied: file is outside"})  # 実際のCLIは文字列を入れることがある
out({"type": "user", "message": {"content": ["text"]}})
out("unexpected")
tool("2", "Read", {"file_path": "C:/secret.txt"}, "denied", True)
if prompt == "nologin":
    out({"type": "result", "is_error": True, "result": "Not logged in - Please run /login"}); sys.exit(1)
out({"type": "result", "is_error": False, "session_id": "s1", "result": "[[DONE]]\n調べました"})
'''


@pytest.fixture
def work(cli, tmp_path):  # noqa: F811
    (tmp_path / "fake.py").write_text(STREAM_CLI, encoding="utf-8")
    root = tmp_path / "work"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    return root


def connect(cli, work, **kw):  # noqa: F811
    client = make_agent_client(mode="claude", claude_path=cli, read_dir=work, **kw)
    tools, events = Tools(work, AutoApprover()), []
    connect_native_reads(client, tools, lambda t, **k: events.append((t, k)))
    return client, tools, events


def test_cli_gets_only_read_tools(cli, work):  # noqa: F811
    """WR-10-01, WR-10-02, WR-10-03"""
    client, _, _ = connect(cli, work, read_deny=["**/secrets/**"])
    with client:
        client.ask_blocks("a")
        client.ask_blocks("b")
    first, second = calls(cli)
    args = first["args"]
    assert args[args.index("--tools") + 1] == "Read,Grep,Glob"
    i = args.index("--disallowedTools")
    assert args[i + 1:i + 3] == ["Read(**/.env*)", "Read(**/secrets/**)"] and args[i + 3].startswith("--")
    assert "--restricted" in args and args[args.index("--permission-prompts") + 1] == "none"
    assert first["cwd"] == str(work) and second["args"][-2:] == ["--resume", "s1"]


def test_read_lines_become_editable_and_visible(cli, work):  # noqa: F811
    """WR-10-04, WR-10-05"""
    client, tools, events = connect(cli, work)
    with client:
        assert client.ask_blocks("a")[0] == "[[DONE]]\n調べました"
    assert "書き込み完了" in tools.edit_lines({"path": "calc.py", "start": "2", "end": "2"}, ["    return a + b"])
    steps = [k for t, k in events if t == "step"]
    assert [s["name"] for s in steps] == ["Read", "Read"] and "拒否" in steps[1]["params"]["結果"]


def test_registered_folder_is_passed_to_the_cli(cli, work, tmp_path):  # noqa: F811
    """WR-12-06"""
    (tmp_path / "shared dir").mkdir()
    client, _, _ = connect(cli, work, read_extra=[tmp_path / "shared dir"])
    with client:
        client.ask_blocks("a")
    args = calls(cli)[0]["args"]
    assert args[args.index("--add-dir") + 1] == str(tmp_path / "shared dir")
    for bad in ("relative", str(tmp_path) + "&calc"):
        with pytest.raises(mod.CopilotError):
            make_agent_client(mode="claude", claude_path=cli, read_dir=work, read_extra=[bad]).start()


def test_disabled_native_read_keeps_text_only_mode(cli, work):  # noqa: F811
    """WR-10-06"""
    client = make_agent_client(mode="claude", claude_path=cli)
    assert not client.native_read
    with client:
        assert client._claude.cwd != work
    assert not make_agent_client(mode="copilot", read_dir=work).native_read


def test_errors_in_stream_mode(cli, work):  # noqa: F811
    client, _, _ = connect(cli, work)
    with client:
        with pytest.raises(mod.SendFailed, match="boom"):
            client.ask("crash")
        with pytest.raises(mod.LoginRequired):
            client.ask("nologin")
        client.max_reply_sec = 2
        client._chat_open = True
        started = time.monotonic()
        with pytest.raises(mod.ReplyTimeout):
            client.ask("sleep")
        assert time.monotonic() - started < 15


@pytest.mark.parametrize("pattern", ['a" --tools Bash', "a&calc", "%PATH%", "", "a)"])
def test_unsafe_deny_pattern_is_refused(cli, work, pattern):  # noqa: F811
    client, _, _ = connect(cli, work, read_deny=[pattern])
    with pytest.raises(mod.CopilotError):
        client.start()


def event(name, output, **inp):
    return {"name": name, "input": inp, "ok": True, "output": output}


def test_grep_lines(work):
    """WR-10-04"""
    got = shown_lines(event("Grep", "calc.py:1:def add(a, b):\ncalc.py-2-    return a - b\n--\n../x.py:1:no"), work)
    assert got == {work / "calc.py": {1: "def add(a, b):", 2: "    return a - b"}}


def test_unidentified_or_truncated_lines_stay_unread(work):
    """WR-10-04: 内容が実際の行と一致しなければ既読にしない"""
    tools = Tools(work, AutoApprover())
    tools.mark_seen(work / "calc.py", {1: "def add(a, b):", 2: "    return a... [truncated]", 99: "x"})
    assert tools._seen[work / "calc.py"][1] == {1}
    assert shown_lines(event("Grep", "calc.py"), work) == {}
    assert shown_lines(event("Read", "no numbers", file_path="calc.py"), work) == {}
    with pytest.raises(ToolError):
        tools.edit_lines({"path": "calc.py", "start": "2", "end": "2"}, ["x"])
