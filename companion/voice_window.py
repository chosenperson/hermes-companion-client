"""In-memory second look at microphone audio missed by the live endpoint detector."""
from __future__ import annotations

from collections import deque
import math

from .microphone import BLOCK, RATE


class VoiceWindow:
    """Use sample offsets, not processing time. Never replay a rejected speaker."""

    def __init__(self, seconds):
        self.samples = round(seconds * RATE)
        self.frames = deque(maxlen=math.ceil(self.samples / BLOCK))
        self.covered = deque()
        self.snapshot = None
        self.stop = 0
        self.floor = 0

    def push(self, frame, stop):
        self.stop = stop
        self.frames.append(frame)
        if self.snapshot is None:
            self._expire()

    def _expire(self):
        while self.covered and self.covered[0][1] <= self.stop - self.samples:
            self.covered.popleft()

    def onset(self):
        # Freeze the part before speech, even if the name isn't recognized
        # until the end of a long utterance.
        if self.snapshot is None:
            self.snapshot = (self.stop, tuple(self.frames))

    def finish(self):
        self.snapshot = None
        self._expire()

    def cover(self, start, end):
        # Both accepted and rejected segments have already had their chance.
        self.covered.append((start, end))

    def clear(self):
        self.floor = self.stop
        self.frames.clear()
        self.covered.clear()
        self.snapshot = None

    def gaps(self, start, end, *, before=False):
        """Return only as-yet unclassified PCM, disjoint from every primary segment."""
        import numpy as np

        stop, frames = self.snapshot if before and self.snapshot else (self.stop, self.frames)
        first = stop - len(frames) * BLOCK
        left = max(self.floor, start, first)
        end = min(end, stop)
        if end - left < .6 * RATE or not frames:
            return
        data = None
        for a, b in [*self.covered, (end, end)]:
            right = min(a, end)
            if right - left >= .6 * RATE:
                if data is None:
                    data = np.concatenate(frames)
                yield left, data[left-first:right-first]
            left = max(left, b)
            if left >= end:
                return


def quiet_speech(vad, audio):
    """Try higher detection gain only on gaps. Verify the original PCM separately."""
    import numpy as np

    n = len(audio) // BLOCK * BLOCK
    if not n:
        return
    level = np.std(audio[:n].reshape(-1, BLOCK), axis=1)
    peak = float(np.max(level))
    if not np.isfinite(peak) or peak < .0003:
        return
    gain = min(64., .085 / max(.0003, float(np.percentile(level, 92))))
    vad.reset()
    for block in np.clip(audio[:n] * gain, -.98, .98).reshape(-1, BLOCK):
        vad.accept_waveform(block)
    vad.flush()
    while not vad.empty():
        part = vad.front
        start, end = part.start, part.start + len(part.samples)
        vad.pop()
        if end - start >= .24 * RATE:
            yield start, end, audio[max(0, start - 4 * BLOCK):end + 5 * BLOCK]
