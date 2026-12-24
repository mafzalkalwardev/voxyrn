from io import BytesIO
import base64
import json
import struct
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np

from src.audio_capture import AudioCapture


def test_capture_worker_initializes_and_uninitializes_com():
    capture = AudioCapture("default")

    with patch("src.audio_capture._initialize_com_for_capture_thread", return_value=True) as init, \
         patch("src.audio_capture._uninitialize_com_for_capture_thread") as uninit, \
         patch.object(capture, "_run_soundcard_loopback"):
        capture._run()

    init.assert_called_once_with()
    uninit.assert_called_once_with(True)


def test_loopback_never_substitutes_the_default_microphone():
    capture = AudioCapture("default")
    with (
        patch("src.audio_capture._initialize_com_for_capture_thread", return_value=False),
        patch.object(capture, "_run_soundcard_loopback", side_effect=RuntimeError("speaker unplugged")),
        patch.object(capture, "_run_sounddevice") as microphone,
    ):
        capture._run()

    microphone.assert_not_called()
    assert str(capture.last_error) == "speaker unplugged"
    assert not capture.wait_ready(timeout=0)


def test_process_loopback_reads_only_the_selected_process(monkeypatch):
    from src import audio_capture

    capture = AudioCapture("process:153")
    pcm = struct.pack("<h", 8192) * capture.frame_size
    process = MagicMock(stdout=BytesIO(b"\x01" + pcm), stderr=BytesIO())
    process.poll.return_value = 0
    start = MagicMock(return_value=process)
    original_put = capture._put

    def receive(frame):
        original_put(frame)
        capture._stop.set()

    monkeypatch.setattr(capture, "_put", receive)
    monkeypatch.setattr(audio_capture.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(audio_capture.subprocess, "Popen", start)
    monkeypatch.setattr("src.windows_process_audio.process_loopback_executable", lambda: "process_loopback.exe")
    capture._run()

    assert start.call_args.args[0] == ["process_loopback.exe", "153"]
    assert capture.capture_mode == "wasapi_process_loopback"
    assert capture.wait_ready(timeout=0)
    assert (capture.read(timeout=0) == 0.25).all()


def test_browser_capture_uses_only_its_own_bridge(monkeypatch):
    pcm = np.full(480, 0.25, dtype=np.float32)
    bridge = SimpleNamespace(profile="gv_2", eval=Mock(return_value=True), capture_frames=Mock(return_value=iter([pcm])))
    capture = AudioCapture("browser:gv_2", browser_audio=bridge)
    windows_capture = Mock(side_effect=AssertionError("browser capture cannot open a Windows endpoint"))
    monkeypatch.setattr(capture, "_run_sounddevice", windows_capture)
    capture._run()

    assert capture.capture_mode == "browser_webrtc"
    assert capture.selected_device_name == "gv_2"
    assert capture.wait_ready(timeout=0)
    np.testing.assert_array_equal(capture.read(timeout=0), pcm)
    windows_capture.assert_not_called()


def test_browser_event_feed_assembles_pcm_and_disables_on_stop(monkeypatch):
    from src.browser_audio import BrowserAudio

    bridge = BrowserAudio.__new__(BrowserAudio)
    bridge._websocket_url = "ws://127.0.0.1/devtools/page/test"
    bridge.profile = "local_test"
    bridge.eval = Mock(return_value=True)
    feed = Mock()
    block = base64.b64encode(struct.pack("<h", 8192) * 500).decode()
    feed.recv.side_effect = [
        json.dumps({"id": 1, "result": {}}),
        json.dumps({"method": "Runtime.bindingCalled", "params": {"name": "unrelated", "payload": "unused"}}),
        json.dumps({"method": "Runtime.bindingCalled", "params": {"name": "__voxyrnCaptureBlock", "payload": f"0:{block}"}}),
    ]
    monkeypatch.setattr("src.browser_audio.websocket.create_connection", Mock(return_value=feed))
    stop = threading.Event()
    frames = bridge.capture_frames(480, stop)
    np.testing.assert_array_equal(next(frames), np.full(480, 0.25, dtype=np.float32))
    stop.set()
    assert list(frames) == []
    assert [call.args[0] for call in bridge.eval.call_args_list] == [
        "window.__voxyrnAudio?.sendCaptureEvents(true)", "window.__voxyrnAudio?.sendCaptureEvents(false)",
    ]
    feed.close.assert_called_once()


def test_numbered_realtime_profiles_select_browser_audio_in_rdp(monkeypatch):
    from src import main

    args = SimpleNamespace(browser_audio=None, realtime=True, dry_run=False)
    route = {"profile_name": "gv_1"}
    monkeypatch.setattr(main.sys, "platform", "win32")
    monkeypatch.setattr("src.session_audio.current_session_name", lambda: "rdp-tcp#15")
    assert main._use_browser_audio(args, route)
    args.browser_audio = False
    assert not main._use_browser_audio(args, route)


def test_loopback_uses_the_default_speaker_id_even_when_names_match(monkeypatch):
    capture = AudioCapture("default")
    expected = SimpleNamespace(id="speaker-2", name="Same display name", isloopback=True, recorder=MagicMock())
    wrong = SimpleNamespace(id="speaker-1", name=expected.name, isloopback=True, recorder=Mock())
    microphone = SimpleNamespace(id=expected.id, name=expected.name, isloopback=False, recorder=Mock())
    soundcard = SimpleNamespace(default_speaker=lambda: expected,
                                all_microphones=lambda **kwargs: [wrong, microphone, expected])
    monkeypatch.setitem(sys.modules, "soundcard", soundcard)
    capture._stop.set()
    capture._run_soundcard_loopback()
    expected.recorder.assert_called_once_with(samplerate=16000)
    wrong.recorder.assert_not_called()
    microphone.recorder.assert_not_called()
