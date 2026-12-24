"""
Continuous audio capture for prospect speech detection.

Two capture modes:
  'default'  — WASAPI loopback on the system default speaker via soundcard.
               Captures everything Chrome plays, including the prospect's voice.
               Requires: pip install soundcard

  <name>     — sounddevice InputStream on the first input device whose name
               contains <name>.  Use with a second VB-CABLE: set Chrome's
               speaker to "CABLE B Input" and set capture_device="CABLE B Output".

Usage:
    cap = AudioCapture("default")   # or AudioCapture("CABLE B Output")
    cap.start()
    while True:
        frame = cap.read(timeout=0.1)   # numpy float32 mono, length = frame_size
        if frame is not None:
            process(frame)
    cap.stop()
"""

from __future__ import annotations

import logging
import queue
import subprocess
import sys
import threading
import warnings
from collections import deque
from typing import Optional

import numpy as np

logger = logging.getLogger("GoogleVoiceAgent")

_SAMPLERATE = 16000   # Whisper-native; also VAD-compatible
_FRAME_MS   = 30      # 30 ms per frame

_LOOPBACK_ALIASES = frozenset({
    "default", "loopback", "speaker", "speakers", "default loopback",
})


def is_speaker_loopback(device_hint: str) -> bool:
    return device_hint.strip().casefold() in _LOOPBACK_ALIASES


def _initialize_com_for_capture_thread() -> bool:
    """Initialize COM inside the worker that opens Windows WASAPI devices."""
    if sys.platform != "win32":
        return False
    import ctypes

    # COINIT_MULTITHREADED is appropriate for a background capture worker.
    result = int(ctypes.windll.ole32.CoInitializeEx(None, 0))
    unsigned = result & 0xFFFFFFFF
    if unsigned in (0, 1):  # S_OK or S_FALSE
        return True
    if unsigned == 0x80010106:  # RPC_E_CHANGED_MODE: COM was already initialized
        return False
    raise OSError(unsigned, f"CoInitializeEx failed with HRESULT 0x{unsigned:08X}")


def _uninitialize_com_for_capture_thread(initialized: bool) -> None:
    if not initialized or sys.platform != "win32":
        return
    import ctypes

    ctypes.windll.ole32.CoUninitialize()


class AudioCapture:
    def __init__(
        self,
        device_name_hint: str = "default",
        samplerate: int = _SAMPLERATE,
        frame_ms: int = _FRAME_MS,
        browser_audio=None,
    ):
        self.device_name_hint = device_name_hint
        self.samplerate = samplerate
        self.frame_ms = frame_ms
        self.frame_size = int(samplerate * frame_ms / 1000)
        self._browser_audio = browser_audio

        self._q: queue.Queue[np.ndarray] = queue.Queue(maxsize=1000)
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._process: subprocess.Popen | None = None
        self._error: Optional[Exception] = None
        self.capture_mode = ""
        self.selected_device_name = ""
        self.selected_device_index: Optional[int] = None
        self.selected_endpoint_id = ""

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        self._stop.clear()
        self._ready.clear()
        self._error = None
        if is_speaker_loopback(self.device_name_hint):
            # soundcard initializes its module-level COM helper at import time.
            # Load it on the caller thread first; the capture worker performs its
            # own balanced COM initialization in _run().
            try:
                import soundcard  # noqa: F401
            except ImportError:
                pass
        self._thread = threading.Thread(
            target=self._run, name="AudioCapture", daemon=True
        )
        self._thread.start()
        logger.info(
            "AudioCapture started (device='%s', rate=%d Hz, frame=%d ms)",
            self.device_name_hint, self.samplerate, self.frame_ms,
        )

    def stop(self) -> None:
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()
        if self._thread:
            self._thread.join(timeout=3.0)
        logger.debug("AudioCapture stopped")

    def read(self, timeout: float = 0.1) -> Optional[np.ndarray]:
        """Return next audio frame or None if no data within timeout."""
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def wait_ready(self, timeout: float = 5.0) -> bool:
        return self._ready.wait(timeout) and self._error is None

    @property
    def last_error(self) -> Optional[Exception]:
        return self._error

    # ------------------------------------------------------------------ #
    # Internal
    # ------------------------------------------------------------------ #

    def _put(self, frame: np.ndarray) -> None:
        """Non-blocking enqueue; drops frame if queue is full."""
        if not self._q.full():
            self._q.put(frame)
        self._ready.set()

    def _run(self) -> None:
        com_initialized = False
        try:
            hint = (self.device_name_hint or "").lower()
            if self._browser_audio is not None:
                if self.samplerate != _SAMPLERATE or not self._browser_audio.eval("window.__voxyrnAudio?.ready()"):
                    raise RuntimeError("Chrome caller audio is unavailable")
                self.capture_mode = "browser_webrtc"
                self.selected_device_name = self._browser_audio.profile
                for frame in self._browser_audio.capture_frames(self.frame_size, self._stop):
                    self._put(frame)
                return
            if hint.startswith("process:"):
                self._run_process_loopback(int(hint.removeprefix("process:")))
                return
            if sys.platform.startswith("linux") and (
                hint.startswith("voxyrn_") or hint.endswith(".monitor")
            ):
                from src.linux_audio import CAPTURE_MONITOR, capture_pulse_monitor

                source = self.device_name_hint
                if hint.startswith("voxyrn_") and not hint.endswith(".monitor"):
                    source = CAPTURE_MONITOR
                self.capture_mode = "pulse_monitor"
                self.selected_device_name = source
                logger.info("AudioCapture using Pulse monitor %s", source)
                capture_pulse_monitor(
                    source,
                    self.samplerate,
                    self.frame_size,
                    self._stop,
                    self._put,
                )
                return
            com_initialized = _initialize_com_for_capture_thread()
            if is_speaker_loopback(self.device_name_hint):
                self._run_soundcard_loopback()
            else:
                self._run_sounddevice()
        except Exception as exc:
            self._error = exc
            self._ready.set()
            logger.error("AudioCapture thread error: %s", exc)
        finally:
            _uninitialize_com_for_capture_thread(com_initialized)

    def _run_process_loopback(self, pid: int) -> None:
        from src.windows_process_audio import process_loopback_executable

        if pid <= 0 or self.samplerate != 16000:
            raise RuntimeError("Windows process loopback requires a real process ID and 16 kHz audio")
        executable = process_loopback_executable()
        process = subprocess.Popen(
            [str(executable), str(pid)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self._process = process
        try:
            if self._stop.is_set():
                return
            if process.stdout.read(1) != b"\x01":
                if self._stop.is_set():
                    return
                detail = process.stderr.read().decode(errors="replace").strip()
                raise RuntimeError(f"Process loopback for PID {pid} could not start: {detail}")
            self.capture_mode = "wasapi_process_loopback"
            self.selected_device_name = f"Windows process {pid}"
            self._ready.set()
            while not self._stop.is_set():
                data = process.stdout.read(self.frame_size * 2)
                if len(data) != self.frame_size * 2:
                    if not self._stop.is_set():
                        raise RuntimeError(f"Process loopback for PID {pid} stopped delivering frames")
                    return
                self._put(np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=3)
            process.stdout.close()
            process.stderr.close()
            self._process = None

    def _run_soundcard_loopback(self) -> None:
        """WASAPI loopback on the system default speaker."""
        try:
            import soundcard as sc
        except ImportError:
            raise RuntimeError(
                "soundcard not installed. Run: pip install soundcard\n"
                "Or set capture_device to a named input device instead of 'default'."
            )

        speaker = sc.default_speaker()
        mic = next(
            (row for row in sc.all_microphones(include_loopback=True)
             if row.isloopback and row.id == speaker.id),
            None,
        )
        if mic is None:
            raise RuntimeError(
                f"No WASAPI loopback endpoint for the default speaker {speaker.name!r} ({speaker.id})"
            )

        logger.info(
            "Selected capture device for CAPTURE_DEVICE='%s': WASAPI loopback of '%s'",
            self.device_name_hint,
            speaker.name,
        )
        if "cable input" in str(speaker.name).lower():
            logger.warning(
                "CAPTURE_DEVICE=default is loopbacking '%s'. This records whatever is "
                "played to the TTS cable, so STT may hear Tony or silence instead of the prospect. "
                "For single-cable routing, keep Windows/Chrome speaker on real speakers; "
                "for cleaner routing use a second cable and set CAPTURE_DEVICE to that cable output.",
                speaker.name,
            )

        with mic.recorder(samplerate=self.samplerate) as recorder:
            self.capture_mode = "wasapi_speaker_loopback"
            self.selected_device_name = speaker.name
            self.selected_endpoint_id = speaker.id
            self._ready.set()
            while not self._stop.is_set():
                with warnings.catch_warnings():
                    warnings.filterwarnings(
                        "ignore",
                        message="data discontinuity in recording",
                    )
                    data = recorder.record(numframes=self.frame_size)
                if data.ndim > 1:
                    data = data.mean(axis=1)         # stereo → mono
                self._put(data.astype(np.float32))

    def _run_sounddevice(self) -> None:
        """Capture from a named input device via sounddevice InputStream."""
        try:
            import sounddevice as sd
        except ImportError:
            raise RuntimeError("sounddevice not installed. Run: pip install sounddevice")

        from src.voice_playback import describe_audio_device, list_audio_devices

        device_idx: Optional[int] = None
        for d in list_audio_devices():
            if (
                self.device_name_hint.lower() in d["name"].lower()
                and d["max_input_channels"] > 0
            ):
                device_idx = d["index"]
                logger.info(
                    "Selected capture device for CAPTURE_DEVICE='%s': %s",
                    self.device_name_hint,
                    describe_audio_device(device_idx),
                )
                break

        if device_idx is None:
            raise RuntimeError(
                f"Capture device '{self.device_name_hint}' not found as an input device. "
                "Run: python -m src.audio_diagnostics"
            )

        def _cb(indata: np.ndarray, frames: int, time_info, status) -> None:
            if status:
                logger.debug("AudioCapture status: %s", status)
            self._put(indata[:, 0].copy().astype(np.float32))

        with sd.InputStream(
            device=device_idx,
            samplerate=self.samplerate,
            channels=1,
            dtype="float32",
            blocksize=self.frame_size,
            callback=_cb,
        ):
            self.capture_mode = "named_input"
            self.selected_device_index = device_idx
            self.selected_device_name = str(sd.query_devices(device_idx)["name"])
            self._ready.set()
            self._stop.wait()


class CallAnswerAudio:
    """Feed the dialer caller audio while Google Voice is still showing call controls."""

    def __init__(self, capture_hint: str, *, capture_factory=AudioCapture):
        self._capture = capture_factory(device_name_hint=capture_hint)
        self._prefix: deque[np.ndarray] = deque(maxlen=100)
        self._preroll: deque[np.ndarray] = deque(maxlen=5)
        self._voice_frames = 0
        self._answered = False
        self.ringback_heard = False

    def __enter__(self) -> CallAnswerAudio:
        self._capture.start()
        if not self._capture.wait_ready(timeout=5.0):
            self._capture.stop()
            raise RuntimeError(f"Caller audio unavailable during dialing: {self._capture.last_error}")
        return self

    def __exit__(self, *exc) -> None:
        self._capture.stop()

    def answered(self) -> bool:
        from src.rust_core import is_ringback_frame

        while (frame := self._capture.read(timeout=0)) is not None:
            if is_ringback_frame(frame):
                self.ringback_heard = True
                self._voice_frames = 0
                if not self._answered:
                    self._preroll.clear()
                continue
            if self._answered:
                self._prefix.append(frame)
                continue
            self._preroll.append(frame)
            if np.sqrt(np.mean(frame ** 2)) >= 0.010:
                self._voice_frames += 1
            else:
                self._voice_frames = 0
            if self._voice_frames >= 4:
                self._answered = True
                self._prefix.extend(self._preroll)
        return self._answered

    def initial_frames(self) -> tuple[np.ndarray, ...]:
        self.answered()
        return tuple(self._prefix)
