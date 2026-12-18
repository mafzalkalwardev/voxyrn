# Run after reboot: bring up Voicemeeter, set cable defaults, probe PortAudio, write .env hints.
$ErrorActionPreference = "Continue"
$Root = "C:\Users\Administrator\Desktop\voxyrn"
$Log = Join-Path $Root "logs\audio_post_reboot.log"
New-Item -ItemType Directory -Force -Path (Split-Path $Log) | Out-Null
function Log([string]$m) {
  $line = "$(Get-Date -Format o) $m"
  Add-Content -Path $Log -Value $line
  Write-Host $line
}

Log "=== post-reboot audio setup ==="
$vm = @(
  "C:\Program Files (x86)\VB\Voicemeeter\voicemeeterpro.exe",
  "C:\Program Files (x86)\VB\Voicemeeter\voicemeeter.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($vm) {
  Start-Process $vm
  Log "started $vm"
  Start-Sleep 5
}

$svv = "C:\Program Files\VB\CABLE\SoundVolumeView\SoundVolumeView.exe"
if (Test-Path $svv) {
  & $svv /SetDefault "CABLE Input" all
  & $svv /SetDefault "CABLE Output" all
  & $svv /Unmute "CABLE Input"
  & $svv /Unmute "CABLE Output"
  & $svv /SetVolume "CABLE Input" 100
  & $svv /SetVolume "CABLE Output" 100
  # Prefer Voicemeeter VAIO as Chrome speaker / capture path when present
  & $svv /SetVolume "Voicemeeter Input" 100
  Log "SoundVolumeView defaults applied"
}

Restart-Service Audiosrv -Force -ErrorAction SilentlyContinue
Start-Sleep 3

$py = "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
Set-Location $Root
& $py (Join-Path $Root "tools\audio\probe_wave.py") *>> $Log 2>>&1
$probe = & $py (Join-Path $Root "tools\audio\probe_wave.py") 2>&1 | Out-String
Log $probe

$envPath = Join-Path $Root ".env"
$lines = @(
  "LOOPBACK_DEVICE=CABLE Input",
  "CAPTURE_DEVICE=Voicemeeter Out B",
  "TTS_ENGINE=kokoro",
  "AUTO_AUDIO_SETUP=1",
  "LIVE_LISTEN_ENABLED=0"
)
# Softer capture hint if Voicemeeter B name differs — preflight will resolve
if (-not (Test-Path $envPath)) {
  Set-Content -Path $envPath -Value ($lines -join "`n") -Encoding UTF8
  Log "wrote $envPath"
} else {
  Log ".env exists — leaving in place; ensure LOOPBACK_DEVICE=CABLE Input"
}

Log "=== done ==="
