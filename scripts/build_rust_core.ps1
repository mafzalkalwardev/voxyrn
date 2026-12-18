param(
    [switch]$Debug
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
    Write-Warning "cargo not found; keeping the Python audio-gate fallback."
    exit 0
}

$Profile = if ($Debug) { "debug" } else { "release" }
$CargoArgs = @("build", "--manifest-path", "rust/Cargo.toml", "-p", "voxyrn-py")
if (-not $Debug) {
    $CargoArgs += "--release"
}

Write-Host "Building voxyrn-py ($Profile)..."
& cargo @CargoArgs
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Rust core build failed; keeping the Python audio-gate fallback."
    exit 0
}

$TargetDir = Join-Path $Root "rust\target\$Profile"
$Dll = Join-Path $TargetDir "voxyrn_core.dll"
$Pyd = Join-Path $TargetDir "voxyrn_core.pyd"
if (Test-Path $Dll) {
    Copy-Item -Force $Dll $Pyd
    Write-Host "Wrote $Pyd"
} elseif (Test-Path $Pyd) {
    Write-Host "Found $Pyd"
} else {
    Write-Warning "No voxyrn_core.dll/.pyd under $TargetDir"
    exit 0
}

$env:PYTHONPATH = $Root
& python -c "from src.rust_core import native_implementation, native_library_path; print(native_implementation(), native_library_path())"
