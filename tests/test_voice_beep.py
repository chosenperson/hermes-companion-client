"""Offline cue tests. All playback devices, COM initialization and credentials are mocked."""
import logging
import struct
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from companion import online_tts
from companion import voice_beep as beep


@pytest.mark.parametrize("rate", [8000, 16000, 22050, 24000, 44100, 48000, 96000])
@pytest.mark.parametrize("kind, hz", [("ready", 875), ("wake", 1050)])
def test_tone_length_frequency_and_soft_edges(kind, hz, rate):
    pcm = beep.beep_pcm(kind, rate)
    count = round(rate * .080)
    samples = struct.unpack(f"<{count}h", pcm)
    assert samples[0] == samples[-1] == 0
    assert 5100 < max(map(abs, samples)) <= 5600
    edge = round(rate * .002)
    assert max(map(abs, samples[:edge] + samples[-edge:])) < 400
    rising = sum(a <= 0 < b for a, b in zip(samples, samples[1:]))
    assert abs(rising - hz * .080) <= 1


@pytest.mark.parametrize("kind, rate", [("other", 24000), ("ready", 0), ("wake", 9999999)])
def test_reject_invalid_cue(kind, rate):
    with pytest.raises(ValueError):
        beep.beep_pcm(kind, rate)


@pytest.fixture
def rig(monkeypatch):
    state = SimpleNamespace(stream=Mock(), uninit=Mock(), key=Mock(), post=Mock())
    state.init = Mock(return_value=state.uninit)
    state.query = Mock(return_value={"default_samplerate": 48000.0})
    state.open = Mock(return_value=state.stream)
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(
        query_devices=state.query, RawOutputStream=state.open))
    monkeypatch.setattr(beep, "_init_com", state.init)
    monkeypatch.setattr(online_tts, "_key", state.key)
    monkeypatch.setattr(online_tts.requests.Session, "post", state.post)
    state.beeper = beep.Beeper({"tts": {"output_device": 17, "playback_gain": .5,
                                        "key_file": "private-key", "sample_rate": 24000}})
    yield state
    state.beeper.close()
    state.key.assert_not_called()
    state.post.assert_not_called()


def finish(rig):
    assert rig.beeper._busy.acquire(timeout=3), "Playback worker did not stop"
    rig.beeper._busy.release()


def test_device_native_rate_gain_drain_and_first_write_timing(rig, caplog):
    np = pytest.importorskip("numpy")
    caplog.set_level(logging.INFO, logger="companion")
    assert rig.beeper.play("wake", lambda: True)
    finish(rig)
    rig.init.assert_called_once()
    rig.uninit.assert_called_once()
    rig.query.assert_called_once_with(17, "output")
    rig.open.assert_called_once_with(samplerate=48000, channels=1, dtype="int16",
                                     latency="low", device=17)
    raw = np.frombuffer(beep.beep_pcm("wake", 48000), dtype="<i2")
    actual = b"".join(call.args[0] for call in rig.stream.write.call_args_list)
    assert actual == np.rint(raw * .5).astype("<i2").tobytes()
    rig.stream.stop.assert_called_once_with(ignore_errors=False)
    rig.stream.abort.assert_not_called()
    rig.stream.close.assert_called_once()
    assert "首音" in caplog.text and "wake" in caplog.text and "private" not in caplog.text
    assert rig.beeper.play("ready", lambda: True)
    finish(rig)
    assert rig.open.call_count == 2


def test_slow_check_off_mic_thread_no_queue_and_close_during_check(rig):
    entered, release = threading.Event(), threading.Event()
    caller = threading.get_ident()
    identities = []

    def slow():
        identities.append(threading.get_ident())
        entered.set()
        release.wait(2)
        return True

    try:
        assert rig.beeper.play("ready", slow)
        assert entered.wait(1)
        assert identities and caller not in identities
        assert not rig.beeper.play("wake", lambda: True)
        rig.beeper.close()
        assert rig.beeper._busy.locked()
        assert not rig.beeper.play("wake", lambda: True)
    finally:
        release.set()
        finish(rig)
    rig.init.assert_not_called()
    rig.open.assert_not_called()


def test_inactive_or_error_does_not_touch_output_or_leak_data(rig, caplog):
    assert not rig.beeper.play("private-not-a-kind", lambda: True)
    for active in (lambda: False, Mock(side_effect=OSError("private-activity"))):
        assert rig.beeper.play("wake", active)
        finish(rig)
    rig.init.assert_not_called()
    rig.query.assert_not_called()
    rig.open.assert_not_called()
    assert "private" not in caplog.text


def test_worker_cleanup_failure_remains_private_and_releases_gate(rig, caplog):
    rig.uninit.side_effect = OSError("private-com")
    assert rig.beeper.play("ready", lambda: True)
    finish(rig)
    assert "线程清理失败" in caplog.text and "private" not in caplog.text
    assert rig.beeper.output.first_audio_at is not None
    assert rig.beeper.play("ready", lambda: False)
    finish(rig)
    assert rig.beeper.output.first_audio_at is None


@pytest.mark.parametrize("at_open", [False, True])
def test_privacy_change_aborts_without_drain(rig, at_open):
    if at_open:
        rig.stream.start.side_effect = rig.beeper.close
    assert rig.beeper.play("wake", lambda: not rig.stream.write.called)
    finish(rig)
    assert rig.stream.write.call_count == (0 if at_open else 1)
    rig.stream.abort.assert_called_once()
    rig.stream.stop.assert_not_called()
    rig.stream.close.assert_called_once()
    rig.uninit.assert_called_once()


@pytest.mark.parametrize("stage, expected", [
    ("query", "设备查询"), ("open", "设备启动或首写"), ("stop", "播放完成前"),
])
def test_errors_are_classified_and_identifiers_not_logged(rig, caplog, stage, expected):
    failure = {"query": rig.query, "open": rig.open, "stop": rig.stream.stop}[stage]
    failure.side_effect = OSError("private-device")
    assert rig.beeper.play("ready", lambda: True)
    finish(rig)
    assert expected in caplog.text and "private" not in caplog.text
    rig.uninit.assert_called_once()
    failure.side_effect = None
    assert rig.beeper.play("ready", lambda: True)
    finish(rig)
    assert rig.stream.stop.called


def test_wasapi_thread_com_balanced_even_if_mode_already_set(monkeypatch):
    class ComError(Exception):
        hresult = -2147417850

    com = SimpleNamespace(CoInitializeEx=Mock(), CoUninitialize=Mock(),
                          COINIT_APARTMENTTHREADED=2, com_error=ComError)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "pythoncom", com)
    cleanup = beep._init_com()
    com.CoInitializeEx.assert_called_once_with(2)
    cleanup()
    com.CoInitializeEx.side_effect = ComError()
    assert beep._init_com() is None
    com.CoUninitialize.assert_called_once()
