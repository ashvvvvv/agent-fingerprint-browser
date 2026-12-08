"""Frozen screenshot-only local animation benchmark; preprocessing uses no LLM."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import random
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
OUT = HERE / 'results' / 'blind-benchmark'
COLORS = {'red': '#d65c36', 'blue': '#247bc1', 'green': '#15836c', 'purple': '#8355ad'}
KINDS = ['rabbit', 'cat', 'bird', 'turtle']
METHODS = ['endpoints', 'dense', 'sparse', 'outline', 'montage']
DESCRIPTIONS = {
    'endpoints': 'Image 1 is one randomly selected original screenshot. Image 2 is the final original screenshot. They are two instants, not a video.',
    'dense': 'Image 1 is one randomly selected original screenshot. Image 2 overlays all detected changing foreground positions from the clip in original colors, with later pixels overwriting earlier pixels. Unchanging scenery is retained. Repeated copies can be one object at different times.',
    'sparse': 'Image 1 is one randomly selected original screenshot. Image 2 retains original scenery, all changing foreground positions faintly and up to six selected positions more strongly; the final foreground is opaque. Copies can be one object at different times. Opacity does not encode time.',
    'outline': 'Image 1 is one randomly selected original screenshot. Image 2 retains original scenery, outlines of changing foreground at up to six times, faint outlines at other sampled times, and opaque final foreground. Unchanging foreground has no motion outlines. Copies can be one object at different times. Color is the original object color, not time.',
    'montage': 'Image 1 is one randomly selected original screenshot. Image 2 is a 2x2 contact sheet of four original screenshots in chronological reading order (top left, top right, bottom left, bottom right). Times are labeled. Small panels share the same scene coordinates.',
}


def configurations():
    rng = random.Random(20261207)
    plans = [
        ['horizontal', 'flashing', 'orbit', 'stationary'],
        ['jump', 'vertical', 'flashing', 'stationary'],
        ['orbit', 'jump', 'vertical', 'stationary'],
        ['horizontal', 'orbit', 'flashing', 'stationary'],
        ['jump', 'horizontal', 'flashing', 'stationary'],
        ['vertical', 'orbit', 'jump', 'stationary'],
    ]
    result = []
    for i, behaviors in enumerate(plans):
        colors, kinds = list(COLORS), KINDS.copy()
        rng.shuffle(colors); rng.shuffle(kinds); rng.shuffle(behaviors)
        objects = []
        for color, kind, behavior in zip(colors, kinds, behaviors):
            objects.append(dict(color=color, hex=COLORS[color], kind=kind, behavior=behavior,
                                reverse=rng.choice([False, True]), phase=rng.random()*6.283185,
                                islands=rng.choice([2, 3]),
                                visible_frames=([1, 2, 7, 8, 13] if i % 2 == 0 else [3, 11])))
        result.append(dict(case=f'C{i+1:02}', objects=objects, reference_index=rng.randrange(16)))
    return result


def select_indices(masks, max_frames=6):
    selected = [0]
    for i in range(1, len(masks)):
        union = np.count_nonzero(masks[selected[-1]] | masks[i])
        if np.count_nonzero(masks[selected[-1]] ^ masks[i]) / max(union, 1) >= .65:
            selected.append(i)
    if selected[-1] != len(masks)-1:
        selected.append(len(masks)-1)
    if len(selected) > max_frames:
        selected = [selected[p] for p in np.linspace(0, len(selected)-1, max_frames).round().astype(int)]
    return selected


def preparation(frames, reference_index):
    stack = np.stack(frames).astype(np.float32)
    moving = stack.var(axis=0).mean(axis=2) > 1
    # Current demo's bright-background assumption. No object IDs or truth.
    brightest = (stack @ np.array([.2126, .7152, .0722])).argmax(axis=0)
    bg = np.take_along_axis(stack, brightest[None, ..., None], axis=0)[0]
    masks = [moving & (np.max(np.abs(f.astype(np.float32)-bg), axis=2) > 24) for f in frames]
    base = frames[reference_index].copy()
    base[moving] = bg[moving].astype(np.uint8)
    return dict(background=bg, masks=masks, moving=moving, base=base, selected=select_indices(masks))


def composite(method, frames, prep):
    if method == 'endpoints':
        return frames[-1].copy()
    if method == 'montage':
        canvas = Image.new('RGB', (800, 400))
        for j, index in enumerate([0, 5, 10, 15]):
            tile = Image.fromarray(frames[index]).resize((400, 200), Image.Resampling.LANCZOS)
            d = ImageDraw.Draw(tile)
            d.rectangle((0, 0, 61, 15), fill='white'); d.text((4, 1), f'{index*100} ms', fill='#17324d')
            canvas.paste(tile, ((j % 2)*400, (j//2)*200))
        return np.asarray(canvas)
    bg, masks = prep['background'], prep['masks']
    out = prep['base'].copy()
    if method == 'dense':
        for frame, mask in zip(frames, masks):
            out[mask] = frame[mask]
    elif method == 'sparse':
        for frame, mask in zip(frames, masks):
            out[mask] = (.20*frame+.80*bg)[mask].astype(np.uint8)
        for i in prep['selected']:
            mask = masks[i]
            out[mask] = (.70*frames[i]+.30*bg)[mask].astype(np.uint8)
        out[masks[-1]] = frames[-1][masks[-1]]
    elif method == 'outline':
        for i, (frame, mask) in enumerate(zip(frames, masks)):
            erosion = np.asarray(Image.fromarray(mask.astype(np.uint8)*255).filter(ImageFilter.MinFilter(3))) > 0
            edge = mask & ~erosion
            alpha = .85 if i in prep['selected'] else .25
            out[edge] = (alpha*frame+(1-alpha)*bg)[edge].astype(np.uint8)
        out[masks[-1]] = frames[-1][masks[-1]]
    else:
        raise ValueError(method)
    assert np.array_equal(out[~prep['moving']], prep['base'][~prep['moving']])
    return out


def judge_prompt(kind, case_id):
    return f'''You are an independent visual judge of a locally rendered cartoon animation.
Judge only the two attached images for sample {case_id}. Do not read source files,
other images, manifests or ground truth. Do not use tools or delegate.
{DESCRIPTIONS[kind]}
The clip has 16 samples from 0 through 1500 ms. Camera and scenery do not move.
Give the animal type and behavior for each main body color: red (orange-red),
blue, green (teal), purple. Ignore the green scenery. An animal may be absent
in some screenshots. Do not count temporal copies as extra animals.
Animal types: rabbit, cat, bird, turtle, unknown.
Behavior labels (choose one): stationary (same location, continuously visible),
flashing (same location, intermittently visible), horizontal (straight horizontal),
vertical (straight vertical), jump (one arched left/right path), orbit (closed oval
path), unknown (evidence insufficient). These are possible labels, not a guarantee
every label is present. Do not infer stationary just from a single visible position.
Also count the floating islands in one full scene, not summed across panels.
Return ONLY JSON, with no Markdown or explanation, in this exact structure:
{{"sample":"{case_id}","objects":{{"red":{{"kind":"...","behavior":"..."}},"blue":{{"kind":"...","behavior":"..."}},"green":{{"kind":"...","behavior":"..."}},"purple":{{"kind":"...","behavior":"..."}}}},"islands":0}}
Use unknown rather than inventing information.'''


async def generate():
    OUT.mkdir(parents=True, exist_ok=True)
    if (OUT/'manifest.json').exists():
        raise FileExistsError('Frozen benchmark already exists; use a separate output directory for a new run.')
    manifest = dict(version=1, frozen_before_judging=True, seed=20261207,
                    scope='local synthetic animation, not external verification',
                    input_policy='two 800x400 images per independent sample',
                    sampling='16 controlled animation timestamps, 100 ms apart; not measured live FPS',
                    metrics=['kind /24', 'behavior /24', 'background islands /6', 'all questions /54', 'whole scenes /6'],
                    cases=[], stimuli=[])
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport=dict(width=800, height=400), device_scale_factor=1)
            await page.goto((HERE/'benchmark_scene.html').as_uri())
            for cfg in configurations():
                frames=[]
                start=time.perf_counter()
                for index in range(16):
                    await page.evaluate('([cfg,i])=>renderScene(cfg,i)', [cfg, index])
                    data=await page.locator('#scene').screenshot(animations='disabled')
                    frames.append(np.asarray(Image.open(io.BytesIO(data)).convert('RGB')))
                capture_ms=(time.perf_counter()-start)*1000
                start=time.perf_counter(); prep=preparation(frames,cfg['reference_index'])
                preparation_ms=(time.perf_counter()-start)*1000
                truth=dict(objects={o['color']:dict(kind=o['kind'],behavior=o['behavior']) for o in cfg['objects']},
                           islands=sum(o['islands'] for o in cfg['objects']))
                manifest['cases'].append(dict(id=cfg['case'],config=cfg,truth=truth,
                                             capture_ms=round(capture_ms,2),preparation_ms=round(preparation_ms,2),
                                             selected_indices=prep['selected']))
                for method in METHODS:
                    # Blind IDs encode neither case, strategy nor answer.
                    sample=hashlib.sha256(f"frozen-v1:{cfg['case']}:{method}".encode()).hexdigest()[:10]
                    dest=OUT/'inputs'/sample;dest.mkdir(parents=True,exist_ok=True)
                    Image.fromarray(frames[cfg['reference_index']]).save(dest/'a.png')
                    start=time.perf_counter(); result=composite(method,frames,prep)
                    method_ms=(time.perf_counter()-start)*1000
                    assert result.shape==(400,800,3)
                    Image.fromarray(result).save(dest/'b.png')
                    (dest/'prompt.txt').write_text(judge_prompt(method,sample),encoding='utf-8')
                    manifest['stimuli'].append(dict(sample=sample,case=cfg['case'],method=method,
                        image_a=str((dest/'a.png').resolve()),image_b=str((dest/'b.png').resolve()),
                        prompt=str((dest/'prompt.txt').resolve()),preparation_ms=round(preparation_ms,2),
                        method_ms=round(method_ms,2),two_png_bytes=sum((dest/f).stat().st_size for f in ['a.png','b.png']),
                        hashes={f:hashlib.sha256((dest/f).read_bytes()).hexdigest() for f in ['a.png','b.png']}))
        finally:
            await browser.close()
    (OUT/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    checksum=hashlib.sha256((OUT/'manifest.json').read_bytes()).hexdigest()
    (OUT/'manifest.sha256').write_text(checksum+'  manifest.json\n',encoding='ascii')
    print(json.dumps(dict(cases=len(manifest['cases']),methods=METHODS,independent_samples=len(manifest['stimuli']),
                          manifest_sha256=checksum,output=str(OUT)),indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(); parser.add_argument('action',choices=['generate']);args=parser.parse_args()
    asyncio.run(generate())
