"""Frozen multi-family screenshot experiment. No LLM in the preprocessing."""
from __future__ import annotations
import asyncio, hashlib, io, json, random, time
from pathlib import Path
import cv2
import numpy as np
from PIL import Image
from playwright.async_api import async_playwright
from benchmark import preparation, composite, select_indices, DESCRIPTIONS

HERE=Path(__file__).resolve().parent
OUT=HERE/'results'/'robust-benchmark'
FAMILIES=['neon','occlusion','camera','crossing','particles']
METHODS=['endpoints','dense','sparse','outline','montage','adaptive_outline','stabilized_outline']
DESCRIPTIONS={**DESCRIPTIONS,
 'adaptive_outline':'Image 1 is a random untouched screenshot. Image 2 retains unchanging scenery and shows colored motion outlines plus opaque final foreground. Background is estimated by the most median-like observed RGB pixel at each position, allowing dark or light scenery. Copies may be one object at different times. Unchanged objects have no motion outlines.',
 'stabilized_outline':'Image 1 is a random untouched screenshot. For image 2, frames are first globally translated toward the camera pose of image 1 when pixel-based alignment improves agreement, then median-based background and colored motion outlines are composed with opaque final foreground. Copies may be one object at different times. Unchanged world objects should have no motion outlines; fixed screen overlays may leave ghosts.'}

def configurations():
    rng=random.Random(2026120719);result=[]
    paths=[['horizontal','vertical'],['jump','orbit'],['vertical','orbit']]
    for family in FAMILIES:
        for variant in range(3):
            kinds=['rabbit','cat','bird','turtle']; colors=list(['red','blue','green','purple'])
            rng.shuffle(kinds);rng.shuffle(colors)
            behaviors=['stationary','flashing']+paths[variant];rng.shuffle(behaviors)
            palette=(['#f47762','#5eb5f0','#39c49a','#b38cde'] if family=='neon' else ['#d65c36','#247bc1','#15836c','#8355ad'])
            objects=[]
            for kind,color,behavior in zip(kinds,colors,behaviors):
                objects.append(dict(kind=kind,color=color,hex=palette[['red','blue','green','purple'].index(color)],
                    behavior=behavior,reverse=rng.choice([True,False]),phase=rng.uniform(0,6.28),
                    visible_frames=([3,11] if variant==1 else [1,2,7,8,13])))
            result.append(dict(case=f'{family}-{variant+1}',family=family,variant=variant,objects=objects,
                scale=[1,.70,.85][variant],star_count=rng.randint(5,9),reference_index=rng.randrange(16)))
    return result

def adaptive_preparation(frames, reference_index):
    stack=np.stack(frames).astype(np.float32)
    median=np.median(stack,axis=0)
    nearest=np.abs(stack-median).sum(axis=3).argmin(axis=0)
    bg=np.take_along_axis(stack,nearest[None,...,None],axis=0)[0]
    moving=stack.var(axis=0).mean(axis=2)>4
    masks=[moving&(np.max(np.abs(f.astype(np.float32)-bg),axis=2)>28) for f in frames]
    base=frames[reference_index].copy();base[moving]=bg[moving].astype(np.uint8)
    return dict(background=bg,masks=masks,moving=moving,base=base,selected=select_indices(masks))

def stabilize(frames, reference_index):
    ref=frames[reference_index]
    # No scene labels, object masks, generator coordinates, or true camera shifts.
    refgray=cv2.cvtColor(ref,cv2.COLOR_RGB2GRAY).astype(np.float32)
    target=cv2.resize(refgray[:355],(400,178))
    window=cv2.createHanningWindow((400,178),cv2.CV_32F)
    h,w=ref.shape[:2];result=[];estimates=[]
    for frame in frames:
        gray=cv2.cvtColor(frame,cv2.COLOR_RGB2GRAY).astype(np.float32)
        small=cv2.resize(gray[:355],(400,178))
        (sx,sy),response=cv2.phaseCorrelate(target.copy(),small.copy(),window)
        dx,dy=sx*2,sy*355/178
        accepted=False; aligned=frame.copy()
        if response>.08 and abs(dx)<80 and abs(dy)<60:
            transform=np.array([[1,0,-dx],[0,1,-dy]],np.float32)
            candidate=cv2.warpAffine(frame,transform,(w,h),borderMode=cv2.BORDER_REFLECT_101)
            candgray=cv2.cvtColor(candidate,cv2.COLOR_RGB2GRAY).astype(np.float32)
            # Middle 80% rejects the most extreme changing foreground pixels.
            before=np.abs(gray[30:335,40:760]-refgray[30:335,40:760]).ravel()
            after=np.abs(candgray[30:335,40:760]-refgray[30:335,40:760]).ravel()
            b=np.mean(before[before<=np.quantile(before,.8)])
            a=np.mean(after[after<=np.quantile(after,.8)])
            accepted=bool(b>1.5 and a<b*.75)
            if accepted:aligned=candidate
        result.append(aligned)
        estimates.append(dict(dx=round(float(dx),2),dy=round(float(dy),2),response=round(float(response),3),accepted=accepted))
    return result,estimates

def prompt(method,sample):
    return f'''Independent visual judgment of a LOCAL synthetic animation, sample {sample}.
Use ONLY the two attached images. Do not read files, inspect code, use tools or delegate.
{DESCRIPTIONS[method]}
The clip has 16 controlled samples from 0 to 1500ms. The background can be light,
dark, textured or contain moving weather. Camera may translate; judge animal
paths relative to the world scenery, not camera movement. Animals can overlap or
pass behind posts. Bottom golden stars are a fixed screen overlay, not world anchors.
For each body color red/orange-red, blue, green/teal, purple, choose the animal type
(rabbit, cat, bird, turtle, unknown) and intrinsic behavior (stationary, flashing,
horizontal, vertical, jump, orbit, unknown). Stationary means fixed world location
with no intrinsic on/off changes; flashing means same world location but explicitly
appearing and disappearing. Horizontal/vertical are straight paths, jump is one
arched left/right path, orbit is a closed oval. Occlusion is not intrinsic flashing.
Do not count temporal copies as different animals. Do not assume all categories occur.
Use unknown when evidence is insufficient; a single position does not prove stationary.
Also count the bottom gold five-pointed stars IN ONE original scene, not across panels.
Return ONLY JSON:
{{"sample":"{sample}","objects":{{"red":{{"kind":"...","behavior":"..."}},"blue":{{"kind":"...","behavior":"..."}},"green":{{"kind":"...","behavior":"..."}},"purple":{{"kind":"...","behavior":"..."}}}},"background_count":0}}'''

async def generate():
    OUT.mkdir(parents=True,exist_ok=True)
    if (OUT/'manifest.json').exists():raise FileExistsError('Frozen robust benchmark already exists')
    manifest=dict(version=2,seed=2026120719,scope='local multi-family animation only',families=FAMILIES,
        methods=METHODS,two_image_dimensions=[800,400],cases=[],stimuli=[],
        frozen_rules='3 variants per family; fixed seed; all methods; two images; fresh judge per sample; medium reasoning; unknown counts wrong; report each family',
        judge_order_seed=2519,score='4 kind + 4 behavior + 1 fixed-overlay count per scene')
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True)
        try:
            page=await browser.new_page(viewport=dict(width=800,height=400),device_scale_factor=1)
            for cfg in configurations():
                await page.goto((HERE/'robust'/f'{cfg["family"]}.html').as_uri())
                frames=[];start=time.perf_counter()
                for i in range(16):
                    await page.evaluate('([cfg,i])=>renderScene(cfg,i)',[cfg,i])
                    raw=await page.locator('canvas').screenshot(animations='disabled')
                    frames.append(np.asarray(Image.open(io.BytesIO(raw)).convert('RGB')))
                capture_ms=(time.perf_counter()-start)*1000
                t=time.perf_counter();old=preparation(frames,cfg['reference_index']);old_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();adaptive=adaptive_preparation(frames,cfg['reference_index']);adaptive_ms=(time.perf_counter()-t)*1000
                t=time.perf_counter();aligned,shifts=stabilize(frames,cfg['reference_index']);stable=adaptive_preparation(aligned,cfg['reference_index']);stable_ms=(time.perf_counter()-t)*1000
                manifest['cases'].append(dict(id=cfg['case'],family=cfg['family'],config=cfg,capture_ms=round(capture_ms,2),
                    truth=dict(objects={o['color']:dict(kind=o['kind'],behavior=o['behavior']) for o in cfg['objects']},background_count=cfg['star_count']),estimated_alignment=shifts))
                for method in METHODS:
                    sample=hashlib.sha256(f'robust-v2:{cfg["case"]}:{method}'.encode()).hexdigest()[:12]
                    dest=OUT/'inputs'/sample;dest.mkdir(parents=True,exist_ok=True)
                    Image.fromarray(frames[cfg['reference_index']]).save(dest/'a.png')
                    t=time.perf_counter()
                    if method=='adaptive_outline':result=composite('outline',frames,adaptive);prep_ms=adaptive_ms
                    elif method=='stabilized_outline':result=composite('outline',aligned,stable);prep_ms=stable_ms
                    else:result=composite(method,frames,old);prep_ms=old_ms if method not in ['endpoints','montage'] else 0
                    processing_ms=prep_ms+(time.perf_counter()-t)*1000
                    assert result.shape==(400,800,3)
                    Image.fromarray(result).save(dest/'b.png')
                    (dest/'prompt.txt').write_text(prompt(method,sample),encoding='utf-8')
                    manifest['stimuli'].append(dict(sample=sample,case=cfg['case'],family=cfg['family'],method=method,
                        image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),prompt=str((dest/'prompt.txt').resolve()),
                        processing_ms=round(processing_ms,2),two_png_bytes=sum((dest/f).stat().st_size for f in ['a.png','b.png']),
                        hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']}))
                print(json.dumps(dict(generated=cfg['case'],samples=len(manifest['stimuli']))),flush=True)
        finally:await browser.close()
    raw=json.dumps(manifest,indent=2).encode();(OUT/'manifest.json').write_bytes(raw)
    (OUT/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n')
    print(json.dumps(dict(complete=True,scenes=len(manifest['cases']),samples=len(manifest['stimuli']))))

if __name__=='__main__':asyncio.run(generate())
