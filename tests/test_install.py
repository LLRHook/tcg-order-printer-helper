"""Execute the installer with a fake interpreter; never install into user HOME."""
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

REPO=Path(__file__).resolve().parents[1]
FAKE_PYTHON='''import json, os, pathlib, shutil, sys
args=sys.argv[1:]
with open(os.environ['INSTALL_CALLS'],'a') as stream: stream.write(json.dumps(args)+'\\n')
if args[:2]==['-m','venv']:
    target=pathlib.Path(args[-1])/'bin'/'python'
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(sys.argv[0],target)
elif args[:3]==['-m','pip','install'] and os.environ.get('FAIL_INSTALL'):
    sys.exit(1)
elif args==['--version']: print('Python 3.13 (mock)')
'''


class InstallerTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name)/'home'; self.home.mkdir()
        self.state=self.home/'Library/Application Support/TCGOrderPrinter'
        self.calls=Path(self.tmp.name)/'calls.jsonl'
        self.fake=Path(self.tmp.name)/'python'; self.fake.write_text('#!'+sys.executable+'\n'+FAKE_PYTHON); self.fake.chmod(0o700)
        # Override only uname so this shell harness can also run on CI hosts.
        tools=Path(self.tmp.name)/'tools'; tools.mkdir()
        (tools/'uname').write_text('#!/bin/sh\necho Darwin\n'); (tools/'uname').chmod(0o700)
        (tools/'cargo').write_text('#!/bin/sh\nif [ -n "$FAIL_CARGO" ]; then exit 1; fi\nmkdir -p "$CARGO_TARGET_DIR/release"\nprintf "#!/bin/sh\\necho tcg-order-printer-host 1.0.0\\n" > "$CARGO_TARGET_DIR/release/tcg-order-printer-host"\nchmod 700 "$CARGO_TARGET_DIR/release/tcg-order-printer-host"\n')
        (tools/'cargo').chmod(0o700)
        self.env={**os.environ,'HOME':str(self.home),'PYTHON':str(self.fake),
                  'INSTALL_CALLS':str(self.calls),'PATH':str(tools)+os.pathsep+os.environ['PATH'],
                  'CARGO_TARGET_DIR':str(Path(self.tmp.name)/'target')}
        self.env.pop('FAIL_INSTALL',None)
        self.env.pop('FAIL_CARGO',None)

    def install(self,*args):
        return subprocess.run(['/bin/bash',str(REPO/'install.sh'),*args],cwd=REPO,
                              env=self.env,capture_output=True,text=True,timeout=20)

    def recorded(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def test_first_install_passes_setup_arguments_and_never_clears_runtime(self):
        result=self.install('--non-interactive','--printer','Label')
        self.assertEqual(result.returncode,0,result.stderr)
        calls=self.recorded()
        self.assertIn(['-m','venv',str(self.state/'runtime')],calls)
        self.assertEqual(calls[-1],['-m','tcg_order_printer_helper','setup','--non-interactive','--printer','Label'])
        self.assertFalse(any('--clear' in call or '--upgrade' in call for call in calls))
        self.assertTrue((self.state/'bin/tcg-order-printer-host').is_file())

    def test_failed_upgrade_preserves_runtime_settings_and_history(self):
        self.assertEqual(self.install().returncode,0)
        marker=self.state/'runtime'/'keep-package'; marker.write_text('existing package')
        config=self.state/'config.json'; config.write_text('synthetic settings')
        ledger=self.state/'ledger.sqlite3'; ledger.write_bytes(b'synthetic history')
        self.calls.write_text(''); self.env['FAIL_INSTALL']='1'
        result=self.install()
        self.assertEqual(result.returncode,1)
        self.assertIn('Settings and print history were kept',result.stderr)
        self.assertEqual(marker.read_text(),'existing package')
        self.assertEqual(config.read_text(),'synthetic settings')
        self.assertEqual(ledger.read_bytes(),b'synthetic history')
        self.assertFalse(any(call[:2]==['-m','venv'] for call in self.recorded()))
        self.assertFalse(any('setup' in call for call in self.recorded()))

    def test_invalid_bootstrap_python_fails_before_creating_state(self):
        self.env['PYTHON']=str(self.home/'missing-python')
        result=self.install()
        self.assertEqual(result.returncode,1)
        self.assertIn('PYTHON must name a working Python 3.10+',result.stderr)
        self.assertFalse(self.state.exists())

    def test_broken_existing_runtime_is_preserved(self):
        runtime=self.state/'runtime'; runtime.mkdir(parents=True)
        marker=runtime/'keep-package'; marker.write_text('existing package')
        result=self.install()
        self.assertEqual(result.returncode,1)
        self.assertIn('runtime cannot start',result.stderr)
        self.assertEqual(marker.read_text(),'existing package')
        self.assertFalse(self.calls.exists())

    def test_failed_rust_build_leaves_the_existing_install_untouched(self):
        self.assertEqual(self.install().returncode,0)
        host=self.state/'bin/tcg-order-printer-host'; before=host.read_bytes()
        self.calls.write_text(''); self.env['FAIL_CARGO']='1'
        result=self.install()
        self.assertEqual(result.returncode,1)
        self.assertIn('Rust native host build failed',result.stderr)
        self.assertEqual(host.read_bytes(),before)
        self.assertEqual(self.recorded(),[['-c','import sys; sys.exit(sys.version_info < (3, 10))']])
