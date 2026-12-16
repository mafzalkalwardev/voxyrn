# VPS → this Windows host copy map

No downloads. Copy only from the machine where the voices already worked.
VPS paths below are the INDUS voice-service defaults; env overrides win.

| VPS / voice-lab source | Env on VPS | Destination on this host | Env here |
|---|---|---|---|
| `/home/ubuntu/indus-voice-lab/kokoro-v1.0.onnx` | `INDUS_KOKORO_ONNX` | Already at `models/kokoro/kokoro-v1.0.onnx` | `INDUS_LIVE_ROOT_KOKORO` / `INDUS_KOKORO_ONNX` |
| `/home/ubuntu/indus-voice-lab/voices-v1.0.bin` | `INDUS_KOKORO_VOICES` | Already at `models/kokoro/voices-v1.0.bin` | same |
| `/home/ubuntu/indus-voice-lab/chatterbox-lab/models/nano` | `INDUS_CHATTERBOX_NANO` | `data/indus_live/nano/` | `INDUS_CHATTERBOX_NANO` or `INDUS_LIVE_ROOT_NANO` |
| `/home/ubuntu/indus-voice-lab/private/generated/v2` | `INDUS_AFZAL_V2` | `data/indus_live/private/afzal-v2/` **or** keep a mirror and set `INDUS_AFZAL_V2` | `INDUS_AFZAL_V2` |
| Sealed Natural / Authority / Calm / Cinematic `.enc` | private vault | `data/indus_live/private/afzal-v2-{natural,authority,calm,cinematic}/reference.enc` | + `INDUS_LIVE_KEY_FILE` |
| Sealed Nicole expressive / experimental | private vault | `data/indus_live/private/nicole-expressive/reference.enc`, `.../nicole-v2/reference.enc` | same key |
| Vault key (32 bytes) | `INDUS_LIVE_KEY_FILE` | `data/indus_live/private/live.key` | `INDUS_LIVE_KEY_FILE` |

## Rules

- Commander stays on AFZAL V2 only. Specialists share one Kokoro engine.
- Do not pass emotional-intensity parameters into Chatterbox. Pauses are silence.
- Keep AFZAL / Nicole references outside git. Directory mode `0700` on Linux; on this host `private/` is ACL’d to Administrators + SYSTEM.
- If you copy existing `.enc` files, bring the **same** `live.key` that sealed them. Or re-seal approved WAVs on this host with `python -m src.indus_voice.seal_reference`.
- Piper / whisper under `/opt/voxyrn/models` are optional fallbacks; not required for Kokoro fleet auditions.

## Secure transfer

Prefer SFTP/SCP or an encrypted archive. Do not paste keys or references into chat or git.

```bash
# Example from the VPS (adjust user/host)
scp -r /home/ubuntu/indus-voice-lab/chatterbox-lab/models/nano \
  Administrator@HOST:"C:/Users/Administrator/Desktop/voxyrn/data/indus_live/nano"
scp -r /home/ubuntu/indus-voice-lab/private/generated/v2 \
  Administrator@HOST:"C:/Users/Administrator/Desktop/voxyrn/data/indus_live/private/afzal-v2"
```

Then on this host set (if not using the default vault paths):

```env
INDUS_CHATTERBOX_NANO=data/indus_live/nano
INDUS_AFZAL_V2=data/indus_live/private/afzal-v2
```
