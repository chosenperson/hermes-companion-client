"""A local, per-Windows-user, encrypted transcript. No audio or diagnostic logs."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

TITLE = "陪玩 · 语音记录"
LIMIT = 100
_CONTEXT = b"HermesCompanion/VoiceHistory/1"
_MAX_SIZE = 8 * 1024 * 1024
_ROLES = {"user": ("我", "#09695e"), "assistant": ("小祥", "#285588"),
          "failed": ("我 · 发送未确认", "#9a4a1a")}


def _path(cfg):
    path = Path(cfg["history_file"])
    if not path.is_absolute() or len(path.drive) != 2 or not path.name or ":" in path.name:
        raise ValueError("Invalid local history path")
    return path


@contextmanager
def _locked(path):
    # The viewer can clear the file from a different process while both
    # client threads are writing. Lock the entire read/modify/replace cycle.
    import win32event as event

    key = hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode()).hexdigest()
    handle = event.CreateMutex(None, False, "Local\\HermesVoiceHistory-" + key)
    try:
        if event.WaitForSingleObject(handle, 500) not in (event.WAIT_OBJECT_0, event.WAIT_ABANDONED):
            raise TimeoutError
        try:
            yield
        finally:
            event.ReleaseMutex(handle)
    finally:
        handle.Close()


def _valid(row):
    keys = {"time", "kind", "text", "turn_id", "detail"}
    return (isinstance(row, dict) and row.keys() == keys
            and all(isinstance(v, str) for v in row.values())
            and row["kind"] in _ROLES and bool(row["text"].strip()))


def _load(path):
    import win32crypt

    try:
        with path.open("rb") as source:
            blob = source.read(_MAX_SIZE + 1)
    except FileNotFoundError:
        return []
    if not 0 < len(blob) <= _MAX_SIZE:
        raise ValueError("Invalid history file")
    _, data = win32crypt.CryptUnprotectData(blob, _CONTEXT, None, None, 1)
    rows = json.loads(data)
    if not isinstance(rows, list) or len(rows) > LIMIT or not all(map(_valid, rows)):
        raise ValueError("Invalid history format")
    return rows


def _save(path, rows):
    import win32crypt

    data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # CRYPTPROTECT_UI_FORBIDDEN, without CRYPTPROTECT_LOCAL_MACHINE.
    blob = win32crypt.CryptProtectData(data, None, _CONTEXT, None, None, 1)
    if not 0 < len(blob) <= _MAX_SIZE:
        raise ValueError("Invalid history size")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".voice-history-")
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(blob)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def record(cfg, kind, text, *, turn_id="", detail="", at: float | None = None) -> bool:
    """Store only the final submitted text or received reply. Fail silently."""
    try:
        path = _path(cfg)
        with _locked(path):
            when = datetime.now() if at is None else datetime.fromtimestamp(at)
            row = dict(time=when.strftime("%Y-%m-%d %H:%M:%S"),
                       kind=kind, text=text, turn_id=turn_id, detail=detail)
            if not _valid(row):
                return False
            rows = _load(path)
            if turn_id and any(r["turn_id"] == turn_id and r["kind"] == kind for r in rows):
                return True
            rows.append(row)
            rows.sort(key=lambda r: r["time"])
            _save(path, rows[-LIMIT:])
        return True
    except Exception:
        # Never send a protected message, raw exception or JSON error to logs.
        return False


def read(cfg):
    """Return oldest first, or None if the file cannot be safely read."""
    try:
        path = _path(cfg)
        with _locked(path):
            return _load(path)
    except Exception:
        return None


def clear(cfg):
    try:
        path = _path(cfg)
        with _locked(path):
            _load(path)  # Never delete an unrelated or undecryptable file.
            path.unlink(missing_ok=True)
        return True
    except Exception:
        return False


def _copy_selection(text):
    import win32clipboard as clipboard

    selected = text.get("sel.first", "sel.last")
    clipboard.OpenClipboard(text.winfo_id())
    try:
        clipboard.EmptyClipboard()
        for name in ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
            clipboard.SetClipboardData(clipboard.RegisterClipboardFormat(name), bytes(4))
        clipboard.SetClipboardText(selected, clipboard.CF_UNICODETEXT)
    finally:
        clipboard.CloseClipboard()


class Window:
    def __init__(self, root, cfg):
        import tkinter as tk
        from tkinter import ttk
        from .voice_status import Subscriber

        self.root, self.cfg = root, cfg
        self.rows = []
        root.title(TITLE)
        root.bind("<Escape>", lambda _: root.destroy())
        scale = root.winfo_fpixels("1i") / 96
        unit = lambda n: round(scale * n)
        font = "Microsoft YaHei UI"
        paper, teal, ink, muted = "#edf3f4", "#09695e", "#1c3440", "#516977"
        width = min(unit(640), root.winfo_screenwidth() - unit(48))
        height = min(unit(680), root.winfo_screenheight() - unit(100))
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, unit(440)), min(height, unit(320)))
        root.configure(bg=paper, padx=unit(22), pady=unit(18))

        header = tk.Frame(root, bg=paper)
        header.pack(fill="x")
        tk.Label(header, text="语音记录", font=(font, 18, "bold"), fg=ink,
                 bg=paper).pack(side="left")
        self.count = tk.Label(header, font=(font, 10), fg=teal, bg=paper)
        self.count.pack(side="right")
        tk.Label(root, text="仅本机加密保存最近 100 条文字，不保存录音。", font=(font, 10),
                 fg=muted, bg=paper).pack(anchor="w", pady=(unit(3), unit(14)))
        self.live = Subscriber(cfg)
        live = tk.Frame(root, bg=paper)
        live.pack(fill="x")
        self.meter = ttk.Progressbar(live, length=unit(100), maximum=1.0, mode="determinate")
        self.meter.pack(side="right")
        tk.Label(live, text="输入电平", font=(font, 9), fg=muted, bg=paper).pack(
            side="right", padx=unit(8))
        self.current = tk.Label(live, font=(font, 10, "bold"), fg=teal, bg=paper, anchor="w")
        self.current.pack(side="left", fill="x", expand=True)
        self.decision = tk.Label(root, font=(font, 10), fg=muted, bg=paper, anchor="w")
        self.decision.pack(fill="x", pady=(unit(3), unit(12)))
        footer = tk.Frame(root, bg=paper)
        footer.pack(side="bottom", fill="x", pady=(unit(14), 0))
        for title, fn, bg, fg in (("清空记录", self.delete, paper, "#963c40"),
                                  ("复制所选", self.copy, teal, "white")):
            tk.Button(footer, text=title, command=fn, font=(font, 10, "bold"),
                      bg=bg, fg=fg, relief="flat", cursor="hand2", padx=unit(12),
                      pady=unit(6)).pack(side="right", padx=(unit(6), 0))
        self.status = tk.Label(footer, font=(font, 9), bg=paper, fg=muted)
        self.status.pack(side="left")
        body = tk.Frame(root, bg="white")
        body.pack(fill="both", expand=True)
        bar = ttk.Scrollbar(body)
        bar.pack(side="right", fill="y")
        self.view = view = tk.Text(body, font=(font, 11), fg=ink, relief="flat",
                                   wrap="char", cursor="xterm", bg="white", borderwidth=0,
                                   padx=unit(18), pady=unit(12), spacing2=unit(3),
                                   exportselection=False, state="disabled", undo=False,
                                   yscrollcommand=bar.set, selectbackground="#bfebe3",
                                   selectforeground=ink, inactiveselectbackground="#cfebe7")
        view.pack(fill="both", expand=True)
        bar.configure(command=view.yview)
        for role, (_, color) in _ROLES.items():
            view.tag_configure(role, font=(font, 10, "bold"), foreground=color)
        view.tag_configure("meta", font=(font, 9), foreground=muted)
        view.tag_configure("body", spacing1=unit(4), spacing3=unit(5))
        view.bind("<<Copy>>", self.copy)

    def refresh(self):
        rows = read(self.cfg)
        self.count.configure(text=f"{len(rows)} 条" if rows is not None else "")
        if rows is None:
            self.status.configure(text="暂时无法读取记录")
            rows = []
        elif not rows:
            self.status.configure(text="还没有语音记录")
        elif rows != self.rows:
            self.status.configure(text="已更新")
        if rows == self.rows:
            return
        view = self.view
        top, bottom = view.yview()
        append = rows[:len(self.rows)] == self.rows
        view.configure(state="normal")
        if not append:
            view.delete("1.0", "end")
        for row in rows[len(self.rows) if append else 0:]:
            role = row["kind"]
            view.insert("end", _ROLES[role][0], role)
            view.insert("end", "     " + row["time"] + "\n", "meta")
            view.insert("end", row["text"] + "\n", "body")
            if row["detail"]:
                view.insert("end", row["detail"] + "\n", "meta")
            view.insert("end", "\n", "meta")
        view.configure(state="disabled")
        if not self.rows or bottom >= 0.995:
            view.see("end")
        else:
            view.yview_moveto(top)
        self.rows = rows

    def tick(self):
        self.refresh()
        self.root.after(1500, self.tick)

    def live_tick(self):
        status, detail, level = self.live.read() or ("未连接", "", 0.0)
        self.current.configure(text="当前　" + status)
        self.decision.configure(text="上次判定　" + (detail or "暂无"))
        self.meter.configure(value=level)
        self.root.after(100, self.live_tick)

    def copy(self, event=None):
        if not self.view.tag_ranges("sel"):
            self.status.configure(text="请先选中文字")
        else:
            try:
                _copy_selection(self.view)
                self.status.configure(text="已复制所选文字")
            except Exception:
                self.status.configure(text="剪贴板忙，请重试")
        return "break"

    def delete(self):
        from tkinter import messagebox

        if self.rows and messagebox.askyesno(
                TITLE, "清空本机的全部语音文字记录？清空后无法恢复。",
                parent=self.root, default="no", icon="warning"):
            if clear(self.cfg):
                self.refresh()
            else:
                self.status.configure(text="清空失败，请重试")


def main():
    import ctypes
    import tkinter as tk
    from tkinter import messagebox
    from .enroll import exclude_capture

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args()
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    root.withdraw()
    try:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))["voice"]
        _path(cfg)
        window = Window(root, cfg)
        root.update_idletasks()
        root.deiconify()
        root.update_idletasks()
        # Do not insert any transcript until exclusion succeeds on the HWND.
        if not exclude_capture(root):
            messagebox.showerror(TITLE, "无法启用窗口截图保护，语音记录未显示。", parent=root)
            root.destroy()
            return
        window.live_tick()
        window.tick()
        root.mainloop()
    except Exception:
        messagebox.showerror(TITLE, "无法打开语音记录，请检查本机的语音记录配置。")
        root.destroy()


if __name__ == "__main__":
    main()
