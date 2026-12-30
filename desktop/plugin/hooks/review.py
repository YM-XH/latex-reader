"""Two-phase local LaTeX review. No network, shell execution or browser launch."""
import difflib
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import zlib

MAX_BYTES = 4 * 1024 * 1024
DOC = re.compile(r'(?m)^[\s\ufeff]*\\documentclass\b')
INCLUDE = re.compile(r'\\(?:input|include)\s*\{([^{}]+)\}')
HEADERS = re.compile(r'^\*\*\* (?:Update File|Add File|Delete File|Move to):\s*(.+)$', re.M)
TEX = re.compile(r'''(?i)["']([^"'\r\n]+?\.tex)["']|(?<![\w.])([^\s"'|<>();,=]+?\.tex)\b''')

def data_path():
    if os.environ.get('LATEX_READER_DESKTOP_DATA'):
        return Path(os.environ['LATEX_READER_DESKTOP_DATA'])
    return Path.home() / '.local' / 'share' / 'latex-reader'


def _paper_key(paper_dir):
    return hashlib.sha1(str(paper_dir.resolve()).lower().encode('utf-8')).hexdigest()[:12]


def _atomic_write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.write_text(text, encoding='utf-8')
    os.replace(tmp, path)


def _safe_child(base, rel):
    root = base.resolve()
    cand = (root / rel).resolve()
    try:
        cand.relative_to(root)
    except ValueError:
        return None
    return cand


def _collect_tex_files(main):
    paper_dir = main.parent.resolve()
    found = {main.name}
    seen = set()

    def walk(cur, depth):
        if depth > 8 or cur in seen or not cur.is_file():
            return
        seen.add(cur)
        try:
            found.add(cur.relative_to(paper_dir).as_posix())
        except ValueError:
            pass
        code = re.sub(r'(?m)(?<!\\)%.*$', '', read(cur) or '')
        for raw in INCLUDE.findall(code):
            name = raw.strip()
            name = name if name.lower().endswith('.tex') else name + '.tex'
            nxt = resolve_file(name, paper_dir)
            if not nxt or not nxt.is_file():
                nxt = resolve_file(name, cur.parent)
            if nxt and nxt.is_relative_to(paper_dir):
                walk(nxt, depth + 1)

    walk(main.resolve(), 0)
    return sorted(found)


def sync_shared_baseline(data, main, key, changes, stamp):
    """Mirror a Codex review turn into the shared Antigravity/Codex baselines directory."""
    resolved_main = Path(main).resolve()
    paper_dir = resolved_main.parent.resolve()
    root = Path(data).expanduser().resolve() / 'baselines' / _paper_key(paper_dir)
    latest_dir = root / 'latest'
    review_dir = root / 'review'
    turn_dir = root / 'turn'
    meta_path = root / 'meta.json'

    meta = {
        'paperDir': str(paper_dir),
        'mainTex': str(resolved_main),
        'preferredMode': 'auto',
        'aiRevision': 0,
        'lastAiEditTs': 0.0,
        'lastAiEditAt': None,
        'lastAiConvId': None,
        'lastAiTurnId': None,
        'reviewMarkedAt': None,
        'reviewMarkedTs': 0.0,
        'turnStartedAt': None,
    }
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                meta.update(loaded)
        except Exception:
            pass

    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')
    all_rels = _collect_tex_files(resolved_main)

    if changes:
        has_review = review_dir.is_dir() and any(p.is_file() for p in review_dir.rglob('*'))
        if not has_review:
            for rel in all_rels:
                dst = _safe_child(review_dir, rel)
                if not dst:
                    continue
                if rel in changes:
                    _atomic_write_text(dst, changes[rel][0])
                else:
                    src = _safe_child(paper_dir, rel)
                    txt = read(src) if src else None
                    if txt is not None:
                        _atomic_write_text(dst, txt)
        else:
            for rel, (old_txt, _) in changes.items():
                dst = _safe_child(review_dir, rel)
                if dst and not dst.is_file():
                    _atomic_write_text(dst, old_txt)

        new_turn = (meta.get('lastAiTurnId') != key) or not (turn_dir.is_dir() and any(p.is_file() for p in turn_dir.rglob('*')))
        if new_turn:
            shutil.rmtree(turn_dir, ignore_errors=True)
            turn_dir.mkdir(parents=True, exist_ok=True)
            for rel in all_rels:
                dst = _safe_child(turn_dir, rel)
                if not dst:
                    continue
                if rel in changes:
                    _atomic_write_text(dst, changes[rel][0])
                else:
                    src = _safe_child(paper_dir, rel)
                    txt = read(src) if src else None
                    if txt is not None:
                        _atomic_write_text(dst, txt)
            latest_figs = latest_dir / 'figures.json'
            if latest_figs.is_file():
                try:
                    raw_figs = latest_figs.read_text(encoding='utf-8')
                    _atomic_write_text(turn_dir / 'figures.json', raw_figs)
                    if not (review_dir / 'figures.json').is_file():
                        _atomic_write_text(review_dir / 'figures.json', raw_figs)
                except OSError:
                    pass
            meta['turnStartedAt'] = now_iso
        else:
            for rel, (old_txt, _) in changes.items():
                dst = _safe_child(turn_dir, rel)
                if dst and not dst.is_file():
                    _atomic_write_text(dst, old_txt)

        for rel, (_, new_txt) in changes.items():
            lat = _safe_child(latest_dir, rel)
            if lat:
                _atomic_write_text(lat, new_txt)

        if new_turn or meta.get('preferredMode') in {'auto', 'git', None, ''}:
            meta['preferredMode'] = 'auto'
        meta['mainTex'] = str(resolved_main)
        meta['lastAiTurnId'] = key
        meta['lastAiEditTs'] = float(stamp)
        meta['lastAiEditAt'] = now_iso
        meta['aiRevision'] = int(meta.get('aiRevision') or 0) + 1
        _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))
    else:
        for rel in all_rels:
            src = _safe_child(paper_dir, rel)
            lat = _safe_child(latest_dir, rel)
            txt = read(src) if src else None
            if lat and txt is not None:
                _atomic_write_text(lat, txt)
        if meta.get('lastAiTurnId') == key and turn_dir.is_dir():
            shutil.rmtree(turn_dir, ignore_errors=True)
        meta['aiRevision'] = int(meta.get('aiRevision') or 0) + 1
        _atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2))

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
            return path.read_text('utf-8')
    except FileNotFoundError:
        return ''
    except (OSError,UnicodeError):
        pass
    return None

def main_file(src,cwd):
    src = Path(src).resolve()
    cwd = Path(cwd).resolve()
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

def _ensure_reader_service(data):
    """Best-effort wake of the local Codex Desktop HTTP viewer on SessionStart."""
    if os.environ.get('LATEX_READER_DISABLE_AUTO_SERVER', '').strip().lower() in {'1', 'true', 'yes'}:
        return
    default_data = Path.home() / '.local' / 'share' / 'latex-reader'
    force = os.environ.get('LATEX_READER_FORCE_AUTO_SERVER', '').strip().lower() in {'1', 'true', 'yes'}
    if not force and Path(data).resolve() != default_data.resolve():
        return
    try:
        port = int(os.environ.get('LATEX_READER_DESKTOP_PORT', '18765'))
    except ValueError:
        port = 18765
    if port <= 0:
        return
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=0.15):
            return
    except OSError:
        pass
    reader_py = None
    plugin_root = Path(__file__).resolve().parents[1]
    mcp_cfg = plugin_root / '.mcp.json'
    if mcp_cfg.is_file():
        try:
            cfg = json.loads(mcp_cfg.read_text('utf-8'))
            args = ((cfg.get('mcpServers') or {}).get('latex_reader') or {}).get('args') or []
            for a in args:
                if isinstance(a, str) and a.lower().endswith('reader.py'):
                    cand = Path(a)
                    if cand.is_file():
                        reader_py = cand
                        break
        except Exception:
            pass
    if reader_py is None:
        cand = plugin_root.parent / 'reader.py'
        if cand.is_file():
            reader_py = cand
    if reader_py is None:
        return
    cmd = [sys.executable, '-X', 'utf8', str(reader_py), '--no-browser']
    env = dict(os.environ, LATEX_READER_DESKTOP_PORT=str(port))
    try:
        Path(data).mkdir(parents=True, exist_ok=True)
        with (Path(data) / 'panel-errors.log').open('ab') as log:
            if os.name == 'nt':
                no_win = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
                new_grp = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
                breakaway = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
                base_flags = no_win | new_grp
                for flags in (base_flags | breakaway, base_flags):
                    try:
                        subprocess.Popen(
                            cmd, env=env, cwd=reader_py.parent.parent,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                            close_fds=True, creationflags=flags,
                        )
                        return
                    except OSError:
                        if flags == base_flags:
                            return
            else:
                subprocess.Popen(
                    cmd, env=env, cwd=reader_py.parent.parent,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                    close_fds=True, start_new_session=True,
                )
    except Exception:
        pass


def process(event,data):
    phase = event.get('hook_event_name')
    if phase == 'SessionStart':
        _ensure_reader_service(data)
        return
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
    touched = {}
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
                touched[key] = main
                if db.execute('SELECT 1 FROM changes WHERE id=?',(key,)).fetchone():
                    ids.add(key)
    finally:
        db.close()
    for key, main in touched.items():
        try:
            rec = get_review(data, key=key, main=main)
            sync_shared_baseline(data, main, key, rec['changes'] if rec else {}, rec['stamp'] if rec else now)
        except Exception:
            pass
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
                              (str(Path(main).resolve()),)).fetchall()
        return db.execute('''SELECT main,id,MAX(stamp) AS newest FROM changes
                             GROUP BY main ORDER BY newest DESC''').fetchall()
    finally:
        db.close()

def get_review(data,key=None,main=None):
    if not (data/'reviews.sqlite').is_file():
        return
    resolved_main = str(Path(main).resolve()) if main is not None else None
    db = sqlite3.connect(data/'reviews.sqlite',timeout=2)
    try:
        if not key and resolved_main:
            row = db.execute('SELECT id FROM changes WHERE main=? ORDER BY stamp DESC LIMIT 1',(resolved_main,)).fetchone()
            key = row[0] if row else None
        rows = db.execute('SELECT main,path,old,new,stamp FROM changes WHERE id=? ORDER BY path',(key,)).fetchall()
    finally:
        db.close()
    if not rows or (resolved_main and resolved_main!=rows[0][0]):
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
