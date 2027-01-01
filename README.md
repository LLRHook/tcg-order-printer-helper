# TCG Order Printer — helper

Local print helper for the [TCG Order Printer](https://github.com/LLRHook/tcg-order-printer) browser extension. With it, one click on a TCGplayer order page prints the official packing slip **and** a matching 4×6 address label straight to your label printer, with no print dialog.

**Requirements:** macOS, Python 3.11+ ([python.org](https://www.python.org/downloads/macos/) recommended), a 4×6 label printer added in System Settings → Printers & Scanners, and a Chromium browser (Chrome, Edge, Brave, Arc, Vivaldi, Chromium or Helium).

## Install

```sh
git clone https://github.com/LLRHook/tcg-order-printer-helper.git
cd tcg-order-printer-helper
./install.sh
```

The setup wizard asks for:

1. **Label printer:** printers that support 4×6 media are marked.
2. **Return address.** Enter 2–4 lines. Setup lays out a sample label in memory
   before changing the configuration or registering a browser. If a line is too
   wide, shorten it or split it. Use printable Windows-1252 characters. A
   successful layout check leaves the printer idle until you request a print.
3. **Extension ID:** copy it from the extension's setup page (it opens when you install the extension).

It then registers the helper with every supported browser it finds and can print a test label. Restart the browser and click **Check connection** on the extension's setup page.

Re-run `./install.sh` any time to upgrade or change settings.

## Commands

```sh
H="$HOME/Library/Application Support/TCGOrderPrinter/runtime/bin/python -m tcg_order_printer_helper"
$H setup              # re-run the wizard
$H doctor             # check config, printer and browser registration
$H printers           # list printers
$H uninstall [--purge]  # unregister; --purge also deletes settings and history
```

## How it works

The extension captures the packing-slip PDF that TCGplayer's own **Print Default** export produces and passes the bytes to this helper over Chrome native messaging. The helper:

- checks the PDF is complete and contains exactly the order you clicked,
- reads the ship-to address from the slip and lays out a 4×6 label with your return address,
- sends slip + label to your printer as one CUPS job, and
- records each click by request ID so a retry never prints twice.

The helper uses pdfminer.six to read text by position and pypdf to copy the slip pages and draw the label. It checks that both libraries see the same pages in the same order. The label uses built-in Helvetica fonts, so addresses must fit the label and use Windows-1252 characters. If the helper refuses a slip, check the order and use TCGplayer’s **Print Default** to print it manually.

Each print request carries one order. The native message limit is 24 MiB and the decoded PDF limit is 16 MiB. All pages in the order must be present and in sequence.

## Privacy

Everything stays on your computer. The helper makes no network requests. Slips and labels are stored under `~/Library/Application Support/TCGOrderPrinter` with owner-only permissions and deleted after 7 days (`retention_days` in `config.json`).

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e .
cd tests && ../.venv/bin/python -m unittest
# Optional regression over real exports (never commit them: they contain buyer addresses)
TCG_SAMPLES=~/Downloads ../.venv/bin/python -m unittest
```

## License

MIT
