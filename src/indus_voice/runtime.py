"""Local-only Kokoro / Chatterbox Turbo Nano inference for INDUS identities."""
from __future__ import annotations

import hashlib
import inspect
import io
import json
import logging
import os
import platform
import tempfile
import threading
import wave
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from src.indus_voice.paths import voice_paths
from src.indus_voice.registry import (
    AFZAL_REFERENCE_KEYS,
    AFZAL_VARIANTS,
    NANO_IDENTITIES,
    kokoro_lang_for,
)

logger = logging.getLogger("GoogleVoiceAgent.IndusVoice")

_THREADS = min(max(1, int(os.getenv("INDUS_LIVE_THREADS", "2"))), os.cpu_count() or 1)
_KOKORO = None
_KOKORO_LOCK = threading.Lock()
_NANO = None
_NANO_LOCK = threading.Lock()


def hardware() -> dict[str, Any]:
    device = os.getenv("INDUS_LIVE_DEVICE", "cpu")
    free = None
    if device == "auto":
        device = "cpu"
        try:
            import torch

            if torch.cuda.is_available():
                free = torch.cuda.mem_get_info()[0] // 2**20
                if free >= 6144:
                    device = "cuda"
        except (ImportError, RuntimeError, OSError):
            pass
    return {
        "platform": platform.system(),
        "arch": platform.machine(),
        "threads": _THREADS,
        "device": device,
        "freeCudaMiB": free,
    }


def load_manifest() -> dict[str, Any]:
    path = voice_paths().manifest
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def vault(data: bytes, key: bytes, *, seal: bool) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = key if len(key) in {16, 24, 32} else hashlib.sha256(key).digest()
    cipher = AESGCM(raw)
    aad = b"indus-live-v1"
    if seal:
        nonce = os.urandom(12)
        return nonce + cipher.encrypt(nonce, data, aad)
    return cipher.decrypt(data[:12], data[12:], aad)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def verify_asset(name: str) -> Path | None:
    """Return asset root when present and (if listed) hash-verified."""
    paths = voice_paths()
    manifest = load_manifest()
    spec = manifest.get(name)
    if name == "kokoro":
        root = paths.kokoro_dir
        onnx = paths.kokoro_onnx
        voices = paths.kokoro_voices
        if not onnx.is_file() or not voices.is_file():
            return None
        if isinstance(spec, dict) and spec.get("files"):
            for rel, digest in spec["files"].items():
                target = (root / rel).resolve()
                if not target.is_file() or _sha256_file(target) != digest:
                    return None
        return root
    if name == "nano":
        root = paths.nano_dir
        if not root.is_dir():
            return None
        if isinstance(spec, dict) and spec.get("files"):
            for rel, digest in spec["files"].items():
                target = (root / rel).resolve()
                if not target.is_file() or _sha256_file(target) != digest:
                    return None
            return root
        # Empty placeholder dirs are not a provisioned Nano build.
        if not any(root.rglob("*")):
            return None
        return root
    # Reference identities: sealed vault first, then VPS voice-lab AFZAL root.
    if name in NANO_IDENTITIES or name in AFZAL_REFERENCE_KEYS.values() or name.startswith("afzal-v2"):
        private = paths.private_dir / name
        enc = private / "reference.enc"
        if enc.is_file():
            return private
        variant = _variant_from_asset_name(name)
        if variant and afzal_variant_prompt(paths.afzal_v2_dir, variant) is not None:
            return paths.afzal_v2_dir
        if name in {"afzal-v2", "afzal-v2-natural"} and afzal_variant_prompt(paths.afzal_v2_dir, "natural") is not None:
            return paths.afzal_v2_dir
        return None
    if isinstance(spec, dict) and spec.get("path"):
        base = Path(
            os.getenv(f"INDUS_LIVE_ROOT_{name.upper().replace('-', '_')}", str(paths.models))
        ).expanduser().resolve()
        root = (base / spec["path"]).resolve()
        try:
            root.relative_to(base)
        except ValueError:
            return None
        if not root.exists():
            return None
        for rel, digest in (spec.get("files") or {}).items():
            target = (root / rel).resolve()
            if not target.is_file() or _sha256_file(target) != digest:
                return None
        return root
    return None


# INDUS_AFZAL_V2 folder filenames from the approved VPS voice-lab pack.
_AFZAL_WAV_NAMES: dict[str, tuple[str, ...]] = {
    "natural": (
        "AFZAL_V2_A_Natural.wav",
        "natural.wav",
        "reference.wav",
        "prompt.wav",
        "afzal-v2.wav",
    ),
    "authority": (
        "AFZAL_V2_B_Authority.wav",
        "authority.wav",
    ),
    "calm": (
        "AFZAL_V2_C_Calm.wav",
        "calm.wav",
    ),
    "cinematic": (
        "AFZAL_V2_D_Cinematic.wav",
        "cinematic.wav",
    ),
}


def _variant_from_asset_name(name: str) -> str | None:
    if name == "afzal-v2":
        return "natural"
    for variant, key in AFZAL_REFERENCE_KEYS.items():
        if name == key:
            return variant
    return None


def afzal_variant_prompt(root: Path, variant: str = "natural") -> Path | None:
    """Resolve one AFZAL V2 variant WAV under INDUS_AFZAL_V2 (not git)."""
    if not root.is_dir():
        return None
    key = (variant or "natural").strip().lower()
    if key not in AFZAL_VARIANTS:
        key = "natural"
    for name in _AFZAL_WAV_NAMES[key]:
        path = root / name
        if path.is_file():
            return path
    # Case-insensitive / substring fallback inside the same folder only.
    needle = key
    for path in sorted(root.glob("*.wav")):
        lowered = path.name.lower()
        if needle in lowered or (key == "natural" and "natural" in lowered):
            return path
    return None


def _voice_lab_prompt(root: Path, variant: str = "natural") -> Path | None:
    """Backward-compatible alias for afzal_variant_prompt."""
    return afzal_variant_prompt(root, variant)


def reference_key(voice: str, variant: str) -> str:
    if voice != "afzal-v2":
        return voice
    if variant not in AFZAL_VARIANTS:
        variant = "natural"
    return AFZAL_REFERENCE_KEYS[variant]


def probe_identity(voice_id: str, variant: str = "natural") -> dict[str, Any]:
    """Describe what is ready / missing for one voice identity."""
    missing: list[str] = []
    if voice_id in NANO_IDENTITIES:
        paths = voice_paths()
        if verify_asset("nano") is None:
            missing.append(
                f"Chatterbox Turbo Nano (INDUS_CHATTERBOX_NANO / INDUS_LIVE_ROOT_NANO → {paths.nano_dir})"
            )
        ref = reference_key(voice_id, variant)
        ref_root = verify_asset(ref)
        if ref_root is None:
            if voice_id == "afzal-v2":
                missing.append(
                    f"AFZAL V2 reference (INDUS_AFZAL_V2 → {paths.afzal_v2_dir} "
                    f"or sealed private/{ref}/reference.enc)"
                )
            else:
                missing.append(f"encrypted reference for {ref} under {paths.private_dir}")
        elif (ref_root / "reference.enc").is_file() and not paths.key_file.is_file():
            missing.append(f"INDUS_LIVE_KEY_FILE ({paths.key_file})")
        elif voice_id == "afzal-v2" and afzal_variant_prompt(paths.afzal_v2_dir, variant) is None and not (
            ref_root / "reference.enc"
        ).is_file():
            missing.append(
                f"AFZAL V2 {variant} WAV under INDUS_AFZAL_V2 → {paths.afzal_v2_dir}"
            )
        ready = not missing
        return {
            "voiceId": voice_id,
            "engine": "chatterbox-nano",
            "variant": variant if voice_id == "afzal-v2" else None,
            "ready": ready,
            "missing": missing,
            "prompt": (
                str(afzal_variant_prompt(paths.afzal_v2_dir, variant))
                if voice_id == "afzal-v2" and afzal_variant_prompt(paths.afzal_v2_dir, variant)
                else None
            ),
        }
    if verify_asset("kokoro") is None:
        missing.append("kokoro-v1.0.onnx and voices-v1.0.bin")
    ready = not missing
    return {
        "voiceId": voice_id,
        "engine": "kokoro",
        "lang": kokoro_lang_for(voice_id),
        "ready": ready,
        "missing": missing,
    }


def get_kokoro():
    global _KOKORO
    root = verify_asset("kokoro")
    if root is None:
        raise FileNotFoundError("Kokoro model files are not provisioned")
    paths = voice_paths()
    with _KOKORO_LOCK:
        if _KOKORO is not None:
            return _KOKORO
        from kokoro_onnx import Kokoro
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = _THREADS
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(paths.kokoro_onnx),
            options,
            providers=["CPUExecutionProvider"],
        )
        if hasattr(Kokoro, "from_session"):
            _KOKORO = Kokoro.from_session(session, str(paths.kokoro_voices))
        else:
            _KOKORO = Kokoro(str(paths.kokoro_onnx), str(paths.kokoro_voices))
        logger.info("INDUS Kokoro loaded: %s", paths.kokoro_onnx)
        return _KOKORO


def get_nano():
    global _NANO
    root = verify_asset("nano")
    if root is None:
        raise FileNotFoundError("Chatterbox Turbo Nano is not provisioned")
    with _NANO_LOCK:
        if _NANO is not None:
            return _NANO
        import torch
        from chatterbox.tts_turbo import ChatterboxTurboTTS

        torch.set_num_threads(_THREADS)
        load = ChatterboxTurboTTS.from_local
        if "nano" not in inspect.signature(load).parameters:
            raise RuntimeError("Installed Chatterbox loader lacks Nano support")
        _NANO = load(str(root), device=hardware()["device"], nano=True)
        logger.info("INDUS Chatterbox Nano loaded: %s", root)
        return _NANO


def _edge_fade(samples: np.ndarray, rate: int) -> np.ndarray:
    samples = np.asarray(samples, dtype=np.float32).reshape(-1).copy()
    if not samples.size or not np.isfinite(samples).all() or not np.any(np.abs(samples) >= 1 / 32767):
        raise ValueError("No audible PCM")
    n = min(round(rate * 0.004), samples.size // 2)
    if n:
        ramp = np.linspace(0, 1, n, dtype=np.float32)
        samples[:n] *= ramp
        samples[-n:] *= ramp[::-1]
    return samples


def _wav_bytes(samples: np.ndarray, rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setparams((1, 2, int(rate), 0, "NONE", ""))
        handle.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return out.getvalue()


def synth_english(
    text: str,
    voice: str,
    *,
    speed: float = 1.10,
    variant: str = "natural",
    sentence_pause_s: float = 0.0,
) -> tuple[bytes, str, float, float]:
    """Return (wav_bytes, identity, synth_ms, duration_ms). Identity stays fixed."""
    import time

    text = (text or "").strip()
    if not text:
        raise ValueError("Empty speech text")
    before = time.perf_counter()
    if voice in NANO_IDENTITIES:
        model = get_nano()
        ref_name = reference_key(voice, variant)
        ref_root = verify_asset(ref_name)
        if ref_root is None:
            raise FileNotFoundError(f"Missing reference {ref_name}")
        enc = ref_root / "reference.enc"
        lab_prompt = (
            afzal_variant_prompt(voice_paths().afzal_v2_dir, variant)
            if voice == "afzal-v2"
            else _voice_lab_prompt(ref_root, "natural")
        )
        tmp_path: str | None = None
        if enc.is_file() and lab_prompt is None:
            key_path = voice_paths().key_file
            if not key_path.is_file():
                raise FileNotFoundError("INDUS_LIVE_KEY_FILE missing")
            pcm = vault(enc.read_bytes(), key_path.read_bytes(), seal=False)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(pcm)
                tmp_path = tmp.name
            prompt_path = tmp_path
        elif lab_prompt is not None and lab_prompt.suffix.lower() == ".wav":
            # VPS voice-lab layout: approved WAV kept outside git (INDUS_AFZAL_V2).
            prompt_path = str(lab_prompt)
        elif enc.is_file():
            key_path = voice_paths().key_file
            if not key_path.is_file():
                raise FileNotFoundError("INDUS_LIVE_KEY_FILE missing")
            pcm = vault(enc.read_bytes(), key_path.read_bytes(), seal=False)
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(pcm)
                tmp_path = tmp.name
            prompt_path = tmp_path
        else:
            raise FileNotFoundError(f"No usable {variant} prompt in {ref_root}")
        try:
            # No emotional-intensity parameters — pauses are silence only.
            samples = model.generate(text, audio_prompt_path=prompt_path).detach().cpu().numpy()
            rate = int(model.sr)
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)
        identity = voice if voice != "afzal-v2" else ref_name
    else:
        lang_code = kokoro_lang_for(voice)
        samples, rate = get_kokoro().create(
            text,
            voice=voice,
            speed=float(speed),
            lang=lang_code,
        )
        identity = voice
    samples = _edge_fade(np.asarray(samples, dtype=np.float32), int(rate))
    if sentence_pause_s > 0:
        gap = np.zeros(int(rate * sentence_pause_s), dtype=np.float32)
        samples = np.concatenate([samples, gap])
    wav = _wav_bytes(samples, int(rate))
    synth_ms = (time.perf_counter() - before) * 1000
    with wave.open(io.BytesIO(wav)) as handle:
        duration_ms = handle.getnframes() * 1000 / handle.getframerate()
    return wav, identity, synth_ms, duration_ms


@lru_cache(maxsize=1)
def _cryptography_ready() -> bool:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

        return True
    except ImportError:
        return False
