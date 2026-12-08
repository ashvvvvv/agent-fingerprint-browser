"""Pre-judgment extension only; reuse the exact captured stress frames."""
import argparse,hashlib,json,time
import numpy as np
from PIL import Image
from landings_benchmark import prompt
from motion_compression import compress
from motion_registration import register_translation
from robust_benchmark import adaptive_preparation
from stress_landings import OUT,REGISTERED_DESCRIPTION

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--refresh-unjudged',action='store_true');args=parser.parse_args()
    if (OUT/'responses').exists():raise RuntimeError('Cannot change a judged plan')
    m=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'))
    method='registered_outline'
    if method in m['methods']:
        if not args.refresh_unjudged:raise RuntimeError('Candidate already frozen')
        m['methods'].remove(method);m['stimuli']=[s for s in m['stimuli'] if s['method']!=method]
        m['registration_revisions_before_judging']=m.get('registration_revisions_before_judging',0)+1
    for case in m['cases']:
        frames=[np.asarray(Image.open(OUT/'frames'/case['id']/f'{i:02}.png').convert('RGB')) for i in range(16)]
        index=case['config']['reference_index'];start=time.perf_counter()
        aligned,diag=register_translation(frames,index)
        result=compress('uniform_outline',aligned,adaptive_preparation(aligned,index))
        ms=(time.perf_counter()-start)*1000
        sample=hashlib.sha256(f'landings-stress-v1:{case["id"]}:{method}'.encode()).hexdigest()[:12]
        dest=OUT/'inputs'/sample;dest.mkdir(parents=True,exist_ok=True)
        Image.fromarray(frames[index]).save(dest/'a.png');Image.fromarray(result).save(dest/'b.png')
        (dest/'prompt.txt').write_text(prompt(method,sample,{method:REGISTERED_DESCRIPTION}),encoding='utf-8')
        m['stimuli'].append(dict(sample=sample,case=case['id'],family=case['family'],method=method,
            image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),prompt=str((dest/'prompt.txt').resolve()),
            processing_ms=round(ms,2),two_png_bytes=sum((dest/f).stat().st_size for f in ['a.png','b.png']),
            hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']},
            prompt_sha256=hashlib.sha256((dest/'prompt.txt').read_bytes()).hexdigest()))
        case['feature_alignment']=diag
        print(json.dumps(dict(case=case['id'],accepted=sum(d['accepted'] for d in diag),processing_ms=round(ms,2))),flush=True)
    m['methods'].append(method);m['plan_extended_before_any_judging']=True
    raw=json.dumps(m,indent=2).encode('utf-8');(OUT/'manifest.json').write_bytes(raw)
    (OUT/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n',encoding='ascii')
