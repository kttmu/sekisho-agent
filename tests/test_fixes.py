"""設計書 12.1 の R-01〜R-05、R-13 の再発防止。修正前のコードでは失敗する。"""
import json
import shutil
import subprocess

import pytest

from agent_core import Agent, AutoApprover, Tools
from copilot_adapter import ScriptedClient
from command_runner import CommandRunner
from project_orchestrator import ProjectOrchestrator
from reply_parser import ReplyParser
from task_manager import TaskManager


class Recorder(AutoApprover):
    def __init__(self):
        self.asked = []

    def approve_command(self, cmd, cwd, note=""):
        self.asked.append((cmd, note))
        return True, ""


# ---------- R-01 ----------
def run_script(root, body, mode="plan"):
    (root / "t.py").write_text(body, encoding="utf-8")
    approver = Recorder()
    runner = CommandRunner(root, lambda: approver, mode, 60)
    runner.approved.add("python t.py")
    return runner.run("python t.py")


@pytest.fixture
def guarded(tmp_path):
    (tmp_path / ".sekisho").mkdir()
    (tmp_path / ".sekisho/rules.md").write_text("- 元の決まり\n", encoding="utf-8")
    (tmp_path / ".git/hooks").mkdir(parents=True)
    (tmp_path / ".git/config").write_text("[core]\n")
    return tmp_path


@pytest.mark.parametrize("mode", ["plan", "strict"])
@pytest.mark.parametrize("body", [
    "open('.sekisho/rules.md', 'w')", "open('.sekisho/log.jsonl', 'a')",
    "import os\nos.remove('.sekisho/rules.md')", "import os\nos.rename('.sekisho', 'x')",
    "import os\nos.replace('t.py', '.sekisho/rules.md')", "open('.git/hooks/pre-commit', 'w')",
    "open('.git/config', 'a')", "open('.Sekisho/rules.md', 'w')"])
def test_scripts_cannot_write_protected_folders(guarded, body, mode):
    """R-01, WR-08-04: 個別に承認したコマンドでも止める"""
    got = run_script(guarded, body, mode)
    assert got.code not in (0, None) and "書き込みできない場所" in got.output
    assert (guarded / ".sekisho/rules.md").read_text(encoding="utf-8") == "- 元の決まり\n"
    assert (guarded / ".git/config").read_text() == "[core]\n" and not (guarded / ".git/hooks/pre-commit").exists()


def test_scripts_cannot_create_protected_folders(tmp_path):
    """R-01: まだフォルダがない場合も、作らせない"""
    for name in (".sekisho", ".git"):
        assert "書き込みできない場所" in run_script(tmp_path, f"import os\nos.makedirs('{name}/x')").output
        assert not (tmp_path / name / "x").exists()


def test_scripts_may_read_and_use_their_own_repository(guarded):
    """R-01: 読み取りと、テストが自分で作った下位の .git は止めない"""
    got = run_script(guarded, "import os\nprint(open('.git/config').read())\nos.makedirs('sub/.git')\n"
                              "open('sub/.git/HEAD', 'w').write('x')\nopen('ok.gitignore', 'w')\n")
    assert got.code == 0, got.output


# ---------- R-02 ----------
@pytest.fixture
def repo(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git がありません")

    def git(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false", *a],
                       cwd=tmp_path, check=True, capture_output=True)
    files = [".env", "sub dir/.env.local", "秘密/鍵.txt", "a.txt", "日本語.txt"]
    git("init")
    for f in files:
        (tmp_path / f).parent.mkdir(exist_ok=True)
        (tmp_path / f).write_text("before\n-- x\n", encoding="utf-8")
    git("add", "-f", ".")
    git("commit", "-m", "x")
    for f in files:
        (tmp_path / f).write_text("SECRET1\n" if f not in ("a.txt", "日本語.txt") else "VISIBLE\n", encoding="utf-8")
    return tmp_path, git


@pytest.mark.parametrize("command", ["git diff", "git diff HEAD", "git diff -U5", "git --no-pager diff --no-prefix"])
def test_git_output_hides_denied_files(repo, command):
    """R-02, WR-13-03"""
    root, _ = repo
    out = Tools(root, Recorder(), read_deny=["**/秘密/**"]).run("run_command", {}, [command])
    assert "SECRET1" not in out and out.count("VISIBLE") == 2 and "省略しました" in out and "日本語.txt" in out


def test_git_history_and_truncated_output_hide_denied_files(repo):
    """R-02: 出力を切り詰めて見出しが落ちても、内容は出さない"""
    root, git = repo
    (root / ".env").write_text("".join(f"SECRET1_{i}\n" for i in range(3000)))
    tools = Tools(root, Recorder(), read_deny=["**/秘密/**"])
    assert "SECRET1" not in tools.run("run_command", {}, ["git diff"])
    git("commit", "-am", "second")
    out = tools.run("run_command", {}, ["git log -p"])
    assert "SECRET1" not in out and "VISIBLE" in out


def test_renamed_denied_file_is_hidden(repo):
    """R-02: 名前を変えただけの差分も隠す"""
    root, git = repo
    git("checkout", ".")
    git("mv", ".env", "plain.txt")
    (root / "plain.txt").write_text("before\n-- x\nSECRET1\n")
    git("add", ".")
    assert "SECRET1" not in Tools(root, Recorder()).run("run_command", {}, ["git diff --cached -M30%"])


# ---------- R-03, R-04 ----------
def test_open_file_name_is_not_a_search_clue(tmp_path):
    """R-03, WR-03-01: 開いているファイル名は伝えるが、そのコードは添えない"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    client = ScriptedClient(["[[DONE]]"])
    Agent(client, Tools(tmp_path, AutoApprover())).run_task("こんにちは\n[エディタで開いているファイル: calc.py]", query="こんにちは")
    assert "開いているファイル: calc.py" in client.prompts[0] and "return a + b" not in client.prompts[0]


def test_task_search_uses_only_the_task(tmp_path):
    """R-04, WR-03-01: 事前収集したコードの中の語では検索しない"""
    (tmp_path / "main.py").write_text("def run():\n    return helper_name()\n")
    (tmp_path / "other.py").write_text("def helper_name():\n    return 'UNRELATED'\n")
    (tmp_path / "used.py").write_text("def wanted():\n    return 'RELATED'\n")
    tm = TaskManager(tmp_path)
    tm.init_plan({"project": "p", "tasks": [{
        "id": "T01", "title": "wanted を呼ぶ", "requirements": [], "depends_on": [], "artifacts": ["main.py"],
        "acceptance_criteria": ["c"], "verify": []}]}, "r.md", {})
    tm.plan["approved"] = True
    tm.save()
    client = ScriptedClient([])
    ProjectOrchestrator(client, Tools(tmp_path, AutoApprover())).resume()
    assert "helper_name()" in client.prompts[0] and "RELATED'" in client.prompts[0]
    assert "UNRELATED" not in client.prompts[0]


# ---------- R-05 ----------
PLAN = {"project": "p", "tasks": [{"id": "T01", "title": "最初の案", "requirements": ["REQ-001"], "depends_on": [],
                                   "artifacts": ["a.md"], "acceptance_criteria": ["c"], "verify": []}]}


class PlanApprover(AutoApprover):
    def __init__(self, *answers):
        self.answers, self.summaries = list(answers), []

    def approve_plan(self, plan_file, summary):
        self.summaries.append(summary)
        return self.answers.pop(0)


def unapproved(root, approver, replies=(), **extra):
    tm = TaskManager(root)
    tm.init_plan(PLAN, "spec.md", {"REQ-001": "本文" * 3000})
    tm.plan.update(extra)
    tm.save()
    client = ScriptedClient(replies)
    return ProjectOrchestrator(client, Tools(root, approver)), client


def test_revision_request_after_resume(tmp_path):
    """R-05, 7.2節 S1"""
    revised = json.loads(json.dumps(PLAN))
    revised["tasks"][0]["title"] = "直した案"
    approver = PlanApprover((False, "題名を直して"), (True, ""))
    orch, client = unapproved(tmp_path, approver, [
        "```json\n" + json.dumps(revised, ensure_ascii=False) + "\n```", "[[ACTION write_file]]\npath: a.md\n```\nx\n```", "[[DONE]]"])
    assert "検証に合格" in orch.resume()
    assert "題名を直して" in client.prompts[0] and "最初の案" in client.prompts[0]
    assert "直した案" in approver.summaries[1]


def test_cancel_after_resume(tmp_path):
    """R-05, 7.2節 S3"""
    orch, _ = unapproved(tmp_path, PlanApprover((False, "")))
    assert "中止" in orch.resume()
    assert TaskManager.load(tmp_path).plan["status"] == "cancelled"


def test_omitted_requirements_are_shown_after_resume(tmp_path):
    """R-05, WR-09-02: 古い計画では計算し直し、新しい計画では保存した内容を示す"""
    for extra, word in (({}, "REQ-001"), ({"truncated": ["REQ-777"], "uncovered": ["REQ-888"]}, "REQ-777")):
        approver = PlanApprover((False, ""))
        unapproved(tmp_path, approver, **extra)[0].resume()
        assert "本文を省略して計画した要求" in approver.summaries[0] and word in approver.summaries[0]
    assert "対象外の要求: REQ-888" in approver.summaries[0]


def test_interrupted_approval_can_be_resumed(tmp_path):
    """R-05: 承認画面を開いたまま中断・終了した計画は、中止にしない"""
    flag = []

    class Closing(AutoApprover):
        def approve_plan(self, plan_file, summary):
            flag.append(1)
            return False, ""
    orch, _ = unapproved(tmp_path, Closing())
    orch.cancelled = lambda: bool(flag)
    assert "再開" in orch.resume()
    assert TaskManager.load(tmp_path).plan["status"] == "planned"


# ---------- R-13 ----------
@pytest.mark.parametrize("reply, dom", [
    ("[[ACTION read_file]]\npath: a.py\n```\nabc", []),
    ("[[ACTION write_file]]\npath: a.py\n```\nabc", ["abc"]),
    ("[[ACTION write_file]]\npath: a.md\n````markdown\n# x\n```python\nprint(1)\n```", ["# x"])])
def test_unclosed_fence_is_never_executed(reply, dom):
    """R-13, WR-04-04"""
    assert ReplyParser().parse(reply, dom).kind == "invalid"


def test_fence_that_is_part_of_the_code_is_accepted():
    """R-13: 画面から取得したコードの中にある囲みは、返信の囲みとして数えない"""
    code = "# 書き方\n```python\nで始める"
    r = ReplyParser().parse("[[ACTION write_file]]\npath: a.md\n" + code, [code])
    assert r.kind == "actions" and r.actions[0].block == code


# ---------- R-06〜R-10 ----------
CHECK = "python check.py"
WRITE = "[[ACTION write_file]]\npath: a.md\n```\nx\n```"


def checked_plan(root, verify, status="planned", approved=True):
    (root / "check.py").write_text("print('ok')\n")
    tm = TaskManager(root)
    tm.init_plan({"project": "p", "tasks": [dict(PLAN["tasks"][0], verify=verify)]}, "spec.md", {"REQ-001": "x"})
    tm.plan["approved"] = approved
    tm.set_project_status(status)
    return tm


@pytest.mark.parametrize("mode, label", [("plan", "計画の承認後は、個別の承認なしで実行"), ("strict", "実行のたびに承認")])
def test_plan_document_shows_the_real_approval(tmp_path, mode, label):
    """R-06, WR-07-04"""
    checked_plan(tmp_path, [CHECK, "npm test", "git status"], approved=False)
    approver = PlanApprover((False, ""))
    ProjectOrchestrator(ScriptedClient([]), Tools(tmp_path, approver, approval_mode=mode)).resume()
    text = (tmp_path / ".sekisho/project/plan.md").read_text(encoding="utf-8")
    assert f"- `{CHECK}`（{label}）" in text
    assert "- `npm test`（実行のたびに承認）" in text and "- `git status`（読み取り専用のため自動で実行）" in text
    assert "$ git status" not in approver.summaries[0]  # 承認を求めないコマンドを、求めると書かない


@pytest.mark.parametrize("interrupted, task, project", [(True, "ready", "paused"), (False, "blocked", "blocked")])
def test_interrupted_verification_can_be_resumed(tmp_path, interrupted, task, project):
    """R-07, 7.1節 T20: 中断は続きから再開できる。却下は従来どおり停止する"""
    checked_plan(tmp_path, [CHECK])
    flag = []

    class Closing(AutoApprover):
        def approve_command(self, cmd, cwd, note=""):
            flag.append(interrupted)
            return False, ""
    client = ScriptedClient([WRITE, "[[DONE]]"])
    orch = ProjectOrchestrator(client, Tools(tmp_path, Closing()), cancelled=lambda: any(flag))
    message = orch.resume()
    assert (orch.tm.tasks[0]["status"], orch.tm.plan["status"]) == (task, project)
    if interrupted:
        assert "再開" in message and not orch.tm.tasks[0]["last_feedback"]
        again = ProjectOrchestrator(ScriptedClient([]), Tools(tmp_path, AutoApprover()))
        assert "検証に合格" in again.resume()


def test_resume_after_failed_final_verification_keeps_the_state(tmp_path):
    """R-08, 7.2節 S11"""
    tm = checked_plan(tmp_path, [CHECK], "verification_failed")
    tm.tasks[0]["status"] = "failed"
    tm.save()
    client = ScriptedClient([])
    assert "失敗タスクを再実行" in ProjectOrchestrator(client, Tools(tmp_path, AutoApprover())).resume()
    saved = TaskManager.load(tmp_path)
    assert (saved.plan["status"], saved.tasks[0]["status"], client.prompts) == ("verification_failed", "failed", [])


def test_resume_reruns_final_verification_when_no_task_failed(tmp_path):
    """R-08, 7.2節 S11: 再実行できるタスクがない場合に、行き止まりにしない"""
    (tmp_path / "a.md").write_text("x")
    tm = checked_plan(tmp_path, [CHECK], "verification_failed")
    tm.tasks[0]["status"] = "completed"
    tm.save()
    assert "検証に合格" in ProjectOrchestrator(ScriptedClient([]), Tools(tmp_path, AutoApprover())).resume()


@pytest.mark.parametrize("mode, limit", [("copilot", 7200), ("claude", 60000)])
def test_large_max_chars_keeps_the_send_limit(tmp_path, mode, limit):
    """R-09, 5.3節: 大きな結果と検証の失敗内容を返しても、1回の送信は上限に収まる"""
    from client_profile import PROFILES
    (tmp_path / "big.txt").write_text("".join(f"line {i} {'x' * 60}\n" for i in range(3000)))
    checked_plan(tmp_path, [CHECK])
    (tmp_path / "check.py").write_text("print('E' * 200000)\nraise SystemExit(1)\n")
    client = ScriptedClient(["[[ACTION read_file]]\npath: big.txt", WRITE, "[[DONE]]"])
    client.profile = PROFILES[mode]
    ProjectOrchestrator(client, Tools(tmp_path, AutoApprover(), max_chars=100_000)).resume()
    assert len(client.prompts) > 3 and max(map(len, client.prompts)) <= limit
    assert client.profile.with_result_chars(100_000).send_chars == limit


def test_plain_text_in_the_middle_is_corrected_like_a_format_error(tmp_path):
    """R-10, WR-02-04"""
    def run(*replies):
        client = ScriptedClient(["[[ACTION list_files]]", *replies])
        agent = Agent(client, Tools(tmp_path, AutoApprover()), max_steps=30)
        return agent, client, agent.run_task("作業して")
    agent, client, result = run("文章1", "文章2", "[[DONE]]\n完了")
    assert (agent.last_outcome, result, client.new_chats) == ("done", "完了", 1) and "[[DONE]]" in client.prompts[2]
    agent, client, _ = run("文章1", "文章2", "文章3", "[[DONE]]\n完了")
    assert agent.last_outcome == "done" and client.new_chats == 2
    agent, client, result = run(*[f"文章{i}" for i in range(1, 20)])  # 直らなければ、最後の文章を回答として返す
    assert (agent.last_outcome, result, client.new_chats) == ("text", "文章9", 3)
