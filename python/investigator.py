"""
investigator.py
Copilotモードの事前調査（WR-13）。Copilot は自分でファイルを読めないため、指示に出てくる語を Python 側で検索し、
見つかった行を最初の送信に添える。Claudeモードでは CLI 自身の Read / Grep / Glob がこの役割を担う。
"""
from __future__ import annotations

import re
import time

from context_index import Chunk

MAX_TERMS = 8
MAX_LINES = 20          # これより多くの行に出る語は、手がかりにならないため使わない
MAX_FILE_BYTES = 500_000
MAX_SECONDS = 1.5
LINE_CHARS = 200

_QUOTED = re.compile(r"[「『\"`]([^「」『』\"`\n]{2,60})[」』\"`]")
_WORD = re.compile(r"[A-Za-z_][\w.\-/]{2,}", re.ASCII)
_JAPANESE = re.compile(r"[ァ-ヴー]{3,}|[一-龥々]{2,}")
_STOP = set("""the and for with this that from into not are was has have what how why when can you please file files folder code
test tests error bug fix add python json html http https readme.md
ファイル フォルダ コード テスト エラー プログラム メッセージ データ ツール 修正 追加 変更 確認 作成 削除 実行 説明 調査
原因 失敗 成功 対応 改善 処理 関数 機能 内容 行目 選択 開発 要求 仕様 情報 場合 必要 表示 設定 動作 問題 方法 結果 全部 一覧
対象 仕様書 検証 実装 完了 成果物 条件 画面 今回 現在 使用 利用 指定 教 直 以下 全体 自動 名前""".split())


def extract_terms(question: str) -> list:
    """指示から検索する語を、手がかりになりやすい順に取り出す"""
    found = [m.group(1).strip() for m in _QUOTED.finditer(question)]
    found += [w.strip(".-/") for w in _WORD.findall(question)]
    found += _JAPANESE.findall(question)
    out: list = []
    for w in found:
        if len(w) >= 2 and w.lower() not in _STOP and w not in out:
            out.append(w)
    return out[:MAX_TERMS]


def investigate(tools, question: str, budget: int) -> list:
    """見つかった行を Chunk（1ファイル1件、行番号付き）で返す。読み取り禁止のファイルは対象にしない"""
    from agent_core import read_text_file
    terms = extract_terms(question)
    if not terms or budget < 200:
        return []
    started = time.monotonic()
    names = {t.replace("\\", "/").lower() for t in terms if "." in t or "/" in t}
    hits: dict = {t: [] for t in terms}
    texts: dict = {}
    named: list = []
    for p in tools._files(tools.root):
        if time.monotonic() - started > MAX_SECONDS:
            break
        try:
            if tools.scope.is_denied(p) or p.stat().st_size > MAX_FILE_BYTES or b"\0" in p.read_bytes()[:1024]:
                continue
            lines = read_text_file(p)[0].split("\n")
        except (OSError, UnicodeError):
            continue
        rel = tools.rel(p)
        if any(rel.lower() == n or rel.lower().endswith("/" + n) for n in names):
            named.append(p)
        texts[p] = lines
        for t in terms:
            if len(hits[t]) > MAX_LINES:
                continue
            word = re.compile((r"(?<!\w)" + re.escape(t) + r"(?!\w)") if t.isascii() else re.escape(t))
            hits[t] += [(p, n) for n, ln in enumerate(lines, 1) if word.search(ln)][:MAX_LINES + 1]

    wanted: dict = {}
    for p in named[:2]:  # 名前を挙げられたファイルは、先頭から載せる
        wanted[p] = set(range(1, len(texts[p]) + 1))
    for found in hits.values():
        if len(found) <= MAX_LINES:
            for p, n in found:
                wanted.setdefault(p, set()).add(n)

    chunks, left = [], budget
    for p, numbers in wanted.items():
        rel = tools.rel(p)
        rows, used = [], len(rel) + 40
        limit = min(left, budget // 2) if len(wanted) > 1 else left
        for n in sorted(numbers):
            line = texts[p][n - 1]
            if len(line) > LINE_CHARS or not line.strip() or tools.is_seen(p, [n]):
                continue
            row = f"{n}: {line}"
            if used + len(row) + 1 > limit:
                break
            rows.append((n, row))
            used += len(row) + 1
        if rows:
            text = f"{rel}（全{len(texts[p])}行のうち該当する行）\n" + "\n".join(r for _, r in rows)
            chunks.append(Chunk("investigate:" + rel, text, rel, rows[0][0], rows[-1][0]))
            left -= used + 2
    return chunks
