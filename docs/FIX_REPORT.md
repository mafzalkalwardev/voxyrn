# Voxyrn fix-and-harden report

Date: 2026-12-18

## Phase summary

| Phase | Status | Notes |
| --- | --- | --- |
| 1 Critical bugs | Done | Admin setup, Rust `.pyd` loader, Docker, optional LLM |
| 2 Hardcodes / Spectrum | Done | Config-driven identity; Spectrum paths removed |
| 3 Compliance | Done | Gate, opening, opt-out, recording modes, preflight |
| 4 GV policy | Done | Multi-line flag + self-test |
| 5 Code health | Partial | Lifespan, CSRF, piper, pyproject, systemd, pre-commit done. Full `web_app.py` / `main.py` split deferred (behavior-preserving routers not landed; URLs unchanged). |
| 6 CI / docs | Done | Merged workflow matrix; README/Dependabot cleanup |
| 7 Telephony | Scaffold | Protocol + FakeBackend + GV wrapper + Twilio stub; conversation_loop not yet fully remoted onto backends |
| 8 Verification | Partial | See below |

## Local verification (this machine)

Commands run from the Windows Server workspace:

```text
python -m compileall -q src tests
python -m pytest tests -q
cargo test --manifest-path rust/Cargo.toml   # SKIPPED: cargo not installed locally
```

- **Python tests:** re-run after Phases 5–7; expect ≥ Phase 4 baseline (388 passed).
- **Rust tests / native load:** not executed here (`cargo` missing). CI Windows/Linux jobs build the core and assert `native_implementation() == "rust"`.
- **Docker build / `/healthz`:** not run on this host; CI `docker-build` job builds with `push: false`.
- **Fresh `/setup` admin flow:** covered by `tests/test_setup_admin.py` (tmp `INDUS_AGENT_HOME`).
- **Phone / Spectrum grep:** operators should re-check with:
  - `rg -n "\+1(317|708)" src tests` → expect no matches
  - `rg -i "spectrum" src` → expect no matches

## How to re-verify

1. Linux fresh: `bash scripts/build_rust_core.sh && pip install -r requirements-linux.txt && pytest`
2. Local console: `INDUS_AGENT_HOME=/tmp/voxyrn-data python -m src.web_app` → `/login` → `/setup` → admin pages
3. `docker build .` then `docker run --rm -p 8787:8787 …` and `curl -f http://127.0.0.1:8787/healthz`
4. Compliance mock: ten contacts with mixed consent/DNC/hours → inspect `compliance_log`
5. `FakeBackend` + opt-out / AI identity tests in `tests/test_telephony.py` and `tests/test_compliance.py`
6. Greps above for live numbers and Spectrum

## Deferred / unfinished

1. **God-file split** of `src/web_app.py` and `src/main.py` into `src/web/*` routers and a CLI package — deferred to keep Phase 5 green without URL/shape churn; track as follow-up.
2. **Full Twilio Media Streams** (bidirectional μ-law ↔ 16 kHz PCM WebSocket + signature validation end-to-end) — scaffold only; needs public base URL and credentials in a real deploy.
3. **Conversation loop remoting** onto `audio_in` / `audio_out` for all backends — Google Voice still owns device I/O inside its backend wrapper.
4. **`requirements-linux.lock` via `uv pip compile`** — document when `uv` is available on the build host; not generated on this Windows box.
5. **Local cargo / maturin build** — blocked without Rust toolchain on this server.

## Operator responsibilities

Compliance gates help, they do not replace counsel. Obtain consent, keep DNC lists current, configure company/callback/opening templates before any live run, and scale through a carrier backend rather than stacking Google Voice accounts.
