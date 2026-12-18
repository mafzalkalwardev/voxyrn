# Changelog

## Unreleased

### Phase 1 — Critical bugs
- First-run `/setup` works again: removed startup `ensure_ashley()`, seed agents only after an admin exists (`VOXYRN_SEED_AGENTS`).
- Windows Rust core loader accepts `.pyd` and copies `.dll` → `.pyd` when needed; build scripts + Docker stage produce native libs.
- Dockerfile is a real multi-stage image with healthcheck; compose + `.dockerignore` added.
- `llama-cpp-python` moved to optional `requirements-llm.txt`.

### Phase 2 — Client hardcodes
- Callback and safe-test numbers are env/config driven; test fixtures use `+1555…`.
- Agent/company defaults are config-driven; Spectrum Business impersonation paths removed.

### Phase 3 — Compliance
- `src/compliance.py`: pre-dial gate (consent, DNC, hours, attempt limits), mandatory AI opening, honest identity override, consolidated opt-out, recording modes, preflight checks.

### Phase 4 — Google Voice policy
- `GV_ALLOW_MULTI_LINE` defaults false; AUP warning when enabled; GV selector self-test CLI.

### Phase 5 — Code health
- FastAPI `lifespan` replaces `@app.on_event("startup")`.
- CSRF tokens on `/login` and `/setup`; login attempt backoff retained.
- `piper_tts` import with `piper` fallback; `pyproject.toml` (ruff/mypy); pre-commit hooks; systemd hardening.

### Phase 6 — CI and docs
- Unified CI matrix (Linux 3.11–3.13, Windows 3.11–3.12, Docker build no-push, local LLM job).
- Dependabot covers pip, cargo, actions, docker; snake animation workflow removed.
- README: honest features, Compliance and Telephony sections; internal plans under `docs/internal/`.

### Phase 7 — Telephony abstraction
- `src/telephony/` Protocol + Google Voice wrapper + Twilio scaffold + `FakeBackend` for tests.
- `TELEPHONY_BACKEND=google_voice|twilio|fake`.

### Phase 8 — Verification
- See `docs/FIX_REPORT.md` for what was verified locally vs deferred (cargo, full god-file split, full Twilio media streams).
