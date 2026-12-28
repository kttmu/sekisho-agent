"""
server.py
VS Code拡張機能から起動される。標準入出力で JSON Lines（1行1メッセージ）をやり取りする。
ターミナルから直接使う --cli、動作確認用の --selftest もある。

  拡張 → Python : {"type":"task","text":...,"context":...} / {"type":"new_chat"} / {"type":"cancel"} / {"type":"shutdown"}
                  {"type":"project_start","requirements":"相対パス"} / {"type":"project_resume"}
                  {"type":"project_retry","task_id":null}
                  {"type":"approval_result","id":N,"approved":bool,"reason":str,"remember":bool}
                  {"type":"ask_result","id":N,"answer":str}
  Python → 拡張 : ready / status / note / step / tool_result / approval(kind=edit|command|plan) / ask /
                  auto_command / progress / task_start / verification / result / error / busy

Playwright(sync API) は起動したスレッドでしか動かないため、Copilot操作は必ずメインスレッドで行い、
標準入力の読み取りだけ別スレッドで行う。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import queue
import sys
import threading
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from access_scope import AccessScope  # noqa: E402
from agent_core import Agent, CliApprover, Tools, unified  # noqa: E402
from client_profile import profile_of  # noqa: E402
from copilot_adapter import ScriptedClient, connect_native_reads, make_agent_client  # noqa: E402
from project_orchestrator import ProjectOrchestrator  # noqa: E402
from project_rules import ProjectRules  # noqa: E402
from reply_parser import parse_reply  # noqa: E402
from send_gate import SendGate  # noqa: E402


class JsonApprover:
    """承認要求を拡張機能へ送り、応答(approval_result)が来るまで待つ"""

    def __init__(self, send, inbox: queue.Queue, on_remember=lambda reason: None):
        self.send, self.inbox, self._id = send, inbox, 0
        self.on_remember = on_remember  # 「今後も適用する」が選ばれた却下理由の保存先（WR-08-01）

    def _wait(self, req_id: int):
        m = self._receive(req_id, "approval_result")
        if m is None:
            return False, ""
        ok, reason = bool(m.get("approved")), str(m.get("reason", "") or "").strip()
        if not ok and reason and m.get("remember"):
            self.on_remember(reason)
        return ok, reason

    def ask_user(self, question, options):
        """回答の文字列を返す。中断された場合は None"""
        self._id += 1
        self.send({"type": "ask", "id": self._id, "question": question, "options": options})
        m = self._receive(self._id, "ask_result")
        return (str(m.get("answer", "") or "").strip() or None) if m else None

    def _receive(self, req_id: int, kind: str):
        """指定した応答が来るまで待つ。中断・終了のときは None"""
        deferred = []  # 承認待ち中に届いた別の操作は、捨てずに後で処理する
        try:
            while True:
                m = self.inbox.get()
                t = m.get("type")
                if t in ("approval_result", "ask_result"):
                    if t == kind and m.get("id") == req_id:
                        return m
                    continue
                if t == "cancel":
                    return None
                deferred.append(m)
                if t == "shutdown":
                    return None
        finally:
            for m in deferred:
                self.inbox.put(m)

    def approve_edit(self, rel, old, new, is_new):
        self._id += 1
        diff = unified(old, new, 0).splitlines()
        self.send({"type": "approval", "id": self._id, "kind": "edit", "path": rel, "exists": not is_new,
                   "new": new,
                   "added": sum(1 for d in diff if d.startswith("+") and not d.startswith("+++")),
                   "removed": sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))})
        ok, reason = self._wait(self._id)
        return ok, reason or ("" if ok else "ユーザーが却下しました")

    def approve_command(self, cmd, cwd, note=""):
        self._id += 1
        self.send({"type": "approval", "id": self._id, "kind": "command", "command": cmd, "cwd": cwd, "note": note})
        ok, reason = self._wait(self._id)
        return ok, reason or ("" if ok else "ユーザーが却下しました")

    def approve_send(self, findings, files, preview, chars):
        """送信前の確認（WR-17）。項目ごとの選択（mask / keep）の一覧。送らない場合と中断は None"""
        self._id += 1
        self.send({"type": "approval", "id": self._id, "kind": "send", "findings": findings, "files": files,
                   "preview": preview, "chars": chars})
        m = self._receive(self._id, "approval_result")
        if m is None or not m.get("approved"):
            return None
        choices = m.get("choices") or []
        return ["keep" if i < len(choices) and choices[i] == "keep" else "mask" for i in range(len(findings))]

    def approve_plan(self, plan_file, summary):
        """承認 → (True, "") / 中止 → (False, "") / 修正依頼 → (False, 依頼文)"""
        self._id += 1
        self.send({"type": "approval", "id": self._id, "kind": "plan", "path": plan_file, "summary": summary})
        return self._wait(self._id)


class Server:
    def __init__(self, client, root: Path, send, inbox: queue.Queue, cancel: threading.Event,
                 max_steps: int = 15, max_chars: int = 2500, task_steps: int = 25, max_attempts: int = 3,
                 req_pattern=None, approval_mode: str = "plan", allowed_paths=(), read_deny=(),
                 confirm_paths=(), confidential_words=(), review_every_send: bool = False):
        self.send, self.inbox, self.cancel = send, inbox, cancel
        self.tools = Tools(root, JsonApprover(send, inbox, self._remember), max_chars=max_chars,
                           approval_mode=approval_mode, allowed_paths=allowed_paths, read_deny=read_deny)
        emit = lambda t, **kw: send({"type": t, **kw})  # noqa: E731
        self.tools.on_created = lambda rel: emit("created", path=rel)
        self.tools.runner.on_auto = lambda cmd, code, reason: emit("auto_command", command=cmd, code=code, reason=reason)
        connect_native_reads(client, self.tools, emit)
        self.native_read = bool(getattr(client, "native_read", False))
        client = self.gate = SendGate(client, self.tools, emit, confirm_paths, confidential_words, review_every_send)
        self.agent = Agent(client, self.tools, emit=emit, max_steps=max_steps, cancelled=cancel.is_set)
        self.orch = ProjectOrchestrator(client, self.tools, emit=emit, cancelled=cancel.is_set,
                                        max_steps_per_task=task_steps, max_attempts=max_attempts,
                                        req_pattern=req_pattern)

    def _remember(self, reason: str) -> None:
        if ProjectRules(self.tools.root).add(reason):
            self.send({"type": "status", "text": f"プロジェクトの決まりに追加しました: {reason}"})

    def _run_task(self, text: str, context: str = "") -> str:
        """context: 拡張が付ける補足（開いているファイル名など）。AIには渡すが、検索の手がかりにはしない"""
        result = self.agent.run_task(text + context, query=text)
        return f"{result}\n\n{self.agent.facts()}".strip()

    def _job(self, fn, *args) -> None:
        self.cancel.clear()
        self.gate.begin()
        self.send({"type": "busy", "value": True})
        try:
            self.send({"type": "result", "text": fn(*args)})
        except Exception as e:  # CopilotError など
            traceback.print_exc()
            self.send({"type": "error", "text": f"{type(e).__name__}: {e}"})
        finally:
            if self.gate.sent:
                self.send({"type": "status", "text": self.gate.sent_summary()})
            self.send({"type": "busy", "value": False})

    def serve(self) -> None:
        self.send({"type": "ready", "root": str(self.tools.root)})
        if self.native_read:
            self.send({"type": "status", "text": "注意: Claude Code CLI が自分で読み取るファイルは、送信前の機密情報の確認を通りません"})
        for problem in self.tools.scope.problems:
            self.send({"type": "error", "text": f"アクセス許可に登録できませんでした: {problem}"})
        try:
            self.orch.status()  # 既存の計画があれば進捗を表示
        except Exception:
            pass
        while True:
            m = self.inbox.get()
            t = m.get("type")
            if t == "shutdown":
                return
            if t == "new_chat":
                self.agent.new_chat()
                self.send({"type": "status", "text": "次の指示から新しいチャットになります"})
            elif t == "task":
                self._job(self._run_task, str(m.get("text", "")), str(m.get("context", "") or ""))
            elif t == "project_start":
                self.agent.new_chat()  # 計画作成で新しいチャットを使うため、通常チャットも切り替える
                self._job(self.orch.start, str(m.get("requirements", "")))
            elif t == "project_resume":
                self.agent.new_chat()
                self._job(self.orch.resume)
            elif t == "project_retry":
                self.agent.new_chat()
                self._job(self.orch.retry, m.get("task_id"))


def selftest(client, debug_dir: Path) -> bool:
    """Copilotの画面表示を経由しても、インデント込みでコードを取り出せるかを確認する"""
    expected = 'def greet(name):\n    if name:\n        print(f"こんにちは、{name}")\n\n    return True'
    prompt = ("動作確認です。次の内容を一字一句そのまま、説明なしで返信してください。\n"
              "[[ACTION write_file]]\npath: sample/hello.py\n```python\n" + expected + "\n```")
    answer, dom_blocks = client.ask_blocks(prompt, new_chat=True)
    ev_dom = parse_reply(answer, dom_blocks)
    ev_txt = parse_reply(answer, None)
    print("--- 回答テキスト ---\n" + answer)
    print("--- DOMから取得したコードブロック ---\n" + repr(dom_blocks))
    if dom_blocks:
        for ln in dom_blocks[0].split("\n"):
            print(f"  indent={len(ln) - len(ln.lstrip(' '))}: {ln.strip()}")
    print("--- 解析結果（DOM優先） ---\n" + repr(ev_dom))
    print("--- 解析結果（本文のみ） ---\n" + repr(ev_txt))
    if hasattr(client, "last_reply_html"):
        debug_dir.mkdir(parents=True, exist_ok=True)
        (debug_dir / "last_reply.html").write_text(client.last_reply_html(), encoding="utf-8")
        print(f"\n回答エリアのHTMLを保存しました: {debug_dir / 'last_reply.html'}")

    def ok(ev):
        return (ev["kind"] == "action" and ev["name"] == "write_file"
                and ev["params"].get("path") == "sample/hello.py"
                and ev["blocks"] and ev["blocks"][0] == expected)

    print(f"\nDOM優先 : {'OK' if ok(ev_dom) else 'NG'}（インデントを含めた完全一致）")
    print(f"本文のみ: {'OK' if ok(ev_txt) else 'NG'}（DOM優先がOKなら、こちらはNGでも問題ありません）")
    # 参考: コードブロックを含む文書（WR-04）。Copilot画面での入れ子の表示は未確認のため、合否には含めない
    nested = "# 手順\n\n```powershell\npy a.py\n```\n\n以上"
    answer, dom_blocks = client.ask_blocks(
        "動作確認です。次の内容を一字一句そのまま、説明なしで返信してください（外側の囲みは ` が4個です）。\n"
        "[[ACTION write_file]]\npath: sample/README.md\n````markdown\n" + nested + "\n````")
    ev = parse_reply(answer, dom_blocks)
    good = ev["kind"] == "action" and ev["blocks"] == [nested]
    print(f"入れ子の囲み: {'OK' if good else 'NG'}（参考。NGの場合、コード例を含む文書の作成に失敗することがあります）")
    if not good:
        print(f"  DOM={dom_blocks!r}\n  解析={ev!r}")
    if not (ok(ev_dom) or ok(ev_txt)):
        print("→ どちらもNGです。上の出力と last_reply.html を共有してください。")
    return bool(ok(ev_dom) or ok(ev_txt))


CLI_HELP = """/new                 新しいチャット
/plan <要求仕様書.md> 要求仕様書から開発（計画 → 承認 → 実装 → 検証）
/resume              保存済みの計画から再開
/retry [タスクID]    失敗・停止したタスクを再実行
/status              進捗を表示
/exit                終了
それ以外             通常の指示（1タスク）"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="作業フォルダ（この配下のみ操作可能）")
    ap.add_argument("--mode", choices=("copilot", "claude"), default=None,
                    help="copilot: M365 Copilot Chat / claude: Claude Code CLI（省略時は環境変数 COPILOT_CLIENT_MODE、なければ copilot）")
    ap.add_argument("--claude-path", default=None, help="Claude Code CLI の場所（省略時は自動検出）")
    ap.add_argument("--claude-model", default=None, help="Claude のモデル名（例: sonnet。省略時はCLIの既定）")
    ap.add_argument("--max-steps", type=int, default=10000, help="通常の指示1回の最大アクション数")
    ap.add_argument("--task-steps", type=int, default=50, help="開発タスク1つの最大アクション数")
    ap.add_argument("--max-attempts", type=int, default=3, help="開発タスク1つの最大試行回数")
    ap.add_argument("--max-chars", type=int, default=None, help="操作結果1件の最大文字数（省略時はモード別の既定）")
    ap.add_argument("--approval-mode", choices=("strict", "plan"), default="plan",
                    help="strict: 検証コマンドも毎回承認 / plan: 計画の承認時に示した検証コマンドは個別承認なしで実行")
    ap.add_argument("--claude-native-read", action=argparse.BooleanOptionalAction, default=True,
                    help="claudeモードで、CLI自身の読み取り専用ツールを使う")
    ap.add_argument("--read-deny", action="append", default=[], metavar="パターン",
                    help="AIに読み取らせないファイル（例: **/secrets/**。複数指定可。.env* は常に対象）")
    ap.add_argument("--allow-path", action="append", default=[], metavar="フォルダ",
                    help="作業フォルダのほかにアクセスを許可するフォルダ（絶対パス。複数指定可。作業フォルダの親は不可）")
    ap.add_argument("--confirm-path", action="append", default=[], metavar="パターン",
                    help="内容を送る前に、画面で確認するファイル（例: **/設計/**。複数指定可）")
    ap.add_argument("--confidential-word", action="append", default=[], metavar="語",
                    help="送信文に含まれていれば、画面で確認する社外秘の語（複数指定可）")
    ap.add_argument("--review-every-send", action="store_true", help="AIへの送信のたびに、内容を確認する")
    ap.add_argument("--req-pattern", default=None, help="要求IDの正規表現（既定: REQ-001, Req-XXX-1, FR-1 など）")
    ap.add_argument("--debug-dir", default="copilot_debug")
    ap.add_argument("--cli", action="store_true", help="ターミナルで対話（承認もターミナル）")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--fake", default=None, help="（テスト用）返信台本のJSONファイル。Copilotに接続しない")
    a = ap.parse_args()

    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    # Windowsの0xC0000005など、Python例外では捕捉できない
    # ネイティブクラッシュ時のスレッド別スタックを出力パネルへ残す。
    import faulthandler
    faulthandler.enable(file=sys.stderr, all_threads=True)
    proto = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n", write_through=True)
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
    use_proto = not (a.cli or a.selftest)
    if use_proto:
        sys.stdout = sys.stderr  # 標準出力はプロトコル専用（copilot_client の print で壊さない）
    else:
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    lock = threading.Lock()

    def send(obj) -> None:
        with lock:
            proto.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proto.flush()

    root = Path(a.root).resolve()
    a.fake = a.fake or os.environ.get("SEKISHO_FAKE")  # 画面確認用: Copilotに接続せず台本で動かす
    if a.fake:
        client = ScriptedClient(json.loads(Path(a.fake).read_text(encoding="utf-8")))
    else:
        client = make_agent_client(a.debug_dir, a.mode, a.claude_path, a.claude_model,
                                   root if a.claude_native_read else None, a.read_deny,
                                   AccessScope(root, a.allow_path).extra)
        if use_proto:
            send({"type": "status", "text":
                  "Claude Code CLIに接続しています。未ログインの場合は、ターミナルで claude auth login を実行してください"
                  if client.mode == "claude" else
                  "Edgeを起動しています。サインインが必要な場合は開いたEdgeで操作してください"})
        try:
            client.start()
        except Exception as e:
            if use_proto:
                send({"type": "error", "text": f"{type(e).__name__}: {e}"})
            raise

    max_chars = a.max_chars or profile_of(client).result_chars

    with client:
        if not a.fake:
            try:
                client.login()
            except Exception as e:
                if use_proto:
                    send({"type": "error", "text": f"{type(e).__name__}: {e}"})
                raise
        if a.selftest:
            sys.exit(0 if selftest(client, Path(a.debug_dir)) else 1)

        if a.cli:
            tools = Tools(root, CliApprover(), max_chars, approval_mode=a.approval_mode,
                          allowed_paths=a.allow_path, read_deny=a.read_deny)
            for problem in tools.scope.problems:
                print(f"  アクセス許可に登録できませんでした: {problem}")
            tools.runner.on_auto = lambda cmd, code, reason: print(f"  実行（{reason}）: {cmd} → {code}")
            tools.on_created = lambda rel: print(f"  新規作成（自動承認）: {rel}")

            def emit(t, **kw):
                if t == "step":
                    print(f"  [{kw['n']}] {kw['name']} {kw['params']}")
                elif t == "note":
                    print(f"  方針: {kw['text']}")
                elif t in ("status", "task_start"):
                    print(f"  … {kw.get('text') or (kw.get('id', '') + ' ' + kw.get('title', '') + ' 開始（' + str(kw.get('attempt')) + '回目）')}")
                elif t == "verification":
                    print(f"  検証 {kw['id']}: {'合格' if kw['passed'] else '不合格'} {kw.get('feedback', '')[:300]}")
            connect_native_reads(client, tools, emit)
            if getattr(client, "native_read", False):
                print("注意: Claude Code CLI が自分で読み取るファイルは、送信前の機密情報の確認を通りません")
            client = gate = SendGate(client, tools, emit, a.confirm_path, a.confidential_word, a.review_every_send)
            agent = Agent(client, tools, emit, a.max_steps)
            orch = ProjectOrchestrator(client, tools, emit, max_steps_per_task=a.task_steps,
                                       max_attempts=a.max_attempts, req_pattern=a.req_pattern)
            print(f"作業フォルダ: {root}\n{CLI_HELP}")
            while True:
                try:
                    t = input("\nあなた> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                gate.begin()
                try:
                    if t == "/exit":
                        break
                    elif t == "/new":
                        agent.new_chat()
                    elif t.startswith("/plan"):
                        agent.new_chat()
                        print("\n" + orch.start(t[5:].strip()))
                    elif t == "/resume":
                        agent.new_chat()
                        print("\n" + orch.resume())
                    elif t.startswith("/retry"):
                        agent.new_chat()
                        print("\n" + orch.retry(t[6:].strip() or None))
                    elif t == "/status":
                        print(orch.status())
                    elif t:
                        print(("\nClaude> " if getattr(client, "mode", "") == "claude" else "\nCopilot> ") + agent.run_task(t))
                        print(agent.facts())
                except KeyboardInterrupt:
                    print("\n中断しました")
                except Exception as e:
                    print(f"[エラー] {type(e).__name__}: {e}")
                if gate.sent:
                    print(f"  … {gate.sent_summary()}")
            return

        inbox: queue.Queue = queue.Queue()
        cancel = threading.Event()

        def reader() -> None:
            for line in stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if m.get("type") in ("cancel", "shutdown"):
                    cancel.set()
                inbox.put(m)
            inbox.put({"type": "shutdown"})

        threading.Thread(target=reader, daemon=True).start()
        Server(client, root, send, inbox, cancel, a.max_steps, max_chars, a.task_steps,
               a.max_attempts, a.req_pattern, a.approval_mode, a.allow_path, a.read_deny,
               a.confirm_path, a.confidential_word, a.review_every_send).serve()

    # 標準入力を読むスレッドが残ったままだと終了時に異常終了するため、ブラウザを閉じた後で強制終了する
    proto.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
