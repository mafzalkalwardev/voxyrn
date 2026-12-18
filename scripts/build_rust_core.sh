#!/usr/bin/env bash
# Build the release native audio gate into rust/target/release/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if ! command -v cargo >/dev/null 2>&1; then
  echo "cargo not found; keeping the Python audio-gate fallback." >&2
  exit 0
fi

PROFILE="${1:-release}"
ARGS=(build --manifest-path rust/Cargo.toml -p voxyrn-py)
if [[ "$PROFILE" == "release" ]]; then
  ARGS+=(--release)
fi

echo "Building voxyrn-py ($PROFILE)..."
if ! cargo "${ARGS[@]}"; then
  echo "Rust core build failed; keeping the Python audio-gate fallback." >&2
  exit 0
fi

TARGET="$ROOT/rust/target/$PROFILE"
if [[ -f "$TARGET/libvoxyrn_core.so" ]]; then
  ln -sfn libvoxyrn_core.so "$TARGET/voxyrn_core.so" || cp -f "$TARGET/libvoxyrn_core.so" "$TARGET/voxyrn_core.so"
  echo "Wrote $TARGET/libvoxyrn_core.so"
elif [[ -f "$TARGET/libvoxyrn_core.dylib" ]]; then
  echo "Wrote $TARGET/libvoxyrn_core.dylib"
else
  echo "No libvoxyrn_core artifact under $TARGET" >&2
  exit 0
fi

PYTHONPATH="$ROOT" python3 -c "from src.rust_core import native_implementation, native_library_path; print(native_implementation(), native_library_path())"
