"""拡張機能（extension.js）のテスト。VS Code は代役を使い、画面は Edge で実際に操作する"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

EXT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node.js がありません")


def run(tmp_path, env=None, **opt):
    p = subprocess.run([NODE, str(EXT / "tests/helpers/vscode_stub.js")], input=json.dumps({"root": str(tmp_path), **opt}),
                       capture_output=True, encoding="utf-8", timeout=60, env={**os.environ, **(env or {})})
    assert p.returncode == 0, p.stderr
    lines = [json.loads(x) for x in p.stdout.splitlines()]
    return lambda kind: [x["value"] for x in lines if x["kind"] == kind]


def test_settings_become_server_options(tmp_path):
    """WR-07-01, WR-10-03, WR-10-06"""
    config = {"approvalMode": "plan", "claudeNativeRead": False, "readDenyPatterns": ["**/a b/**"], "maxChars": 0, "allowedPaths": ["D:\\共有 資料"]}
    args = run(tmp_path, dry=True, config=config, webview=[{"type": "send", "text": "x"}])("spawn")[0]
    assert args[args.index("--approval-mode") + 1] == "plan"
    assert "--no-claude-native-read" in args and "--read-deny=**/a b/**" in args and "--allow-path=D:\\共有 資料" in args and "--max-chars" not in args
    default = run(tmp_path, dry=True, webview=[{"type": "send", "text": "x"}])("spawn")[0]
    assert default[default.index("--approval-mode") + 1] == "plan" and "--no-claude-native-read" not in default
    help_text = subprocess.run([sys.executable, str(EXT / "python/server.py"), "--help"], capture_output=True,
                               encoding="utf-8", env={**os.environ, "PYTHONUTF8": "1"}).stdout
    for arg in [a.split("=")[0] for a in args + default if a.startswith("--")]:
        assert arg in help_text


def test_package_settings_match_the_code():
    package = json.loads((EXT / "package.json").read_text(encoding="utf-8"))
    props = package["contributes"]["configuration"]["properties"]
    assert props["sekishoAgent.approvalMode"]["default"] == "plan"  # 2026-12-27 の決定
    assert props["sekishoAgent.allowedPaths"]["scope"] == "machine"  # 作業フォルダ側の設定では広げられない
    assert props["sekishoAgent.approvalMode"]["enum"] == ["strict", "plan"]
    assert props["sekishoAgent.claudeNativeRead"]["default"] is True and props["sekishoAgent.maxChars"]["default"] == 0


def test_open_file_is_sent_apart_from_the_instruction(tmp_path):
    """R-03: 開いているファイル名は、検索の手がかりにしないため指示と分けて送る"""
    got = run(tmp_path, dry=True, active="src/calc.py", config={"includeActiveFile": True}, webview=[{"type": "send", "text": "こんにちは"}])
    assert got("stdin") == [{"type": "task", "text": "こんにちは", "context": "\n[エディタで開いているファイル: src/calc.py]"}]


def test_open_file_code_is_not_attached(tmp_path):
    """R-03: extension.js と server.py を実際につなぐ。索引で一致すれば出る「事前調査」の表示も出ない"""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps(["[[DONE]]\n完了"]), encoding="utf-8")
    posts = run(tmp_path, env={"SEKISHO_FAKE": str(fake)}, active="calc.py", config={"pythonPath": sys.executable, "includeActiveFile": True},
                webview=[{"type": "send", "text": "こんにちは"}])("post")
    assert any(m["type"] == "result" for m in posts) and not any(m["type"] == "step" for m in posts)


def test_protection_settings_are_only_added_by_the_folder(tmp_path):
    """WR-19-04: 作業フォルダの設定は、保護を加えることだけができる"""
    args = run(tmp_path, dry=True, webview=[{"type": "send", "text": "x"}],
               config={"readDenyPatterns": ["a"], "confirmPaths": ["**/設計/**"], "confidentialWords": ["社外秘"], "reviewEverySend": True},
               folderConfig={"readDenyPatterns": ["b"], "confirmPaths": [], "confidentialWords": ["社外秘", "X"], "reviewEverySend": False})("spawn")[0]
    assert [a for a in args if a.startswith("--") and "=" in a] == [
        "--read-deny=a", "--read-deny=b", "--confirm-path=**/設計/**", "--confidential-word=社外秘", "--confidential-word=X"]
    assert "--review-every-send" in args


def test_send_confirmation_reaches_the_real_server(tmp_path):
    """WR-17-04: extension.js と server.py を実際につなぐ"""
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps(["[[DONE]]\n完了"]), encoding="utf-8")
    posts = run(tmp_path, env={"SEKISHO_FAKE": str(fake)}, config={"pythonPath": sys.executable},
                webview=[{"type": "send", "text": "password=S3cr3t-Value9"}],
                replies={"approval": {"type": "approve", "ok": False}})("post")
    assert next(m for m in posts if m["type"] == "approval")["findings"][0]["value"] == "S3cr3t-Value9"
    assert any(m["type"] == "approvalDone" and m.get("send") and not m["ok"] for m in posts)
    assert "送信しませんでした" in next(m for m in posts if m["type"] == "result")["text"]


def test_unanswered_cards_are_closed(tmp_path):
    """WR-05: 中断された質問には、後から回答できない"""
    got = run(tmp_path, dry=True, python=[{"type": "ask", "id": 7, "question": "Q", "options": []}, {"type": "busy", "value": False}],
              webview=[{"type": "answer", "id": 7, "answer": "遅い回答"}])
    assert {"type": "approvalDone", "id": 7, "closed": True} in got("post") and got("stdin") == []


def test_question_and_rejection_reach_the_real_server(tmp_path):
    """WR-05-02, WR-07-05, WR-08-01: extension.js と server.py を実際につなぐ"""
    root = tmp_path / "w"
    root.mkdir()
    (root / "a.txt").write_text("x\n")
    replies = ["[[ASK]]\nquestion: どちら？\noption: A\noption: B", "[[ACTION read_file]]\npath: a.txt",
               "[[ACTION edit_lines]]\npath: a.txt\nstart: 1\nend: 1\n```\ny\n```", "[[DONE]]\n完了"]
    fake = tmp_path / "fake.json"
    fake.write_text(json.dumps(replies), encoding="utf-8")
    got = run(root, env={"SEKISHO_FAKE": str(fake)}, config={"pythonPath": sys.executable},
              webview=[{"type": "send", "text": "変更して"}],
              replies={"ask": {"type": "answer", "answer": "B"},
                       "approval": {"type": "approve", "ok": False, "reason": "a.txt は変更しない", "remember": True}})
    posts = got("post")
    assert any(m["type"] == "approvalDone" and m.get("answer") == "B" for m in posts)
    assert posts[[m["type"] for m in posts].index("result")]["text"].startswith("完了")
    assert (root / "a.txt").read_text() == "x\n" and "vscode.diff" in got("command")
    assert "a.txt は変更しない" in (root / ".sekisho/rules.md").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    html = run(tmp_path_factory.mktemp("html"), dry=True, html=True)("html")[0]
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="msedge", headless=True)
        except sync_api.Error:
            pytest.skip("Edge を起動できません")
        page = browser.new_page()
        page.set_default_timeout(5000)
        page.errors = []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        page.add_init_script("window.sent=[]; window.acquireVsCodeApi=()=>({postMessage:m=>window.sent.push(m)})")
        page.route("http://ui.test/", lambda r: r.fulfill(body=html, content_type="text/html; charset=utf-8"))
        page.goto("http://ui.test/")
        yield page
        browser.close()


def show(page, **m):
    page.evaluate("m => { window.sent=[]; window.dispatchEvent(new MessageEvent('message',{data:m})) }", m)


def test_ask_card(page):
    """WR-05-02"""
    show(page, type="ask", id=1, question="どちら？<b>", options=["A", "B"])
    page.locator("#ap1").get_by_role("button", name="B", exact=True).click()
    page.locator("#ap1").get_by_role("button", name="回答").click()  # 空欄では送らない
    page.locator("#ap1").get_by_label("質問への回答").fill("別案")
    page.locator("#ap1").get_by_role("button", name="回答").click()
    assert page.evaluate("sent") == [{"type": "answer", "id": 1, "answer": "B"}, {"type": "answer", "id": 1, "answer": "別案"}]
    assert "どちら？<b>" in page.locator("#ap1").inner_text()  # HTMLとして解釈しない
    show(page, type="approvalDone", id=1, answer="B")
    assert page.locator("#ap1 button").count() == 0 and "回答: B" in page.locator("#ap1").inner_text()


def test_rejection_card(page):
    """WR-07-05, WR-08-01"""
    show(page, type="approval", id=2, kind="command", command="npm install", note="止めた理由")
    card = page.locator("#ap2")
    assert "止めた理由" in card.inner_text()  # WR-07-08
    card.get_by_label("却下する理由").fill("追加しない")
    card.get_by_role("checkbox").check()
    card.get_by_role("button", name="却下").click()
    assert page.evaluate("sent") == [{"type": "approve", "id": 2, "ok": False, "reason": "追加しない", "remember": True}]


def test_send_card(page):
    """WR-17-03, WR-17-04"""
    item = {"kind": "パスワードの代入", "value": "S3cr3t-Value9", "shown": "S3c●●●●", "count": 2, "places": ["conf.py:2"], "context": "password = S3c●●●●"}
    show(page, type="approval", id=5, kind="send", chars=120, preview="<b>全文</b>", files=[{"path": "設計/a.md", "lines": "1-3"}],
         findings=[item, {**item, "value": "x@corp.co.jp", "shown": "x@corp.co.jp", "kind": "メールアドレス"}])
    card = page.locator("#ap5")
    text = card.inner_text()
    assert "S3cr3t-Value9" not in card.inner_html() and "conf.py:2" in text and "設計/a.md（1-3行目）" in text and "120文字" in text
    card.get_by_role("button", name="表示", exact=True).click()
    assert "S3cr3t-Value9" in card.inner_text()
    card.get_by_text("送る内容の全文").click()
    assert "<b>全文</b>" in card.inner_text()
    card.get_by_label("そのまま送る").nth(1).check()
    card.get_by_role("button", name="選んだ内容で送る").click()
    card.get_by_role("button", name="すべてそのまま").click()
    card.get_by_role("button", name="すべて伏せる").click()
    card.get_by_role("button", name="選んだ内容で送る").click()
    card.get_by_role("button", name="送らない").click()
    assert page.evaluate("sent") == [{"type": "approve", "id": 5, "ok": True, "choices": ["mask", "keep"]},
                                     {"type": "approve", "id": 5, "ok": True, "choices": ["mask", "mask"]}, {"type": "approve", "id": 5, "ok": False}]
    show(page, type="approvalDone", id=5, ok=False, send=True)
    assert card.locator("button").count() == 0 and "送信しませんでした" in card.inner_text() and "S3cr3t" not in card.inner_html()
    assert page.errors == []


def test_progress_messages(page):
    """WR-05-01, WR-05-06, WR-07-07"""
    show(page, type="note", text="calc.py を直す")
    show(page, type="auto_command", command="pwd", code=0, reason="読み取り専用")
    show(page, type="progress", project="p", status="in_progress", percent=0, done=0, total=1, counts={},
         tasks=[{"id": "T01", "title": "t", "status": "awaiting_answer"}])
    text = page.locator("body").inner_text()
    assert "方針: calc.py を直す" in text and "pwd → 終了コード 0" in text and "T01 t（回答待ち）" in text
    assert page.errors == []


def test_every_command_is_registered():
    """WR-18-05: package.json のコマンドは、すべて extension.js に実装がある"""
    commands = json.loads((EXT / "package.json").read_text(encoding="utf-8"))["contributes"]["commands"]
    code = (EXT / "extension.js").read_text(encoding="utf-8")
    assert not [c["command"] for c in commands if f"'{c['command']}'" not in code]


def test_send_log_commands(tmp_path):
    """WR-18-03, WR-18-05: extension.js から send_log.py を実際に起動する"""
    from send_log import SendLog
    log = SendLog(tmp_path)
    log.append("Copilot", "a", [{"path": "calc.py", "lines": "1-2"}], [])
    log.append("Copilot", "b", [{"path": "doc.md", "lines": "3"}], [])
    config = {"pythonPath": sys.executable}
    assert "2件" in run(tmp_path, config=config, commands=["sekishoAgent.verifySendLog"])("info")[0]
    assert "1件" in run(tmp_path, config=config, commands=["sekishoAgent.exportSendLog"], inputs=["", "", "calc"])("info")[0]
    assert "calc.py:1-2" in (tmp_path / "out.csv").read_text(encoding="utf-8-sig")
    run(tmp_path, config=config, commands=["sekishoAgent.exportSendLog"], inputs=[""])  # 途中で取り消しても失敗しない
    log.path.write_bytes(b"x\n" + log.path.read_bytes())
    assert "1行目" in run(tmp_path, config=config, commands=["sekishoAgent.verifySendLog"])("error")[0]
