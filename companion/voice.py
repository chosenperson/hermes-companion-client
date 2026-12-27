"""Optional, text-only voice transport for the desktop companion."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import logging
import queue
import sys
import threading
import time
from time import strftime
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
        self.accepted_text = None
        r = self.http.post(self.url + "/text", json=message, timeout=(5, 12), allow_redirects=False)
        r.raise_for_status()
        response = r.json()
        if r.status_code == 200 and response.get("filtered") is True and response.get("accepted") is False:
            return False
        if r.status_code not in (200, 202) or response.get("accepted") is not True:
            raise ValueError("Voice text not accepted")
        self.accepted_text = response.get("accepted_text") or message["text"]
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


def _window_block(app, fg, *, trial=False, desktop=False):
    if app.paused or app._stop.is_set() or not app.state.get("enabled"):
        return "陪玩暂停或已关闭"
    cfg = app.config
    if is_locked(fg):
        return "电脑已锁定" if fg.process else _NO_FOCUS
    if fg.title == "陪玩 · 声纹设置":
        return "请关闭声纹设置"
    if not process_allowed(fg.process, cfg["allow_processes"], cfg["deny_processes"]):
        return "隐私窗口，请切回普通窗口"
    if is_transient_window(fg) and not ((trial or desktop) and _trial_tray(fg)):
        return _MENU
    if (cfg.get("voice", {}).get("pause_when_idle", True)
            and idle_seconds() >= float((app.state.get("client") or {}).get("daily_idle_s", 300))):
        return "电脑处于空闲状态"
    return ""


def allowed(app, fg, manual):
    if _window_block(app, fg, desktop=bool(manual and app.config.get("voice", {}).get("desktop_wake"))):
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
        self.manual = bool(self.cfg.get("desktop_wake"))
        self.status = "等待陪玩" if self.enabled else "关"
        self.waiting = {}
        self.generation = 0
        self.online = 0
        self.muted_since = 0.
        self.drop_before = 0.
        self.bounds = None
        self.incoming = queue.Queue(maxsize=6)
        self.outgoing = queue.Queue(maxsize=1)
        self.speech = None
        self.capture = None
        self.capture_retry_at = 0.
        self.report_input_at = 0.
        self.longest_callback = 0.
        self.longest_delay = 0.
        self.stop = app._stop
        self.trial = None
        self.trial_status = ""
        self.trial_block = ""
        self.retry_at = 0.
        self.detail = ""
        self.level = 0.
        self.level_until = 0.
        self.cues = None
        self.beeper = None
        if self.cfg.get("beep_enabled"):
            try:
                from .voice_beep import Beeper
                self.beeper = Beeper(self.cfg)
                log.info("本机唤醒和开麦提示音已启用")
            except Exception:
                log.warning("提示音不可用，继续陪玩")
        if self.cfg.get("feedback_file"):
            try:
                from .voice_feedback import Feedback
                self.cues = Feedback(self.cfg)
                log.info("本机语音反馈已就绪（%d 条短提示）", len(self.cues.clips))
            except Exception as exc:
                log.warning("语音反馈不可用，继续陪玩：%s", type(exc).__name__)

    def start(self):
        for name, fn in (("voice-down", self.poll), ("voice-up", self.send), ("voice-local", self.run)):
            threading.Thread(target=fn, name=name, daemon=True).start()

    def toggle(self):
        self.enabled = not self.enabled
        self.invalidate()
        self.status = "等待陪玩" if self.enabled else "关"
        log.info("本机语音：%s", self.status)

    def toggle_manual(self):
        self.manual = not self.manual
        self.enabled = True
        self.invalidate()
        log.info("本次在非游戏窗口也启用语音：%s", self.manual)

    def invalidate(self):
        self.generation += 1
        self.online = 0
        self.muted_since = 0.
        self.waiting.clear()

    def _brief_transition(self):
        """Keep only the existing poll across a short menu or Alt+Tab focus gap.

        Input and output still stop immediately. A real pause, privacy
        window, lock screen, change of profile or exit ends the subscription.
        """
        now = time.monotonic()
        if (not self.enabled or not self.manual or self.trial is not None or now >= self.online
                or not self.cfg.get("desktop_wake") or not self.app.state.get("enabled")
                or self.app.paused or self.stop.is_set()):
            return False
        if self.muted_since and now - self.muted_since > 3.:
            return False
        try:
            if self.cfg.get("profile_file"):
                from .voiceprint import _setup_running
                if _setup_running(self.cfg["profile_file"]):
                    return False
            return _window_block(self.app, foreground(), desktop=True) in (_MENU, _NO_FOCUS)
        except Exception:
            return False

    def toggle_trial(self):
        """Request one real reply from the existing audio thread, or cancel it."""
        if self.trial is not None:
            self.invalidate()
            self.trial_status = "取消中"
        elif self.enabled and not self.app.paused and self.app.state.get("enabled"):
            self.trial_status = "准备中"
            self.invalidate()
            self.trial = self.generation

    def eligible(self, trial=False, *, receiving=False):
        if trial != (self.trial is not None):
            return False
        if not self.enabled or self.stop.is_set():
            return False
        try:
            if trial:
                self.trial_block = _window_block(self.app, foreground(), trial=True, desktop=receiving)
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

    def _notice(self, message):
        # Only fixed categories and local scores. Never publish transcript text.
        self.detail = strftime("%H:%M:%S") + "  " + message

    def _meter(self, samples, now):
        if samples is not None and len(samples):
            # Peak hold across the 200 ms UI heartbeat. Raw input, before VAD gain.
            value = min(1., (float(samples.std()) * 26.) ** .5)
            self.level = max(value, self.level * .89 if self.level_until > now else 0.)
            self.level_until = now + .32

    def _ready(self, active, now):
        """First actual input block after speech, never a passive reopen or network retry."""
        dialog = self.speech.dialog
        if not self.beeper or not dialog.kind or dialog.pending or now >= dialog.until:
            return
        if self.beeper.play("ready", active):
            dialog.until = now + dialog.seconds
            self._notice(f"麦克风已打开，{dialog.seconds:g} 秒内可以接话")

    def _wake(self, active):
        if getattr(self.speech, "wake_signal", False):
            self.speech.wake_signal = False
            if self.beeper and self.beeper.play("wake", active):
                self.speech.dialog.cued(time.monotonic())
                if not self.speech.dialog.pending:
                    self._notice("听到「小祥」，正在听")

    def _capture_time(self, mic, now):
        dialog = self.speech.dialog
        dialog.catching_up = getattr(mic, "backlogged", False)
        if dialog.cue_at and self.beeper:
            first = getattr(getattr(self.beeper, "output", None), "first_audio_at", None)
            if first and first > dialog.cue_at:
                dialog.cued(first)
        return getattr(mic, "block_end", None) or now

    def poll(self):
        # A previous long poll can still be blocked for 12 s after a privacy
        # pause. Permit one replacement; old generations never queue replies.
        publisher = None
        if self.cfg.get("history_file"):
            try:
                from .voice_status import Publisher
                publisher = Publisher(self.cfg)
            except Exception:
                log.warning("语音状态显示未启用")
        workers = {}
        while not self.stop.is_set():
            if publisher is not None:
                try:
                    state = self.trial_status if self.trial is not None else self.status
                    publisher.update(state, self.detail, self.level if self.level_until > time.monotonic() else 0.)
                except Exception:
                    log.warning("语音状态显示不可用")
                    publisher = None
            workers = {k: t for k, t in workers.items() if t.is_alive()}
            epoch = self.generation
            if (epoch not in workers and len(workers) < 2
                    and time.monotonic() >= self.retry_at and self.eligible()):
                worker = threading.Thread(target=self._receive, args=(epoch,), name="voice-events", daemon=True)
                workers[epoch] = worker
                worker.start()
            self.stop.wait(.20)
        if publisher is not None:
            publisher.close()
        if self.beeper:
            self.beeper.close()

    def _receive(self, epoch):
        cursor = ""
        last_ok = 0.
        try:
            link = Link(self.app.config)
            while epoch == self.generation and (self.eligible() or self._brief_transition()):
                try:
                    data = link.poll(cursor)
                except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                    # Keep the same authenticated cursor for one GET retry.
                    # The gateway retains this listener for 40 s. Never renew
                    # from an error or repeat a POST, even if delivery is unknown.
                    until = last_ok + 39.
                    if (not cursor or isinstance(exc, requests.exceptions.SSLError)
                            or time.monotonic() >= until or not self.eligible() or epoch != self.generation):
                        raise
                    self.online = until
                    log.info("语音接收短暂中断（%s），保留收音并重试接收", type(exc).__name__)
                    if self.stop.wait(.2) or epoch != self.generation or not self.eligible():
                        return
                    link.http.close()
                    link = Link(self.app.config)
                    data = link.poll(cursor)
                    if (time.monotonic() >= until or
                            data["cursor"].partition(":")[0] != cursor.partition(":")[0]):
                        if epoch == self.generation:
                            self.invalidate()
                        return
                    if data.get("enabled") and epoch == self.generation:
                        log.info("语音接收已在原订阅恢复")
                audible = self.eligible()
                if epoch != self.generation or not (audible or self._brief_transition()):
                    return
                if not data.get("enabled"):
                    self.retry_at = time.monotonic() + 2
                    self.invalidate()
                    return
                cursor = data["cursor"]
                last_ok = time.monotonic()
                self.online = last_ok + 27
                if not audible or self.muted_since:
                    continue  # Advance the cursor without replay across a blocked window.
                for event in data.get("messages", []):
                    text = str(event["text"]).strip()
                    if text and not self.incoming.full():
                        self.incoming.put_nowait((epoch, time.monotonic(), event))
        except Exception as exc:
            if epoch == self.generation:
                self.retry_at = time.monotonic() + 5
                self.invalidate()
                log.warning("语音接收不可用：%s", type(exc).__name__)

    def _record(self, kind, text, turn, detail=""):
        if not self.cfg.get("history_file"):
            return
        try:
            from .voice_history import record
            if record(self.cfg, kind, text, turn_id=turn, detail=detail):
                return
        except Exception:
            pass
        log.warning("本机语音记录暂时不可写")

    def _name_due(self, mic, speech):
        if not self.cues or speech.dialog.name_ended is None:
            return False
        # Consume samples queued during speaker verification before deciding
        # whether the caller has already started the next word.
        if getattr(mic, "backlogged", False) or getattr(speech, "recovered_now", False):
            return False
        at = getattr(mic, "block_end", None) or time.monotonic()
        return speech.dialog.name_due(at, speech.vad.is_speech_detected())

    def _feedback(self, name, active, triggered):
        """Called only on the audio thread, after leaving the input device."""
        if not self.cues or not active():
            return False
        try:
            played = self.cues.play(name, active)
            first = self.cues.output.first_audio_at
            if first is not None and first >= triggered:
                log.info("语音反馈（%s）触发到首音 %.2fs", name, first - triggered)
            if not played:
                log.info("语音反馈未确认完成")
            return played
        except Exception as exc:
            log.warning("语音反馈播放失败：%s", type(exc).__name__)
            return False
        finally:
            # Keep the dialogue state but never treat an acknowledgement as
            # the partner's answer. Only a name alone arms another five seconds.
            self.stop.wait(.08)
            self.speech.reset_audio()
            if name == "name" and active():
                self.speech.dialog.until = time.monotonic() + self.speech.dialog.seconds

    def _trial_submit(self, link, message, ended, active):
        if not self.cues:
            return self._submit(link, message, ended)
        from concurrent.futures import ThreadPoolExecutor
        from .voice_feedback import phrase_for
        triggered = time.monotonic()
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-trial-send") as worker:
            result = worker.submit(self._submit, link, message, ended)
            self._feedback(phrase_for(message["text"]), active, triggered)
            return result.result()

    def _submit(self, link, message, ended):
        started = time.monotonic()
        turn = message["id"]
        try:
            if not link.send(message):
                return False
        except Exception:
            self._record("failed", message["text"], turn)
            raise
        ack = time.monotonic()
        if len(self.waiting) >= 12:
            self.waiting.pop(next(iter(self.waiting), ""), None)
        self.waiting[turn] = (ended or started, started, ack)
        self._record("user", getattr(link, "accepted_text", None) or message["text"], turn)
        self._notice("小祥已收到，等待回复")
        log.info("语音文字已接收（%s），停顿和本机处理约 %.2fs，提交 %.2fs",
                 message["kind"], started - (ended or started), ack - started)
        return True

    def _play_reply(self, event, arrival, active, fallback=""):
        # A background result gets its own history entry after the initial acknowledgment.
        is_result = bool(event.get("task_for"))
        turn = "" if is_result else str(event.get("reply_to") or fallback)
        timing = self.waiting.pop(turn, None)
        detail = "语音任务结果" if is_result else ""
        if timing:
            ended, started, ack = timing
            detail = f"停顿和本机处理 {started-ended:.1f} 秒 · 提交 {ack-started:.1f} 秒 · 等回复 {arrival-ack:.1f} 秒"
        self._record("assistant", str(event["text"]), turn or str(event.get("id") or ""), detail)
        first = None

        def on_first_audio(started_at):
            # Report a successful device write even if the window changes before drain.
            nonlocal first
            first = started_at
            self._notice("小祥开始回答")
            log.info("语音播报耗时：回传到首音 %.2fs", first-arrival)
            if timing:
                log.info("语音接话耗时：等回复 %.2fs，说完到首音约 %.2fs", arrival-ack, first-ended)

        def playback_active():
            if active():
                return True
            # Pause writes across a transient fullscreen/menu handoff. Never
            # resume a stopped session, a locked screen or an excluded app.
            if self.trial is None and self._brief_transition():
                for _ in range(30):
                    if self.stop.wait(.04):
                        return False
                    if active():
                        return True
                    if not self._brief_transition():
                        break
            return False

        played = self.speech.speak(str(event["text"]), playback_active, on_first_audio)
        if first is not None:
            log.info("语音播报%s，首音后 %.2fs", "已完成" if played else "未确认完成", time.monotonic()-first)
        elif not played:
            log.info("语音播报未开始")
        if not played:
            if not active():
                reason = _window_block(self.app, foreground(), desktop=self.manual)
                if not reason:
                    reason = "语音连接已断开" if self.online <= time.monotonic() else "语音会话已切换"
            else:
                reason = "合成、内容或音频输出未完成"
            log.info("语音播报停止（%s）", reason)
            self._notice("回答已收录，播报停止" if self.cfg.get("history_file") else "播报停止")
        return played

    def send(self):
        link = None
        while not self.stop.is_set():
            try:
                epoch, created, message, ended = self.outgoing.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if link is None:
                    link = Link(self.app.config)
                if (self.active(epoch) and self.drop_before < created and time.monotonic() - created < 4 and self.speech is not None
                        and self.speech.guard.ready()):
                    if not self._submit(link, message, ended):
                        self._notice("背景声已滤除，未发送")
                        log.info("已滤除背景语音")
                else:
                    self._notice("语音状态已变化，未发送")
            except Exception as exc:
                # A lost response doesn't prove the server didn't receive it.
                log.warning("语音发送未确认，不重复投递：%s", type(exc).__name__)
                self._notice("发送未确认，请查看记录")
                if self.active(epoch):
                    self.status = "发送未确认"
                    if not self.incoming.full():
                        self.incoming.put_nowait((epoch, time.monotonic(), None))

    def try_reply(self, epoch):
        """Only the user's verified reply is posted. Never send the local cue."""
        from .microphone import Microphone
        receiving = False

        def active():
            return self.generation == epoch and self.eligible(trial=True, receiving=receiving)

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
        if not speech.speak("接话测试，现在请说。", active):
            return self.trial_block or "播报中断"
        self.trial_status = "等你接话"
        until = speech.dialog.until
        answer = None
        while active():
            respond_to_name = False
            with Microphone(self.cfg) as mic:
                opening = True
                while active() and speech.dialog.kind == "reply":
                    samples, lost = mic.read()
                    if lost:
                        return "录音中断"
                    now = time.monotonic()
                    if opening:
                        opening = False
                        self._ready(active, now)
                        until = speech.dialog.until
                    self._meter(samples, now)
                    at = self._capture_time(mic, now)
                    answer = speech.feed(samples, at)
                    if answer or at >= until + 60:
                        break
                    if at >= speech.dialog.until + .45 and not speech.dialog.pending and not speech.vad.is_speech_detected():
                        break
                    if self._name_due(mic, speech):
                        respond_to_name = True
                        break
            if not respond_to_name:
                break
            self._feedback("name", active, now)
        if not active():
            return self.trial_block or "已取消"
        if not answer or answer["kind"] != "reply":
            reason = getattr(speech, "feedback", "") or "未检测到完整人声"
            return reason + "，未发送"
        if not speech.guard.ready():
            return "声纹不可用，未发送"
        self.trial_status = "发送中"
        turn = uuid.uuid4().hex
        if not self._trial_submit(link, dict(answer, id=turn), getattr(speech, "last_end", None), active):
            return "已滤除背景声"
        receiving = True
        self.trial_status = "已提交，等回复"
        deadline = time.monotonic() + 75
        while active() and time.monotonic() < deadline:
            state = link.poll(state["cursor"])
            if not state["enabled"] or not active():
                break
            if state["messages"]:
                reply = state["messages"][0]
                self.trial_status = "播放回复"
                return "已接上" if self._play_reply(reply, time.monotonic(), active, turn) else "已收到，播放中断"
        return "已提交，未播到回复"

    @contextmanager
    def _input(self):
        from .microphone import Microphone
        isolated = (sys.platform == "win32" and not getattr(sys, "frozen", False)
                    and self.cfg.get("input_device") and self.cfg.get("isolated_input", True)
                    and time.monotonic() >= self.capture_retry_at)
        with ExitStack() as stack:
            mic = None
            if isolated:
                try:
                    if self.capture is None:
                        from .voice_input import CaptureWorker
                        self.capture = CaptureWorker(self.cfg)
                    mic = stack.enter_context(self.capture)
                except Exception as exc:
                    if self.capture is not None:
                        self.capture.shutdown()
                    self.capture_retry_at = time.monotonic() + 30
                    log.warning("独立收音不可用，恢复同一设备直接收音：%s", type(exc).__name__)
            if mic is None:
                mic = stack.enter_context(Microphone(self.cfg))
            yield mic

    def listen(self, epoch):
        if not self.speech.guard.ready():
            self.status = "等待录入声纹，仅播报"
            self.speech.reset()
            self.stop.wait(0.25)
            return
        self.status = "听唤醒词"
        with self._input() as mic:
            if getattr(self, "_last_ready", None) != epoch:
                log.info("语音唤醒麦克风已就绪（%s），%s收音，输入缓冲约 %.0f ms",
                         "游戏和桌面" if self.manual else "仅游戏", "独立" if mic is self.capture else "直接",
                         getattr(mic, "input_latency", 0.) * 1000)
                self._last_ready = epoch
            check = 0
            opening = True
            active = lambda: self.active(epoch)
            while True:
                now = time.monotonic()
                if not self.incoming.empty():
                    if (not self.speech.dialog.pending and self.speech.dialog.name_ended is None
                            and not self.speech.vad.is_speech_detected() and not self.speech.dialog.catching_up):
                        self.speech.reset()
                        return
                if now >= check:
                    if not self.active(epoch) or not self.speech.guard.ready():
                        self.speech.reset()
                        return
                    self.status = ("检测到人声" if self.speech.vad.is_speech_detected() else
                                   "已唤醒，等你说完" if self.speech.dialog.pending else
                                   "等你接话" if now < self.speech.dialog.until else "听「小祥」")
                    check = now + 0.12
                samples, lost = mic.read()
                if lost:
                    # read() already cleared the old filter state. The returned
                    # block starts after the gap and may contain the next call.
                    reopen = self.speech.input_gap(time.monotonic())
                    self._notice("收音中断，等你重新说" if reopen else "收音已恢复，继续听唤醒词")
                    log.warning("麦克风采样中断（%s），%s", getattr(mic, "loss", "") or "缺帧",
                                "重新开放接话窗口" if reopen else "继续听唤醒词")
                    opening = reopen
                at = time.monotonic()
                if mic is self.capture:
                    self.longest_callback = max(self.longest_callback, mic.longest_gap)
                    self.longest_delay = max(self.longest_delay, at - mic.block_end)
                    if at >= self.report_input_at:
                        if self.report_input_at:
                            log.info("独立收音：最长回调间隔 %.0f ms，最长读取延迟 %.0f ms",
                                     1000 * self.longest_callback, 1000 * self.longest_delay)
                        self.report_input_at = at + 60.
                        self.longest_callback = self.longest_delay = 0.
                if opening:
                    opening = False
                    self._ready(active, at)
                self._meter(samples, at)
                result = self.speech.feed(samples, self._capture_time(mic, at))
                if getattr(self.speech, "notice", ""):
                    self._notice(self.speech.notice)
                    self.speech.notice = ""
                self._wake(active)
                if result and self.active(epoch) and not self.outgoing.full():
                    triggered = time.monotonic()
                    if self.speech.last_end:
                        log.info("收音完成：%s，尾音后 %.2fs，%d 字", result["kind"],
                                 triggered - self.speech.last_end, len(result["text"]))
                    self._notice("听到了，正在发送")
                    self.outgoing.put_nowait((epoch, triggered, dict(result, id=uuid.uuid4().hex),
                                              self.speech.last_end))
                    if self.cues:
                        from .voice_feedback import phrase_for
                        name = phrase_for(result["text"])
                        break
                elif self._name_due(mic, self.speech):
                    name, triggered = "name", time.monotonic()
                    self._notice("已唤醒，提示后请接着说")
                    break
        if self.incoming.empty():
            self.status = "回应唤醒" if name == "name" else "确认听到"
            self._feedback(name, lambda: self.active(epoch), triggered)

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
                eligible = self.eligible()
                preload = self.enabled and self.manual and self.app.state.get("enabled") and not self.app.paused
                if self.speech is None and (eligible or preload):
                    # Loading the local models does not open the microphone.
                    self.status = "加载本地模型"
                    self.speech = Speech(self.cfg)
                    log.info("本机语音模型已就绪")
                    continue
                if not eligible:
                    temporary = engaged and self._brief_transition()
                    if temporary:
                        if not self.muted_since and self.speech:
                            self.speech.reset()
                        self.muted_since = self.muted_since or time.monotonic()
                        self.drop_before = time.monotonic()
                    elif engaged and self.trial is None:
                        log.info("语音监听暂停（%s）", _window_block(self.app, foreground(), desktop=self.manual)
                                 or ("桌面监听暂停" if self.manual else "离开游戏"))
                        self.invalidate()
                        if self.speech:
                            self.speech.reset()
                    engaged = temporary
                    self.status = "关" if not self.enabled else "等待游戏或恢复"
                    if self.enabled and self.manual:
                        self.status = _window_block(self.app, foreground(), desktop=True) or "暂停收音"
                    self.stop.wait(0.25)
                    continue
                engaged = True
                self.muted_since = 0.
                epoch = self.generation
                if not self.active(epoch):
                    self.status = "等待语音连接"
                    if self.speech:
                        self.speech.reset()
                    self.stop.wait(0.2)
                    continue
                if self.incoming.empty():
                    self.listen(epoch)
                    continue
                source, arrival, event = self.incoming.get_nowait()
                if source != epoch or arrival <= self.drop_before or time.monotonic() - arrival > 40:
                    continue
                self.status = "播报中"
                if event is None:
                    self.speech.speak("刚才那句没确认收到。", lambda: self.active(epoch))
                    self.speech.reset()
                else:
                    self._play_reply(event, arrival, lambda: self.active(epoch))
            except Exception as exc:
                self.status = "设备或语音模型异常"
                log.warning("本机语音异常：%s", type(exc).__name__)
                if self.speech:
                    self.speech.reset()
                if self.capture and isinstance(exc, (EOFError, TimeoutError, ConnectionError)):
                    self.capture.shutdown()
                    self._last_ready = None
                    self.stop.wait(.4)
                else:
                    self.stop.wait(4)
        if self.capture:
            self.capture.shutdown()
