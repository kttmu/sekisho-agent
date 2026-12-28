"""server.py を実際に起動し、JSON Lines で通常タスクと開発プロジェクトの承認フローを通す"""
import json, subprocess, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_project import REQ_MD, T01, T02, plan_json, wf, ADD_TEST, SUB_TEST

SRV = Path(__file__).resolve().parent.parent / "python" / "server.py"


class ServerStdioTests(unittest.TestCase):
    def run_server(self, root, script):
        sp = Path(root) / ".script.json"
        sp.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
        p = subprocess.Popen([sys.executable, "-u", str(SRV), "--root", str(root), "--fake", str(sp)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        rd = lambda: json.loads(p.stdout.readline().decode("utf-8"))
        def wr(o):
            p.stdin.write((json.dumps(o, ensure_ascii=False) + "\n").encode("utf-8")); p.stdin.flush()
        return p, rd, wr

    def test_task_protocol(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root / "a.py").write_text("x = 1\n")
            p, rd, wr = self.run_server(root, [
                "[[ACTION read_file]]\npath: a.py",
                "[[ACTION edit_lines]]\npath: a.py\nstart: 1\nend: 1\n```python\nx = 2\n```",
                "[[ACTION run_command]]\n```\necho ok\n```", "[[DONE]]\n完了"])
            self.assertEqual(rd()["type"], "ready")
            wr({"type": "task", "text": "x を 2 にして"})
            while True:
                m = rd()
                if m["type"] == "approval":
                    if m["kind"] == "edit":
                        self.assertEqual((root / "a.py").read_text(), "x = 1\n")
                        wr({"type": "approval_result", "id": m["id"], "approved": True})
                    else:
                        wr({"type": "approval_result", "id": m["id"], "approved": False})
                if m["type"] == "result":
                    self.assertTrue(m["text"].startswith("完了"))
                    self.assertIn("変更したファイル: a.py", m["text"]); break  # WR-06-06
            self.assertEqual((root / "a.py").read_text(), "x = 2\n")
            wr({"type": "shutdown"}); p.wait(timeout=10); self.assertEqual(p.returncode, 0)
            p.stdin.close(); p.stdout.close(); p.stderr.close()

    def test_question_rejection_and_rules_protocol(self):
        """WR-05-01/02, WR-07-05/07, WR-08-01"""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root / "a.txt").write_text("x\n")
            p, rd, wr = self.run_server(root, [
                "[[NOTE]]\n目的: 確認\n[[ACTION read_file]]\npath: a.txt",
                "[[ASK]]\nquestion: どちら？\noption: A\noption: B",
                "[[ACTION edit_lines]]\npath: a.txt\nstart: 1\nend: 1\n```\ny\n```",
                "[[ACTION run_command]]\n```\npwd\n```", "[[DONE]]\n完了"])
            self.assertEqual(rd()["type"], "ready")
            wr({"type": "task", "text": "変更して"})
            got = {}
            while "result" not in got:
                m = rd(); got.setdefault(m["type"], m)
                if m["type"] == "ask":
                    wr({"type": "ask_result", "id": m["id"] + 9, "answer": "別の質問への回答"})
                    wr({"type": "ask_result", "id": m["id"], "answer": "B"})
                if m["type"] == "approval":
                    wr({"type": "approval_result", "id": m["id"], "approved": False, "reason": "a.txt は変更しない", "remember": True})
            self.assertEqual((got["ask"]["question"], got["ask"]["options"]), ("どちら？", ["A", "B"]))
            self.assertEqual(got["note"]["text"], "目的: 確認")
            self.assertEqual((got["auto_command"]["command"], got["auto_command"]["code"]), ("pwd", 0))
            self.assertEqual((root / "a.txt").read_text(), "x\n")
            self.assertEqual(got["approval"]["kind"], "edit")
            self.assertIn("a.txt は変更しない", (root / ".sekisho/rules.md").read_text(encoding="utf-8"))
            wr({"type": "shutdown"}); p.wait(timeout=10)
            p.stdin.close(); p.stdout.close(); p.stderr.close()

    def test_project_protocol(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root / "req.md").write_text(REQ_MD, encoding="utf-8")
            p, rd, wr = self.run_server(root, [
                plan_json([T01, T02]),
                wf("calc.py", "def add(a, b):\n    return a + b"), wf("tests/test_add.py", ADD_TEST), "[[DONE]]",
                "[[ACTION read_file]]\npath: calc.py",
                "[[ACTION edit_lines]]\npath: calc.py\nstart: 3\nend: 2\n```python\n\n\ndef sub(a, b):\n    return a - b\n```",
                wf("tests/test_sub.py", SUB_TEST), "[[DONE]]"])
            self.assertEqual(rd()["type"], "ready")
            wr({"type": "project_start", "requirements": "req.md"})
            kinds, progress, verif = [], [], []
            while True:
                m = rd()
                if m["type"] == "approval":
                    kinds.append(m["kind"])
                    if m["kind"] == "plan":
                        self.assertEqual(m["path"], ".sekisho/project/plan.md")
                        self.assertIn("T01 足し算", m["summary"])
                    wr({"type": "approval_result", "id": m["id"], "approved": True})
                elif m["type"] == "progress":
                    progress.append(m)
                elif m["type"] == "verification":
                    verif.append(m["passed"])
                elif m["type"] == "result":
                    break
            self.assertIn("全2タスクが検証に合格", m["text"])
            self.assertEqual(kinds[0], "plan"); self.assertEqual(kinds.count("edit"), 1)  # 新規3件は自動承認、既存の変更1件だけ承認
            self.assertEqual(verif, [True, True])
            self.assertEqual(progress[-1]["percent"], 100)
            self.assertIn("awaiting_approval", {t["status"] for pr in progress for t in pr["tasks"]})
            wr({"type": "shutdown"}); p.wait(timeout=10); self.assertEqual(p.returncode, 0)
            p.stdin.close(); p.stdout.close(); p.stderr.close()


if __name__ == "__main__":
    unittest.main()
