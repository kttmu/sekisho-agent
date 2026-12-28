"""
copilot_adapter.py
同じフォルダの copilot_client.py をエージェント向けに包む。
mode="claude"（Claude Code CLI）では返信がMarkdownのまま届くため、DOM関連の処理は使わない。
read_dir を渡すと、CLI自身の読み取り専用ツールで作業フォルダを調べられる（connect_native_reads で画面表示と読了に反映）。

  - 長い指示を速く入力する（貼り付け → fill → 1文字ずつ、の順に試す）
  - 回答内のコードブロックを DOM から取得する
      M365 Copilot Chat は <pre> ではなく独自の仮想エディター
      （[role="textbox"][aria-label="コード エディター"] 内の [data-line-index] 行）で表示するため、
      行番号順に並べてインデントを保ったまま復元する（2026-12-18 の --selftest で確認済み）
  - 回答エリアのHTMLを保存する（--selftest で画面構造を調べるため）
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

from access_scope import as_scope
from client_profile import PROFILES

_BLOCKS_JS = r"""
(el) => {
    const readLines = (root) => {
        const lines = Array.from(root.querySelectorAll('[data-line-index]'));
        if (!lines.length) return null;
        lines.sort((a, b) => Number(a.dataset.lineIndex) - Number(b.dataset.lineIndex));
        const seen = new Set();
        const out = [];
        for (const ln of lines) {
            const i = ln.dataset.lineIndex;
            if (seen.has(i)) continue;   // 入れ子で同じ行が2回拾われるのを防ぐ
            seen.add(i);
            out.push(ln.hasAttribute('data-line-empty') ? '' : ln.textContent.replace(/\u00a0/g, ' '));
        }
        return out.join('\n');
    };
    const blocks = [];
    // 1) M365 Copilot の仮想コードエディター
    let editors = Array.from(el.querySelectorAll('[role="textbox"][aria-label="コード エディター"], [role="textbox"][aria-label="Code editor"]'));
    if (!editors.length) editors = Array.from(el.querySelectorAll('.scriptor-codeblock-virtualized'));
    for (const ed of editors) {
        const code = readLines(ed);
        if (code !== null && code.trim()) blocks.push(code);
    }
    if (blocks.length) return blocks;
    // 2) 一般的な <pre>
    for (const p of el.querySelectorAll('pre')) {
        const t = p.innerText.replace(/\u00a0/g, ' ');
        if (t.trim()) blocks.push(t);
    }
    return blocks;
}
"""

# 仮想エディターは長いコードで一部の行しか描画しない可能性がある（未確認）。
# 行番号が飛んでいたら検出できるよう、行番号の一覧も取れるようにしておく。
_LINE_INDEX_JS = r"""
(el) => Array.from(el.querySelectorAll('[role="textbox"] [data-line-index], .scriptor-codeblock-virtualized [data-line-index]'))
        .map(x => Number(x.dataset.lineIndex))
"""


def make_agent_client(debug_dir=None, mode=None, claude_path=None, claude_model=None,
                      read_dir=None, read_deny=(), read_extra=()):
    from copilot_client import CopilotClient as Base  # 読み込むとログのファイルを作るため、AIに接続するときだけ読み込む

    class AgentClient(Base):
        @property
        def profile(self):
            return PROFILES[self.mode]

        @property
        def native_read(self) -> bool:
            return self.mode == "claude" and bool(self.claude_read_dir)

        def _type(self, box, text: str) -> None:
            timing = self._input_timing  # 方式ごとの所要秒数。copilot_debug.log に残る（WR-02-08）
            started = time.monotonic()

            def lap(name: str) -> None:
                nonlocal started
                now = time.monotonic()
                timing[name], started = now - started, now

            def by_keys() -> None:
                super(AgentClient, self)._type(box, text)
                lap("keys")

            if os.environ.get("SEKISHO_SLOW_TYPE"):
                return by_keys()
            need = len(re.sub(r"\s+", "", text)) * 0.9

            def enough() -> bool:
                try:
                    return len(re.sub(r"\s+", "", box.inner_text())) >= need
                except Exception:
                    return False

            try:  # 1) paste イベント
                box.click()
                box.evaluate(
                    "(el, t) => { el.focus(); const dt = new DataTransfer();"
                    " dt.setData('text/plain', t);"
                    " el.dispatchEvent(new ClipboardEvent('paste',"
                    " {clipboardData: dt, bubbles: true, cancelable: true})); }", text)
                if enough():
                    return
            except Exception:
                pass
            finally:
                lap("paste")
            try:  # 2) fill
                box.fill("")
                box.fill(text)
                if enough():
                    return
            except Exception:
                pass
            finally:
                lap("fill")
            try:
                box.fill("")
            except Exception:
                pass
            by_keys()  # 3) 従来方式（遅いが確実）

        def ask_blocks(self, prompt: str, new_chat: bool = False):
            """(回答テキスト, DOMから取れたコードブロック一覧) を返す"""
            r = self.ask(prompt, new_chat=new_chat)
            blocks: list = []
            if self.mode == "claude":
                return r.answer, blocks  # コードブロックは parse_reply が本文の ``` から取り出す
            try:
                reply = self._page.locator(self.sel.reply).last
                blocks = reply.evaluate(_BLOCKS_JS)
                idx = reply.evaluate(_LINE_INDEX_JS)
                if idx:
                    s = sorted(set(idx))
                    if s and (s[0] != 0 or s[-1] - s[0] + 1 != len(s)):
                        print(f"[WARN] コードブロックの行番号が連続していません（仮想表示で一部未描画の可能性）: {s[:5]}...{s[-5:]}",
                              file=sys.stderr)
                if os.environ.get("SEKISHO_DEBUG"):
                    print(f"[DEBUG] blocks={len(blocks)}", file=sys.stderr)
                    for i, b in enumerate(blocks):
                        print(f"[DEBUG] block[{i}]={b!r}", file=sys.stderr)
            except Exception as e:
                print(f"[WARN] コードブロックをDOMから取得できませんでした: {e}", file=sys.stderr)
            return r.answer, blocks

        def last_reply_html(self) -> str:
            if self.mode == "claude":
                return "(claudeモードのため、HTMLはありません)"
            try:
                return self._page.locator(self.sel.reply).last.evaluate("el => el.outerHTML")
            except Exception as e:
                return f"(取得失敗: {e})"

    return AgentClient(debug_dir=debug_dir, stable_sec=6.0, mode=mode,
                       claude_path=claude_path or None, claude_model=claude_model or None,
                       claude_read_dir=read_dir, claude_read_deny=read_deny, claude_read_extra=read_extra,
                       max_reply_sec=600 if mode == "claude" and read_dir else 300)


_GREP_LINE = re.compile(r"^(.+?)([:-])(\d+)\2(.*)$")
_READ_LINE = re.compile(r"^\s*(\d+)[\t→](.*)$")


def shown_lines(event: dict, root) -> dict:
    """CLIのツールがAIに見せた行 {ファイル: {行番号: 内容}}。特定できないものは含めない（WR-10-04）"""
    out: dict = {}
    if not event["ok"]:
        return out

    scope = as_scope(root)

    def inside(name: str):
        p = (scope.root / name).resolve()
        return p if scope.contains(p) and p.is_file() else None

    if event["name"] == "Read":
        p = inside(str(event["input"].get("file_path", "")))
        rows = [m.groups() for m in map(_READ_LINE.match, event["output"].split("\n")) if m]
        if p and rows:
            out[p] = {int(n): text for n, text in rows}
    elif event["name"] == "Grep":
        found: dict = {}
        for line in event["output"].split("\n"):
            m = _GREP_LINE.match(line)
            if m:
                found.setdefault(m.group(1), {})[int(m.group(3))] = m.group(4)
        for name, rows in found.items():
            p = inside(name)
            if p:
                out[p] = rows
    return out


def connect_native_reads(client, tools, emit) -> None:
    """CLI自身の読み取りを画面に表示し、見せた行を読了にする（WR-10-04, 05）"""
    def on_tool(event: dict) -> None:
        params = {k: v for k, v in event["input"].items() if isinstance(v, (str, int))}
        if not event["ok"]:
            params["結果"] = "拒否または失敗"
        emit("step", n="AI", name=event["name"], params=params)
        for path, rows in shown_lines(event, tools.scope).items():
            try:
                tools.mark_seen(path, rows)
            except OSError:
                pass
    if getattr(client, "native_read", False):
        client.on_claude_tool = on_tool


class ScriptedClient:
    """テスト・デモ用。あらかじめ決めた返信を順に返す（Copilotには接続しない）
    返信は 文字列 / [本文, [DOMブロック...]] / callable(prompt)->文字列 のいずれか"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list = []
        self.new_chats = 0

    def ask_blocks(self, prompt: str, new_chat: bool = False):
        self.prompts.append(prompt)
        if new_chat:
            self.new_chats += 1
        if not self.replies:
            return "[[DONE]]\n(台本の終わり)", []
        r = self.replies.pop(0)
        if callable(r):
            r = r(prompt)
        return (r, []) if isinstance(r, str) else (r[0], r[1])

    # CopilotClient 互換（何もしない）
    def start(self): return self
    def login(self): pass
    def close(self): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
