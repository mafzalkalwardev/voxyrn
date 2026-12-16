# INDUS live voice models (local only)

Provision artifacts here (or via `INDUS_LIVE_MODELS` / root overrides). Nothing in this folder is committed except examples.

**Kokoro v1.0** is provisioned under `models/kokoro/` (downloaded from the public `thewh1teagle/kokoro-onnx` release — the same files INDUS Ops expects). Digests are recorded in `manifest.json`.

**Not in the public [indus-ops](https://github.com/mafzalkalwardev/indus-ops) git tree:** Chatterbox Turbo Nano weights and encrypted AFZAL / Nicole reference clips. Those stay on the private machine (`INDUS_LIVE_ROOT_NANO`, `private/*/reference.enc`). The PR #31 report also noted an empty model manifest online.

## Layout

```text
data/indus_live/
  manifest.json          # optional signed-off SHA-256 inventory (copy from manifest.example.json)
  kokoro/                # or point INDUS_LIVE_ROOT_KOKORO / use models/kokoro
    kokoro-v1.0.onnx
    voices-v1.0.bin
  nano/                  # Chatterbox Turbo Nano (Commander + reference Nicole)
  private/               # encrypted references — outside git
    live.key             # AES-GCM key (INDUS_LIVE_KEY_FILE)
    afzal-v2/reference.enc
    afzal-v2-natural/reference.enc
    afzal-v2-authority/reference.enc
    afzal-v2-calm/reference.enc
    afzal-v2-cinematic/reference.enc
    nicole-expressive/reference.enc
    nicole-v2/reference.enc
```

Seal a WAV reference:

```powershell
$env:INDUS_LIVE_KEY_FILE = "data/indus_live/private/live.key"
python -m src.indus_voice.seal_reference path\to\approved.wav data\indus_live\private\afzal-v2\reference.enc
```

Kokoro fleet identities are fixed in `src/indus_voice/registry.py`. Audition UI: `/audition`.
