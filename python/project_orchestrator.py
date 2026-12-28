"""
project_orchestrator.py
ProjectPlanner・TaskManager・TaskVerifier・Agent をつないで、要求仕様書からアプリを作る流れを制御する。

  start(要求仕様書) : 計画作成 → 計画の承認（修正依頼なら作り直し）→ 実行
  resume()          : 保存済みの計画から再開（途中状態のタスクは再実行・再検証）
  retry(task_id)    : failed / blocked のタスクを再実行
  run()             : 次のタスクを選ぶ → 実装（Agent）→ 検証（Verifier）→ 状態を保存、を繰り返す

設計上の約束
  - Copilotの [[DONE]] はタスクの「実装処理の終了」でしかない。completed は Verifier の合格が条件
  - タスクごとに新しいチャットで始め、必要な情報（要求・成果物・完了条件・前回の不合格内容）だけを渡す
  - 検証に不合格なら、まず同じチャットで修正させる（修正回）。だめなら新しいチャットでやり直す（試行）
  - 新しい試行でも前の試行と同じ失敗なら、自動再試行をやめて blocked にする（無限ループ防止）
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

from agent_core import PREFETCH_END, PREFETCH_START, Agent, Tools, read_text_file
from client_profile import profile_of
from command_policy import CommandClass, classify
from send_gate import SendDeclined
from project_planner import PlanError, ProjectPlanner, build_requirements, render_plan_markdown
from task_manager import PLAN_DIR, TaskError, TaskManager
from task_verifier import TaskVerifier


class _TrackingApprover:
    """承認・回答を待つ間、タスクの状態を変える（進捗表示用）。on_wait には待つ間の状態、または None が渡る"""

    def __init__(self, inner, on_wait: Callable[[Optional[str]], None]):
        self.inner, self.on_wait = inner, on_wait

    def _during(self, status: str, fn, *a):
        self.on_wait(status)
        try:
            return fn(*a)
        finally:
            self.on_wait(None)

    def approve_edit(self, *a):
        return self._during("awaiting_approval", self.inner.approve_edit, *a)

    def approve_command(self, *a):
        return self._during("awaiting_approval", self.inner.approve_command, *a)

    def __getattr__(self, name):
        if name == "approve_send":
            approve = getattr(self.inner, name)
            return lambda *a: self._during("awaiting_approval", approve, *a)
        if name == "ask_user":  # 質問に対応しない承認者では、属性なしとして扱う
            ask = getattr(self.inner, name)
            return lambda *a: self._during("awaiting_answer", ask, *a)
        raise AttributeError(name)


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "…(省略)"


class ProjectOrchestrator:
    def __init__(self, client, tools: Tools, emit: Callable[..., None] = lambda *a, **k: None,
                 cancelled: Callable[[], bool] = lambda: False, max_steps_per_task: int = 25,
                 max_attempts: int = 3, max_plan_revisions: int = 3, req_pattern: Optional[str] = None,
                 max_repairs: int = 2):
        self.client = client
        self.tools = tools
        self.root = tools.root
        self.approver = tools.approver
        self.emit = emit
        self.cancelled = cancelled
        self.max_steps_per_task = max_steps_per_task
        self.max_attempts = max_attempts
        self.max_plan_revisions = max_plan_revisions
        self.max_repairs = max_repairs  # 1つの試行の中で、同じチャットで修正させる回数（WR-06-01）
        self.profile = profile_of(client)
        self.planner = ProjectPlanner(client, self.root, emit, req_pattern=req_pattern)
        self.planner.denied = tools.scope.is_denied
        self.verifier = TaskVerifier(self.root, self.approver,
                                     max_chars=tools.max_chars, emit=emit, runner=tools.runner)
        self.tm: Optional[TaskManager] = None

    # ---------- 公開操作 ----------
    def start(self, req_file: str) -> str:
        req_path = (self.root / req_file).resolve() if not Path(req_file).is_absolute() else Path(req_file)
        if not req_path.is_file():
            return f"要求仕様書が見つかりません: {req_file}"
        if TaskManager.exists(self.root):
            old = TaskManager.load(self.root)
            if old.plan.get("status") not in ("completed", "cancelled") and old.tasks:
                self._archive_plan()
        try:
            reqs = self.planner.read_requirements(req_path)
        except PlanError as e:
            return str(e)
        self.emit("status", text=f"要求を{len(reqs)}件抽出しました: {', '.join(list(reqs)[:8])}{' …' if len(reqs) > 8 else ''}")
        return self._plan_until_approved(req_path, reqs)

    def _plan_until_approved(self, req_path: Path, reqs: dict, saved: bool = False) -> str:
        """計画の作成と承認を、承認か中止まで繰り返して実行へ進む。saved: 最初は保存済みの計画を示す（7.2節 S1〜S3）"""
        feedback, previous = "", None
        for _ in range(self.max_plan_revisions + 1):
            if not saved:
                try:
                    plan, shown = self.planner.create_plan(req_path, reqs, feedback, previous)
                except PlanError as e:
                    return f"開発計画を作成できませんでした。\n{e}"
                except SendDeclined as e:
                    return str(e)
                self.tm = TaskManager(self.root)
                self.tm.init_plan(plan, self._rel(req_path), dict(reqs))
                self._note_omissions(shown, self.planner.truncated)
            saved = False
            preapproved = self._preapprovable()
            plan_md = self._write_plan_md(self.tm.plan["uncovered"], preapproved)
            self._progress()
            ok, reason = self.approver.approve_plan(plan_md, self._plan_summary(preapproved))
            if ok:
                self.tm.plan["approved"] = True
                self.tm.plan["preapproved"] = preapproved
                self.tm.set_project_status("in_progress")
                return self.run()
            if not reason and self.cancelled():
                return "計画の承認を中断しました。「再開」で、計画の承認から続けられます。"
            if not reason:
                self.tm.set_project_status("cancelled")
                return "計画が承認されなかったため、開発を中止しました。"
            feedback, previous = reason, self._plan_as_proposed()
        self.tm.set_project_status("cancelled")
        return "計画の修正回数の上限に達したため、中止しました。修正依頼の内容を見直して、もう一度始めてください。"

    def _note_omissions(self, shown: list, truncated: list) -> None:
        """計画に載せなかった要求と、本文を省略した要求を残す。再開時の承認でも示すため（WR-09-02）"""
        self.tm.plan["uncovered"] = [r for r in self.tm.plan.get("requirements", {}) if r not in shown]
        self.tm.plan["truncated"] = list(truncated)
        self.tm.save()

    def _plan_as_proposed(self) -> dict:
        """保存した計画を、AIが計画を作るときの形に戻す"""
        keys = ("id", "title", "description", "depends_on", "artifacts", "acceptance_criteria", "verify")
        return {"project": self.tm.plan["project"],
                "tasks": [{**{k: t.get(k) for k in keys}, "requirements": t["requirement_ids"]} for t in self.tm.tasks]}

    def resume(self) -> str:
        if not TaskManager.exists(self.root):
            return "再開できる開発計画がありません。要求仕様書から開発を始めてください。"
        self.tm = TaskManager.load(self.root)
        if self.tm.plan.get("status") == "cancelled":
            return "この計画は中止されています。要求仕様書から開発を始め直してください。"
        if not self.tm.plan.get("approved"):
            reqs = self.tm.plan.get("requirements", {})
            if "truncated" not in self.tm.plan:  # 省略した要求を保存していない、以前の計画
                _, shown, truncated = build_requirements(reqs, self.planner.index_budget)
                self._note_omissions(shown, truncated)
            return self._plan_until_approved(self.root / self.tm.plan["requirements_file"], reqs, saved=True)
        if self.tm.plan.get("status") == "verification_failed" and self.tm.blocked_or_failed():
            self._progress()
            return "全体の検証で失敗したタスクがあります。「失敗タスクを再実行」で修正してください。"
        fixed = self.tm.recover()
        if fixed:
            self.emit("status", text=f"中断していたタスクを再実行します: {', '.join(fixed)}")
        return self.run()

    def retry(self, task_id: Optional[str] = None) -> str:
        if not TaskManager.exists(self.root):
            return "開発計画がありません。"
        self.tm = TaskManager.load(self.root)
        self.tm.recover()
        ids = self.tm.retry(task_id)
        if not ids:
            return "再実行の対象（failed / blocked のタスク）がありません。"
        self.emit("status", text=f"再実行します: {', '.join(ids)}")
        return self.run()

    def status(self) -> str:
        if not TaskManager.exists(self.root):
            return "開発計画はまだありません。"
        self.tm = TaskManager.load(self.root)
        self._progress()
        p = self.tm.progress()
        lines = [f"{p['project']}: {p['done']}/{p['total']} 完了（{p['percent']}%） 状態: {p['status']}"]
        lines += [f"- {t['id']} {t['title']}: {t['status']}" + (f"（試行{t['attempts']}回）" if t['attempts'] else "")
                  for t in p["tasks"]]
        return "\n".join(lines)

    # ---------- 実行ループ ----------
    def run(self) -> str:
        assert self.tm is not None
        # 承認画面に一覧を出したコマンドだけを許可済みとする。この実行の間だけ有効（WR-07-02〜04）
        approved = self.tools.runner.approved
        approved.clear()
        approved.update(self.tm.plan.get("preapproved", []))
        try:
            return self._run()
        finally:
            approved.clear()

    def _run(self) -> str:
        self._progress()
        while True:
            if self.cancelled():
                self.tm.set_project_status("paused")
                self._progress()
                return "一時停止しました。「再開」で続きから実行できます。"
            t = self.tm.next_task()
            if t is None:
                break
            outcome = self.execute_task(t["id"])
            self._progress()
            if outcome == "paused":
                self.tm.set_project_status("paused")
                return "一時停止しました。「再開」で続きから実行できます。"

        if self.tm.is_finished():
            self.emit("status", text="全タスク完了。全体の検証（回帰テスト）を実行しています…")
            final = self.verifier.verify_all(self.tm.tasks)
            self.tm.plan["final_verification"] = final
            reopened = self.tm.reopen_failed(final["checks"])
            not_run = final.get("rejected") and not reopened
            self.tm.set_project_status("completed" if final["passed"] else "paused" if not_run else "verification_failed")
            report = self._write_report()
            self._progress()
            if final["passed"]:
                return f"全{len(self.tm.tasks)}タスクが検証に合格しました。\n報告書: {report}"
            if not_run:
                return ("全体の検証は、コマンドが却下されたため未実施です。「再開」で全体の検証から続けられます。\n"
                        f"報告書: {report}")
            return (f"全タスクは個別に合格しましたが、全体の検証で失敗がありました（対象: {', '.join(reopened) or '不明'}）。\n"
                    f"{_clip(final['feedback'], 800)}\n「失敗タスクを再実行」で修正できます。\n報告書: {report}")

        stuck = self.tm.blocked_or_failed()
        self.tm.set_project_status("blocked")
        report = self._write_report()
        self._progress()
        names = "\n".join(f"- {t['id']} {t['title']}（{t['status']}）: {_clip(t.get('last_feedback', ''), 300)}"
                          for t in stuck)
        return (f"進められないタスクがあるため停止しました。\n{names}\n"
                f"原因を確認し、必要なら要求・ファイルを直してから「失敗タスクを再実行」してください。\n報告書: {report}")

    def execute_task(self, task_id: str) -> str:
        """1タスクを実装→検証する。戻り値: completed / retry / failed / blocked / paused"""
        tm = self.tm
        t = tm.start(task_id)
        self._progress()
        self.emit("task_start", id=t["id"], title=t["title"], attempt=t["attempts"])

        def on_wait(status: Optional[str]):
            try:
                tm.update(task_id, status or "in_progress")
                self._progress()
            except TaskError:
                pass

        getattr(self.client, "begin", lambda key: None)(("task", task_id))  # 送信の確認は、タスクごとに選び直す
        inner = self.tools.approver
        self.tools.approver = _TrackingApprover(inner, on_wait)
        agent = Agent(self.client, self.tools, self.emit, self.max_steps_per_task, self.cancelled)
        agent.new_chat()  # タスク開始時は新しいチャット
        journal = "\n【前回までの作業】\n" + tm.resume_summary(task_id) if t.get("action_journal") else ""
        prompt = self.build_task_prompt(t, reserve=len(agent.preamble()) + len(journal)) + journal
        def checkpoint(op, name, params, result):
            if op == "summary":
                return tm.resume_summary(task_id)
            tm.record_action(task_id, name, params, result)
        previous_signature = t["last_signature"]
        repair_signature = None  # この試行の、直前の検証での失敗
        try:
            result = agent.run_task(prompt, checkpoint=checkpoint, query=self._search_clue(t))
            while True:
                if agent.last_outcome == "cancelled":
                    tm.update(task_id, "ready", "ユーザーが中断")
                    return "paused"
                if agent.last_outcome == "invalid":
                    tm.set_feedback(task_id, result)
                    tm.update(task_id, "blocked", "不正な応答が続いたため停止")
                    return "blocked"
                tm.update(task_id, "verifying", f"実装終了（{agent.last_outcome}）")
                self._progress()
                self.emit("status", text=f"{task_id} を検証しています…")
                v = self.verifier.verify(t)
                if v.get("rejected") and self.cancelled():  # 承認待ちでの中断。却下とは区別する（7.1節 T20）
                    tm.update(task_id, "ready", "検証の承認待ちで中断")
                    return "paused"
                tm.record_verification(task_id, v)
                self.emit("verification", id=task_id, passed=v["passed"], level=v["level"],
                          feedback=_clip(v["feedback"], 600), warnings=v.get("warnings", []))
                if v["passed"]:
                    tm.set_feedback(task_id, "", summary=f"{result}\n\n{agent.facts()}".strip())
                    tm.update(task_id, "completed", f"検証合格（{v['level']}）")
                    return "completed"

                notes = {"text": "AIがアクション形式で応答しないまま終了しました。",
                         "max_steps": "ステップ数の上限で打ち切られました。作業を小さく分けて進めてください。"}
                feedback = (notes.get(agent.last_outcome, "") + "\n" + v["feedback"]).strip()
                tm.set_feedback(task_id, feedback)
                if v.get("rejected"):
                    tm.update(task_id, "blocked", "検証コマンドの実行が却下された")
                    return "blocked"
                if t["repair_count"] >= self.max_repairs or v["signature"] == repair_signature:
                    break
                repair_signature = v["signature"]
                t["repair_count"] += 1
                tm.update(task_id, "in_progress", f"検証不合格。同じチャットで修正（{t['repair_count']}回目）")
                self._progress()
                result = agent.continue_with(
                    "【検証の結果: 不合格】\n" + _clip(feedback, min(self.tools.max_chars, self.profile.send_chars // 2))
                    + "\n失敗の原因を調べて直し、テストで確かめてから [[DONE]] で報告してください。")
        finally:
            self.tools.approver = inner

        t["last_signature"] = v["signature"]
        if v["signature"] and v["signature"] == previous_signature:
            tm.update(task_id, "blocked", "前の試行と同じ失敗のため自動再試行を停止")
            return "blocked"
        if t["attempts"] >= self.max_attempts:
            tm.update(task_id, "failed", f"{t['attempts']}回試行しても検証に合格しなかった")
            return "failed"
        tm.update(task_id, "ready", "検証不合格。前回の結果を添えて再実行")
        return "retry"

    # ---------- プロンプト ----------
    def _search_clue(self, t: dict) -> str:
        """関連コードを探す手がかり。事前収集したコードや定型文は含めない（WR-03-01）"""
        reqs = self.tm.plan.get("requirements", {})
        return "\n".join([t["title"], t.get("description", ""), *(reqs.get(r, "") for r in t["requirement_ids"]),
                          *t["artifacts"], *t["acceptance_criteria"], t.get("last_feedback", "")])

    def build_task_prompt(self, t: dict, reserve: int = 1500) -> str:
        """reserve: この指示の前後に付く文面（ルールと作業記録）の文字数"""
        budget = self.profile.task_chars
        scale = budget / 3800  # 各項目の上限は、Copilotモード（3,800字）での値を基準に広げる
        plan = self.tm.plan
        reqs = plan.get("requirements", {})
        total = len(self.tm.tasks)
        idx = [x["id"] for x in self.tm.tasks].index(t["id"]) + 1
        req_text = "\n".join(f"[{r}] {reqs.get(r, '(本文なし)')}" for r in t["requirement_ids"])
        done = [x for x in self.tm.tasks if x["status"] == "completed"]
        done_text = "\n".join(f"- {x['id']} {x['title']}: {', '.join(x['artifacts'])}" for x in done) or "- なし"
        parts = [
            f"【開発タスク {t['id']}（{idx}/{total}）】{t['title']}",
            f"プロジェクト: {plan.get('project', '')}（要求仕様書: {plan.get('requirements_file', '')}）",
        ]
        if t.get("description"):
            parts.append(f"内容: {t['description']}")
        parts += [
            "【関連する要求】\n" + _clip(req_text, int(1400 * scale)),
            "【作成・変更するファイル】\n" + "\n".join(f"- {a}" for a in t["artifacts"]),
            "【完了条件】\n" + "\n".join(f"- {c}" for c in t["acceptance_criteria"]),
            "【完了判定で実行される検証コマンド】\n" + ("\n".join(f"- {c}" for c in t["verify"]) or "- なし（成果物の存在と構文のみ）"),
            "【完了済みタスクの成果物】\n" + _clip(done_text, int(500 * scale)),
        ]
        if t.get("last_feedback"):
            parts.append("【前回の検証で不合格だった内容（必ず解消すること）】\n" + _clip(t["last_feedback"], int(1200 * scale)))
        parts.append(
            "【進め方】下記の事前収集済みファイルを活用し、重複したlist_files/read_fileを避ける。"
            "不足する箇所のみread_fileで確認する。事前収集時のハッシュから変更があれば再読込する。変更承認は必須。"
            "コードとテストを作成し、テストを実行して合格を確かめてから[[DONE]]で報告する。"
            "完了の判定では、上記の検証コマンドをPython側でもう一度実行する。このタスクの範囲外の作業はしない。")
        base = _clip("\n".join(parts), budget)
        room = self.profile.send_chars - len(base) - reserve - 200
        return base + self._prefetch_context(t, max_chars=min(self.profile.prefetch_chars, room))

    def _prefetch_context(self, task: dict, max_chars: int = 3000) -> str:
        """Read existing task artifacts locally without a round trip to the AI.

        This is only a hint, not an authorization to overwrite a stale file.
        Tools.write_file/edit_lines enforce the recorded file hash before changes.
        """
        import ast
        budget = max_chars
        per_file = max(1700, max_chars // 2)
        out = ["\n" + PREFETCH_START + "（一部だけのファイルは、変更前にread_fileで確認）】"]
        root = self.root.resolve()
        candidates = list(dict.fromkeys(task.get("artifacts", [])))
        # Include related imports only when they resolve to local files, up to a small cap.
        for a in list(candidates):
            if not a.endswith(".py"):
                continue
            p = (root / a).resolve()
            if not (root in p.parents and p.is_file()):
                continue
            try:
                tree = ast.parse(read_text_file(p)[0])
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        mod = node.module.replace(".", "/") + ".py"
                        for rel in (mod, "app/" + mod):
                            if rel not in candidates and (root / rel).is_file():
                                candidates.append(rel)
            except (SyntaxError, UnicodeError, OSError):
                pass
            if len(candidates) >= 8:
                break
        for rel in candidates[:8]:
            f = (root / rel).resolve()
            if root not in f.parents or not f.is_file() or self.tools.scope.is_denied(f) or f.suffix.lower() not in (".py", ".json", ".md", ".toml"):
                continue
            try:
                text = read_text_file(f)[0]
            except (OSError, UnicodeError):
                continue
            head = f"\n--- {rel} ({len(text.splitlines())} lines) ---\n"
            if budget <= len(head) + 200:
                break
            snippet = text[:min(len(text), budget - len(head) - 80, per_file)]
            # 全部送った行だけを読了にする（途中で切れた行と、その後ろは未読）
            complete = len(text.splitlines()) if len(snippet) == len(text) else snippet.count("\n")
            self.tools._mark_seen(f, range(1, complete + 1))
            out.append(head + snippet + ("\n...(続きはread_fileで確認)" if len(snippet) < len(text) else ""))
            budget -= len(out[-1])
        return "".join(out) + PREFETCH_END if len(out) > 1 else ""

    # ---------- 補助 ----------
    def _rel(self, p: Path) -> str:
        p = Path(p).resolve()
        try:
            return str(p.relative_to(self.root)).replace("\\", "/")
        except ValueError:
            return str(p)

    def _progress(self) -> None:
        if self.tm and self.tm.tasks:
            self.emit("progress", **self.tm.progress())

    def _preapprovable(self) -> list:
        """plan 方式で、計画の承認後に個別承認なしで実行する検証コマンド"""
        if self.tools.runner.mode != "plan":
            return []
        cmds = list(dict.fromkeys(c.strip() for t in self.tm.tasks for c in t["verify"]))
        return [c for c in cmds if classify(c, self.tools.scope, cmds) is CommandClass.PLAN_APPROVED]

    def _is_auto(self, cmd: str) -> bool:
        return classify(cmd, self.tools.scope) is CommandClass.AUTO

    def _plan_summary(self, preapproved: list = ()) -> str:
        p = self.tm.plan
        lines = [f"{p['project']}: タスク{len(p['tasks'])}件 / 要求{len(p.get('requirements', {}))}件"]
        lines += [f"{t['id']} {t['title']}" + (f"（← {', '.join(t['depends_on'])}）" if t["depends_on"] else "")
                  for t in p["tasks"]]
        if p.get("uncovered"):
            lines.append(f"対象外の要求: {', '.join(p['uncovered'])}")
        if p.get("truncated"):
            lines.append(f"本文を省略して計画した要求（詳細の漏れに注意）: {', '.join(p['truncated'])}")
        if preapproved:
            lines.append("この計画を承認すると、次の検証コマンドは個別の承認なしで実行します"
                         "（AIが書いたテストコードも実行されます）:")
            lines += [f"  $ {c}" for c in preapproved]
            lines.append("  ファイルの削除、git の変更操作、パッケージの操作、外部プログラムの起動は、実行中でも止めて承認を求めます")
            others = [c for c in dict.fromkeys(c.strip() for t in p["tasks"] for c in t["verify"])
                      if c not in preapproved and not self._is_auto(c)]
            if others:
                lines.append("次の検証コマンドは、実行のたびに承認を求めます:")
                lines += [f"  $ {c}" for c in others]
        return "\n".join(lines)

    def _write_plan_md(self, uncovered: list, preapproved: list) -> str:
        def approval_of(cmd: str) -> str:
            if self._is_auto(cmd):
                return "読み取り専用のため自動で実行"
            return "計画の承認後は、個別の承認なしで実行" if cmd.strip() in preapproved else "実行のたびに承認"
        path = self.root / PLAN_DIR / "plan.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_plan_markdown(self.tm.plan, uncovered, approval_of), encoding="utf-8")
        return self._rel(path)

    def _archive_plan(self) -> None:
        d = self.root / PLAN_DIR
        dst = d / "archive" / time.strftime("%Y%m%d_%H%M%S")
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("development_plan.json", "plan.md", "report.md"):
            if (d / name).is_file():
                (d / name).replace(dst / name)
        self.emit("status", text=f"前回の計画を {self._rel(dst)} に退避しました")

    def _write_report(self) -> str:
        p = self.tm.plan
        prog = self.tm.progress()
        L = [f"# 開発結果報告: {p['project']}", "",
             f"- 状態: {p['status']} / 完了 {prog['done']}/{prog['total']}（{prog['percent']}%）",
             f"- 要求仕様書: `{p.get('requirements_file', '')}`",
             f"- 作成: {time.strftime('%Y-%m-%d %H:%M:%S')}", "",
             "## タスク", "", "| ID | タスク | 状態 | 検証レベル | 試行 |", "|---|---|---|---|---|"]
        for t in p["tasks"]:
            v = t.get("verification") or {}
            L.append(f"| {t['id']} | {t['title']} | {t['status']} | {v.get('level') or '-'} | {t['attempts']} |")
        L += ["", "## 要求の対応状況", "", "| 要求ID | タスク | 状態 |", "|---|---|---|"]
        for rid in p.get("requirements", {}):
            ts = [t for t in p["tasks"] if rid in t["requirement_ids"]]
            st = "完了" if ts and all(t["status"] == "completed" for t in ts) else "未完了"
            L.append(f"| {rid} | {', '.join(t['id'] for t in ts) or '-'} | {st if ts else '計画対象外'} |")
        warns = [(t["id"], w) for t in p["tasks"] for w in ((t.get("verification") or {}).get("warnings") or [])]
        if warns:
            L += ["", "## 警告", ""] + [f"- {i}: {w}" for i, w in warns]
        stuck = self.tm.blocked_or_failed()
        if stuck:
            L += ["", "## 停止中のタスク", ""]
            for t in stuck:
                L += [f"### {t['id']} {t['title']}（{t['status']}）", "", "```", _clip(t.get("last_feedback", ""), 1500), "```"]
        reported = [t for t in p["tasks"] if t.get("summary") and t["status"] == "completed"]
        if reported:
            L += ["", "## タスクの報告", ""]
            for t in reported:
                L += [f"### {t['id']} {t['title']}", "", t["summary"], ""]
        fv = p.get("final_verification")
        if fv:
            L += ["", "## 全体検証（回帰テスト）", "", f"- 結果: {'合格' if fv['passed'] else '未実施（コマンドを却下）' if p['status'] == 'paused' else '不合格'}"]
            L += [f"- {'OK' if c['ok'] else 'NG'}: `{c['name'][3:]}`" for c in fv["checks"]]
        L += ["", "## 注意", "",
              "- 検証は、計画で定義した完了条件とテストに基づきます。テストの合格は、要求の妥当性や顧客受容性まで保証しません。",
              "- テスト自体もAIが作成しています。要求とテストの対応はレビューで確認してください。"]
        path = self.root / PLAN_DIR / "report.md"
        path.write_text("\n".join(L) + "\n", encoding="utf-8")
        return self._rel(path)
