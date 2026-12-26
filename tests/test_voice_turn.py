"""Simulated clock and transport. No live audio, windows or credentials."""
from types import SimpleNamespace as NS
import threading

import pytest

from companion import voice as v
from companion.capture import Foreground
from companion.voice_audio import Conversation
from companion.voice_turn import address, safe_piece


def buffered():
    return Conversation(5, lookback=10, pause=2)


@pytest.mark.parametrize("text", [
    "我说小祥刚才过来了", "我认识小西。", "去小西天。", "小西湖风景很好",
    "有一只小强。", "我觉得小祥在这", "把小祥写成小西", "刚才他叫小祥。",
])
def test_mentions_are_not_commands(text):
    assert address(text) is None
    c = buffered()
    assert not c.decide(text, 1, 2, keyword=True)
    assert not c.tick(5, False)


@pytest.mark.parametrize("line,expected", [
    ("你现在听见了吗？小西。", "你现在听见了吗？小祥。"),
    ("你还在吗小希", "你还在吗小祥"),
    ("小西，帮我看地图。", "帮我看地图。"),
    ("小祥这关怎么走", "这关怎么走"),
    ("你听一下，小翔，你怎么看？", "你听一下，小祥，你怎么看？"),
    ("我不想去小西天。", "我不想去小西天。"),
    ("小强，帮我一下", "小强，帮我一下"),
])
def test_reply_corrects_only_a_plausible_address(line, expected):
    c = buffered()
    c.played("听见了吗", 1)
    assert not c.decide(line, 4, 6.72, ended=6)
    assert not c.tick(7.95, False)
    assert c.tick(8, False) == {"kind": "reply", "text": expected}
    assert not c.tick(9, False)


def test_wake_requires_an_acoustic_hit_for_ambiguous_names():
    c = buffered()
    c.decide("小西，帮我看一下", 1, 3)
    assert not c.tick(5, False)
    c.reset()
    c.decide("小西，帮我看一下", 1, 3, keyword=True)
    assert c.tick(5, False) == {"kind": "wake", "text": "帮我看一下"}


def test_context_is_verified_short_lived_and_emitted_once():
    c = buffered()
    c.decide("太早了", 1, 2)
    c.decide("第一个问题", 2.5, 3)
    c.decide("右边那条路。", 10, 11)
    c.decide("小祥，怎么走？", 12, 13.72, True, ended=13)
    assert c.pending
    assert not c.tick(14.99, False)
    assert not c.tick(15.4, True)
    c.decide("我是说城东。", 14.7, 17.2, ended=16.5)
    c.decide("我是说城东。", 17.4, 19, ended=18.3)
    assert not c.tick(20.2, False)
    assert c.tick(20.31, False) == {"kind": "wake", "text": "第一个问题。右边那条路。怎么走？我是说城东。"}
    assert not c.pending and not c.tick(22, False)
    c.decide("小祥，你看", 22, 23, True)
    assert c.tick(25, False)["text"] == "你看"


def test_only_adjacent_context_is_checked_for_a_speaker_change():
    c = buffered()
    c.decide("背景一", 1, 3, score=.53)
    c.decide("这关太难了", 4, 5, score=.75)
    c.decide("小祥，怎么走？", 6, 7, True, score=.89)
    c.decide("背景二", 8, 9, score=.54)
    assert c.tick(9.2, False)["text"] == "这关太难了。怎么走？"
    c.decide("下一关", 12, 13, score=.49)
    c.decide("小祥，你看看", 14, 15, True, score=.56)
    c.decide("到哪儿了", 16, 17, score=.51)
    assert c.tick(19, False)["text"] == "下一关。你看看。到哪儿了"


def test_partial_lookback_retains_in_range_words_from_continuous_speech():
    c = buffered()
    text = "太早了。这里有两扇门。"
    stamps = ((1., 0), (2., 1), (3., 2), (3.3, 3), (5., 4), (5.3, 5), (5.6, 6), (6., 7))
    c.decide(text, 1, 8, score=.71, words=stamps)
    c.tick(12.2, False)
    c.tick(13.4, False)
    c.decide("小祥", 14, 15, True, score=.75, heard_at=14.5)
    c.decide("往哪走？", 16, 18, score=.7)
    assert c.tick(20, False) == {"kind": "wake", "text": "…这里有两扇门。往哪走？"}
    assert not c.buffer.past


def test_unknown_alignment_and_expired_prefix_are_not_guessed_or_replayed():
    c = buffered()
    c.decide("太早了", 1, 6, words=((1., 0), (3., 1), (5., 2)))
    c.decide("已经  改写", 3, 8, words=((3., 0), (7., 5)))
    c.decide("小祥，继续说", 16, 17, True)
    assert c.tick(19, False)["text"] == "继续说"


def test_single_name_arms_followup_or_uses_recent_question():
    c = buffered()
    c.decide("小祥。", 1, 2, True)
    assert c.kind == "wake" and not c.pending
    assert not c.tick(4, False)
    c.decide("看看我这边", 6.8, 9)
    assert c.tick(11, False) == dict(kind="wake", text="看看我这边")
    c.decide("现在轮到谁了？", 13, 14)
    c.decide("小祥。", 15, 16, True)
    assert c.tick(18, False) == dict(kind="wake", text="现在轮到谁了？")
    c.played("在", 20)
    c.decide("小祥", 21, 22, True)
    assert c.kind == "reply"
    c.decide("等一下", 23, 24)
    assert c.tick(26, False) == dict(kind="reply", text="等一下")


@pytest.mark.parametrize("cancel", ["取消", "不要发。", "/approve", "确认执行", "！reset", "批准"])
def test_cancel_and_control_clear_all_context(cancel):
    c = buffered()
    c.decide("上文", 1, 2)
    c.decide("小祥，帮我", 3, 4, True)
    c.decide(cancel, 5, 6)
    assert not c.tick(9, False)
    assert not c.buffer.past and not c.pending


def test_reset_privacy_expiry_and_no_context_for_automatic_reply():
    c = buffered()
    c.decide("隐私窗口前的片段", 1, 2)
    c.reset()
    c.decide("小祥，听得到吗", 4, 5, True)
    assert c.tick(7, False)["text"] == "听得到吗"
    c.decide("这一句也不能带上", 9, 10)
    c.played("收到", 11)
    c.decide("在吗在吗在吗？", 15.9, 18.6, ended=18)
    assert c.tick(20, False) == dict(kind="reply", text="在吗？")
    c.decide("这段应过期", 21, 22)
    c.tick(31.1, False)
    assert not c.buffer.past
    assert not safe_piece("［HERMES_FOO］")


def desktop(monkeypatch):
    cfg = dict(voice=dict(enabled=True, desktop_wake=True), allow_processes=[],
               deny_processes=["private.exe"], non_game_processes=["browser.exe"])
    app = NS(config=cfg, _stop=threading.Event(), paused=False, state={"enabled": True})
    app.voice = v.Voice(app)
    monkeypatch.setattr(v, "idle_seconds", lambda: 1)
    return app


def test_desktop_permission_and_pause(monkeypatch):
    app = desktop(monkeypatch)
    fg = Foreground(process="browser.exe")
    monkeypatch.setattr(v, "foreground", lambda: fg)
    assert app.voice.eligible() and app.voice.manual
    app.voice.toggle()
    assert not app.voice.eligible()
    app.voice.toggle()
    assert app.voice.eligible()
    app.voice.toggle_manual()
    assert not app.voice.eligible()
    app.voice.toggle_manual()
    for process in ("LockApp.exe", "", "private.exe"):
        fg = Foreground(process=process)
        assert not app.voice.eligible()
    fg = Foreground(process="explorer.exe", window_class="Shell_TrayWnd")
    assert app.voice.eligible()
    app.paused = True
    assert not app.voice.eligible()


def test_history_keeps_wake_enabled_on_desktop(monkeypatch):
    app = desktop(monkeypatch)
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="pythonw.exe", title="陪玩 · 语音记录"))
    assert app.voice.eligible()
    app.voice.toggle_manual()
    assert not app.voice.eligible()
    app.voice.toggle_manual()
    app.paused = True
    assert not app.voice.eligible()


def test_only_final_text_and_matching_reply_archived(monkeypatch, caplog):
    voice = desktop(monkeypatch).voice
    clock = [3.]
    monkeypatch.setattr(v, "time", NS(monotonic=lambda: clock[0]))
    saved = []
    voice._record = lambda *args: saved.append(args)
    msg = dict(id="a" * 32, kind="wake", text="原始文本和电视")
    link = object.__new__(v.Link)
    link.url = "https://example.invalid/voice"
    def post(*args, **kwargs):
        clock[0] += .2
        return NS(status_code=202, raise_for_status=lambda: None,
                  json=lambda: {"accepted": True, "accepted_text": "最后的文本"})
    link.http = NS(post=post)
    caplog.set_level("INFO", "companion")
    assert voice._submit(link, msg, 1.)
    assert saved == [("user", "最后的文本", msg["id"])]
    clock[0] = 9.2
    def say(text, active, on_first_audio):
        clock[0] = 10.
        on_first_audio(clock[0])
        assert "说完到首音约 9.00s" in caplog.text and "语音播报已完成" not in caplog.text
        clock[0] = 12.
        return active()
    voice.speech = NS(speak=say)
    assert voice._play_reply(dict(reply_to=msg["id"], text="小祥的回答"), 9.2, lambda: True)
    assert saved[-1][:3] == ("assistant", "小祥的回答", msg["id"])
    assert "等回复 6.0 秒" in saved[-1][-1]
    assert not voice.waiting and "说完到首音约 9.00s" in caplog.text
    assert all(s not in caplog.text for s in (msg["text"], "最后的文本", "小祥的回答"))


@pytest.mark.parametrize("wrote", [True, False])
def test_timing_survives_interruption_but_does_not_reuse_previous_audio(monkeypatch, caplog, wrote):
    voice = desktop(monkeypatch).voice
    voice._record = lambda *args: None
    voice.waiting["test"] = (1., 3., 4.)
    monkeypatch.setattr(v, "time", NS(monotonic=lambda: 12.))
    caplog.set_level("INFO", "companion")

    def interrupted(text, active, on_first_audio):
        if wrote:
            on_first_audio(10.)
        return False

    voice.speech = NS(speak=interrupted, tts=NS(first_audio_at=6.))
    assert not voice._play_reply(dict(reply_to="test", text="不写入日志"), 9., lambda: True)
    assert ("说完到首音约 9.00s" in caplog.text) == wrote
    assert ("语音播报未确认完成" in caplog.text) == wrote
    assert ("语音播报未开始" in caplog.text) != wrote
    assert "语音播报已完成" not in caplog.text and "不写入日志" not in caplog.text


def test_task_result_is_distinct_from_initial_voice_ack(monkeypatch):
    voice = desktop(monkeypatch).voice
    saved, spoken = [], []
    voice._record = lambda *args: saved.append(args)
    voice.speech = NS(speak=lambda text, active, first: spoken.append(text) or True)
    assert voice._play_reply({"id": "one", "reply_to": "wake", "text": "我去看看"}, 3, lambda: True)
    assert voice._play_reply({"id": "two", "task_for": "wake", "text": "查到了"}, 8, lambda: True)
    assert spoken == ["我去看看", "查到了"]
    assert saved == [("assistant", "我去看看", "wake", ""), ("assistant", "查到了", "two", "语音任务结果")]


def test_send_failure_labelled_and_filtered_not_saved(monkeypatch):
    voice = desktop(monkeypatch).voice
    saved = []
    voice._record = lambda *args: saved.append(args)
    msg = dict(id="a" * 32, kind="reply", text="你在吗")
    assert not voice._submit(NS(send=lambda data: False), msg, None)
    assert not saved
    def fail(data):
        raise TimeoutError
    with pytest.raises(TimeoutError):
        voice._submit(NS(send=fail), msg, None)
    assert saved == [("failed", msg["text"], msg["id"])]
    assert not voice.waiting


def test_resuming_immediately_opens_a_fresh_subscription_and_drops_stale_event(monkeypatch):
    app = desktop(monkeypatch)
    voice = app.voice
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="browser.exe"))
    started, new_poll, release, done = (threading.Event() for _ in range(4))
    class Link:
        def __init__(self, cfg):
            self.generation = voice.generation

        def poll(self, cursor):
            if self.generation == 0:
                started.set()
                release.wait(4)
                done.set()
                return {"enabled": True, "cursor": "old", "messages": [{"text": "old"}]}
            new_poll.set()
            voice.stop.wait(4)
            return {"enabled": True, "cursor": "new", "messages": []}
    monkeypatch.setattr(v, "Link", Link)
    thread = threading.Thread(target=voice.poll, daemon=True)
    thread.start()
    try:
        assert started.wait(2)
        voice.invalidate()
        assert new_poll.wait(2)
        release.set()
        assert done.wait(2)
    finally:
        voice.stop.set()
        release.set()
        thread.join(2)
    assert voice.incoming.empty() and not voice.online


def test_nothing_queued_while_away_or_viewing_private_window(monkeypatch):
    app = desktop(monkeypatch)
    monkeypatch.setattr(v, "idle_seconds", lambda: 300)
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="browser.exe"))
    assert not app.voice.eligible()
    app.voice.cfg["pause_when_idle"] = False
    monkeypatch.setattr(v, "idle_seconds", lambda: 3600.)
    assert app.voice.eligible()
    app.paused = True
    assert not app.voice.eligible()
    app.paused = False
    app.state["enabled"] = False
    assert not app.voice.eligible()
    app.state["enabled"] = True
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="LockApp.exe"))
    assert not app.voice.eligible()
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="browser.exe"))
    monkeypatch.setattr(v, "idle_seconds", lambda: 0)
    assert app.voice.eligible()
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="private.exe"))
    assert not app.voice.eligible()
