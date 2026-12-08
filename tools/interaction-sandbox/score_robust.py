"""Score the frozen local robust benchmark; never invoke a visual judge.

Run without flags for final outputs, or use --allow-partial for draft outputs.
Only the standard library is required. Importing this module performs no I/O.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent / 'results' / 'robust-benchmark'
NAMES = {
    'endpoints': '两原图',
    'dense': '全量实心',
    'sparse': '稀疏半透明',
    'outline': '原版轮廓',
    'montage': '四格拼图',
    'adaptive_outline': '背景自适应轮廓',
    'stabilized_outline': '稳像自适应轮廓',
}
COLORS = ('red', 'blue', 'green', 'purple')
KINDS = {'rabbit', 'cat', 'bird', 'turtle'}
BEHAVIORS = ('stationary', 'flashing', 'horizontal', 'vertical', 'jump', 'orbit')
METRICS = ('overall', 'kind', 'behavior', 'background_count', 'whole_scene', 'unknown')
LIMITATIONS = [
    '默认设计为 5 种本地合成动画族 × 3 变体，同一模型，每个场景与方法条件仅一次；实际计划数量以冻结 manifest 为准。',
    '仅为探索性迁移评估，不能推断真实网站、任意视频或较弱模型的表现，也不能据此硬选通用最优方法。',
    '同一场景内的类型、行为和计数题相互关联；同一底层场景在各方法间重复使用，不能把逐题数量当作独立样本量。',
    '最差动画族行为正确率是各族行为正确率的最小值，小样本下不稳定；不作显著性或总体泛化结论。',
    'unknown 严格计错并单列；表示方式可能丢失证据，失分不能全部归因于模型识图能力。',
    'agent_id 唯一性只能检查任务标识未复用，不能单凭本地响应文件证明模型相同、上下文独立或实际盲测执行过程。',
]
COST_NOTE = ('预处理时间使用 manifest.processing_ms，不含截图、保存 PNG 和模型推理；'
             '两张 PNG 的文件字节数不是模型 token，不能据此推算 token 成本。'
             '耗时与大小统计覆盖全部计划输入，不随已完成响应子集改变。'
             'observed_elapsed_s 仅保留供审计，包含编排等待等因素，不作为 API 推理延迟。')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def decode_json(data):
    def bad_constant(value):
        raise ValueError(f'Non-finite JSON constant: {value}')
    return json.loads(data, object_pairs_hook=no_duplicate_keys, parse_constant=bad_constant)


def strict_equal(actual, expected):
    # Python otherwise treats True == 1 and 1.0 == 1 as equal.
    return type(actual) is type(expected) and actual == expected


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def valid_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def ratio(numerator, denominator):
    return dict(correct=numerator, total=denominator,
                percent=100 * numerator / denominator if denominator else None)


def fmt(value):
    if value['total'] == 0:
        return '0/0（无数据）'
    return f"{value['correct']}/{value['total']} ({value['percent']:.2f}%)"


def cell(value):
    return str(value).replace('|', '\|').replace('\r', ' ').replace('\n', ' ')


def load_plan():
    raw = (OUT / 'manifest.json').read_bytes()
    tokens = (OUT / 'manifest.sha256').read_text(encoding='utf-8-sig').split()
    require(bool(tokens) and re.fullmatch(r'[0-9a-fA-F]{64}', tokens[0]),
            'Invalid manifest.sha256 first token')
    manifest_hash = hashlib.sha256(raw).hexdigest()
    require(manifest_hash == tokens[0].lower(), 'Manifest SHA-256 mismatch')
    manifest = decode_json(raw)
    require(isinstance(manifest, dict), 'Manifest must be an object')
    cases, stimuli = manifest.get('cases'), manifest.get('stimuli')
    require(isinstance(cases, list) and bool(cases), 'Manifest cases must be nonempty')
    require(isinstance(stimuli, list) and bool(stimuli), 'Manifest stimuli must be nonempty')
    truths, families = {}, []
    for case in cases:
        require(isinstance(case, dict), 'Invalid case')
        case_id, family = case.get('id'), case.get('family')
        require(isinstance(case_id, str) and bool(case_id) and case_id not in truths,
                'Missing or duplicate case id')
        require(isinstance(family, str) and bool(family), f'Invalid family: {case_id}')
        truth = case.get('truth')
        require(isinstance(truth, dict), f'Invalid truth: {case_id}')
        objects = truth.get('objects')
        require(isinstance(objects, dict) and set(objects) == set(COLORS),
                f'Truth must contain exactly four colors: {case_id}')
        for color in COLORS:
            obj = objects[color]
            require(isinstance(obj, dict) and isinstance(obj.get('kind'), str)
                    and obj['kind'] in KINDS and isinstance(obj.get('behavior'), str)
                    and obj['behavior'] in BEHAVIORS, f'Invalid object truth: {case_id}/{color}')
        count = truth.get('background_count')
        require(type(count) is int and count >= 0, f'Invalid count truth: {case_id}')
        truths[case_id] = case
        if family not in families:
            families.append(family)
    declared_methods = manifest.get('methods', list(NAMES))
    require(isinstance(declared_methods, list) and len(declared_methods) == len(NAMES)
            and all(isinstance(m, str) for m in declared_methods)
            and set(declared_methods) == set(NAMES), 'Manifest must plan the seven supported methods')
    samples, pairs = set(), set()
    for stimulus in stimuli:
        require(isinstance(stimulus, dict), 'Invalid stimulus')
        sample, case_id, method = (stimulus.get(k) for k in ('sample', 'case', 'method'))
        require(isinstance(sample, str) and re.fullmatch(r'[A-Za-z0-9_-]+', sample)
                and sample not in samples, 'Invalid or duplicate sample id')
        require(isinstance(case_id, str) and case_id in truths, f'Unknown case: {sample}')
        require(isinstance(method, str) and method in NAMES, f'Unknown method: {sample}')
        require(stimulus.get('family') == truths[case_id]['family'], f'Family mismatch: {sample}')
        require((case_id, method) not in pairs, f'Duplicate case/method: {sample}')
        samples.add(sample)
        pairs.add((case_id, method))
        require(valid_number(stimulus.get('processing_ms')), f'Invalid processing_ms: {sample}')
        require(type(stimulus.get('two_png_bytes')) is int and stimulus['two_png_bytes'] > 0,
                f'Invalid two_png_bytes: {sample}')
        hashes = stimulus.get('hashes')
        require(isinstance(hashes, dict), f'Missing image hashes: {sample}')
        total_bytes = 0
        for label, field in (('a.png', 'image_a'), ('b.png', 'image_b')):
            expected = hashes.get(label)
            require(isinstance(expected, str) and re.fullmatch(r'[0-9a-fA-F]{64}', expected),
                    f'Invalid image hash: {sample}/{label}')
            require(isinstance(stimulus.get(field), str) and bool(stimulus[field]),
                    f'Invalid image path: {sample}/{label}')
            path = Path(stimulus[field])
            if not path.is_absolute():
                path = OUT / path
            require(sha256_file(path) == expected.lower(), f'Image SHA-256 mismatch: {sample}/{label}')
            total_bytes += path.stat().st_size
        require(total_bytes == stimulus['two_png_bytes'], f'PNG byte count mismatch: {sample}')
    require(pairs == {(case_id, method) for case_id in truths for method in NAMES},
            'Manifest has an incomplete case-by-method plan')
    return manifest, manifest_hash, truths, families


def read_response(stimulus):
    sample = stimulus['sample']
    response = decode_json((OUT / 'responses' / f'{sample}.json').read_text(encoding='utf-8-sig'))
    require(isinstance(response, dict) and response.get('sample') == sample,
            f'Response sample mismatch: {sample}')
    agent_id = response.get('agent_id')
    require(isinstance(agent_id, str) and bool(agent_id.strip()) and agent_id == agent_id.strip(),
            f'Invalid agent_id: {sample}')
    answer = response.get('parsed')
    require(isinstance(answer, dict) and answer.get('sample') == sample,
            f'Invalid parsed sample: {sample}')
    require(isinstance(answer.get('objects'), dict), f'Invalid parsed objects: {sample}')
    elapsed = response.get('observed_elapsed_s')
    require(elapsed is None or valid_number(elapsed), f'Invalid observed_elapsed_s: {sample}')
    return response


def score_run(stimulus, truth, response):
    answer = response['parsed']
    details = []
    for color in COLORS:
        obj = answer['objects'].get(color)
        for question in ('kind', 'behavior'):
            present = isinstance(obj, dict) and question in obj
            actual = obj[question] if present else None
            expected = truth['objects'][color][question]
            unknown = type(actual) is str and actual == 'unknown'
            details.append(dict(question=question, color=color, expected=expected, actual=actual,
                                missing=not present, unknown=unknown,
                                correct=not unknown and strict_equal(actual, expected)))
    actual = answer.get('background_count')
    unknown = type(actual) is str and actual == 'unknown'
    details.append(dict(question='background_count', color=None, expected=truth['background_count'],
                        actual=actual, missing='background_count' not in answer, unknown=unknown,
                        correct=not unknown and strict_equal(actual, truth['background_count'])))
    return dict(sample=stimulus['sample'], case=stimulus['case'], family=stimulus['family'],
                method=stimulus['method'], agent_id=response['agent_id'],
                observed_elapsed_s=response.get('observed_elapsed_s'), details=details,
                correct=sum(d['correct'] for d in details), total=9,
                unknown=sum(d['unknown'] for d in details))


def aggregate(runs):
    details = [d for run in runs for d in run['details']]
    counts = {'overall': ratio(sum(d['correct'] for d in details), len(details)),
              'whole_scene': ratio(sum(r['correct'] == 9 for r in runs), len(runs)),
              'unknown': ratio(sum(d['unknown'] for d in details), len(details))}
    for question in ('kind', 'behavior', 'background_count'):
        selected = [d for d in details if d['question'] == question]
        counts[question] = ratio(sum(d['correct'] for d in selected), len(selected))
    return dict(completed_samples=len(runs), counts=counts,
                unknown_by_question={q: ratio(sum(d['unknown'] for d in details if d['question'] == q),
                                             sum(d['question'] == q for d in details))
                                     for q in ('kind', 'behavior', 'background_count')})


def make_report(result, truths, families):
    draft = result['diagnostic_mode']
    title = '# 诊断草稿：非正式评分（不得作最终比较）' if draft else '# 本地合成动画两图盲测评分'
    lines = [title, '']
    if draft:
        lines += ['> **DRAFT / 诊断模式：即使响应齐全也不是正式报告；未完成或无效响应不进入准确率分母，跨方法比较可能失衡。**', '']
    lines += [f"有效完成 {result['completed_samples']}/{result['expected_samples']} 场；"
              f"缺失 {len(result['missing_samples'])} 场，无效 {len(result['invalid_responses'])} 场。",
              f"底层场景 {len(truths)} 个，动画族 {len(families)} 个；每场固定 9 题：4 类型、4 行为、1 背景计数。",
              '逐题按值及类型严格相等评分；不转换大小写、数值或标签。缺失题及 unknown 计错。unknown 列分母为全部已评分题目。',
              f"manifest SHA-256：`{result['manifest_sha256']}`；全部计划图片哈希及 PNG 字节数已验证。",
              '', '## 总体与方法汇总', '',
              '| 方法 | 总分 | 类型 | 行为 | 背景计数 | 整场全对 | unknown |',
              '|---|---:|---:|---:|---:|---:|---:|']
    summary_rows = [('全部方法', result['overall'])] + [(m['label'], m) for m in result['methods']]
    for label, stats in summary_rows:
        lines.append('| ' + label + ' | ' + ' | '.join(fmt(stats['counts'][q]) for q in METRICS) + ' |')
    lines += ['', '## 最差动画族行为正确率', '',
              '按方法取各动画族行为正确率最小值；并列族全部列出。草稿缺少任一族时不报告完整的最差族指标。',
              '', '| 方法 | 最差族行为正确率 | 动画族 | 有行为数据的族数 |', '|---|---:|---|---:|']
    for method in result['methods']:
        worst = method['min_family_behavior_accuracy']
        value = '不可用（动画族覆盖不全）' if worst['percent'] is None else fmt(worst)
        lines.append(f"| {method['label']} | {value} | {cell(', '.join(worst['families'])) or '—'} | {worst['covered_families']}/{len(families)} |")
    for metric, label in (('behavior', '行为'), ('overall', '总分')):
        lines += ['', f'## 按动画族的{label}矩阵', '',
                  '| 动画族 | ' + ' | '.join(NAMES.values()) + ' |',
                  '|---|' + '---:|' * len(NAMES)]
        for family in families:
            values = [fmt(m['by_family'][family]['counts'][metric]) for m in result['methods']]
            lines.append('| ' + cell(family) + ' | ' + ' | '.join(values) + ' |')
    lines += ['', '## 逐场景得分', '', '| 动画族 / 场景 | ' + ' | '.join(NAMES.values()) + ' |',
              '|---|' + '---:|' * len(NAMES)]
    lookup = {(r['case'], r['method']): r for r in result['cases']}
    for case_id, case in truths.items():
        values = []
        for method in NAMES:
            run = lookup.get((case_id, method))
            values.append(fmt(ratio(run['correct'], 9)) if run else '未完成 / 无效')
        lines.append('| ' + cell(f"{case['family']} / {case_id}") + ' | ' + ' | '.join(values) + ' |')
    lines += ['', '## 输入预处理与 PNG 大小', '', COST_NOTE, '',
              '| 方法 | 计划输入数 | 中位预处理 ms | 两张 PNG 中位字节数 |', '|---|---:|---:|---:|']
    for method in result['methods']:
        lines.append(f"| {method['label']} | {method['planned_samples']} | {method['median_processing_ms']:.2f} | {method['median_two_png_bytes']:g} |")
    if result['missing_samples'] or result['invalid_responses']:
        lines += ['', '## 诊断明细', '']
        lines += ['- 缺失：`' + cell(sample) + '`' for sample in result['missing_samples']]
        lines += [f"- 无效：`{cell(item['sample'])}`：{cell(item['error'])}" for item in result['invalid_responses']]
    lines += ['', '## 结论边界', ''] + ['- ' + item for item in LIMITATIONS]
    lines += ['', '本报告仅描述本次冻结样本中的观察结果，不自动排名或推荐通用最优方法。完整逐题期望值、实际值、缺失标记及 unknown 标记保存在配套 scores JSON 中。', '']
    return '\n'.join(lines)


def score(*, allow_partial=False):
    manifest, manifest_hash, truths, families = load_plan()
    runs, missing, invalid = [], [], []
    agent_samples = {}
    for stimulus in manifest['stimuli']:
        sample = stimulus['sample']
        if not (OUT / 'responses' / f'{sample}.json').exists():
            missing.append(sample)
            continue
        try:
            response = read_response(stimulus)
        except (OSError, ValueError) as exc:
            invalid.append(dict(sample=sample, error=str(exc)))
            continue
        agent_id = response['agent_id']
        require(agent_id not in agent_samples,
                f'agent_id reused across samples: {agent_samples.get(agent_id)} / {sample}')
        agent_samples[agent_id] = sample
        runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], response))
    expected = len(manifest['stimuli'])
    require(allow_partial or len(runs) == expected,
            f'Incomplete evaluation: {len(runs)}/{expected}; missing={len(missing)}, invalid={len(invalid)}. '
            'No final outputs written. Use --allow-partial for draft diagnostics.')
    methods = []
    for method, label in NAMES.items():
        selected = [run for run in runs if run['method'] == method]
        costs = [s for s in manifest['stimuli'] if s['method'] == method]
        stats = aggregate(selected)
        by_family = {family: aggregate([r for r in selected if r['family'] == family]) for family in families}
        family_behavior = {family: v['counts']['behavior'] for family, v in by_family.items()}
        covered = [family for family in families if family_behavior[family]['total']]
        worst = dict(correct=None, total=None, percent=None, families=[],
                     covered_families=len(covered), expected_families=len(families), ties=[])
        if len(covered) == len(families):
            from fractions import Fraction
            minimum = min(Fraction(v['correct'], v['total']) for v in family_behavior.values())
            ties = [dict(family=f, **v) for f, v in family_behavior.items()
                    if Fraction(v['correct'], v['total']) == minimum]
            worst.update({key: ties[0][key] for key in ('correct', 'total', 'percent')})
            worst.update(families=[v['family'] for v in ties], ties=ties)
        details = [d for run in selected for d in run['details']]
        methods.append(dict(method=method, label=label, **stats, by_family=by_family,
                            min_family_behavior_accuracy=worst,
                            behavior_detail={b: ratio(sum(d['correct'] for d in details if d['question'] == 'behavior' and d['expected'] == b),
                                                      sum(d['question'] == 'behavior' and d['expected'] == b for d in details)) for b in BEHAVIORS},
                            planned_samples=len(costs),
                            median_processing_ms=statistics.median(s['processing_ms'] for s in costs),
                            median_two_png_bytes=statistics.median(s['two_png_bytes'] for s in costs)))
    result = dict(schema_version=1, created_at_utc=datetime.now(timezone.utc).isoformat(),
                  scope='local synthetic animations only', diagnostic_mode=allow_partial,
                  status='DRAFT_DIAGNOSTIC' if allow_partial else 'FINAL',
                  is_partial=len(runs) != expected, manifest_sha256=manifest_hash,
                  integrity=dict(manifest_hash_verified=True, all_image_hashes_verified=True,
                                 png_sizes_verified=True, unique_agent_ids=True),
                  completed_samples=len(runs), expected_samples=expected,
                  scene_count=len(truths), family_scene_counts=dict(Counter(c['family'] for c in truths.values())),
                  missing_samples=missing, invalid_responses=invalid,
                  overall=aggregate(runs), methods=methods, cases=runs,
                  scoring_policy='9 questions per sample; exact value and type equality; unknown/missing score zero',
                  cost_note=COST_NOTE, limitations=LIMITATIONS)
    # Construct both outputs before writing either; validation never writes reports.
    json_text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    report_text = make_report(result, truths, families)
    prefix = 'draft-' if allow_partial else ''
    scores_path, report_path = OUT / f'{prefix}scores.json', OUT / f'{prefix}REPORT.md'
    scores_path.write_text(json_text, encoding='utf-8')
    report_path.write_text(report_text, encoding='utf-8')
    print(json.dumps(dict(status=result['status'], completed=len(runs), expected=expected,
                          missing=len(missing), invalid=len(invalid),
                          scores=scores_path.name, report=report_path.name,
                          methods=[dict(method=m['method'], overall=m['counts']['overall'],
                                        behavior=m['counts']['behavior'],
                                        min_family_behavior_accuracy=m['min_family_behavior_accuracy'])
                                   for m in methods]), ensure_ascii=True, separators=(',', ':'), allow_nan=False))
    return result


def main():
    parser = argparse.ArgumentParser(description='Score frozen local synthetic two-image judgments.')
    parser.add_argument('--allow-partial', action='store_true',
                        help='Diagnostic mode: always write draft-scores.json and draft-REPORT.md only.')
    args = parser.parse_args()
    try:
        score(allow_partial=args.allow_partial)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps(dict(status='ERROR', error=str(exc)), ensure_ascii=True, separators=(',', ':')), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
