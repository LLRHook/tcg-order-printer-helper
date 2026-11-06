"""Parity at the external framed protocol, plus real Rust/worker boundaries."""
import base64, io, json, os, struct, subprocess, sys, tempfile, unittest, uuid
from pathlib import Path
from fixtures import slip, ORDER_A, ORDER_B
import safe_cups
import test_native_host as framing

REPO=Path(__file__).resolve().parents[1]
CONF={'printer':'Label','return_address':['Example Shop','1 Example St'],'extension_ids':[framing.EXT]}


class RustHostTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.home=self.root/'home'; self.shim=self.root/'shim'
        safe_cups.prepare(self.home,self.shim)
        self.rust=self.root/'rust'; self.legacy=self.root/'legacy'
        for state in (self.rust,self.legacy):
            state.mkdir(); (state/'config.json').write_text(json.dumps(CONF))
        self.binary=safe_cups.install_host(self.rust)
        self.env={**os.environ,'HOME':str(self.home),'TCG_TEST_CUPS_LOG':str(self.root/'cups.jsonl'),
                  'PYTHONPATH':os.pathsep.join([str(self.shim),str(REPO/'src')])}
        self.env.pop('TCG_SAMPLES',None); self.env.pop('TCG_TEST_QUEUE_MODE',None)

    def message(self,data=None,order=ORDER_A,token=None):
        return {'command':'print','orderId':order,'requestId':token or str(uuid.uuid4()),
                'pdfBase64':base64.b64encode(slip() if data is None else data).decode()}

    def run_host(self,data,origin=framing.ORIGIN,legacy=False,python=None):
        if legacy:
            command=[sys.executable,'-c',
                     'import sys; from pathlib import Path; from tcg_order_printer_helper.native_host import serve; sys.exit(serve(sys.argv[1],state=Path(sys.argv[2])))',
                     origin,str(self.legacy)]
        else:
            command=[str(self.binary),'--state',str(self.rust),'--python',python or sys.executable,origin]
        result=subprocess.run(command,cwd=REPO,env=self.env,input=data,capture_output=True,timeout=25)
        replies=framing.replies(io.BytesIO(result.stdout))
        return result,replies

    def parity(self,data,origin=framing.ORIGIN):
        reference,expected=self.run_host(data,origin,legacy=True)
        result,actual=self.run_host(data,origin)
        normalized=[{k:v for k,v in reply.items() if k!='nativeHost'} for reply in actual]
        self.assertEqual((result.returncode,normalized),(reference.returncode,expected))
        self.assertNotIn(str(self.root).encode(),result.stderr)
        return result,actual

    def test_invalid_message_and_request_corpus_matches_python(self):
        valid=self.message()
        messages=[None,[],42,'text',{}, {'command':'other'},
                  *({**valid,'orderId':oid} for oid in ('',ORDER_A+'X',ORDER_A.lower(),False,None,123)),
                  *({**valid,'requestId':token} for token in ('-'*36,'a'*36,None,123)),
                  *({**valid,'pdfBase64':value} for value in (None,123,[],False,'bad','%%%=',base64.b64encode(b'not a PDF').decode()))]
        self.parity(framing.frames(*messages,{'command':'ping'}).getvalue())

    def test_valid_print_replay_and_identity_mismatches_match_python(self):
        first=self.message(token='ABCDEFAB-1234-4ABC-8ABC-ABCDEF123456')
        changed=self.message(slip(address=['Synthetic Recipient','99 Example Ave','Sampleville, VA 20000']),token=first['requestId'])
        other=self.message(slip(((ORDER_B,1),)),order=ORDER_B,token=first['requestId'])
        _,out=self.parity(framing.frames(first,first,changed,other,self.message(order=ORDER_B)).getvalue())
        self.assertTrue(out[1]['reusedRequest'])
        self.assertEqual([r['error'] for r in out[2:]],
                         ['REQUEST_ID_PDF_MISMATCH','REQUEST_ID_ORDER_MISMATCH','PDF_ORDER_MISMATCH'])

    def test_invalid_json_utf8_and_truncated_frames_match_python(self):
        ping=framing.frames({'command':'ping'}).getvalue()
        for raw in (b'{',b'\xff',b'null',b'[]'):
            with self.subTest(raw=raw):
                self.parity(struct.pack('=I',len(raw))+raw+ping)
        for data in (ping[:1],ping[:2],ping[:3],ping[:4],ping[:-1],
                     struct.pack('=I',0),struct.pack('=I',24*1024*1024+1)):
            with self.subTest(size=len(data),header=data[:4]): self.parity(data)

    def test_origins_and_malformed_config_fail_closed(self):
        ping=framing.frames({'command':'ping'}).getvalue()
        for origin in ('https://example.invalid/',framing.ORIGIN+'extra','chrome-extension://'+'b'*32+'/',framing.ORIGIN[:-1]):
            with self.subTest(origin=origin): self.parity(ping,origin)
        for conf in ([],None,{'extension_ids':None},{'extension_ids':framing.EXT},{}):
            with self.subTest(conf=conf):
                for state in (self.rust,self.legacy): (state/'config.json').write_text(json.dumps(conf))
                result,out=self.parity(ping)
                self.assertEqual((result.returncode,out),(2,[]))

    def test_actionable_config_faults_match_python(self):
        for changes in ({'printer':None},{'return_address':[]},{'lp_options':'bad'},
                        {'retention_days':False},{'retention_days':-1},{'retention_days':7.0}):
            with self.subTest(changes=changes):
                for state in (self.rust,self.legacy): (state/'config.json').write_text(json.dumps({**CONF,**changes}))
                self.parity(framing.frames({'command':'ping'},self.message()).getvalue())

    def test_native_host_starts_only_one_persistent_processor(self):
        calls=self.root/'launches'
        script=self.root/'python-wrapper'
        script.write_text('#!'+sys.executable+'\nimport os,sys\n'
                          +f'with open({str(calls)!r},"a") as out: out.write("start\\n")\n'
                          +f'os.execv({sys.executable!r},[{sys.executable!r},*sys.argv[1:]])\n')
        script.chmod(0o700)
        result,out=self.run_host(framing.frames(*[{'command':'ping'}]*4).getvalue(),python=str(script))
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(len(out),4)
        self.assertTrue(all(r.get('nativeHost')=='rust' for r in out))
        self.assertEqual(calls.read_text(),'start\n')

    def test_failed_processor_start_returns_only_a_stable_error(self):
        result,out=self.run_host(framing.frames({'command':'ping'}).getvalue(),python=str(self.root/'missing-private-path'))
        self.assertEqual((result.returncode,out),(1,[{'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}]))
        self.assertEqual(result.stderr,b'')

    def test_processor_crash_after_submission_cannot_reprint_on_reconnect(self):
        message=self.message()
        self.env['TCG_TEST_QUEUE_MODE']='crash-after-submit'
        result,out=self.run_host(framing.frames(message).getvalue())
        self.assertEqual((result.returncode,out),(1,[{'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}]))
        self.env.pop('TCG_TEST_QUEUE_MODE')
        result,out=self.run_host(framing.frames(message,self.message()).getvalue())
        self.assertEqual((result.returncode,out),(0,[{'ok':False,'error':'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK'}]*2))
        calls=[args for args in map(json.loads,(self.root/'cups.jsonl').read_text().splitlines()) if args[0]=='/usr/bin/lp']
        self.assertEqual(len(calls),1)

    def test_mismatched_processor_success_cannot_reach_the_browser(self):
        script=self.root/'wrong-worker'
        script.write_text('#!'+sys.executable+'\nimport json,struct,sys\n'
                          'n=struct.unpack("=I",sys.stdin.buffer.read(4))[0]; sys.stdin.buffer.read(n)\n'
                          'reply={"ok":True,"state":"completed","orderId":"ZZZZ9999-XX0000-12345",'
                          '"requestId":"wrong","job":"Label-7","pages":2,"address":"synthetic private detail"}\n'
                          'raw=json.dumps(reply).encode(); sys.stdout.buffer.write(struct.pack("=I",len(raw))+raw); sys.stdout.buffer.flush()\n')
        script.chmod(0o700)
        result,out=self.run_host(framing.frames(self.message()).getvalue(),python=str(script))
        self.assertEqual((result.returncode,out),(1,[{'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}]))
        self.assertNotIn('synthetic private detail',json.dumps(out)+result.stderr.decode())

    def forged_worker(self,patch,ping=False):
        script=self.root/'malformed-worker'
        script.write_text('#!'+sys.executable+'\nimport json,struct,sys\n'
                          'n=struct.unpack("=I",sys.stdin.buffer.read(4))[0]; message=json.loads(sys.stdin.buffer.read(n))\n'
                          +('reply={"ok":True,"state":"ready","protocolVersion":2,"printer":"Label"}\n' if ping else
                            'reply={"ok":True,"state":"completed","orderId":message["orderId"],"requestId":message["requestId"],"job":"Label-7","pages":2}\n')
                          +f'reply.update({patch!r})\n'
                          'raw=json.dumps(reply).encode(); sys.stdout.buffer.write(struct.pack("=I",len(raw))+raw); sys.stdout.buffer.flush()\n')
        script.chmod(0o700)
        message={'command':'ping'} if ping else self.message()
        return self.run_host(framing.frames(message).getvalue(),python=str(script))

    def test_malformed_success_metadata_and_uncertainty_fail_closed(self):
        for patch in ({'error':'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK'},
                      {'error':None},{'sheets':{'privatePath':'/synthetic/private/slip.pdf'}},
                      {'reusedRequest':{'retrySafe':True}}):
            with self.subTest(patch=patch):
                result,out=self.forged_worker(patch)
                self.assertEqual((result.returncode,out),(1,[{'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}]))
                self.assertNotIn('/synthetic/private',json.dumps(out)+result.stderr.decode())

    def test_malformed_ping_metadata_cannot_leak_through_native_reply(self):
        for patch in ({'helperVersion':{'privatePath':'/synthetic/private/runtime'}},
                      {'clickIdempotency':[]},{'printer':'/synthetic/private/printer'}):
            with self.subTest(patch=patch):
                result,out=self.forged_worker(patch,ping=True)
                self.assertEqual((result.returncode,out),(1,[{'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}]))
                self.assertNotIn('/synthetic/private',json.dumps(out)+result.stderr.decode())
