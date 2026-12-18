import sounddevice as sd
import soundfile as sf
import numpy as np
from pathlib import Path

wav = Path(r"C:\Users\Administrator\Desktop\voxyrn\audio\voice_preview\route_tests\opener.wav")
data, rate = sf.read(str(wav), dtype="float32")
if data.ndim > 1:
    data = data.mean(axis=1)

# Prefer CABLE Input / CABLE In
devices = sd.query_devices()
idx = None
for i, d in enumerate(devices):
    name = d["name"].lower()
    if d["max_output_channels"] > 0 and ("cable in" in name or "cable input" in name or ("virtual cable" in name and "speakers" in name)):
        idx = i
        print("chosen", i, d["name"])
        break
if idx is None:
    for i, d in enumerate(devices):
        if d["max_output_channels"] > 0 and "cable" in d["name"].lower():
            idx = i
            print("fallback", i, d["name"])
            break
assert idx is not None, "no cable output device"

# Record from CABLE Output while playing
cap_idx = None
for i, d in enumerate(devices):
    if d["max_input_channels"] > 0 and "cable output" in d["name"].lower() and "point" not in d["name"].lower():
        cap_idx = i
        print("capture", i, d["name"])
        break

duration = len(data) / rate
rec = None
if cap_idx is not None:
    # play and record simultaneously
    with sd.Stream(device=(cap_idx, idx), samplerate=rate, channels=1, dtype="float32") as stream:
        # pad
        out = data.reshape(-1, 1)
        frames = out.shape[0]
        recorded = []
        pos = 0
        block = 2048
        while pos < frames:
            chunk = out[pos:pos+block]
            if len(chunk) < block:
                chunk = np.pad(chunk, ((0, block-len(chunk)), (0, 0)))
            indata, overflow = stream.read(block)
            stream.write(chunk)
            recorded.append(indata.copy())
            pos += block
        rec = np.concatenate(recorded, axis=0).reshape(-1)
else:
    sd.play(data, rate, device=idx, blocking=True)

out_path = Path(r"C:\Users\Administrator\Desktop\voxyrn\audio\voice_preview\route_tests\loopback_capture.wav")
if rec is not None:
    # trim to similar length
    n = min(len(rec), len(data))
    peak = float(np.max(np.abs(rec[:n]))) if n else 0.0
    sf.write(str(out_path), rec[:n], rate)
    print(f"LOOP_OK peak={peak:.4f} wrote={out_path}")
    if peak < 0.001:
        raise SystemExit("LOOP_WEAK: almost silent capture")
else:
    print("PLAY_OK no capture device paired")
