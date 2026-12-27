"""Local, evidence-based recording checks. Reports never change the call outcome."""
from __future__ import annotations

import json
import logging
import re
import tempfile
import threading
import wave
from collections import Counter
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

import numpy as np

from src.paths import runtime_base

log = logging.getLogger("GoogleVoiceAgent")
_FRAME = 0.05
_TURN = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\]\s*(Tony|Agent|Prospect|Carrier):\s*(.+)", re.I)
_MACHINE = re.compile(
    r"\b(?:complete your (?:call|coal)|call cannot be completed|number .*not in service|"
    r"leave (?:a |your )?(?:voice )?message|after the (?:beep|tone)|mailbox is full|"
    r"press (?:one|two|1|2) (?:to|for)|for (?:sales|support) press)\b"
)
_ASR_LOCK = threading.Lock()


def _turns(transcript):
    result = []
    previous = 0
    for line in transcript.splitlines():
        match = _TURN.match(line)
        if not match:
            continue
        h, m, s, role, text = match.groups()
        seconds = int(h) * 3600 + int(m) * 60 + int(s)
        if seconds < previous - 43200:
            seconds += 86400
        previous = seconds
        role = role.lower()
        result.append((seconds, "agent" if role in ("tony", "agent") else role, text.lower()))
    return result


def _spans(active, pause=0):
    """Half-open runs of activity with short internal gaps joined."""
    edges = np.flatnonzero(np.diff(np.r_[False, active, False]))
    spans = []
    for start, end in edges.reshape(-1, 2).tolist():
        if spans and start - spans[-1][1] <= pause:
            spans[-1][1] = end
        else:
            spans.append([start, end])
    return spans


def _audio(path):
    with wave.open(str(path), "rb") as f:
        rate, channels = f.getframerate(), f.getnchannels()
        if channels not in (1, 2) or f.getsampwidth() != 2 or rate < 1000:
            raise ValueError("Expected mono or stereo PCM16")
        frame = round(rate * _FRAME)
        chunks = []
        for _ in range(0, f.getnframes(), frame * 200):
            raw = np.frombuffer(f.readframes(frame * 200), dtype="<i2")
            if not raw.size:
                break
            raw = np.pad(raw, (0, -raw.size % (frame * channels)))
            x = raw.reshape(-1, frame, channels).astype(np.float32) / 32768
            chunks.append(x.std(axis=1))
    if not chunks:
        raise ValueError("Empty recording")
    return np.concatenate(chunks), rate


def _possible_echo(levels):
    # Repeated delayed copies of the outbound envelope can indicate loopback.
    for lag in range(1, min(13, len(levels))):
        inbound, outbound = levels[lag:, 0], levels[:-lag, 1]
        mask = (inbound >= 0.004) | (outbound >= 0.004)
        if np.count_nonzero((inbound >= 0.004) & (outbound >= 0.004)) < 20:
            continue
        a, b = inbound[mask], outbound[mask]
        if min(a.std(), b.std()) > 0.001 and np.corrcoef(a, b)[0, 1] > 0.88:
            return True
    return False


@lru_cache(maxsize=1)
def _review_model():
    from faster_whisper import WhisperModel

    return WhisperModel("tiny", download_root=str(runtime_base() / "models" / "whisper"),
                        local_files_only=True, device="cpu", compute_type="int8", cpu_threads=1)


def _compare_inbound(path, rate, spans, prospect):
    """Compare a short sample against a second local decode, never a ground truth."""
    if not spans or not prospect or rate != 16000:
        return None
    with wave.open(str(path), "rb") as f:
        start = max(0, spans[0][0] - 3)
        f.setpos(int(start * rate * _FRAME))
        data = np.frombuffer(f.readframes(rate * 20), dtype="<i2")[::2].astype(np.float32) / 32768
    with _ASR_LOCK:
        segments, _ = _review_model().transcribe(
            data, language="en", beam_size=1, condition_on_previous_text=False, vad_filter=True
        )
        decoded = " ".join(segment.text for segment in segments)
    words = re.findall(r"[a-z0-9]+", decoded.lower())
    expected = re.findall(r"[a-z0-9]+", " ".join(prospect))
    if not words or not expected:
        return None
    # Match the sample against the logged caller turns without penalizing later turns.
    matches = SequenceMatcher(None, words, expected, autojunk=False).get_matching_blocks()
    return round(100 * sum(m.size for m in matches) / len(words))


def analyze(path: Path, transcript: str, kind: str) -> dict:
    levels, rate = _audio(path)
    stereo = levels.shape[1] == 2
    active = levels >= 0.004
    silent = ~active.any(axis=1)
    longest = max((b - a for a, b in _spans(silent)), default=0) * _FRAME
    turns = _turns(transcript)
    agent = [text for _, role, text in turns if role == "agent"]
    prospect = [text for _, role, text in turns if role == "prospect"]
    machine = any(role == "carrier" or _MACHINE.search(text) for _, role, text in turns if role != "agent")
    connected = kind == "connected"
    issues = []

    def flag(code, points, message):
        issues.append(dict(code=code, points=points, message=message))

    if silent.all():
        flag("silent", 100, "No usable audio above the activity threshold.")
    elif longest >= 8:
        flag("silence", 15, f"Longest quiet stretch was {longest:.1f}s.")
    if connected and not prospect:
        flag("no_prospect", 15, "No prospect turn was logged on a connected call.")
    if connected and not agent:
        flag("no_agent", 15, "No agent turn was logged on a connected call.")
    if any(re.search(r"\bour company\b|\bagent (?:at|from|with)\b", line) for line in agent):
        flag("identity", 10, "The introduction appears to use a placeholder identity.")
    if connected and machine:
        flag("outcome", 25, "A carrier or mailbox prompt conflicts with the connected outcome.")
    elif kind in ("voicemail", "failed") and not machine and len(prospect) >= 2 and len(agent) >= 2:
        flag("outcome", 20, "Multiple exchanges conflict with the recorded outcome.")

    gaps = []
    mismatches = []
    for (t, role, question), (u, next_role, reply) in zip(turns, turns[1:]):
        if role not in ("prospect", "carrier") or next_role != "agent":
            continue
        if u >= t:
            gaps.append(u - t)
        if "complete your call" in question or "complete your coal" in question:
            mismatches.append("Agent replied to a failed-call announcement.")
        elif re.search(r"\b(?:good ?bye|bye bye)\b", question) and "?" in reply:
            mismatches.append("Agent asked another question after a goodbye.")
        elif "who is this" in question and not re.search(r"\b(?:this is|i am|i'm|from|with)\b", reply):
            mismatches.append("Identity question may have gone unanswered.")
    if mismatches:
        flag("reply", 20, mismatches[0])
    if connected and turns and turns[-1][1] == "prospect" and "?" in turns[-1][2]:
        flag("unanswered", 10, "The transcript ends with an unanswered question.")

    overlap = inbound = outbound = agreement = None
    if stereo:
        inbound, outbound = [round(float(n) * _FRAME, 2) for n in active.sum(axis=0)]
        overlap = round(float(active.all(axis=1).sum()) * _FRAME, 2)
        if connected and inbound < 0.2:
            flag("inbound", 25, "Little or no activity on the inbound channel.")
        if (connected or agent) and outbound < 0.2:
            flag("outbound", 25, "Little or no activity on the agent channel.")
        if overlap >= 1 and overlap > 0.2 * min(inbound, outbound):
            flag("overlap", 10, "The two channels were frequently active together.")
        if _possible_echo(levels):
            flag("echo", 15, "Similar delayed audio levels suggest possible echo.")
        spans = _spans(active[:, 0], pause=6)
        speech = [(a, b) for a, b in spans if b - a >= 4]
        events = sorted([(a, b, "in") for a, b in speech] +
                        [(a, b, "out") for a, b in _spans(active[:, 1], pause=6) if b - a >= 4])
        gaps = [round((c - b) * _FRAME, 2) for (_, b, role), (c, _, following) in zip(events, events[1:])
                if role == "in" and following == "out" and c >= b]
        try:
            agreement = _compare_inbound(path, rate, speech, prospect)
        except Exception as exc:
            log.debug("Local speech comparison unavailable: %s", exc)
        if agreement is not None and agreement < 50:
            flag("recognition", 15, "Local speech recognition disagrees with the logged prospect text.")
    if gaps and max(gaps) > 2:
        flag("delay", 20 if max(gaps) > 5 else 10, f"Longest estimated reply gap was {max(gaps):g}s.")

    return dict(score=max(0, 100 - sum(i["points"] for i in issues)), issues=issues,
                stereo=stereo, agent_turns=len(agent), prospect_turns=len(prospect),
                duration=round(len(levels) * _FRAME, 2), silence_percent=round(100 * float(silent.mean())),
                longest_silence=round(longest, 2), inbound=inbound, outbound=outbound, overlap=overlap,
                agreement=agreement, gaps=gaps, limited=not stereo or not turns or agreement is None)


def review_recording(recording, transcript, kind):
    """Store alongside the WAV. A review failure must never abort call archival."""
    if not recording:
        return None
    path = Path(recording)
    try:
        text = Path(transcript).read_text(encoding="utf-8-sig", errors="replace") if transcript and Path(transcript).is_file() else ""
        try:
            report = analyze(path, text, kind)
        except (ValueError, wave.Error, EOFError, OSError):
            report = dict(score=None, limited=True, issues=[
                dict(code="unreadable", points=0, message="Recording is empty, unreadable or unsupported.")
            ])
        target = path.with_suffix(".quality.json")
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(json.dumps(report, indent=2).encode())
        try:
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        return report
    except Exception:
        log.exception("Could not save recording quality report")
        return None


def load_review(call):
    if not call or not call.get("recording_path"):
        return None
    try:
        path = Path(call["recording_path"]).with_suffix(".quality.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "score" in data and isinstance(data.get("issues"), list):
            return data
        return None
    except (OSError, ValueError):
        return None


def backfill(*, missing_only=False):
    from src.crm import get_recent_call_artifacts

    totals = Counter()
    for call in get_recent_call_artifacts(limit=1_000_000):
        if missing_only and (call.get("call_type") == "saved" or load_review(call)):
            continue
        report = review_recording(call["recording_path"], call.get("transcript_path"), call.get("call_type"))
        totals["reviewed" if report else "errors"] += 1
        if report and report["issues"]:
            totals["flagged"] += 1
            totals.update(issue["code"] for issue in report["issues"])
    return dict(totals)


def review_missing_archives():
    try:
        log.info("Recording quality backfill: %s", backfill(missing_only=True))
    except Exception:
        log.exception("Unable to review missing archives")


if __name__ == "__main__":
    print(json.dumps(backfill(), indent=2))
