"""Fixed-slot contact queue for parallel Google Voice calling."""
from __future__ import annotations

from collections import deque
import logging
import random
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from src.system_profile import effective_requested_slots
from src.live_capacity import CapacityHold, LiveCapacity


@dataclass(frozen=True)
class ParallelSlotConfig:
    slot_id: int
    profile_name: str
    loopback_device: str
    capture_device: str
    account_id: str = ""
    account_email: str = ""
    pulse_sink: str = ""
    pulse_source: str = ""


def build_parallel_slots(
    *,
    requested: int,
    max_concurrent_dials: int,
    force_requested_slots: bool,
    primary_profile: str,
    primary_loopback: str,
    primary_capture: str,
    parallel_profiles: list[dict[str, Any]] | None,
    allow_shared_audio_routes: bool = False,
) -> list[ParallelSlotConfig]:
    """Validate profile/audio isolation and return the effective worker slots."""
    capped = min(max(1, int(requested or 1)), max(1, int(max_concurrent_dials or 1)))
    effective = effective_requested_slots(
        capped,
        force_requested_slots=bool(force_requested_slots),
    )
    if effective == 1:
        return [ParallelSlotConfig(0, primary_profile, primary_loopback, primary_capture)]

    entries = list(parallel_profiles or [])
    if len(entries) < effective:
        raise ValueError(
            f"Parallel calling requested {effective} slots but parallel_profiles has "
            f"only {len(entries)} entries. Configure one Chrome profile and isolated "
            "loopback/capture route per slot."
        )

    slots: list[ParallelSlotConfig] = []
    for index, entry in enumerate(entries[:effective]):
        profile = str(entry.get("profile_name") or "").strip()
        loopback = str(entry.get("loopback_device") or "").strip()
        capture = str(entry.get("capture_device") or "").strip()
        if not profile or not loopback or not capture:
            raise ValueError(
                f"parallel_profiles[{index}] must define profile_name, "
                "loopback_device, and capture_device."
            )
        slots.append(ParallelSlotConfig(
            index, profile, loopback, capture,
            str(entry.get("account_id") or ""),
            str(entry.get("account_email") or ""),
            str(entry.get("pulse_sink") or ""),
            str(entry.get("pulse_source") or ""),
        ))

    profiles = [slot.profile_name.casefold() for slot in slots]
    if len(profiles) != len(set(profiles)):
        raise ValueError("Parallel slots must use distinct Chrome profile names.")

    routes = [
        {slot.loopback_device.casefold(), slot.capture_device.casefold(),
         slot.pulse_sink.strip().casefold(), slot.pulse_source.strip().casefold()} - {""}
        for slot in slots
    ]
    if not allow_shared_audio_routes and any(
        route & earlier for i, route in enumerate(routes) for earlier in routes[:i]
    ):
        raise ValueError(
            "Parallel AI calls must use distinct loopback/capture routes. "
            "Set allow_shared_audio_routes only for an explicitly controlled test."
        )
    return slots


class BeforeDialError(RuntimeError):
    """The browser has definitely not attempted this contact yet."""


class ParallelDialer:
    """Run one persistent worker per slot with shared or preassigned contacts."""

    def __init__(
        self,
        slots: list[ParallelSlotConfig],
        *,
        cooldown_min: float = 0.0,
        cooldown_max: float = 0.0,
        restart_limit: int = 0,
    ) -> None:
        if not slots:
            raise ValueError("At least one parallel dialer slot is required.")
        self.slots = list(slots)
        self.cooldown_min = max(0.0, float(cooldown_min))
        self.cooldown_max = max(self.cooldown_min, float(cooldown_max))
        self.restart_limit = max(0, int(restart_limit))

    def run(
        self,
        items: Iterable[tuple[int, Any]],
        *,
        divide_contacts: bool = False,
        capacity: LiveCapacity | None = None,
        on_progress: Callable[[list[dict]], None] | None = None,
        context_factory: Callable[[ParallelSlotConfig], Any],
        process_item: Callable[[ParallelSlotConfig, Any, int, Any], Any],
        context_close: Callable[[ParallelSlotConfig, Any], None],
    ) -> list[Any]:
        count = len(self.slots)
        queues = [deque() for _ in range(count if divide_contacts else 1)]
        for position, entry in enumerate(items):
            queues[position % len(queues)].append(entry)
        rows = [
            dict(profile=slot.profile_name, assigned=len(queues[i]) if divide_contacts else 0,
                 completed=0, review=0, state="waiting")
            for i, slot in enumerate(self.slots)
        ]
        pending = sum(map(len, queues))
        active = set(range(count))
        changed = threading.Condition()
        results = []
        errors = []
        log = logging.getLogger("GoogleVoiceAgent")

        def publish():
            if on_progress:
                try:
                    status = capacity.snapshot() if capacity else None
                    on_progress([dict(row, capacity=status, remaining=row["assigned"] - row["completed"] - row["review"])
                                 for row in rows])
                except Exception as exc:
                    log.warning("Could not publish line counts: %s", exc)

        def retire(i, exc):
            # Called under the condition lock. Waiting lines stay available for failover.
            active.remove(i)
            rows[i]["state"] = "failed"
            log.error("Line %s failed: %s", rows[i]["profile"], exc)
            if divide_contacts and active:
                while queues[i]:
                    target = min(active, key=lambda j: (len(queues[j]), j))
                    queues[target].append(queues[i].popleft())
                    rows[i]["assigned"] -= 1
                    rows[target]["assigned"] += 1
            if not active and pending:
                errors.append(exc)
            publish()
            changed.notify_all()

        unopened = object()

        def worker(i):
            nonlocal pending
            slot, row = self.slots[i], rows[i]
            work = queues[i if divide_contacts else 0]
            context = unopened
            retries = 0
            ready_at = 0.0

            def close():
                nonlocal context
                try:
                    if context is not unopened:
                        context_close(slot, context)
                except Exception as exc:
                    with changed:
                        errors.append(exc)
                finally:
                    context = unopened
                    if capacity:
                        capacity.release(i)

            try:
                while True:
                    if capacity and context is not unopened and not work:
                        close()
                    with changed:
                        changed.wait_for(lambda: not pending or bool(work))
                        if not pending:
                            row["state"] = "finished"
                            publish()
                            return
                        if context is not unopened:
                            index, item = work.popleft()
                            if not divide_contacts:
                                row["assigned"] += 1
                            row["state"] = "working"
                        else:
                            if capacity and not capacity.reserve(i):
                                row["state"] = "waiting for capacity"
                                publish()
                                changed.wait(timeout=1)
                                continue
                            row["state"] = "starting"
                        publish()
                    if context is unopened:
                        try:
                            context = context_factory(slot)
                        except (Exception, SystemExit) as exc:
                            close()
                            retries += 1
                            if retries > self.restart_limit:
                                with changed:
                                    retire(i, exc)
                                return
                            time.sleep(min(2 * retries, 8))
                        continue
                    try:
                        delay = ready_at - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)
                        result = process_item(slot, context, index, item)
                    except CapacityHold:
                        close()
                        with changed:
                            work.appendleft((index, item))
                            if not divide_contacts:
                                row["assigned"] -= 1
                            row["state"] = "waiting for capacity"
                            publish()
                            changed.notify_all()
                        continue
                    except BeforeDialError as exc:
                        with changed:
                            work.appendleft((index, item))
                            if not divide_contacts:
                                row["assigned"] -= 1
                            retire(i, exc)
                        return
                    except (Exception, SystemExit) as exc:
                        # Unknown dial outcome. Never transfer or immediately retry this number.
                        with changed:
                            row["review"] += 1
                            pending -= 1
                            errors.append(exc)
                            retire(i, exc)
                        return
                    with changed:
                        results.append(result)
                        pending -= 1
                        row["completed"] += 1
                        row["state"] = "waiting"
                        publish()
                        changed.notify_all()
                    ready_at = time.monotonic() + random.uniform(self.cooldown_min, self.cooldown_max)
            finally:
                close()

        publish()
        threads = [threading.Thread(target=worker, args=(i,), daemon=True,
                                    name=f"DialSlot-{slot.slot_id + 1}")
                   for i, slot in enumerate(self.slots)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if capacity:
            publish()
        if errors:
            raise RuntimeError(f"Parallel dialer worker failed: {errors[0]}") from errors[0]
        return results
