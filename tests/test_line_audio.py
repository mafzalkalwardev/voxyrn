from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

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


def test_concurrent_mic_routes_require_distinct_endpoint_ids_and_mics():
    first = {"profile_name": "gv_1", "loopback_device": "Line 1", "capture_device": "Line 1 Mic",
             "loopback_wasapi_name": "Speakers (Voicemeeter)", "loopback_endpoint_id": "id-1"}
    second = {"profile_name": "gv_2", "loopback_device": "Line 2", "capture_device": "Line 2 Mic",
              "loopback_wasapi_name": "Speakers (Voicemeeter)", "loopback_endpoint_id": "id-2"}
    line_audio.verify_distinct_mic_routes([first, second])

    with pytest.raises(RuntimeError, match=r"playback shared by gv_1, gv_2"):
        line_audio.verify_distinct_mic_routes([first, dict(second, loopback_endpoint_id="ID-1")])
    with pytest.raises(RuntimeError, match=r"microphone shared by gv_1, gv_2"):
        line_audio.verify_distinct_mic_routes([first, dict(second, capture_device="line 1 mic")])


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


@pytest.mark.parametrize(
    ("browser_result", "accepted"),
    [
        ({"label": "Default - CABLE Output (VB-Audio Virtual Cable)"}, True),
        ({"label": "Communications - CABLE Output (VB-Audio Virtual Cable)"}, True),
        ({"label": "CABLE Output"}, False),
        ({"label": "Microphone (Remote Audio)"}, False),
        ({"error": "Chrome lists 0 audioinput devices in this session"}, False),
        ({"error": "NotFoundError: Requested device not found"}, False),
    ],
)
def test_sequential_browser_requires_the_assigned_microphone(monkeypatch, tmp_path, browser_result, accepted):
    monkeypatch.setenv("VOXYRN_SEQUENTIAL_AUDIO", "1")
    monkeypatch.setattr(line_audio, "runtime_base", lambda: tmp_path)
    monkeypatch.setattr("src.google_voice.time.sleep", lambda seconds: None)
    browser = GoogleVoiceBrowser(profile_name="gv_1")
    browser.line_route = {
        "profile_name": "gv_1",
        "loopback_device": "CABLE Input",
        "capture_device": "CABLE Output (VB-Audio Virtual Cable)",
    }
    browser.driver = SimpleNamespace(
        current_url="https://voice.google.com/u/0/calls",
        execute_async_script=lambda *args: browser_result,
    )

    if accepted:
        assert browser.verify_line_microphone() == browser_result["label"]
    else:
        with pytest.raises(RuntimeError, match="Chrome microphone check failed"):
            browser.verify_line_microphone()
    status = line_audio.read_status("gv_1")
    if accepted:
        assert status["gum_label"] == browser_result["label"]
        assert not status["error"]
    else:
        assert status["gum_label"] == ""
        assert status["error"]


def test_dedicated_browser_rejects_default_device_even_when_label_matches(monkeypatch, tmp_path):
    monkeypatch.setenv("VOXYRN_SEQUENTIAL_AUDIO", "0")
    monkeypatch.setattr(line_audio, "runtime_base", lambda: tmp_path)
    monkeypatch.setattr("src.google_voice.time.sleep", lambda seconds: None)
    browser = GoogleVoiceBrowser(profile_name="gv_2")
    browser.line_route = {"profile_name": "gv_2", "capture_device": "Line 2 Mic"}
    browser.driver = SimpleNamespace(
        current_url="https://voice.google.com/u/0/calls",
        execute_async_script=lambda *args: {"label": "Default - Line 2 Mic", "deviceId": "default"},
    )

    with pytest.raises(RuntimeError, match="did not explicitly select"):
        browser.verify_line_microphone()


def test_joint_mic_check_keeps_profiles_open_for_isolation(monkeypatch, tmp_path):
    from scripts import live_mic_sweep

    routes = [
        {"profile_name": f"gv_{line}", "enabled": True, "loopback_device": f"Line {line}",
         "capture_device": f"Line {line} Mic"}
        for line in (1, 2)
    ]
    browsers = [MagicMock(profile_dir=tmp_path / row["profile_name"]) for row in routes]
    opened = MagicMock(side_effect=browsers)
    permissions = MagicMock()

    def check_crosstalk(route, all_routes):
        for browser in browsers:
            browser.verify_line_microphone.assert_called_once_with(keep_open=True)
            browser.close.assert_not_called()

    monkeypatch.setattr("src.google_voice.GoogleVoiceBrowser", opened)
    monkeypatch.setattr("src.gv_accounts.load_accounts", lambda: routes)
    monkeypatch.setattr("src.session_audio.current_session_name", lambda: "console")
    monkeypatch.setattr(live_mic_sweep, "acquire_line_session", nullcontext)
    monkeypatch.setattr(live_mic_sweep, "check_tone", MagicMock())
    monkeypatch.setattr(live_mic_sweep, "check_crosstalk", check_crosstalk)
    monkeypatch.setattr(live_mic_sweep, "set_profile_microphone", permissions)

    live_mic_sweep.check_concurrent_microphones(["gv_1", "gv_2"], headless=True)

    assert all(call.kwargs == {"use_windows_default": False} for call in permissions.call_args_list)
    assert all(call.kwargs["prefer_default_microphone"] is False for call in opened.call_args_list)
    for browser in browsers:
        browser.dial_number.assert_not_called()
        browser.close.assert_called_once()
