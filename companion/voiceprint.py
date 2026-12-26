"""Single-speaker verification for the local 16 kHz voice path.

No fallback to unverified transcription. Only the calibrated embedding is
persisted, encrypted for the current Windows account with DPAPI.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 16000
MODEL = "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx"
SEGMENTATION = "sherpa-onnx-pyannote-segmentation-3-0.onnx"
DIM = 192
HEADER = b"HermesCompanion/ERes2NetV2/1\0"
MIN_SECONDS = 0.60


def setup_event(path):
    """The settings window holds this kernel object, even when minimized."""
    key = hashlib.sha256(str(Path(path).resolve()).casefold().encode()).hexdigest()[:24]
    return "Local\\HermesCompanion-VoiceSetup-" + key


def _setup_running(path):
    import win32event
    import pywintypes

    try:
        handle = win32event.OpenEvent(0x00100000, False, setup_event(path))  # SYNCHRONIZE
    except pywintypes.error as exc:
        if exc.winerror == 2:  # object absent
            return False
        raise
    handle.Close()
    return True


def _normal(vector):
    values = np.asarray(vector, dtype=np.float32)
    length = np.linalg.norm(values)
    if values.shape != (DIM,) or not np.isfinite(length) or length < 1e-6:
        raise ValueError("无法提取稳定的声纹，请重试。")
    return values / length


def signal(samples, *, enrollment=False):
    x = np.asarray(samples, dtype=np.float32)
    minimum = 1.30 if enrollment else MIN_SECONDS
    if x.ndim != 1 or not minimum * RATE <= len(x) <= 16 * RATE:
        raise ValueError("说话时间不合适，请用正常语速读一整句。")
    if not np.isfinite(x).all() or np.mean(np.abs(x) >= 0.995) > 0.01:
        raise ValueError("声音失真，请稍微离麦克风远一点。")
    x = x - x.mean()
    level = float(np.std(x))
    if level < 0.0003:
        raise ValueError("声音太轻，请靠近麦克风再试。")
    # Some speakerphone capture endpoints supply quiet, unamplified PCM.
    # Keep the original SNR and avoid clipping even around sharp consonants.
    if level < 0.025:
        gain = min(32.0, 0.025 / level, 0.94 / float(np.max(np.abs(x))))
        x *= gain
    return x


@dataclass(frozen=True)
class Profile:
    center: np.ndarray
    threshold: float


def calibrate(vectors):
    if len(vectors) != 3:
        raise ValueError("请读完三句话。")
    rows = np.stack([_normal(v) for v in vectors])
    pairs = (rows @ rows.T)[np.triu_indices(3, 1)]
    if pairs.max() > 0.998 or pairs.min() < 0.41 or np.median(pairs) < 0.52:
        raise ValueError("三次声纹不一致。请暂停电视，在相同距离重新录入。")
    # Estimate how well a new utterance matches the other enrollment phrases.
    total = rows.sum(axis=0)
    scores = [float(row @ _normal(total - row)) for row in rows]
    threshold = float(np.clip(np.median(scores) - 0.14, 0.54, 0.68))
    return Profile(_normal(total), threshold)


def _decrypt(blob):
    import win32crypt

    if not 0 < len(blob) < 8192:
        raise ValueError("声纹文件异常，请重新录入。")
    _, raw = win32crypt.CryptUnprotectData(blob, HEADER, None, None, 1)
    if not raw.startswith(HEADER) or len(raw) != len(HEADER) + 4 * (DIM + 1):
        raise ValueError("声纹版本不匹配，请重新录入。")
    values = np.frombuffer(raw[len(HEADER):], dtype="<f4")
    threshold = float(values[-1])
    if not 0.53999 <= threshold <= 0.73001 or not np.isclose(np.linalg.norm(values[:-1]), 1.0):
        raise ValueError("声纹内容无效，请重新录入。")
    return Profile(_normal(values[:-1]), threshold)


def save_profile(path, profile):
    import win32crypt

    data = np.append(profile.center, profile.threshold).astype("<f4").tobytes()
    blob = win32crypt.CryptProtectData(HEADER + data, "Hermes Companion", HEADER, None, None, 1)
    _decrypt(blob)  # Check the result before replacing a working enrollment.
    path = Path(path)
    path.parent.mkdir(exist_ok=True, parents=True)
    fd, temp = tempfile.mkstemp(prefix=".voiceprint-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def encrypted_profile(path):
    with Path(path).open("rb") as f:
        value = f.read(8192)
    if not 0 < len(value) < 8192:
        raise ValueError("声纹文件异常，请重新录入。")
    return value


@dataclass(frozen=True)
class Match:
    passed: bool
    score: float
    threshold: float
    mixed: bool = False
    reason: str = ""
    speakers: int = 1
    spans: tuple = ()

    def parts(self, audio):
        """Only owner intervals may reach the recognizer."""
        if not self.passed:
            return ()
        if self.spans:
            return tuple(audio[a:b] for a, b in self.spans)
        return (audio,)

    def transcribe(self, audio, decode):
        return "…".join(filter(None, (decode(part).strip() for part in self.parts(audio))))


def separate(segments, size):
    """Disjoint sample intervals with exactly one active speaker, in time order."""
    marks = {}
    for seg in segments:
        a = max(0, min(size, round(seg.start * RATE)))
        b = max(0, min(size, round(seg.end * RATE)))
        if a >= b:
            continue
        marks.setdefault(a, []).append((seg.speaker, 1))
        marks.setdefault(b, []).append((seg.speaker, -1))
    active, spans = {}, []
    last, overlap = 0, 0
    for t in sorted(marks):
        if len(active) == 1:
            who = next(iter(active))
            if spans and spans[-1][2] == who and spans[-1][1] == last:
                spans[-1] = (spans[-1][0], t, who)
            else:
                spans.append((last, t, who))
        elif len(active) > 1:
            overlap += t - last
        for who, delta in marks[t]:
            active[who] = active.get(who, 0) + delta
            if not active[who]:
                del active[who]
        last = t
    return spans, overlap


def speech_frames(x):
    """Remove pauses from speaker windows only, keeping 40 ms of context."""
    size = RATE // 50
    complete = len(x) // size * size
    levels = np.std(x[:complete].reshape(-1, size), axis=1)
    voiced = levels > max(0.00025, float(np.percentile(levels, 90)) * 0.035)
    keep = np.convolve(voiced.astype(np.int32), np.ones(5, dtype=np.int32), mode="same") > 0
    if np.count_nonzero(keep) * size < MIN_SECONDS * RATE:
        return x
    return x[:complete].reshape(-1, size)[keep].ravel()


class Extractor:
    def __init__(self, cfg):
        import sherpa_onnx as so

        path = Path(cfg["model_dir"]) / MODEL
        segmenter = path.with_name(SEGMENTATION)
        for file in (path, segmenter):
            if not file.is_file():
                raise FileNotFoundError(file)
        embedding = so.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=2)
        self.model = so.SpeakerEmbeddingExtractor(embedding)
        if self.model.dim != DIM:
            raise ValueError("声纹模型版本不匹配。")
        self.diarizer = so.OfflineSpeakerDiarization(so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(segmenter)),
                num_threads=2),
            embedding=embedding, clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            min_duration_on=0.25, min_duration_off=0.30))

    def single_voice(self, x):
        return self.diarize(x).num_speakers == 1

    def diarize(self, x):
        return self.diarizer.process(x)

    def embed(self, x):
        """Use only single-speaker audio when enrolling a new voice."""
        if not self.single_voice(x):
            raise ValueError("请暂停电视，只录入自己的声音。")
        return self._embed(x)

    def _embed(self, x):
        stream = self.model.create_stream()
        stream.accept_waveform(RATE, x)
        stream.input_finished()
        if not self.model.is_ready(stream):
            raise ValueError("声音过短，请再说长一点。")
        return _normal(self.model.compute(stream))

    def _select_speaker(self, x, result, profile, threshold):
        """Match each diarization cluster independently. A level change can
        split a single person in two. Never feed overlapped regions to ASR.
        """
        spans, overlap = separate(result.sort_by_start_time(), len(x))
        owners, scores = {}, []
        for who in {s[2] for s in spans}:
            group = np.concatenate([x[a:b] for a, b, label in spans if label == who])
            try:
                score = float(self._embed(signal(group)) @ profile.center)
            except ValueError:
                continue
            scores.append(score)
            if score >= threshold:
                owners[who] = score
        clean = []
        previous = None
        for a, b, who in spans:
            if who in owners:
                if clean and previous == who and clean[-1][1] == a:
                    clean[-1] = (clean[-1][0], b)
                else:
                    clean.append((a, b))
            previous = who
        clean = tuple((a, b) for a, b in clean if b - a >= 0.28 * RATE)
        score = max(scores, default=-1.0)
        if sum(b - a for a, b in clean) < MIN_SECONDS * RATE:
            return Match(False, score, threshold, True, "overlap" if overlap else "different",
                         result.num_speakers)
        if len(owners) == result.num_speakers and not overlap:
            return Match(True, score, threshold, False, "same_person", result.num_speakers)
        return Match(True, score, threshold, True, "isolated", result.num_speakers, clean)

    def check(self, samples, profile):
        x = signal(samples)
        # Casual speech and a short name need a different cutoff from a
        # set of carefully recited enrollment sentences.
        threshold = max(0.44, min(profile.threshold - 0.10, 0.48))
        if len(x) < 1.25 * RATE:
            threshold += 0.02
        result = self.diarize(x)
        if result.num_speakers == 0:
            return Match(False, -1.0, threshold, True, "diarization", 0)
        if result.num_speakers > 1:
            return self._select_speaker(x, result, profile, max(threshold, 0.50))
        whole = self._embed(x)
        similarity = float(profile.center @ whole)
        if similarity < threshold:
            return Match(False, similarity, threshold, reason="different")
        # A strong match at the beginning must not authorize a TV line at the end.
        voiced = speech_frames(x)
        if len(voiced) >= 2.0 * RATE:
            width = int(1.4 * RATE)
            count = int(np.ceil((len(voiced) - width) / (1.15 * RATE))) + 1
            for start in np.linspace(0, len(voiced) - width, count, dtype=int):
                clip = voiced[start:start + width]
                vector = self._embed(clip)
                part = float(profile.center @ vector)
                coherence = float(whole @ vector)
                # Intonation alone can change a short window considerably.
                # Look for positive evidence of a different speaker instead
                # of rejecting any fluctuation between two high scores.
                if part < 0.20 or (part < 0.37 and coherence < 0.50):
                    return Match(False, similarity, threshold, mixed=True, reason="speaker_change")
        return Match(True, similarity, threshold)


class SpeakerGuard:
    """A missing, malformed, deleted, or inaccessible profile always fails closed."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.path = Path(cfg.get("profile_file") or "")
        self._model = None
        self._blob = self._profile = None

    def ready(self):
        try:
            if not self.path.is_absolute() or _setup_running(self.path):
                return False
            blob = encrypted_profile(self.path)
            if blob != self._blob:
                self._profile = _decrypt(blob)
                self._blob = blob
            if self._model is None:
                self._model = Extractor(self.cfg)
            return True
        except Exception:
            self._blob = self._profile = None
            return False

    def match(self, samples):
        try:
            if self.ready():
                current = self._blob
                result = self._model.check(samples, self._profile)
                if self.ready() and current == self._blob:
                    return result
        except Exception:
            pass
        return Match(False, -1.0, 1.0)

    def verify(self, samples):
        return self.match(samples).passed

    def score(self, samples):
        return self.match(samples).score
