"""Scorer-only synthetic self-checks; all fixtures and reports live in temp dirs."""
from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

spec = importlib.util.spec_from_file_location('score_landings', Path(__file__).with_name('score_landings.py'))
scorer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scorer)


def png(width=800, height=400, color=0):
    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\x00' + bytes([color, 0, 0]) * width) * height))
            + chunk(b'IEND', b''))


class ScorerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        previous = scorer.OUT
        self.addCleanup(setattr, scorer, 'OUT', previous)
        scorer.OUT = self.root = Path(self.temp.name)
        (self.root / 'responses').mkdir()
        (self.root / 'a.png').write_bytes(png())
        (self.root / 'b.png').write_bytes(png(color=1))
        self.manifest = dict(
            version=1, methods=['adaptive_dense', 'future_method'],
            cases=[dict(id='bright-1', family='bright', config={},
                        truth=dict(highest_animal='red', unvisited_islands=[2], all_islands=[1, 2, 3])),
                   dict(id='dark-1', family='dark', config={},
                        truth=dict(highest_animal='blue', unvisited_islands=[], all_islands=[1, 2]))],
            stimuli=[],
        )
        for case in self.manifest['cases']:
            for method in self.manifest['methods']:
                self.manifest['stimuli'].append(dict(
                    sample=f"s{len(self.manifest['stimuli'])}", case=case['id'], family=case['family'],
                    method=method, image_a='a.png', image_b='b.png', prompt='prompt.txt',
                    processing_ms=2 if case['family'] == 'bright' else 8,
                ))
        self.freeze()
        for stimulus in self.manifest['stimuli']:
            truth = next(c['truth'] for c in self.manifest['cases'] if c['id'] == stimulus['case'])
            sample = stimulus['sample']
            self.write_response(sample, dict(
                sample=sample, agent_id=f'agent-{sample}', nickname='judge', started_ms=1234.5,
                observed_elapsed_s=1.0, raw='opaque model output',
                parsed=dict(sample=sample, highest_animal=truth['highest_animal'],
                            unvisited_islands=truth['unvisited_islands']),
            ))

    def freeze(self):
        for stimulus in self.manifest['stimuli']:
            stimulus['hashes'] = {label: scorer.sha256_file(self.root / stimulus[field])
                                  for label, field in (('a.png', 'image_a'), ('b.png', 'image_b'))}
            stimulus['two_png_bytes'] = sum((self.root / stimulus[f]).stat().st_size for f in ('image_a', 'image_b'))
        raw = json.dumps(self.manifest).encode()
        (self.root / 'manifest.json').write_bytes(raw)
        (self.root / 'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest() + '  manifest.json\n')

    def response(self, sample='s0'):
        return json.loads((self.root / 'responses' / f'{sample}.json').read_text())

    def write_response(self, sample, response):
        (self.root / 'responses' / f'{sample}.json').write_text(json.dumps(response), encoding='utf-8')

    def score(self, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return scorer.score(**kwargs)

    def test_complete_plan_dynamic_methods_and_costs(self):
        result = self.score()
        self.assertEqual(result['status'], 'FINAL')
        self.assertEqual(result['completed_samples'], 4)
        for method in result['methods']:
            for value in method['counts'].values():
                self.assertEqual((value['correct'], value['total']), (2, 2))
            self.assertEqual(method['mean_processing_ms'], 5)
            self.assertEqual(method['per_island_accuracy']['total'], 5)
            self.assertEqual(method['macro_unvisited']['f1']['value'], 1)
        report = (self.root / 'REPORT.md').read_text(encoding='utf-8')
        self.assertIn('单一模型', report)
        self.assertIn('平均预处理', report)
        self.assertNotIn('opaque model output', report)
        self.assertFalse((self.root / 'draft-scores.json').exists())
        self.assertEqual(json.loads((self.root / 'scores.json').read_text(encoding='utf-8')), result)

    def test_unknown_valid_even_when_truth_empty_and_separate_questions(self):
        response = self.response('s2')
        response['parsed']['unvisited_islands'] = 'unknown'
        self.write_response('s2', response)
        response = self.response('s0')
        response['parsed']['highest_animal'] = 'unknown'
        self.write_response('s0', response)
        method = self.score()['methods'][0]
        self.assertEqual(method['valid_responses'], 2)
        for metric in ('highest_animal_exact', 'unvisited_set_exact'):
            self.assertEqual(method['counts'][metric]['correct'], 1)
        self.assertEqual(method['counts']['both_exact']['correct'], 0)
        self.assertEqual(method['per_island_accuracy']['correct'], 3)
        self.assertEqual(method['macro_unvisited']['f1']['value'], .5)
        self.assertEqual(method['unknown']['unvisited_islands']['correct'], 1)
        self.assertEqual(method['unknown']['any']['correct'], 2)

    def test_partial_full_denominators_only_draft_paths(self):
        (self.root / 'responses/s0.json').unlink()
        response = self.response('s2')
        response['parsed']['unvisited_islands'] = [True]
        self.write_response('s2', response)
        with self.assertRaisesRegex(ValueError, 'Incomplete evaluation'):
            self.score()
        self.assertFalse((self.root / 'scores.json').exists())
        self.assertFalse((self.root / 'REPORT.md').exists())
        for name in ('scores.json', 'REPORT.md'):
            (self.root / name).write_text('existing formal output')
        result = self.score(allow_partial=True)
        method = result['methods'][0]
        self.assertEqual((len(result['missing_samples']), len(result['invalid_responses'])), (1, 1))
        self.assertEqual(method['valid_responses'], 0)
        for value in method['counts'].values():
            self.assertEqual((value['correct'], value['total']), (0, 2))
        self.assertEqual(method['per_island_accuracy'], scorer.ratio(0, 5))
        self.assertEqual(method['macro_unvisited']['f1'], dict(sum=0.0, total=2, value=0.0))
        self.assertEqual(method['by_family']['bright']['counts']['both_exact']['total'], 1)
        self.assertTrue((self.root / 'draft-scores.json').exists())
        self.assertTrue((self.root / 'draft-REPORT.md').exists())
        for name in ('scores.json', 'REPORT.md'):
            self.assertEqual((self.root / name).read_text(), 'existing formal output')

    def test_complete_partial_flag_still_draft(self):
        result = self.score(allow_partial=True)
        self.assertEqual(result['status'], 'DRAFT_DIAGNOSTIC')
        self.assertFalse(result['is_partial'])
        self.assertFalse((self.root / 'scores.json').exists())

    def test_eight_case_seven_method_plan_and_cli(self):
        template = copy.deepcopy(self.manifest['stimuli'][0])
        response = self.response()
        self.manifest['methods'] = ['endpoints', 'adaptive_dense', 'adaptive_sparse',
                                    'adaptive_outline', 'montage', 'montage8', 'stabilized_outline']
        self.manifest['cases'] = [
            dict(id=f'{family}-{variant}', family=family, config={},
                 truth=dict(highest_animal='red', unvisited_islands=[2], all_islands=[1, 2, 3]))
            for family in ('bright', 'dark', 'occlusion', 'camera') for variant in (1, 2)]
        self.manifest['stimuli'] = []
        for case in self.manifest['cases']:
            for method in self.manifest['methods']:
                sample = f"s{len(self.manifest['stimuli'])}"
                self.manifest['stimuli'].append(dict(template, sample=sample, case=case['id'],
                                                     family=case['family'], method=method))
                response.update(sample=sample, agent_id=f'agent-{sample}')
                response['parsed'].update(sample=sample, highest_animal='red', unvisited_islands=[2])
                self.write_response(sample, response)
        self.freeze()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scorer.main([]), 0)
        result = json.loads((self.root / 'scores.json').read_text(encoding='utf-8'))
        self.assertEqual((result['scene_count'], result['expected_samples']), (8, 56))
        for method in result['methods']:
            self.assertEqual(method['counts']['both_exact'], scorer.ratio(8, 8))
            self.assertEqual(len(method['by_family']), 4)
        (self.root / 'responses/s0.json').write_text('{')
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(scorer.main([]), 1)
        self.assertEqual(json.loads(stderr.getvalue())['status'], 'ERROR')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(scorer.main(['--allow-partial']), 0)
        draft = json.loads((self.root / 'draft-scores.json').read_text(encoding='utf-8'))
        self.assertEqual(draft['methods'][0]['counts']['both_exact'], scorer.ratio(7, 8))

    def test_set_math_and_macro_is_per_case(self):
        response = self.response()
        response['parsed']['unvisited_islands'] = [2, 3, 99, 2]
        self.write_response('s0', response)
        result = self.score()
        run, method = result['cases'][0], result['methods'][0]
        self.assertEqual(run['unvisited_confusion'], dict(tp=1, fp=2, fn=0, tn=1))
        self.assertEqual(run['out_of_universe_predictions'], [99])
        self.assertEqual(method['per_island_accuracy'], scorer.ratio(4, 5))
        self.assertAlmostEqual(method['macro_unvisited']['precision']['value'], 2 / 3)
        self.assertEqual(method['macro_unvisited']['recall']['value'], 1)
        self.assertEqual(method['macro_unvisited']['f1']['value'], .75)
        response['parsed']['unvisited_islands'] = [2, 2]
        self.write_response('s0', response)
        self.assertTrue(self.score()['cases'][0]['unvisited_set_exact'])

    def test_response_schema_fields_strict_types_and_bad_json(self):
        baseline = self.response()
        mutations = [lambda r, k=k: r.pop(k) for k in baseline]
        mutations += [lambda r, k=k: r['parsed'].pop(k) for k in baseline['parsed']]
        mutations += [lambda r, k=k, v=v: r.update({k: v}) for k, v in
                      [('started_ms', True), ('observed_elapsed_s', None), ('observed_elapsed_s', -1),
                       ('raw', {}), ('agent_id', ' spaced '), ('nickname', '')]]
        mutations += [lambda r, k=k, v=v: r['parsed'].update({k: v}) for k, v in
                      [('highest_animal', 'Red'), ('highest_animal', []),
                       ('unvisited_islands', [1.0]), ('unvisited_islands', None), ('sample', 'other')]]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                response = copy.deepcopy(baseline)
                mutate(response)
                self.write_response('s0', response)
                result = self.score(allow_partial=True)
                self.assertEqual(len(result['invalid_responses']), 1)
                self.assertFalse(result['cases'][0]['both_exact'])
        for raw in ('{', '{"sample":1,"sample":2}', 'NaN', '[]'):
            (self.root / 'responses/s0.json').write_text(raw)
            self.assertEqual(len(self.score(allow_partial=True)['invalid_responses']), 1)

    def test_agent_reuse_fails_even_draft_and_otherwise_invalid(self):
        response = self.response('s1')
        response['agent_id'] = self.response()['agent_id']
        response.pop('nickname')
        self.write_response('s1', response)
        for partial in (False, True):
            with self.assertRaisesRegex(ValueError, 'agent_id reused'):
                self.score(allow_partial=partial)

    def test_manifest_drift_and_pixel_drift_rejected_in_both_modes(self):
        manifest_path = self.root / 'manifest.json'
        original = manifest_path.read_bytes()
        manifest_path.write_bytes(original + b' ')
        for partial in (False, True):
            with self.assertRaisesRegex(ValueError, 'Manifest SHA-256 mismatch'):
                self.score(allow_partial=partial)
        manifest_path.write_bytes(original)
        (self.root / 'b.png').write_bytes(png(color=2))
        for partial in (False, True):
            with self.assertRaisesRegex(ValueError, 'Image SHA-256 mismatch'):
                self.score(allow_partial=partial)

    def test_dimensions_rejected_even_with_refrozen_hash(self):
        (self.root / 'b.png').write_bytes(png(width=400, height=800))
        self.freeze()
        with self.assertRaisesRegex(ValueError, 'dimensions must be 800x400'):
            self.score(allow_partial=True)

    def test_same_case_reference_must_match_across_methods(self):
        self.manifest['stimuli'][1]['image_a'] = 'b.png'
        self.freeze()
        with self.assertRaisesRegex(ValueError, 'image_a hash differs'):
            self.score(allow_partial=True)

    def test_byte_count_and_incomplete_plan_rejected(self):
        self.manifest['stimuli'][0]['two_png_bytes'] += 1
        raw = json.dumps(self.manifest).encode()
        (self.root / 'manifest.json').write_bytes(raw)
        (self.root / 'manifest.sha256').write_text(hashlib.sha256(raw).hexdigest())
        with self.assertRaisesRegex(ValueError, 'PNG byte count mismatch'):
            self.score()
        self.manifest['stimuli'].pop()
        self.freeze()
        with self.assertRaisesRegex(ValueError, 'incomplete case-by-method plan'):
            self.score(allow_partial=True)


if __name__ == '__main__':
    unittest.main()
