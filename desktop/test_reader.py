"""Exercise real HTTP and MCP transports without writing to an existing paper."""
import subprocess
import json
import os
import socket
import sys
from pathlib import Path
import tempfile
from unittest.mock import patch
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
        assert found['texPath']==str(main) and r.store.load_app_state(r.DATA)==before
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
    def call(name, **args):
        body = json.dumps(dict(name='app_'+name,arguments={'tex_path':str(main),**args})).encode()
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
                if folder==main.parent: raise PermissionError()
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
    finally:
        srv.shutdown()
        srv.server_close()

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as folder:
        cold_start(Path(folder))
        run(Path(folder))
