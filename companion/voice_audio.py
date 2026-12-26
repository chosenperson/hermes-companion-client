"""Local speech pipeline. All microphone samples are short-lived in memory."""
from __future__ import annotations

import re
import time
from collections import deque
from pathlib import Path

RATE = 16000
BLOCK = 512
WAKE = re.compile(r"^[，、。！？,.!?…\s]*([小晓肖笑筱孝][祥翔详湘香])([\s，、。！？,.!?～~：:…]*)")
TRIM = " \r\n，、。！？,.!?～~：:…「」“”\""
CANCEL = {"取消", "取消发送", "不要发", "别发", "别发了", "算了不发了", "不用发了"}


def spoken_parts(text):
    """Drop stage directions, links and markdown. Start with a short clause."""
    if not text or text.lstrip().upper().startswith(("[SILENT]", "NO_REPLY")):
        return []
    text = re.sub(r"(?s)\x60\x60\x60.*?(?:\x60\x60\x60|$)|<think>.*?(?:</think>|$)", "", text)
    text = re.sub(r"!\[[^]]*]\([^)]*\)|(?:https?://|MEDIA:)\S+", "", text)
    text = re.sub(r"\[([^]]+)]\([^)]+\)", r"\1", text)
    text = re.sub(r"（[^（）]*）|\([^()]*\)|(?<!\*)\*[^*\n]+\*(?!\*)", "", text)
    text = re.sub(r"[*#_>\x60「」“”]", "", text).strip()
    parts, current = [], ""
    for ch in text[:400]:
        current += ch
        if ch in "。！？!?；;\n" or (ch in "，,、：" and len(current) >= (5 if not parts else 14)) or len(current) >= 36:
            if re.search(r"[\w\u4e00-\u9fff]", current):
                parts.append(current.strip())
            current = ""
    if re.search(r"\w", current):
        parts.append(current.strip())
    return parts


class Conversation:
    """The start of the utterance determines eligibility, even for long answers."""

    def __init__(self, seconds=5):
        self.seconds = max(1.0, min(float(seconds), 15.0))
        self.reset()

    def reset(self):
        self.until = 0
        self.kind = ""
        self.last_spoken = ""

    def played(self, text, now):
        self.last_spoken = re.sub(r"\W+", "", text)
        self.kind, self.until = "reply", now + self.seconds

    def decide(self, text, started, now, keyword=False):
        text = re.sub(r"\s+", " ", text).strip()
        window = self.kind if started <= self.until else ""
        prefix = WAKE.match(text)
        if not window and not (keyword and prefix):
            return None
        if prefix:
            text = text[prefix.end():].strip()
            if not text.strip(TRIM):
                self.kind, self.until = "wake", now + self.seconds
                return None
        if re.fullmatch(r"(?:在吗[\s，、。！？,.!?…]*){2,}(?:呃[。.]?)?", text):
            text = "在吗？"
        flat = re.sub(r"\W+", "", text)
        if not flat or (len(flat) >= 3 and self.last_spoken.endswith(flat) and not prefix):
            return None
        kind = window or "wake"
        self.reset()
        if flat in CANCEL or len(text) > 300 or text.startswith(("/", "!", "！", "／", "[")):
            return None
        return {"kind": kind, "text": text}


class Speech:
    def __init__(self, cfg):
        import sherpa_onnx as so

        root = Path(cfg["model_dir"]).resolve()
        from .voiceprint import SpeakerGuard
        self.guard = SpeakerGuard(cfg)
        self.cfg = cfg
        self.tts = None
        a = root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
        k = root / "sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01"
        for path in [a / "model.int8.onnx", k / "tokens.txt", root / "silero_vad.onnx"]:
            if not path.is_file():
                raise FileNotFoundError(path.name)
        self.asr = so.OfflineRecognizer.from_sense_voice(
            model=str(a / "model.int8.onnx"), tokens=str(a / "tokens.txt"), num_threads=2,
            language="zh", use_itn=True)
        self.kws = so.KeywordSpotter(
            tokens=str(k / "tokens.txt"), keywords_file=str(Path(__file__).with_name("wake.txt")),
            num_threads=1, keywords_score=1.5, keywords_threshold=0.12,
            **{p: str(k / f"{p}-epoch-12-avg-2-chunk-16-left-64.onnx")
               for p in ("encoder", "decoder", "joiner")})
        config = so.VadModelConfig()
        config.silero_vad = so.SileroVadModelConfig(
            model=str(root / "silero_vad.onnx"), threshold=0.46, window_size=BLOCK,
            min_speech_duration=0.16, min_silence_duration=0.72, max_speech_duration=18)
        config.sample_rate = RATE
        self.vad = so.VoiceActivityDetector(config, buffer_size_in_seconds=24)
        self.dialog = Conversation(cfg.get("reply_seconds", 5))
        self.reset_audio()

    def reset(self):
        self.dialog.reset()
        self.reset_audio()

    def reset_audio(self):
        self.vad.reset()
        self._raw = deque(maxlen=18 * RATE // BLOCK)
        self._count = 0
        self._peak = 0.0
        self._short = None
        self.feedback = ""

    def keyword(self, samples, prefix=False):
        import numpy as np
        # Fast connected speech can lose the final tone. ASR still needs the full name.
        stream = self.kws.create_stream("x iǎo x @prefix" if prefix else None)
        # Only check the beginning. A name in the middle of a sentence isn't a call.
        stream.accept_waveform(RATE, np.zeros(9600, np.float32))
        stream.accept_waveform(RATE, samples[:int(RATE * 1.8)])
        stream.accept_waveform(RATE, np.zeros(11000, np.float32))
        stream.input_finished()
        while self.kws.is_ready(stream):
            self.kws.decode_stream(stream)
            if self.kws.get_result(stream):
                return True
        return False

    def transcribe(self, samples):
        stream = self.asr.create_stream()
        stream.accept_waveform(RATE, samples)
        self.asr.decode_stream(stream)
        return stream.result.text.strip()

    def feed(self, samples, now):
        # Amplify quiet blocks only for VAD. Match and decode the original
        # microphone signal, with the same context used during enrollment.
        from .microphone import gain_for_detection
        if self._short and (now > self.dialog.until + 2 or not self.dialog.kind):
            self._short = None
        if len(samples):
            self._raw.append(samples)
            self._count += len(samples)
            samples, self._peak = gain_for_detection(samples, self._peak)
        self.vad.accept_waveform(samples)
        if self.vad.empty():
            if len(self._raw) > 20 and not self.vad.is_speech_detected():
                while len(self._raw) > 20:
                    self._raw.popleft()
            return None
        segment = self.vad.front
        data = segment.samples
        offset = getattr(segment, "start", None)
        self.vad.pop()
        if not 0.18 * RATE <= len(data) <= 16 * RATE:
            self.dialog.reset()
            self._short = None
            self.feedback = "说话时间过短或过长"
            return None
        # Do not count the VAD's end-of-speech delay against the reply window.
        started = now - (len(data) / RATE + 0.72)
        pre = 0
        if offset is not None and self._raw:
            import numpy as np
            first = self._count - len(self._raw) * BLOCK
            end = offset + len(data)
            if first <= offset and end <= self._count:
                started = now - (self._count - offset) / RATE
                pre = min(4 * BLOCK, offset - first)
                data = np.concatenate(self._raw)[offset - first - pre:end - first + 5 * BLOCK].copy()
        return self._recognize(data, started, now, pre)

    def _recognize(self, data, started, now, pre=0):
        match = self.guard.match(data)
        pending, self._short = self._short, None
        if (not match.passed and self.dialog.kind and started <= self.dialog.until
                and len(data) < 1.4 * RATE and match.reason == "different"
                and match.speakers == 1 and match.score >= .36):
            # A short, borderline utterance can gain evidence from the next
            # one. Never append a rejected clip to a verified utterance.
            if pending and pending[0] == self.dialog.until and now - pending[1] <= 3:
                import numpy as np
                joined = np.concatenate((pending[2], data))
                combined = self.guard.match(joined)
                if combined.passed and combined.speakers == 1 and not combined.mixed:
                    match, data, pre = combined, joined, 0
            if not match.passed:
                self._short = (self.dialog.until, now, data)
        if not match.passed:
            if len(data) < .60 * RATE:
                self.feedback = "人声太短"
            elif match.reason == "different" and match.score >= 0:
                self.feedback = f"声纹未通过（{match.score:.2f}，需 {match.threshold:.2f}）"
            elif match.reason in ("overlap", "speaker_change") or match.speakers > 1:
                self.feedback = "多人声音重叠或说话人变化"
            else:
                self.feedback = "没有分出清晰人声"
            return None
        # A TV presenter may have started this VAD segment. The reply
        # window is measured from the first verified speaker interval.
        if match.spans:
            started += max(0, match.spans[0][0] - pre) / RATE
        window = self.dialog.kind and started <= self.dialog.until
        # Only the verified person's speech can supply either the name or
        # the body. Don't let a TV line trigger an unrelated owner reply.
        owner = match.parts(data)[0]
        text = match.transcribe(data, self.transcribe)
        name = WAKE.match(text)
        # A distinct "小祥，…" can be reliable when the short pinyin
        # detector misses the final tone. Require both for ambiguous aliases.
        triggered = not window and bool(name) and (
            (name[1][-1] in "祥翔" and (name[2] or name.end() == len(text)))
            or self.keyword(owner) or self.keyword(owner, prefix=True))
        answer = self.dialog.decide(text, started, now, triggered)
        if not answer:
            if not text:
                self.feedback = "声纹已通过，未听清内容"
            elif not window:
                self.feedback = "未在接话时间内开口"
            elif self.dialog.kind == "wake":
                self.feedback = "只听到名字"
            else:
                self.feedback = "已取消或已过滤"
        return answer

    def speak(self, text, active):
        """Play via the default output. Keep the input closed until playback drains."""
        from .online_tts import OnlineTTS
        parts = spoken_parts(text)
        if not parts or not active():
            return False
        self.reset()
        if self.tts is None:
            self.tts = OnlineTTS(self.cfg)
        if not self.tts.play("".join(parts), active):
            return False
        # The output stream has already drained. Leave a short echo guard
        # without losing most of a two-syllable answer to input startup.
        time.sleep(0.04)
        if not active():
            return False
        self.dialog.played("".join(parts), time.monotonic())
        return True
