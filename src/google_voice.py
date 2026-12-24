from __future__ import annotations

import logging
import os
import re
import sys
import time
from urllib.parse import urlparse
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from src.paths import runtime_base

try:
    from webdriver_manager.chrome import ChromeDriverManager
    _USE_WDM = True
except ImportError:
    _USE_WDM = False

from src.call_session import CallSession, CallState

if TYPE_CHECKING:
    from src.audio_capture import CallAnswerAudio

BASE_DIR = runtime_base()
GV_URL = "https://voice.google.com"

# Google's password form lives at /signin/challenge/pwd. That path contains
# "challenge" and is not a second factor. Only these verification steps are.
_VERIFICATION_CHALLENGES = (
    "/challenge/totp",
    "/challenge/ipp",
    "/challenge/dp",
    "/challenge/sk",
    "/challenge/selection",
    "/challenge/recaptcha",
    "/challenge/az",
    "/challenge/kpe",
    "/challenge/ootp",
    "/challenge/iap",
    "/challenge/pk",
    "/challenge/webauthn",
    "/challenge/bc",
    "/challenge/wa",
    "/challenge/sms",
    "/challenge/skotp",
)
_EMAIL_SELECTORS = (
    "input[type='email']",
    "input#identifierId",
    "input[name='identifier']",
    "input[autocomplete='username']",
)
_PASSWORD_SELECTORS = (
    "input[type='password']",
    "input[name='Passwd']",
    "input[name='password']",
    "input[autocomplete='current-password']",
)
_EMAIL_NEXT_SELECTORS = (
    "#identifierNext button",
    "#identifierNext [role='button']",
    "#identifierNext",
    "xpath://button[@id='identifierNext']",
    "xpath://*[@id='identifierNext']//button",
    "xpath://button[.//span[normalize-space()='Next']]",
)
_PASSWORD_NEXT_SELECTORS = (
    "#passwordNext button",
    "#passwordNext [role='button']",
    "#passwordNext",
    "xpath://button[@id='passwordNext']",
    "xpath://*[@id='passwordNext']//button",
    "xpath://button[.//span[normalize-space()='Next']]",
)


def is_google_verification_challenge(url: str) -> bool:
    """True for a real 2FA or verification page, false for the password form."""
    path = (urlparse(url or "").path or "").lower()
    if "/challenge/pwd" in path or path.rstrip("/").endswith("/pwd"):
        return False
    return any(marker in path for marker in _VERIFICATION_CHALLENGES)

# Ring/answer timing defaults for call state machine (aligned with config.py)
MIN_RING_SECONDS_DEFAULT = 2.0
MAX_RING_SECONDS_DEFAULT = 45.0
VOICEMAIL_DETECT_SECONDS_DEFAULT = 15.0
# Cap DOM voicemail scan after answer so realtime does not wait the full 15s window
POST_CONNECT_VOICEMAIL_SCAN_CAP_SECONDS = 2.0

logger = logging.getLogger("GoogleVoiceAgent")
_WDM_LOCK_STALE_SECONDS = 5 * 60

# ---------------------------------------------------------------------------
# Selector banks — each group is tried in order; first visible match wins
# ---------------------------------------------------------------------------
# Single selector table used by dialing and `python -m src.main --gv-selftest`.
SELECTOR_TABLE = {
    "login_indicator": [
        '[aria-label="Google Account"]',
        'img[alt="profile photo"]',
        '[data-email]',
        'a[aria-label*="account" i]',
    ],
    "dialpad_open": [
        'button[aria-label*="keypad" i]',
        'button[aria-label*="dialpad" i]',
        "gv-icon-button[icon-name='phone']",
        'button[aria-label*="dial" i]',
        'button[aria-label*="new call" i]',
        "gv-new-conversation-fab",
        '[data-action="new-call"]',
        'button[aria-label*="make" i]',
    ],
    "calls_tab": [
        'a[aria-label="Calls"]',
        'a[role="tab"][aria-label*="Calls" i]',
    ],
    "number_input": [
        'input[aria-label*="number" i]',
        'input[placeholder*="number" i]',
        'input[placeholder*="name or number" i]',
        "input[type='tel']",
    ],
    "call_button": [
        # Prefer the dialer Call button (number already typed) over banner text that
        # merely contains the word "call" / "calling".
        'button.call-button',
        'button[aria-label^="Call" i]',
        "gv-icon-button[icon-name='call']",
        '[data-action="call"]',
        'button[aria-label*="call" i]:not([aria-label*="new" i]):not([aria-label*="end" i]):not([aria-label*="hang" i]):not([aria-label*="video" i]):not([aria-label*="calling" i]):not([aria-label*="linked" i])',
    ],
    "hangup_button": [
        'button[aria-label*="Hang up" i]',
        'button[aria-label*="Hangup" i]',
        'button[aria-label*="End call" i]',
        'button[title*="Hang up" i]',
        'button[title*="End call" i]',
        "gv-icon-button[icon-name='call_end']",
        '[data-action="end-call"]',
        "button.end-call",
    ],
    "call_active": [
        'button[aria-label*="Hang up" i]',
        'button[aria-label*="Hangup" i]',
        'button[aria-label*="End call" i]',
        'button[title*="Hang up" i]',
        'button[title*="End call" i]',
        "gv-icon-button[icon-name='call_end']",
        '[data-action="end-call"]',
    ],
    # Controls that appear ONLY after a call is answered — NOT during ringing.
    # Verified on a live Google Voice call: Transfer, Hold, Add a call, Mute,
    # Send a message, Record appeared only after the remote party picked up.
    # "Open keypad" is excluded because the dialpad is visible pre-call.
    "answered_controls": [
        'button[aria-label*="Hold call" i]',
        'button[aria-label*="Mute call" i]',
        'button[aria-label*="Unmute call" i]',
        'button[aria-label*="Transfer" i]',
        'button[aria-label*="Add a call" i]',
        'button[aria-label*="Record the call" i]',
        'button[aria-label*="Send a message" i]',
    ],
    "call_timer": [
        '[jsname="pRLmDf"]',
        '[aria-label*="call duration" i]',
        ".call-duration",
        "[data-e2eid='call-timer']",
    ],
    "voicemail_cue": [
        ".voicemail-indicator",
        "[data-e2eid='voicemail-record']",
        '[aria-label*="leave a message" i]',
        '[aria-label*="record after" i]',
        '[title*="leave a message" i]',
        '[title*="record after" i]',
    ],
    "call_ended_banner": [
        '[aria-label*="Call ended" i]',
        "[data-e2eid='call-ended']",
        ".call-ended",
    ],
    "dismiss_button": [
        'button[aria-label*="close" i]',
        'button[aria-label*="dismiss" i]',
        'button[aria-label*="cancel" i]',
        'button[title*="close" i]',
        'button[title*="dismiss" i]',
        'button[title*="cancel" i]',
    ],
    "screening_input": [
        'input[aria-label*="name" i]',
        'input[placeholder*="name" i]',
        'textarea[aria-label*="reason" i]',
        'textarea[placeholder*="reason" i]',
    ],
}
_SEL = SELECTOR_TABLE

_SCREENING_PAGE_PHRASES = (
    "screening service",
    "record your name",
    "reason for calling",
    "reason of your call",
    "reason of the call",
    "state your name",
    "who's calling",
    "say your name",
    "purpose of your call",
    "tell the reason",
    "name and the reason",
)

_VOICEMAIL_PAGE_PHRASES = [
    "leave a message",
    "record after the tone",
    "mailbox is full",
    "not available right now",
    "please leave",
    "after the beep",
    "leave a voicemail",
]

_DURATION_RE = re.compile(r"\b(?:\d{1,2}:)?\d{1,2}:\d{2}\b")
_EXACT_DURATION_RE = re.compile(r"^(?:\d{1,2}:)?\d{1,2}:\d{2}$")
_DURATION_WORD_RE = re.compile(r"\b\d+\s*(?:second|seconds|minute|minutes)\b", re.I)
_AM_PM_RE = re.compile(r"\b(?:am|pm)\b", re.I)


def _js_click(driver: webdriver.Chrome, element) -> None:
    try:
        driver.execute_script("arguments[0].click();", element)
    except Exception:
        element.click()


def _wdm_lock_path_from_error(exc: BaseException) -> Optional[Path]:
    match = re.search(r"webdriver-manager lock:\s*(.+)$", str(exc))
    if match:
        return Path(match.group(1).strip().strip("'\""))
    return None


def _remove_stale_wdm_lock(lock_path: Path, *, stale_seconds: int = _WDM_LOCK_STALE_SECONDS) -> bool:
    try:
        age_seconds = time.time() - lock_path.stat().st_mtime
    except OSError:
        return False

    if age_seconds < stale_seconds:
        logger.warning(
            "webdriver-manager lock is still fresh (%ds old): %s",
            int(age_seconds),
            lock_path,
        )
        return False

    try:
        lock_path.unlink()
        logger.warning("Removed stale webdriver-manager lock: %s", lock_path)
        return True
    except OSError as cleanup_exc:
        logger.warning(
            "Could not remove stale webdriver-manager lock %s: %s",
            lock_path,
            cleanup_exc,
        )
        return False


def _install_chromedriver_with_retry() -> Optional[str]:
    if not _USE_WDM:
        return None

    manager = ChromeDriverManager()
    try:
        return manager.install()
    except TimeoutError as exc:
        lock_path = _wdm_lock_path_from_error(exc)
        if lock_path and _remove_stale_wdm_lock(lock_path):
            logger.info("Retrying ChromeDriver install after stale lock cleanup")
            return ChromeDriverManager().install()
        logger.warning(
            "webdriver-manager timed out waiting for its lock; falling back to Selenium Manager: %s",
            exc,
        )
    except Exception as exc:
        logger.warning(
            "webdriver-manager could not install ChromeDriver; falling back to Selenium Manager: %s",
            exc,
        )
    return None


def _create_chrome_driver(options: Options) -> webdriver.Chrome:
    from src.browser_launch import apply_browser, chromedriver_service

    apply_browser(options)
    service = chromedriver_service()
    if service is not None:
        return webdriver.Chrome(service=service, options=options)
    if sys.platform.startswith("linux"):
        return webdriver.Chrome(options=options)
    driver_path = _install_chromedriver_with_retry()
    if driver_path:
        return webdriver.Chrome(service=Service(driver_path), options=options)

    # Selenium Manager can resolve/download a matching ChromeDriver without
    # using webdriver-manager's global lock file.
    return webdriver.Chrome(options=options)


_OPEN_ROUTED_MICROPHONE = r"""
async function (media, open, expected, preferDefault, constraints) {
    const audio = constraints.audio === true ? {} : {...constraints.audio};
    delete audio.deviceId;
    delete audio.groupId;
    const normalize = label => label.trim().toLowerCase()
        .replace(/^(default|communications)\s*-\s*/, '');
    const matchesLabel = label => normalize(label || '') === expected;
    const openChecked = async (deviceId) => {
        const selected = deviceId ? {deviceId: {exact: deviceId}} : {};
        const stream = await open({...constraints, audio: {...audio, ...selected}});
        const track = stream.getAudioTracks()[0];
        const usable = !!(track && track.readyState === 'live' && track.enabled && !track.muted);
        if (usable && matchesLabel(track.label) &&
                (!deviceId || track.getSettings().deviceId === deviceId)) {
            return stream;
        }
        const detail = track
            ? ('label=' + JSON.stringify(track.label) +
               ' readyState=' + track.readyState +
               ' enabled=' + track.enabled +
               ' muted=' + track.muted)
            : 'no-audio-track';
        stream.getTracks().forEach(track => track.stop());
        throw new Error('Chrome opened an unusable microphone (' + detail +
            '); wanted ' + JSON.stringify(expected));
    };
    let lastError;
    for (let attempt = 0; attempt < 3; attempt++) {
        const devices = await media.enumerateDevices();
        const inputs = devices.filter(device => device.kind === 'audioinput');
        if (!inputs.length) {
            lastError = new DOMException(
                'Chrome lists 0 audioinput devices in this session',
                'NotFoundError',
            );
        } else {
            const dedicated = inputs.filter(device =>
                device.deviceId && !['default', 'communications'].includes(device.deviceId) &&
                matchesLabel(device.label));
            if (dedicated.length > 1)
                throw new Error('Chrome lists more than one microphone named ' + expected);
            const exact = dedicated[0]?.deviceId;
            const candidates = preferDefault ? [null] : [];
            if (exact) candidates.push(exact);
            if (!candidates.length) {
                lastError = new DOMException('Chrome could not find the assigned microphone ' + expected, 'NotFoundError');
            }
            for (const candidate of candidates) {
                try {
                    return await openChecked(candidate);
                } catch (error) {
                    if (['NotAllowedError', 'SecurityError'].includes(error.name)) throw error;
                    lastError = error;
                }
            }
        }
        if (attempt < 2) await new Promise(resolve => setTimeout(resolve, 150 * (attempt + 1)));
    }
    throw lastError;
}
"""


class GoogleVoiceBrowser:
    def __init__(
        self,
        profile_name: str = "sales_profile",
        headless: bool = False,
        avoid_page_reload: bool = True,
        pulse_sink: str = "",
        pulse_source: str = "",
        prefer_default_microphone: bool | None = None,
        use_browser_audio: bool = False,
    ):
        self.profile_dir = BASE_DIR / "chrome_profiles" / profile_name
        self.headless = headless
        self.avoid_page_reload = avoid_page_reload
        self.pulse_sink = pulse_sink
        self.pulse_source = pulse_source
        self._mic_default_override = prefer_default_microphone
        self.use_browser_audio = use_browser_audio
        self.browser_audio = None
        self.driver: Optional[webdriver.Chrome] = None
        self.line_route = None
        self._line_session = None
        self._line_monitor = None

    # ------------------------------------------------------------------
    # Launch / teardown
    # ------------------------------------------------------------------

    def launch(self) -> None:
        from src.line_audio import account_route, acquire_line_session, check_tone, configure_mixer
        from src.line_audio import set_profile_microphone

        self.line_route = account_route(self.profile_dir.name)
        if self.line_route is not None and not self.use_browser_audio:
            self._line_session = acquire_line_session()
        try:
            if self.line_route is not None and not self.use_browser_audio:
                configure_mixer(self.line_route)
                check_tone(self.line_route)
                set_profile_microphone(
                    self.line_route, self.profile_dir,
                    use_windows_default=self._prefer_default_microphone(),
                )
            self._launch_browser()
        except BaseException:
            self.close()
            raise

    def _launch_browser(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        opts = Options()
        opts.add_argument(f"--user-data-dir={self.profile_dir}")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_experimental_option("excludeSwitches", ["enable-automation"])
        opts.add_experimental_option("useAutomationExtension", False)

        # Microphone: grant without popup; suppress notifications
        opts.add_experimental_option("prefs", {
            "profile.default_content_setting_values.media_stream_mic": 1,
            "profile.default_content_setting_values.notifications": 2,
        })

        # Low-RAM flags
        opts.add_argument("--no-first-run")
        opts.add_argument("--no-default-browser-check")
        opts.add_argument("--disable-extensions")
        opts.add_argument("--disable-infobars")
        opts.add_argument("--blink-settings=imagesEnabled=false")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-background-networking")
        opts.add_argument("--disable-background-timer-throttling")
        if self.use_browser_audio:
            opts.add_argument("--disable-renderer-backgrounding")
        # Always grant the media permission UI (still uses real VB-CABLE devices).
        opts.add_argument("--use-fake-ui-for-media-stream")
        opts.add_argument("--autoplay-policy=no-user-gesture-required")

        if self.headless:
            # Headless live dials still need the real VB-CABLE mic/speaker —
            # do NOT inject Chrome's fake media devices.
            opts.add_argument("--headless=new")
            opts.add_argument("--disable-gpu")
            opts.add_argument("--window-size=1280,900")

        from src.browser_launch import pulse_route

        token = pulse_route.set((getattr(self, "pulse_sink", "") or "", getattr(self, "pulse_source", "") or ""))
        try:
            self.driver = _create_chrome_driver(opts)
        finally:
            pulse_route.reset(token)

        self.driver.execute_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        if self.use_browser_audio:
            from src.browser_audio import install_browser_audio

            install_browser_audio(self.driver, self.profile_dir.name)
        elif self.line_route is not None:
            import json

            label = json.dumps(self.line_route["capture_device"].strip().casefold())
            prefer_default = json.dumps(self._prefer_default_microphone())
            self.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {
                "source": f"""
                    if (location.hostname === 'voice.google.com' && navigator.mediaDevices) {{
                        const media = navigator.mediaDevices;
                        // The caller capture loop records the Windows default speaker.
                        for (const prototype of [HTMLMediaElement.prototype, window.AudioContext?.prototype]) {{
                            if (typeof prototype?.setSinkId !== 'function') continue;
                            const selectSink = prototype.setSinkId;
                            prototype.setSinkId = function () {{ return selectSink.call(this, ''); }};
                        }}
                        const nativeGUM = media.getUserMedia.bind(media);
                        const openRouted = {_OPEN_ROUTED_MICROPHONE};
                        media.getUserMedia = async constraints => {{
                            if (!constraints?.audio) return nativeGUM(constraints);
                            try {{
                                return await openRouted(
                                    media, nativeGUM, {label}, {prefer_default}, constraints
                                );
                            }} catch (error) {{
                                window.__voxyrnLastMicError = String(error && (error.message || error));
                                throw error;
                            }}
                        }};
                    }}
                """,
            })
        self.driver.get(GV_URL)
        try:
            from src.gv_session import load_imported_cookies

            added = load_imported_cookies(self.driver, self.profile_dir)
            if added:
                logger.info("Loaded %d staged Google Voice cookies into the browser profile", added)
                self.driver.get(GV_URL)
        except Exception as exc:
            logger.warning("Staged cookie import failed: %s", exc)
        if self.use_browser_audio:
            from src.browser_audio import BrowserAudio

            self.browser_audio = BrowserAudio(self.driver, self.profile_dir.name)
        time.sleep(3)

    def close(self) -> None:
        try:
            self.stop_line_monitor()
            browser_audio = getattr(self, "browser_audio", None)
            if browser_audio is not None:
                browser_audio.close()
                self.browser_audio = None
            if self.driver:
                self.driver.quit()
        except WebDriverException:
            pass
        finally:
            self.driver = None
            handle = getattr(self, "_line_session", None)
            if handle is not None:
                handle.close()
                self._line_session = None

    def caller_process_capture(self) -> str:
        """Return the Windows process-loopback hint for this Chrome instance."""
        if self.driver is None:
            raise RuntimeError("Chrome is unavailable for caller audio capture")
        pid = self.driver.capabilities.get("goog:processID")
        if not isinstance(pid, int) or pid <= 0:
            raise RuntimeError("ChromeDriver did not expose its browser process ID")
        return f"process:{pid}"

    def start_line_monitor(self) -> None:
        from src.line_audio import LineMicMonitor

        self.stop_line_monitor()
        self._line_monitor = LineMicMonitor(self.line_route)

    def stop_line_monitor(self) -> float | None:
        monitor = getattr(self, "_line_monitor", None)
        if monitor is not None:
            self._line_monitor = None
            try:
                monitor.close()
                return monitor.peak
            except Exception as exc:
                logger.warning("Could not save the connected-call microphone peak: %s", exc)
        return None

    def _prefer_default_microphone(self) -> bool:
        override = getattr(self, "_mic_default_override", None)
        if override is not None:
            return override
        return os.getenv("VOXYRN_SEQUENTIAL_AUDIO", "").strip().lower() in {
            "1", "true", "yes", "on",
        }

    def verify_line_microphone(self, *, keep_open: bool = False) -> str:
        """Open and verify a live, unmuted track using the same routing as a call.

        Must run in the final ``voice.google.com`` tab immediately before Dial.
        """
        route = self.line_route
        from src.line_audio import save_status

        browser_audio = getattr(self, "browser_audio", None)
        if browser_audio is not None:
            if not browser_audio.verify():
                raise RuntimeError(f"{browser_audio.profile}: assigned Chrome microphone unavailable")
            return f"Voxyrn {browser_audio.profile} Mic"

        if not self.driver:
            raise RuntimeError(f"{route['profile_name']}: browser unavailable for mic check")
        try:
            host = (urlparse(self.driver.current_url or "").hostname or "").lower()
        except WebDriverException as exc:
            raise RuntimeError(
                f"{route['profile_name']}: Chrome microphone check failed: {exc}"
            ) from exc
        if host != "voice.google.com":
            raise RuntimeError(
                f"{route['profile_name']}: Chrome microphone check must run on "
                f"voice.google.com (on {host or 'unknown'})"
            )
        last_error = ""
        for attempt in range(1, 4):
            try:
                result = self.driver.execute_async_script("""
                    const done = arguments[arguments.length - 1];
                    const hold = arguments[0];
                    (async () => {
                        const media = navigator.mediaDevices;
                        window.__voxyrnMicProbe?.getTracks().forEach(track => track.stop());
                        window.__voxyrnMicProbe = null;
                        let inputs = (await media.enumerateDevices())
                            .filter(device => device.kind === 'audioinput');
                        if (!inputs.length) {
                            // Permission probe can populate labels/device lists.
                            try {
                                const probe = await media.getUserMedia({audio: true});
                                probe.getTracks().forEach(track => track.stop());
                                inputs = (await media.enumerateDevices())
                                    .filter(device => device.kind === 'audioinput');
                            } catch (error) {
                                done({error: String(error), inputCount: 0});
                                return;
                            }
                        }
                        if (!inputs.length) {
                            done({error: 'Chrome lists 0 audioinput devices in this session', inputCount: 0});
                            return;
                        }
                        const stream = await media.getUserMedia({audio: true});
                        try {
                            const track = stream.getAudioTracks()[0];
                            if (!track || track.readyState !== 'live' || !track.enabled || track.muted) {
                                done({
                                    error: 'Chrome mic track is not usable '
                                        + JSON.stringify({
                                            label: track && track.label,
                                            readyState: track && track.readyState,
                                            enabled: track && track.enabled,
                                            muted: track && track.muted,
                                        }),
                                    inputCount: inputs.length,
                                });
                                return;
                            }
                            if (hold) window.__voxyrnMicProbe = stream;
                            done({label: track.label, deviceId: track.getSettings().deviceId, inputCount: inputs.length});
                        } finally {
                            if (window.__voxyrnMicProbe !== stream) stream.getTracks().forEach(track => track.stop());
                        }
                    })().catch(error => done({error: String(error)}));
                """, keep_open)
                label = result.get("label", "")
                expected = route["capture_device"].strip().casefold()
                actual = re.sub(r"^(default|communications)\s*-\s*", "", label.strip().casefold())
                if result.get("error") or actual != expected:
                    raise RuntimeError(result.get("error") or f"Chrome opened {label!r}")
                if not self._prefer_default_microphone() and result.get("deviceId") in {
                    None, "", "default", "communications",
                }:
                    raise RuntimeError(f"Chrome did not explicitly select the assigned microphone {label!r}")
                save_status(route, gum_label=label, error="")
                return label
            except Exception as exc:
                last_error = str(exc)
                logger.warning(
                    "%s: Chrome microphone check attempt %d/3 failed: %s",
                    route["profile_name"],
                    attempt,
                    exc,
                )
                time.sleep(0.8 * attempt)
        save_status(route, gum_label="", error=last_error)
        raise RuntimeError(
            f"{route['profile_name']}: Chrome microphone check failed: {last_error}"
        )

    def selftest_selectors(self) -> dict:
        """Open Voice and report which selector groups still match — no dialing."""
        report: dict = {"ok": False, "url": "", "groups": {}, "missing": [], "challenge": False}
        if not self.driver:
            report["error"] = "browser_unavailable"
            return report
        try:
            self.driver.get(GV_URL)
            time.sleep(2)
        except WebDriverException as exc:
            report["error"] = str(exc)
            return report
        url = self.driver.current_url or ""
        report["url"] = url
        if is_google_verification_challenge(url):
            report["challenge"] = True
            report["error"] = "verification_required"
            logger.error(
                "GV self-test stopped: Google challenge at %s (no automatic retry)",
                url,
            )
            return report
        for group, selectors in SELECTOR_TABLE.items():
            hits = []
            for sel in selectors:
                try:
                    if sel.startswith("xpath:"):
                        els = self.driver.find_elements(By.XPATH, sel[len("xpath:") :])
                    else:
                        els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                    if any(el.is_displayed() for el in els):
                        hits.append(sel)
                except WebDriverException:
                    continue
            report["groups"][group] = hits
            if not hits:
                report["missing"].append(group)
        report["ok"] = "login_indicator" in report["groups"] and bool(report["groups"]["login_indicator"])
        return report

    def recover_session(self, login_timeout: float = 120.0) -> bool:
        """Restart Chrome after a WebDriver failure. Returns True if logged in."""
        logger.warning("Recovering Google Voice browser session after WebDriver error")
        self.close()
        try:
            self.launch()
        except WebDriverException as exc:
            logger.error("Browser relaunch failed: %s", exc)
            return False
        if self.is_logged_in():
            return True
        return self.wait_for_manual_login(timeout=login_timeout)

    def _focus_driver(self) -> bool:
        if not self.driver:
            return False
        try:
            self.driver.switch_to.window(self.driver.current_window_handle)
            self.driver.execute_script("window.focus();")
            return True
        except WebDriverException as exc:
            logger.error("Google Voice browser session is unavailable: %s", exc)
            self.driver = None
            return False

    # ------------------------------------------------------------------
    # Login detection
    # ------------------------------------------------------------------

    def is_logged_in(self) -> bool:
        if not self.driver:
            return False
        try:
            url = self.driver.current_url or ""
            if urlparse(url).hostname != "voice.google.com":
                return False
            return self._find_first("login_indicator", timeout=4) is not None
        except WebDriverException:
            return False

    def ensure_logged_in(
        self,
        email: str = "",
        password: str = "",
        timeout: float = 120.0,
    ) -> str:
        """Reuse a persistent session or establish one; never bypass MFA/CAPTCHA."""
        if self.is_logged_in():
            from src.gv_accounts import mark_session_ready
            mark_session_ready(self.profile_dir.name)
            return "ready"
        if not self.driver:
            return "browser_unavailable"
        if email and password:
            try:
                self.driver.get(
                    "https://accounts.google.com/AccountChooser"
                    "?continue=https%3A%2F%2Fvoice.google.com%2Fu%2F0%2Fcalls"
                )
                deadline = time.time() + timeout
                email_sent = False
                password_sent = False
                while time.time() < deadline:
                    if self.is_logged_in():
                        from src.gv_accounts import mark_session_ready
                        mark_session_ready(self.profile_dir.name)
                        return "ready"
                    url = self.driver.current_url or ""
                    if is_google_verification_challenge(url):
                        logger.error(
                            "Google verification/challenge detected for %s at %s. "
                            "Stopping this line cleanly — no automatic retry. "
                            "Complete verification manually, then restart the line.",
                            email,
                            url,
                        )
                        return "verification_required"
                    on_password = "/challenge/pwd" in (urlparse(url).path or "").lower()
                    # Account chooser: click the matching saved account tile when present.
                    if not email_sent and not on_password and "accountchooser" in (url or "").lower():
                        try:
                            tiles = self.driver.find_elements(
                                By.CSS_SELECTOR,
                                f"[data-email='{email}'], [data-identifier='{email}']",
                            )
                            for tile in tiles:
                                if tile.is_displayed():
                                    tile.click()
                                    email_sent = True
                                    time.sleep(2)
                                    break
                        except WebDriverException:
                            pass
                    if not email_sent and not on_password:
                        visible = self._first_of(_EMAIL_SELECTORS)
                        if visible:
                            self._fill_login_field(visible, email)
                            if not self._click_selectors(_EMAIL_NEXT_SELECTORS):
                                visible.send_keys(Keys.ENTER)
                            email_sent = True
                            time.sleep(2)
                            continue
                    visible = self._first_of(_PASSWORD_SELECTORS)
                    if visible and not password_sent:
                        self._fill_login_field(visible, password)
                        if not self._click_selectors(_PASSWORD_NEXT_SELECTORS):
                            visible.send_keys(Keys.ENTER)
                        password_sent = True
                        time.sleep(3)
                        continue
                    # Already past password: wait for Voice, or try direct calls URL.
                    if password_sent or email_sent:
                        host = (urlparse(url).hostname or "").lower()
                        if host in {"voice.google.com", "workspace.google.com"} and not self.is_logged_in():
                            try:
                                self.driver.get("https://voice.google.com/u/0/calls")
                            except WebDriverException:
                                pass
                    time.sleep(1)
            except WebDriverException as exc:
                logger.error("Automatic Google sign-in failed: %s", exc)
                return "login_error"
        if self.wait_for_manual_login(timeout=max(1, int(timeout))):
            from src.gv_accounts import mark_session_ready
            mark_session_ready(self.profile_dir.name)
            return "ready"
        return "login_timeout"

    def wait_for_manual_login(self, timeout: int = 300) -> bool:
        logger.info("Waiting up to %ds for manual Google login...", timeout)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.is_logged_in():
                return True
            time.sleep(2)
        return False

    # ------------------------------------------------------------------
    # Internal selector helpers
    # ------------------------------------------------------------------

    def _first_of(self, selectors: tuple[str, ...]):
        """Return the first displayed element matching a CSS selector or xpath: expression."""
        if not self.driver:
            return None
        for sel in selectors:
            try:
                if sel.startswith("xpath:"):
                    els = self.driver.find_elements(By.XPATH, sel[6:])
                else:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
            except WebDriverException:
                continue
            for el in els:
                try:
                    if el.is_displayed():
                        return el
                except WebDriverException:
                    continue
        return None

    def _click_selectors(self, selectors: tuple[str, ...]) -> bool:
        element = self._first_of(selectors)
        if element is None:
            return False
        try:
            if not element.is_enabled():
                return False
            _js_click(self.driver, element)
            return True
        except WebDriverException:
            return False

    def _fill_login_field(self, element, value: str) -> None:
        try:
            element.click()
        except WebDriverException:
            pass
        try:
            element.clear()
            element.send_keys(value)
        except WebDriverException:
            self._set_input_value(element, value)

    def _find_first(self, group: str, timeout: float = 5.0):
        """Try each selector in the group; return the first visible element."""
        selectors = _SEL.get(group, [])
        deadline = time.time() + timeout
        while time.time() < deadline:
            for sel in selectors:
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                    for el in els:
                        if el.is_displayed():
                            return el
                except (NoSuchElementException, WebDriverException):
                    pass
            time.sleep(0.3)
        return None

    def _click_first(self, group: str, timeout: float = 5.0) -> bool:
        """Click the first visible/enabled element from a selector group."""
        selectors = _SEL.get(group, [])
        deadline = time.time() + timeout
        while time.time() < deadline:
            for sel in selectors:
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                except WebDriverException:
                    continue
                for el in els:
                    try:
                        if el.is_displayed() and el.is_enabled():
                            _js_click(self.driver, el)
                            return True
                    except WebDriverException:
                        continue
            time.sleep(0.3)
        return False

    def _element_text(self, element) -> str:
        parts: list[str] = []
        for attr in ("aria-label", "title", "data-e2eid", "icon-name"):
            try:
                value = element.get_attribute(attr)
            except WebDriverException:
                value = ""
            if value:
                parts.append(str(value))
        try:
            text = getattr(element, "text", "")
        except WebDriverException:
            text = ""
        if text:
            parts.append(str(text))
        return " ".join(parts).strip()

    def _click_call_start_button(self, timeout: float = 8.0) -> bool:
        """
        Click the real outbound-call button, not Google Voice's "New call" FAB.

        Google Voice exposes several controls whose labels contain "call". A
        broad selector can accidentally click banner chrome such as
        "Learn more about calling numbers linked in your browser", which opens
        Help and never places the call.
        """
        selectors = _SEL.get("call_button", [])
        deadline = time.time() + timeout
        blocked = (
            "new call",
            "end call",
            "hang up",
            "hangup",
            "video call",
            "calling",
            "linked number",
            "learn more",
            "remind me",
            "register",
            "one-click",
            "one click",
            "availability",
            "receiving call",
        )
        wanted = ("call", "phone", "dial")
        while time.time() < deadline:
            ranked: list[tuple[int, object]] = []
            for sel in selectors:
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                except WebDriverException:
                    continue
                for el in els:
                    try:
                        if not (el.is_displayed() and el.is_enabled()):
                            continue
                        label = self._element_text(el).lower()
                        if any(term in label for term in blocked):
                            continue
                        if label and not any(term in label for term in wanted):
                            continue
                        # Prefer "Call (615) …" / call-button class over vague matches.
                        score = 0
                        if "call-button" in (el.get_attribute("class") or "").lower():
                            score += 50
                        if label.startswith("call") and any(ch.isdigit() for ch in label):
                            score += 40
                        elif label.strip() in {"call", "phone", "dial"}:
                            score += 20
                        ranked.append((score, el))
                    except WebDriverException:
                        continue
            if ranked:
                ranked.sort(key=lambda item: item[0], reverse=True)
                try:
                    _js_click(self.driver, ranked[0][1])
                    return True
                except WebDriverException:
                    pass
            time.sleep(0.3)
        return False

    def _set_input_value(self, element, value: str) -> None:
        """Set input text using native events when normal send_keys is blocked."""
        self.driver.execute_script(
            """
            const el = arguments[0];
            const value = arguments[1];
            const proto = el.tagName === 'TEXTAREA'
              ? window.HTMLTextAreaElement.prototype
              : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            el.focus();
            if (setter) {
              setter.call(el, value);
            } else {
              el.value = value;
            }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            """,
            element,
            value,
        )

    def _open_calls_page(self, *, force_reload: bool = False) -> bool:
        """Navigate to the Calls view where the keypad number input exists."""
        if self.driver and self.avoid_page_reload and not force_reload:
            try:
                url = self.driver.current_url or ""
                current = urlparse(url)
                if current.hostname == "voice.google.com" and "/calls" in current.path:
                    if self._find_first("number_input", timeout=1):
                        return True
                    if self._click_first("dialpad_open", timeout=1):
                        time.sleep(0.8)
                        return True
            except WebDriverException:
                pass
        try:
            self.driver.get(f"{GV_URL}/u/0/calls")
            time.sleep(1.5)
            current = urlparse(self.driver.current_url or "")
            return current.hostname == "voice.google.com" and "/calls" in current.path
        except WebDriverException as exc:
            logger.warning("Could not open Google Voice Calls page: %s", exc)
        if self._click_first("calls_tab", timeout=5):
            time.sleep(1.0)
            return True
        return False

    def _any_present(self, group: str) -> bool:
        for sel in _SEL.get(group, []):
            try:
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                if any(e.is_displayed() for e in els):
                    return True
            except WebDriverException:
                pass
        return False

    def _answered_controls_present(self) -> "tuple[bool, list[str]]":
        """
        Return (is_present, found_labels) for controls visible ONLY after answer.

        During ringing Google Voice shows only the hangup/end button.  After
        the remote party picks up, controls like Hold call, Mute call, Transfer
        the Call, Add a call, Record the call appear.  Seeing any one of these
        is reliable proof the call is CONNECTED.

        Must NOT include the dialpad/keypad button — that is visible pre-call.
        """
        found: list[str] = []
        for sel in _SEL.get("answered_controls", []):
            try:
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
            except WebDriverException:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    label = (
                        el.get_attribute("aria-label")
                        or el.get_attribute("title")
                        or getattr(el, "text", "")
                        or ""
                    ).strip()
                    if label:
                        found.append(label)
                except WebDriverException:
                    continue
        return bool(found), found

    def _connected_timer_evidence(self) -> Optional[str]:
        """
        Return timer-like connected-call evidence, if present.
        The hangup button appears while Google Voice is still ringing, so it is
        not enough to treat the call as answered.
        """
        for sel in _SEL.get("call_timer", []):
            try:
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
            except WebDriverException:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    raw_parts = (
                        getattr(el, "text", ""),
                        el.get_attribute("aria-label"),
                        el.get_attribute("title"),
                    )
                    text = " ".join(part for part in raw_parts if isinstance(part, str))
                    if _DURATION_RE.search(text) or (
                        "duration" in text.lower() and _DURATION_WORD_RE.search(text)
                    ):
                        return f"{sel} -> {text.strip() or '<duration element>'}"
                except WebDriverException:
                    continue

        # Google Voice changes internal selectors often. As a fallback, look for
        # a visible exact MM:SS/H:MM:SS text near an active call surface. This
        # still requires a call-active control, so a hangup button alone never
        # becomes CONNECTED.
        if self._any_present("call_active"):
            for text in self._visible_call_timer_texts():
                return f"visible duration text '{text}'"
        return None

    def _connected_timer_present(self) -> bool:
        return self._connected_timer_evidence() is not None

    def _visible_call_timer_texts(self) -> list[str]:
        if not self.driver:
            return []
        try:
            texts = self.driver.execute_script(
                """
                const visible = (el) => {
                  const s = window.getComputedStyle(el);
                  const r = el.getBoundingClientRect();
                  return s && s.visibility !== 'hidden' && s.display !== 'none' &&
                    r.width > 0 && r.height > 0 && r.bottom >= 0 && r.right >= 0 &&
                    r.top <= window.innerHeight && r.left <= window.innerWidth;
                };
                const hangups = Array.from(document.querySelectorAll('button,[role="button"],gv-icon-button'))
                  .filter(visible)
                  .filter((el) => {
                    const text = [
                      el.getAttribute('aria-label') || '',
                      el.getAttribute('title') || '',
                      el.getAttribute('icon-name') || '',
                      el.textContent || '',
                    ].join(' ').toLowerCase();
                    return text.includes('hang') || text.includes('end call') ||
                      text.includes('call_end') || text.includes('end-call');
                  })
                  .map((el) => el.getBoundingClientRect());
                if (!hangups.length) return [];
                const nearHangup = (rect) => hangups.some((h) => {
                  const cx = rect.left + rect.width / 2;
                  const cy = rect.top + rect.height / 2;
                  const hx = h.left + h.width / 2;
                  const hy = h.top + h.height / 2;
                  return Math.abs(cx - hx) <= 520 && Math.abs(cy - hy) <= 360;
                });
                const candidates = [];
                for (const el of Array.from(document.querySelectorAll('body *'))) {
                  if (!visible(el)) continue;
                  if (['SCRIPT', 'STYLE', 'BUTTON', 'A', 'INPUT', 'TEXTAREA'].includes(el.tagName)) continue;
                  const ownText = Array.from(el.childNodes)
                    .filter((n) => n.nodeType === Node.TEXT_NODE)
                    .map((n) => n.textContent || '')
                    .join(' ')
                    .replace(/\\s+/g, ' ')
                    .trim();
                  const text = ownText || ((el.children.length === 0 ? el.textContent : '') || '').replace(/\\s+/g, ' ').trim();
                  if (!text || text.length > 12) continue;
                  if (!/^(?:\\d{1,2}:)?\\d{1,2}:\\d{2}$/.test(text)) continue;
                  if (!nearHangup(el.getBoundingClientRect())) continue;
                  candidates.push(text);
                }
                return Array.from(new Set(candidates));
                """
            )
        except WebDriverException:
            return []
        if not isinstance(texts, list):
            return []
        cleaned: list[str] = []
        for item in texts:
            text = str(item or "").strip()
            if _EXACT_DURATION_RE.match(text) and not _AM_PM_RE.search(text):
                cleaned.append(text)
        return cleaned

    def _voicemail_cue_present(self) -> bool:
        """
        Return True only for voicemail evidence from the active call surface.

        Google Voice has persistent navigation/sidebar elements labelled
        "voicemail"; those are not proof that the outbound call reached
        voicemail. Keep this focused on leave-message/recording cues.
        """
        for sel in _SEL.get("voicemail_cue", []):
            try:
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
            except WebDriverException:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    if "voicemail-indicator" in sel or "voicemail-record" in sel:
                        return True
                    raw_parts = (
                        getattr(el, "text", ""),
                        el.get_attribute("aria-label"),
                        el.get_attribute("title"),
                        el.get_attribute("data-e2eid"),
                    )
                    text = " ".join(part for part in raw_parts if isinstance(part, str)).lower()
                    if (
                        "leave a message" in text
                        or "record after" in text
                        or "after the beep" in text
                        or "voicemail-record" in text
                    ):
                        return True
                except WebDriverException:
                    continue
        return False

    # ------------------------------------------------------------------
    # Dialing
    # ------------------------------------------------------------------

    def _active_call_surface_present(self) -> bool:
        return self._any_present("call_active") or bool(self._answered_controls_present()[0])

    def _wait_for_outbound_call_surface(self, timeout: float = 8.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._active_call_surface_present():
                return True
            time.sleep(0.3)
        return False

    def _reset_for_new_call(self) -> None:
        """Return Google Voice to a clean Calls page before dialing."""
        if self._active_call_surface_present():
            logger.info("Existing Google Voice call surface detected before dialing; hanging up")
            self.hangup_call()
            time.sleep(1.5)
        try:
            self.driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
            time.sleep(0.2)
        except WebDriverException:
            pass
        self._click_first("dismiss_button", timeout=0.8)

    def dial_number(self, phone: str, connect_timeout: int = 30) -> bool:
        if not self.driver:
            raise RuntimeError("Browser is not launched")

        if os.getenv("VOXYRN_COMPLIANCE_BYPASS", "").strip().lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from src.compliance import check_before_dial

            allowed, reason = check_before_dial(
                {
                    "phone": phone,
                    "consent_type": os.getenv("LIVE_DIAL_CONSENT_TYPE", "written"),
                    "states": os.getenv("LIVE_DIAL_STATE", ""),
                }
            )
            if not allowed:
                logger.error("Compliance blocked dial to %s: %s", phone, reason)
                return False

        if not self._focus_driver():
            return False
        time.sleep(0.5)
        self._reset_for_new_call()

        if not self._open_calls_page():
            logger.warning("Could not open Google Voice Calls page for %s", phone)
            return False

        if getattr(self, "line_route", None) is not None and not getattr(self, "use_browser_audio", False):
            from src.line_audio import check_tone

            self.stop_line_monitor()
            check_tone(self.line_route)

        # Google Voice can keep the keypad open between sessions. If the
        # number input is already visible, start there.
        opened = self._find_first("number_input", timeout=2) is not None
        for sel in _SEL["dialpad_open"]:
            if opened:
                break
            try:
                els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                btn = next((e for e in els if e.is_displayed() and e.is_enabled()), None)
                if btn is None:
                    continue
                _js_click(self.driver, btn)
                time.sleep(1.2)
                opened = True
                break
            except WebDriverException:
                continue

        if not opened:
            logger.info("Dialpad not available; reopening Calls surface before retrying %s", phone)
            if self._open_calls_page(force_reload=not self.avoid_page_reload):
                time.sleep(0.8)
                opened = self._find_first("number_input", timeout=2) is not None
                if not opened:
                    opened = self._click_first("dialpad_open", timeout=5)
                    if opened:
                        time.sleep(1.2)

        if not opened:
            logger.warning("Could not open Google Voice new-call dialpad for %s", phone)
            return False

        # Type the number
        number_input = self._find_first("number_input", timeout=8)
        if number_input is None:
            logger.warning("Could not find number input for %s", phone)
            return False

        try:
            _js_click(self.driver, number_input)
            number_input.send_keys(Keys.CONTROL + "a")
            number_input.send_keys(Keys.DELETE)
            time.sleep(0.2)
            number_input.send_keys(phone)
        except WebDriverException as exc:
            logger.warning("Direct number entry failed; retrying with DOM input events: %s", exc)
            try:
                self._set_input_value(number_input, phone)
            except WebDriverException as js_exc:
                logger.warning("Could not type number for %s: %s", phone, js_exc)
                return False
        time.sleep(0.8)

        try:
            typed_value = (number_input.get_attribute("value") or "").strip()
            typed_digits = "".join(ch for ch in typed_value if ch.isdigit())
            phone_digits = "".join(ch for ch in phone if ch.isdigit())
            if phone_digits and typed_digits[-len(phone_digits):] != phone_digits:
                logger.warning(
                    "Google Voice number input did not retain %s (value=%r); retrying DOM input",
                    phone,
                    typed_value,
                )
                self._set_input_value(number_input, phone)
                time.sleep(0.5)
        except WebDriverException as exc:
            logger.debug("Could not verify typed Google Voice number: %s", exc)

        # Final mic check in the dial tab immediately before Dial — after any
        # Calls reload / dialpad reopen that would invalidate an earlier probe.
        if getattr(self, "line_route", None) is not None:
            self.verify_line_microphone()

        # Click call button
        called = self._click_call_start_button(timeout=8)
        if called:
            time.sleep(2)

        if not called:
            try:
                number_input.send_keys(Keys.RETURN)
                time.sleep(2)
                called = True
            except WebDriverException:
                return False

        wait_s = min(20.0, max(8.0, float(connect_timeout) / 2.5))
        if not self._wait_for_outbound_call_surface(timeout=wait_s):
            # Dismiss the "working microphone" modal if it blocked the dial.
            try:
                body = (self.driver.find_element(By.TAG_NAME, "body").text or "")
            except WebDriverException:
                body = ""
            body_l = body.lower()
            if "working microphone" in body_l:
                voice_mic_error = ""
                try:
                    voice_mic_error = str(
                        self.driver.execute_script(
                            "return window.__voxyrnLastMicError || '';"
                        )
                        or ""
                    )
                except WebDriverException:
                    voice_mic_error = ""
                logger.warning(
                    "Google Voice blocked dial for %s: no working microphone%s",
                    phone,
                    f" (Voice getUserMedia: {voice_mic_error})" if voice_mic_error else "",
                )
                try:
                    close_btns = self.driver.find_elements(
                        By.CSS_SELECTOR, "button"
                    )
                    for btn in close_btns:
                        label = ((btn.text or "") + " " + (btn.get_attribute("aria-label") or "")).lower()
                        if "close" in label and btn.is_displayed():
                            _js_click(self.driver, btn)
                            break
                except WebDriverException:
                    pass
                return False
            # Some GV builds flash the hangup control briefly or only show
            # "Calling…" text. Treat visible calling cues as dial success.
            if any(tok in body_l for tok in ("calling", "connecting", "ringing", "hang up", "end call")):
                logger.info("Dial accepted via page cue for %s", phone)
                return True
            logger.warning("Dial action did not produce an active Google Voice call surface for %s", phone)
            return False

        return True

    # ------------------------------------------------------------------
    # Call state detection — drives the CallSession state machine
    # ------------------------------------------------------------------

    def detect_call_state(
        self,
        session: CallSession,
        poll_interval: float = 0.75,
        timeout: float = 90.0,
        ctrl_confirm_polls: int = 2,
        *,
        min_ring_seconds: float = MIN_RING_SECONDS_DEFAULT,
        max_ring_seconds: float = MAX_RING_SECONDS_DEFAULT,
        voicemail_detect_seconds: float = VOICEMAIL_DETECT_SECONDS_DEFAULT,
        answer_audio: CallAnswerAudio | None = None,
    ) -> CallState:
        """Call-state machine gate to avoid hanging up before pickup.

        Fix rationale:
        - Previous logic could treat ringing/no-answer artifacts as voicemail.
        - We now explicitly stage:
          DIALING -> RINGING -> (ANSWERED or VOICEMAIL) or NO_ANSWER/ENDED.

        Returns the final CallState and updates session.transition() on each change.

        Rules implemented (minimal, targeted):
        1) After dialing, enter RINGING.
        2) During RINGING, never start ConversationLoop (handled in main.py).
        3) During RINGING, do not mark voicemail/VOICEMAIL until ANSWERED window starts.
        4) If still not answered by MAX_RING_SECONDS => NO_ANSWER.
        5) Voicemail detection only allowed for the first VOICEMAIL_DETECT_SECONDS after
           ANSWERED begins.
        """
        if not self.driver:
            if not session.is_terminal():
                session.transition(CallState.FAILED, "browser not running")
            return CallState.FAILED

        # Callers sometimes start detect_call_state from IDLE after dial_number().
        # Promote through the legal chain so CONNECTED is never an illegal jump.
        if session.state == CallState.IDLE:
            session.transition(CallState.DIALING, "detect_call_state assumed dial already started")
        if session.state == CallState.DIALING:
            session.transition(CallState.RINGING, "dial confirmed, entering RINGING")

        start_ts = time.time()
        deadline = start_ts + timeout
        # Important for unit tests: allow the caller-provided `timeout` to fully
        # control loop duration even if max_ring_seconds is passed.
        # We still use max_ring_seconds as a semantic gate elsewhere.


        ctrl_consecutive = 0
        answered_in_this_detect_call = False
        if session.state == CallState.CONNECTED and session.connected_at is not None:
            answered_ts: float | None = session.connected_at.timestamp()
        elif session.state == CallState.CONNECTED:
            answered_ts = start_ts
        else:
            answered_ts = None
        next_poll_log_ts = 0.0

        while time.time() < deadline:
            now = time.time()
            elapsed = now - start_ts

            # ---------------- ANSWERED detection (timer/answered controls) ----------------
            timer_evidence = self._connected_timer_evidence()
            timer_present = timer_evidence is not None or self._connected_timer_present()
            if timer_present and timer_evidence is None:
                timer_evidence = "call timer visible"
            ctrl_present, ctrl_labels = self._answered_controls_present()
            caller_audio = answer_audio.answered() if answer_audio is not None else False
            ringback = bool(answer_audio is not None and answer_audio.ringback_heard and not caller_audio)
            voicemail_cue = self._voicemail_cue_present()
            voicemail_page = self._page_contains_voicemail()
            ended_banner = self._any_present("call_ended_banner")
            call_active = self._any_present("call_active")

            if now >= next_poll_log_ts:
                logger.info(
                    "CALL_STATE poll state=%s elapsed_ring=%.1fs min_ring=%.1fs max_ring=%.1fs "
                    "timer=%s controls=%s call_active=%s ended_banner=%s voicemail_dom=%s "
                    "voicemail_page=%s caller_audio=%s ringback=%s",
                    session.state.value,
                    elapsed,
                    float(min_ring_seconds),
                    float(max_ring_seconds),
                    timer_evidence or False,
                    ctrl_labels if ctrl_present else [],
                    call_active,
                    ended_banner,
                    voicemail_cue,
                    voicemail_page,
                    caller_audio,
                    ringback,
                )
                next_poll_log_ts = now + max(2.0, float(poll_interval))

            if answered_ts is None:
                # Still ringing. Only declare ANSWERED after min_ring_seconds.
                answered_gate = elapsed >= float(min_ring_seconds)

                if answered_gate and timer_present and not ringback:
                    logger.info("ANSWERED: call timer detected after %.1fs: %s", elapsed, timer_evidence)
                    answered_ts = now
                    answered_in_this_detect_call = True
                    session.transition(CallState.CONNECTED, f"answered: call timer visible: {timer_evidence}")

                elif answered_gate and ctrl_present:
                    ctrl_consecutive += 1
                    if ctrl_consecutive >= ctrl_confirm_polls and (answer_audio is None or caller_audio):
                        reason = (
                            f"answered controls stable ({ctrl_consecutive}× polls): "
                            + ", ".join(ctrl_labels[:4])
                        )
                        if caller_audio:
                            reason += " with caller audio"
                        logger.info("ANSWERED: %s", reason)
                        answered_ts = now
                        answered_in_this_detect_call = True
                        session.transition(CallState.CONNECTED, reason)
                elif not answered_gate and (timer_present or ctrl_present):
                    logger.info(
                        "ANSWERED evidence seen before min ring; holding in RINGING "
                        "(elapsed=%.1fs min=%.1fs timer=%s controls=%s)",
                        elapsed,
                        float(min_ring_seconds),
                        bool(timer_present),
                        ctrl_labels if ctrl_present else [],
                    )
                else:
                    if ctrl_consecutive > 0:
                        logger.debug(
                            "ANSWERED debounce reset after ringing (elapsed=%.1fs, ctrl_consecutive=%d)",
                            elapsed,
                            ctrl_consecutive,
                        )
                    ctrl_consecutive = 0

                if answered_ts is None:
                    # ---------------- Still ringing ----------------
                    if voicemail_cue or voicemail_page:
                        logger.info(
                            "RINGING: ignoring voicemail cue before answered evidence "
                            "(elapsed=%.1fs dom=%s page=%s)",
                            elapsed,
                            voicemail_cue,
                            voicemail_page,
                        )
                    if ended_banner and elapsed < float(min_ring_seconds):
                        logger.info(
                            "RINGING: ignoring call-ended banner before min ring "
                            "(elapsed=%.1fs min=%.1fs)",
                            elapsed,
                            float(min_ring_seconds),
                        )
                    elif ended_banner:
                        session.transition(CallState.ENDED, "call-ended banner detected after min ring")
                        logger.info(
                            "ENDED: call-ended banner after %.1fs while ringing (timeout_reason=ended_banner)",
                            elapsed,
                        )
                        return CallState.ENDED
                    if elapsed >= float(max_ring_seconds):
                        logger.info(
                            "NO_ANSWER: max ring elapsed (elapsed=%.1fs max=%.1fs timeout_reason=max_ring_seconds)",
                            elapsed,
                            float(max_ring_seconds),
                        )
                        session.transition(CallState.FAILED, "no answer (max ring seconds elapsed)")
                        return CallState.FAILED

                    time.sleep(poll_interval)
                    continue

            # Post-answer: DOM voicemail scan (capped for speed) before declaring live CONNECTED.
            if answered_ts is not None:
                since_answer = now - answered_ts
                dom_scan_window = min(
                    float(voicemail_detect_seconds),
                    POST_CONNECT_VOICEMAIL_SCAN_CAP_SECONDS,
                )
                if caller_audio:
                    dom_scan_window = 0.0
                if since_answer <= dom_scan_window:
                    if voicemail_cue or voicemail_page:
                        session.transition(CallState.VOICEMAIL, "voicemail detected shortly after ANSWERED")
                        logger.info(
                            "VOICEMAIL: detected after answered evidence "
                            "(elapsed=%.1fs since_answer=%.1fs dom=%s page=%s audio_classifier=%s)",
                            elapsed,
                            since_answer,
                            voicemail_cue,
                            voicemail_page,
                            "not_available_in_dom_detector",
                        )
                        return CallState.VOICEMAIL
                elif voicemail_cue or voicemail_page:
                    logger.info(
                        "CONNECTED: ignoring late voicemail cue outside detect window "
                        "(since_answer=%.1fs window=%.1fs dom=%s page=%s)",
                        since_answer,
                        dom_scan_window,
                        voicemail_cue,
                        voicemail_page,
                    )
                if (
                    answered_in_this_detect_call
                    and session.state == CallState.CONNECTED
                    and since_answer >= dom_scan_window
                ):
                    logger.info(
                        "CONNECTED: post-answer voicemail scan complete (since_answer=%.1fs window=%.1fs)",
                        since_answer,
                        dom_scan_window,
                    )
                    return CallState.CONNECTED

                if answered_in_this_detect_call and since_answer < dom_scan_window:
                    time.sleep(poll_interval)
                    continue

            # ---------------- ENDED detection (after post-answer scan or follow-up watch) ----------------
            if ended_banner:
                if not session.is_terminal():
                    session.transition(CallState.ENDED, "call-ended banner detected")
                logger.info(
                    "ENDED: call-ended banner detected (state=%s elapsed=%.1fs timeout_reason=ended_banner)",
                    session.state.value,
                    elapsed,
                )
                return CallState.ENDED

            # When the call ends, the hangup button disappears.
            if session.state == CallState.CONNECTED and not call_active:
                logger.info("ENDED: active call controls vanished (hangup button gone)")
                session.transition(CallState.ENDED, "active call controls vanished")
                return CallState.ENDED

            time.sleep(poll_interval)

        # ---------------- NO_ANSWER vs FAILED ----------------
        # If we timed out while still ringing, treat as no-answer.
        if session.state == CallState.RINGING:
            logger.info(
                "NO_ANSWER: did not detect ANSWERED within min/max ring window (min=%.1fs max=%.1fs)",
                float(min_ring_seconds), float(max_ring_seconds),
            )
            session.transition(CallState.FAILED, "no answer (timed out waiting for ANSWERED)" )
            return CallState.FAILED

        if session.state == CallState.CONNECTED:
            logger.info(
                "CONNECTED: detect_call_state deadline reached after answer scan for %s",
                session.phone,
            )
            return CallState.CONNECTED
        if session.state == CallState.VOICEMAIL:
            return CallState.VOICEMAIL

        logger.warning("detect_call_state timed out after %.0fs for %s", timeout, session.phone)
        if not session.is_terminal():
            session.transition(CallState.FAILED, "state detection timeout")
        return CallState.FAILED

    def _active_call_dom_text(self) -> str:
        """Return lowercase text from the active-call surface only (not full page)."""
        if not self.driver:
            return ""
        for group in ("call_active", "answered_controls", "call_timer"):
            for sel in _SEL.get(group, []):
                try:
                    for el in self.driver.find_elements(By.CSS_SELECTOR, sel):
                        if el.is_displayed():
                            text = (el.text or "").strip().lower()
                            if text:
                                return text
                except WebDriverException:
                    continue
        try:
            for el in self.driver.find_elements(By.CSS_SELECTOR, "[role='dialog'], [aria-label*='call' i]"):
                if el.is_displayed():
                    text = (el.text or "").strip().lower()
                    if text and len(text) < 8000:
                        return text
        except WebDriverException:
            pass
        return ""

    def _page_contains_voicemail(self) -> bool:
        try:
            scoped = self._active_call_dom_text()
            if scoped:
                return any(phrase in scoped for phrase in _VOICEMAIL_PAGE_PHRASES)
            src = self.driver.page_source.lower()
            return any(phrase in src for phrase in _VOICEMAIL_PAGE_PHRASES)
        except WebDriverException:
            return False

    # ------------------------------------------------------------------
    # Voicemail beep wait
    # ------------------------------------------------------------------

    def voicemail_dom_cue(self) -> bool:
        """True when the live call panel, not the voicemail inbox, shows a mailbox cue."""
        return self._voicemail_cue_present() or self._page_contains_voicemail()

    def answered_call_panel_text(self) -> str:
        """Visible call-panel labels for one log line. Not the whole page."""
        if not self.driver:
            return ""
        labels: list[str] = []
        try:
            elements = self.driver.find_elements(
                By.CSS_SELECTOR,
                "button, [role='dialog'], [aria-label*='call' i]",
            )
        except WebDriverException:
            elements = []
        for el in elements:
            try:
                if not el.is_displayed():
                    continue
                label = (el.get_attribute("aria-label") or el.get_attribute("title") or "").strip()
            except WebDriverException:
                continue
            if label and label not in labels:
                labels.append(label)
            if len(labels) >= 12:
                break
        scoped = self._active_call_dom_text()
        if scoped and scoped not in " ".join(labels).lower():
            labels.append(scoped[:240])
        return " | ".join(labels)[:500]

    def is_call_screening_active(self) -> bool:
        """True when Google Voice call screening asks for name/purpose."""
        if not self.driver:
            return False
        if self._any_present("screening_input"):
            return True
        try:
            src = self.driver.page_source.lower()
            return any(phrase in src for phrase in _SCREENING_PAGE_PHRASES)
        except WebDriverException:
            return False

    def wait_for_live_after_screening(
        self,
        timeout: float = 25.0,
        poll_interval: float = 0.5,
    ) -> bool:
        """The call timer is already on screen for a mailbox. It is not a person picking up.

        The conversation loop listens for a real voice or a later beep. This
        does not block that listener, and it does not report a live answer.
        """
        del timeout, poll_interval
        logger.info(
            "Call screening stays on the audio listener; the call timer is not a pickup"
        )
        return False

    def wait_for_voicemail_ready(
        self,
        max_wait: float = 8.0,
        min_ready_after: float = 4.0,
    ) -> bool:
        """
        Wait briefly for voicemail recording surface (not 30s beep-only wait).
        Returns True when safe to start playing the voicemail message.
        """
        deadline = time.time() + max_wait
        started = time.time()
        ready_after = max(0.0, min_ready_after)
        while time.time() < deadline:
            elapsed = time.time() - started
            if self._voicemail_cue_present() or self._page_contains_voicemail():
                if elapsed >= ready_after:
                    time.sleep(0.15)
                    return True
            elif elapsed >= ready_after and ready_after <= 0.5:
                # Audio detection already decided this is a mailbox.
                return True
            time.sleep(0.2)
        return True

    def wait_for_voicemail_beep(self, timeout: float = 8.0) -> bool:
        """Backward-compatible alias for short voicemail-ready wait."""
        return self.wait_for_voicemail_ready(max_wait=timeout, min_ready_after=2.0)

    # ------------------------------------------------------------------
    # Hangup
    # ------------------------------------------------------------------

    def hangup_call(self) -> bool:
        self.stop_line_monitor()
        if not self.driver:
            return False
        if not self._focus_driver():
            return False

        if self._click_first("hangup_button", timeout=8):
            time.sleep(1)
            return True

        try:
            self.driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
            time.sleep(0.5)
            return True
        except WebDriverException:
            return False

    # ------------------------------------------------------------------
    # Microphone device check
    # ------------------------------------------------------------------

    def check_microphone_device(self, device_name_hint: str = "CABLE Output") -> "tuple[bool, list[str]]":
        """
        Enumerate audio input devices visible to Chrome via JS mediaDevices.enumerateDevices().
        Returns (hint_found, [device_labels]).

        Device labels are only populated when mic permission is granted for the page.
        We grant it at launch via opts.prefs media_stream_mic=1, so labels should appear
        once voice.google.com is loaded.
        """
        if not self.driver:
            return False, []
        try:
            devices = self.driver.execute_async_script(
                """
                var done = arguments[0];
                if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) {
                    done([]);
                    return;
                }
                navigator.mediaDevices.enumerateDevices()
                    .then(function(devs) {
                        done(devs
                            .filter(function(d) { return d.kind === 'audioinput'; })
                            .map(function(d) {
                                return d.label || ('id:' + (d.deviceId || '').slice(0, 8));
                            })
                        );
                    })
                    .catch(function() { done([]); });
                """
            )
        except WebDriverException as exc:
            logger.debug("check_microphone_device: JS enumerate failed: %s", exc)
            return False, []

        if not isinstance(devices, list):
            devices = []

        hint_lower = device_name_hint.lower()
        found = any(hint_lower in (label or "").lower() for label in devices)
        return found, [str(d) for d in devices]

    def warn_if_mic_not_set(self, device_name_hint: str = "CABLE Output") -> None:
        """
        Log an actionable warning if device_name_hint is not visible as a Chrome audio input.

        Tony's TTS plays to CABLE Input (output device). VB-CABLE routes it to
        CABLE Output (input/recording device). Chrome must be configured to use
        CABLE Output as its microphone for voice.google.com — otherwise the call
        hears the laptop mic, not Tony.
        """
        self.ensure_microphone_device(device_name_hint)

    def ensure_microphone_device(self, device_name_hint: str = "CABLE Output") -> bool:
        """
        Verify Chrome can see the VB-CABLE mic and warm getUserMedia with it.
        Relies on Windows default recording device already being CABLE Output
        (set by src.audio_setup.ensure_live_call_audio before launch).
        """
        found, devices = self.check_microphone_device(device_name_hint)
        if not found:
            # Permission labels sometimes empty until getUserMedia runs once
            self._warm_microphone_permission(device_name_hint)
            found, devices = self.check_microphone_device(device_name_hint)

        if found:
            match = next(
                (d for d in devices if device_name_hint.lower() in d.lower()),
                device_name_hint,
            )
            warmed = self._warm_microphone_permission(device_name_hint)
            logger.info(
                "Microphone OK: '%s' is available in Chrome as audio input (warmed=%s)",
                match,
                warmed,
            )
            return True

        logger.warning(
            "MICROPHONE NOT SET: '%s' not detected as a Chrome audio input.\n"
            "Ashley TTS audio will NOT reach the Google Voice call.\n"
            "Auto-setup should have set Windows default mic to CABLE Output.\n"
            "\nManual fix if needed:\n"
            "  1. Windows Sound settings → Input → CABLE Output\n"
            "  2. Chrome lock icon on voice.google.com → Microphone → CABLE Output\n"
            "  3. Reload the Google Voice tab (F5)\n"
            "\nIf '%s' is not in the list, install VB-CABLE: https://vb-audio.com/Cable/",
            device_name_hint,
            device_name_hint,
        )
        if devices:
            logger.info("Audio inputs Chrome can currently see: %s", ", ".join(devices))
        else:
            logger.info(
                "No labeled audio inputs returned by Chrome. "
                "Possible causes: VB-CABLE not installed, mic permission not yet granted "
                "for voice.google.com, or page not fully loaded."
            )
        return False

    def _warm_microphone_permission(self, device_name_hint: str = "CABLE Output") -> bool:
        """Request a short getUserMedia stream preferring the VB-CABLE input."""
        if not self.driver:
            return False
        hint = (device_name_hint or "CABLE Output").replace("\\", "\\\\").replace("'", "\\'")
        try:
            ok = self.driver.execute_async_script(
                f"""
                var done = arguments[0];
                var hint = '{hint}'.toLowerCase();
                if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
                    done(false);
                    return;
                }}
                navigator.mediaDevices.enumerateDevices().then(function(devs) {{
                    var cable = devs.find(function(d) {{
                        return d.kind === 'audioinput' && (d.label || '').toLowerCase().indexOf(hint) >= 0;
                    }});
                    var constraints = cable
                        ? {{ audio: {{ deviceId: {{ ideal: cable.deviceId }} }} }}
                        : {{ audio: true }};
                    return navigator.mediaDevices.getUserMedia(constraints);
                }}).then(function(stream) {{
                    try {{
                        stream.getTracks().forEach(function(t) {{ t.stop(); }});
                    }} catch (e) {{}}
                    done(true);
                }}).catch(function() {{ done(false); }});
                """
            )
            return bool(ok)
        except WebDriverException as exc:
            logger.debug("Microphone warm-up failed: %s", exc)
            return False

    def unmute_call_microphone(self) -> bool:
        """Click Unmute if the live call mic is muted."""
        if not self.driver:
            return False
        try:
            clicked = self.driver.execute_script(
                """
                const nodes = [...document.querySelectorAll('button,[role=button]')];
                const hit = nodes.find(n => {
                  const label = ((n.getAttribute('aria-label') || '') + ' ' + (n.innerText || '')).toLowerCase();
                  return label.includes('unmute');
                });
                if (hit) { hit.click(); return true; }
                return false;
                """
            )
            if clicked:
                logger.info("Unmuted Google Voice call microphone")
                return True
        except WebDriverException as exc:
            logger.debug("unmute_call_microphone failed: %s", exc)
        return False

    # ------------------------------------------------------------------
    # Diagnostic snapshot (used by --diagnose-call-state CLI mode)
    # ------------------------------------------------------------------

    def take_dom_snapshot(self, phase: str) -> dict:
        """
        Capture a sanitized DOM snapshot for call-state diagnostics.
        Returns a dict ready to be JSON-serialised.
        No customer data: only aria-labels, classes, placeholder text.
        """
        snap: dict = {
            "ts": time.time(),
            "phase": phase,
            "url": "",
            "buttons": [],
            "inputs": [],
            "selector_hits": {},
            "call_timer_found": False,
            "answered_controls_found": [],
            "call_active_found": False,
        }
        if not self.driver:
            return snap
        try:
            snap["url"] = self.driver.current_url or ""
        except WebDriverException:
            pass

        # Visible buttons — collect aria-label / title / text (no content data)
        try:
            for el in self.driver.find_elements(By.TAG_NAME, "button"):
                try:
                    if not el.is_displayed():
                        continue
                    label = (
                        el.get_attribute("aria-label")
                        or el.get_attribute("title")
                        or el.text or ""
                    ).strip()
                    if label:
                        snap["buttons"].append(label)
                except WebDriverException:
                    pass
        except WebDriverException:
            pass

        # Visible inputs — placeholder / aria-label only
        try:
            for el in self.driver.find_elements(By.TAG_NAME, "input"):
                try:
                    if not el.is_displayed():
                        continue
                    hint = (
                        el.get_attribute("placeholder")
                        or el.get_attribute("aria-label") or ""
                    ).strip()
                    if hint:
                        snap["inputs"].append(hint)
                except WebDriverException:
                    pass
        except WebDriverException:
            pass

        # Test every known selector group
        for group in _SEL:
            hits = []
            for sel in _SEL[group]:
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, sel)
                    visible = [
                        e.get_attribute("aria-label") or e.text or sel
                        for e in els if e.is_displayed()
                    ]
                    hits.extend(visible)
                except WebDriverException:
                    pass
            if hits:
                snap["selector_hits"][group] = hits

        snap["call_timer_found"] = self._connected_timer_present()
        ctrl_found, ctrl_labels = self._answered_controls_present()
        snap["answered_controls_found"] = ctrl_labels
        snap["call_active_found"] = self._any_present("call_active")
        return snap

    # ------------------------------------------------------------------
    # Legacy helpers (kept for backward compatibility)
    # ------------------------------------------------------------------

    def _is_call_active(self) -> bool:
        return self._any_present("call_active")

    def is_call_active(self) -> bool:
        """Return True while Google Voice still shows an active call control."""
        return self._is_call_active()

    def wait_for_call_connect(self, timeout: int = 30) -> bool:
        session = CallSession(phone="", contact_name="legacy wait")
        session.transition(CallState.DIALING, "legacy wait_for_call_connect")
        return self.detect_call_state(session, poll_interval=1.0, timeout=float(timeout)) == CallState.CONNECTED

    def wait_for_call_end(self, timeout: int = 300) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._is_call_active():
                return True
            time.sleep(2)
        return False

    def detect_voicemail(self) -> bool:
        return self._page_contains_voicemail()
