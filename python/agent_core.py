"""
agent_core.py
エージェントの中核（Copilotの画面操作・VS Codeには依存しない）。

  Tools          : ファイル操作・検索・コマンド実行（承認・バックアップ・構文チェック付き）
  IndexedContext : 指示に関連するコードと履歴を添える
  Agent          : 「指示 → 返信を解析 → 操作を実行 → 結果を返す」の繰り返し（1タスク分）

返信の解析は reply_parser.py、コマンドの承認と実行は command_runner.py が担当する。

設計方針
  - AIは「提案」だけを行い、実行はこちら側で検証してから行う
  - 既存ファイルの変更は必ず Approver（承認者）を通す
  - 操作できるのは作業フォルダと、事前に登録したフォルダだけ（access_scope.py）。.git / .sekisho は書き込み禁止
  - 読み取りはまとめて実行できる。変更とコマンドは1回の返信につき1件だけ
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Callable, Optional

from access_scope import AccessScope, glob_match
from client_profile import profile_of
from command_runner import CommandRunner
from project_rules import ProjectRules
from reply_parser import ReplyParser
from send_gate import SendDeclined

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".idea",
             ".mypy_cache", ".pytest_cache", ".sekisho", ".m365agent", "copilot_debug"}
PROTECTED_DIRS = {".git", ".sekisho", ".m365agent"}  # .m365agent は改名前の保存フォルダ。残っていてもAIに触れさせない

MAX_READS = 5            # 1回の返信で実行する読み取りの件数（WR-02-01）
MAX_FORMAT_ERRORS = 2    # 同じチャットで訂正を求める連続回数（WR-02-04）
MAX_QUESTIONS = 3        # 1回の指示で質問できる回数（WR-05-03）
RULES_CHARS = 2000

SYSTEM_PROMPT = """あなたはVS Code上で動くコーディングエージェントです。作業フォルダ内のファイルを「アクション」で操作し、ユーザーのタスクを完了します。
【返信ルール】
- 1行目に [[ACTION 名前]] を書き、続けて「キー: 値」を1行ずつ書く。アクション以外の説明文は書かない。
- list_files / read_file / search は、1回の返信に5件まで続けて書ける。必要なものはまとめて読む。
- write_file / edit_lines / run_command は、1回の返信に1件だけ。コードやコマンドはコードブロック(```)を1つ付ける。内容に ``` を含む場合は、外側を4個以上の ` で囲む。
- 結果は次のメッセージで [[RESULT]] として届く。ファイルの内容を推測で書かない。
- 〔伏せ字1〕のような目印は、送信前に隠した値。元の値を推測せず、変更やコマンドにも書かない。
- 変更の前に read_file で現状と行番号を確認する（行番号付きで渡された部分は確認済み）。変更後はテストや実行で確かめる。
- 依頼が曖昧なときや大きな変更の前は、先頭に [[NOTE]] と、目的・前提・進め方を200字以内で書く。
- 選択によって成果物が大きく変わる場合だけ、アクションの代わりに質問する。調べれば分かることは質問しない。
[[ASK]]
question: 質問文
option: 選択肢（2〜4件。推奨を先頭に）
- 完了したら [[DONE]] の次の行から「結論・変更点・確認結果・未確認の点・次の提案」の順に日本語で報告する。確認していないことは、確認したと書かない。
【アクション】
list_files: path, glob(例: **/*.md) (どちらも省略可)
read_file: path, start, end (省略時は先頭から送れる分まで)
search: pattern(正規表現), path, glob, context(前後の行数。0〜5) (pattern以外は省略可)
write_file: path + コードブロック(ファイル全文。新規作成や、全行を読んだ小さいファイル用)
edit_lines: path, start, end + コードブロック(start〜end行目をブロックの内容に置換。endをstart-1にすると挿入)
run_command: コードブロック(コマンド。必要に応じてユーザーが承認する)"""

NATIVE_READ_PROMPT = ("\n【調査】Read / Grep / Glob ツールで作業フォルダを直接調べられる。list_files / read_file / search の代わりに使う。"
                      "変更とコマンドは、必ず上記のアクションで返す。")

PREFETCH_START = "【Python側で事前収集した関連ファイル"
PREFETCH_END = "\n【事前収集ここまで】"
INDEX_START = "【関連シンボル・履歴】"

REMINDER = "(次のアクションを [[ACTION 名前]] 形式で返してください。質問は [[ASK]]、完了なら [[DONE]] で報告してください)"


# ===================== 承認者 =====================

def unified(old: str, new: str, n: int = 2) -> str:
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(),
                                          "変更前", "変更後", lineterm="", n=n))


class AutoApprover:
    """確認なしで許可（テスト用・非推奨）"""
    def approve_edit(self, rel, old, new, is_new):
        return True, ""

    def approve_command(self, cmd, cwd, note=""):
        return True, ""

    def approve_plan(self, plan_file, summary):
        return True, ""

    def ask_user(self, question, options):
        return options[0] if options else "お任せします"


class CliApprover:
    """ターミナルで聞く"""
    def _ask(self, msg):
        a = input(f"\n{msg}\n  承認しますか？ [y=承認 / n=却下 / それ以外=却下の理由] > ").strip()
        if a.lower() in ("y", "yes"):
            return True, ""
        return False, "" if a.lower() in ("n", "no") else a

    def approve_edit(self, rel, old, new, is_new):
        return self._ask(f"[変更] {rel}{' (新規)' if is_new else ''}\n{unified(old, new)[:3000]}")

    def approve_command(self, cmd, cwd, note=""):
        return self._ask(f"[コマンド実行] cwd={cwd}\n  {cmd}" + (f"\n  {note}" if note else ""))

    def approve_plan(self, plan_file, summary):
        print(f"\n[開発計画] {plan_file}\n{summary}")
        a = input("  承認しますか？ [y=承認 / n=中止 / それ以外=修正依頼として送る] > ").strip()
        if a.lower() in ("y", "yes"):
            return True, ""
        if a.lower() in ("n", "no", ""):
            return False, ""
        return False, a

    def approve_send(self, findings, files, preview, chars):
        """項目ごとの選択（mask / keep）の一覧。送らない場合は None"""
        print(f"\n[送信前の確認] AIに送る{chars}文字の中に、確認が必要な内容があります")
        for f in files:
            print(f"  確認が必要なファイル: {f['path']}" + (f" {f['lines']}行目" if f["lines"] else ""))
        for i, f in enumerate(findings, 1):
            print(f"  {i}. {f['kind']}: {f['shown']}（{f['count']}か所: {', '.join(f['places'])}）\n     {f['context']}")
        while True:
            a = input("  [y=すべて伏せて送る / k=すべてそのまま送る / 番号,番号=その番号だけそのまま送る / v=全文を表示 / 空欄=送らない] > ").strip().lower()
            if a == "v":
                print(preview)
                continue
            if a in ("y", "yes", "k"):
                return ["keep" if a == "k" else "mask"] * len(findings)
            numbers = [x.strip() for x in a.split(",")]
            if all(x.isdecimal() and 1 <= int(x) <= len(findings) for x in numbers):
                return ["keep" if str(i) in numbers else "mask" for i in range(1, len(findings) + 1)]
            return None

    def ask_user(self, question, options):
        print(f"\n[質問] {question}")
        for i, o in enumerate(options, 1):
            print(f"  {i}. {o}")
        a = input("  番号、または回答を入力（空欄で中断） > ").strip()
        return options[int(a) - 1] if a.isdecimal() and 1 <= int(a) <= len(options) else (a or None)


# ===================== ツール =====================

class ToolError(Exception):
    pass


def read_text_file(p: Path):
    """(テキスト(改行は\\nに統一), エンコーディング, 改行コード) を返す。書き戻し時に元の形式を保つ"""
    data = p.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
        text = data.decode("utf-8-sig")
    else:
        try:
            text, enc = data.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            text, enc = data.decode("cp932", errors="replace"), "cp932"
    nl = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n"), enc, nl


def check_syntax(path: str, text: str) -> Optional[str]:
    try:
        if path.endswith(".py"):
            compile(text, path, "exec")
        elif path.endswith(".json"):
            json.loads(text)
    except SyntaxError as e:
        return f"SyntaxError: {e.msg} ({e.lineno}行目)"
    except json.JSONDecodeError as e:
        return f"JSONエラー: {e.msg} ({e.lineno}行目)"
    return None


class Tools:
    def __init__(self, root: Path, approver, max_chars: int = 2500, cmd_timeout: int = 120,
                 approval_mode: str = "strict", allowed_paths=(), read_deny=()):
        self.scope = AccessScope(root, allowed_paths, read_deny)
        self.root = self.scope.root
        self.approver = approver
        self.max_chars = max_chars
        self._limit = max_chars  # 実行中の操作に割り当てた文字数（まとめて読む場合は小さくなる）
        self.runner = CommandRunner(self.scope, lambda: self.approver, approval_mode, cmd_timeout)
        self.runner.log = self._log
        self.commands_run: list = []  # [(コマンド, 終了コード)]
        self._hidden: dict = {}  # AIに送らず伏せた値 -> 伏せ字（WR-17-07）
        self._seen: dict = {}  # path -> (内容ハッシュ, Copilotに実際に送った行番号の集合)
        self.on_created: Callable[[str], None] = lambda rel: None  # 自動承認で作成したことの通知
        self.changed_files: set = set()  # このセッションで書き込んだファイル（相対パス）

    # ---- 共通 ----
    def clip(self, text: str, hint: str = "") -> str:
        if len(text) <= self._limit:
            return text
        return text[: self._limit] + f"\n...(省略: 全{len(text)}文字中{self._limit}文字。{hint})"

    def _path(self, rel: str, write: bool = False) -> Path:
        if not rel:
            if write:
                raise ToolError("path が指定されていません")
            rel = "."
        base = self.scope.base_of(rel)
        if base is None:
            raise ToolError(f"作業フォルダ外は操作できません: {rel}（アクセスが許可されていません。"
                            "一覧だけが必要なら、run_command で ls <フォルダ> を実行すると、ユーザーに承認を求めます）")
        p = (self.root / rel).resolve()
        if write and {x.lower() for x in p.relative_to(base).parts} & PROTECTED_DIRS:
            raise ToolError(f"書き込み禁止の場所です: {rel}")
        return p

    def rel(self, p: Path) -> str:
        return self.scope.display(p)

    @staticmethod
    def _hash(p: Path) -> str:
        return hashlib.sha1(p.read_bytes()).hexdigest()

    def _mark_seen(self, p: Path, lines) -> None:
        if self._hidden:
            lines = set(lines) - self._hidden_lines(p)
        digest = self._hash(p)
        old = self._seen.get(p)
        known = old[1] if old and old[0] == digest else set()
        self._seen[p] = (digest, known | set(lines))

    def mark_seen(self, p: Path, shown: dict) -> None:
        """AIに渡した行 {行番号: 内容} を読了にする。実際のファイルと一致する行だけを対象にする"""
        lines = read_text_file(p)[0].split("\n")
        same = {n for n, text in shown.items() if 1 <= n <= len(lines) and lines[n - 1].rstrip() == text.rstrip()}
        if same:
            self._mark_seen(p, same)

    def hide(self, value: str, mask: str) -> None:
        """AIに送らず伏せた値を登録する。その値を含む行は、AIが見ていないため変更させない"""
        if "\n" in value:  # 複数行の値は、送信文で付けた行番号を除いて、行ごとに登録する
            rows = (re.sub(r"^(?:[^\n]*?[:-])?\d+[:-] ?", "", row).strip() for row in value.split("\n"))
            self._hidden.update((row, mask) for row in rows if len(row) >= 8)
        else:
            self._hidden[value] = mask
        for p, (digest, lines) in list(self._seen.items()):
            if p.is_file():
                self._seen[p] = (digest, lines - self._hidden_lines(p))

    def _hidden_lines(self, p: Path) -> set:
        text, out = read_text_file(p)[0], set()
        for value in self._hidden:
            pos = text.find(value)
            while pos >= 0:
                first = text.count("\n", 0, pos) + 1
                out.add(first)
                pos = text.find(value, pos + 1)
        return out

    def is_seen(self, p: Path, lines) -> bool:
        """現在の内容で、指定した行がすべて読了か"""
        got = self._seen.get(p)
        return bool(got) and set(lines) <= got[1] and got[0] == self._hash(p)

    def forget_reads(self) -> None:
        """新しいチャットのCopilotは内容を知らないので、読了記録を捨てる"""
        self._seen.clear()
        self._hidden = {}

    def _log(self, kind: str, **kw) -> None:
        try:
            d = self.root / ".sekisho"
            d.mkdir(exist_ok=True)
            with open(d / "log.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **kw},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _backup(self, p: Path) -> None:
        if not p.exists():
            return
        try:
            dst = self.root / ".sekisho" / "backups" / time.strftime("%Y%m%d_%H%M%S") / re.sub(r"^/|:", "", self.rel(p))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(p.read_bytes())
        except Exception:
            pass

    def _files(self, base: Path):
        if base.is_file():
            yield base
            return
        for dp, dns, fns in os.walk(base):
            # リンク（ジャンクションを含む）の先が範囲外なら、たどらない
            dns[:] = sorted(d for d in dns if d not in SKIP_DIRS and self.scope.contains(Path(dp) / d))
            for fn in sorted(fns):
                f = Path(dp) / fn
                if not f.is_symlink() or self.scope.contains(f):
                    yield f

    @staticmethod
    def _glob(pattern: str, f: Path, base: Path) -> bool:
        return glob_match(pattern, f.relative_to(base).as_posix() if f != base else f.name)

    # ---- 読み取り系 ----
    def list_files(self, params, blocks) -> str:
        out = []
        base, glob = self._path(params.get("path", "")), params.get("glob", "")
        for f in self._files(base):
            if glob and not self._glob(glob, f, base):
                continue
            out.append(self.rel(f))
            if len(out) >= 200:
                out.append("...(200件で打ち切り。path でサブフォルダを指定してください)")
                break
        return self.clip("\n".join(out) or "(ファイルなし)", "path で絞り込む")

    def read_file(self, params, blocks) -> str:
        p = self._path(params.get("path", ""))
        if not p.is_file():
            raise ToolError(f"ファイルがありません: {params.get('path')}")
        if self.scope.is_denied(p):
            raise ToolError(f"読み取りが禁止されているファイルです: {params.get('path')}")
        text, _, _ = read_text_file(p)
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        try:
            start = max(int(params.get("start") or 1), 1)
            end = int(params.get("end") or 0) or max(len(lines), start)
        except ValueError:
            raise ToolError("start / end は整数で指定してください")
        chunk = lines[start - 1:end]
        # 見出しや注記を含めて max_chars に収まる行だけを送り、その行だけを読了にする
        budget = self._limit - len(self.rel(p)) - 150
        shown, used = [], 0
        for i, ln in enumerate(chunk, start):
            row = f"{i}: {ln}"
            if used + len(row) + 1 > budget:
                break
            shown.append(row)
            used += len(row) + 1
        self._mark_seen(p, range(start, start + len(shown)))
        last = start + len(shown) - 1
        head = f"{self.rel(p)} (全{len(lines)}行 / {start}-{last}行目)\n"
        if chunk and not shown:
            return head + f"({start}行目が長すぎて表示できません。この行は変更できません)"
        note = f"\n...(続きは start: {last + 1} で指定)" if len(shown) < len(chunk) else ""
        return head + "\n".join(shown) + note

    def search(self, params, blocks) -> str:
        try:
            pat = re.compile(params.get("pattern", ""))
        except re.error as e:
            raise ToolError(f"正規表現が不正です: {e}")
        try:
            around = min(max(int(params.get("context") or 0), 0), 5)
        except ValueError:
            raise ToolError("context は整数で指定してください")
        base, glob = self._path(params.get("path", "")), params.get("glob", "")
        out, used, hits, note = [], 0, 0, ""
        for f in self._files(base):
            if self.scope.is_denied(f) or (glob and not self._glob(glob, f, base)):
                continue
            try:
                lines = read_text_file(f)[0].split("\n")
            except Exception:
                continue
            found = [i for i, ln in enumerate(lines, 1) if pat.search(ln)][:40 - hits]
            hits += len(found)
            shown, matched, last = {}, set(found), 0
            for i in sorted({n for h in found for n in range(max(h - around, 1), min(h + around, len(lines)) + 1)}):
                ln = lines[i - 1]
                mark = ":" if i in matched else "-"
                row = f"{self.rel(f)}{mark}{i}{mark} {ln[:200]}{'…' if len(ln) > 200 else ''}"
                if around and last and i > last + 1:
                    row = "--\n" + row
                if used + len(row) + 1 > self._limit - 80:
                    note = "\n...(文字数の上限で打ち切り。path や glob で絞り込んでください)"
                    break
                out.append(row)
                used += len(row) + 1
                last = i
                if len(ln) <= 200:
                    shown[i] = ln
            if shown:  # 全体を見せた行は、読み直さずに変更できる（WR-13-02）
                self._mark_seen(f, shown)
            if note or hits >= 40:
                note = note or "\n...(40件で打ち切り)"
                break
        return ("\n".join(out) or "(該当なし)") + note

    # ---- 書き込み系 ----
    def _apply(self, p: Path, old: str, new: str, enc: str, nl: str, is_new: bool) -> str:
        rel = self.rel(p)
        if old == new:
            return "変更なし（内容が同じです）"
        err_new = check_syntax(rel, new)
        if err_new and not check_syntax(rel, old):
            raise ToolError(f"適用すると構文エラーになるため、ファイルは変更していません: {err_new}。"
                            "インデント・範囲・コードの欠落を確認して、やり直してください")
        # 新規作成だけは自動承認。ただし .vscode/ などドットで始まる場所は、自動実行の設定になり得るので承認する
        # 登録したフォルダ（作業フォルダの外）への書き込みは、新規でも承認する（WR-12-05）
        auto = is_new and self.root in p.parents and not any(part.startswith(".") for part in Path(rel).parts)
        if not auto:
            ok, reason = self.approver.approve_edit(rel, old, new, is_new)
            if not ok:
                self._log("edit_rejected", path=rel, reason=reason)
                return f"ユーザーが却下しました{('（' + reason + '）') if reason else ''}。方針を変えるか、確認してください"
        self._backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(new.replace("\n", nl).encode(enc))
        total = len(new.splitlines())
        self._seen[p] = (self._hash(p), set(range(1, total + 1)))
        self.changed_files.add(rel)
        self._log("edit_applied", path=rel, new=is_new, auto=auto)
        if auto:
            self.on_created(rel)
        return f"書き込み完了: {rel} (全{total}行)"

    def _require_fresh(self, p: Path, rel: str) -> None:
        if p not in self._seen:
            raise ToolError(f"{rel} をまだ読んでいません。先に read_file で内容と行番号を確認してください")
        if self._seen[p][0] != self._hash(p):
            raise ToolError(f"{rel} は最後に読んだ後で変更されています。もう一度 read_file してください")

    def _require_lines(self, p: Path, rel: str, first: int, last: int) -> None:
        missing = [n for n in range(first, last + 1) if n not in self._seen[p][1]]
        hidden = self._hidden_lines(p) & set(missing) if self._hidden else set()
        if hidden:
            raise ToolError(f"{rel} の{min(hidden)}行目は伏せ字を含むため変更できません。この行を除いた範囲を変更するか、"
                            "ユーザーに手で直すよう依頼してください")
        if missing:
            raise ToolError(f"{rel} の{missing[0]}行目などをまだ読んでいません。read_file（start: {missing[0]}）で確認するか、"
                            "読んだ範囲だけを edit_lines で変更してください")

    def write_file(self, params, blocks) -> str:
        if not blocks or not blocks[0].strip():
            raise ToolError("コードブロックがありません。ファイル全文をコードブロックで返してください")
        p = self._path(params.get("path", ""), write=True)
        if p.is_dir():
            raise ToolError("path がフォルダです")
        if p.exists():
            self._require_fresh(p, self.rel(p))
            old, enc, nl = read_text_file(p)
            self._require_lines(p, self.rel(p), 1, len(old.removesuffix("\n").split("\n")) if old else 0)
            new = blocks[0] + ("\n" if old.endswith("\n") else "")
            return self._apply(p, old, new, enc, nl, False)
        new = blocks[0] + "\n"
        return self._apply(p, "", new, "utf-8", "\n", True)

    def edit_lines(self, params, blocks) -> str:
        if not blocks:
            raise ToolError("コードブロックがありません（削除する場合も空のコードブロックを付けてください）")
        p = self._path(params.get("path", ""), write=True)
        if not p.is_file():
            raise ToolError(f"ファイルがありません: {params.get('path')}")
        self._require_fresh(p, self.rel(p))
        try:
            start, end = int(params["start"]), int(params["end"])
        except (KeyError, ValueError):
            raise ToolError("start と end を整数で指定してください")
        old, enc, nl = read_text_file(p)
        trailing = old.endswith("\n")
        lines = old.split("\n")
        if trailing:
            lines.pop()
        total = len(lines)
        if not (1 <= start <= total + 1 and start - 1 <= end <= total):
            raise ToolError(f"行範囲が不正です（このファイルは全{total}行）。start は1〜{total + 1}、end は start-1〜{total}")
        self._require_lines(p, self.rel(p), start, end)
        seen = self._seen[p][1]
        new_lines = blocks[0].split("\n") if blocks[0] != "" else []
        merged = lines[:start - 1] + new_lines + lines[end:]
        new = "\n".join(merged) + ("\n" if (trailing or not old) else "")
        msg = self._apply(p, old, new, enc, nl, False)
        if msg.startswith("書き込み完了"):
            # 読了行を変更後の行番号に合わせる（未読の行は未読のまま）
            shift = len(new_lines) - (end - start + 1)
            kept = {n for n in seen if n < start} | {n + shift for n in seen if n > end}
            self._seen[p] = (self._hash(p), kept | set(range(start, start + len(new_lines))))
            a = max(start - 3, 1)
            b = min(start - 1 + len(new_lines) + 2, len(merged))
            snippet = "\n".join(f"{i}: {merged[i - 1]}" for i in range(a, b + 1))
            msg += f"\n変更後の該当箇所:\n{self.clip(snippet)}"
        return msg

    def run_command(self, params, blocks) -> str:
        if not blocks or not blocks[0].strip():
            raise ToolError("コマンドをコードブロックで指定してください")
        cmd = blocks[0].strip()
        got = self.runner.run(cmd, max(self._limit - 100, 200))
        if got.blocked:
            raise ToolError(got.reason or "このコマンドは安全のため実行できません（再帰削除・外部通信・git push 等）。別の方法にしてください")
        if got.rejected:
            return f"ユーザーが却下しました{('（' + got.reason + '）') if got.reason else ''}。別の方法を提案してください"
        self.commands_run.append((cmd, got.code))
        return got.output if got.code is None else f"終了コード: {got.code}\n{got.output}"

    ACTIONS = ("list_files", "read_file", "search", "write_file", "edit_lines", "run_command")

    def run(self, name: str, params: dict, blocks: list, limit: Optional[int] = None) -> str:
        if name not in self.ACTIONS:
            raise ToolError(f"未知のアクションです: {name}（使えるのは {', '.join(self.ACTIONS)}）")
        self._limit = min(limit or self.max_chars, self.max_chars)
        if name in ("write_file", "edit_lines", "run_command") and any(m in b for b in blocks for m in self._hidden.values()):
            raise ToolError("伏せ字の目印を含むため、実行していません。伏せ字の行を除いて変更するか、[[ASK]] でユーザーに確認してください")
        try:
            return getattr(self, name)(params, blocks)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"{type(e).__name__}: {e}")
        finally:
            self._limit = self.max_chars


# ===================== 文脈 =====================

class IndexedContext:
    """指示に関連するシンボルと履歴を添える。索引が使えない場合は元の文面だけを返す。"""

    def __init__(self, root, max_chars=4000, tools=None, investigating=lambda: False, emit=lambda *a, **k: None):
        self.root = Path(root).resolve()
        self.max_chars = max_chars
        self.tools = tools
        self.investigating = investigating  # 事前調査を行うか（WR-13-01）
        self.emit = emit
        self.index = None
        self.sent = set()
        self.pending = []  # 送信が決まったら読了にするもの

    def reset(self):
        self.sent.clear()
        self.pending = []

    def _python_files(self):
        for dp, dns, fns in os.walk(self.root):
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                p = Path(dp) / fn
                if fn.endswith(".py") and not (self.tools and self.tools.scope.is_denied(p)):
                    yield p.relative_to(self.root).as_posix()

    def _already_known(self, chunk) -> bool:
        if chunk.text in self.sent:
            return True
        return bool(chunk.path and self.tools
                    and self.tools.is_seen(self.root / chunk.path, range(chunk.start, chunk.end + 1)))

    def build(self, question, fallback, room=None):
        """room: 添えてよい最大の文字数（送信の上限までの残り）"""
        baseline, addition = fallback(), ""
        self.pending = []
        try:
            if self.index is None:
                from context_index import ContextIndex
                self.index = ContextIndex(self.root)
            self.index.refresh(self._python_files())
            log = self.root / ".sekisho" / "log.jsonl"
            self.index.load_history(log if log.is_file() else [])
            title = "\n\n" + INDEX_START + "\n"
            limit = self.max_chars if room is None else min(self.max_chars, room - len(title))
            found = self.index.search(question, max(limit, 0))
            self.pending = [c for c in found["chunks"] if not self._already_known(c) and c.text not in baseline]
            if self.tools and self.investigating():
                self.pending += self._investigate(question, baseline, limit)
            if self.pending:
                addition = title + "\n\n".join(c.text for c in self.pending)
                self.sent.update(c.text for c in self.pending)
        except (OSError, ValueError, ImportError, KeyError):
            addition, self.pending = "", []
        return baseline + addition

    def _investigate(self, question, baseline, limit) -> list:
        from investigator import investigate
        known = {(c.path, row.split(": ", 1)[0]) for c in self.pending for row in c.text.split("\n")[1:]}
        got = []
        for c in investigate(self.tools, question, limit - sum(len(p.text) + 2 for p in self.pending)):
            head, *rows = c.text.split("\n")
            rows = [r for r in rows if (c.path, r.split(": ", 1)[0]) not in known]
            c = type(c)(c.key, "\n".join([head, *rows]), c.path, c.start, c.end)
            if rows and c.text not in self.sent and c.text not in baseline:
                got.append(c)
        if got:
            self.emit("step", n="調査", name="事前調査", params={"添えたファイル": ", ".join(c.path for c in got)})
        return got

    def commit(self, included: bool) -> None:
        """送信した文面に索引が残っていれば読了にし、外したなら送っていない扱いに戻す"""
        for c in self.pending:
            if not included:
                self.sent.discard(c.text)
            elif c.path and self.tools:
                rows = (x.split(": ", 1) for x in c.text.split("\n")[1:])
                self.tools.mark_seen(self.root / c.path, {int(n): text for n, text in rows})
        self.pending = []


# ===================== エージェント =====================

class Agent:
    """1つのタスクを、AIとのやり取りで進める。
    run_task の終わり方は self.last_outcome に入る: done / text / max_steps / cancelled / invalid"""

    def __init__(self, client, tools: Tools, emit: Callable[..., None] = lambda *a, **k: None,
                 max_steps: int = 15, cancelled: Callable[[], bool] = lambda: False):
        self.client = client
        self.tools = tools
        self.emit = emit
        self.max_steps = max_steps
        self.cancelled = cancelled
        self.started = False
        self.last_outcome = ""
        self.parser = ReplyParser()
        self.rules = ProjectRules(tools.root)
        self.profile = profile_of(client)
        chars = getattr(tools, "max_chars", self.profile.result_chars)
        if chars != self.profile.result_chars:
            self.profile = self.profile.with_result_chars(chars)
        self.context_provider = IndexedContext(tools.root, self.profile.context_chars,
                                               tools if isinstance(tools, Tools) else None,
                                               lambda: not getattr(client, "native_read", False), emit)
        self._begin("", None, "")

    def _begin(self, task: str, checkpoint, query: str) -> None:
        self._task, self._checkpoint, self._query = task, checkpoint, query
        self._history: list = []
        self._questions = 0
        self._first_command = len(getattr(self.tools, "commands_run", ()))
        self._changed: list = []

    def new_chat(self) -> None:
        self.started = False
        self.context_provider.reset()
        getattr(self.tools, "forget_reads", lambda: None)()

    # ---------- 送信する文面 ----------
    def _overview(self) -> str:
        names = sorted(c.name + ("/" if c.is_dir() else "") for c in self.tools.root.iterdir()
                       if c.name not in SKIP_DIRS)[:40]
        return ", ".join(names)

    def preamble(self) -> str:
        """新しいチャットの最初に送る、ルールとプロジェクトの決まり"""
        text = SYSTEM_PROMPT + (NATIVE_READ_PROMPT if getattr(self.client, "native_read", False) else "")
        rules = self.rules.load(RULES_CHARS)
        if self.rules.omitted:
            self.emit("status", text=f"プロジェクトの決まりが長いため、古い{self.rules.omitted}行を省略しました（.sekisho/rules.md）")
        scope = getattr(self.tools, "scope", None)
        if scope and scope.extra:
            text += ("\n【作業フォルダのほかにアクセスできるフォルダ】絶対パスで指定する。書き込みはすべて承認が必要\n"
                     + "\n".join(p.as_posix() for p in scope.extra))
        return text + (f"\n【プロジェクトの決まり（必ず守る）】\n{rules}" if rules else "")

    def _with_context(self, text: str) -> str:
        return self.context_provider.build(self._query, lambda: text, self.profile.send_chars - len(text))

    def _resume_message(self) -> str:
        """新しいチャットに切り替えるとき、確定済みの結果を引き継ぐ文面"""
        saved = self._checkpoint("summary", None, None, None) if self._checkpoint else ""
        return self._with_context(
            f"{self.preamble()}\n\n【作業中のタスク】\n{self._task}\n"
            f"【確定済みの実行結果】\n{saved or chr(10).join(self._history[-10:]) or '(なし)'}\n"
            "現在のファイルを確認し、完了済みの変更を繰り返さず、未完了作業を続けてください。")

    def _send(self, text: str):
        limit = self.profile.send_chars
        if len(text) > limit:
            # 補助情報（索引 → 事前収集）の順に外す。後ろに続く作業記録などは残す。
            i = text.rfind(INDEX_START)
            if i >= 0 and self.context_provider.pending:
                text = text[:i].rstrip()
                self.context_provider.commit(False)
            i, j = text.find(PREFETCH_START), text.rfind(PREFETCH_END)
            if len(text) > limit and 0 <= i < j:
                text = (text[:i].rstrip() + "\n(文字数上限のため、事前収集ファイルは省略しました。必要なファイルは read_file で読んでください)"
                        + text[j + len(PREFETCH_END):])
                self.tools.forget_reads()
                self.emit("status", text="送信上限のため、事前収集ファイルを省略しました")
            if len(text) > limit:
                # 再開時のチェックポイントは末尾の最新情報を優先する。
                checkpoint_marker = "【確定済みの実行結果】"
                if checkpoint_marker in text:
                    prefix, checkpoint_text = text.split(checkpoint_marker, 1)
                    budget = limit - len(prefix) - len(checkpoint_marker) - 100
                    if budget > 0:
                        text = prefix + checkpoint_marker + "\n...(古い履歴を省略)\n" + checkpoint_text[-budget:]
            if len(text) > limit:
                raise ValueError(f"指示が送信上限（{limit}文字）を超えています。内容を分割してください")
        answer, blocks = self.client.ask_blocks(text, new_chat=not self.started)
        self.context_provider.commit(True)
        self.started = True
        return answer, blocks

    # ---------- 実行 ----------
    def run_task(self, task: str, max_steps: Optional[int] = None,
                 checkpoint=None, max_recoveries: int = 2, query: Optional[str] = None) -> str:
        """query: 関連コードを探す手がかりにする文面。省略時は task の全体（WR-03-01）"""
        self._begin(task, checkpoint, task if query is None else query)
        if self.started:
            msg = f"【新しいタスク】{task}"
        else:
            msg = (f"{self.preamble()}\n\n作業フォルダ: {self.tools.root.name}\n"
                   f"直下: {self._overview()}\n【タスク】{task}")
        return self._loop(self._with_context(msg), max_steps or self.max_steps, max_recoveries)

    def continue_with(self, feedback: str, max_steps: Optional[int] = None, max_recoveries: int = 2) -> str:
        """同じチャットのまま、追加の指示（検証の失敗内容など）を渡して続ける（WR-06-01）"""
        self._history.append(f"追加の指示: {feedback[:400]}")
        return self._loop(feedback if self.started else self._resume_message(),
                          max_steps or self.max_steps, max_recoveries)

    def facts(self) -> str:
        """このタスクで実際に変更したファイルと実行したコマンド。AIの報告ではなく記録から作る（WR-06-06）"""
        lines = []
        if self._changed:
            lines.append("変更したファイル: " + ", ".join(self._changed))
        for cmd, code in self.tools.commands_run[self._first_command:]:
            lines.append(f"実行したコマンド: {cmd} → {'タイムアウト' if code is None else f'終了コード {code}'}")
        return "【実行の記録】\n" + "\n".join(lines) if lines else ""

    def _loop(self, msg: str, max_steps: int, max_recoveries: int) -> str:
        recoveries = format_errors = repeated = 0
        last_signature = None
        for step in range(1, max_steps + 1):
            if self.cancelled():
                return self._end("cancelled", "中断しました。")
            self.emit("status", text=f"AIの返信を待っています（ステップ {step}）…")
            try:
                reply = self.parser.parse(*self._send(msg))
            except SendDeclined as e:
                getattr(self.tools, "forget_reads", lambda: None)()  # 送らなかった行を、読了のまま残さない
                return self._end("cancelled", str(e))
            if reply.note and reply.kind != "text":
                self.emit("note", text=reply.note)

            if reply.kind == "done":
                return self._end("done", reply.text or "完了しました。")
            if reply.kind == "text":
                if step == 1:  # 質問への通常の回答
                    return self._end("text", reply.text)
                error = "アクション形式ではありません。回答や報告の場合は、先頭に [[DONE]] を付けてください"
            else:
                error = reply.text if reply.kind == "invalid" else ""
            changes = [a for a in reply.actions if not a.is_read_only]
            reads = [a for a in reply.actions if a.is_read_only]
            if len(changes) > 1 and not reads:
                error = "変更やコマンドが複数あります。1回の返信に1件だけにしてください"
            if error:
                format_errors += 1
                if format_errors <= MAX_FORMAT_ERRORS:
                    self.emit("status", text=f"応答形式の訂正を依頼します（{error}）")
                    msg = f"形式に誤りがあるため、何も実行していません: {error}。\n{REMINDER}"
                    continue
                recoveries += 1
                if recoveries > max_recoveries and reply.kind == "text":
                    return self._end("text", reply.text)  # 形式は直らないが、文章としての回答は捨てない
                if recoveries > max_recoveries:
                    return self._end("invalid", "不正な応答が続いたため、安全に停止しました。不正な回答は実行していません。")
                self.emit("status", text=f"応答形式の誤りが続くため、新しいチャットへ切り替えます {recoveries}/{max_recoveries}")
                self.new_chat()
                msg, format_errors = self._resume_message(), 0
                continue
            format_errors = 0

            if reply.kind == "ask":
                answer = self._ask(reply.question, reply.options)
                if answer is None:
                    return self._end("cancelled", "中断しました。")
                msg = f"{answer}\n{REMINDER}"
                continue

            batch = reads[:MAX_READS] if reads else changes
            signature = [(a.name, sorted(a.params.items()), a.block) for a in batch]
            repeated = repeated + 1 if signature == last_signature else 1
            last_signature = signature
            if repeated >= 3 and step < max_steps:
                return self._end("invalid", "同じアクションが3回連続したため、安全に停止しました。")
            notes = []
            if len(reads) > MAX_READS:
                notes.append(f"読み取りは{MAX_READS}件までです。残りの{len(reads) - MAX_READS}件は実行していません。")
            if reads and changes:
                notes.append(f"読み取りと同時に書かれた {', '.join(a.name for a in changes)} は実行していません。"
                             "結果を確認してから、1件だけ返してください。")
            msg = self._execute(batch, notes, step)
        return self._end("max_steps", f"最大ステップ数（{max_steps}）に達したため中断しました。続けるには「続けて」と指示してください。")

    def _end(self, outcome: str, text: str) -> str:
        self.last_outcome = outcome
        return text

    def _ask(self, question: str, options: list) -> Optional[str]:
        """ユーザーに質問し、AIへ返す文面を作る。中断された場合は None"""
        ask_user = getattr(self.tools.approver, "ask_user", None)
        if self._questions >= MAX_QUESTIONS or ask_user is None:
            return "これ以上は質問できません。妥当な仮定を置き、[[NOTE]] にその仮定を書いて進めてください。"
        self._questions += 1
        answer = ask_user(question, options)
        if answer is None:
            return None
        self._record("ask", {}, f"質問「{question}」への回答: {answer}")
        return f"[[RESULT]]\nユーザーの回答: {answer}"

    def _record(self, name: str, params: dict, result: str) -> None:
        self._history.append(f"{name} {params}: {result[:160]}")
        if self._checkpoint:
            self._checkpoint("record", name, params, result)

    def _execute(self, batch: list, notes: list, step: int) -> str:
        """操作を順に実行し、結果を1回の送信にまとめる。合計が送信の上限に収まるように文字数を割り当てる"""
        left = self.profile.send_chars - 600
        parts = []
        for i, a in enumerate(batch):
            self.emit("step", n=step, name=a.name, params=a.params)
            try:
                result = self.tools.run(a.name, a.params, a.blocks, max(left // (len(batch) - i) - 100, 200))
            except ToolError as e:
                result = f"エラー: {e}"
            if result.startswith("書き込み完了"):
                rel = self.tools.rel(self.tools._path(a.params["path"]))
                if rel not in self._changed:
                    self._changed.append(rel)
            self.emit("tool_result", name=a.name, text=result[:400])
            self._record(a.name, a.params, result)
            if len(batch) > 1:
                result = f"■{i + 1}/{len(batch)} {a.name} {' '.join(f'{k}={v}' for k, v in a.params.items())}\n{result}"
            parts.append(result)
            left -= len(result)
        return "[[RESULT]]\n" + "\n\n".join(parts + notes) + "\n" + REMINDER
