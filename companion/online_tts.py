"""Stream MiniMax HTTP T2A to the default Windows output, without audio files."""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import requests

log = logging.getLogger("companion")
_GAP_TIMEOUT = 8.0


def _key(filename):
    path = Path(filename)
    if not path.is_absolute():
        raise ValueError("Expected an absolute TTS key path")
    value = path.read_bytes()
    if path.suffix.lower() == ".dpapi":
        import win32crypt
        value = win32crypt.CryptUnprotectData(value, None, None, None, 1)[1]
    key = value.decode("utf-8-sig").strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("Invalid TTS key")
    return key


def _audio(response, rate, cancelled):
    """Accept SSE and newline-delimited JSON. EOF alone is not a successful turn."""
    fingerprint = hashlib.sha256()
    size = 0
    for raw in response.iter_lines(chunk_size=512):
        if cancelled.is_set():
            return
        line = raw.strip()
        if not line or line.startswith((b":", b"event:", b"id:", b"retry:")):
            continue
        line = line.removeprefix(b"data:").strip()
        if line == b"[DONE]":
            return
        if not line:
            continue
        packet = json.loads(line)
        if (packet.get("base_resp") or {}).get("status_code", 0) != 0 or packet.get("error"):
            raise ValueError("TTS provider rejected request")
        info = packet.get("extra_info") or {}
        if (info.get("audio_format", "pcm") != "pcm" or info.get("audio_channel", 1) != 1
                or info.get("audio_sample_rate", rate) != rate):
            raise ValueError("Unexpected TTS audio format")
        data = packet.get("data") or {}
        if data.get("status", 1) not in (1, 2):
            raise ValueError("Unexpected TTS stream status")
        final = data.get("status") == 2
        pcm = bytes.fromhex(data.get("audio") or "")
        # Older endpoints may append the entire utterance despite stream_options.
        if final and size and len(pcm) >= size and hashlib.sha256(pcm[:size]).digest() == fingerprint.digest():
            pcm = pcm[size:]
        if pcm:
            size += len(pcm)
            if size > rate * 2 * 180:
                raise ValueError("TTS response too long")
            fingerprint.update(pcm)
            yield pcm
        if final:
            return
    raise ValueError("Incomplete TTS stream")


class OnlineTTS:
    """Use the voice section of the client config and fetch credentials only for synthesis."""

    def __init__(self, cfg):
        self.opts = cfg["tts"]
        self.first_audio_at: float | None = None
        self.rate = int(self.opts.get("sample_rate", 24000))
        self.gain = float(self.opts.get("playback_gain", 1.0))
        if not 0.0 < self.gain <= 1.0:
            raise ValueError("Invalid playback gain")
        target = urlsplit(self.opts["endpoint"])
        if target.scheme != "https" or not target.hostname or target.username is not None:
            raise ValueError("TTS requires HTTPS")
        if self.rate not in (8000, 16000, 22050, 24000, 32000, 44100):
            raise ValueError("Unsupported TTS sample rate")

    def _receive(self, text, chunks, cancelled):
        # Bounded buffering while the output device drains. Never retry a paid request.
        def put(item):
            while not cancelled.is_set():
                try:
                    chunks.put(item, timeout=0.05)
                    return
                except queue.Full:
                    pass

        try:
            opts = self.opts
            voice = {k: opts[k] for k in ("voice_id", "speed", "vol", "pitch", "emotion") if k in opts}
            if not voice.get("voice_id"):
                raise ValueError("Missing TTS voice")
            body = {
                "model": opts["model"], "text": text, "stream": True,
                "stream_options": {"exclude_aggregated_audio": True},
                "voice_setting": voice,
                "audio_setting": {"sample_rate": self.rate, "format": "pcm", "channel": 1},
            }
            if opts.get("language_boost"):
                body["language_boost"] = opts["language_boost"]
            headers = {"Authorization": "Bearer " + _key(opts["key_file"]), "Accept": "text/event-stream"}
            with requests.Session() as http:
                http.trust_env = False
                if opts.get("proxy") and opts["proxy"] != "direct":
                    http.proxies["https"] = opts["proxy"]
                if cancelled.is_set():
                    return
                with http.post(opts["endpoint"], headers=headers, json=body, timeout=(4, _GAP_TIMEOUT),
                               stream=True, allow_redirects=False) as response:
                    if response.status_code != 200:
                        log.warning("语音合成接口返回 HTTP %d", response.status_code)
                        put(False)
                        return
                    for pcm in _audio(response, self.rate, cancelled):
                        if cancelled.is_set():
                            return
                        put(pcm)
            put(True)
        except Exception as exc:
            # Exception strings may include the endpoint, request or response data.
            log.warning("联网语音合成失败：%s", type(exc).__name__)
            put(False)

    def _stream(self, text, active):
        """Yield PCM with the same first-packet and inter-packet limits for both consumers."""
        chunks = queue.Queue(maxsize=12)
        cancelled = threading.Event()
        try:
            threading.Thread(target=self._receive, args=(text, chunks, cancelled),
                             name="voice-tts", daemon=True).start()
            deadline = time.monotonic() + _GAP_TIMEOUT
            while active():
                try:
                    item = chunks.get(timeout=0.05)
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("TTS stream timed out") from None
                    continue
                if item is False:
                    raise RuntimeError("TTS synthesis failed")
                if item is True:
                    return
                yield item
                deadline = time.monotonic() + _GAP_TIMEOUT
            raise InterruptedError("Playback cancelled")
        finally:
            cancelled.set()

    def synthesize_clip(self, text: str) -> bytes:
        """Synthesize up to five seconds of unscaled mono int16 PCM in memory."""
        if not text.strip():
            raise ValueError("Empty TTS text")
        clip = bytearray()
        with closing(self._stream(text, lambda: True)) as chunks:
            for pcm in chunks:
                if len(clip) + len(pcm) > self.rate * 2 * 5:
                    raise ValueError("TTS clip too long")
                clip.extend(pcm)
        if not clip or len(clip) % 2:
            raise ValueError("Invalid TTS clip")
        return bytes(clip)

    def play(self, text, active, on_first_audio=None) -> bool:
        """Interruptible even while HTTP waits. Only a fully drained utterance opens the mic."""
        self.first_audio_at = None
        if not text.strip() or not active():
            return False
        with closing(self._stream(text, active)) as chunks:
            return self._play_chunks(chunks, active, on_first_audio)

    def play_pcm(self, pcm: bytes, active) -> bool:
        """Play a cached mono int16 cue at the configured rate, without a network request."""
        self.first_audio_at = None
        if not pcm or len(pcm) % 2 or len(pcm) > self.rate * 2 * 3 or not active():
            return False
        return self._play_chunks((pcm,), active)

    def _play_chunks(self, chunks, active, on_first_audio=None) -> bool:
        output = None
        drained = False
        try:
            import sounddevice as sd

            block = self.rate // 20 * 2  # 50 ms, single channel signed 16-bit PCM
            remainder = b""
            for item in chunks:
                pcm = remainder + item
                size = len(pcm) // 2 * 2
                remainder = pcm[size:]
                for i in range(0, size, block):
                    if not active():
                        return False
                    if output is None:
                        output = sd.RawOutputStream(samplerate=self.rate, channels=1, dtype="int16",
                                                    latency="low", device=self.opts.get("output_device"))
                        output.start()
                        if not active():
                            return False
                    chunk = pcm[i:min(i + block, size)]
                    if self.gain < 1.0:
                        # Adjust only this PCM stream. Never change the Windows
                        # master volume, another process, or the microphone.
                        import numpy as np
                        samples = np.frombuffer(chunk, dtype="<i2")
                        chunk = np.rint(samples * self.gain).astype("<i2").tobytes()
                    # Time the start of the first write, but only publish it if the device accepted it.
                    started = time.monotonic() if self.first_audio_at is None else None
                    output.write(chunk)
                    if started is not None:
                        self.first_audio_at = started
                        if on_first_audio is not None:
                            try:
                                on_first_audio(started)
                            except Exception as exc:
                                log.warning("无法记录语音首音耗时：%s", type(exc).__name__)
            if output is None or remainder or not active():
                return False
            output.stop(ignore_errors=False)
            drained = True
            return bool(active())
        except InterruptedError:
            return False
        except Exception as exc:
            log.warning("语音播报失败：%s", type(exc).__name__)
            return False
        finally:
            if output is not None:
                try:
                    if not drained:
                        output.abort()
                finally:
                    output.close()
