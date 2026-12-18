"""Two-phase local LaTeX review. No network, shell execution or browser launch."""
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import zlib

MAX_BYTES = 4 * 1024 * 1024
DOC = re.compile(r'(?m)^\s*\\documentclass\b')
INCLUDE = re.compile(r'\\(?:input|include)\s*\{([^{}]+)\}')
HEADERS = re.compile(r'^\*\*\* (?:Update File|Add File|Delete File|Move to):\s*(.+)$', re.M)
TEX = re.compile(r'''(?i)["']([^"'\r\n]+?\.tex)["']|(?<![\w.])([^\s"'|<>();,=]+?\.tex)\b''')

def data_path():
    if os.environ.get('LATEX_READER_DESKTOP_DATA'):
        return Path(os.environ['LATEX_READER_DESKTOP_DATA'])
    cfg = json.loads((Path(__file__).resolve().parents[1]/'.mcp.json').read_text('utf-8'))
    reader = Path(cfg['mcpServers']['latex_reader']['args'][2])
    return reader.resolve().parents[1]/'.desktop-data'

def digest(*parts):
    return hashlib.sha256(json.dumps(parts,ensure_ascii=False).encode()).hexdigest()[:32]

def resolve_file(raw, base):
    if not raw or raw.replace('\\','/').startswith('//') or '\x00' in raw:
        return None
    if (base / raw).is_symlink():
        return None
    p = (base / raw).resolve()
    if p.suffix.lower()=='.tex' and not str(p).startswith('\\\\'):
        return p

def candidates(event):
    args = event.get('tool_input') or {}
    if isinstance(args,str):
        args = {'command':args}
    text = args.get('command') or args.get('cmd') or args.get('patch') or ''
    if isinstance(text,list):
        text = '\n'.join(str(x) for x in text)
    if not isinstance(text,str):
        return set()
    base = Path(event['cwd'])
    if args.get('workdir'):
        base = base / args['workdir']
    names = HEADERS.findall(text)
    if not names:
        names = [args.get(k) for k in ('file_path','path','file','filename')]
        if '.tex' in text.lower():
            names += [a or b for a,b in TEX.findall(text)]
    result = set()
    for name in names[:80]:
        if not isinstance(name,str) or not name.strip().lower().endswith('.tex'):
            continue
        try:
            path = resolve_file(name.strip(),base)
            if path:
                result.add(path)
        except (OSError,ValueError):
            continue
    return result

def read(path):
    try:
        if path.stat().st_size<=MAX_BYTES and path.is_file():
            return path.read_text('utf-8-sig')
    except FileNotFoundError:
        return ''
    except (OSError,UnicodeError):
        pass
    return None

def main_file(src,cwd):
    if DOC.search(read(src) or ''):
        return src
    def includes(file, root, seen):
        if file in seen or len(seen)>100 or not file.is_relative_to(root):
            return False
        seen.add(file)
        code = re.sub(r'(?m)(?<!\\)%.*$', '', read(file) or '')
        for name in INCLUDE.findall(code):
            name = name.strip()
            name = name if name.lower().endswith('.tex') else name+'.tex'
            p = resolve_file(name,root)
            if not p or not p.exists():
                p = resolve_file(name,file.parent)
            if p and (p==src or includes(p,root,seen)):
                return True
        return False
    for directory in list(src.parents)[:6]:
        if not directory.is_relative_to(cwd) and directory!=src.parent:
            break
        mains = sorted((p for p in directory.glob('*.tex') if not p.is_symlink()),key=lambda p:p.name.lower()!='main.tex')
        for file in mains[:80]:
            if file!=src and DOC.search(read(file) or '') and includes(file,directory,set()):
                return file
    return src

def connect(data):
    data.mkdir(parents=True,exist_ok=True)
    db = sqlite3.connect(data/'reviews.sqlite',timeout=3)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS pending(call TEXT,path TEXT,old BLOB,stamp REAL,PRIMARY KEY(call,path));
    CREATE TABLE IF NOT EXISTS changes(id TEXT,main TEXT,path TEXT,old BLOB,new BLOB,stamp REAL,PRIMARY KEY(id,path));
    CREATE INDEX IF NOT EXISTS by_main ON changes(main,stamp);
    """)
    return db

def process(event,data):
    phase = event.get('hook_event_name')
    if phase not in ('PreToolUse','PostToolUse') or not event.get('tool_use_id'):
        return
    paths = candidates(event)
    if not paths and (phase=='PreToolUse' or not (data/'reviews.sqlite').exists()):
        return
    session = event.get('session_id','')
    turn = event.get('turn_id') or event['tool_use_id']
    call = digest(session,turn,event['tool_use_id'])
    db = connect(data)
    now = time.time()
    ids = set()
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            if phase=='PreToolUse':
                db.execute('DELETE FROM pending WHERE stamp<?',(now-86400,))
                db.execute('DELETE FROM changes WHERE stamp<?',(now-30*86400,))
                for p in paths:
                    prev = read(p)
                    if prev is not None:
                        db.execute('INSERT OR IGNORE INTO pending VALUES (?,?,?,?)',(call,str(p),zlib.compress(prev.encode()),now))
                return
            rows = db.execute('SELECT path,old FROM pending WHERE call=?',(call,)).fetchall()
            db.execute('DELETE FROM pending WHERE call=?',(call,))
            for raw,old in rows:
                path = Path(raw)
                if path.is_symlink() or path.resolve()!=path:
                    continue
                new = read(path)
                if new is None or zlib.decompress(old)==new.encode():
                    continue
                main = main_file(path,Path(event['cwd']).resolve())
                key = digest(session,turn,str(main))
                db.execute("""INSERT INTO changes VALUES(?,?,?,?,?,?)
                   ON CONFLICT(id,path) DO UPDATE SET new=excluded.new,stamp=excluded.stamp""",
                   (key,str(main),raw,old,zlib.compress(new.encode()),now))
                db.execute('DELETE FROM changes WHERE id=? AND old=new',(key,))
                if db.execute('SELECT 1 FROM changes WHERE id=?',(key,)).fetchone():
                    ids.add(key)
    finally:
        db.close()
    if ids:
        notice = ('LaTeX Reader detected actual TeX changes. After completing the edits and before replying, '
                  'review each paper once using the explicit edit_id if available, otherwise these review IDs. '
                  'Skip no_snapshot results or declined reviews. Show the review_latex_changes panel.url in the visible '
                  'in-app browser. Only if absent call open_latex_reader. Fall back to the inline card if needed. '
                  'Never publish a localhost link or launch a separate window. review_id: '+', '.join(sorted(ids)))
        return {'hookSpecificOutput':{'hookEventName':'PostToolUse','additionalContext':notice}}

def latest_reviews(data,main=None):
    """Only the newest turn per paper. Pending snapshots never trigger a reload."""
    if not (data/'reviews.sqlite').is_file():
        return []
    db = sqlite3.connect(data/'reviews.sqlite',timeout=2)
    try:
        if main is not None:
            return db.execute('SELECT main,id,stamp FROM changes WHERE main=? ORDER BY stamp DESC LIMIT 1',
                              (str(main),)).fetchall()
        return db.execute('''SELECT main,id,MAX(stamp) AS newest FROM changes
                             GROUP BY main ORDER BY newest DESC''').fetchall()
    finally:
        db.close()

def get_review(data,key=None,main=None):
    if not (data/'reviews.sqlite').is_file():
        return
    db = sqlite3.connect(data/'reviews.sqlite',timeout=2)
    try:
        if not key and main:
            row = db.execute('SELECT id FROM changes WHERE main=? ORDER BY stamp DESC LIMIT 1',(str(main),)).fetchone()
            key = row[0] if row else None
        rows = db.execute('SELECT main,path,old,new,stamp FROM changes WHERE id=? ORDER BY path',(key,)).fetchall()
    finally:
        db.close()
    if not rows or (main and str(main)!=rows[0][0]):
        return
    root = Path(rows[0][0]).parent
    changes = {Path(p).relative_to(root).as_posix():(zlib.decompress(a).decode(),zlib.decompress(b).decode()) for _,p,a,b,_ in rows}
    return dict(id=key,main=rows[0][0],stamp=max(r[4] for r in rows),changes=changes)

def hunks(record):
    result = []
    left = 48000
    for file,(before,after) in record['changes'].items():
        a,b = before.splitlines(keepends=True),after.splitlines(keepends=True)
        for tag,i,j,k,l in difflib.SequenceMatcher(None,a,b,autojunk=len(a)>2000).get_opcodes():
            if tag=='equal':
                continue
            old,new = ''.join(a[i:j]),''.join(b[k:l])
            if left<=0 or len(result)>=100:
                return result,True
            clipped = len(old)+len(new)>left
            result.append(dict(file=file,line=k+1,originalLine=i+1,old=old[:left],new=new[:max(0,left-len(old))]))
            left-=len(old)+len(new)
            if clipped:
                return result,True
    return result,False

if __name__=='__main__':
    try:
        output = process(json.load(sys.stdin),data_path())
        print(json.dumps(output or {},ensure_ascii=True))
    except Exception as exc:
        print(json.dumps({'systemMessage':'LaTeX Reader snapshot unavailable: '+type(exc).__name__}))
