"""User-initiated Windows voice enrollment. No network, recordings or transcript logs."""
from __future__ import annotations

import argparse
import json
import logging
import queue
import re
import threading
import tkinter as tk
from difflib import SequenceMatcher
from pathlib import Path
from tkinter import messagebox

import numpy as np

from .microphone import BLOCK, Microphone, trim_recording

from .voiceprint import (RATE, Extractor, _decrypt, calibrate, encrypted_profile,
                         save_profile, setup_event, signal)

TITLE = "陪玩 · 声纹设置"
PHRASES = (
    "等我把这关打完，我们再一起看看地图。",
    "前面有一座小桥，过桥之后往左走。",
    "今天晚上想看电影，先把电视声音调小一点。",
)
DURATION = 7.0
log = logging.getLogger("voice.setup")
TEAL, FG, MUTED, PAPER = "#09695e", "#1c3440", "#516977", "#edf3f4"


class Retry(Exception):
    """Only fixed messages of this type are safe to present."""


def prompt_matches(prompt, result):
    a, b = (re.sub(r"\W", "", x) for x in (prompt, result))
    # This is a challenge against unrelated background speech, not dictation.
    return len(b) >= min(5, len(a)) and SequenceMatcher(None, a, b).ratio() >= 0.45


def exclude_capture(root):
    """Ask Windows to omit this top-level window from supported capture APIs."""
    import ctypes
    from ctypes import wintypes

    try:
        api = ctypes.WinDLL("user32", use_last_error=True)
        api.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        api.GetAncestor.restype = wintypes.HWND
        api.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        api.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        hwnd = api.GetAncestor(root.winfo_id(), 2)  # GA_ROOT, not the Tk child
        value = wintypes.DWORD()
        return bool(hwnd and api.SetWindowDisplayAffinity(hwnd, 0x11)
                    and api.GetWindowDisplayAffinity(hwnd, ctypes.byref(value))
                    and value.value == 0x11)
    except (AttributeError, OSError, tk.TclError):
        return False


class Recorder:
    def __init__(self, cfg):
        import sherpa_onnx as so

        self.cfg = cfg
        self.finish = threading.Event()
        self.beeper = None
        if cfg.get("beep_enabled"):
            try:
                from .voice_beep import Beeper
                self.beeper = Beeper(cfg)
            except Exception:
                log.warning("录音提示音不可用")
        self.extractor = Extractor(cfg)
        root = Path(cfg["model_dir"])
        asr = root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
        self.asr = so.OfflineRecognizer.from_sense_voice(
            model=str(asr / "model.int8.onnx"), tokens=str(asr / "tokens.txt"),
            language="zh", num_threads=2, use_itn=True)
        config = so.VadModelConfig()
        config.silero_vad = so.SileroVadModelConfig(
            model=str(root / "silero_vad.onnx"), threshold=0.38, min_speech_duration=0.16,
            min_silence_duration=0.6, max_speech_duration=11, window_size=BLOCK)
        config.sample_rate = RATE
        self.vad = so.VoiceActivityDetector(config, buffer_size_in_seconds=15)

    def transcribe(self, samples):
        stream = self.asr.create_stream()
        stream.accept_waveform(RATE, samples)
        self.asr.decode_stream(stream)
        return stream.result.text.strip()

    def capture(self, cancel, notify):
        self.finish.clear()
        chunks = []
        try:
            with Microphone(self.cfg) as mic:
                notify(("listening", None))
                for n in range(round(DURATION * RATE / BLOCK)):
                    if cancel.is_set():
                        raise Retry("已取消。")
                    frame, _ = mic.read()
                    if n == 0 and getattr(self, "beeper", None):
                        self.beeper.play("ready", lambda: not cancel.is_set() and not self.finish.is_set())
                    chunks.append(frame)
                    if n % 3 == 0:
                        level = 20 * np.log10(max(float(np.std(chunks[-3:])), 1e-5))
                        notify(("meter", (DURATION - n * BLOCK / RATE, level)))
                    if self.finish.is_set():
                        break
        except TimeoutError:
            log.info("input timeout")
            raise Retry("麦克风没有返回声音数据。请检查音箱的 USB 连接和麦克风开关。") from None
        except Retry:
            raise
        except Exception as exc:
            log.info("input unavailable %s", type(exc).__name__)
            raise Retry("无法打开指定的麦克风。请检查音箱连接和 Windows 麦克风权限。") from None
        notify(("stopped", None))
        raw = np.concatenate(chunks)
        data = trim_recording(raw, self.vad)
        rms = float(np.std(data)) if len(data) else 0
        log.info("rate=%d channel=%d seconds=%.2f trimmed=%.2f rms_db=%.1f peak=%.4f drops=%d",
                 mic.rate, mic.channel + 1, len(raw) / RATE, len(data) / RATE,
                 20 * np.log10(max(rms, 1e-6)), float(np.max(np.abs(raw))), mic.drops)
        if float(np.max(np.abs(raw))) <= 0.0001:
            raise Retry("麦克风返回的是静音。请检查音箱上的麦克风静音键和 USB 连接。")
        if rms < 0.0003:
            raise Retry("麦克风信号很弱。请靠近音箱说话，检查说话时音量条是否跳动。")
        return data

    def sample(self, index, cancel, notify):
        data = self.capture(cancel, notify)
        notify("正在本机核对内容和声纹…")
        try:
            speech = signal(data, enrollment=index is not None)
        except ValueError as exc:
            log.info("rejected signal")
            raise Retry(str(exc)) from None
        if index is None:
            profile = _decrypt(encrypted_profile(self.cfg["profile_file"]))
            result = self.extractor.check(speech, profile)
            log.info("test verified=%s decision=%s score=%.2f threshold=%.2f speakers=%d kept=%d",
                     result.passed, result.reason or "owner", result.score, result.threshold,
                     result.speakers, len(result.parts(speech)))
            if result.reason == "isolated":
                info = f"估计 {result.speakers} 人说话，已只保留你的片段"
            elif result.reason == "same_person":
                info = "检测到音色变化，两段都符合你的声纹"
            elif not result.speakers:
                info = "没检测到清晰的人声"
            else:
                info = f"估计 {result.speakers} 人说话"
            notify(("summary", info))
            if not result.passed:
                if result.reason in ("diarization", "overlap"):
                    raise Retry("没有足够清晰的单独人声，可能有声音重叠。")
                if result.reason == "speaker_change":
                    raise Retry("前后听起来像不同的人，已拦下。")
                raise Retry("声纹未通过，已拦下，未转写。请靠近麦克风说一整句。")
            text = result.transcribe(speech, self.transcribe)
            from .voice_audio import WAKE
            log.info("test chars=%d wake_text=%s", len(text), bool(WAKE.match(text)))
            notify(("summary", info + ("   ·   已识别「小祥」" if WAKE.match(text) else "")))
            return (text[:46] + "…" if len(text) > 46 else text) or "声纹通过，但没听清内容。"
        text = self.transcribe(speech)
        notify(("heard", text))
        if not prompt_matches(PHRASES[index], text):
            log.info("rejected challenge recognized_chars=%d", len(text))
            raise Retry("没有对上这句提示。请看下方识别结果，只需重录这一句。")
        try:
            vector = self.extractor.embed(speech)
        except ValueError:
            log.info("rejected speaker separation")
            raise Retry("未能确认只有你在说话，请暂停外放并重新读这句。") from None
        log.info("accepted sentence %d", index + 1)
        return vector


class Window:
    def __init__(self, root, cfg):
        import sounddevice as sd

        self.root, self.cfg = root, cfg
        self.path = Path(cfg["profile_file"])
        self.samples = []
        self.recorder = None
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.busy = False
        root.title(TITLE)
        root.configure(bg=PAPER)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.bind("<Escape>", lambda _: self.close())
        try:
            self.device = sd.query_devices(cfg.get("input_device"), "input")["name"]
        except Exception:
            self.device = "未检测到输入设备，请检查 Windows 声音设置"
        scale = root.winfo_fpixels("1i") / 96
        self.unit = lambda n: int(scale * n)
        panel = tk.Frame(root, bg=PAPER, padx=self.unit(28), pady=self.unit(24))
        panel.pack(fill="both", expand=True)
        self.label(panel, "语音陪玩   /   本机设置", 10, TEAL, True)
        self.title = self.label(panel, "录入你的声音", 20, FG, True, 6)
        self.label(panel, "麦克风   " + self.device, 10, MUTED, pad=4)
        card = tk.Frame(panel, bg="white", padx=self.unit(20), pady=self.unit(16))
        card.pack(fill="x", pady=self.unit(18))
        self.stage = self.label(card, "", 10, TEAL, True)
        self.phrase = self.label(card, "", 14, FG, True, pad=8)
        self.phrase.configure(height=2)
        self.meter = tk.Canvas(card, height=self.unit(7), width=self.unit(420),
                               bg="#e3eeec", highlightthickness=0)
        self.meter.pack(fill="x", pady=self.unit(6))
        self.bar = self.meter.create_rectangle(0, 0, 0, self.unit(7), fill=TEAL, width=0)
        self.note = self.label(card, "", 10, MUTED, pad=3)
        self.note.configure(height=2)
        self.heard = self.label(card, "识别结果仅在本窗口显示", 10, MUTED, pad=2)
        self.heard.configure(height=2)
        row = tk.Frame(panel, bg=PAPER)
        row.pack(fill="x")
        self.primary = self.button(row, "开始录入", self.start, TEAL, "white")
        self.again = self.button(row, "重新录入", self.restart, "white", TEAL)
        self.remove = self.button(row, "删除声纹", self.delete, PAPER, "#963c40")
        self.label(panel, "点击录制后才收音，每次最多 7 秒，读完可提前结束。原声和转写都不保存。", 9, MUTED, pad=18)
        self.label(panel, "设置期间暂停语音发送。关闭窗口后，陪玩客户端自动读取加密声纹。", 9, MUTED, pad=3)
        self.refresh()
        root.after(100, self.prepare)
        root.after(60, self.dispatch)

    def prepare(self):
        self.busy = True
        self.primary.configure(state="disabled", text="正在加载…")
        def load():
            try:
                self.recorder = Recorder(self.cfg)
                self.events.put(("ready", None))
            except Exception as exc:
                log.info("model unavailable %s", type(exc).__name__)
                self.events.put(("error", "识别模型没有加载成功，请检查本机模型文件。"))
        threading.Thread(target=load, daemon=True).start()

    def label(self, parent, text, size, color, bold=False, pad=0):
        w = tk.Label(parent, text=text, justify="left", anchor="w", wraplength=self.unit(480),
                     font=("Microsoft YaHei UI", size, "bold" if bold else "normal"),
                     fg=color, bg=parent["bg"])
        w.pack(fill="x", pady=(self.unit(pad), 0))
        return w

    def button(self, row, text, action, bg, fg):
        w = tk.Button(row, text=text, command=action, fg=fg, bg=bg, bd=0,
                      activebackground="#d3e7e2", activeforeground=TEAL, cursor="hand2",
                      font=("Microsoft YaHei UI", 11, "bold"), padx=self.unit(15), pady=self.unit(8))
        w.pack(side="left", padx=(0, self.unit(9)))
        return w

    def refresh(self, *, recording=False, message="", result=None):
        try:
            _decrypt(encrypted_profile(self.path))
            registered = True
        except Exception:
            registered = False
        self.testing = registered and not recording
        self.title.configure(text="声纹已就绪" if self.testing else "录入你的声音")
        self.remove.configure(state="normal" if self.path.is_file() else "disabled")
        self.again.configure(state="normal" if registered or self.samples else "disabled",
                             text="重新录入" if self.testing else "重新开始")
        if self.testing:
            self.stage.configure(text="声纹通过  ·  仅本机显示" if result else "本机测试")
            self.phrase.configure(text=result or "可以打开电视，试说「小祥，帮我看看地图」。")
            self.primary.configure(text="录音测试", state="normal")
            help_text = "也可以让电视单独说一句，检查是否被拦下。测试只验证声纹和转写。"
        else:
            n = len(self.samples)
            self.stage.configure(text=f"第 {n+1} / 3 句   ·   每句单独录音")
            self.phrase.configure(text=PHRASES[n])
            self.primary.configure(text=f"录制第 {n+1} 句", state="normal")
            help_text = "先暂停外放。点击录制，看到“正在听”后，按平时说话的音量和距离读这句。"
            if registered:
                help_text = "三句全部通过后才会替换旧声纹。点击录制，看到“正在听”后开始读。"
        self.note.configure(text=message or help_text, fg="#963c40" if message else MUTED)

    def start(self):
        if self.busy:
            if self.recorder:
                self.recorder.finish.set()
                self.primary.configure(state="disabled")
            return
        self.busy = True
        for button in (self.primary, self.again, self.remove):
            button.configure(state="disabled")
        self.note.configure(text="正在打开麦克风…", fg=TEAL)
        self.heard.configure(text="")
        index = None if self.testing else len(self.samples)
        threading.Thread(target=self.work, args=(index,), daemon=True).start()

    def work(self, index):
        try:
            if not self.recorder:
                self.recorder = Recorder(self.cfg)
            if self.cancel.is_set():
                return
            def update(item):
                self.events.put(item if isinstance(item, tuple) else ("state", item))
            result = self.recorder.sample(index, self.cancel, update)
            self.events.put(("done", result))
        except Retry as exc:
            self.events.put(("error", str(exc)))
        except Exception as exc:
            log.info("processing failure %s", type(exc).__name__)
            self.events.put(("error", "本机识别未完成，错误类型为 " + type(exc).__name__))

    def dispatch(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == "ready":
                self.busy = False
                self.refresh()
                continue
            if kind == "listening":
                self.primary.configure(text="读完了，结束录音", state="normal")
                self.note.configure(text="正在听，请开始读。", fg=TEAL)
                continue
            if kind == "meter":
                seconds, db = value
                level = max(0, min(1, (db + 78) / 69))
                self.meter.coords(self.bar, 0, 0, level * self.meter.winfo_width(), self.unit(7))
                self.note.configure(text=f"正在听   ·   剩余 {seconds:.1f} 秒   ·   输入 {db:.0f} dBFS")
                continue
            if kind == "stopped":
                self.primary.configure(text="识别中…", state="disabled")
                self.meter.coords(self.bar, 0, 0, 0, self.unit(7))
                continue
            if kind == "summary":
                self.heard.configure(text=value, fg=TEAL)
                continue
            if kind == "heard":
                self.heard.configure(text="刚才听到   " + (value[:42] or "未识别出文字")
                                     if exclude_capture(self.root) else "已隐藏识别结果，以防屏幕捕获。")
                continue
            if kind == "state":
                self.note.configure(text=value, fg=TEAL)
                continue
            self.busy = False
            if kind == "error":
                self.refresh(recording=not self.testing, message=value)
            elif self.testing:
                self.refresh(result=value if exclude_capture(self.root)
                             else "声纹通过。当前无法排除屏幕捕获，已隐藏测试转写。")
            else:
                self.samples.append(value)
                if len(self.samples) < 3:
                    self.refresh(recording=True)
                    continue
                try:
                    profile = calibrate(self.samples)
                    save_profile(self.path, profile)
                    log.info("enrolled")
                except ValueError:
                    log.info("inconsistent enrollment")
                    pairs = [(float(self.samples[i] @ self.samples[j]), i, j)
                             for i, j in [(0, 1), (0, 2), (1, 2)]]
                    score, i, j = max(pairs)
                    if 0.52 <= score < 0.998:
                        self.samples = [self.samples[i], self.samples[j]]
                        msg = "已保留声音最一致的两句。请按相同距离补录最后一句。"
                    else:
                        self.samples.clear()
                        msg = "三句声音差别过大。请暂停外放，重新录入。"
                    self.refresh(recording=True, message=msg)
                except Exception:
                    self.samples.clear()
                    self.refresh(recording=True, message="未能保存加密声纹，请检查配置目录权限。")
                else:
                    self.samples.clear()
                    self.refresh()
        self.root.after(60, self.dispatch)

    def restart(self):
        self.samples.clear()
        self.heard.configure(text="")
        self.refresh(recording=True)

    def delete(self):
        if messagebox.askyesno("删除声纹", "删除后将停止语音发送，直到重新录入。确认删除吗？",
                               default="no", parent=self.root):
            try:
                self.path.unlink(missing_ok=True)
                self.restart()
            except OSError:
                messagebox.showerror(TITLE, "删除失败，请检查声纹文件权限。", parent=self.root)

    def close(self):
        self.cancel.set()
        self.root.destroy()


def main():
    import ctypes
    import win32api
    import win32event

    args = argparse.ArgumentParser()
    args.add_argument("--config", default="config.json")
    path = Path(args.parse_args().config)
    from logging.handlers import RotatingFileHandler
    try:
        handler = RotatingFileHandler(path.with_name("voice-setup.log"), maxBytes=65536,
                                      backupCount=1, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    except OSError:
        pass
    ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    root.withdraw()
    lock = None
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))["voice"]
        if not Path(cfg["profile_file"]).is_absolute():
            raise ValueError("profile_file")
        lock = win32event.CreateEvent(None, True, True, setup_event(cfg["profile_file"]))
        if win32api.GetLastError() == 183:
            messagebox.showinfo(TITLE, "声纹设置窗口已经打开。")
            return
        Window(root, cfg)
        root.update_idletasks()
        exclude_capture(root)
        root.deiconify()
        root.mainloop()
    except Exception:
        messagebox.showerror(TITLE, "声纹设置未能启动，请检查本机语音配置和依赖。")
    finally:
        if lock is not None:
            lock.Close()


if __name__ == "__main__":
    main()
