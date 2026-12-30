"""Exercise the packaged desktop hooks and MCP UI outside any project rules."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import reader
from plugin.hooks import review

PLUGIN = Path(os.environ.get('LR_TEST_PLUGIN',Path(__file__).parent/'plugin')).resolve()

def exercise(tmp):
    data = tmp/'isolated'
    paper = tmp/'中文 项目'
    child = paper/'sections'/'intro.tex'
    child.parent.mkdir(parents=True)
    main = paper/'main.tex'
    main.write_text('\\documentclass{article}\n\\begin{document}\n\\section{摘要}\n\\input{sections/intro}\n\\end{document}\n','utf-8')
    child.write_text('第一次修改前。\n','utf-8')
    env = dict(os.environ,PLUGIN_ROOT=str(PLUGIN),LATEX_READER_DESKTOP_DATA=str(data))
    handlers = json.loads((PLUGIN/'hooks/hooks.json').read_text('utf8'))['hooks']
    def invoke(phase,num,cmd,tool='apply_patch',turn='one'):
        spec = handlers[phase][0]['hooks'][0]
        event = dict(cwd=str(paper),hook_event_name=phase,session_id='test',turn_id=turn,
                     tool_name=tool,tool_use_id=str(num),tool_input={'command':cmd})
        args = ['powershell.exe','-NoProfile','-NonInteractive','-Command',spec['commandWindows']] if os.name=='nt' else [sys.executable,str(PLUGIN/'hooks/review.py')]
        proc = subprocess.run(args,cwd=paper,env=env,input=json.dumps(event),capture_output=True,encoding='utf8',timeout=10)
        assert proc.returncode==0,proc.stderr
        result=json.loads(proc.stdout)
        assert not result.get('systemMessage'),result
        return result.get('hookSpecificOutput',{}).get('additionalContext','')
    patch='*** Begin Patch\n*** Update File: sections/intro.tex\n@@\n-before\n+after\n*** End Patch'
    pre,post='PreToolUse','PostToolUse'
    assert not invoke(pre,1,patch)
    child.write_text('第一次修改后。\n','utf8')
    key=invoke(post,1,patch).split('review_id: ')[1]
    assert not invoke(post,1,patch)
    shell="Set-Content -LiteralPath 'sections/intro.tex' -Value 'example'"
    invoke(pre,2,shell,'Bash')
    child.write_text('第二次修改后，目标函数为 $x^2$。\n','utf8')
    assert key==invoke(post,2,shell,'Bash').split('review_id: ')[1]
    item=review.get_review(data,key)
    assert item['main']==str(main.resolve())
    assert item['changes']['sections/intro.tex']==('第一次修改前。\n','第二次修改后，目标函数为 $x^2$。\n')
    invoke(pre,3,patch)
    assert not invoke(post,3,patch)
    invoke(pre,4,patch,turn='next')
    child.write_text('第三次修改后。\n','utf8')
    next_key=invoke(post,4,patch,turn='next').split('review_id: ')[1]
    assert next_key!=key and reader.review_preview(item)['stale']
    invoke(pre,5,patch,turn='next')
    child.write_text('第二次修改后，目标函数为 $x^2$。\n','utf8')
    assert not invoke(post,5,patch,turn='next') and not review.get_review(data,next_key)
    assert not invoke(pre,6,'Get-Content README.md','Bash')
    print('PASS: installed hooks, unrelated command, nested main, two edits, no-op, turn isolation, revert')
    cfg=dict(command=sys.executable,args=['-X','utf8',reader.__file__,'--mcp'])
    if 'LR_TEST_PLUGIN' in os.environ:
        cfg=json.loads((PLUGIN/'.mcp.json').read_text('utf8'))['mcpServers']['latex_reader']
        assert Path(cfg['args'][2]).resolve()==Path(reader.__file__).resolve()
        assert json.loads((PLUGIN/'.codex-plugin/plugin.json').read_text('utf8'))['version']==reader.VERSION
    reader.DATA=reader.viewer.DEFAULT_DATA_DIR=data
    reader.store.save_app_state(data,str(main))
    reader.PORT=0
    service=reader.start()
    reader.URL='http://127.0.0.1:'+str(service.server_port)
    env['LATEX_READER_DESKTOP_PORT']=str(service.server_port)
    with subprocess.Popen([cfg['command'],*cfg['args']],cwd=paper,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,encoding='utf8') as proc:
        def rpc(method,params,idx):
            req={'jsonrpc':'2.0','method':method,'params':params}
            if idx:
                req['id']=idx
            print(json.dumps(req),file=proc.stdin,flush=True)
            if idx:
                response=json.loads(proc.stdout.readline())
                assert 'result' in response,response
                return response['result']
        rpc('initialize',dict(protocolVersion='2025-06-18',capabilities={},clientInfo={'name':'test','version':'1'}),1)
        rpc('notifications/initialized',{},0)
        tools={t['name']:t for t in rpc('tools/list',{},2)['tools']}
        for name in ('begin_latex_edit','review_latex_changes','open_latex_reader',
                     'set_active_latex_paper','read_latex_comments','reply_latex_comment'):
            hints=tools[name]['annotations']
            assert hints['readOnlyHint'] is (name=='read_latex_comments'),name
            assert hints['openWorldHint'] is False and hints['destructiveHint'] is False,name
        print('PASS: MCP annotations for all six local tools')
        tool=tools['review_latex_changes']
        uri=tool['_meta']['ui']['resourceUri']
        ui=rpc('resources/read',dict(uri=uri),3)['contents'][0]
        assert ui['mimeType']=='text/html;profile=mcp-app' and '审阅本轮修改' in ui['text']
        rv=rpc('tools/call',dict(name=tool['name'],arguments={'review_id':key}),4)
        assert rv['structuredContent']['panel']['url']==reader.URL+'/ui.html',rv
        assert not rv.get('isError') and rv['structuredContent']['changeCount']==1,rv.get('content')
        assert rv['_meta']['review']['hunks'][0]['old'].startswith('第一次修改前')
        independent=tmp/'直接保存'/'main.tex'
        independent.parent.mkdir()
        independent.write_text('\\documentclass{article}\n\\begin{document}\n初稿。\n\\end{document}\n','utf8')
        args={'tex_path':str(independent)}
        def tool_call(name,params,idx):
            return rpc('tools/call',dict(name=name,arguments=params),idx)
        begin=tool_call('begin_latex_edit',args,5)
        assert 'structuredContent' in begin,begin
        edit=begin['structuredContent']
        independent.write_text(independent.read_text('utf8').replace('初稿','中间稿'),'utf8')
        reader.diff.sync_latest_snapshots(data,independent)
        independent.write_text(independent.read_text('utf8').replace('中间稿','定稿'),'utf8')
        saved=tool_call('review_latex_changes',args,6)
        assert saved['structuredContent']['saveOnly']
        assert saved['_meta']['review']['hunks'][0]['old']=='中间稿。\n'
        end=tool_call('review_latex_changes',edit,7)
        assert not end['structuredContent']['saveOnly']
        h=end['_meta']['review']['hunks'][0]
        assert h['old']=='初稿。\n' and h['new']=='定稿。\n'
        assert tool_call('review_latex_changes',edit,8)['structuredContent']==end['structuredContent']
        unchanged=tool_call('begin_latex_edit',args,9)['structuredContent']
        assert not tool_call('review_latex_changes',unchanged,10)['structuredContent']['ok']
        reader.DATA=data
        reader.sidebar_review(independent,True)
        print('PASS: real MCP without hooks, last save, edit baseline, retry, no-op')
        proc.stdin.close()
        proc.wait(timeout=8)
    print('PASS: packaged MCP tools/list, resources/read, review result, widget metadata')
    reader.store.save_app_state(data,str(main))
    client=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        body=json.dumps({'name':'app_load_paper','arguments':{'tex_path':str(main)}}).encode()
        req=urllib.request.Request(reader.URL+'/api/tool',body,{'Content-Type':'application/json'})
        result=json.load(client.open(req))
        assert result['review']==rv['_meta']['review']
        reader.LOCK.acquire()
        try:
            body=json.dumps({'name':'app_review_preview'}).encode()
            req=urllib.request.Request(reader.URL+'/api/tool',body,{'Content-Type':'application/json'})
            assert json.load(client.open(req,timeout=2))['review']==result['review']
        finally:
            reader.LOCK.release()
        print('PASS: review is available even when paper parsing is blocked')
        print('PASS: identical in-app review and widget, temporary isolated paper')
        other=tmp/'另一个项目'/'main.tex'
        other.parent.mkdir()
        other.write_text('\\documentclass{article}\n\\begin{document}\n原始内容。\n\\end{document}\n','utf8')
        cmd=f"Set-Content -LiteralPath '{other}' -Value 'example'"
        invoke(pre,7,cmd,'Bash')
        other.write_text(other.read_text('utf8').replace('原始内容','另一篇论文的修改'),'utf8')
        other_key=invoke(post,7,cmd,'Bash').split('review_id: ')[1]
        def query(name,path):
            body=json.dumps({'name':'app_'+name,'arguments':{'tex_path':str(path)}}).encode()
            req=urllib.request.Request(reader.URL+'/api/tool',body,{'Content-Type':'application/json'})
            return json.load(client.open(req,timeout=5))
        tick=query('check_mtime',main)
        assert tick['diffRev']==result['diffRev'] and Path(tick['activeTex']).resolve()==main.resolve()
        assert tick['otherReviews']==[{'texPath':str(other.resolve()),'name':'另一个项目/main.tex'}]
        assert query('load_paper',other)['review']['id']==other_key!=key
        if '--preview' not in sys.argv:
            assert query('mark_reviewed',other)['review'] is None
            assert query('load_paper',other)['review'] is None
            assert not query('check_mtime',main)['otherReviews']
        assert query('load_paper',main)['review']['id']==key
        print('PASS: independent reviews across two projects named main.tex')
        if '--preview' in sys.argv:
            print(reader.URL+'/ui.html',flush=True)
            import time
            time.sleep(160)
    finally:
        service.shutdown()
        service.server_close()

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as folder:
        exercise(Path(folder))
