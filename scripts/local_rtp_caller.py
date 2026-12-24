"""Local WebRTC test caller with a paced microphone and a decoded-audio recorder."""
from __future__ import annotations

import asyncio
from fractions import Fraction
import json
from queue import Empty, Full, Queue
import threading
import time

from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from av import AudioFrame, AudioResampler
import numpy as np


class PromptTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self):
        super().__init__()
        self.pending = np.empty(0, dtype=np.int16)
        self.pts = 0
        self.next_frame = None

    async def recv(self):
        now = asyncio.get_running_loop().time()
        if self.next_frame is None or now > self.next_frame + 0.12:
            self.next_frame = now
        await asyncio.sleep(max(0.0, self.next_frame - now))
        self.next_frame += 0.02
        pcm = np.zeros(960, dtype=np.int16)
        count = min(len(self.pending), len(pcm))
        pcm[:count] = self.pending[:count]
        self.pending = self.pending[count:]
        frame = AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = 48000
        frame.pts = self.pts
        frame.time_base = Fraction(1, 48000)
        self.pts += len(pcm)
        return frame


class LocalCaller:
    def __init__(self, loop, profile):
        self.loop = loop
        self.profile = profile
        self.chunks = Queue(maxsize=128)
        self.received_samples = 0
        self.dropped_blocks = 0
        self.peer = None
        self.track = None
        self.recorders = []

    def connect(self, bridge):
        offer = bridge.eval("""(async () => {
            const stream = await navigator.mediaDevices.getUserMedia({audio: true});
            const pc = window.localTestPeer = new RTCPeerConnection({iceServers: []});
            pc.addTrack(stream.getAudioTracks()[0], stream);
            await pc.setLocalDescription(await pc.createOffer());
            if (pc.iceGatheringState !== 'complete') await new Promise((resolve, reject) => {
                const timeout = setTimeout(() => reject(new Error('ICE gathering timed out')), 4000);
                pc.addEventListener('icegatheringstatechange', () => {
                    if (pc.iceGatheringState === 'complete') { clearTimeout(timeout); resolve(); }
                });
            });
            return pc.localDescription.toJSON();
        })()""")
        answer = asyncio.run_coroutine_threadsafe(self._answer(offer), self.loop).result(timeout=15)
        bridge.eval(f'localTestPeer.setRemoteDescription({json.dumps(answer)})')
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if bridge.eval('localTestPeer.connectionState') == 'connected':
                return
            time.sleep(0.1)
        raise RuntimeError(f'{bridge.profile}/{self.profile}: local WebRTC did not connect')

    async def _answer(self, offer):
        self.peer = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.track = PromptTrack()
        self.peer.addTrack(self.track)

        @self.peer.on('track')
        def start_recorder(track):
            if track.kind == 'audio':
                self.recorders.append(asyncio.create_task(self._record(track)))

        await self.peer.setRemoteDescription(RTCSessionDescription(**offer))
        await self.peer.setLocalDescription(await self.peer.createAnswer())
        answer = self.peer.localDescription
        return {'type': answer.type, 'sdp': answer.sdp}

    async def _record(self, track):
        resampler = AudioResampler(format='s16', layout='mono', rate=16000)
        try:
            while True:
                frames = resampler.resample(await track.recv())
                for frame in frames:
                    pcm = frame.to_ndarray().reshape(-1)
                    self.received_samples += len(pcm)
                    try:
                        self.chunks.put_nowait(pcm)
                    except Full:
                        self.dropped_blocks += 1
        except MediaStreamError:
            return

    def start_playback(self, audio, rate):
        points = np.arange(round(len(audio) * 48000 / rate)) * rate / 48000
        pcm = np.clip(np.interp(points, np.arange(len(audio)), audio), -1, 0.99997)
        self.loop.call_soon_threadsafe(setattr, self.track, 'pending', (pcm * 32768).astype(np.int16))

    def take(self):
        chunks = []
        for _ in range(32):
            try:
                chunks.append(self.chunks.get_nowait())
            except Empty:
                break
        return np.concatenate(chunks).astype(np.float32) / 32768 if chunks else np.empty(0, dtype=np.float32)

    def capture_stats(self):
        return {'backend': 'aiortc', 'droppedBlocks': self.dropped_blocks, 'receivedSamples': self.received_samples,
                'concealedSamples': None, 'silentConcealedSamples': None}

    async def close(self):
        if self.peer is not None:
            await self.peer.close()
        for task in self.recorders:
            task.cancel()
        await asyncio.gather(*self.recorders, return_exceptions=True)


class CallerLoop:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.worker = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.worker.start()
        self.callers = []

    def open(self, profile):
        caller = LocalCaller(self.loop, profile)
        self.callers.append(caller)
        return caller

    def close(self):
        async def close_all():
            await asyncio.gather(*(caller.close() for caller in self.callers))

        try:
            asyncio.run_coroutine_threadsafe(close_all(), self.loop).result(timeout=10)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.worker.join(timeout=5)
            self.loop.close()
