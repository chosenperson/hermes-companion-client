"""Voiceprint tests never open a microphone or touch a live profile."""
import sys
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")
from companion import voiceprint as vp


@pytest.fixture(autouse=True)
def mock_single_speaker(monkeypatch):
    monkeypatch.setattr(vp.Extractor, "diarize", lambda self, x: SimpleNamespace(num_speakers=1))


def test_multiple_speakers_block_enrollment_and_verification(monkeypatch):
    model = object.__new__(vp.Extractor)
    monkeypatch.setattr(model, "diarize", lambda x: SimpleNamespace(num_speakers=2,
                        sort_by_start_time=lambda: []))
    monkeypatch.setattr(model, "_embed", lambda x: pytest.fail("mixed voice accepted for embedding"))
    sound = np.sin(np.arange(vp.RATE)) * 0.08
    with pytest.raises(ValueError):
        model.embed(sound)
    result = model.check(sound, vp.calibrate(phrases()))
    assert not result.passed and result.mixed


def phrases():
    vectors = np.zeros((3, vp.DIM), np.float32)
    vectors[:, 0] = 0.84
    for i in range(3):
        vectors[i, i + 1] = np.sqrt(1 - 0.84 ** 2)
    return vectors


def test_calibration_rejects_other_voice_duplicates_and_invalid_vectors():
    rows = phrases()
    profile = vp.calibrate(rows)
    assert np.isclose(np.linalg.norm(profile.center), 1)
    assert 0.54 <= profile.threshold <= 0.68
    for bad in [rows[:2], [rows[0], rows[1], rows[0]], [rows[0], rows[1], -rows[2]],
                [rows[0], rows[1], np.zeros(vp.DIM)], [rows[0], rows[1], np.full(vp.DIM, np.nan)]]:
        with pytest.raises(ValueError):
            vp.calibrate(bad)


@pytest.mark.parametrize("bad", [[], [0.06] * 7000, np.zeros(vp.RATE), np.full(vp.RATE, np.nan),
                                np.full(vp.RATE, 1.0), np.ones((vp.RATE, 2)), np.ones(vp.RATE * 17)])
def test_short_silent_clipped_invalid_and_long_audio_rejected(bad):
    with pytest.raises(ValueError):
        vp.signal(bad)


def test_quiet_input_normalized_without_clipping_or_mutating_the_source():
    audio = (0.0009 * np.sin(np.arange(int(1.4 * vp.RATE)))).astype(np.float32)
    original = audio.copy()
    normalized = vp.signal(audio, enrollment=True)
    assert np.std(normalized) > 0.01 and np.max(np.abs(normalized)) <= 0.94
    assert np.array_equal(audio, original)
    with pytest.raises(ValueError):
        vp.signal(audio * 0.01, enrollment=True)
    with pytest.raises(ValueError):
        vp.signal(audio[:vp.RATE], enrollment=True)


def test_tail_must_match_even_if_full_sentence_matches(monkeypatch):
    model = object.__new__(vp.Extractor)
    profile = vp.calibrate(phrases())
    data = np.sin(np.arange(5 * vp.RATE)) * 0.08
    monkeypatch.setattr(model, "_embed", lambda x: profile.center)
    assert model.check(data, profile).passed
    data[-vp.RATE * 2:] *= 0.3
    monkeypatch.setattr(model, "_embed", lambda x: -profile.center if np.std(x) < 0.025 else profile.center)
    decision = model.check(data, profile)
    assert decision.mixed and not decision.passed


def test_consistent_voice_with_changing_intonation_passes(monkeypatch):
    model = object.__new__(vp.Extractor)
    profile = vp.calibrate(phrases())
    levels = iter([0.84, 0.89, 0.59, 0.62])
    def fake_embed(_):
        similarity = next(levels)
        other = np.zeros(vp.DIM)
        other[-1] = 1
        return similarity * profile.center + np.sqrt(1 - similarity ** 2) * other
    monkeypatch.setattr(model, "_embed", fake_embed)
    result = model.check(np.sin(np.arange(3 * vp.RATE)) * 0.08, profile)
    assert result.passed and not result.mixed


def test_clear_short_call_requires_stronger_match(monkeypatch):
    model = object.__new__(vp.Extractor)
    profile = vp.calibrate(phrases())
    threshold = 0.49
    other = np.zeros(vp.DIM)
    other[-1] = 1
    vector = threshold * profile.center + np.sqrt(1 - threshold ** 2) * other
    monkeypatch.setattr(model, "_embed", lambda x: vector)
    audio = np.sin(np.arange(2 * vp.RATE)) * 0.08
    assert not model.check(audio[:vp.RATE], profile).passed
    assert model.check(audio, profile).passed


def test_no_profile_never_passes(tmp_path):
    guard = vp.SpeakerGuard(dict(profile_file=str(tmp_path / "missing.dpapi")))
    assert not guard.ready() and not guard.verify(np.ones(vp.RATE))
    assert guard.score(np.ones(vp.RATE)) == -1


def multi_case(monkeypatch, rows):
    model = object.__new__(vp.Extractor)
    profile = vp.calibrate(phrases())
    segments = [SimpleNamespace(start=a, end=b, speaker=c) for a, b, c in rows]
    result = SimpleNamespace(num_speakers=2, sort_by_start_time=lambda: segments)
    monkeypatch.setattr(model, "diarize", lambda x: result)
    monkeypatch.setattr(model, "_embed", lambda x: profile.center if x[0] > 0 else -profile.center)
    return model, profile


def test_remove_stranger_and_overlapping_intervals_before_asr(monkeypatch):
    ex, profile = multi_case(monkeypatch, [(0, 1.5, 2), (1, 3.5, 1), (3, 4, 2)])
    owner = np.tile([.08, -.08], vp.RATE // 2)
    audio = np.concatenate([owner, -owner, -owner, owner])
    result = ex.check(audio, profile)
    assert result.passed and result.mixed and result.speakers == 2
    assert result.spans == ((0, vp.RATE), (int(3.5 * vp.RATE), 4 * vp.RATE))
    sizes = []
    def decode(clip):
        sizes.append(len(clip))
        return "问" if len(sizes) == 1 else "答"
    assert result.transcribe(audio, decode) == "问…答"
    assert sizes == [vp.RATE, vp.RATE // 2]


def test_all_overlapping_speech_is_not_decoded(monkeypatch):
    ex, profile = multi_case(monkeypatch, [(0, 2, 0), (0, 2, 1)])
    audio = np.tile([.08, -.08], vp.RATE)
    result = ex.check(audio, profile)
    assert not result.passed and result.reason == "overlap"
    assert not result.transcribe(audio, lambda _: pytest.fail("overlap"))


def test_one_person_different_volume_not_mistaken_for_two(monkeypatch):
    ex, profile = multi_case(monkeypatch, [(0, 1, 0), (1.2, 2.2, 1)])
    owner = np.tile([.08, -.08], vp.RATE // 2)
    audio = np.concatenate([owner, np.zeros(vp.RATE // 5), owner * 0.12])
    result = ex.check(audio, profile)
    assert result.passed and result.reason == "same_person" and not result.spans
    assert len(result.parts(audio)[0]) == len(audio)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI and setup event")
def test_enrollment_gate_and_dpapi_lifecycle(tmp_path, monkeypatch):
    pytest.importorskip("win32crypt")
    win32event = pytest.importorskip("win32event")
    path = tmp_path / "self.dpapi"
    cfg = dict(profile_file=str(path))
    guard = vp.SpeakerGuard(cfg)
    owner = vp.calibrate(phrases())
    stranger = vp.calibrate(-phrases())
    monkeypatch.setattr(vp.Extractor, "__init__", lambda self, cfg: None)
    monkeypatch.setattr(vp.Extractor, "_embed", lambda self, x: owner.center)
    data = np.sin(np.arange(vp.RATE * 2)) * 0.08
    vp.save_profile(path, owner)
    original = path.read_bytes()
    assert vp.HEADER not in original and owner.center.tobytes() not in original
    assert guard.ready() and guard.verify(data)
    lock = win32event.CreateEvent(None, True, True, vp.setup_event(path))
    try:
        assert not guard.ready() and not guard.verify(data)
    finally:
        lock.Close()
    assert guard.ready() and guard.verify(data)
    vp.save_profile(path, stranger)
    assert guard.ready() and not guard.verify(data)
    path.write_bytes(original[:-20] + bytes(20))
    assert not guard.ready() and not guard.verify(data)
    path.write_bytes(original)
    assert guard.verify(data)
    path.unlink()
    assert not guard.ready() and not guard.verify(data)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_delete_during_inference_rejects_current_turn(tmp_path, monkeypatch):
    pytest.importorskip("win32crypt")
    profile = vp.calibrate(phrases())
    path = tmp_path / "owner.dpapi"
    vp.save_profile(path, profile)

    def remove(self, samples):
        path.unlink()
        return profile.center

    monkeypatch.setattr(vp.Extractor, "__init__", lambda self, cfg: None)
    monkeypatch.setattr(vp.Extractor, "_embed", remove)
    guard = vp.SpeakerGuard(dict(profile_file=str(path)))
    assert not guard.verify(np.sin(np.arange(vp.RATE * 2)) * 0.08)


def test_setup_challenge_and_failed_match_do_not_transcribe(monkeypatch):
    pytest.importorskip("tkinter")
    from companion import enroll

    assert enroll.prompt_matches("在一起，看看地图。", "在一起看看地图！")
    assert not enroll.prompt_matches("我们在一起看看地图。", "请关注我们的节目")
    recorder = object.__new__(enroll.Recorder)
    recorder.cfg = dict(profile_file="unused")
    monkeypatch.setattr(recorder, "capture", lambda *_: np.sin(np.arange(vp.RATE * 2)) * 0.08)
    monkeypatch.setattr(recorder, "transcribe", lambda _: pytest.fail("transcription of rejected audio"))
    monkeypatch.setattr(enroll, "encrypted_profile", lambda _: b"")
    monkeypatch.setattr(enroll, "_decrypt", lambda _: vp.calibrate(phrases()))
    recorder.extractor = object.__new__(vp.Extractor)
    monkeypatch.setattr(recorder.extractor, "_embed", lambda x: -vp.calibrate(phrases()).center)
    with pytest.raises(enroll.Retry, match="声纹未通过"):
        recorder.sample(None, None, lambda _: None)


def test_enrollment_error_does_not_expose_sample_or_exception(monkeypatch):
    pytest.importorskip("tkinter")
    from companion import enroll

    recorder = object.__new__(enroll.Recorder)
    recorder.extractor = object.__new__(vp.Extractor)
    monkeypatch.setattr(recorder, "capture", lambda *_: np.sin(np.arange(vp.RATE * 2)) * 0.08)
    monkeypatch.setattr(recorder, "transcribe", lambda _: enroll.PHRASES[0])
    def reject(_):
        raise ValueError("private detail")
    monkeypatch.setattr(recorder.extractor, "embed", reject)
    with pytest.raises(enroll.Retry) as exc:
        recorder.sample(0, None, lambda _: None)
    assert "暂停外放" in str(exc.value)
    assert "private detail" not in str(exc.value) and enroll.PHRASES[0] not in str(exc.value)
