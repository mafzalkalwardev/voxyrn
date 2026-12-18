#!/usr/bin/env python3
"""Refuse commits that include .env, recordings, data dumps, or live-looking numbers."""
from __future__ import annotations

import re
import sys
from pathlib import Path

BLOCKED_SUFFIXES = {".wav", ".mp3", ".ogg", ".flac", ".m4a"}
BLOCKED_NAMES = {".env", ".env.local", ".env.production"}
PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(?\d{3}\)?[-.\s]?)\d{3}[-.\s]?\d{4}(?!\d)")
FICTIONAL_AREA = {"555"}


def _is_data_path(path: Path) -> bool:
    parts = {p.lower() for p in path.parts}
    return "data" in parts and path.name.lower() not in {"readme.md", ".gitkeep"}


def _looks_fictional(match: str) -> bool:
    digits = re.sub(r"\D", "", match)
    if digits.startswith("1") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) != 10:
        return False
    return digits[:3] in FICTIONAL_AREA


def main(argv: list[str]) -> int:
    bad: list[str] = []
    for raw in argv[1:]:
        path = Path(raw)
        name = path.name.lower()
        if name in BLOCKED_NAMES or name.startswith(".env."):
            bad.append(f"{raw}: env files must not be committed")
            continue
        if path.suffix.lower() in BLOCKED_SUFFIXES and "tests" not in {p.lower() for p in path.parts}:
            if "fixtures" not in {p.lower() for p in path.parts}:
                bad.append(f"{raw}: audio/media files must not be committed")
                continue
        if _is_data_path(path):
            bad.append(f"{raw}: data/* must not be committed")
            continue
        if path.suffix.lower() in {".py", ".md", ".json", ".yml", ".yaml", ".toml", ".txt", ".env.example"}:
            if "tests" in {p.lower() for p in path.parts}:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for match in PHONE_RE.finditer(text):
                if _looks_fictional(match.group(0)):
                    continue
                bad.append(f"{raw}: phone-number-like string {match.group(0)!r}")
                break
    if bad:
        print("pre-commit blocked sensitive paths:")
        for line in bad:
            print(f"  - {line}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
