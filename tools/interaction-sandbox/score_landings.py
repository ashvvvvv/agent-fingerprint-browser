"""Score a frozen LOCAL synthetic landing benchmark without invoking a judge.

Standard library only; import has no I/O. Formal outputs require every planned
response to pass validation. --allow-partial always writes draft outputs with
the FULL planned denominators, including missing/invalid responses as wrong.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import struct
import sys
import zlib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent / 'results' / 'landings-benchmark'
DIMENSIONS = (800, 400)
COLORS = ('red', 'blue', 'green', 'purple')
# Display names only: the frozen manifest, not this map, defines the plan.
NAMES = {
    'endpoints': '两原图',
    'adaptive_dense': '自适应全量实心',
    'adaptive_sparse': '自适应稀疏半透明',
    'adaptive_outline': '自适应轮廓',
    'montage': '四格拼图（2×2）',
    'montage8': '八格拼图（4×2）',
    'stabilized_outline': '稳像自适应轮廓',
}
MAIN_METRICS = ('highest_animal_exact', 'unvisited_set_exact', 'both_exact')
POLICY = {
    'main': 'Separate highest-animal, unvisited-set, and both exact matches / planned cases per method.',
    'sets': 'Integer sets; order and repeated indices do not matter. Out-of-universe predictions are false positives and fail set exact match.',
    'per_island': 'Binary unvisited membership over truth.all_islands; unknown, missing and invalid responses get zero correct islands.',
    'macro': 'Arithmetic mean of per-case precision, recall and F1 over ALL planned cases; not a pooled micro score.',
    'empty_sets': 'Known empty prediction and empty truth: P=R=F1=1. Otherwise a zero denominator gives 0.',
    'unknown': 'Valid abstention, always wrong for its question; an unknown set gets P=R=F1=0 even for empty truth.',
    'partial': 'Missing or schema-invalid responses get zero on BOTH questions, all islands and P/R/F1, only in explicit draft mode.',
}
LIMITATIONS = [
    '仅描述本次小规模、本地合成动画、单一模型的观察结果；不推断通用验证码、真实网站或其他模型表现。',
    '每个场景和方法仅一次响应；同一场景跨方法复用，两道题也相关，不能将逐岛数量当作独立样本量。',
    '模型身份与实际盲测过程不能仅凭本地文件证明；agent_id 唯一性只检查任务标识未复用。',
    '评分器仅离线读取真值用于比较，不修改输入图片、提示词或响应，也不将真值回填到评测输入。',
]
COST_NOTE = ('预处理耗时取全部计划输入 processing_ms 的算术平均值；图片大小取两张 PNG '
             '合计字节数的中位数。字节数不是 token 用量，不据此估算 token。'
             'observed_elapsed_s 仅供审计，不作为模型推理延迟。')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def decode_json(data):
    def pairs_hook(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f'Duplicate JSON key: {key}')
            result[key] = value
        return result

    def bad_constant(value):
        raise ValueError(f'Non-finite JSON constant: {value}')

    return json.loads(data, object_pairs_hook=pairs_hook, parse_constant=bad_constant)


def valid_number(value):
    return type(value) in (int, float) and value >= 0 and (type(value) is int or math.isfinite(value))


def integer_list(value):
    return isinstance(value, list) and all(type(item) is int for item in value)


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]+', value) is not None


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def png_dimensions(path):
    with path.open('rb') as stream:
        header = stream.read(33)
    require(len(header) == 33 and header[:8] == b'\x89PNG\r\n\x1a\n'
            and header[8:16] == b'\x00\x00\x00\x0dIHDR', f'Invalid PNG header: {path}')
    require(zlib.crc32(header[12:29]) == struct.unpack('>I', header[29:33])[0],
            f'Invalid PNG IHDR CRC: {path}')
    return struct.unpack('>II', header[16:24])


def load_plan():
    raw = (OUT / 'manifest.json').read_bytes()
    tokens = (OUT / 'manifest.sha256').read_text(encoding='utf-8-sig').split()
    require(bool(tokens) and re.fullmatch(r'[0-9a-fA-F]{64}', tokens[0]),
            'Invalid manifest.sha256 first token')
    digest = hashlib.sha256(raw).hexdigest()
    require(digest == tokens[0].lower(), 'Manifest SHA-256 mismatch')
    manifest = decode_json(raw)
    require(isinstance(manifest, dict) and type(manifest.get('version')) is int
            and manifest['version'] == 1, 'Expected manifest version 1')
    methods = manifest.get('methods')
    require(isinstance(methods, list) and bool(methods) and all(identifier(m) for m in methods)
            and len(set(methods)) == len(methods), 'Invalid or duplicate manifest methods')
    if 'two_image_dimensions' in manifest:
        declared = manifest['two_image_dimensions']
        require(integer_list(declared) and tuple(declared) == DIMENSIONS,
                'Manifest image dimensions must be 800x400')
    cases, stimuli = manifest.get('cases'), manifest.get('stimuli')
    require(isinstance(cases, list) and bool(cases), 'Manifest cases must be nonempty')
    require(isinstance(stimuli, list) and bool(stimuli), 'Manifest stimuli must be nonempty')
    truths, families = {}, []
    for case in cases:
        require(isinstance(case, dict), 'Invalid case')
        case_id, family, truth = (case.get(k) for k in ('id', 'family', 'truth'))
        require(isinstance(case_id, str) and bool(case_id.strip()) and case_id not in truths,
                'Invalid or duplicate case id')
        require(isinstance(family, str) and bool(family.strip()), f'Invalid family: {case_id}')
        require(isinstance(case.get('config'), dict), f'Invalid config: {case_id}')
        require(isinstance(truth, dict), f'Invalid truth: {case_id}')
        require(isinstance(truth.get('highest_animal'), str) and truth['highest_animal'] in COLORS,
                f'Invalid highest_animal truth: {case_id}')
        for field in ('all_islands', 'unvisited_islands'):
            value = truth.get(field)
            require(integer_list(value) and len(value) == len(set(value)),
                    f'Invalid {field} truth: {case_id}')
        require(bool(truth['all_islands']) and set(truth['unvisited_islands']) <= set(truth['all_islands']),
                f'Invalid truth island universe: {case_id}')
        truths[case_id] = case
        if family not in families:
            families.append(family)
    samples, pairs, reference_hashes = set(), set(), {}
    for stimulus in stimuli:
        require(isinstance(stimulus, dict), 'Invalid stimulus')
        sample, case_id, method = (stimulus.get(k) for k in ('sample', 'case', 'method'))
        require(identifier(sample) and sample not in samples, 'Invalid or duplicate sample id')
        require(isinstance(case_id, str) and case_id in truths, f'Unknown case: {sample}')
        require(isinstance(method, str) and method in methods, f'Undeclared method: {sample}')
        require(stimulus.get('family') == truths[case_id]['family'], f'Family mismatch: {sample}')
        require((case_id, method) not in pairs, f'Duplicate case/method: {sample}')
        samples.add(sample)
        pairs.add((case_id, method))
        require(valid_number(stimulus.get('processing_ms')), f'Invalid processing_ms: {sample}')
        require(type(stimulus.get('two_png_bytes')) is int and stimulus['two_png_bytes'] > 0,
                f'Invalid two_png_bytes: {sample}')
        require(isinstance(stimulus.get('prompt'), str) and bool(stimulus['prompt'].strip()),
                f'Invalid prompt path: {sample}')
        hashes = stimulus.get('hashes')
        require(isinstance(hashes, dict), f'Missing image hashes: {sample}')
        total_bytes = 0
        for label, field in (('a.png', 'image_a'), ('b.png', 'image_b')):
            expected = hashes.get(label)
            require(isinstance(expected, str) and re.fullmatch(r'[0-9a-fA-F]{64}', expected),
                    f'Invalid image hash: {sample}/{label}')
            require(isinstance(stimulus.get(field), str) and bool(stimulus[field].strip()),
                    f'Invalid image path: {sample}/{label}')
            path = Path(stimulus[field])
            if not path.is_absolute():
                path = OUT / path
            require(sha256_file(path) == expected.lower(), f'Image SHA-256 mismatch: {sample}/{label}')
            require(png_dimensions(path) == DIMENSIONS, f'PNG dimensions must be 800x400: {sample}/{label}')
            total_bytes += path.stat().st_size
        require(total_bytes == stimulus['two_png_bytes'], f'PNG byte count mismatch: {sample}')
        a_hash = hashes['a.png'].lower()
        require(case_id not in reference_hashes or reference_hashes[case_id] == a_hash,
                f'image_a hash differs across methods: {case_id}')
        reference_hashes[case_id] = a_hash
    require(pairs == {(case_id, method) for case_id in truths for method in methods},
            'Manifest has an incomplete case-by-method plan')
    return manifest, digest, truths, families


def validate_response(response, stimulus):
    sample = stimulus['sample']
    require(isinstance(response, dict) and response.get('sample') == sample,
            f'Response sample mismatch: {sample}')
    agent_id = response.get('agent_id')
    require(isinstance(agent_id, str) and bool(agent_id.strip()) and agent_id == agent_id.strip(),
            f'Invalid agent_id: {sample}')
    require(isinstance(response.get('nickname'), str) and bool(response['nickname'].strip()),
            f'Invalid nickname: {sample}')
    for field in ('started_ms', 'observed_elapsed_s'):
        require(valid_number(response.get(field)), f'Invalid {field}: {sample}')
    require(isinstance(response.get('raw'), str), f'Invalid raw: {sample}')
    parsed = response.get('parsed')
    require(isinstance(parsed, dict) and parsed.get('sample') == sample,
            f'Invalid parsed sample: {sample}')
    highest = parsed.get('highest_animal')
    require(isinstance(highest, str) and highest in (*COLORS, 'unknown'),
            f'Invalid highest_animal: {sample}')
    unvisited = parsed.get('unvisited_islands')
    require(integer_list(unvisited) or (isinstance(unvisited, str) and unvisited == 'unknown'),
            f'Invalid unvisited_islands: {sample}')


def score_run(stimulus, truth, response=None, status='valid'):
    answer = response['parsed'] if response is not None else {}
    highest = answer.get('highest_animal')
    actual = answer.get('unvisited_islands')
    known = isinstance(actual, list)
    expected = set(truth['unvisited_islands'])
    universe = set(truth['all_islands'])
    predicted = set(actual) if known else set()
    highest_exact = highest in COLORS and highest == truth['highest_animal']
    set_exact = known and predicted == expected
    tp, fp, fn = len(predicted & expected), len(predicted - expected), len(expected - predicted)
    precision = recall = f1 = 0.0
    if known:
        if not predicted and not expected:
            precision = recall = f1 = 1.0
        else:
            precision = tp / (tp + fp) if tp + fp else 0.0
            recall = tp / (tp + fn) if tp + fn else 0.0
            f1 = 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.0
    return dict(
        sample=stimulus['sample'], case=stimulus['case'], family=stimulus['family'],
        method=stimulus['method'], response_status=status,
        agent_id=response['agent_id'] if response is not None else None,
        observed_elapsed_s=response['observed_elapsed_s'] if response is not None else None,
        highest_animal_exact=bool(highest_exact), unvisited_set_exact=bool(set_exact),
        both_exact=bool(highest_exact and set_exact),
        unknown=dict(highest_animal=highest == 'unknown', unvisited_islands=actual == 'unknown'),
        per_island=[dict(island=i, correct=known and ((i in predicted) == (i in expected)))
                    for i in sorted(universe)],
        # No fictional empty-set confusion matrix for abstentions or unavailable responses.
        unvisited_confusion=dict(tp=tp, fp=fp, fn=fn, tn=len(universe - expected - predicted)) if known else None,
        out_of_universe_predictions=sorted(predicted - universe) if known else None,
        unvisited_precision=precision, unvisited_recall=recall, unvisited_f1=f1,
    )


def ratio(correct, total):
    return dict(correct=correct, total=total, percent=100 * correct / total if total else None)


def aggregate(runs):
    total = len(runs)
    islands = [item for run in runs for item in run['per_island']]
    unknown = {q: ratio(sum(r['unknown'][q] for r in runs), total)
               for q in ('highest_animal', 'unvisited_islands')}
    unknown['any'] = ratio(sum(any(r['unknown'].values()) for r in runs), total)
    return dict(
        planned_samples=total, valid_responses=sum(r['response_status'] == 'valid' for r in runs),
        missing_responses=sum(r['response_status'] == 'missing' for r in runs),
        invalid_responses=sum(r['response_status'] == 'invalid' for r in runs),
        counts={metric: ratio(sum(r[metric] for r in runs), total) for metric in MAIN_METRICS},
        per_island_accuracy=ratio(sum(i['correct'] for i in islands), len(islands)),
        unknown=unknown,
        macro_unvisited={metric: dict(sum=sum(r['unvisited_' + metric] for r in runs),
                                     total=total, value=statistics.fmean(r['unvisited_' + metric] for r in runs) if total else None)
                         for metric in ('precision', 'recall', 'f1')},
    )


def fmt(value):
    return f"{value['correct']}/{value['total']} ({value['percent']:.2f}%)" if value['total'] else '0/0（无数据）'


def cell(value):
    return str(value).replace('|', '\|').replace('\r', ' ').replace('\n', ' ').replace('`', '\`')


def make_report(result, truths, families):
    draft = result['diagnostic_mode']
    lines = ['# 本地合成动画落岛评测' + ('（非正式草稿）' if draft else ''), '']
    if draft:
        lines += ['> DRAFT：仅供诊断；缺失或无效响应在完整计划分母内计错。即使响应齐全，此模式也只输出草稿。', '']
    lines += [f"有效响应 {result['completed_samples']}/{result['expected_samples']}；缺失 {len(result['missing_samples'])}；无效 {len(result['invalid_responses'])}。",
              f"共 {len(truths)} 个场景、{len(families)} 个动画族、{len(result['methods'])} 种方法。主指标分别按计划场景数计分，不加入外观或计数题。",
              'unknown 是有效弃答，对相应题目计错并单列；集合 unknown 的逐岛正确数及 P/R/F1 均为 0，不当作空集合。',
              '未访问岛按整数集合比较，忽略顺序和重复编号；越界编号为假阳性且集合不全对。逐岛准确率仅覆盖真值中的全部岛。',
              'P/R/F1 先逐场景计算，再对全部计划场景作宏平均（分母见主指标）；预测和真值均为已知空集时三者为 1，其他零分母取 0。',
              f"冻结 manifest SHA-256：`{result['manifest_sha256']}`。全部计划图片 SHA-256、800×400 尺寸、合计字节数、同场景原图一致性及 agent_id 唯一性均已检查。",
              '', '## 按方法评分', '',
              '| 方法 | 有效/计划 | 最高动物全对 | 未访问集合全对 | 双题全对 | 逐岛准确率 | 宏 P / R / F1 | unknown 最高 / 集合 |',
              '|---|---:|---:|---:|---:|---:|---:|---:|']
    for method in result['methods']:
        macro = ' / '.join(f"{method['macro_unvisited'][q]['value']:.2%}" for q in ('precision', 'recall', 'f1'))
        main = ' | '.join(fmt(method['counts'][q]) for q in MAIN_METRICS)
        unknown = ' / '.join(fmt(method['unknown'][q]) for q in ('highest_animal', 'unvisited_islands'))
        lines.append(f"| {cell(method['label'])} | {method['valid_responses']}/{method['planned_samples']} | {main} | {fmt(method['per_island_accuracy'])} | {macro} | {unknown} |")
    lines += ['', '## 按动画族', '',
              '| 动画族 | 方法 | 最高动物全对 | 未访问集合全对 | 双题全对 | 逐岛准确率 | 宏 P / R / F1 |',
              '|---|---|---:|---:|---:|---:|---:|']
    for family in families:
        for method in result['methods']:
            stats = method['by_family'][family]
            main = ' | '.join(fmt(stats['counts'][q]) for q in MAIN_METRICS)
            macro = ' / '.join(f"{stats['macro_unvisited'][q]['value']:.2%}" for q in ('precision', 'recall', 'f1'))
            lines.append(f"| {cell(family)} | {cell(method['label'])} | {main} | {fmt(stats['per_island_accuracy'])} | {macro} |")
    lines += ['', '## 逐场景', '', '单元格为“最高动物 / 未访问集合”（1 对，0 错）；缺失和无效均为 0/0。', '',
              '| 动画族 / 场景 | ' + ' | '.join(cell(m['label']) for m in result['methods']) + ' |',
              '|---|' + '---:|' * len(result['methods'])]
    lookup = {(r['case'], r['method']): r for r in result['cases']}
    for case_id, case in truths.items():
        values = []
        for method in result['methods']:
            run = lookup[case_id, method['method']]
            suffix = {'missing': ' 缺失', 'invalid': ' 无效'}.get(run['response_status'], '')
            if any(run['unknown'].values()):
                suffix += ' unknown'
            values.append(f"{int(run['highest_animal_exact'])}/{int(run['unvisited_set_exact'])}{suffix}")
        lines.append('| ' + cell(f"{case['family']} / {case_id}") + ' | ' + ' | '.join(values) + ' |')
    lines += ['', '## 预处理与图片大小', '', COST_NOTE, '',
              '| 方法 | 计划输入数 | 平均预处理 ms | 两张 PNG 中位字节数 |', '|---|---:|---:|---:|']
    for method in result['methods']:
        lines.append(f"| {cell(method['label'])} | {method['planned_samples']} | {method['mean_processing_ms']:.2f} | {method['median_two_png_bytes']:g} |")
    if result['missing_samples'] or result['invalid_responses']:
        lines += ['', '## 诊断', '']
        lines += ['- 缺失：' + cell(s) for s in result['missing_samples']]
        lines += [f"- 无效：{cell(item['sample'])}：{cell(item['error'])}" for item in result['invalid_responses']]
    lines += ['', '## 范围与限制', ''] + ['- ' + item for item in LIMITATIONS]
    return '\n'.join(lines) + '\n'


def score(*, allow_partial=False):
    manifest, manifest_hash, truths, families = load_plan()
    runs, missing, invalid, agent_samples = [], [], [], {}
    for stimulus in manifest['stimuli']:
        sample = stimulus['sample']
        path = OUT / 'responses' / f'{sample}.json'
        try:
            data = path.read_text(encoding='utf-8-sig')
        except FileNotFoundError:
            missing.append(sample)
            runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], status='missing'))
            continue
        except (OSError, UnicodeError) as exc:
            invalid.append(dict(sample=sample, error=str(exc)))
            runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], status='invalid'))
            continue
        try:
            response = decode_json(data)
        except (ValueError, RecursionError) as exc:
            invalid.append(dict(sample=sample, error=str(exc)))
            runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], status='invalid'))
            continue
        # Check reuse even when a decoded response later fails another schema field.
        agent_id = response.get('agent_id') if isinstance(response, dict) else None
        if isinstance(agent_id, str) and agent_id.strip():
            key = agent_id.strip()
            require(key not in agent_samples,
                    f'agent_id reused across samples: {agent_samples.get(key)} / {sample}')
            agent_samples[key] = sample
        try:
            validate_response(response, stimulus)
        except ValueError as exc:
            invalid.append(dict(sample=sample, error=str(exc)))
            runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], status='invalid'))
            continue
        runs.append(score_run(stimulus, truths[stimulus['case']]['truth'], response))
    expected = len(manifest['stimuli'])
    completed = sum(r['response_status'] == 'valid' for r in runs)
    require(allow_partial or completed == expected,
            f'Incomplete evaluation: {completed}/{expected}; missing={len(missing)}, invalid={len(invalid)}. '
            'No final outputs written. Use --allow-partial for drafts with full denominators.')
    methods = []
    for method in manifest['methods']:
        selected = [r for r in runs if r['method'] == method]
        costs = [s for s in manifest['stimuli'] if s['method'] == method]
        methods.append(dict(
            method=method, label=NAMES.get(method, method), **aggregate(selected),
            by_family={f: aggregate([r for r in selected if r['family'] == f]) for f in families},
            mean_processing_ms=statistics.fmean(s['processing_ms'] for s in costs),
            median_two_png_bytes=statistics.median(s['two_png_bytes'] for s in costs),
        ))
    result = dict(
        schema_version=1, created_at_utc=datetime.now(timezone.utc).isoformat(),
        scope='small local synthetic animation benchmark; single model only',
        diagnostic_mode=allow_partial, status='DRAFT_DIAGNOSTIC' if allow_partial else 'FINAL',
        is_partial=completed != expected, manifest_sha256=manifest_hash,
        integrity=dict(manifest_hash_verified=True, all_image_hashes_verified=True,
                       png_dimensions=list(DIMENSIONS), png_dimensions_verified=True,
                       png_byte_counts_verified=True, same_image_a_per_case=True,
                       unique_agent_ids=True),
        completed_samples=completed, expected_samples=expected, scene_count=len(truths),
        family_scene_counts=dict(Counter(c['family'] for c in truths.values())),
        missing_samples=missing, invalid_responses=invalid,
        methods=methods, cases=runs, scoring_policy=POLICY, cost_note=COST_NOTE, limitations=LIMITATIONS,
    )
    # All validation and serialization precede either write. Never rewrite inputs.
    json_text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    report_text = make_report(result, truths, families)
    prefix = 'draft-' if allow_partial else ''
    scores_path, report_path = OUT / f'{prefix}scores.json', OUT / f'{prefix}REPORT.md'
    scores_path.write_text(json_text, encoding='utf-8')
    report_path.write_text(report_text, encoding='utf-8')
    print(json.dumps(dict(status=result['status'], completed=completed, expected=expected,
                          missing=len(missing), invalid=len(invalid),
                          scores=scores_path.name, report=report_path.name), separators=(',', ':')))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Score frozen local synthetic landing judgments.')
    parser.add_argument('--allow-partial', action='store_true',
                        help='Write draft-scores.json and draft-REPORT.md ONLY; full planned denominators.')
    args = parser.parse_args(argv)
    try:
        score(allow_partial=args.allow_partial)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        print(json.dumps(dict(status='ERROR', error=str(exc)), separators=(',', ':')), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
