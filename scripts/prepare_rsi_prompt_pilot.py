"""Prepare a pinned development-only prompt pilot without dispatching work."""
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
from scripts.finalize_rsi_native_parent import inside, pinned_json, settle_planned_stage
from scripts.prepare_rsi_followup_expansion import build_assessment
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, frozen_judge_inputs, initial_objectives
from scripts.report_rsi_prompt_parameter import GRADES, paired_row, read, timing

FOLDER = 'stage1-prompt-parameter-next/prompt-pilots'
SCHEMA = 'F5_LOCAL_PROMPT_PILOT_SCOPE_V1'
CANDIDATE = re.compile(r'F5-PROMPT-[a-f0-9]{12}')
PRIOR = 'stage1-prompt-parameter-next/expand-60/assessment.json'


def experiment_id(candidate_id):
    if not isinstance(candidate_id, str) or CANDIDATE.fullmatch(candidate_id) is None:
        raise ValueError('Unexpected prompt pilot identity')
    return 'f5-local-prompt-pilot-' + candidate_id.lower()


def validate_candidate(candidate):
    required = {'candidate_id', 'arm', 'parent_id', 'base_configuration_fingerprint', 'change', 'proposal_provenance'}
    if set(candidate) != required:
        raise ValueError('Prompt candidate fields differ from the frozen draft schema')
    experiment_id(candidate['candidate_id'])
    identity = {key: value for key, value in candidate.items() if key not in {'candidate_id', 'proposal_provenance'}}
    if (candidate['candidate_id'] != 'F5-PROMPT-' + digest(identity)[:12]
            or candidate['parent_id'] != BASELINE_ID or candidate['arm'] != 'PROMPT'
            or set(candidate['change']) != {'prompt_addendum'}
            or not isinstance(candidate['change']['prompt_addendum'], str)
            or not candidate['change']['prompt_addendum'].strip()
            or not re.fullmatch('[a-f0-9]{64}', candidate['base_configuration_fingerprint'])
            or candidate['proposal_provenance'].get('status') != 'UNMEASURED'):
        raise ValueError('Prompt candidate identity, parent, or approved seam changed')


def validate_preflight(preflight, candidate, pin):
    qids = preflight['paired_targets']
    if (preflight['candidate_id'] != candidate['candidate_id'] or preflight['candidate_sha256'] != pin
            or preflight['parent_id'] != BASELINE_ID or preflight['dataset_role'] != 'DEV'
            or preflight['pilot_is_independent_holdout'] is not False
            or preflight['baseline_qa_to_send'] != 0 or preflight['new_candidate_qa_count'] != 20
            or preflight['provider_judge_calls'] != 0 or preflight['max_qa_concurrency'] != 2
            or preflight['retrieval_deadline_seconds'] != 50 or preflight['router'] != 'DYNAMIC/RISK_E/0.45'
            or len(qids) != 20 or len(set(qids)) != 20
            or set(preflight['baseline_reuse_qids']) != set(qids)
            or preflight['reference_assessment_sha256'] != candidate['proposal_provenance']['assessment_sha256']):
        raise ValueError('Prompt pilot preflight is not an exact reused DEV20 comparison')


def verified_baselines(root, candidate_path, candidate_pin, preflight_path, preflight_pin):
    candidate = pinned_json(inside(root, candidate_path), candidate_pin)
    preflight = pinned_json(inside(root, preflight_path), preflight_pin)
    validate_candidate(candidate)
    validate_preflight(preflight, candidate, candidate_pin)
    prior = pinned_json(inside(root, PRIOR), preflight['reference_assessment_sha256'])
    if prior != build_assessment(root, 60):
        raise ValueError('Prior DEV60 assessment differs from exact native replay')
    config = read(root / 'local-config.json')
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Frozen local configuration changed')
    eligible, rubric, prompt_pin = frozen_judge_inputs(config)
    archived = {}
    for name in ('siblings', 'expand-60'):
        directory = root / 'stage1-prompt-parameter-next' / name
        plan = read(directory / 'plan.json')
        if digest(plan) != (directory / 'plan.sha256').read_text().strip():
            raise ValueError('Prior stage plan changed')
        for row in plan['cases']:
            if row['qa']['arm'] == 'PROMPT':
                qid = row['identity']['qid']
                if qid in archived:
                    raise ValueError('Duplicate prior question')
                archived[qid] = row
    prior_candidate = read(root / 'stage1-prompt-parameter-next/expand-60/scope.json')['candidates']['PROMPT']
    old = pinned_json(inside(root, prior_candidate['artifact_path']), prior_candidate['sha256'])
    if (candidate['base_configuration_fingerprint'] != old['base_configuration_fingerprint']
            or candidate['change'] == old['change']
            or candidate['proposal_provenance']['previous_candidate_sha256'] != prior_candidate['sha256']):
        raise ValueError('Prompt delta differs from the reviewed original baseline lineage')
    pairs = prior['decisions']['PROMPT']['rows']
    scores = {row['qid']: row['parent_grade'] for row in pairs}
    candidate_scores = {row['qid']: row['candidate_grade'] for row in pairs}
    if len(scores) != len(pairs):
        raise ValueError('Duplicate prior paired assessment question')
    cases = {}
    for qid in preflight['paired_targets']:
        if (qid not in eligible or qid not in prior['panel_qids'] or qid not in archived
                or candidate_scores.get(qid) not in GRADES
                or getattr(eligible[qid], 'review_required', False)):
            raise ValueError('Pilot question is not a valid previously paired DEV question')
        measurement = prior['baseline'][qid]
        pins = preflight['baseline_reuse_qids'][qid]
        if (measurement['grade'] not in GRADES or measurement['grade'] != scores[qid]
                or any(measurement.get(key) != pins.get(key)
                       for key in ('grade', 'qa_receipt_sha256', 'judge_receipt_sha256'))):
            raise ValueError('Reused baseline grade or receipt pin differs from preflight')
        qa = pinned_json(inside(root, measurement['qa_path']), measurement['qa_receipt_sha256'])
        answer = ''.join(event['data']['content'] for event in qa.get('events', []) if event.get('event') == 'answer_chunk')
        if (qa.get('case_id') != qid or qa.get('arm_id') != 'BASELINE'
                or qa.get('status') != 'RETURNED' or qa.get('evidence_mode') != 'LIVE_METERED'
                or qa.get('validation_errors') != [] or qa.get('effective_retrieval_deadline_seconds') != 50
                or qa.get('source', {}).get('source_manifest_sha256') != SOURCE_SHA
                or measurement['metrics'] != timing(qa.get('end_to_end_seconds')) or not answer.strip()):
            raise ValueError('Reused baseline QA integrity check failed')
        judge = archived[qid]['judge']
        expected_rubric = rubric
        if qid == 'qst_0017':
            from rsik.f5_reference_scoring import REFERENCE_RULE
            expected_rubric += '\n\n' + REFERENCE_RULE
        expected = {'gold_sha256': sha256(eligible[qid].case.gold.encode()).hexdigest(),
                    'rubric_sha256': sha256(expected_rubric.encode()).hexdigest(), 'judge_prompt_sha256': prompt_pin}
        if judge != expected or archived[qid]['qa']['ordinal'] != eligible[qid].ordinal:
            raise ValueError('Retained Gold, Rubric, Prompt or ordinal changed')
        cases[qid] = {'ordinal': eligible[qid].ordinal, 'judge': judge, 'measurement': measurement}
    return candidate, preflight, config, cases


def planned_rows(scope, pin):
    candidate_id = scope['candidate']['candidate_id']
    return [{'identity': {'experiment_id': experiment_id(candidate_id), 'round_id': 'r1',
              'candidate_id': candidate_id, 'stage': 'prompt-pilot-dev20', 'qid': qid, 'repeat_id': '1'},
             'qa': {'arm': 'PROMPT', 'ordinal': scope['baseline_cases'][qid]['ordinal'],
                    'prompt_pilot_scope_sha256': pin, 'prompt_pilot_id': candidate_id},
             'judge': scope['baseline_cases'][qid]['judge']} for qid in scope['qids']]


def guard_plan(root, candidate_id, plan):
    experiment = experiment_id(candidate_id)
    scope_path = root / FOLDER / candidate_id / 'scope.json'
    scope = read(scope_path)
    qids = scope['qids']
    # Resolve only root-relative provenance here: artifact_path may be a Windows
    # path in a scope consumed by the WSL worker.
    preflight = pinned_json(inside(root, scope['preflight_path']), scope['preflight_sha256'])
    if (scope['schema'] != SCHEMA or scope['experiment_id'] != experiment
            or scope['candidate']['candidate_id'] != candidate_id
            or scope['candidate_source_sha256'] != SOURCE_SHA or scope['retrieval_deadline_seconds'] != 50
            or scope['manifest_sha256'] != read(root / 'local-config.json')['panel_sha256']
            or qids != preflight['paired_targets'] or len(qids) != 20 or len(set(qids)) != 20
            or set(scope['baseline_cases']) != set(qids)
            or scope['prior_assessment_sha256'] != preflight['reference_assessment_sha256']
            or scope['candidate']['sha256'] != preflight['candidate_sha256']
            or preflight['candidate_id'] != candidate_id or preflight['parent_id'] != BASELINE_ID
            or preflight['dataset_role'] != 'DEV' or preflight['pilot_is_independent_holdout'] is not False
            or preflight['baseline_qa_to_send'] != 0):
        raise ValueError('Invalid frozen prompt pilot scope')
    prior = pinned_json(inside(root, PRIOR), scope['prior_assessment_sha256'])
    prior_rows = {row['qid']: row for row in prior['decisions']['PROMPT']['rows']}
    archived = {}
    for name in ('siblings', 'expand-60'):
        directory = root / 'stage1-prompt-parameter-next' / name
        old_plan = read(directory / 'plan.json')
        if digest(old_plan) != (directory / 'plan.sha256').read_text().strip():
            raise ValueError('Prior stage plan changed')
        for row in old_plan['cases']:
            if row['qa']['arm'] == 'PROMPT':
                if row['identity']['qid'] in archived:
                    raise ValueError('Repeated prior pilot question')
                archived[row['identity']['qid']] = row
    for qid, data in scope['baseline_cases'].items():
        if (qid not in prior_rows or qid not in archived
                or prior_rows[qid]['parent_grade'] not in GRADES
                or prior_rows[qid]['candidate_grade'] not in GRADES
                or data['measurement'] != prior['baseline'][qid]
                or data['judge'] != archived[qid]['judge']
                or data['ordinal'] != archived[qid]['qa']['ordinal']
                or type(data['ordinal']) is not int or data['ordinal'] < 1
                or set(data['judge']) != {'gold_sha256', 'rubric_sha256', 'judge_prompt_sha256'}
                or any(not re.fullmatch('[a-f0-9]{64}', value) for value in data['judge'].values())
                or any(data['measurement'].get(key) != preflight['baseline_reuse_qids'][qid].get(key)
                       for key in ('grade', 'qa_receipt_sha256', 'judge_receipt_sha256'))
                or data['measurement']['grade'] not in GRADES):
            raise ValueError('Forged prompt pilot baseline scope')
    if set(plan) != {'mode', 'cases'} or plan['mode'] != 'LOCAL_LIVE_F5' or plan['cases'] != planned_rows(scope, file_hash(scope_path)):
        raise ValueError('Prompt pilot plan differs from exact frozen candidate-only rows')
    return scope


def prepare(root, candidate_path, candidate_pin, preflight_path, preflight_pin):
    root = root.resolve(strict=True)
    candidate_path, preflight_path = inside(root, candidate_path), inside(root, preflight_path)
    candidate, preflight, config, cases = verified_baselines(root, candidate_path, candidate_pin, preflight_path, preflight_pin)
    candidate_id = candidate['candidate_id']
    stage = root / FOLDER / candidate_id
    scope = {'schema': SCHEMA, 'experiment_id': experiment_id(candidate_id),
             'candidate': {'artifact_path': str(candidate_path), 'sha256': candidate_pin, 'candidate_id': candidate_id},
             'qids': list(cases), 'baseline_cases': cases, 'candidate_source_sha256': SOURCE_SHA,
             'retrieval_deadline_seconds': 50, 'manifest_sha256': config['panel_sha256'],
             'prior_assessment_sha256': preflight['reference_assessment_sha256'],
             'preflight_path': preflight_path.relative_to(root).as_posix(), 'preflight_sha256': preflight_pin,
             'candidate_path': candidate_path.relative_to(root).as_posix()}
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
    return {'status': 'PREPARED_NO_SEND', 'candidate_id': candidate_id, 'plan_sha256': digest(plan),
            'reused_baseline_cases': 20, 'new_qa_cases': 20, 'max_initial_judge': 0, 'model_calls_added': 0}


def validate_execution_authorization(root, candidate_id, plan, approval, pin, judge_workers):
    guard_plan(root, candidate_id, plan)
    expected = {'schema': 'F5_LOCAL_PROMPT_PILOT_APPROVAL_V1', 'approved': True,
                'candidate_id': candidate_id, 'plan_sha256': digest(plan), 'max_new_qa_cases': 20,
                'max_initial_judge': 0, 'max_qa_concurrency': 2,
                'max_codex_judge_concurrency': judge_workers, 'confirmed_timeout_retries': 2}
    if type(judge_workers) is not int or judge_workers < 1 or canonical(pinned_json(approval, pin)) != canonical(expected):
        raise ValueError('Separate external approval must bind the exact prompt pilot and concurrency')


def report(root, candidate_id):
    experiment_id(candidate_id)
    stage = root / FOLDER / candidate_id
    plan = read(stage / 'plan.json')
    if (stage / 'plan.sha256').read_text().strip() != digest(plan):
        raise ValueError('Retained prompt pilot plan hash changed')
    scope = guard_plan(root, candidate_id, plan)
    _, _, _, cases = verified_baselines(root, scope['candidate_path'], scope['candidate']['sha256'],
                                       scope['preflight_path'], scope['preflight_sha256'])
    if cases != scope['baseline_cases']:
        raise ValueError('Reused baseline evidence changed since preparation')
    db = root / 'events.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        measurements = settle_planned_stage(connection, plan, Jobs(db), {candidate_id}, set(scope['qids']), file_hash(stage / 'scope.json'))
    paired_measurements = [{'qid': qid, 'parent': cases[qid]['measurement'],
                           'candidate': measurements[candidate_id, qid][0]} for qid in scope['qids']]
    for pair in paired_measurements:
        result = pair['candidate']
        if ((result.get('grade') in GRADES or result.get('judge_receipt_sha256'))
                and result.get('evaluation_provenance') != 'CODEX_LOCAL_JUDGE'):
            raise ValueError('Prompt pilot requires a native-bound local Codex Judge receipt')
    rows = [paired_row(pair['qid'], pair['parent'], pair['candidate']) for pair in paired_measurements]
    result = {'schema': 'F5_LOCAL_PROMPT_PILOT_RESULT_V1', 'candidate_id': candidate_id,
              'direct_parent_id': BASELINE_ID, 'scope_sha256': file_hash(stage / 'scope.json'),
              'plan_sha256': digest(plan), 'stage_settled': True,
              'measurements': paired_measurements, 'rows': rows,
              'gate': adjudicate_pairs(phase=20, rows=rows, objective=initial_objectives()['PROMPT']),
              'development_parent_admitted': False, 'pilot_is_independent_holdout': False, 'model_calls_added': 0}
    retain(stage / 'assessment.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    commands = parser.add_subparsers(dest='action', required=True)
    draft = commands.add_parser('prepare')
    for name in ('candidate', 'preflight'):
        draft.add_argument('--' + name, required=True, type=Path)
        draft.add_argument('--' + name + '-sha256', required=True)
    assessed = commands.add_parser('report')
    assessed.add_argument('--candidate-id', required=True)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    result = (prepare(root, args.candidate, args.candidate_sha256, args.preflight, args.preflight_sha256)
              if args.action == 'prepare' else report(root, args.candidate_id))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
