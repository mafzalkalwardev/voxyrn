"""Tests for batch resume progress tracking."""

from pathlib import Path

from src.batch_progress import (
    contacts_fingerprint,
    filter_contacts,
    get_completed_phones,
    mark_completed,
    reset_progress,
)


def test_batch_progress_resume_skips_completed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "src.batch_progress.PROGRESS_FILE",
        tmp_path / "batch_progress.json",
    )
    contacts_file = tmp_path / "contacts.csv"
    contacts_file.write_text("name,phone\nA,+15551111111\nB,+15552222222\n", encoding="utf-8")
    fp = contacts_fingerprint(contacts_file)
    reset_progress(fp)

    mark_completed(fp, "+15551111111", 1)
    contacts = [
        {"name": "A", "phone": "+15551111111"},
        {"name": "B", "phone": "+15552222222"},
    ]
    remaining = filter_contacts(contacts, fp, resume=True)
    assert len(remaining) == 1
    assert remaining[0]["phone"] == "+15552222222"
    assert "+15551111111" in get_completed_phones(fp)

    reset_progress(fp)
    assert filter_contacts(contacts, fp, resume=True) == contacts


def test_resume_holds_unknown_calls_and_deduplicates(tmp_path, monkeypatch):
    from src import batch_progress as progress

    monkeypatch.setattr(progress, "PROGRESS_FILE", tmp_path / "batch.json")
    contacts = progress.unique_contacts([
        {"phone": "+15551111111"}, {"phone": "(555) 111-1111"},
        {"phone": "+15552222222"}, {"phone": "+15553333333"},
    ])
    assert len(contacts) == 3
    progress.mark_dialing("batch", contacts[0]["phone"])
    progress.mark_dialing("batch", contacts[1]["phone"])
    progress.mark_completed("batch", contacts[1]["phone"], 1)
    assert progress.filter_contacts(contacts, "batch", resume=True) == contacts[2:]
    assert progress.filter_contacts(contacts, "batch", resume=False) == contacts[1:]


def test_exclusive_batch_lock_and_progress_snapshot(tmp_path, monkeypatch):
    import pytest
    from src import batch_progress as progress

    monkeypatch.setattr(progress, "PROGRESS_FILE", tmp_path / "batch.json")
    monkeypatch.setattr(progress, "LINE_STATUS", tmp_path / "lines.json")
    with progress.live_batch_lock():
        with pytest.raises(RuntimeError, match="lock batch"):
            with progress.live_batch_lock():
                pass
    with progress.live_batch_lock():
        progress.publish_lines([{"profile": "p1", "remaining": 3}])
    assert progress.read_lines()["lines"] == [{"profile": "p1", "remaining": 3}]
