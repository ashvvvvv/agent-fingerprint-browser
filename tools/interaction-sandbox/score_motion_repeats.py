"""Offline scoring of repeated judgments on frozen local stress stimuli.

Standard library only; importing performs no I/O. The caller prepares the repeat
manifest, prompts and responses. This scorer never creates stimuli or invokes
judges, and writes formal outputs only after the entire repeat study validates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import score_landings as landings


OUT = Path(__file__).resolve().parent / 'results' / 'landings-repeats'
METHODS = ('adaptive_outline', 'max_contrast', 'segmented_dense',
           'sensitive_outline', 'registered_outline')
REPETITIONS = (2, 3)
SCENE_COUNT = 6
NAMES = {
    'adaptive_outline': '自适应轮廓',
    'max_contrast': '最大对比度叠加',
    'segmented_dense': '四时段分别叠加',
    'sensitive_outline': '低对比度敏感轮廓',
    'registered_outline': '特征稳像全程轮廓',
}
LIMITATIONS = [
    '本次是既有压力场景的重复判断，不是第四轮新场景研究；没有新增源场景或图片。',
    '五种方法在看到首次结果后选定，属于事后选择的探索性复测，不能视为独立确认。',
    '重复响应不增加底层场景多样性：仍为 6 个底层场景；每方法 18 次判断不是 18 个独立场景。',
    '同场景跨方法复用、同输入三次响应及双题均有关联；不据此作独立样本显著性或泛化推断。',
    '仅描述本地合成动画、单一模型的观察；不推断真实网站、通用验证码或其他模型的准确率。',
    'agent_id 全局唯一仅说明任务标识未复用；本地文件不能证明模型身份、上下文隔离或实际盲测过程。',
]
require = landings.require


def input_path(stimulus, field, directory):
    value = stimulus.get(field)
    require(isinstance(value, str) and bool(value.strip()),
            f'Invalid {field} path: {stimulus.get("sample")}')
    path = Path(value)
    return (path if path.is_absolute() else directory / path).resolve(strict=True)


def checked_prompt(stimulus, directory):
    sample = stimulus['sample']
    expected = stimulus.get('prompt_sha256')
    require(isinstance(expected, str) and re.fullmatch(r'[0-9a-fA-F]{64}', expected),
            f'Invalid prompt_sha256: {sample}')
    raw = input_path(stimulus, 'prompt', directory).read_bytes()
    require(hashlib.sha256(raw).hexdigest() == expected.lower(),
            f'Prompt SHA-256 mismatch: {sample}')
    # Validate UTF-8 without normalizing BOMs, whitespace or newline bytes.
    raw.decode('utf-8')
    return raw


def load_plan():
    raw = (OUT / 'manifest.json').read_bytes()
    tokens = (OUT / 'manifest.sha256').read_text(encoding='utf-8-sig').split()
    require(bool(tokens) and re.fullmatch(r'[0-9a-fA-F]{64}', tokens[0]),
            'Invalid repeat manifest.sha256 first token')
    digest = hashlib.sha256(raw).hexdigest()
    require(digest == tokens[0].lower(), 'Repeat manifest SHA-256 mismatch')
    manifest = landings.decode_json(raw)
    require(isinstance(manifest, dict) and type(manifest.get('version')) is int
            and manifest['version'] == 1, 'Expected repeat manifest version 1')
    require(manifest.get('methods') == list(METHODS), 'Expected the five selected repeat methods')
    require(type(manifest.get('extra_repetitions')) is int
            and manifest['extra_repetitions'] == 2, 'Expected extra_repetitions=2')
    if 'underlying_scenes' in manifest:
        require(type(manifest['underlying_scenes']) is int
                and manifest['underlying_scenes'] == SCENE_COUNT, 'Expected 6 underlying scenes')
    directory = manifest.get('base_directory')
    require(isinstance(directory, str) and bool(directory.strip())
            and Path(directory).is_absolute(), 'base_directory must be an absolute path')
    base_directory = Path(directory).resolve(strict=True)
    require(base_directory != OUT.resolve(), 'Base and repeat directories must differ')
    expected_base_hash = manifest.get('base_manifest_sha256')
    require(isinstance(expected_base_hash, str)
            and re.fullmatch(r'[0-9a-fA-F]{64}', expected_base_hash),
            'Invalid base_manifest_sha256')
    # Reuse the authoritative frozen-plan validator, including all base images.
    # Restore its module setting even if validation fails; never call its writer.
    previous = landings.OUT
    try:
        landings.OUT = base_directory
        base, base_hash, truths, _ = landings.load_plan()
    finally:
        landings.OUT = previous
    require(base_hash == expected_base_hash.lower(), 'Base manifest SHA-256 mismatch')
    require(len(truths) == SCENE_COUNT, 'Base plan must contain exactly 6 underlying scenes')
    require(set(METHODS) <= set(base['methods']), 'Base plan is missing selected methods')
    sources = {s['sample']: s for s in base['stimuli']}
    selected = [s for s in base['stimuli'] if s['method'] in METHODS]
    require(len(selected) == SCENE_COUNT * len(METHODS), 'Expected 30 selected base stimuli')
    source_prompts = {s['sample']: checked_prompt(s, base_directory) for s in selected}
    stimuli = manifest.get('stimuli')
    require(isinstance(stimuli, list) and len(stimuli) == 60,
            'Repeat plan must contain exactly 60 stimuli (5 x 6 x 2)')
    samples, plan = set(sources), set()
    for stimulus in stimuli:
        require(isinstance(stimulus, dict), 'Invalid repeat stimulus')
        sample = stimulus.get('sample')
        require(landings.identifier(sample) and sample not in samples,
                'Invalid, duplicate or base-colliding repeat sample id')
        samples.add(sample)
        source_sample, repeat = stimulus.get('source_sample'), stimulus.get('repeat')
        require(isinstance(source_sample, str) and source_sample in source_prompts,
                f'Unknown or unselected source_sample: {sample}')
        require(type(repeat) is int and repeat in REPETITIONS, f'Invalid repeat number: {sample}')
        key = (source_sample, repeat)
        require(key not in plan, f'Duplicate source/repeat: {sample}')
        plan.add(key)
        source = sources[source_sample]
        for field in ('case', 'family', 'method', 'hashes'):
            require(stimulus.get(field) == source[field], f'Source {field} mismatch: {sample}')
        # Optional copied cost metadata must also remain faithful to the source.
        for field in ('processing_ms', 'two_png_bytes'):
            if field in stimulus:
                require(type(stimulus[field]) is type(source[field])
                        and stimulus[field] == source[field], f'Source {field} mismatch: {sample}')
        for label, field in (('a.png', 'image_a'), ('b.png', 'image_b')):
            path = input_path(stimulus, field, OUT)
            require(path == input_path(source, field, base_directory),
                    f'Source image pointer mismatch: {sample}/{label}')
            require(landings.sha256_file(path) == source['hashes'][label].lower(),
                    f'Repeat image SHA-256 mismatch: {sample}/{label}')
            require(landings.png_dimensions(path) == landings.DIMENSIONS,
                    f'PNG dimensions must be 800x400: {sample}/{label}')
        original = source_prompts[source_sample]
        require(source_sample.encode('utf-8') in original,
                f'Source sample missing from prompt: {source_sample}')
        expected_prompt = original.replace(source_sample.encode('utf-8'), sample.encode('utf-8'))
        require(checked_prompt(stimulus, OUT) == expected_prompt,
                f'Repeat prompt differs beyond sample ID: {sample}')
    require(plan == {(s['sample'], r) for s in selected for r in REPETITIONS},
            'Incomplete 5 x 6 x 2 source/repeat plan')
    return manifest, digest, base_directory, base_hash, truths, selected


def load_runs(stimuli, directory, truths, agents, *, original=False):
    runs, errors = [], []
    for stimulus in stimuli:
        sample = stimulus['sample']
        try:
            response = landings.decode_json(
                (directory / 'responses' / f'{sample}.json').read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            errors.append(dict(sample=sample, error=str(exc)))
            continue
        # Detect reuse even if another field in a decoded response is invalid.
        agent_id = response.get('agent_id') if isinstance(response, dict) else None
        if isinstance(agent_id, str) and agent_id.strip():
            key = agent_id.strip()
            require(key not in agents, f'agent_id reused across samples: {agents.get(key)} / {sample}')
            agents[key] = sample
        try:
            landings.validate_response(response, stimulus)
        except ValueError as exc:
            errors.append(dict(sample=sample, error=str(exc)))
            continue
        run = landings.score_run(stimulus, truths[stimulus['case']]['truth'], response)
        run.update(source_sample=sample if original else stimulus['source_sample'],
                   repeat=1 if original else stimulus['repeat'])
        runs.append(run)
    return runs, errors


def make_report(result, truths):
    lines = ['# 本地合成动画：固定压力输入重复判断', '',
             '复用 6 个底层压力场景、5 种事后选定方法；新增 60 个任务，各条件新增第 2、3 次响应。',
             '新增每方法 12 次判断；合并原首次响应后每方法 18 次判断，每场景×方法 3 次。',
             '这不是第四轮新场景研究；重复不增加底层场景多样性，方法选择发生在看到首次结果之后。',
             '仅在全部 60 条新增及所选 30 条原响应齐全、schema 有效且 90 个 agent_id 全局唯一时出正式结果。',
             '最高跳跃动物按颜色精确匹配；未访问岛按整数集合精确匹配（忽略顺序、重复编号，越界即错）；双题均对才算双题全对。',
             'unknown 是有效弃答，对相应题目计错，不当作空集合；双题全对也计错。',
             f"冻结重复 manifest SHA-256：`{result['manifest_sha256']}`。",
             f"冻结基础 manifest SHA-256：`{result['base_manifest_sha256']}`。",
             '已核对完整 5×6×2 计划、来源字段、原图路径/哈希及 800×400 尺寸、源提示词哈希和仅替换 sample ID 后逐字节一致的重复提示词。',
             '', '## 按方法', '',
             '| 方法 | 范围 | 最高跳跃动物全对 | 未访问集合全对 | 双题全对 |',
             '|---|---|---:|---:|---:|']
    for method in result['methods']:
        for key, label in (('new_repeat_only', '仅新增 /12'), ('combined', '含首次 /18')):
            counts = method[key]['counts']
            values = ' | '.join(landings.fmt(counts[m]) for m in landings.MAIN_METRICS)
            lines.append(f"| {landings.cell(method['label'])} | {label} | {values} |")
    lines += ['', '## 逐底层场景（含首次，每场景×方法 /3）', '',
              '| 场景 | 方法 | 最高跳跃动物全对 | 未访问集合全对 | 双题全对 |',
              '|---|---|---:|---:|---:|']
    for case_id in truths:
        for method in result['methods']:
            counts = method['by_case'][case_id]['combined']['counts']
            values = ' | '.join(landings.fmt(counts[m]) for m in landings.MAIN_METRICS)
            lines.append(f"| {landings.cell(case_id)} | {landings.cell(method['label'])} | {values} |")
    lines += ['', '## 范围与限制', ''] + ['- ' + note for note in LIMITATIONS]
    return '\n'.join(lines) + '\n'


def score():
    manifest, manifest_hash, base_directory, base_hash, truths, selected = load_plan()
    agents = {}
    first, base_errors = load_runs(selected, base_directory, truths, agents, original=True)
    repeats, repeat_errors = load_runs(manifest['stimuli'], OUT, truths, agents)
    errors = base_errors + repeat_errors
    require(not errors and len(first) == 30 and len(repeats) == 60,
            f'Incomplete evaluation: base={len(first)}/30, new={len(repeats)}/60; '
            f'No final outputs written. Errors: {json.dumps(errors, ensure_ascii=False)}')
    require(len(agents) == 90, 'Expected 90 globally distinct agent_ids')
    runs = first + repeats
    methods = []
    for method in METHODS:
        original_runs = [r for r in first if r['method'] == method]
        new_runs = [r for r in repeats if r['method'] == method]
        combined = original_runs + new_runs
        require(len(new_runs) == 12 and len(combined) == 18, f'Wrong denominators: {method}')
        by_case = {}
        for case_id in truths:
            case_runs = [r for r in combined if r['case'] == case_id]
            require(len(case_runs) == 3 and {r['repeat'] for r in case_runs} == {1, 2, 3},
                    f'Wrong case repetitions: {case_id}/{method}')
            by_case[case_id] = dict(
                family=truths[case_id]['family'],
                new_repeat_only=landings.aggregate([r for r in case_runs if r['repeat'] != 1]),
                combined=landings.aggregate(case_runs))
        methods.append(dict(method=method, label=NAMES[method], underlying_scene_count=SCENE_COUNT,
                            original_first=landings.aggregate(original_runs),
                            new_repeat_only=landings.aggregate(new_runs),
                            combined=landings.aggregate(combined), by_case=by_case))
    result = dict(
        schema_version=1, created_at_utc=datetime.now(timezone.utc).isoformat(),
        status='FINAL', is_partial=False,
        study_type='fixed_stimulus_repeated_judgments',
        scope='local synthetic stress inputs; single model; methods selected after first results',
        selection_after_first_results=True, is_new_scene_study=False,
        scene_count=SCENE_COUNT, extra_repetitions=2, repetitions_per_condition=3,
        expected_samples=60, completed_samples=len(repeats),
        selected_base_samples=len(first), combined_samples=len(runs),
        manifest_sha256=manifest_hash, base_directory=str(base_directory),
        base_manifest_sha256=base_hash,
        integrity=dict(manifest_hash_verified=True, base_manifest_hash_verified=True,
                       complete_repeat_plan_verified=True, source_fields_verified=True,
                       same_source_image_pointers=True, all_image_hashes_verified=True,
                       png_dimensions=list(landings.DIMENSIONS), png_dimensions_verified=True,
                       source_prompt_hashes_verified=True, repeat_prompt_hashes_verified=True,
                       prompts_differ_only_by_sample_id=True, unique_agent_ids=True,
                       distinct_agent_ids=len(agents)),
        methods=methods, cases=runs,
        scoring_policy=dict(
            highest_animal='Exact jump-winner color match; unknown is wrong.',
            unvisited_islands='Exact integer-set match; unknown is wrong, including empty truth.',
            both='Both questions must be exact.',
            denominators='Per method: new repeats 12, combined 18; per underlying case/method combined 3.',
            completion='No partial mode; all selected original and new responses must be schema-valid.'),
        limitations=LIMITATIONS)
    # Validate and serialize everything before touching either formal output.
    json_text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    report_text = make_report(result, truths)
    (OUT / 'scores.json').write_text(json_text, encoding='utf-8')
    (OUT / 'REPORT.md').write_text(report_text, encoding='utf-8')
    print(json.dumps(dict(status='FINAL', completed=60, expected=60, combined=90,
                          scores='scores.json', report='REPORT.md'), separators=(',', ':')))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='Score frozen local synthetic stress-input repeats.')
    parser.parse_args(argv)
    try:
        score()
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        print(json.dumps(dict(status='ERROR', error=str(exc)), ensure_ascii=False,
                         separators=(',', ':')), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
