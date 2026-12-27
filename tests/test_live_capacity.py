import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from src.live_capacity import CapacityHold, LiveCapacity
from src.parallel_dialer import ParallelDialer, ParallelSlotConfig


class Host:
    now = 0
    cpu = 25
    free = 4096

    def control(self, count=5):
        return LiveCapacity(count, sample=lambda: (self.cpu, self.free), clock=lambda: self.now, sleep=self.wait)

    def wait(self, delay):
        self.now += delay


def test_ramp_slowdown_pause_and_recovery():
    host = Host()
    gate = host.control()
    assert gate.reserve(0)
    assert not gate.reserve(1)
    host.wait(1)
    assert gate.reserve(1)
    host.wait(1)
    assert not gate.reserve(2)
    host.wait(8)
    assert gate.reserve(2)
    host.cpu = 95
    host.wait(1)
    with pytest.raises(CapacityHold):
        gate.before_dial()
    assert gate.snapshot()["limit"] == 0
    assert gate.snapshot()["open"] == 3
    gate.release(1)
    gate.release(2)
    host.cpu = 82
    host.wait(1)
    with pytest.raises(CapacityHold):
        gate.before_dial()
    host.cpu = 30
    host.wait(1)
    gate.before_dial()
    assert gate.snapshot()["limit"] == 1
    host.free = 900
    host.wait(1)
    with pytest.raises(CapacityHold):
        gate.before_dial()


def test_launch_reserves_memory_and_dial_starts_are_spaced():
    host = Host()
    gate = host.control()
    host.free = 1300
    assert not gate.reserve(0)
    host.free = 4096
    host.wait(1)
    assert gate.reserve(0)
    gate.before_dial()
    gate.before_dial()
    assert host.now == 2
    host.cpu = 75
    host.wait(1)
    gate.before_dial()
    gate.before_dial()
    assert host.now == 5


@pytest.mark.parametrize("divide", [False, True])
def test_pre_dial_overload_retains_work_and_cleans_up(divide):
    host = Host()
    gate = host.control(1)
    opened, closed, history = [], [], []

    def open_context(slot):
        host.wait(2)
        opened.append(slot)
        return slot

    def process(slot, ctx, index, item):
        if len(opened) == 1:
            host.wait(2)
            raise CapacityHold()
        gate.before_dial()
        return item

    slots = [ParallelSlotConfig(0, "profile", "out", "in")]
    result = ParallelDialer(slots).run(
        [(1, "one"), (2, "two")], capacity=gate, divide_contacts=divide,
        context_factory=open_context, context_close=lambda slot, ctx: closed.append(slot),
        process_item=process, on_progress=history.append,
    )
    assert result == ["one", "two"]
    assert opened == closed and len(opened) == 2
    assert history[-1][0]["capacity"]["open"] == 0
    assert history[-1][0]["assigned"] == history[-1][0]["completed"] == 2
    assert history[-1][0]["review"] == 0


def test_piper_reuses_one_render_without_sharing_playback_buffers(monkeypatch):
    from src import realtime_tts as tts

    calls = []
    release = threading.Event()

    def render(text, voice, **kwargs):
        calls.append(text)
        release.wait(2)
        return np.ones(100, np.float32), 16000

    monkeypatch.setattr(tts, "_render_piper_phrase", render)
    voice = object()
    cache = tts._shared_phrase_cache(voice, 1, .5, .9)
    assert cache is tts._shared_phrase_cache(voice, 1, .5, .9)
    assert cache is not tts._shared_phrase_cache(voice, 1.1, .5, .9)
    assert cache is not tts._shared_phrase_cache(object(), 1, .5, .9)
    with ThreadPoolExecutor(max_workers=6) as pool:
        requests = [pool.submit(cache.render, "Welcome.") for _ in range(6)]
        release.set()
        results = [future.result()[0] for future in requests]
    results[0][:] = 0
    assert all(result.all() for result in results[1:])
    assert cache.render("Welcome.")[0].all()
    assert calls == ["Welcome."]


def test_prompt_warmup_once_per_prefix(monkeypatch):
    from src import llm_queue

    calls = []
    monkeypatch.delenv("LLAMA_SERVER_URL", raising=False)
    monkeypatch.setattr(llm_queue, "_warmed_prefix", None)
    monkeypatch.setattr(llm_queue, "_generate", lambda *args: calls.append(args))
    for text in ("Orders\nCallback: 1", "Orders\nCallback: 2", "Support\nCallback: 3"):
        llm_queue.warm_live_prompt(text)
    assert len(calls) == 2


def test_local_generation_stops_at_deadline_and_releases_stream(monkeypatch):
    from types import SimpleNamespace
    from src import local_llm

    closed = []

    def generate(**kwargs):
        assert kwargs["stream"]
        try:
            for part in ("First", " second"):
                yield {"choices": [{"delta": {"content": part}}]}
        finally:
            closed.append(True)

    monkeypatch.setattr(local_llm, "get_llama", lambda: SimpleNamespace(create_chat_completion=generate))
    with pytest.raises(TimeoutError):
        local_llm.complete_local([], deadline=0)
    assert local_llm.complete_local([], deadline=float("inf")) == "First second"
    assert closed == [True, True]


def test_cache_render_failure_does_not_poison_next_call(monkeypatch):
    from src import realtime_tts as tts

    cache = tts._shared_phrase_cache(object(), 1, 0.5, 1)
    answers = iter([None, (np.ones(8, dtype=np.float32), 16000)])

    def render(*args, **kwargs):
        result = next(answers)
        if not result:
            raise RuntimeError("voice unavailable")
        return result

    monkeypatch.setattr(tts, "_render_piper_phrase", render)
    with pytest.raises(RuntimeError, match="unavailable"):
        cache.render("Hello")
    assert cache.render("Hello")[1] == 16000


def test_busy_model_pauses_new_dials_even_on_a_quiet_host():
    host = Host()
    busy = False
    gate = LiveCapacity(3, local_model=True, sample=lambda: (15, 4096), clock=lambda: host.now,
                        sleep=host.wait, model_pressure=lambda: busy)
    assert gate.reserve(0)
    gate.before_dial()
    gate.before_dial()
    assert host.now == 2
    host.wait(1)
    busy = True
    with pytest.raises(CapacityHold):
        gate.before_dial()
    assert gate.snapshot()["model_busy"]
    assert not gate.reserve(1)
    busy = False
    host.wait(15)
    gate.before_dial()
    assert not gate.snapshot()["model_busy"]


def test_live_model_signal_expires(monkeypatch):
    from src import llm_queue

    host = Host()
    monkeypatch.setattr(llm_queue, "_busy_until", 0)
    monkeypatch.setattr(llm_queue, "time", type("Clock", (), {"monotonic": lambda: host.now}))
    llm_queue._note_pressure()
    assert llm_queue.model_under_pressure()
    host.wait(15)
    assert not llm_queue.model_under_pressure()
