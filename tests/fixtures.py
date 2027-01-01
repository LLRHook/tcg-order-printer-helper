"""Synthetic packing slips that mirror TCGplayer's "Ship To:" layout geometry."""
import io
import zlib

ORDER_A='ABCD1234-EF5678-9ABCD'
ORDER_B='WXYZ9876-QR5432-10FED'
ADDRESS=['Jane Buyer','42 Test Ave Apt 3','Springfield, IL 62701']


class TextDocument:
    """Independent, deterministic PDF fixture writer. Only Helvetica text runs."""
    def __init__(self):
        self.setFont("Helvetica", 10)
        self.pages = []
        self.runs = []

    def setFont(self, name, size):
        self.font = {'Helvetica': 'H', 'Helvetica-Bold': 'B'}[name]
        self.size = size

    def drawString(self, x, y, text):
        literal = text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
        self.runs.append(f'BT /{self.font} {self.size} Tf {x} {y} Td ({literal}) Tj ET\n'.encode('cp1252'))

    def showPage(self):
        self.pages.append(zlib.compress(b''.join(self.runs)))
        self.runs.clear()

    def data(self):
        kids = ' '.join(f'{5 + 2*i} 0 R' for i in range(len(self.pages)))
        objects = [
            b'<< /Type /Catalog /Pages 2 0 R >>',
            f'<< /Type /Pages /Count {len(self.pages)} /Kids [{kids}] >>'.encode(),
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
        ]
        for runs in self.pages:
            objects.append(b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
                           b'/Resources << /Font << /H 3 0 R /B 4 0 R >> >> '
                           + f'/Contents {len(objects)+2} 0 R >>'.encode())
            objects.append(f'<< /Filter /FlateDecode /Length {len(runs)} >>\nstream\n'.encode() + runs + b'\nendstream')
        with io.BytesIO() as out:
            out.write(b'%PDF-1.4\n')
            offsets = []
            for number, obj in enumerate(objects, 1):
                offsets.append(out.tell())
                out.write(f'{number} 0 obj\n'.encode() + obj + b'\nendobj\n')
            start = out.tell()
            out.write(f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode())
            for offset in offsets:
                out.write(f'{offset:010} 00000 n \n'.encode())
            out.write(f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode())
            return out.getvalue()


def draw_pdf(pages):
    doc = TextDocument()
    for items in pages:
        for x, top, text in items:
            doc.drawString(x, 792 - top, text)
        doc.showPage()
    return doc.data()


def slip(orders=((ORDER_A,1),),address=ADDRESS,truncate=False,layout='ship_to',lines_per_page=0):
    """orders: (order id, page count) pairs, rendered as consecutive pages."""
    c=TextDocument()
    for oid,total in orders:
        for n in range(1,total+1):
            if n==1:
                if layout=='ship_to':
                    c.setFont('Helvetica-Bold',10); c.drawString(36,792-46,'Ship To:')
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(36,792-62-i*12,line)
                    c.setFont('Helvetica-Bold',12); c.drawString(36,792-155,f'Order Number: {oid}')
                elif layout=='shipping_address':
                    c.setFont('Helvetica-Bold',10); c.drawString(36,792-160,'Shipping Address:')
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(36,792-176-i*12,line)
                elif layout=='line':
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(100,792-160-i*12,line)
                    c.drawString(36,792-255,'Line 1')
                else:
                    raise ValueError(f'Unknown layout: {layout}')
            c.setFont('Helvetica',10); c.drawString(42,792-316,'Quantity  Description')
            y=792-332
            for row in range(lines_per_page):
                if y<60: break
                c.setFont('Helvetica',8)
                c.drawString(42,y,f'{(row%4)+1}x  Synthetic Card #{(n-1)*lines_per_page+row+1} (Near Mint)')
                y-=11
            c.setFont('Helvetica',10)
            c.drawString(36,792-755,f'Order Number: {oid}'); c.drawString(516,792-755,f'Page {n} of {total}')
            c.showPage()
    data=c.data()
    return data[:-200] if truncate else data
