"""Browser stdio native host; accepts only official PDF bytes from allowed extensions."""
import base64, collections, contextlib, copy, hashlib, io, json, os, re, struct, sys, time, uuid
from pypdf import PdfReader
from . import __version__, core

HOST_NAME='io.github.llrhook.tcg_order_printer'
PROTOCOL_VERSION=2
MAX_PDF=16*1024*1024
MAX_MESSAGE=24*1024*1024
MAX_PARSE_CACHE=32
PARSE_CACHE_TTL=3600
PRUNE_INTERVAL=300
MAX_PRUNE_TRACK=32
ORDER=re.compile(r'^[A-Z0-9]{8}-[A-Z0-9]{6}-[A-Z0-9]{5}$')
TOKEN=re.compile(r'^[a-f0-9-]{36}$',re.I)
EXTENSION_ORIGIN=re.compile(r'^chrome-extension://([a-p]{32})/?$')

_PARSE_CACHE=collections.OrderedDict()
_LAST_PRUNE=collections.OrderedDict()

class Rejected(Exception): pass

def clear_caches():
    _PARSE_CACHE.clear()
    _LAST_PRUNE.clear()

def _get_cached_groups(sha,retention_days):
    ttl=min(PARSE_CACHE_TTL,max(0,retention_days*86400))
    if ttl<=0:
        _PARSE_CACHE.clear()
        return None
    entry=_PARSE_CACHE.get(sha)
    if entry is None:
        return None
    stored_at,groups=entry
    if time.perf_counter()-stored_at>ttl:
        _PARSE_CACHE.pop(sha,None)
        return None
    _PARSE_CACHE.move_to_end(sha)
    return copy.deepcopy(groups)

def _put_cached_groups(sha,groups,retention_days):
    ttl=min(PARSE_CACHE_TTL,max(0,retention_days*86400))
    if ttl<=0:
        return
    _PARSE_CACHE[sha]=(time.perf_counter(),copy.deepcopy(groups))
    _PARSE_CACHE.move_to_end(sha)
    while len(_PARSE_CACHE)>MAX_PARSE_CACHE:
        _PARSE_CACHE.popitem(last=False)

def _maybe_prune(state,retention_days):
    key=(os.fspath(state.resolve()),retention_days)
    now=time.perf_counter()
    last=_LAST_PRUNE.get(key)
    if last is not None and now-last<PRUNE_INTERVAL:
        _LAST_PRUNE.move_to_end(key)
        return
    core.prune(state,retention_days)
    _LAST_PRUNE[key]=now
    _LAST_PRUNE.move_to_end(key)
    while len(_LAST_PRUNE)>MAX_PRUNE_TRACK:
        _LAST_PRUNE.popitem(last=False)

def read_exact(stream,size):
    chunks=[]
    while size:
        block=stream.read(size)
        if not block: raise EOFError
        chunks.append(block);size-=len(block)
    return b''.join(chunks)

def handle(message,state=core.DEFAULT_STATE):
    if not isinstance(message,dict): raise Rejected('INVALID_MESSAGE')
    command=message.get('command')
    try: conf=core.load_config(state)
    except core.SetupRequired as error: raise Rejected(str(error))
    if command=='ping':
        if not core.printer_ready(conf['printer']): raise Rejected('PRINTER_QUEUE_UNAVAILABLE')
        return {'ok':True,'state':'ready','printer':conf['printer'],'helperVersion':__version__,'protocolVersion':PROTOCOL_VERSION,'clickIdempotency':'request-id'}
    if command!='print': raise Rejected('UNSUPPORTED_COMMAND')
    oid=message.get('orderId','');token=message.get('requestId','')
    if not isinstance(oid,str) or not ORDER.fullmatch(oid) or not isinstance(token,str) or not TOKEN.fullmatch(token): raise Rejected('INVALID_ORDER_REQUEST')
    # No path is accepted for live printing. Byte transport avoids Downloads
    # filesystem permissions and arbitrary local-file access entirely.
    data=message.get('pdfBase64')
    if not isinstance(data,str) or len(data)>MAX_MESSAGE: raise Rejected('PDF_BYTES_REQUIRED')
    try: raw=base64.b64decode(data,validate=True)
    except ValueError: raise Rejected('INVALID_PDF_ENCODING')
    del data
    if not raw.startswith(b'%PDF-') or len(raw)>MAX_PDF or b'%%EOF' not in raw[-1024:]: raise Rejected('INVALID_OR_INCOMPLETE_PDF')
    token=str(uuid.UUID(token))
    sha=hashlib.sha256(raw).hexdigest()
    # Fast-path byte-identical replays of an already-recorded request without
    # rewriting the input PDF or re-parsing any pages. Acquire the process lock
    # so an in-flight print completes before its replay reads the ledger state.
    with core.locked(state):
        existing=core.lookup_request(state,token)
    if existing and existing['order_id']==oid and existing['hash']==sha:
        if existing['state'] in {'submitting','uncertain','printer_error'}:
            raise Rejected('PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')
        pages=existing['pages']
        if pages is None:
            pages=len(PdfReader(io.BytesIO(raw)).pages)+1
        del raw
        with contextlib.redirect_stdout(sys.stderr):
            core.log('request_replay_skipped',request_id=token[:8])
        return {'ok':True,'state':'submitted' if existing['state']=='submitted' else 'duplicate','orderId':oid,'pages':pages,'job':existing['job'],'requestId':token,'reusedRequest':True}
    _maybe_prune(state,conf['retention_days'])
    incoming=state/'inputs';incoming.mkdir(parents=True,exist_ok=True,mode=0o700)
    source=incoming/f'TCGplayer_PackingSlips_{sha[:24]}.pdf'
    source_matches=True
    if not source.exists():
        temporary=incoming/f'.{sha[:24]}-{uuid.uuid4()}.tmp'
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        try:
            with os.fdopen(fd,'wb') as stream:stream.write(raw)
            os.replace(temporary,source)
        finally:
            if temporary.exists():temporary.unlink()
    else:
        source_matches=(not source.is_symlink() and source.is_file() and core.digest(source)==sha)
    del raw
    groups=_get_cached_groups(sha,conf['retention_days']) if source_matches else None
    if groups is None:
        try: groups=core.parse(source)
        except ValueError: raise Rejected('UNSUPPORTED_PACKING_SLIP')
        if source_matches:
            _put_cached_groups(sha,groups,conf['retention_days'])
    if [g['id'] for g in groups]!=[oid]: raise Rejected('PDF_ORDER_MISMATCH')
    pages=sum(len(g['pages'])+1 for g in groups)
    output=state/'labels'/f'{oid}-{sha[:16]}-{token[:8]}.pdf'
    # A fresh explicit click has a new request ID and may print a completed
    # order again. The same ID replay is idempotent, including after a crash.
    try:
        with contextlib.redirect_stdout(sys.stderr):
            job=core.process(source,state,output,expect=oid,request_id=token,groups=groups,source_sha=sha if source_matches else None)
    except core.PrintGuardError as error: raise Rejected(str(error))
    if not job:
        row=core.lookup_request(state,token)
        if not row or row['state'] in {'submitting','uncertain','printer_error'}: raise Rejected('PREVIOUS_SUBMISSION_NEEDS_QUEUE_CHECK')
        return {'ok':True,'state':'submitted' if row['state']=='submitted' else 'duplicate','orderId':oid,'pages':pages,'job':row['job'],'requestId':token,'reusedRequest':True}
    deadline=time.monotonic()+18
    while time.monotonic()<deadline:
        try:
            jobstate=core.job_status(job)
            if jobstate.get('job-state')==9:
                core.update_job_state(state,job,'completed')
                return {'ok':True,'state':'completed','orderId':oid,'pages':pages,'job':job,'requestId':token,'sheets':jobstate.get('job-media-sheets-completed')}
            if jobstate.get('job-state') in {7,8}:
                core.update_job_state(state,job,'printer_error')
                raise Rejected('PRINTER_JOB_CANCELLED_OR_ABORTED')
        except Rejected: raise
        except Exception: break
        time.sleep(.75)
    return {'ok':True,'state':'submitted','orderId':oid,'pages':pages,'job':job,'requestId':token}

def origin_allowed(origin,state):
    match=EXTENSION_ORIGIN.fullmatch(origin or '')
    if not match: return False
    try: conf=json.loads((state/'config.json').read_text())
    except (FileNotFoundError,ValueError): return False
    return match.group(1) in conf.get('extension_ids',[])

def serve(origin,stdin=None,stdout=None,state=core.DEFAULT_STATE):
    inp=stdin or sys.stdin.buffer;out=stdout or sys.stdout.buffer
    if not origin_allowed(origin,state):
        return 2
    while True:
        message=None
        try:
            header=inp.read(4)
            if not header:return 0
            if len(header)!=4:raise EOFError
            length=struct.unpack('=I',header)[0]
            if not 0<length<=MAX_MESSAGE:raise Rejected('MESSAGE_TOO_LARGE')
            payload=read_exact(inp,length)
            message=json.loads(payload.decode('utf-8'))
            del payload
            result=handle(message,state)
        except EOFError:return 1
        except Rejected as error:result={'ok':False,'error':str(error)}
        except Exception as error:
            # Private addresses, file contents, and exception tracebacks never
            # enter protocol responses or persistent logs.
            print('Native print helper error: '+type(error).__name__,file=sys.stderr,flush=True)
            result={'ok':False,'error':'LOCAL_PRINT_HELPER_ERROR'}
        finally:
            message=None
        raw=json.dumps(result,separators=(',',':')).encode('utf-8')
        out.write(struct.pack('=I',len(raw)));out.write(raw);out.flush()
        # An oversized frame was not consumed, so the stream cannot be resynced.
        if result.get('error')=='MESSAGE_TOO_LARGE':return 1
