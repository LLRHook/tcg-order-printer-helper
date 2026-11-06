"""Setup and doctor operate only on disposable state and mocked CUPS."""
import contextlib, io, json, os, tempfile, unittest
from pathlib import Path
from unittest import mock
from tcg_order_printer_helper import core, native_host, wizard
from tcg_order_printer_helper.__main__ import main
import safe_cups

PRINTERS=[{'name':'Label','default':True,'label_4x6':True}]
ADDRESS=['Example Shop','1 Example St','Sampleville, VA 20000']


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state=Path(self.tmp.name)/'state'
        safe_cups.install_host(self.state)
        self.support=Path(self.tmp.name)/'support'
        self.chrome=self.support/'Google/Chrome'; self.chrome.mkdir(parents=True)
        stack=contextlib.ExitStack(); self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(wizard,'SUPPORT',self.support))
        stack.enter_context(mock.patch.object(core,'list_printers',return_value=PRINTERS))
        stack.enter_context(mock.patch.object(core,'printer_ready',return_value=True))
        self.submit=stack.enter_context(mock.patch.object(core,'submit',return_value='Label-7'))
        self.output=io.StringIO(); stack.enter_context(contextlib.redirect_stdout(self.output))

    def setup(self):
        return wizard.run(self.state,'Label',ADDRESS,interactive=False)

    def test_default_no_test_prompt_submits_nothing(self):
        with mock.patch('builtins.input',side_effect=['','']) as ask:
            wizard.run(self.state,'Label',ADDRESS)
        self.assertIn('[n]',ask.call_args.args[0])
        self.submit.assert_not_called()
        self.assertTrue(wizard.doctor(self.state))

    def test_doctor_requires_a_supported_browser(self):
        self.setup(); self.chrome.rename(self.support/'not-a-browser')
        self.assertFalse(wizard.doctor(self.state))
        self.assertIn('browser',self.output.getvalue().lower())
        self.assertIn('setup',self.output.getvalue().lower())

    def test_doctor_reports_a_missing_rust_host_with_an_install_fix(self):
        self.setup(); wizard.native_binary(self.state).unlink()
        self.assertFalse(wizard.doctor(self.state))
        self.assertIn('Run ./install.sh',self.output.getvalue())

    def test_doctor_validates_native_manifest_identity_and_shape(self):
        self.setup()
        manifest=next(iter(wizard.host_manifest_paths().values()))
        valid=json.loads(manifest.read_text())
        for value in ([],None,{**valid,'name':'another.host'},{**valid,'type':'other'},
                      {**valid,'allowed_origins':None},{**valid,'allowed_origins':{}},
                      {**valid,'allowed_origins':[]},{**valid,'path':'wrong'}):
            with self.subTest(value=value):
                manifest.write_text(json.dumps(value))
                self.assertFalse(wizard.doctor(self.state))
        self.assertIn('setup',self.output.getvalue().lower())

    def test_corrupt_config_reports_setup_without_traceback(self):
        self.state.mkdir(exist_ok=True)
        for text in ('{','[]','null','"private detail"'):
            with self.subTest(text=text):
                (self.state/'config.json').write_text(text)
                self.assertFalse(wizard.doctor(self.state))
        self.assertIn('setup',self.output.getvalue().lower())
        self.assertNotIn('private detail',self.output.getvalue())

    def test_disabled_printer_prevents_setup_registration(self):
        with mock.patch.object(core,'printer_ready',return_value=False):
            with self.assertRaisesRegex(SystemExit,'Printers & Scanners'):
                self.setup()
        self.assertFalse((self.state/'config.json').exists())
        self.assertFalse((self.chrome/'NativeMessagingHosts').exists())

    def test_missing_browser_discovery_does_not_overwrite_settings(self):
        self.setup(); before=(self.state/'config.json').read_bytes()
        self.chrome.rename(self.support/'not-a-browser')
        with self.assertRaisesRegex(SystemExit,'browser'):
            wizard.run(self.state,'Label',['Changed Shop','2 Example St'],interactive=False)
        self.assertEqual((self.state/'config.json').read_bytes(),before)

    def test_cli_setup_discovery_failure_is_actionable_without_traceback(self):
        with mock.patch.object(core,'list_printers',side_effect=core.SetupRequired('PRINTER_QUEUE_UNAVAILABLE')), \
             contextlib.redirect_stderr(self.output):
            self.assertEqual(main(['--state',str(self.state),'setup','--non-interactive']),1)
        self.assertIn('Printers & Scanners',self.output.getvalue())
        self.submit.assert_not_called()

    def test_cli_printer_discovery_failure_is_actionable_without_traceback(self):
        with mock.patch.object(core,'list_printers',side_effect=core.SetupRequired('PRINTER_QUEUE_UNAVAILABLE')), \
             contextlib.redirect_stderr(self.output):
            self.assertEqual(main(['printers']),1)
        self.assertIn('Printers & Scanners',self.output.getvalue())
        self.submit.assert_not_called()

    def test_launcher_quotes_interpreter_and_pins_the_state(self):
        import shlex
        interpreter="/tmp/example's $HOME `echo wrong`/python"
        with mock.patch.object(wizard.sys,'executable',interpreter):
            launcher=wizard.write_launcher(self.state)
        command=shlex.split(launcher.read_text().splitlines()[1])
        self.assertEqual(command,['exec',str(wizard.native_binary(self.state)),
                                  '--state',str(self.state),'--python',interpreter,'$@'])

    def test_setup_repairs_malformed_saved_fields(self):
        self.state.mkdir(exist_ok=True)
        (self.state/'config.json').write_text(json.dumps({'extension_ids':None,
            'return_address':42,'lp_options':'bad','retention_days':'bad'}))
        with mock.patch('builtins.input',side_effect=['Example Shop','1 Example St','','','']):
            wizard.run(self.state,'Label')
        conf=core.load_config(self.state)
        self.assertEqual(conf['return_address'],['Example Shop','1 Example St'])
        self.assertEqual(conf['extension_ids'],[wizard.DEV_EXTENSION_ID])
        self.assertEqual(conf['lp_options'],core.DEFAULT_LP_OPTIONS)
        self.assertEqual(conf['retention_days'],core.DEFAULT_RETENTION_DAYS)
        self.submit.assert_not_called()
