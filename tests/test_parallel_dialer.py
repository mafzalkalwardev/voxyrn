from __future__ import annotations

import threading

import pytest

from src.parallel_dialer import ParallelDialer, ParallelSlotConfig, build_parallel_slots


def test_parallel_slots_require_a_profile_and_isolated_audio_per_line(monkeypatch):
    monkeypatch.setattr("src.system_profile.recommended_slots", lambda requested: requested)
    with pytest.raises(ValueError, match="parallel_profiles"):
        build_parallel_slots(
            requested=2,
            max_concurrent_dials=5,
            force_requested_slots=True,
            primary_profile="primary",
            primary_loopback="Cable A Input",
            primary_capture="Cable A Output",
            parallel_profiles=[],
        )

    with pytest.raises(ValueError, match="distinct loopback/capture"):
        build_parallel_slots(
            requested=2,
            max_concurrent_dials=5,
            force_requested_slots=True,
            primary_profile="primary",
            primary_loopback="Cable A Input",
            primary_capture="Cable A Output",
            parallel_profiles=[
                {"profile_name": "p1", "loopback_device": "A", "capture_device": "B"},
                {"profile_name": "p2", "loopback_device": "A", "capture_device": "B"},
            ],
        )


def test_parallel_dialer_uses_fixed_workers_and_processes_each_item_once():
    slots = [
        ParallelSlotConfig(0, "p1", "a-in", "a-out"),
        ParallelSlotConfig(1, "p2", "b-in", "b-out"),
    ]
    seen: list[tuple[int, int]] = []
    lock = threading.Lock()

    def process(slot, context, index, item):
        assert context == slot.profile_name
        with lock:
            seen.append((index, item))
        return item

    results = ParallelDialer(slots).run(
        list(enumerate(range(12), start=1)),
        context_factory=lambda slot: slot.profile_name,
        process_item=process,
        context_close=lambda slot, context: None,
    )

    assert sorted(results) == list(range(12))
    assert sorted(seen) == list(enumerate(range(12), start=1))


@pytest.mark.parametrize("count", [1, 7])
def test_contacts_are_assigned_before_workers_start(count):
    slots = [ParallelSlotConfig(i, str(i), "in", "out") for i in range(3)]
    opened = []
    results = ParallelDialer(slots).run(
        enumerate(range(count), 1),
        divide_contacts=True,
        context_factory=lambda slot: opened.append(slot.slot_id) or slot.slot_id,
        process_item=lambda slot, ctx, index, item: (index, item, ctx),
        context_close=lambda *_: None,
    )
    assert sorted(opened) == list(range(min(count, 3)))
    assert sorted(results) == [(i + 1, i, i % 3) for i in range(count)]


def test_failed_line_transfers_to_idle_worker_and_reports_totals():
    from src.parallel_dialer import BeforeDialError

    slots = [ParallelSlotConfig(i, str(i), "in", "out") for i in range(2)]
    history = []
    other_done = threading.Event()

    def process(slot, context, index, item):
        if slot.slot_id == 0:
            assert other_done.wait(2)
            raise BeforeDialError("lost browser")
        other_done.set()
        return index

    results = ParallelDialer(slots).run(
        enumerate(range(3)), divide_contacts=True, on_progress=history.append,
        context_factory=lambda slot: slot, process_item=process, context_close=lambda *_: None,
    )
    assert sorted(results) == [0, 1, 2]
    assert [row["assigned"] for row in history[0]] == [2, 1]
    assert [row["completed"] for row in history[-1]] == [0, 3]
    assert history[-1][0]["state"] == "failed"
    assert all(row["remaining"] == 0 for row in history[-1])


@pytest.mark.parametrize("divide", [True, False])
def test_unknown_outcome_never_redials_and_remaining_calls_finish(divide):
    slots = [ParallelSlotConfig(i, str(i), "in", "out") for i in range(2)]
    seen = []
    history = []

    def process(slot, context, index, item):
        seen.append(index)
        if index == 0:
            raise RuntimeError("driver failed after dial")
        return index

    with pytest.raises(RuntimeError, match="after dial"):
        ParallelDialer(slots).run(
            enumerate(range(6)), divide_contacts=divide, on_progress=history.append,
            context_factory=lambda slot: slot, process_item=process, context_close=lambda *_: None,
        )
    assert sorted(seen) == list(range(6))
    assert sum(row["review"] for row in history[-1]) == 1
    assert sum(row["completed"] for row in history[-1]) == 5


@pytest.mark.parametrize("shared", ["loopback_device", "capture_device", "pulse_sink", "pulse_source"])
def test_reject_any_shared_audio_endpoint(shared):
    profiles = [dict(profile_name=str(i), loopback_device=f"in{i}", capture_device=f"out{i}")
                for i in range(2)]
    for row in profiles:
        row[shared] = "same"
    with pytest.raises(ValueError, match="distinct loopback"):
        build_parallel_slots(requested=2, max_concurrent_dials=2, force_requested_slots=True,
                             primary_profile="", primary_loopback="", primary_capture="",
                             parallel_profiles=profiles)


def test_unavailable_slot_transfers_even_when_other_slot_has_no_contacts():
    slots = [ParallelSlotConfig(i, str(i), "in", "out") for i in range(2)]

    def launch(slot):
        if slot.slot_id == 0:
            raise RuntimeError("unavailable")
        return slot

    assert ParallelDialer(slots).run(
        [(1, "only")], divide_contacts=True, context_factory=launch,
        process_item=lambda slot, *_: slot.slot_id, context_close=lambda *_: None,
    ) == [1]


def test_eight_profile_batch_uses_isolated_bridges_and_resumes(tmp_path, monkeypatch):
    import itertools
    import logging
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from src import main, batch_progress as progress
    from src.live_capacity import LiveCapacity

    ticks = itertools.count(step=2)
    gate = LiveCapacity(8, sample=lambda: (20, 8192), clock=lambda: next(ticks))
    monkeypatch.setattr("src.live_capacity.LiveCapacity", lambda _, **kwargs: gate)

    monkeypatch.setattr(progress, "PROGRESS_FILE", tmp_path / "progress.json")
    monkeypatch.setattr(progress, "LINE_STATUS", tmp_path / "lines.json")
    monkeypatch.setattr("src.account_pacing.PACER.allow", lambda *_: (True, ""))
    monkeypatch.setattr("src.account_pacing.PACER.mark", lambda *_: None)
    monkeypatch.setattr("src.gv_accounts.callback_number_for_profile", lambda profile: profile)
    monkeypatch.setattr(main, "GroqAgent", MagicMock())
    profiles = [f"gv_{i+1}" for i in range(8)]
    slots = [ParallelSlotConfig(i, name, f"browser:{name}", f"browser:{name}")
             for i, name in enumerate(profiles)]
    contacts = [{"phone": f"+1555555{i:04d}"} for i in range(19)]
    calls = []

    def browser(profile_name, **kwargs):
        instance = MagicMock()
        instance.use_browser_audio = True
        instance.browser_audio.profile = profile_name
        return instance

    def call(contact, index, browser, *args, **kwargs):
        name = profiles[(index - 1) % 8]
        assert kwargs["profile_name"] == browser.browser_audio.profile == name
        assert kwargs["capture_device"] == f"browser:{name}"
        assert kwargs["isolated_diagnostics"]
        kwargs["before_dial"](contact["phone"])
        calls.append(contact["phone"])
        return contact["phone"]

    monkeypatch.setattr(main, "GoogleVoiceBrowser", browser)
    monkeypatch.setattr(main, "_run_call", call)
    holder = []
    main._run_parallel_live_batch(
        args=SimpleNamespace(headless=True, callback_number=""),
        cfg=SimpleNamespace(call_cooldown_seconds=0, divide_contacts=True, chrome_restart_every_n_calls=1,
                            callback_number="", groq_api_key="", llm_backend="local", llm_model_batch="",
                            avoid_gv_page_reload=True),
        slots=slots, contacts=contacts, fingerprint="test", browser_holder=holder,
        call_logger=MagicMock(), logger=logging.getLogger("test"), script_dir=tmp_path,
        voicemail_dir=tmp_path, shared_call_kwargs={}, use_browser_audio=True,
    )
    assert not holder
    assert sorted(calls) == [row["phone"] for row in contacts]
    assert not progress.filter_contacts(contacts, "test", resume=True)
    assert [row["completed"] for row in progress.read_lines()["lines"]] == [3, 3, 3, 2, 2, 2, 2, 2]
