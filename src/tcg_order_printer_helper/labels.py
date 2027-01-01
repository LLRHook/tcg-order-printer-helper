"""Draw a landscape mailing label on a portrait 4×6 page."""
from pdfminer.fontmetrics import FONT_METRICS
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

FONTS = ('Helvetica', 'Helvetica-Bold')


def _advance(text, bold):
    metrics = FONT_METRICS[FONTS[bold]][1]
    # The standard metrics predate WinAnsi's Euro addition. Its advance
    # matches the digits. A soft hyphen uses the normal hyphen's advance.
    return sum(metrics[ch] for ch in text.replace('€', '0').replace('\xad', '-'))


def _line(text):
    text = text.replace('\xa0', ' ')
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError('Unsupported address characters; nothing was printed')
    try:
        text.encode('cp1252')
    except UnicodeEncodeError as error:
        raise ValueError('Unsupported address characters; nothing was printed') from error
    return text


def label(lines, return_lines, oid, *, writer=None):
    commands = ['0 1 -1 0 288 0 cm']

    def draw(x, y, text, size, bold=False):
        # Hex strings keep all WinAnsi bytes (including delimiters) literal.
        # WinAnsi has duplicate bullet slots. Keep the original writer's
        # choice so existing PDF text readers see the same byte.
        data = text.encode('cp1252').replace(b'\x95', b'\x7f').hex()
        font = 'F2' if bold else 'F1'
        commands.append(f'BT /{font} {size:g} Tf 1 0 0 1 {x:g} {y:g} Tm <{data}> Tj ET')

    for i, raw in enumerate(return_lines):
        text = _line(raw)
        if _advance(text, i == 0) * 11 > 314 * 1000:
            raise ValueError('Return address exceeds printable label width')
        draw(18, 266 - 14 * i, text, 11, i == 0)

    commands.append('0.5 w 350 217 64 53 re S')
    draw(382 - _advance('AFFIX STAMP', False) * 8 / 2000, 241, 'AFFIX STAMP', 8)

    lines = [_line(line) for line in lines]
    # Widths at 1000 pt are integral. Round down to the largest half-point
    # size fitting every line, including the bold recipient.
    longest = max(_advance(line, i == 0) for i, line in enumerate(lines))
    size = min(40, (388 * 1000 * 2) // max(1, longest)) / 2
    if size < 11:
        raise ValueError('Address exceeds printable label width')
    y = 153
    for i, line in enumerate(lines):
        draw(22, y, line, size, i == 0)
        y -= size * 1.25
    if y < 22:
        raise ValueError('Address exceeds printable label height')
    draw(22, 15, 'Order ' + _line(oid), 7)

    if writer is None:
        writer = PdfWriter()
    page = writer.add_blank_page(width=288, height=432)
    fonts = DictionaryObject()
    for i, font in enumerate(FONTS, 1):
        fonts[NameObject(f'/F{i}')] = DictionaryObject({
            NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/' + font),
            NameObject('/Encoding'): NameObject('/WinAnsiEncoding'),
        })
    page['/Resources'][NameObject('/Font')] = fonts
    stream = DecodedStreamObject()
    stream.set_data(('\n'.join(commands) + '\n').encode('ascii'))
    page.replace_contents(stream.flate_encode())
    return page
