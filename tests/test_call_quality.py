import wave
from types import SimpleNamespace

import numpy as np
import pytest

from src import call_quality as qa


def write_audio(tmp_path, samples):
    path = tmp_path / "recording.wav"
    with wave.open(str(path), "wb") as wav:
        wav.setparams((samples.shape[1], 2, 16000, 0, "NONE", ""))
        wav.writeframes(samples.astype("<i2").tobytes())
    return path


def test_mono_midnight_and_conflicting_outcome(tmp_path):
    path = write_audio(tmp_path, np.random.default_rng(0).normal(0, 500, (12 * 16000, 1)))
    transcript = tmp_path / "transcript.txt"
    transcript.write_text(
        "[23:59:57] Tony: Hi, Agent from our company.\n"
        "[23:59:59] Prospect: We could not complete your call\n"
        "[00:00:08] Tony: What's your email?\n"
    )
    report = qa.review_recording(path, transcript, "connected")
    assert report == qa.load_review({"recording_path": str(path)})
    assert report["limited"] and report["overlap"] is None and report["agreement"] is None
    assert report["gaps"] == [9]
    assert {i["code"] for i in report["issues"]} == {"identity", "delay", "reply", "outcome"}
    assert report["score"] == 25


def test_stereo_audio_gap_and_local_decode(tmp_path, monkeypatch):
    samples = np.zeros((16000 * 6, 2))
    samples[:16000, 0] = np.tile([-1000, 1000], 8000)
    samples[64000:, 1] = np.tile([-1000, 1000], 16000)
    path = write_audio(tmp_path, samples)

    def transcribe(data, **kwargs):
        assert not data[16000:].any()
        return [SimpleNamespace(text="who is this")], None

    monkeypatch.setattr(qa, "_review_model", lambda: SimpleNamespace(transcribe=transcribe))
    report = qa.analyze(path, "[10:00:00] Prospect: Who is this?\n[10:00:01] Tony: This is Jo.", "connected")
    assert report["agreement"] == 100
    assert report["gaps"] == [3]
    assert report["inbound"] == 1 and report["outbound"] == 2
    assert report["overlap"] == 0
    assert report["score"] == 90


def test_echo_overlap_and_disagreement(tmp_path, monkeypatch):
    rng = np.random.default_rng(12)
    audio = rng.normal(size=80000) * np.repeat(rng.uniform(200, 5000, 100), 800)
    path = write_audio(tmp_path, np.stack([np.roll(audio, 1600), audio], axis=1))
    monkeypatch.setattr(qa, "_compare_inbound", lambda *_: 20)
    report = qa.analyze(path, "[00:00:00] Prospect: Who is this?\n[00:00:01] Tony: What time?", "connected")
    assert {i["code"] for i in report["issues"]} == {"overlap", "echo", "recognition", "reply"}


def test_silence_missing_model_and_invalid_wav(tmp_path, monkeypatch):
    path = write_audio(tmp_path, np.zeros((16000, 2)))

    def unavailable(*args):
        raise OSError("offline")

    monkeypatch.setattr(qa, "_compare_inbound", unavailable)
    report = qa.review_recording(path, None, "connected")
    assert report["limited"] and report["score"] == 0
    assert report["silence_percent"] == 100
    assert {"inbound", "outbound", "silent"} <= {i["code"] for i in report["issues"]}
    path.write_bytes(b"invalid")
    assert qa.review_recording(path, None, "failed")["score"] is None
    assert qa.review_recording(None, None, "failed") is None


@pytest.mark.parametrize("kind", ["voicemail", "failed"])
def test_nonconversations_do_not_require_both_speakers(tmp_path, kind):
    path = write_audio(tmp_path, np.column_stack((np.tile([-500, 500], 8000), np.zeros(16000))))
    assert qa.analyze(path, "", kind)["issues"] == []


def test_missing_archive_backfill_skips_existing_and_unfinished_files(tmp_path, monkeypatch):
    path = write_audio(tmp_path, np.zeros((16000, 1)))
    calls = [{"recording_path": str(path), "call_type": "failed"},
             {"recording_path": str(tmp_path / "unfinished.wav"), "call_type": "saved"}]
    monkeypatch.setattr("src.crm.get_recent_call_artifacts", lambda limit: calls)
    assert qa.backfill(missing_only=True)["reviewed"] == 1
    assert qa.backfill(missing_only=True) == {}
    assert qa.load_review(calls[1]) is None
