"""CopilotClient の claude モード。偽のCLIを使い、Claudeには接続しない"""
import json
import os
import sys
import time
from pathlib import Path

import pytest

from reply_parser import parse_reply
import copilot_client as mod
from copilot_adapter import make_agent_client


FAKE_CLI = r'''
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": not (here / "logged_out").exists()})); sys.exit(0)
prompt = sys.stdin.buffer.read().decode("utf-8")
with open(here / "calls.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "prompt": prompt, "cwd": os.getcwd()}) + "\n")
def reply(**kw):
    sys.stdout.buffer.write(json.dumps({"session_id": "s1", "is_error": False, **kw}, ensure_ascii=False).encode("utf-8"))
if prompt == "sleep":
    time.sleep(30)
elif prompt == "crash":
    sys.stderr.write("boom"); sys.exit(1)
elif prompt == "nologin":
    reply(is_error=True, result="Not logged in - Please run /login"); sys.exit(1)
elif prompt == "apierror":
    reply(is_error=True, result="bad model", api_error_status=404); sys.exit(1)
elif prompt == "action":
    reply(result="[[ACTION write_file]]\npath: a.py\n```python\nif x:\n    y = 1\n```")
else:
    reply(result="返信:" + prompt)
'''


@pytest.fixture
def cli(tmp_path):
    (tmp_path / "fake.py").write_text(FAKE_CLI, encoding="utf-8")
    if os.name == "nt":  # npm版の claude.cmd と同じ形で起動する
        p = tmp_path / "claude.cmd"
        p.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\n')
    else:
        p = tmp_path / "claude"
        p.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tmp_path}/fake.py" "$@"\n')
        p.chmod(0o755)
    return p


def calls(cli):
    return [json.loads(x) for x in (cli.parent / "calls.jsonl").read_text(encoding="utf-8").splitlines()]


def client(cli, **kw):
    return mod.CopilotClient(mode="claude", claude_path=cli, **kw)


def test_mode_selection(monkeypatch):
    monkeypatch.delenv("COPILOT_CLIENT_MODE", raising=False)
    assert mod.CopilotClient().mode == "copilot"
    monkeypatch.setenv("COPILOT_CLIENT_MODE", "claude")
    assert mod.CopilotClient().mode == "claude"
    assert mod.CopilotClient(mode="copilot").mode == "copilot"
    with pytest.raises(ValueError):
        mod.CopilotClient(mode="gpt")


def test_conversation_continues_and_resets(cli):
    with client(cli) as cp:
        r1 = cp.ask("一行目\n二行目")
        r2 = cp.ask("続き")
        r3 = cp.ask("新規", new_chat=True)
    assert r1.answer == "返信:一行目\n二行目" and r1.ok and r1.send_method == "claude"
    assert [r.new_chat_started for r in (r1, r2, r3)] == [True, False, True]
    c = calls(cli)
    assert ["--resume" in x["args"] for x in c] == [False, True, False]
    assert c[1]["args"][-2:] == ["--resume", "s1"]
    assert c[0]["cwd"] == c[1]["cwd"]


def test_cli_runs_as_text_only_chat(cli):
    with client(cli, claude_model="sonnet") as cp:
        cp.ask("/clear の説明")
    c = calls(cli)[0]
    a = c["args"]
    assert a[a.index("--tools") + 1] == ""  # ツールなし（cmd経由でも空引数が保たれる）
    assert {"--strict-mcp-config", "--safe-mode", "--restricted"} <= set(a)
    assert a[a.index("--model") + 1] == "sonnet"
    assert c["prompt"] == "\n/clear の説明"  # スラッシュコマンドとして解釈させない


def test_errors_are_mapped(cli):
    with client(cli) as cp:
        for prompt, exc in (("crash", mod.SendFailed), ("apierror", mod.SendFailed), ("nologin", mod.LoginRequired)):
            with pytest.raises(exc):
                cp.ask(prompt)
            assert not cp.history[-1].ok
        results = cp.ask_many(["crash", "ok"])
    assert [r.ok for r in results] == [False, True]
    assert "boom" in results[0].error


def test_timeout_stops_the_cli(cli):
    with client(cli, max_reply_sec=2) as cp:
        cp.login()
        t = time.monotonic()
        with pytest.raises(mod.ReplyTimeout):
            cp.ask("sleep")
        assert time.monotonic() - t < 15  # 子プロセス(30秒)の終了を待たない


def test_login_wait(cli):
    flag = cli.parent / "logged_out"
    flag.touch()
    with client(cli, login_wait_sec=0, on_login_required=lambda: None) as cp:
        with pytest.raises(mod.LoginRequired):
            cp.login()
    with client(cli, on_login_required=flag.unlink) as cp:
        assert cp.ask("hi").ok


def test_prompt_filter(cli):
    def reject(_):
        raise mod.PromptRejected("NG")
    with client(cli, prompt_filter=reject) as cp:
        with pytest.raises(mod.PromptRejected):
            cp.ask("x")
    assert not (cli.parent / "calls.jsonl").exists()


def test_set_mode_switches_backend(cli, monkeypatch):
    cp = mod.CopilotClient(mode="copilot", claude_path=cli)
    cp.set_mode("claude")
    with cp:
        assert cp.ask("a").answer == "返信:a"
        started = []
        monkeypatch.setattr(cp, "start", lambda: started.append(cp.mode))
        cp.set_mode("copilot")
        assert started == ["copilot"] and cp._claude is None and not cp._chat_open


def test_missing_cli(tmp_path):
    with pytest.raises(mod.CopilotError):
        client(tmp_path / "none").start()


def test_agent_client_returns_code_from_text(cli):
    with make_agent_client(mode="claude", claude_path=cli) as cp:
        answer, blocks = cp.ask_blocks("action", new_chat=True)
    ev = parse_reply(answer, blocks)
    assert ev["name"] == "write_file" and ev["blocks"] == ["if x:\n    y = 1"]
