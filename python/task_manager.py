"""
task_manager.py
開発計画（development_plan.json）の保存・状態遷移・次タスクの選択・再開を担当する。

Copilotの会話履歴には依存しない。進捗の「正」はこのファイル。
completed への遷移は TaskVerifier の検証結果（verification.passed is True）がある場合だけ許可する。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Optional

STATUSES = ("pending", "ready", "in_progress", "awaiting_approval", "awaiting_answer",
            "verifying", "completed", "failed", "blocked")

# 許可する状態遷移
TRANSITIONS = {
    "pending":           {"ready", "blocked"},
    "ready":             {"in_progress", "blocked", "pending"},
    "in_progress":       {"verifying", "awaiting_approval", "awaiting_answer", "ready", "failed", "blocked"},
    "awaiting_approval": {"in_progress", "ready", "blocked"},
    "awaiting_answer":   {"in_progress", "ready", "blocked"},
    "verifying":         {"completed", "in_progress", "failed", "ready", "blocked"},  # in_progress = 同じチャットで修正
    "failed":            {"ready", "blocked"},
    "blocked":           {"ready"},
    "completed":         {"ready", "failed"},  # 全体検証でNGになった場合の差し戻しのみ
}

PLAN_DIR = Path(".sekisho") / "project"
PLAN_FILE = "development_plan.json"
PLAN_VERSION = 2

# version 1 の計画に不足している項目の初期値（WR-11-02）
TASK_DEFAULTS = {"history": [], "action_journal": [], "verification": None, "last_feedback": "",
                 "last_signature": "", "summary": "", "attempts": 0, "repair_count": 0}

FEEDBACK_LIMIT = 4000


class TaskError(Exception):
    pass


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class TaskManager:
    def __init__(self, root: Path, plan: Optional[dict] = None):
        self.root = Path(root).resolve()
        self.dir = self.root / PLAN_DIR
        self.path = self.dir / PLAN_FILE
        self.plan: dict = plan if plan is not None else {}

    # ---------- 読み書き ----------
    @classmethod
    def exists(cls, root: Path) -> bool:
        return (Path(root).resolve() / PLAN_DIR / PLAN_FILE).is_file()

    @classmethod
    def load(cls, root: Path) -> "TaskManager":
        tm = cls(root)
        if not tm.path.is_file():
            raise TaskError(f"開発計画がありません: {tm.path}")
        tm.plan = json.loads(tm.path.read_text(encoding="utf-8"))
        for t in tm.tasks:
            for k, v in TASK_DEFAULTS.items():
                t.setdefault(k, list(v) if isinstance(v, list) else v)
        tm.plan["version"] = PLAN_VERSION
        return tm

    def save(self) -> None:
        """一時ファイルに書いてから置き換える（途中で落ちても壊れたJSONを残さない）"""
        self.dir.mkdir(parents=True, exist_ok=True)
        self.plan["updated_at"] = now()
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=".plan_", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.plan, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def init_plan(self, plan: dict, requirements_file: str, requirements: dict) -> None:
        """ProjectPlanner が作った計画を、実行用の形に整えて保存する"""
        tasks = []
        for t in plan["tasks"]:
            tasks.append({
                "id": t["id"],
                "title": t["title"],
                "description": t.get("description", ""),
                "requirement_ids": list(t.get("requirements", [])),
                "depends_on": list(t.get("depends_on", [])),
                "artifacts": list(t.get("artifacts", [])),
                "acceptance_criteria": list(t.get("acceptance_criteria", [])),
                "verify": list(t.get("verify", [])),
                "status": "pending",
                **{k: list(v) if isinstance(v, list) else v for k, v in TASK_DEFAULTS.items()},
                "updated_at": now(),
            })
        self.plan = {
            "version": PLAN_VERSION,
            "project": plan.get("project") or Path(requirements_file).stem,
            "requirements_file": requirements_file,
            "requirements": requirements,  # {ID: 本文(切り詰め済み)}
            "status": "planned",
            "approved": False,
            "created_at": now(),
            "tasks": tasks,
            "final_verification": None,
        }
        self.refresh_ready()
        self.save()

    # ---------- 参照 ----------
    @property
    def tasks(self) -> list:
        return self.plan.get("tasks", [])

    def get(self, task_id: str) -> dict:
        for t in self.tasks:
            if t["id"] == task_id:
                return t
        raise TaskError(f"未知のタスクです: {task_id}")

    def completed_ids(self) -> set:
        return {t["id"] for t in self.tasks if t["status"] == "completed"}

    def refresh_ready(self) -> None:
        """依存先がすべて completed になった pending を ready にする"""
        done = self.completed_ids()
        for t in self.tasks:
            if t["status"] == "pending" and set(t["depends_on"]) <= done:
                self._set(t, "ready", "依存タスク完了")

    def next_task(self) -> Optional[dict]:
        self.refresh_ready()
        done = self.completed_ids()
        for t in self.tasks:
            if t["status"] == "ready" and set(t["depends_on"]) <= done:
                return t
        return None

    def is_finished(self) -> bool:
        return bool(self.tasks) and all(t["status"] == "completed" for t in self.tasks)

    def blocked_or_failed(self) -> list:
        return [t for t in self.tasks if t["status"] in ("blocked", "failed")]

    def progress(self) -> dict:
        counts = {s: 0 for s in STATUSES}
        for t in self.tasks:
            counts[t["status"]] += 1
        total = len(self.tasks)
        return {
            "project": self.plan.get("project", ""),
            "status": self.plan.get("status", ""),
            "total": total,
            "done": counts["completed"],
            "percent": round(100 * counts["completed"] / total) if total else 0,
            "counts": counts,
            "tasks": [{"id": t["id"], "title": t["title"], "status": t["status"],
                       "attempts": t["attempts"]} for t in self.tasks],
        }

    # ---------- 更新 ----------
    def _set(self, t: dict, status: str, note: str = "") -> None:
        if status not in STATUSES:
            raise TaskError(f"未知の状態です: {status}")
        cur = t["status"]
        if status != cur and status not in TRANSITIONS[cur]:
            raise TaskError(f"{t['id']}: {cur} → {status} には遷移できません")
        t["status"] = status
        t["updated_at"] = now()
        t["history"].append({"time": t["updated_at"], "from": cur, "to": status, "note": note[:300]})
        t["history"] = t["history"][-30:]

    def update(self, task_id: str, status: str, note: str = "") -> dict:
        t = self.get(task_id)
        if status == "completed":
            v = t.get("verification") or {}
            if v.get("passed") is not True:
                raise TaskError(f"{task_id}: 検証に合格していないため completed にできません")
        self._set(t, status, note)
        self.save()
        return t

    def start(self, task_id: str) -> dict:
        t = self.get(task_id)
        t["attempts"] += 1
        t["repair_count"] = 0
        self._set(t, "in_progress", f"{t['attempts']}回目の実行")
        self.plan["status"] = "in_progress"
        self.save()
        return t

    def record_action(self, task_id: str, name: str, params: dict, result: str) -> None:
        t = self.get(task_id)
        t.setdefault("action_journal", []).append({
            "action": name, "path": str(params.get("path", ""))[:180],
            "result": result[:200], "time": now(),
        })
        t["action_journal"] = t["action_journal"][-40:]
        self.save()

    def resume_summary(self, task_id: str) -> str:
        t = self.get(task_id)
        lines = []
        for a in t.get("artifacts", []):
            f = (self.root / a).resolve()
            exists = self.root in f.parents and f.is_file()
            lines.append(f"{a}: {'存在' if exists else '未作成'}（存在は完了判定ではない）")
        for a in t.get("action_journal", [])[-10:]:
            lines.append(f"{a['action']} {a['path']}: {a['result'][:100]}")
        return "\n".join(lines)[-2200:]

    def record_verification(self, task_id: str, result: dict) -> None:
        t = self.get(task_id)
        t["verification"] = result
        self.save()

    def set_feedback(self, task_id: str, feedback: str, summary: str = "") -> None:
        t = self.get(task_id)
        t["last_feedback"] = feedback[:FEEDBACK_LIMIT]
        if summary:
            t["summary"] = summary[:2000]
        self.save()

    def set_project_status(self, status: str) -> None:
        self.plan["status"] = status
        self.save()

    def recover(self) -> list:
        """前回の中断で途中状態のまま残ったタスクを ready に戻す（成果物は再検証させる）"""
        fixed = []
        for t in self.tasks:
            if t["status"] in ("in_progress", "awaiting_approval", "awaiting_answer", "verifying"):
                self._set(t, "ready", "中断からの再開（再実行・再検証が必要）")
                fixed.append(t["id"])
        if fixed:
            self.save()
        return fixed

    def reopen_failed(self, checks: list) -> list:
        """全体検証で不合格だったコマンドを持つタスクを failed に戻す（WR-01-05）。戻したタスクIDを返す"""
        out = []
        for t in self.tasks:
            bad = [c for c in checks if not c["ok"] and not c.get("rejected") and c.get("cmd") in t["verify"]]
            if not bad or t["status"] != "completed":
                continue
            t["last_feedback"] = ("全体検証で不合格になりました。\n"
                                  + "\n".join(f"[{c['name']}] {c['detail']}" for c in bad))[:FEEDBACK_LIMIT]
            t["verification"] = {**(t["verification"] or {}), "passed": False}
            self._set(t, "failed", "全体検証で不合格")
            out.append(t["id"])
        self.save()
        return out

    def retry(self, task_id: Optional[str] = None) -> list:
        """failed / blocked を ready に戻す（試行回数と失敗の指紋は消し、失敗内容は次の指示に使うため残す）"""
        out = []
        for t in self.tasks:
            if t["status"] in ("failed", "blocked") and (task_id is None or t["id"] == task_id):
                t["attempts"] = 0
                t["last_signature"] = ""
                self._set(t, "ready", "ユーザーが再実行を指示")
                out.append(t["id"])
        self.save()
        return out
