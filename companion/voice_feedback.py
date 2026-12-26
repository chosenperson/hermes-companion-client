"""Small, pre-rendered acknowledgements. No microphone or chat content in this cache."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .online_tts import OnlineTTS


PROMPTS = {"name": "我在。", "heard": "听到了。", "look": "我看看。", "wait": "等我一下。"}
_LIMIT = 2 * 1024 * 1024


def phrase_for(text):
    if re.search(r"看(?:看|一下|下|一眼|屏幕|画面|地图)|瞅一眼", text):
        return "look"
    if len(text) >= 18 or re.search(r"怎么|为什么|分析|想想|查一下", text):
        return "wait"
    return "heard"


def _context(cfg):
    opts = cfg["tts"]
    voice = {k: opts.get(k) for k in ("model", "voice_id", "speed", "vol", "pitch", "emotion",
                                      "language_boost", "sample_rate")}
    data = json.dumps([PROMPTS, voice], sort_keys=True).encode()
    return b"HermesCompanion/Feedback/1/" + hashlib.sha256(data).digest()


def _path(cfg):
    path = Path(cfg["feedback_file"])
    if not path.is_absolute() or len(path.drive) != 2 or ":" in path.name or path.suffix.lower() != ".dpapi":
        raise ValueError("Expected a local feedback cache")
    return path


def _trim(pcm, rate):
    """Remove provider padding, leaving consonants and the original amplitude intact."""
    import numpy as np
    if len(pcm) % 2 or not rate // 3 <= len(pcm) <= rate * 10:
        raise ValueError("Unexpected acknowledgement length")
    size = max(1, rate // 100)
    samples = np.frombuffer(pcm, dtype="<i2")
    levels = np.std(samples[:len(samples)//size*size].reshape(-1, size), axis=1)
    audible = np.flatnonzero(levels >= max(32., float(levels.max()) * .015))
    if not len(audible):
        raise ValueError("Silent acknowledgement")
    clip = samples[max(0, int(audible[0])-4)*size:(int(audible[-1])+9)*size].tobytes()
    if not rate // 3 <= len(clip) <= rate * 6:
        raise ValueError("Acknowledgement outside time budget")
    return clip


class Feedback:
    """The audio thread plays these clips directly, without a network request."""

    def __init__(self, cfg):
        import win32crypt

        path = _path(cfg)
        self.output = OnlineTTS(cfg)
        with path.open("rb") as f:
            blob = f.read(_LIMIT + 1)
        if not 0 < len(blob) <= _LIMIT:
            raise ValueError("Invalid feedback file")
        _, data = win32crypt.CryptUnprotectData(blob, _context(cfg), None, None, 1)
        clips = json.loads(data)
        if not isinstance(clips, dict) or clips.keys() != PROMPTS.keys():
            raise ValueError("Invalid feedback library")
        self.clips = {k: base64.b64decode(s, validate=True) for k, s in clips.items()}
        if any(len(p) % 2 or not self.output.rate // 3 <= len(p) <= self.output.rate * 6
               for p in self.clips.values()):
            raise ValueError("Invalid feedback clip")

    def play(self, name, active):
        return self.output.play_pcm(self.clips[name], active)


def prepare(cfg, refresh=False):
    """Explicit one-off synthesis only. Launching the companion never incurs a synthesis call."""
    import win32crypt

    target = _path(cfg)
    if target.exists() and not refresh:
        return Feedback(cfg)
    occupied = [cfg.get(k) for k in ("profile_file", "history_file", "token_file")]
    occupied.append(cfg["tts"].get("key_file"))
    if any(p and Path(p).resolve() == target.resolve() for p in occupied):
        raise ValueError("Use a separate cache file")
    player = OnlineTTS(cfg)
    clips = {}
    for name, text in PROMPTS.items():
        pcm = _trim(player.synthesize_clip(text), player.rate)
        clips[name] = base64.b64encode(pcm).decode("ascii")
    data = json.dumps(clips, separators=(",", ":")).encode()
    blob = win32crypt.CryptProtectData(data, None, _context(cfg), None, None, 1)
    if len(blob) > _LIMIT or win32crypt.CryptUnprotectData(blob, _context(cfg), None, None, 1)[1] != data:
        raise ValueError("Cannot verify feedback cache")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".voice-feedback-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(blob)
        if not refresh and target.exists():
            raise FileExistsError
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return Feedback(cfg)


def main():
    parser = argparse.ArgumentParser(description="使用配置的在线音色预制四条固定短提示，不播放。")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--refresh", action="store_true", help="重新付费合成并替换原有提示")
    args = parser.parse_args()
    try:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))["voice"]
        library = prepare(cfg, refresh=args.refresh)
        for name, pcm in library.clips.items():
            print(f"{PROMPTS[name]}  {len(pcm)/(2*library.output.rate):.2f} 秒")
    except Exception as exc:
        raise SystemExit("未能准备语音提示，检查配置和网络。" + type(exc).__name__) from None


if __name__ == "__main__":
    main()
