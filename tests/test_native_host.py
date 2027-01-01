import base64, hashlib, io, json, os, sqlite3, struct, tempfile, threading, unittest, uuid
from pathlib import Path
from unittest import mock
from pypdf import PdfReader
from tcg_order_printer_helper import core, native_host, wizard
from fixtures import draw_pdf, slip, ORDER_A, ORDER_B, ADDRESS

EXT='a'*32
ORIGIN=f'chrome-extension://{EXT}/'

def frames(*messages):
    out=b''
    for m in messages:
        raw=json.dumps(m).encode(); out+=struct.pack('=I',len(raw))+raw
    return io.BytesIO(out)

def replies(stream):
    data=stream.getvalue(); out=[]; i=0
    while i<len(data):
        n=struct.unpack('=I',data[i:i+4])[0]; out.append(json.loads(data[i+4:i+4+n])); i+=4+n
    return out

class HostTest(unittest.TestCase):
    def setUp(self):
        native_host.clear_caches()
        self.addCleanup(native_host.clear_caches)
        self.tmp=tempfile.TemporaryDirectory(); self.state=Path(self.tmp.name)
        core.save_config(self.state,{'printer':'Label','return_address':['My Shop','1 Main St','Townsville, VA 20000'],'extension_ids':[EXT]})
        patches=[mock.patch.object(core,'printer_ready',return_value=True),
                 mock.patch.object(core,'submit',return_value='Label-7'),
                 mock.patch.object(core,'job_status',return_value={'job-state':9,'job-media-sheets-completed':2})]
        self.mocks=[p.start() for p in patches]
        for p in patches: self.addCleanup(p.stop)
    def tearDown(self): self.tmp.cleanup()

    def serve(self,*messages,origin=ORIGIN):
        out=io.BytesIO(); code=native_host.serve(origin,frames(*messages),out,self.state)
        return code,replies(out)

    def print_message(self,data=None,order=ORDER_A,token=None):
        return {'command':'print','orderId':order,'requestId':token or str(uuid.uuid4()),
                'pdfBase64':base64.b64encode(data if data is not None else slip()).decode()}

    def test_unknown_origin_refused_without_reply(self):
        code,out=self.serve({'command':'ping'},origin='chrome-extension://'+'b'*32+'/')
        self.assertEqual((code,out),(2,[]))

    def test_ping_reports_printer(self):
        code,out=self.serve({'command':'ping'})
        self.assertEqual(code,0)
        self.assertEqual((out[0]['ok'],out[0]['printer']),(True,'Label'))

    def test_ping_before_setup(self):
        (self.state/'config.json').write_text(json.dumps({'extension_ids':[EXT]}))
        _,out=self.serve({'command':'ping'})
        self.assertEqual(out[0],{'ok':False,'error':'PRINTER_NOT_CONFIGURED'})

    def test_print_completes_and_replay_is_idempotent(self):
        message=self.print_message()
        _,out=self.serve(message,message)
        self.assertEqual((out[0]['state'],out[0]['job'],out[0]['pages']),('completed','Label-7',2))
        self.assertTrue(out[1]['reusedRequest'])
        self.assertEqual(self.mocks[1].call_count,1)

    def test_large_order_receipt_and_media_options(self):
        self.mocks[2].return_value={'job-state':9,'job-media-sheets-completed':121}
        msg=self.print_message(slip(((ORDER_A,120),)))
        _,(printed,replay)=self.serve(msg,msg)
        self.assertEqual(printed,{'ok':True,'state':'completed','orderId':ORDER_A,'pages':121,
                                  'job':'Label-7','requestId':msg['requestId'],'sheets':121})
        self.assertEqual(replay,{'ok':True,'state':'duplicate','orderId':ORDER_A,'pages':121,
                                 'job':'Label-7','requestId':msg['requestId'],'reusedRequest':True})
        self.mocks[1].assert_called_once()
        path,conf,_=self.mocks[1].call_args.args
        self.assertEqual(conf['lp_options'],['media=w288h432','orientation-requested=3','sides=one-sided'])
        pages=PdfReader(path).pages
        self.assertEqual(len(pages),121)
        self.assertIn('Page 120 of 120',pages[-2].extract_text())
        self.assertIn('Order '+ORDER_A,pages[-1].extract_text())

    def test_page_identity_mismatch_never_reaches_submission(self):
        with mock.patch.object(core,'_miner_page_id',return_value=None):
            _,out=self.serve(self.print_message())
        self.assertEqual(out,[{'ok':False,'error':'UNSUPPORTED_PACKING_SLIP'}])
        self.mocks[1].assert_not_called()
        self.assertFalse((self.state/'ledger.sqlite3').exists())

    def test_previous_layout_replays_but_fresh_click_rebuilds(self):
        message=self.print_message()
        self.mocks[1].side_effect=['Label-1','Label-2']
        with mock.patch.object(core,'LAYOUT_VERSION',1):
            _,(original,)=self.serve(message)
        native_host.clear_caches()
        with mock.patch.object(core,'build',wraps=core.build) as build:
            _,(replay,fresh)=self.serve(message,self.print_message())
        self.assertEqual((original['job'],replay['job'],fresh['job']),('Label-1','Label-1','Label-2'))
        self.assertTrue(replay['reusedRequest'])
        self.assertEqual(build.call_count,1)

    def test_order_mismatch_rejected(self):
        _,out=self.serve(self.print_message(order=ORDER_B))
        self.assertEqual(out[0]['error'],'PDF_ORDER_MISMATCH')
        self.mocks[1].assert_not_called()

    def test_non_pdf_and_truncated_rejected(self):
        _,out=self.serve(self.print_message(b'hello'),self.print_message(slip(truncate=True)))
        self.assertEqual([o['error'] for o in out],['INVALID_OR_INCOMPLETE_PDF']*2)

    def test_unresolved_prior_job_blocks_new_click(self):
        self.mocks[2].return_value={'job-state':5}
        # Skip the 18 s completion wait: the first poll is already past the deadline.
        with mock.patch.object(native_host.time,'monotonic',side_effect=[0,100,200,300]):
            _,out=self.serve(self.print_message(),self.print_message())
        self.assertEqual(out[0]['state'],'submitted')
        self.assertEqual(out[1]['error'],'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')

    def test_oversized_frame_closes_stream(self):
        out=io.BytesIO()
        code=native_host.serve(ORIGIN,io.BytesIO(struct.pack('=I',native_host.MAX_MESSAGE+1)),out,self.state)
        self.assertEqual((code,replies(out)[0]['error']),(1,'MESSAGE_TOO_LARGE'))

    def test_first_print_parses_once_and_replay_parses_zero_times(self):
        pdf_bytes=slip(((ORDER_A,10),),lines_per_page=10)
        msg=self.print_message(data=pdf_bytes)
        with mock.patch.object(core,'parse',wraps=core.parse) as parse_spy, \
             mock.patch.object(core,'build',wraps=core.build) as build_spy:
            _,out1=self.serve(msg)
            self.assertEqual((out1[0]['state'],out1[0]['pages']),('completed',11))
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(1,1))
            parse_spy.reset_mock(); build_spy.reset_mock()
            _,out2=self.serve(msg)
            self.assertEqual((out2[0]['state'],out2[0]['pages'],out2[0]['reusedRequest']),('duplicate',11,True))
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(0,0))

    def test_replay_error_boundaries_and_legacy_ledger(self):
        pdf_a=slip(((ORDER_A,2),))
        pdf_b=slip(((ORDER_B,1),))
        token=str(uuid.uuid4())
        _,out=self.serve(
            self.print_message(data=pdf_a,order=ORDER_A,token=token),
            self.print_message(data=pdf_b,order=ORDER_B,token=token),
            self.print_message(data=pdf_a,order=ORDER_B,token=token),
        )
        self.assertEqual(out[0]['state'],'completed')
        self.assertEqual(out[1]['error'],'REQUEST_ID_ORDER_MISMATCH')
        self.assertEqual(out[2]['error'],'PDF_ORDER_MISMATCH')

        # Replay of an unresolved request still requires queue check.
        core.update_job_state(self.state,'Label-7','uncertain')
        _,out_uncertain=self.serve(self.print_message(data=pdf_a,order=ORDER_A,token=token))
        self.assertEqual(out_uncertain[0]['error'],'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')

        # Legacy v1.0.0 7-column ledger row (pages=NULL) replays cleanly with accurate page count.
        legacy_state=Path(self.tmp.name)/'legacy'
        core.save_config(legacy_state,{'printer':'Label','return_address':['My Shop','1 Main St','Townsville, VA 20000'],'extension_ids':[EXT]})
        legacy_token=str(uuid.uuid4())
        sha_a=hashlib.sha256(pdf_a).hexdigest()
        db=sqlite3.connect(legacy_state/'ledger.sqlite3')
        db.execute('create table orders (id text primary key, state text, hash text, job text, output text)')
        db.execute('create table print_requests (request_id text primary key, order_id text, state text, hash text, job text, output text, created_at text)')
        db.execute('create table print_history (order_id text, job text, state text, hash text, output text, recorded_at text, primary key(order_id,job))')
        db.execute('insert into print_requests values (?,?,?,?,?,?,?)',(legacy_token,ORDER_A,'completed',sha_a,'Label-9','/tmp/o.pdf','2026-01-01T00:00:00'))
        db.commit(); db.close()
        with mock.patch.object(core,'parse',wraps=core.parse) as parse_spy:
            res=native_host.handle(self.print_message(data=pdf_a,order=ORDER_A,token=legacy_token),state=legacy_state)
        self.assertEqual((res['state'],res['pages'],res['job'],res['reusedRequest']),('duplicate',3,'Label-9',True))
        self.assertEqual(parse_spy.call_count,0)

    def test_reprint_reuses_cached_parse_and_verified_output_until_invalidated(self):
        pdf_bytes=slip(((ORDER_A,3),))
        self.mocks[1].side_effect=['Label-1','Label-2','Label-3','Label-4']
        submitted_paths=[]
        def capture_submit(path,conf,title):
            submitted_paths.append(Path(path))
            return f'Label-{len(submitted_paths)}'
        self.mocks[1].side_effect=capture_submit

        with mock.patch.object(core,'parse',wraps=core.parse) as parse_spy, \
             mock.patch.object(core,'build',wraps=core.build) as build_spy:
            _,out1=self.serve(self.print_message(data=pdf_bytes))
            self.assertEqual(out1[0]['state'],'completed')
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(1,1))
            first_bytes=submitted_paths[0].read_bytes()

            # Explicit reprint with new requestId reuses parse cache and verified label PDF.
            parse_spy.reset_mock(); build_spy.reset_mock()
            _,out2=self.serve(self.print_message(data=pdf_bytes))
            self.assertEqual(out2[0]['state'],'completed')
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(0,0))
            self.assertEqual(submitted_paths[1].read_bytes(),first_bytes)
            self.assertEqual(oct(os.stat(submitted_paths[1]).st_mode & 0o777),'0o600')

            # Changing return_address invalidates layout_hash and forces a fresh build.
            parse_spy.reset_mock(); build_spy.reset_mock()
            core.save_config(self.state,{'printer':'Label','return_address':['New Shop Name','99 Oak Rd','Austin, TX 78701'],'extension_ids':[EXT]})
            _,out3=self.serve(self.print_message(data=pdf_bytes))
            self.assertEqual(out3[0]['state'],'completed')
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(0,1))
            self.assertIn('New Shop Name',PdfReader(submitted_paths[2]).pages[-1].extract_text())

            # Tampering with prior output PDF fails integrity check and forces a fresh build.
            parse_spy.reset_mock(); build_spy.reset_mock()
            submitted_paths[2].write_bytes(b'corrupted')
            _,out4=self.serve(self.print_message(data=pdf_bytes))
            self.assertEqual(out4[0]['state'],'completed')
            self.assertEqual((parse_spy.call_count,build_spy.call_count),(0,1))
            self.assertIn('New Shop Name',PdfReader(submitted_paths[3]).pages[-1].extract_text())

    def test_parse_cache_is_bounded_and_respects_zero_retention(self):
        sample=[{'id':ORDER_A,'pages':[0],'pagination':[(1,1)],'address':['A','B','C, IL 62701']}]
        for i in range(native_host.MAX_PARSE_CACHE+10):
            native_host._put_cached_groups(f'{i:064x}',sample,7)
        self.assertEqual(len(native_host._PARSE_CACHE),native_host.MAX_PARSE_CACHE)
        self.assertIsNone(native_host._get_cached_groups(f'{0:064x}',7))
        self.assertIsNotNone(native_host._get_cached_groups(f'{native_host.MAX_PARSE_CACHE+9:064x}',7))
        self.assertIsNone(native_host._get_cached_groups(f'{native_host.MAX_PARSE_CACHE+9:064x}',0))
        self.assertEqual(len(native_host._PARSE_CACHE),0)

    def test_prune_is_throttled_within_burst(self):
        self.mocks[1].side_effect=[f'Label-{i}' for i in range(5)]
        with mock.patch.object(core,'prune',wraps=core.prune) as prune_spy:
            _,out=self.serve(*(self.print_message() for _ in range(5)))
        self.assertEqual(len(out),5)
        self.assertTrue(all(o['ok'] for o in out))
        self.assertEqual(prune_spy.call_count,1)

    def test_inflight_same_request_waits_for_lock_and_returns_submitted(self):
        token=str(uuid.uuid4())
        msg=self.print_message(token=token)
        submitting=threading.Event()
        replay_started=threading.Event()
        replay_read=threading.Event()
        results=[]
        locking=core.locked

        def observed_lock(state):
            if threading.current_thread() is not original:
                replay_started.set()
            return locking(state)

        def slow_submit(path,conf,title):
            submitting.set()
            if not replay_started.wait(5):
                raise RuntimeError("Replay did not reach the process lock")
            return 'Label-99'

        def finish_after_replay(job):
            # Completion can otherwise win the next lock on some platforms.
            # Exercise submitted and completed replays in a deliberate order.
            if not replay_read.wait(5):
                raise RuntimeError("Replay did not read the submitted job")
            return {'job-state':9, 'job-media-sheets-completed':2}

        self.mocks[1].side_effect=slow_submit
        self.mocks[2].side_effect=finish_after_replay
        original=threading.Thread(target=lambda: results.append(native_host.handle(msg,state=self.state)))
        with mock.patch.object(core,'locked',side_effect=observed_lock):
            original.start()
            try:
                self.assertTrue(submitting.wait(5))
                replay=native_host.handle(msg,state=self.state)
            finally:
                replay_read.set()
                original.join(5)
        self.assertFalse(original.is_alive())
        self.assertEqual(results[0]['state'],'completed')
        self.assertEqual((replay['ok'],replay['state'],replay['job'],replay['reusedRequest']),(True,'submitted','Label-99',True))
        completed=native_host.handle(msg,state=self.state)
        self.assertEqual((completed['state'],completed['job'],completed['reusedRequest']),('duplicate','Label-99',True))
        self.assertEqual(self.mocks[1].call_count,1)

    def test_tampered_stored_input_on_disk_is_rejected_not_printed_with_cached_label(self):
        pdf_a=slip(((ORDER_A,1),))
        pdf_b=slip(((ORDER_B,1),))
        _,out1=self.serve(self.print_message(data=pdf_a,order=ORDER_A))
        self.assertEqual(out1[0]['state'],'completed')
        stored=next((self.state/'inputs').glob('*.pdf'))
        stored.write_bytes(pdf_b)
        for p in (self.state/'labels').glob('*.pdf'): p.unlink()
        _,out2=self.serve(self.print_message(data=pdf_a,order=ORDER_A))
        self.assertEqual(out2[0]['error'],'PDF_ORDER_MISMATCH')
        self.assertEqual(self.mocks[1].call_count,1)

    def test_host_enforces_visual_order_and_complete_page_count(self):
        hdr=[(36,46,'Ship To:')]+[(36,62+12*i,a) for i,a in enumerate(ADDRESS)]
        wrong_draw=draw_pdf([hdr+[(36,155,'Order Number:'),(300,400,ORDER_B),(110,155,ORDER_A),(516,755,'Page 1 of 1')]])
        split_12=draw_pdf([hdr+[(36,155,f'Order Number: {ORDER_A}'),(36,755,f'Order Number: {ORDER_A}'),(500,755,'Page 1 of 1'),(551.2,755,'2')]])
        _,out=self.serve(
            self.print_message(data=wrong_draw,order=ORDER_B),
            self.print_message(data=wrong_draw,order=ORDER_A),
            self.print_message(data=split_12,order=ORDER_A),
        )
        self.assertEqual(out[0]['error'],'PDF_ORDER_MISMATCH')
        self.assertEqual(out[1]['state'],'completed')
        self.assertEqual(out[2]['error'],'UNSUPPORTED_PACKING_SLIP')
        self.assertEqual(self.mocks[1].call_count,1)

class WizardTest(unittest.TestCase):
    def test_sample_uses_the_same_direct_label(self):
        def inspect_pdf(path,conf,title):
            pages=PdfReader(path).pages
            self.assertEqual(len(pages),1)
            self.assertEqual(tuple(pages[0].mediabox),(0,0,288,432))
            self.assertIn('Test Recipient',pages[0].extract_text())
            self.assertIn('Order TEST0000-000000-00000',pages[0].extract_text())
            return 'Mock-1'
        with mock.patch.object(core,'submit',side_effect=inspect_pdf) as submit:
            self.assertEqual(wizard.test_print({'return_address':['Shop','1 Main St']}),'Mock-1')
        submit.assert_called_once()

    def test_non_interactive_setup_registers_installed_browsers(self):
        with tempfile.TemporaryDirectory() as tmp:
            support=Path(tmp)/'support'; (support/'Google/Chrome').mkdir(parents=True)
            state=Path(tmp)/'state'
            with mock.patch.object(wizard,'SUPPORT',support), \
                 mock.patch.object(core,'list_printers',return_value=[{'name':'Label','default':False,'label_4x6':True}]), \
                 mock.patch('builtins.print'):
                wizard.run(state,'Label',['Shop','1 Main St'],[EXT],interactive=False)
            manifest=json.loads((support/'Google/Chrome/NativeMessagingHosts'/f'{native_host.HOST_NAME}.json').read_text())
            self.assertEqual(manifest['path'],str(state/'bin'/'native-host'))
            self.assertEqual(set(manifest['allowed_origins']),{ORIGIN,f'chrome-extension://{wizard.DEV_EXTENSION_ID}/'})
            self.assertFalse((support/'Microsoft Edge').exists())
            self.assertTrue(native_host.origin_allowed(ORIGIN,state))

if __name__=='__main__': unittest.main()
