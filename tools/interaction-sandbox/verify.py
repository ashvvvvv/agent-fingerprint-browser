"""Verify generic CDP drag and image aggregation on a self-contained local page."""
from __future__ import annotations

import asyncio
import io
import json
import random
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mcp'))
from fp_harness_pkg.input_dispatch import dispatch_mouse_drag


def select_trail_indices(masks, *, max_frames=6, min_change=0.65):
    """Thin silhouettes by foreground pixel overlap, with no object recognition."""
    selected = [0]
    for index in range(1, len(masks)):
        previous, current = masks[selected[-1]], masks[index]
        union = np.count_nonzero(previous | current)
        change = np.count_nonzero(previous ^ current) / max(union, 1)
        if change >= min_change:
            selected.append(index)
    if selected[-1] != len(masks) - 1:
        selected.append(len(masks) - 1)
    if len(selected) > max_frames:
        positions = np.linspace(0, len(selected) - 1, max_frames).round().astype(int)
        selected = [selected[position] for position in positions]
    return selected


async def main():
    output = Path(__file__).resolve().parent / 'results'
    output.mkdir(exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={'width': 1100, 'height': 1100})
            await page.goto(Path(__file__).with_name('index.html').as_uri())
            await page.evaluate('pauseAt(0)')
            session = await page.context.new_cdp_session(page)

            class Adapter:
                active_session_id = 'local'
                css_w, css_h, dpr = 1100, 1100, 1
                last_mouse_xy = (0, 0)

                async def send(self, method, params, **kwargs):
                    return await session.send(method, params)

            box = await page.locator('#handle').bounding_box()
            start = (box['x'] + 20, box['y'] + 18)
            await dispatch_mouse_drag(Adapter(), start, (start[0] + 180, start[1]),
                                      duration_ms=240, humanize=False)
            state = await page.evaluate('testState')
            assert abs(state['handle'] - 180) <= 1, state
            assert abs(state['piece'] - 150) <= 1, state
            assert state['releases'] == 1, state

            # Waypoint regression: the polyline must end at the same offset and
            # release exactly once, regardless of the intermediate points.
            await page.click('#reset')
            box = await page.locator('#handle').bounding_box()
            start = (box['x'] + 20, box['y'] + 18)
            await dispatch_mouse_drag(
                Adapter(), start, (start[0] + 180, start[1]),
                duration_ms=420, humanize=False,
                waypoints=[(start[0] + 60, start[1] + 30), (start[0] + 120, start[1] - 20)],
            )
            state = await page.evaluate('testState')
            assert abs(state['handle'] - 180) <= 1, state
            assert abs(state['piece'] - 150) <= 1, state
            assert state['releases'] == 1, state
            await page.screenshot(path=str(output / 'page.png'), full_page=True)

            frames = []
            for t in range(0, 1600, 100):
                await page.evaluate('(t)=>pauseAt(t)', t)
                raw = await page.locator('#motion').screenshot()
                frames.append(np.asarray(Image.open(io.BytesIO(raw)).convert('RGB')))
            stack = np.stack(frames).astype(np.float32)
            # Dark shapes on a light background: minimum preserves their trails.
            trail = stack.min(axis=0).astype(np.uint8)
            median = np.median(stack, axis=0).astype(np.uint8)
            variance = stack.var(axis=0).mean(axis=2)
            # Default model input: one untouched random frame and one motion
            # composite from the same capture, with identical pixel geometry.
            reference_index = random.SystemRandom().randrange(len(frames))
            reference = frames[reference_index]
            Image.fromarray(reference).save(output / 'reference-frame.png')

            # This controlled scene has dark objects on a light background.
            # Select an actual observed pixel with maximum luminance, rather
            # than making an RGB color by independently maximizing channels.
            # This assumption is specific to the local demo.
            luminance = stack @ np.array([0.2126, 0.7152, 0.0722])
            background_index = luminance.argmax(axis=0)
            background = np.take_along_axis(
                stack, background_index[None, ..., None], axis=0
            )[0]
            moving = variance > 1
            composite = reference.copy()
            composite[moving] = background[moving].astype(np.uint8)
            masks = [moving & (np.max(np.abs(frame.astype(np.float32) - background), axis=2) > 24)
                     for frame in frames]
            occupied = np.logical_or.reduce(masks)
            selected_indices = select_trail_indices(masks)
            # A faint footprint preserves all observed positions, including
            # brief appearances missed by the sparse silhouette selection.
            for frame, mask in zip(frames, masks):
                blended = frame * 0.20 + background * 0.80
                composite[mask] = blended[mask].astype(np.uint8)
            for index in selected_indices:
                blended = frames[index] * 0.70 + background * 0.30
                composite[masks[index]] = blended[masks[index]].astype(np.uint8)
            current = masks[-1]
            composite[current] = frames[-1][current]
            assert occupied.any(), 'No motion foreground was accumulated'
            assert len(selected_indices) <= 6
            assert np.all(np.any(composite[occupied] != background[occupied].astype(np.uint8), axis=1))
            assert np.array_equal(composite[~moving], reference[~moving])
            assert np.array_equal(composite[current], frames[-1][current])
            Image.fromarray(composite).save(output / 'motion-composite.png')
            # Keep the earlier preview filename pointing to the current style.
            Image.fromarray(composite).save(output / 'persistent-trails.png')
            assert np.array_equal(np.asarray(Image.open(output / 'reference-frame.png')), reference)
            assert Image.open(output / 'motion-composite.png').size == Image.open(output / 'reference-frame.png').size
            inputs = {
                'scene': 'local synthetic island animation',
                'images': [
                    {'file': 'reference-frame.png', 'role': 'unaltered appearance reference',
                     'frame_index': reference_index, 'time_ms': reference_index * 100},
                    {'file': 'motion-composite.png', 'role': 'persistent motion trails with original background',
                     'start_ms': 0, 'end_ms': 1500},
                ],
                'geometry': {'width': reference.shape[1], 'height': reference.shape[0],
                             'same_crop_and_scale': True},
                'processing': {'llm_calls': 0, 'reference_selection': 'random',
                               'silhouette_selection': 'foreground pixel overlap',
                               'selected_frame_indices': selected_indices,
                               'max_silhouette_frames': 6,
                               'all_sampled_positions_retained_as_faint_footprint': True,
                               'arrows': False},
                'interpretation': 'Image 1 shows appearance at one instant. Image 2 aggregates positions; repeated silhouettes do not imply additional objects. Neither image alone proves temporal order.',
                'limitations': 'Bright-background assumption; not general object tracking. Occluded or never-uncovered background cannot be recovered reliably.',
            }
            assert len(inputs['images']) == 2
            (output / 'model-input.json').write_text(json.dumps(inputs, indent=2), encoding='utf-8')
            heat = (variance / max(float(variance.max()), 1) * 255).astype(np.uint8)
            heat_rgb = np.stack([heat, heat // 2, np.zeros_like(heat)], axis=2)
            panels = [('Frame 0', frames[0]), ('Temporal minimum: trails', trail),
                      ('Temporal variance: motion', heat_rgb), ('Temporal median', median)]
            grid = Image.new('RGB', (1604, 868), '#e2e8f0')
            draw = ImageDraw.Draw(grid)
            for i, (title, pixels) in enumerate(panels):
                x, y = (i % 2) * 802, (i // 2) * 434
                draw.text((x + 12, y + 8), title, fill='#17324d')
                grid.paste(Image.fromarray(pixels), (x, y + 30))
            grid.save(output / 'motion-comparison.png')
            regions = {'horizontal': (20, 20, 380, 180), 'blink': (420, 20, 780, 180),
                       'static': (20, 220, 380, 380), 'circular': (420, 220, 780, 380)}
            scores = {name: round(float(variance[y0:y1, x0:x1].mean()), 3)
                      for name, (x0, y0, x1, y1) in regions.items()}
            assert scores['static'] == 0, scores
            assert all(scores[n] > 0 for n in ('horizontal', 'blink', 'circular')), scores
            report = {'scope': 'local synthetic UI; no CAPTCHA service',
                      'drag': state, 'frames': len(frames),
                      'sampling': 'controlled animation times, 100ms apart; not measured live FPS',
                      'variance': scores, 'checks_passed': True,
                      'model_image_count': len(inputs['images']),
                      'silhouette_frames': len(selected_indices),
                      'selected_frame_indices': selected_indices,
                      'reference_frame_index': reference_index,
                      'unchanged_pixels_preserved': True}
            (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
            print(json.dumps(report, indent=2))
        finally:
            await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
