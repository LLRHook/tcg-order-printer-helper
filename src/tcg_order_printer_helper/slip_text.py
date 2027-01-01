"""Visual reading order for upright packing slips, in points from the top left."""
from math import isfinite
from typing import NamedTuple

from pdfminer.converter import PDFPageAggregator
from pdfminer.layout import LTChar, LTContainer
from pdfminer.pdfinterp import PDFPageInterpreter

# Text runs may be emitted out of order, or as individual letters.
X_GAP = 0.5
Y_GAP = 3
LIGATURES = str.maketrans({'ﬀ': 'ff', 'ﬁ': 'fi', 'ﬂ': 'fl', 'ﬃ': 'ffi',
                           'ﬄ': 'ffl', 'ﬅ': 'st', 'ﬆ': 'st'})


class Box(NamedTuple):
    text: str
    left: float
    top: float
    right: float
    bottom: float
    plain: bool = True  # Upright, unslanted and mapped to a known character.


UNKNOWN = '\ufffd'


def _glyphs(container, height):
    for item in container:
        if isinstance(item, LTContainer):  # Includes nested Form XObjects.
            yield from _glyphs(item, height)
        elif isinstance(item, LTChar):
            a, b, c, d = item.matrix[:4]
            text = item.get_text()
            if not all(map(isfinite, item.bbox)) or not text:
                raise ValueError('Unsupported glyph')
            known = not text.startswith('(cid:')
            # pdfminer already applied /Rotate. Slanted text still reads from
            # left to right. Anything turned further is kept apart.
            readable = a > 0 and d > 0 and abs(b) <= 1e-6
            yield readable, Box(
                text.translate(LIGATURES) if known else UNKNOWN,
                item.x0, height - item.y1, item.x1, height - item.y0,
                plain=known and readable and abs(c) <= 1e-6)


def _rows(boxes):
    row = []
    for box in sorted(boxes, key=lambda b: b.top):
        if row and box.top - row[-1].top > Y_GAP:
            yield sorted(row, key=lambda b: b.left)
            row = []
        row.append(box)
    if row:
        yield sorted(row, key=lambda b: b.left)


def _words(glyphs):
    for row in _rows(glyphs):
        word = []
        for char in row:
            if word and (char.text.isspace() or char.left > word[-1].right + X_GAP
                         or abs(char.top - word[-1].top) > Y_GAP):
                yield _join(word)
                word = []
            if not char.text.isspace():
                word.append(char)
        if word:
            yield _join(word)


def _join(word):
    return Box(''.join(c.text for c in word), word[0].left, min(c.top for c in word),
               max(c.right for c in word), max(c.bottom for c in word))


def _text(words):
    return '\n'.join(' '.join(w.text for w in row) for row in _rows(words))


class SlipPage:
    def __init__(self, page, resources, number):
        with PDFPageAggregator(resources, pageno=number) as device:
            PDFPageInterpreter(resources, device).process_page(page)
            layout = device.get_result()
            self.width, self.height = layout.width, layout.height
            self.glyphs, self.turned = [], []
            for readable, box in _glyphs(layout, self.height):
                (self.glyphs if readable else self.turned).append(box)
        self.words = list(_words(self.glyphs))
        self.text = _text(self.words)
        # In drawing order and without spaces. Enough to notice an order number
        # or page count in text that is turned on its side.
        self.turned_text = ''.join(''.join(g.text for g in self.turned).split())

    def crop_text(self, left, top, right, bottom):
        if not (0 <= left < right <= self.width and 0 <= top < bottom <= self.height):
            raise ValueError('Unsupported address layout; use native Print Default')
        # Clip glyphs before splitting words so neighboring columns do not
        # influence the address, even if both use the same text operator.
        clipped = []
        for g in self.glyphs + self.turned:
            x0, y0 = max(left, g.left), max(top, g.top)
            x1, y1 = min(right, g.right), min(bottom, g.bottom)
            if x0 <= x1 and y0 <= y1 and (x0 < x1 or y0 < y1):
                if not g.plain and not g.text.isspace():
                    raise ValueError('Unsupported text in the address; nothing was printed')
                clipped.append(Box(g.text, x0, y0, x1, y1))
        return _text(_words(clipped))
