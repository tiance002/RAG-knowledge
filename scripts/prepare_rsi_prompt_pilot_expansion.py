"""Freeze and report same-candidate DEV60 after a passing local prompt pilot."""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from rsik.codex_replay import retain
from rsik.events import canonical, digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.locking import atomic_write
from rsik.scheduling_jobs import Jobs
from scripts import prepare_rsi_prompt_pilot as pilot
from scripts.finalize_rsi_native_parent import inside, pinned_json, settle_planned_stage
from scripts.prepare_rsi_followup_expansion import build_assessment
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, frozen_judge_inputs, initial_objectives
from scripts.report_rsi_prompt_parameter import GRADES, paired_row, read, timing

SCHEMA = 'F5_LOCAL_PROMPT_PILOT_EXPANSION_SCOPE_V1'


def stage_directory(root, candidate_id):
    pilot.experiment_id(candidate_id)
    return root / pilot.FOLDER / candidate_id / 'expand-60'


def experiment_id(candidate_id):
    return pilot.experiment_id(candidate_id) + '-dev60'


def archived_rows(root):
    rows = {}
    for name in ('siblings', 'expand-60'):
        directory = root / 'stage1-prompt-parameter-next' / name
        plan = read(directory / 'plan.json')
        if digest(plan) != (directory / 'plan.sha256').read_text().strip():
            raise ValueError('Prior stage plan changed')
        for row in plan['cases']:
            if row['qa']['arm'] == 'PROMPT':
                qid = row['identity']['qid']
                if qid in rows:
                    raise ValueError('Duplicate prior question')
                rows[qid] = row
    return rows


def local_inputs(root, candidate_id):
    """Read local pins only; persisted artifact paths need not resolve in WSL."""
    stage = root / pilot.FOLDER / candidate_id
    if not (stage / 'assessment.json').is_file():
        raise ValueError('Existing completed prompt pilot must pass ADVANCE')
    plan = read(stage / 'plan.json')
    if digest(plan) != (stage / 'plan.sha256').read_text().strip():
        raise ValueError('Retained prompt pilot plan hash changed')
    scope = pilot.guard_plan(root, candidate_id, plan)
    assessment = read(stage / 'assessment.json')
    expected_rows = [paired_row(pair['qid'], pair['parent'], pair['candidate'])
                     for pair in assessment['measurements']]
    if (assessment['schema'] != 'F5_LOCAL_PROMPT_PILOT_RESULT_V1'
            or assessment['direct_parent_id'] != BASELINE_ID
            or assessment['candidate_id'] != candidate_id or assessment['stage_settled'] is not True
            or assessment['scope_sha256'] != file_hash(stage / 'scope.json')
            or assessment['plan_sha256'] != digest(plan)
            or [pair['qid'] for pair in assessment['measurements']] != scope['qids']
            or assessment['rows'] != expected_rows
            or any(pair['parent'] != scope['baseline_cases'][pair['qid']]['measurement']
                   for pair in assessment['measurements'])
            or assessment['gate'] != adjudicate_pairs(phase=20, rows=expected_rows,
                                                     objective=initial_objectives()['PROMPT'])
            or assessment['gate']['decision'] != 'ADVANCE'):
        raise ValueError('Existing completed prompt pilot must pass ADVANCE')
    old = pinned_json(inside(root, pilot.PRIOR), scope['prior_assessment_sha256'])
    archived = archived_rows(root)
    original = old['panel_qids']
    previous = scope['qids']
    if (len(original) != 60 or len(set(original)) != 60 or len(previous) != 20
            or not set(previous).issubset(original) or set(old['baseline']) != set(original)):
        raise ValueError('Original ordered DEV60 panel is required')
    complement = [qid for qid in original if qid not in previous]
    dispatched = [qid for qid in complement if old['baseline'][qid].get('grade') in GRADES]
    withheld = [qid for qid in complement if qid not in dispatched]
    if assessment['gate']['valid_pairs'] + len(dispatched) < 54:
        raise ValueError('Available reused baselines cannot reach 54 valid DEV60 pairs')
    cases = {}
    for qid in dispatched:
        if qid not in archived:
            raise ValueError('Missing archived Judge inputs for the original DEV60 panel')
        judge = archived[qid]['judge']
        ordinal = archived[qid]['qa']['ordinal']
        if (type(ordinal) is not int or ordinal < 1
                or set(judge) != {'gold_sha256', 'rubric_sha256', 'judge_prompt_sha256'}
                or any(not isinstance(value, str) or re.fullmatch('[a-f0-9]{64}', value) is None
                       for value in judge.values())):
            raise ValueError('Invalid archived frozen Judge inputs or ordinal')
        cases[qid] = {'ordinal': ordinal, 'judge': judge,
                      'measurement': old['baseline'][qid]}
    return scope, assessment, old, cases, [*previous, *complement], withheld


def verified_inputs(root, candidate_id):
    scope, assessment, old, cases, panel, withheld = local_inputs(root, candidate_id)
    if assessment != pilot.report(root, candidate_id):
        raise ValueError('Prior prompt pilot assessment differs from exact native replay')
    if old != build_assessment(root, 60):
        raise ValueError('Prior DEV60 assessment differs from exact native replay')
    config = read(root / 'local-config.json')
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Frozen local configuration changed')
    eligible, rubric, prompt_pin = frozen_judge_inputs(config)
    for qid, data in cases.items():
        if qid not in eligible or getattr(eligible[qid], 'review_required', False):
            raise ValueError('Original DEV60 question is no longer reviewed and eligible')
        expected_rubric = rubric
        if qid == 'qst_0017':
            from rsik.f5_reference_scoring import REFERENCE_RULE
            expected_rubric += '\n\n' + REFERENCE_RULE
        expected = {'gold_sha256': sha256(eligible[qid].case.gold.encode()).hexdigest(),
                    'rubric_sha256': sha256(expected_rubric.encode()).hexdigest(),
                    'judge_prompt_sha256': prompt_pin}
        if data['judge'] != expected or data['ordinal'] != eligible[qid].ordinal:
            raise ValueError('Retained Gold, Rubric, Prompt or ordinal changed')
        measurement = data['measurement']
        qa = pinned_json(inside(root, measurement['qa_path']), measurement['qa_receipt_sha256'])
        answer = ''.join(event['data']['content'] for event in qa.get('events', [])
                         if event.get('event') == 'answer_chunk')
        if (qa.get('case_id') != qid or qa.get('arm_id') != 'BASELINE'
                or qa.get('status') != 'RETURNED' or qa.get('evidence_mode') != 'LIVE_METERED'
                or qa.get('validation_errors') != [] or qa.get('effective_retrieval_deadline_seconds') != 50
                or qa.get('source', {}).get('source_manifest_sha256') != SOURCE_SHA
                or measurement.get('metrics') != timing(qa.get('end_to_end_seconds')) or not answer.strip()):
            raise ValueError('Reused baseline QA integrity check failed')
    return scope, assessment, old, cases, panel, withheld


def planned_rows(scope, pin):
    candidate_id = scope['candidate']['candidate_id']
    return [{'identity': {'experiment_id': experiment_id(candidate_id), 'round_id': 'r1',
                         'candidate_id': candidate_id, 'stage': 'prompt-pilot-dev60',
                         'qid': qid, 'repeat_id': '1'},
             'qa': {'arm': 'PROMPT', 'ordinal': scope['baseline_cases'][qid]['ordinal'],
                    'prompt_pilot_scope_sha256': pin, 'prompt_pilot_id': candidate_id,
                    'prompt_pilot_size': 60}, 'judge': scope['baseline_cases'][qid]['judge']}
            for qid in scope['qids']]


def guard_plan(root, candidate_id, plan):
    stage = stage_directory(root, candidate_id)
    scope = read(stage / 'scope.json')
    prior_scope, _, _, cases, panel, withheld = local_inputs(root, candidate_id)
    prior_path = root / pilot.FOLDER / candidate_id / 'assessment.json'
    if (scope['schema'] != SCHEMA or scope['experiment_id'] != experiment_id(candidate_id)
            or scope['size'] != 60 or scope['candidate'] != prior_scope['candidate']
            or scope['candidate_path'] != prior_scope['candidate_path']
            or scope['candidate_source_sha256'] != SOURCE_SHA or scope['retrieval_deadline_seconds'] != 50
            or scope['manifest_sha256'] != prior_scope['manifest_sha256']
            or scope['prior_assessment_sha256'] != file_hash(prior_path)
            or scope['pilot_scope_sha256'] != file_hash(prior_path.with_name('scope.json'))
            or scope['baseline_assessment_sha256'] != prior_scope['prior_assessment_sha256']
            or scope['pilot_qids'] != prior_scope['qids'] or scope['panel_qids'] != panel
            or scope['withheld_qids'] != withheld or scope['qids'] != list(cases)
            or scope['baseline_cases'] != cases):
        raise ValueError('Invalid frozen prompt pilot DEV60 scope')
    if set(plan) != {'mode', 'cases'} or plan['mode'] != 'LOCAL_LIVE_F5' \
            or plan['cases'] != planned_rows(scope, file_hash(stage / 'scope.json')):
        raise ValueError('Prompt pilot DEV60 plan differs from exact frozen candidate-only rows')
    return scope


def prepare(root, candidate_id):
    root = root.resolve(strict=True)
    previous, _, _, cases, panel, withheld = verified_inputs(root, candidate_id)
    prior_path = root / pilot.FOLDER / candidate_id / 'assessment.json'
    scope = {'schema': SCHEMA, 'experiment_id': experiment_id(candidate_id), 'size': 60,
             'candidate': previous['candidate'], 'candidate_path': previous['candidate_path'],
             'candidate_source_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50,
             'manifest_sha256': previous['manifest_sha256'],
             'prior_assessment_sha256': file_hash(prior_path),
             'pilot_scope_sha256': file_hash(prior_path.with_name('scope.json')),
             'baseline_assessment_sha256': previous['prior_assessment_sha256'],
             'qids': list(cases), 'baseline_cases': cases, 'panel_qids': panel,
             'pilot_qids': previous['qids'], 'withheld_qids': withheld}
    stage = stage_directory(root, candidate_id)
    stage.mkdir(parents=True, exist_ok=True)
    retain(stage / 'scope.json', scope)
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': planned_rows(scope, file_hash(stage / 'scope.json'))}
    guard_plan(root, candidate_id, plan)
    retain(stage / 'plan.json', plan)
    pin_path = stage / 'plan.sha256'
    if pin_path.exists():
        if pin_path.read_text().strip() != digest(plan):
            raise ValueError('Conflicting retained plan hash')
    else:
        atomic_write(pin_path, digest(plan).encode('ascii'), exclusive=True)
    return {'status': 'PREPARED_NO_SEND', 'candidate_id': candidate_id, 'size': 60,
            'scope_sha256': file_hash(stage / 'scope.json'), 'plan_sha256': digest(plan),
            'new_qa_cases': len(cases), 'reused_baseline_cases': len(cases),
            'withheld_qids': withheld, 'max_initial_judge': 0, 'model_calls_added': 0}


def validate_execution_authorization(root, candidate_id, plan, approval, pin, judge_workers):
    guard_plan(root, candidate_id, plan)
    expected = {'schema': 'F5_LOCAL_PROMPT_PILOT_EXPANSION_APPROVAL_V1', 'approved': True,
                'candidate_id': candidate_id, 'size': 60, 'plan_sha256': digest(plan),
                'max_new_qa_cases': len(plan['cases']), 'max_initial_judge': 0,
                'max_qa_concurrency': 2, 'max_codex_judge_concurrency': judge_workers,
                'confirmed_timeout_retries': 2}
    if type(judge_workers) is not int or judge_workers < 1 \
            or canonical(pinned_json(approval, pin)) != canonical(expected):
        raise ValueError('Separate external approval must bind the exact prompt pilot DEV60 and concurrency')


def report(root, candidate_id):
    stage = stage_directory(root, candidate_id)
    plan = read(stage / 'plan.json')
    if digest(plan) != (stage / 'plan.sha256').read_text().strip():
        raise ValueError('Retained prompt pilot DEV60 plan hash changed')
    scope = guard_plan(root, candidate_id, plan)
    _, previous, old, cases, _, _ = verified_inputs(root, candidate_id)
    if cases != scope['baseline_cases']:
        raise ValueError('Reused baseline evidence changed since preparation')
    db = root / 'events.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        measured = settle_planned_stage(connection, plan, Jobs(db), {candidate_id},
                                         set(scope['qids']), file_hash(stage / 'scope.json'))
    pairs = {pair['qid']: pair for pair in previous['measurements']}
    for qid in scope['qids']:
        candidate = measured[candidate_id, qid][0]
        if ((candidate.get('grade') in GRADES or candidate.get('judge_receipt_sha256'))
                and candidate.get('evaluation_provenance') != 'CODEX_LOCAL_JUDGE'):
            raise ValueError('Prompt pilot DEV60 requires a native-bound local Codex Judge receipt')
        pairs[qid] = {'qid': qid, 'parent': cases[qid]['measurement'], 'candidate': candidate}
    for qid in scope['withheld_qids']:
        pairs[qid] = {'qid': qid, 'parent': old['baseline'][qid], 'candidate': {'status': 'NOT_RUN'}}
    measurements = [pairs[qid] for qid in scope['panel_qids']]
    rows = [paired_row(pair['qid'], pair['parent'], pair['candidate']) for pair in measurements]
    objective = initial_objectives()['PROMPT']
    objective['minimum_effect'] = 1 / 60
    result = {'schema': 'F5_LOCAL_PROMPT_PILOT_EXPANSION_RESULT_V1', 'candidate_id': candidate_id,
              'size': 60, 'direct_parent_id': BASELINE_ID, 'scope_sha256': file_hash(stage / 'scope.json'),
              'plan_sha256': digest(plan), 'prior_assessment_sha256': scope['prior_assessment_sha256'],
              'baseline_assessment_sha256': scope['baseline_assessment_sha256'],
              'panel_qids': scope['panel_qids'], 'pilot_qids': scope['pilot_qids'],
              'withheld_qids': scope['withheld_qids'], 'stage_settled': True,
              'measurements': measurements, 'rows': rows, 'objective': objective,
              'gate': adjudicate_pairs(phase=60, rows=rows, objective=objective),
              'development_parent_admitted': False, 'pilot_is_independent_holdout': False,
              'model_calls_added': 0}
    retain(stage / 'assessment.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('action', choices=('prepare', 'report'))
    parser.add_argument('--candidate-id', required=True)
    args = parser.parse_args()
    operation = prepare if args.action == 'prepare' else report
    print(json.dumps(operation(args.root.resolve(strict=True), args.candidate_id), ensure_ascii=False))


if __name__ == '__main__':
    main()
