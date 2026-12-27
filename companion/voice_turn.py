"""Local speech address correction and a bounded buffer of verified owner text."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import re
import unicodedata

_PUNCT = " \r\n，、。！？,.!?～~：:…"
_CALL_FILLER = re.compile(r"(?:[哦噢喔嗯唔啊呀哈嗨呃额哎诶欸唉喂嘿]|那个|这个嘛|哈喽|hello)+", re.I)


def interjection(text):
    """Only around a vocative. Never discard an actual answer such as '嗯'."""
    return bool(_CALL_FILLER.fullmatch("".join(ch for ch in text if ch not in _PUNCT)))


_DIRECT_NAME = r"[小晓肖笑筱孝][祥翔]"
_NAME_SOUND = r"[小晓肖笑筱孝][祥翔详湘香想响向巷象像项享箱]"
_LEADING_CALLS = re.compile(rf"^(?:{_DIRECT_NAME}[{re.escape(_PUNCT)}]*){{2,}}")


def bare_call(text):
    """Recognize repeated calls even if the recognizer did not insert spaces.

    A similar-sounding isolated name can get local attention only. Do not
    rewrite a noun in a longer sentence, a quotation, or an approval.
    """
    compact = "".join(c for c in text if c not in _PUNCT)
    compact = re.sub(r"^[哦噢喔嗯唔啊呀嗨呃额哎诶欸唉喂嘿]+", "", compact)
    compact = compact.rstrip("啊呀哎诶喂")
    if re.fullmatch(rf"(?:{_DIRECT_NAME})+", compact):
        return "direct"
    if re.fullmatch(rf"(?:{_NAME_SOUND})+", compact):
        return "sound"
    return ""


_CANDIDATE = re.compile(r"[小晓肖笑筱孝][祥翔详湘香想响向]|小[西希曦夕溪熙强]|xiaogg", re.I)
_REQUEST = re.compile(
    r"^(?:你|您|帮|麻烦|看[看一下]|我[想要在刚今这还现]|给我|再[来说明]|先|还在|在吗|在不在|能|"
    r"可不可以|刚才那句|早安|晚安|听[清得见到]|等一下|陪我|怎么|别|不要|请|这[个关里次把局]|"
    r"今天|现在|刚刚|来[看一段个点]|说[说句]|聊[聊一]|要不要|好不好|为啥|为什么|哪[个里边]|"
    r"播[放个一段点相下]|放[个一段点相下]|用小|让小|在小爱|把(?:小爱|相声)|相声|我(?:的)?[相下]声|"
    r"关(?:一下|掉)?(?:声音|麦克风|语音)|听得到吗|回[一我]|能听见|在不|喂|说话)")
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


def address(text, *, acoustic=False):
    """Find a direct address, never merely a name occurring in narration."""
    repeat = _LEADING_CALLS.match(text)
    if repeat:
        return Address("", text[repeat.end():], "小祥", True, True)
    for m in _CANDIDATE.finditer(text):
        before, after = text[:m.start()], text[m.end():]
        left, right = before.rstrip(_PUNCT), after.lstrip(_PUNCT)
        if _MENTION.search(left) or before.endswith(("「", "『", "“", '"')):
            continue
        name = m[0]
        guess = bool(_GUESS.fullmatch(name))
        if not guess and interjection(left):
            before = left = ""
        if not left and not guess and interjection(right):
            after = right = ""
        # A continuous "小祥帮我" can be split on the wrong side of 帮.
        # Limit the correction to a direct address followed by an actual request.
        if not left and not guess and right.startswith(("榜", "棒", "帮", "波放", "观")):
            fixed = re.sub(r"^[榜棒帮][，, ]*我(?=播|放|换|用小爱|看|查|找)", "帮我", right)
            fixed = re.sub(r"^波放(?=(?:一?段|个|一下)?相声)", "播放", fixed)
            fixed = re.sub(r"^观(?=一下声音)", "关", fixed)
            if fixed != right:
                after = after[:len(after)-len(right)] + fixed
                right = fixed
        if name.lower() == "xiaogg" and (left or right):
            continue
        # Some short, isolated names acquire a stray final ASR syllable.
        extra_tail = name[-1] in "祥翔" and not left and right.rstrip(_PUNCT) in {"了", "啦"}
        if extra_tail or (name[-1] in "祥翔" and not left and right.rstrip(_PUNCT) in {"子", "鹅", "恶"}):
            after, right = "", ""
        if not right:
            direct = (not left or left != before or left.endswith(("吗", "呢", "啊", "呀", "吧", "了", "嘛", "么", "哈", "早安", "晚安", "你好")))
        else:
            separated = right != after
            asks = bool(_REQUEST.match(right))
            direct = (not left and (asks or (separated and not guess))
                      or bool(left) and asks and (separated or before != left or left.endswith(("一下", "吗", "呢", "啊", "呀"))))
        if not direct and acoustic:
            # A real keyword is stronger than an ASR comma or a short list
            # of request verbs. Don't reinterpret a quotation or a place.
            direct = (name[-1] in "翔祥详湘香响向想"
                      and not left.endswith(("把", "让", "给", "跟", "对", "在", "和", "去"))
                      and not right.startswith(("叫过来", "这个名字", "这个人", "的名字", "这两个字")))
        if not direct:
            continue
        if guess and left and not right:
            # A bare third-person noun or a place name is not a vocative.
            if not (re.search(r"[？?!！]\s*$", before)
                    or left.endswith(("吗", "呢", "啊", "呀", "吧", "嘛", "么", "哈", "早安", "晚安", "你好"))
                    or (left != before and re.search(r"你|帮我|麻烦|能不能", left))):
                continue
        strong = (name[-1] in "祥翔" and not extra_tail
                  and (after != right or not right or left != before or bool(_REQUEST.match(right))))
        in_reply = name.lower() != "xiaogg" and name != "小强"
        return Address(before, after, name, strong, in_reply)
    return None


def missing_address(text):
    """Allow a verified acoustic call to survive a missing ASR name, never a rejected mention."""
    compact = re.sub(r"\W+", "", text)
    return not (_CANDIDATE.search(compact) or re.search(r"小[巷象像箱厢]", compact)
                or re.search(r'[「『“"]', text))


def safe_piece(text):
    normalized = unicodedata.normalize("NFKC", text).strip()
    return (bool(re.search(r"\w", text)) and text.isprintable() and not _UNSAFE.search(normalized)
            and not _APPROVAL.fullmatch(normalized.strip(_PUNCT)))


# Require both an immediate playback cue and a plausible end of the noun.
# In particular, 一下声音 and 相生相克 must never be split into a title.
_CROSSTALK = re.compile(
    r"(?<!一)(?:下声|相生|相升|响声|想声|向声|香声|乡声|箱声|像声|象声)"
    r"(?=$|[，、。！？,.!?～~：:…吧呀啊呢吗嘛啦了]|节目|专场|合集|全集|听听|听一下|给我听|"
    r"行吗|可以吗|好不好|搞好|弄好|准备好|安排好|放好|播好)")
_PLAY_CUE = re.compile(
    r"(?:播放|播|放|听|换|(?<!传)来)(?:成|一下|一会儿?)?(?:[一两几这那]?段|一个|个|一场|一出|点儿?)?"
    r"(?:郭德纲(?:和于谦)?的|于谦的|岳云鹏的)?$|小爱音箱(?:上|里)?(?:的|那段)?[，,]?$")


def correct_crosstalk(text):
    """Only replace the misheard noun. Preserve questions, negation and punctuation."""
    def replace(match):
        before, after = text[:match.start()].rstrip(), text[match.end():]
        word = match[0]
        if (word == "下声" and before.endswith(("我", "我的"))
                and after.startswith(("搞好", "弄好", "准备好", "安排好"))):
            return "相声"
        if not _PLAY_CUE.search(before):
            return word
        # 响声 is also an ordinary sound, even when an audio device is mentioned.
        if word == "响声" and not before.endswith(("段", "一场", "一出", "郭德纲的", "于谦的", "岳云鹏的")):
            return word
        return "相声"

    return _CROSSTALK.sub(replace, text)


def _join(parts):
    result = ""
    for part in parts:
        if result and result[-1] not in _PUNCT:
            result += "。"
        result += part
    return result


@dataclass(frozen=True)
class _Previous:
    start: float
    text: str
    score: float | None
    words: tuple

    def since(self, cutoff):
        if self.start >= cutoff:
            return self
        # Don't lose a long, continuous utterance because just its beginning
        # fell out of the window. Never guess offsets for unaligned ASR.
        for n, (at, pos) in enumerate(self.words):
            if at >= cutoff and self.text[pos].isalnum():
                tail = self.text[pos:]
                if not safe_piece(tail):
                    return None
                # A clipped fragment is not an intact device instruction.
                offsets = tuple((t, i - pos + 1) for t, i in self.words[n:])
                return _Previous(at, "…" + tail, self.score, offsets)
        return None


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
        self.past = deque((row for row in self.past if self.related(row.score)
                           and not interjection(row.text)), maxlen=16)

    def expire(self, at):
        cutoff = at - self.lookback
        while self.past and self.past[0].start < cutoff:
            keep = self.past.popleft().since(cutoff)
            if keep:
                self.past.appendleft(keep)
                break

    def remember(self, text, started, score=None, words=()):
        if self.lookback and safe_piece(text) and len(text) <= 300:
            row = _Previous(started, text, score, words)
            if self.past and self.past[-1].start > started:
                self.past = deque(sorted([*self.past, row], key=lambda r: r.start), maxlen=16)
            else:
                self.expire(started)
                self.past.append(row)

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
        history = [row.text for row in self.past]
        text = _join(history + self.body)
        while len(text) > 300 and history:
            history.pop(0)
            text = _join(history + self.body)
        kind = self.kind
        body_count = len(self.body)
        self.clear()
        if not text or len(text) > 300 or not safe_piece(text):
            return None
        if kind == "wake":
            logging.getLogger("companion").info(
                "唤醒组句：先前 %d 段，本轮 %d 段，共 %d 字", len(history), body_count, len(text))
        return {"kind": kind, "text": correct_crosstalk(text)}
