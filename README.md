# TCG Order Printer — helper

Local print helper for the [TCG Order Printer](https://github.com/LLRHook/tcg-order-printer) browser extension. With it, one click on a TCGplayer order page prints the official packing slip **and** a matching 4×6 address label straight to your label printer, with no print dialog.

**Requirements:** macOS, Python 3.10+ ([python.org](https://www.python.org/downloads/macos/) recommended), Rust 1.93.1 ([rustup](https://rustup.rs/)), a 4×6 label printer added in System Settings → Printers & Scanners, and a Chromium browser (Chrome, Edge, Brave, Arc, Vivaldi, Chromium or Helium).

## Install

```sh
git clone https://github.com/LLRHook/tcg-order-printer-helper.git
cd tcg-order-printer-helper
./install.sh
```

The installer builds the Rust native host with locked dependencies and installs the Python PDF processor in a private environment. The setup wizard asks for:

1. **Label printer:** printers that support 4×6 media are marked.
2. **Return address:** 2–4 lines printed on every label.
3. **Extension ID:** copy it from the extension's setup page (it opens when you install the extension).

It then registers the helper with every supported browser it finds and can print a test label. Restart the browser and click **Check connection** on the extension's setup page.

The test-label prompt defaults to **no**. Press Enter to finish without printing. Open your browser once before setup so its profile can be found.

Re-run `./install.sh` any time to upgrade or change settings. It builds Rust before changing the installed helper, reuses a working Python runtime instead of clearing it first, and keeps your settings and print history if installation fails. For a first install with a specific interpreter, use `PYTHON=/path/to/python3 ./install.sh` (Python 3.10+).

## Commands

```sh
helper() {
  "$HOME/Library/Application Support/TCGOrderPrinter/runtime/bin/python" -m tcg_order_printer_helper "$@"
}
helper setup              # re-run the wizard
helper doctor             # check config, printer and browser registration
helper printers           # list printers
helper uninstall          # unregister from browsers
helper uninstall --purge  # also delete settings and history
```

`doctor` exits with status 1 and names the fix when settings, the printer queue, Rust executable, launcher or browser registration need repair. A supported browser profile and a matching native host manifest are required for a successful check. A paused or unavailable printer is not reported as ready. If the Rust executable is missing or has the wrong version, rerun `./install.sh`.

## How it works

The extension captures the packing-slip PDF that TCGplayer's own **Print Default** export produces and passes the bytes to this helper over Chrome native messaging. The helper:

- checks the PDF is complete and contains exactly the order you clicked,
- reads the ship-to address from the slip and lays out a 4×6 label with your return address,
- sends slip + label to your printer as one CUPS job, and
- records each click by request ID, order ID and PDF hash so a retry never prints twice.

The installed launcher runs Rust by default. Rust owns native message framing, origin authorization, JSON/request/UUID/base64/PDF-envelope validation and response correlation. It starts one persistent Python processor per connection. Python retains PDF text extraction, packing-slip validation, label layout, SQLite history, setup and CUPS submission/status checks. The Python `host` command also enters Rust; it does not fall back to a Python-only host. This is a bounded native host port, not a full PDF engine rewrite or a measured performance claim.

An exact retry reuses the recorded job. Reusing that request ID for another order or different PDF bytes is refused. A new explicit click can print the order again after its previous job has completed. If submission times out or CUPS does not confirm a job handle, the helper keeps the request uncertain and blocks retries. Check the printer queue before trying to resolve an uncertain submission; the label may already have printed. Rerunning setup or the installer keeps this history.

Native messaging uses host `io.github.llrhook.tcg_order_printer`, protocol version 2. `ping` takes `{ "command": "ping" }` and reports `nativeHost: "rust"` when ready. Printing takes `{ "command": "print", "orderId": "...", "requestId": "UUID", "pdfBase64": "..." }`. Successful print replies retain the order ID, normalized request UUID and job handle. Refusals use `{ "ok": false, "error": "STABLE_CODE" }`, without addresses, file paths or tracebacks. A lost or invalid processor response closes the connection after a stable local-helper error; Rust never restarts and resubmits that request within the session.

Rust validates optional response metadata too. A success mixed with an error, or malformed sheet counts, replay flags or readiness metadata, is refused instead of being reported as completed. The 120-second exchange deadline covers both writing the request and waiting for a response. A stalled write cannot prevent Rust from terminating and reaping its worker; cleanup does not wait indefinitely on inherited I/O pipes.

| Refusal | Action |
|---|---|
| `SETUP_REQUIRED`, `PRINTER_NOT_CONFIGURED`, `RETURN_ADDRESS_NOT_CONFIGURED` | Run setup again to repair settings or supply the missing printer or return address. |
| `PRINTER_QUEUE_UNAVAILABLE` | Add or resume the label printer in System Settings > Printers & Scanners, then check the connection again. |
| `REQUEST_ID_ORDER_MISMATCH`, `REQUEST_ID_PDF_MISMATCH` | Stop the retry. Verify the selected order and captured slip; a request ID belongs to exactly one order and PDF. |
| `PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK` | Inspect the queue and physical output before retrying. An earlier job is still active or its submission could not be confirmed. |
| `PRINTER_JOB_CANCELLED_OR_ABORTED` | Inspect the printer and queue. The job did not complete successfully. |
| `UNSUPPORTED_PACKING_SLIP`, `PDF_ORDER_MISMATCH` | Use the official Print Default slip for the selected order. No job was submitted for this refused request. |

## Privacy

Everything stays on your computer. The helper makes no network requests. Slips and labels are stored under `~/Library/Application Support/TCGOrderPrinter` with owner-only permissions and deleted after 7 days (`retention_days` in `config.json`).

## Development

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo build --release --locked
python3 -m venv .venv && .venv/bin/pip install -e .
export TCG_TEST_RUST_HOST="$PWD/target/release/tcg-order-printer-host"
cd tests && ../.venv/bin/python -m unittest
# Optional regression over real exports (never commit them: they contain buyer addresses)
TCG_SAMPLES=~/Downloads ../.venv/bin/python -m unittest
```

The Rust suite checks framing, authorization, validation and reply correlation. The Python suite includes synthetic PDF regressions, subprocess parity between Rust and the legacy Python protocol, persistent-worker checks, setup/doctor checks and an installer harness. Build the Rust executable before running the Python suite; the suite does not download or compile it automatically. CUPS commands and job status are mocked, browser profiles and HOME are disposable, and no physical job is sent. The installer harness uses fake Python and Cargo executables to test failure and upgrade behavior without downloading dependencies. These checks do not establish compatibility with a real printer or a clean macOS user account.

`cargo package --locked` packages the Rust host source locally. `python -m pip wheel .` packages the Python processor; that wheel alone does not install the Rust host or register a browser. The supported complete installation is `./install.sh` from this repository. Neither packaging command uploads anything.

## License

MIT
