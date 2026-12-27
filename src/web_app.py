"""
VOXYRN — Always-On Sales Automation Console
FastAPI + Jinja2 web frontend for the Google Voice dispatch agent.

Run with:
    python -m src.web_app
    # or
    uvicorn src.web_app:app --reload --port 8000
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from urllib.parse import parse_qs, quote as _url_quote

from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from src.paths import ensure_runtime_dirs, resource_path, runtime_base

BASE_DIR = ensure_runtime_dirs()
TEMPLATES_DIR = resource_path("src", "templates")
STATIC_DIR = resource_path("src", "static")
CALL_LOG_FILE = BASE_DIR / "logs" / "call_logs.csv"
LEADS_FILE = BASE_DIR / "logs" / "leads.csv"
CONFIG_FILE = BASE_DIR / "dialer_config.json"
DATA_DIR = BASE_DIR / "data"

logger = logging.getLogger("GoogleVoiceAgent.WebApp")

# ---------------------------------------------------------------------------
# App bootstrap
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await _web_startup()
    from src.call_quality import review_missing_archives

    threading.Thread(target=review_missing_archives, name="RecordingReview", daemon=True).start()
    yield


app = FastAPI(
    title="Voxyrn — Always-On Sales Automation",
    description=(
        "Always-on sales automation for outbound campaigns, voice conversations, "
        "lead qualification, and follow-up workflows."
    ),
    docs_url=None,
    redoc_url=None,
    lifespan=_lifespan,
)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

WEB_APP_BUILD = "2026-06-02-call-sync"
_account_connect_status: dict[str, dict] = {}
_account_connect_lock = threading.Lock()

# Custom Jinja2 filters
templates.env.filters["basename"] = lambda p: Path(str(p or "")).name
templates.env.filters["url_encode"] = lambda v: _url_quote(str(v or ""), safe="")


def _jinja_csrf(request: Request) -> str:
    try:
        return str(request.session.get("csrf") or "")
    except Exception:
        return ""


def _jinja_user(request: Request):
    return getattr(getattr(request, "state", None), "user", None)


# Callable for authenticated pages: {{ csrf_token(request) }}.
# Login/setup pass a string "csrf_token" in the template context (shadows this global).
templates.env.globals["csrf_token"] = _jinja_csrf
templates.env.globals["current_user"] = _jinja_user


def _normalize_path(path: str) -> str:
    if path != "/" and path.endswith("/"):
        return path.rstrip("/") or "/"
    return path or "/"


_PUBLIC_GET = {
    "/",
    "/login",
    "/healthz",
    "/robots.txt",
    "/sitemap.xml",
    "/llms.txt",
    "/llms-full.txt",
    "/favicon.ico",
    "/site.webmanifest",
    "/manifest.webmanifest",
}


def _is_public(path: str, method: str) -> bool:
    path = _normalize_path(path)
    if method in {"GET", "HEAD"} and (path in _PUBLIC_GET or path.startswith("/static/")):
        return True
    # POST /login and /setup stay reachable without a session, but CSRF is checked below.
    return method == "POST" and path in {"/login", "/setup"}


def _csrf_valid(request: Request, body: bytes) -> bool:
    from src.auth import tokens_match

    expected = str(request.session.get("csrf") or "")
    header = request.headers.get("x-csrf-token", "")
    if tokens_match(expected, header):
        return True
    ctype = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in ctype:
        parsed = parse_qs(body.decode("utf-8", errors="ignore"), keep_blank_values=True)
        token = (parsed.get("csrf_token") or [""])[0]
        return tokens_match(expected, token)
    return False


class AuthGateMiddleware:
    """Require a session for the operator UI and reject cross-site posts."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        path = _normalize_path(scope.get("path") or "/")
        method = scope.get("method", "GET").upper()
        from src.auth import ensure_local_console_user, local_open_console, new_csrf_token, public_user

        username = ""
        try:
            username = str(request.session.get("user") or "")
        except Exception:
            username = ""
        user = public_user(username) if username else None
        local_open = local_open_console(request)
        request.state.local_open = local_open
        csrf = ""
        if not user and local_open:
            user = ensure_local_console_user()
            if user:
                try:
                    request.session["user"] = user["username"]
                    csrf = str(request.session.get("csrf") or "") or new_csrf_token()
                    request.session["csrf"] = csrf
                except Exception:
                    user = None
        if user:
            request.state.user = user
            try:
                csrf = csrf or str(request.session.get("csrf") or "")
                if not csrf:
                    csrf = new_csrf_token()
                    request.session["csrf"] = csrf
            except Exception:
                csrf = ""
        if local_open and path in {"/", "/login"} and method in {"GET", "HEAD"}:
            response = RedirectResponse("/dashboard", status_code=303)
            if csrf:
                response.set_cookie(
                    "voxyrn_csrf",
                    csrf,
                    httponly=False,
                    samesite="lax",
                    secure=False,
                    max_age=12 * 3600,
                    path="/",
                )
            await response(scope, receive, send)
            return
        if _is_public(path, method):
            await self.app(scope, receive, send)
            return
        if not user:
            if path.startswith("/api") or "application/json" in request.headers.get("accept", ""):
                response = JSONResponse({"detail": "Authentication required"}, status_code=401)
            else:
                nxt = _url_quote(scope.get("path") or "/dashboard", safe="")
                response = RedirectResponse(url=f"/login?next={nxt}", status_code=303)
            await response(scope, receive, send)
            return
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            body = await request.body()
            if not _csrf_valid(request, body):
                response = JSONResponse({"detail": "CSRF check failed"}, status_code=403)
                await response(scope, receive, send)
                return

            async def replay():
                return {"type": "http.request", "body": body, "more_body": False}

            await self.app(scope, replay, send)
            return
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapped(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {key.lower() for key, _value in headers}

                def add(name: str, value: str) -> None:
                    if name.lower().encode() not in existing:
                        headers.append((name.encode(), value.encode()))

                add("X-Content-Type-Options", "nosniff")
                add("Referrer-Policy", "strict-origin-when-cross-origin")
                add("X-Frame-Options", "DENY")
                add("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
                add(
                    "Content-Security-Policy",
                    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline'; base-uri 'self'; form-action 'self'; "
                    "frame-ancestors 'none'",
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapped)


def _session_secret() -> str:
    key = os.getenv("VOXYRN_SECRET_KEY", "").strip()
    if len(key) >= 16:
        return key
    if os.getenv("VOXYRN_SERVER", "").strip().lower() in {"1", "true", "yes", "on"}:
        raise RuntimeError(
            "Set VOXYRN_SECRET_KEY to a long random string before starting Voxyrn in server mode."
        )
    return "voxyrn-dev-only-secret-change-me"


def _cookie_secure() -> bool:
    from src.auth import cookie_secure

    return cookie_secure()


from starlette.middleware.sessions import SessionMiddleware

app.add_middleware(AuthGateMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret(),
    session_cookie="voxyrn_session",
    max_age=60 * 60 * 12,
    same_site="lax",
    https_only=_cookie_secure(),
)
app.add_middleware(SecurityHeadersMiddleware)


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

_CONFIG_KEYS = [
    "contacts_file", "profile_name", "callback_number", "agent_name",
    "company_name", "company_website", "company_context",
    "screening_purpose_text", "call_objective", "call_offer",
    "groq_model", "loopback_device", "call_timeout", "call_max_duration",
    "capture_device", "tts_engine", "tts_voice", "piper_model_path",
    "piper_length_scale", "piper_noise_scale", "piper_noise_w_scale",
    "tts_allow_sapi_fallback", "stt_model", "vad_threshold",
    "answered_speak_delay_seconds", "wait_for_human_audio",
    "human_audio_timeout_seconds", "answer_confirm_polls",
    "min_ring_seconds", "max_ring_seconds", "voicemail_detect_seconds",
    "vad_silence_frames", "vad_speech_frames", "stt_retry_count",
    "divide_contacts", "tts_warmup", "call_cooldown_seconds",
    "silence_does_not_end_call", "use_stt_context", "max_silence_seconds",
    "llm_model_realtime", "llm_model_batch", "listen_after_tts_delay_ms",
    "use_thinking_fillers", "filler_probability", "stream_llm_replies",
    "voicemail_max_wait_seconds", "voicemail_play_on_greeting",
    "voicemail_play_after_seconds", "voicemail_message_max_seconds",
    "voicemail_greeting_frames_required",
    "chrome_restart_every_n_calls", "max_calls_per_run",
    "auto_audio_setup", "chrome_headless", "live_listen_enabled",
    "groq_max_retries_per_minute", "avoid_gv_page_reload",
    "use_call_intelligence", "n_slots", "max_concurrent_dials",
    "force_requested_slots", "allow_shared_audio_routes", "parallel_profiles",
]



def _load_config() -> dict:
    """Read dialer_config.json, falling back to Config defaults."""
    base: dict = {}
    if CONFIG_FILE.exists():
        try:
            base = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    # Fill in env/defaults via Config
    try:
        from src.config import Config  # type: ignore
        cfg = Config.load()
        get_cfg = lambda name, default=None: getattr(cfg, name, default)
        merged = {
            "contacts_file": str(cfg.contacts_file),
            "profile_name": cfg.profile_name,
            "callback_number": cfg.callback_number,
            "agent_name": cfg.agent_name,
            "company_name": cfg.company_name,
            "company_website": cfg.company_website,
            "company_context": cfg.company_context,
            "groq_model": cfg.groq_model,
            "loopback_device": cfg.loopback_device,
            "call_timeout": cfg.call_timeout,
            "call_max_duration": cfg.call_max_duration,
            "capture_device": cfg.capture_device,
            "tts_engine": cfg.tts_engine,
            "tts_voice": cfg.tts_voice,
            "piper_model_path": cfg.piper_model_path,
            "piper_length_scale": cfg.piper_length_scale,
            "piper_noise_scale": cfg.piper_noise_scale,
            "piper_noise_w_scale": cfg.piper_noise_w_scale,
            "tts_allow_sapi_fallback": cfg.tts_allow_sapi_fallback,
            "stt_model": cfg.stt_model,
            "vad_threshold": cfg.vad_threshold,
            "answered_speak_delay_seconds": cfg.answered_speak_delay_seconds,
            "wait_for_human_audio": cfg.wait_for_human_audio,
            "human_audio_timeout_seconds": cfg.human_audio_timeout_seconds,
            "answer_confirm_polls": cfg.answer_confirm_polls,
            "min_ring_seconds": cfg.min_ring_seconds,
            "max_ring_seconds": cfg.max_ring_seconds,
            "voicemail_detect_seconds": cfg.voicemail_detect_seconds,
            "call_cooldown_seconds": cfg.call_cooldown_seconds,
            "vad_silence_frames": cfg.vad_silence_frames,
            "vad_speech_frames": cfg.vad_speech_frames,
            "stt_retry_count": cfg.stt_retry_count,
            "divide_contacts": cfg.divide_contacts,
            "tts_warmup": cfg.tts_warmup,
            "silence_does_not_end_call": get_cfg("silence_does_not_end_call", False),
            "use_stt_context": get_cfg("use_stt_context", True),
            "max_silence_seconds": get_cfg("max_silence_seconds", 8.0),
            "llm_model_realtime": get_cfg("llm_model_realtime", cfg.groq_model),
            "llm_model_batch": get_cfg("llm_model_batch", cfg.groq_model),
            "listen_after_tts_delay_ms": get_cfg("listen_after_tts_delay_ms", 100),
            "use_thinking_fillers": get_cfg("use_thinking_fillers", True),
            "filler_probability": get_cfg("filler_probability", 0.0),
            "stream_llm_replies": get_cfg("stream_llm_replies", True),
            "voicemail_max_wait_seconds": get_cfg("voicemail_max_wait_seconds", 25.0),
            "voicemail_play_on_greeting": get_cfg("voicemail_play_on_greeting", True),
            "chrome_restart_every_n_calls": get_cfg("chrome_restart_every_n_calls", 0),
            "chrome_headless": get_cfg("chrome_headless", True),
            "live_listen_enabled": get_cfg("live_listen_enabled", False),
            "avoid_gv_page_reload": get_cfg("avoid_gv_page_reload", True),
            "use_call_intelligence": get_cfg("use_call_intelligence", True),
            "n_slots": cfg.n_slots,
            "max_concurrent_dials": cfg.max_concurrent_dials,
            "force_requested_slots": cfg.force_requested_slots,
            "allow_shared_audio_routes": cfg.allow_shared_audio_routes,
            "parallel_profiles": cfg.parallel_profiles,
        }
    except Exception:
        merged = {}
    merged.update(base)
    return merged


def _save_config(data: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if CONFIG_FILE.exists():
        try:
            existing = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    existing.update({k: v for k, v in data.items() if k in _CONFIG_KEYS})
    CONFIG_FILE.write_text(json.dumps(existing, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Run manager — wraps the CLI subprocess
# ---------------------------------------------------------------------------

class RunManager:
    """
    Manages a single `python -m src.main` subprocess.
    Thread-safe output buffer and SSE broadcast.
    """

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None  # type: ignore[type-arg]
        self._lines: List[str] = []
        self._lock = threading.Lock()
        self._status: str = "idle"   # idle | running | stopping | completed | failed
        self._reader: Optional[threading.Thread] = None
        self._exit_code: Optional[int] = None
        self._local_test = False
        # Async event to wake up SSE waiters
        self._new_data_event = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def status(self) -> str:
        return self._status

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self, extra_args: List[str], *, local_test: bool = False, batch: dict | None = None) -> dict:
        if local_test:
            python = resource_path(".venv", "Scripts", "python.exe")
            if not python.is_file():
                python = Path(sys.executable)
            cmd = [str(python), "-u", str(resource_path("scripts", "local_peer_calls.py")), *extra_args]
        elif getattr(sys, "frozen", False):
            cmd = [sys.executable, "--agent-cli", *extra_args]
        else:
            cmd = [sys.executable, "-m", "src.main", *extra_args]
        with self._lock:
            if self.is_running or self._status == "stopping":
                return {"ok": False, "error": "A run is already in progress"}
            self._lines = []
            self._exit_code = None
            self._status = "running"
            try:
                self._loop = asyncio.get_event_loop()
            except RuntimeError:
                self._loop = None
            try:
                process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    cwd=str(BASE_DIR),
                    env={
                        **os.environ,
                        "PYTHONUNBUFFERED": "1",
                        "VOXYRN_SEQUENTIAL_AUDIO": os.environ.get("VOXYRN_SEQUENTIAL_AUDIO", "1"),
                    },
                )
            except Exception as exc:
                self._status = "failed"
                return {"ok": False, "error": str(exc)}
            self._process = process
            self._local_test = local_test
            self._reader = threading.Thread(
                target=self._read_output, args=(process, batch), daemon=True, name="RunOutputReader"
            )
            self._reader.start()
        return {"ok": True, "pid": process.pid}

    def stop(self) -> dict:
        with self._lock:
            if self._status == "stopping":
                return {"ok": True, "message": "Stop already in progress"}
            if not self.is_running:
                self._status = "idle"
                return {"ok": True, "message": "No active run"}
            process = self._process
            local_test = self._local_test
            self._status = "stopping"
        children = []
        if local_test:
            import psutil

            try:
                children = psutil.Process(process.pid).children(recursive=True)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        try:
            process.terminate()
            for child in reversed(children):
                try:
                    child.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
        if children:
            _, still_running = psutil.wait_procs(children, timeout=3)
            for child in still_running:
                try:
                    child.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        with self._lock:
            self._status = "stopped"
        return {"ok": True, "message": "Run stopped"}

    def get_state(self) -> dict:
        with self._lock:
            return {
                "status": self._status,
                "is_running": self.is_running,
                "line_count": len(self._lines),
                "exit_code": self._exit_code,
            }

    def lines_since(self, index: int) -> List[str]:
        with self._lock:
            return list(self._lines[index:])

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _read_output(self, process, batch=None) -> None:
        assert process.stdout is not None
        try:
            for raw in process.stdout:
                line = raw.rstrip("\n\r")
                with self._lock:
                    if self._process is not process:
                        break
                    self._lines.append(line)
                self._signal_new_data()
        except Exception as exc:
            logger.debug("RunManager reader exception: %s", exc)
        finally:
            rc = process.wait()
            with self._lock:
                status = "completed" if rc == 0 else "failed"
                if self._process is process and self._status in ("stopping", "stopped"):
                    status = "stopped"
                if batch is not None:
                    from src.local_agent_batches import update_status

                    try:
                        update_status(batch, status)
                    except OSError:
                        logger.exception("Could not save final local batch status")
                if self._process is process:
                    self._exit_code = rc
                    self._status = status
            self._signal_new_data()

    def _signal_new_data(self) -> None:
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._new_data_event.set)
            except Exception:
                pass


run_manager = RunManager()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_call_logs(limit: int = 100) -> List[dict]:
    from src.call_log import read_call_logs  # type: ignore

    return read_call_logs(limit=limit, path=CALL_LOG_FILE)


def _call_log_stats() -> dict:
    from src.call_log import call_log_stats  # type: ignore

    return call_log_stats(path=CALL_LOG_FILE)


def _resolve_contacts_path(contacts_file: Optional[str] = None) -> Path | None:
    path_str = contacts_file or _load_config().get("contacts_file", "")
    if not path_str:
        return None
    p = Path(path_str)
    if not p.is_absolute():
        p = BASE_DIR / p
    return p


def _get_contacts_preview(contacts_file: Optional[str] = None) -> dict:
    p = _resolve_contacts_path(contacts_file)
    if p is None:
        return {"rows": [], "total": 0, "error": "No contacts file configured"}
    if not p.exists():
        return {"rows": [], "total": 0, "error": f"File not found: {p.name}"}
    try:
        from src.contacts import load_contact_sheet
        from src.call_intelligence import intelligence_stats

        sheet = load_contact_sheet(p)
        stats = intelligence_stats()
        return {
            "rows": sheet["rows"][:15],
            "columns": sheet["columns"],
            "total": sheet["total"],
            "error": None,
            "intelligence": stats,
        }
    except Exception as exc:
        return {"rows": [], "total": 0, "error": str(exc)}


def _normalize_phone_number(raw_phone: object) -> str:
    raw = str(raw_phone or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 7 or len(digits) > 15:
        return ""
    if raw.startswith("+"):
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return f"+{digits}"


def _write_single_call_contacts(phone: str, name: str) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dest = DATA_DIR / "single_test_call.csv"
    with dest.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["Name", "Phone"])
        writer.writeheader()
        writer.writerow({"Name": name, "Phone": phone})
    return dest


def _build_run_args(
    *,
    contacts: str,
    profile: str,
    limit: int,
    loopback: str,
    capture: str,
    callback: str,
    dry_run: bool,
    headless: bool = True,
) -> List[str]:
    from src.linux_audio import map_windows_audio_name

    loopback = map_windows_audio_name(loopback, kind="loopback")
    capture = map_windows_audio_name(capture, kind="capture")
    args = [
        "--contacts", contacts,
        "--profile", profile,
        "--limit", str(limit),
        "--loopback-device", loopback,
        "--capture-device", capture,
    ]
    if callback:
        args += ["--callback-number", callback]
    if dry_run:
        args.append("--dry-run")
    args.append("--headless" if headless else "--no-headless")
    return args


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------

def _login_context(request: Request, *, error: str = "", next_url: str = "/dashboard") -> dict:
    from src.auth import client_ip, new_csrf_token, safe_next, setup_allowed, too_many_attempts, users_exist

    token = str(request.session.get("csrf") or "")
    if not token:
        token = new_csrf_token()
        request.session["csrf"] = token
    return {
        "error": error,
        "setup_mode": setup_allowed(request),
        "has_users": users_exist(),
        "locked": too_many_attempts(client_ip(request)),
        "next_url": safe_next(next_url),
        "csrf_token": token,
    }


@app.get("/", response_class=HTMLResponse)
async def marketing_home(request: Request):
    if getattr(request.state, "user", None) or getattr(request.state, "local_open", False):
        return RedirectResponse("/dashboard", status_code=303)
    from src.public_site import landing_context

    return templates.TemplateResponse(request, "landing.html", landing_context())


@app.get("/scripts", response_class=HTMLResponse)
async def scripts_page(request: Request):
    return templates.TemplateResponse(request, "scripts.html", {})


@app.get("/voices", response_class=HTMLResponse)
async def voices_page(request: Request):
    from src.voice_catalog import CATALOG, rtf_label

    rows = [
        {
            "engine": item.engine,
            "language": item.language,
            "voice_id": item.voice_id,
            "label": item.label,
            "rtf": rtf_label(item.engine),
        }
        for item in CATALOG
    ]
    return templates.TemplateResponse(request, "voices.html", {"voices": rows})


@app.get("/audition", response_class=HTMLResponse)
async def audition_page(request: Request):
    """INDUS Ops offline voice audition (Kokoro fleet + Commander Nano)."""
    return templates.TemplateResponse(request, "audition.html", {})


@app.get("/api/indus-voice/status")
async def api_indus_voice_status():
    from src.indus_voice.service import get_voice_service

    return get_voice_service().status()


@app.post("/api/indus-voice/audition")
async def api_indus_voice_audition(request: Request):
    from src.indus_voice.service import get_voice_service

    body = await request.json()
    result = await asyncio.to_thread(
        get_voice_service().audition,
        agent=str(body.get("agent") or "support"),
        text=str(body.get("text") or ""),
        speed=float(body.get("speed") or 1.10),
        pause_ms=int(body.get("pauseMs") or body.get("pause_ms") or 120),
        variant=str(body.get("variant") or "natural"),
        style=str(body.get("style") or "professional"),
    )
    status = 200 if result.ok or result.status in {"unavailable", "cancelled"} else 500
    return JSONResponse(status_code=status, content=result.to_dict())


@app.post("/api/indus-voice/stop")
async def api_indus_voice_stop(request: Request):
    from src.indus_voice.service import get_voice_service

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    return get_voice_service().stop(str(body.get("requestId") or "") or None)


@app.get("/api/scripts")
async def api_scripts():
    from src.script_engine import active_script_id, load_scripts

    return {
        "ok": True,
        "active_script_id": active_script_id(),
        "scripts": [item.to_dict() for item in load_scripts()],
    }


@app.post("/api/scripts")
async def api_save_script(request: Request):
    from src.brand_guard import brand_impersonation_warnings
    from src.config import Config
    from src.script_engine import CallScript, save_script

    body = await request.json()
    script = CallScript.from_dict(body)
    try:
        save_script(script, use_on_calls=bool(body.get("use_on_calls")))
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    cfg = Config()
    warnings = brand_impersonation_warnings(
        json.dumps(script.to_dict(), ensure_ascii=False),
        cfg.company_name,
    )
    return {"ok": True, "script_id": script.script_id, "warnings": warnings}


@app.post("/api/scripts/test")
async def api_test_script(request: Request):
    import base64
    from src.script_engine import CallScript, ScriptSession, record_turn
    from src.voice_preview import synthesize_preview

    body = await request.json()
    script = CallScript.from_dict(body)
    session = ScriptSession(
        script,
        {
            "first_name": str(body.get("first_name") or "Sam"),
            "company": str(body.get("company") or script.name),
            "product": str(body.get("product") or script.product),
            "agent_name": str(body.get("agent_name") or "Alex"),
        },
    )
    turn = session.hear(str(body.get("prospect") or ""))
    record_turn(script.script_id, turn)
    from src.voice_catalog import engine_of_voice

    audio, note = synthesize_preview(
        turn.line,
        engine_of_voice(script.voice_id),
        script.voice_id,
        script.speed,
        script.pitch,
    )
    encoded = base64.b64encode(audio).decode("ascii") if audio else ""
    return {
        "ok": True,
        "state": turn.state,
        "line": turn.line,
        "ended": turn.ended,
        "note": note,
        "audio": f"data:audio/wav;base64,{encoded}" if encoded else "",
    }


@app.post("/api/scripts/transcribe")
async def api_transcribe_prospect(request: Request):
    """Turn a short browser recording into the prospect line. Nothing is dialed."""
    import tempfile
    from pathlib import Path

    payload = await request.body()
    if len(payload) < 200:
        return {"ok": False, "text": "", "detail": "The recording was empty."}
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / "in.bin"
        wav = Path(folder) / "in.wav"
        source.write_bytes(payload)
        import subprocess

        done = subprocess.run(
            ["ffmpeg", "-y", "-i", str(source), "-ac", "1", "-ar", "16000", str(wav)],
            capture_output=True,
            timeout=20,
        )
        if done.returncode != 0 or not wav.is_file():
            return {"ok": False, "text": "", "detail": "Could not read that recording."}
        import numpy as np
        import wave

        with wave.open(str(wav), "rb") as handle:
            frames = handle.readframes(handle.getnframes())
            rate = handle.getframerate()
        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    from src.stt import LocalWhisperSTT
    import os

    try:
        text = LocalWhisperSTT(
            model_size=os.getenv("STT_LOCAL_MODEL", "tiny"),
            model_dir=os.getenv("STT_MODEL_DIR", "models/stt"),
        ).transcribe(audio, samplerate=rate)
    except Exception as exc:
        return {"ok": False, "text": "", "detail": f"Speech-to-text is not ready: {exc}"}
    return {"ok": True, "text": text}


@app.post("/api/scripts/evaluate")
async def api_eval_script(request: Request):
    from src.script_engine import CallScript, evaluate_script

    body = await request.json()
    script = CallScript.from_dict(body)
    result = evaluate_script(
        script,
        {
            "first_name": str(body.get("first_name") or "Sam"),
            "company": str(body.get("company") or "Northline"),
            "product": str(body.get("product") or script.product),
            "agent_name": str(body.get("agent_name") or "Alex"),
        },
    )
    return {"ok": True, **result}


@app.get("/api/scripts/{script_id}/analytics")
async def api_script_analytics(script_id: str):
    from src.script_engine import analytics_for

    return {"ok": True, "analytics": analytics_for(script_id)}


@app.get("/api/voices")
async def api_voices():
    from src.voice_catalog import CATALOG, rtf_label

    return {
        "ok": True,
        "voices": [
            {
                "engine": item.engine,
                "language": item.language,
                "voice_id": item.voice_id,
                "label": item.label,
                "rtf": rtf_label(item.engine),
            }
            for item in CATALOG
        ],
    }


@app.post("/api/voices/preview")
async def api_voice_preview(request: Request):
    import base64
    from src.voice_preview import synthesize_preview

    body = await request.json()
    audio, note = synthesize_preview(
        str(body.get("text") or ""),
        str(body.get("engine") or "espeak"),
        str(body.get("voice") or ""),
        float(body.get("speed") or 1.0),
        float(body.get("pitch") or 0.0),
    )
    encoded = base64.b64encode(audio).decode("ascii")
    return {"ok": True, "note": note, "audio": f"data:audio/wav;base64,{encoded}"}


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    logs = _read_call_logs(limit=10)
    state = run_manager.get_state()
    from src.agent_fleet import FLEET
    from src.capacity import capacity_report, component_budget
    from src.gv_accounts import public_accounts

    FLEET.plan(public_accounts())
    return templates.TemplateResponse(request, "index.html", {
        "recent_logs": logs,
        "run_state": state,
        "log_stats": _call_log_stats(),
        "capacity_report": capacity_report(),
        "capacity": component_budget(),
        "fleet": FLEET.snapshot(),
    })


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/dashboard"):
    from src.auth import ensure_bootstrap_admin, local_open_console, new_csrf_token, safe_next

    if local_open_console(request):
        return RedirectResponse("/dashboard", status_code=303)
    ensure_bootstrap_admin()
    if getattr(request.state, "user", None):
        return RedirectResponse(safe_next(next), status_code=303)
    request.session["csrf"] = new_csrf_token()
    return templates.TemplateResponse(request, "login.html", _login_context(request, next_url=next))


@app.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/dashboard"),
    csrf_token: str = Form(""),
):
    from src.auth import (
        authenticate,
        clear_failures,
        client_ip,
        cookie_secure,
        ensure_bootstrap_admin,
        new_csrf_token,
        record_failure,
        safe_next,
        too_many_attempts,
        tokens_match,
    )

    expected = str(request.session.get("csrf") or "")
    if not tokens_match(expected, csrf_token):
        return templates.TemplateResponse(
            request,
            "login.html",
            _login_context(request, error="CSRF check failed. Reload the page and try again.", next_url=next),
            status_code=403,
        )
    ip = client_ip(request)
    if too_many_attempts(ip):
        return templates.TemplateResponse(
            request, "login.html", _login_context(request, next_url=next), status_code=429
        )
    ensure_bootstrap_admin()
    user = authenticate(username, password)
    if not user:
        record_failure(ip)
        return templates.TemplateResponse(
            request,
            "login.html",
            _login_context(request, error="Those credentials were not accepted.", next_url=next),
            status_code=401,
        )
    clear_failures(ip)
    token = new_csrf_token()
    request.session["user"] = user["username"]
    request.session["csrf"] = token
    response = RedirectResponse(safe_next(next), status_code=303)
    response.set_cookie(
        "voxyrn_csrf",
        token,
        httponly=False,
        samesite="lax",
        secure=cookie_secure(),
        max_age=12 * 3600,
        path="/",
    )
    return response


@app.post("/setup")
async def setup_admin(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
):
    from src.auth import (
        cookie_secure,
        create_user,
        new_csrf_token,
        setup_allowed,
        tokens_match,
    )

    if not setup_allowed(request):
        raise HTTPException(status_code=403, detail="First-run setup is not available on this connection")
    expected = str(request.session.get("csrf") or "")
    if not tokens_match(expected, csrf_token):
        return templates.TemplateResponse(
            request,
            "login.html",
            _login_context(request, error="CSRF check failed. Reload the page and try again."),
            status_code=403,
        )
    try:
        user = create_user(username, password, role="admin")
    except ValueError as exc:
        return templates.TemplateResponse(
            request,
            "login.html",
            _login_context(request, error=str(exc)),
            status_code=400,
        )
    token = new_csrf_token()
    request.session["user"] = user["username"]
    request.session["csrf"] = token
    response = RedirectResponse("/admin/users", status_code=303)
    response.set_cookie(
        "voxyrn_csrf",
        token,
        httponly=False,
        samesite="lax",
        secure=cookie_secure(),
        max_age=12 * 3600,
        path="/",
    )
    return response


@app.post("/logout")
async def logout(request: Request):
    from src.auth import local_open_console

    request.session.clear()
    if local_open_console(request):
        return RedirectResponse("/dashboard", status_code=303)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie("voxyrn_csrf", path="/")
    return response


@app.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    from src.auth import list_public_users

    return templates.TemplateResponse(
        request,
        "admin_users.html",
        {"users": list_public_users(), "error": "", "created": ""},
    )


@app.post("/admin/users", response_class=HTMLResponse)
async def admin_users_create(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    role: str = Form("operator"),
):
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    from src.auth import create_user, list_public_users

    error = ""
    created = ""
    try:
        created_user = create_user(username, password, role=role)
        created = created_user["username"]
    except ValueError as exc:
        error = str(exc)
    return templates.TemplateResponse(
        request,
        "admin_users.html",
        {"users": list_public_users(), "error": error, "created": created},
    )


def _require_admin(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


@app.get("/admin/crm", response_class=HTMLResponse)
async def admin_crm_page(request: Request):
    _require_admin(request)
    from src.auth import list_public_users
    from src.lead_crm import list_leads, user_stats
    from src.script_engine import load_scripts

    users = list_public_users()
    stats_by = {user["username"]: user_stats(user["username"]) for user in users}
    return templates.TemplateResponse(request, "admin_crm.html", {
        "users": users,
        "stats_by": stats_by,
        "leads": list_leads(include_all=True),
        "scripts": [item.to_dict() for item in load_scripts()],
        "error": "",
    })


@app.post("/admin/crm/users")
async def admin_crm_create_user(request: Request):
    _require_admin(request)
    from src.auth import create_user

    body = await request.json()
    try:
        created = create_user(
            str(body.get("username") or ""),
            str(body.get("password") or ""),
            role=str(body.get("role") or "agent"),
            status=str(body.get("status") or "pending"),
            script_id=str(body.get("script_id") or ""),
            lead_list=str(body.get("lead_list") or ""),
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "user": created}


@app.post("/admin/crm/users/{username}")
async def admin_crm_update_user(username: str, request: Request):
    _require_admin(request)
    from src.auth import update_user

    body = await request.json()
    try:
        updated = update_user(
            username,
            **{key: body[key] for key in ("status", "script_id", "lead_list", "role") if key in body},
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "user": updated}


@app.post("/admin/crm/leads/import")
async def admin_crm_import_leads(request: Request):
    _require_admin(request)
    from src.lead_crm import import_csv

    body = await request.json()
    try:
        added = import_csv(
            str(body.get("csv") or ""),
            owner=str(body.get("owner") or ""),
            list_name=str(body.get("list_name") or ""),
        )
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "added": added}


@app.post("/admin/crm/leads/assign")
async def admin_crm_assign_list(request: Request):
    _require_admin(request)
    from src.auth import update_user
    from src.lead_crm import assign_list

    body = await request.json()
    try:
        changed = assign_list(str(body.get("list_name") or ""), str(body.get("owner") or ""))
        update_user(str(body.get("owner") or ""), lead_list=str(body.get("list_name") or ""))
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "updated": changed}


@app.get("/admin/lines", response_class=HTMLResponse)
async def admin_lines_page(request: Request):
    _require_admin(request)
    from src.auth import list_public_users
    from src.capacity import configured_line_count, sustainable_lines
    from src.gv_lines import capacity_warning, line_plan

    from src.capacity import armed_chrome_lines
    from src.gv_lines import windows_line_plan

    windows = windows_line_plan()
    count = len(windows) if windows else armed_chrome_lines()
    return templates.TemplateResponse(request, "lines.html", {
        "lines": windows or line_plan(count),
        "count": count,
        "windows_lines": bool(windows),
        "sustainable": sustainable_lines(),
        "warning": capacity_warning(count),
        "users": list_public_users(),
    })


@app.post("/admin/lines")
async def admin_lines_set(request: Request):
    _require_admin(request)
    from src.gv_lines import capacity_warning, set_line_count

    body = await request.json()
    try:
        count = int(body.get("lines"))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"ok": False, "error": "Enter a line count"})
    if count < 1 or count > 8:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Lines must be from 1 to 8"})
    count = set_line_count(count)
    from src.gv_lines import ensure_line_profiles

    ensure_line_profiles(count)
    return {"ok": True, "lines": count, "warning": capacity_warning(count)}


@app.post("/admin/lines/{index}/clone")
async def admin_line_clone(index: int, request: Request):
    _require_admin(request)
    from src.gv_lines import reclone_profile

    try:
        name = reclone_profile(index)
    except (ValueError, RuntimeError) as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "profile": name}


@app.post("/admin/lines/{index}/signin")
async def admin_line_signin(index: int, request: Request):
    _require_admin(request)
    from src.gv_lines import open_signin

    try:
        opened = open_signin(index)
    except (ValueError, RuntimeError) as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, **opened}


@app.get("/my", response_class=HTMLResponse)
async def my_work_page(request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    from src.lead_crm import list_leads, user_stats

    owner = "" if user.get("role") == "admin" else user["username"]
    leads = list_leads(owner=user["username"], include_all=user.get("role") == "admin")
    return templates.TemplateResponse(request, "my_work.html", {
        "leads": leads,
        "stats": user_stats("" if user.get("role") == "admin" else user["username"]),
        "can_dial": str(user.get("status") or "active") == "active",
        "owner_filter": owner,
    })


@app.post("/my/leads/{lead_id}")
async def my_update_lead(lead_id: str, request: Request):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    from src.lead_crm import update_lead

    body = await request.json()
    fields = {key: body[key] for key in ("status", "notes", "follow_up") if key in body}
    try:
        updated = update_lead(
            lead_id,
            actor=user["username"],
            is_admin=user.get("role") == "admin",
            **fields,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "lead": updated}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/robots.txt")
async def robots_txt():
    from src.public_site import robots_txt as build_robots

    return Response(build_robots(), media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml")
async def sitemap_xml():
    # This file only listed the console home. An empty urlset is not a valid
    # sitemap, and robots.txt no longer advertises one.
    return Response(status_code=404)


@app.get("/llms.txt")
async def llms_txt():
    from src.public_site import llms_txt as build_llms

    return Response(build_llms(), media_type="text/plain; charset=utf-8")


@app.get("/llms-full.txt")
async def llms_full_txt():
    from src.public_site import llms_full_txt as build_llms

    return Response(build_llms(), media_type="text/plain; charset=utf-8")


@app.get("/site.webmanifest")
@app.get("/manifest.webmanifest")
async def web_manifest():
    from src.public_site import DESCRIPTION

    payload = {
        "name": "Voxyrn",
        "short_name": "Voxyrn",
        "description": DESCRIPTION,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#1C1410",
        "theme_color": "#1C1410",
        "icons": [
            {"src": "/static/landing/favicon-32.png", "sizes": "32x32", "type": "image/png"},
            {"src": "/static/landing/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
            {
                "src": "/static/voxyrn-mark.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            },
        ],
    }
    return JSONResponse(payload, media_type="application/manifest+json")


@app.get("/favicon.ico")
async def favicon():
    icon = STATIC_DIR / "landing" / "favicon.ico"
    if not icon.is_file():
        icon = STATIC_DIR / "voxyrn-mark.svg"
    return FileResponse(icon)


@app.get("/preflight", response_class=HTMLResponse)
async def preflight_page(request: Request):
    import re

    from src.gv_accounts import load_accounts
    from src.line_audio import read_status

    rows = []
    for account in load_accounts():
        profile = account["profile_name"]
        if not account["enabled"] or not re.fullmatch(r"gv_\d+", profile, re.IGNORECASE):
            continue
        status = read_status(profile)
        if any(
            (status.get(field) or "") != account[field]
            for field in ("loopback_device", "capture_device", "loopback_wasapi_name", "loopback_endpoint_id")
        ):
            status = {}
        rows.append({
            "profile": profile,
            "playback": account["loopback_device"],
            "wasapi_name": account["loopback_wasapi_name"],
            "microphone": account["capture_device"],
            "status": status,
        })
    return templates.TemplateResponse(request, "preflight.html", {"audio_lines": rows})


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    cfg = _load_config()
    from src.gv_accounts import public_accounts
    return templates.TemplateResponse(
        request, "settings.html", {"cfg": cfg, "gv_accounts": public_accounts()}
    )


def _contacts_list_payload(
    contacts_file: Optional[str],
    *,
    page: int = 1,
    per_page: int = 50,
    q: str = "",
    hide_blocked: bool = False,
) -> dict:
    """Load one page of contacts from the SQLite index."""
    p = _resolve_contacts_path(contacts_file)
    if p is None or not p.exists():
        return {
            "ok": False,
            "error": "Contacts file not configured",
            "rows": [],
            "total": 0,
            "page": 1,
            "pages": 1,
            "start": 0,
            "end": 0,
            "per_page": per_page,
        }
    from src.contacts import query_contact_sheet
    from src.call_intelligence import enrich_contact_row, intelligence_stats

    page_data = query_contact_sheet(p, query=q)
    rows = [enrich_contact_row(c) for c in page_data["rows"]]
    if hide_blocked:
        rows = [r for r in rows if r.get("intel_status") not in ("blocked", "dnc")]
    page_data["rows"] = rows
    page_data["ok"] = True
    page_data["intelligence"] = intelligence_stats()
    return page_data


@app.get("/contacts", response_class=HTMLResponse)
async def contacts_page(
    request: Request,
    page: int = 1,
    per_page: int = 50,
    q: str = "",
    hide_blocked: bool = False,
):
    import asyncio

    cfg = _load_config()
    contacts_file = cfg.get("contacts_file")
    preview = _get_contacts_preview(contacts_file)
    list_error = None
    list_data: dict = {"rows": [], "total": 0, "page": 1, "pages": 1, "start": 0, "end": 0}

    if preview.get("total", 0) > 0 and not preview.get("error"):
        try:
            list_data = await asyncio.to_thread(
                lambda: _contacts_list_payload(
                    contacts_file,
                    page=page,
                    per_page=per_page,
                    q=q,
                    hide_blocked=hide_blocked,
                )
            )
            if not list_data.get("ok"):
                list_error = list_data.get("error")
        except Exception as exc:
            logger.exception("contacts page load failed")
            list_error = str(exc)

    use_intel = cfg.get("use_call_intelligence", True)
    if isinstance(use_intel, str):
        use_intel = use_intel.lower() not in ("false", "0", "no")

    return templates.TemplateResponse(request, "contacts.html", {
        "contacts_file": contacts_file or "",
        "preview": preview,
        "use_call_intelligence": use_intel,
        "list_data": list_data,
        "list_error": list_error,
        "query": q,
        "per_page": per_page,
        "hide_blocked": hide_blocked,
        "web_build": WEB_APP_BUILD,
    })


async def _api_contacts_list_handler(page: int, per_page: int, q: str) -> dict:
    import asyncio

    cfg = _load_config()
    try:
        return await asyncio.to_thread(
            lambda: _contacts_list_payload(
                cfg.get("contacts_file"),
                page=page,
                per_page=per_page,
                q=q,
            )
        )
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc), "rows": [], "total": 0}
    except Exception as exc:
        logger.exception("contacts/list failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/contacts/list")
@app.get("/api/contacts")  # alias — some older bookmarks/tools hit this path
async def api_contacts_list(
    page: int = 1,
    per_page: int = 50,
    q: str = "",
):
    return await _api_contacts_list_handler(page, per_page, q)


@app.get("/audio", response_class=HTMLResponse)
async def audio_page(request: Request):
    cfg = _load_config()
    try:
        from src.voice_playback import list_audio_devices, probe_output_device  # type: ignore
        raw_devices = list_audio_devices()
        devices = []
        for d in raw_devices:
            entry = dict(d)
            if int(d.get("max_output_channels") or 0) > 0:
                ok, detail = probe_output_device(d["index"])
                entry["probe_ok"] = ok
                entry["probe_detail"] = detail
            else:
                entry["probe_ok"] = None   # input-only — not probed
                entry["probe_detail"] = ""
            devices.append(entry)
    except Exception:
        devices = []
    return templates.TemplateResponse(request, "audio.html", {
        "devices": devices,
        "loopback_device": cfg.get("loopback_device", "CABLE Input"),
        "capture_device": cfg.get("capture_device", "default"),
    })


@app.get("/run", response_class=HTMLResponse)
async def run_page(request: Request):
    cfg = _load_config()
    state = run_manager.get_state()
    from src.gv_accounts import windows_chrome_lines

    return templates.TemplateResponse(request, "run.html", {
        "cfg": cfg,
        "run_state": state,
        "chrome_lines": windows_chrome_lines(),
        "local_agent_test_available": not getattr(sys, "frozen", False)
        and resource_path("scripts", "local_peer_calls.py").is_file(),
    })


@app.get("/api/batch-progress")
async def api_batch_progress():
    from pathlib import Path
    from src.batch_progress import contacts_fingerprint, get_completed_phones

    cfg = _load_config()
    contacts_path = Path(cfg.get("contacts_file", "data/contacts.xlsx"))
    fp = contacts_fingerprint(contacts_path)
    completed = sorted(get_completed_phones(fp))
    return {
        "contacts_file": str(contacts_path),
        "fingerprint": fp,
        "completed_count": len(completed),
        "completed_phones": completed,
    }


@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    logs = _read_call_logs(limit=200)
    return templates.TemplateResponse(request, "logs.html", {"logs": logs})


@app.get("/leads", response_class=HTMLResponse)
async def leads_page(request: Request):
    from src.leads import read_leads  # type: ignore
    leads = read_leads(LEADS_FILE)
    return templates.TemplateResponse(request, "leads.html", {"leads": leads})


@app.get("/recordings", response_class=HTMLResponse)
async def recordings_page(request: Request):
    """Render recent connected and voicemail calls (with recordings when available)."""
    from src.crm import get_recent_call_artifacts  # type: ignore
    from src.call_quality import load_review

    def reviewed_calls():
        calls = get_recent_call_artifacts(limit=500) or []
        for call in calls:
            call["quality"] = load_review(call)
        return calls

    calls = await asyncio.to_thread(reviewed_calls)
    flagged = sum(bool(c["quality"] and c["quality"]["issues"]) for c in calls)
    return templates.TemplateResponse(request, "recordings.html", {"calls": calls, "flagged": flagged})


@app.get("/recordings/{call_id}", response_class=HTMLResponse)
async def recording_view_page(request: Request, call_id: str):
    """Dedicated recording viewer (audio + transcript + AI summary)."""
    from src.crm import get_call_for_ui  # type: ignore
    from src.call_quality import load_review

    call = get_call_for_ui(call_id)
    return templates.TemplateResponse(request, "recording_view.html", {"call": call, "quality": load_review(call)})





@app.get("/connected-calls", response_class=HTMLResponse)
async def connected_calls_page(request: Request):
    from src.crm import get_connected_calls, connected_calls_stats  # type: ignore
    calls = get_connected_calls()
    stats = connected_calls_stats(calls)
    # Collect unique truck types for filter dropdown
    truck_types = sorted({c["truck_type"] for c in calls if c["truck_type"]})
    return templates.TemplateResponse(request, "connected_calls.html", {
        "calls": calls,
        "stats": stats,
        "truck_types": truck_types,
    })


@app.get("/carrier-crm", response_class=HTMLResponse)
async def carrier_crm_page(request: Request):
    from src.crm import get_carrier_profiles, carrier_stats  # type: ignore
    profiles = get_carrier_profiles()
    stats = carrier_stats(profiles)
    truck_types = sorted({p["truck_type"] for p in profiles if p["truck_type"]})
    return templates.TemplateResponse(request, "carrier_crm.html", {
        "profiles": profiles,
        "stats": stats,
        "truck_types": truck_types,
    })


@app.get("/carrier-crm/{phone}", response_class=HTMLResponse)
async def carrier_profile_page(request: Request, phone: str):
    from src.crm import get_carrier_profile  # type: ignore
    profile = get_carrier_profile(phone)
    if not profile:
        return templates.TemplateResponse(request, "carrier_crm.html", {
            "profiles": [],
            "stats": {"total": 0, "interested": 0, "callbacks": 0, "dnc": 0},
            "truck_types": [],
            "error": f"No carrier found for {phone}",
        })
    return templates.TemplateResponse(request, "carrier_profile.html", {
        "profile": profile,
    })


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.post("/api/preflight")
async def api_preflight():
    from src.preflight import run_all  # type: ignore
    cfg = _load_config()
    results = run_all(
        groq_api_key=os.getenv("GROQ_API_KEY", ""),
        contacts_file=Path(cfg.get("contacts_file", "")),
        profile_name=cfg.get("profile_name"),
        loopback_device=cfg.get("loopback_device"),
        capture_device=cfg.get("capture_device"),
    )
    return [{"name": r.name, "status": r.status, "message": r.message} for r in results]


@app.post("/api/settings")
async def api_save_settings(request: Request):
    body = await request.json()
    allowed = {k: v for k, v in body.items() if k in _CONFIG_KEYS}
    # Coerce numeric fields
    for f in (
        "call_timeout", "call_max_duration", "answer_confirm_polls",
        "vad_silence_frames", "vad_speech_frames", "stt_retry_count",
        "n_slots", "max_concurrent_dials",
    ):
        if f in allowed:
            try:
                allowed[f] = int(allowed[f])
            except (ValueError, TypeError):
                pass
    for f in (
        "vad_threshold", "answered_speak_delay_seconds",
        "human_audio_timeout_seconds", "min_ring_seconds",
        "max_ring_seconds", "voicemail_detect_seconds",
        "call_cooldown_seconds", "piper_length_scale",
        "piper_noise_scale", "piper_noise_w_scale",
    ):
        if f in allowed:
            try:
                allowed[f] = float(allowed[f])
            except (ValueError, TypeError):
                pass
    for f in (
        "wait_for_human_audio", "tts_warmup", "tts_allow_sapi_fallback",
        "divide_contacts", "force_requested_slots",
        "allow_shared_audio_routes",
        "chrome_headless",
        "auto_audio_setup",
        "live_listen_enabled",
    ):
        if f in allowed:
            allowed[f] = str(allowed[f]).lower() in ("true", "1", "yes", "on")
    if "parallel_profiles" in allowed and isinstance(allowed["parallel_profiles"], str):
        try:
            parsed = json.loads(allowed["parallel_profiles"])
            if not isinstance(parsed, list):
                raise ValueError("parallel_profiles must be a JSON array")
            allowed["parallel_profiles"] = parsed
        except (json.JSONDecodeError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    allowed["n_slots"] = 1
    allowed["max_concurrent_dials"] = 1
    allowed["parallel_profiles"] = []
    allowed["force_requested_slots"] = False
    _save_config(allowed)
    return {"ok": True, "saved": list(allowed.keys())}


@app.get("/api/fleet")
async def api_fleet():
    from src.agent_fleet import FLEET
    from src.capacity import capacity_report, component_budget

    snap = FLEET.snapshot()
    budget = component_budget()
    return {
        "ok": True,
        "report": capacity_report(),
        "budget": budget,
        "fleet": snap,
    }


@app.get("/api/gv-accounts")
async def api_gv_accounts():
    from src.gv_accounts import public_accounts
    with _account_connect_lock:
        statuses = dict(_account_connect_status)
    rows = public_accounts()
    for row in rows:
        row["connect_status"] = statuses.get(row["id"], {}).get("status", "idle")
        row["connect_message"] = statuses.get(row["id"], {}).get("message", "")
    return {"ok": True, "accounts": rows}


@app.post("/api/gv-accounts")
async def api_save_gv_account(request: Request):
    from src.gv_accounts import save_account
    body = await request.json()
    if not str(body.get("name") or "").strip():
        body["name"] = "Main line"
    if not str(body.get("loopback_device") or "").strip():
        from src.linux_audio import CAPTURE_MONITOR, SINK_TO_GV

        body["loopback_device"] = SINK_TO_GV
        body["capture_device"] = body.get("capture_device") or CAPTURE_MONITOR
    try:
        account = save_account(body)
    except (ValueError, OSError) as exc:
        return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})
    return {"ok": True, "account": account}


@app.delete("/api/gv-accounts/{account_id}")
async def api_delete_gv_account(account_id: str):
    from src.gv_accounts import delete_account
    if not delete_account(account_id):
        raise HTTPException(status_code=404, detail="Account not found")
    return {"ok": True}


def _connect_gv_account(account_id: str) -> None:
    from src.google_voice import GoogleVoiceBrowser
    from src.gv_accounts import load_accounts

    account = next(
        (row for row in load_accounts(include_password=True) if row["id"] == account_id),
        None,
    )
    if not account:
        return

    def status(value: str, message: str) -> None:
        with _account_connect_lock:
            _account_connect_status[account_id] = {"status": value, "message": message}
        logger.info("[Account %s] %s", account["email"], message)

    browser = GoogleVoiceBrowser(profile_name=account["profile_name"], headless=False)
    try:
        status("connecting", "Opening persistent Chrome profile")
        browser.launch()
        result = browser.ensure_logged_in(account["email"], account.get("password", ""), timeout=90)
        if result == "verification_required":
            status("verification_required", "Complete Google verification in the opened Chrome window")
            if browser.wait_for_manual_login(timeout=300):
                from src.gv_accounts import mark_session_ready
                mark_session_ready(account["profile_name"])
                result = "ready"
            else:
                result = "login_timeout"
        if result == "ready":
            status("ready", "Google Voice session verified and saved in this Chrome profile")
        else:
            status("error", f"Login did not complete: {result}")
    except Exception as exc:
        status("error", f"Connection failed: {exc}")
    finally:
        browser.close()


@app.post("/api/gv-accounts/{account_id}/connect")
async def api_connect_gv_account(account_id: str):
    from src.gv_accounts import load_accounts
    if not any(row["id"] == account_id for row in load_accounts()):
        raise HTTPException(status_code=404, detail="Account not found")
    with _account_connect_lock:
        active = _account_connect_status.get(account_id, {}).get("status")
        if active in ("connecting", "verification_required"):
            return {"ok": True, "status": active}
        _account_connect_status[account_id] = {"status": "connecting", "message": "Starting"}
    threading.Thread(
        target=_connect_gv_account,
        args=(account_id,),
        daemon=True,
        name=f"GVConnect-{account_id[:8]}",
    ).start()
    return {"ok": True, "status": "connecting"}


@app.post("/api/contacts/upload")
async def api_upload_contacts(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename")
    suffix = Path(file.filename).suffix.lower()
    if suffix not in (".csv", ".xlsx", ".xls"):
        raise HTTPException(status_code=400, detail="Must be .csv or .xlsx")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dest = DATA_DIR / ("contacts" + suffix)
    content = await file.read()
    dest.write_bytes(content)
    # Update config to point at new file
    _save_config({"contacts_file": str(dest)})
    # Preview
    try:
        from src.contacts_index import build_index

        count = build_index(dest, force=True)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "path": str(dest)}
    return {"ok": True, "path": str(dest), "count": count}


@app.get("/api/audio/devices")
async def api_audio_devices():
    try:
        from src.voice_playback import list_audio_devices  # type: ignore
        return list_audio_devices()
    except Exception as exc:
        return JSONResponse(status_code=500, content={"error": str(exc)})


@app.post("/api/audio/test-tts")
async def api_audio_test_tts(request: Request):
    body = await request.json()
    cfg = _load_config()
    loopback = body.get("loopback_device") or cfg.get("loopback_device", "CABLE Input")
    try:
        from src.audio_diagnostics import play_test_tts  # type: ignore
        return play_test_tts(
            output_hint=loopback,
            engine=cfg.get("tts_engine", "edge"),
            voice=cfg.get("tts_voice", "en-US-GuyNeural"),
            piper_model_path=cfg.get("piper_model_path"),
            piper_length_scale=float(cfg.get("piper_length_scale", 1.0)),
            piper_noise_scale=float(cfg.get("piper_noise_scale", 0.667)),
            piper_noise_w_scale=float(cfg.get("piper_noise_w_scale", 0.8)),
        )
    except Exception as exc:
        logger.exception("Audio TTS test failed")
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})


@app.post("/api/audio/test-capture")
async def api_audio_test_capture(request: Request):
    body = await request.json()
    cfg = _load_config()
    capture = body.get("capture_device") or cfg.get("capture_device", "default")
    try:
        from src.audio_diagnostics import record_capture_sample  # type: ignore
        from src.config import Config  # type: ignore

        runtime_cfg = Config.load()
        return record_capture_sample(
            capture_hint=capture,
            duration_s=5.0,
            stt_api_key=runtime_cfg.groq_api_key,
            stt_model=str(cfg.get("stt_model") or runtime_cfg.stt_model),
        )
    except Exception as exc:
        logger.exception("Audio capture test failed")
        return JSONResponse(status_code=500, content={"ok": False, "error": str(exc)})


@app.get("/api/compliance/status")
async def api_compliance_status():
    from src.compliance import (
        compliance_acknowledged,
        dnc_list_stale,
        national_dnc_imported_at,
        recent_compliance_blocks,
        skip_counts,
    )

    blocks = recent_compliance_blocks(50)
    return {
        "acknowledged": compliance_acknowledged(),
        "dnc_imported_at": national_dnc_imported_at(),
        "dnc_stale": dnc_list_stale(31),
        "recent_blocks": blocks,
        "skip_counts": skip_counts(blocks),
    }


@app.post("/api/compliance/acknowledge")
async def api_compliance_acknowledge(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    from src.compliance import record_acknowledgement

    return {"ok": True, "ack": record_acknowledgement(str(user.get("username") or "admin"))}


@app.post("/api/compliance/dnc-import")
async def api_compliance_dnc_import(request: Request):
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    from src.compliance import import_national_dnc, national_dnc_imported_at

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        raw = ""
        if upload is not None and hasattr(upload, "read"):
            raw = (await upload.read()).decode("utf-8", errors="replace")
        else:
            raw = str(form.get("text") or "")
    else:
        body = await request.json()
        raw = str(body.get("text") or body.get("csv") or "")
    count = import_national_dnc(raw, source=str(user.get("username") or "admin"))
    return {"ok": True, "imported": count, "imported_at": national_dnc_imported_at()}


@app.post("/api/run/start")
async def api_run_start(request: Request):
    user = getattr(request.state, "user", None)
    from src.auth import can_dial

    if not can_dial(user):
        raise HTTPException(status_code=403, detail="Only an active user can start dialing")
    from src.compliance import compliance_acknowledged

    if not compliance_acknowledged() and os.getenv("VOXYRN_COMPLIANCE_BYPASS", "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        raise HTTPException(
            status_code=403,
            detail="Complete the compliance acknowledgement before starting a live run",
        )
    body = await request.json()
    cfg = _load_config()

    contacts = body.get("contacts_file") or cfg.get("contacts_file", "data/contacts.xlsx")
    profile = body.get("profile_name") or cfg.get("profile_name", "sales_profile")
    limit = int(body.get("limit", cfg.get("limit", 10)))
    dry_run = bool(body.get("dry_run", False))
    loopback = body.get("loopback_device") or cfg.get("loopback_device", "CABLE Input")
    capture = body.get("capture_device") or cfg.get("capture_device", "default")
    callback = body.get("callback_number") or cfg.get("callback_number", "")
    headless = bool(body.get("headless", cfg.get("chrome_headless", True)))
    if "live_listen_enabled" in body:
        listen_in = bool(body.get("live_listen_enabled"))
        _save_config({"live_listen_enabled": listen_in, "chrome_headless": headless})
        if sys.platform != "win32":
            from src.audio_setup import set_default_speaker_muted

            set_default_speaker_muted(not listen_in)
    else:
        _save_config({"chrome_headless": headless})

    args = _build_run_args(
        contacts=contacts,
        profile=profile,
        limit=limit,
        loopback=loopback,
        capture=capture,
        callback=callback,
        dry_run=dry_run,
        headless=headless,
    )

    if not dry_run:
        from src.main import _validate_live_identity

        try:
            _validate_live_identity(cfg.get("agent_name"), cfg.get("company_name"))
        except SystemExit as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        profiles = body.get("live_profiles", [])
        if profiles:
            from src.gv_accounts import windows_chrome_lines

            enabled = {row["profile_name"] for row in windows_chrome_lines()}
            if (not isinstance(profiles, list) or not 2 <= len(profiles) <= 8
                    or any(not isinstance(name, str) or name not in enabled for name in profiles)
                    or len(set(profiles)) != len(profiles) or profiles[0] != profile):
                raise HTTPException(status_code=400, detail="Select two to eight distinct enabled live profiles")
            args.extend(["--browser-profiles", *profiles])
    return run_manager.start(args)


@app.get("/api/run/line-progress")
async def api_line_progress():
    from src.batch_progress import read_lines

    return read_lines()


@app.post("/api/run/local-agent-test")
async def api_run_local_agent_test(request: Request):
    from src.auth import can_dial
    from src.gv_accounts import windows_chrome_lines

    if not can_dial(getattr(request.state, "user", None)):
        raise HTTPException(status_code=403, detail="Only an active user can start an agent test")
    if getattr(sys, "frozen", False) or not resource_path("scripts", "local_peer_calls.py").is_file():
        raise HTTPException(status_code=503, detail="The local agent test is unavailable in this installation")
    body = await request.json()
    profiles = body.get("profiles") if isinstance(body, dict) else None
    if not isinstance(profiles, list) or not 1 <= len(profiles) <= 8 or any(not isinstance(name, str) for name in profiles):
        raise HTTPException(status_code=400, detail="Select one to eight Chrome profiles")
    profiles = [name.casefold() for name in profiles]
    enabled = {row["profile_name"].casefold() for row in windows_chrome_lines()}
    if len(set(profiles)) != len(profiles) or not set(profiles) <= enabled:
        raise HTTPException(status_code=400, detail="Select distinct enabled Chrome profiles")
    args = [
        "--stages", str(len(profiles)), "--shared-test-callers", "--push-test-callers",
    ]
    if "contacts_file" not in body:
        return run_manager.start([*args, "--agent-labels", *profiles], local_test=True)

    from src.local_agent_batches import create_batch, update_status

    filename = body["contacts_file"]
    limit = body.get("limit", 10)
    if not isinstance(filename, str) or not filename.strip() or type(limit) is not int or not 1 <= limit <= 500:
        raise HTTPException(status_code=400, detail="Enter a contacts file and a limit from 1 to 500")
    source = _resolve_contacts_path(filename.strip())
    if source is None or not source.is_file() or source.suffix.lower() not in {".csv", ".xlsx", ".xls"}:
        raise HTTPException(status_code=400, detail="Choose an existing CSV or Excel contacts file")
    try:
        batch = await asyncio.to_thread(create_batch, source, profiles, limit, request.state.user["username"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Could not prepare local agent workbook: %s", exc)
        raise HTTPException(status_code=400, detail="Voxyrn could not read that contacts file") from exc
    update_status(batch, "running")
    response = run_manager.start([*args, "--batch-id", batch["id"], "--agent-labels", *profiles],
                                 local_test=True, batch=batch)
    if not response.get("ok"):
        update_status(batch, "failed to start")
    return {**response, "run_id": batch["id"], "counts": {p: len(rows) for p, rows in batch["assignments"].items()}}


def _local_batch_for_user(run_id: str, user: dict) -> dict:
    from src.local_agent_batches import read_batch

    try:
        batch = read_batch(run_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Local test run not found") from exc
    if batch["owner"] != user.get("username") and user.get("role") != "admin":
        raise HTTPException(status_code=404, detail="Local test run not found")
    return batch


@app.get("/api/run/local-agent-history")
async def api_local_agent_history(request: Request):
    from src.local_agent_batches import runs_dir

    user = request.state.user
    entries = []
    paths = sorted(runs_dir().glob("*/manifest.json"), key=lambda p: p.parent.stat().st_mtime, reverse=True)
    for path in paths:
        try:
            batch = _local_batch_for_user(path.parent.name, user)
        except HTTPException:
            continue
        entries.append({key: batch[key] for key in ("id", "created_at", "file", "status")})
        if len(entries) == 25:
            break
    return {"runs": entries}


@app.get("/api/run/local-agent-history/{run_id}")
async def api_local_agent_history_detail(request: Request, run_id: str):
    from src.local_agent_batches import run_dir

    batch = _local_batch_for_user(run_id, request.state.user)
    for contacts in batch["assignments"].values():
        for contact in contacts:
            directory = run_dir(run_id) / contact["id"]
            try:
                result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                result = {}
            contact["status"] = result.get("status", "pending")
            contact["reply_seconds"] = result.get("first_reply_seconds")
            contact["recordings"] = [name for name in ("agent", "reply_received") if (directory / f"{name}.wav").is_file()]
    return batch


@app.get("/api/run/local-agent-history/{run_id}/{contact_id}/{track}")
async def api_local_agent_recording(request: Request, run_id: str, contact_id: str, track: str):
    from src.local_agent_batches import run_dir

    batch = _local_batch_for_user(run_id, request.state.user)
    if track not in {"agent", "reply_received"} or not any(
        contact["id"] == contact_id for contacts in batch["assignments"].values() for contact in contacts
    ):
        raise HTTPException(status_code=404, detail="Local recording not found")
    path = run_dir(run_id) / contact_id / f"{track}.wav"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Local recording not found")
    return FileResponse(path, media_type="audio/wav", filename=path.name, content_disposition_type="inline")


@app.post("/api/run/single-call")
async def api_run_single_call(request: Request):
    user = getattr(request.state, "user", None)
    from src.auth import can_dial

    if not can_dial(user):
        raise HTTPException(status_code=403, detail="Only an active user can start dialing")
    body = await request.json()
    cfg = _load_config()

    phone = _normalize_phone_number(body.get("phone"))
    if not phone:
        raise HTTPException(status_code=400, detail="Enter a valid phone number")

    name = str(body.get("name") or "Single Test Contact").strip()
    if not name:
        name = "Single Test Contact"
    name = name[:120]

    contacts_file = _write_single_call_contacts(phone, name)
    profile = body.get("profile_name") or cfg.get("profile_name", "sales_profile")
    dry_run = bool(body.get("dry_run", False))
    loopback = body.get("loopback_device") or cfg.get("loopback_device", "CABLE Input")
    capture = body.get("capture_device") or cfg.get("capture_device", "default")
    callback = body.get("callback_number") or cfg.get("callback_number", "")
    headless = bool(body.get("headless", cfg.get("chrome_headless", True)))
    if "live_listen_enabled" in body:
        listen_in = bool(body.get("live_listen_enabled"))
        _save_config({"live_listen_enabled": listen_in, "chrome_headless": headless})
        if sys.platform != "win32":
            from src.audio_setup import set_default_speaker_muted

            set_default_speaker_muted(not listen_in)
    else:
        _save_config({"chrome_headless": headless})

    args = _build_run_args(
        contacts=str(contacts_file),
        profile=profile,
        limit=1,
        loopback=loopback,
        capture=capture,
        callback=callback,
        dry_run=dry_run,
        headless=headless,
    )
    result = run_manager.start(args)
    if result.get("ok"):
        result["phone"] = phone
        result["contacts_file"] = str(contacts_file)
    return result


@app.post("/api/run/stop")
async def api_run_stop():
    result = run_manager.stop()
    return result


@app.get("/api/run/status")
async def api_run_status():
    return run_manager.get_state()


@app.get("/api/live-call")
async def api_live_call():
    """Realtime dialer status for CRM / Live Run (includes end-result hold)."""
    from src.live_call_status import get_live_call

    return get_live_call()


@app.get("/api/audio/listen-in")
async def api_audio_listen_in_get():
    """Whether Speakers are unmuted for live listen-in."""
    from src.audio_setup import get_default_speaker_muted

    cfg = _load_config()
    muted = get_default_speaker_muted()
    enabled = bool(cfg.get("live_listen_enabled", False))
    if muted is not None:
        enabled = not muted
    return {
        "ok": True,
        "enabled": enabled,
        "speakers_muted": muted,
        "note": (
            "Windows speaker playback stays active while the dialer is capturing from it."
            if sys.platform == "win32" else "Listen-in controls speaker playback."
        ),
    }


@app.post("/api/audio/listen-in")
async def api_audio_listen_in_set(request: Request):
    """
    Toggle Speakers listen-in for live calls.
    enabled=true → unmute Speakers so you can hear both sides
    enabled=false → mute Speakers when playback can be changed safely
    """
    from src.audio_setup import get_default_speaker_muted, set_default_speaker_muted

    body = await request.json()
    enabled = bool(body.get("enabled", False))
    if sys.platform == "win32" and not enabled and run_manager.is_running:
        return {
            "ok": False,
            "enabled": True,
            "message": "Speakers stay on during a dialer run so the agent can hear the caller.",
        }
    ok = set_default_speaker_muted(not enabled)
    muted = get_default_speaker_muted()
    _save_config({"live_listen_enabled": enabled})
    return {
        "ok": ok,
        "enabled": enabled if muted is None else (not muted),
        "speakers_muted": muted,
        "message": (
            "Listen-in ON — Speakers unmuted"
            if enabled
            else "Listen-in OFF — Speakers muted"
        ),
    }


@app.get("/api/run/lines")
async def api_run_lines(since: int = 0):
    lines = run_manager.lines_since(since)
    state = run_manager.get_state()
    return {"lines": lines, "state": state, "next_index": since + len(lines)}


@app.get("/api/run/stream")
async def api_run_stream(request: Request, since: int = 0):
    """Server-sent events for live run output."""

    async def event_gen():
        index = since
        while True:
            if await request.is_disconnected():
                break
            run_manager._new_data_event.clear()
            new_lines = run_manager.lines_since(index)
            state = run_manager.get_state()
            if new_lines:
                for line in new_lines:
                    payload = json.dumps({"line": line, "idx": index})
                    yield f"data: {payload}\n\n"
                    index += 1
            else:
                # Status heartbeat every ~1s
                payload = json.dumps({"heartbeat": True, "state": state})
                yield f"data: {payload}\n\n"
            # If run finished and no new lines, send a final done event
            if not state["is_running"] and state["status"] not in ("idle", "running"):
                yield f"data: {json.dumps({'done': True, 'state': state})}\n\n"
                break
            # Wait for new data or timeout
            try:
                await asyncio.wait_for(run_manager._new_data_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@app.get("/api/logs")
async def api_logs(limit: int = 200):
    return _read_call_logs(limit=limit)


@app.get("/api/dashboard/stats")
async def api_dashboard_stats():
    return {
        "logs": _call_log_stats(),
        "recent": _read_call_logs(limit=10),
        "run": run_manager.get_state(),
    }


# ---------------------------------------------------------------------------
# Leads API
# ---------------------------------------------------------------------------

@app.get("/api/leads")
async def api_get_leads():
    from src.leads import read_leads  # type: ignore
    return read_leads(LEADS_FILE)


@app.post("/api/leads")
async def api_upsert_lead(request: Request):
    from src.leads import upsert_lead, LEADS_HEADERS  # type: ignore
    body = await request.json()
    lead = {h: str(body.get(h, "")).strip() for h in LEADS_HEADERS}
    if not lead["timestamp"]:
        lead["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    upsert_lead(lead, LEADS_FILE)
    return {"ok": True}


@app.get("/api/leads/export")
async def api_export_leads():
    from src.leads import read_leads, LEADS_HEADERS  # type: ignore
    rows = list(reversed(read_leads(LEADS_FILE)))  # chronological for export

    def _generate():
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=LEADS_HEADERS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        yield buf.getvalue()

    return StreamingResponse(
        _generate(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=leads.csv"},
    )


# ---------------------------------------------------------------------------
# CRM API
# ---------------------------------------------------------------------------

@app.get("/api/connected-calls")
async def api_connected_calls():
    from src.crm import get_connected_calls  # type: ignore
    return get_connected_calls()


@app.get("/api/connected-calls/search")
async def api_connected_calls_search(q: str = ""):
    from src.crm import search_connected_calls  # type: ignore
    return search_connected_calls(q)


@app.get("/api/connected-calls/export")
async def api_connected_calls_export(q: str = ""):
    from src.crm import export_connected_calls_csv, search_connected_calls, get_connected_calls  # type: ignore
    rows = search_connected_calls(q) if q else get_connected_calls()
    csv_text = export_connected_calls_csv(rows)
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=connected_calls.csv"},
    )


@app.get("/api/connected-calls/{call_id}")
async def api_connected_call_detail(call_id: str):
    from src.crm import get_connected_call  # type: ignore
    call = get_connected_call(call_id)
    if not call:
        raise HTTPException(status_code=404, detail="Connected call not found")
    return call


@app.get("/api/carriers")
async def api_carriers():
    from src.crm import get_carrier_profiles  # type: ignore
    return get_carrier_profiles()


@app.get("/api/carrier-crm")
async def api_carrier_crm():
    from src.crm import get_carrier_profiles  # type: ignore
    return get_carrier_profiles()


@app.get("/api/carrier-crm/search")
async def api_carrier_crm_search(q: str = ""):
    from src.crm import search_carrier_crm  # type: ignore
    return search_carrier_crm(q)


@app.get("/api/carrier-crm/export")
async def api_carrier_crm_export(q: str = ""):
    from src.crm import export_carriers_csv, search_carrier_crm, get_carrier_profiles  # type: ignore
    rows = search_carrier_crm(q) if q else get_carrier_profiles()
    csv_text = export_carriers_csv(rows)
    return StreamingResponse(
        iter([csv_text]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=carrier_crm.csv"},
    )


@app.get("/api/carrier-crm/{carrier_id}/export")
async def api_carrier_profile_export(carrier_id: str):
    from src.crm import export_profile  # type: ignore
    profile = export_profile(carrier_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Carrier not found")
    payload = json.dumps(profile, indent=2, ensure_ascii=False)
    return StreamingResponse(
        iter([payload]),
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename=carrier_{carrier_id}.json"},
    )


@app.get("/api/carrier-crm/{carrier_id}")
async def api_carrier_crm_profile(carrier_id: str):
    from src.crm import get_carrier_profile  # type: ignore
    profile = get_carrier_profile(carrier_id)
    if not profile:
        raise HTTPException(status_code=404, detail="Carrier not found")
    return profile


@app.patch("/api/carrier-crm/{carrier_id}")
async def api_edit_carrier_crm_profile(carrier_id: str, request: Request):
    from src.crm import edit_carrier  # type: ignore
    body = await request.json()
    profile = edit_carrier(carrier_id, body)
    if not profile:
        raise HTTPException(status_code=404, detail="Carrier not found")
    return {"ok": True, "profile": profile}


@app.post("/api/carrier-crm/{carrier_id}/notes")
async def api_add_carrier_crm_note(carrier_id: str, request: Request):
    from src.crm import add_carrier_note  # type: ignore
    body = await request.json()
    text = str(body.get("text", "")).strip()
    author = str(body.get("author", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Note text is required")
    try:
        note = add_carrier_note(carrier_id, text, author=author)
    except KeyError:
        raise HTTPException(status_code=404, detail="Carrier not found")
    return {"ok": True, "note": note}


@app.post("/api/carrier-crm/{carrier_id}/follow-up")
async def api_schedule_carrier_follow_up(carrier_id: str, request: Request):
    from src.crm import schedule_follow_up  # type: ignore
    body = await request.json()
    try:
        follow = schedule_follow_up(
            carrier_id,
            status=str(body.get("status", "Follow Up Today")).strip(),
            callback_time=str(body.get("callback_time", "")).strip(),
            notes=str(body.get("notes", "")).strip(),
            assigned_dispatcher=str(body.get("assigned_dispatcher", "")).strip(),
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Carrier not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "follow_up": follow}


@app.post("/api/carrier-crm/{carrier_id}/assign-dispatcher")
async def api_assign_carrier_dispatcher(carrier_id: str, request: Request):
    from src.crm import assign_dispatcher  # type: ignore
    body = await request.json()
    dispatcher = str(body.get("dispatcher", "")).strip()
    if not dispatcher:
        raise HTTPException(status_code=400, detail="Dispatcher is required")
    profile = assign_dispatcher(carrier_id, dispatcher)
    if not profile:
        raise HTTPException(status_code=404, detail="Carrier not found")
    return {"ok": True, "profile": profile}


@app.get("/api/carrier/{phone}")
async def api_carrier_profile(phone: str):
    from src.crm import get_carrier_profile  # type: ignore
    profile = get_carrier_profile(phone)
    if not profile:
        raise HTTPException(status_code=404, detail="Carrier not found")
    return profile


@app.post("/api/carrier/{phone}/note")
async def api_add_carrier_note(phone: str, request: Request):
    body = await request.json()
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="Note text is required")
    from src.crm import add_carrier_note  # type: ignore
    note = add_carrier_note(phone, text)
    return {"ok": True, "note": note}


@app.get("/api/recordings/{call_id}")
async def api_download_recording(call_id: str):
    from src.crm import recording_path_for_call  # type: ignore
    path = recording_path_for_call(call_id)
    if not path:
        raise HTTPException(status_code=404, detail="Recording not found")
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=path.name,
    )


@app.get("/api/transcript/{filename}")
async def api_get_transcript(filename: str):
    from src.crm import get_transcript_text, TRANSCRIPTS_DIR  # type: ignore
    # Security: only serve .txt files, no path separators allowed
    safe = Path(filename).name
    if not safe.endswith(".txt") or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    text = get_transcript_text(safe)
    if not text:
        # Return empty rather than 404 so the modal can show a message
        return {"text": "", "filename": safe}
    return {"text": text, "filename": safe}


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

RESERVED_PORTS = {1080, 5001, 9222, 12525, 27017}


def _server_host() -> str:
    return os.environ.get("VOXYRN_HOST", "127.0.0.1").strip() or "127.0.0.1"


def _server_port(default: int = 8000) -> int:
    raw_port = os.environ.get("VOXYRN_PORT") or os.environ.get("INDUS_CONSOLE_PORT")
    for idx, arg in enumerate(sys.argv[1:]):
        if arg == "--port" and idx + 2 <= len(sys.argv[1:]):
            raw_port = sys.argv[idx + 2]
        elif arg.startswith("--port="):
            raw_port = arg.split("=", 1)[1]

    if not raw_port:
        return default
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"Invalid console port: {raw_port}") from exc
    if port < 1 or port > 65535:
        raise SystemExit(f"Console port out of range: {port}")
    if port in RESERVED_PORTS:
        raise SystemExit(
            f"Port {port} is already used by another service on this host. "
            "Set VOXYRN_PORT to a free port (8787 is the Linux default)."
        )
    return port


async def _web_startup() -> None:
    logger.info("Voxyrn console build=%s (contacts API: /api/contacts/list)", WEB_APP_BUILD)
    try:
        from src.gv_policy import warn_multi_line_if_enabled

        warn_multi_line_if_enabled()
    except Exception:
        logger.exception("Could not evaluate GV multi-line policy")
    try:
        from src.rust_core import native_implementation, native_library_path

        impl = native_implementation()
        path = native_library_path()
        logger.info(
            "Audio gate implementation=%s path=%s",
            impl,
            path if path is not None else "(python fallback)",
        )
    except Exception:
        logger.exception("Could not report audio-gate implementation")
    try:
        from src.auth import ensure_bootstrap_admin, seed_agents_from_env

        ensure_bootstrap_admin()
        seed_agents_from_env()
    except Exception:
        logger.exception("Admin bootstrap failed")
    if os.getenv("VOXYRN_SERVER", "").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            from src.linux_audio import ensure_linux_call_audio

            ensure_linux_call_audio()
        except Exception:
            logger.exception("Linux audio sinks were not created at startup")
    try:
        from src.gv_lines import ensure_line_profiles

        ensure_line_profiles()
    except Exception:
        logger.exception("Chrome line profiles were not prepared")


def main() -> None:
    import uvicorn  # type: ignore

    runtime_base()
    host = _server_host()
    if host not in {"127.0.0.1", "localhost", "::1"} and os.getenv(
        "VOXYRN_ALLOW_PUBLIC_BIND", ""
    ).strip().lower() not in {"1", "true", "yes", "on"}:
        raise SystemExit(
            "Refusing to listen on a public interface. Keep VOXYRN_HOST=127.0.0.1 "
            "and publish the console through nginx."
        )
    port = _server_port()
    if os.getenv("VOXYRN_SERVER", "").strip().lower() not in {"1", "true", "yes", "on"}:
        try:
            from src.scripts.kill_port import kill_port  # type: ignore

            kill_port(port)
        except Exception:
            pass
    uvicorn.run(
        "src.web_app:app",
        host=host,
        port=port,
        reload=False,
        log_level="info",
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
