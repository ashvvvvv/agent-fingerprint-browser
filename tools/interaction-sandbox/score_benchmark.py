"""Score frozen, independent visual responses without changing stimuli or truth."""
from __future__ import annotations

import argparse
import hashlib
import json
import statistics
from collections import Counter
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent/'results'/'blind-benchmark'
NAMES = {'endpoints':'两张原始截图', 'dense':'全量实心残影', 'sparse':'稀疏半透明残影',
         'outline':'轮廓残影', 'montage':'四格时间拼图'}


def score(*, allow_partial=False):
    raw_manifest=(OUT/'manifest.json').read_bytes()
    expected=(OUT/'manifest.sha256').read_text().split()[0]
    assert hashlib.sha256(raw_manifest).hexdigest()==expected, 'Frozen manifest changed'
    manifest=json.loads(raw_manifest)
    truths={c['id']:c['truth'] for c in manifest['cases']}
    cases=[]
    for s in manifest['stimuli']:
        for label,path in [('a.png',s['image_a']),('b.png',s['image_b'])]:
            assert hashlib.sha256(Path(path).read_bytes()).hexdigest()==s['hashes'][label], f'Stimulus changed: {s["sample"]}'
        response_path=OUT/'responses'/f'{s["sample"]}.json'
        if not response_path.exists():
            continue
        raw=json.loads(response_path.read_text(encoding='utf-8'))
        answer=raw.get('parsed')
        assert answer and answer['sample']==s['sample'], f'Invalid response {s["sample"]}'
        truth=truths[s['case']]
        details=[]
        for color, fields in truth['objects'].items():
            for question, expected_answer in fields.items():
                actual=answer.get('objects',{}).get(color,{}).get(question,'missing')
                details.append(dict(question=question,color=color,expected=expected_answer,
                                    actual=actual,correct=actual==expected_answer))
        details.append(dict(question='islands',expected=truth['islands'],actual=answer.get('islands'),
                            correct=truth['islands']==answer.get('islands')))
        cases.append(dict(sample=s['sample'],case=s['case'],method=s['method'],details=details,
                          correct=sum(d['correct'] for d in details),total=len(details),
                          unknown=sum(d['actual']=='unknown' for d in details),
                          agent_id=raw['agent_id'],observed_elapsed_s=raw.get('observed_elapsed_s')))
    if len(cases)!=len(manifest['stimuli']) and not allow_partial:
        raise RuntimeError(f'Incomplete evaluation: {len(cases)}/{len(manifest["stimuli"])}. Final comparison requires every planned response.')
    assert len({c['agent_id'] for c in cases})==len(cases), 'A judge was reused between samples'
    methods=[]
    for method,label in NAMES.items():
        runs=[c for c in cases if c['method']==method]
        if not runs:
            continue
        details=[d for c in runs for d in c['details']]
        counts={q:dict(correct=sum(d['correct'] for d in details if d['question']==q),
                       total=sum(d['question']==q for d in details)) for q in ['kind','behavior','islands']}
        counts['overall']=dict(correct=sum(d['correct'] for d in details),total=len(details))
        counts['whole_scene']=dict(correct=sum(c['correct']==c['total'] for c in runs),total=len(runs))
        costs=[s for s in manifest['stimuli'] if s['method']==method]
        behavior_detail={b:dict(correct=sum(d['correct'] for d in details if d['question']=='behavior' and d['expected']==b),
                                total=sum(d['question']=='behavior' and d['expected']==b for d in details))
                         for b in ['stationary','flashing','horizontal','vertical','jump','orbit']}
        methods.append(dict(method=method,label=label,counts=counts,behavior_detail=behavior_detail,
                            unknown=sum(c['unknown'] for c in runs),
                            median_processing_ms=round(statistics.median(s['method_ms']+(s['preparation_ms'] if method not in ['endpoints','montage'] else 0) for s in costs),2),
                            median_two_png_bytes=int(statistics.median(s['two_png_bytes'] for s in costs))))
    report=dict(scope=manifest['scope'],is_partial=len(cases)!=len(manifest['stimuli']),frozen_manifest_sha256=expected,completed_samples=len(cases),
                expected_samples=len(manifest['stimuli']),independent_scenes=len(truths),
                judge_policy='Fresh subagent per pair, parent model inherited, reasoning effort medium, no ground truth or other treatments supplied',
                cost_note='PNG bytes are not model tokens. Processing excludes capture, PNG serialization, and model inference. Observed agent elapsed time includes orchestration and contention, not API latency.',
                limitations=['Six generated scenes, one visual-model family, one run per scene and method; exploratory paired comparison only.',
                             'Object and question scores within a scene are correlated, not independent trials.',
                             'Bright-background foreground extraction, fixed camera, no inter-object overlap or external validation services.',
                             'Some behavior information is absent from particular representations. Unknown scores zero but is reported separately.',
                             'The same animal choices and motion categories are supplied to all judges; this is a closed-label task.'],
                methods=methods,cases=cases)
    (OUT/'scores.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
    fmt=lambda c:f'{c["correct"]}/{c["total"]} ({100*c["correct"]/c["total"]:.1f}%)'
    lines=['# 两图动态图像识别盲测','',f'完成 {len(cases)}/{len(manifest["stimuli"])} 个独立识图任务；底层场景为 {len(truths)} 个。','',
           '| 方案 | 物体类型 | 行为 | 背景岛屿数 | 总正确 | 整场全对 | 无法判断 |',
           '|---|---:|---:|---:|---:|---:|---:|']
    for m in methods:
        lines.append('| '+m['label']+' | '+' | '.join(fmt(m['counts'][q]) for q in ['kind','behavior','islands','overall','whole_scene'])+f' | {m["unknown"]} |')
    lines+=['','## 预处理开销','', '| 方案 | 中位处理时间 | 两张 PNG 中位大小 |','|---|---:|---:|']
    for m in methods:
        lines.append(f'| {m["label"]} | {m["median_processing_ms"]:.2f} ms | {m["median_two_png_bytes"]/1024:.1f} KiB |')
    lines+=['','预处理时间不含截图、保存 PNG、模型推理；PNG 大小不等于模型 token。子代任务墙钟耗时包含编排等待和并行争用，不作 API 延迟比较。','',
            '## 逐场景得分（每场 9 题）','', '| 场景 | '+' | '.join(NAMES.values())+' |','|---|'+'---:|'*len(NAMES)]
    for case in truths:
        values=[]
        for method in NAMES:
            hit=next((c for c in cases if c['case']==case and c['method']==method),None)
            values.append(f'{hit["correct"]}/{hit["total"]}' if hit else '未完成')
        lines.append('| '+case+' | '+' | '.join(values)+' |')
    lines+=['','## 限制','',
            '这是 6 个本地生成场景上的单轮探索性比较，不能当作真实网站、任意视频或其他模型上的识别率。每个场景只占一票，题目间有关联；不计算虚假的大样本显著性。',
            '预处理不调用 LLM，不使用动物身份、坐标或生成器真值。形状、颜色、行为交叉分配；模型收到统一候选标签。静态背景保留，前景提取仍依赖浅背景假设。',
            '闪烁、运动先后等信息可能在某些输入中丢失。“无法判断”按错误计入准确率并单列，不能把所有失分归因于模型识图能力。',
            '本轮参数和真值在识图前冻结；不按结果挑图或修改答案。原始子代输出和每题比对均保留。','']
    (OUT/'REPORT.md').write_text('\n'.join(lines),encoding='utf-8')
    # Human-only comparison. This grid is never supplied to visual judges.
    first=manifest['cases'][0]['id']
    stimuli=[s for s in manifest['stimuli'] if s['case']==first]
    grid=Image.new('RGB',(1600,1290),'#e5edf5'); draw=ImageDraw.Draw(grid)
    panels=[('Unaltered random reference',stimuli[0]['image_a'])]+[(s['method'],s['image_b']) for s in stimuli]
    for i,(label,path) in enumerate(panels):
        x,y=(i%2)*800,(i//2)*430
        draw.text((x+12,y+8),label,fill='#17324d');grid.paste(Image.open(path),(x,y+27))
    grid.save(OUT/'comparison.png')
    print(json.dumps(dict(completed=len(cases),expected=len(manifest['stimuli']),methods=methods),ensure_ascii=False,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--allow-partial',action='store_true',help='Diagnostic only; partial scores are not a final comparison')
    args=parser.parse_args()
    score(allow_partial=args.allow_partial)
