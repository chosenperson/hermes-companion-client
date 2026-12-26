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
    speech.vad = NS(accept_waveform=lambda x: None, empty=lambda: False, pop=lambda: None, reset=lambda: None,
                    front=NS(samples=np.arange(va.RATE * 3, dtype=np.float32)))
    speech.reset_audio()
    speech.keyword = lambda *_a, **_kw: True
    return speech


def test_other_speaker_never_reaches_asr():
    speech = fake_speech(Match(False, 0.15, 0.48))
    speech.dialog.played("看看地图", 7)
    speech.transcribe = lambda _: pytest.fail("unverified ASR")
    assert speech.feed([], 11) is None


@pytest.mark.parametrize("spelling", ["X祥g。", "小象。", "想。"])
@pytest.mark.parametrize("hit", [True, False])
def test_tiny_name_needs_matching_acoustics_and_opens_only_a_window(spelling, hit):
    speech = fake_speech(Match(True, .68, .50))
    speech.keyword = lambda *a, **kw: hit
    speech.transcribe = lambda _: spelling
    assert speech._recognize(np.ones(15000, np.float32), 1, 3) is None
    assert bool(speech.dialog.kind) == hit and not speech.dialog.pending


def streaming_opening():
    speech = fake_speech(Match(True, .68, .50))
    speech._raw.append(np.ones(12000, np.float32))
    speech._count = 12000
    speech.preview_kws = NS(create_stream=lambda: NS(accept_waveform=lambda *a: None),
                            is_ready=lambda s: True, decode_stream=lambda s: None,
                            keyword_spotter=NS(get_result=lambda s: NS(keyword="小祥", timestamps=[.10])))
    speech._preview()
    assert speech.wake_signal and not speech.dialog.kind
    speech.wake_signal = False  # the output loop consumes the cue immediately
    return speech


def test_streaming_call_keeps_same_speaker_body_when_asr_drops_the_name():
    speech = streaming_opening()
    speech.transcribe = lambda _: "我没有这么说"
    speech.keyword = lambda *a, **kw: pytest.fail("already heard")
    assert speech.feed([], 4) == dict(kind="wake", text="我没有这么说")
    assert not speech.wake_signal and speech._hit_sample is None
    assert speech.feed([], 8) is None
    speech.reset()
    speech.guard.match = lambda samples: Match(False, .15, .48)
    speech._raw.append(np.ones(12000, np.float32))
    speech._preview()
    assert not speech.wake_signal and not speech.dialog.kind


@pytest.mark.parametrize("text", ["取消", "别发。", "确认执行", "/approve", "！reset"])
def test_streaming_call_never_bypasses_cancel_and_command_filters(text):
    s = streaming_opening()
    s.dialog = va.Conversation(5, lookback=10, pause=2)
    s.dialog.decide("前文", 1, 2, score=.65)
    s.transcribe = lambda _: text
    assert s.feed([], 7) is None
    assert not s.dialog.pending and not s.dialog.buffer.past and not s.wake_signal
    assert not s.dialog.tick(10, False)


@pytest.mark.parametrize("text", ["我说小祥来了", "他们说小，祥今天不会来", "把小祥叫过来", "去小巷里找"])
def test_interior_hit_never_turns_quoted_text_into_a_command(text):
    s = fake_speech(Match(True, .71, .48))
    s._count, s._hit_sample = 4 * va.RATE, 2 * va.RATE
    s.transcribe = lambda _: text
    assert s.feed([], 7) is None and not s.wake_signal and not s.dialog.kind


@pytest.mark.parametrize("text", ["刚才那段没听清小祥重来一遍", "刚才那段没听清，重来一遍"])
def test_interior_acoustic_hit_remembers_both_sides_and_does_not_move_the_lookback(text):
    s = fake_speech(Match(True, .72, .48))
    s.dialog = va.Conversation(5, lookback=10, pause=2)
    s.dialog.decide("太早", 5, 6, score=.7)
    s.dialog.decide("这局", 7, 8, score=.7)
    s._count, s._hit_sample = 4 * va.RATE, 2 * va.RATE
    s.transcribe = lambda _: text
    # The name occurred at 16; preserve the part from 7, not the one from 5.
    assert not s.feed([], 18) and s.wake_signal
    s.dialog.decide("最后一句", 18.5, 20.7, ended=20, score=.7)
    assert not s.dialog.tick(21.98, False)
    assert s.dialog.tick(22, False) == dict(kind="wake", text=f"这局。{text}。最后一句")
    assert s.dialog.tick(24, False) is None


def test_verified_cue_cannot_release_rejected_audio_or_past_text_alone():
    s = streaming_opening()
    s.dialog = va.Conversation(5, lookback=10, pause=2)
    s.dialog.decide("还有前面", 1, 2, score=.65)
    s.transcribe = lambda _: pytest.fail("never decode rejected audio")
    s.guard.match = lambda _: Match(False, .15, .5, True, "overlap", 2)
    assert not s.feed([], 7) and not s.dialog.pending and not s.wake_signal
    assert s.dialog.name_due(8.5, False)
    assert not s.dialog.tick(10, False)
    assert s.dialog.kind == "wake" and not s.dialog.pending
    s.reset()
    assert not s.dialog.kind and not s.dialog.buffer.past
    assert s._hit_sample is None and not s._previewed


def test_streaming_proof_cannot_leak_across_a_reset_or_into_another_speaker():
    s = streaming_opening()
    s.guard.match = lambda _: Match(True, .71, .5, True, "isolated", 2, ((24000, 47000),))
    s.transcribe = lambda _: "帮我放段相声"
    assert not s.feed([], 5) and not s.dialog.kind
    s = streaming_opening()
    s.transcribe = lambda _: "帮我放段相声"
    s.reset()
    assert not s.feed([], 5) and not s.dialog.kind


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


def test_tv_speaking_first_cannot_extend_reply_window():
    speech = fake_speech(Match(True, .71, .50, True, "isolated", 2, ((32000, 48000),)))
    speech.transcribe = lambda _: "我准备好了"
    speech.dialog.played("我在", 11)
    # This 3-second clip starts at 15.28. Only the last second is the owner.
    assert speech.feed([], 19) is None
    speech.dialog.played("我在", 20)
    assert speech.feed([], 26.5) == {"kind": "reply", "text": "我准备好了"}


def test_ctx_uses_original_quiet_samples_and_actual_speech_start():
    speech = fake_speech(Match(True, .68, .50))
    speech.dialog.played("试试看", 1)
    block = va.BLOCK
    quiet = np.sin(np.arange(block, dtype=np.float32)) * .001
    observed = []
    speech.vad.accept_waveform = lambda d: observed.append(d)
    speech.vad.is_speech_detected = lambda: True
    speech.vad.empty = lambda: len(observed) < 47
    speech.vad.front = NS(start=6 * block, samples=np.zeros(15 * block))
    def transcribe(data):
        # 0.48 seconds of VAD + 4 blocks before + 5 after.
        assert len(data) == 24 * block
        assert np.allclose(data[:block], quiet)
        return "在吗？"
    speech.transcribe = transcribe
    for i in range(47):
        result = speech.feed(quiet, 5.7 + (i+1) * block / va.RATE)
    assert np.std(observed[-1]) > np.std(quiet)
    assert result == {"kind": "reply", "text": "在吗？"}
    speech.reset_audio()
    assert not speech._raw and not speech._count and speech._short is None


@pytest.mark.parametrize("line,expected", [
    ("在吗在吗在吗？", "在吗？"), ("在吗？在吗？在吗？呃。", "在吗？"),
    ("在吗？我要出门了。", "在吗？我要出门了。"), ("小祥，你在吗？", "你在吗？"),
])
def test_repeat_greetings_and_optional_name_during_reply(line, expected):
    dialog = va.Conversation()
    dialog.played("提示", 10)
    assert dialog.decide(line, 11, 12) == {"text": expected, "kind": "reply"}


@pytest.mark.parametrize("combined", [Match(True, .62, .48),
                                      Match(True, .68, .50, True, "isolated", 2, ((0,16000),)),
                                      Match(False, .18, .48, reason="different")])
def test_two_near_misses_must_pass_a_fresh_single_speaker_check(combined):
    near = Match(False, .45, .50, reason="different")
    speech = fake_speech(near)
    speech.guard.match = lambda d: combined if len(d) > va.RATE else near
    speech.dialog.played("测试", 2)
    speech.transcribe = lambda d: "在吗在吗" if combined.passed and combined.speakers == 1 else pytest.fail()
    data = np.ones(12000, np.float32)
    assert speech._recognize(data, 3, 4.5) is None
    result = speech._recognize(data, 4.5, 6)
    if combined.passed and combined.speakers == 1:
        assert result == {"kind": "reply", "text": "在吗？"}
    else:
        assert result is None


def test_different_voice_is_not_joined_to_next_verified_reply():
    low = Match(False, .17, .50, reason="different")
    speech = fake_speech(low)
    speech.dialog.played("测试", 1)
    assert not speech._recognize(np.ones(14000), 1.2, 2.5)
    assert speech._short is None
    speech.guard.match = lambda _: Match(True, .62, .50)
    speech.transcribe = lambda x: "在吗" if len(x) == 12000 else pytest.fail()
    assert speech._recognize(np.ones(12000), 3, 4.5)["text"] == "在吗"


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


@pytest.mark.parametrize("case", ["reply", "silent", "missing", "failed_playback", "cancel", "lost",
                                  "filtered", "locked", "timeout", "disconnected", "send_error"])
def test_one_shot_trial_isolated_and_bounded(monkeypatch, case):
    app = sample_app()
    app.config["source"] = "regular"
    voice = app.voice
    voice.manual = False
    monkeypatch.setattr(v, "idle_seconds", lambda: 1)
    monkeypatch.setattr(v, "foreground", lambda: Foreground(process="browser.exe"))
    now = [100.0]
    monkeypatch.setattr(v, "time", NS(monotonic=lambda: now[0]))
    sent, heard, calls = [], [], []
    class FakeLink:
        def __init__(self, config):
            assert config["source"].startswith("regular-test-")
        def poll(self, cursor):
            calls.append(cursor)
            if cursor:
                assert sent
                now[0] += 15
            messages = [] if not cursor or case == "timeout" else [{"text": "听见了"}, {"text": "第二条"}]
            return dict(enabled=case != "disconnected", cursor="next", messages=messages)
        def send(self, data):
            sent.append(data)
            if case == "send_error":
                raise TimeoutError
            return case != "filtered"
    monkeypatch.setattr(v, "Link", FakeLink)
    class FakeMic:
        def __init__(self, cfg):
            assert heard == ["接话测试，现在请说。"] and case not in ("failed_playback", "missing", "disconnected")
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            now[0] += .5
            assert now[0] <= 106
            if case == "cancel":
                voice.toggle_trial()
            if case == "locked":
                monkeypatch.setattr(v, "foreground", lambda: Foreground(process="secret.exe"))
            return np.zeros(512, dtype=np.float32), case == "lost"
    monkeypatch.setattr(mic, "Microphone", FakeMic)
    dialog = va.Conversation(5)
    def speak(text, active, on_first_audio=None):
        assert active()
        heard.append(text)
        if on_first_audio:
            on_first_audio(now[0])
        dialog.played(text, now[0])
        return case != "failed_playback"
    def feed(samples, at):
        return None if case == "silent" else dialog.decide("我准备好了", at - .3, at)
    def reset():
        dialog.reset()
        voice.stop.set()  # Run exactly one pass of the audio loop.
    voice.speech = NS(guard=NS(ready=lambda: case != "missing"), speak=speak, reset=reset, dialog=dialog,
                      feed=feed, vad=NS(is_speech_detected=lambda: False))
    voice.toggle_trial()
    assert not voice.eligible() and voice.eligible(trial=True)
    voice.run()
    assert voice.trial is None and not voice.manual and not dialog.kind
    assert app.config["source"] == "regular" and not voice.eligible(trial=True)
    if case in ("reply", "timeout", "filtered", "send_error"):
        assert len(sent) == 1 and sent[0]["text"] == "我准备好了" and sent[0]["kind"] == "reply"
        assert set(sent[0]) == {"id", "kind", "text"}
    else:
        assert sent == []
    assert heard == (["接话测试，现在请说。", "听见了"] if case == "reply" else
                     [] if case in ("missing", "disconnected") else ["接话测试，现在请说。"])
    assert (voice.trial_status == "已接上") == (case == "reply")
    assert len(calls) <= 6


def test_trial_does_not_start_or_enable_voice_while_paused_or_disabled():
    app = sample_app()
    app.voice.manual = True
    app.paused = True
    app.voice.toggle_trial()
    assert app.voice.trial is None
    app.paused = False
    app.state["enabled"] = False
    app.voice.toggle_trial()
    assert app.voice.trial is None and app.voice.manual
    app.state["enabled"] = True
    app.voice.toggle()
    app.voice.toggle_trial()
    assert app.voice.trial is None and not app.voice.enabled


@pytest.mark.parametrize("process,cls", [
    ("explorer.exe", "Shell_TrayWnd"),
    ("explorer.exe", "NotifyIconOverflowWindow"),
    ("pythonw.exe", "hermes-companion471SystemTrayIcon"),
])
def test_only_explicit_trial_handles_tray_focus(monkeypatch, process, cls):
    app = sample_app()
    monkeypatch.setattr(v, "idle_seconds", lambda: 0)
    fg = Foreground(process=process, window_class=cls, ex_style=0x80)
    monkeypatch.setattr(v, "foreground", lambda: fg)
    assert not v.allowed(app, fg, True)
    app.voice.toggle_trial()
    assert app.voice.eligible(trial=True)
    app.config["deny_processes"].append(process)
    assert not app.voice.eligible(trial=True)
    assert "隐私" in app.voice.trial_block


@pytest.mark.parametrize("target", ["menu", "empty", "locked", "private", "offline"])
def test_trial_rechecks_focus_after_live_subscription(monkeypatch, target):
    app = sample_app()
    app.config["source"] = "pc"
    voice = app.voice
    normal = Foreground(process="browser.exe")
    transient = {"menu": Foreground(process="explorer.exe", window_class="#32768"),
                 "empty": Foreground(), "locked": Foreground(process="LockApp.exe"),
                 "private": Foreground(process="secret.exe"), "offline": normal}
    focus = []
    monkeypatch.setattr(v, "foreground", lambda: focus.pop(0) if focus else normal)
    monkeypatch.setattr(v, "idle_seconds", lambda: 0)
    def poll(cursor):
        focus.append(transient[target])
        return {"enabled": target != "offline", "cursor": "c", "messages": []}
    monkeypatch.setattr(v, "Link", lambda cfg: NS(poll=poll))
    cues = []
    voice.speech = NS(guard=NS(ready=lambda: True), speak=lambda text, active: cues.append(text))
    voice.toggle_trial()
    result = voice.try_reply(voice.trial)
    if target in ("menu", "empty"):
        assert cues == ["接话测试，现在请说。"] and result == "播报中断"
    else:
        assert cues == []
        assert {"locked": "锁定", "private": "隐私", "offline": "服务端"}[target] in result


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
