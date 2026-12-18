import ctypes
import sys
from pathlib import Path

out = Path(r"C:\Users\Administrator\Desktop\voxyrn\logs\system_audio_probe.txt")
out.parent.mkdir(parents=True, exist_ok=True)
lines = []
lines.append(f"waveOut {ctypes.windll.winmm.waveOutGetNumDevs()}")
lines.append(f"waveIn {ctypes.windll.winmm.waveInGetNumDevs()}")
try:
    import sounddevice as sd
    lines.append("portaudio OK")
    for i, d in enumerate(sd.query_devices()):
        lines.append(
            f"{i}: in={d['max_input_channels']} out={d['max_output_channels']} {d['name']}"
        )
except Exception as e:
    lines.append(f"portaudio FAIL {type(e).__name__}: {e}")
out.write_text("\n".join(lines) + "\n", encoding="utf-8")
sys.exit(0 if "portaudio OK" in lines[-1] or any(l.startswith("portaudio OK") for l in lines) else 1)
