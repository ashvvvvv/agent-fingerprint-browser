"""Pixel-only motion composites; no scene metadata, inference, or I/O.

The caller supplies RGB uint8 screenshots and pixel-derived preparation from
``adaptive_preparation`` or ``preparation``. It separately selects and supplies
the untouched random screenshot to the judge; this module returns only image 2.
"""
from __future__ import annotations

import cv2
import numpy as np


EXTRA_DESCRIPTIONS = {
    'uniform_outline': (
        'Image 1 is one randomly selected untouched original screenshot. '
        'Image 2 retains the pixel-estimated scene background and shows equally '
        'strong, opaque inward contours of detected changing foreground at every '
        'sampled time. Contours are approximately two pixels thick; thin features '
        'can be entirely contour. There is no filled final foreground. At contour '
        'overlaps, the observed RGB with the largest maximum absolute channel '
        'difference from the estimated background wins; ties keep the earlier '
        'sample. Colors are observed scene colors, not time codes. Copies may be '
        'one object at different times. The composite does not encode direction '
        'or frequency; overlap, occlusion, and imperfect pixel masks can hide evidence.'
    ),
    'max_contrast': (
        'Image 1 is one randomly selected untouched original screenshot. '
        'Image 2 retains the pixel-estimated scene background and, at each detected '
        'foreground pixel, uses the observed RGB with the largest maximum absolute '
        'channel difference from the estimated background across all sampled times. '
        'Ties keep the earlier sample. Unchanged pixels remain original. Colors '
        'are observed scene colors, not time codes. Different pixels may come from '
        'different times; copies may be one object at different times. The composite '
        'does not encode direction or frequency, and overlap, occlusion, or imperfect '
        'pixel masks can hide evidence.'
    ),
    'segmented_dense': (
        'Image 1 is one randomly selected untouched original screenshot. Image 2 '
        'is a 2x2 sheet of four chronological intervals in reading order: top left '
        'samples 0-3, top right 4-7, bottom left 8-11, bottom right 12-15. Each '
        'half-size panel retains the pixel-estimated scene background and densely '
        'overlays detected foreground from its four samples in original colors, '
        'with later foreground pixels overwriting earlier ones within that interval. '
        'Colors do not encode time. Copies within or across panels may be one '
        'object at different times. Panels repeat the same scene, so do not sum '
        'scene counts across panels. Overlap, occlusion, imperfect pixel masks, '
        'and downsampling can hide evidence; absence does not by itself prove flashing.'
    ),
}

_SHAPE = (400, 800, 3)
_CONTOUR_KERNEL = np.ones((5, 5), dtype=np.uint8)


def _prepare_inputs(frames, prep):
    """Validate pixels, restrict supplied masks, and preserve exact static RGB."""
    frames = tuple(np.asarray(frame) for frame in frames)
    if not frames:
        raise ValueError('At least one RGB frame is required')
    if any(frame.shape != _SHAPE or frame.dtype != np.uint8 for frame in frames):
        raise ValueError('Frames must be uint8 RGB arrays with shape (400, 800, 3)')
    background = np.asarray(prep['background'], dtype=np.float32)
    base = np.asarray(prep['base'])
    moving = np.asarray(prep['moving'], dtype=bool)
    masks = tuple(np.asarray(mask, dtype=bool) for mask in prep['masks'])
    if background.shape != _SHAPE or not np.isfinite(background).all():
        raise ValueError('background must contain finite RGB pixels with frame shape')
    if base.shape != _SHAPE or base.dtype != np.uint8:
        raise ValueError('base must be a uint8 RGB array with frame shape')
    if moving.shape != _SHAPE[:2]:
        raise ValueError('moving must have frame height and width')
    if len(masks) != len(frames) or any(mask.shape != moving.shape for mask in masks):
        raise ValueError('Exactly one frame-sized foreground mask is required per frame')

    varying = np.zeros(moving.shape, dtype=bool)
    for frame in frames[1:]:
        varying |= np.any(frame != frames[0], axis=2)
    active = moving & varying
    masks = tuple(mask & active for mask in masks)
    base = base.copy()
    base[~varying] = frames[0][~varying]
    return frames, background, base, masks


def _strongest_observation(frames, background, base, masks, outlines=False):
    """Keep actual observed RGB, resolving overlaps without temporal weighting."""
    out = base.copy()
    best = np.full(base.shape[:2], -np.inf, dtype=np.float32)
    for frame, mask in zip(frames, masks):
        if outlines:
            # A radius-two erosion yields an inward two-pixel boundary, including
            # foreground touching the image border. Never dilate into static pixels.
            interior = cv2.erode(
                mask.astype(np.uint8), _CONTOUR_KERNEL,
                borderType=cv2.BORDER_CONSTANT, borderValue=0,
            ).astype(bool)
            mask = mask & ~interior
        contrast = np.max(np.abs(frame.astype(np.float32) - background), axis=2)
        take = mask & (contrast > best)
        out[take] = frame[take]
        best[take] = contrast[take]
    return out


def compress(method, frames, prep):
    """Return one uint8 (400, 800, 3) composite without modifying inputs.

    Only ``background``, ``base``, ``moving``, and ``masks`` are read from prep.
    These must be derived solely from screenshot pixels. Full-size methods accept
    any nonempty frame sequence. ``segmented_dense`` requires exactly 16 frames
    so every chronological panel contains exactly four consecutive samples.
    """
    if method not in EXTRA_DESCRIPTIONS:
        raise ValueError(f'Unknown motion compression method: {method!r}')
    frames, background, base, masks = _prepare_inputs(frames, prep)
    if method == 'uniform_outline':
        return _strongest_observation(frames, background, base, masks, outlines=True)
    if method == 'max_contrast':
        return _strongest_observation(frames, background, base, masks)

    if len(frames) != 16:
        raise ValueError('segmented_dense requires exactly 16 frames (four per interval)')
    out = np.empty(_SHAPE, dtype=np.uint8)
    for panel in range(4):
        overlay = base.copy()
        for index in range(panel * 4, (panel + 1) * 4):
            overlay[masks[index]] = frames[index][masks[index]]
        tile = cv2.resize(overlay, (400, 200), interpolation=cv2.INTER_AREA)
        row, column = divmod(panel, 2)
        out[row * 200:(row + 1) * 200, column * 400:(column + 1) * 400] = tile
    return out
