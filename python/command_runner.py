"""
command_runner.py
コマンドの分類 → 承認 → 実行 → 記録を1か所で行う（Tools と TaskVerifier で共用）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from access_scope import AccessScope, as_scope, outside_paths
from command_policy import CommandClass, classify, is_package_command

GUARD_DIR = Path(__file__).resolve().parent / "guard"

# 終了コードの決め方（WR-01-01, 02）:
#   コマンドが見つからない → 127 / 外部プログラムの終了コード / 最後の処理の成否（0 か 1）
_PS_WRAPPER = """[Console]::OutputEncoding=[Text.Encoding]::UTF8; $Error.Clear(); $global:LASTEXITCODE=$null
{cmd}
$sekishook=$?
if ($Error | Where-Object {{ $_.FullyQualifiedErrorId -eq 'CommandNotFoundException' }}) {{ exit 127 }}
if ($null -ne $LASTEXITCODE) {{ exit $LASTEXITCODE }}
if ($sekishook) {{ exit 0 }} else {{ exit 1 }}"""


def _python_substitute(cmd: str) -> str:
    """先頭の python / py を、このエージェントを動かしている Python に置き換える
    （Windows で python コマンドが無い / ストアのエイリアスになっている問題を避ける）"""
    m = re.match(r"^\s*(python3?|py)(\s+|$)", cmd)
    if not m:
        return cmd
    exe = sys.executable
    rest = cmd[m.end():]
    if os.name == "nt":
        return f'& "{exe}" {rest}'.rstrip()
    return f'"{exe}" {rest}'.rstrip()


_GIT = re.compile(r"\bgit\b", re.IGNORECASE)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_DIFF_START = re.compile(r"diff --(?:git|cc|combined) ")
_DIFF_NAME = re.compile(r"(?:---|\+\+\+|rename from|rename to|copy from|copy to) (.+)")
_COMMIT = re.compile(r"commit [0-9a-f]{40}")


def _git_env() -> dict:
    """差分の見出しの形をそろえる設定。日本語のファイル名も、そのまま出力させる"""
    n = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    pairs = (("core.quotePath", "false"), ("diff.noprefix", "false"), ("diff.mnemonicPrefix", "false"))
    env = {"GIT_CONFIG_COUNT": str(n + len(pairs))}
    for i, (key, value) in enumerate(pairs, n):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def hide_denied_diffs(text: str, scope: AccessScope) -> str:
    """git の差分から、読み取り禁止のファイルの部分を除く（WR-13-03）"""
    def denied(name: str) -> bool:
        name = name.rstrip("\t")
        if name == "/dev/null":
            return False
        if name.startswith('"'):  # 特殊な文字を含む名前。正しく判定できないため、見せない側に倒す
            return True
        return scope.is_denied(name) or ("/" in name and scope.is_denied(name.split("/", 1)[1]))

    out, hidden, section = [], [], []

    def flush() -> None:
        names = []
        for line in section[1:]:
            if line.startswith("@@"):
                break
            m = _DIFF_NAME.match(line)
            if m:
                names.append(m.group(1))
        bad = [x for x in names if denied(x)]
        if bad:
            hidden.append(re.sub(r"^[ab]/", "", bad[-1].rstrip("\t")))
        else:
            out.extend(section)
        section.clear()

    for line in _ANSI.sub("", text).replace("\r\n", "\n").split("\n"):
        if _DIFF_START.match(line):
            flush()
            section.append(line)
        elif section and not _COMMIT.match(line):
            section.append(line)
        else:
            flush()
            out.append(line)
    flush()
    if hidden:
        out.append(f"[読み取りが禁止されているファイルの差分を省略しました: {', '.join(dict.fromkeys(hidden))}]")
    return "\n".join(out)


def exec_command(cmd: str, cwd: Path, timeout: int = 120, max_chars: int = 2500, extra_env: Optional[dict] = None,
                 scope: Optional[AccessScope] = None):
    """(終了コード or None(タイムアウト), 出力) を返す。出力は末尾優先で切り詰める。
    scope を渡すと、git の差分から読み取り禁止のファイルを除く"""
    is_git = bool(scope and _GIT.search(cmd))
    cmd = _python_substitute(cmd)
    if os.name == "nt":
        argv = ["powershell", "-NoProfile", "-Command", _PS_WRAPPER.format(cmd=cmd)]
    else:
        argv = ["bash", "-lc", cmd]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "GIT_CEILING_DIRECTORIES": str(Path(cwd).resolve().parent),  # 親フォルダのリポジトリを探さない（WR-12-02）
           **(_git_env() if is_git else {}), **(extra_env or {})}
    try:
        cp = subprocess.run(argv, cwd=cwd, capture_output=True, timeout=timeout,
                            env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f"タイムアウト({timeout}秒)で中断しました"
    raw = cp.stdout + cp.stderr
    try:
        out = raw.decode("utf-8")
    except UnicodeDecodeError:
        out = raw.decode("cp932", errors="replace")
    if is_git:  # 切り詰めると見出しが落ちて判定できなくなるため、先に除く
        out = hide_denied_diffs(out, scope)
    if len(out) > max_chars:  # コマンド出力は末尾（エラー）が重要
        out = f"...(先頭省略 / 全{len(out)}文字)\n" + out[-max_chars:]
    return cp.returncode, out


@dataclass
class CommandOutcome:
    code: Optional[int] = None
    output: str = ""
    blocked: bool = False    # 安全のため実行しなかった
    rejected: bool = False   # ユーザーが却下した
    reason: str = ""         # 却下の理由、または自動実行の区分


def _guarded(cmd: str, cwd: Path, timeout: int, max_chars: int, scope: AccessScope, asking: bool):
    """Python の監視を付けて実行する。(終了コード, 出力, 止めた操作 [(種類, 理由)])"""
    fd, log = tempfile.mkstemp(prefix="sekisho_guard_", suffix=".log")
    os.close(fd)
    try:
        path = [str(GUARD_DIR)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
        code, out = exec_command(cmd, cwd, timeout, max_chars, {
            "PYTHONPATH": os.pathsep.join(path), "SEKISHO_GUARD_LOG": log, "SEKISHO_GUARD_MODE": "ask" if asking else "scope",
            "SEKISHO_GUARD_SCOPE": json.dumps([str(b) for b in scope.bases])}, scope)
        rows = Path(log).read_text(encoding="utf-8", errors="replace").splitlines()
        return code, out, list(dict.fromkeys(tuple(json.loads(r)) for r in rows if r.startswith("[")))
    finally:
        try:
            os.unlink(log)
        except OSError:
            pass


class CommandRunner:
    def __init__(self, root, get_approver: Callable, mode: str = "strict", timeout: int = 120):
        """root: 作業フォルダ、または AccessScope"""
        self.scope = as_scope(root)
        self.root = self.scope.root
        self.get_approver = get_approver
        self.mode = mode                  # strict / plan（WR-07-02）
        self.timeout = timeout
        self.approved: set = set()        # 計画の承認時に一覧で示した検証コマンド
        self.on_auto: Callable = lambda cmd, code, reason: None
        self.log: Callable = lambda kind, **kw: None

    def for_verifier(self, get_approver: Callable, timeout: int) -> "CommandRunner":
        """承認者と制限時間だけを変えた実行器。設定・許可済みコマンド・記録先は共有する"""
        r = CommandRunner(self.scope, get_approver, self.mode, timeout)
        r.approved = self.approved
        r.on_auto = lambda *a: self.on_auto(*a)
        r.log = lambda *a, **kw: self.log(*a, **kw)
        return r

    def _ask(self, cmd: str, note: str = "") -> Optional[CommandOutcome]:
        """承認を求める。実行してよければ None"""
        approver = self.get_approver()
        if approver is None:
            return CommandOutcome(blocked=True, reason="承認する手段がないため実行しません")
        ok, reason = approver.approve_command(cmd, str(self.root), *([note] if note else []))
        if ok:
            return None
        self.log("command_rejected", cmd=cmd, reason=reason)
        return CommandOutcome(rejected=True, reason=reason)

    def run(self, cmd: str, max_chars: int = 2500) -> CommandOutcome:
        kind = classify(cmd, self.scope, self.approved)
        outside = outside_paths(cmd, self.scope)
        if kind is CommandClass.DENY:
            self.log("command_blocked", cmd=cmd)
            return CommandOutcome(blocked=True, reason=(
                f"アクセスを許可していない場所を含むため実行できません: {', '.join(outside)}。"
                "一覧だけが必要なら、ls <フォルダ> を単独で使えば、ユーザーに承認を求めます") if outside else "")
        auto = ""
        if kind is CommandClass.AUTO:
            auto = "自動"
        elif kind is CommandClass.PLAN_APPROVED and self.mode == "plan":
            auto = "計画で許可"
        else:
            refused = self._ask(cmd, f"許可範囲の外の一覧を表示します: {', '.join(outside)}" if outside else "")
            if refused:
                return refused
        if is_package_command(cmd):  # 個別に承認されたものだけがここに来る
            (code, out), stopped = exec_command(cmd, self.root, self.timeout, max_chars, scope=self.scope), []
        else:
            code, out, stopped = _guarded(cmd, self.root, self.timeout, max_chars, self.scope, bool(auto))
            asks = [reason for k, reason in stopped if k == "ask"]
            if asks:  # 計画で許可したテストが、削除などをしようとした（WR-07-08）
                self.log("command_stopped", cmd=cmd, reasons=asks)
                refused = self._ask(cmd, "実行中に、承認が必要な操作を止めました。承認すると、最初から実行し直します: "
                                    + " / ".join(asks[:5]))
                if refused:
                    return refused
                auto = ""
                code, out, stopped = _guarded(cmd, self.root, self.timeout, max_chars, self.scope, False)
        if stopped:
            out += "\n[許可していないアクセスを止めました]\n" + "\n".join(r for _, r in stopped[:5])
        self.log("command_run", cmd=cmd, code=code, **({"auto": auto} if auto else {}))
        if auto:
            self.on_auto(cmd, code, auto)
        return CommandOutcome(code=code, output=out, reason=auto)
