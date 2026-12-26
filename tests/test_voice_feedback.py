"""No paid requests, live microphone, visible windows or actual audio output."""
from types import SimpleNamespace as NS
import threading
import time

import pytest

from companion import voice as v
from companion.capture import Foreground
from companion.voice_audio import Conversation
from companion.voice_feedback import Feedback, PROMPTS, prepare, phrase_for, _trim

np = pytest.importorskip("numpy")
from companion import microphone


@pytest.mark.parametrize("text,expected", [
    ("你听得见吗？", "heard"), ("帮我看一下地图。", "look"),
    ("能看看这个吗？", "look"), ("这个地方怎么走", "wait"),
])
def test_script_selection(text, expected):
    assert phrase_for(text) == expected


def audio():
    tone = np.sin(np.arange(3200)*.4) * 10000
    return np.r_[np.zeros(2000), tone, np.zeros(2000)].astype("<i2").tobytes()


def test_crop_only_padding_and_reject_bad_audio():
    original = audio()
    trimmed = _trim(original, 8000)
    assert trimmed in original and len(trimmed) < len(original)
    assert len(trimmed) == 2 * (3200 + (4 + 8) * 80)
    for bad in (b"", b"x" * 3001, b"\0" * 8000, b"xx" * 50000):
        with pytest.raises(ValueError):
            _trim(bad, 8000)


def test_generate_once_protected_fixed_phrases_only(tmp_path, monkeypatch):
    pytest.importorskip("win32crypt")
    path = tmp_path/"feedback.dpapi"
    cfg = dict(feedback_file=str(path), tts=dict(voice_id="dummy", model="test",
               sample_rate=8000, endpoint="https://example.invalid"))
    made = []
    def synthesize(self, text):
        made.append(text)
        return audio()
    monkeypatch.setattr("companion.online_tts.OnlineTTS.synthesize_clip", synthesize)
    cues = prepare(cfg)
    assert made == list(PROMPTS.values())
    pcm = _trim(audio(), 8000)
    original = path.read_bytes()
    assert pcm not in original
    assert prepare(cfg).clips == cues.clips
    assert made == list(PROMPTS.values())
    cfg["tts"]["playback_gain"] = .6
    assert Feedback(cfg).clips["heard"] == pcm
    cfg["tts"]["voice_id"] = "other"
    with pytest.raises(Exception):
        Feedback(cfg)
    path.write_bytes(original[:-8])
    with pytest.raises(Exception):
        Feedback(cfg)
    assert made == list(PROMPTS.values())


def test_name_without_body_waits_until_quiet_does_not_post_or_repeat():
    c = Conversation(5, lookback=10, pause=2)
    c.decide("小祥。", 1, 2.7, True, ended=2)
    assert not c.name_due(2.9, False)
    assert not c.name_due(3.3, False)
    assert not c.name_due(3.51, False)
    assert c.name_due(4.01, False) and not c.name_due(4.7, False)
    assert c.tick(4.5, False) is None and not c.pending
    c.reset()
    c.decide("小祥。", 6, 7.7, True, ended=7)
    assert not c.name_due(9.01, True)
    assert not c.name_due(9.2, False)
    c.decide("怎么走", 7.8, 10, False, ended=9.3)
    assert not c.name_due(11, False)
    assert c.tick(11.31, False) == {"kind": "wake", "text": "怎么走"}


def test_previous_question_only_one_ack_and_no_cue_for_cancel():
    c = Conversation(5, lookback=10, pause=2)
    c.decide("在哪里？", 4, 5)
    c.decide("小祥", 6, 7, True)
    assert c.pending and not c.name_due(8.5, False)
    c.decide("取消", 8, 9)
    assert not c.name_due(10, False) and not c.tick(11, False)


def setup_voice(monkeypatch):
    app = NS(config=dict(voice=dict(enabled=True, desktop_wake=True), allow_processes=[],
                         deny_processes=[], non_game_processes=[]),
             _stop=threading.Event(), paused=False, state=dict(enabled=True))
    voice = app.voice = v.Voice(app)
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="editor.exe"))
    monkeypatch.setattr(v, "idle_seconds", lambda: 0)
    voice.online = time.monotonic() + 30
    dialog = Conversation(5, lookback=10, pause=2)
    state = NS(opened=False, played=[], resets=[], played_at=None)
    voice.speech = NS(dialog=dialog, guard=NS(ready=lambda: True),
                      vad=NS(is_speech_detected=lambda: False),
                      reset_audio=lambda: state.resets.append(True))
    def play(name, active):
        assert not state.opened and active()
        state.played.append(name)
        state.played_at = time.monotonic()
        return True
    voice.cues = NS(play=play, output=NS(first_audio_at=None))
    return voice, state


@pytest.mark.parametrize("case", ["name", "wake", "reply"])
def test_mic_closed_before_ack_only_real_input_queued_once(monkeypatch, case):
    voice, state = setup_voice(monkeypatch)
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="pythonw.exe", title="陪玩 · 语音记录"))
    d = voice.speech.dialog
    def feed(samples, now):
        voice.speech.last_end = now - 2
        if case == "name":
            return d.decide("小祥", now - 3, now - .4, True, ended=now-2.05)
        if case == "reply":
            d.played("说说看", now - 5.)
        d.decide("小祥，看看地图", now - 3, now - 1.3, True, ended=now-2.1)
        return d.tick(now, False)
    voice.speech.feed = feed
    class Mic:
        def __init__(self, cfg):
            self.reads = 0
        def __enter__(self):
            state.opened = True
            return self
        def read(self):
            self.reads += 1
            assert state.opened and self.reads == 1
            return None, False
        def __exit__(self, *exc):
            state.opened = False
    monkeypatch.setattr(microphone, "Microphone", Mic)
    voice.listen(0)
    assert not state.opened and state.resets == [True]
    if case == "name":
        assert voice.outgoing.empty() and state.played == ["name"]
        assert d.until >= state.played_at + 5 and d.kind == "wake"
    else:
        assert state.played == ["look"] and not d.kind and not d.pending
        _, queued, msg, ended = voice.outgoing.get_nowait()
        assert msg["kind"] == case and msg["text"] == "看看地图"
        assert ended < queued <= state.played_at and voice.outgoing.empty()
    assert not voice.waiting and voice.incoming.empty()


def test_offline_cue_cannot_prevent_submission_or_bypass_pause(monkeypatch):
    voice, state = setup_voice(monkeypatch)
    started, released = threading.Event(), threading.Event()
    def send(msg):
        started.set()
        assert released.wait(2)
        return True
    def cue(name, active):
        assert started.wait(2)
        released.set()
        raise OSError("device unavailable")
    voice.cues.play = cue
    msg = dict(kind="reply", id="f"*32, text="继续走吧")
    assert voice._trial_submit(NS(send=send), msg, time.monotonic(), lambda: True)
    assert released.is_set() and list(voice.waiting) == [msg["id"]]
    assert not voice._feedback("heard", lambda: False, 1)
    assert state.resets == [True]


@pytest.mark.parametrize("opening", ["idle", "name", "reply"])
def test_ready_on_first_mic_block_and_single_wake_while_still_recording(monkeypatch, opening):
    voice, state = setup_voice(monkeypatch)
    voice.cues = None
    dialog = voice.speech.dialog
    if opening == "reply":
        dialog.played("请说", time.monotonic())
    elif opening == "name":
        dialog.decide("小祥。", time.monotonic() - 1, time.monotonic(), True)
    events = []
    blocks = []
    def ping(kind, active):
        assert active() and state.opened and blocks
        events.append((kind, len(blocks)))
        return True
    voice.beeper = NS(play=ping)
    voice.speech.reset = lambda: None
    def feed(samples, now):
        if len(blocks) == 2 and opening == "idle":
            voice.speech.wake_signal = True
        if len(blocks) == 4:
            voice.incoming.put_nowait((0, now, None))
    voice.speech.feed = feed
    class Mic:
        def __init__(self, cfg):
            pass
        def __enter__(self):
            state.opened = True
            return self
        def read(self):
            blocks.append(True)
            assert len(blocks) <= 4
            return np.zeros(512, np.float32), False
        def __exit__(self, *exc):
            state.opened = False
    monkeypatch.setattr(microphone, "Microphone", Mic)
    voice.listen(0)
    assert not state.opened and len(blocks) == 4 and voice.outgoing.empty()
    assert events == ([("wake", 2)] if opening == "idle" else [("ready", 1)])
