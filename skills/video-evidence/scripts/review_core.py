"""Versioned state, evidence, budgets and local retrieval for video_review."""
from __future__ import annotations
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get('VIDEO_EVIDENCE_STATE', '.video-evidence')).expanduser().resolve()
TMP = ROOT / 'tmp'
RUNS = ROOT / 'runs'
CACHE = ROOT / 'cache'
VERSION = 2
GiB = 1024 ** 3
GB = 10 ** 9
os.environ['PYTHONIOENCODING'] = 'utf-8'
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, 'reconfigure'):
        stream.reconfigure(encoding='utf-8', errors='replace')
def now():
    return datetime.now(timezone.utc).isoformat()


def dump(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.writing')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def read(path: Path, default=None):
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else default


def digest(value):
    data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def fingerprint(path: Path):
    """Sampled identity; explicitly not a full-file cryptographic integrity proof."""
    stat = path.stat()
    h = hashlib.sha256(str((stat.st_size, stat.st_mtime_ns)).encode())
    with path.open('rb') as source:
        for i in range(16):
            source.seek(max(0, int((stat.st_size - 65536) * i / 15)))
            h.update(source.read(65536))
    return {'algorithm': 'size-mtime-16x64KiB-sha256', 'value': h.hexdigest(), 'bytes': stat.st_size}


def tree_bytes(path: Path):
    total = 0
    if path.exists():
        for folder, dirs, files in os.walk(path, followlinks=False):
            dirs[:] = [d for d in dirs if not is_link(Path(folder) / d)]
            for name in files:
                item = Path(folder) / name
                if not is_link(item):
                    total += item.stat().st_size
    return total


def is_link(path: Path):
    return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)


def process_alive(pid):
    if not pid:return False
    if os.name=='nt':
        import ctypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.restype=ctypes.c_void_p
        handle=kernel.OpenProcess(0x1000,False,int(pid))
        if not handle:return ctypes.get_last_error()==5
        code=ctypes.c_ulong()
        kernel.GetExitCodeProcess(ctypes.c_void_p(handle),ctypes.byref(code))
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return code.value==259
    try:os.kill(int(pid),0);return True
    except ProcessLookupError:return False


def require_idle(run):
    if run.data['status']=='running' and process_alive(run.data.get('worker_pid')):
        raise ReviewError('run_busy','index worker is active; wait or cancel before changing evidence')


class ReviewError(RuntimeError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


class Budget:
    def __init__(self, paths, limit=5 * GB):
        self.paths = [Path(p) for p in paths]
        self.limit = int(limit)
        self.peak = 0
        self._last = 0
        self._used = 0

    def guard(self, extra=0, force=False):
        if extra or force or time.monotonic() - self._last > 2:
            self._used = sum(tree_bytes(p) for p in self.paths)
            self._last = time.monotonic()
        self.peak = max(self.peak, self._used + extra)
        if self._used + extra > self.limit:
            raise ReviewError('budget_exceeded', f'run budget {self.limit} bytes reached')
        free = shutil.disk_usage(ROOT).free
        if free < extra + 512 * 1024 ** 2:
            raise ReviewError('disk_low', 'state volume needs at least 512 MiB working reserve')


class Run:
    def __init__(self, run_id):
        if not re.fullmatch(r'[0-9A-Za-z_-]{6,100}', run_id):
            raise ReviewError('invalid_run_id', 'use the returned run ID, not a path')
        self.id = run_id
        self.out = RUNS / run_id
        self.cache = CACHE / run_id
        self.manifest_path = self.out / 'manifest.json'
        self.data = read(self.manifest_path)
        if self.data is None:
            raise ReviewError('run_missing', run_id)
        self.budget = Budget([self.out, self.cache], min(self.data['budget_bytes'], 5 * GB))

    @classmethod
    def create(cls, source, limit=5 * GB, **settings):
        # Unique output version; prior runs are never overwritten.
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '_' + digest(str(source))[:8]
        suffix = 0
        initial = run_id
        while (RUNS / run_id).exists():
            suffix += 1
            run_id = f'{initial}_{suffix}'
        out = RUNS / run_id
        cache = CACHE / run_id
        out.mkdir(parents=True)
        cache.mkdir(parents=True)
        dump(out / 'manifest.json', {
            'schema_version': VERSION, 'run_id': run_id, 'source': str(source),
            'created_at': now(), 'updated_at': now(), 'status': 'pending',
            'budget_bytes': int(limit), 'settings': settings, 'stages': {},
            'access': [], 'chunks': [], 'models': [], 'warnings': [],
            'network_policy': {'model_api': False, 'url_acquisition': False},
        })
        return cls(run_id)

    def save(self):
        self.data['updated_at'] = now()
        self.data['disk_peak_bytes'] = max(self.data.get('disk_peak_bytes', 0), self.budget.peak)
        dump(self.manifest_path, self.data)

    def check(self):
        self.budget.guard()
        if (self.out / 'cancel.request').exists():
            raise ReviewError('cancelled', 'cancel requested; completed chunks are retained')

    def stage(self, name, status, **detail):
        self.data['stages'][name] = {'status': status, **detail}
        self.save()

    def evidence(self, kind, start, end, text='', path=None, confidence=None, provenance=None, revision=1):
        payload = {'kind': kind, 'start': round(float(start), 4), 'end': round(float(end), 4),
                   'text': text, 'path': path.relative_to(self.out).as_posix() if path else None,
                   'provenance': provenance or {}, 'revision': revision}
        payload['content_hash'] = digest(path.read_bytes() if path else text)
        eid = 'EV_' + digest(payload)[:20]
        return {'id': eid, **payload, 'confidence': confidence, 'processed': True,
                'selected': False, 'viewed': False, 'reviewed': False}

    def all_evidence(self):
        return read(self.out / 'evidence.json', [])

    def add_evidence(self, items):
        items_by_id = {e['id']: e for e in self.all_evidence()}
        for item in items:
            old = items_by_id.get(item['id'], {})
            for key in ('selected', 'viewed', 'reviewed'):
                item[key] = bool(item.get(key) or old.get(key))
            items_by_id[item['id']] = item
        dump(self.out / 'evidence.json', list(items_by_id.values()))


def chunk_plan(duration, core=300, overlap=20):
    return [{'id': i, 'start': i * core, 'end': min(duration, (i + 1) * core),
             'input_start': max(0, i * core - overlap),
             'input_end': min(duration, (i + 1) * core + overlap), 'status': 'pending'}
            for i in range(math.ceil(duration / core))]


def terms(text):
    lower = str(text).lower()
    values = re.findall(r'[a-z0-9]+', lower)
    for block in re.findall(r'[\u3400-\u9fff]+', lower):
        values.extend(block[i:i+n] for n in (2, 3) for i in range(max(0, len(block)-n+1)))
        if len(block) == 1:
            values.append(block)
    return ' '.join(dict.fromkeys(values))


def build_db(run: Run):
    path = run.out / 'index.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript('DROP TABLE IF EXISTS evidence; DROP TABLE IF EXISTS search; '
                         'CREATE TABLE evidence(id TEXT PRIMARY KEY, kind TEXT, start REAL, end REAL, text TEXT, path TEXT); '
                         'CREATE VIRTUAL TABLE search USING fts5(id UNINDEXED, terms);')
        for e in run.all_evidence():
            db.execute('INSERT INTO evidence VALUES(?,?,?,?,?,?)',
                       (e['id'], e['kind'], e['start'], e['end'], e['text'], e['path']))
            if e['text']:
                db.execute('INSERT INTO search VALUES(?,?)', (e['id'], terms(e['text'])))
        db.execute('CREATE INDEX time_index ON evidence(start,end)')


def retrieve(run: Run, question, at=None, limit=12):
    evidence = run.all_evidence()
    if at is not None:
        hits = [e for e in evidence if e['start'] <= at + 2 and e['end'] >= at - 2]
        return hits, 'time'
    if re.search(r'全文|全片|整个|总体|概括|总结|summary|overview', question, re.I):
        # Every core is represented, not only top-k early hits.
        return evidence, 'overview'
    tokens = terms(question).split()
    ids = []
    if tokens:
        match = ' OR '.join('"' + t.replace('"', '""') + '"' for t in tokens[:80])
        with sqlite3.connect(run.out / 'index.sqlite') as db:
            ids = [row[0] for row in db.execute(
                'SELECT id FROM search WHERE search MATCH ? ORDER BY bm25(search) LIMIT ?', (match, limit))]
    by_id = {e['id']: e for e in evidence}
    hits = [by_id[i] for i in ids]
    if not hits and re.search(r'画面|按钮|图表|颜色|动作|弹窗|镜头|visual|screen|button',question,re.I):
        # Visual-only concepts may have no OCR hit. Browse all core regions,
        # rather than silently returning only the beginning.
        boards=[e for e in evidence if e['kind']=='storyboard']
        picks={}
        for e in boards:
            core=int(e['start']//300)
            picks.setdefault(core,e)
        values=list(picks.values())
        if len(values)>limit:
            values=[values[round(i*(len(values)-1)/(limit-1))] for i in range(limit)] if limit>1 else values[:1]
        return values,'visual_browse'
    # Neighboring evidence preserves the qualification before/after a hit.
    selected = {e['id']: e for e in hits}
    for e in hits[:6]:
        for adjacent in evidence:
            if adjacent['kind'] in ('asr', 'subtitle', 'ocr') and adjacent['start'] <= e['end']+8 and adjacent['end'] >= e['start']-8:
                selected[adjacent['id']] = adjacent
    return sorted(selected.values(), key=lambda e: e['start']), 'search'


def clock(seconds):
    ms = max(0, round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f'{h:02d}:{m:02d}:{s:02d},{ms:03d}'


def export_srt(path, evidence):
    rows = [f"{i}\n{clock(e['start'])} --> {clock(e['end'])}\n{e['text']}"
            for i, e in enumerate(sorted(evidence, key=lambda e:e['start']), 1) if e['text']]
    path.write_text('\n\n'.join(rows) + '\n', encoding='utf-8')


def export_reader(run):
    """Openable IDs for host-authored answers; raw text is escaped, never executed."""
    import html
    items=sorted(run.all_evidence(),key=lambda e:(e['start'],e['kind']))
    by={e['id']:e for e in items};cards=[];lines=['# 时间戳证据并列稿','',
        '机器提取原文；OCR是稀疏画面观察，不是完整对白。未决冲突见 issues.json。','']
    for e in items:
        text=html.escape(e['text']);frame=by.get(e['provenance'].get('frame_id'),e)
        path=frame.get('path')
        picture=f'<a href="{html.escape(path,quote=True)}">打开原图</a><br><img loading="lazy" src="{html.escape(path,quote=True)}">' if path else ''
        stamp=f"{clock(e['start'])} – {clock(e['end'])}"
        cards.append(f'<article id="{e["id"]}"><h3>{e["id"]} · {html.escape(stamp)} · {e["kind"]}</h3><pre>{text}</pre>{picture}<details><summary>来源、置信度与查看状态</summary><pre>{html.escape(json.dumps(e,ensure_ascii=False,indent=2))}</pre></details></article>')
        if e['text']:
            lines.append(f"[{stamp}] [{e['id']}](evidence.html#{e['id']}) {e['kind']}: {e['text']}\n")
    document='<!doctype html><meta charset="utf-8"><title>视频证据</title><style>body{font:16px system-ui;max-width:1100px;margin:30px auto;padding:12px}article{border-top:1px solid #aaa;padding:16px 0;scroll-margin-top:12px}pre{white-space:pre-wrap;overflow-wrap:anywhere}img{max-width:100%;max-height:700px}article:target{background:#fff3bf}</style><h1>视频原始证据</h1><p>按证据编号打开对应原文、画面与时间。可定位不等于识别正确，也不等于讲者主张已被核实。</p>'+''.join(cards)
    timeline='\n'.join(lines)
    run.budget.guard(len(document.encode('utf-8'))+len(timeline.encode('utf-8')),force=True)
    (run.out/'evidence.html').write_text(document,encoding='utf-8')
    (run.out/'timeline.md').write_text(timeline,encoding='utf-8')


def time_value(value):
    if value is None:
        return None
    parts = str(value).split(':')
    try:
        result = sum(float(p) * 60 ** i for i, p in enumerate(reversed(parts)))
    except ValueError:
        raise ReviewError('invalid_time', value)
    if not math.isfinite(result) or result < 0:
        raise ReviewError('invalid_time', value)
    return result


