"""Per-tab virtual microphone and WebRTC receive audio for a headless Chrome line."""
from __future__ import annotations

import base64
from contextlib import ExitStack, closing
import json
import threading
import time
from urllib.parse import urlparse
from urllib.request import urlopen

import numpy as np
import websocket


_BRIDGE = r"""
(() => {
    if (!HOSTS.includes(location.hostname) || !navigator.mediaDevices || window.top !== window) return;
    const ctx = new AudioContext({sampleRate: 16000, sinkId: {type: 'none'}});
    const microphone = ctx.createMediaStreamDestination();
    const inbound = ctx.createGain();
    const silence = ctx.createConstantSource();
    silence.offset.value = 0;
    silence.connect(inbound);
    silence.start();
    const queue = [];
    let publishCapture = false;
    let dropped = 0;
    let captureBackend;
    const encode = chunks => btoa(chunks.map(chunk => String.fromCharCode(...chunk)).join(''));
    const enqueue = buffer => {
        queue.push(new Uint8Array(buffer));
        if (publishCapture && queue.length >= 3) {
            window.__voxyrnCaptureBlock(`${Date.now()}:${encode(queue.splice(0, 3))}`);
            return;
        }
        if (queue.length > 64) { queue.shift(); dropped++; }
    };
    const captureReady = (async () => {
        let recorder;
        if (ctx.audioWorklet) {
            const source = `class VoxyrnRecorder extends AudioWorkletProcessor {
                constructor() { super(); this.pcm = new Int16Array(512); this.offset = 0; }
                process(inputs) {
                    const channel = inputs[0][0];
                    if (!channel) return true;
                    for (const value of channel) {
                        this.pcm[this.offset++] = Math.max(-32768, Math.min(32767, value * 32768));
                        if (this.offset === this.pcm.length) {
                            const buffer = this.pcm.buffer;
                            this.port.postMessage(buffer, [buffer]);
                            this.pcm = new Int16Array(512);
                            this.offset = 0;
                        }
                    }
                    return true;
                }
            } registerProcessor('voxyrn-recorder', VoxyrnRecorder);`;
            const module = URL.createObjectURL(new Blob([source], {type: 'text/javascript'}));
            try {
                await ctx.audioWorklet.addModule(module);
                recorder = new AudioWorkletNode(ctx, 'voxyrn-recorder', {channelCount: 1, channelCountMode: 'explicit'});
                recorder.port.onmessage = event => enqueue(event.data);
                captureBackend = 'audio-worklet';
            } catch (_) {
                // Some pages restrict local worklet modules through their content security policy.
            } finally {
                URL.revokeObjectURL(module);
            }
        }
        if (!recorder) {
            recorder = ctx.createScriptProcessor(512, 1, 1);
            recorder.onaudioprocess = event => {
                const input = event.inputBuffer.getChannelData(0);
                const pcm = new Int16Array(input.length);
                for (let i = 0; i < input.length; i++) pcm[i] = Math.max(-32768, Math.min(32767, input[i] * 32768));
                enqueue(pcm.buffer);
            };
            captureBackend = 'script-processor';
        }
        inbound.connect(recorder);
        recorder.connect(ctx.destination);
    })();
    const media = navigator.mediaDevices;
    const originalEnumerate = media.enumerateDevices.bind(media);
    const originalCapture = media.getUserMedia.bind(media);
    const device = (kind, deviceId, label) => ({kind, deviceId, label, groupId: LINE,
        toJSON() { return {kind, deviceId, label, groupId: LINE}; }});
    media.enumerateDevices = async () => {
        const other = (await originalEnumerate()).filter(d => !d.kind.startsWith('audio'));
        return [device('audioinput', LINE, 'Voxyrn ' + LINE + ' Mic'),
                device('audiooutput', 'default', 'Voxyrn ' + LINE + ' Speaker'), ...other];
    };
    const assigned = new WeakSet();
    media.getUserMedia = async constraints => {
        if (!constraints?.audio || constraints.video) return originalCapture(constraints);
        const exact = constraints.audio?.deviceId?.exact;
        if (exact && ![exact].flat().some(id => id === LINE || id === 'default')) {
            throw new DOMException('This line has its own microphone', 'OverconstrainedError');
        }
        await captureReady;
        await ctx.resume();
        const track = microphone.stream.getAudioTracks()[0].clone();
        track.contentHint = 'speech';
        const settings = track.getSettings.bind(track);
        track.getSettings = () => ({...settings(), deviceId: LINE, groupId: LINE});
        assigned.add(track);
        return new MediaStream([track]);
    };
    const peers = new Set();
    const NativePeer = window.RTCPeerConnection;
    class RoutedPeer extends NativePeer {
        constructor(...args) {
            super(...args);
            peers.add(this);
            this.addEventListener('track', ({track, receiver}) => {
                if (track.kind !== 'audio') return;
                // Leave room for scheduling pauses when several Chrome lines decode at once.
                if ('jitterBufferTarget' in receiver) receiver.jitterBufferTarget = 80;
                const stream = new MediaStream([track]);
                const element = new Audio();
                element.srcObject = stream;
                element.muted = true;
                element.play().catch(() => {});
                const source = ctx.createMediaStreamSource(stream);
                source.connect(inbound);
                const detach = () => { source.disconnect(); element.pause(); element.srcObject = null; };
                track.addEventListener('ended', detach, {once: true});
                this.addEventListener('connectionstatechange', () => {
                    if (this.connectionState === 'closed' || this.connectionState === 'failed') detach();
                });
            });
        }
        close() { peers.delete(this); return super.close(); }
    }
    window.RTCPeerConnection = RoutedPeer;
    if (window.webkitRTCPeerConnection === NativePeer) window.webkitRTCPeerConnection = RoutedPeer;
    let playback;
    window.__voxyrnAudio = {
        line: LINE,
        async ready() { await captureReady; await ctx.resume(); return ctx.state === 'running'; },
        async verify() {
            const stream = await media.getUserMedia({audio: {deviceId: {exact: LINE}}});
            const track = stream.getAudioTracks()[0];
            const ok = assigned.has(track) && track.readyState === 'live' && track.getSettings().deviceId === LINE;
            track.stop();
            return ok;
        },
        take() {
            return encode(queue.splice(0, 12));
        },
        sendCaptureEvents(enable) {
            if (enable && typeof window.__voxyrnCaptureBlock !== 'function') return false;
            if (enable && !publishCapture) queue.length = 0;
            publishCapture = enable;
            return true;
        },
        async captureStats() {
            const stats = {backend: captureBackend, droppedBlocks: dropped, receivedSamples: 0,
                           concealedSamples: 0, silentConcealedSamples: 0};
            for (const peer of peers) {
                for (const report of (await peer.getStats()).values()) {
                    if (report.type !== 'inbound-rtp' || report.kind !== 'audio') continue;
                    stats.receivedSamples += report.totalSamplesReceived || 0;
                    stats.concealedSamples += report.concealedSamples || 0;
                    stats.silentConcealedSamples += report.silentConcealedSamples || 0;
                }
            }
            return stats;
        },
        stop() { if (playback) { playback.stop(); playback = null; } },
        async play(encoded, rate) {
            await ctx.resume();
            this.stop();
            const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0));
            const pcm = new Int16Array(bytes.buffer);
            const audio = ctx.createBuffer(1, pcm.length, rate);
            audio.getChannelData(0).set(Float32Array.from(pcm, sample => sample / 32768));
            const node = ctx.createBufferSource();
            node.buffer = audio;
            node.connect(microphone);
            playback = node;
            node.onended = () => { node.disconnect(); if (playback === node) playback = null; };
            node.start();
            return true;
        },
        async startProbe() {
            const a = new RoutedPeer(), b = new RoutedPeer();
            const stream = await media.getUserMedia({audio: true});
            a.addTrack(stream.getAudioTracks()[0], stream);
            await a.setLocalDescription(await a.createOffer());
            await new Promise(resolve => {
                if (a.iceGatheringState === 'complete') resolve();
                else a.addEventListener('icegatheringstatechange', () => {
                    if (a.iceGatheringState === 'complete') resolve();
                });
            });
            await b.setRemoteDescription(a.localDescription);
            await b.setLocalDescription(await b.createAnswer());
            await new Promise(resolve => {
                if (b.iceGatheringState === 'complete') resolve();
                else b.addEventListener('icegatheringstatechange', () => {
                    if (b.iceGatheringState === 'complete') resolve();
                });
            });
            await a.setRemoteDescription(b.localDescription);
            this.probeStats = async () => Promise.all([a, b].map(async peer => ({
                state: peer.connectionState, streams: [...(await peer.getStats()).values()]
                    .filter(row => ['inbound-rtp', 'outbound-rtp', 'media-source'].includes(row.type))
                    .map(row => ({type: row.type, packets: row.packetsSent ?? row.packetsReceived,
                                  level: row.audioLevel, total: row.totalAudioEnergy}))
            })));
            this.endProbe = () => { a.close(); b.close(); stream.getTracks().forEach(track => track.stop()); queue.length = 0; };
            const until = performance.now() + 3500;
            while ((a.connectionState !== 'connected' || b.connectionState !== 'connected') && performance.now() < until) {
                await new Promise(resolve => setTimeout(resolve, 50));
            }
            if (a.connectionState !== 'connected' || b.connectionState !== 'connected') {
                throw new Error('Local WebRTC probe did not connect');
            }
            return true;
        }
    };
})();
"""


def install_browser_audio(driver, profile: str, *, local_test: bool = False) -> None:
    hosts = ["voice.google.com", "127.0.0.1"] if local_test else ["voice.google.com"]
    script = f"(() => {{const HOSTS = {json.dumps(hosts)}, LINE = {json.dumps(profile)};\n{_BRIDGE}\n}})()"
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": script})


class BrowserAudio:
    def __init__(self, driver, profile: str):
        address = driver.capabilities["goog:chromeOptions"]["debuggerAddress"]
        url = urlparse(f"http://{address}")
        if url.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Chrome audio requires a local DevTools endpoint")
        with urlopen(f"{url.geturl()}/json/list", timeout=5) as response:
            tabs = json.load(response)
        handle = driver.current_window_handle
        tab = next((item for item in tabs if item.get("id") == handle), None)
        if tab is None:
            raise RuntimeError(f"Could not find {profile}'s current Chrome tab")
        self._websocket_url = tab["webSocketDebuggerUrl"]
        self._ws = websocket.create_connection(self._websocket_url, timeout=6, suppress_origin=True)
        self._lock = threading.Lock()
        self._sequence = 0
        self.profile = profile
        self.output_peak = 0.0
        self.probe_peak: float | None = None
        self.max_capture_event_lag_ms = 0.0

    def close(self) -> None:
        self._ws.close()

    def eval(self, script: str):
        with self._lock:
            self._sequence += 1
            request = self._sequence
            self._ws.send(json.dumps({"id": request, "method": "Runtime.evaluate", "params": {
                "expression": script, "awaitPromise": True, "returnByValue": True,
            }}))
            while True:
                reply = json.loads(self._ws.recv())
                if reply.get("id") == request:
                    break
        result = reply.get("result", {})
        if "error" in reply or "exceptionDetails" in result:
            raise RuntimeError(f"{self.profile}: browser audio failed: {result.get('exceptionDetails') or reply['error']}")
        return result.get("result", {}).get("value")

    def verify(self) -> bool:
        return bool(self.eval("window.__voxyrnAudio?.verify()"))

    def capture_stats(self) -> dict:
        stats = self.eval("window.__voxyrnAudio.captureStats()")
        stats["maxCaptureEventLagMs"] = round(self.max_capture_event_lag_ms, 1)
        return stats

    def take(self) -> np.ndarray:
        payload = self.eval("window.__voxyrnAudio?.take()")
        if payload is None:
            raise RuntimeError(f"{self.profile}: browser audio bridge disappeared")
        pcm = base64.b64decode(payload)
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768

    def start_playback(self, audio, rate: int) -> None:
        pcm = (np.clip(np.asarray(audio), -1, 0.99997) * 32768).astype("<i2")
        encoded = base64.b64encode(pcm.tobytes()).decode("ascii")
        if not self.eval(f"window.__voxyrnAudio?.play({json.dumps(encoded)}, {int(rate)})"):
            raise RuntimeError(f"{self.profile}: virtual microphone is unavailable")

    def play(self, audio, rate: int, stop_event: threading.Event) -> None:
        self.output_peak = max(self.output_peak, float(np.max(np.abs(audio), initial=0)))
        self.start_playback(audio, rate)
        if stop_event.wait(len(audio) / rate):
            self.eval("window.__voxyrnAudio?.stop()")

    def capture_frames(self, frame_size: int, stop_event: threading.Event):
        pending = np.empty(0, dtype=np.float32)
        self.max_capture_event_lag_ms = 0.0
        with closing(websocket.create_connection(self._websocket_url, timeout=3, suppress_origin=True)) as feed:
            feed.send(json.dumps({"id": 1, "method": "Runtime.addBinding",
                                  "params": {"name": "__voxyrnCaptureBlock"}}))
            reply = json.loads(feed.recv())
            if "error" in reply or not self.eval("window.__voxyrnAudio?.sendCaptureEvents(true)"):
                raise RuntimeError(f"{self.profile}: Chrome audio event feed is unavailable")
            feed.settimeout(0.25)
            try:
                while not stop_event.is_set():
                    try:
                        message = json.loads(feed.recv())
                    except websocket.WebSocketTimeoutException:
                        continue
                    if message.get("method") != "Runtime.bindingCalled":
                        continue
                    event = message["params"]
                    if event["name"] != "__voxyrnCaptureBlock":
                        continue
                    emitted_at, payload = event["payload"].split(":", 1)
                    self.max_capture_event_lag_ms = max(self.max_capture_event_lag_ms, time.time() * 1000 - int(emitted_at))
                    pcm = base64.b64decode(payload, validate=True)
                    chunk = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                    pending = np.concatenate((pending, chunk))
                    while len(pending) >= frame_size:
                        yield pending[:frame_size]
                        pending = pending[frame_size:]
            finally:
                try:
                    self.eval("window.__voxyrnAudio?.sendCaptureEvents(false)")
                except (RuntimeError, websocket.WebSocketException):
                    pass

    def capture(self, **kwargs):
        from src.audio_capture import AudioCapture

        return AudioCapture(browser_audio=self, **kwargs)


def check_browser_audio(bridges: list[BrowserAudio], *, capture_evidence: list[dict] | None = None) -> list:
    """Send a distinct tone through each line's real WebRTC sender and receiver."""
    from concurrent.futures import ThreadPoolExecutor

    count = len(bridges)
    if not 2 <= count <= 8 or len({bridge.profile for bridge in bridges}) != count:
        raise RuntimeError("The browser-audio isolation check needs two to eight independent profiles")
    frequencies = 625 + 250 * np.arange(count)
    try:
        with ThreadPoolExecutor(max_workers=count) as pool:
            verified = list(pool.map(lambda bridge: bridge.verify(), bridges))
            if not all(verified):
                raise RuntimeError("A Chrome line did not open its assigned browser microphone")
            list(pool.map(lambda bridge: bridge.eval("window.__voxyrnAudio.startProbe()"), bridges))
        size = 512
        window = np.hanning(size)
        peaks = np.zeros((count, count))
        with ExitStack() as captures:
            receivers = [bridge.capture(device_name_hint=f"browser:{bridge.profile}", frame_ms=32)
                         for bridge in bridges]
            for receiver in receivers:
                captures.callback(receiver.stop)
                receiver.start()
            for bridge, receiver in zip(bridges, receivers):
                if not receiver.wait_ready():
                    raise RuntimeError(f"{bridge.profile}: browser capture did not start: {receiver.last_error}")
            before = [bridge.capture_stats() for bridge in bridges] if capture_evidence is not None else []
            for sender, (bridge, frequency) in enumerate(zip(bridges, frequencies)):
                tone = 0.25 * np.sin(2 * np.pi * frequency * np.arange(12800) / 16000)
                fade = np.linspace(0, 1, 800)
                tone[:len(fade)] *= fade
                tone[-len(fade):] *= fade[::-1]
                basis = np.exp(-2j * np.pi * frequency * np.arange(size) / 16000)
                bridge.start_playback(tone, 16000)
                deadline = time.monotonic() + 1.35
                while time.monotonic() < deadline:
                    for i, receiver in enumerate(receivers):
                        for _ in range(12):
                            frame = receiver.read(timeout=0)
                            if frame is None:
                                break
                            amplitude = 2 * abs(basis @ (window * frame)) / window.sum()
                            peaks[i, sender] = max(peaks[i, sender], amplitude)
                    time.sleep(0.05)
            if capture_evidence is not None:
                for bridge, baseline in zip(bridges, before):
                    stats = bridge.capture_stats()
                    for field in ("droppedBlocks", "receivedSamples", "concealedSamples", "silentConcealedSamples"):
                        stats[field] -= baseline[field]
                    capture_evidence.append(stats)
        if peaks.diagonal().min() < 0.05 or peaks[~np.eye(count, dtype=bool)].max() >= 0.01:
            stats = [bridge.eval("window.__voxyrnAudio.probeStats()") for bridge in bridges]
            raise RuntimeError(f"Browser audio isolation failed: {np.round(peaks, 4).tolist()} ({stats})")
        return np.round(peaks, 4).tolist()
    finally:
        for bridge in bridges:
            try:
                bridge.eval("window.__voxyrnAudio?.endProbe?.()")
            except Exception:
                pass
