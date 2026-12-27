"""Summarize completed synthetic WebRTC stages without exporting raw recordings."""
from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from statistics import mean, median


def _full_prompt_matches(row):
    """The routing verifier checks the number and item, not the surrounding words."""
    words = " ".join(re.findall(r"[a-z0-9]+", row.get("input_stt", "").casefold()))
    return bool(row.get("verified") and re.fullmatch(
        r"(?:i have \w+ \w+ to discuss|can you confirm my order for \w+ \w+)", words))


def summarize(results, host):
    if not results:
        raise ValueError("No exchanges to summarize")
    times = sorted(r["first_reply_seconds"] for r in results if r.get("first_reply_seconds") is not None)
    verified = sum(bool(r.get("verified")) for r in results)
    on_time = sum(bool(r.get("verified")) and r.get("first_reply_seconds") is not None
                  and 0 <= r["first_reply_seconds"] < 2 for r in results)
    cpu = host.get("speech_exchange_cpu_percent") or host.get("cpu_percent") or []
    starts = [r["prompt_started_at"] for r in results if "prompt_started_at" in r]
    captures = [s for r in results for s in r.get("capture", [])]
    drops = [s["droppedBlocks"] for s in captures if s.get("droppedBlocks") is not None]

    def median_time(field):
        values = [r[field] for r in results if r.get(field) is not None]
        return round(median(values), 3) if values else None

    return {
        "agent_mode": "tabs" if host.get("shared_test_agents") else "profiles",
        "conversation_agent": bool(host.get("conversation_agent")),
        "model_fallbacks": sum(bool(r.get("model_fallback")) for r in results),
        "turn_stagger_ms": host.get("turn_stagger_ms", 0),
        "exchanges": len(results),
        "verified": verified,
        "verified_with_full_prompt": sum(_full_prompt_matches(r) for r in results),
        "verified_under_2s": on_time,
        "missing_replies": len(results) - len(times),
        "median_s": round(median(times), 3) if times else None,
        "p95_s": times[math.ceil(len(times) * .95) - 1] if times else None,
        "max_s": max(times, default=None),
        "median_end_to_segment_s": median_time("speech_end_to_segment_seconds"),
        "median_transcription_s": median_time("transcription_seconds"),
        "median_transcript_to_voice_s": median_time("stt_to_reply_pcm_seconds"),
        "prompt_spread_s": round(max(starts) - min(starts), 3) if len(starts) == len(results) else None,
        "mean_host_cpu_percent": round(mean(cpu), 1) if cpu else None,
        "cpu_samples": len(cpu),
        "cpu_window": "exchange" if host.get("speech_exchange_cpu_percent") else "stage",
        "dropped_blocks": sum(drops) if len(drops) == 2 * len(results) else None,
        "meets_reply_target": on_time == len(results),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    args = parser.parse_args()
    reports = []
    for run in args.runs:
        stages = sorted((p for p in run.glob("*_calls") if p.is_dir() and p.stem[:-6].isdigit()),
                        key=lambda path: int(path.name.split("_")[0]))
        if not stages:
            parser.error(f"No stages in {run}")
        for stage in stages:
            data = {"run": run.name, "agents": int(stage.name.split("_")[0])}
            if (stage / "summary.json").exists() and (stage / "host_metrics.json").exists():
                results = json.loads((stage / "summary.json").read_text(encoding="utf-8"))
                metrics = json.loads((stage / "host_metrics.json").read_text(encoding="utf-8"))
                data.update(summarize(results, metrics))
                if len(results) < data["agents"]:
                    data.update(incomplete=True, meets_reply_target=False)
            else:
                data["incomplete"] = True
            reports.append(data)
    print(json.dumps(reports, indent=2))


if __name__ == "__main__":
    main()
