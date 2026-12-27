"""One shared local model for every agent.

Replies wait on a semaphore (LLM_PARALLEL, default 1) so agents do not each
load a GGUF. If LLAMA_SERVER_URL is set, the queue talks to a llama.cpp
server started with --parallel equal to LLM_PARALLEL. Otherwise the
in-process llama-cpp model is used, still one loaded copy.
"""
from __future__ import annotations

import os
from concurrent.futures import Future
import threading
import time
from typing import Any

_SEMAPHORE: threading.Semaphore | None = None
_SEM_SIZE = 0
_SEM_LOCK = threading.Lock()
_busy_until = 0.0


def model_under_pressure():
    return time.monotonic() < _busy_until


def _note_pressure():
    global _busy_until
    with _SEM_LOCK:
        _busy_until = time.monotonic() + 15


def parallel_slots() -> int:
    if not os.getenv("LLAMA_SERVER_URL", "").strip():
        return 1  # A single in-process llama.cpp context cannot run concurrent prompts.
    raw = os.getenv("LLM_PARALLEL", "1").strip() or "1"
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def _semaphore() -> threading.Semaphore:
    global _SEMAPHORE, _SEM_SIZE
    size = parallel_slots()
    with _SEM_LOCK:
        if _SEMAPHORE is None or _SEM_SIZE != size:
            _SEMAPHORE = threading.Semaphore(size)
            _SEM_SIZE = size
        return _SEMAPHORE


_warmed_prefix = None


def warm_live_prompt(system: str):
    """Prime the local prefix once per campaign, never queue behind active replies."""
    global _warmed_prefix
    prefix = system.partition("\nCallback:")[0]
    if os.getenv("LLAMA_SERVER_URL", "").strip() or prefix == _warmed_prefix:
        return
    slot = _semaphore()
    if not slot.acquire(blocking=False):
        return
    try:
        if prefix != _warmed_prefix:
            _generate([{"role": "system", "content": system}, {"role": "user", "content": "Hello"}], 1, 0)
            _warmed_prefix = prefix
    finally:
        slot.release()


def complete_live(messages: list, *, max_tokens: int, temperature: float, timeout: float) -> str:
    """Bound queueing and generation together, retaining the slot until decoding stops."""
    deadline = time.monotonic() + timeout
    slot = _semaphore()
    if not slot.acquire(timeout=min(0.25, timeout / 4)):
        _note_pressure()
        raise TimeoutError("Local model busy")
    result = Future()

    def run():
        try:
            result.set_result(_generate(messages, max_tokens, temperature, deadline))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            slot.release()

    try:
        threading.Thread(target=run, name="LiveReply", daemon=True).start()
    except Exception:
        slot.release()
        raise
    try:
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError as exc:
        _note_pressure()
        raise TimeoutError("Local reply missed its deadline") from exc


def complete(messages: list[dict[str, Any]], *, max_tokens: int = 80, temperature: float = 0.7) -> str:
    """Run one chat completion on the shared model. Blocks until a slot is free."""
    with _semaphore():
        return _generate(messages, max_tokens, temperature)


def _generate(messages, max_tokens, temperature, deadline=None):
    url = os.getenv("LLAMA_SERVER_URL", "").strip()
    if url:
        return _complete_server(url, messages, max_tokens=max_tokens, temperature=temperature,
                                timeout=max(0.01, deadline - time.monotonic()) if deadline else 120)
    from src.local_llm import complete_local

    return complete_local(messages, max_tokens=max_tokens, temperature=temperature, deadline=deadline)


def _complete_server(url: str, messages: list, *, max_tokens: int, temperature: float, timeout=120) -> str:
    import httpx

    endpoint = url.rstrip("/") + "/v1/chat/completions"
    response = httpx.post(
        endpoint,
        json={
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        },
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return str(message.get("content") or "").strip()
