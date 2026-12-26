"""Synthetic, pagefile-backed IPC. No real config, history, audio device or visible GUI."""
import ctypes
import json
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from companion import voice_history as history
from companion import voice_status as live

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows local named mapping")


@pytest.fixture
def cfg():
    return {"history_file": rf"C:\synthetic-voice-{uuid.uuid4().hex}\private.dpapi"}


@pytest.fixture
def publisher(cfg):
    writer = live.Publisher(cfg)
    try:
        yield writer
    finally:
        writer.close()


def test_reader_first_no_creation_no_path_disclosure_and_no_writes(cfg, monkeypatch):
    tag = live._tag(cfg)
    assert tag.startswith("Local\\") and "synthetic" not in tag and ".dpapi" not in tag
    other = {"history_file": cfg["history_file"] + ".other"}
    assert live._tag(other) != tag
    assert live._tag({"history_file": cfg["history_file"].upper()}) == tag
    monkeypatch.setattr(Path, "open", lambda *_a, **_kw: pytest.fail("Unexpected file I/O"))
    reader = live.Subscriber(cfg)
    assert reader.read() is None
    assert not live._kernel().OpenFileMappingW(live._FILE_MAP_READ, False, tag)
    writer = live.Publisher(cfg)
    try:
        assert reader.read() is None
        writer.update("等待唤醒", "上次声纹未通过", 0.3)
        before = writer._map[:]
        assert reader.read() == ("等待唤醒", "上次声纹未通过", 0.3)
        assert writer._map[:] == before
        assert live.Subscriber(other).read() is None
    finally:
        writer.close()
    assert live._snapshot(tag) is None


def test_another_process_can_read_without_mic_or_config(cfg, publisher):
    publisher.update("聆听中", "已唤醒", 0.75)
    script = """
import sys
from companion.voice_status import Subscriber
reader = Subscriber({'history_file': sys.argv[1]})
assert reader.read() == ('聆听中', '已唤醒', 0.75)
assert 'sounddevice' not in sys.modules and 'companion.microphone' not in sys.modules
"""
    subprocess.run([sys.executable, "-B", "-c", script, cfg["history_file"]],
                   check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)


def test_stale_heartbeat_close_and_reconnect(cfg, publisher, monkeypatch):
    now = 100.0
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now))
    reader = live.Subscriber(cfg)
    publisher.update("待命", "未检测到人声", 0.1)
    now += 3.9
    assert reader.read() == ("待命", "未检测到人声", 0.1)
    now += 0.2
    assert reader.read() is None
    publisher.update("正在收音", "", 0.7)
    assert reader.read() == ("正在收音", "", 0.7)
    publisher.close()
    publisher.update("已关闭", "", 0)
    now += 4
    assert reader.read() is None
    replacement = live.Publisher(cfg)
    try:
        replacement.update("待命", "", 0.0)
        assert reader.read() == ("待命", "", 0.0)
    finally:
        replacement.close()


def test_odd_sequence_and_torn_read_never_display_a_mixed_frame(cfg, publisher, monkeypatch):
    reader = live.Subscriber(cfg)
    publisher.update("状态一", "原因一", 0.2)
    publisher._map[:live._MARK.size] = live._MARK.pack(9, 3)
    assert reader.read() is None
    publisher.update("状态二", "原因二", 0.4)
    original = ctypes.string_at
    switched = False

    def read_while_updating(address, length):
        nonlocal switched
        data = original(address, length)
        if length == live._BODY.size and not switched:
            switched = True
            publisher.update("状态三", "原因三", 0.6)
        return data

    monkeypatch.setattr(ctypes, "string_at", read_while_updating)
    assert reader.read() == ("状态三", "原因三", 0.6)
    assert switched


def test_bound_labels_and_level_and_replace_old_bytes(cfg, publisher):
    reader = live.Subscriber(cfg)
    publisher.update("等\n待\0", "低" * 100, 1.2)
    assert reader.read() == ("等 待", "低" * 72, 1.0)
    publisher.update("醒" * 50, "", -0.1)
    assert reader.read() == ("醒" * 32, "", 0.0)
    assert "低".encode() not in publisher._map[:]


@pytest.mark.parametrize("cfg", [None, {}, {"history_file": ""}, {"history_file": "relative.dat"}])
def test_invalid_config_does_not_break_voice_or_emit_logs(cfg, capsys, caplog):
    publisher = live.Publisher(cfg)
    publisher.update("合成状态", "", 0)
    assert publisher._map is None
    publisher.close()
    assert not caplog.text and capsys.readouterr() == ("", "")


def test_live_refresh_is_separate_from_transcript_refresh():
    window = object.__new__(history.Window)
    window.live, window.current, window.decision, window.meter = Mock(), Mock(), Mock(), Mock()
    window.root = Mock()
    window.live.read.side_effect = [("等待唤醒", "声纹未通过", 0.28), None]
    window.live_tick()
    window.current.configure.assert_called_once_with(text="当前　等待唤醒")
    window.decision.configure.assert_called_once_with(text="上次判定　声纹未通过")
    window.meter.configure.assert_called_once_with(value=0.28)
    window.root.after.assert_called_once_with(100, window.live_tick)
    window.live_tick()
    window.current.configure.assert_called_with(text="当前　未连接")
    window.decision.configure.assert_called_with(text="上次判定　暂无")
    window.meter.configure.assert_called_with(value=0.0)


@pytest.mark.parametrize("protected", [False, True])
def test_no_live_or_history_data_until_capture_excluded(cfg, monkeypatch, protected):
    import tkinter as tk
    from tkinter import messagebox

    order = []
    monkeypatch.setattr(sys, "argv", ["voice_history"])
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_kw: json.dumps({"voice": cfg}))
    monkeypatch.setitem(sys.modules, "companion.enroll", SimpleNamespace(
        exclude_capture=lambda _: order.append("protect") or protected))
    monkeypatch.setattr(ctypes.windll.user32, "SetProcessDPIAware", Mock())
    monkeypatch.setattr(tk, "Tk", Mock())
    monkeypatch.setattr(messagebox, "showerror", Mock())
    monkeypatch.setattr(history, "Window", Mock())
    history.Window.return_value.live_tick.side_effect = lambda: order.append("live")
    history.Window.return_value.tick.side_effect = lambda: order.append("history")
    history.main()
    assert order == (["protect", "live", "history"] if protected else ["protect"])
    assert history.TITLE == "陪玩 · 语音记录"
