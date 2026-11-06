"""Order identity and failure responses through the real framed host handler."""
import base64, contextlib, io, json, subprocess, tempfile, unittest, uuid
from pathlib import Path
from unittest import mock
from tcg_order_printer_helper import core, native_host
from fixtures import slip, ORDER_A, ORDER_B
import test_native_host as framing


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.state=Path(self.tmp.name)
        core.save_config(self.state,{'printer':'Label','return_address':['Example Shop','1 Example St'],
                                    'extension_ids':[framing.EXT]})
        stack=contextlib.ExitStack(); self.addCleanup(stack.close)
        self.ready=stack.enter_context(mock.patch.object(core,'printer_ready',return_value=True))
        self.submit=stack.enter_context(mock.patch.object(core,'submit',return_value='Label-7'))
        self.status=stack.enter_context(mock.patch.object(core,'job_status',return_value={'job-state':9}))

    def message(self,data=None,order=ORDER_A,token=None):
        return {'command':'print','orderId':order,'requestId':token or str(uuid.uuid4()),
                'pdfBase64':base64.b64encode(slip() if data is None else data).decode()}

    def serve(self,*messages):
        out=io.BytesIO(); errors=io.StringIO()
        with mock.patch('sys.stderr',errors):
            code=native_host.serve(framing.ORIGIN,framing.frames(*messages),out,self.state)
        self.assertEqual(code,0)
        return framing.replies(out),errors.getvalue()

    def test_request_id_cannot_be_reused_with_a_changed_slip_for_the_same_order(self):
        first=self.message()
        changed=self.message(slip(address=['Synthetic Recipient','99 Example Ave','Sampleville, VA 20000']),
                             token=first['requestId'])
        out,_=self.serve(first,changed)
        self.assertTrue(out[0]['ok'])
        self.assertEqual(out[1],{'ok':False,'error':'REQUEST_ID_PDF_MISMATCH'})
        self.submit.assert_called_once()
        with core.connection(self.state) as db:
            self.assertEqual(db.execute('select count(*) from print_requests').fetchone()[0],1)

    def test_request_id_cannot_be_reused_for_another_order(self):
        first=self.message()
        changed=self.message(slip(((ORDER_B,1),)),order=ORDER_B,token=first['requestId'])
        out,_=self.serve(first,changed)
        self.assertEqual(out[1],{'ok':False,'error':'REQUEST_ID_ORDER_MISMATCH'})
        self.submit.assert_called_once()

    def test_request_uuid_case_is_normalized_for_replay(self):
        first=self.message(token='ABCDEFAB-1234-4ABC-8ABC-ABCDEF123456')
        out,_=self.serve(first,{**first,'requestId':first['requestId'].lower()})
        self.assertEqual(out[0]['requestId'],first['requestId'].lower())
        self.assertTrue(out[1]['reusedRequest'])
        self.submit.assert_called_once()

    def test_new_explicit_click_can_print_after_the_previous_job_completes(self):
        self.submit.side_effect=['Label-7','Label-8']
        out,_=self.serve(self.message(),self.message())
        self.assertEqual([reply['state'] for reply in out],['completed','completed'])
        self.assertEqual([reply['job'] for reply in out],['Label-7','Label-8'])
        self.assertEqual(self.submit.call_count,2)

    def test_cancelled_or_aborted_job_keeps_its_code_and_blocks_reprints(self):
        for jobstate in (7,8):
            with self.subTest(jobstate=jobstate):
                # Each order has its own isolated guard history.
                order=ORDER_A if jobstate==7 else ORDER_B
                first=self.message(slip(((order,1),)),order=order)
                self.status.return_value={'job-state':jobstate}
                out,_=self.serve(first,first,self.message(slip(((order,1),)),order=order))
                self.assertEqual([reply['error'] for reply in out],
                                 ['PRINTER_JOB_CANCELLED_OR_ABORTED','PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK',
                                  'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK'])
        self.assertEqual(self.submit.call_count,2)

    def test_setup_fault_during_process_keeps_the_actionable_code(self):
        with mock.patch.object(core,'process',side_effect=core.SetupRequired('RETURN_ADDRESS_NOT_CONFIGURED')):
            out,errors=self.serve(self.message())
        self.assertEqual(out,[{'ok':False,'error':'RETURN_ADDRESS_NOT_CONFIGURED'}])
        self.assertNotIn('Native print helper error',errors)
        self.submit.assert_not_called()

    def test_unavailable_queue_refuses_print_before_output_or_intent(self):
        self.ready.return_value=False
        out,_=self.serve(self.message())
        self.assertEqual(out,[{'ok':False,'error':'PRINTER_QUEUE_UNAVAILABLE'}])
        self.submit.assert_not_called()
        self.assertFalse((self.state/'labels').exists())
        with core.connection(self.state) as db:
            self.assertEqual(db.execute('select count(*) from print_requests').fetchone()[0],0)

    def test_uncertain_submission_exposes_queue_check_and_blocks_every_retry(self):
        # A timeout does not prove whether CUPS accepted the job. Neither the
        # original UUID nor a fresh click may submit again until reconciled.
        self.submit.side_effect=subprocess.TimeoutExpired('/usr/bin/lp',45,stderr='private detail')
        first=self.message()
        out,errors=self.serve(first,first,self.message())
        self.assertEqual(out,[{'ok':False,'error':'PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK'}]*3)
        self.submit.assert_called_once()
        self.assertNotIn('private detail',json.dumps(out)+errors)
        with core.connection(self.state) as db:
            self.assertEqual(db.execute('select state from print_requests').fetchall(),[('uncertain',)])

    def test_unprintable_address_has_a_specific_refusal_and_no_intent(self):
        data=slip(address=['Synthetic Recipient','X'*150,'Sampleville, VA 20000'],address_font_size=2)
        out,_=self.serve(self.message(data))
        self.assertEqual(out,[{'ok':False,'error':'UNSUPPORTED_PACKING_SLIP'}])
        self.submit.assert_not_called()
        with core.connection(self.state) as db:
            self.assertEqual(db.execute('select count(*) from print_requests').fetchone()[0],0)

    def test_invalid_config_values_get_setup_required_without_private_details(self):
        valid=json.loads((self.state/'config.json').read_text())
        for updates in ({'retention_days':'private detail'},{'retention_days':False},
                        {'retention_days':-1},{'lp_options':'private detail'},
                        {'lp_options':[None]}):
            with self.subTest(updates=updates):
                (self.state/'config.json').write_text(json.dumps({**valid,**updates}))
                out,errors=self.serve({'command':'ping'})
                self.assertEqual(out,[{'ok':False,'error':'SETUP_REQUIRED'}])
                self.assertNotIn('private detail',json.dumps(out)+errors)
        self.submit.assert_not_called()

    def test_malformed_config_cannot_crash_origin_authorization(self):
        for conf in ([],None,42,{'extension_ids':None},
                     {'extension_ids':framing.EXT},{'extension_ids':{'id':framing.EXT}}):
            with self.subTest(conf=conf):
                (self.state/'config.json').write_text(json.dumps(conf))
                out=io.BytesIO()
                self.assertEqual(native_host.serve(framing.ORIGIN,framing.frames({'command':'ping'}),out,self.state),2)
                self.assertEqual(out.getvalue(),b'')
        self.submit.assert_not_called()


class CupsProbeTest(unittest.TestCase):
    def test_printer_probe_failures_are_unavailable(self):
        for error in (FileNotFoundError('private path'),subprocess.TimeoutExpired('lpstat',10)):
            with self.subTest(error=type(error).__name__), \
                 mock.patch.object(core.subprocess,'run',side_effect=error):
                self.assertFalse(core.printer_ready('Label'))

    def test_disabled_queue_is_not_ready(self):
        result=subprocess.CompletedProcess([],0,'printer Label disabled since now - paused\n','')
        with mock.patch.object(core.subprocess,'run',return_value=result):
            self.assertFalse(core.printer_ready('Label'))

    def test_discovery_failure_is_not_an_empty_printer_list(self):
        for result in (subprocess.CompletedProcess([],1,'','private CUPS detail'),
                       subprocess.TimeoutExpired('lpstat',10),FileNotFoundError('private path')):
            with self.subTest(result=type(result).__name__):
                kwargs={'side_effect':result} if isinstance(result,Exception) else {'return_value':result}
                with mock.patch.object(core.subprocess,'run',**kwargs):
                    with self.assertRaisesRegex(core.SetupRequired,'PRINTER_QUEUE_UNAVAILABLE'):
                        core.list_printers()
