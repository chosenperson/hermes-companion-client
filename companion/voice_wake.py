"""Small, local keyword detector independent of speech endpoint decisions."""
from __future__ import annotations

from collections import deque

import numpy as np

from .microphone import BLOCK, RATE


class WakeTracker:
    """Keep sample positions absolute, including across unvoiced frames."""

    def __init__(self, detector):
        self.detector = detector
        self.frames = deque(maxlen=3 * RATE // BLOCK)
        self.reset()

    def reset(self):
        self.stream = None
        self.base = 0
        self.frames.clear()
        self.last = None

    def step(self, raw, boosted, stop):
        """Use the boosted input for keyword spotting only. Never keep a file."""
        self.frames.append(raw)
        # Bound decoder memory for an all-day desktop session. A short overlap
        # covers a name straddling the rotation, with deduplication by onset.
        if self.stream is None or stop - self.base >= 20 * RATE:
            self.stream = self.detector.create_stream()
            if len(self.frames) > 1 and stop - self.base >= 20 * RATE:
                prefix = np.concatenate(tuple(self.frames)[-39:-1])
                self.base = stop - len(raw) - len(prefix)
                self.stream.accept_waveform(RATE, prefix)
            else:
                self.base = stop - len(raw)
        self.stream.accept_waveform(RATE, boosted)
        while self.detector.is_ready(self.stream):
            self.detector.decode_stream(self.stream)
            result = self.detector.keyword_spotter.get_result(self.stream)
            if not result.keyword or not len(result.timestamps):
                continue
            onset = self.base + round(result.timestamps[0] * RATE)
            # Start a fresh stream even if this candidate proves to be TV.
            # Do not consume the next call by leaving the detector latched.
            self.stream = None
            return onset
        return None

    def nearby(self, onset, stop):
        """Extract the call itself, not an entire mixed conversation."""
        if not self.frames or not 0 <= stop - onset <= 2.5 * RATE:
            return None
        if self.last is not None and abs(onset - self.last) < .32 * RATE:
            return None
        audio = np.concatenate(self.frames)
        mark = len(audio) - (stop - onset)
        # The streaming model reports a token near the start of the first
        # syllable. Include its leading consonant and part of the final vowel.
        end = min(len(audio), mark + round(.9 * RATE))
        start = max(0, min(mark - round(.19 * RATE), end - round(.76 * RATE)))
        if start >= end or end - start < .6 * RATE:
            return None
        self.last = onset
        return audio[start:end]
