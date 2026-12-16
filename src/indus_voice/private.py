"""Encrypted private reference handling. Never commit plaintext WAVs or keys."""
from __future__ import annotations

import io
import os
import wave
from pathlib import Path

from src.indus_voice.runtime import vault


def write_new(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_EXCL | os.O_CREAT
    with os.fdopen(os.open(str(path), flags, 0o600), "wb") as handle:
        handle.write(data)


def seal_reference(source_wav: Path, dest_enc: Path, key: bytes) -> None:
    data = source_wav.read_bytes()
    with wave.open(io.BytesIO(data)) as wav:
        frames = wav.getnframes()
        rate = wav.getframerate()
        if not 0 < frames <= rate * 120:
            raise ValueError("Expected an approved WAV up to two minutes")
        raw = wav.readframes(frames)
        if len(raw) != frames * wav.getsampwidth() * wav.getnchannels():
            raise ValueError("Truncated WAV")
    write_new(dest_enc, vault(data, key, seal=True))


def open_reference(enc_path: Path, key: bytes) -> bytes:
    return vault(enc_path.read_bytes(), key, seal=False)
