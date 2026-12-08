"""Registered sensitive outlines from the 2026-12-08 motion archive.

Adjacent-frame feature consensus aligns the camera; original RGB contours
retain low-contrast motion. No model calls, labels or browser operations.
The archived 800x400 examples stay pixel-identical; input sizes may vary.
"""
from __future__ import annotations
import random
from typing import Any
from PIL import Image
import cv2
import numpy as np

def _direct_registration(frames, reference_index):
    reference=frames[reference_index]
    gray_ref=cv2.cvtColor(reference,cv2.COLOR_RGB2GRAY)
    points=(cv2.goodFeaturesToTrack(gray_ref,maxCorners=600,qualityLevel=.015,minDistance=6)
            if min(gray_ref.shape)>=32 else None)
    aligned=[];diagnostics=[];height,width=gray_ref.shape
    for i,frame in enumerate(frames):
        diag=dict(frame=i,accepted=False,dx=0.,dy=0.,tracks=0,inliers=0)
        if i==reference_index or points is None or len(points)<12:
            aligned.append(frame.copy());diagnostics.append(diag);continue
        gray=cv2.cvtColor(frame,cv2.COLOR_RGB2GRAY)
        target,ok,err=cv2.calcOpticalFlowPyrLK(gray_ref,gray,points,None,
            winSize=(25,25),maxLevel=3,criteria=(cv2.TERM_CRITERIA_COUNT|cv2.TERM_CRITERIA_EPS,40,.01))
        if target is None:
            aligned.append(frame.copy());diagnostics.append(diag);continue
        back,back_ok,_=cv2.calcOpticalFlowPyrLK(gray,gray_ref,target,None,
            winSize=(25,25),maxLevel=3,criteria=(cv2.TERM_CRITERIA_COUNT|cv2.TERM_CRITERIA_EPS,40,.01))
        if back is None or back_ok is None or err is None:
            aligned.append(frame.copy());diagnostics.append(diag);continue
        keep=ok[:,0].astype(bool)&back_ok[:,0].astype(bool)&(err[:,0]<30)&(np.linalg.norm((back-points)[:,0],axis=1)<1.2)
        a=points[keep,0];b=target[keep,0];diag['tracks']=len(a)
        if len(a)<12:
            aligned.append(frame.copy());diagnostics.append(diag);continue
        affine,inliers=cv2.estimateAffinePartial2D(a,b,method=cv2.RANSAC,ransacReprojThreshold=1.3,maxIters=2000)
        if affine is None or inliers is None:
            aligned.append(frame.copy());diagnostics.append(diag);continue
        chosen=inliers[:,0].astype(bool);diag['inliers']=int(chosen.sum())
        shifts=(b-a)[chosen];dx,dy=np.median(shifts,axis=0)
        diag.update(dx=round(float(dx),3),dy=round(float(dy),3))
        spatial=np.ptp(a[chosen],axis=0)
        consensus=(chosen.sum()>=12 and chosen.mean()>=.60 and
                   (spatial[0]>width*.40 or spatial[1]>height*.40) and
                   np.max(np.abs(affine[:,:2]-np.eye(2)))<.025 and
                   abs(dx)<width*.125 and abs(dy)<height*.175)
        out=frame.copy()
        if consensus and math_hypot(dx,dy)>.4:
            transform=np.array([[1,0,-dx],[0,1,-dy]],dtype=np.float32)
            candidate=_warp(frame,transform,reference)
            # Compare only informative gradient pixels. Flat sky used to drown
            # out the registration signal under a global trimmed-error gate.
            gx=cv2.Sobel(gray_ref,cv2.CV_32F,1,0);gy=cv2.Sobel(gray_ref,cv2.CV_32F,0,1)
            edges=(np.abs(gx)+np.abs(gy))>35
            edges[:12]=False;edges[-12:]=False;edges[:,:12]=False;edges[:,-12:]=False
            before=np.abs(gray.astype(np.float32)-gray_ref)[edges]
            after=np.abs(cv2.cvtColor(candidate,cv2.COLOR_RGB2GRAY).astype(np.float32)-gray_ref)[edges]
            if before.size>100 and float(after.mean())<float(before.mean())*.85:
                out=candidate;diag['accepted']=True
        aligned.append(out);diagnostics.append(diag)
    return aligned,diagnostics

def math_hypot(dx,dy):
    return float(np.sqrt(dx*dx+dy*dy))

def _warp(frame,transform,reference):
    height,width=frame.shape[:2]
    candidate=cv2.warpAffine(frame,transform,(width,height),borderMode=cv2.BORDER_CONSTANT)
    support=cv2.warpAffine(np.ones((height,width),dtype=np.float32),transform,(width,height),flags=cv2.INTER_LINEAR)
    valid=support>=1.-1e-6
    # Uncovered edges use actual reference pixels, not black or reflected copies.
    candidate[~valid]=reference[~valid]
    return candidate

def register_translation(frames,reference_index):
    # Adjacent-frame tracking avoids matching a repeating island/column one
    # period away when a distant frame is compared directly with the reference.
    n=len(frames);height,width=frames[0].shape[:2]
    steps=[(0.,0.)];valid=[True]
    for i in range(1,n):
        _,diags=_direct_registration([frames[i-1],frames[i]],0);d=diags[1]
        dx,dy=d['dx'],d['dy']
        quiet=(math_hypot(dx,dy)<=.4 and d['inliers']>=12 and d['inliers']/max(d['tracks'],1)>=.60)
        ok=(d['accepted'] or quiet) and abs(dx)<width*.04 and abs(dy)<height*.06
        steps.append((dx,dy));valid.append(ok)
    positions=np.cumsum(np.asarray(steps),axis=0)
    reference=frames[reference_index];gray_ref=cv2.cvtColor(reference,cv2.COLOR_RGB2GRAY)
    gx=cv2.Sobel(gray_ref,cv2.CV_32F,1,0);gy=cv2.Sobel(gray_ref,cv2.CV_32F,0,1)
    edges=(np.abs(gx)+np.abs(gy))>35
    edges[:12]=False;edges[-12:]=False;edges[:,:12]=False;edges[:,-12:]=False
    aligned=[];diagnostics=[]
    for i,frame in enumerate(frames):
        dx,dy=positions[i]-positions[reference_index]
        diag=dict(frame=i,accepted=False,dx=round(float(dx),3),dy=round(float(dy),3),
                  path_valid=all(valid[min(i,reference_index)+1:max(i,reference_index)+1]))
        out=frame.copy()
        if i!=reference_index and diag['path_valid'] and math_hypot(dx,dy)>.4:
            transform=np.array([[1,0,-dx],[0,1,-dy]],dtype=np.float32)
            candidate=_warp(frame,transform,reference)
            before=np.abs(cv2.cvtColor(frame,cv2.COLOR_RGB2GRAY).astype(np.float32)-gray_ref)[edges]
            after=np.abs(cv2.cvtColor(candidate,cv2.COLOR_RGB2GRAY).astype(np.float32)-gray_ref)[edges]
            if before.size>100 and float(after.mean())<float(before.mean())*.85:
                out=candidate;diag['accepted']=True
        aligned.append(out);diagnostics.append(diag)
    return aligned,diagnostics


DEFAULT_REFERENCE_SEED = 20261207


def registered_sensitive_outline(
    frames: list[Image.Image], reference_index: int | None = None,
) -> tuple[Image.Image, dict[str, Any]]:
    """Compose motion in the untouched reference frame's coordinate system.

    Supports any common positive RGB size and at least two frames. The archive's
    deterministic seed chooses the reference when omitted. Original colors and
    equal contour weights do not encode direction, order or frequency.
    """
    if len(frames) < 2:
        raise ValueError("At least two frames are required")
    size = frames[0].size
    if min(size) < 1 or any(frame.size != size for frame in frames):
        raise ValueError("All frames must have the same positive size")
    if reference_index is None:
        reference_index = random.Random(DEFAULT_REFERENCE_SEED).randrange(len(frames))
    if type(reference_index) is not int or not 0 <= reference_index < len(frames):
        raise ValueError("reference_index must be an integer within the captured frames")
    pixels = [np.asarray(frame.convert("RGB")) for frame in frames]
    aligned, registration = register_translation(pixels, reference_index)
    stack = np.stack(aligned).astype(np.float32)
    median = np.median(stack, axis=0)
    nearest = np.abs(stack - median).sum(axis=3).argmin(axis=0)
    background = np.take_along_axis(stack, nearest[None, ..., None], axis=0)[0]
    base = aligned[reference_index].copy()
    variance = stack.var(axis=0)
    original_moving = variance.mean(axis=2) > 4
    base[original_moving] = background[original_moving].astype(np.uint8)
    noise = float(np.quantile(np.sqrt(variance).mean(axis=2), .40))
    threshold = max(8., noise * 4)
    moving = variance.mean(axis=2) > max(1., noise * noise * 3)
    masks = [moving & (np.max(np.abs(frame.astype(np.float32) - background), axis=2) > threshold)
             for frame in aligned]
    base[moving] = background[moving].astype(np.uint8)
    varying = np.zeros(size[::-1], dtype=bool)
    for frame in aligned[1:]:
        varying |= np.any(frame != aligned[0], axis=2)
    base[~varying] = aligned[0][~varying]
    active = moving & varying
    out = base.copy()
    best = np.full(size[::-1], -np.inf, dtype=np.float32)
    kernel = np.ones((5, 5), dtype=np.uint8)
    for frame, mask in zip(aligned, masks):
        mask = mask & active
        interior = cv2.erode(mask.astype(np.uint8), kernel,
                             borderType=cv2.BORDER_CONSTANT, borderValue=0).astype(bool)
        contour = mask & ~interior
        contrast = np.max(np.abs(frame.astype(np.float32) - background), axis=2)
        take = contour & (contrast > best)
        out[take] = frame[take]
        best[take] = contrast[take]
    return Image.fromarray(out), {
        "method": "registered_sensitive_outline",
        "reference_index": reference_index,
        "registration": registration,
        "noise_floor": round(noise, 5),
        "foreground_threshold": round(threshold, 5),
        "motion_pixels": int(np.count_nonzero(active)),
        "motion_ratio": round(float(np.mean(active)), 6),
        "time_order_encoded": False,
    }
