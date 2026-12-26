"""Shared recording path for enrollment and live speech. No file or network I/O."""
from __future__ import annotations

import queue
import sys
import time

import numpy as np

RATE = 16000
BLOCK = 512


class Microphone:
    """Read the selected endpoint in its own format, keeping a bounded backlog."""

    def __init__(self, cfg):
        import sounddevice as sd
        import soxr

        device = sd.query_devices(cfg.get("input_device"), "input")
        self.rate = int(device["default_samplerate"])
        self.channels = min(2, device["max_input_channels"])
        self.channel = None
        self.power = np.zeros(self.channels)
        self.drops = 0
        self.queue = queue.Queue(maxsize=256)
        self.buffer = np.empty(0, np.float32)
        self.resampler = (soxr.ResampleStream(self.rate, RATE, 1, dtype="float32", quality="MQ")
                          if self.rate != RATE else None)
        self.index = device["index"]
        self._uninit = None

    def _callback(self, samples, frames, clock, status):
        try:
            self.queue.put_nowait((samples.copy(), bool(status.input_overflow), time.monotonic()))
        except queue.Full:
            self.drops += 1

    def __enter__(self):
        import sounddevice as sd
        if sys.platform == "win32":
            # WASAPI may open but fail Pa_StartStream on a fresh worker thread
            # without a COM apartment, even when the GUI has initialized COM.
            import pythoncom
            try:
                pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
            except pythoncom.com_error as exc:
                if exc.hresult != -2147417850:  # RPC_E_CHANGED_MODE, already initialized
                    raise
            else:
                self._uninit = pythoncom.CoUninitialize
        self.stream = None
        try:
            self.stream = sd.InputStream(device=self.index, samplerate=self.rate,
                                         channels=self.channels, dtype="float32", blocksize=0,
                                         latency="high", callback=self._callback)
            self.stream.start()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.stream is not None:
                self.stream.close()
        finally:
            if self._uninit:
                self._uninit()
                self._uninit = None

    def mono(self, frame):
        # Don't average an empty or phase-inverted second channel into the voice.
        self.power = 0.82 * self.power + np.var(frame, axis=0)
        best = int(np.argmax(self.power))
        if self.channel is None or self.power[best] > self.power[self.channel] * 3:
            self.channel = best
        mono = np.ascontiguousarray(frame[:, self.channel])
        return self.resampler.resample_chunk(mono) if self.resampler is not None else mono

    def read(self):
        before = self.drops
        while len(self.buffer) < BLOCK:
            try:
                frame, overflow, at = self.queue.get(timeout=1.5)
            except queue.Empty:
                raise TimeoutError("Microphone not delivering samples") from None
            if overflow:
                self.drops += 1
            if time.monotonic() - at > 1.5:
                self.drops += 1
                continue
            self.buffer = np.concatenate((self.buffer, self.mono(frame)))
        block, self.buffer = self.buffer[:BLOCK], self.buffer[BLOCK:]
        return block, self.drops != before


def gain_for_detection(samples, prev):
    """Softly boost quiet microphones before speech detection. Preserve dynamics."""
    level = float(np.std(samples))
    peak = max(level, 0.965 * prev)
    gain = min(14.0, 0.012 / max(peak, 0.00085))
    if gain <= 1:
        return samples, peak
    return np.clip(samples * gain, -0.98, 0.98), peak


def trim_recording(raw, vad):
    """Keep *all* clauses in a take, including leading and trailing consonants."""
    raw = np.asarray(raw, dtype=np.float32)
    if raw.size < BLOCK or not np.isfinite(raw).all():
        return raw
    centered = raw - np.mean(raw)
    levels = np.std(centered[:len(raw) // BLOCK * BLOCK].reshape(-1, BLOCK), axis=1)
    ref = max(float(np.percentile(levels, 93)), 0.0001)
    boosted = np.clip(centered * min(32.0, 0.06 / ref), -0.98, 0.98)
    vad.reset()
    for i in range(0, len(boosted) - BLOCK + 1, BLOCK):
        vad.accept_waveform(boosted[i:i + BLOCK])
    vad.flush()
    spans = []
    while not vad.empty():
        seg = vad.front
        spans.append((seg.start, seg.start + len(seg.samples)))
        vad.pop()
    vad.reset()
    if spans:
        start, end = spans[0][0], spans[-1][1]
    else:
        # No VAD decision is not proof of silence. Let the prompt + speaker
        # checks evaluate the complete audible interval on very quiet devices.
        audible = np.flatnonzero(levels > max(ref * 0.09, float(np.percentile(levels, 15)) * 2.0, 0.00025))
        if len(audible) < 5:
            return raw
        start, end = audible[0] * BLOCK, (audible[-1] + 1) * BLOCK
    return raw[max(0, start - 4 * BLOCK):end + 5 * BLOCK]
