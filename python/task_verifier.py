"""
task_verifier.py
タスクの完了をPython側で判定する。Copilotの [[DONE]] は判定に使わない。

  V1 成果物   : artifacts がすべて作業フォルダ内に存在する
  V2 健全性   : .py / .json の構文エラーがない
  V3 要求適合 : 計画で承認された verify コマンドがすべて終了コード0（例: 要求IDに対応する pytest）

結果の passed は True（合格）/ False（不合格）。不合格時は Copilot に渡すための feedback を作る。
verify コマンドの承認は CommandRunner が判断する。承認方式が strict なら、実行のたびに承認を求める。
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Callable, Optional

from agent_core import PROTECTED_DIRS, check_syntax, read_text_file
from command_runner import CommandRunner

TEST_FILE = re.compile(r"(^|/)(test_[^/]+|[^/]+_test)\.py$")


class TaskVerifier:
    def __init__(self, root: Path, approver=None,
                 timeout: int = 300, max_chars: int = 2500,
                 emit: Callable[..., None] = lambda *a, **k: None,
                 runner: Optional[CommandRunner] = None):
        self.root = Path(root).resolve()
        self.approver = approver
        self.timeout = timeout
        self.max_chars = max_chars
        self.emit = emit
        self.runner = (runner.for_verifier(lambda: self.approver, timeout) if runner
                       else CommandRunner(self.root, lambda: self.approver, timeout=timeout))

    # ---------- 個別チェック ----------
    def _artifact_path(self, a: str) -> Optional[Path]:
        p = (self.root / a).resolve()
        if p != self.root and self.root not in p.parents:
            return None
        if set(p.relative_to(self.root).parts) & PROTECTED_DIRS:
            return None
        return p

    def check_artifacts(self, task: dict) -> dict:
        missing, bad = [], []
        for a in task.get("artifacts", []):
            p = self._artifact_path(a)
            if p is None:
                bad.append(a)
            elif not p.is_file():
                missing.append(a)
        ok = not missing and not bad
        detail = "すべて存在" if ok else "; ".join(
            ([f"未作成: {', '.join(missing)}"] if missing else []) + ([f"不正なパス: {', '.join(bad)}"] if bad else []))
        return {"name": "V1 成果物", "ok": ok, "detail": detail}

    def check_syntax(self, task: dict) -> dict:
        errs = []
        for a in task.get("artifacts", []):
            p = self._artifact_path(a)
            if p is None or not p.is_file() or p.suffix.lower() not in (".py", ".json"):
                continue
            text, _, _ = read_text_file(p)
            e = check_syntax(a, text)
            if e:
                errs.append(f"{a}: {e}")
        return {"name": "V2 構文", "ok": not errs, "detail": "; ".join(errs) or "問題なし"}

    def run_command(self, cmd: str) -> dict:
        self.emit("status", text=f"検証コマンド: {cmd}")
        got = self.runner.run(cmd, self.max_chars)
        result = {"name": f"V3 {cmd}", "cmd": cmd, "ok": got.code == 0, "code": got.code}
        if got.blocked:
            return {**result, "detail": got.reason or "安全のため実行できないコマンドです"}
        if got.rejected:
            return {**result, "detail": "ユーザーが実行を却下しました" + (f"（{got.reason}）" if got.reason else ""),
                    "rejected": True}
        detail = got.output if got.code is None else f"終了コード: {got.code}\n{got.output}"
        if got.code == 127:
            detail = "コマンドが見つかりません（終了コード127）\n" + got.output
        elif got.code == 5 and "pytest" in cmd:
            detail = "テストが1件も実行されませんでした（pytest 終了コード5）\n" + got.output
        return {**result, "detail": detail}

    def traceability(self, task: dict) -> list:
        """警告のみ（合否には使わない）: テストファイルに要求IDが書かれているか"""
        warns = []
        tests = [a for a in task.get("artifacts", []) if TEST_FILE.search(a)]
        if not tests or not task.get("requirement_ids"):
            return warns
        text = ""
        for a in tests:
            p = self._artifact_path(a)
            if p and p.is_file():
                text += read_text_file(p)[0]
        absent = [r for r in task["requirement_ids"] if r not in text]
        if absent:
            warns.append(f"テストに要求IDの記載がありません（追跡性）: {', '.join(absent)}")
        return warns

    # ---------- 判定 ----------
    def verify(self, task: dict) -> dict:
        checks = [self.check_artifacts(task)]
        if checks[0]["ok"]:
            checks.append(self.check_syntax(task))
        if all(c["ok"] for c in checks):
            for cmd in task.get("verify", []):
                r = self.run_command(cmd)
                checks.append(r)
                if r.get("rejected"):
                    break
        passed = all(c["ok"] for c in checks)
        level = "V3" if passed and task.get("verify") else ("V2" if passed else None)
        failed = [c for c in checks if not c["ok"]]
        feedback = "\n".join(f"[{c['name']}] {c['detail']}" for c in failed)
        return {
            "passed": passed,
            "level": level,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "checks": [{**c, "detail": c["detail"][-1500:]} for c in checks],
            "warnings": self.traceability(task) if passed else [],
            "feedback": feedback[-self.max_chars:],
            "signature": failure_signature(feedback) if failed else "",
            "rejected": any(c.get("rejected") for c in checks),
        }

    def verify_all(self, tasks: list) -> dict:
        """全タスクの検証コマンドをまとめて再実行（後のタスクが前の機能を壊していないか）"""
        cmds, seen = [], set()
        for t in tasks:
            for c in t.get("verify", []):
                if c not in seen:
                    seen.add(c)
                    cmds.append(c)
        checks = []
        for c in cmds:
            checks.append(self.run_command(c))
            if checks[-1].get("rejected"):
                break
        passed = all(c["ok"] for c in checks)
        return {"passed": passed, "rejected": any(c.get("rejected") for c in checks), "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "checks": [{**c, "detail": c["detail"][-1500:]} for c in checks],
                "feedback": "\n".join(f"[{c['name']}] {c['detail']}" for c in checks if not c["ok"])[-self.max_chars:]}


def failure_signature(feedback: str) -> str:
    """同じ失敗の繰り返しを見分けるための指紋（数値・時間・アドレスの揺れを除く）"""
    s = re.sub(r"0x[0-9a-fA-F]+", "", feedback)
    s = re.sub(r"\d+(\.\d+)?s\b", "", s)
    s = re.sub(r"\d+", "#", s)
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    key = "\n".join(lines[-8:])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
