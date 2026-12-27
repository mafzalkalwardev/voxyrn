# Local WebRTC load test, 27 December 2026

**Two separate agent profiles met the reply target under simultaneous prompts.** Five simultaneous prompts saturated the host. With five or ten lines connected and the prompts spaced one second apart, all replies met the target. The ten-line test used shared browsers and deterministic replies. It does not establish production capacity for ten Chrome profiles or simultaneous model requests.

## Measurements

One synthetic exchange per line per stage. The target was a verified reply in under 2.00 seconds, measured from the nominal end of the prompt WAV to first audible audio received by the simulated caller. The table uses the harness's logged times, rounded to hundredths of a second.

| Connected lines | Agent isolation | Prompt timing | Verified | Under 2 s | Median | Slowest | Mean host CPU |
|---:|---|---|---:|---:|---:|---:|---:|
| 1 | Separate profile | Single | 1/1 | 1/1 | 1.59 s | 1.59 s | 79.1% |
| 2 | Separate profiles | Together | 2/2 | 2/2 | 1.57 s | 1.75 s | 62.4% |
| 5 | Separate tabs | Together | 5/5 | 2/5 | 2.00 s | 2.08 s | 100.0% |
| 5 | Separate tabs | 1 s apart | 5/5 | 5/5 | 1.15 s | 1.28 s | 51.7% |
| 10 | Separate tabs | 1 s apart | 10/10 | 10/10 | 1.53 s | 1.90 s | 84.6% |

## Findings

- All 23 exchanges contained their own number and item in the inbound transcript and the independently transcribed reply. No other line's marker appeared. Both endpoints reported zero dropped capture blocks. These checks do not exclude faint leakage or packet loss.
- Marker verification allows some transcription errors. In the single-line run, Zipformer transcribed “discuss” as “disgust” but correctly recognized the number and item.
- With five simultaneous prompts, median speech recognition took 0.156 s. The median interval from recognition to synthesized audio was 1.156 s. With one-second spacing, those figures were 0.141 s and 0.375 s. The largest observed delay was in producing the voice response.
- The CPU gate stopped the simultaneous series after five. In the separate staggered series, ten lines were connected while the prompts started over 9.016 seconds. Ten simultaneous prompts were not tested.

## Scope and next check

The test ran on Windows with eight logical processors and 16 GiB RAM. An existing dialer batch was running throughout the measurements. CPU samples include other workloads. The first one- and two-line stages used distinct temporary Chrome profiles. Larger stages used one temporary browser for agent tabs and another for caller tabs. Each pair had separate audio bridges and a local WebRTC connection. No test called an external number.

The harness used Zipformer for incoming speech, Piper for synthesis, and local Whisper tiny to check the returned audio. A deterministic agent repeated a recognized phrase. No free-form language model inference was timed. Caller timing in real conversations is outside the dialer's control. Before increasing live concurrency, repeat the test on an idle host with distinct agent profiles, repeated turns, and the intended model workload.

See the [test commands](../README.md#local-webrtc-load-test). Local evidence folders under `logs/local_peer_calls` are `20261227_021724`, `20261227_021846` and `20261227_022039`. Only aggregate measurements are included here.
