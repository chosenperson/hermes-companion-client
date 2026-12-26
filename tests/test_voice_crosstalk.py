"""Offline text-only checks for local 相声 recognition corrections."""
import pytest

from companion.voice_audio import Conversation
from companion.voice_turn import correct_crosstalk


@pytest.mark.parametrize("heard, expected", [
    ("肖翔榜，我播一下相声。", "帮我播一下相声。"),
    ("肖翔波放相声。", "播放相声。"),
    ("肖翔观一下声音。", "关一下声音。"),
    ("小祥放段相声", "放段相声"),
    ("小翔来段相声", "来段相声"),
    ("小祥播放下声。", "播放相声。"),
    ("小祥让小爱音箱放个相声。", "让小爱音箱放个相声。"),
])
def test_continuous_requests_keep_their_first_verb(heard, expected):
    from companion.voice_turn import address
    call = address(heard)
    assert call and call.strong
    dialog = Conversation(5, lookback=10, pause=2)
    assert not dialog.decide(heard, 1, 3, keyword=True)
    assert dialog.tick(5.1, False) == dict(kind="wake", text=expected)


def test_isolated_name_with_stray_particle_requires_acoustic_hit():
    from companion.voice_turn import address
    call = address("笑祥了。")
    assert call and not call.strong and call.corrected() == "小祥"
    dialog = Conversation(5, lookback=10, pause=2)
    dialog.decide("笑祥了。", 1, 2, keyword=True)
    assert dialog.name_due(4.01, False)
    assert not dialog.tick(4, False)


@pytest.mark.parametrize("heard, corrected", [
    ("在吗？我下声搞好了没？", "在吗？我相声搞好了没？"),
    ("我的下声弄好了吗？", "我的相声弄好了吗？"),
    ("帮我播放下声。", "帮我播放相声。"),
    ("放一段相生吧。", "放一段相声吧。"),
    ("来段响声听听。", "来段相声听听。"),
    ("能不能播点想声？", "能不能播点相声？"),
    ("我想听郭德纲和于谦的香声。", "我想听郭德纲和于谦的相声。"),
    ("换一段象声", "换一段相声"),
    ("换成相升可以吗？", "换成相声可以吗？"),
    ("小爱音箱上那段下声呢？", "小爱音箱上那段相声呢？"),
    ("让小爱音箱放个向声。", "让小爱音箱放个相声。"),
    ("别放下声了，换个乡声节目。", "别放相声了，换个相声节目。"),
    ("我不想听相生。", "我不想听相声。"),
    ("不要播放像声！", "不要播放相声！"),
    ("小爱音箱，播一段箱声吧。", "小爱音箱，播一段相声吧。"),
])
def test_correction_only_changes_the_noun(heard, corrected):
    assert correct_crosstalk(heard) == corrected
    assert correct_crosstalk(corrected) == corrected


@pytest.mark.parametrize("text", [
    "关一下声音。", "麻烦帮我放一下声音。", "播放一下声音试试。",
    "听一下声卡。", "换一下声道。", "打开小爱音箱，听一下声音。",
    "放下声音设备。", "我想听相生相克的故事。", "五行相生。",
    "有人在楼下，传来响声。", "小爱音箱的响声很大。", "小爱音箱有响声吗？",
    "有没有听到响声？", "你听，什么响声？", "听响声。", "下声。", "我下声。",
    "播放音乐。相生。", "我想听音乐，刚才有响声。", "相声搞好了没？",
])
def test_unrelated_speech_does_not_change(text):
    assert correct_crosstalk(text) == text


def test_buffered_reply_corrected_once_after_pause():
    dialog = Conversation(5, lookback=10, pause=2)
    dialog.played("你好。", 1)
    assert dialog.decide("在吗？", 2, 3) is None
    assert dialog.decide("我下声搞好了没？", 4, 5) is None
    assert dialog.tick(6.9, False) is None
    assert dialog.tick(7, False) == {"kind": "reply", "text": "在吗？我相声搞好了没？"}
    assert dialog.tick(8, False) is None


def test_no_new_trigger_or_change_to_cancel():
    dialog = Conversation(5, lookback=10, pause=2)
    assert dialog.decide("让小爱音箱播放下声。", 2, 3) is None
    assert dialog.tick(6, False) is None
    dialog.reset()
    dialog.decide("小祥，播放下声。", 8, 9, keyword=True)
    dialog.decide("取消。", 10, 11)
    assert dialog.tick(14, False) is None


def test_explicit_wake_preserves_the_request_or_question():
    dialog = Conversation(5, lookback=10, pause=2)
    dialog.decide("小祥，不要放下声了，好吗？", 1, 2, keyword=True)
    assert dialog.tick(4, False) == {"kind": "wake", "text": "不要放相声了，好吗？"}
