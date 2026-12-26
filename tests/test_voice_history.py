"""Synthetic text in isolated temp directories only. Never open a real window."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock
import json
import sys

import pytest

from companion import voice_history as history

win32crypt = pytest.importorskip("win32crypt")


@pytest.fixture
def cfg(tmp_path):
    return {"history_file": str(tmp_path / "private" / "test.dpapi")}


@pytest.mark.parametrize("config", [{}, None, {"history_file": ""}, {"history_file": "tmp.dat"},
                                    {"history_file": r"\\server\share\test.dpapi"}])
def test_no_local_absolute_path_does_not_write(config, monkeypatch):
    monkeypatch.setattr(history, "_locked", lambda _: pytest.fail("opened a disabled store"))
    assert history.record(config, "user", "测试") is False
    assert history.read(config) is None
    assert not history.clear(config)


def test_dpapi_round_trip_only_accepted_final_text(cfg, capsys, caplog):
    path = Path(cfg["history_file"])
    assert history.read(cfg) == []
    assert not history.record(cfg, "rejected", "电视声")
    assert not history.record(cfg, "user", b"audio")
    assert not history.record(cfg, "assistant", "    ")
    assert not path.parent.exists()
    text = "合成测试文字\n第二行🌙"
    assert history.record(cfg, "user", text, turn_id="synthetic-id-99", detail="合成测试统计")
    assert history.record(cfg, "assistant", "合成回答", turn_id="synthetic-id-99")
    assert history.record(cfg, "failed", "合成未确认内容")
    rows = history.read(cfg)
    assert [x["kind"] for x in rows] == ["user", "assistant", "failed"]
    assert rows[0]["text"] == text and rows[0]["detail"] == "合成测试统计"
    datetime.strptime(rows[0]["time"], "%Y-%m-%d %H:%M:%S")
    assert list(path.parent.iterdir()) == [path]
    blob = path.read_bytes()
    for value in ("合成测试文字", "synthetic-id-99", "合成测试统计", "合成回答"):
        assert value.encode() not in blob and value.encode("utf-16-le") not in blob
    _, raw = win32crypt.CryptUnprotectData(blob, history._CONTEXT, None, None, 1)
    assert json.loads(raw) == rows
    assert capsys.readouterr() == ("", "") and not caplog.text


def test_import_local_timestamp_and_idempotent_per_role(cfg):
    stamp = datetime(2026, 12, 20, 18, 10, 13, 500000).timestamp()
    assert history.record(cfg, "assistant", "合成回答", at=stamp + 1, turn_id="historical")
    assert history.record(cfg, "user", "合成提问", at=stamp, turn_id="historical")
    before = Path(cfg["history_file"]).read_bytes()
    assert history.record(cfg, "user", "重复导入", at=stamp + 2, turn_id="historical")
    assert Path(cfg["history_file"]).read_bytes() == before
    assert history.record(cfg, "user", "相同文字", at=stamp + 3)
    assert history.record(cfg, "user", "相同文字", at=stamp + 3)
    rows = history.read(cfg)
    assert rows[0]["time"] == "2026-12-20 18:10:13"
    assert [r["text"] for r in rows] == ["合成提问", "合成回答", "相同文字", "相同文字"]


def test_latest_hundred_by_time_including_late_imports(cfg):
    for i in reversed(range(105)):
        assert history.record(cfg, "user", str(i), at=1700000000 + i)
    assert [int(row["text"]) for row in history.read(cfg)] == list(range(5, 105))


def test_parallel_updates_and_duplicates(cfg):
    def append(i):
        return history.record(cfg, "user" if i % 2 else "assistant", f"合成{i}", turn_id=str(i))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(append, list(range(36)) * 2))
    rows = history.read(cfg)
    assert len(rows) == 36 and {int(row["turn_id"]) for row in rows} == set(range(36))


@pytest.mark.parametrize("data", [b"", b"unexpected file", b"\x01\x02\x03"])
def test_never_replace_or_remove_unrecognized_file(cfg, data):
    path = Path(cfg["history_file"])
    path.parent.mkdir()
    path.write_bytes(data)
    assert history.read(cfg) is None
    assert not history.record(cfg, "assistant", "合成")
    assert not history.clear(cfg)
    assert path.read_bytes() == data


@pytest.mark.parametrize("fail", ["encrypt", "replace"])
def test_save_failure_preserves_original_and_leaks_nothing(cfg, fail, monkeypatch, capsys, caplog):
    assert history.record(cfg, "user", "占位合成文本")
    path = Path(cfg["history_file"])
    before = path.read_bytes()
    def error(*args):
        if fail == "replace":
            assert "保护合成文本".encode() not in Path(args[0]).read_bytes()
        raise OSError("保护合成文本")

    if fail == "encrypt":
        monkeypatch.setattr(win32crypt, "CryptProtectData", error)
    else:
        monkeypatch.setattr(history.os, "replace", error)
    assert not history.record(cfg, "failed", "保护合成文本")
    assert capsys.readouterr() == ("", "") and not caplog.text
    assert list(path.parent.iterdir()) == [path] and path.read_bytes() == before


def test_clear_requires_confirmation_and_no_window(cfg, monkeypatch):
    from tkinter import messagebox

    assert history.record(cfg, "user", "仅模拟")
    window = object.__new__(history.Window)
    window.root, window.cfg, window.rows = Mock(), cfg, history.read(cfg)
    window.refresh = Mock()
    ask = Mock(side_effect=[False, True])
    monkeypatch.setattr(messagebox, "askyesno", ask)
    window.delete()
    assert history.read(cfg) and ask.call_args.kwargs["default"] == "no"
    window.delete()
    assert not Path(cfg["history_file"]).exists()
    assert history.read(cfg) == []
    window.refresh.assert_called_once()


def test_only_copy_selection_with_a_mock_clipboard(monkeypatch):
    clipboard = Mock()
    monkeypatch.setitem(sys.modules, "win32clipboard", clipboard)
    view = Mock()
    view.get.return_value = "模拟选择"
    history._copy_selection(view)
    view.get.assert_called_once_with("sel.first", "sel.last")
    clipboard.SetClipboardText.assert_called_once_with("模拟选择", clipboard.CF_UNICODETEXT)
    clipboard.CloseClipboard.assert_called_once()


def test_refresh_appends_then_removes_cleared_text_without_opening_gui(cfg):
    window = object.__new__(history.Window)
    window.cfg, window.rows = cfg, []
    window.root, window.view, window.count, window.status = Mock(), Mock(), Mock(), Mock()
    window.view.yview.return_value = (0.0, 1.0)
    assert history.record(cfg, "assistant", "合成欢迎词")
    window.tick()
    window.root.after.assert_called_once_with(1500, window.tick)
    window.view.insert.assert_any_call("end", "小祥", "assistant")
    window.view.insert.reset_mock()
    window.refresh()
    window.view.insert.assert_not_called()
    assert history.record(cfg, "failed", "测试文本", detail="测试统计")
    window.refresh()
    window.view.insert.assert_any_call("end", "我 · 发送未确认", "failed")
    window.view.insert.assert_any_call("end", "测试统计\n", "meta")
    window.view.delete.assert_not_called()
    assert history.clear(cfg)
    window.refresh()
    window.view.delete.assert_called_once_with("1.0", "end")
    assert not window.rows


@pytest.mark.parametrize("protected", [False, True])
def test_window_does_not_read_until_screenshot_protection(cfg, tmp_path, monkeypatch, protected):
    import ctypes
    import tkinter as tk
    from tkinter import messagebox
    from types import SimpleNamespace

    file = tmp_path / "synthetic.json"
    file.write_text(json.dumps({"voice": cfg}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["voice_history", "--config", str(file)])
    order = []
    protect = Mock(side_effect=lambda root: order.append("protect") or protected)
    monkeypatch.setitem(sys.modules, "companion.enroll", SimpleNamespace(exclude_capture=protect))
    monkeypatch.setattr(ctypes.windll.user32, "SetProcessDPIAware", Mock())
    monkeypatch.setattr(tk, "Tk", Mock())
    monkeypatch.setattr(messagebox, "showerror", Mock())
    monkeypatch.setattr(history, "Window", Mock())
    history.Window.return_value.tick.side_effect = lambda: order.append("load")
    history.main()
    assert order == (["protect", "load"] if protected else ["protect"])
    assert messagebox.showerror.called != protected
    assert history.TITLE == "陪玩 · 语音记录"
