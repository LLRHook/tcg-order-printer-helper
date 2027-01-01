"""Review only generated slips. These tests never open a printer or seller account."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
from fixtures import slip, ORDER_A as FIRST, ORDER_B as SECOND
from tcg_order_printer_helper import core
from tcg_order_printer_helper.__main__ import main as invoke


def create(path, order, count):
    path.write_bytes(slip(((order, count),)))


class PlanTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / 'no-state'
        self.source = self.root / 'private-filename.pdf'
        create(self.source, FIRST, 2)

    def run_plan(self, *options):
        args = ['--state', str(self.state), 'plan', str(self.source), *map(str, options)]
        out, error = io.StringIO(), io.StringIO()
        with (
            patch.object(subprocess, 'Popen', side_effect=AssertionError('printer')),
            patch.object(core, 'connection', side_effect=AssertionError('database')),
            patch.object(core, 'load_config', side_effect=AssertionError('settings')),
            patch.object(core, 'build', side_effect=AssertionError('output')),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(error),
        ):
            status = invoke(args)
        self.assertFalse(self.state.exists())
        for private in (FIRST, SECOND, 'private-filename', 'Customer', 'Buyer', 'Example Street', 'Test Ave'):
            self.assertNotIn(private, out.getvalue() + error.getvalue())
        return status, out.getvalue(), error.getvalue()

    def test_no_output_except_counts(self):
        before = self.source.read_bytes()
        status, text, errors = self.run_plan()
        self.assertEqual((status, errors), (0, ''))
        self.assertEqual(json.loads(text), {
            'format': 'tcg-slip-plan/v1', 'slips': [2], 'interleaved': False,
            'inputPages': 2, 'outputPages': 3,
        })
        self.assertEqual(before, self.source.read_bytes())
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_distinguishes_interleaved_orders_from_page_ranges(self):
        other = self.root / 'other.pdf'
        create(other, SECOND, 1)
        a = PdfReader(io.BytesIO(self.source.read_bytes()))
        b = PdfReader(io.BytesIO(other.read_bytes()))
        for interleaved, pages in [
            (False, [a.pages[0], a.pages[1], b.pages[0]]),
            (True, [a.pages[0], b.pages[0], a.pages[1]]),
        ]:
            writer = PdfWriter()
            for page in pages:
                writer.add_page(page)
            writer.write(self.source)
            status, text, errors = self.run_plan()
            self.assertEqual((status, errors), (0, ''))
            result = json.loads(text)
            self.assertEqual(result['slips'], [2, 1])
            self.assertEqual(result['outputPages'], 5)
            self.assertEqual(result['interleaved'], interleaved)

    def test_only_new_json_files_can_be_saved(self):
        path = self.root / 'counts.json'
        self.assertEqual(self.run_plan('--save', path), (0, '', ''))
        self.assertEqual(json.loads(path.read_bytes())['slips'], [2])
        path.write_bytes(b'keep')
        self.assertEqual(self.run_plan('--save', path)[0], 1)
        self.assertEqual(path.read_bytes(), b'keep')
        self.assertEqual(self.run_plan('--save', self.source)[0], 1)
        self.assertTrue(self.source.read_bytes().startswith(b'%PDF'))

    def test_parser_refusal_leaves_no_counts_or_filenames(self):
        self.source.write_bytes(b'%PDF-1.4\nno complete pages')
        path = self.root / 'bad.json'
        status, out, err = self.run_plan('--save', path)
        self.assertEqual((status, out), (1, ''))
        self.assertIn('Cannot plan', err)
        self.assertFalse(path.exists())
        self.source.unlink()
        self.assertEqual(self.run_plan()[0], 1)

    def test_64_input_pages_can_mean_more_output_sheets(self):
        create(self.source, FIRST, 64)
        status, text, _ = self.run_plan()
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(text)['outputPages'], 65)

    def test_large_plan_does_not_split_an_order(self):
        create(self.source, FIRST, 65)
        status, text, _ = self.run_plan()
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(text)['slips'], [65])
