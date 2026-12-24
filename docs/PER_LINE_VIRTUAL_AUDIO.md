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
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 gv_2 gv_3 --chrome --attempts 3
```

The tone test sends a 0.5-second tone. Each intended mic must show at least **0.05** at the injected frequency. Each other mic must stay below **0.005**. The Chrome check opens and closes one profile at a time and must report the configured mic. Three passes repeat the full profile sequence so the test covers both fresh launches and switching profiles. The **Preflight Checks** page displays the latest tone peak, Chrome track label, and passive connected-call mic peak for each line. The connected-call check measures samples on the mic without injecting another tone or saving its audio. Confirm delivery from the destination phone.

When the tone and Chrome checks pass, run one live test at a time using an authorized test number. The command prompts before dialing and plays a fixed phrase with the configured TTS engine, so the audio test can run without an LLM API key.

```powershell
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 --phone <authorized-E164-number>
```

Confirm that the phone rings, the agent speaks after pickup, and the conversation ends cleanly. Repeat for `gv_2` and `gv_3`, then validate `gv_4` through `gv_8` with the same gate. The Windows rollout holds one browser session at a time because it sets the Windows default recording device for that line.

## Verify both directions on one live call

Use an interactive Windows console and a phone answered by a test participant. Set `LIVE_CONVERSE_PHONE` to the authorized number before running the benchmark.

```powershell
$env:LIVE_CONVERSE_EXPECTED_PHRASE = 'blue truck seven apples'
$env:LIVE_CONVERSE_CONFIRM_DESTINATION = '1'
.\.venv\Scripts\python.exe scripts/live_converse_all.py gv_1
```

After the opening finishes, say the expected phrase into the phone. At the final console prompt, confirm only if the phone heard the opening and an intelligible reply to the phrase. The benchmark counts a clear pass when the expected phrase reaches transcription and the participant confirms the audio on the phone.

Each result records the caller capture device, frames, peak RMS, and outbound mic peak. `opening_to_first_stt_s` includes the participant's wait, speech, and transcription. `first_stt_to_reply_pcm_s` ends when the agent has synthesized the reply audio locally. Measure spoken turn latency separately at the phone.

## Check two profiles together before enabling concurrent calls

Assign distinct routes and run the joint microphone check from the Windows console. It holds both Chrome microphone tracks open, verifies their explicit device selection, and tests for crosstalk while both profiles are open.

```powershell
.\.venv\Scripts\python.exe scripts/live_mic_sweep.py gv_1 gv_2 --concurrent-mics --headless
```

The joint microphone check covers the path from agent playback to Chrome capture. The two-call pilot also opens a WASAPI process loopback for each Chrome and measures both speaker test tones. Each capture must receive its own tone and reject the other Chrome's tone.

Run the pilot with two distinct authorized test destinations and different test phrases. It runs audio preflight by default. Add `--dial` only when a participant can answer each phone and speak the corresponding phrase after the greeting.

```powershell
.\.venv\Scripts\python.exe scripts/live_converse_pilot.py `
  --line gv_1 <phone-1-in-E164> 'blue truck seven apples' `
  --line gv_2 <phone-2-in-E164> 'green boat nine oranges'
```

Both workers must finish preflight before either dials. A clear pass also requires each destination to confirm it heard the reply to its own phrase. The dashboard and ordinary sequential calling continue to use the existing Windows audio route.

Use `--route-file` to try two candidate endpoint assignments without changing the saved accounts. Each selected profile's entry supplies `loopback_device`, `loopback_wasapi_name`, `loopback_endpoint_id`, and `capture_device`. The pilot checks both routes with live test tones before allowing either call.

## Test two lines while remaining connected over RDP

Use `--browser-audio` in the two-line pilot when the RDP session cannot open Windows audio endpoints. Each Chrome profile opens its assigned in-browser microphone and extracts caller audio from its own WebRTC receiver. The pilot verifies both directions with distinct local WebRTC tones in the signed-in profiles before it allows `--dial`. This mode uses the two authorized destinations and test phrases from the same command above. Keep the two windows open until both phone checks finish.

For a self-contained live test from one RDP session, the caller and receiver can both be enrolled Google Voice profiles. The receiver answers in Chrome. `--agent-reply` runs the realtime listening and reply loop, then transcribes what the receiving Chrome actually heard.

```powershell
.\.venv\Scripts\python.exe scripts/rdp_peer_calls.py --dial --agent-reply --pair gv_7 gv_3 --pair gv_8 gv_5
```

The standard realtime dialer selects browser audio for numbered Chrome profiles in an RDP session. The `--browser-audio` and `--no-browser-audio` flags let an operator choose the route explicitly. Desktop audio devices are used for the existing Windows console routing.

Use `--browser-profiles gv_3 gv_5` with the standard dialer's `--contacts` option to select two independent Google Voice profiles for a realtime batch. Each worker keeps one Chrome profile and one browser audio route for the contacts it handles.

`scripts/chrome_capacity.py` measures browser and synthetic WebRTC load on localhost. Use `--driver` with the installed ChromeDriver and `--stages 2 4 6 8` to ramp up the load. This measurement covers browser capacity. Live Google Voice calls and the local speech models add further load.
