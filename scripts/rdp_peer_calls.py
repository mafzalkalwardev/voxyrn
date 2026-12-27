"""Verify up to four simultaneous internal Google Voice calls, with Chrome as both ends."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import sys
import threading
import time

import numpy as np
import psutil
import soundfile as sf
from selenium.common.exceptions import WebDriverException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.browser_audio import check_browser_audio
from src.call_session import CallSession, CallState
from src.compliance import check_before_dial
from src.config import Config
from src.conversation_loop import ConversationLoop
from src.google_voice import GoogleVoiceBrowser, _js_click
from src.gv_accounts import callback_number_for_profile, load_accounts
from src.line_audio import acquire_line_session
from src.paths import runtime_base
from src.realtime_tts import RealtimeTTS, save_tts_wav
from src.stt import LocalWhisperSTT, create_local_stt


def _receiver_answered(browser: GoogleVoiceBrowser) -> bool:
    """Hold/Mute stay visible but disabled while a call is still ringing."""
    try:
        return bool(browser.driver.execute_script(
            """
            return [...document.querySelectorAll('button')].some(button => {
              const aria = (button.getAttribute('aria-label') || '').toLowerCase();
              const rect = button.getBoundingClientRect();
              const disabled = button.disabled || button.getAttribute('aria-disabled') === 'true';
              return rect.width > 8 && rect.height > 8 && !disabled
                && (aria.includes('hold call') || aria.includes('mute call') || aria.includes('transfer'));
            });
            """
        ))
    except WebDriverException:
        return False


def answer(browser: GoogleVoiceBrowser, deadline: float) -> bool:
    """Answer a ringing Google Voice call, including suspected-spam incoming UI."""
    clicked = False
    while time.monotonic() < deadline:
        try:
            if clicked and _receiver_answered(browser):
                return True
            clicked_now = browser.driver.execute_script(
                """
                const wanted = ['answer call', 'answer', 'accept call', 'accept', 'pick up'];
                const nodes = [...document.querySelectorAll('button,[role="button"],gv-icon-button')];
                for (const el of nodes) {
                  const aria = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('data-tooltip') || '')).trim().toLowerCase();
                  const rect = el.getBoundingClientRect();
                  if (rect.width < 8 || rect.height < 8 || el.disabled) continue;
                  if (wanted.some(label => aria === label || aria.includes('answer call') || aria.includes('accept call'))) {
                    el.click();
                    return aria || 'answer';
                  }
                }
                return '';
                """
            )
            if clicked_now:
                clicked = True
        except WebDriverException:
            pass
        time.sleep(0.25)
    return bool(clicked and _receiver_answered(browser))


def play_and_receive(sender, receiver, clip: Path, recording: Path, stt: LocalWhisperSTT) -> dict:
    for _ in range(8):
        if not len(receiver.take()):
            break
    samples, rate = sf.read(clip, dtype="float32")
    sender.start_playback(samples, rate)
    frames = []
    deadline = time.monotonic() + len(samples) / rate + 1.0
    while time.monotonic() < deadline:
        data = receiver.take()
        if data.size:
            frames.append(data)
        time.sleep(0.035)
    pcm = np.concatenate(frames) if frames else np.empty(0, dtype=np.float32)
    sf.write(recording, pcm, 16000)
    return {"peak": round(float(np.max(np.abs(pcm), initial=0)), 4),
            "text": stt.transcribe(pcm, samplerate=16000)}


def check_realtime_reply(a, b, number, prompt, expected, reply, output, stt, config, *,
                         review_reply=True, check_capture=False, push_caller_capture=False, before_prompt=None,
                         reply_verifier=None, conversation_agent=None) -> dict:
    class TestAgent:
        def respond_to(self, text):
            matched = expected(text) if callable(expected) else expected in text.casefold()
            return reply if matched else "Could you say that again?"

        def should_end_call(self):
            return False

    session = CallSession(phone=number, contact_name="Internal RDP test")
    for state in (CallState.DIALING, CallState.RINGING, CallState.CONNECTED):
        session.transition(state)
    voice = RealtimeTTS(device_index=0, engine=config.tts_engine, voice=config.tts_voice,
                        piper_model_path=config.piper_model_path, piper_length_scale=config.piper_length_scale,
                        piper_noise_scale=config.piper_noise_scale, piper_noise_w_scale=config.piper_noise_w_scale,
                        audio_output=a.browser_audio.play)
    vad = None
    if conversation_agent is not None:
        from src.vad import VADConfig
        vad = VADConfig(speech_threshold=config.vad_threshold,
                        silence_trigger_frames=config.vad_silence_frames,
                        speech_trigger_frames=config.vad_speech_frames,
                        short_utterance_silence_frames=14)
    loop = ConversationLoop(
        capture_device_hint=f"browser:{a.profile_dir.name}", capture_factory=a.browser_audio.capture,
        vad_config=vad,
        tts=voice, agent=conversation_agent or TestAgent(), stt=stt, use_thinking_fillers=False, stream_llm_replies=False,
        recording_path=output / "agent.wav", diagnostics_path=output / "diagnostics.json",
        silence_does_not_end_call=True,
    )
    output.mkdir()
    worker = threading.Thread(target=loop.run, kwargs={"session": session, "auto_opening": False}, daemon=True)
    worker.start()
    caller_capture = None
    try:
        if not loop._response_active.wait(timeout=10) or loop.is_stopped():
            raise RuntimeError("The realtime conversation loop did not start listening")
        if push_caller_capture:
            caller_capture = b.browser_audio.capture(device_name_hint=f"browser:{b.profile_dir.name}")
            caller_capture.start()
            if not caller_capture.wait_ready():
                raise RuntimeError(f"The caller audio recorder did not start: {caller_capture.last_error}")
        else:
            for _ in range(8):
                if not len(b.browser_audio.take()):
                    break
        if check_capture:
            endpoints = (a.browser_audio, b.browser_audio)
            before = [endpoint.capture_stats() for endpoint in endpoints]
        samples, rate = sf.read(prompt, dtype="float32")
        if before_prompt is not None:
            before_prompt()
        b.browser_audio.start_playback(samples, rate)
        prompt_started_at = time.monotonic()
        speech_end = prompt_started_at + len(samples) / rate
        first_audio = None
        last_audio = None
        frames = []
        while time.monotonic() < speech_end + 20:
            data = caller_capture.read(timeout=0.08) if caller_capture is not None else b.browser_audio.take()
            if data is not None and data.size:
                frames.append(data)
                if np.max(np.abs(data)) >= 0.025:
                    last_audio = time.monotonic()
                    if first_audio is None:
                        first_audio = last_audio
            if last_audio is not None and time.monotonic() - last_audio >= 0.8:
                break
            if loop.is_stopped():
                break
            if caller_capture is None:
                time.sleep(0.04)
        capture = []
        if check_capture:
            capture = [endpoint.capture_stats() for endpoint in endpoints]
            for stats, baseline in zip(capture, before):
                for field in ('droppedBlocks', 'receivedSamples', 'concealedSamples', 'silentConcealedSamples'):
                    if stats[field] is not None:
                        stats[field] -= baseline[field]
        pcm = np.concatenate(frames) if frames else np.empty(0, dtype=np.float32)
        sf.write(output / "reply_received.wav", pcm, 16000)
        transcript = (reply_verifier or stt).transcribe(pcm, samplerate=16000) if review_reply else ""
        result = loop.diagnostics_snapshot()
        return {"input_stt": result["last_stt_text"], "reply_stt": transcript,
                "first_reply_seconds": round(first_audio - speech_end, 2) if first_audio is not None else None,
                "prompt_started_at": prompt_started_at,
                "first_reply_at": first_audio,
                "speech_end_to_segment_seconds": round(loop._first_segment_at - speech_end, 2) if loop._first_segment_at else None,
                "segment_to_stt_start_seconds": result["first_segment_to_stt_start_s"],
                "transcription_seconds": result["first_transcription_s"],
                "speech_end_to_stt_seconds": round(loop._first_stt_at - speech_end, 2) if loop._first_stt_at else None,
                "stt_to_reply_pcm_seconds": result["first_stt_to_reply_pcm_s"],
                "ending_state": session.state.value, "capture": capture}
    finally:
        loop.stop()
        if caller_capture is not None:
            caller_capture.stop()
        worker.join(timeout=8)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pair", action="append", nargs=2, required=True, metavar=("CALLER", "RECEIVER"))
    parser.add_argument("--dial", action="store_true", help="Call only the selected, enrolled Google Voice accounts")
    parser.add_argument("--agent-reply", action="store_true", help="Run a normal realtime conversation loop on each caller")
    args = parser.parse_args()
    profiles = [name for pair in args.pair for name in pair]
    if not 1 <= len(args.pair) <= 4 or len(set(profiles)) != len(profiles):
        parser.error("Select one to four pairs of distinct Google Voice profiles")
    rows = {row["profile_name"]: row for row in load_accounts() if row["enabled"]}
    numbers = {profile: callback_number_for_profile(profile) for profile in profiles}
    if any(profile not in rows or not numbers[profile] for profile in profiles) or len(set(numbers.values())) != len(profiles):
        parser.error("Each selected profile needs its own enrolled Google Voice number")

    output = runtime_base() / "logs" / "live_converse" / datetime.now().strftime("rdp_peer_%Y%m%d_%H%M%S")
    output.mkdir(parents=True, exist_ok=False)
    config = Config()
    if args.agent_reply:
        phrases = [("I have seven apples to discuss", "Seven apples. Yes, I heard seven apples clearly.", "apple"),
                   ("I have nine oranges to discuss", "Nine oranges. Yes, I heard nine oranges clearly.", "orange"),
                   ("I have six bananas to discuss", "Six bananas. Yes, I heard six bananas clearly.", "banana"),
                   ("I have five grapes to discuss", "Five grapes. Yes, I heard five grapes clearly.", "grape")]
    else:
        phrases = [("Blue truck seven apples", "Blue truck was heard", "blue truck"),
                   ("Green boat nine oranges", "Green boat was heard", "green boat"),
                   ("Yellow train six bananas", "Yellow train was heard", "yellow train"),
                   ("Purple bike five grapes", "Purple bike was heard", "purple bike")]
    phrases = phrases[:len(args.pair)]
    browsers = {}
    with acquire_line_session(), ExitStack() as cleanup:
        for profile in profiles:
            browser = GoogleVoiceBrowser(profile, headless=True, use_browser_audio=True)
            browser.line_route = rows[profile]
            cleanup.callback(browser.close)
            browser._launch_browser()
            if not browser.is_logged_in():
                raise RuntimeError(f"{profile} needs to sign in before testing")
            browser.driver.get("https://voice.google.com/u/0/calls")
            if browser._active_call_surface_present():
                raise RuntimeError(f"{profile} already has a call open")
            browsers[profile] = browser

        bridges = [browsers[profile].browser_audio for profile in profiles]
        capture_evidence = []
        isolation = check_browser_audio(bridges, capture_evidence=capture_evidence)
        evidence = {"profiles": profiles, "peaks": isolation, "capture": capture_evidence}
        report = output / "isolation.json"
        report.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        print(f"Browser audio isolation passed for {len(profiles)} profiles. Evidence: {report}", flush=True)
        if not args.dial:
            return 0
        for browser in browsers.values():
            browser.driver.get("https://voice.google.com/u/0/calls")
        time.sleep(2)

        stt = LocalWhisperSTT(config.stt_local_model, retry_count=1)
        stt.warm()
        agent_decoders = []
        if args.agent_reply:
            agent_decoders = [create_local_stt(config.stt_realtime_model, retry_count=1) for _ in args.pair]
            for decoder in agent_decoders:
                decoder.warm()
        clips = []
        for i, (question, reply, _) in enumerate(phrases[:len(args.pair)]):
            clips.append((
                save_tts_wav(question, output / f"{i+1}_prompt.wav", engine=config.tts_engine, voice=config.tts_voice),
                save_tts_wav(reply, output / f"{i+1}_reply.wav", engine=config.tts_engine, voice=config.tts_voice),
            ))
        for _, receiver in args.pair:
            allowed, reason = check_before_dial({"phone": numbers[receiver], "consent_type": "written", "states": "TX"})
            if not allowed:
                raise RuntimeError(f"{receiver} internal test is blocked: {reason}")

        connected = threading.Barrier(len(args.pair))

        def run_pair(i, pair):
            caller, receiver = pair
            a, b = browsers[caller], browsers[receiver]
            result = {"pair": pair, "dialed": False, "answered": False, "verified": False}
            reached_barrier = False
            try:
                with ThreadPoolExecutor(max_workers=1) as incoming:
                    response = incoming.submit(answer, b, time.monotonic() + 55)
                    result["dialed"] = a.dial_number(numbers[receiver], connect_timeout=30)
                    result["answered"] = response.result()
                print(f"{caller}/{receiver} dialed={result['dialed']} answered={result['answered']}", flush=True)
                if not result["dialed"] or not result["answered"]:
                    if not result["answered"]:
                        result["error"] = "receiver did not answer"
                    try:
                        connected.wait(timeout=80)
                    except threading.BrokenBarrierError:
                        pass
                    reached_barrier = True
                    return result
                result["connected_at"] = time.time()
                a.unmute_call_microphone()
                b.unmute_call_microphone()
                connected.wait(timeout=80)
                reached_barrier = True
                result["conversation_started_at"] = time.time()
                pair_marker = phrases[i][2]
                other_markers = [phrase[2] for index, phrase in enumerate(phrases) if index != i]
                if args.agent_reply:
                    result["agent"] = check_realtime_reply(
                        a, b, numbers[receiver], clips[i][0], pair_marker, phrases[i][1],
                        output / f"pair_{i + 1}", agent_decoders[i], config, check_capture=True,
                        reply_verifier=stt,
                    )
                    heard = result["agent"]
                    result["verified"] = all(
                        pair_marker in heard[key].casefold()
                        and not any(marker in heard[key].casefold() for marker in other_markers)
                        for key in ("input_stt", "reply_stt")
                    )
                    return result
                for name, sender, listener, clip in (
                    ("prompt", a, b, clips[i][0]), ("reply", b, a, clips[i][1]),
                ):
                    measure = play_and_receive(sender.browser_audio, listener.browser_audio, clip,
                                               output / f"{i+1}_{name}_received.wav", stt)
                    result[name] = measure
                    text = measure["text"].casefold()
                    if measure["peak"] < 0.01 or pair_marker not in text or any(marker in text for marker in other_markers):
                        return result
                result["verified"] = True
                return result
            except Exception as exc:
                result["error"] = str(exc)
                if not reached_barrier:
                    try:
                        connected.wait(timeout=5)
                    except threading.BrokenBarrierError:
                        pass
                return result
            finally:
                if "conversation_started_at" in result:
                    result["conversation_ended_at"] = time.time()
                (output / f"{i + 1}_result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
                for browser in (a, b):
                    try:
                        if browser.is_call_active():
                            browser.hangup_call()
                    except WebDriverException:
                        pass
                result["ended_at"] = time.time()

        samples = []
        stop_sampling = threading.Event()

        def sample_host():
            psutil.cpu_percent()
            while not stop_sampling.wait(1):
                samples.append({"at": time.time(), "cpu_percent": psutil.cpu_percent(),
                                "available_memory_mb": round(psutil.virtual_memory().available / 1024**2)})

        sampler = threading.Thread(target=sample_host, daemon=True)
        sampler.start()
        try:
            with ThreadPoolExecutor(max_workers=len(args.pair)) as pool:
                reports = list(pool.map(run_pair, range(len(args.pair)), args.pair))
        finally:
            stop_sampling.set()
            sampler.join()
    report = output / "summary.json"
    report.write_text(json.dumps(reports, indent=2), encoding="utf-8")
    if all("conversation_started_at" in row for row in reports):
        overlap_start = max(row["conversation_started_at"] for row in reports)
        overlap_end = min(row["conversation_ended_at"] for row in reports)
        overlapping = [sample for sample in samples if overlap_start + 1 <= sample["at"] <= overlap_end]
    else:
        overlap_start = overlap_end = 0
        overlapping = []
    metrics = {"concurrent_conversation_seconds": round(max(0, overlap_end - overlap_start), 2),
               "overlap_cpu_average_percent": round(sum(s["cpu_percent"] for s in overlapping) / len(overlapping), 1)
               if overlapping else None,
               "overlap_cpu_peak_percent": max((s["cpu_percent"] for s in overlapping), default=None),
               "overlap_minimum_available_memory_mb": min((s["available_memory_mb"] for s in overlapping), default=None),
               "samples": samples}
    (output / "host_metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(f"Peer-call evidence saved to {report}", flush=True)
    return int(not all(row["verified"] for row in reports))


if __name__ == "__main__":
    raise SystemExit(main())
