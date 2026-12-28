"""ProjectPlanner / TaskManager / TaskVerifier / ProjectOrchestrator のテスト（Copilotには接続しない）"""
import json, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
from agent_core import AutoApprover, Tools
from copilot_adapter import ScriptedClient
from project_planner import (PlanError, ProjectPlanner, build_index, extract_plan_json, normalize_plan,
                             parse_requirements, validate_plan)
from task_manager import TaskError, TaskManager
from task_verifier import TaskVerifier, failure_signature
from project_orchestrator import ProjectOrchestrator

REQ_MD = """# 電卓 要求仕様書

## REQ-001 足し算
2つの数の和を返す add(a, b) を提供すること。

## REQ-002 引き算
2つの数の差を返す sub(a, b) を提供すること。

## 補足
UTF-8 で保存すること（REQ-001 の例外なし）。
"""

PYTEST = "python -B -m pytest -q -p no:cacheprovider"


def plan_json(tasks, project="電卓"):
    return "```json\n" + json.dumps({"project": project, "tasks": tasks}, ensure_ascii=False) + "\n```"


T01 = {"id": "T01", "title": "足し算", "requirements": ["REQ-001"], "depends_on": [],
       "artifacts": ["calc.py", "tests/test_add.py"], "acceptance_criteria": ["add(1,2)==3"],
       "verify": [f"{PYTEST} tests/test_add.py"]}
T02 = {"id": "T02", "title": "引き算", "requirements": ["REQ-002"], "depends_on": ["T01"],
       "artifacts": ["calc.py", "tests/test_sub.py"], "acceptance_criteria": ["sub(3,1)==2"],
       "verify": [f"{PYTEST} tests/test_sub.py"]}


def wf(path, code):
    return f"[[ACTION write_file]]\npath: {path}\n```python\n{code}\n```"


class Approver(AutoApprover):
    def __init__(self, plan_answers=None):
        self.plan_answers = list(plan_answers or [(True, "")]); self.plans = []; self.cmds = []
    def approve_plan(self, plan_file, summary):
        self.plans.append((plan_file, summary)); return self.plan_answers.pop(0)
    def approve_command(self, cmd, cwd):
        self.cmds.append(cmd); return True, ""


class RequirementParseTests(unittest.TestCase):
    def test_ids_from_headings(self):
        r = parse_requirements(REQ_MD)
        self.assertEqual(list(r), ["REQ-001", "REQ-002"])
        self.assertIn("add(a, b)", r["REQ-001"])
        self.assertNotIn("sub", r["REQ-001"])  # 次の見出しで区切る
        self.assertNotIn("UTF-8", list(r))     # 本文中の参照・UTF-8 は要求扱いしない

    def test_table_and_bullets_and_custom_ids(self):
        md = "| ID | 内容 |\n|---|---|\n| Req-ANS-SYS-EVENT-4 | 顔認証中の扱い |\n- FR-12: CSVを読む\n  詳細行\n"
        r = parse_requirements(md)
        self.assertEqual(list(r), ["Req-ANS-SYS-EVENT-4", "FR-12"])
        self.assertIn("詳細行", r["FR-12"])

    def test_heading_fallback(self):
        r = parse_requirements("# T\n## 読み込み\nCSVを読む\n## 集計\n件数を数える\n")
        self.assertEqual(list(r), ["H-01", "H-02"])

    def test_index_budget(self):
        reqs = {f"REQ-{i:03d}": "x" * 100 for i in range(100)}
        text, shown = build_index(reqs, 1000)
        self.assertLess(len(shown), 100); self.assertIn("省略", text)


class PlanValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def test_valid(self):
        p = normalize_plan({"tasks": [T01, T02]})
        self.assertEqual(validate_plan(p, ["REQ-001", "REQ-002"], self.root), [])

    def test_errors(self):
        bad = [dict(T01, id="T01"), dict(T02, id="T01", depends_on=["T09"]),
               {"id": "T03", "title": "x", "requirements": ["REQ-999"], "depends_on": ["T04"],
                "artifacts": ["../evil.py"], "acceptance_criteria": [], "verify": []},
               {"id": "T04", "title": "y", "requirements": [], "depends_on": ["T03"],
                "artifacts": ["a.py"], "acceptance_criteria": ["c"], "verify": ["curl http://x"]}]
        errs = "\n".join(validate_plan(normalize_plan({"tasks": bad}), ["REQ-001", "REQ-002", "REQ-003"], self.root))
        for key in ("重複", "T09", "REQ-999", "相対パス", "完了条件", "循環依存", "実行できない", "REQ-003"):
            self.assertIn(key, errs)

    def test_code_task_needs_verify(self):
        p = normalize_plan({"tasks": [dict(T01, verify=[])]})
        self.assertTrue(any("verify" in e for e in validate_plan(p, ["REQ-001"], self.root)))

    def test_extract_from_text_when_dom_missing(self):
        self.assertEqual(len(extract_plan_json("Copilot said:\n" + plan_json([T01]))["tasks"]), 1)
        self.assertEqual(len(extract_plan_json("説明 {\"tasks\": []} 以上")["tasks"]), 0)
        with self.assertRaises(PlanError): extract_plan_json("JSONなし")

    def test_planner_fixes_invalid_plan(self):
        (self.root / "req.md").write_text(REQ_MD, encoding="utf-8")
        c = ScriptedClient([plan_json([T01]), plan_json([T01, T02])])
        pl = ProjectPlanner(c, self.root)
        plan, shown = pl.create_plan(self.root / "req.md", pl.read_requirements(self.root / "req.md"))
        self.assertEqual([t["id"] for t in plan["tasks"]], ["T01", "T02"])
        self.assertIn("REQ-002", c.prompts[1])  # 不備（未網羅）を伝えて作り直させた
        self.assertEqual(c.new_chats, 1)

    def test_planner_gives_up(self):
        (self.root / "req.md").write_text(REQ_MD, encoding="utf-8")
        pl = ProjectPlanner(ScriptedClient(["だめ"] * 5), self.root, max_retries=1)
        with self.assertRaises(PlanError):
            pl.create_plan(self.root / "req.md", pl.read_requirements(self.root / "req.md"))


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.tm = TaskManager(self.root)
        self.tm.init_plan(normalize_plan({"tasks": [T01, T02]}), "req.md", {"REQ-001": "a", "REQ-002": "b"})
    def tearDown(self): self.tmp.cleanup()

    def test_order_and_dependencies(self):
        self.assertEqual(self.tm.next_task()["id"], "T01")
        self.assertEqual(self.tm.get("T02")["status"], "pending")

    def test_completed_requires_verification(self):
        self.tm.start("T01"); self.tm.update("T01", "verifying")
        with self.assertRaises(TaskError): self.tm.update("T01", "completed")
        self.tm.record_verification("T01", {"passed": True})
        self.tm.update("T01", "completed")
        self.assertEqual(self.tm.next_task()["id"], "T02")

    def test_invalid_transition(self):
        with self.assertRaises(TaskError): self.tm.update("T02", "verifying")

    def test_persist_and_recover(self):
        self.tm.start("T01")
        tm2 = TaskManager.load(self.root)
        self.assertEqual(tm2.get("T01")["status"], "in_progress")
        self.assertEqual(tm2.recover(), ["T01"])
        self.assertEqual(TaskManager.load(self.root).get("T01")["status"], "ready")
        self.assertEqual(TaskManager.load(self.root).get("T01")["attempts"], 1)

    def test_retry_resets_attempts(self):
        self.tm.start("T01"); self.tm.update("T01", "failed")
        self.assertEqual(self.tm.retry(), ["T01"])
        self.assertEqual(self.tm.get("T01")["attempts"], 0)


class VerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.v = TaskVerifier(self.root, AutoApprover())
    def tearDown(self): self.tmp.cleanup()

    def test_missing_artifacts(self):
        r = self.v.verify(normalize_plan({"tasks": [T01]})["tasks"][0])
        self.assertFalse(r["passed"]); self.assertIn("未作成", r["feedback"])

    def test_syntax_and_commands(self):
        (self.root / "tests").mkdir()
        (self.root / "calc.py").write_text("def add(a, b):\nreturn a + b\n")
        (self.root / "tests/test_add.py").write_text("# REQ-001\nfrom calc import add\ndef test_add():\n    assert add(1, 2) == 3\n")
        task = dict(normalize_plan({"tasks": [T01]})["tasks"][0], requirement_ids=["REQ-001"])
        r = self.v.verify(task)
        self.assertFalse(r["passed"]); self.assertIn("V2", r["feedback"])
        (self.root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        r = self.v.verify(task)
        self.assertFalse(r["passed"]); self.assertIn("終了コード: 1", r["feedback"])
        (self.root / "calc.py").write_text("def add(a, b):\n    return a + b\n")
        r = self.v.verify(task)
        self.assertTrue(r["passed"]); self.assertEqual(r["level"], "V3"); self.assertEqual(r["warnings"], [])

    def test_signature_ignores_numbers(self):
        self.assertEqual(failure_signature("failed in 0.12s line 3"), failure_signature("failed in 0.50s line 9"))
        self.assertNotEqual(failure_signature("AssertionError"), failure_signature("ImportError"))


ADD_BAD = "def add(a, b):\n    return a - b"
ADD_TEST = "# REQ-001\nimport sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))\nfrom calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3"
SUB_TEST = "# REQ-002\nimport sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))\nfrom calc import sub\n\n\ndef test_sub():\n    assert sub(3, 1) == 2"


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        (self.root / "req.md").write_text(REQ_MD, encoding="utf-8")
        self.events = []
    def tearDown(self): self.tmp.cleanup()

    def make(self, replies, approver=None, cancelled=lambda: False, **kw):
        self.client = ScriptedClient(replies)
        self.ap = approver or Approver()
        tools = Tools(self.root, self.ap)
        return ProjectOrchestrator(self.client, tools, lambda t, **k: self.events.append((t, k)),
                                   cancelled=cancelled, **kw)

    def test_end_to_end_with_retry_and_revision(self):
        def expect_feedback(prompt):
            self.assertIn("前回の検証で不合格", prompt)
            self.assertIn("assert", prompt)
            return "[[ACTION read_file]]\npath: calc.py"
        replies = [
            plan_json([dict(T01, requirements=["REQ-001", "REQ-002"])]),  # 計画1（ユーザーが修正依頼）
            plan_json([T01, T02]),                                          # 計画2（承認）
            # T01 1回目: バグ入り
            wf("calc.py", ADD_BAD), wf("tests/test_add.py", ADD_TEST), "[[DONE]]\n作りました",
            # T01 2回目: 前回の不合格内容を受けて修正
            expect_feedback,
            "[[ACTION edit_lines]]\npath: calc.py\nstart: 2\nend: 2\n```python\n    return a + b\n```",
            f"[[ACTION run_command]]\n```\n{PYTEST} tests/test_add.py\n```", "[[DONE]]\n直しました",
            # T02
            "[[ACTION read_file]]\npath: calc.py",
            "[[ACTION edit_lines]]\npath: calc.py\nstart: 3\nend: 2\n```python\n\n\ndef sub(a, b):\n    return a - b\n```",
            wf("tests/test_sub.py", SUB_TEST), "[[DONE]]\n引き算を追加",
        ]
        orch = self.make(replies, Approver([(False, "タスクを要求ごとに分けて"), (True, "")]),
                         max_repairs=0)  # WR-06-01 の同じチャットでの修正を使わず、新しい試行での再実行を確認する
        out = orch.start("req.md")
        self.assertIn("全2タスクが検証に合格", out, msg=out)
        self.assertIn("タスクを要求ごとに分けて", self.client.prompts[1])
        tm = TaskManager.load(self.root)
        self.assertEqual([t["status"] for t in tm.tasks], ["completed", "completed"])
        self.assertEqual(tm.get("T01")["attempts"], 2)
        self.assertEqual(tm.plan["status"], "completed")
        self.assertTrue(tm.plan["final_verification"]["passed"])
        report = (self.root / ".sekisho/project/report.md").read_text(encoding="utf-8")
        self.assertIn("| REQ-001 | T01 | 完了 |", report)
        self.assertTrue((self.root / ".sekisho/project/plan.md").is_file())
        # タスクごとに新しいチャット: 計画1回 + 計画修正1回 + T01×2 + T02 = 5
        self.assertEqual(self.client.new_chats, 5)
        t2_prompt = [p for p in self.client.prompts if "【開発タスク T02" in p][0]
        self.assertIn("[REQ-002]", t2_prompt); self.assertNotIn("[REQ-001]", t2_prompt)
        self.assertIn("T01 足し算: calc.py", t2_prompt)
        self.assertTrue(any(t == "progress" for t, _ in self.events))
        self.assertIn(f"{PYTEST} tests/test_add.py", self.ap.cmds)  # 検証コマンドも毎回承認

    def test_same_failure_twice_blocks(self):
        replies = [plan_json([T01, T02]),
                   wf("calc.py", ADD_BAD), wf("tests/test_add.py", ADD_TEST), "[[DONE]]",
                   "[[DONE]]\n直したつもり"]
        out = self.make(replies).start("req.md")
        tm = TaskManager.load(self.root)
        self.assertEqual(tm.get("T01")["status"], "blocked")
        self.assertEqual(tm.get("T02")["status"], "pending")
        self.assertIn("進められないタスク", out)
        self.assertEqual(tm.plan["status"], "blocked")

    def test_plan_rejected(self):
        out = self.make([plan_json([T01, T02])], Approver([(False, "")])).start("req.md")
        self.assertIn("中止", out)
        self.assertEqual(TaskManager.load(self.root).plan["status"], "cancelled")

    def test_pause_and_resume(self):
        flag = {"stop": False}
        def stop_now(prompt):
            flag["stop"] = True
            return wf("calc.py", "def add(a, b):\n    return a + b")
        orch = self.make([plan_json([T01, T02]), stop_now], cancelled=lambda: flag["stop"])
        self.assertIn("一時停止", orch.start("req.md"))
        tm = TaskManager.load(self.root)
        self.assertEqual(tm.get("T01")["status"], "ready"); self.assertEqual(tm.plan["status"], "paused")
        flag["stop"] = False
        orch2 = self.make([
            "[[ACTION read_file]]\npath: calc.py", wf("tests/test_add.py", ADD_TEST), "[[DONE]]",
            "[[ACTION read_file]]\npath: calc.py",
            "[[ACTION edit_lines]]\npath: calc.py\nstart: 3\nend: 2\n```python\n\n\ndef sub(a, b):\n    return a - b\n```",
            wf("tests/test_sub.py", SUB_TEST), "[[DONE]]"])
        self.assertIn("全2タスクが検証に合格", orch2.resume())

    def test_retry_after_failure(self):
        replies = [plan_json([T01, T02])] + [wf("tests/test_add.py", ADD_TEST), "[[DONE]]"]
        orch = self.make(replies, max_attempts=1)
        orch.start("req.md")
        self.assertEqual(TaskManager.load(self.root).get("T01")["status"], "failed")
        orch3 = self.make([wf("calc.py", "def add(a, b):\n    return a + b"), "[[DONE]]",
                           "[[ACTION read_file]]\npath: calc.py",
                           "[[ACTION edit_lines]]\npath: calc.py\nstart: 3\nend: 2\n```python\n\n\ndef sub(a, b):\n    return a - b\n```",
                           wf("tests/test_sub.py", SUB_TEST), "[[DONE]]"])
        self.assertIn("全2タスクが検証に合格", orch3.retry())

    def test_status_text(self):
        orch = self.make([])
        self.assertIn("まだありません", orch.status())


if __name__ == "__main__":
    unittest.main()
