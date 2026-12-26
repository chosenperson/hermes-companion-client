"""No real mic, persistent speaker, paid endpoint, or messaging service."""
import threading
import time
from types import SimpleNamespace as NS

import pytest

np = pytest.importorskip("numpy")
from companion import voice as v
from companion import microphone as mic
from companion import voice_audio as va
from companion.capture import Foreground
from companion.voiceprint import Match


def test_device_keeps_stronger_stereo_channel_ignores_phase_cancellation():
    obj = object.__new__(mic.Microphone)
    obj.power = np.zeros(2)
    obj.channel = obj.resampler = None
    tone = np.sin(np.arange(1024)).astype(np.float32) * .01
    quiet = np.zeros_like(tone)
    assert np.allclose(obj.mono(np.column_stack((quiet, tone))), tone)
    assert np.allclose(obj.mono(np.column_stack((-tone, tone))), tone)
    assert obj.channel == 1
    boosted, _ = mic.gain_for_detection(tone / 10, 0)
    assert np.max(np.abs(boosted)) > .005
    assert not mic.gain_for_detection(quiet, 0)[0].any()


def test_input_never_falls_back_to_a_different_mic(monkeypatch):
    sd = pytest.importorskip("sounddevice")
    pytest.importorskip("soxr")
    def find(device, kind):
        assert device == "specific endpoint" and kind == "input"
        raise ValueError("endpoint gone")
    monkeypatch.setattr(sd, "query_devices", find)
    monkeypatch.setattr(sd, "InputStream", lambda **kw: pytest.fail("wrong mic"))
    with pytest.raises(ValueError):
        mic.Microphone({"input_device": "specific endpoint"})


def test_native_callback_buffers_resamples_and_releases(monkeypatch):
    sd = pytest.importorskip("sounddevice")
    pytest.importorskip("soxr")
    seen = []
    monkeypatch.setattr(sd, "query_devices",
                        lambda d, k: dict(index=93, default_samplerate=48000, max_input_channels=2))
    def mock_stream(**opts):
        assert opts["samplerate"] == 48000 and opts["channels"] == 2 and opts["device"] == 93
        def start():
            for i in range(30):
                tone = np.sin((np.arange(480) + i * 480) * np.pi / 32).astype(np.float32)
                opts["callback"](np.stack((tone, -tone), axis=1), 480, None, NS(input_overflow=i == 0))
        return NS(start=start, close=lambda: seen.append("closed"))
    monkeypatch.setattr(sd, "InputStream", mock_stream)
    with mic.Microphone({}) as stream:
        first, lost = stream.read()
        second, lost2 = stream.read()
        assert lost and not lost2
        assert np.std(first) > .5 and len(second) == va.BLOCK
    assert seen == ["closed"]


def test_take_keeps_both_sides_of_a_long_pause():
    rows = [NS(start=3100, samples=np.ones(16000)), NS(start=45000, samples=np.ones(21000))]
    vad = NS(accept_waveform=lambda _: None, reset=lambda: None, flush=lambda: None,
             empty=lambda: not rows, front=rows[0])
    def pop():
        rows.pop(0)
        vad.front = rows[0] if rows else None
    vad.pop = pop
    raw = np.arange(88000, dtype=np.float32)
    clip = mic.trim_recording(raw, vad)
    assert 0 < clip[0] < 3100 and clip[-1] > 66000


def test_earliest_speech_time_and_one_reply_only():
    c = va.Conversation(5)
    assert c.decide("在这边", 0.1, 1.0) is None
    c.played("在哪？", 10)
    assert c.decide("在这里", 14.9, 23.5) == {"text": "在这里", "kind": "reply"}
    assert c.decide("下一句", 23.7, 25) is None
    c.played("这边吗？", 30)
    assert c.decide("不对", 35.1, 36.1) is None


@pytest.mark.parametrize("name", ["小祥", "晓祥", "小翔", "笑翔"])
def test_wake_and_followup(name):
    c = va.Conversation(5)
    assert not c.decide(name, 0, 1, True)
    assert c.kind == "wake" and c.until == 6
    assert c.decide("等我一下", 5, 6.9) == {"text": "等我一下", "kind": "wake"}
    assert c.decide(name + "，走左边！", 9, 11, True) == {"text": "走左边！", "kind": "wake"}
    assert c.decide("我觉得" + name + "在这", 11, 12, True) is None


@pytest.mark.parametrize("utterance", ["取消。", "别发", "／stop", "!who", "/approve", "[标记]", "。", "一" * 301])
def test_cancellation_or_command_not_forwarded(utterance):
    c = va.Conversation(5)
    c.played("有人吗？", 10)
    assert c.decide(utterance, 11, 12) is None


def test_playback_must_drain_and_remain_active(monkeypatch):
    speech = object.__new__(va.Speech)
    speech.dialog = va.Conversation()
    speech.vad = NS(reset=lambda: None)
    speech.tts = NS(play=lambda *a: False)
    monkeypatch.setattr(va.time, "sleep", lambda _: None)
    assert not speech.speak("你来了！", lambda: True)
    assert speech.dialog.until == 0
    speech.tts = NS(play=lambda *a: True)
    assert not speech.speak("[SILENT]", lambda: True)
    assert speech.speak("（抬头）你来了！", lambda: True)
    assert speech.dialog.until > time.monotonic()
    assert not speech.dialog.decide("你来了！", 1.0, 2.0)
    assert speech.dialog.decide("我到了", 1.1, 3.0)["text"] == "我到了"


def fake_speech(result):
    speech = object.__new__(va.Speech)
    speech.guard = NS(match=lambda x: result)
    speech.dialog = va.Conversation()
    speech.vad = NS(accept_waveform=lambda x: None, empty=lambda: False, pop=lambda: None,
                    front=NS(samples=np.arange(va.RATE * 3, dtype=np.float32)))
    speech.keyword = lambda *_a, **_kw: True
    return speech


def test_other_speaker_never_reaches_asr():
    speech = fake_speech(Match(False, 0.15, 0.48))
    speech.dialog.played("看看地图", 7)
    speech.transcribe = lambda _: pytest.fail("unverified ASR")
    assert speech.feed([], 11) is None


def test_mixed_speech_filters_before_wake_and_reply():
    speech = fake_speech(Match(True, 0.75, 0.50, True, "isolated", 2, ((0, 16000), (32000, 48000))))
    chunks = {0: "小祥，走左边", 32000: "还是右边？"}
    def transcribe(x):
        assert len(x) == va.RATE
        return chunks[x[0]]
    speech.transcribe = transcribe
    assert speech.feed([], 11) == dict(kind="wake", text="走左边…还是右边？")
    chunks[0] = "我在想"
    assert not speech.feed([], 13)
    speech.dialog.played("你说呢", 11)
    assert speech.feed([], 19)["kind"] == "reply"


def sample_app():
    app = NS(config=dict(voice=dict(enabled=True), allow_processes=[], deny_processes=["secret.exe"],
                         non_game_processes=["browser.exe"]),
             _stop=threading.Event(), paused=False, state=dict(enabled=True))
    app.voice = v.Voice(app)
    app.voice.bounds = (0, 0, 1920, 1080)
    return app


def test_gating_and_epoch(monkeypatch):
    app = sample_app()
    monkeypatch.setattr(v, "idle_seconds", lambda: 1)
    def fg(name, bounds=(0, 0, 1920, 1080)):
        return Foreground(process=name, rect=bounds)
    assert v.allowed(app, fg("game.exe"), False)
    assert not v.allowed(app, fg("browser.exe"), False)
    assert not v.allowed(app, fg("game.exe", (1920, 0, 3840, 1080)), False)
    assert not v.allowed(app, fg("secret.exe"), True)
    assert not v.allowed(app, fg(""), True)
    assert v.allowed(app, fg("windowed.exe", (12, 20, 500, 380)), True)
    app.paused = True
    assert not v.allowed(app, fg("game.exe"), True)
    app.paused = False
    monkeypatch.setattr(v, "idle_seconds", lambda: 310)
    assert not v.allowed(app, fg("game.exe"), False)
    voice = app.voice
    voice.online = time.monotonic() + 20
    voice.invalidate()
    assert voice.generation == 1 and not voice.active(0)


def test_missing_profile_does_not_open_input(monkeypatch):
    app = sample_app()
    voice = app.voice
    voice.stop.set()
    voice.speech = NS(guard=NS(ready=lambda: False), reset=lambda: None)
    monkeypatch.setattr(mic, "Microphone", lambda *a: pytest.fail("no enrollment"))
    voice.listen(0)
    assert "仅播报" in voice.status


@pytest.mark.parametrize("status,resp,expected", [(200, {"filtered": True, "accepted": False}, False),
    (202, {"accepted": True}, True), (302, {"accepted": True}, None), (200, {}, None)])
def test_accepted_or_filtered_no_auto_retry(status, resp, expected):
    link = object.__new__(v.Link)
    link.url = "https://example.invalid/voice"
    calls = []
    def post(url, **kw):
        assert kw["allow_redirects"] is False
        calls.append(kw["json"])
        return NS(status_code=status, json=lambda: resp, raise_for_status=lambda: None)
    link.http = NS(post=post)
    msg = dict(kind="wake", text="你好", id="a" * 32)
    if expected is None:
        with pytest.raises(ValueError):
            link.send(msg)
    else:
        assert link.send(msg) is expected
    assert calls == [msg]
