"""Synthetic contracts for the visual slip interpreter and direct PDF labels."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter, Transformation

from fixtures import ADDRESS, ORDER_A as OID, ORDER_B as OTHER, TextDocument, draw_pdf, slip
from tcg_order_printer_helper import core

RETURN = ['Example Store', '1 Example St', 'Example City, VA 00000']


class SlipTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def source(self, data):
        path = self.root / 'source.pdf'
        path.write_bytes(data)
        return path

    def slip(self, extra=(), pagination='Page 1 of 1'):
        return self.source(draw_pdf([[
            (30, 37, 'Order Number: ' + OID), (470, 37, pagination),
            (30, 72, 'Ship To:'), (30, 88, 'Zoë (Test)'),
            (30, 102, '123 Example St'), (30, 116, 'Example City, VA 00000'),
            (30, 130, 'United States'), (30, 144, 'Order Details'), *extra,
        ]]))

    def test_address_geometry_country_and_literal_characters(self):
        path = self.slip([(305, 88, 'Quantity'), (305, 102, 'Not an address')])
        self.assertEqual(core.parse(path)[0]['address'],
                         ['Zoë (Test)', '123 Example St', 'Example City, VA 00000', 'United States'])

    def test_ambiguous_markers_are_refused(self):
        for extra in [' '.join('Order Number: ' + OTHER), 'P a g e  1  o f  2', 'Ship To:']:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                core.parse(self.slip([(310, 72, extra)]))

    def decorated(self, *extra, address=('Zoë (Test)', '123 Example St', 'Example City, VA 00000')):
        """A slip plus raw text runs, each given as a text matrix and a string."""
        doc = TextDocument()
        for x, top, text in [(30, 37, 'Order Number: ' + OID), (470, 37, 'Page 1 of 1'), (30, 72, 'Ship To:'),
                             *((30, 88 + 14 * i, line) for i, line in enumerate(address)), (30, 144, 'Order Details')]:
            doc.drawString(x, 792 - top, text)
        for matrix, text in extra:
            doc.runs.append(f'BT /H 10 Tf {matrix} Tm ({text}) Tj ET\n'.encode('cp1252'))
        doc.showPage()
        return self.source(doc.data())

    def test_turned_and_slanted_decoration_is_ignored(self):
        sideways, upside_down, slanted = '0 1 -1 0 590 300', '-1 0 0 -1 500 300', '1 0 .2 1 300 420'
        path = self.decorated((sideways, 'TCGplayer'), (upside_down, 'Thank you'), (slanted, 'Foil'),
                              ('0 -1 1 0 580 500', OID))
        groups = core.parse(path)
        self.assertEqual(groups[0]['address'], ['Zoë (Test)', '123 Example St', 'Example City, VA 00000'])
        out = core.build(path, self.root / 'out.pdf', groups, {'return_address': RETURN})
        self.assertIn('TCGplayer', PdfReader(out).pages[0].extract_text())

    def test_turned_text_cannot_hide_an_order_a_page_count_or_part_of_the_address(self):
        for name, matrix, text in [
            ('second order sideways', '0 1 -1 0 590 300', 'Order Number: ' + OTHER),
            ('second order drawn backwards', '-1 0 0 -1 500 300', OTHER[::-1]),
            ('page count sideways', '0 1 -1 0 590 300', 'Page 1 of 2'),
            ('second order slanted', '1 0 .2 1 300 420', 'Order Number: ' + OTHER),
            ('slanted digit completing the page count', '1 0 .2 1 521 755', '2'),
            ('sideways text in the address', '0 1 -1 0 200 680', 'Apt 3'),
            ('slanted text in the address', '1 0 .2 1 150 690', 'Apt 3'),
        ]:
            with self.subTest(name), self.assertRaises(ValueError):
                core.parse(self.decorated((matrix, text)))

    def test_unknown_characters_are_ignored_only_away_from_what_matters(self):
        original = core.SlipPage.__init__.__globals__['_glyphs']

        def unmapped(near):
            def glyphs(layout, height):
                for readable, box in original(layout, height):
                    yield readable, box._replace(text='\ufffd', plain=False) if box.text == near else box
            return patch.dict(core.SlipPage.__init__.__globals__, _glyphs=glyphs)
        path = self.slip([(300, 400, '#'), (300, 500, 'Card')])
        with unmapped('#'):
            self.assertEqual(len(core.parse(path)), 1)
        path = self.slip([(530, 37, '#')])
        with unmapped('#'), self.assertRaisesRegex(ValueError, 'unreadable'):
            core.parse(path)
        for extra in [(30, 300, 'Order Number: ' + OTHER.replace('5', '#')), (470, 755, 'Page # of 2')]:
            path = self.slip([extra])
            with self.subTest(extra=extra), unmapped('#'), self.assertRaisesRegex(ValueError, 'unreadable'):
                core.parse(path)
        with unmapped('Z'), self.assertRaisesRegex(ValueError, 'address'):
            core.parse(self.slip())

    def test_second_city_and_unresolved_pagination_digit_are_refused(self):
        with self.assertRaisesRegex(ValueError, 'Address'):
            core.parse(self.slip([(30, 140, 'Another City, VA 00000')]))
        with self.assertRaisesRegex(ValueError, 'page count'):
            core.parse(self.slip(pagination='Page 1 of 1 2'))
        self.assertEqual(core.parse(self.slip(pagination='Page 1 of 1 7 items'))[0]['pages'], [0])

    def test_unreasonable_page_total_is_rejected_without_expanding_it(self):
        def bounded_range(*args):
            self.assertLessEqual(len(range(*args)), 1)
            return range(*args)
        with patch.object(core, 'range', bounded_range, create=True), \
                self.assertRaisesRegex(ValueError, 'continuation'):
            core.parse(self.slip(pagination='Page 1 of 999999999'))

    def test_page_identity_includes_count_order_and_generation(self):
        path = self.source(slip(((OID, 1), (OTHER, 1))))
        create = core.PDFPage.create_pages

        def changed_generation(doc):
            pages = list(create(doc))
            pid = pages[-1].pageid
            obj, gen = doc._cached_objs[pid]
            doc._cached_objs[pid] = obj, gen + 1
            return pages

        def missing_reference(doc):
            pages = list(create(doc))
            pages[0].pageid = None
            return pages

        for problem, altered in [
            ('order', lambda doc: reversed(list(create(doc)))),
            ('missing', lambda doc: list(create(doc))[:1]),
            ('extra', lambda doc: list(create(doc)) * 2),
            ('generation', changed_generation),
            ('missing reference', missing_reference),
        ]:
            with self.subTest(problem=problem), patch.object(core.PDFPage, 'create_pages', altered):
                with self.assertRaisesRegex(ValueError, 'identity|count mismatch'):
                    core.parse(path)

    def test_duplicate_page_object_and_incomplete_build_are_refused(self):
        data = slip(((OID, 2),))
        duplicate = data.replace(b'/Kids [5 0 R 7 0 R]', b'/Kids [5 0 R 5 0 R]')
        self.assertNotEqual(data, duplicate)
        with self.assertRaises(ValueError):
            core.parse(self.source(duplicate))
        path = self.source(data)
        groups = core.parse(path)
        for pages in ([0, 0], [1, 0], [0]):
            out = self.root / 'incomplete.pdf'
            with self.subTest(pages=pages), self.assertRaisesRegex(ValueError, 'source page'):
                core.build(path, out, [dict(groups[0], pages=pages)], {'return_address': RETURN})
            self.assertFalse(out.exists())

    def test_interleaved_exports_preserve_order_and_pairing(self):
        first = PdfReader(io.BytesIO(slip(((OID, 2),))))
        second = PdfReader(io.BytesIO(slip(((OTHER, 1),), address=['Other Buyer', *ADDRESS[1:]])))
        source = self.root / 'export.pdf'
        writer = PdfWriter()
        for p in [first.pages[0], second.pages[0], first.pages[1]]:
            writer.add_page(p)
        writer.write(source)
        groups = core.parse(source)
        self.assertEqual([(g['id'], g['pages']) for g in groups], [(OID, [0, 2]), (OTHER, [1])])
        out = core.build(source, self.root / 'out.pdf', groups, {'return_address': RETURN})
        texts = [p.extract_text() for p in PdfReader(out).pages]
        self.assertEqual(len(texts), 5)
        for text, oid in zip(texts, [OID, OID, OID, OTHER, OTHER]):
            self.assertIn(oid, text)
        self.assertIn('Page 2 of 2', texts[1])
        self.assertIn(ADDRESS[0], texts[2])
        self.assertIn('Other Buyer', texts[4])
        self.assertNotIn(ADDRESS[0], texts[4])

    def test_rotation_requires_visually_upright_text(self):
        src = self.source(slip())
        for rotation, tx, ty in [(90, 792, 0), (180, 612, 792), (270, 0, 612)]:
            with self.subTest(rotation=rotation):
                doc = PdfWriter()
                page = doc.add_page(PdfReader(src).pages[0])
                page.rotate(rotation)
                path = self.root / 'rotated.pdf'
                doc.write(path)
                with self.assertRaises(ValueError):
                    core.parse(path)
                if rotation != 180:
                    page.mediabox.upper_right = (792, 612)
                page.add_transformation(Transformation().rotate(rotation).translate(tx, ty))
                doc.write(path)
                groups = core.parse(path)
                self.assertEqual(groups[0]['address'], ADDRESS)
                # Exercise the writer-owned rotation path in the merge fallback too.
                page.cropbox.upper_right = (page.mediabox.width - 1, page.mediabox.height)
                doc.write(path)
                out = core.build(path, self.root / 'pair.pdf', groups, {'return_address': RETURN})
                native, label = PdfReader(out).pages
                self.assertEqual((native.rotation, label.rotation), (0, 0))
                self.assertIn(OID, native.extract_text())
                self.assertIn(OID, label.extract_text())


class LabelTests(unittest.TestCase):
    def test_label_media_fonts_orientation_positions_and_winansi(self):
        lines = ['Zoë (A) \\ € – “TEST”', '123 Example St', 'Test City, VA 00000']
        writer = PdfWriter()
        writer.add_page(core.label(lines, RETURN, OID))
        buf = io.BytesIO()
        writer.write(buf)
        page = PdfReader(buf).pages[0]
        self.assertEqual(tuple(page.mediabox), (0, 0, 288, 432))
        self.assertEqual(page.rotation, 0)
        self.assertNotIn('/XObject', page['/Resources'])
        ops = page.get_contents().operations
        self.assertIn(([0, 1, -1, 0, 288, 0], b'cm'), ops)
        self.assertIn(([350, 217, 64, 53], b're'), ops)
        self.assertIn(([0.5], b'w'), ops)
        self.assertIn(([], b'S'), ops)
        runs = []
        def collect(text, cm, tm, font, size):
            if text.strip():
                runs.append((text.strip(), tm[4:], font['/BaseFont'], size))
        page.extract_text(visitor_text=collect)
        self.assertEqual([r[0] for r in runs], [*RETURN, 'AFFIX STAMP', *lines, 'Order ' + OID])
        self.assertEqual([r[1] for r in runs], [[18, 266], [18, 252], [18, 238], [355.772, 241],
                                                [22, 153], [22, 128], [22, 103], [22, 15]])
        self.assertEqual([r[2] for r in runs], ['/Helvetica-Bold' if i in (0, 4) else '/Helvetica'
                                                for i in range(8)])
        self.assertEqual([r[3] for r in runs], [11, 11, 11, 8, 20, 20, 20, 7])

    def test_size_floor_half_points_and_fit_limits(self):
        for n, expected in [(20, 20), (21, 19.5), (37, 11)]:
            page = core.label(['W' * n, *ADDRESS[1:]], RETURN, OID)
            fonts = [args[1] for args, op in page.get_contents().operations if op == b'Tf']
            self.assertEqual(fonts[-4:-1], [expected] * 3)
        with self.assertRaisesRegex(ValueError, 'width'):
            core.label(['W' * 38, *ADDRESS[1:]], RETURN, OID)
        core.label(ADDRESS, ['W' * 30, *RETURN[1:]], OID)
        with self.assertRaisesRegex(ValueError, 'Return address'):
            core.label(ADDRESS, ['W' * 31, *RETURN[1:]], OID)
        with self.assertRaisesRegex(ValueError, 'height'):
            core.label(ADDRESS * 2, RETURN, OID)
        for invalid in ['北', 'x\nBT', 'a\x00b']:
            with self.assertRaisesRegex(ValueError, 'Unsupported'):
                core.label([invalid, *ADDRESS[1:]], RETURN, OID)
