"""
reply_parser.py
AIの返信から、操作・質問・完了報告を取り出す（画面操作・ファイル操作には依存しない）。

  [[NOTE]]        進め方の説明（0〜1件。処理は止めない）
  [[ACTION 名前]] 操作（件数の制限と実行の可否は Agent が判断する）
  [[ASK]]         質問（question: / option:）
  [[DONE]]        完了報告

コードブロックの範囲を先に確定し、その外側にある見出しだけを数える（WR-04-03）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

KEYS = ("path", "start", "end", "pattern", "glob", "context")
READ_ONLY = ("list_files", "read_file", "search")
MAX_OPTIONS = 4
NOTE_LIMIT = 200

# Copilotの画面では、コードブロックの先頭に言語名やコピー表示が出る（innerTextに混ざる）
LANG_LABELS = {
    "python", "javascript", "typescript", "json", "html", "css", "bash", "powershell",
    "shell", "sql", "yaml", "yml", "xml", "markdown", "text", "plaintext", "plain text",
    "c", "cpp", "c++", "csharp", "c#", "java", "go", "rust", "ruby", "php", "batch",
    "cmd", "ini", "toml", "diff", "matlab", "code", "copy", "コピー",
}

_MARK = re.compile(r"\[\[\s*(?:ACTION\s+(?P<name>\w+)|(?P<kind>DONE|ASK|NOTE|RESULT))\s*\]\]")
_FENCE_OPEN = re.compile(r"^\s*(`{3,})[^`]*$")
_KEY_AT_START = re.compile(r"(?:" + "|".join(KEYS) + r")\s*[:：]")
_KEY_SPLIT = re.compile(r"\b(" + "|".join(KEYS) + r")\s*[:：]\s*")
_ASK_SPLIT = re.compile(r"(?:^|(?<=\s))(question|option)\s*[:：]\s*")


@dataclass
class Action:
    name: str
    params: dict = field(default_factory=dict)
    block: Optional[str] = None

    @property
    def is_read_only(self) -> bool:
        return self.name in READ_ONLY

    @property
    def blocks(self) -> list:
        return [] if self.block is None else [self.block]


@dataclass
class Reply:
    kind: str  # actions / ask / done / text / invalid
    text: str = ""
    note: str = ""
    actions: list = field(default_factory=list)
    question: str = ""
    options: list = field(default_factory=list)


class _Invalid(Exception):
    pass


def clean_text(s: str) -> str:
    """画面由来の揺れ（改行コード・NBSP・先頭の「Copilot said:」）を除く"""
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    return re.sub(r"^\s*(Copilot\s*said\s*[:：]?|Copilot\s*の発言\s*[:：]?)\s*", "", s)


def norm_block(code: str) -> str:
    """インデントと先頭の空行（挿入時の区切り）は変えず、改行コードの統一と末尾の改行除去だけ行う"""
    return code.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").rstrip("\n")


def _strip_value(v: str) -> str:
    return v.strip().strip("`\"'「」").strip()


def scan_fences(text: str):
    """(コードブロック一覧[(開始行, 終了行, 内容)], 閉じていないブロックの開始行 or None) を返す。
    開始と同じ個数以上の ` だけの行を終了とする（WR-04-01）"""
    lines = text.split("\n")
    found, start, ticks = [], None, 0
    for i, line in enumerate(lines):
        if start is None:
            m = _FENCE_OPEN.match(line)
            if m:
                start, ticks = i, len(m.group(1))
        elif re.fullmatch(r"\s*`{%d,}\s*" % ticks, line):
            found.append((start, i, norm_block("\n".join(lines[start + 1:i]))))
            start = None
    return found, start


def extract_text_blocks(text: str) -> list:
    """本文から ``` で囲まれたブロックを取り出す（DOMから取れない場合の予備）"""
    return [code for _, _, code in scan_fences(clean_text(text))[0]]


class ReplyParser:
    def parse(self, answer: str, dom_blocks: Optional[list] = None) -> Reply:
        text = clean_text(answer)
        try:
            return self._parse(self._unwrap(text), dom_blocks or [])
        except _Invalid as e:
            return Reply("invalid", text=str(e))

    # ---------- 見出しの検出 ----------
    @staticmethod
    def _unwrap(text: str) -> str:
        """返信全体が1つのコードブロックに入っている場合は、外側の囲みを外す"""
        fences, open_line = scan_fences(text)
        lines = text.split("\n")
        first = fences[0][0] if fences else open_line
        if first is None or _MARK.search("\n".join(lines[:first])):
            return text
        inside = next((x for x in lines[first + 1:] if x.strip()), "")
        if not _MARK.match(inside.strip()):
            return text
        if len(fences) == 1 and open_line is None and not "".join(lines[fences[0][1] + 1:]).strip():
            return "\n".join(lines[first + 1:fences[0][1]])
        raise _Invalid("返信全体がコードブロックに入っています。見出しはコードブロックの外に書いてください")

    @staticmethod
    def _mask(text: str, dom_blocks: list) -> str:
        """コードの部分を空白にした、同じ長さの文字列を返す"""
        lines = text.split("\n")
        fences, open_line = scan_fences(text)
        hidden = {i for a, b, _ in fences for i in range(a, b + 1)}
        if open_line is not None:
            hidden |= set(range(open_line, len(lines)))
        if dom_blocks and not fences:  # 画面の文字列には囲みが残らないため、内容で見分ける
            code = {x.strip() for b in dom_blocks for x in norm_block(b).split("\n")}
            seen_action = False
            for i, line in enumerate(lines):
                if seen_action and _MARK.search(line) and line.strip() in code:
                    hidden.add(i)
                seen_action = seen_action or bool(_MARK.search(line))
        return "\n".join(" " * len(x) if i in hidden else x for i, x in enumerate(lines))

    @staticmethod
    def _unclosed(text: str, dom_blocks: list) -> bool:
        _, open_line = scan_fences(text)
        if open_line is None:
            return False
        # 画面から取得したコードの中にある囲みは、返信の囲みではない
        code = {x.strip() for b in dom_blocks for x in norm_block(b).split("\n")}
        return text.split("\n")[open_line].strip() not in code

    def _parse(self, text: str, dom_blocks: list) -> Reply:
        marks = list(_MARK.finditer(self._mask(text, dom_blocks)))
        for i, m in enumerate(marks):  # 結果まで自分で書いた返信は、その手前だけを使う
            if m.group("kind") == "RESULT":
                if i + 1 < len(marks):
                    raise _Invalid("[[RESULT]] は書かないでください。結果はこちらから送ります")
                text, marks = text[:m.start()], marks[:i]
                break
        if not marks:
            return Reply("text", text=text.strip())

        parts = [(m, text[m.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)])
                 for i, m in enumerate(marks)]
        by_kind = {k: [body for m, body in parts if m.group("kind") == k] for k in ("DONE", "ASK", "NOTE")}
        actions = [(m.group("name"), body) for m, body in parts if m.group("name")]
        note = " ".join(by_kind["NOTE"][0].split())[:NOTE_LIMIT] if by_kind["NOTE"] else ""

        if sum(map(bool, (actions, by_kind["ASK"], by_kind["DONE"]))) > 1:
            raise _Invalid("ACTION・ASK・DONE が混在しています")
        if by_kind["DONE"]:
            done = next(m for m, _ in parts if m.group("kind") == "DONE")
            return Reply("done", text=text[done.end():].strip(), note=note)
        if by_kind["ASK"]:
            if len(by_kind["ASK"]) > 1:
                raise _Invalid("質問は1回の返信につき1件にしてください")
            question, options = self._ask(by_kind["ASK"][0])
            return Reply("ask", note=note, question=question, options=options)
        if not actions:
            return Reply("text", text=note)
        if self._unclosed(text, dom_blocks):  # 途切れた返信は、読み取りも含めて実行しない（WR-04-04）
            raise _Invalid("コードブロックが閉じられていません")
        return Reply("actions", note=note, actions=[self._action(n, b, dom_blocks) for n, b in actions])

    # ---------- 見出しごとの中身 ----------
    @staticmethod
    def _ask(body: str):
        parts = _ASK_SPLIT.split(body)
        pairs = [(k, " ".join(v.split())) for k, v in zip(parts[1::2], parts[2::2])]
        question = next((v for k, v in pairs if k == "question"), "") or " ".join(parts[0].split())
        options = [v for k, v in pairs if k == "option" and v]
        if not question:
            raise _Invalid("[[ASK]] に question: がありません")
        if len(options) > MAX_OPTIONS:
            raise _Invalid(f"選択肢は{MAX_OPTIONS}件までにしてください")
        return question, options

    @staticmethod
    def _action(name: str, body: str, dom_blocks: list) -> Action:
        lines = body.split("\n")
        params: dict = {}
        code_start = len(lines)
        for i, line in enumerate(lines):
            s = line.strip()
            if not s:
                continue
            if not s.startswith("```") and _KEY_AT_START.match(s):
                parts = _KEY_SPLIT.split(s)  # ['', key, value, key, value ...]
                if not any(k in params for k in parts[1::2]):
                    params.update((k, _strip_value(v)) for k, v in zip(parts[1::2], parts[2::2]))
                    continue
                # 既出のキー = コードの一部とみなす（例: YAMLの path:）
            code_start = i
            break
        action = Action(name, params)
        if action.is_read_only:
            return action

        # コードは (1) 画面のDOM → (2) 囲まれた部分 → (3) 囲みが消えて「言語名＋コード」だけが残った部分、の順に探す
        zone = "\n".join(lines[code_start:])
        fences, open_line = scan_fences(zone)
        if len(dom_blocks) > 1 or len(fences) > 1:
            raise _Invalid("複数のコードブロックを検出しました")
        if dom_blocks:
            action.block = norm_block(dom_blocks[0])
        elif open_line is not None:
            raise _Invalid("コードブロックが閉じられていません")
        elif fences:
            action.block = fences[0][2]
        elif zone.strip():
            rest = zone.split("\n")
            while rest and not rest[0].strip():
                rest.pop(0)
            if rest and rest[0].strip().lower() in LANG_LABELS:
                rest.pop(0)
            action.block = norm_block("\n".join(rest))
        return action


def parse_reply(answer: str, dom_blocks: Optional[list] = None) -> dict:
    """操作を1件だけ受け付ける従来の形式（--selftest と既存の呼び出し用）。
      {"kind": "action", "name": str, "params": dict, "blocks": [str]} / done / text / ask / invalid"""
    r = ReplyParser().parse(answer, dom_blocks)
    if r.kind != "actions":
        return {"kind": r.kind, "text": r.question if r.kind == "ask" else r.text}
    if len(r.actions) != 1:
        return {"kind": "invalid", "text": "複数のACTIONまたはDONEが混在しています"}
    a = r.actions[0]
    return {"kind": "action", "name": a.name, "params": a.params, "blocks": a.blocks}
