"""Record calls between temporary Chrome profiles over local WebRTC."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace

import numpy as np
import psutil
import soundfile as sf
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.rdp_peer_calls import check_realtime_reply
from src.browser_audio import BrowserAudio, install_browser_audio
from src.config import Config
from src.google_voice import _create_chrome_driver
from src.local_agent_batches import read_batch, run_dir, write_json
from src.paths import runtime_base
from src.realtime_tts import save_tts_wav
from src.stt import LocalWhisperSTT, create_local_stt


class CallPage(BaseHTTPRequestHandler):
    def do_GET(self):
        page = b'<!doctype html><title>Local WebRTC call check</title>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, *_):
        pass


def start_chrome(path, cleanup, driver_path):
    options = Options()
    for flag in ('--headless=new', '--disable-background-networking', '--disable-extensions',
                 '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
                 '--no-first-run', '--autoplay-policy=no-user-gesture-required',
                 f'--user-data-dir={path}'):
        options.add_argument(flag)
    driver = (webdriver.Chrome(service=Service(str(driver_path)), options=options)
              if driver_path else _create_chrome_driver(options))
    cleanup.callback(driver.quit)
    return driver


def open_line(path, url, cleanup, driver_path, *, caller_driver=None):
    if caller_driver is None:
        driver = start_chrome(path, cleanup, driver_path)
    else:
        driver = caller_driver
        driver.switch_to.new_window('tab')
    install_browser_audio(driver, path.name, local_test=True)
    driver.get(url)
    bridge = BrowserAudio(driver, path.name)
    cleanup.callback(bridge.close)
    if not bridge.verify():
        raise RuntimeError(f'{path.name}: virtual microphone did not open')
    return SimpleNamespace(profile_dir=path, browser_audio=bridge)


def connect(sender, receiver):
    a, b = sender.browser_audio, receiver.browser_audio
    setup = """(async () => {
        const stream = await navigator.mediaDevices.getUserMedia({audio: true});
        const pc = window.localTestPeer = new RTCPeerConnection({iceServers: []});
        pc.addTrack(stream.getAudioTracks()[0], stream);
        return true;
    })()"""
    description = """await pc.setLocalDescription(await pc[method]());
        if (pc.iceGatheringState !== 'complete') await new Promise((resolve, reject) => {
            const timeout = setTimeout(() => reject(new Error('ICE gathering timed out')), 4000);
            pc.addEventListener('icegatheringstatechange', () => {
                if (pc.iceGatheringState === 'complete') { clearTimeout(timeout); resolve(); }
            });
        });
        return pc.localDescription.toJSON();"""
    a.eval(setup)
    b.eval(setup)
    offer = a.eval(f"(async () => {{ const pc = localTestPeer, method = 'createOffer'; {description} }})()")
    answer = b.eval(f"(async () => {{ const pc = localTestPeer, method = 'createAnswer';"
                    f"await pc.setRemoteDescription({json.dumps(offer)}); {description} }})()")
    a.eval(f'localTestPeer.setRemoteDescription({json.dumps(answer)})')
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if all(bridge.eval('localTestPeer.connectionState') == 'connected' for bridge in (a, b)):
            return
        time.sleep(0.1)
    raise RuntimeError(f'{a.profile}/{b.profile}: local WebRTC did not connect')


def review(output, stt):
    pcm, rate = sf.read(output / 'reply_received.wav', dtype='float32')
    active = np.flatnonzero(np.abs(pcm) >= 0.025)
    if not active.size:
        return ''
    padding = rate // 4
    return stt.transcribe(pcm[max(0, active[0] - padding):active[-1] + padding], samplerate=rate)


def item_pattern(marker):
    return r'cocoa?\s*nut' if marker == 'coconut' else re.escape(marker)


def expected_phrase(phrase, marker, digit):
    word = phrase.split()[0]
    return re.compile(rf'\b(?:{word}|{digit})\s+{item_pattern(marker)}(?:s|es)?\b', re.IGNORECASE)


def host_process_times():
    return {
        process.pid: (process.info['name'], sum(process.info['cpu_times'][:2]))
        for process in psutil.process_iter(['name', 'cpu_times']) if process.info['cpu_times']
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stages', type=int, choices=range(1, 13), nargs='+', default=[3, 4])
    parser.add_argument('--driver', type=Path, help='Use a matching ChromeDriver already on this machine')
    parser.add_argument('--agent-labels', nargs='+', help='Names for the temporary Chrome agent profiles')
    parser.add_argument('--batch-id', help='Run a saved local workbook assignment')
    parser.add_argument('--conversation-agent', action='store_true',
                        help='Use the local conversation agent and model for synthetic order confirmations')
    parser.add_argument('--stt-model', help='Override the configured recognizer for the agent side')
    parser.add_argument('--settle-seconds', type=float, default=0,
                        help='Wait with the connected profiles idle before sending the test prompts')
    parser.add_argument('--turn-stagger-ms', type=float, default=0,
                        help='Space the test prompts while keeping all agent calls connected')
    parser.add_argument('--advance-cpu-limit', type=float, default=90.0,
                        help='Stop before the next stage if average host CPU is at least this percentage')
    caller_modes = parser.add_mutually_exclusive_group()
    caller_modes.add_argument('--shared-test-callers', action='store_true',
                              help='Reuse one Chrome for the test caller tabs')
    caller_modes.add_argument('--rtp-test-callers', action='store_true',
                              help='Use headless aiortc endpoints for the test callers')
    parser.add_argument('--push-test-callers', action='store_true',
                        help='Receive caller recordings through Chrome audio events')
    parser.add_argument('--shared-test-agents', action='store_true',
                        help='Use separate WebRTC tabs within one temporary agent browser for routing tests')
    args = parser.parse_args()
    agent_labels = args.agent_labels
    if agent_labels and (
        len(agent_labels) != max(args.stages)
        or len(set(agent_labels)) != len(agent_labels)
        or any(not re.fullmatch(r'gv_\d+', label) for label in agent_labels)
    ):
        parser.error('Provide one distinct gv_N label per agent in the largest stage')
    if args.driver and not args.driver.is_file():
        parser.error(f'ChromeDriver was not found at {args.driver}')
    if not 0 < args.advance_cpu_limit <= 100:
        parser.error('The CPU limit must be greater than zero and at most 100')
    if not 0 <= args.settle_seconds <= 60:
        parser.error('The idle wait must be between zero and 60 seconds')
    if not 0 <= args.turn_stagger_ms <= 3000:
        parser.error('The prompt spacing must be between zero and 3000 milliseconds')
    if args.push_test_callers and args.rtp_test_callers:
        parser.error('Pushed caller recordings require Chrome test callers')
    if args.shared_test_agents and (not args.shared_test_callers or args.batch_id):
        parser.error('Shared agent tabs require shared test callers and synthetic prompts')
    if args.conversation_agent:
        from src.script_engine import active_script_id
        if args.batch_id or active_script_id() or os.getenv("LLAMA_SERVER_URL", "").strip():
            parser.error("Conversation tests require synthetic prompts, no active script and an in-process model")
    batch = read_batch(args.batch_id) if args.batch_id else None
    if batch and (list(batch['assignments']) != agent_labels or args.stages != [len(agent_labels)] or args.turn_stagger_ms):
        parser.error('Batch stages and profile labels must match the saved assignment')
    root = (run_dir(args.batch_id) if batch else
            runtime_base() / 'logs' / 'local_peer_calls' / datetime.now().strftime('%Y%m%d_%H%M%S'))
    if not batch:
        root.mkdir(parents=True, exist_ok=False)
    print(f'Recordings: {root}', flush=True)
    config = Config()
    prompts = [('seven apples', 'apple', '7'), ('nine oranges', 'orange', '9'),
               ('six bananas', 'banana', '6'), ('five grapes', 'grape', '5'),
               ('three lemons', 'lemon', '3'), ('eight peaches', 'peach', '8'),
               ('four tomatoes', 'tomato', '4'), ('two coconuts', 'coconut', '2'),
               ('ten carrots', 'carrot', '10'), ('eleven mangoes', 'mango', '11'),
               ('twelve plums', 'plum', '12'), ('thirteen onions', 'onion', '13')]
    passed = True
    model = args.stt_model or config.stt_realtime_model
    decoders = [create_local_stt(model, retry_count=1) for _ in range(max(args.stages))]
    for decoder in decoders:
        decoder.warm()
    verifier = LocalWhisperSTT('tiny', retry_count=1)
    verifier.warm()
    def make_agent():
        from src.conversation_agent import ConversationAgent
        return ConversationAgent(
            api_key="", backend="local", live=True, agent_name="Jo", company_name="Market",
            company_context="Confirm fruit orders. Repeat only the exact quantity and fruit requested, in one short sentence.",
        )

    if args.conversation_agent:
        make_agent().warm_live_prompt()
    clips = []
    for i, (phrase, marker, digit) in enumerate(prompts[:max(args.stages)]):
        for _ in range(4):
            text = f'Can you confirm my order for {phrase}?' if args.conversation_agent else f'I have {phrase} to discuss.'
            clip = save_tts_wav(text, root / f'prompt_{i + 1}.wav', engine='piper')
            samples, rate = sf.read(clip, dtype='float32')
            if expected_phrase(phrase, marker, digit).search(verifier.transcribe(samples, samplerate=rate)):
                clips.append(clip)
                break
        else:
            raise RuntimeError(f'Could not generate a clean reference prompt for {phrase}')
    lines = []
    with TemporaryDirectory(prefix='voxyrn-local-calls-', ignore_cleanup_errors=True) as profiles, ExitStack() as cleanup:
        server = cleanup.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), CallPage))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cleanup.callback(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}/'
        caller_driver = (start_chrome(Path(profiles) / 'test_callers', cleanup, args.driver)
                         if args.shared_test_callers else None)
        agent_driver = (start_chrome(Path(profiles) / 'test_agents', cleanup, args.driver)
                        if args.shared_test_agents else None)
        caller_loop = None
        if args.rtp_test_callers:
            from scripts.local_rtp_caller import CallerLoop

            caller_loop = CallerLoop()
            cleanup.callback(caller_loop.close)
        with ThreadPoolExecutor(max_workers=3) as pool:
            for count in sorted(set(args.stages)):
                stage = root / f'{count}_calls'
                stage.mkdir()
                previous_pairs = len(lines) // 2
                paths = []
                for i in range(previous_pairs, count):
                    agent_name = agent_labels[i] if agent_labels else f'local_{2 * i + 1}'
                    paths.extend((Path(profiles) / agent_name, Path(profiles) / f'local_{2 * i + 2}'))
                if agent_driver is not None:
                    for agent_path, caller_path in zip(paths[::2], paths[1::2]):
                        if psutil.virtual_memory().available < 1024 ** 3:
                            print('Stopping before the next pair: under 1 GiB of RAM available', flush=True)
                            return 1
                        agent = open_line(agent_path, url, cleanup, args.driver, caller_driver=agent_driver)
                        caller = open_line(caller_path, url, cleanup, args.driver, caller_driver=caller_driver)
                        lines.extend((agent, caller))
                elif caller_loop is not None:
                    agents = pool.map(lambda path: open_line(path, url, cleanup, args.driver), paths[::2])
                    for agent, path in zip(agents, paths[1::2]):
                        caller = caller_loop.open(path.name)
                        lines.extend((agent, SimpleNamespace(profile_dir=path, browser_audio=caller)))
                elif caller_driver is None:
                    lines.extend(pool.map(lambda path: open_line(path, url, cleanup, args.driver), paths))
                else:
                    agents = pool.map(lambda path: open_line(path, url, cleanup, args.driver), paths[::2])
                    for agent, path in zip(agents, paths[1::2]):
                        caller = open_line(path, url, cleanup, args.driver, caller_driver=caller_driver)
                        lines.extend((agent, caller))
                pairs = list(zip(lines[::2], lines[1::2]))
                new_pairs = pairs[previous_pairs:]
                if caller_loop is not None:
                    list(pool.map(lambda pair: pair[1].browser_audio.connect(pair[0].browser_audio), new_pairs))
                else:
                    list(pool.map(lambda pair: connect(*pair), new_pairs))
                print(f'{count} independent local WebRTC pairs connected', flush=True)
                if args.settle_seconds:
                    time.sleep(args.settle_seconds)
                start = threading.Barrier(count)
                prompt_start = 0.0

                def choose_prompt_start():
                    nonlocal prompt_start
                    prompt_start = time.monotonic() + 0.1

                prompt_barrier = threading.Barrier(count, action=choose_prompt_start)

                def wait_for_prompt(i):
                    prompt_barrier.wait(timeout=20)
                    delay = prompt_start + i * args.turn_stagger_ms / 1000 - time.monotonic()
                    if delay > 0:
                        time.sleep(delay)

                def record_one(i, directory):
                    phrase, expected, digit = prompts[i]
                    agent = make_agent() if args.conversation_agent else None
                    result = check_realtime_reply(*pairs[i], '', clips[i], expected_phrase(phrase, expected, digit).search,
                                                  f'Yes, I heard {phrase} clearly.', directory, decoders[i], config,
                                                  review_reply=False, check_capture=True, conversation_agent=agent,
                                                  push_caller_capture=args.push_test_callers,
                                                  before_prompt=(lambda: wait_for_prompt(i)) if not batch else None)
                    if agent:
                        result["model_fallback"] = bool(agent._llm_failures)
                        result["agent_text"] = agent._history[-1]["content"] if agent._history else ""
                    result['profiles'] = [line.profile_dir.name for line in pairs[i]]
                    return result

                def call(i):
                    start.wait(timeout=15)
                    if not batch:
                        directory = stage / f'pair_{i + 1}'
                        return [(i, directory, record_one(i, directory))]
                    profile = agent_labels[i]
                    records = []
                    for contact in batch['assignments'][profile]:
                        directory = root / contact['id']
                        try:
                            result = record_one(i, directory)
                            result.update(profile=profile, status='recorded')
                        except Exception as exc:
                            directory.mkdir(exist_ok=True)
                            result = {'profile': profile, 'status': 'failed', 'verified': False,
                                      'error': str(exc), 'first_reply_seconds': None}
                        write_json(directory / 'result.json', result)
                        records.append((i, directory, result))
                    return records

                cpu = []
                process_cpu = []
                system_cpu = []
                stop_sampling = threading.Event()

                def sample_host():
                    main_process = psutil.Process()
                    processes = [main_process, *main_process.children(recursive=True)]
                    names = {}
                    for process in processes:
                        try:
                            names[process] = process.name().lower()
                            process.cpu_percent()
                        except psutil.Error:
                            pass
                    psutil.cpu_percent()
                    psutil.cpu_times_percent()
                    while not stop_sampling.wait(1):
                        cpu.append((time.monotonic(), psutil.cpu_percent()))
                        system_cpu.append(psutil.cpu_times_percent()._asdict())
                        totals = {}
                        for process, name in names.items():
                            try:
                                totals[name] = totals.get(name, 0.0) + process.cpu_percent() / psutil.cpu_count()
                            except psutil.Error:
                                pass
                        process_cpu.append({name: round(value, 1) for name, value in totals.items()})

                sampler = threading.Thread(target=sample_host, daemon=True)
                host_before = host_process_times()
                started_at = time.monotonic()
                sampler.start()
                try:
                    with ThreadPoolExecutor(max_workers=count) as calls:
                        records = [record for group in calls.map(call, range(count)) for record in group]
                finally:
                    stop_sampling.set()
                    sampler.join()
                elapsed = time.monotonic() - started_at
                host_by_name = {}
                for pid, (name, seconds) in host_process_times().items():
                    before_name, before_seconds = host_before.get(pid, (name, 0))
                    delta = seconds - before_seconds if before_name == name else seconds
                    host_by_name[name] = host_by_name.get(name, 0) + max(0, delta)
                results = [result for _, _, result in records]
                prompt_started = min((result['prompt_started_at'] for result in results if 'prompt_started_at' in result), default=0)
                last_reply = max((result.get('first_reply_at') or 0 for result in results), default=0)
                exchange_cpu = [value for at, value in cpu if prompt_started + 1 <= at <= last_reply]
                stage_cpu = [value for _, value in cpu]
                (stage / 'host_metrics.json').write_text(
                    json.dumps({'stt_model': model, 'shared_test_callers': args.shared_test_callers,
                                'conversation_agent': args.conversation_agent,
                                'shared_test_agents': args.shared_test_agents,
                                'available_mib_after_exchange': psutil.virtual_memory().available // 2**20,
                                'settle_seconds': args.settle_seconds,
                                'turn_stagger_ms': args.turn_stagger_ms,
                                'rtp_test_callers': args.rtp_test_callers,
                                'push_test_callers': args.push_test_callers,
                                'cpu_percent': stage_cpu, 'speech_exchange_cpu_percent': exchange_cpu,
                                'process_cpu_percent': process_cpu,
                                'cpu_times_percent': system_cpu,
                                'stage_cpu_by_process': {name: round(100 * seconds / elapsed / psutil.cpu_count(), 1)
                                                         for name, seconds in host_by_name.items() if seconds >= 0.1}}),
                    encoding='utf-8',
                )
                for i, directory, result in records:
                    if result.get('status') == 'failed':
                        continue
                    result['reply_stt'] = review(directory, verifier)
                    phrase, expected, digit = prompts[i]
                    required_text = expected_phrase(phrase, expected, digit)
                    other = [re.compile(item_pattern(marker), re.IGNORECASE)
                             for j, (_, marker, _) in enumerate(prompts[:count]) if i != j]
                    result['verified'] = all(
                        required_text.search(text) and not any(pattern.search(text) for pattern in other)
                        for text in (result['input_stt'], result['reply_stt'])
                    )
                    if batch:
                        result['status'] = 'verified' if result['verified'] else 'failed verification'
                        write_json(directory / 'result.json', result)
                passed = passed and all(result['verified'] for result in results)
                summary = stage / 'summary.json'
                summary.write_text(json.dumps(results, indent=2), encoding='utf-8')
                for result in results:
                    status = 'verified' if result['verified'] else 'failed verification'
                    latency = result['first_reply_seconds']
                    timing = f' in {latency:.2f}s' if latency is not None else ''
                    print(f"{result.get('profile') or result['profiles'][0]} {status}{timing}", flush=True)
                print(f"{sum(result['verified'] for result in results)}/{len(results)} exchanges verified. Results: {summary}",
                      flush=True)
                if not passed:
                    break
                samples = exchange_cpu or stage_cpu
                if count < max(args.stages) and samples and sum(samples) / len(samples) >= args.advance_cpu_limit:
                    print(f'Stopped after {count} calls because CPU averaged {sum(samples) / len(samples):.1f}%', flush=True)
                    return 1
    return int(not passed)


if __name__ == '__main__':
    raise SystemExit(main())
