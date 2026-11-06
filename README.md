# TCG Order Printer — helper

Local print helper for the [TCG Order Printer](https://github.com/LLRHook/tcg-order-printer) browser extension. With it, one click on a TCGplayer order page prints the official packing slip **and** a matching 4×6 address label straight to your label printer, with no print dialog.

**Requirements:** macOS, Python 3.10+ ([python.org](https://www.python.org/downloads/macos/) recommended), a 4×6 label printer added in System Settings → Printers & Scanners, and a Chromium browser (Chrome, Edge, Brave, Arc, Vivaldi, Chromium or Helium).

## Install

```sh
git clone https://github.com/LLRHook/tcg-order-printer-helper.git
cd tcg-order-printer-helper
./install.sh
```

The setup wizard asks for:

1. **Label printer:** printers that support 4×6 media are marked.
2. **Return address:** 2–4 lines printed on every label.
3. **Extension ID:** copy it from the extension's setup page (it opens when you install the extension).

It then registers the helper with every supported browser it finds and can print a test label. Restart the browser and click **Check connection** on the extension's setup page.

The test-label prompt defaults to **no**. Press Enter to finish without printing. Open your browser once before setup so its profile can be found.

Re-run `./install.sh` any time to upgrade or change settings. It reuses a working runtime instead of clearing it first, and keeps your settings and print history if installation fails. For a first install with a specific interpreter, use `PYTHON=/path/to/python3 ./install.sh` (Python 3.10+).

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

`doctor` exits with status 1 and names the fix when settings, the printer queue, launcher or browser registration need repair. A supported browser profile and a matching native host manifest are required for a successful check. A paused or unavailable printer is not reported as ready.

## How it works

The extension captures the packing-slip PDF that TCGplayer's own **Print Default** export produces and passes the bytes to this helper over Chrome native messaging. The helper:

- checks the PDF is complete and contains exactly the order you clicked,
- reads the ship-to address from the slip and lays out a 4×6 label with your return address,
- sends slip + label to your printer as one CUPS job, and
- records each click by request ID, order ID and PDF hash so a retry never prints twice.

An exact retry reuses the recorded job. Reusing that request ID for another order or different PDF bytes is refused. A new explicit click can print the order again after its previous job has completed. If submission times out or CUPS does not confirm a job handle, the helper keeps the request uncertain and blocks retries. Check the printer queue before trying to resolve an uncertain submission; the label may already have printed. Rerunning setup or the installer keeps this history.

Native messaging uses host `io.github.llrhook.tcg_order_printer`, protocol version 2. `ping` takes `{ "command": "ping" }`. Printing takes `{ "command": "print", "orderId": "...", "requestId": "UUID", "pdfBase64": "..." }`. Successful replies retain the order ID, normalized request UUID and job handle. Refusals use `{ "ok": false, "error": "STABLE_CODE" }`, without addresses, file paths or tracebacks.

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
python3 -m venv .venv && .venv/bin/pip install -e .
cd tests && ../.venv/bin/python -m unittest
# Optional regression over real exports (never commit them: they contain buyer addresses)
TCG_SAMPLES=~/Downloads ../.venv/bin/python -m unittest
```

The default suite includes synthetic PDF regressions, framed native-host subprocess tests, setup/doctor checks and an installer harness. CUPS commands and job status are mocked, browser profiles and HOME are disposable, and no physical job is sent. The installer harness uses a fake Python executable to test failure and upgrade behavior without downloading dependencies. These checks do not establish compatibility with a real printer or a clean macOS user account.

## License

MIT
