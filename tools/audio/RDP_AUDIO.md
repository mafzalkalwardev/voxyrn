# RDP audio on this host

## What works now

- **VB-CABLE** + **Voicemeeter VAIO** are installed.
- **SYSTEM / Session 0** can see all devices and play into `CABLE Input`.
- The dialer falls back to a **SYSTEM helper** for TTS when the RDP session has `waveOut=0`.
- Cable loop proven: TTS → CABLE Input → CABLE Output (peak ~0.8).

## Windows microphone privacy

Chrome may list `CABLE Output` and still fail `getUserMedia` with
`NotAllowedError: Permission denied by system` when

`HKCU\...\ConsentStore\microphone` → `Value=Deny`.

`ensure_live_call_audio()` sets that to `Allow`. Google Voice then stops showing
“You can't make a call without a working microphone.”

## Console vs RDP

If the session flips back to `rdp-tcp`, PortAudio often dies (`-9986`) and Chrome
loses mics again. Live scripts call `restore_console_audio_session()` which runs
`tscon <id> /dest:console` and waits for devices. Keep RDP client audio set to
**Play on this computer** only if you must stay on `rdp-tcp`; otherwise prefer
console for dials.

## What the RDP session still blocks

Interactive RDP (`rdp-tcp`) often hides local audio endpoints (`waveOut=0`, PortAudio `-9986`).
Chrome cannot select `CABLE Output` as the mic until the session sees devices.

## Fix (one reconnect)

In your RDP client (mstsc / Windows App):

1. **Show options → Local Resources → Remote audio → Settings**
2. Set playback to **Play on remote computer** (`audiomode:i:1`)
3. Disable audio recording redirection if offered
4. Reconnect

Or open `tools/audio/reconnect_local_audio.rdp` after pointing `full address` at this host.

After reconnect, run:

```powershell
python tools\audio\probe_wave.py
python -m src.main --preflight
```

You should see `CABLE In` / `CABLE Output` / Voicemeeter devices.

## Route

| Role | Device |
|------|--------|
| TTS playback | CABLE Input (SYSTEM helper if needed) |
| Chrome mic | CABLE Output |
| Chrome speaker | Voicemeeter VAIO (Speakers) |
| STT capture | Voicemeeter Out 1 |

## Chrome profile ready for GV login

`chrome_profiles/gv_primary` — mic permission prefs patched for voice.google.com.
