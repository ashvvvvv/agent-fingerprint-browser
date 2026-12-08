"""Fresh-scene validation of four baselines and three pixel-only candidates."""
import argparse
import asyncio
from pathlib import Path

from landings_benchmark import generate, HERE
from motion_compression import compress, EXTRA_DESCRIPTIONS

OUT=HERE/'results'/'landings-validation'
METHODS=['adaptive_dense','adaptive_sparse','adaptive_outline','stabilized_outline',
         'uniform_outline','max_contrast','segmented_dense']

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['generate','score'])
    args=parser.parse_args()
    if args.action=='generate':
        asyncio.run(generate(out=OUT,seed=20261207931,methods=METHODS,tag='landings-heldout-v1',
            extra_compress=compress,extra_descriptions=EXTRA_DESCRIPTIONS))
    else:
        import score_landings
        score_landings.OUT=OUT
        score_landings.NAMES.update({'uniform_outline':'全程等权粗轮廓',
            'max_contrast':'最大对比度叠加','segmented_dense':'四时段分别叠加'})
        raise SystemExit(score_landings.main([]))
