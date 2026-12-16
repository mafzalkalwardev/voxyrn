"""Pure turn planning. No model, filesystem, or network dependencies."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator

STYLES = {
    "confident": 150,
    "calm": 290,
    "excited": 110,
    "humour": 210,
    "sarcasm": 260,
    "caring": 310,
    "disappointed": 340,
    "sad": 400,
    "crying": 420,
    "urgent": 100,
    "reassuring": 250,
    "warning": 160,
    "professional": 200,
}


def clean(text: str) -> str:
    text = unicodedata.normalize("NFC", text or "")
    return " ".join(
        re.sub(r"<[^>]*(?:>|$)|\[[^\]]*(?:\]|$)|\{[^}]*(?:\}|$)|[*_#`]", " ", text).split()
    )


def sentences(tokens: Iterable[str]) -> Iterator[str]:
    """Split streamed or whole text into speakable sentences."""
    buf = ""
    for token in tokens:
        buf += token
        while buf:
            cut = None
            for match in re.finditer(r"[.!?۔؟…]+(?=\s)", buf):
                if re.search(r"\b(?:Dr|Mr|Mrs|Ms|Prof|e\.g|i\.e|[A-Z])\.$", buf[: match.end()]):
                    continue
                cut = match.end()
                break
            if len(buf) > 155 and (not cut or cut > 155):
                cut = max(buf.rfind(c, 65, 155) for c in ",،;:")
                cut = cut + 1 if cut >= 0 else buf.rfind(" ", 65, 155)
                if cut < 0:
                    cut = 155
            if not cut:
                break
            line, buf = buf[:cut].strip(), buf[cut:].lstrip()
            if line:
                yield line
    if buf.strip():
        yield buf.strip()


def pause(line: str, style: str, index: int, breath_every: int, base: int = 120) -> int:
    adjustment = (STYLES.get(style, 200) - 200) // 2
    punctuation = 80 if line.endswith(("…", "...")) else 30 if line.endswith(("?", "؟")) else 0
    extra = 120 if breath_every and index % breath_every == 0 else 0
    return max(60, min(800, int(base) + adjustment + punctuation + extra))
