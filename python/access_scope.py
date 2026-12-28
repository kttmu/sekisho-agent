"""
access_scope.py
アクセスしてよい範囲（作業フォルダと、事前に登録したフォルダ）と、内容を読み取らせないファイルの判定。
ファイル操作・コマンド・Claude Code CLI のすべてが、この範囲に従う（WR-12, WR-13-03）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Optional

ALWAYS_DENIED = ("**/.env*",)


def _glob_regex(pattern: str) -> re.Pattern:
    """** は任意の階層、* と ? は1階層の中だけに一致する"""
    out, i = "", 0
    pattern = pattern.replace("\\", "/").lstrip("/")
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        else:
            c = pattern[i]
            out, i = out + ("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c)), i + 1
    return re.compile(out + r"\Z", re.IGNORECASE)


def glob_match(pattern: str, rel: str) -> bool:
    """/ を含まないパターンは、どの階層のファイル名にも一致する"""
    if "/" not in pattern.replace("\\", "/"):
        pattern = "**/" + pattern
    return bool(_glob_regex(pattern).match(rel))


class AccessScope:
    def __init__(self, root, allowed: Iterable = (), read_deny: Iterable[str] = ()):
        self.root = Path(root).resolve()
        self.extra: list = []     # 作業フォルダのほかにアクセスしてよいフォルダ
        self.problems: list = []  # 登録できなかったものと、その理由
        self.read_deny = list(ALWAYS_DENIED) + [p for p in read_deny if p.strip()]
        self._deny = [_glob_regex(p if "/" in p.replace("\\", "/") else "**/" + p) for p in self.read_deny]
        for item in allowed:
            if str(item).strip():
                self._add(str(item).strip())

    def _add(self, item: str) -> None:
        p = Path(item)
        if not p.is_absolute():
            return self.problems.append(f"{item}（絶対パスで指定してください）")
        try:
            p = p.resolve()
            if not p.is_dir():
                return self.problems.append(f"{item}（フォルダがありません）")
        except OSError as e:
            return self.problems.append(f"{item}（{e}）")
        if p == Path(p.anchor) or p in self.root.parents:
            return self.problems.append(f"{item}（作業フォルダの親、またはドライブ全体は登録できません）")
        if p != self.root and self.root not in p.parents and p not in self.extra:
            self.extra.append(p)

    @property
    def bases(self) -> list:
        return [self.root, *self.extra]

    def base_of(self, path) -> Optional[Path]:
        """path が属する許可フォルダ。範囲外なら None。リンクの先で判定する"""
        try:
            p = (self.root / path).resolve()
        except (OSError, ValueError, RuntimeError):
            return None
        return next((b for b in self.bases if p == b or b in p.parents), None)

    def contains(self, path) -> bool:
        return self.base_of(path) is not None

    def is_denied(self, path) -> bool:
        """内容を読み取らせないファイルか"""
        base = self.base_of(path)
        if base is None:
            return True
        rel = (self.root / path).resolve().relative_to(base).as_posix()
        return any(r.match(rel) for r in self._deny)

    def display(self, path: Path) -> str:
        """画面とAIに示すパス。作業フォルダ内は相対パス、登録したフォルダは絶対パス"""
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.as_posix()


def as_scope(root) -> AccessScope:
    return root if isinstance(root, AccessScope) else AccessScope(root)


# ---------- コマンドに書かれたパス ----------
_QUOTED = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_HOME_VARS = re.compile(r"(?i)\$(?:\{?env:)?\{?(?:home|userprofile|homepath|homedrive|onedrive\w*|appdata|localappdata"
                        r"|public|systemdrive)\b|%(?:userprofile|homepath|homedrive|onedrive\w*|appdata|localappdata|public|systemdrive)%")
_URL = re.compile(r"(?i)^(?!file:)[a-z][a-z0-9+.\-]+://")
_CD_UP = re.compile(r"(?i)^(?:cd|chdir)(?:\.\.|\\|/)")


def _is_outside(token: str, scope: AccessScope) -> bool:
    token = re.sub(r"^-[\w-]+:(?=.)", "", token)          # -Path:..\x
    token = re.sub(r"(?i)^(?:microsoft\.powershell\.core\\)?filesystem::", "", token)
    token = re.sub(r"(?i)^file:/*", "/" if os.name != "nt" else "", token)
    if not token or _URL.match(token):
        return False
    if token.startswith("~") or _CD_UP.match(token) or re.match(r"^-\w\.\.(?:[\\/]|$)", token):
        return not (token.startswith("~") and re.match(r"^~\d*$", token) and token != "~")
    if os.name == "nt":
        if re.match(r"^/[A-Za-z?]{1,3}$", token):         # dir /s のようなオプション
            return False
        if re.match(r"^[A-Za-z]:", token) and not re.match(r"^[A-Za-z]:(?:[\\/]|$)", token):
            return os.path.exists(token[:2] + "\\")       # C:foo（ドライブごとの現在位置）
    path = token.replace("\\", "/") if os.name == "nt" else token
    if re.match(r"^[A-Za-z]:$", path):
        return True
    if ".." in path.split("/") or path.startswith("/") or re.match(r"^[A-Za-z]:/", path):
        return not scope.contains(re.split(r"[*?\[]", path)[0] or path)
    try:  # 作業フォルダの中から外を指すリンク
        return (scope.root / path).exists() and not scope.contains(path)
    except (OSError, ValueError):
        return False


def outside_paths(command: str, scope: AccessScope) -> list:
    """コマンドに書かれた、アクセスできない場所。文字列から分かる範囲だけを調べる"""
    text = command.replace("`", "")
    found = [m.group(0) for m in _HOME_VARS.finditer(text)]

    def quoted(m) -> str:
        inner = m.group(1) if m.group(1) is not None else m.group(2)
        looks_like_path = re.match(r"^(?:[A-Za-z]:[\\/]|\\\\|/|\.\.)", inner)
        if looks_like_path and not _is_outside(inner, scope):
            return " "  # 空白を含む、許可済みのパス
        return " " + inner + " "
    text = _QUOTED.sub(quoted, text)
    for token in re.split(r"[\s;|&<>(){},=\"'\[\]]+", text):
        if token and _is_outside(token, scope):
            found.append(token)
    return list(dict.fromkeys(found))
