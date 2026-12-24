"""Launch gv_1 Chrome, dump mic labels + getUserMedia result (no dedicated-mic CDP)."""
from __future__ import annotations
import sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.google_voice import GoogleVoiceBrowser
from src.line_audio import account_route, check_tone, configure_mixer, set_profile_microphone, acquire_line_session

profile = "gv_1"
route = account_route(profile)
assert route
session = acquire_line_session()
try:
    configure_mixer(route)
    print("tone", check_tone(route), flush=True)
    set_profile_microphone(route, ROOT / "chrome_profiles" / profile)
    browser = GoogleVoiceBrowser(profile_name=profile, headless=False)
    # Skip line_route CDP by launching without line route temporarily
    browser.line_route = None
    browser._line_session = None
    browser._launch_browser()
    time.sleep(2)
    result = browser.driver.execute_async_script("""
        const done = arguments[arguments.length - 1];
        (async () => {
          const media = navigator.mediaDevices;
          let devices = await media.enumerateDevices();
          const info = {before: devices.filter(d=>d.kind==='audioinput').map(d=>({id:d.deviceId.slice(0,8), label:d.label}))};
          try {
            const stream = await media.getUserMedia({audio:true});
            const track = stream.getAudioTracks()[0];
            info.gum = {label: track.label, settings: track.getSettings()};
            stream.getTracks().forEach(t=>t.stop());
            devices = await media.enumerateDevices();
            info.after = devices.filter(d=>d.kind==='audioinput').map(d=>({id:d.deviceId.slice(0,8), label:d.label}));
          } catch (e) {
            info.gum_error = String(e);
          }
          done(info);
        })().catch(e => done({error:String(e)}));
    """)
    print(result, flush=True)
    browser.close()
finally:
    try:
        session.close()
    except Exception:
        pass
