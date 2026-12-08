"""Final pixel-only candidate: adjacent-frame registration + sensitive contours."""
import argparse,hashlib,json,time
from pathlib import Path
import numpy as np
from PIL import Image
from landings_benchmark import HERE,prompt
from robust_benchmark import adaptive_preparation
from motion_registration import register_translation
from stress_landings import stress_compress

BASE=HERE/'results'/'landings-stress';OUT=HERE/'results'/'landings-hybrid'
METHOD='registered_sensitive_outline'
DESCRIPTION=('Image 1 is a random untouched screenshot. Image 2 first attempts '
    'camera translation alignment by tracking feature consensus between adjacent '
    'frames, then estimates the scene background from observed pixels and uses a '
    'lower, noise-relative pixel-change threshold to retain pale foreground. '
    'All sampled times receive equally strong two-pixel contours in original '
    'colors, with no opaque final body. Unchanged scenery stays visible; copies '
    'may be one object at different times. There is no time/color code. Alignment, '
    'overlap or mask noise can hide evidence.')

def hybrid_compress(frames,reference_index):
    aligned,_=register_translation(frames,reference_index)
    prep=adaptive_preparation(aligned,reference_index)
    return stress_compress('sensitive_outline',aligned,prep)

def generate():
    if (OUT/'manifest.json').exists():raise FileExistsError('Hybrid plan already frozen')
    raw=(BASE/'manifest.json').read_bytes();base=json.loads(raw);checksum=hashlib.sha256(raw).hexdigest()
    assert checksum==(BASE/'manifest.sha256').read_text().split()[0]
    m=dict(version=1,base_directory=str(BASE.resolve()),base_manifest_sha256=checksum,
        method=METHOD,underlying_scenes=6,repetitions=3,stimuli=[],
        scope='exploratory combination after stress results; same6 source scenes, not new held-out scenes')
    for case in base['cases']:
        frames=[np.asarray(Image.open(BASE/'frames'/case['id']/f'{i:02}.png').convert('RGB')) for i in range(16)]
        index=case['config']['reference_index'];t=time.perf_counter();result=hybrid_compress(frames,index)
        ms=(time.perf_counter()-t)*1000
        dest=OUT/'inputs'/case['id'];dest.mkdir(parents=True,exist_ok=True)
        Image.fromarray(frames[index]).save(dest/'a.png');Image.fromarray(result).save(dest/'b.png')
        for repeat in [1,2,3]:
            sample=hashlib.sha256(f'motion-hybrid-v1:{case["id"]}:{repeat}'.encode()).hexdigest()[:12]
            prompt_path=dest/f'{sample}.txt';prompt_path.write_text(prompt(METHOD,sample,{METHOD:DESCRIPTION}),encoding='utf-8')
            m['stimuli'].append(dict(sample=sample,case=case['id'],family=case['family'],method=METHOD,repeat=repeat,
                image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),prompt=str(prompt_path.resolve()),
                hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']},
                prompt_sha256=hashlib.sha256(prompt_path.read_bytes()).hexdigest(),processing_ms=round(ms,2)))
        print(json.dumps(dict(generated=case['id'],samples=len(m['stimuli']))),flush=True)
    raw=json.dumps(m,indent=2).encode('utf-8');(OUT/'manifest.json').write_bytes(raw)
    (OUT/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n',encoding='ascii')

def score():
    import score_landings as scoring
    raw=(OUT/'manifest.json').read_bytes();m=json.loads(raw)
    assert hashlib.sha256(raw).hexdigest()==(OUT/'manifest.sha256').read_text().split()[0]
    scoring.OUT=BASE;base,digest,truths,families=scoring.load_plan()
    assert digest==m['base_manifest_sha256']
    expected={(c,r) for c in truths for r in [1,2,3]}
    assert {(s['case'],s['repeat']) for s in m['stimuli']}==expected and len(m['stimuli'])==18
    agents=set();runs=[]
    for s in m['stimuli']:
        assert s['method']==METHOD and s['family']==truths[s['case']]['family']
        for file,key in [('a.png','image_a'),('b.png','image_b')]:
            assert scoring.sha256_file(Path(s[key]))==s['hashes'][file]
            assert scoring.png_dimensions(Path(s[key]))==(800,400)
        source=next(t for t in base['stimuli'] if t['case']==s['case'])
        assert s['hashes']['a.png']==source['hashes']['a.png']
        assert scoring.sha256_file(Path(s['prompt']))==s['prompt_sha256']
        assert Path(s['prompt']).read_text(encoding='utf-8')==prompt(METHOD,s['sample'],{METHOD:DESCRIPTION})
        response=scoring.decode_json((OUT/'responses'/f'{s["sample"]}.json').read_text(encoding='utf-8'))
        scoring.validate_response(response,s)
        assert response['agent_id'] not in agents;agents.add(response['agent_id'])
        runs.append(scoring.score_run(s,truths[s['case']]['truth'],response))
    a=scoring.aggregate(runs)
    result=dict(status='FINAL',method=METHOD,label='稳像＋低对比度敏感轮廓',underlying_scenes=6,
        independent_judgments=18,aggregate=a,by_case={c:scoring.aggregate([r for r in runs if r['case']==c]) for c in truths},cases=runs,
        limitation='Same6 stress scenes,3 fresh judgments each. Candidate developed after seeing stress results; exploratory, not a new held-out scene evaluation.')
    (OUT/'scores.json').write_text(json.dumps(result,indent=2,ensure_ascii=False),encoding='utf-8')
    counts=a['counts'];lines=['# 稳像＋低对比度敏感轮廓复测','',
        '底层仍是6个压力场景，每个场景3次新建子代理作答，共18次；没有增加新场景。',
        '这是看过压力集结果后的组合探索，不属于未见场景验证。','',
        '| 跳高正确 | 未落岛集合全对 | 两题全对 |','|---:|---:|---:|',
        '| '+' | '.join(str(counts[k]['correct'])+'/18' for k in ['highest_animal_exact','unvisited_set_exact','both_exact'])+' |','']
    (OUT/'REPORT.md').write_text('\n'.join(lines),encoding='utf-8')
    print(json.dumps(dict(status='FINAL',counts=counts)))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['generate','score']);a=p.parse_args()
    generate() if a.action=='generate' else score()
