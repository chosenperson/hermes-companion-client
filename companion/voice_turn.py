"""Local speech address correction and a bounded buffer of verified owner text."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import re
import unicodedata

_PUNCT = " \r\n，、。！？,.!?～~：:…"
_CANDIDATE = re.compile(r"[小晓肖笑筱孝][祥翔详湘香想响向]|小[西希曦夕溪熙强]|xiaogg", re.I)
_REQUEST = re.compile(
    r"^(?:你|您|帮|麻烦|看[看一下]|我[想要在刚今这还现]|给我|再[来说明]|先|还在|在吗|在不在|能|"
    r"可不可以|刚才那句|早安|晚安|听[清得见到]|等一下|陪我|怎么|别|不要|请|这[个关里次把局]|"
    r"今天|现在|刚刚|来[看一]|说[说句]|聊[聊一]|要不要|好不好|为啥|为什么|哪[个里边])")
_MENTION = re.compile(r"(?:听说|他说|她说|他们说|我说|说到|名字是|叫做|叫|提到|见过|认识|看见|喜欢|找到|不是|改成|变成|这个人是|写成|读作|发给|告诉|问问|去找|那个|这是|比如|例如)$")
_GUESS = re.compile(r"^(?:小[西希曦夕溪熙强]|xiaogg)$", re.I)
_UNSAFE = re.compile(r"^(?:[/!\[<\\#$@:]|(?:to|from)\s*:)|\[HERMES_", re.I)
_APPROVAL = re.compile(r"(?:yes|no|y|n|ok|okay|approve|deny|allow|reject|continue|confirm|always|once|同意|拒绝|允许|确认|通过|授权|批准|批准执行|全部允许|始终允许|仅此一次|继续执行|确认执行|好的?继续)", re.I)


@dataclass(frozen=True)
class Address:
    before: str
    after: str
    name: str
    # Ambiguous homophones need a full acoustic hit outside a reply window.
    strong: bool
    in_reply: bool

    def corrected(self):
        return self.before + "小祥" + self.after


def address(text):
    """Find a direct address, never merely a name occurring in narration."""
    for m in _CANDIDATE.finditer(text):
        before, after = text[:m.start()], text[m.end():]
        left, right = before.rstrip(_PUNCT), after.lstrip(_PUNCT)
        if _MENTION.search(left) or before.endswith(("「", "『", "“", '"')):
            continue
        name = m[0]
        guess = bool(_GUESS.fullmatch(name))
        if name.lower() == "xiaogg" and (left or right):
            continue
        # Some short, isolated names acquire a stray final ASR syllable.
        if name[-1] in "祥翔" and not left and right.rstrip(_PUNCT) in {"子", "鹅", "恶"}:
            after, right = "", ""
        if not right:
            direct = (not left or left != before or left.endswith(("吗", "呢", "啊", "呀", "吧", "了", "嘛", "么", "哈", "早安", "晚安", "你好")))
        else:
            separated = right != after
            asks = bool(_REQUEST.match(right))
            direct = (not left and (asks or (separated and not guess))
                      or bool(left) and asks and (separated or before != left or left.endswith(("一下", "吗", "呢", "啊", "呀"))))
        if not direct:
            continue
        if guess and left and not right:
            # A bare third-person noun or a place name is not a vocative.
            if not (re.search(r"[？?!！]\s*$", before)
                    or left.endswith(("吗", "呢", "啊", "呀", "吧", "嘛", "么", "哈", "早安", "晚安", "你好"))
                    or (left != before and re.search(r"你|帮我|麻烦|能不能", left))):
                continue
        strong = name[-1] in "祥翔" and (after != right or not right or left != before or bool(_REQUEST.match(right)))
        in_reply = name.lower() != "xiaogg" and name != "小强"
        return Address(before, after, name, strong, in_reply)
    return None


def safe_piece(text):
    normalized = unicodedata.normalize("NFKC", text).strip()
    return (bool(re.search(r"\w", text)) and text.isprintable() and not _UNSAFE.search(normalized)
            and not _APPROVAL.fullmatch(normalized.strip(_PUNCT)))


def _join(parts):
    result = ""
    for part in parts:
        if result and result[-1] not in _PUNCT:
            result += "。"
        result += part
    return result


class TurnBuffer:
    """Keep recent verified clauses in RAM. Commit one turn only after quiet."""

    def __init__(self, lookback, pause):
        self.lookback = max(0., min(float(lookback), 10.))
        self.pause = max(.72, min(float(pause), 5.))
        self.clear()

    def clear(self):
        self.past = deque(maxlen=16)
        self.body = []
        self.kind = ""
        self.end = 0.
        self.anchor = None

    def related(self, score):
        # Leave the direct call/reply gate alone. For optional neighbouring
        # clauses, distrust a sharp drop from a confident speaker match.
        return (self.anchor is None or score is None or score >= .58
                or score >= self.anchor - .16)

    def focus(self, score):
        self.anchor = score
        self.past = deque((row for row in self.past if self.related(row[2])), maxlen=16)

    def expire(self, at):
        while self.past and self.past[0][0] < at - self.lookback:
            self.past.popleft()

    def remember(self, text, started, score=None):
        if self.lookback and safe_piece(text) and len(text) <= 300:
            self.expire(started)
            self.past.append((started, text, score))

    def begin(self, kind, called, ended):
        self.expire(called)
        if kind != "wake":
            self.past.clear()
        self.kind = kind
        self.end = ended

    def append(self, text, ended):
        if text and (not self.body or self.body[-1] != text):
            self.body.append(text)
        self.end = ended
        if len(_join(self.body)) > 300:
            self.clear()
            return False
        return True

    def ready(self, now, speaking):
        if not self.kind:
            if not speaking:
                self.expire(now)
            return None
        if speaking or now - self.end < self.pause:
            return None
        history = [t for _, t, _ in self.past]
        text = _join(history + self.body)
        while len(text) > 300 and history:
            history.pop(0)
            text = _join(history + self.body)
        kind = self.kind
        self.clear()
        if not text or len(text) > 300 or not safe_piece(text):
            return None
        return {"kind": kind, "text": text}
