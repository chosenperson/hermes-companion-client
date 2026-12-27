"""Shared recording path for enrollment and live speech. No file or network I/O."""
from __future__ import annotations

import queue
import sys
import time

import numpy as np

RATE = 16000
BLOCK = 512
_MAX_BACKLOG = 4.0  # allow slow local speaker verification to finish
_CATCH_UP = .12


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
        self.loss = ""
        self.longest_gap = 0.
        self._callback_at = None
        self.input_latency = max(.08, float(device.get("default_high_input_latency") or 0.))
        self._reported = 0
        self.queue = queue.Queue(maxsize=2048)
        self._captured = self._consumed = self._discarded = 0  # native input frames
        self._frame_end = self.block_end = None
        self.buffer = np.empty(0, np.float32)
        self.resampler = (soxr.ResampleStream(self.rate, RATE, 1, dtype="float32", quality="MQ")
                          if self.rate != RATE else None)
        self.index = device["index"]
        self._uninit = None

    def _callback(self, samples, frames, clock, status):
        at = time.monotonic()
        if self._callback_at is not None:
            self.longest_gap = max(self.longest_gap, at - self._callback_at)
        self._callback_at = at
        # PortAudio's time origin can differ from monotonic(). Only use the
        # relative age of the last sample when both device clocks are valid.
        adc = getattr(clock, "inputBufferAdcTime", 0.)
        current = getattr(clock, "currentTime", 0.)
        if adc and current and 0 < adc <= current:
            age = current - adc - frames / self.rate
            if 0 < age < _MAX_BACKLOG:
                at -= age
        through = self._captured + frames
        # Keep the newest contiguous suffix on overload. Bound by time as
        # well as packet count, since blocksize=0 permits variable callbacks.
        while (through - max(self._consumed, self._discarded) > self.rate * _MAX_BACKLOG
               or self.queue.full()):
            try:
                self._discarded = self.queue.get_nowait()[3]
            except queue.Empty:
                break
            self.drops += 1
            self.loss = "输入队列积压"
        self.queue.put_nowait((samples.copy(), bool(status.input_overflow), at, through))
        self._captured = through

    def _pending(self):
        return len(self.buffer) + (self.resampler.delay() if self.resampler is not None else 0.)

    @property
    def backlogged(self):
        queued = max(0, self._captured - max(self._consumed, self._discarded))
        return queued / self.rate + self._pending() / RATE > _CATCH_UP

    def _discontinuity(self):
        # Never join samples from opposite sides of a gap in the filter or VAD.
        self.buffer = np.empty(0, np.float32)
        self._frame_end = None
        if self.resampler is not None:
            self.resampler.clear()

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
            # On some WASAPI drivers even "high" is just 10 ms. Leave room
            # for the native recognizer and games to run between callbacks.
            args = dict(device=self.index, samplerate=self.rate, channels=self.channels,
                        dtype="float32", blocksize=0, callback=self._callback)
            try:
                self.stream = sd.InputStream(**args, latency=self.input_latency)
            except sd.PortAudioError:
                self.stream = sd.InputStream(**args, latency="high")
            self.stream.start()
            self.input_latency = float(self.stream.latency)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self.stream is not None:
                self.stream.close()
        finally:
            self.stream = None
            self.buffer = np.empty(0, np.float32)
            while not self.queue.empty():
                try:
                    self.queue.get_nowait()
                except queue.Empty:
                    break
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
        # A full queue can drop frames while the caller is busy with ASR.
        # Compare to the last *reported* count, not the count on entry.
        reported = self.drops
        if reported != self._reported:
            self._discontinuity()
        elif self._frame_end is not None and time.monotonic() - self._frame_end > _MAX_BACKLOG:
            self.drops += 1
            self.loss = "长时间未处理采样"
            self._discontinuity()
        gap_seen = False
        while len(self.buffer) < BLOCK:
            try:
                frame, overflow, at, through = self.queue.get(timeout=1.5)
            except queue.Empty:
                raise TimeoutError("Microphone not delivering samples") from None
            gap = through - len(frame) != self._consumed
            self._consumed = through
            stale = time.monotonic() - at > _MAX_BACKLOG
            if overflow or stale or (self._frame_end is not None
                                     and at - self._frame_end - len(frame) / self.rate > 1.5):
                self.drops += 1
                self.loss = "设备缓冲溢出" if overflow else ("过期采样" if stale else "设备回调中断")
                gap = True
            if gap:
                self._discontinuity()
                gap_seen = True
            if stale:
                continue
            self.buffer = np.concatenate((self.buffer, self.mono(frame)))
            self._frame_end = at
        block, self.buffer = self.buffer[:BLOCK], self.buffer[BLOCK:]
        # Account for both leftover PCM and SoXR's variable output delay.
        # Anchor each block to capture time, smoothing callback jitter without
        # letting either processing delays or device clock drift accumulate.
        end = self._frame_end - self._pending() / RATE
        reported = self.drops
        lost = gap_seen or reported != self._reported
        self._reported = reported
        if self.block_end is not None and not lost:
            expected = self.block_end + BLOCK / RATE
            end = expected + max(-.001, min(.001, end - expected))
        self.block_end = min(end, time.monotonic())
        return block, lost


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
