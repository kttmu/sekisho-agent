"""
send_gate.py
AIに送る全文を送信の直前に検査し、機密情報の可能性がある部分を画面で承認してから送る（WR-17）。送る前に記録する（WR-18）。

  Inspector : 送信文から検出項目を探す（外部とは通信しない）
  SendGate  : AIクライアントを包む。Agent と ProjectPlanner は、これを通してだけ送信する

形や語による検査のため、見落としと誤検出がある。検出がないことは「機密情報なし」を意味しない。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from access_scope import glob_match
from send_log import SendLog

KEY, ASSIGN, CONNECTION, EMAIL, PHONE, CARD, MYNUMBER, WORD = (
    "秘密鍵・トークン", "パスワードの代入", "接続文字列", "メールアドレス", "電話番号", "クレジットカード番号", "マイナンバー", "社外秘の語")
CONCEALED = {KEY, ASSIGN, CONNECTION, CARD, MYNUMBER}  # 画面でも初めは隠す種類
DESTINATIONS = {"copilot": "Microsoft 365 Copilot Chat", "claude": "Claude Code CLI"}
MAX_PLACES = 5
CONTEXT = 60


class SendDeclined(Exception):
    """ユーザーが送信を認めなかった、または確認できなかったため、何も送っていない"""


# ===================== 検査 =====================

# 全角の英数字と記号を、位置を変えずに半角へそろえる
_WIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)} | {0x3000: 0x20, 0x2212: 0x2D, 0x2010: 0x2D, 0x30FC: 0x30FC}
_L, _R = r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"  # 日本語に隣接していても区切りとみなす

_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_KEY_ROW = re.compile(r"(?:[^\n]{0,200}?[:-]?\d+[:-] ?|[+\- ])?[A-Za-z0-9+/=]*")
_TOKENS = re.compile(_L + r"(?:(?:AKIA|ASIA)[0-9A-Z]{16}" + _R + r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}"
                     r"|glpat-[\w-]{15,}|xox[abeprs]-[A-Za-z0-9-]{10,}|AIza[\w-]{35}|sk-[\w-]{20,}"
                     r"|(?<!-)eyJ[\w-]{10,4000}\.[\w-]{10,4000}\.[\w-]*|MII[A-Za-z0-9+/]{40,}={0,2})", re.ASCII)
_TOKEN_VALUES = re.compile(r"(?i)(?:\b(?:AccountKey|SharedAccessKey|SharedAccessSignature)\s*=\s*|\bBearer\s+)([\w+/=.~%&-]{20,})", re.ASCII)

_SECRET_NAME = (r"(?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret|private[_-]?key"
                r"|credentials?|パスワード|暗証番号|秘密鍵|シークレット|トークン)")
_QUOTED_VALUE = re.compile(r"(?i)" + _SECRET_NAME + r"[\w-]*[\"']?\]?\s*(?::\s*\w+\s*)?(?:=>|:=|==?|:)\s*[rbuf]?(\"[^\"\n]{4,}\"|'[^'\n]{4,}')")
_PLAIN_VALUE = re.compile(r"(?i)" + _SECRET_NAME + r"[\w-]*(\s*)(=|:)(\s*)([^\s\"'`,;(){}\[\]<>]{4,})")
_SPOKEN_VALUE = re.compile(r"(?:パスワード|暗証番号|シークレット|トークン)\s*(?:は|が|→)\s*[「『\"']?([!-~]{4,})")
_CLI_VALUE = re.compile(r"(?i)--(?:password|passwd|token|secret|api-?key)[= ]([^\s\"']{4,})")
_DUMMY = re.compile(r"(?i)x+|\*+|\.+|-+|[•●]+|.*\$\{?\w.*|%\w+%|\{.*\}|<.*>|(?:os\.|process\.|env\.|self\.|this\.|config\.|settings\.).*"
                    r"|your[_-].*|example.*|dummy.*|changeme|none|null|true|false|undefined|str|string|int|bool|bytes|any|optional.*"
                    r"|(?:password|passwd|pwd|secret|token|api[_-]?key|credentials?)s?")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_.]*")
_URL_LOGIN = re.compile(r"(?i)" + _L + r"[a-z][a-z0-9+.-]{0,20}://[^\s:/@\"']{0,200}:([^\s@/\"']{2,200})@")

_EMAIL = re.compile(r"(?<![\w.%+-])[A-Za-z0-9][\w.%+-]{0,63}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}(?![\w-])", re.ASCII)
_EMAIL_SAMPLE = re.compile(r"(?i)git@.*|.*@(?:.*\.)?(?:example(?:\.(?:com|org|net|jp|co\.jp))?|.*\.(?:invalid|test|example|localhost))")
_PHONE = re.compile(r"(?<![\w.-])(?:0\d{1,4}-\d{1,4}-\d{3,4}|0\d{1,4}\(\d{1,4}\)\d{3,4}|\(0\d{1,4}\) ?\d{1,4}-\d{3,4}|0[789]0\d{8}"
                    r"|\+81[- ]?\d{1,4}[- ]?\d{1,4}[- ]?\d{3,4})(?![\w-])", re.ASCII)
_CARD = re.compile(r"(?<![\w.-])[3-6]\d{3}(?:[ -]?\d){10,12}(?![\w-])", re.ASCII)
_MYNUMBER = re.compile(r"(?<![\w.-])(?<!\d )\d{4}[ -]?\d{4}[ -]?\d{4}(?![\w-]| \d)", re.ASCII)
_TIMESTAMP = re.compile(r"(?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:[01]\d|2[0-3])[0-5]\d")


def _digits(s: str) -> list:
    return [int(c) for c in s if c.isdigit()]


def _luhn(s: str) -> bool:
    ds = _digits(s)[::-1]
    return len(set(ds)) > 1 and sum(d if i % 2 == 0 else sum(divmod(d * 2, 10)) for i, d in enumerate(ds)) % 10 == 0


def _mynumber(s: str) -> bool:
    *body, check = _digits(s)
    if len(set(body)) == 1:
        return False
    r = sum(d * (n + 1 if n <= 6 else n - 5) for n, d in enumerate(reversed(body), 1)) % 11
    return check == (0 if r <= 1 else 11 - r)


@dataclass
class Finding:
    kind: str
    value: str
    start: int
    end: int


class Inspector:
    def __init__(self, words: Iterable[str] = ()):
        folded = {w.strip().translate(_WIDTH) for w in words if w.strip()}
        self._words = re.compile("|".join(re.escape(w) for w in sorted(folded, key=len, reverse=True)), re.IGNORECASE) if folded else None

    def inspect(self, text: str) -> list:
        """検出項目を、位置の順に、重なりなしで返す。値は送信文そのままの文字列"""
        flat = text.translate(_WIDTH)
        spans = []

        def add(kind: str, start: int, end: int) -> None:
            if end > start:
                spans.append((start, end, kind))

        for m in _KEY_BEGIN.finditer(flat):
            add(KEY, m.start(), self._key_end(flat, m.end()))
        for m in _TOKENS.finditer(flat):
            add(KEY, *m.span())
        for m in _TOKEN_VALUES.finditer(flat):
            add(KEY, *m.span(1))
        for m in _URL_LOGIN.finditer(flat):
            if not _DUMMY.fullmatch(m.group(1)):
                add(CONNECTION, *m.span(1))
        for m in _QUOTED_VALUE.finditer(flat):
            value = m.group(1)[1:-1]
            if value.isascii() and " " not in value and not _DUMMY.fullmatch(value):
                add(ASSIGN, m.start(1) + 1, m.end(1) - 1)
        for m in _PLAIN_VALUE.finditer(flat):
            if self._is_plain_secret(flat, m):
                add(ASSIGN, *m.span(4))
        for pattern in (_SPOKEN_VALUE, _CLI_VALUE):
            for m in pattern.finditer(flat):
                value = m.group(1).rstrip("」』\"'.,")
                if not _DUMMY.fullmatch(value):
                    add(ASSIGN, m.start(1), m.start(1) + len(value))
        for m in _EMAIL.finditer(flat):
            if not _EMAIL_SAMPLE.fullmatch(m.group(0)):
                add(EMAIL, *m.span())
        for m in _PHONE.finditer(flat):
            if 10 <= len(_digits(m.group(0))) <= 12:
                add(PHONE, *m.span())
        for m in _CARD.finditer(flat):
            if _luhn(m.group(0)):
                add(CARD, *m.span())
        for m in _MYNUMBER.finditer(flat):
            if _mynumber(m.group(0)) and not _TIMESTAMP.fullmatch(m.group(0)):
                add(MYNUMBER, *m.span())
        if self._words:
            for m in self._words.finditer(flat):
                add(WORD, *m.span())

        out: list = []
        for start, end, kind in sorted(spans, key=lambda s: (s[0], -s[1])):
            if out and start < out[-1].end:
                if end > out[-1].end:  # 一部だけ重なる場合は、広い範囲を1件にする
                    out[-1].end, out[-1].value = end, text[out[-1].start:end]
                continue
            out.append(Finding(kind, text[start:end], start, end))
        return out

    @staticmethod
    def _key_end(flat: str, pos: int) -> int:
        """秘密鍵の終わり。終了行がなければ、鍵の本体らしい行が続く所まで"""
        m = _KEY_END.search(flat, pos, pos + 10_000)
        if m:
            return m.end()
        while pos < len(flat):
            stop = flat.find("\n", pos + 1)
            stop = len(flat) if stop < 0 else stop
            row = flat[pos:stop].strip()
            if row and (not _KEY_ROW.fullmatch(row) or len(re.split(r"[: ]", row)[-1]) < 16):
                break
            pos = stop
        return pos

    @staticmethod
    def _is_plain_secret(flat: str, m) -> bool:
        before, sign, after, value = m.groups()
        if _DUMMY.fullmatch(value) or not value.isascii() or value.startswith(("=", ">", "/", "//")):
            return False
        if not _IDENTIFIER.fullmatch(value):
            return True
        # 英字だけの値は、変数や型の名前と区別できない。設定ファイルの1行の形をしている場合だけ対象にする
        line_end = flat.find("\n", m.end())
        rest = flat[m.end():len(flat) if line_end < 0 else line_end]
        config = not rest.strip() and "." not in value
        return config and ((sign == "=" and not before and not after) or (sign == ":" and not before and bool(after)))


# ===================== 場所 =====================

_FILE_HEAD = re.compile(r"(.+?) \(全\d+行 / \d+-\d+行目\)$|(.+?)（全\d+行のうち該当する行）$"
                        r"|\[symbol\] (.+?) (?:class|function|async_function) \S+$")
_RAW_HEAD = re.compile(r"--- (.+) \(\d+ lines\) ---$")
_ROW = re.compile(r"(\d+): ")
_SEARCH_ROW = re.compile(r"(.+?)([:-])(\d+)\2 ")


def locate(text: str) -> list:
    """送信文の各行の出どころ [(ファイル名または見出し, 行番号 or None)]。表示用で、特定できない行は見出しを返す"""
    out, title, path, raw = [], "指示とルール", "", 0
    for line in text.split("\n"):
        head, raw_head = _FILE_HEAD.match(line), _RAW_HEAD.match(line)
        if raw_head:
            path, raw = raw_head.group(1), 1
            out.append((path, None))
            continue
        if head:
            path, raw = next(g for g in head.groups() if g), 0
            out.append((path, None))
            continue
        if line.startswith("【") or line.startswith("[[RESULT]]") or line.startswith("終了コード: ") or line.startswith("[history]"):
            path, raw = "", 0
            title = ("コマンドの出力" if line.startswith("終了コード") else "操作の結果" if line.startswith("[[RESULT")
                     else "操作の履歴" if line.startswith("[history]") else line[1:].split("】")[0][:30])
            out.append((title, None))
            continue
        row = _ROW.match(line)
        if raw:
            out.append((path, raw))
            raw += 1
        elif path and row:
            out.append((path, int(row.group(1))))
        elif title == "操作の結果" and _SEARCH_ROW.match(line):
            m = _SEARCH_ROW.match(line)
            out.append((m.group(1), int(m.group(3))))
        else:
            if line.strip() and path and not line.startswith("..."):
                path = ""
            out.append((path or title, None))
    return out


def _ranges(numbers: Iterable[int]) -> str:
    out: list = []
    for n in sorted(set(numbers)):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in out)


def conceal(kind: str, value: str) -> str:
    """画面に出す表示。鍵とパスワードなどは、先頭の最大4文字だけを見せる"""
    if kind not in CONCEALED:
        return value
    head = value.split("\n")[0]
    return head[:min(4, len(value) // 4)] + "●●●●"


# ===================== 送信の窓口 =====================

@dataclass
class _Request:
    """1つの依頼の間だけ覚えておく選択（WR-17-06, WR-17-08）"""
    key: object = None
    masks: dict = field(default_factory=dict)  # 値 -> 伏せ字
    keeps: set = field(default_factory=set)
    files: set = field(default_factory=set)    # 送ることを承認したファイル
    kinds: dict = field(default_factory=dict)  # 伏せ字 -> 種類


class SendGate:
    def __init__(self, client, tools, emit: Callable[..., None] = lambda *a, **k: None,
                 confirm_paths: Iterable[str] = (), words: Iterable[str] = (), review_every: bool = False):
        self.client, self.tools, self.emit = client, tools, emit
        self.confirm_paths = [p for p in confirm_paths if p.strip()]
        self.inspector = Inspector(words)
        self.review_every = review_every
        self._request = _Request()
        self._count = 0        # 伏せ字の番号。同じチャットで別の値に同じ番号を使わないよう、増やし続ける
        self._cleared = None   # 送ってよい文面
        self.log = SendLog(tools.root)
        self.sent: dict = {}   # 指示1回の間に送ったファイル -> 行番号
        if hasattr(client, "prompt_filter"):
            client.prompt_filter = self._only_cleared  # 検査を通らない送信を拒否する

    def __getattr__(self, name):
        if name == "client":
            raise AttributeError(name)
        return getattr(self.client, name)

    def begin(self, key=None) -> None:
        """依頼の始まり。前の依頼での選択を忘れる。同じ key が続く間は、同じ依頼とみなす"""
        if key is None:
            self.sent = {}
        if key is None or key != self._request.key:
            self._request = _Request(key)

    def _only_cleared(self, prompt: str) -> str:
        if self._cleared is None or prompt != self._cleared:
            raise SendDeclined("検査していない内容のため、送信しませんでした")
        return prompt

    def ask_blocks(self, prompt: str, new_chat: bool = False):
        self._cleared = None
        try:
            cleared = self._review(prompt)
        except SendDeclined:
            raise
        except Exception as e:  # 検査に失敗したものは送らない（WR-17-09）
            raise SendDeclined(f"送信前の検査に失敗したため、送信しませんでした（{type(e).__name__}: {e}）") from e
        self._record(cleared)
        self._cleared = cleared
        try:
            return self.client.ask_blocks(cleared, new_chat=new_chat)
        finally:
            self._cleared = None

    # ---------- 記録（WR-18） ----------
    def _record(self, text: str) -> None:
        """送る直前に記録する。記録できなければ送らない（WR-18-04）"""
        try:
            files: dict = {}
            for name, number in locate(text):
                if number:
                    files.setdefault(name, set()).add(number)
            files = {self._clean(name): numbers for name, numbers in files.items()}
            counts: dict = {}
            for f in self.inspector.inspect(text):
                counts[f.kind, "keep"] = counts.get((f.kind, "keep"), 0) + 1
            for mask, kind in self._request.kinds.items():
                if mask in text:
                    counts[kind, "mask"] = counts.get((kind, "mask"), 0) + text.count(mask)
            mode = getattr(self.client, "mode", None)
            self.log.append(DESTINATIONS.get(mode, "接続なし（台本）"), text,
                            [{"path": p, "lines": _ranges(n)} for p, n in files.items()],
                            [{"kind": k, "count": n, "choice": c} for (k, c), n in counts.items()])
        except Exception as e:
            raise SendDeclined(f"送信の記録を書き込めないため、送信しませんでした（{type(e).__name__}: {e}）") from e
        for name, numbers in files.items():
            self.sent.setdefault(name, set()).update(numbers)

    def _clean(self, name: str) -> str:
        """ファイル名に、そのまま送ると決めた値が含まれていれば、記録には残さない（WR-18-02）"""
        for f in reversed(self.inspector.inspect(name)):
            name = name[:f.start] + "〔検出した値〕" + name[f.end:]
        return name

    def sent_summary(self) -> str:
        """指示1回で送ったファイルの一覧（WR-18-05）"""
        return "送ったファイル: " + "、".join(f"{p}（{_ranges(n)}行）" for p, n in self.sent.items()) if self.sent else ""

    # ---------- 検査と承認 ----------
    def _review(self, prompt: str) -> str:
        req, first = self._request, True
        while True:
            text = self._mask(prompt)
            found = self.inspector.inspect(text)
            unknown = [f for f in found if f.value not in req.keeps]
            files = [f for f in self._confirm_files(text) if f not in req.files]
            if not (unknown or files or (self.review_every and first)):
                known = sum(1 for f in found if f.value in req.keeps), sum(text.count(m) for m in req.masks.values())
                if first and any(known):
                    self.emit("status", text=f"前の選択を使って送信します（そのまま {known[0]}件 / 伏せ字 {known[1]}件）")
                return text
            first = False
            self._ask(text, unknown, files)

    def _ask(self, text: str, unknown: list, files: list) -> None:
        approve = getattr(self.tools.approver, "approve_send", None)
        if approve is None:
            raise SendDeclined("送信内容を確認する手段がないため、送信しませんでした")
        rows, starts = locate(text), [0]
        for line in text.split("\n"):
            starts.append(starts[-1] + len(line) + 1)
        items: dict = {}
        for f in unknown:
            line = next(i for i in range(len(starts) - 1) if f.start < starts[i + 1])
            name, number = rows[line]
            item = items.setdefault(f.value, {"kind": f.kind, "value": f.value, "shown": conceal(f.kind, f.value), "count": 0,
                                              "places": [], "context": self._context(text, unknown, f, starts[line], starts[line + 1] - 1)})
            item["count"] += 1
            place = f"{name}:{number}" if number else name
            if place not in item["places"] and len(item["places"]) < MAX_PLACES:
                item["places"].append(place)
        listed = [{"path": p, "lines": _ranges(n for name, n in rows if name == p and n)} for p in files]
        choices = approve(list(items.values()), listed, self._preview(text, unknown), len(text))
        if choices is None:
            raise SendDeclined("送信しませんでした。続けるには、もう一度指示するか「再開」してください")
        for value, choice in zip(items, choices, strict=True):
            if choice == "keep":
                self._request.keeps.add(value)
            else:  # 分からない選択は、伏せる側に倒す
                self._count += 1
                self._request.masks[value] = mask = f"〔伏せ字{self._count}〕"
                self._request.kinds[mask] = items[value]["kind"]
        self._request.files.update(files)

    def _mask(self, text: str) -> str:
        """伏せると決めた値を置き換える。検査で見つからない場所にある同じ値も、ありふれた語でなければ置き換える"""
        masks = self._request.masks
        if not masks:
            return text
        for value in sorted(masks, key=len, reverse=True):
            if len(value) >= 6 and not re.fullmatch(r"[a-z]+", value):
                text = text.replace(value, masks[value])
        for f in reversed(self.inspector.inspect(text)):
            if f.value in masks:
                text = text[:f.start] + masks[f.value] + text[f.end:]
        for value, mask in masks.items():
            if mask in text:  # チャットを切り替えると既読の記録が消えるため、伏せて送るたびに登録する（WR-17-07）
                self.tools.hide(value, mask)
        return text

    def _confirm_files(self, text: str) -> list:
        """確認が必要なファイルのうち、送信文に名前が出るもの。中身の有無は区別せず、広めに確認する（WR-17-08）"""
        if not self.confirm_paths:
            return []
        out, text = [], text.replace("\\", "/")
        for base in self.tools.scope.bases:
            for dp, dns, fns in os.walk(base):
                dns[:] = [d for d in dns if d not in (".git", ".sekisho", ".m365agent", "node_modules", "__pycache__")]
                for fn in fns:
                    p = Path(dp) / fn
                    rel = p.relative_to(base).as_posix()
                    name = self.tools.rel(p)
                    if any(glob_match(c, rel) for c in self.confirm_paths) and name in text:
                        out.append(name)
        return sorted(out)

    @staticmethod
    def _preview(text: str, findings: list) -> str:
        for f in reversed(findings):
            text = text[:f.start] + "●●●●" + text[f.end:]
        return text

    @staticmethod
    def _context(text: str, findings: list, target: Finding, start: int, end: int) -> str:
        """検出した部分の前後の文。同じ行にある、ほかの検出項目も隠す"""
        end = max(end, target.end)
        out, pos = "", max(start, target.start - CONTEXT)
        for f in findings:
            if f.end <= pos or f.start >= min(end, target.end + CONTEXT):
                continue
            out += text[pos:max(f.start, pos)] + conceal(f.kind, f.value)
            pos = f.end
        return (out + text[pos:min(end, target.end + CONTEXT)]).strip()
