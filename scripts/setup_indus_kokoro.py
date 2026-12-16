"""Hash Kokoro assets, write INDUS manifest, smoke-test Support af_nicole."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from importlib import reload
from pathlib import Path


def main() -> None:
    root = Path("models/kokoro").resolve()
    files = {}
    for name in ("kokoro-v1.0.onnx", "voices-v1.0.bin"):
        path = root / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        files[name] = digest
        print(f"{name}: {path.stat().st_size} bytes sha256={digest}")

    manifest_dir = Path("data/indus_live").resolve()
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "kokoro": {
            "revision": "v1.0",
            "license": "Apache-2.0",
            "path": ".",
            "files": files,
        }
    }
    (manifest_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("Wrote", manifest_dir / "manifest.json")

    os.environ["INDUS_LIVE_MODELS"] = str(manifest_dir)
    os.environ["INDUS_LIVE_ROOT_KOKORO"] = str(root)

    import src.indus_voice.paths as paths
    import src.indus_voice.runtime as runtime
    import src.indus_voice.service as service

    reload(paths)
    reload(runtime)
    reload(service)

    svc = service.get_voice_service()
    status = svc.status()
    print("kokoroReady=", status["kokoroReady"], "nanoReady=", status["nanoReady"])
    support = next(a for a in status["agents"] if a["agent"] == "support")
    print("support ready=", support["ready"], "missing=", support["missing"])

    result = svc.audition(
        agent="support",
        text=(
            "Hi, this is Ashley with Indus Transports LLC. "
            "Am I speaking with the owner or the dispatcher?"
        ),
        speed=1.10,
        pause_ms=120,
    )
    print("audition ok=", result.ok, "status=", result.status, "identity=", result.identity)
    print("note=", result.note)
    if result.ok and result.audio_b64:
        out = Path("audio/voice_preview/indus_support_af_nicole.wav")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(result.audio_b64))
        print("wrote", out, "bytes", out.stat().st_size)
    else:
        print("missing=", result.missing)


if __name__ == "__main__":
    main()
