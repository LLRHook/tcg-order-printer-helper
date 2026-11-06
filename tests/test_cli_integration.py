"""Actual CLI/launcher processes and native frames, isolated from user services."""
import base64, json, os, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path
from fixtures import slip, ORDER_A, ORDER_B
from tcg_order_printer_helper import native_host, wizard
import safe_cups
import test_native_host as framing

REPO=Path(__file__).resolve().parents[1]


class CliIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        # Exercise spaces, quotes and shell expansions in the actual launcher.
        self.home=Path(self.tmp.name)/"example's $HOME `echo wrong`"
        self.shim=Path(self.tmp.name)/'shim'
        safe_cups.prepare(self.home,self.shim)
        self.state=self.home/'Library/Application Support/TCGOrderPrinter'
        safe_cups.install_host(self.state)
        self.cups_log=Path(self.tmp.name)/'cups.jsonl'
        self.env={**os.environ,'HOME':str(self.home),'TCG_TEST_CUPS_LOG':str(self.cups_log),
                  'PYTHONPATH':os.pathsep.join([str(self.shim),str(REPO/'src')])}
        self.env.pop('TCG_SAMPLES',None)
        self.env.pop('TCG_TEST_QUEUE_MODE',None)

    def cli(self,*args,input=''):
        return subprocess.run([sys.executable,'-m','tcg_order_printer_helper',*args],
                              cwd=REPO,env=self.env,input=input,capture_output=True,text=True,timeout=20)

    def setup(self):
        result=self.cli('setup','--non-interactive','--printer','Label',
                        '--return-address','Example Shop','--return-address','1 Example St',
                        '--extension-id',framing.EXT)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn('Traceback',result.stderr)

    def native(self,*messages):
        launcher=self.state/'bin/native-host'
        result=subprocess.run([str(launcher),framing.ORIGIN],cwd=REPO,env=self.env,
                              input=framing.frames(*messages).getvalue(),capture_output=True,timeout=20)
        self.assertEqual(result.returncode,0,result.stderr.decode())
        import io
        return framing.replies(io.BytesIO(result.stdout)),result.stderr.decode()

    def message(self,data=None,order=ORDER_A,token=None):
        return {'command':'print','orderId':order,'requestId':token or str(uuid.uuid4()),
                'pdfBase64':base64.b64encode(slip() if data is None else data).decode()}

    def submissions(self):
        return [args for args in map(json.loads,self.cups_log.read_text().splitlines()) if args[0]=='/usr/bin/lp']

    def test_clean_setup_doctor_ping_and_default_no_print(self):
        # Wizard input: default printer, 2 address lines, finish, default dev ID,
        # and the default-no test-label prompt.
        result=self.cli('setup',input='\nExample Shop\n1 Example St\n\n\n\n')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('Print a test label now? (y/n) [n]',result.stdout)
        doctor=self.cli('doctor')
        self.assertEqual(doctor.returncode,0,doctor.stdout+doctor.stderr)
        launcher=self.state/'bin/native-host'
        result=subprocess.run([str(launcher),f'chrome-extension://{wizard.DEV_EXTENSION_ID}/'],
                              cwd=REPO,env=self.env,input=framing.frames({'command':'ping'}).getvalue(),
                              capture_output=True,timeout=20)
        import io
        reply=framing.replies(io.BytesIO(result.stdout))[0]
        self.assertEqual((reply['ok'],reply['protocolVersion'],native_host.HOST_NAME),
                         (True,2,'io.github.llrhook.tcg_order_printer'))
        self.assertEqual(reply['nativeHost'],'rust')
        self.assertEqual(self.submissions(),[])

    def test_framed_identity_refusals_and_exact_replay_submit_only_once(self):
        self.setup()
        first=self.message()
        changed=self.message(slip(address=['Synthetic Recipient','99 Example Ave','Sampleville, VA 20000']),token=first['requestId'])
        other=self.message(slip(((ORDER_B,1),)),order=ORDER_B,token=first['requestId'])
        replies,errors=self.native(first,first,changed,other,
                                   self.message(order=ORDER_B),self.message(b'not a PDF'))
        self.assertEqual(replies[0]['state'],'completed')
        self.assertTrue(replies[1]['reusedRequest'])
        self.assertEqual([reply['error'] for reply in replies[2:]],
                         ['REQUEST_ID_PDF_MISMATCH','REQUEST_ID_ORDER_MISMATCH',
                          'PDF_ORDER_MISMATCH','INVALID_OR_INCOMPLETE_PDF'])
        self.assertEqual(len(self.submissions()),1)
        self.assertNotIn('Synthetic Recipient',json.dumps(replies)+errors)
        self.assertNotIn(str(self.home),json.dumps(replies)+errors)

    def test_framed_uncertain_failure_blocks_replay_and_new_click(self):
        self.setup(); self.env['TCG_TEST_QUEUE_MODE']='uncertain'
        first=self.message()
        replies,errors=self.native(first,first,self.message())
        self.assertEqual(replies,[{'ok':False,'error':'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK'}]*3)
        self.assertEqual(len(self.submissions()),1)
        self.assertNotIn('synthetic private detail',json.dumps(replies)+errors)

    def test_queue_failure_has_actionable_doctor_and_native_code(self):
        self.setup(); self.env['TCG_TEST_QUEUE_MODE']='down'
        result=self.cli('doctor')
        self.assertEqual(result.returncode,1)
        self.assertIn('Printers & Scanners',result.stdout)
        replies,errors=self.native({'command':'ping'},self.message())
        self.assertEqual(replies,[{'ok':False,'error':'PRINTER_QUEUE_UNAVAILABLE'}]*2)
        self.assertNotIn('synthetic private detail',json.dumps(replies)+errors)
        self.assertEqual(self.submissions(),[])
