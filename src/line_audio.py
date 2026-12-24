"""Fail-closed Windows audio routing for the numbered Google Voice profiles."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import tempfile
from pathlib import Path

from src.paths import runtime_base

MIN_TONE_PEAK = 0.05


def account_route(profile: str) -> dict | None:
    import os
    import sys

    if sys.platform != "win32" or not re.fullmatch(r"gv_\d+", profile, re.IGNORECASE):
        return None
    from src.gv_accounts import load_accounts

    accounts = [account for account in load_accounts() if account["enabled"]]
    route = next((account for account in accounts if account["profile_name"].casefold() == profile.casefold()), None)
    if route is None:
        raise RuntimeError(f"{profile}: no enabled Google Voice account")
    # One-Chrome-at-a-time live runs may share the few hardware-proven cable pairs.
    allow_shared = os.getenv("VOXYRN_SEQUENTIAL_AUDIO", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    for field in ("loopback_device", "capture_device"):
        name = route[field].strip().casefold()
        if not name or name == "default":
            raise RuntimeError(f"{profile}: configure a dedicated {field}")
        if not allow_shared and any(
            account is not route and account[field].strip().casefold() == name for account in accounts
        ):
            raise RuntimeError(f"{profile}: {field} {route[field]!r} is shared")
    endpoint = route["loopback_endpoint_id"].casefold()
    if (
        endpoint
        and not allow_shared
        and any(
            account is not route and account["loopback_endpoint_id"].casefold() == endpoint
            for account in accounts
        )
    ):
        raise RuntimeError(f"{profile}: Windows playback endpoint ID is shared")
    return route


def verify_distinct_mic_routes(routes: list[dict]) -> None:
    """Reject shared outbound routes before attempting a concurrent microphone test."""
    groups: dict[tuple[str, str], list[str]] = {}
    for route in routes:
        profile = route["profile_name"]
        playback = route.get("loopback_endpoint_id") or route.get("loopback_wasapi_name") or route["loopback_device"]
        endpoints = [("playback", playback), ("microphone", route["capture_device"])]
        if route.get("voicemeeter_strip") is not None:
            endpoints.append(("Voicemeeter strip", str(route["voicemeeter_strip"])))
        if route.get("voicemeeter_bus"):
            endpoints.append(("Voicemeeter bus", route["voicemeeter_bus"]))
        for kind, endpoint in endpoints:
            endpoint = endpoint.strip().casefold()
            if not endpoint or endpoint == "default":
                raise RuntimeError(f"{profile} needs an explicit {kind} for audio isolation")
            groups.setdefault((kind, endpoint), []).append(profile)

    conflicts = [f"{kind} shared by {', '.join(profiles)}"
                 for (kind, _), profiles in groups.items() if len(profiles) > 1]
    if conflicts:
        raise RuntimeError("Cannot test isolated lines. " + ". ".join(conflicts))


def _endpoint_id(sounddevice, index: int) -> str:
    """Read the Windows endpoint ID from PortAudio's borrowed IMMDevice."""
    import ctypes as c

    get_device = c.CDLL(sounddevice._libname).PaWasapi_GetIMMDevice
    get_device.argtypes = [c.c_int, c.POINTER(c.c_void_p)]
    get_device.restype = c.c_int
    device = c.c_void_p()
    if get_device(index, c.byref(device)) != 0 or not device.value:
        raise RuntimeError(f"No Windows endpoint ID for WASAPI device {index}")
    vtable = c.cast(device, c.POINTER(c.POINTER(c.c_void_p))).contents
    # IMMDevice::GetId follows the three IUnknown methods, Activate and OpenPropertyStore.
    get_id = c.WINFUNCTYPE(c.c_long, c.c_void_p, c.POINTER(c.c_void_p))(vtable[5])
    value = c.c_void_p()
    if get_id(device, c.byref(value)) != 0 or not value.value:
        raise RuntimeError(f"Could not read Windows endpoint ID for WASAPI device {index}")
    try:
        return c.wstring_at(value)
    finally:
        free = c.windll.ole32.CoTaskMemFree
        free.argtypes = [c.c_void_p]
        free.restype = None
        free(value)


def exact_wasapi_device(sounddevice, name: str, *, capture: bool, endpoint_id: str = "") -> int:
    """Use the full WASAPI endpoint name and reject ambiguous endpoints."""
    channels = "max_input_channels" if capture else "max_output_channels"
    apis = sounddevice.query_hostapis()
    matches = [
        index for index, device in enumerate(sounddevice.query_devices())
        if device[channels] > 0
        and apis[device["hostapi"]]["name"] == "Windows WASAPI"
        and device["name"].strip().casefold() == name.strip().casefold()
    ]
    if endpoint_id:
        matches = [index for index in matches if _endpoint_id(sounddevice, index).casefold() == endpoint_id.casefold()]
    if len(matches) != 1:
        direction = "microphone" if capture else "playback"
        raise RuntimeError(f"Expected one WASAPI {direction} named {name!r}; found {len(matches)}")
    return matches[0]


def playback_index(name: str) -> int:
    import os
    import sounddevice
    from src.gv_accounts import load_accounts

    rows = [
        row for row in load_accounts()
        if row["enabled"] and row["loopback_device"].casefold() == name.casefold()
    ]
    allow_shared = os.getenv("VOXYRN_SEQUENTIAL_AUDIO", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    if len(rows) > 1 and not allow_shared:
        raise RuntimeError(f"Playback endpoint {name!r} is assigned to more than one account")
    row = rows[0] if rows else {}
    return exact_wasapi_device(
        sounddevice, row.get("loopback_wasapi_name") or name, capture=False,
        endpoint_id=row.get("loopback_endpoint_id", ""),
    )


def is_dedicated_playback(name: str) -> bool:
    from src.gv_accounts import load_accounts

    return any(
        re.fullmatch(r"gv_\d+", row["profile_name"], re.IGNORECASE)
        and name.strip().casefold() == row["loopback_device"].strip().casefold()
        for row in load_accounts() if row["enabled"]
    )


def _status_path(profile: str) -> Path:
    return runtime_base() / "logs" / "line_audio" / f"{profile}.json"


def read_status(profile: str) -> dict:
    try:
        result = json.loads(_status_path(profile).read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def save_status(route: dict, **result) -> None:
    path = _status_path(route["profile_name"])
    path.parent.mkdir(parents=True, exist_ok=True)
    names = {
        field: route.get(field) or ""
        for field in ("loopback_device", "capture_device", "loopback_wasapi_name", "loopback_endpoint_id")
    }
    previous = read_status(route["profile_name"])
    if any(previous.get(field) != value for field, value in names.items()):
        previous = {}
    record = dict(previous, **names, **result, checked_at=datetime.now(timezone.utc).isoformat())
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        json.dump(record, file)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def measure_tone(playback: str, microphone: str, *, endpoint_id: str = "") -> float:
    """Measure the amplitude of the injected 997 Hz tone on one input."""
    import numpy as np
    import sounddevice as sd

    output = exact_wasapi_device(sd, playback, capture=False, endpoint_id=endpoint_id)
    capture = exact_wasapi_device(sd, microphone, capture=True)
    out_rate = int(sd.query_devices(output)["default_samplerate"])
    in_rate = int(sd.query_devices(capture)["default_samplerate"])
    frequency = 997
    wave = (0.25 * np.sin(2 * np.pi * frequency * np.arange(out_rate // 2) / out_rate)).astype("float32")
    out_channels = min(2, sd.query_devices(output)["max_output_channels"])
    tone = np.repeat(wave[:, None], out_channels, axis=1)
    frames = []

    def collect(data, count, timing, status):
        frames.append(data[:, 0].copy())

    with sd.InputStream(device=capture, samplerate=in_rate, channels=1, dtype="float32", callback=collect):
        with sd.OutputStream(device=output, samplerate=out_rate, channels=out_channels, dtype="float32") as stream:
            stream.write(tone)
        sd.sleep(250)
    if not frames:
        raise RuntimeError(f"No frames captured on {microphone!r}")
    samples = np.concatenate(frames)
    width = in_rate // 10
    if samples.size < width:
        raise RuntimeError(f"Too few frames captured on {microphone!r}")
    reference = np.exp(-2j * np.pi * frequency * np.arange(width) / in_rate)
    return max(
        float(2 * abs(samples[start:start + width] @ reference) / width)
        for start in range(0, len(samples) - width + 1, width // 2)
    )


def check_tone(route: dict) -> float:
    import os
    import time

    from src.audio_system_helper import session_portaudio_works
    from src.session_audio import current_session_name

    peak = None
    last_exc: Exception | None = None
    try:
        session = current_session_name().casefold()
        allow = os.getenv("VOXYRN_ALLOW_RDP_AUDIO", "").strip().lower() in {"1", "true", "yes", "on"}
        if session.startswith("rdp") and not allow and not session_portaudio_works():
            raise RuntimeError("Use the Windows console session for Chrome audio")
        for attempt in range(1, 4):
            try:
                peak = measure_tone(
                    route.get("loopback_wasapi_name") or route["loopback_device"],
                    route["capture_device"],
                    endpoint_id=route.get("loopback_endpoint_id", ""),
                )
                if not peak >= MIN_TONE_PEAK:
                    raise RuntimeError(f"Tone peak {peak:.4f} is below {MIN_TONE_PEAK:.2f}")
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 3 and any(
                    marker in str(exc)
                    for marker in ("DEVICE_INVALIDATED", "No frames", "-9999", "-9986")
                ):
                    time.sleep(1.5 * attempt)
                    continue
                raise
        if last_exc is not None:
            raise last_exc
    except Exception as exc:
        save_status(route, tone_peak=peak, error=str(exc))
        raise RuntimeError(f"{route['profile_name']}: audio preflight failed: {exc}") from exc
    save_status(route, tone_peak=peak, error="")
    return peak


def configure_mixer(route: dict) -> None:
    strip, bus = route.get("voicemeeter_strip"), route.get("voicemeeter_bus")
    if strip is None and not bus:
        return
    if type(strip) is not int or not 0 <= strip <= 7 or bus not in {
        "A1", "A2", "A3", "A4", "A5", "B1", "B2", "B3",
    }:
        raise RuntimeError("Set both a zero-based Voicemeeter strip and a valid bus")
    from src.voicemeeter_route import route_line

    try:
        route_line(strip, bus)
    except RuntimeError as exc:
        # Potato vs standard editions expose different strip/bus counts; tone check is authoritative.
        import logging

        logging.getLogger("GoogleVoiceAgent").warning(
            "%s: Voicemeeter route skipped: %s", route.get("profile_name"), exc
        )


def set_profile_microphone(route: dict, profile_dir: Path, *, use_windows_default: bool = True) -> None:
    from src.audio_setup import ensure_windows_microphone_privacy, list_audio_endpoints
    from src.audio_setup import patch_chrome_mic_prefs, set_windows_default_device

    label = route["capture_device"].casefold()
    matches = [
        endpoint for endpoint in list_audio_endpoints("Capture")
        if endpoint.state == 1 and label in {
            endpoint.name.casefold(), endpoint.name.split(" | ", 1)[0].casefold(),
            re.sub(r" \| (.+)$", r" (\1)", endpoint.name).casefold(),
        }
    ]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one active Windows microphone named {route['capture_device']!r}")
    ensure_windows_microphone_privacy()
    if use_windows_default:
        set_windows_default_device(matches[0].device_id, label=matches[0].name)
    if not patch_chrome_mic_prefs(profile_dir):
        raise RuntimeError("Could not configure the Chrome microphone permission")


class LineMicMonitor:
    """Measure the actual connected-call mic without playing a probe or storing audio."""

    def __init__(self, route: dict):
        import numpy as np
        import sounddevice as sd

        self.route = route
        self.peak = 0.0
        index = exact_wasapi_device(sd, route["capture_device"], capture=True)
        rate = int(sd.query_devices(index)["default_samplerate"])

        def observe(data, frames, timing, status):
            self.peak = max(self.peak, float(np.max(np.abs(data))))

        self.stream = sd.InputStream(
            device=index, samplerate=rate, channels=1, dtype="float32", callback=observe,
        )
        try:
            self.stream.start()
        except Exception:
            self.stream.close()
            raise

    def close(self) -> None:
        self.stream.close()
        error = "" if self.peak >= MIN_TONE_PEAK else "Connected-call mic peak was below 0.05"
        save_status(self.route, live_mic_peak=self.peak, error=error)


def acquire_line_session():
    """Hold a Windows byte-range lock for the lifetime of the dedicated Chrome."""
    import msvcrt
    import time

    path = runtime_base() / "logs" / "line_audio" / "session.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    last_exc: OSError | None = None
    for attempt in range(1, 4):
        handle = path.open("a+b")
        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return handle
        except OSError as exc:
            last_exc = exc
            handle.close()
            # Stale locks from crashed workers: rewrite the file and retry.
            if attempt < 3:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                time.sleep(0.5 * attempt)
    raise RuntimeError("Another Google Voice line is using the Windows microphone") from last_exc
