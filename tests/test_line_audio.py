from types import SimpleNamespace

import pytest

from src import line_audio
from src.google_voice import GoogleVoiceBrowser


def test_exact_wasapi_device_excludes_other_apis_and_similar_names():
    devices = [
        {"name": "Line1 Playback", "hostapi": 0, "max_output_channels": 2},
        {"name": "Line11 Playback", "hostapi": 1, "max_output_channels": 2},
        {"name": "Line1 Playback", "hostapi": 1, "max_output_channels": 2},
    ]
    sounddevice = SimpleNamespace(
        query_devices=lambda: devices,
        query_hostapis=lambda: [{"name": "MME"}, {"name": "Windows WASAPI"}],
    )
    assert line_audio.exact_wasapi_device(sounddevice, "Line1 Playback", capture=False) == 2
    devices.append(devices[-1].copy())
    with pytest.raises(RuntimeError, match="found 2"):
        line_audio.exact_wasapi_device(sounddevice, "Line1 Playback", capture=False)
    with pytest.raises(RuntimeError, match="found 0"):
        line_audio.exact_wasapi_device(sounddevice, "Line2 Playback", capture=False)


def test_endpoint_id_disambiguates_duplicate_wasapi_names(monkeypatch):
    device = {"name": "Speakers (VB-Audio Voicemeeter VAIO)", "hostapi": 0, "max_output_channels": 2}
    sounddevice = SimpleNamespace(
        query_devices=lambda: [device, device],
        query_hostapis=lambda: [{"name": "Windows WASAPI"}],
    )
    monkeypatch.setattr(line_audio, "_endpoint_id", lambda sd, index: ("one", "two")[index])
    assert line_audio.exact_wasapi_device(
        sounddevice, device["name"], capture=False, endpoint_id="two",
    ) == 1
    with pytest.raises(RuntimeError, match="found 0"):
        line_audio.exact_wasapi_device(sounddevice, device["name"], capture=False, endpoint_id="missing")


@pytest.mark.parametrize(("peak", "passes"), [(0.0499, False), (0.05, True)])
def test_preflight_stores_tone_and_enforces_minimum(tmp_path, monkeypatch, peak, passes):
    monkeypatch.setattr("src.session_audio.current_session_name", lambda: "console")
    monkeypatch.setattr(line_audio, "runtime_base", lambda: tmp_path)
    monkeypatch.setattr(line_audio, "measure_tone", lambda playback, mic, **kwargs: peak)
    route = {"profile_name": "gv_1", "loopback_device": "Line1 Playback", "capture_device": "Line1 Mic"}
    if passes:
        assert line_audio.check_tone(route) == peak
    else:
        with pytest.raises(RuntimeError, match="below 0.05"):
            line_audio.check_tone(route)
    status = line_audio.read_status("gv_1")
    assert status["tone_peak"] == peak
    assert bool(status["error"]) is not passes


def test_dial_stops_before_keypad_when_tone_fails(monkeypatch):
    browser = GoogleVoiceBrowser(profile_name="gv_1")
    browser.driver = object()
    browser.line_route = {"profile_name": "gv_1"}
    monkeypatch.setattr("src.compliance.check_before_dial", lambda contact: (True, ""))
    monkeypatch.setattr("src.google_voice.time.sleep", lambda duration: None)
    monkeypatch.setattr(browser, "_focus_driver", lambda: True)
    monkeypatch.setattr(browser, "_reset_for_new_call", lambda: None)
    monkeypatch.setattr(browser, "_open_calls_page", lambda: True)

    def fail_tone(route):
        raise RuntimeError("tone missing")

    def keypad(*args, **kwargs):
        pytest.fail("The dialer reached the keypad despite a failed tone check")

    monkeypatch.setattr(line_audio, "check_tone", fail_tone)
    monkeypatch.setattr(browser, "_find_first", keypad)
    with pytest.raises(RuntimeError, match="tone missing"):
        browser.dial_number("+15555550100")
