import glob, hashlib, io, os, sqlite3, tempfile, tracemalloc, unittest
from pathlib import Path
from unittest import mock
import weakref
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, RectangleObject
from tcg_order_printer_helper import core
from fixtures import draw_pdf, slip, ORDER_A, ORDER_B, ADDRESS

CONF={'printer':'Label','return_address':['My Shop','1 Main St','Townsville, VA 20000'],
      'lp_options':core.DEFAULT_LP_OPTIONS,'retention_days':7}

class ParseTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.dir=Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()
    def write(self,data,name='slip.pdf'):
        path=self.dir/name; path.write_bytes(data); return path

    def test_single_order_address(self):
        groups=core.parse(self.write(slip()))
        self.assertEqual([g['id'] for g in groups],[ORDER_A])
        self.assertEqual(groups[0]['address'],ADDRESS)

    def test_multi_page_and_multi_order(self):
        groups=core.parse(self.write(slip(((ORDER_A,2),(ORDER_B,1)))))
        self.assertEqual([(g['id'],g['pages']) for g in groups],[(ORDER_A,[0,1]),(ORDER_B,[2])])

    def test_incomplete_download_rejected(self):
        with self.assertRaisesRegex(ValueError,'incomplete'):
            core.parse(self.write(slip(truncate=True)))

    def test_address_without_city_line_rejected(self):
        with self.assertRaisesRegex(ValueError,'city'):
            core.parse(self.write(slip(address=['Jane Buyer','42 Test Ave','Nowhere'])))

    def test_build_adds_one_label_per_order_at_4x6(self):
        source=self.write(slip(((ORDER_A,2),(ORDER_B,1))))
        out=core.build(source,self.dir/'out.pdf',core.parse(source),CONF)
        pages=PdfReader(out).pages
        self.assertEqual(len(pages),5)
        self.assertTrue(all((float(p.mediabox.width),float(p.mediabox.height))==(288,432) for p in pages))
        self.assertIn('Order '+ORDER_A,pages[2].extract_text())
        self.assertEqual(oct(os.stat(out).st_mode & 0o777),'0o600')

    def test_prune_removes_only_old_pdfs(self):
        (self.dir/'inputs').mkdir(); old=self.dir/'inputs'/'old.pdf'; new=self.dir/'inputs'/'new.pdf'
        old.write_bytes(b'x'); new.write_bytes(b'x'); os.utime(old,(0,0))
        core.prune(self.dir,7)
        self.assertFalse(old.exists()); self.assertTrue(new.exists())

    def test_config_requires_printer_and_address(self):
        with self.assertRaises(core.SetupRequired): core.load_config(self.dir)
        with self.assertRaises(core.SetupRequired): core.save_config(self.dir,{**CONF,'return_address':['one']})
        core.save_config(self.dir,CONF)
        self.assertEqual(core.load_config(self.dir)['printer'],'Label')

    def test_multipage_parse_flushes_each_page_for_bounded_memory(self):
        source=self.write(slip(((ORDER_A,20),),lines_per_page=20))
        pages=[]
        class TrackedPage(core.SlipPage):
            def __init__(page,*args):
                if pages:
                    self.assertIsNone(pages[-1](), 'Previous page layout was retained')
                super().__init__(*args)
                pages.append(weakref.ref(page))
        tracemalloc.start()
        try:
            with mock.patch.object(core,'SlipPage',TrackedPage):
                groups=core.parse(source)
            _,peak=tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(len(groups),1)
        self.assertEqual(groups[0]['pages'],list(range(20)))
        self.assertEqual(groups[0]['address'],ADDRESS)
        self.assertEqual(len(pages),20)
        self.assertTrue(all(ref() is None for ref in pages))
        self.assertLess(peak,25*1024*1024)

    def test_parse_uses_visual_position_not_draw_order(self):
        hdr=[(36,46,'Ship To:')]+[(36,62+12*i,a) for i,a in enumerate(ADDRESS)]
        std_head=hdr+[(36,155,f'Order Number: {ORDER_A}')]
        # Label drawn, unrelated order B elsewhere, real order A beside label.
        split_order=[(36,155,'Order Number:'),(300,400,ORDER_B),(110,155,ORDER_A),(516,755,'Page 1 of 1')]
        groups=core.parse(self.write(draw_pdf([hdr+split_order]),'split_order_p1.pdf'))
        self.assertEqual([g['id'] for g in groups],[ORDER_A])

        # Same split pattern on continuation page 2 of 2.
        p1=std_head+[(36,755,f'Order Number: {ORDER_A}'),(516,755,'Page 1 of 2')]
        p2=[(36,755,'Order Number:'),(300,400,ORDER_B),(110,755,ORDER_A),(516,755,'Page 2 of 2')]
        groups=core.parse(self.write(draw_pdf([p1,p2]),'split_order_p2.pdf'))
        self.assertEqual([(g['id'],g['pages']) for g in groups],[(ORDER_A,[0,1])])

        # Hidden second labelled order whose value is drawn before its label.
        hidden_second=std_head+[(36,755,f'Order Number: {ORDER_A}'),(516,755,'Page 1 of 1'),(374,400,ORDER_B),(300,400,'Order Number:')]
        with self.assertRaisesRegex(ValueError,'exactly one order'):
            core.parse(self.write(draw_pdf([hidden_second]),'hidden_second.pdf'))

        # Split page count reading "Page 1 of 12" with "2" drawn separately.
        split_12=std_head+[(36,755,f'Order Number: {ORDER_A}'),(500,755,'Page 1 of 1'),(551.2,755,'2')]
        with self.assertRaisesRegex(ValueError,'continuation page'):
            core.parse(self.write(draw_pdf([split_12]),'split_12.pdf'))

        # "Page 1 of" and "3" drawn apart with stray "1" between them.
        split_stray=std_head+[(500,755,'Page 1 of'),(42,400,'1'),(545,755,'3'),(36,755,f'Order Number: {ORDER_A}')]
        with self.assertRaisesRegex(ValueError,'continuation page'):
            core.parse(self.write(draw_pdf([split_stray]),'split_stray.pdf'))

        # Second footer drawn in reverse order.
        rev_footer=std_head+[(36,755,f'Order Number: {ORDER_A}'),(516,755,'Page 1 of 1'),(330,500,'of 3'),(300,500,'Page 2')]
        with self.assertRaisesRegex(ValueError,'native page count'):
            core.parse(self.write(draw_pdf([rev_footer]),'rev_footer.pdf'))

    def test_build_preserves_printable_annotations_cropbox_and_nonzero_origin(self):
        base_raw=slip(((ORDER_A,1),))
        groups=core.parse(self.write(base_raw,'base.pdf'))

        # 1. Printable stamp annotation preserved via merge fallback.
        w=PdfWriter(clone_from=io.BytesIO(base_raw))
        ap=DecodedStreamObject(); ap.set_data(b'1 0 0 rg 0 0 100 30 re f')
        ap.update({NameObject('/Type'):NameObject('/XObject'),NameObject('/Subtype'):NameObject('/Form'),NameObject('/BBox'):RectangleObject([0,0,100,30])})
        annot=DictionaryObject({NameObject('/Type'):NameObject('/Annot'),NameObject('/Subtype'):NameObject('/Stamp'),NameObject('/F'):NumberObject(4),
                                NameObject('/Rect'):RectangleObject([300,300,400,330]),NameObject('/AP'):DictionaryObject({NameObject('/N'):w._add_object(ap)})})
        w.pages[0][NameObject('/Annots')]=ArrayObject([w._add_object(annot)])
        annot_src=self.dir/'annot.pdf'
        with open(annot_src,'wb') as stream: w.write(stream)
        annot_out=core.build(annot_src,self.dir/'annot_out.pdf',groups,CONF)
        out_pages=PdfReader(annot_out).pages
        self.assertEqual(len(out_pages),2)
        self.assertTrue(out_pages[0].get('/Annots'))

        # 2. Restricting cropbox & non-zero origin mediabox handled without error at 4x6.
        for name,mut in (
            ('crop',lambda p: setattr(p,'cropbox',RectangleObject([0,0,612,700]))),
            ('origin',lambda p: (setattr(p,'mediabox',RectangleObject([18,36,630,828])),setattr(p,'cropbox',RectangleObject([18,36,630,828])))),
        ):
            w2=PdfWriter(clone_from=io.BytesIO(base_raw)); mut(w2.pages[0])
            src=self.dir/f'{name}.pdf'
            with open(src,'wb') as stream: w2.write(stream)
            out=core.build(src,self.dir/f'{name}_out.pdf',groups,CONF)
            pages=PdfReader(out).pages
            self.assertEqual(len(pages),2)
            self.assertTrue(all((float(p.mediabox.width),float(p.mediabox.height))==(288,432) for p in pages))

    def test_build_rejects_out_of_range_page_index(self):
        source=self.write(slip())
        bad_groups=[{'id':ORDER_A,'pages':[0,5],'pagination':[(1,2),(2,2)],'address':ADDRESS}]
        with self.assertRaisesRegex(ValueError,'out of range'):
            core.build(source,self.dir/'bad.pdf',bad_groups,CONF)

    def test_parse_supports_alternate_address_layouts(self):
        for layout in ('shipping_address','line'):
            with self.subTest(layout=layout):
                groups=core.parse(self.write(slip(layout=layout),name=f'{layout}.pdf'))
                self.assertEqual(groups[0]['address'],ADDRESS)

    def test_build_preserves_rotated_pages_and_leaves_no_tmp(self):
        raw=slip(((ORDER_A,4),),lines_per_page=10)
        groups=core.parse(self.write(raw,'unrotated.pdf'))
        reader=PdfReader(io.BytesIO(raw)); writer=PdfWriter()
        for idx,deg in enumerate((0,90,180,270)):
            page=writer.add_page(reader.pages[idx])
            if deg: page.rotate(deg)
        source=self.dir/'rotated.pdf'
        with open(source,'wb') as stream: writer.write(stream)
        out=core.build(source,self.dir/'rotated_out.pdf',groups,CONF)
        pages=PdfReader(out).pages
        self.assertEqual(len(pages),5)
        self.assertTrue(all((float(p.mediabox.width),float(p.mediabox.height))==(288,432) for p in pages))
        for original, result in zip(reader.pages, pages):
            # pypdf may infer different whitespace after rotation and scaling.
            self.assertEqual(''.join(original.extract_text().split()), ''.join(result.extract_text().split()))
        self.assertIn('Order '+ORDER_A,pages[4].extract_text())
        self.assertEqual(oct(os.stat(out).st_mode & 0o777),'0o600')
        self.assertEqual(list(self.dir.glob('*.tmp')),[])

    def test_build_multi_order_batch_compact_and_complete(self):
        orders=[(f'ORD{i:05d}-EF5678-9ABCD',2) for i in range(10)]
        raw=slip(orders,lines_per_page=20)
        source=self.write(raw,'batch.pdf')
        groups=core.parse(source)
        out=core.build(source,self.dir/'batch_out.pdf',groups,CONF)
        pages=PdfReader(out).pages
        self.assertEqual(len(pages),30)
        self.assertTrue(all((float(p.mediabox.width),float(p.mediabox.height))==(288,432) for p in pages))
        for i,(oid,_) in enumerate(orders):
            self.assertIn('Order '+oid,pages[i*3+2].extract_text())
        self.assertLess(out.stat().st_size,len(raw)*2)

    def test_streaming_digest_matches_sha256(self):
        payload=(b'0123456789abcdef'*10000)+b'tail'
        path=self.write(payload,'big.bin')
        self.assertEqual(core.digest(path),hashlib.sha256(payload).hexdigest())

    def test_v1_ledger_stays_writable_by_the_old_version(self):
        db=sqlite3.connect(self.dir/'ledger.sqlite3')
        db.execute('create table orders (id text primary key, state text, hash text, job text, output text)')
        db.execute('create table print_requests (request_id text primary key, order_id text, state text, hash text, job text, output text, created_at text)')
        db.execute('create table print_history (order_id text, job text, state text, hash text, output text, recorded_at text, primary key(order_id,job))')
        db.execute('insert into print_requests values (?,?,?,?,?,?,?)',('req-1',ORDER_A,'completed','abc','Label-1','/tmp/o.pdf','2026-01-01T00:00:00'))
        db.commit(); db.close()
        row=core.lookup_request(self.dir,'req-1')
        self.assertEqual(row['order_id'],ORDER_A)
        self.assertIsNone(row['pages'])
        with core.connection(self.dir) as db:
            # The exact statements of the original helper, which name no columns.
            db.execute('insert or replace into orders values (?,?,?,?,?)',(ORDER_A,'submitting','abc',None,'/tmp/o.pdf'))
            db.execute('insert into print_requests values (?,?,?,?,?,?,?)',('req-2',ORDER_A,'submitting','abc',None,'/tmp/o.pdf','2026-01-02T00:00:00'))
            db.execute('insert or ignore into print_history values (?,?,?,?,?,?)',(ORDER_A,'Label-1','completed','abc','/tmp/o.pdf','2026-01-02T00:00:00'))
            db.commit()
        self.assertIsNone(core.lookup_request(self.dir,'req-2')['pages'])

@unittest.skipUnless(os.environ.get('TCG_SAMPLES'),'set TCG_SAMPLES to a folder of real packing slips')
class RealSamplesTest(unittest.TestCase):
    """Regression over real exports. Real slips hold buyer PII: never commit them."""
    def test_every_sample_parses_and_builds(self):
        paths=sorted(glob.glob(os.path.join(os.environ['TCG_SAMPLES'],'TCGplayer_PackingSlips_*.pdf')))
        self.assertTrue(paths)
        with tempfile.TemporaryDirectory() as tmp:
            for path in paths:
                with self.subTest(path=Path(path).name):
                    groups=core.parse(path)
                    out=core.build(path,Path(tmp)/'out.pdf',groups,CONF)
                    self.assertEqual(len(PdfReader(out).pages),sum(len(g['pages'])+1 for g in groups))

if __name__=='__main__': unittest.main()
