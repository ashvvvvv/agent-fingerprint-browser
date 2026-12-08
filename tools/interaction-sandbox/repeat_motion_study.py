"""Freeze two further independent judgments of five existing stress inputs."""
import hashlib,json
from pathlib import Path

HERE=Path(__file__).resolve().parent
BASE=HERE/'results'/'landings-stress';OUT=HERE/'results'/'landings-repeats'
METHODS=['adaptive_outline','max_contrast','segmented_dense','sensitive_outline','registered_outline']

if __name__=='__main__':
    if (OUT/'manifest.json').exists():raise FileExistsError('Repeat plan already frozen')
    raw=(BASE/'manifest.json').read_bytes();base=json.loads(raw)
    base_hash=hashlib.sha256(raw).hexdigest()
    if base_hash!=(BASE/'manifest.sha256').read_text().split()[0]:raise ValueError('Base plan drift')
    m=dict(version=1,base_directory=str(BASE.resolve()),base_manifest_sha256=base_hash,
        methods=METHODS,extra_repetitions=2,underlying_scenes=6,stimuli=[],
        scope='repeat-only: no new source scenes; candidates selected after first stress results')
    for source in base['stimuli']:
        if source['method'] not in METHODS:continue
        for repetition in [2,3]:
            sample=hashlib.sha256(f'motion-repeat-v1:{source["sample"]}:{repetition}'.encode()).hexdigest()[:12]
            dest=OUT/'prompts'/f'{sample}.txt';dest.parent.mkdir(parents=True,exist_ok=True)
            original=Path(source['prompt']).read_text(encoding='utf-8')
            dest.write_text(original.replace(source['sample'],sample),encoding='utf-8')
            m['stimuli'].append(dict(sample=sample,source_sample=source['sample'],repeat=repetition,
                **{k:source[k] for k in ['case','family','method','image_a','image_b','hashes']},
                prompt=str(dest.resolve()),prompt_sha256=hashlib.sha256(dest.read_bytes()).hexdigest()))
    assert len(m['stimuli'])==60
    raw=json.dumps(m,indent=2).encode('utf-8');(OUT/'manifest.json').write_bytes(raw)
    (OUT/'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest()+'  manifest.json\n',encoding='ascii')
    print(json.dumps(dict(underlying_scenes=6,new_judgments=60,additional_repetitions=2)))
