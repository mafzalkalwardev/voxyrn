"""Live peer dial: Line A calls Line B, both speak scripted turns, hang up, write report."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.google_voice import GoogleVoiceBrowser
from src.gv_accounts import load_accounts
from src.paths import runtime_base
from src.voice_playback import SYSTEM_CABLE_INDEX, find_loopback_device, _stream_audio_to_device


@dataclass
class LivePeerReport:
    started_at: str
    a_email: str
    b_email: str
    a_number: str
    b_number: str
    dial_ok: bool = False
    answered: bool = False
    turns_played: int = 0
    notes: list[str] = field(default_factory=list)
    ok: bool = False


def _scrape_number(browser: GoogleVoiceBrowser) -> str:
    browser.driver.get("https://voice.google.com/u/0/settings")
    time.sleep(3)
    text = browser.driver.find_element("tag name", "body").text
    nums = re.findall(r"\+?1?\s*\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}", text)
    for n in nums:
        digits = "".join(ch for ch in n if ch.isdigit())
        if len(digits) >= 10:
            return digits[-10:]
    return ""


def _try_answer(browser: GoogleVoiceBrowser, timeout: float = 45.0) -> bool:
    deadline = time.time() + timeout
    selectors = [
        "button[aria-label*='Answer' i]",
        "button[aria-label*='Accept' i]",
        "gv-icon-button[icon-name='call']",
        "button[data-tooltip*='Answer' i]",
    ]
    while time.time() < deadline:
        for sel in selectors:
            try:
                els = browser.driver.find_elements("css selector", sel)
                for el in els:
                    if el.is_displayed():
                        el.click()
                        return True
            except Exception:
                continue
        # Also click any visible green call-looking button via JS
        try:
            clicked = browser.driver.execute_script(
                """
                const nodes = [...document.querySelectorAll('button, gv-icon-button, div[role=button]')];
                const hit = nodes.find(n => /answer|accept|pick up/i.test((n.getAttribute('aria-label')||'') + ' ' + (n.innerText||'')));
                if (hit) { hit.click(); return true; }
                return false;
                """
            )
            if clicked:
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _play(text: str, loopback: str, out: Path) -> None:
    import soundfile as sf
    from src.realtime_tts import save_tts_wav

    save_tts_wav(text, out, engine=os.getenv("TTS_ENGINE", "kokoro"))
    data, rate = sf.read(str(out), dtype="float32")
    idx = find_loopback_device(loopback) or SYSTEM_CABLE_INDEX
    _stream_audio_to_device(data, int(rate), idx, block=True)


def main() -> int:
    rows = [r for r in load_accounts() if r.get("enabled", True)]
    a_row, b_row = rows[0], rows[1]
    out_dir = runtime_base() / "logs" / "live_peer" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    report = LivePeerReport(
        started_at=datetime.now().isoformat(),
        a_email=a_row["email"],
        b_email=b_row["email"],
        a_number="",
        b_number="",
    )

    a = GoogleVoiceBrowser(profile_name=a_row["profile_name"], headless=False)
    b = GoogleVoiceBrowser(profile_name=b_row["profile_name"], headless=False)
    try:
        from src.audio_setup import ensure_live_call_audio

        ensure_live_call_audio(
            loopback_hint=a_row.get("loopback_device") or "CABLE Input",
            capture_hint=a_row.get("capture_device") or "CABLE Output",
            chrome_profile_dir=a.profile_dir,
        )
        ensure_live_call_audio(
            loopback_hint=b_row.get("loopback_device") or "CABLE Input",
            capture_hint=b_row.get("capture_device") or "Voicemeeter Out",
            chrome_profile_dir=b.profile_dir,
            set_windows_devices=False,
        )

        a.launch()
        b.launch()
        report.a_number = _scrape_number(a)
        report.b_number = _scrape_number(b)
        print("A", report.a_number, "B", report.b_number, flush=True)
        if not report.a_number or not report.b_number:
            report.notes.append("Could not scrape both GV numbers")
            raise RuntimeError("missing numbers")

        try:
            a.ensure_microphone_device(a_row["capture_device"].split("(")[0].strip() or "CABLE Output")
        except Exception as exc:
            report.notes.append(f"A mic warn: {exc}")
        try:
            b.ensure_microphone_device(b_row["capture_device"].split("(")[0].strip() or "Voicemeeter Out")
        except Exception as exc:
            report.notes.append(f"B mic warn: {exc}")

        # Land both on Calls before dial/answer
        try:
            a.driver.get("https://voice.google.com/u/0/calls")
            b.driver.get("https://voice.google.com/u/0/calls")
            time.sleep(3)
        except Exception as exc:
            report.notes.append(f"calls_nav: {exc}")

        answer_thread = threading.Thread(target=lambda: report.__setattr__("answered", _try_answer(b, 55)), daemon=True)
        answer_thread.start()
        time.sleep(1)
        print("Dialing", report.b_number, "from A…", flush=True)
        report.dial_ok = bool(a.dial_number(report.b_number, connect_timeout=50))
        answer_thread.join(timeout=60)
        report.notes.append(f"dial_ok={report.dial_ok} answered={report.answered}")

        turns = [
            (a_row, "Hi, this is Ashley with Indus Transports — quick peer audio check."),
            (b_row, "Yeah I hear you. This is the owner, dry van Midwest."),
            (a_row, "Perfect — best email for the carrier packet?"),
            (b_row, "Send it to owner at testmail.com."),
        ]
        for i, (row, line) in enumerate(turns, start=1):
            browser = a if row is a_row else b
            # Prefer speaking while call is up
            _play(line, row["loopback_device"], out_dir / f"turn_{i}.wav")
            report.turns_played += 1
            time.sleep(0.4)

        try:
            a.hangup_call()
        except Exception:
            pass
        try:
            b.hangup_call()
        except Exception:
            pass

        report.ok = report.dial_ok and report.turns_played >= 2
    except Exception as exc:
        report.notes.append(f"{type(exc).__name__}: {exc}")
        report.ok = False
    finally:
        a.close()
        b.close()

    path = out_dir / "report.json"
    path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    print(json.dumps(asdict(report), indent=2))
    print("report", path)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
