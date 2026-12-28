"""開発タスクの修正・再実行・承認方式・保存データ（WR-01, WR-05-06, WR-06, WR-07, WR-11-02）"""
import json

import pytest

from agent_core import AutoApprover, Tools
from copilot_adapter import ScriptedClient
from project_orchestrator import ProjectOrchestrator
from task_manager import TaskManager

CHECK = "python check.py"


class Approver(AutoApprover):
    def __init__(self, reject=()):
        self.reject, self.commands, self.summary, self.on_ask = reject, [], "", None

    def approve_command(self, cmd, cwd):
        self.commands.append(cmd)
        return cmd not in self.reject, ""

    def approve_plan(self, plan_file, summary):
        self.summary = summary
        return True, ""

    def ask_user(self, question, options):
        return self.on_ask()


def write(path, text):
    return f"[[ACTION write_file]]\npath: {path}\n```\n{text}\n```"


def checks_for(word):
    """a.txt に word があれば合格。失敗の内容は a.txt の中身によって変わる"""
    return (f"import pathlib, sys\nt = pathlib.Path('a.txt').read_text().strip()\n"
            f"print('found ' + t)\nsys.exit(0 if t == '{word}' else 1)\n")


@pytest.fixture
def setup(tmp_path):
    def make(replies, approver=None, mode="strict", tasks=1, approved=True, **kw):
        (tmp_path / "check.py").write_text(checks_for("good"))
        tm = TaskManager(tmp_path)
        tm.init_plan({"project": "p", "tasks": [
            {"id": f"T{i:02d}", "title": "t", "requirements": [], "depends_on": [], "artifacts": ["a.txt"],
             "acceptance_criteria": ["c"], "verify": [CHECK]} for i in range(1, tasks + 1)]}, "r.md", {})
        tm.plan["approved"] = approved
        tm.save()
        events = []
        client = ScriptedClient(replies)
        orch = ProjectOrchestrator(client, Tools(tmp_path, approver or Approver(), approval_mode=mode),
                                   lambda t, **k: events.append((t, k)), **kw)
        return orch, client, events
    return make


def edit(word):
    return ["[[ACTION read_file]]\npath: a.txt",
            f"[[ACTION edit_lines]]\npath: a.txt\nstart: 1\nend: 1\n```\n{word}\n```", "[[DONE]]"]


def test_repair_in_the_same_chat(setup):
    """WR-06-01"""
    orch, client, _ = setup([write("a.txt", "bad"), "[[DONE]]", *edit("good")])
    assert "検証に合格" in orch.resume()
    task = orch.tm.tasks[0]
    assert client.new_chats == 1 and task["attempts"] == 1 and task["repair_count"] == 1
    assert "検証の結果: 不合格" in client.prompts[2] and "found bad" in client.prompts[2]


def test_repairs_are_limited_then_a_new_attempt_starts(setup):
    """WR-06-01: 毎回違う失敗なら、修正2回の後に新しいチャットへ移る"""
    orch, client, _ = setup([write("a.txt", "bad"), "[[DONE]]", *edit("b"), *edit("c"), *edit("good")])
    assert "検証に合格" in orch.resume()
    assert client.new_chats == 2 and orch.tm.tasks[0]["attempts"] == 2


def test_same_failure_ends_the_attempt_and_then_blocks(setup):
    """WR-06-02, WR-06-03"""
    orch, client, _ = setup([write("a.txt", "bad")])
    orch.resume()
    task = orch.tm.tasks[0]
    assert task["status"] == "blocked" and task["attempts"] == 2
    assert len(client.prompts) == 5  # 作成 + 完了 + 修正1回 / 新しい試行 + 修正1回


def test_attempts_are_limited(setup):
    orch, _, _ = setup([write("a.txt", "bad"), "[[DONE]]", *edit("b"), *edit("c")], max_attempts=1)
    orch.resume()
    assert orch.tm.tasks[0]["status"] == "failed"


def test_rejected_final_verification_is_paused_and_resumable(setup):
    """WR-01-06"""
    approver = Approver()
    orch, _, _ = setup([write("a.txt", "good"), "[[DONE]]"], approver)
    original = orch.verifier.verify_all

    def reject_final(tasks):
        approver.reject = (CHECK,)
        return original(tasks)
    orch.verifier.verify_all = reject_final
    assert "未実施" in orch.resume()
    assert orch.tm.plan["status"] == "paused" and orch.tm.tasks[0]["status"] == "completed"
    approver.reject, orch.verifier.verify_all = (), original
    assert "検証に合格" in orch.resume()


def test_only_related_tasks_are_reopened(tmp_path):
    """WR-01-05"""
    tm = TaskManager(tmp_path)
    tm.init_plan({"project": "p", "tasks": [
        {"id": i, "title": "t", "artifacts": ["a"], "acceptance_criteria": [], "verify": [c]}
        for i, c in (("T01", "x"), ("T02", "y"))]}, "r.md", {})
    for t in tm.tasks:
        t["status"] = "completed"
    checks = [{"name": "V3 x", "cmd": "x", "ok": True, "detail": ""}, {"name": "V3 y", "cmd": "y", "ok": False, "detail": "D"}]
    assert tm.reopen_failed(checks) == ["T02"]
    assert [t["status"] for t in tm.tasks] == ["completed", "failed"] and "D" in tm.get("T02")["last_feedback"]


@pytest.mark.parametrize("mode, listed, asked", [("plan", True, 0), ("strict", False, 2)])
def test_plan_approval_covers_only_listed_commands(setup, mode, listed, asked):
    """WR-07-02, WR-07-04"""
    approver = Approver()
    orch, _, _ = setup([write("a.txt", "good"), "[[DONE]]"], approver, mode, approved=False)
    assert "検証に合格" in orch.resume()
    assert (f"$ {CHECK}" in approver.summary) == listed
    assert approver.commands.count(CHECK) == asked
    assert not orch.tools.runner.approved  # 許可は開発の実行中だけ有効


def test_switching_to_plan_later_does_not_skip_approval(setup):
    """WR-07-04: 一覧を見せずに承認された計画のコマンドは、許可済みにしない"""
    approver = Approver()
    orch, _, _ = setup([write("a.txt", "good"), "[[DONE]]"], approver, "plan", approved=True)
    orch.resume()
    assert approver.commands.count(CHECK) == 2


def test_waiting_for_an_answer_is_visible_and_resumable(setup):
    """WR-05-06"""
    approver, seen = Approver(), []
    orch, _, _ = setup(["[[ASK]]\nquestion: Q\noption: A\noption: B"], approver)
    approver.on_ask = lambda: seen.append(orch.tm.tasks[0]["status"])  # None を返す = 中断
    assert "一時停止" in orch.resume()
    assert seen == ["awaiting_answer"] and orch.tm.tasks[0]["status"] == "ready"


def test_answer_continues_the_task(setup):
    approver = Approver()
    approver.on_ask = lambda: "B"
    orch, client, _ = setup(["[[ASK]]\nquestion: Q\noption: A\noption: B", write("a.txt", "good"), "[[DONE]]"], approver)
    assert "検証に合格" in orch.resume()
    assert "ユーザーの回答: B" in client.prompts[1]


def test_report_contains_recorded_facts(setup, tmp_path):
    """WR-06-06"""
    orch, _, _ = setup([write("a.txt", "good"), "[[DONE]]\n結論: 作成しました"])
    orch.resume()
    report = (tmp_path / ".sekisho/project/report.md").read_text(encoding="utf-8")
    assert "結論: 作成しました" in report and "変更したファイル: a.txt" in report


def test_version1_plan_can_be_resumed(setup, tmp_path):
    """WR-11-02"""
    orch, _, _ = setup([write("a.txt", "good"), "[[DONE]]"])
    path = tmp_path / ".sekisho/project/development_plan.json"
    plan = json.loads(path.read_text(encoding="utf-8"))
    plan["version"] = 1
    for t in plan["tasks"]:
        for key in ("repair_count", "last_signature"):
            t.pop(key)
        t["status"] = "in_progress"
    path.write_text(json.dumps(plan), encoding="utf-8")
    assert "検証に合格" in orch.resume()
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 2


def test_task_prompt_does_not_discourage_testing(setup):
    """WR-06-04"""
    orch, _, _ = setup([])
    orch.tm = TaskManager.load(orch.root)
    prompt = orch.build_task_prompt(orch.tm.tasks[0])
    assert "テストを実行して合格を確かめて" in prompt and "繰り返さない" not in prompt
