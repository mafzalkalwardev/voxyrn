"""Configurable local roots for INDUS voice-lab / live models.

Honors both the VPS voice-service env map (VOICE.md) and the sealed-vault
INDUS_LIVE_* layout used by the Python worker. Does not download weights.
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from src.paths import runtime_base


@dataclass(frozen=True)
class VoicePaths:
    models: Path
    kokoro_dir: Path
    kokoro_onnx: Path
    kokoro_voices: Path
    nano_dir: Path
    afzal_v2_dir: Path
    private_dir: Path
    key_file: Path
    manifest: Path
    piper_dir: Path
    whisper_dir: Path


def live_models_root() -> Path:
    override = os.getenv("INDUS_LIVE_MODELS", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (runtime_base() / "data" / "indus_live").resolve()


def _env_path(*names: str) -> Path | None:
    for name in names:
        raw = os.getenv(name, "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    return None


def voice_paths() -> VoicePaths:
    root = live_models_root()
    base = runtime_base()

    # Kokoro: file-level overrides (VPS map) win, then directory override, then
    # models/kokoro when files are already present, else data/indus_live/kokoro.
    kokoro_onnx_override = _env_path("INDUS_KOKORO_ONNX")
    kokoro_voices_override = _env_path("INDUS_KOKORO_VOICES")
    kokoro_dir_override = _env_path("INDUS_LIVE_ROOT_KOKORO")

    default_voxyrn_kokoro = (base / "models" / "kokoro").resolve()
    if kokoro_onnx_override is not None:
        kokoro_dir = kokoro_onnx_override.parent
        kokoro_onnx = kokoro_onnx_override
    elif kokoro_dir_override is not None:
        kokoro_dir = kokoro_dir_override
        kokoro_onnx = kokoro_dir / "kokoro-v1.0.onnx"
    elif (default_voxyrn_kokoro / "kokoro-v1.0.onnx").is_file():
        kokoro_dir = default_voxyrn_kokoro
        kokoro_onnx = kokoro_dir / "kokoro-v1.0.onnx"
    else:
        kokoro_dir = (root / "kokoro").resolve()
        kokoro_onnx = kokoro_dir / "kokoro-v1.0.onnx"

    if kokoro_voices_override is not None:
        kokoro_voices = kokoro_voices_override
        if kokoro_onnx_override is None and kokoro_dir_override is None:
            # Keep dir coherent when only the voices file is overridden.
            kokoro_dir = kokoro_voices.parent
    else:
        kokoro_voices = kokoro_dir / "voices-v1.0.bin"

    # Chatterbox Nano: VPS INDUS_CHATTERBOX_NANO, then LIVE root, then vault nano/.
    nano_dir = (
        _env_path("INDUS_CHATTERBOX_NANO", "INDUS_LIVE_ROOT_NANO")
        or (root / "nano").resolve()
    )

    # AFZAL V2 reference root (plaintext voice-lab layout on VPS, or sealed vault).
    afzal_v2_dir = (
        _env_path("INDUS_AFZAL_V2")
        or (root / "private" / "afzal-v2").resolve()
    )

    private_dir = (
        _env_path("INDUS_LIVE_PRIVATE")
        or (root / "private").resolve()
    )
    key_file = (
        _env_path("INDUS_LIVE_KEY_FILE")
        or (private_dir / "live.key").resolve()
    )

    piper_dir = (
        _env_path("INDUS_PIPER_DIR")
        or (base / "models" / "piper").resolve()
    )
    whisper_dir = (
        _env_path("INDUS_WHISPER_DIR")
        or (base / "models" / "stt").resolve()
    )

    return VoicePaths(
        models=root,
        kokoro_dir=kokoro_dir,
        kokoro_onnx=kokoro_onnx,
        kokoro_voices=kokoro_voices,
        nano_dir=nano_dir,
        afzal_v2_dir=afzal_v2_dir,
        private_dir=private_dir,
        key_file=key_file,
        manifest=root / "manifest.json",
        piper_dir=piper_dir,
        whisper_dir=whisper_dir,
    )


def probe_default_paths() -> list[dict[str, Any]]:
    """Six-path probe matching the INDUS voice-service inventory (no downloads)."""
    p = voice_paths()
    rows = [
        ("chatterbox-nano", p.nano_dir, "dir"),
        ("afzal-v2", p.afzal_v2_dir, "dir"),
        ("kokoro-onnx", p.kokoro_onnx, "file"),
        ("kokoro-voices", p.kokoro_voices, "file"),
        ("piper", p.piper_dir, "dir"),
        ("whisper", p.whisper_dir, "dir"),
    ]
    out: list[dict[str, Any]] = []
    for asset_id, path, kind in rows:
        present = path.is_file() if kind == "file" else path.is_dir()
        bytes_ = path.stat().st_size if present and path.is_file() else 0
        out.append(
            {
                "id": asset_id,
                "path": str(path),
                "present": present,
                "bytes": bytes_,
                "kind": kind if present else "missing",
            }
        )
    return out


def paths_report() -> dict[str, Any]:
    p = voice_paths()
    return {
        "paths": asdict(p),
        "probes": probe_default_paths(),
        "env": {
            "INDUS_LIVE_MODELS": os.getenv("INDUS_LIVE_MODELS", ""),
            "INDUS_LIVE_ROOT_KOKORO": os.getenv("INDUS_LIVE_ROOT_KOKORO", ""),
            "INDUS_LIVE_ROOT_NANO": os.getenv("INDUS_LIVE_ROOT_NANO", ""),
            "INDUS_CHATTERBOX_NANO": os.getenv("INDUS_CHATTERBOX_NANO", ""),
            "INDUS_AFZAL_V2": os.getenv("INDUS_AFZAL_V2", ""),
            "INDUS_KOKORO_ONNX": os.getenv("INDUS_KOKORO_ONNX", ""),
            "INDUS_KOKORO_VOICES": os.getenv("INDUS_KOKORO_VOICES", ""),
            "INDUS_PIPER_DIR": os.getenv("INDUS_PIPER_DIR", ""),
            "INDUS_WHISPER_DIR": os.getenv("INDUS_WHISPER_DIR", ""),
            "INDUS_LIVE_KEY_FILE": os.getenv("INDUS_LIVE_KEY_FILE", ""),
        },
    }
