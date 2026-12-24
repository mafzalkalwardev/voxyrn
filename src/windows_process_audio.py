"""Build the local Windows helper for per-process WASAPI render capture."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

from src.paths import resource_path, runtime_base

_build_lock = threading.Lock()


def process_loopback_executable() -> Path:
    if sys.platform != "win32":
        raise RuntimeError("Process loopback is available on Windows only")
    source = resource_path("src", "windows_process_loopback.cs")
    compiler = (
        Path(os.environ.get("WINDIR", r"C:\Windows"))
        / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    )
    if not source.is_file() or not compiler.is_file():
        raise RuntimeError("The Windows process-loopback helper source or .NET compiler is unavailable")
    target_dir = runtime_base() / "logs" / "line_audio"
    target_dir.mkdir(parents=True, exist_ok=True)
    output = target_dir / f"process_loopback_{source.stat().st_mtime_ns}.exe"
    with _build_lock:
        if output.is_file():
            return output
        with tempfile.TemporaryDirectory(prefix="build-loopback-", dir=target_dir) as folder:
            staged = Path(folder) / "process_loopback.exe"
            result = subprocess.run(
                [str(compiler), "/nologo", "/platform:x64", "/optimize+", f"/out:{staged}", str(source)],
                capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if result.returncode:
                raise RuntimeError(f"Could not compile Windows process-loopback helper: {result.stdout or result.stderr}")
            staged.replace(output)
    return output
