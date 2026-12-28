"""送信の記録（WR-18）。鍵や番号は、すべて架空の値"""
import csv
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agent_core import Agent, AutoApprover, Tools
from copilot_adapter import ScriptedClient
from send_gate import SendDeclined, SendGate
from send_log import SendLog, main

SECRET = "S3cr3t-Value9"


class Approver(AutoApprover):
    def __init__(self, *choices):
        self.choices = choices

    def approve_send(self, findings, files, preview, chars):
        return list(self.choices)


def gate_for(root, *choices, **kw):
    client = ScriptedClient(["返信"] * 9)
    return SendGate(client, Tools(root, Approver(*choices)), **kw), client


def records(root):
    return [json.loads(x) for x in (root / ".sekisho/sends.jsonl").read_text(encoding="utf-8").splitlines()]


def test_what_is_recorded(tmp_path):
    """WR-18-01, WR-18-02: 誰が、いつ、どのファイルの何行目を送ったかを残し、本文と検出した値は残さない"""
    gate, client = gate_for(tmp_path, "mask", "keep")
    gate.ask_blocks(f"極秘計画の本文\n■ a.py\n   3: x = 1\n   4: password = '{SECRET}'\n   5: mail = 'taro.yamada@corp-mail.co.jp'")
    r, raw = records(tmp_path)[0], (tmp_path / ".sekisho/sends.jsonl").read_text(encoding="utf-8")
    sent = client.prompts[0]
    assert r["chars"] == len(sent) and r["sha256"] == hashlib.sha256(sent.encode()).hexdigest()
    assert r["at"] and r["user"] and r["root"] == str(tmp_path) and r["to"]
    assert sorted((f["kind"], f["count"], f["choice"]) for f in r["findings"]) == [("パスワードの代入", 1, "mask"), ("メールアドレス", 1, "keep")]
    for hidden in (SECRET, "corp-mail", "極秘計画", hashlib.sha256(SECRET.encode()).hexdigest()):
        assert hidden not in raw


def test_files_and_lines_from_a_real_task(tmp_path):
    """WR-18-01, WR-18-05"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    client = ScriptedClient(["[[ACTION read_file]]\npath: calc.py", "[[DONE]]\n完了"])
    tools = Tools(tmp_path, Approver())
    gate = SendGate(client, tools)
    gate.begin()
    Agent(gate, tools).run_task("こんにちは")
    assert {"path": "calc.py", "lines": "1-2"} in records(tmp_path)[1]["files"]
    assert gate.sent_summary() == "送ったファイル: calc.py（1-2行）"
    gate.begin("T-001")  # 開発タスクが変わっても、指示1回の一覧は続く
    assert gate.sent
    gate.begin()
    assert gate.sent_summary() == ""


def test_value_in_a_file_name_is_not_recorded(tmp_path):
    """WR-18-02"""
    gate, _ = gate_for(tmp_path, "keep")
    gate.ask_blocks("■ docs/taro.yamada@corp-mail.co.jp.txt\n   1: x")
    assert "corp-mail" not in (tmp_path / ".sekisho/sends.jsonl").read_text(encoding="utf-8")


def test_not_sent_when_it_cannot_be_recorded(tmp_path):
    """WR-18-04"""
    gate, client = gate_for(tmp_path)
    (tmp_path / ".sekisho/sends.jsonl").mkdir(parents=True)
    with pytest.raises(SendDeclined, match="記録を書き込めない"):
        gate.ask_blocks("x")
    assert client.prompts == []


def test_declined_send_is_not_recorded(tmp_path):
    gate, client = gate_for(tmp_path)
    gate.tools.approver.approve_send = lambda *a: None
    with pytest.raises(SendDeclined):
        gate.ask_blocks(f"password={SECRET}")
    assert not (tmp_path / ".sekisho/sends.jsonl").exists()


@pytest.mark.parametrize("damage, line", [
    (lambda x: [x[0], x[1].replace(b'"chars": 1', b'"chars": 9'), *x[2:]], 3), (lambda x: [x[0], *x[2:]], 2),
    (lambda x: [x[1], x[0], *x[2:]], 1), (lambda x: [*x[:3], b"broken"], 4)])
def test_tampering_is_found(tmp_path, damage, line):
    """WR-18-03: 書き換え、削除、入れ替え、壊れた行。プロセスを分けても、つながりは続く"""
    for text in "abcd":
        SendLog(tmp_path).append("x", text, [], [])
    log = SendLog(tmp_path)
    assert log.verify() == (4, [])
    lines = log.path.read_bytes().splitlines()
    log.path.write_bytes(b"\n".join(damage(lines)) + b"\n")
    assert any(p.startswith(f"{line}行目") for p in log.verify()[1])


def test_record_cut_in_the_middle(tmp_path):
    """WR-18-03: 途中で切れた行の後も記録を続け、切れた行は検証で示す"""
    log = SendLog(tmp_path)
    log.append("x", "a", [], [])
    with open(log.path, "ab") as f:
        f.write(b'{"at": "2026')
    assert log.verify()[1] == ["最後の行が途中で切れています"]
    log.append("x", "b", [], [])
    n, problems = log.verify()
    assert n == 3 and problems == ["2行目: 記録として読めません"]


def test_export(tmp_path, capsys):
    """WR-18-05"""
    log = SendLog(tmp_path)
    log.append("Copilot", "a", [{"path": "=src/calc.py", "lines": "1-2"}], [{"kind": "電話番号", "count": 1, "choice": "mask"}])
    log.append("Copilot", "b", [{"path": "doc.md", "lines": "3"}], [])
    out = tmp_path / "日本語.csv"

    def rows(*args):
        assert main(["export", "--root", str(tmp_path), f"--out={out}", *args]) == 0
        assert out.read_bytes().startswith(b"\xef\xbb\xbf")
        return list(csv.reader(out.open(encoding="utf-8-sig", newline="")))[1:]
    assert len(rows()) == 2 and len(rows("--file=CALC")) == 1
    assert rows("--file=calc")[0][5:7] == ["'=src/calc.py:1-2", "電話番号 1件（伏せた）"]
    today = json.loads(log.path.read_text(encoding="utf-8").splitlines()[0])["at"][:10]
    assert len(rows(f"--since={today}", f"--until={today}")) == 2 and rows("--since=2999-01-01") == rows("--until=2000-01-01") == []
    assert main(["verify", "--root", str(tmp_path)]) == 0 and "2件" in capsys.readouterr().out


def test_verify_command_result(tmp_path):
    """拡張から起動する形。問題があれば終了コード1"""
    cmd = [sys.executable, str(Path(__file__).parent.parent / "python/send_log.py"), "verify", "--root", str(tmp_path)]
    p = subprocess.run(cmd, capture_output=True, encoding="utf-8")
    assert p.returncode == 0 and "まだありません" in p.stdout
    (tmp_path / ".sekisho").mkdir()
    (tmp_path / ".sekisho/sends.jsonl").write_bytes(b"x\n")
    p = subprocess.run(cmd, capture_output=True, encoding="utf-8")
    assert p.returncode == 1 and "1行目" in p.stdout
