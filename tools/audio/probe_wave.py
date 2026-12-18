import ctypes
import sys

print("waveOut", ctypes.windll.winmm.waveOutGetNumDevs())
print("waveIn", ctypes.windll.winmm.waveInGetNumDevs())
try:
    import sounddevice as sd
    print("portaudio OK")
    for i, d in enumerate(sd.query_devices()):
        print(f"{i}: in={d['max_input_channels']} out={d['max_output_channels']} {d['name']}")
except Exception as e:
    print("portaudio FAIL", type(e).__name__, e)
    sys.exit(1)
