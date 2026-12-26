"""Offline streaming tests. No real HTTP, microphone, speaker or credential files."""
import io
import json
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from companion import online_tts


def packet(audio=b"", status=1, **extra):
    return b"data: " + json.dumps({"data": {"audio": audio.hex(), "status": status}, **extra}).encode()


@pytest.fixture()
def rig(monkeypatch):
    capture = SimpleNamespace(lines=[], calls=[], output=Mock(), code=200)
    speaker = Mock(return_value=capture.output)
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawOutputStream=speaker))
    capture.speaker = speaker

    def post(http, url, **kwargs):
        capture.calls.append((http, url, kwargs))
        response = requests.Response()
        response.status_code = capture.code
        if callable(capture.lines):
            response.iter_lines = capture.lines
        else:
            response.raw = io.BytesIO(b"\r\n\r\n".join(capture.lines) + b"\r\n\r\n")
        return response

    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr(online_tts.Path, "read_bytes", lambda _: b"fake-value\n")
    capture.cfg = {"tts": {"endpoint": "https://example.org/v1/t2a_v2", "voice_id": "mock",
                           "key_file": str(online_tts.Path.cwd() / "dummy"), "model": "mock-tts"}}
    capture.player = online_tts.OnlineTTS(capture.cfg)
    capture.audio = lambda: b"".join(call.args[0] for call in capture.output.write.call_args_list)
    return capture


def test_play_streams_and_drains_once(rig):
    first = b"\x12\x34" * 1800
    second = b"\x56\x78" * 8
    rig.lines = [b": keepalive", b"event: message", packet(first), packet(second),
                 packet(first + second, 2), b"data: [DONE]"]
    rig.cfg["tts"].update(speed=1.07, language_boost="Chinese", proxy="http://localhost:10000")
    assert rig.player.play("合成测试。", lambda: True)
    http, endpoint, kwargs = rig.calls[0]
    assert http.proxies["https"] == "http://localhost:10000" and not http.trust_env
    assert endpoint.endswith("/v1/t2a_v2")
    assert kwargs["headers"]["Authorization"] == "Bearer fake-value"
    assert not kwargs["allow_redirects"] and kwargs["stream"] and kwargs["json"]["stream"]
    assert kwargs["json"]["stream_options"] == {"exclude_aggregated_audio": True}
    assert kwargs["json"]["voice_setting"] == {"voice_id": "mock", "speed": 1.07}
    assert kwargs["json"]["audio_setting"] == {"sample_rate": 24000, "format": "pcm", "channel": 1}
    assert kwargs["json"]["text"] == "合成测试。"
    assert rig.audio() == first + second
    assert rig.output.write.call_count == 3
    rig.output.stop.assert_called_once_with(ignore_errors=False)
    rig.output.abort.assert_not_called()
    rig.output.close.assert_called_once()


def test_first_audio_callback_runs_once_on_first_write_and_never_on_failed_write(rig):
    rig.lines = [packet(b"ab" * 2800, 2)]
    reports = []

    def observe(first):
        reports.append((first, rig.output.write.call_count, rig.output.stop.called))

    assert rig.player.play("甲", lambda: True, observe)
    assert reports == [(rig.player.first_audio_at, 1, False)]
    assert rig.output.write.call_count > 1
    rig.output.write.side_effect = OSError("no output")
    assert not rig.player.play("乙", lambda: True, observe)
    assert len(reports) == 1


def test_callback_failure_does_not_stop_playback(rig, caplog):
    rig.lines = [packet(b"ab" * 2000, 2)]
    report = Mock(side_effect=ValueError("private diagnostic data"))
    assert rig.player.play("甲", lambda: True, report)
    report.assert_called_once_with(rig.player.first_audio_at)
    assert rig.audio() == b"ab" * 2000
    assert "private diagnostic data" not in caplog.text


def test_first_audio_at_tracks_only_the_first_accepted_write_of_each_call(rig, monkeypatch):
    now = 10.0

    def advance(chunk=None):
        nonlocal now
        now += 1 if chunk is None else 2

    monkeypatch.setattr(online_tts, "time", SimpleNamespace(monotonic=lambda: now))
    rig.output.start.side_effect = rig.output.write.side_effect = advance
    rig.lines = [packet(b"ab"), packet(b"cd", 2)]
    assert rig.player.first_audio_at is None
    assert rig.player.play("甲", lambda: True)
    assert rig.player.first_audio_at == 11.0
    assert rig.player.play("乙", lambda: True)
    assert rig.player.first_audio_at == 16.0
    assert not rig.player.play("丙", lambda: False)
    assert rig.player.first_audio_at is None
    assert rig.player.play("丁", lambda: True)
    rig.output.write.side_effect = OSError("offline")
    assert not rig.player.play("戊", lambda: True)
    assert rig.player.first_audio_at is None


@pytest.mark.parametrize("lines", [
    [packet(b"abcd", 2)], [packet(b"abcd"), packet(b"", 2)], [packet(b"abcd"), b"data: [DONE]"],
    [packet(b"abc"), packet(b"d", 2)], [packet(b"ab"), packet(b"abcd", 2)],
    [packet(b"abcd", 2).removeprefix(b"data: ")],
])
def test_pcm_boundaries(rig, lines):
    rig.lines = lines
    assert rig.player.play("甲", lambda: True)
    assert rig.audio() == b"abcd"
    assert all(len(c.args[0]) % 2 == 0 for c in rig.output.write.call_args_list)


def test_only_local_voice_signal_is_attenuated(rig):
    import struct
    pytest.importorskip("numpy")
    rig.cfg["tts"]["playback_gain"] = 0.60
    raw = struct.pack("<5h", -32768, -1000, 0, 1000, 32767)
    rig.lines = [packet(raw[:3]), packet(raw[3:], 2)]
    assert online_tts.OnlineTTS(rig.cfg).play("轻声测试", lambda: True)
    assert struct.unpack("<5h", rig.audio()) == (-19661, -600, 0, 600, 19660)
    assert "playback_gain" not in str(rig.calls[0][2]["json"])


def test_cached_pcm_uses_first_write_and_drains_without_key_or_http(rig, monkeypatch):
    rig.cfg["tts"].update(sample_rate=16000, output_device=7)
    del rig.cfg["tts"]["key_file"]
    player = online_tts.OnlineTTS(rig.cfg)
    key = Mock(side_effect=AssertionError("Unexpected key access"))
    monkeypatch.setattr(online_tts, "_key", key)
    monkeypatch.setattr(online_tts, "time", SimpleNamespace(
        monotonic=lambda: 12.5 if rig.output.start.called and not rig.output.write.called else 15.0))
    pcm = b"ab" * (player.rate * 3)
    assert player.play_pcm(pcm, lambda: True)
    assert player.first_audio_at == 12.5
    assert rig.audio() == pcm and rig.output.write.call_count == 60
    rig.speaker.assert_called_once_with(samplerate=16000, channels=1, dtype="int16",
                                        latency="low", device=7)
    rig.output.stop.assert_called_once_with(ignore_errors=False)
    rig.output.abort.assert_not_called()
    rig.output.close.assert_called_once()
    assert not player.play_pcm(pcm, lambda: False)
    assert player.first_audio_at is None
    key.assert_not_called()
    assert not rig.calls


@pytest.mark.parametrize("length", [0, 3, 16000 * 2 * 3 + 2])
def test_cached_pcm_rejects_invalid_lengths_before_playback(rig, length):
    rig.cfg["tts"]["sample_rate"] = 16000
    player = online_tts.OnlineTTS(rig.cfg)
    player.first_audio_at = 10.0
    assert not player.play_pcm(bytes(length), lambda: True)
    assert player.first_audio_at is None
    rig.speaker.assert_not_called()
    assert not rig.calls


@pytest.mark.parametrize("failure", ["cancel", "write", "drain"])
def test_cached_pcm_aborts_on_cancellation_or_output_failure(rig, failure):
    if failure == "write":
        rig.output.write.side_effect = OSError("offline")
    if failure == "drain":
        rig.output.stop.side_effect = OSError("offline")
    assert not rig.player.play_pcm(b"ab" * 2400, lambda: failure != "cancel" or not rig.output.write.called)
    assert (rig.player.first_audio_at is None) == (failure == "write")
    assert rig.output.write.call_count == (2 if failure == "drain" else 1)
    assert rig.output.stop.called == (failure == "drain")
    rig.output.abort.assert_called_once()
    rig.output.close.assert_called_once()
    assert not rig.calls


def test_synthesize_clip_returns_raw_audio_and_cached_play_applies_gain_once(rig):
    import struct
    pytest.importorskip("numpy")
    rig.cfg["tts"].update(playback_gain=0.5, speed=1.1, language_boost="Chinese")
    player = online_tts.OnlineTTS(rig.cfg)
    raw = struct.pack("<3h", -1000, 0, 1000)
    rig.lines = [packet(raw[:3]), packet(raw[3:]), packet(raw, 2)]
    clip = player.synthesize_clip("甲")
    assert type(clip) is bytes and clip == raw
    assert player.first_audio_at is None
    rig.speaker.assert_not_called()
    assert len(rig.calls) == 1
    request = rig.calls[0][2]
    assert request["timeout"] == (4, online_tts._GAP_TIMEOUT)
    assert request["json"]["voice_setting"] == {"voice_id": "mock", "speed": 1.1}
    assert request["json"]["language_boost"] == "Chinese"
    assert request["json"]["stream_options"] == {"exclude_aggregated_audio": True}
    assert player.play_pcm(clip, lambda: True)
    assert struct.unpack("<3h", rig.audio()) == (-500, 0, 500)
    assert len(rig.calls) == 1


def test_clip_limit_is_five_seconds_across_chunks_at_configured_rate(rig):
    rig.cfg["tts"]["sample_rate"] = 8000
    player = online_tts.OnlineTTS(rig.cfg)
    raw = b"ab" * (player.rate * 5)
    rig.lines = [packet(raw), packet(status=2)]
    assert player.synthesize_clip("甲") == raw
    rig.lines = [packet(raw), packet(b"cd", 2)]
    with pytest.raises(ValueError, match="too long"):
        player.synthesize_clip("乙")
    assert len(rig.calls) == 2
    rig.speaker.assert_not_called()


@pytest.mark.parametrize("lines", [
    [packet(status=2)], [packet(b"abc", 2)], [packet(b"ab")],
    [packet(b"ab", 2, base_resp={"status_code": 123, "status_msg": "private-error"})],
])
def test_clip_rejects_invalid_or_partial_audio_privately_without_retry(rig, lines, caplog):
    rig.lines = lines
    with pytest.raises((ValueError, RuntimeError)) as error:
        rig.player.synthesize_clip("private-text")
    assert len(rig.calls) == 1
    for secret in ("private-text", "private-error", "fake-value"):
        assert secret not in caplog.text and secret not in str(error.value)
    rig.speaker.assert_not_called()


def test_clip_rejects_empty_text_and_http_failure(rig):
    with pytest.raises(ValueError):
        rig.player.synthesize_clip("   ")
    assert not rig.calls
    rig.code = 503
    with pytest.raises(RuntimeError):
        rig.player.synthesize_clip("甲")
    assert len(rig.calls) == 1
    rig.speaker.assert_not_called()


@pytest.mark.parametrize("first_packet", [True, False])
def test_clip_timeout_ignores_keepalive_and_returns_no_partial_clip(rig, monkeypatch, first_packet):
    release = threading.Event()
    monkeypatch.setattr(online_tts, "_GAP_TIMEOUT", 0.05)

    def delayed(chunk_size):
        if not first_packet:
            yield packet(b"ab")
        while not release.wait(timeout=0.01):
            yield b": keepalive"
        yield packet(b"cd", 2)

    rig.lines = delayed
    try:
        with pytest.raises(TimeoutError):
            rig.player.synthesize_clip("甲")
        assert len(rig.calls) == 1
        rig.speaker.assert_not_called()
    finally:
        release.set()


@pytest.mark.parametrize("level", [0, -0.1, 1.5, float("nan")])
def test_only_safe_attenuation_allowed(rig, level):
    rig.cfg["tts"]["playback_gain"] = level
    with pytest.raises(ValueError):
        online_tts.OnlineTTS(rig.cfg)


@pytest.mark.parametrize("lines", [
    [], [packet(b"", 2)], [packet(b"abc", 2)], [packet(b"ab")], [packet(b"ab", 3), b"data:[DONE]"],
    [b"data: {malformed}"], [b'data: {"data":{"audio":"zz","status":2}}'],
    [packet(b"ab", 2, extra_info={"audio_format": "mp3"})],
    [packet(b"ab", 2, base_resp={"status_code": 1001, "status_msg": "private-error"})],
])
def test_bad_or_incomplete_audio_never_opens_mic(rig, lines, caplog):
    rig.lines = lines
    assert not rig.player.play("private-text", lambda: True)
    assert len(rig.calls) == 1
    for secret in ("private-error", "private-text", "fake-value"):
        assert secret not in caplog.text
    rig.output.stop.assert_not_called()
    if rig.output.start.called:
        rig.output.abort.assert_called_once()
        rig.output.close.assert_called_once()


def test_failed_drain_does_not_count_as_played(rig):
    rig.lines = [packet(b"abcd", 2)]
    rig.output.stop.side_effect = OSError("output lost")
    assert not rig.player.play("甲", lambda: True)
    rig.output.close.assert_called_once()


def test_no_redirect_no_retry_no_empty_requests(rig):
    assert not rig.player.play("  ", lambda: True)
    assert not rig.player.play("甲", lambda: False)
    assert not rig.calls
    rig.code = 307
    assert not rig.player.play("甲", lambda: True)
    assert len(rig.calls) == 1
    rig.speaker.assert_not_called()
    with pytest.raises(ValueError):
        online_tts.OnlineTTS({"tts": {"endpoint": "http://example.org"}})


def test_cancel_while_streaming_abort_not_drain(rig):
    rig.lines = [packet(b"\0\0" * 24000, 2)]
    assert not rig.player.play("甲", lambda: not rig.output.write.called)
    rig.output.write.assert_called_once()
    rig.output.stop.assert_not_called()
    rig.output.abort.assert_called_once()
    rig.output.close.assert_called_once()


def test_cancel_while_sound_card_opens(rig):
    rig.lines = [packet(b"ab", 2)]
    assert not rig.player.play("甲", lambda: not rig.output.start.called)
    rig.output.write.assert_not_called()
    rig.output.abort.assert_called_once()


def test_audio_starts_before_network_ends_and_pause_interrupts_wait(rig):
    release = threading.Event()
    writing = threading.Event()
    rig.output.write.side_effect = lambda _: writing.set()

    def delayed(chunk_size):
        yield packet(b"ab")
        release.wait(timeout=3)
        yield packet(b"cd", 2)

    rig.lines = delayed
    result = []
    thread = threading.Thread(target=lambda: result.append(rig.player.play("甲", lambda: not writing.is_set())))
    thread.start()
    try:
        assert writing.wait(timeout=1)
        thread.join(timeout=1)
        assert result == [False]
        assert rig.audio() == b"ab"
        rig.output.abort.assert_called_once()
    finally:
        release.set()
        thread.join(timeout=2)


def test_first_packet_deadline_even_with_keepalives(rig, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(online_tts, "_GAP_TIMEOUT", 0.05)

    def delayed(chunk_size):
        while not release.wait(timeout=0.01):
            yield b": still connected"
        yield packet(b"ab", 2)

    rig.lines = delayed
    try:
        assert not rig.player.play("甲", lambda: True)
        rig.speaker.assert_not_called()
    finally:
        release.set()


def test_read_timeout_is_private_and_not_retried(rig, caplog):
    def timeout(chunk_size):
        raise requests.ReadTimeout("private-error")

    rig.lines = timeout
    assert not rig.player.play("private-text", lambda: True)
    assert len(rig.calls) == 1 and "private" not in caplog.text
    rig.speaker.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user protection")
def test_user_encrypted_key_only_in_memory(monkeypatch):
    win32crypt = pytest.importorskip("win32crypt")

    blob = win32crypt.CryptProtectData(b"mock-value", None, None, None, None, 1)
    monkeypatch.setattr(online_tts.Path, "read_bytes", lambda _: blob)
    assert online_tts._key(online_tts.Path.cwd() / "mock.dpapi") == "mock-value"
