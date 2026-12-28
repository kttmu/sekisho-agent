"""1回の指示の処理（WR-02, WR-05, WR-06-05/06）"""
import pytest

from agent_core import SYSTEM_PROMPT, Agent, AutoApprover, Tools
from client_profile import PROFILES
from copilot_adapter import ScriptedClient

READ = "[[ACTION read_file]]\npath: a.txt"
BAD = "[[ACTION list_files]]\n[[DONE]]"


def write(path, text="x"):
    return f"[[ACTION write_file]]\npath: {path}\n```\n{text}\n```"


class Approver(AutoApprover):
    def __init__(self, answer="A"):
        self.answer, self.questions = answer, []

    def ask_user(self, question, options):
        self.questions.append(question)
        return self.answer


def run(root, replies, approver=None, **kw):
    client, events = ScriptedClient(replies), []
    agent = Agent(client, Tools(root, approver or Approver()), lambda t, **k: events.append((t, k)), **kw)
    return agent, client, events, agent.run_task("作業して")


def test_reads_over_the_limit_are_reported(tmp_path):
    """WR-02-01"""
    for i in range(7):
        (tmp_path / f"f{i}.txt").write_text(f"body{i}\n")
    _, client, events, _ = run(tmp_path, ["\n".join(f"[[ACTION read_file]]\npath: f{i}.txt" for i in range(7)), "[[DONE]]"])
    assert "body4" in client.prompts[1] and "body5" not in client.prompts[1]
    assert "残りの2件は実行していません" in client.prompts[1]
    assert sum(t == "step" for t, _ in events) == 5


def test_change_mixed_with_reads_is_not_executed(tmp_path):
    """WR-02-02"""
    (tmp_path / "a.txt").write_text("AAA\n")
    _, client, _, _ = run(tmp_path, [READ + "\n" + write("new.txt"), "[[DONE]]"])
    assert not (tmp_path / "new.txt").exists()
    assert "AAA" in client.prompts[1] and "write_file は実行していません" in client.prompts[1]


def test_multiple_changes_are_not_executed(tmp_path):
    """WR-02-03"""
    _, client, _, _ = run(tmp_path, [write("a.txt") + "\n" + write("b.txt"), write("a.txt"), "[[DONE]]"])
    assert "1回の返信に1件だけ" in client.prompts[1]
    assert (tmp_path / "a.txt").exists() and not (tmp_path / "b.txt").exists()
    assert client.new_chats == 1


def test_format_error_is_corrected_in_the_same_chat_first(tmp_path):
    """WR-02-04: 連続2回までは同じチャット、3回目で切り替え"""
    agent, client, _, _ = run(tmp_path, [BAD, BAD, "[[ACTION list_files]]", BAD, BAD, "[[DONE]]"])
    assert agent.last_outcome == "done" and client.new_chats == 1
    agent, client, _, _ = run(tmp_path, [BAD, BAD, BAD, "[[DONE]]"])
    assert agent.last_outcome == "done" and client.new_chats == 2
    assert "作業中のタスク" in client.prompts[3]


def test_chat_is_renewed_at_most_twice(tmp_path):
    """WR-02-04"""
    agent, client, _, _ = run(tmp_path, [BAD] * 20)
    assert agent.last_outcome == "invalid" and client.new_chats == 3 and len(client.prompts) == 9


@pytest.mark.parametrize("mode", ["copilot", "claude"])
def test_batched_results_fit_in_one_message(tmp_path, mode):
    """WR-02-05: まとめた結果も送信の上限に収まり、送った行だけが読了になる"""
    text = "".join(f"line {i} " + "x" * 60 + "\n" for i in range(2000))
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text(text)
    client = ScriptedClient(["\n".join(f"[[ACTION read_file]]\npath: f{i}.txt" for i in range(5)), "[[DONE]]"])
    client.profile = PROFILES[mode]
    tools = Tools(tmp_path, Approver(), max_chars=client.profile.result_chars)
    Agent(client, tools).run_task("読んで")
    sent = client.prompts[1]
    assert len(sent) <= client.profile.send_chars
    for i in range(5):
        seen = tools._seen[tmp_path / f"f{i}.txt"][1]
        assert seen and f"start: {max(seen) + 1} で指定" in sent


def test_claude_reads_400_lines_in_one_round_trip(tmp_path):
    """WR-02-05 と 10.2 の目標値"""
    (tmp_path / "big.py").write_text("".join(f"value_{i} = compute({i})\n" for i in range(400)))
    tools = Tools(tmp_path, Approver(), max_chars=PROFILES["claude"].result_chars)
    assert "400: value_399" in tools.read_file({"path": "big.py"}, [])


def test_explicit_max_chars_wins():
    """5.3: ユーザーが指定した値を優先する"""
    p = PROFILES["copilot"].with_result_chars(5000)
    assert p.result_chars == 5000 and p.send_chars == PROFILES["copilot"].send_chars  # R-09: 送信の上限は変えない


def test_question_limit(tmp_path):
    """WR-05-03"""
    ask = "[[ASK]]\nquestion: Q{}\noption: A\noption: B"
    approver = Approver()
    _, client, _, _ = run(tmp_path, [ask.format(i) for i in range(4)] + ["[[DONE]]"], approver)
    assert approver.questions == ["Q0", "Q1", "Q2"]
    assert "妥当な仮定" in client.prompts[4]


def test_unanswered_question_stops(tmp_path):
    agent, client, _, _ = run(tmp_path, ["[[ASK]]\nquestion: Q\noption: A\noption: B"], Approver(None))
    assert agent.last_outcome == "cancelled" and len(client.prompts) == 1


def test_note_is_shown_without_stopping(tmp_path):
    """WR-05-05"""
    _, client, events, _ = run(tmp_path, ["[[NOTE]]\n目的: 調査\n[[ACTION list_files]]", "[[DONE]]"])
    assert ("note", {"text": "目的: 調査"}) in events and len(client.prompts) == 2


def test_instructions_cover_the_new_behaviour():
    """WR-04-02, WR-05-04, WR-06-04, WR-06-05"""
    for phrase in ("4個以上の `", "調べれば分かることは質問しない", "テストや実行で確かめる",
                   "結論・変更点・確認結果・未確認の点・次の提案"):
        assert phrase in SYSTEM_PROMPT


def test_facts_come_from_records_not_from_the_report(tmp_path):
    """WR-06-06"""
    agent, _, _, result = run(tmp_path, [
        write("a.txt"), "[[ACTION run_command]]\n```\npython -c \"import sys; sys.exit(3)\"\n```",
        "[[DONE]]\nテストはすべて合格しました"])
    assert result == "テストはすべて合格しました"
    assert "変更したファイル: a.txt" in agent.facts() and "終了コード 3" in agent.facts()
    agent.client.replies = ["[[DONE]]"]
    agent.run_task("次の作業")
    assert agent.facts() == ""  # 前の指示の記録は含めない


def test_continue_with_keeps_the_chat(tmp_path):
    """WR-06-01"""
    agent, client, _, _ = run(tmp_path, ["[[DONE]]\n1", "[[DONE]]\n2"])
    assert agent.continue_with("失敗しました") == "2"
    assert client.prompts[1] == "失敗しました" and client.new_chats == 1
