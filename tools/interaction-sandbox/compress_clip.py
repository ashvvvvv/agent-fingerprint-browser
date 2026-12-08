"""Create exactly two image inputs from an existing LOCAL screenshot sequence."""
import argparse,json,random,re,time
from pathlib import Path
import numpy as np
from PIL import Image
from benchmark import composite
from landings_benchmark import METHODS as BASE_METHODS,montage8
from robust_benchmark import adaptive_preparation,stabilize
from motion_compression import EXTRA_DESCRIPTIONS,compress
from stress_landings import stress_compress
from hybrid_motion_study import hybrid_compress

METHODS=list(dict.fromkeys(BASE_METHODS+list(EXTRA_DESCRIPTIONS)+['sensitive_outline','registered_outline','registered_sensitive_outline']))

def natural_key(path):
    return [int(v) if v.isdigit() else v.casefold() for v in re.split('(\\d+)',path.name)]

def compress_screenshots(paths,method,reference_index):
    frames=[np.asarray(Image.open(p).convert('RGB')) for p in paths]
    if len(frames)<2:raise ValueError('At least two captured PNG screenshots are required')
    if any(f.shape!=(400,800,3) for f in frames):raise ValueError('This experimental implementation requires 800x400 screenshots')
    if not 0<=reference_index<len(frames):raise ValueError('Reference index out of range')
    if method in ['montage','montage8','segmented_dense'] and len(frames)!=16:
        raise ValueError('This fixed-layout experimental method requires exactly16 screenshots')
    if method=='registered_sensitive_outline':
        return frames[reference_index].copy(),hybrid_compress(frames,reference_index)
    prep=adaptive_preparation(frames,reference_index);prep['reference_index']=reference_index
    if method.startswith('adaptive_'):out=composite(method.removeprefix('adaptive_'),frames,prep)
    elif method=='stabilized_outline':
        aligned,_=stabilize(frames,reference_index);out=composite('outline',aligned,adaptive_preparation(aligned,reference_index))
    elif method in ['endpoints','montage']:out=composite(method,frames,prep)
    elif method=='montage8':out=montage8(frames)
    elif method in ['sensitive_outline','registered_outline']:out=stress_compress(method,frames,prep)
    else:out=compress(method,frames,prep)
    return frames[reference_index].copy(),out

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('screenshots',type=Path);p.add_argument('--output-dir',type=Path,required=True)
    p.add_argument('--method',choices=METHODS,default='registered_sensitive_outline')
    p.add_argument('--reference-index',type=int);p.add_argument('--seed',type=int,default=20261207)
    args=p.parse_args();paths=sorted(args.screenshots.glob('*.png'),key=natural_key)
    if not paths:p.error('No captured PNG screenshots found')
    if args.screenshots.resolve()==args.output_dir.resolve():p.error('Choose a separate output folder')
    index=args.reference_index if args.reference_index is not None else random.Random(args.seed).randrange(len(paths))
    start=time.perf_counter();original,result=compress_screenshots(paths,args.method,index)
    elapsed_ms=(time.perf_counter()-start)*1000
    args.output_dir.mkdir(parents=True,exist_ok=True)
    Image.fromarray(original).save(args.output_dir/'reference.png')
    Image.fromarray(result).save(args.output_dir/'composite.png')
    metadata=dict(method=args.method,reference_index=index,frame_count=len(paths),
        dimensions=[800,400],preprocess_and_read_ms=round(elapsed_ms,2),llm_calls_during_processing=0,
        source_files=[str(f.resolve()) for f in paths],output_images=['reference.png','composite.png'])
    (args.output_dir/'metadata.json').write_text(json.dumps(metadata,indent=2),encoding='utf-8')
    print(json.dumps(metadata))
