"""返信の解析（WR-02, WR-04, WR-05 の形式）"""
import pytest

from reply_parser import ReplyParser, extract_text_blocks

parse = ReplyParser().parse
WRITE = "[[ACTION write_file]]\npath: a.md\n"


def test_several_reads_and_note():
    r = parse("[[NOTE]] 目的を\n確認します\n[[ACTION read_file]] path: a.py start: 1 end: 9\n[[ACTION search]]\npattern: x+")
    assert (r.kind, r.note) == ("actions", "目的を 確認します")
    assert [(a.name, a.params) for a in r.actions] == [
        ("read_file", {"path": "a.py", "start": "1", "end": "9"}), ("search", {"pattern": "x+"})]


def test_note_is_limited_to_200_characters():
    """WR-05-05"""
    assert len(parse("[[NOTE]]\n" + "あ" * 500 + "\n[[ACTION list_files]]").note) == 200


def test_longer_fence_closes_only_with_same_or_more_ticks():
    """WR-04-01"""
    assert parse(WRITE + "````\n```\nx\n```\n`````").actions[0].block == "```\nx\n```"
    assert extract_text_blocks("```json\n{}\n```\n````\n```\n````") == ["{}", "```"]


def test_markers_inside_code_are_not_actions():
    """WR-04-03"""
    code = "[[ACTION run_command]]\n[[DONE]]\n[[ASK]]"
    r = parse(WRITE + f"```\n{code}\n```")
    assert r.kind == "actions" and len(r.actions) == 1 and r.actions[0].block == code


def test_markers_inside_dom_code_are_not_actions():
    """WR-04-03: 画面の文字列にはインデントも囲みも残らない"""
    dom = ["def f():\n    return '''\n    [[DONE]]\n    '''"]
    r = parse("[[ACTION write_file]] path: a.py\n\nPython\ndef f():\nreturn '''\n[[DONE]]\n'''", dom)
    assert r.kind == "actions" and r.actions[0].block == dom[0]


@pytest.mark.parametrize("reply", [
    WRITE + "```\nx",                                     # 閉じていない（WR-04-04）
    WRITE + "```\n# t\n```powershell\npy a.py\n```\n```",  # 3個の囲みの入れ子
    WRITE + "```\na\n```\n```\nb\n```",
    "[[ACTION list_files]]\n[[DONE]]\n終わり",
    "[[ASK]]\nquestion: A?\n[[ACTION list_files]]",
    "[[ASK]]\nquestion: A?\n[[ASK]]\nquestion: B?",
    "[[ASK]]\noption: A",
    "[[ASK]]\nquestion: q\n" + "option: x\n" * 5,
    "[[ACTION list_files]]\n[[RESULT]]\na.py\n[[ACTION read_file]]\npath: a.py",
])
def test_ambiguous_replies_are_rejected(reply):
    assert parse(reply).kind == "invalid"


def test_whole_reply_in_a_code_block_is_unwrapped():
    r = parse("```\n[[ACTION read_file]]\npath: a.py\n```")
    assert r.kind == "actions" and r.actions[0].params == {"path": "a.py"}


def test_ask_on_one_line():
    r = parse("[[ASK]] question: どちら？ option: UTF-8（推奨） option: Shift_JIS")
    assert (r.question, r.options) == ("どちら？", ["UTF-8（推奨）", "Shift_JIS"])


def test_plain_answers():
    assert parse("使い方は ```py\nx\n``` です").kind == "text"
    r = parse("[[NOTE]]\nn\n[[DONE]]\n結論: ok\n```\n[[ACTION x]]\n```")
    assert r.kind == "done" and r.text.startswith("結論: ok") and r.note == "n"


def test_single_action_format_is_still_accepted():
    """WR-11-04"""
    reply = ReplyParser().parse("調べます。\n[[ACTION read_file]]\npath: a.py\nstart: 1", [])
    assert reply.kind == "actions" and [(a.name, a.params) for a in reply.actions] == [("read_file", {"path": "a.py", "start": "1"})]
