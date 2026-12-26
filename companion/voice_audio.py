"""Local speech pipeline. All microphone samples are short-lived in memory."""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from pathlib import Path

from .voice_turn import TurnBuffer, address, interjection, missing_address, safe_piece

RATE = 16000
BLOCK = 512
WAKE = re.compile(r"^[，、。！？,.!?…\s]*([小晓肖笑筱孝][祥翔详湘香])([\s，、。！？,.!?～~：:…]*)")
TRIM = " \r\n，、。！？,.!?～~：:…「」“”\""
CANCEL = {"取消", "取消发送", "不要发", "别发", "别发了", "算了不发了", "不用发了"}
_SHORT_NAME = re.compile(r"(?:x[祥翔]g?|[小晓肖笑筱孝]?[翔祥详湘想香响向巷项象像箱厢])", re.I)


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

    def __init__(self, seconds=5, *, lookback=0, pause=0):
        self.seconds = max(1.0, min(float(seconds), 15.0))
        self.buffer = TurnBuffer(lookback, pause) if pause else None
        self.reset()

    def reset(self):
        if self.buffer:
            self.buffer.clear()
        self.until = 0
        self.cue_at = 0.
        self.catching_up = False
        self.onset_margin = 0.
        self.kind = ""
        self.name_ended = None
        self.last_spoken = ""

    def played(self, text, now):
        self.reset()
        self.last_spoken = re.sub(r"\W+", "", text)
        self.kind, self.until = "reply", now + self.seconds

    @property
    def pending(self):
        return bool(self.buffer and self.buffer.kind)

    def cued(self, at):
        # A late keyword confirmation may arrive well after the end of
        # the previous word. The person can only react once the cue sounds.
        self.cue_at = max(self.cue_at, at)
        if self.kind and not self.pending:
            self.until = max(self.until, at + self.seconds + self.onset_margin + .3)

    def collecting(self, now, end):
        if self.catching_up:
            return True
        if (self.cue_at and self.name_ended is not None and self.kind == "wake"
                and now < self.cue_at + self.seconds + self.onset_margin):
            return True
        if not self.buffer:
            return False
        return now < max(end, self.cue_at) + self.buffer.pause + self.onset_margin

    def name_due(self, now, speaking):
        """A short gap can be the middle of a sentence. Never talk over its next clause."""
        gap = max(1.50, self.buffer.pause) if self.buffer else 1.50
        if (self.name_ended is None or now - self.name_ended < gap
                or self.collecting(now, self.name_ended)):
            return False
        self.name_ended = None
        self.cue_at = 0.
        return not speaking and not self.pending and bool(self.kind) and now < self.until

    def tick(self, now, speaking):
        if not self.buffer:
            return None
        was_pending = self.pending
        if was_pending and self.collecting(now, self.buffer.end):
            return None
        result = self.buffer.ready(now, speaking)
        if was_pending and not self.pending:
            self.reset()
        elif not speaking and not self.pending and now > self.until + .45 and not self.catching_up:
            self.kind, self.until = "", 0
            self.cue_at = 0.
            self.name_ended = None
        return result

    def decide(self, text, started, now, keyword=False, *, ended=None, score=None, heard_at=None, words=()):
        self.name_ended = None
        normalized = re.sub(r"\s+", " ", text).strip()
        if normalized != text:
            words = ()
        text = normalized
        ended = now if ended is None else ended
        window = self.kind if self.pending or started <= self.until else ""
        confirmed = heard_at is not None and not window
        call = address(text, acoustic=confirmed)
        if confirmed and not call and not missing_address(text):
            confirmed = False
        if call and (keyword or (window and (call.strong or call.in_reply))):
            text = call.corrected()
        else:
            call = None
        if confirmed and interjection(text):
            text = ""
        if window == "wake" and not call and interjection(text):
            if self.pending:
                self.buffer.end = ended
            else:
                self.name_ended = ended
                self.until = now + self.seconds
            return None
        prefix = WAKE.match(text) if call else None
        if not window and not confirmed and not (keyword and call):
            if self.buffer:
                if re.sub(r"\W+", "", text) in CANCEL:
                    self.buffer.clear()
                elif text and text.strip(TRIM) and safe_piece(text):
                    self.buffer.remember(text, started, score, words)
            return None
        if self.buffer:
            if not self.pending:
                self.buffer.focus(score)
            elif not self.buffer.related(score) and re.sub(r"\W+", "", text) not in CANCEL:
                return None
        if prefix or (confirmed and not text.strip(TRIM)):
            text = text[prefix.end():].strip() if prefix else ""
            if not text.strip(TRIM):
                if self.pending:
                    self.buffer.end = ended
                    return None
                if self.buffer and not window:
                    called = heard_at if confirmed else started
                    self.buffer.expire(called)
                    if self.buffer.past:
                        self.kind = "wake"
                        self.buffer.begin("wake", called, ended)
                        return None
                self.kind, self.until = window or "wake", now + self.seconds
                if self.cue_at and self.kind == "wake":
                    self.until = max(self.until, self.cue_at + self.seconds + self.onset_margin + .3)
                self.name_ended = ended
                return None
        if re.fullmatch(r"(?:在吗[\s，、。！？,.!?…]*){2,}(?:呃[。.]?)?", text):
            text = "在吗？"
        flat = re.sub(r"\W+", "", text)
        if not flat or (len(flat) >= 3 and self.last_spoken.endswith(flat) and not prefix):
            return None
        kind = window or "wake"
        if flat in CANCEL or len(text) > 300 or not safe_piece(text):
            self.reset()
            return None
        if self.buffer:
            if not self.pending:
                called = started
                if confirmed:
                    called = heard_at
                elif call and call.before:
                    called += (ended - started) * len(call.before) / max(1, len(text))
                self.buffer.begin(kind, called, ended)
                self.kind = kind
            if not self.buffer.append(text, ended):
                self.reset()
            return None
        self.reset()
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
        kws_args = dict(
            tokens=str(k / "tokens.txt"), keywords_file=str(Path(__file__).with_name("wake.txt")),
            num_threads=1, keywords_score=1.5, keywords_threshold=0.12,
            **{p: str(k / f"{p}-epoch-12-avg-2-chunk-16-left-64.onnx")
               for p in ("encoder", "decoder", "joiner")})
        self.kws = so.KeywordSpotter(**kws_args)
        self.preview_kws = None
        if cfg.get("beep_enabled") or cfg.get("context_seconds"):
            try:
                self.preview_kws = so.KeywordSpotter(num_trailing_blanks=0, **kws_args)
            except Exception:
                logging.getLogger("companion").warning("实时唤醒提示不可用，改在断句后提示")
        config = so.VadModelConfig()
        # Look for a shorter natural break in long speech well before the
        # 16 s speaker-model limit. Only TurnBuffer decides when to send.
        config.silero_vad = so.SileroVadModelConfig(
            model=str(root / "silero_vad.onnx"), threshold=0.46, window_size=BLOCK,
            min_speech_duration=0.16, min_silence_duration=0.72,
            max_speech_duration=7.5 if cfg.get("end_silence_seconds") else 14)
        config.sample_rate = RATE
        self.vad = so.VoiceActivityDetector(config, buffer_size_in_seconds=24)
        self.dialog = Conversation(cfg.get("reply_seconds", 5), lookback=cfg.get("context_seconds", 0),
                                   pause=cfg.get("end_silence_seconds", 0))
        self.rescue_vad = None
        if self.dialog.buffer and self.dialog.buffer.lookback:
            config.silero_vad.threshold = .35
            config.silero_vad.min_silence_duration = .46
            self.rescue_vad = so.VoiceActivityDetector(config, buffer_size_in_seconds=16)
        self.reset_audio()

    def reset(self):
        self.dialog.reset()
        self.reset_audio()

    def reset_audio(self):
        from .voice_window import VoiceWindow

        self.vad.reset()
        self._window = (VoiceWindow(self.dialog.buffer.lookback)
                        if self.dialog.buffer and getattr(self, "rescue_vad", None) else None)
        self._tail_at = None
        if self._window:
            self.rescue_vad.reset()
        self._raw = deque(maxlen=18 * RATE // BLOCK)
        self._count = 0
        self._peak = 0.0
        self._short = None
        self.feedback = ""
        self.notice = ""
        self.wake_signal = False
        self._previewed = False
        self._hit_sample = None
        self._word_times = ()
        self._streams = None
        self.last_end = None

    def _preview(self):
        """Keep the keyword position for this VAD segment, independent of final ASR."""
        import numpy as np
        kws = self.preview_kws
        if self._streams is None:
            first = np.concatenate(self._raw)
            self._stream_base = self._count - len(first)
            self._onset_limit = len(first) / RATE + .04
            self._streams = []
            # Offset by half an encoder chunk to catch calls split at a block boundary.
            for lead in (0, 5 * BLOCK):
                stream = kws.create_stream()
                if lead:
                    stream.accept_waveform(RATE, np.zeros(lead, np.float32))
                stream.accept_waveform(RATE, first)
                self._streams.append((stream, lead))
        else:
            for stream, _ in self._streams:
                stream.accept_waveform(RATE, self._raw[-1])
        for stream, lead in self._streams:
            while kws.is_ready(stream):
                kws.decode_stream(stream)
                result = kws.keyword_spotter.get_result(stream)
                if not result.keyword or not len(result.timestamps):
                    continue
                onset = result.timestamps[0] - lead / RATE
                self._hit_sample = self._stream_base + round(onset * RATE)
                self._streams = []
                part = np.concatenate(self._raw)
                check = self.guard.match(part)
                if check.passed and check.speakers == 1 and not check.mixed:
                    if onset > self._onset_limit:
                        # For a mid-sentence call check the preceding words
                        # before playing a cue. Defer uncertain cases.
                        partial = address(self.transcribe(part))
                        if not partial or not partial.strong:
                            return
                    self._previewed = self.wake_signal = True
                return

    def keyword(self, samples, lead=9600):
        import numpy as np
        stream = self.kws.create_stream()
        stream.accept_waveform(RATE, np.zeros(lead, np.float32))
        stream.accept_waveform(RATE, samples)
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
        result = stream.result
        text = result.text.strip()
        self._word_times = ()
        if len(samples) >= 3.5 * RATE and self.dialog.buffer and not self.dialog.pending:
            # Preserve exact word boundaries for a long phrase straddling the
            # lookback. ITN can change the spelling, so never infer indices.
            tokens, times = getattr(result, "tokens", ()), getattr(result, "timestamps", ())
            if len(tokens) == len(times) and "".join(tokens) == text:
                offset = 0
                offsets = []
                for token, stamp in zip(tokens, times):
                    if token and 0 <= stamp <= len(samples) / RATE:
                        offsets.append((stamp, offset))
                    offset += len(token)
                self._word_times = tuple(offsets)
        return text

    def _recover(self, now, start, end, *, before):
        """Find quiet speech outside the primary segments. Only verified audio reaches ASR."""
        from .voice_window import quiet_speech
        from .voiceprint import signal
        window = self._window
        if not window or not self.dialog.buffer:
            return
        count = 0
        try:
            for offset, raw in window.gaps(start, end, before=before):
                for a, b, audio in quiet_speech(self.rescue_vad, raw):
                    if len(audio) < .60 * RATE:
                        continue
                    owner = self.guard.match(audio)
                    if not owner.passed or owner.mixed or owner.speakers != 1:
                        continue
                    text = self.transcribe(signal(audio))
                    if not text or interjection(text) or not safe_piece(text):
                        continue
                    begin = now - (self._count - offset - a) / RATE
                    finish = now - (self._count - offset - b) / RATE
                    if re.sub(r"\W+", "", text) in CANCEL:
                        if before:
                            self.dialog.buffer.clear()
                        else:
                            self.dialog.reset()
                        self._window.clear()
                        return
                    if before:
                        self.dialog.buffer.remember(text, begin, owner.score)
                    else:
                        # A recovery cannot start a new turn or extend an expired reply.
                        if not self.dialog.kind or (not self.dialog.pending and begin > self.dialog.until):
                            break
                        self.dialog.decide(text, begin, now, ended=finish, score=owner.score)
                        if self.dialog.pending:
                            self.last_end = self.dialog.buffer.end
                    count += 1
        except Exception:
            logging.getLogger("companion").warning("轻声补录不可用，保留主识别结果")
        finally:
            self.rescue_vad.reset()
        if count:
            logging.getLogger("companion").info("轻声补录：%s %d 段", "前文" if before else "后文", count)

    def feed(self, samples, now):
        # Amplify quiet blocks only for VAD. Match and decode the original
        # microphone signal, with the same context used during enrollment.
        from .microphone import gain_for_detection
        # Silero only confirms a new onset after several frames. A word
        # already in the microphone at the pause boundary must win the race.
        self.dialog.onset_margin = .38
        self.recovered_now = False
        if self._short and (now > self.dialog.until + 2 or not self.dialog.kind):
            self._short = None
        if len(samples):
            self._raw.append(samples)
            self._count += len(samples)
            if self._window:
                self._window.push(samples, self._count)
            samples, self._peak = gain_for_detection(samples, self._peak)
        self.vad.accept_waveform(samples)
        if self.dialog.buffer and len(self._raw) > 13 * RATE // BLOCK and self.vad.empty():
            # Some continuous audio has no gap even after the VAD shortens
            # its silence requirement. End the local analysis chunk only.
            self.vad.flush()
        if self.vad.empty():
            speaking = self.vad.is_speech_detected()
            if self._window and speaking:
                self._window.onset()
            if (speaking and getattr(self, "preview_kws", None) is not None
                    and not self.dialog.pending and now > self.dialog.until and self._raw):
                try:
                    self._preview()
                except Exception:
                    self.preview_kws = None
                    logging.getLogger("companion").warning("改在断句后提示唤醒")
            if len(self._raw) > 20 and not speaking:
                while len(self._raw) > 20:
                    self._raw.popleft()
            if self._window and self._tail_at is not None and not speaking:
                end = self.dialog.buffer.end if self.dialog.pending else self.dialog.name_ended
                if end is not None and not self.dialog.collecting(now, end):
                    start, self._tail_at = self._tail_at, None
                    self._recover(now, start, self._count, before=False)
                    # Re-read capture backlog before committing, even after a fast second pass.
                    self.recovered_now = True
                    return None
            result = self.dialog.tick(now, speaking)
            if result and self._window:
                self._window.clear()
            return result
        segment = self.vad.front
        data = segment.samples
        offset = getattr(segment, "start", None)
        self.vad.pop()
        self._streams = None
        if self._window and offset is not None:
            self._window.cover(offset - 4 * BLOCK, offset + len(data) + 5 * BLOCK)
        if not 0.18 * RATE <= len(data) <= 16 * RATE:
            self._previewed = False
            self._hit_sample = None
            if self._window:
                self._window.finish()
            if not self.dialog.pending and not self.dialog.kind:
                self.dialog.reset()
            self._short = None
            self.feedback = "说话时间过短或过长"
            self.notice = self.feedback
            return None
        # Do not count the VAD's end-of-speech delay against the reply window.
        started = now - (len(data) / RATE + 0.72)
        ended = now - .72
        pre = 0
        if offset is not None and self._raw:
            import numpy as np
            first = self._count - len(self._raw) * BLOCK
            end = offset + len(data)
            if first <= offset and end <= self._count:
                started = now - (self._count - offset) / RATE
                ended = now - (self._count - end) / RATE
                pre = min(4 * BLOCK, offset - first)
                data = np.concatenate(self._raw)[offset - first - pre:end - first + 5 * BLOCK].copy()
        while len(self._raw) > 20:
            self._raw.popleft()
        listening = self.dialog.pending or started <= self.dialog.until
        answer = self._recognize(data, started, now, pre, ended=ended)
        if self._window:
            self._window.finish()
            if self.dialog.pending or self.dialog.name_ended is not None:
                self._tail_at = round(self._count - (now - ended) * RATE) + 5 * BLOCK
            else:
                self._tail_at = None
        if (not self._previewed and not listening and
                (answer or self.dialog.pending or self.dialog.name_ended is not None)):
            self.wake_signal = True
        self._previewed = False
        self._hit_sample = None
        return answer

    def _recognize(self, data, started, now, pre=0, *, ended=None):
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
            if self._previewed and not self.dialog.pending:
                # A clean, owner-verified opening earned the cue. If the full
                # segment fails, never decode it or submit the previous context
                # on its own. Leave a chance for a fresh verified continuation.
                self.dialog.kind, self.dialog.until = "wake", now + self.dialog.seconds
                self.dialog.name_ended = now if ended is None else ended
                self.feedback = "听到称呼，后续声音不清，等你接着说"
                self.notice = self.feedback
                logging.getLogger("companion").info("唤醒后未分出清晰本人声音，等待接话")
                return None
            if len(data) < .60 * RATE:
                self.feedback = "人声太短"
            elif match.reason == "different" and match.score >= 0:
                self.feedback = f"声纹未通过（{match.score:.2f}，需 {match.threshold:.2f}）"
            elif match.reason in ("overlap", "speaker_change") or match.speakers > 1:
                self.feedback = "多人声音重叠或说话人变化"
            else:
                self.feedback = "没有分出清晰人声"
            self.notice = self.feedback
            if self.dialog.kind:
                logging.getLogger("companion").info(
                    "收音状态：接话片段 %.2fs，%s，未转写", len(data) / RATE, self.feedback)
            return None
        # A TV presenter may have started this VAD segment. The reply
        # window is measured from the first verified speaker interval.
        if match.spans:
            started += max(0, match.spans[0][0] - pre) / RATE
        window = self.dialog.pending or (self.dialog.kind and started <= self.dialog.until)
        # Only the verified person's speech can supply either the name or
        # the body. Don't let a TV line trigger an unrelated owner reply.
        self._word_times = ()
        text = match.transcribe(data, self.transcribe)
        words = () if match.spans else tuple(
            (started - pre / RATE + stamp, pos) for stamp, pos in self._word_times)
        self._word_times = ()
        # Keep a streaming hit for one segment only. The second pass verifies
        # the speaker again but need not re-spell the name or match KWS twice.
        # Mixed speech still needs the call inside an isolated owner span.
        heard_at = None
        if (not window and not match.mixed and match.speakers == 1
                and self._hit_sample is not None):
            hit = now - (self._count - self._hit_sample) / RATE
            if self._previewed or started - .25 <= hit <= (now if ended is None else ended):
                heard_at = max(started, min(hit, now if ended is None else ended))
        if (heard_at is not None and len(data) <= 1.85 * RATE
                and text.strip(TRIM) in {"小", "晓", "肖", "笑", "筱", "孝", "x", "X"}):
            text = "小祥"
        call = address(text, acoustic=heard_at is not None)
        # A two-syllable call sometimes decodes as a single character or a
        # Latin initial. Require keyword evidence in the verified owner's audio.
        if (not call and not window and len(data) <= 1.85 * RATE
                and _SHORT_NAME.fullmatch(text.strip(TRIM))
                and (heard_at is not None or any(
                    self.keyword(part) or self.keyword(part, lead=6400) for part in match.parts(data)))):
            text = "小祥"
            call = address(text)
        # Ambiguous spellings without a streaming hit still need acoustic
        # confirmation in the verified owner's audio.
        triggered = bool(call) and (heard_at is not None or call.strong or (window and call.in_reply) or any(
            self.keyword(part) or self.keyword(part, lead=6400) for part in match.parts(data)))
        if self._window and not window and (triggered or (heard_at is not None and missing_address(text))):
            when = heard_at if heard_at is not None else started
            if heard_at is None and call and call.before and ended is not None:
                when += (ended - started) * len(call.before) / max(1, len(text))
            mark = self._count - round((now - when) * RATE)
            self._recover(now, mark - self._window.samples, mark, before=True)
        answer = self.dialog.decide(text, started, now, triggered, ended=ended, score=match.score,
                                    heard_at=heard_at, words=words)
        if self._window:
            if re.sub(r"\W+", "", text) in CANCEL or (window and not self.dialog.kind):
                self._window.clear()
            if triggered or window or self._previewed:
                logging.getLogger("companion").info(
                    "收音状态：片段 %.2fs，转写 %d 字，%s，%s",
                    len(data) / RATE, len(text),
                    "接话" if window else ("实时唤醒" if self._previewed else "断句唤醒"),
                    "等后文" if self.dialog.pending else ("只听到称呼" if self.dialog.name_ended is not None else "未采用"))
        if answer or self.dialog.pending:
            self.last_end = self.dialog.buffer.end if self.dialog.pending else (now if ended is None else ended)
            self.feedback = ""
            self.notice = "声纹通过，等你说完"
            if self.dialog.pending and self.dialog.buffer.past:
                self.notice = f"已带上先前 {len(self.dialog.buffer.past)} 段话，等你说完"
        else:
            if not text:
                self.feedback = "声纹已通过，未听清内容"
            elif self.dialog.name_ended is not None:
                self.feedback = "只听到名字"
            elif not window and not triggered:
                self.feedback = ("声纹通过，称呼发音不确定" if call else "声纹通过，没听到「小祥」")
            else:
                self.feedback = "已取消或已过滤"
            self.notice = self.feedback
        return answer

    def speak(self, text, active, on_first_audio=None):
        """Play via the default output. Keep the input closed until playback drains."""
        from .online_tts import OnlineTTS
        parts = spoken_parts(text)
        if not parts or not active():
            return False
        self.reset()
        if self.tts is None:
            self.tts = OnlineTTS(self.cfg)
        if not self.tts.play("".join(parts), active, on_first_audio):
            return False
        # The output stream has already drained. Leave a short echo guard
        # without losing most of a two-syllable answer to input startup.
        time.sleep(0.04)
        if not active():
            return False
        self.dialog.played("".join(parts), time.monotonic())
        return True
