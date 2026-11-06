#!/bin/bash
# Installs the TCG Order Printer helper into a private Python environment and
# starts the setup wizard. Re-run it any time to upgrade or change settings.
set -euo pipefail
cd "$(dirname "$0")"
STATE="$HOME/Library/Application Support/TCGOrderPrinter"

if [[ "$(uname)" != Darwin ]]; then echo "The helper currently supports macOS only." >&2; exit 1; fi

# Keep a working installed runtime on upgrades. Clearing it first would break
# the registered host if a later dependency download or installation failed.
PY=""
if [[ -e "$STATE/runtime" ]]; then
  if [[ -x "$STATE/runtime/bin/python" ]] && "$STATE/runtime/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$STATE/runtime/bin/python"
  else
    echo "The existing helper runtime cannot start. Repair its Python installation, then run this again. Settings and print history were kept." >&2
    exit 1
  fi
elif [[ -n "${PYTHON:-}" ]]; then
  if [[ -x "$PYTHON" ]] && "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$PYTHON"
  else
    echo "PYTHON must name a working Python 3.10+ executable. Correct it and run this again." >&2
    exit 1
  fi
else
  # Prefer interpreters that survive package-manager upgrades; need 3.10+.
  for candidate in /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
                   /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if [[ -x "$candidate" ]] && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
      PY="$candidate"; break
    fi
  done
fi
if [[ -z "$PY" ]]; then
  echo "Python 3.10 or newer is required. Install it from https://www.python.org/downloads/macos/ and run this again." >&2
  exit 1
fi

if ! command -v cargo >/dev/null 2>&1; then
  echo "Rust is required to build the native host. Install Rust from https://rustup.rs/ and run this again. Existing settings and print history were kept." >&2
  exit 1
fi
NATIVE_TARGET="${CARGO_TARGET_DIR:-$PWD/target}"
if ! cargo build --target-dir "$NATIVE_TARGET" --release --locked --bin tcg-order-printer-host; then
  echo "Rust native host build failed. Check the error above and run this again. Existing helper files, settings and print history were kept." >&2
  exit 1
fi

echo "Installing helper with $("$PY" --version) ..."
mkdir -p "$STATE"; chmod 700 "$STATE"
if [[ ! -e "$STATE/runtime" ]]; then "$PY" -m venv "$STATE/runtime"; fi
if ! "$STATE/runtime/bin/python" -m pip install --quiet .; then
  echo "Helper installation failed. Settings and print history were kept. Check the installation error above and run this again." >&2
  exit 1
fi
mkdir -p "$STATE/bin"; chmod 700 "$STATE/bin"
NATIVE_TEMP="$(mktemp "$STATE/bin/.tcg-order-printer-host.XXXXXX")"
trap 'rm -f "$NATIVE_TEMP"' EXIT
cp "$NATIVE_TARGET/release/tcg-order-printer-host" "$NATIVE_TEMP"
chmod 700 "$NATIVE_TEMP"
mv -f "$NATIVE_TEMP" "$STATE/bin/tcg-order-printer-host"
exec "$STATE/runtime/bin/python" -m tcg_order_printer_helper setup "$@"
