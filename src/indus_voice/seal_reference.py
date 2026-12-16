"""CLI: seal an approved reference WAV into an encrypted private asset."""
from __future__ import annotations

import argparse
import os
import secrets
from pathlib import Path

from src.indus_voice.paths import voice_paths
from src.indus_voice.private import seal_reference, write_new


def main() -> None:
    parser = argparse.ArgumentParser(description="Encrypt a private voice reference WAV")
    parser.add_argument("source", type=Path, help="Approved WAV (≤ 2 minutes)")
    parser.add_argument("destination", type=Path, help="Destination .enc path")
    args = parser.parse_args()
    paths = voice_paths()
    key_path = paths.key_file
    if not key_path.is_file():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        write_new(key_path, secrets.token_bytes(32))
        print(f"Created key file: {key_path}")
    key = key_path.read_bytes()
    if len(key) < 16:
        raise SystemExit("INDUS_LIVE_KEY_FILE must be at least 16 bytes")
    # AESGCM requires 16/24/32 — pad/truncate via SHA if needed.
    if len(key) not in {16, 24, 32}:
        import hashlib

        key = hashlib.sha256(key).digest()
    args.destination.parent.mkdir(parents=True, exist_ok=True)
    if args.destination.exists():
        raise SystemExit(f"Refusing to overwrite existing {args.destination}")
    seal_reference(args.source, args.destination, key)
    print(f"Sealed {args.source} -> {args.destination}")
    print("Keep the key and .enc files outside git.")


if __name__ == "__main__":
    main()
