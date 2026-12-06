"""Local acquisition, decoding, change sampling, OCR and ASR. No model APIs."""
from __future__ import annotations
import difflib
import json
import math
import os
import re
from pathlib import Path
from review_core import *

_MODEL = {}
_OCR = None


def container_origin(container):
    import av
    if container.start_time is not None:return float(container.start_time/av.time_base)
    starts=[float(s.start_time*s.time_base)for s in container.streams
            if s.type in ('audio','video') and s.start_time is not None]
    return min(starts) if starts else 0.


def probe(path: Path):
    import av
    try:
        with open_media(path) as c:
            origin=container_origin(c)
            durations = [float(((s.start_time or 0)+s.duration)*s.time_base)-origin for s in c.streams
                         if s.type in ('audio','video') and s.duration is not None and s.time_base]
            duration = max(durations) if durations else float(c.duration/av.time_base)
            v = next(iter(c.streams.video), None)
            return {'duration': duration, 'audio': bool(c.streams.audio), 'video': v is not None,
                    'video_duration':float(((v.start_time or 0)+v.duration)*v.time_base)-origin if v is not None and v.duration is not None else None,
                    'timeline_origin_seconds':origin,
                    'width': v.width if v else None, 'height': v.height if v else None,
                    'fps': float(v.average_rate or 0) if v else None,
                    'fingerprint': fingerprint(path)}
    except Exception as exc:
        raise ReviewError('decode_failed', f'{path.name}: {exc}') from exc


def timed_text(path):
    from subtitles import parse_timed_text
    return parse_timed_text(path)


def local_media(path):
    raw = os.fspath(path)
    if '://' in raw or raw.startswith(('\\\\', '//')):
        raise ReviewError('unsupported_source', 'URLs and network paths are not accepted')
    media = Path(raw).expanduser().resolve()
    # Explicit container formats: no network streams, playlist/concat demuxers or UNC paths.
    formats = {'.mp4': 'mov', '.m4v': 'mov', '.mov': 'mov', '.m4a': 'mov',
               '.mkv': 'matroska', '.webm': 'matroska', '.wav': 'wav', '.mp3': 'mp3'}
    if str(media).startswith(('\\\\', '//')) or media.suffix.lower() not in formats or not media.is_file():
        raise ReviewError('unsupported_source', 'provide an existing local MP4/MOV/MKV/WebM/WAV/M4A/MP3 file')
    return media, formats[media.suffix.lower()]


def open_media(path):
    import av
    media, fmt = local_media(path)
    return av.open(str(media), format=fmt, options={
        'protocol_whitelist': 'file', 'enable_drefs': '0', 'use_absolute_path': '0',
    } if fmt == 'mov' else {'protocol_whitelist': 'file'})


def acquire(run: Run, audio=None):
    local, _ = local_media(run.data['source'])
    cached = read(run.cache / 'source.json')
    if cached:
        if all(Path(p).is_file() and fingerprint(Path(p)) == fp
               for p, fp in cached['identities'].items()):
            return cached
        raise ReviewError('source_changed', 'indexed media changed; create a new run')
    meta = probe(local)
    result = {'title': local.stem, 'duration': meta['duration'], 'media': meta,
              'video': str(local) if meta['video'] else None,
              'audio': str(local) if meta['audio'] else None, 'identities': {}}
    if audio:
        audio_path, _ = local_media(audio)
        if not probe(audio_path)['audio']:
            raise ReviewError('audio_missing', '--audio file has no audio stream')
        result['audio'] = str(audio_path)
    for path in {result['video'], result['audio']} - {None}:
        result['identities'][path] = fingerprint(Path(path))
    if not (result['video'] or result['audio']):
        raise ReviewError('media_unavailable', 'no video or audio stream')
    if not result['duration'] or not math.isfinite(result['duration']) or result['duration'] <= 0:
        raise ReviewError('duration_missing', 'cannot establish timeline duration')
    run.budget.guard(force=True)
    dump(run.cache / 'source.json', result)
    return result


def jpeg(image, max_edge=1600):
    import cv2
    h,w = image.shape[:2]
    if max(h,w)>max_edge:
        image = cv2.resize(image,(round(w*max_edge/max(h,w)),round(h*max_edge/max(h,w))))
    ok, data = cv2.imencode('.jpg',image,[cv2.IMWRITE_JPEG_QUALITY,90])
    if not ok: raise ReviewError('image_failed','JPEG encoding failed')
    return data.tobytes()


def frames_between(path, start, end):
    import av
    with open_media(path) as container:
        stream=container.streams.video[0]
        origin=container_origin(container)
        container.seek(int((start+origin)/float(stream.time_base)),stream=stream,backward=True)
        for frame in container.decode(stream):
            if frame.pts is None: continue
            t=float(frame.pts*frame.time_base)-origin
            if t<start-0.0001: continue
            if t>=end: break
            yield t,frame


def scan(run, path, chunk, fps=8, cap=64):
    import cv2
    import numpy as np
    start,end=chunk['start'],chunk['end']
    next_t=start; prev=None; candidates={}; first=last=None; count=0; gaps=[]; previous_t=None
    for t,frame in frames_between(path,start,end):
        if t+0.001<next_t: continue
        run.check()
        image=frame.to_ndarray(format='bgr24')
        gray=cv2.resize(cv2.cvtColor(image,cv2.COLOR_BGR2GRAY),(320,180))
        score=0.; reason='anchor'
        if prev is not None:
            delta=cv2.absdiff(gray,prev)
            global_change=float(np.mean(delta>12))
            blocks=delta.reshape(9,20,16,20).transpose(0,2,1,3).reshape(144,400)
            local_change=float(np.max(np.mean(blocks>12,axis=1)))
            subtitle_change=float(np.mean(delta[135:]>12))
            score=max(global_change,local_change*0.3,subtitle_change*0.5)
            reason='change' if global_change>.012 or local_change>.10 or subtitle_change>.018 else 'anchor'
        entry={'t':t,'score':score,'reason':reason,'data':None}
        # Quarter-second bins preserve short events and bound memory independently of decode FPS.
        key=int((t-start)*4)
        anchor=int((t-start)*fps) % max(1,int(15*fps))==0
        if first is None or reason=='change' or anchor:
            if key not in candidates or score>candidates[key]['score']:
                entry['data']=jpeg(image)
                candidates[key]=entry
        if first is None:
            first={'t':t,'score':1.,'reason':'chunk_first','data':jpeg(image)}
        last={'t':t,'score':1.,'reason':'chunk_last','data':None,'image':image}
        if previous_t is not None and t-previous_t>max(.5,2/fps): gaps.append([previous_t,t])
        previous_t=t;count+=1;prev=gray;next_t=max(next_t+1/fps,t+.001)
    if first is None:
        video_end=probe(Path(path)).get('video_duration')
        if video_end is not None and start>=video_end-.001:
            return [],{'samples':0,'scan_fps':fps,'complete':True,'truncated':False,
                       'needs_visual_review':False,'selected':0,'gaps':[],
                       'visual_content':'not_present_after_declared_video_stream_end',
                       'video_stream_end':video_end,'audio_tail_start':start,'audio_tail_end':end}
        raise ReviewError('decode_failed',f'no frames in chunk {chunk["id"]}')
    last['data']=jpeg(last.pop('image'))
    pool=sorted(candidates.values(),key=lambda e:e['t'])
    # Keep one strong frame per change episode, plus periodic anchors during long continuous change.
    episodes=[]; active=[]
    for e in pool:
        if e['reason']=='change':
            if active and e['t']-active[-1]['t']>.4:
                episodes.append(max(active,key=lambda x:x['score']));active=[]
            active.append(e)
            if active[-1]['t']-active[0]['t']>=3:
                episodes.append(max(active,key=lambda x:x['score']));active=[]
    if active: episodes.append(max(active,key=lambda x:x['score']))
    selected={round(first['t'],4):first,round(last['t'],4):last}
    for anchor_t in range(math.ceil(start),math.ceil(end),15):
        if pool:
            e=min(pool,key=lambda e:abs(e['t']-anchor_t));selected[round(e['t'],4)]=e
    truncated=len(episodes)+len(selected)>cap
    for e in sorted(episodes,key=lambda e:e['score'],reverse=True):
        if len(selected)>=cap: break
        selected.setdefault(round(e['t'],4),e)
    items=[]
    for i,e in enumerate(sorted(selected.values(),key=lambda e:e['t'])):
        dest=run.out/'frames'/f'c{chunk["id"]:04d}_{i:03d}.jpg'
        run.budget.guard(len(e['data']))
        dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(e['data'])
        item=run.evidence('frame',e['t'],min(end,e['t']+1/fps),path=dest,
                          provenance={'sampler':'change-grid-v1','scan_fps':fps,'reason':e['reason'],'chunk':chunk['id']})
        item['selected']=True;items.append(item)
    metrics={'samples':count,'scan_fps':fps,'first':first['t'],'last':last['t'],
             'gaps':gaps,'candidate_episodes':len(episodes),'selected':len(items),'truncated':truncated,
             'needs_visual_review':truncated,'complete':last['t']>=end-max(.5,2/fps) and not gaps}
    metrics['review_windows']=[{'start':max(start,e['t']-1),'end':min(end,e['t']+2),
                               'reason':'candidate_cap_truncation','candidate_time':e['t']}
                              for e in episodes if round(e['t'],4) not in selected] if truncated else []
    return items,metrics


def storyboard(run, frames, prefix):
    import cv2
    import numpy as np
    boards=[]
    for offset in range(0,len(frames),16):
        group=frames[offset:offset+16]
        canvas=np.full((math.ceil(len(group)/4)*300,1920,3),35,dtype=np.uint8)
        for i,f in enumerate(group):
            image=cv2.imdecode(np.frombuffer((run.out/f['path']).read_bytes(),dtype=np.uint8),cv2.IMREAD_COLOR)
            h,w=image.shape[:2];scale=min(480/w,270/h)
            scaled=cv2.resize(image,(max(1,round(w*scale)),max(1,round(h*scale))))
            x=(i%4)*480;y=(i//4)*300
            canvas[y+28:y+28+scaled.shape[0],x:x+scaled.shape[1]]=scaled
            label=f"{offset+i+1}  {clock(f['start'])}  {f['id'][-6:]}"
            cv2.putText(canvas,label,(x+4,y+20),cv2.FONT_HERSHEY_SIMPLEX,.5,(255,255,255),1)
        data=jpeg(canvas,1920);run.budget.guard(len(data))
        dest=run.out/'storyboards'/f'{prefix}_{offset//16:03d}.jpg';dest.parent.mkdir(exist_ok=True);dest.write_bytes(data)
        board=run.evidence('storyboard',group[0]['start'],group[-1]['end'],path=dest,
                           provenance={'members':[f['id'] for f in group]})
        board['selected']=True;boards.append(board)
    return boards


def ocr(run, frames):
    global _OCR
    import cv2
    import numpy as np
    from rapidocr import RapidOCR
    if _OCR is None:
        models=Path(run.data['settings']['ocr_models'])
        paths={key:models/name for key,name in {
            'Det.model_path':'det.onnx','Rec.model_path':'rec.onnx','Rec.rec_keys_path':'keys.txt',
        }.items()}
        if not all(p.is_file() for p in paths.values()):
            raise ReviewError('ocr_model_missing', 'OCR needs det.onnx, rec.onnx and keys.txt in --ocr-models')
        _OCR=RapidOCR(params={'Global.use_cls':False,'Global.log_level':'error',
                              'EngineConfig.onnxruntime.intra_op_num_threads':2,
                              'EngineConfig.onnxruntime.inter_op_num_threads':1,
                              **{k:str(v) for k,v in paths.items()}})
    evidence=[]
    for f in frames:
        run.check()
        image=cv2.imdecode(np.frombuffer((run.out/f['path']).read_bytes(),dtype=np.uint8),cv2.IMREAD_COLOR)
        result=_OCR(image)
        for text,score,box in zip(result.txts or [],result.scores or [],result.boxes if result.boxes is not None else []):
            if not str(text).strip(): continue
            evidence.append(run.evidence('ocr',f['start'],f['end'],str(text),confidence=float(score),
                provenance={'frame_id':f['id'],'box':np.asarray(box).round(1).tolist(),
                            'model':'RapidOCR','not_assumed_spoken_subtitle':True}))
    return evidence


def load_model(model_path, run):
    from faster_whisper import WhisperModel
    model_dir = Path(model_path).resolve()
    if not (model_dir / 'model.bin').is_file() or not (model_dir / 'tokenizer.json').is_file():
        raise ReviewError('model_missing', 'provide a complete local CTranslate2 model directory')
    key = str(model_dir)
    if key not in _MODEL:
        _MODEL[key] = WhisperModel(key, device='cpu', compute_type='int8',
                                   local_files_only=True, cpu_threads=4)
    label = model_dir.name
    if not any(m['name'] == label for m in run.data['models']):
        run.data['models'].append({'name':label,'device':'cpu','compute':'int8'})
        run.save()
    return _MODEL[key], 'cpu'


def asr(run, audio, chunk, model_name=None, language='auto', start=None, end=None, revision=1):
    model,device=load_model(model_name,run)
    a=chunk['input_start'] if start is None else start;b=chunk['input_end'] if end is None else end
    samples=audio_slice(audio,a,b)
    segments,info=model.transcribe(samples,language=None if language=='auto' else language,beam_size=5,
                                    vad_filter=True,condition_on_previous_text=False,
                                    word_timestamps=True)
    rows=[]
    for seg in segments:
        run.check()
        midpoint=(seg.start+seg.end)/2+a
        if start is None and not(chunk['start']<=midpoint<chunk['end']): continue
        if not seg.text.strip(): continue
        rows.append(run.evidence('asr' if revision==1 else 'asr_refinement',seg.start+a,seg.end+a,seg.text.strip(),
                    confidence={'avg_logprob':seg.avg_logprob,'no_speech_prob':seg.no_speech_prob},revision=revision,
                    provenance={'model':Path(model_name).name,'device':device,'language':info.language,
                                'chunk':chunk['id'],'words':[{'start':w.start+a,'end':w.end+a,'text':w.word,'probability':w.probability} for w in (seg.words or [])]}))
    return rows


def audio_slice(path, start, end):
    """Decode only a bounded window, retaining gaps and original source time."""
    import av
    import numpy as np
    out=np.zeros(max(1,round((end-start)*16000)),dtype=np.float32)
    with open_media(path) as container:
        stream=container.streams.audio[0]
        origin=container_origin(container)
        container.seek(int((start+origin)/float(stream.time_base)),stream=stream,backward=True)
        resampler=av.AudioResampler(format='fltp',layout='mono',rate=16000)
        for frame in container.decode(stream):
            if frame.pts is None: continue
            if float(frame.pts*frame.time_base)-origin>end+1: break
            for sample in resampler.resample(frame):
                t=float(sample.pts*sample.time_base)-origin
                values=sample.to_ndarray().reshape(-1)
                offset=round((t-start)*16000)
                lo=max(0,offset);hi=min(len(out),offset+len(values))
                if hi>lo:out[lo:hi]=values[lo-offset:hi-offset]
    return out


def conflicts(evidence):
    text=[e for e in evidence if e['kind'] in ('asr','subtitle')]
    ocrs=[e for e in evidence if e['kind']=='ocr']
    issues=[]
    normalize=lambda s:re.sub(r'[^\w\u3400-\u9fff]','',s.lower())
    for item in ocrs:
        if isinstance(item.get('confidence'),(int,float)) and item['confidence']<.75:
            issues.append({'kind':'ocr_low_confidence','evidence':[item['id']],
                           'start':item['start'],'end':item['end'],'status':'unresolved'})
    for item in text:
        words=item.get('provenance',{}).get('words',[])
        if any(b['start']-a['end']>1.5 for a,b in zip(words,words[1:])):
            issues.append({'kind':'timestamp_uncertainty','evidence':[item['id']],
                           'start':item['start'],'end':item['end'],'status':'unresolved',
                           'note':'Large intra-sentence word gap; preserve original times and review local audio.'})
        conf=item.get('confidence')
        if isinstance(conf,dict) and conf.get('avg_logprob',0)<-.6:
            issues.append({'kind':'asr_low_confidence','evidence':[item['id']],'start':item['start'],'end':item['end'],'status':'unresolved'})
        near=[o for o in ocrs if abs(o['start']-(item['start']+item['end'])/2)<max(3,(item['end']-item['start'])/2+1)]
        if not near:continue
        best=max(near,key=lambda e:difflib.SequenceMatcher(None,normalize(item['text']),normalize(e['text'])).ratio())
        a,b=item['text'],best['text'];ratio=difflib.SequenceMatcher(None,normalize(a),normalize(b)).ratio()
        context=difflib.SequenceMatcher(None,re.sub(r'\d+(?:\.\d+)?','',normalize(a)),re.sub(r'\d+(?:\.\d+)?','',normalize(b))).ratio()
        nums=lambda s:re.findall(r'\d+(?:\.\d+)?',s)
        units=lambda s:dict(re.findall(r'(\d+(?:\.\d+)?)\s*(GB|Gb|MB|Mb|Mbps|GB/s|MB/s)',s))
        ua,ub=units(a),units(b)
        if any(ua[n]!=ub[n] for n in ua.keys()&ub.keys()):
            kind='unit_conflict'
        elif nums(a) and nums(b) and nums(a)!=nums(b) and context>.65:
            kind='number_conflict'
        elif .55<ratio<.92 and not(normalize(a) in normalize(b) or normalize(b) in normalize(a)):
            kind='text_disagreement'
        else:continue
        issues.append({'kind':kind,'evidence':[item['id'],best['id']],'start':min(item['start'],best['start']),
                       'end':max(item['end'],best['end']),'originals':[a,b],'status':'unresolved'})
    return issues
