"""Copilotモードの完了待ちと入力の計測（WR-02-06〜08, WR-01-07）。ブラウザは使わず、時計と画面の状態を模擬する"""
import logging
import os
from pathlib import Path

import pytest

import copilot_client as mod
from copilot_adapter import make_agent_client

BEFORE = {"count": 0, "text": "", "revision": 0}


@pytest.fixture
def wait(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))

    def go(timeline, **kw):
        """timeline: [(開始時刻, 本文, 停止ボタンの有無)]。(確定時刻, 本文) を返す"""
        clock["t"] = 0.0
        client = mod.CopilotClient(**kw)

        def state():
            _, text, generating = [x for x in timeline if x[0] <= clock["t"]][-1]
            return {"count": 1 if text else 0, "text": text, "revision": len(text), "generating": generating}
        client._state = state
        return clock_after(client._wait_reply(BEFORE), clock)
    return go


def clock_after(text, clock):
    return clock["t"], text


def test_finishes_soon_after_the_stop_button_disappears(wait):
    """WR-02-06"""
    t, text = wait([(0, "", True), (2, "完成", True), (3, "完成", False)], stable_sec=6.0)
    assert text == "完成" and 4.0 <= t <= 4.5


def test_late_text_after_the_button_is_not_cut(wait):
    """WR-02-06: 本文が変わり続ける間は待つ"""
    t, text = wait([(0, "a", True), (3, "a", False), (3.5, "ab", False), (4.2, "abc", False)])
    assert text == "abc" and t >= 5.2


def test_button_that_comes_back_is_not_completion(wait):
    _, text = wait([(0, "考え中", True), (3, "考え中", False), (3.5, "考え中", True), (6, "回答", True), (7, "回答", False)])
    assert text == "回答"


def test_waits_8_seconds_without_the_button(wait):
    """WR-02-06"""
    t, _ = wait([(0, "", False), (1, "x", False)])
    assert 9.0 <= t <= 9.5


def test_open_code_fence_waits_longer(wait):
    """WR-02-07"""
    t, text = wait([(0, "```\na", True), (2, "```\na", False), (6, "```\na\n```", False)])
    assert text.endswith("\n```") and t >= 7.0


def test_inner_fence_does_not_close_the_outer_one(wait):
    """R-13, WR-02-07: 4個の囲みの中に3個の囲みがあっても、外側が閉じるまで待つ"""
    part = "````markdown\n# x\n```python\nprint(1)"
    t, text = wait([(0, part, True), (2, part, False), (6, part + "\n```\n````", False)])
    assert text.endswith("\n````") and t >= 7.0


def test_input_timing_is_logged(monkeypatch):
    """WR-02-08"""
    class Box:
        def click(self): pass
        def evaluate(self, *a): self.text = a[1]
        def inner_text(self, **k): return ""  # 貼り付けも一括入力も反映されない場合
        def fill(self, t): pass
        def press_sequentially(self, *a, **k): pass
        def press(self, *a): pass
    client = make_agent_client(mode="copilot")
    records = []
    handler = logging.Handler()
    handler.emit = lambda r: records.append(r.getMessage())
    mod.LOG.addHandler(handler)
    try:
        monkeypatch.setattr(client, "_wait_ready", lambda: False)
        monkeypatch.setattr(client, "_wait_previous_generation", lambda: None)
        monkeypatch.setattr(client, "_state", lambda: {**BEFORE, "generating": False})
        monkeypatch.setattr(client, "_input_box", Box)
        monkeypatch.setattr(client, "_submit", lambda box: "button")
        monkeypatch.setattr(client, "_wait_reply", lambda before: "ok")
        client._chat_open = True
        client._ctx = object()
        client._page = type("Page", (), {"evaluate": lambda *a: None})()
        assert client.ask("こんにちは").answer == "ok"
    finally:
        mod.LOG.removeHandler(handler)
        client._ctx = None
    line = next(r for r in records if r.startswith("input_timing"))
    for key in ("chars=5", "paste=", "fill=", "keys=", "submit="):
        assert key in line


def test_tests_do_not_write_to_the_users_log():
    """WR-01-07"""
    files = [Path(h.baseFilename) for h in mod.LOG.handlers if isinstance(h, logging.FileHandler)]
    assert files == [Path(os.environ["COPILOT_CLIENT_LOG"]).absolute()]
    assert files[0].parent != Path(mod.__file__).parent


def test_public_interface_is_kept():
    """WR-11-01: 既存の引数は、順序と既定値を変えない"""
    import inspect
    params = inspect.signature(mod.CopilotClient.__init__).parameters
    assert list(params)[1:13] == [
        "profile_dir", "selectors", "headless", "login_wait_sec", "first_reply_sec", "stable_sec", "max_reply_sec",
        "type_delay_ms", "debug_dir", "prompt_filter", "on_login_required", "mode"]
    assert params["stable_sec"].default == 5.0 and params["mode"].default is None


@pytest.mark.parametrize("sent_after, clicks, ok", [(0, 0, True), (1, 1, True), (9, 1, False)])
def test_click_without_effect_is_not_treated_as_sent(monkeypatch, sent_after, clicks, ok):
    """WR-02-09: 画面の準備前にボタンを押すと、文が入力欄に残る。押し直し、だめなら早くエラーにする"""
    clock, done = {"t": 0.0}, []
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(mod.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    client = mod.CopilotClient()
    monkeypatch.setattr(client, "_state", lambda: {**BEFORE, "generating": False})
    monkeypatch.setattr(client, "_submit", lambda box: done.append(1))
    box = type("Box", (), {"inner_text": lambda self, **k: "" if len(done) >= sent_after else "残った文"})()
    if ok:
        client._confirm_sent(box, BEFORE)
    else:
        with pytest.raises(mod.SendFailed, match="入力欄に残っています"):
            client._confirm_sent(box, BEFORE)
    assert len(done) == clicks and clock["t"] < 11
