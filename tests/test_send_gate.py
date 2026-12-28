"""送信前の検査と画面での承認（WR-17）。鍵や番号は、すべて架空の値"""
import json
import time

import pytest

import send_gate
from agent_core import SYSTEM_PROMPT, Agent, AutoApprover, CliApprover, ToolError, Tools
from copilot_adapter import ScriptedClient, make_agent_client
from project_orchestrator import ProjectOrchestrator
from send_gate import ASSIGN, CARD, CONNECTION, EMAIL, KEY, MYNUMBER, PHONE, WORD, Inspector, SendDeclined, SendGate, locate
from task_manager import TaskManager

PEM = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join("Ab1+" * 16 for _ in range(3)) + "\n-----END RSA PRIVATE KEY-----"
SECRET = "S3cr3t-Value9"


class Approver(AutoApprover):
    """choices: 値ごとの選択（なければ mask）。None なら送らない"""
    def __init__(self, choices=(), send=True):
        self.choices, self.accept, self.asked = dict(choices), send, []

    def approve_send(self, findings, files, preview, chars):
        self.asked.append((findings, files, preview))
        return [self.choices.get(f["value"], "mask") for f in findings] if self.accept else None


def setup(root, replies=(), approver=None, **kw):
    client, events = ScriptedClient(list(replies)), []
    tools = Tools(root, approver or Approver())
    gate = SendGate(client, tools, lambda t, **k: events.append((t, k)), **kw)
    return gate, client, tools, Agent(gate, tools), events


# ---------- 検出 ----------
@pytest.mark.parametrize("text, kind, value", [
    (PEM, KEY, PEM), ("鍵はAKIAABCDEFGHIJKLMNOPです", KEY, "AKIAABCDEFGHIJKLMNOP"), ("x ghp_" + "a1B2" * 9, KEY, "ghp_" + "a1B2" * 9),
    ("Authorization: Bearer abcdefghij0123456789xyz", KEY, "abcdefghij0123456789xyz"),
    ("AccountKey=QUJDREVGR0hJSktMTU5PUA==;", KEY, "QUJDREVGR0hJSktMTU5PUA=="),
    ('password = "S3cr3t-Value9"', ASSIGN, SECRET), ("DB_PASSWORD=S3cr3t-Value9", ASSIGN, SECRET),
    ('{"api_key": "S3cr3t-Value9"}', ASSIGN, SECRET), ("3: password: letmeinplease", ASSIGN, "letmeinplease"),
    ("Server=db;Uid=sa;Pwd=S3cr3t-Value9;", ASSIGN, SECRET), ("パスワードは S3cr3t-Value9 です", ASSIGN, SECRET),
    ("ｐａｓｓｗｏｒｄ＝Ｓ３ｃｒ３ｔ－９", ASSIGN, "Ｓ３ｃｒ３ｔ－９"), ("mysql --password=S3cr3t-Value9 -h x", ASSIGN, SECRET),
    ('os.environ["API_TOKEN"] = "S3cr3t-Value9"', ASSIGN, SECRET), ('secret: str = "S3cr3t-Value9"', ASSIGN, SECRET),
    ("postgres://app:pa55word@db/x", CONNECTION, "pa55word"),
    ("担当はtaro.yamada@corp-mail.co.jpまで", EMAIL, "taro.yamada@corp-mail.co.jp"),
    ("電話03-1234-5678まで", PHONE, "03-1234-5678"), ("０９０－１２３４－５６７８", PHONE, "０９０－１２３４－５６７８"), ("09012345678", PHONE, "09012345678"),
    ("4111 1111 1111 1111", CARD, "4111 1111 1111 1111"), ("番号 1234 5678 9018", MYNUMBER, "1234 5678 9018"),
    ("これはｐｒｏｊｅｃｔ－ｘです", WORD, "ｐｒｏｊｅｃｔ－ｘ"), ("（社外秘）", WORD, "社外秘")])
def test_found(text, kind, value):
    """WR-17-02"""
    assert [(f.kind, f.value) for f in Inspector(["社外秘", "Project-X"]).inspect(text)] == [(kind, value)]


@pytest.mark.parametrize("text", [
    "password = get_password()", "token = self.token", "def login(user, password: str):", "password=password", 'token = ""',
    'password = "xxxx"', "password: ${DB_PASSWORD}", 'password = os.environ["PW"]', "token = next_token", "password: string;",
    'label = {"password": "パスワードを入力してください"}', "API_KEY=<your key>", "secret=your_secret_here", "a@example.com", "x@y.example.co.jp",
    "git@github.com:a/b.git", "@pytest.mark.parametrize", "2026-12-28", "01-02-2024", "202612281530", "0.4111111111111111", "4111 1111 1111 1112",
    "1234 5678 9012", "tokens = tokenize(x)", "https://host:8080/a@b", "sha1 5f9c2ce7d67a050c5852a575f94269d8561ded1e", SYSTEM_PROMPT])
def test_not_found(text):
    """WR-17-02: コードや文書によくある書き方を、機密情報と取り違えない"""
    assert Inspector().inspect(text) == []


@pytest.mark.parametrize("size", [7200, 60000])
@pytest.mark.parametrize("unit", ["a", "a.", "1-", "password=", "a-", "eyJa-", "0", "% ", "-----BEGIN PRIVATE KEY-----\n", "a@a."])
def test_inspection_is_fast(size, unit):
    """WR-17-10: 7,200字を0.1秒以内。悪い条件の入力でも、長さに応じた時間で終わる"""
    text = (unit * size)[:size]
    started = time.perf_counter()
    Inspector(["社外秘"]).inspect(text)
    assert time.perf_counter() - started < (0.1 if size == 7200 else 2)


def test_locations():
    """WR-17-03"""
    text = ("[[RESULT]]\na.py (全9行 / 3-4行目)\n3: x\n4: y\nsrc/b c.py:12: z\n【事前収集】\n--- d.md (2 lines) ---\none\ntwo\n"
            "【関連シンボル・履歴】\n[symbol] e.py function f\n7: def f():\n[[RESULT]]\n終了コード: 0\nout")
    rows = dict(zip(text.split("\n"), locate(text)))
    assert (rows["4: y"], rows["src/b c.py:12: z"], rows["two"], rows["7: def f():"], rows["out"]) == (
        ("a.py", 4), ("src/b c.py", 12), ("d.md", 2), ("e.py", 7), ("コマンドの出力", None))


# ---------- 承認 ----------
def test_masked_value_never_leaves(tmp_path):
    """WR-17-01, 03, 04: 読み取り結果の値は、承認の前に送らず、選択どおり伏せて送る"""
    (tmp_path / "conf.py").write_text(f'HOST = "db"\npassword = "{SECRET}"\nPORT = 1\n')
    gate, client, tools, agent, _ = setup(tmp_path, ["[[ACTION read_file]]\npath: conf.py", "[[DONE]]\nok"])
    assert agent.run_task("設定を見て") == "ok"
    (item,), _, preview = tools.approver.asked[0]
    assert (item["kind"], item["places"], item["shown"]) == (ASSIGN, ["conf.py:2"], "S3c●●●●")
    assert SECRET not in item["context"] and SECRET not in preview
    assert not any(SECRET in p for p in client.prompts) and 'password = "〔伏せ字1〕"' in client.prompts[1]


def test_kept_value_is_sent_and_not_asked_again_in_the_request(tmp_path):
    """WR-17-04, WR-17-06"""
    (tmp_path / "conf.py").write_text(f'password = "{SECRET}"\n')
    read = "[[ACTION read_file]]\npath: conf.py"
    gate, client, tools, agent, events = setup(tmp_path, [read, "[[ACTION list_files]]", read, "[[DONE]]"], Approver({SECRET: "keep"}))
    gate.begin()
    agent.run_task("見て")
    assert len(tools.approver.asked) == 1 and SECRET in client.prompts[1] and SECRET in client.prompts[3]
    assert any("そのまま 1件" in k.get("text", "") for _, k in events)
    gate.begin()  # 次の依頼では、選び直す
    client.replies = [read, "[[DONE]]"]
    agent.run_task("もう一度")
    assert len(tools.approver.asked) == 2


def test_same_value_elsewhere_is_masked(tmp_path):
    """WR-17-04: 名前の付いていない場所にある同じ値も伏せる"""
    gate, client, *_ = setup(tmp_path)
    gate.ask_blocks(f"password={SECRET}\nlog: {SECRET} を使用")
    gate.ask_blocks(f"出力 {SECRET}")
    assert client.prompts == ["password=〔伏せ字1〕\nlog: 〔伏せ字1〕 を使用", "出力 〔伏せ字1〕"]


@pytest.mark.parametrize("approver", [Approver(send=False), AutoApprover()])
def test_nothing_is_sent_when_declined_or_unanswerable(tmp_path, approver):
    """WR-17-05, WR-17-09"""
    gate, client, tools, agent, _ = setup(tmp_path, ["[[DONE]]"], approver)
    assert "送信しませんでした" in agent.run_task(f"password={SECRET} を直して")
    assert client.prompts == [] and agent.last_outcome == "cancelled"


def test_declined_lines_are_not_treated_as_read(tmp_path):
    """WR-17-05: 送らなかった行を、AIが読んだことにしない"""
    (tmp_path / "conf.py").write_text(f'password = "{SECRET}"\nx = 1\n')
    _, _, tools, agent, _ = setup(tmp_path, ["[[ACTION read_file]]\npath: conf.py"], Approver(send=False))
    agent.run_task("見て")
    assert not tools.is_seen(tmp_path / "conf.py", [2])


def test_inspection_failure_sends_nothing(tmp_path, monkeypatch):
    """WR-17-09"""
    gate, client, *_ = setup(tmp_path)
    monkeypatch.setattr(gate.inspector, "inspect", lambda text: 1 / 0)
    with pytest.raises(SendDeclined, match="検査に失敗"):
        gate.ask_blocks("x")
    assert client.prompts == []


def test_uninspected_text_is_refused_by_the_real_client(tmp_path, monkeypatch):
    """WR-17-01: 窓口を通らない送信は、接続部品の側で拒否する"""
    client = make_agent_client(mode="copilot")
    sent = []
    monkeypatch.setattr(client, "_require_started", lambda: None)
    monkeypatch.setattr(client, "_ask_browser", lambda prompt, new_chat, result: sent.append(prompt))
    gate = SendGate(client, Tools(tmp_path, Approver()))
    gate.ask_blocks(f"password={SECRET}")
    assert sent == ["password=〔伏せ字1〕"]
    for text in ("検査していない文", "password=〔伏せ字1〕"):
        with pytest.raises(SendDeclined):
            client.ask(text)
    assert len(sent) == 1


# ---------- 伏せ字とファイルの変更 ----------
@pytest.mark.parametrize("switch", [False, True])
def test_masked_line_cannot_be_changed(tmp_path, switch):
    """WR-17-07: 伏せた行は変更できず、ほかの行は変更できる。チャットを切り替えても同じ"""
    body = f'a = 1\npassword = "{SECRET}"\nb = 2\n'
    (tmp_path / "conf.py").write_text(body)
    gate, client, tools, agent, _ = setup(tmp_path, ["[[ACTION read_file]]\npath: conf.py", "[[DONE]]"])
    agent.run_task("見て")
    if switch:
        agent.new_chat()
        client.replies = ["[[ACTION read_file]]\npath: conf.py", "[[DONE]]"]
        agent.run_task("もう一度")
    with pytest.raises(ToolError, match="2行目は伏せ字を含む"):
        tools.run("edit_lines", {"path": "conf.py", "start": "2", "end": "2"}, ["password = 'x'"])
    with pytest.raises(ToolError, match="伏せ字"):
        tools.run("write_file", {"path": "conf.py"}, ["a = 1"])
    assert (tmp_path / "conf.py").read_text() == body
    assert "書き込み完了" in tools.run("edit_lines", {"path": "conf.py", "start": "3", "end": "3"}, ["b = 3"])
    assert SECRET in (tmp_path / "conf.py").read_text()


def test_private_key_lines_cannot_be_changed(tmp_path):
    """WR-17-07: 行番号付きで送る複数行の値"""
    (tmp_path / "key.txt").write_text("top\n" + PEM + "\nend\n")
    _, client, tools, agent, _ = setup(tmp_path, ["[[ACTION read_file]]\npath: key.txt", "[[DONE]]"])
    agent.run_task("見て")
    assert "Ab1+" not in client.prompts[1]
    assert not any(tools.is_seen(tmp_path / "key.txt", [n]) for n in range(2, 7))
    assert tools.is_seen(tmp_path / "key.txt", [1, 7])


@pytest.mark.parametrize("name, params", [("write_file", {"path": "new.py"}), ("run_command", {})])
def test_mask_is_never_written(tmp_path, name, params):
    """WR-17-07"""
    gate, _, tools, *_ = setup(tmp_path)
    gate.ask_blocks(f"password={SECRET}")
    with pytest.raises(ToolError, match="伏せ字の目印"):
        tools.run(name, params, ["p = '〔伏せ字1〕'"])
    assert not (tmp_path / "new.py").exists()


# ---------- 確認が必要なファイル ----------
def test_files_that_need_confirmation(tmp_path):
    """WR-17-08"""
    (tmp_path / "設計").mkdir()
    (tmp_path / "設計/a.md").write_text("一\n二\n三\n", encoding="utf-8")
    read = "[[ACTION read_file]]\npath: 設計/a.md\nstart: 2"
    gate, client, tools, agent, _ = setup(tmp_path, [read, read, "[[DONE]]"], confirm_paths=["**/設計/**"])
    gate.begin()
    agent.run_task("見て")
    assert [a[1] for a in tools.approver.asked] == [[{"path": "設計/a.md", "lines": "2-3"}]]  # 依頼ごとに1回だけ
    assert len(client.prompts) == 3


def test_review_every_send(tmp_path):
    """WR-17-11"""
    _, client, tools, agent, _ = setup(tmp_path, ["[[ACTION list_files]]", "[[DONE]]"], review_every=True)
    agent.run_task("一覧")
    assert len(tools.approver.asked) == 2 and "一覧" in tools.approver.asked[0][2]


# ---------- 開発タスク ----------
def test_declined_task_can_be_resumed(tmp_path):
    """WR-17-05"""
    tm = TaskManager(tmp_path)
    tm.init_plan({"project": "p", "tasks": [{"id": "T01", "title": f"password={SECRET}", "requirements": [], "depends_on": [],
                                             "artifacts": ["a.md"], "acceptance_criteria": ["c"], "verify": []}]}, "r.md", {})
    tm.plan["approved"] = True
    tm.save()
    waiting = []

    def orch(approver, replies=()):
        gate, client, tools, *_ = setup(tmp_path, replies, approver)
        o = ProjectOrchestrator(gate, tools)
        original = approver.approve_send
        approver.approve_send = lambda *a: (waiting.append(o.tm.tasks[0]["status"]), original(*a))[1]
        return o, client
    o, client = orch(Approver(send=False))
    assert "一時停止" in o.resume() and client.prompts == []
    assert (o.tm.tasks[0]["status"], o.tm.plan["status"], waiting) == ("ready", "paused", ["awaiting_approval"])
    o, client = orch(Approver(), ["[[ACTION write_file]]\npath: a.md\n```\nx\n```", "[[DONE]]"])
    assert "検証に合格" in o.resume() and not any(SECRET in p for p in client.prompts)


def test_declined_plan_sends_nothing(tmp_path):
    """WR-17-01, 05: 計画の作成も検査する"""
    (tmp_path / "r.md").write_text(f"## REQ-001 x\npassword={SECRET}\n", encoding="utf-8")
    gate, client, tools, *_ = setup(tmp_path, [], Approver(send=False))
    assert "送信しませんでした" in ProjectOrchestrator(gate, tools).start("r.md") and client.prompts == []


# ---------- ターミナル ----------
@pytest.mark.parametrize("answers, expected", [
    (["y"], ["mask", "mask"]), (["k"], ["keep", "keep"]), (["2"], ["mask", "keep"]), (["v", "1,2"], ["keep", "keep"]),
    ([""], None), (["n"], None), (["9"], None)])
def test_terminal(monkeypatch, capsys, answers, expected):
    monkeypatch.setattr("builtins.input", lambda *_: answers.pop(0))
    item = {"kind": ASSIGN, "value": SECRET, "shown": "S3c●●●●", "count": 1, "places": ["a:1"], "context": "c"}
    assert CliApprover().approve_send([item, item], [{"path": "設計/a.md", "lines": "1"}], "全文", 9) == expected
    out = capsys.readouterr().out
    assert SECRET not in out and "設計/a.md 1行目" in out


# ---------- サーバー ----------
@pytest.mark.parametrize("result, sent", [
    ({"approved": True, "choices": ["keep"]}, True), ({"approved": True, "choices": ["mask"]}, False), ({"approved": True}, False),
    ({"approved": True, "choices": ["?"]}, False), ({"approved": False, "choices": ["keep"]}, None), (None, None)])
def test_server_protocol(tmp_path, result, sent):
    """WR-17-04, 05: 選択が欠けていれば伏せる。却下と中断では送らない"""
    import queue
    import threading

    from server import Server
    inbox, out, client = queue.Queue(), [], ScriptedClient(["[[DONE]]\n完了"])

    def send(m):
        out.append(m)
        if m["type"] == "approval":
            inbox.put({"type": "approval_result", "id": m["id"], **result} if result else {"type": "cancel"})
        if m["type"] == "result":
            inbox.put({"type": "shutdown"})
    inbox.put({"type": "task", "text": f"password={SECRET}"})
    Server(client, tmp_path, send, inbox, threading.Event()).serve()
    card = next(m for m in out if m["type"] == "approval")
    assert card["kind"] == "send" and json.dumps(card, ensure_ascii=False).count(SECRET) == 1  # value だけ
    assert [SECRET in p for p in client.prompts] == ([] if sent is None else [sent])


def test_gate_module_has_no_network():
    """WR-17-10"""
    source = open(send_gate.__file__, encoding="utf-8").read()
    assert not any(w in source for w in ("import urllib", "import socket", "import http", "requests"))
