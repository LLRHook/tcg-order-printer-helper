"""Run setup with a fictional address, a temporary folder and no devices."""
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from tcg_order_printer_helper import core, wizard


class LabelSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        printers = [{'name': 'Example', 'label_4x6': True}]
        self.enter_mock(core, 'list_printers', return_value=printers)
        self.register = self.enter_mock(wizard, 'register', return_value=['Example'])
        self.submit = self.enter_mock(core, 'submit', side_effect=AssertionError('unexpected print'))

    def enter_mock(self, obj, name, **settings):
        mock = patch.object(obj, name, **settings)
        self.addCleanup(mock.stop)
        return mock.start()

    def setup_for(self, lines):
        with redirect_stdout(StringIO()):
            return wizard.run(self.root, printer='Example', return_address=lines, interactive=False)

    def test_bad_return_address_preserves_previous_config_and_skips_registration(self):
        config = self.root / 'config.json'
        before = b'{"printer":"Previous","return_address":["Shop","Street"]}'
        config.write_bytes(before)
        for lines in [['W' * 50, 'Street'], ['Shop', '東京'], ['Only one']]:
            with self.subTest(lines=lines):
                with self.assertRaisesRegex(SystemExit, 'Check your return address'):
                    self.setup_for(lines)
                self.assertEqual(config.read_bytes(), before)
                self.register.assert_not_called()
                self.submit.assert_not_called()

    def test_fitting_address_is_saved_without_printing(self):
        lines = ['Example Café', '123 Example St', 'Springfield, IL 62701']
        conf = self.setup_for(lines)
        self.assertEqual(core.load_config(self.root)['return_address'], lines)
        self.assertEqual(len(wizard.sample_label(conf).pages), 1)
        self.register.assert_called_once_with(self.root, conf['extension_ids'])
        self.submit.assert_not_called()
