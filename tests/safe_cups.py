"""Disposable subprocess harness. No CUPS command or socket reaches the host."""
SITE_CUSTOMIZE='''import json, os, pathlib, socket, subprocess
original_run=subprocess.run
def safe_run(args,*positional,**kwargs):
    command=str(args[0]) if isinstance(args,(list,tuple)) else str(args)
    if command in ('/usr/bin/lp','/usr/bin/lpstat','/usr/bin/lpoptions'):
        with open(os.environ['TCG_TEST_CUPS_LOG'],'a') as stream:
            stream.write(json.dumps(list(args))+'\\n')
        if command=='/usr/bin/lp':
            if os.environ.get('TCG_TEST_QUEUE_MODE')=='crash-after-submit':
                os._exit(1)
            if os.environ.get('TCG_TEST_QUEUE_MODE')=='uncertain':
                raise subprocess.TimeoutExpired(command,45,stderr='synthetic private detail')
            return subprocess.CompletedProcess(args,0,'request id is Label-7 (2 file(s))\\n','')
        if os.environ.get('TCG_TEST_QUEUE_MODE')=='down':
            return subprocess.CompletedProcess(args,1,'','synthetic private detail')
        text='PageSize/Media Size: *w288h432\\n' if command=='/usr/bin/lpoptions' else 'printer Label is idle. enabled since now\\nsystem default destination: Label\\n'
        return subprocess.CompletedProcess(args,0,text,'')
    return original_run(args,*positional,**kwargs)
subprocess.run=safe_run
def no_socket(*args,**kwargs): raise AssertionError('Network and CUPS sockets are disabled in this test harness')
socket.socket.connect=no_socket
try:
    from tcg_order_printer_helper import core
except ImportError:
    pass
else:
    core.job_status=lambda job:{'job-state':9,'job-media-sheets-completed':2}
'''


def prepare(home,shim):
    """Create only the synthetic browser profile directory and test shim."""
    (home/'Library/Application Support/Google/Chrome').mkdir(parents=True)
    shim.mkdir()
    (shim/'sitecustomize.py').write_text(SITE_CUSTOMIZE)


def install_host(state):
    """Use a prebuilt host; tests never trigger compilation or a download."""
    import os, shutil
    from pathlib import Path
    source=Path(os.environ.get('TCG_TEST_RUST_HOST',str(Path(__file__).resolve().parents[1]/'target/debug/tcg-order-printer-host')))
    if not source.is_file():
        raise RuntimeError('Build the Rust host first and set TCG_TEST_RUST_HOST to its absolute path.')
    target=state/'bin'/'tcg-order-printer-host'
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(source,target); target.chmod(0o700)
    return target
