"""Stress time order separately from spatial trajectory shape; local screenshots."""
import asyncio,hashlib,io,itertools,json,random,time
from pathlib import Path
import numpy as np
from PIL import Image
from playwright.async_api import async_playwright
from robust_benchmark import METHODS,DESCRIPTIONS,adaptive_preparation,stabilize,preparation,composite

HERE=Path(__file__).resolve().parent;OUT=HERE/'results'/'temporal-benchmark'
SHAPES=['circle','square','triangle','diamond']
LABELS=['clockwise','counterclockwise','steady_right','steady_left','triple_right','triple_left']+['-'.join(p) for p in itertools.permutations(SHAPES,3)]

def configurations():
    rng=random.Random(2026120793);result=[]
    for family in ['rotation','reversal','sequence']:
        for variant in range(2):
            kinds=SHAPES.copy();rng.shuffle(kinds);objects=[]
            for j,(color,col) in enumerate(zip(['red','blue','green','purple'],['#d65c36','#247bc1','#15836c','#8355ad'])):
                seq=rng.sample(SHAPES,3)
                behavior=(rng.choice(['clockwise','counterclockwise']) if family=='rotation' else
                          ['steady_right','steady_left','triple_right','triple_left'][(j+variant)%4] if family=='reversal' else '-'.join(seq))
                objects.append(dict(color=color,hex=col,kind=kinds[j] if family!='sequence' else seq[-1],
                                    behavior=behavior,sequence=seq,phase=rng.uniform(0,6.28)))
            result.append(dict(case=f'{family}-{variant+1}',family=family,objects=objects,variant=variant,
                               star_count=rng.randint(5,9),reference_index=rng.randrange(16)))
    return result

def prompt(method,sample,family):
    specific={
      'rotation':'Each symbol travels on an oval. Give its direction: clockwise or counterclockwise, viewed on the screen (clockwise means a top point moves right). One complete turn is sampled.',
      'reversal':'Each symbol moves horizontally. steady_right/steady_left means one monotonic traversal. triple_right means right, then left, then right (two reversals); triple_left means left, then right, then left. Report exactly one of these four labels. Do not infer the number of reversals from path coverage alone.',
      'sequence':'Each colored symbol remains at one location but changes shape twice. Give the three shapes IN TIME ORDER, joined with hyphens, e.g. circle-square-triangle. Shapes come from circle,square,triangle,diamond; each stage has a different shape. Do not infer time order merely from superimposed shapes.'}[family]
    return f'''Independent visual judgment of LOCAL synthetic temporal animation. Sample {sample}.
Use ONLY these two images, no tools/files/code/other images/delegation.
{DESCRIPTIONS[method]}
16 samples cover 0..1500ms, with a fixed camera and background. Four colored symbols
are red/orange-red, blue, green/teal, purple. Temporal copies do not mean extra objects.
{specific}
For each color, kind is its FINAL shape: circle, square, triangle, diamond, or unknown.
behavior is the requested direction/traversal/order label, or unknown if evidence is
insufficient. There is no guarantee all labels occur. Guessing is not required.
Count bottom gold stars in ONE scene, not across contact-sheet panels.
Return ONLY JSON:
{{"sample":"{sample}","objects":{{"red":{{"kind":"...","behavior":"..."}},"blue":{{"kind":"...","behavior":"..."}},"green":{{"kind":"...","behavior":"..."}},"purple":{{"kind":"...","behavior":"..."}}}},"background_count":0}}'''

async def generate():
    OUT.mkdir(parents=True,exist_ok=True)
    if (OUT/'manifest.json').exists():raise FileExistsError('Frozen temporal benchmark exists')
    manifest=dict(version=3,seed=2026120793,methods=METHODS,cases=[],stimuli=[],scope='local temporal stress test',
                  frozen_rules='6 scenes, all seven pipelines, fresh judges, two 800x400 images, unknown scores zero; no parameter tuning after judging')
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            page=await browser.new_page(viewport=dict(width=800,height=400),device_scale_factor=1)
            await page.goto((HERE/'robust'/'temporal.html').as_uri())
            for cfg in configurations():
                frames=[]
                for i in range(16):
                    await page.evaluate('([cfg,i])=>renderScene(cfg,i)',[cfg,i]);raw=await page.locator('canvas').screenshot(animations='disabled')
                    frames.append(np.asarray(Image.open(io.BytesIO(raw)).convert('RGB')))
                t=time.perf_counter();old=preparation(frames,cfg['reference_index']);old_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();ad=adaptive_preparation(frames,cfg['reference_index']);ad_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();aligned,shifts=stabilize(frames,cfg['reference_index']);st=adaptive_preparation(aligned,cfg['reference_index']);st_ms=(time.perf_counter()-t)*1000
                manifest['cases'].append(dict(id=cfg['case'],family=cfg['family'],config=cfg,
                    truth=dict(objects={o['color']:dict(kind=o['kind'],behavior=o['behavior']) for o in cfg['objects']},background_count=cfg['star_count'])))
                for method in METHODS:
                    sid=hashlib.sha256(f'temporal-v3:{cfg["case"]}:{method}'.encode()).hexdigest()[:12]
                    dest=OUT/'inputs'/sid;dest.mkdir(parents=True,exist_ok=True)
                    Image.fromarray(frames[cfg['reference_index']]).save(dest/'a.png');t=time.perf_counter()
                    if method=='adaptive_outline':out=composite('outline',frames,ad);ms=ad_ms
                    elif method=='stabilized_outline':out=composite('outline',aligned,st);ms=st_ms
                    else:out=composite(method,frames,old);ms=old_ms if method not in ['endpoints','montage'] else 0
                    ms+=(time.perf_counter()-t)*1000;Image.fromarray(out).save(dest/'b.png')
                    (dest/'prompt.txt').write_text(prompt(method,sid,cfg['family']),encoding='utf-8')
                    manifest['stimuli'].append(dict(sample=sid,case=cfg['case'],family=cfg['family'],method=method,
                        image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),prompt=str((dest/'prompt.txt').resolve()),
                        processing_ms=round(ms,2),two_png_bytes=sum((dest/f).stat().st_size for f in ['a.png','b.png']),
                        hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']}))
                print(json.dumps(dict(generated=cfg['case'],samples=len(manifest['stimuli']))),flush=True)
        finally:await browser.close()
    raw=json.dumps(manifest,indent=2).encode();(OUT/'manifest.json').write_bytes(raw)
    (OUT/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n')

if __name__=='__main__':asyncio.run(generate())
