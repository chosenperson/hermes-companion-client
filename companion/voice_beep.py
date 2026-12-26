"""Short local microphone cues. No speech synthesis, file I/O or mixer changes."""
from __future__ import annotations

import logging
import math
import struct
import sys
import threading
import time
from functools import lru_cache

from .online_tts import OnlineTTS


log = logging.getLogger("companion")
_HZ = {"ready": 875, "wake": 1050}


@lru_cache(maxsize=8)
def beep_pcm(kind, rate) -> bytes:
    """One 80 ms mono sine with 12 ms raised-cosine attack and release, before gain."""
    if kind not in _HZ or not isinstance(rate, int) or not 8000 <= rate <= 192000:
        raise ValueError("Invalid cue parameters")
    count = round(rate * .080)
    ramp = round(rate * .012)
    step = math.tau * _HZ[kind] / rate
    samples = []
    for i in range(count):
        edge = min(i, count - 1 - i, ramp)
        envelope = .5 - .5 * math.cos(math.pi * edge / ramp)
        samples.append(round(5600 * envelope * math.sin(step * i)))
    return struct.pack(f"<{count}h", *samples)


def _init_com():
    if sys.platform != "win32":
        return None
    # WASAPI needs its own COM apartment on a new playback thread.
    import pythoncom
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    except pythoncom.com_error as exc:
        if exc.hresult != -2147417850:  # RPC_E_CHANGED_MODE: already initialized
            raise
        return None
    return pythoncom.CoUninitialize


class Beeper:
    def __init__(self, voice_cfg):
        opts = voice_cfg.get("tts", {})
        # OnlineTTS validates an HTTPS endpoint even for PCM. Supply an inert
        # placeholder and retain only local output settings, never credentials.
        self.output = OnlineTTS({"tts": {
            "endpoint": "https://offline.invalid",
            "output_device": opts.get("output_device"),
            "playback_gain": opts.get("playback_gain", 1.0),
        }})
        self._closed = threading.Event()
        self._busy = threading.Lock()

    def play(self, kind, active) -> bool:
        """Accept one cue or drop it immediately. All eligibility checks run off the mic thread."""
        if kind not in _HZ or self._closed.is_set() or not self._busy.acquire(blocking=False):
            return False
        try:
            threading.Thread(target=self._run, args=(kind, active, time.monotonic()),
                             name="voice-beep", daemon=True).start()
        except Exception:
            self._busy.release()
            return False
        return True

    def close(self):
        self._closed.set()

    def _run(self, kind, active, started):
        cancelled = False

        def valid():
            nonlocal cancelled
            try:
                cancelled = cancelled or self._closed.is_set() or not active() or self._closed.is_set()
            except Exception:
                cancelled = True
            return not cancelled

        uninit = None
        stage = "初始化"
        try:
            self.output.first_audio_at = None
            if not valid():
                return
            uninit = _init_com()
            import sounddevice as sd

            # Generate directly at the shared device's mix rate. WASAPI may
            # reject the speech service's usual 24 kHz without auto-conversion.
            stage = "设备查询"
            info = sd.query_devices(self.output.opts["output_device"], "output")
            self.output.rate = int(info["default_samplerate"])
            pcm = beep_pcm(kind, self.output.rate)
            stage = "设备播放"
            played = self.output.play_pcm(pcm, valid)
            first = self.output.first_audio_at
            if first is not None:
                log.info("麦克风提示音（%s）触发到首音 %.0f ms", kind, (first - started) * 1000)
            if not played and not cancelled and not self._closed.is_set():
                log.warning("麦克风提示音（%s）%s失败", kind, "设备启动或首写" if first is None else "播放完成前")
        except Exception:
            log.warning("麦克风提示音（%s）%s失败", kind, stage)
        finally:
            try:
                if uninit is not None:
                    uninit()
            except Exception:
                log.warning("麦克风提示音线程清理失败")
            finally:
                self._busy.release()
