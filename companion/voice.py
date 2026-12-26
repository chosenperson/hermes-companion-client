"""Optional, text-only voice transport for the desktop companion."""
from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from urllib.parse import urlsplit

import requests

from .capture import foreground, idle_seconds, is_locked, is_shell_surface, is_transient_window
from .logic import looks_like_game, process_allowed
from .voice_audio import Speech

log = logging.getLogger("companion")


class Link:
    def __init__(self, config):
        self.url = config["server_url"].rstrip("/") + "/voice"
        target = urlsplit(self.url)
        if target.scheme != "https" and not (target.scheme == "http" and target.hostname in {"127.0.0.1", "::1"}):
            raise ValueError("Voice requires HTTPS")
        from .online_tts import _key
        key = _key(config["voice"]["token_file"])
        if len(key) < 32 or key == config["token"].strip():
            raise ValueError("Separate voice credential required")
        self.http = requests.Session()
        self.http.headers.update({"Authorization": f"Bearer {key}", "X-Companion-Source": config["source"]})
        proxy = config.get("proxy")
        if proxy:
            self.http.trust_env = False
            if proxy != "direct":
                self.http.proxies = {"https": proxy, "http": proxy}

    def poll(self, cursor):
        r = self.http.get(self.url + "/events", params={"after": cursor}, timeout=(6, 23), allow_redirects=False)
        r.raise_for_status()
        data = r.json()
        if r.status_code != 200 or not isinstance(data.get("cursor"), str) or not data["cursor"]:
            raise ValueError("Invalid voice cursor")
        return data

    def send(self, message):
        r = self.http.post(self.url + "/text", json=message, timeout=(5, 12), allow_redirects=False)
        r.raise_for_status()
        response = r.json()
        if r.status_code == 200 and response.get("filtered") is True and response.get("accepted") is False:
            return False
        if r.status_code not in (200, 202) or response.get("accepted") is not True:
            raise ValueError("Voice text not accepted")
        return True


def _trial_tray(fg):
    """The taskbar may keep focus after clicking a tray command on Windows."""
    process = fg.process.casefold()
    if process in {"explorer.exe", "shellexperiencehost.exe"}:
        return is_shell_surface(fg)
    return (process in {"pythonw.exe", "python.exe", "hermes-companion.exe"}
            and fg.window_class.startswith("hermes-companion")
            and fg.window_class.endswith("SystemTrayIcon"))


_NO_FOCUS = "暂时没有活动窗口"
_MENU = "请收起菜单并切回普通窗口"


def _window_block(app, fg, *, trial=False):
    if app.paused or app._stop.is_set() or not app.state.get("enabled"):
        return "陪玩暂停或已关闭"
    cfg = app.config
    if is_locked(fg):
        return "电脑已锁定" if fg.process else _NO_FOCUS
    if fg.title == "陪玩 · 声纹设置":
        return "请关闭声纹设置"
    if not process_allowed(fg.process, cfg["allow_processes"], cfg["deny_processes"]):
        return "隐私窗口，请切回普通窗口"
    if is_transient_window(fg) and not (trial and _trial_tray(fg)):
        return _MENU
    if idle_seconds() >= float((app.state.get("client") or {}).get("daily_idle_s", 300)):
        return "电脑处于空闲状态"
    return ""


def allowed(app, fg, manual):
    if _window_block(app, fg):
        return False
    if manual:
        return True
    cfg = app.config
    bounds = app.voice.bounds
    if not bounds or not fg.rect:
        return False
    l, t, r, b = fg.rect
    x, y, x2, y2 = bounds
    if not (x <= (l + r) / 2 < x2 and y <= (t + b) / 2 < y2):
        return False
    covers = l <= x + 8 and t <= y + 8 and r >= x2 - 8 and b >= y2 - 8
    non_game = list(cfg["non_game_processes"]) + ["chatgpt.exe", "codex.exe", "zcode.exe", "pythonw.exe"]
    return looks_like_game(fg.process, covers, cfg["allow_processes"], cfg["deny_processes"], non_game)


class Voice:
    def __init__(self, app):
        self.app = app
        self.cfg = app.config["voice"]
        self.enabled = bool(self.cfg.get("enabled"))
        self.manual = False
        self.status = "等待游戏" if self.enabled else "关"
        self.generation = 0
        self.online = 0
        self.bounds = None
        self.incoming = queue.Queue(maxsize=6)
        self.outgoing = queue.Queue(maxsize=1)
        self.speech = None
        self.stop = app._stop
        self.trial = None
        self.trial_status = ""
        self.trial_block = ""

    def start(self):
        for name, fn in (("voice-down", self.poll), ("voice-up", self.send), ("voice-local", self.run)):
            threading.Thread(target=fn, name=name, daemon=True).start()

    def toggle(self):
        self.enabled = not self.enabled
        self.manual = False
        self.invalidate()
        self.status = "等待游戏" if self.enabled else "关"
        log.info("本机游戏语音：%s", self.status)

    def toggle_manual(self):
        self.manual = not self.manual
        self.enabled = True
        self.invalidate()
        log.info("本次在非游戏窗口也启用语音：%s", self.manual)

    def invalidate(self):
        self.generation += 1
        self.online = 0

    def toggle_trial(self):
        """Request one real reply from the existing audio thread, or cancel it."""
        if self.trial is not None:
            self.invalidate()
            self.trial_status = "取消中"
        elif self.enabled and not self.app.paused and self.app.state.get("enabled"):
            self.trial_status = "准备中"
            self.invalidate()
            self.trial = self.generation

    def eligible(self, trial=False):
        if trial != (self.trial is not None):
            return False
        if not self.enabled or self.stop.is_set():
            return False
        try:
            if trial:
                self.trial_block = _window_block(self.app, foreground(), trial=True)
                if self.trial_block:
                    return False
            elif self.app.paused or not self.app.state.get("enabled") or not allowed(self.app, foreground(), self.manual):
                return False
            if self.cfg.get("profile_file"):
                from .voiceprint import _setup_running
                if _setup_running(self.cfg["profile_file"]):
                    if trial:
                        self.trial_block = "请关闭声纹设置"
                    return False
            return True
        except Exception:
            if trial:
                self.trial_block = "窗口或声纹状态检查失败"
            return False

    def active(self, generation):
        return generation == self.generation and time.monotonic() < self.online and self.eligible()

    def poll(self):
        cursor, epoch, link = "", -1, None
        while not self.stop.is_set():
            if not self.eligible():
                self.stop.wait(0.4)
                continue
            try:
                if link is None:
                    link = Link(self.app.config)
                if epoch != self.generation:
                    epoch, cursor = self.generation, ""
                data = link.poll(cursor)
                if epoch != self.generation or not self.eligible():
                    cursor = ""
                    continue
                if not data.get("enabled"):
                    self.invalidate()
                    self.stop.wait(2)
                    continue
                cursor = data["cursor"]
                self.online = time.monotonic() + 27
                for event in data.get("messages", []):
                    text = str(event["text"]).strip()
                    if text and not self.incoming.full():
                        self.incoming.put_nowait((epoch, time.monotonic(), text))
            except Exception as exc:
                if epoch == self.generation:
                    self.invalidate()
                log.warning("语音接收不可用：%s", type(exc).__name__)
                self.stop.wait(5)

    def send(self):
        link = None
        while not self.stop.is_set():
            try:
                epoch, created, message = self.outgoing.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if link is None:
                    link = Link(self.app.config)
                if (self.active(epoch) and time.monotonic() - created < 4 and self.speech is not None
                        and self.speech.guard.ready()):
                    if link.send(message):
                        log.info("语音文字已接收（%s）", message["kind"])
                    else:
                        log.info("已滤除背景语音")
            except Exception as exc:
                # A lost response doesn't prove the server didn't receive it.
                log.warning("语音发送未确认，不重复投递：%s", type(exc).__name__)
                if self.active(epoch):
                    self.status = "发送未确认"
                    if not self.incoming.full():
                        self.incoming.put_nowait((epoch, time.monotonic(), None))

    def try_reply(self, epoch):
        """Only the user's verified reply is posted. Never send the local cue."""
        from .microphone import Microphone, gain_for_detection

        def active():
            return self.generation == epoch and self.eligible(trial=True)

        def ready_to_play():
            # Focus may move again during model loading or an HTTPS request.
            # Wait only before the cue, never resume an interrupted recording.
            for _ in range(40):
                if active():
                    return True
                if self.generation != epoch or self.trial_block not in (_MENU, _NO_FOCUS) or self.stop.wait(.1):
                    return False
            return False

        if not ready_to_play():
            return self.trial_block or "已取消"
        if self.speech is None:
            self.speech = Speech(self.cfg)
        speech = self.speech
        if not speech.guard.ready():
            return "请先录入声纹"
        if not ready_to_play():
            return self.trial_block or "已取消"
        # Isolate normal game events from this one exchange on the same chat.
        source = self.app.config["source"][:38] + "-test-" + uuid.uuid4().hex[:8]
        link = Link(dict(self.app.config, source=source))
        state = link.poll("")
        if not state["enabled"]:
            return "服务端陪玩未开启"
        if not ready_to_play():
            return self.trial_block or "已取消"
        self.trial_status = "播报中"
        self.trial_block = ""
        if not speech.speak("我在", active):
            return self.trial_block or "播报中断"
        self.trial_status = "等你接话"
        until = speech.dialog.until
        peak = 0.0
        answer = None
        with Microphone(self.cfg) as mic:
            while active() and speech.dialog.kind == "reply":
                samples, lost = mic.read()
                if lost:
                    return "录音中断"
                samples, peak = gain_for_detection(samples, peak)
                now = time.monotonic()
                answer = speech.feed(samples, now)
                if answer or now >= until + 17:
                    break
                if now >= until + .32 and not speech.vad.is_speech_detected():
                    break
        if not active():
            return self.trial_block or "已取消"
        if not answer or answer["kind"] != "reply" or not speech.guard.ready():
            return "没有确认接话，未发送"
        self.trial_status = "发送中"
        if not link.send(dict(answer, id=uuid.uuid4().hex)):
            return "已滤除背景声"
        self.trial_status = "已提交，等回复"
        deadline = time.monotonic() + 75
        while active() and time.monotonic() < deadline:
            state = link.poll(state["cursor"])
            if not state["enabled"] or not active():
                break
            if state["messages"]:
                reply = state["messages"][0]["text"]
                self.trial_status = "播放回复"
                return "已接上" if speech.speak(reply, active) else "已收到，播放中断"
        return "已提交，未播到回复"

    def listen(self, epoch):
        from .microphone import Microphone, gain_for_detection

        if not self.speech.guard.ready():
            self.status = "等待录入声纹，仅播报"
            self.speech.reset()
            self.stop.wait(0.25)
            return
        self.status = "听唤醒词"
        with Microphone(self.cfg) as mic:
            peak, pending = 0.0, None
            check = 0
            while True:
                now = time.monotonic()
                if not self.incoming.empty():
                    pending = pending or now
                    if not self.speech.vad.is_speech_detected() or now - pending >= 1.5:
                        self.speech.reset()
                        return
                if now >= check:
                    if not self.active(epoch) or not self.speech.guard.ready():
                        self.speech.reset()
                        return
                    self.status = "等你接话" if now < self.speech.dialog.until else "听唤醒词"
                    check = now + 0.12
                samples, lost = mic.read()
                if lost:
                    self.speech.vad.reset()
                    continue
                samples, peak = gain_for_detection(samples, peak)
                result = self.speech.feed(samples, time.monotonic())
                if result and self.active(epoch) and not self.outgoing.full():
                    self.outgoing.put_nowait((epoch, time.monotonic(), dict(result, id=uuid.uuid4().hex)))

    def run(self):
        engaged = False
        while not self.stop.is_set():
            try:
                if self.trial is not None:
                    epoch = self.trial
                    engaged = False
                    try:
                        self.trial_status = self.try_reply(epoch)
                    except Exception as exc:
                        log.warning("接话测试中断：%s", type(exc).__name__)
                        self.trial_status = "中断，不自动重发"
                    finally:
                        if self.generation != epoch:
                            self.trial_status = "已取消"
                        log.info("接话测试：%s", self.trial_status)
                        if self.speech:
                            self.speech.reset()
                        self.trial = None
                    continue
                if not self.eligible():
                    if engaged and self.trial is None:
                        self.invalidate()
                        if self.speech:
                            self.speech.reset()
                    engaged = False
                    self.status = "关" if not self.enabled else "等待游戏或恢复"
                    self.stop.wait(0.25)
                    continue
                engaged = True
                epoch = self.generation
                if self.speech is None:
                    # Load in parallel with the first long poll, not afterwards.
                    self.status = "加载本地模型"
                    self.speech = Speech(self.cfg)
                    log.info("本机语音模型已就绪")
                    continue
                if not self.active(epoch):
                    self.status = "等待语音连接"
                    if self.speech:
                        self.speech.reset()
                    self.stop.wait(0.2)
                    continue
                if self.incoming.empty():
                    self.listen(epoch)
                    continue
                source, arrival, text = self.incoming.get_nowait()
                if source != epoch or time.monotonic() - arrival > 40:
                    continue
                self.status = "播报中"
                if text is None:
                    self.speech.speak("刚才那句没确认收到。", lambda: self.active(epoch))
                    self.speech.reset()
                else:
                    self.speech.speak(text, lambda: self.active(epoch))
            except Exception as exc:
                self.status = "设备或语音模型异常"
                log.warning("本机语音异常：%s", type(exc).__name__)
                if self.speech:
                    self.speech.reset()
                self.stop.wait(4)
