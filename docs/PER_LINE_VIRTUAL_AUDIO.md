# Per-line virtual audio on Windows

Each numbered Chrome profile uses the full WASAPI playback and microphone names saved on its Google Voice account. The playback endpoint carries agent speech. The microphone endpoint is the one Chrome sends to Google Voice. Prospect audio uses the Windows speaker loopback during this sequential rollout.

## Inventory and mapping

1. Run `python -m sounddevice` under SYSTEM and again from the interactive Windows console. Use the **Windows WASAPI** rows. In Chrome, verify the same microphone with the command below.
2. Assign each enabled `gv_N` a private render/capture pair in **Settings → Google Voice accounts**. Use the full displayed WASAPI names. If Windows lists multiple render endpoints with one name, give the account a unique `loopback_device` label such as `Line2 Playback` and set both `loopback_wasapi_name` to the full endpoint name and `loopback_endpoint_id` to its verified Windows endpoint ID in the local account file. Treat WDM-KS-only Point endpoints as unavailable for Chrome routing.
3. For Voicemeeter, configure each input strip to feed only its assigned bus. To let the dialer apply a route, set `voicemeeter_strip` (zero-based) and `voicemeeter_bus` (such as `B1`) on that account in the local `data/gv_accounts.json`. Leave both fields unset for a direct VB-CABLE pair or a route managed in Voicemeeter. Provision any needed VAIO extensions or additional cable pairs before enabling the matching routes.
4. Use the Windows console for tests that open Chrome. From an elevated RDP session, `tscon <session-id> /dest:console` transfers the session and disconnects the RDP viewer. Use `query user` to identify the session.

## Validate three lines before expanding

```powershell
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 gv_2 gv_3 --isolation
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 gv_2 gv_3 --chrome
```

The tone test sends a 0.5-second tone. Each intended mic must show at least **0.05** at the injected frequency. Each other mic must stay below **0.005**. The Chrome check opens and closes one profile at a time and must report the configured mic. The **Preflight Checks** page displays the latest tone peak, Chrome track label, and passive connected-call mic peak for each line. The connected-call check measures samples on the mic without injecting another tone or saving its audio. Confirm delivery from the destination phone.

When the tone and Chrome checks pass, run one live test at a time using an authorized test number. The command prompts before dialing and plays a fixed phrase with the configured TTS engine, so the audio test can run without an LLM API key.

```powershell
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 --phone <authorized-E164-number>
```

Confirm that the phone rings, the agent speaks after pickup, and the conversation ends cleanly. Repeat for `gv_2` and `gv_3`, then validate `gv_4` through `gv_8` with the same gate. The Windows rollout holds one browser session at a time because it sets the Windows default recording device for that line.
