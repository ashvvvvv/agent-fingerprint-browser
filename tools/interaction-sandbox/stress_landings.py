"""Prespecified stress cases, plus one lower-contrast pixel-mask candidate."""
import argparse
import asyncio
import numpy as np
from landings_benchmark import HERE, configurations, generate
from benchmark import select_indices
from robust_benchmark import adaptive_preparation
from motion_registration import register_translation
from motion_compression import compress, EXTRA_DESCRIPTIONS

OUT=HERE/'results'/'landings-stress'
METHODS=['adaptive_dense','adaptive_sparse','adaptive_outline','stabilized_outline',
         'uniform_outline','max_contrast','segmented_dense','sensitive_outline','registered_outline']
DESCRIPTION=('Image 1 is one random untouched screenshot. Image 2 retains scene '
    'background and equally strong two-pixel motion contours from every sampled '
    'time, with original colors and no opaque final body. Compared with the usual '
    'mask, the pixel-change threshold is lowered relative to an estimate of the '
    'quietest-pixel noise floor. No scene labels or semantic tracking are used. '
    'Copies may be one object at different times. No time, direction, or frequency '
    'is encoded; overlap and mask noise may hide evidence.')
REGISTERED_DESCRIPTION=('Image 1 is a random untouched screenshot. Image 2 uses '
    'pixel feature-track consensus to attempt camera translation alignment toward '
    'image 1, then retains scenery and equally strong two-pixel contours for all '
    'sampled times. Copies may be one animal at different times. Colors are observed '
    'colors, not time codes. Alignment and masks may be imperfect.')

def stress_cases(seed):
    original=configurations(seed)
    result=[]
    for family,indices in [('small',[0,1]),('low_contrast',[2,3]),('camera_crowded',[6,7])]:
        for variant,index in enumerate(indices):
            cfg=original[index];cfg['case']=f'{family}-{variant+1}';cfg['family']=family
            cfg['render_family']='camera' if family=='camera_crowded' else ('dark' if family=='small' and variant else 'bright')
            if family=='small':cfg['scale']*=.48
            elif family=='low_contrast':
                cfg['flat_background']='#e5e5e5'
                for o,col in zip(cfg['objects'],['#eccfd3','#ceddec','#cde7d5','#decee9']):o['hex']=col
            else:
                cfg['camera_amplitude']=65;cfg['camera_vertical']=26;cfg['scale']*=1.12
                # Retain order but reduce height gaps, increasing head/foot ambiguity.
                for o in cfg['objects']:o['height']=92+12*([44,72,100,128].index(o['height']))
            result.append(cfg)
    return result

def stress_compress(method,frames,prep):
    if method=='registered_outline':
        index=prep['reference_index'];aligned,_=register_translation(frames,index)
        return compress('uniform_outline',aligned,adaptive_preparation(aligned,index))
    if method!='sensitive_outline':return compress(method,frames,prep)
    stack=np.stack(frames).astype(np.float32)
    # Estimate from pixels only. The 40th percentile suppresses moving objects.
    noise=float(np.quantile(stack.std(axis=0).mean(axis=2),.40))
    threshold=max(8.,noise*4)
    moving=stack.var(axis=0).mean(axis=2)>max(1.,noise*noise*3)
    masks=[moving&(np.max(np.abs(f.astype(np.float32)-prep['background']),axis=2)>threshold) for f in frames]
    base=prep['base'].copy();base[moving]=prep['background'][moving].astype(np.uint8)
    sensitive=dict(background=prep['background'],base=base,moving=moving,masks=masks,selected=select_indices(masks))
    return compress('uniform_outline',frames,sensitive)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['generate','score']);args=parser.parse_args()
    if args.action=='generate':
        asyncio.run(generate(out=OUT,seed=20261207279,methods=METHODS,tag='landings-stress-v1',
            extra_compress=stress_compress,extra_descriptions={**EXTRA_DESCRIPTIONS,'sensitive_outline':DESCRIPTION,
                'registered_outline':REGISTERED_DESCRIPTION},
            case_factory=stress_cases))
    else:
        import score_landings
        score_landings.OUT=OUT;score_landings.NAMES.update({'uniform_outline':'全程等权粗轮廓',
            'max_contrast':'最大对比度叠加','segmented_dense':'四时段分别叠加','sensitive_outline':'低对比度敏感轮廓',
            'registered_outline':'特征稳像全程轮廓'})
        raise SystemExit(score_landings.main([]))
