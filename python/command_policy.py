"""コマンドの承認区分（自動 / 計画で許可 / 個別承認 / 拒否）を、実行前に文字列から決める。

判定できないコマンドは個別承認にする。
"""
from __future__ import annotations

import re
import shlex
from enum import Enum

from access_scope import AccessScope, as_scope, outside_paths


# 安全網（サンドボックスではない）。承認の有無にかかわらず実行しない。
BLOCKED_COMMANDS = re.compile(
    r"(\brm\s+-[a-z]*r|\bdel\s+/[sfq]|\brmdir\s+/s|\brd\s+/s|\bformat\s+[a-z]:|\bshutdown\b"
    r"|remove-item\b.*-recurse|\bgit\s+push\b|\bgit\s+reset\s+--hard|\bgit\s+clean\b"
    r"|\bcurl\b|\bwget\b|invoke-webrequest|invoke-restmethod|\biwr\b|\birm\b"
    r"|invoke-expression|\biex\b|\|\s*(sh|bash)\b)",
    re.IGNORECASE,
)


class CommandClass(Enum):
    AUTO = "自動"
    PLAN_APPROVED = "計画で許可"
    ASK = "個別承認"
    DENY = "拒否"


# 自動で実行してよい読み取り専用コマンド。ここに無いオプションが付いたものは個別承認にする。
_AUTO_OPTIONS = {
    "git status": {"-s", "--short", "-b", "--branch", "--porcelain"},
    "git diff": {"--stat", "--cached", "--staged", "--name-only", "--name-status", "--"},
    "git log": {"--oneline", "--stat", "--name-only", "--name-status", "-n", "--"},
    "ls": {"-l", "-a", "-la", "-al", "-force", "-name"},
    "dir": {"-force", "-name"},
    "pwd": set(),
}
# ( ) { } $ ; などは PowerShell が式として評価し得るため、文字の種類から制限する
_AUTO_CHARS = re.compile(r"[\w./\-~^ ]+")

# パッケージの操作に使うコマンド
_INSTALL = {
    "pip", "pip3", "pipx", "npm", "npx", "yarn", "pnpm",
    "apt", "apt-get", "dnf", "yum", "brew", "choco",
    "winget", "scoop", "poetry", "uv", "conda",
}
_ENV = re.compile(r"\$(?:\w+|\{[^}]*\}|\([^)]*\))|%[^%\s]+%|![^!\s]+!")
_META = re.compile(r"[;&|`<>]|\r|\n")
_LISTING = {"ls", "dir", "gci", "get-childitem"}
_LIST_CHARS = re.compile(r"[\w./\\:\-~ \"']+")
# 監視（guard/sitecustomize.py）が効く Python のテスト・検証だけを、計画の承認でまとめて許可する
_PYTHON = {"python", "python3", "py"}


def _head_and_args(command: str) -> tuple:
    words = [a or b for a, b in re.findall(r"[\"']([^\"']*)[\"']|([^\s\"']+)", command)]
    n = 2 if words and words[0].lower() == "git" else 1
    return " ".join(words[:n]).lower(), words[n:]


def _is_listing(command: str) -> bool:
    """フォルダの一覧だけを行うコマンドか（連結・展開・再帰を含まない）"""
    if not _LIST_CHARS.fullmatch(command):
        return False
    head, args = _head_and_args(command)
    return head in _LISTING and all(a.lower() in _AUTO_OPTIONS["ls"] for a in args if a.startswith("-"))


def _is_auto(command: str, scope: AccessScope) -> bool:
    """呼び出し側で、範囲外のパスを含まないことを確認済みとする"""
    if _is_listing(command):
        # env: や hklm: など、ファイル以外の一覧は個別承認にする
        return not any(re.match(r"\w{2,}:", a) for a in _head_and_args(command)[1])
    if not _AUTO_CHARS.fullmatch(command):
        return False
    head, args = _head_and_args(command)
    if head not in _AUTO_OPTIONS:
        return False
    return all(a.lower() in _AUTO_OPTIONS[head] or (head == "git log" and re.fullmatch(r"-\d+", a))
               for a in args if a.startswith("-"))


def _plan_can_preapprove(command: str) -> bool:
    """Python のテスト・検証だけを対象にする（WR-07-03）。削除・git・パッケージ操作は、計画にあっても個別承認"""
    if _META.search(command) or _ENV.search(command) or re.search(r"[(){}@$]", command):
        return False
    try:
        words = shlex.split(command, posix=False)
    except ValueError:
        return False
    head, args = words[0].lower(), words[1:]
    if head == "pytest":
        return True
    if head not in _PYTHON or not args:
        return False
    if args[0] == "-m":
        return len(args) > 1 and args[1].lower() in {"pytest", "unittest", "compileall"}
    return args[0].lower().endswith(".py")


def classify(command: str, root, approved=()) -> CommandClass:
    """承認の区分を決める（WR-07-01, WR-12-02/03）。root は作業フォルダ、または AccessScope。
    判定できないものは個別承認にする。"""
    scope = as_scope(root)
    command = command.strip()
    if BLOCKED_COMMANDS.search(command):
        return CommandClass.DENY
    if outside_paths(command, scope):
        # 範囲外は拒否する。一覧（ls / dir）だけは、ユーザーが承認すれば実行できる
        return CommandClass.ASK if _is_listing(command) else CommandClass.DENY
    if command and _is_auto(command, scope):
        return CommandClass.AUTO
    if command in approved and _plan_can_preapprove(command):
        return CommandClass.PLAN_APPROVED
    return CommandClass.ASK


def is_package_command(command: str) -> bool:
    """パッケージの操作か。承認後は、作業フォルダ外の環境へ書き込むため監視の対象から外す"""
    if _META.search(command):
        return False
    words = command.lower().split()
    if words[:1] and words[0] in _PYTHON and words[1:2] == ["-m"]:
        words = words[2:]
    return bool(words) and re.sub(r"\.exe$", "", words[0]) in _INSTALL | {"ensurepip"}
