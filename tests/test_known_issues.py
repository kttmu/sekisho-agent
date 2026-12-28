"""設計書 2.2 の課題の再発防止。修正前のコードでは失敗する（既存のAPIだけを使う）。"""
import json
import time


from agent_core import Agent, AutoApprover, IndexedContext, Tools
from reply_parser import parse_reply
from copilot_adapter import ScriptedClient
from project_orchestrator import ProjectOrchestrator
from task_manager import TaskManager
from task_verifier import TaskVerifier


def make_plan(root, artifacts=("a.md",), verify=()):
    tm = TaskManager(root)
    tm.init_plan({"project": "p", "tasks": [{
        "id": "T01", "title": "t", "requirements": [], "depends_on": [], "artifacts": list(artifacts),
        "acceptance_criteria": ["c"], "verify": list(verify)}]}, "r.md", {})
    tm.plan["approved"] = True
    tm.save()
    return tm


def test_issue1_missing_command_does_not_pass(tmp_path):
    """WR-01-01"""
    (tmp_path / "a.md").write_text("x")
    result = TaskVerifier(tmp_path, AutoApprover()).verify(
        {"artifacts": ["a.md"], "verify": ["no_such_tool --check"]})
    assert not result["passed"]
    assert result["checks"][-1]["code"] == 127


def test_issue2_user_retry_gets_previous_feedback(tmp_path):
    """WR-01-03, WR-01-04"""
    make_plan(tmp_path, ["missing.py"])
    client = ScriptedClient([])
    orch = ProjectOrchestrator(client, Tools(tmp_path, AutoApprover()))
    orch.resume()
    assert orch.tm.tasks[0]["status"] == "blocked"
    sent = len(client.prompts)
    orch.retry()
    assert "missing.py" in client.prompts[sent].split("不合格だった内容")[1]
    assert orch.tm.tasks[0]["attempts"] == 2  # 1回目の失敗では止まらず、もう一度試す


def test_issue3_final_verification_failure_can_be_retried(tmp_path):
    """WR-01-05"""
    cmd = "python check.py"
    (tmp_path / "a.md").write_text("x")
    (tmp_path / "check.py").write_text(  # タスクの検証では合格し、次の全体検証で失敗する
        "import pathlib, sys\np = pathlib.Path('count.txt')\nn = int(p.read_text()) if p.exists() else 0\n"
        "p.write_text(str(n + 1))\nsys.exit(1 if n == 1 else 0)\n")
    make_plan(tmp_path, verify=[cmd])
    client = ScriptedClient([])
    orch = ProjectOrchestrator(client, Tools(tmp_path, AutoApprover()))
    assert "全体の検証で失敗" in orch.resume()
    assert orch.tm.plan["status"] == "verification_failed"
    assert orch.tm.tasks[0]["status"] == "failed"
    assert "検証に合格" in orch.retry()
    assert "全体検証で不合格" in client.prompts[1]


def test_issue4_multiple_reads_in_one_reply(tmp_path):
    """WR-02-01"""
    (tmp_path / "a.txt").write_text("AAA\n")
    (tmp_path / "b.txt").write_text("BBB\n")
    client = ScriptedClient(["[[ACTION read_file]]\npath: a.txt\n[[ACTION read_file]]\npath: b.txt", "[[DONE]]\nok"])
    Agent(client, Tools(tmp_path, AutoApprover())).run_task("読んで")
    assert "AAA" in client.prompts[1] and "BBB" in client.prompts[1]
    assert client.new_chats == 1


def test_issue7_greeting_adds_no_code(tmp_path):
    """WR-03-01"""
    for i in range(5):
        (tmp_path / f"mod{i}.py").write_text(f"def unrelated_{i}():\n    return {i}\n")
    text = IndexedContext(tmp_path).build("こんにちは。このツールの使い方を教えて", lambda: "BASE")
    assert text == "BASE"


def test_issue8_broken_file_does_not_disable_index(tmp_path):
    """WR-03-02"""
    (tmp_path / "good.py").write_text("def wanted():\n    return 1\n")
    (tmp_path / "broken.py").write_text("def x(:\n")
    context = IndexedContext(tmp_path)
    assert "return 1" in context.build("wanted を直して", lambda: "BASE")
    assert set(context.index.files) == {"good.py"}


def test_issue9_index_is_fast_when_nothing_changed(tmp_path):
    """WR-03-03: 関数1,000個・履歴1,000件"""
    for i in range(100):
        (tmp_path / f"m{i}.py").write_text("\n".join(f"def func_{i}_{j}(a):\n    return a\n" for j in range(10)))
    (tmp_path / ".sekisho").mkdir()
    (tmp_path / ".sekisho/log.jsonl").write_text(
        "\n".join(json.dumps({"kind": "edit_applied", "path": f"m{i % 100}.py"}) for i in range(1000)))
    context = IndexedContext(tmp_path)
    context.build("func_1_1", lambda: "")
    started = time.perf_counter()
    context.build("func_1_1", lambda: "")
    assert time.perf_counter() - started < 1.0


def test_issue10_document_with_code_block():
    """WR-04-01"""
    body = "# 手順\n\n```powershell\npy a.py\n```\n\n以上"
    event = parse_reply(f"[[ACTION write_file]]\npath: README.md\n````markdown\n{body}\n````")
    assert event["kind"] == "action" and event["blocks"] == [body]


def test_issue11_question_reaches_the_user(tmp_path):
    """WR-05-01, WR-05-02"""
    class Approver(AutoApprover):
        def ask_user(self, question, options):
            self.asked = (question, options)
            return "Shift_JIS"
    client = ScriptedClient(["[[ACTION list_files]]",
                             "[[ASK]]\nquestion: 文字コードは？\noption: UTF-8\noption: Shift_JIS", "[[DONE]]\nok"])
    approver = Approver()
    Agent(client, Tools(tmp_path, approver)).run_task("CSVを出力して")
    assert approver.asked == ("文字コードは？", ["UTF-8", "Shift_JIS"])
    assert "Shift_JIS" in client.prompts[2] and client.new_chats == 1
