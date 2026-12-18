"""Set a single Voicemeeter input strip to its assigned output bus."""
from __future__ import annotations

import ctypes
from pathlib import Path
import time

_INSTALL_FOLDERS = (
    Path(r"C:\Program Files (x86)\VB\Voicemeeter"),
    Path(r"C:\Program Files\VB\Voicemeeter"),
)
_EDITIONS = {
    1: ("voicemeeter_x64.exe", ("A1", "B1"), 3, ("A1", "B1")),
    2: ("voicemeeterpro_x64.exe", ("A1", "A2", "A3", "B1", "B2"), 5, ("A1", "A2", "A3", "B1", "B2")),
    3: ("voicemeeter8x64.exe", ("A1", "A2", "A3", "A4", "A5", "B1", "B2", "B3"), 8,
        ("A1", "A2", "A3", "A4", "A5", "B1", "B2", "B3")),
}


def route_line(strip: int, bus: str) -> None:
    dll_path = next((folder / "VoicemeeterRemote64.dll" for folder in _INSTALL_FOLDERS
                     if (folder / "VoicemeeterRemote64.dll").is_file()), None)
    if dll_path is None:
        raise RuntimeError("Voicemeeter Remote DLL is missing")
    remote = ctypes.WinDLL(str(dll_path))
    get_type = remote.VBVMR_GetVoicemeeterType
    get_type.argtypes = [ctypes.POINTER(ctypes.c_long)]
    get_type.restype = ctypes.c_long
    set_float = remote.VBVMR_SetParameterFloat
    set_float.argtypes = [ctypes.c_char_p, ctypes.c_float]
    set_float.restype = ctypes.c_long

    result = remote.VBVMR_Login()
    if result < 0:
        raise RuntimeError(f"Voicemeeter Remote login failed ({result})")
    try:
        if result == 1:
            preferred = next((edition for edition in (3, 2, 1)
                              if (dll_path.parent / _EDITIONS[edition][0]).is_file()), None)
            if preferred is None or remote.VBVMR_RunVoicemeeter(preferred + 3) != 0:
                raise RuntimeError("Voicemeeter could not start")
        running = ctypes.c_long()
        for _ in range(20):
            remote.VBVMR_IsParametersDirty()
            if get_type(ctypes.byref(running)) == 0 and running.value in _EDITIONS:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("Voicemeeter did not become ready")
        _, outputs, strips, bus_order = _EDITIONS[running.value]
        if strip >= strips or bus not in outputs:
            raise RuntimeError(f"The running Voicemeeter edition does not expose strip {strip} or bus {bus}")

        def put(parameter: str, value: float) -> None:
            result = set_float(parameter.encode("ascii"), value)
            if result != 0:
                raise RuntimeError(f"Voicemeeter rejected {parameter} ({result})")

        for target in outputs:
            put(f"Strip[{strip}].{target}", float(target == bus))
        put(f"Strip[{strip}].Gain", 0)
        put(f"Strip[{strip}].Mute", 0)
        index = bus_order.index(bus)
        put(f"Bus[{index}].Gain", 0)
        put(f"Bus[{index}].Mute", 0)
    finally:
        remote.VBVMR_Logout()
