"""T08: T07索引と既存エージェントの統合テスト。"""
import json

from agent_core import Agent, IndexedContext


def make_project(tmp_path):
    source = tmp_path / "sample.py"
    source.write_text(
        "class SampleService:\n"
        "    def calculate_total(self, amount):\n"
        "        return amount * 2\n",
        encoding="utf-8",
    )
    log = tmp_path / ".sekisho" / "log.jsonl"
    log.parent.mkdir()
    log.write_text(
        json.dumps(
            {"kind": "result", "path": "sample.py",
             "text": "SampleService.calculate_totalを確認"},
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    return source


def test_index_retrieves_symbols_and_history(tmp_path):
    make_project(tmp_path)
    provider = IndexedContext(tmp_path, max_chars=4000)
    result = provider.build("SampleService calculate_total sample.py", lambda: "TASK")
    assert result.startswith("TASK")
    assert "sample.py" in result
    assert "calculate_total" in result
    assert provider.index is not None
    assert provider.index.files
    assert provider.index.conversations


def test_identical_context_is_not_sent_twice(tmp_path):
    make_project(tmp_path)
    provider = IndexedContext(tmp_path)
    first = provider.build("SampleService calculate_total", lambda: "TASK")
    second = provider.build("SampleService calculate_total", lambda: "TASK")
    assert first != "TASK"
    assert second == "TASK"


def test_reset_allows_resending_in_new_chat(tmp_path):
    make_project(tmp_path)
    provider = IndexedContext(tmp_path)
    first = provider.build("SampleService", lambda: "TASK")
    provider.reset()
    assert provider.build("SampleService", lambda: "TASK") == first


def test_fallback_when_index_is_unavailable(tmp_path, monkeypatch):
    import context_index

    def unavailable(*args, **kwargs):
        raise OSError("index unavailable")

    monkeypatch.setattr(context_index, "ContextIndex", unavailable)
    provider = IndexedContext(tmp_path)
    assert provider.build("question", lambda: "LEGACY") == "LEGACY"


def test_agent_initializes_context_provider(tmp_path):
    class FakeTools:
        root = tmp_path

    agent = Agent(client=None, tools=FakeTools())
    assert isinstance(agent.context_provider, IndexedContext)
    agent.context_provider.sent.add("test")
    agent.new_chat()
    assert not agent.context_provider.sent
