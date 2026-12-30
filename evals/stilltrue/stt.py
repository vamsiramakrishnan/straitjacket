"""pytest plugin for the ``functions`` entry: records the source files a test run
opened and the functions it entered, for files under $STT_ROOT."""
import os,sys,json
R=os.environ.get("STT_ROOT"); O=os.environ.get("STT_OUT")
if R and O:
    files=set(); fn=set(); m=sys.monitoring
    def hook(e,a):
        if e=="open" and isinstance(a[0],str):
            p=os.path.abspath(a[0])
            if p.startswith(R): files.add(p[len(R)+1:])
    sys.addaudithook(hook)
    def start(code,off):
        f=code.co_filename
        if f.startswith(R): fn.add((f[len(R)+1:],code.co_firstlineno))
        return m.DISABLE
    m.use_tool_id(4,"stt"); m.register_callback(4,m.events.PY_START,start); m.set_events(4,m.events.PY_START)
    def dump():
        m.set_events(4,0)
        with open(f"{O}.{os.getpid()}","w") as h: json.dump({"files":sorted(files),"fn":sorted(fn)},h)
    import atexit; atexit.register(dump)
