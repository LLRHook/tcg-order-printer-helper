"""Native TCGplayer packing slip + matched address label, submitted to CUPS."""
import collections, contextlib, datetime, hashlib, http.client, json, os, re, socket, sqlite3, struct, subprocess, sys, time, uuid
from itertools import zip_longest
from pathlib import Path

from pdfminer.pdfdocument import PDFDocument
from pdfminer.pdfinterp import PDFResourceManager
from pdfminer.pdfpage import PDFPage
from pdfminer.pdfparser import PDFParser
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import ArrayObject, DecodedStreamObject, IndirectObject, NameObject

from .labels import label
from .slip_text import UNKNOWN, SlipPage

DEFAULT_STATE = Path.home() / 'Library/Application Support/TCGOrderPrinter'
ORDER = re.compile(r'Order\s*Number\s*:\s*([A-Z0-9]{8}-[A-Z0-9]{6}-[A-Z0-9]{5})', re.I)
PAGINATION = re.compile(r'Page\s*(\d+)\s*of\s*(\d+)', re.I)
ORDER_ID = re.compile(r'[A-Z0-9]{8}-[A-Z0-9]{6}-[A-Z0-9]{5}', re.I)
# An order number or page count, even when one of its own characters is unreadable.
IDENTITY = re.compile(ORDER_ID.pattern + r'|Order\s*Number\s*:|Page\s*\S+\s*of\s*\S', re.I)
CITY = re.compile(r'^.+,\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?$')
# 4x6 in label media, in PDF points.
LABEL_W, LABEL_H = 288, 432
DEFAULT_LP_OPTIONS = ['media=w288h432', 'orientation-requested=3', 'sides=one-sided']
DEFAULT_RETENTION_DAYS = 7
# Rebuild prior renderer outputs on fresh clicks. Request replays stay idempotent.
LAYOUT_VERSION = 2
_CHUNK_SIZE = 65536

class SetupRequired(RuntimeError): pass
class PrintGuardError(ValueError): pass

def log(event, **fields):
    print(json.dumps(dict(time=datetime.datetime.now().isoformat(timespec='seconds'), event=event, **fields)), flush=True)

def digest(path):
    hasher = hashlib.sha256()
    with open(path, 'rb') as stream:
        while chunk := stream.read(_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()

def layout_fingerprint(return_address):
    payload = json.dumps({'v': LAYOUT_VERSION, 'return_address': list(return_address)}, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]

@contextlib.contextmanager
def connection(state):
    # Writers commit explicitly; leaving the block always closes the handle.
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path = state / 'ledger.sqlite3'
    is_new = not db_path.exists()
    db = sqlite3.connect(db_path, timeout=30)
    try:
        if is_new:
            try: os.chmod(db_path, 0o600)
            except OSError: pass
        db.execute('create table if not exists orders (id text primary key, state text, hash text, job text, output text)')
        db.execute('create table if not exists print_requests (request_id text primary key, order_id text, state text, hash text, job text, output text, created_at text)')
        db.execute('create table if not exists print_history (order_id text, job text, state text, hash text, output text, recorded_at text, primary key(order_id,job))')
        # Earlier copies of the helper insert into print_requests without naming columns. Keep
        # that table unchanged so they can still print after a downgrade.
        db.execute('create table if not exists print_outputs (request_id text primary key, pages integer, layout_hash text, output_hash text)')
        db.execute('create index if not exists idx_orders_job on orders(job)')
        db.execute('create index if not exists idx_print_requests_order_state on print_requests(order_id, state)')
        db.execute('create index if not exists idx_print_requests_job on print_requests(job)')
        db.execute('create index if not exists idx_print_history_job on print_history(job)')
        yield db
    finally:
        db.close()

def lookup_request(state, request_id):
    if not (state / 'ledger.sqlite3').exists():
        return None
    with connection(state) as db:
        row = db.execute(
            'select order_id, state, hash, job, output, print_outputs.pages from print_requests '
            'left join print_outputs using (request_id) where request_id=?',
            (request_id,),
        ).fetchone()
    if not row:
        return None
    return dict(order_id=row[0], state=row[1], hash=row[2], job=row[3], output=row[4], pages=row[5])

@contextlib.contextmanager
def locked(state):
    import fcntl
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state/'process.lock', 'a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield

def address(page):
    words = page.words
    ships = [w for w in words if w.text == 'Ship' and w.top < 120]
    headings = [w for w in words if w.text == 'Shipping' and 120 < w.top < 300
                and any(a.text == 'Address:' and abs(a.top - w.top) < 2 for a in words)]
    if len(ships) + len(headings) > 1:
        raise ValueError('Ambiguous address layout; use native Print Default')
    if ships:
        y = ships[0].bottom + 2
        stop = min((w.top for w in words if w.text == 'Order' and w.top > y), default=None)
        if stop is None or stop - 2 <= y:
            raise ValueError('Unsupported address layout; use native Print Default')
        raw = page.crop_text(30, y, 280, stop - 2)
    elif headings:
        raw = page.crop_text(30, headings[0].bottom + 1, 280, 285)
    elif any(w.text == 'Line' and 220 < w.top < 300 for w in words):
        raw = page.crop_text(95, 145, 400, 240)
    else:
        raise ValueError('Unsupported address layout; use native Print Default')
    lines = [s.strip() for s in (raw or '').splitlines() if s.strip()]
    # Stop precisely at the city line and retain an optional country line.
    cities = [i for i, line in enumerate(lines) if CITY.fullmatch(line)]
    if len(cities) != 1 or not 2 <= cities[0] <= 5:
        raise ValueError('Address must contain recipient, street and US city/state/ZIP')
    city = cities[0]
    result = lines[:city+1]
    for line in result:
        try: line.encode('cp1252')
        except UnicodeEncodeError: raise ValueError('Unsupported address characters; nothing was printed')
    if len(lines)>city+1 and lines[city+1].upper() in {'UNITED STATES','UNITED STATES OF AMERICA','USA','US'}:
        result.append(lines[city+1])
    if any(ORDER.search(s) or 'Quantity' in s or 'Shipping Method' in s for s in result):
        raise ValueError('Address block contains non-address text')
    return result

def _reader_page_id(page):
    ref = getattr(page, 'indirect_reference', None)
    if ref is None:
        return None
    idnum, generation = getattr(ref, 'idnum', None), getattr(ref, 'generation', None)
    if type(idnum) is not int or idnum <= 0 or type(generation) is not int or generation < 0:
        return None
    return (idnum, generation)

def _miner_page_id(doc, page):
    pid = getattr(page, 'pageid', None)
    if type(pid) is not int or pid <= 0:
        return None
    # PDFPage exposes only the number. Check the generation pdfminer
    # actually resolved, and fail closed if that information is unavailable.
    cached = getattr(doc, '_cached_objs', {}).get(pid)
    if cached is not None and len(cached) >= 2 and type(cached[1]) is int and cached[1] >= 0:
        return (pid, cached[1])
    return None

def _parse_pdf(reader):
    if reader.is_encrypted or not reader.pages:
        raise ValueError('Expected an unencrypted PDF with at least one page')
    # Check the actual page tree, including generation and order. A declared
    # /Count or a matching number of pages alone cannot establish identity.
    reader.stream.seek(0)
    doc = PDFDocument(PDFParser(reader.stream))
    resources = PDFResourceManager()
    groups = collections.OrderedDict()
    seen = set()
    pairs = zip_longest(reader.pages, PDFPage.create_pages(doc))
    for index, (rendered, native) in enumerate(pairs):
        if rendered is None or native is None:
            raise ValueError('PDF page count mismatch between parser and renderer')
        ref = _reader_page_id(rendered)
        if ref is None or ref in seen or ref != _miner_page_id(doc, native):
            raise ValueError('Duplicate or mismatched PDF page identity')
        seen.add(ref)
        if (native.rotate not in (0, 90, 180, 270) or native.rotate != rendered.rotation % 360
                or native.mediabox != tuple(rendered.mediabox)
                or native.cropbox != tuple(rendered.cropbox)):
            raise ValueError('Inconsistent PDF page geometry')
        page = SlipPage(native, resources, index + 1)
        text = page.text
        ids = set(ORDER.findall(text))
        if len(ids) != 1:
            raise ValueError(f'Page {index+1} does not identify exactly one order')
        oid = ids.pop().upper()
        # A second, letter-spaced header must never disappear into body text.
        compact = ''.join(text.split())
        if {v.upper() for v in ORDER.findall(compact)} != {oid}:
            raise ValueError(f'Page {index+1} does not identify exactly one order')
        pg = list(PAGINATION.finditer(text))
        if (len(pg) != 1 or len(PAGINATION.findall(compact)) != 1
                or re.match(r'[ \t]+\d+[ \t]*(?:\n|$)', text[pg[0].end():])):
            raise ValueError(f'Page {index+1} does not identify its native page count')
        # Decoration may be turned or use unknown characters. It must not
        # carry a second order number or page count, or obscure the real one.
        turned = (page.turned_text, page.turned_text[::-1])
        if (any(PAGINATION.search(t) for t in turned)
                or {v.upper() for t in turned for v in ORDER_ID.findall(t)} - {oid}):
            raise ValueError(f'Page {index+1} has another order number or a page count in turned text')
        if any(UNKNOWN in line and IDENTITY.search(line) for line in text.splitlines()):
            raise ValueError(f'Page {index+1} has an unreadable character in or beside an order number or page count')
        n, total = map(int, pg[0].groups())
        group = groups.setdefault(oid, dict(id=oid, pages=[], pagination=[], address=None))
        group['pages'].append(index)
        group['pagination'].append((n, total))
        if n == 1:
            if group['address'] is not None:
                raise ValueError('Duplicate order first page in export')
            group['address'] = address(page)
        del page  # Drop glyphs before interpreting the next page.
        # pdfminer caches resolved streams, including their decompressed data.
        # Release the page contents while retaining shared fonts and resources.
        for content in native.contents:
            doc._cached_objs.pop(getattr(content, 'objid', None), None)
    for g in groups.values():
        nums = g['pagination']
        total = nums[0][1]
        if (total != len(nums) or g['address'] is None
                or any(pair != (i, total) for i, pair in enumerate(nums, 1))):
            raise ValueError('Missing, repeated or out-of-order native continuation page')
    return list(groups.values())

def parse(path):
    with open(path, 'rb') as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 1024))
        if b'%%EOF' not in stream.read():
            raise ValueError('Download is incomplete: missing PDF end marker')
        stream.seek(0)
        return _parse_pdf(PdfReader(stream))

def slip_plan(path):
    """Return counts in first-appearance order. No identifiers or addresses."""
    groups = parse(path)
    counts = [len(group['pages']) for group in groups]
    pages = sum(counts)
    original = (page for group in groups for page in group['pages'])
    interleaved = any(index != page for index, page in enumerate(original))
    return {
        'format': 'tcg-slip-plan/v1',
        'slips': counts,
        'interleaved': interleaved,
        'inputPages': pages,
        'outputPages': pages + len(counts),
    }


def write_plan(source, destination=None):
    """CLI only. Do not emit parser warnings, filenames or customer data."""
    try:
        with open(os.devnull, 'w') as quiet, contextlib.redirect_stderr(quiet), contextlib.redirect_stdout(quiet):
            report = slip_plan(source)
    except Exception:
        print('Cannot plan this export. Check the complete order pages in an unencrypted PDF.', file=sys.stderr)
        return 1

    text = json.dumps(report, separators=(',', ':')) + '\n'
    if destination is None:
        sys.stdout.write(text)
        return 0
    if destination.suffix.lower() != '.json':
        print('Choose a new .json destination.', file=sys.stderr)
        return 1
    try:
        with destination.open('x', encoding='utf-8', newline='\n') as output:
            output.write(text)
    except OSError:
        print('Could not save. Choose a new, writable .json destination.', file=sys.stderr)
        return 1
    return 0


def _write_atomic_private(output, write_fn):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.parent / f'.{output.name}.{uuid.uuid4().hex[:8]}.tmp'
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as stream:
            write_fn(stream)
        os.replace(temp, output)
        try: os.chmod(output, 0o600)
        except OSError: pass
    finally:
        try: temp.unlink()
        except FileNotFoundError: pass
    return output

def _copy_atomic_private(src, dst):
    if Path(src).resolve() == Path(dst).resolve():
        try: os.chmod(dst, 0o600)
        except OSError: pass
        return Path(dst)
    def copy_chunks(out_stream):
        with open(src, 'rb') as in_stream:
            while chunk := in_stream.read(_CHUNK_SIZE):
                out_stream.write(chunk)
    return _write_atomic_private(dst, copy_chunks)

def _needs_merge_fallback(page):
    if page.get('/Annots'):
        return True
    mb = tuple(float(v) for v in page.mediabox)
    cb = tuple(float(v) for v in page.cropbox)
    return mb[0] != 0.0 or mb[1] != 0.0 or cb != mb

def build(source, output, groups, config):
    reader = PdfReader(source); writer = PdfWriter()
    page_count = len(reader.pages)
    used = set()
    for g in groups:
        previous = -1
        for index in g['pages']:
            if not 0 <= index < page_count:
                raise ValueError(f'Page index {index} out of range for source PDF ({page_count} pages)')
            if index <= previous or index in used:
                raise ValueError('Repeated or out-of-order source page')
            used.add(index)
            previous = index
    if len(used) != page_count:
        raise ValueError('Missing source page')
    prefix_refs = {}
    suffix_ref = None
    for g in groups:
        for index in g['pages']:
            src_page = reader.pages[index]
            if _needs_merge_fallback(src_page):
                if src_page.rotation:
                    # pypdf 7 requires writer ownership for content changes.
                    src_page = PdfWriter().add_page(src_page)
                    src_page.transfer_rotation_to_content()
                w, h = float(src_page.mediabox.width), float(src_page.mediabox.height)
                scale = min((LABEL_W - 6) / w, (LABEL_H - 6) / h)
                x, y = (LABEL_W - w * scale) / 2, (LABEL_H - h * scale) / 2
                blank = writer.add_blank_page(width=LABEL_W, height=LABEL_H)
                blank.merge_transformed_page(src_page, Transformation().scale(scale).translate(x, y))
                continue
            p = writer.add_page(src_page)
            if p.rotation: p.transfer_rotation_to_content()
            w, h = float(p.mediabox.width), float(p.mediabox.height)
            scale = min((LABEL_W - 6) / w, (LABEL_H - 6) / h)
            x, y = (LABEL_W - w * scale) / 2, (LABEL_H - h * scale) / 2
            key = (round(scale, 6), round(x, 6), round(y, 6))
            pref = prefix_refs.get(key)
            if pref is None:
                ps = DecodedStreamObject()
                ps.set_data(f'q {scale:.6f} 0 0 {scale:.6f} {x:.6f} {y:.6f} cm\n'.encode('ascii'))
                pref = writer._add_object(ps)
                prefix_refs[key] = pref
            if suffix_ref is None:
                ss = DecodedStreamObject()
                ss.set_data(b'\nQ\n')
                suffix_ref = writer._add_object(ss)
            raw_contents = p.raw_get('/Contents') if '/Contents' in p else None
            if raw_contents is not None:
                resolved = raw_contents.get_object() if isinstance(raw_contents, IndirectObject) else raw_contents
                if isinstance(resolved, ArrayObject):
                    p[NameObject('/Contents')] = ArrayObject([pref, *resolved, suffix_ref])
                else:
                    p[NameObject('/Contents')] = ArrayObject([pref, raw_contents, suffix_ref])
            for box in ('/CropBox', '/TrimBox', '/BleedBox', '/ArtBox'):
                if box in p:
                    del p[box]
            p.mediabox.lower_left = (0, 0)
            p.mediabox.upper_right = (LABEL_W, LABEL_H)
        label(g['address'], config['return_address'], g['id'], writer=writer)
    return _write_atomic_private(output, writer.write)

def validate_config(conf):
    if not isinstance(conf.get('printer'),str) or not conf['printer']: raise SetupRequired('PRINTER_NOT_CONFIGURED')
    lines=conf.get('return_address')
    if not isinstance(lines,list) or not 2<=len(lines)<=4 or not all(isinstance(s,str) and s.strip() for s in lines):
        raise SetupRequired('RETURN_ADDRESS_NOT_CONFIGURED')
    return conf

def load_config(state):
    try: conf=json.loads((state/'config.json').read_text())
    except FileNotFoundError: raise SetupRequired('SETUP_REQUIRED')
    conf.setdefault('lp_options',DEFAULT_LP_OPTIONS)
    conf.setdefault('retention_days',DEFAULT_RETENTION_DAYS)
    return validate_config(conf)

def save_config(state,conf):
    validate_config(conf)
    state.mkdir(parents=True,exist_ok=True,mode=0o700)
    temp=state/'config.json.tmp'
    fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
    with os.fdopen(fd,'w') as stream: json.dump(conf,stream,indent=2)
    os.replace(temp,state/'config.json')

def prune(state,days):
    # Slips and labels contain buyer addresses; keep them only long enough to
    # reprint or investigate a recent job.
    cutoff=time.time()-days*86400
    for folder in ('inputs','labels'):
        folder_path = state / folder
        try:
            entries = os.scandir(folder_path)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                if not entry.name.endswith('.pdf'):
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                        os.unlink(entry.path)
                except FileNotFoundError:
                    pass

def mark_job_state(db,job,newstate):
    db.execute('update orders set state=? where job=?',(newstate,job))
    db.execute('update print_requests set state=? where job=?',(newstate,job))
    db.execute('update print_history set state=? where job=?',(newstate,job))

def update_job_state(state,job,newstate):
    with locked(state),connection(state) as db:
        mark_job_state(db,job,newstate);db.commit()

def require_finished_prior_jobs(db,oid):
    # New explicit clicks may repeat completed orders, but cannot start a
    # second job while any prior submission for that order is unresolved.
    rows=db.execute('select state,job from orders where id=?',(oid,)).fetchall()
    rows+=db.execute("select state,job from print_requests where order_id=? and state in ('submitting','uncertain','submitted','printer_error')",(oid,)).fetchall()
    for oldstate,job in set(rows):
        if oldstate=='completed': continue
        if oldstate=='submitted' and job:
            try: status=job_status(job)
            except Exception: raise PrintGuardError('PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')
            if status.get('job-state')==9:
                mark_job_state(db,job,'completed');continue
        raise PrintGuardError('PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')

def submit(path,conf,title):
    args=['/usr/bin/lp','-d',conf['printer'],'-t',title,'-n','1']
    for option in conf['lp_options']: args+=['-o',option]
    result=subprocess.run(args+[str(path)],capture_output=True,text=True,timeout=45)
    match=re.search(r'request id is (\S+)',result.stdout)
    if result.returncode or not match: raise RuntimeError('CUPS did not confirm a job handle')
    return match.group(1)

def _find_reusable_output(db, state, oid, sha, layout_hash):
    labels_dir = (state / 'labels').resolve()
    rows = db.execute(
        'select output, print_outputs.output_hash from print_requests join print_outputs using (request_id) '
        'where order_id=? and hash=? and print_outputs.layout_hash=? and output is not null and print_outputs.output_hash is not null '
        'order by print_requests.rowid desc limit 4',
        (oid, sha, layout_hash),
    ).fetchall()
    for prev_out, prev_hash in rows:
        candidate = Path(prev_out)
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if labels_dir not in resolved.parents:
                continue
            if digest(resolved) == prev_hash:
                return resolved, prev_hash
        except OSError:
            continue
    return None, None

def process(source,state,output,expect,request_id,*,groups=None,source_sha=None):
    """Print one explicitly requested order; returns the CUPS job, or None on replay."""
    source=Path(source)
    try: request_id=str(uuid.UUID(request_id))
    except (ValueError,TypeError,AttributeError): raise PrintGuardError('INVALID_PRINT_REQUEST')
    with locked(state), connection(state) as db:
        conf=load_config(state)
        sha=digest(source)
        if groups is None or source_sha is None or sha!=source_sha:
            groups=parse(source)
        if not expect or [g['id'] for g in groups]!=[expect.upper()]:
            raise PrintGuardError('PDF_ORDER_MISMATCH')
        oid=groups[0]['id']
        existing=db.execute('select order_id from print_requests where request_id=?',(request_id,)).fetchone()
        if existing:
            if existing[0]!=oid: raise PrintGuardError('REQUEST_ID_ORDER_MISMATCH')
            log('request_replay_skipped',request_id=request_id[:8]);return None
        require_finished_prior_jobs(db,oid)
        out=Path(output)
        layout_hash=layout_fingerprint(conf['return_address'])
        pages=sum(len(g['pages'])+1 for g in groups)
        reusable, out_hash = _find_reusable_output(db, state, oid, sha, layout_hash)
        if reusable is not None:
            _copy_atomic_private(reusable, out)
        else:
            build(source,out,groups,conf)
            out_hash=digest(out)
        now=datetime.datetime.now().isoformat(timespec='seconds')
        # Archive the prior known job before replacing the latest-order row.
        old=db.execute('select state,hash,job,output from orders where id=?',(oid,)).fetchone()
        if old and old[2]:
            db.execute('insert or ignore into print_history values (?,?,?,?,?,?)',(oid,old[2],old[0],old[1],old[3],now))
        db.execute('insert or replace into orders values (?,?,?,?,?)',(oid,'submitting',sha,None,str(out)))
        db.execute(
            'insert into print_requests (request_id,order_id,state,hash,job,output,created_at) '
            'values (?,?,?,?,?,?,?)',
            (request_id,oid,'submitting',sha,None,str(out),now),
        )
        db.execute('insert or replace into print_outputs values (?,?,?,?)',(request_id,pages,layout_hash,out_hash))
        # Intent for both the order and request is durable BEFORE invoking LP.
        db.commit()
        try:
            job=submit(out,conf,f'TCG Order Printer {oid} request {request_id[:8]}')
            db.execute('update orders set state=?,job=? where id=?',('submitted',job,oid))
            db.execute('insert or ignore into print_history values (?,?,?,?,?,?)',(oid,job,'submitted',sha,str(out),now))
            db.execute('update print_requests set state=?,job=? where request_id=?',('submitted',job,request_id))
            db.commit()
            log('submitted',job=job,pages=pages)
            return job
        except Exception:
            db.execute('update orders set state=? where id=?',('uncertain',oid))
            db.execute('update print_requests set state=? where request_id=?',('uncertain',request_id))
            db.commit(); log('submission_uncertain',source_hash=sha[:16])
            raise

def list_printers():
    """CUPS queues as [{name, default, label_4x6}]."""
    out=subprocess.run(['/usr/bin/lpstat','-p','-d'],capture_output=True,text=True,timeout=10).stdout
    default=next((line.split(':',1)[1].strip() for line in out.splitlines() if line.startswith('system default destination:')),None)
    names=[line.split()[1] for line in out.splitlines() if line.startswith('printer ')]
    printers=[]
    for name in names:
        opts=subprocess.run(['/usr/bin/lpoptions','-p',name,'-l'],capture_output=True,text=True,timeout=10).stdout
        printers.append(dict(name=name,default=name==default,label_4x6='w288h432' in opts))
    return printers

def printer_ready(name):
    return subprocess.run(['/usr/bin/lpstat','-p',name],capture_output=True,text=True,timeout=10).returncode==0

def job_status(job):
    # Read-only IPP query distinguishes a genuinely completed job from
    # cancelled/aborted jobs that also appear in lpstat's completed listing.
    number=int(job.rsplit('-',1)[1])
    def attr(tag,name,value):
        n=name.encode();v=value.encode()
        return bytes([tag])+struct.pack('!H',len(n))+n+struct.pack('!H',len(v))+v
    request=struct.pack('!BBHI',2,0,9,1)+b'\x01'
    request+=attr(0x47,'attributes-charset','utf-8')+attr(0x48,'attributes-natural-language','en')
    request+=attr(0x45,'job-uri',f'ipp://localhost/jobs/{number}')+b'\x03'
    class CupsConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            self.sock.settimeout(self.timeout)
            self.sock.connect('/private/var/run/cupsd')
    conn=CupsConnection('localhost',631,timeout=10)
    try:
        conn.request('POST',f'/jobs/{number}',request,{'Content-Type':'application/ipp'})
        response=conn.getresponse();data=response.read()
        if response.status!=200 or len(data)<8 or struct.unpack('!H',data[2:4])[0]>255:
            raise RuntimeError('CUPS job attributes unavailable')
    finally: conn.close()
    i=8;name='';result={}
    while i<len(data):
        tag=data[i];i+=1
        if tag==3: break
        if tag<16: continue
        n=struct.unpack('!H',data[i:i+2])[0];i+=2
        if n:name=data[i:i+n].decode()
        i+=n;length=struct.unpack('!H',data[i:i+2])[0];i+=2
        value=data[i:i+length];i+=length
        if name in {'job-state','job-impressions-completed','job-media-sheets-completed'}:
            result[name]=int.from_bytes(value,'big')
    return result
