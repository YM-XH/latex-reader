"""Exercise real HTTP and MCP transports without writing to an existing paper."""
from http.client import HTTPConnection
import subprocess
import json
import os
import socket
import sys
import time
from pathlib import Path
import tempfile
from unittest.mock import patch
from urllib.parse import quote
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
import reader as r

def cold_start(tmp):
    """Exercise the independent HTTP process, including a paper in a Git worktree."""
    main = tmp/'冷启动'/'main.tex'
    main.parent.mkdir()
    (main.parent/'.git').mkdir()
    main.write_text('\\documentclass{article}\n\\begin{document}\n矩阵内\n\\end{document}\n','utf8')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        port=sock.getsockname()[1]
    url=f'http://127.0.0.1:{port}'
    data=tmp/'cold-state'
    client=build_opener(ProxyHandler({}))
    launched=[]
    popen=subprocess.Popen
    def launch(*args,**kw):
        child=popen(*args,**kw)
        launched.append(child)
        return child
    try:
        with patch.dict(os.environ,LATEX_READER_DESKTOP_DATA=str(data),LATEX_READER_DESKTOP_PORT=str(port)), \
             patch.object(r,'PORT',port),patch.object(r,'URL',url),patch.object(r,'DATA',data), \
             patch.object(subprocess,'Popen',side_effect=launch):
            token=r.begin_edit(main)
            main.write_text(main.read_text('utf8').replace('矩阵内','矩阵中'),'utf8')
            r.finish_edit(main,token)
            assert r.open_panel(str(main))['url']==url+'/ui.html'
            assert r.open_panel(str(main))['url']==url+'/ui.html'
            assert len(launched)==1
        for name in ['app_review_preview','app_load_paper','app_check_mtime']:
            req=Request(url+'/api/tool',json.dumps({'name':name}).encode(),{'Content-Type':'application/json'})
            d=json.load(client.open(req,timeout=4))
            assert d['ok'],d.get('error')
            if name!='app_check_mtime':
                assert d['review']['id']==token
                h=d['review']['hunks'][0]
                assert h['old']=='矩阵内\n' and h['new']=='矩阵中\n'
        print('Cold start, service reuse, isolated review and full paper: OK')
    finally:
        for child in launched:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)

def test(main):
    env = dict(os.environ, LATEX_READER_DESKTOP_DATA=str(r.DATA))
    with subprocess.Popen([sys.executable,'-X','utf8',r.__file__,'--mcp'],env=env,stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding='utf8') as proc:
        def call(method,params=None,notify=False):
            msg={'jsonrpc':'2.0','method':method,'params':params or {}}
            if not notify:
                msg['id']=1
            print(json.dumps(msg),file=proc.stdin,flush=True)
            if not notify:
                line=proc.stdout.readline()
                assert line, 'MCP exited'
                response=json.loads(line)
                assert 'result' in response and not response['result'].get('isError'),response
                return response['result']
        call('initialize',{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'reader-test','version':'1.0'}})
        call('notifications/initialized', notify=True)
        tools={t['name'] for t in call('tools/list')['tools']}
        print('MCP tools:',sorted(tools))
        assert {'begin_latex_edit','review_latex_changes','open_latex_reader','read_latex_comments','reply_latex_comment','set_active_latex_paper'}<=tools
        # Falling back to a recent paper must not change the active document.
        r.store.save_app_state(r.DATA,str(main.parent/'missing.tex'))
        before=r.store.load_app_state(r.DATA)
        found=call('tools/call',dict(name='read_latex_comments',arguments={}))['structuredContent']
        assert Path(found['texPath']).resolve()==main.resolve() and r.store.load_app_state(r.DATA)==before
        r.store.save_app_state(r.DATA,str(main))
        print('MCP comment lookup leaves the active paper unchanged: OK')
        base = {'tex_path':str(main)}
        data=call('tools/call',dict(name='read_latex_comments',arguments=base))['structuredContent']
        c=data['comments'][0]
        assert 'after' in c['sourceSnippet']
        reply=call('tools/call',dict(name='reply_latex_comment',arguments=dict(base,comment_id=c['id'],reply='已核对',resolve=True)))
        assert reply['structuredContent']['comment']['status']=='resolved'
        print('MCP read, source context and resolve: OK')
        proc.stdin.close()
        proc.wait(timeout=10)

def run(tmp):
    with patch.dict(os.environ), patch.object(r,'PORT',18765), patch.object(r,'URL',r.URL):
        os.environ.pop('LATEX_READER_DESKTOP_PORT',None)
        with patch.object(r,'probe',side_effect=[None,None]+[False]*6):
            assert not r.running() and r.URL=='http://127.0.0.1:18767'
        with patch.object(r,'probe',side_effect=[False,True]):
            assert r.running() and r.PORT==18765
        os.environ['LATEX_READER_DESKTOP_PORT']='18765'
        with patch.object(r,'probe',return_value=None):
            try:
                r.running()
                raise AssertionError('explicit port must not be changed')
            except RuntimeError:
                pass
    print('Port conflicts and explicit port: OK')
    r.DATA = tmp/'state'
    r.viewer.DEFAULT_DATA_DIR = r.DATA
    main = tmp/'main.tex'
    child = tmp/'section.tex'
    main.write_text('\\documentclass{article}\n\\begin{document}\n\\section{Test}\n\\input{section}\n\\end{document}\n','utf-8')
    child.write_text('Text before $x^2$.\n','utf-8')
    r.store.save_app_state(r.DATA,str(main))
    r.PORT = 0
    srv = r.start()
    r.URL = 'http://127.0.0.1:'+str(srv.server_port)
    client = build_opener(ProxyHandler({}))
    def call(name, tex_path=None, **args):
        body = json.dumps(dict(name='app_'+name,arguments={'tex_path':str(tex_path or main),**args})).encode()
        req = Request(r.URL+'/api/tool',body,{'Content-Type':'application/json','Origin':r.URL})
        response = json.load(client.open(req,timeout=8))
        assert response['ok'],response
        return response
    try:
        with patch.object(r.diff,'_git_repo_root',side_effect=AssertionError('Unexpected Git invocation')):
            rev = call('load_paper')['diffRev']
        child.write_text('Text after $x^2$.\n','utf-8')
        assert call('check_mtime')['diffRev'] != rev
        loaded = call('load_paper',diff_mode='turn')
        assert loaded['review']['saveOnly'] and 'before' in loaded['review']['hunks'][0]['old']
        d = loaded['paper']['diff']
        assert d['changedCount'] and {'review','turn'}<=set(d['availableModes']),d
        assert call('mark_reviewed')['paper']['diff']['changedCount']==0
        assert not call('load_paper')['review']
        print('Recursive input, revision, review/turn diff and reset: OK')
        fields=dict(file='section.tex',lineStart=1,lineEnd=1,note='测试',quote='after')
        c = call('add_comment',**fields)['comment']
        rev = call('check_mtime')['diffRev']
        test(main)
        assert call('check_mtime')['diffRev']!=rev
        assert call('load_paper')['comments'][0]['replies'][0]['text']=='已核对'
        with patch.object(r.store,'add_comment',side_effect=[PermissionError(),{'id':'mock'}]):
            assert 'localPath' in r.add(main.parent,**fields)
        with patch.object(r.store,'add_comment',wraps=r.store.add_comment) as fn:
            original = fn._mock_wraps
            def readonly(folder,**kw):
                if Path(folder).resolve()==main.parent.resolve(): raise PermissionError()
                return original(folder,**kw)
            fn.side_effect=readonly
            local = call('add_comment',**fields)['comment']
        assert Path(local['localPath']).is_file()
        assert len(call('load_paper')['comments'])==2
        assert call('update_comment',id=local['id'],note='修改')['comment']['note']=='修改'
        assert len(call('delete_comment',id=local['id'])['comments'])==1
        assert call('delete_comment',id=c['id'])['comments']==[]
        print('HTTP comments, workspace fallback, update/delete: OK')
        try:
            client.open(Request(r.URL+'/api/tool',b'{}',{'Origin':'https://example.com','Content-Type':'application/json'}))
            raise AssertionError('cross-origin POST accepted')
        except HTTPError as e:
            assert e.code==403
        print('Origin validation: OK')
        # BOM consistency + app_revert_block with manual_git=True + review/otherReviews enrichment
        bom_dir = tmp/'bom-revert-git'
        bom_dir.mkdir()
        (bom_dir/'.git').mkdir()
        bom_main = bom_dir/'main.tex'
        bom_orig = '\ufeff\\documentclass{article}\n\\begin{document}\nFirst paragraph.\n\nSecond paragraph.\n\\end{document}\n'
        bom_main.write_bytes(bom_orig.encode('utf-8'))
        assert r.review.main_file(bom_main, bom_dir) == bom_main.resolve()
        tok = r.begin_edit(bom_main)
        bom_edited = bom_orig.replace('First paragraph.', 'First edited.').replace('Second paragraph.', 'Second edited.')
        bom_main.write_bytes(bom_edited.encode('utf-8'))
        r.finish_edit(bom_main, tok)
        with patch.object(r.diff, '_git_repo_root', side_effect=AssertionError('Unexpected Git invocation')):
            loaded_bom = call('load_paper', tex_path=bom_main, diff_mode='turn')
        changed_blks = [b for b in loaded_bom['paper']['blocks'] if b.get('changed')]
        assert len(changed_blks) == 2, changed_blks
        assert loaded_bom['review'] and len(loaded_bom['review']['hunks']) == 2, loaded_bom['review']
        second_blk = next(b for b in changed_blks if 'Second edited.' in (b.get('rawTex') or ''))
        with patch.object(r.diff, '_git_repo_root', side_effect=AssertionError('Unexpected Git invocation')):
            reverted = call('revert_block', tex_path=bom_main, block_id=second_blk['id'], diff_mode='turn', expected_raw_tex=second_blk['rawTex'])
        assert reverted['revertedFile'] == 'main.tex'
        assert reverted['paper']['diff']['changedCount'] == 1, reverted['paper']['diff']
        assert reverted['review'] and len(reverted['review']['hunks']) == 1, reverted['review']
        assert 'First paragraph.' in reverted['review']['hunks'][0]['old']
        assert 'otherReviews' in reverted
        assert bom_main.read_bytes().startswith(b'\xef\xbb\xbf')
        assert 'Second paragraph.' in bom_main.read_text('utf-8')
        first_blk = next(b for b in reverted['paper']['blocks'] if b.get('changed'))
        with patch.object(r.diff, '_git_repo_root', side_effect=AssertionError('Unexpected Git invocation')):
            reverted_all = call('revert_block', tex_path=bom_main, block_id=first_blk['id'], diff_mode='turn', expected_raw_tex=first_blk['rawTex'])
        assert reverted_all['paper']['diff']['changedCount'] == 0, reverted_all['paper']['diff']
        assert 'review' in reverted_all and 'otherReviews' in reverted_all
        assert bom_main.read_bytes().startswith(b'\xef\xbb\xbf')
        assert bom_main.read_text('utf-8') == bom_orig
        print('BOM consistency, manual_git=True revert_block and enriched review: OK')
        # Live SSE /api/events streaming with otherReviews and Connection: close (no deadlock)
        sse_other = tmp/'sse-other'/'main.tex'
        sse_other.parent.mkdir()
        sse_other.write_text('\\documentclass{article}\n\\begin{document}\nOld.\n\\end{document}\n', 'utf-8')
        other_tok = r.begin_edit(sse_other)
        sse_other.write_text('\\documentclass{article}\n\\begin{document}\nNew.\n\\end{document}\n', 'utf-8')
        r.finish_edit(sse_other, other_tok)
        conn = HTTPConnection('127.0.0.1', srv.server_port, timeout=2.5)
        try:
            conn.request('GET', '/api/events?tex=' + quote(str(main), safe=''))
            resp = conn.getresponse()
            assert resp.status == 200, resp.status
            assert 'text/event-stream' in (resp.getheader('Content-Type') or ''), resp.getheader('Content-Type')
            assert (resp.getheader('Connection') or '').lower() == 'close', resp.getheader('Connection')
            event_name = None
            payload = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                raw_line = resp.fp.readline()
                if not raw_line:
                    break
                line = raw_line.decode('utf-8')
                if line.startswith('event:'):
                    event_name = line.split(':', 1)[1].strip()
                elif line.startswith('data:'):
                    payload = json.loads(line.split(':', 1)[1].strip())
                    break
            assert event_name == 'tick' and isinstance(payload, dict) and payload.get('ok'), (event_name, payload)
            assert {'texPath': str(sse_other.resolve()), 'name': 'sse-other/main.tex'} in (payload.get('otherReviews') or []), payload
            assert call('check_mtime')['ok']
        finally:
            conn.close()
        assert srv.daemon_threads is True
        html_out = r.desktop_html().decode('utf-8')
        assert 'displayReview(d.review' in html_out and 'displayOtherReviews(d.otherReviews' in html_out
        print('SSE /api/events live tick, Connection: close, no deadlock and desktop_html revert hook: OK')
    finally:
        srv.shutdown()
        srv.server_close()

def test_autostart_and_session_hook(tmp):
    """Verify --mcp and SessionStart auto-wake the local HTTP viewer on a free port."""
    data = tmp/'autostart-state'
    client = build_opener(ProxyHandler({}))
    launched_pids = []
    def pick_free_port():
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            return s.getsockname()[1]
    def wait_health(port, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                resp = json.load(client.open(f'http://127.0.0.1:{port}/health', timeout=0.6))
                if resp.get('ok') and resp.get('app') == 'ym-latex-reader-desktop':
                    return resp
            except Exception:
                pass
            time.sleep(0.1)
        return None
    def stop_port_owner(port):
        if os.name == 'nt':
            subprocess.run(
                ['powershell.exe', '-NoProfile', '-Command',
                 f"Get-NetTCPConnection -LocalPort {port} -State Listen -ErrorAction SilentlyContinue | ForEach-Object {{ Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8,
            )
    # 1. Test --mcp auto-start
    p1 = pick_free_port()
    env1 = dict(os.environ, LATEX_READER_DESKTOP_DATA=str(data), LATEX_READER_DESKTOP_PORT=str(p1), LATEX_READER_FORCE_AUTO_SERVER='1')
    try:
        with subprocess.Popen([sys.executable, '-X', 'utf8', r.__file__, '--mcp'], env=env1, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding='utf8') as proc:
            h = wait_health(p1)
            assert h and h.get('version') == r.VERSION, h
            proc.stdin.close()
            proc.wait(timeout=8)
        # Background viewer must STILL be alive after --mcp exits!
        h_after = wait_health(p1, timeout=1.0)
        assert h_after and h_after.get('ok'), 'Background viewer died when --mcp exited!'
    finally:
        stop_port_owner(p1)

    # 2. Test SessionStart hook auto-wake
    p2 = pick_free_port()
    env2 = dict(os.environ, LATEX_READER_DESKTOP_DATA=str(data), LATEX_READER_DESKTOP_PORT=str(p2), LATEX_READER_FORCE_AUTO_SERVER='1')
    hook_py = Path(r.__file__).resolve().parent / 'plugin' / 'hooks' / 'review.py'
    try:
        ev = json.dumps({'hook_event_name': 'SessionStart', 'cwd': str(tmp)})
        res = subprocess.run([sys.executable, '-X', 'utf8', str(hook_py)], input=ev, env=env2, capture_output=True, encoding='utf-8', timeout=8)
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout) == {}, res.stdout
        h2 = wait_health(p2)
        assert h2 and h2.get('version') == r.VERSION, h2
    finally:
        stop_port_owner(p2)

    # 3. Windows 8.3 short-path regression (GitHub Actions RUNNER~1 Temp path)
    if os.name == 'nt':
        import ctypes
        long_dir = tmp / 'long_runner_name_dir' / 'paper'
        long_dir.mkdir(parents=True)
        long_main = long_dir / 'main.tex'
        long_main.write_text('\\documentclass{article}\n\\begin{document}\nShort path before.\n\\end{document}\n', 'utf-8')
        buf = ctypes.create_unicode_buffer(512)
        if ctypes.windll.kernel32.GetShortPathNameW(str(long_main), buf, 512):
            short_main = Path(buf.value)
            with patch.object(r, 'DATA', data):
                tok = r.begin_edit(short_main)
                long_main.write_text(long_main.read_text('utf-8').replace('before', 'after'), 'utf-8')
                rec = r.finish_edit(short_main, tok)
                assert rec and rec['id'] == tok and rec['changes'], f'8.3 short path review failed: {rec}'
                prev = r.sidebar_review(short_main)
                assert prev and prev['id'] == tok, prev
    print('MCP --mcp auto-start, outliving stdio exit, SessionStart hook wake, and 8.3 short-path: OK')

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as folder:
        cold_start(Path(folder))
        run(Path(folder))
        test_autostart_and_session_hook(Path(folder))
