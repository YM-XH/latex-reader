"""Local ChatGPT integration. Reuse upstream parser, viewer and comment schema."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time
import zlib
from urllib.parse import urlparse, parse_qs
from http.client import HTTPConnection, HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'sidecars/viewer'), str(ROOT / 'codex')]
import sidecar_server as viewer
import diff_tracker as diff
import comment_store as store
from plugin.hooks import review
from start_reader import _open_viewer

DATA = Path(os.environ.get('LATEX_READER_DESKTOP_DATA') or store.DEFAULT_DATA_DIR)
CARD = ROOT / 'desktop/plugin/review.html'
VERSION = json.loads((CARD.parent/'.codex-plugin/plugin.json').read_text('utf8'))['version']
CARD_URI = 'ui://latex-reader/review-v'+VERSION.replace('.','-')+'.html'
HOST, PORT = '127.0.0.1', int(os.environ.get('LATEX_READER_DESKTOP_PORT','18765'))
URL = f'http://{HOST}:{PORT}'
LOCK = threading.RLock()
_CONCURRENT_READONLY_TOOLS = frozenset({
    'app_render_block_tex',
    'app_get_tikz',
    'app_get_figure',
    'app_synctex_edit',
})
viewer.DEFAULT_DATA_DIR = DATA
viewer.annotate_paper_diff = partial(diff.annotate_paper_diff,manual_git=True)
viewer.revert_block_to_baseline = partial(diff.revert_block_to_baseline,manual_git=True)
diff._MODE_LABELS['turn'] = '最近一次保存'
viewer._read_host_surface_bg = lambda: None
_base_ui_rev = viewer._get_ui_rev
viewer._get_ui_rev = lambda: f'{_base_ui_rev()}:{VERSION}:{CARD.stat().st_mtime_ns}:{(ROOT / "desktop/panel.html").stat().st_mtime_ns}'

def extra_dir(folder):
    return DATA / 'local-comments' / diff._paper_key(folder)

def all_comments(folder, status=None):
    items = store.list_comments(folder, status)
    local = extra_dir(folder)
    for item in store.list_comments(local, status):
        items.append({**item, 'localPath':str(local / store.COMMENTS_FILENAME)})
    return items

def location(folder, cid):
    local = extra_dir(folder)
    return local if any(c['id'] == cid for c in store.list_comments(local)) else folder

def add(folder, **kwargs):
    try:
        return store.add_comment(folder, **kwargs)
    except PermissionError:
        local = extra_dir(folder)
        comment = store.add_comment(local, **kwargs)
        return {**comment, 'localPath':str(local / store.COMMENTS_FILENAME)}

def revision(data, main):
    path = extra_dir(main.parent) / store.COMMENTS_FILENAME
    latest = review.latest_reviews(data,main)
    stamp = latest[0][2] if latest else 0
    return diff.get_diff_revision(data, main) + ':' + str(path.stat().st_mtime_ns if path.exists() else 0) + ':' + str(stamp)

def receipt(main):
    main = Path(main).resolve()
    return diff._baseline_root(DATA,main.parent) / ('ack-' + review.digest(str(main)) + '.json')

def reviewed(main,key,stamp):
    main = Path(main).resolve()
    try:
        if json.loads(receipt(main).read_text('utf8')) == [key,stamp]:
            return True
    except (OSError,ValueError):
        pass
    root = diff._baseline_root(DATA,main.parent)
    meta = diff._load_meta(root,main.parent,main)
    return diff._meta_review_ts(meta) >= float(stamp or 0.0)

def other_reviews(main):
    main = Path(main).resolve()
    items = []
    for raw,key,stamp in review.latest_reviews(DATA):
        path = Path(raw).resolve()
        if path != main and path.is_file() and not reviewed(path,key,stamp):
            items.append(dict(texPath=str(path),name=path.parent.name+'/'+path.name))
    return items

def review_preview(record):
    if not record:
        return None
    main = Path(record['main']).resolve()
    hunks, clipped = review.hunks(record)
    stale = any(review.read(main.parent / rel)!=new for rel,(_,new) in record['changes'].items())
    return dict(name=main.name,id=record['id'],stamp=record['stamp'],hunks=hunks,clipped=clipped,stale=stale)

def begin_edit(main):
    """Keep one baseline for the complete edit even when the host skips tool hooks."""
    main = Path(main).resolve()
    token = os.urandom(16).hex()
    key = 'edit:' + review.digest(str(main),token)
    db = review.connect(DATA)
    try:
        with db:
            now = time.time()
            db.execute('DELETE FROM pending WHERE stamp<?',(now-86400,))
            for rel in diff.collect_paper_tex_files(main):
                path = diff._safe_snap_file(main.parent,rel)
                if not path or not path.is_file():
                    continue
                old = review.read(path)
                if old is not None:
                    db.execute('INSERT OR IGNORE INTO pending VALUES(?,?,?,?)',
                               (key,str(path),zlib.compress(old.encode()),now))
    finally:
        db.close()
    return token

def finish_edit(main,token):
    main = Path(main).resolve()
    key = 'edit:' + review.digest(str(main),token)
    db = review.connect(DATA)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT path,old FROM pending WHERE call=?',(key,)).fetchall()
            if not rows:
                return review.get_review(DATA,key=token,main=main)
            paths = {str(p):b for p,b in rows}
            for rel in diff.collect_paper_tex_files(main):
                p = diff._safe_snap_file(main.parent,rel)
                if p:
                    paths.setdefault(str(p),zlib.compress(b''))
            now = time.time()
            for raw,old in paths.items():
                path = Path(raw)
                if path.resolve()!=path or not path.is_relative_to(main.parent):
                    continue
                new = review.read(path)
                if new is not None and zlib.decompress(old)!=new.encode():
                    db.execute('INSERT INTO changes VALUES(?,?,?,?,?,?)',
                               (token,str(main),raw,old,zlib.compress(new.encode()),now))
            db.execute('DELETE FROM pending WHERE call=?',(key,))
            db.execute('DELETE FROM changes WHERE stamp<?',(now-30*86400,))
    finally:
        db.close()
    record = review.get_review(DATA,key=token,main=main)
    if record:
        try:
            review.sync_shared_baseline(DATA,main,token,record['changes'],record['stamp'])
        except Exception:
            pass
    return record

def saved_review(main,folder):
    main = Path(main).resolve()
    root = diff._baseline_root(DATA,main.parent)
    if not (root / folder).is_dir():
        return None
    meta = diff._load_meta(root,main.parent,main)
    if meta['mainTex']!=str(main):
        return None
    changes = {}
    for rel in diff.collect_paper_tex_files(main):
        original = diff._safe_snap_file(root / folder,rel)
        current = diff._safe_snap_file(main.parent,rel)
        if original and current and original.is_file() and current.is_file():
            a,b = review.read(original),review.read(current)
            if a is not None and b is not None and a!=b:
                changes[rel]=(a,b)
    if not changes:
        return None
    key,stamp = meta['lastAiTurnId'],meta['lastAiEditTs']
    if folder=='latest':
        key = review.digest(str(main),list(changes.items()))
        stamp = max((main.parent / rel).stat().st_mtime for rel in changes)
    return dict(review_preview(dict(id=key,stamp=stamp,main=str(main),changes=changes)),saveOnly=True)

def sidebar_review(main, acknowledged=False):
    main = Path(main).resolve()
    root = diff._baseline_root(DATA,main.parent)
    record = review.get_review(DATA,main=main)
    if acknowledged:
        if record:
            diff._atomic_write_json(receipt(main),[record['id'],record['stamp']])
        return None
    if record and reviewed(main,record['id'],record['stamp']):
        record = None
    preview = review_preview(record)
    if preview and not preview['stale']:
        meta = diff._load_meta(root,main.parent,main)
        if meta['lastAiEditTs'] <= preview['stamp'] or all(
                (main.parent / rel).stat().st_mtime <= preview['stamp']
                for rel in diff.collect_paper_tex_files(main) if (main.parent / rel).is_file()):
            return preview
    return saved_review(main,'turn') or preview

viewer.list_comments = all_comments
viewer.add_comment = add
viewer.get_diff_revision = revision
viewer.update_comment = lambda folder, comment_id, **kw: store.update_comment(location(folder,comment_id),comment_id,**kw)
viewer.delete_comment = lambda folder, comment_id: store.delete_comment(location(folder,comment_id),comment_id)

def paper(target=None):
    target = target or store.discover_default_tex(DATA)
    if not target:
        raise FileNotFoundError('请先选择本地 .tex 文件或论文目录')
    if str(target).replace('\\', '/').startswith('//'):
        raise ValueError('请选择本机文件')
    path = viewer.resolve_main_tex(target)
    if path.suffix.lower() != '.tex' or not path.is_file():
        raise ValueError('请选择 .tex 主文件')
    return path

def initial_state():
    DATA.mkdir(parents=True, exist_ok=True)
    legacy = ROOT / '.desktop-data'
    if legacy.is_dir() and legacy.resolve() != DATA.resolve():
        old_db = legacy / 'reviews.sqlite'
        new_db = DATA / 'reviews.sqlite'
        if old_db.is_file():
            if not new_db.exists():
                try:
                    import shutil
                    shutil.copy2(old_db, new_db)
                except OSError:
                    pass
            else:
                try:
                    import sqlite3
                    src_conn = sqlite3.connect(old_db, timeout=1.5)
                    try:
                        rows = src_conn.execute(
                            'SELECT id,main,path,old,new,stamp FROM changes'
                        ).fetchall()
                    finally:
                        src_conn.close()
                    if rows:
                        dst_conn = review.connect(DATA)
                        try:
                            with dst_conn:
                                dst_conn.executemany(
                                    'INSERT OR IGNORE INTO changes VALUES(?,?,?,?,?,?)',
                                    rows,
                                )
                        finally:
                            dst_conn.close()
                except Exception:
                    pass
        try:
            diff.merge_legacy_baselines(legacy, DATA)
        except Exception:
            pass
    if not (DATA / 'state.json').exists() and DATA.resolve() != store.DEFAULT_DATA_DIR.resolve():
        last = store.load_app_state(store.DEFAULT_DATA_DIR)
        for p in reversed((last.get('recent') or [])[:10]):
            if isinstance(p, str) and Path(p).suffix.lower() == '.tex' and Path(p).is_file() and 'scratch' not in Path(p).parts:
                store.save_app_state(DATA, p)

def capture_changes(main):
    main = Path(main).resolve()
    root = diff._baseline_root(DATA, main.parent)
    latest = root / 'latest'
    if not latest.is_dir():
        return
    batch = os.urandom(8).hex()
    for rel in diff.collect_paper_tex_files(main):
        old = diff._safe_snap_file(latest, rel)
        new = (main.parent / rel).resolve()
        if old and old.is_file() and new.is_file() and new.is_relative_to(main.parent):
            if old.read_bytes() != new.read_bytes() and old.read_text('utf-8',errors='replace') != new.read_text('utf-8',errors='replace'):
                diff.record_ai_edit(DATA, new, main, 'desktop-save', {}, turn_id=batch)

def desktop_html():
    html = viewer._build_sidecar_html().decode('utf-8')
    html = html.replace('Antigravity', 'ChatGPT').replace('最近一次 AI 修改','最近一次保存')
    html = html.replace('复制全部待处理批注指令','复制待处理批注给 ChatGPT').replace('复制本条','复制给 ChatGPT')
    html = html.replace('请在对话发送','请粘贴到 ChatGPT 工作模式')
    html = html.replace("toast('复制失败，请手动查看批注内容');","window.prompt('复制到 ChatGPT', promptText);")
    html = html.replace("toast('批注已保存');","toast(d.comment?.localPath ? '论文目录只读，批注已保存到本地工作区' : '批注已保存');")
    html = html.replace("const resp = await fetch('/api/tool', {", """try {
    const resp = await fetch('/api/tool', {
      signal: AbortSignal.timeout(name==='app_check_mtime'?3500:(name==='app_render_block_tex'||name==='app_get_tikz')?25000:15000),""")
    html = html.replace('return { structuredContent: await resp.json() };', '''
    const d=await resp.json();
    if(!d.ok && name.includes("comment")) toast(d.error||"批注操作失败");
    return {structuredContent:d};
    } catch(err) {
      const error=err.name==='TimeoutError'?'阅读器请求超时，请点击刷新重试。':'暂时无法连接阅读器，请重新打开 LaTeX Reader。';
      if(name!=='app_check_mtime')toast(error);
      return {structuredContent:{ok:false,error}};
    }''')
    html = html.replace("const modeLabels = { review:", "const modeLabels = { none: '当前版本', review:")
    html = html.replace("if (!data || !data.ok) {\n    el('paperSheet')", """if (!data || !data.ok) {
    if(state.paper){ toast(data?.error || '加载失败'); updateDiffControls(); return; }
    el('paperSheet')""")
    html = html.replace('<div class="comment-note">', '<div class="comment-note">${c.localPath ? "〔工作区〕" : ""}')
    html = html.replace("toast('请在对话输入: 处理 latex-reader 批注');","window.prompt('复制到 ChatGPT', promptText);")
    prompts = iter(['[c]', 'open'])
    html = re.sub(r'const promptText = .\[latex-reader\].*?;[ \t]*$', lambda m: 'const promptText = reviewPrompt('+next(prompts)+', commentsPath, state.paper.texPath);', html, flags=re.M)
    component = CARD.read_text('utf-8').split('<!-- component -->')[1].split('<!-- /component -->')[0]
    inject = component + (ROOT / 'desktop/panel.html').read_text('utf-8')
    html = re.sub(
        r'\bstate\.paper\s*=\s*([A-Za-z_$][\w$]*)\.paper;',
        lambda m: (
            f'state.paper = {m.group(1)}.paper; '
            f'if (typeof displayReview === "function" && Object.prototype.hasOwnProperty.call({m.group(1)}, "review")) '
            f'displayReview({m.group(1)}.review, (state.paper && state.paper.blocks) || [], jumpToDomId, toast); '
            f'if (typeof displayOtherReviews === "function" && Object.prototype.hasOwnProperty.call({m.group(1)}, "otherReviews")) '
            f'displayOtherReviews({m.group(1)}.otherReviews, loadPaper);'
        ),
        html,
    )
    html = html.replace('if (d.activeTex &&', 'displayOtherReviews(d.otherReviews, loadPaper); if (d.activeTex &&')
    html = html.replace('setInterval(checkMtimeTick, 3000);', '''
    document.addEventListener('visibilitychange',()=>{if(!document.hidden)checkMtimeTick()});
    setInterval(checkMtimeTick, 1500);''')
    return html.replace('</body>', inject + '</body>').encode('utf-8')

class Handler(viewer.SidecarHandler):
    def allowed(self):
        return (self.headers.get('Host') == URL.split('//')[1]
                and self.headers.get('Origin', URL) == URL
                and (self.headers.get('Sec-Fetch-Site','none') in ('same-origin','none')
                     or (self.command == 'GET' and urlparse(self.path).path in ('/','/ui.html') and not urlparse(self.path).query)))

    def end_headers(self):
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        super().end_headers()

    def do_GET(self):
        if not self.allowed():
            return self.send_error(403)
        req = urlparse(self.path)
        if req.path == '/health':
            return self._send_json(200, {'ok':True, 'app':'ym-latex-reader-desktop','version':VERSION,'instance':instance_id()})
        if req.path in ['/', '/ui.html', '/index.html']:
            return self._send_bytes(200, 'text/html; charset=utf-8', desktop_html())
        if req.path in {'/api/figure', '/api/tikz', '/api/pdf', '/api/events', '/api/render-cache'}:
            args = parse_qs(req.query)
            tex_arg = args.get('tex',[''])[0]
            if req.path == '/api/render-cache':
                tex_str = tex_arg.strip()
                if (
                    not tex_str
                    or '\x00' in tex_str
                    or tex_str.replace('\\', '/').startswith('//')
                    or any(part == '..' for part in Path(tex_str).parts)
                    or '..' in tex_str.replace('\\', '/').split('/')
                ):
                    return self._send_json(400, {'ok': False, 'error': 'Invalid tex parameter'})
            recent_keys = {os.path.normcase(str(Path(p).resolve())) for p in store.load_app_state(DATA).get('recent',[])}
            if tex_arg and os.path.normcase(str(Path(tex_arg).resolve())) not in recent_keys:
                return self.send_error(403)
            if req.path != '/api/events' and not tex_arg:
                return self.send_error(403)
        super().do_GET()

    def do_POST(self):
        if not self.allowed():
            return self.send_error(403)
        req_url = urlparse(self.path)
        if req_url.path == '/api/render-cache':
            qs = parse_qs(req_url.query)
            tex_arg = (qs.get('tex') or [''])[0].strip()
            if (
                not tex_arg
                or '\x00' in tex_arg
                or tex_arg.replace('\\', '/').startswith('//')
                or any(part == '..' for part in Path(tex_arg).parts)
                or '..' in tex_arg.replace('\\', '/').split('/')
            ):
                return self._send_json(400, {'ok': False, 'error': 'Invalid tex parameter'})
            recent_keys = {os.path.normcase(str(Path(p).resolve())) for p in store.load_app_state(DATA).get('recent',[])}
            try:
                main = paper(tex_arg)
            except (FileNotFoundError, ValueError):
                if os.path.normcase(str(Path(tex_arg).resolve())) not in recent_keys:
                    return self.send_error(403)
                return self._send_json(404, {'ok': False, 'error': 'Paper not found'})
            if os.path.normcase(str(main.resolve())) not in recent_keys:
                return self.send_error(403)
            return viewer.SidecarHandler.do_POST(self)
        if self.headers.get_content_type() != 'application/json':
            return self.send_error(403)
        if self.path != '/api/tool':
            return self.send_error(404)
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 2**20:
                return self.send_error(413)
            req = json.loads(self.rfile.read(size))
            if not isinstance(req, dict) or 'name' not in req:
                return self._send_json(400, {'ok': False, 'error': 'Invalid tool request'})
            name = req['name']
            raw_args = req.get('arguments')
            args = dict(raw_args) if isinstance(raw_args, dict) else {}
            # An existing edit can be reviewed even while the full parser is busy.
            if name == 'app_review_preview':
                main = paper()
                return self._send_json(200,dict(ok=True,texPath=str(main),review=sidebar_review(main)))
            if name in ('app_check_update', 'app_open_release'):
                return self._send_json(200, viewer._dispatch_tool(name, args))
            if name == 'app_render_block_tex':
                raw_tex_arg = args.get('tex_path')
                if raw_tex_arg is None or (isinstance(raw_tex_arg, str) and not raw_tex_arg.strip()):
                    raw_tex_arg = args.get('tex')
                if raw_tex_arg is not None and not isinstance(raw_tex_arg, str):
                    return self._send_json(200, {'ok': False, 'error': 'Invalid tex_path'})
                if isinstance(raw_tex_arg, str) and raw_tex_arg.strip():
                    raw_str = raw_tex_arg.strip()
                    if (
                        '\x00' in raw_str
                        or any(part == '..' for part in Path(raw_str).parts)
                        or '..' in raw_str.replace('\\', '/').split('/')
                    ):
                        return self._send_json(200, {'ok': False, 'error': 'Invalid tex_path: path traversal is not allowed'})
            if name in _CONCURRENT_READONLY_TOOLS:
                if not LOCK.acquire(timeout=2):
                    return self._send_json(503, dict(ok=False, error='正在处理另一项请求，请稍后刷新。'))
                try:
                    raw_target = args.get('tex_path') or args.get('tex')
                    main = paper(raw_target)
                    recent_keys = {os.path.normcase(str(Path(p).resolve())) for p in store.load_app_state(DATA).get('recent', [])}
                    if os.path.normcase(str(main.resolve())) not in recent_keys:
                        return self.send_error(403)
                    call_args = dict(args)
                    call_args.pop('tex', None)
                    call_args['tex_path'] = str(main)
                finally:
                    LOCK.release()
                data = viewer._dispatch_tool(name, call_args)
                return self._send_json(200, data)
            if not LOCK.acquire(timeout=2):
                return self._send_json(503,dict(ok=False,error='正在处理另一项请求，请稍后刷新。'))
            try:
                main = paper(args.get('tex_path'))
                args['tex_path'] = str(main)
                if name == 'app_load_paper':
                    capture_changes(main)
                else:
                    recent_keys = {os.path.normcase(str(Path(p).resolve())) for p in store.load_app_state(DATA).get('recent',[])}
                    if os.path.normcase(str(main.resolve())) not in recent_keys:
                        return self.send_error(403)
                data = viewer._dispatch_tool(name,args)
                if name in ('app_load_paper','app_mark_reviewed','app_revert_block') and data.get('ok'):
                    data['review'] = sidebar_review(main,name=='app_mark_reviewed')
                if name in ('app_load_paper','app_mark_reviewed','app_revert_block','app_check_mtime') and data.get('ok'):
                    data['otherReviews'] = other_reviews(main)
            finally:
                LOCK.release()
            self._send_json(200,data)
        except Exception as e:
            self._send_json(400,{'ok':False,'error':str(e)})

def _desktop_tick(tex_path=''):
    if not LOCK.acquire(timeout=1.5):
        return {'ok': False, 'busy': True}
    try:
        args = {'tex_path': tex_path} if tex_path else {}
        data = viewer._dispatch_tool('app_check_mtime', args)
        if data.get('ok'):
            target = data.get('texPath') or tex_path
            if target:
                try:
                    main = viewer.resolve_main_tex(target)
                    data['otherReviews'] = other_reviews(main)
                except Exception:
                    pass
        return data
    finally:
        LOCK.release()

class ReaderServer(viewer.ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._lr_stop = threading.Event()
        self._lr_tick_fn = _desktop_tick
        super().__init__(*args, **kwargs)

    def server_bind(self):
        if sys.platform == 'win32':
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def shutdown(self):
        self._lr_stop.set()
        super().shutdown()

    def server_close(self):
        self._lr_stop.set()
        super().server_close()

def instance_id():
    return review.digest(str(DATA.resolve()))

def probe(port):
    """True for this reader, False for an unused port, None for a conflicting listener."""
    # A Windows TCP connect to an unused port may time out instead of refusing.
    with socket.socket() as check:
        if sys.platform=='win32':
            check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            check.bind((HOST,port))
            return False
        except OSError:
            pass
    conn = HTTPConnection(HOST, port, timeout=.45)
    try:
        conn.request('GET','/health')
        response = conn.getresponse()
        if response.status == 200:
            status = json.loads(response.read(2048))
            if (isinstance(status,dict) and status.get('app')=='ym-latex-reader-desktop'
                    and status.get('version')==VERSION and status.get('instance')==instance_id()):
                return True
    except ConnectionRefusedError:
        return False
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return None

def running():
    global PORT, URL
    if not PORT:
        return False
    fixed = os.environ.get('LATEX_READER_DESKTOP_PORT') or not 18765 <= PORT <= 18772
    ports = [PORT] if fixed else [PORT, *(p for p in range(18765,18773) if p != PORT)]
    free = None
    for port in ports:
        result = probe(port)
        if result is True:
            PORT, URL = port, f'http://{HOST}:{port}'
            return True
        if result is False and free is None:
            free = port
    if free is not None:
        PORT, URL = free, f'http://{HOST}:{free}'
        return False
    raise RuntimeError('阅读器端口已被占用，请关闭旧版服务或指定 LATEX_READER_DESKTOP_PORT。')

def start():
    initial_state()
    if running():
        return None
    try:
        server = ReaderServer((HOST,PORT), Handler)
    except OSError:
        if running():
            return None
        raise
    threading.Thread(target=server.serve_forever,daemon=True).start()
    return server

def select_reader_paper(tex_path=''):
    with LOCK:
        main = paper(tex_path)
        store.save_app_state(DATA, str(main))
    return {'url':URL+'/ui.html','texPath':str(main)}

def _spawn_detached_reader(port=None):
    """Launch the background HTTP viewer detached so closing ChatGPT/MCP does not kill it."""
    target_port = PORT if port is None else port
    DATA.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), '--no-browser']
    env = dict(os.environ, LATEX_READER_DESKTOP_PORT=str(target_port))
    with (DATA / 'panel-errors.log').open('ab') as log:
        if os.name == 'nt':
            no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
            new_grp = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
            breakaway = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
            base_flags = no_win | new_grp
            for flags in (base_flags | breakaway, base_flags):
                try:
                    return subprocess.Popen(
                        cmd, env=env, cwd=ROOT,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                        close_fds=True, creationflags=flags,
                    )
                except OSError:
                    if flags == base_flags:
                        raise
        return subprocess.Popen(
            cmd, env=env, cwd=ROOT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            close_fds=True, start_new_session=True,
        )

def ensure_background_server():
    """Best-effort async startup of the 18765 viewer when Codex boots MCP."""
    if os.environ.get('LATEX_READER_DISABLE_AUTO_SERVER', '').strip().lower() in {'1', 'true', 'yes'}:
        return
    force = os.environ.get('LATEX_READER_FORCE_AUTO_SERVER', '').strip().lower() in {'1', 'true', 'yes'}
    if not force and DATA.resolve() != store.DEFAULT_DATA_DIR.resolve():
        return
    def _boot():
        try:
            initial_state()
            if not running():
                _spawn_detached_reader(PORT)
        except Exception:
            pass
    threading.Thread(target=_boot, name='lr-desktop-autostart', daemon=True).start()

def open_panel(tex_path=''):
    """The UI must outlive the MCP stdio session that requested it."""
    initial_state()
    result = select_reader_paper(tex_path)
    if not running():
        proc = _spawn_detached_reader(PORT)
        deadline = time.monotonic()+7
        while probe(PORT) is not True:
            if proc.poll() is not None or time.monotonic()>deadline:
                raise RuntimeError('阅读器启动失败，请检查 panel-errors.log')
            time.sleep(.08)
    result.update(url=URL+'/ui.html',version=VERSION,display='visible_in_app_browser')
    return result

def configure_tools():
    sys.argv = [sys.argv[0], '--data-dir', str(DATA)]
    os.environ['LATEX_READER_NO_MCP_APP'] = '1'
    import mcp_server as plugin
    from mcp.types import CallToolResult, TextContent
    plugin.resolve_main_tex = paper
    plugin.list_comments = all_comments
    plugin.reply_comment = lambda folder, comment_id, *a, **kw: store.reply_comment(location(folder, comment_id), comment_id, *a, **kw)
    @plugin.mcp.tool(annotations=plugin.LOCAL_UPDATE)
    def open_latex_reader(tex_path: str = '') -> dict:
        """Select a local .tex main file for review. Display the URL only in the current chat's visible in-app browser. Reuse and keep its reader tab. Do not publish the URL as a review link or launch an external browser."""
        return open_panel(tex_path)

    @plugin.mcp.resource(CARD_URI, name='LaTeX review',mime_type='text/html;profile=mcp-app')
    def review_card() -> str:
        return CARD.read_text('utf-8')

    @plugin.mcp.tool(structured_output=False, annotations=plugin.LOCAL_UPDATE)
    def begin_latex_edit(tex_path: str) -> CallToolResult:
        """Before the first edit to a local LaTeX paper, capture its main file and included sources. Pass edit_id and tex_path to review_latex_changes after the final write, then display the visible ChatGPT sidebar."""
        main = paper(tex_path)
        info = dict(edit_id=begin_edit(main),tex_path=str(main))
        return plugin._result(json.dumps(info,ensure_ascii=False),info)

    @plugin.mcp.tool(title='审阅 LaTeX 修改',structured_output=False,
                     annotations=plugin.LOCAL_UPDATE,
                     meta={'ui':{'resourceUri':CARD_URI},'openai/outputTemplate':CARD_URI})
    def review_latex_changes(review_id: str = '', tex_path: str = '', edit_id: str = '') -> CallToolResult:
        """After LaTeX edits use edit_id with tex_path, a hook review_id, or tex_path for the latest saved changes. Show panel.url in the visible in-app sidebar. Call open_latex_reader only if panel.url is absent. Never publish a localhost link."""
        if edit_id and (review_id or not tex_path or not re.fullmatch('[a-f0-9]{32}',edit_id)):
            raise ValueError('请提供原论文路径和 begin_latex_edit 返回的 edit_id')
        main = paper(tex_path) if tex_path or not review_id else None
        if edit_id or review_id:
            record = finish_edit(main,edit_id) if edit_id else review.get_review(DATA,key=review_id,main=main)
            preview = review_preview(record)
            if record:
                main = Path(record['main'])
        else:
            preview = sidebar_review(main)
            pending = saved_review(main,'latest')
            if pending and (not preview or preview.get('saveOnly') or preview['stale'] or pending['stamp']>preview['stamp']):
                preview = pending
        if not preview:
            return plugin._result('没有可对照的修改。',{'ok':False,'reason':'no_snapshot'})
        saved = bool(preview.get('saveOnly'))
        summary = dict(ok=True,reviewId=preview['id'],texPath=str(main),saveOnly=saved,
                       fileCount=len({h['file'] for h in preview['hunks']}),
                       changeCount=len(preview['hunks']),clipped=preview['clipped'],stale=preview['stale'])
        label = '最近保存' if saved else '本轮修改'
        message = f"{main.name} · {label} · {summary['changeCount']} 处对照"
        if (edit_id or review_id) and not preview['stale'] and main.is_file():
            try:
                summary['panel'] = open_panel(str(main))
                message += '。请立即在当前对话的可见内嵌浏览器打开或复用 panel.url，核实对照并保留标签页。'
            except (OSError,RuntimeError) as exc:
                summary['panelError'] = str(exc)
                message += '。阅读器启动失败，可查看内嵌对照。'
        return CallToolResult(content=[TextContent(type='text',text=message)],
                              structuredContent=summary,_meta={'review':preview})
    plugin.begin_latex_edit = begin_latex_edit
    plugin.review_latex_changes = review_latex_changes
    return plugin

def run_project_tool(name):
    """Expose the same local operations in projects without a registered MCP host."""
    params = json.loads(sys.stdin.read().strip() or '{}')
    if name in ('open_latex_reader','begin_latex_edit'):
        if name=='begin_latex_edit':
            main=paper(params['tex_path'])
            result=dict(edit_id=begin_edit(main),tex_path=str(main))
        else:
            result = open_panel(**params)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return
    tool = getattr(configure_tools(),name)
    result = tool(**params)
    print(json.dumps(result.structuredContent,ensure_ascii=False),flush=True)
    if result.isError:
        raise SystemExit(1)

def desktop_backend_sig():
    watched = (Path(__file__).resolve(), CARD.parent/'.codex-plugin/plugin.json', *viewer._WATCHED_BACKEND_FILES)
    parts = []
    for p in watched:
        try:
            st = p.stat()
            parts.append(f'{p.name}:{st.st_mtime_ns}:{st.st_size}')
        except OSError:
            parts.append(f'{p.name}:0:0')
    return '|'.join(parts)

if __name__ == '__main__':
    if sys.stdout is None:
        sys.stdout = open(os.devnull, 'w', encoding='utf-8')
    if sys.stderr is None:
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            sys.stderr = open(DATA / 'panel-errors.log', 'a', encoding='utf-8')
        except OSError:
            sys.stderr = open(os.devnull, 'w', encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('tex', nargs='?')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--mcp', action='store_true')
    mode.add_argument('--tool', choices=['open_latex_reader','begin_latex_edit','read_latex_comments','reply_latex_comment','set_active_latex_paper','review_latex_changes'])
    parser.add_argument('--no-browser', action='store_true')
    args = parser.parse_args()
    if args.mcp:
        ensure_background_server()
        configure_tools().mcp.run(transport='stdio')
    elif args.tool:
        run_project_tool(args.tool)
    else:
        service = start()
        if args.tex:
            store.save_app_state(DATA,str(paper(args.tex)))
        print('LaTeX Reader  '+URL+'/ui.html', flush=True)
        if not args.no_browser:
            _open_viewer(URL+'/ui.html', True)
        if service:
            boot_sig = desktop_backend_sig()
            hot_enabled = viewer._hot_restart_enabled()
            try:
                while True:
                    time.sleep(3.5)
                    if hot_enabled and desktop_backend_sig() != boot_sig:
                        # Wait briefly for in-place update / git pull to finish writing all files
                        prev = desktop_backend_sig()
                        for _ in range(4):
                            time.sleep(0.4)
                            cur = desktop_backend_sig()
                            if cur == prev:
                                break
                            prev = cur
                        service.shutdown()
                        service.server_close()
                        _spawn_detached_reader(PORT)
                        break
            except KeyboardInterrupt:
                service.shutdown()
                service.server_close()
