"""Local jump/contact study. No LLM or scene truth enters preprocessing."""
from __future__ import annotations
import asyncio, hashlib, io, json, math, random, time
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright
from robust_benchmark import adaptive_preparation, stabilize, composite

HERE=Path(__file__).resolve().parent
OUT=HERE/'results'/'landings-benchmark'
SEED=20261207117
METHODS=['endpoints','adaptive_dense','adaptive_sparse','adaptive_outline','montage','montage8','stabilized_outline']
DESCRIPTIONS={
 'endpoints':'Image 1 is a random untouched screenshot. Image 2 is the final untouched screenshot. These are just two instants.',
 'adaptive_dense':'Image 1 is a random untouched screenshot. Image 2 retains scenery and superimposes all detected changing foreground positions; later pixels overwrite earlier ones. Copies may be one animal at different times. Original colors do not encode time.',
 'adaptive_sparse':'Image 1 is a random untouched screenshot. Image 2 retains scenery, faint changing foreground at all times and up to six more opaque sampled positions, with final foreground opaque. Copies may be one animal at different times. Opacity does not encode time.',
 'adaptive_outline':'Image 1 is a random untouched screenshot. Image 2 retains scenery, outlines of changing foreground at all times (up to six times more clearly), and opaque final foreground. Copies may be one animal at different times. Colors are original object colors, not timestamps.',
 'montage':'Image 1 is a random untouched screenshot. Image 2 is a 2x2 sheet of four original screenshots in chronological reading order. Each panel includes its time, not an answer.',
 'montage8':'Image 1 is a random untouched screenshot. Image 2 is a 4x2 sheet of eight original screenshots in chronological reading order, with frame indices. The individual panels are smaller than in a 2x2 sheet.',
 'stabilized_outline':'Image 1 is a random untouched screenshot. For image 2, pixel-based global translation alignment is attempted toward image 1. Accepted frames are aligned, scenery retained, foreground outlines composed, and final foreground opaque. Copies may be one animal at different times. Colors are original object colors, not timestamps. Alignment may be imperfect.'}

def state(cfg,o,i):
    leg,r=divmod(i+o['phase'],o['period'])
    a,b=o['route'][leg%len(o['route'])],o['route'][(leg+1)%len(o['route'])]
    u=r/o['period']; h=o['height']*math.sin(math.pi*u)
    visible=not(cfg['variant']==1 and o['blink'] and i in (2,9,13) and r not in (0,o['period']/2))
    return dict(color=o['color'],x=cfg['islands'][a-1]['x']*(1-u)+cfg['islands'][b-1]['x']*u,
                footY=cfg['surface']-h,height=h,contact=a if r==0 else None,visible=visible)

def truth_for(cfg):
    frames=[[state(cfg,o,i) for o in cfg['objects']] for i in range(16)]
    peaks={o['color']:max(row[j]['height'] for row in frames) for j,o in enumerate(cfg['objects'])}
    visited={s['contact'] for row in frames for s in row if s['contact'] is not None}
    ids=[p['id'] for p in cfg['islands']]
    return dict(highest_animal=max(peaks,key=peaks.get),unvisited_islands=sorted(set(ids)-visited),all_islands=ids),frames,peaks

def configurations(seed=SEED):
    rng=random.Random(seed);cases=[]
    for family in ['bright','dark','occlusion','camera']:
        for variant in range(2):
            n=8+variant
            cfg=dict(case=f'{family}-{variant+1}',family=family,variant=variant,
                surface=308+6*variant,scale=.88 if variant==0 else .78,island_width=61 if variant==0 else 55,
                islands=[dict(id=j+1,x=53+j*694/(n-1)) for j in range(n)],
                posts=[201,503] if not variant else [183,530],reference_index=rng.randrange(1,15))
            for attempt in range(3000):
                allowed=sorted(rng.sample(range(1,n+1),n-rng.choice([2,3])))
                kinds=['rabbit','cat','bird','turtle'];rng.shuffle(kinds)
                heights=[44,72,100,128];rng.shuffle(heights);cfg['objects']=[]
                for j,color in enumerate(['red','blue','green','purple']):
                    route=[rng.choice(allowed)]
                    for _ in range(6):route.append(rng.choice([k for k in allowed if k!=route[-1]]))
                    cfg['objects'].append(dict(color=color,kind=kinds[j],
                        hex=(['#e37a61','#6bb7ef','#40cba1','#c297eb'] if family=='dark' else
                             ['#d65c36','#247bc1','#15836c','#8355ad'])[j],height=heights[j],
                        period=rng.choice([4,6,8]),phase=rng.randrange(4),route=route,blink=j%2==0))
                truth,frames,peaks=truth_for(cfg)
                # Sampling constraints keep actual contacts clear of other animals.
                clear=all(not any(k!=j and b['visible'] and abs(b['x']-a['x'])<36 and abs(b['footY']-a['footY'])<34
                                  for k,b in enumerate(row))
                          for row in frames for j,a in enumerate(row) if a['contact'] is not None)
                crossing=any(min(o['route'])<u<max(o['route']) for o in cfg['objects'] for u in truth['unvisited_islands'])
                if clear and crossing and 2<=len(truth['unvisited_islands'])<=3 and len(set(peaks.values()))==4:break
            else:raise RuntimeError(f'Cannot generate valid scene {cfg["case"]}')
            cases.append(json.loads(json.dumps(cfg)))
    return cases

def montage8(frames):
    sheet=Image.new('RGB',(800,400))
    for j,i in enumerate([0,2,4,6,9,11,13,15]):
        tile=Image.fromarray(frames[i]).resize((200,100),Image.Resampling.LANCZOS)
        d=ImageDraw.Draw(tile);d.rectangle((0,0,34,12),fill='white');d.text((2,0),f'F{i:02}',fill='#17324d')
        sheet.paste(tile,((j%4)*200,(j//4)*200+50))
    # Keep the entire scene and square pixels; letterboxing consumes input area.
    return np.asarray(sheet)

def prompt(method,sample,descriptions=None):
    descriptions=DESCRIPTIONS if descriptions is None else descriptions
    return f'''Independent visual judgment of LOCAL synthetic animal animation, sample {sample}.
Use ONLY the two attached images. Do not inspect files/code, use tools, or delegate.
{descriptions[method]}
The clip has 16 controlled samples from frame 0 through 15. Four animals have body
colors red/orange-red, blue, green/teal, purple. They jump between numbered floating
islands. All island surfaces have the same WORLD elevation within each scene.
Scenery may be light/dark; camera may translate, posts partly occlude animals,
and some animals briefly blink. Judge relative to world island surfaces.
Question 1: Which colored animal makes the highest jump ANYWHERE in the clip?
Compare maximum height of its FEET above an island surface, not head height or
just screen y-coordinate. Do not judge only its final jump position.
Question 2: Which numbered islands were NEVER touched by animal feet in the clip?
Only actual contact with the TOP surface counts. Flying above or past an island
does NOT count. Include contact at the beginning/end. Ignore events outside the
clip. Temporal copies are not additional animals.
Return ONLY JSON. Use unknown if evidence is insufficient rather than guessing:
{{"sample":"{sample}","highest_animal":"red|blue|green|purple|unknown","unvisited_islands":[2,7]}}
Numbers in the schema are examples, not hints. unvisited_islands may instead be
the string "unknown" if you cannot identify the entire set.'''

async def generate(out=OUT,seed=SEED,methods=None,tag='landings-v1',extra_compress=None,extra_descriptions=None,case_factory=None):
    out=Path(out);methods=list(METHODS if methods is None else methods)
    descriptions={**DESCRIPTIONS,**(extra_descriptions or {})}
    out.mkdir(parents=True,exist_ok=True)
    if (out/'manifest.json').exists():raise FileExistsError('Frozen benchmark exists; do not overwrite judged inputs')
    manifest=dict(version=1,seed=seed,methods=methods,experiment_tag=tag,cases=[],stimuli=[],
        scope='local synthetic animation only; no external verification service',
        sampling='16 browser screenshots at controlled 100ms timestamps; not measured live FPS',
        input_policy='two 800x400 images per sample; identical random untouched reference within each case',
        frozen_rules='All scenes and methods frozen before fresh independent blind judges; medium reasoning; unknown wrong',
        definitions='highest=max feet-to-surface displacement; unvisited=no sampled foot contact in interval',
        generalization='These two tasks are examples, not an exhaustive task taxonomy.')
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            page=await browser.new_page(viewport=dict(width=800,height=400),device_scale_factor=1)
            await page.goto((HERE/'robust'/'landings.html').as_uri())
            for cfg in (configurations(seed) if case_factory is None else case_factory(seed)):
                frames=[];truth,expected,peaks=truth_for(cfg);rendered=[]
                case_dir=out/'frames'/cfg['case'];case_dir.mkdir(parents=True,exist_ok=True);t=time.perf_counter()
                for i in range(16):
                    actual=await page.evaluate('([cfg,i])=>renderScene(cfg,i)',[cfg,i])
                    for a,b in zip(actual['states'],expected[i]):
                        assert a['contact']==b['contact'] and a['visible']==b['visible']
                        for k in ['x','height','footY']:assert abs(a[k]-b[k])<1e-6,(cfg['case'],i,k)
                    rendered.append(actual);raw=await page.locator('canvas').screenshot(animations='disabled')
                    frame=np.asarray(Image.open(io.BytesIO(raw)).convert('RGB'));frames.append(frame)
                    Image.fromarray(frame).save(case_dir/f'{i:02}.png')
                capture_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();prep=adaptive_preparation(frames,cfg['reference_index']);prep['reference_index']=cfg['reference_index'];prep_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();aligned,shifts=stabilize(frames,cfg['reference_index']);stable=adaptive_preparation(aligned,cfg['reference_index']);stable_ms=(time.perf_counter()-t)*1000
                manifest['cases'].append(dict(id=cfg['case'],family=cfg['family'],config=cfg,truth=truth,peak_heights=peaks,
                    contact_events=[dict(frame=i,color=s['color'],island=s['contact']) for i,row in enumerate(expected) for s in row if s['contact'] is not None],
                    capture_ms=round(capture_ms,2),estimated_alignment=shifts,rendered_states=rendered))
                gif=[Image.fromarray(f) for f in frames]
                gif[0].save(case_dir/'animation.gif',save_all=True,append_images=gif[1:],duration=180,loop=0,disposal=2)
                for method in methods:
                    sample=hashlib.sha256(f'{tag}:{cfg["case"]}:{method}'.encode()).hexdigest()[:12]
                    dest=out/'inputs'/sample;dest.mkdir(parents=True,exist_ok=True)
                    Image.fromarray(frames[cfg['reference_index']]).save(dest/'a.png');t=time.perf_counter()
                    if method.startswith('adaptive_'):result=composite(method.removeprefix('adaptive_'),frames,prep);ms=prep_ms
                    elif method=='stabilized_outline':result=composite('outline',aligned,stable);ms=stable_ms
                    elif method=='montage8':result=montage8(frames);ms=0
                    elif method in ['endpoints','montage']:result=composite(method,frames,prep);ms=0
                    elif extra_compress is not None:result=extra_compress(method,frames,prep);ms=prep_ms
                    else:raise ValueError(method)
                    ms+=(time.perf_counter()-t)*1000;assert result.shape==(400,800,3)
                    Image.fromarray(result).save(dest/'b.png');(dest/'prompt.txt').write_text(prompt(method,sample,descriptions),encoding='utf-8')
                    manifest['stimuli'].append(dict(sample=sample,case=cfg['case'],family=cfg['family'],method=method,
                        image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),prompt=str((dest/'prompt.txt').resolve()),
                        processing_ms=round(ms,2),two_png_bytes=sum((dest/f).stat().st_size for f in ['a.png','b.png']),
                        hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']},
                        prompt_sha256=hashlib.sha256((dest/'prompt.txt').read_bytes()).hexdigest()))
                print(json.dumps(dict(generated=cfg['case'],samples=len(manifest['stimuli']),truth=truth)),flush=True)
        finally:await browser.close()
    raw=json.dumps(manifest,indent=2).encode('utf-8');(out/'manifest.json').write_bytes(raw)
    (out/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n',encoding='ascii')
    print(json.dumps(dict(complete=True,scenes=len(manifest['cases']),samples=len(manifest['stimuli']))))

if __name__=='__main__':asyncio.run(generate())
