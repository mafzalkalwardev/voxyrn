"""Measure simultaneous local Chrome WebRTC sessions without using accounts or dialing."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
import time

import psutil
from selenium import webdriver
from selenium.webdriver.chrome.service import Service


START_AUDIO = """
const done = arguments[0];
(async () => {
    const context = new AudioContext({sinkId: {type: 'none'}});
    await context.resume();
    const peers = [new RTCPeerConnection(), new RTCPeerConnection()];
    for (const [i, peer] of peers.entries()) {
        const remote = peers[1 - i];
        const pending = [];
        peer.onicecandidate = ({candidate}) => {
            if (!candidate) return;
            if (remote.remoteDescription) remote.addIceCandidate(candidate).catch(console.error);
            else pending.push(candidate);
        };
        remote.addEventListener('signalingstatechange', () => {
            if (!remote.remoteDescription) return;
            for (const candidate of pending.splice(0)) remote.addIceCandidate(candidate).catch(console.error);
        });
        const tone = context.createOscillator();
        const stream = context.createMediaStreamDestination();
        tone.frequency.value = 600 + i * 100;
        tone.connect(stream);
        tone.start();
        peer.addTrack(stream.stream.getAudioTracks()[0], stream.stream);
    }
    await peers[0].setLocalDescription(await peers[0].createOffer());
    await peers[1].setRemoteDescription(peers[0].localDescription);
    await peers[1].setLocalDescription(await peers[1].createAnswer());
    await peers[0].setRemoteDescription(peers[1].localDescription);
    window.testPeers = peers;
    done({ok: true});
})().catch(error => done({error: String(error)}));
"""

READ_AUDIO = """
const done = arguments[0];
Promise.all(window.testPeers.map(async peer => {
    const stats = [...(await peer.getStats()).values()];
    const audio = stats.find(row => row.type === 'inbound-rtp' && row.kind === 'audio');
    return {state: peer.connectionState, received: audio?.packetsReceived ?? 0,
        lost: audio?.packetsLost ?? 0, jitterMs: (audio?.jitter ?? 0) * 1000};
})).then(done, error => done({error: String(error)}));
"""


def launch(driver_path: Path, profile: Path, url: str):
    options = webdriver.ChromeOptions()
    for flag in (
        "--headless=new", "--disable-background-networking", "--no-first-run",
        "--disable-background-timer-throttling", "--autoplay-policy=no-user-gesture-required",
        f"--user-data-dir={profile}",
    ):
        options.add_argument(flag)
    browser = webdriver.Chrome(service=Service(str(driver_path)), options=options)
    try:
        browser.set_script_timeout(15)
        browser.get(url)
        result = browser.execute_async_script(START_AUDIO)
        if not result.get("ok"):
            raise RuntimeError(result.get("error", "WebRTC setup failed"))
        return browser
    except BaseException:
        browser.quit()
        raise


def measure(browsers, pool: ThreadPoolExecutor, seconds: int) -> dict:
    def read(browser):
        result = browser.execute_async_script(READ_AUDIO)
        if not isinstance(result, list):
            raise RuntimeError(result.get("error", "WebRTC statistics unavailable"))
        return result

    before = list(pool.map(read, browsers))
    cpu_samples = [psutil.cpu_percent(interval=1) for _ in range(seconds)]
    after = list(pool.map(read, browsers))
    directions = [
        (start, end) for old, new in zip(before, after) for start, end in zip(old, new)
    ]
    advancing = [end["received"] - start["received"] for start, end in directions]
    return {
        "browsers": len(browsers),
        "active_directions": sum(
            count > 0 and end["state"] == "connected"
            for count, (_, end) in zip(advancing, directions)
        ),
        "min_received_packets": min(advancing),
        "lost_packets": sum(max(0, end["lost"] - start["lost"]) for start, end in directions),
        "max_jitter_ms": round(max(end["jitterMs"] for _, end in directions), 1),
        "mean_cpu_pct": round(mean(cpu_samples), 1),
        "peak_cpu_pct": max(cpu_samples),
        "available_ram_gib": round(psutil.virtual_memory().available / 1024**3, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, required=True)
    parser.add_argument("--stages", type=int, nargs="+", default=[2, 4, 8])
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if min(args.stages) < 1 or args.seconds < 1:
        parser.error("Stages and sampling seconds must be positive")

    results = []
    browsers = []
    error = ""
    idle_cpu = round(mean(psutil.cpu_percent(interval=1) for _ in range(3)), 1)
    idle_ram = round(psutil.virtual_memory().available / 1024**3, 2)
    with TemporaryDirectory(prefix="voxyrn-capacity-", ignore_cleanup_errors=True) as temporary:
        with ThreadPoolExecutor(max_workers=4) as pool:
            try:
                for target in sorted(set(args.stages)):
                    jobs = [pool.submit(launch, args.driver, Path(temporary) / str(index),
                                        "http://127.0.0.1:8000/healthz")
                            for index in range(len(browsers), target)]
                    for job in jobs:
                        try:
                            browsers.append(job.result())
                        except Exception as exc:
                            error = f"Chrome launch failed at stage {target}: {type(exc).__name__}"
                    if error:
                        break
                    time.sleep(3)
                    stage = measure(browsers, pool, args.seconds)
                    results.append(stage)
                    print(json.dumps(stage), flush=True)
                    if stage["active_directions"] < 2 * target:
                        error = f"Some WebRTC directions stalled at stage {target}"
                        break
                    if stage["available_ram_gib"] < 2.5 or stage["mean_cpu_pct"] >= 85:
                        error = f"Stopped increasing load after stage {target} to preserve host headroom"
                        break
            finally:
                for browser in browsers:
                    try:
                        browser.quit()
                    except Exception:
                        pass

    report = {"test": "local Chrome and synthetic two-way WebRTC", "seconds_per_stage": args.seconds,
              "idle_cpu_pct": idle_cpu, "idle_available_ram_gib": idle_ram,
              "stages": results, "error": error}
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if error:
        print(error, flush=True)
    return bool(error)


if __name__ == "__main__":
    raise SystemExit(main())
