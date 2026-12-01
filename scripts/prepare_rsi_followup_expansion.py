"""Freeze incremental QA for the admitted-to-expansion native DEV20 siblings."""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from rsik.events import digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.scheduling_jobs import Jobs
from scripts.finalize_rsi_native_parent import settle_planned_stage
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write
from scripts.prepare_rsi_prompt_parameter import frozen_judge_inputs, initial_objectives
from scripts.report_rsi_prompt_parameter import GRADES, initial_assessment, native_measurement, paired_row, read
from scripts.select_rsi_followup_parent import ASSESSMENT_SCHEMA, archive_verified_assessment


SCHEMA = 'F5_LOCAL_FOLLOWUP_EXPANSION_V1'
ROOT_DIRECTORY = 'stage1-prompt-parameter-next'
PREVIOUS_SIZE = {60: 20, 100: 60, 160: 100}
SIZES = tuple(PREVIOUS_SIZE)


def experiment_id(size):
    return f'f5-local-followup-expand-{size}-r1'


def audited_increment(root, previous, size, config, *, unresolved_judge_qids=()):
    path = root / 'dev100-200-expansion-preflight.json'
    audit = read(path)
    if (not len(previous) < size or len(previous) != len(set(previous))
            or audit['manifest_sha256'] != config['panel_sha256']
            or audit['new_retrieval_deadline_seconds'] != 50):
        raise ValueError('Invalid prior cohort or panel audit binding')
    excluded = set(previous) | set(unresolved_judge_qids)
    for pool in (100, 160, 200):
        if pool < size or str(pool) not in audit['plans']:
            continue
        eligible = [row['qid'] for row in audit['plans'][str(pool)]['cases']
                    if not row['gold_review_required']]
        if len(set(eligible)) != len(eligible):
            raise ValueError('Duplicate reviewed qid in the audited development panel')
        new = [qid for qid in eligible if qid not in excluded][:size-len(previous)]
        if len(new) == size-len(previous) and set(previous).issubset(eligible):
            return new, file_hash(path)
    raise ValueError('Not enough reviewed cases in the audited development panel')


def unresolved_historical_grades(root):
    readiness = read(root / ROOT_DIRECTORY / 'readiness-r2.json')
    path = root / 'latency-dev20/judge-recovery-overlay.json'
    if file_hash(path) != readiness['judge_recovery_sha256']:
        raise ValueError('Unresolved historical grade evidence does not match the frozen baseline')
    # An ambiguous completed QA with an unconfirmed Judge request remains in the
    # historical audit. It is ineligible for automatic regeneration.
    return read(path)['unknown_live_qids']


def compatible_baselines(jobs, qids, judge_inputs):
    qids = set(qids)
    settled = jobs.list(identity={'candidate_id': 'BASELINE'})
    judges = {digest(job['identity']): job for job in settled if job['kind'] == 'judge'}
    reusable = {}
    for qa in settled:
        qid = qa['identity']['qid']
        qa_scope = qa['payload'].get('qa', {})
        if (qid not in qids or qa['kind'] != 'qa' or qa['status'] != 'DONE'
                or not any(qa_scope.get(key) for key in ('latency_dev20_scope_sha256',
                           'followup_baseline_scope_sha256', 'followup_expansion_scope_sha256'))
                or qa['payload']['judge'] != judge_inputs[qid]):
            continue
        judge = judges.get(digest(qa['identity']))
        if not judge or judge['status'] != 'DONE' or judge['result']['verdict'] not in GRADES:
            continue
        measurement = native_measurement(qa, judge, qid=qid, arm='BASELINE', judge_payload=judge_inputs[qid])
        if qid in reusable:
            raise ValueError(f'Multiple eligible baseline generations require reconciliation: {qid}')
        reusable[qid] = {'qa_job_id': qa['job_id'], 'judge_job_id': judge['job_id'],
                         'qa_receipt_sha256': measurement['qa_receipt_sha256'],
                         'judge_receipt_sha256': measurement['judge_receipt_sha256']}
    return reusable


def guard_expansion_plan(root, size, plan):
    directory = root / ROOT_DIRECTORY / f'expand-{size}'
    scope_path = directory / 'scope.json'
    scope = read(scope_path)
    pin = file_hash(scope_path)
    panel = scope['panel_qids']
    previous = scope['prior_qids']
    candidates = scope['candidates']
    by_arm = scope['qids_by_arm']
    new = panel[len(previous):]
    if (size not in SIZES or scope['schema'] != SCHEMA or scope['size'] != size
            or scope['experiment_id'] != experiment_id(size) or scope['retrieval_deadline_seconds'] != 50
            or scope['candidate_source_sha256'] != SOURCE_SHA
            or len(panel) != size or len(set(panel)) != size or panel[:len(previous)] != previous
            or len(previous) != PREVIOUS_SIZE[size]
            or set(new) & set(scope['unresolved_historical_grade_qids'])
            or not candidates or not set(candidates) <= {'PROMPT', 'PARAMETER'}
            or scope['candidate_artifacts'] != {c['candidate_id']: c['sha256'] for c in candidates.values()}
            or len(scope['candidate_artifacts']) != len(candidates) or 'BASELINE' in scope['candidate_artifacts']
            or set(by_arm) != {'BASELINE', *candidates}
            or any(by_arm[arm] != new for arm in candidates)
            or by_arm['BASELINE'] != [qid for qid in new if qid not in scope['reused_baselines']]
            or not set(scope['reused_baselines']).issubset(new)):
        raise ValueError('Plan scope does not match the incremental E50 panel')
    expected = {(arm, qid) for arm, qids in by_arm.items() for qid in qids}
    actual = {(row['qa']['arm'], row['identity']['qid']) for row in plan['cases']}
    if plan['mode'] != 'LOCAL_LIVE_F5' or len(plan['cases']) != len(expected) or actual != expected:
        raise ValueError('Unexpected or duplicate expansion cases')
    for row in plan['cases']:
        identity, qa = row['identity'], row['qa']
        arm = qa['arm']
        candidate_id = 'BASELINE' if arm == 'BASELINE' else candidates[arm]['candidate_id']
        if (identity['candidate_id'] != candidate_id or identity['experiment_id'] != experiment_id(size)
                or identity['round_id'] != 'r1' or identity['stage'] != f'dev{size}'
                or identity['repeat_id'] != '1' or qa['followup_expansion_size'] != size
                or qa['followup_expansion_scope_sha256'] != pin
                or set(qa) != {'arm', 'ordinal', 'followup_expansion_size', 'followup_expansion_scope_sha256'}):
            raise ValueError('Case is not part of this exact frozen native stage')
    return scope


def validate_expansion_authorization(root, size, plan, path, expected_sha, judge_workers):
    guard_expansion_plan(root, size, plan)
    expected = {'schema': 'F5_LOCAL_FOLLOWUP_EXPANSION_APPROVAL_V1', 'approved': True,
                'plan_sha256': digest(plan), 'stage': size, 'qa_cases': len(plan['cases']),
                'max_initial_judge': len(plan['cases']), 'max_qa_concurrency': 2,
                'max_judge_concurrency': judge_workers, 'confirmed_timeout_retries': 2}
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != expected_sha or digest(json.loads(raw)) != digest(expected):
        raise ValueError('External expansion authorization must bind this exact plan and request limits')


def verified_prior(root, size):
    directory = root / ROOT_DIRECTORY
    prior_size = PREVIOUS_SIZE[size]
    if prior_size == 20:
        path = directory / 'siblings/initial-assessment.json'
        recalculated = initial_assessment(root)
    else:
        path = directory / f'expand-{prior_size}/assessment.json'
        recalculated = build_assessment(root, prior_size)
    archived = read(path)
    if archived != recalculated:
        raise ValueError('Prior paired receipt no longer matches native evidence')
    prior_scope = read(path.with_name('scope.json'))
    prior_qids = prior_scope['qids'] if prior_size == 20 else prior_scope['panel_qids']
    return archived, prior_scope['candidates'], prior_qids, file_hash(path)


def prepare_expansion(root, size):
    directory = root / ROOT_DIRECTORY
    prior, prior_candidates, prior_qids, prior_pin = verified_prior(root, size)
    candidates = {arm: candidate for arm, candidate in prior_candidates.items()
                  if prior['decisions'][arm]['gate']['decision'] == 'ADVANCE'}
    if not candidates:
        raise ValueError(f'No DEV{PREVIOUS_SIZE[size]} candidate passed the expansion gate')
    if any(file_hash(Path(candidate['artifact_path'])) != candidate['sha256'] for candidate in candidates.values()):
        raise ValueError('A screened candidate artifact changed')
    config = read(root / 'local-config.json')
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Frozen local configuration changed')
    unresolved = unresolved_historical_grades(root)
    new, audit_sha = audited_increment(root, prior_qids, size, config,
                                       unresolved_judge_qids=unresolved)
    eligible, rubric, prompt_sha = frozen_judge_inputs(config)
    judge = {qid: {'gold_sha256': sha256(eligible[qid].case.gold.encode()).hexdigest(),
                   'rubric_sha256': sha256(rubric.encode()).hexdigest(),
                   'judge_prompt_sha256': prompt_sha} for qid in new}
    reused = compatible_baselines(Jobs(root / 'events.sqlite'), new, judge)
    by_arm = {'BASELINE': [qid for qid in new if qid not in reused],
              **{arm: new for arm in candidates}}
    scope = {'schema': SCHEMA, 'size': size, 'experiment_id': experiment_id(size),
             'candidate_source_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50,
             'prior_assessment_sha256': prior_pin, 'panel_audit_sha256': audit_sha,
             'manifest_sha256': config['panel_sha256'], 'prior_qids': prior_qids,
             'panel_qids': [*prior_qids, *new], 'qids_by_arm': by_arm, 'candidates': candidates,
             'candidate_artifacts': {c['candidate_id']: c['sha256'] for c in candidates.values()},
             'reused_baselines': reused, 'unresolved_historical_grade_qids': unresolved}
    stage = directory / f'expand-{size}'
    stage.mkdir(exist_ok=False)
    scope_path = stage / 'scope.json'
    write(scope_path, scope)
    scope_sha = file_hash(scope_path)
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': [
        {'identity': {'experiment_id': experiment_id(size), 'round_id': 'r1',
                      'candidate_id': 'BASELINE' if arm == 'BASELINE' else candidates[arm]['candidate_id'],
                      'stage': f'dev{size}', 'qid': qid, 'repeat_id': '1'},
         'qa': {'arm': arm, 'ordinal': eligible[qid].ordinal, 'followup_expansion_size': size,
                'followup_expansion_scope_sha256': scope_sha}, 'judge': judge[qid]}
        for arm, qids in by_arm.items() for qid in qids]}
    guard_expansion_plan(root, size, plan)
    write(stage / 'plan.json', plan)
    (stage / 'plan.sha256').write_text(digest(plan), encoding='ascii')
    return {'status': 'PREPARED_NO_SEND', 'stage': size, 'scope_sha256': scope_sha,
            'plan_sha256': digest(plan), 'new_qa_by_arm': {arm: len(qids) for arm, qids in by_arm.items()},
            'reused_baseline_count': len(reused), 'max_initial_judge': len(plan['cases']), 'new_model_calls': 0}


def build_assessment(root, size):
    directory = root / ROOT_DIRECTORY
    stage = directory / f'expand-{size}'
    scope_path = stage / 'scope.json'
    plan = read(stage / 'plan.json')
    scope = guard_expansion_plan(root, size, plan)
    prior, prior_candidates, prior_qids, prior_pin = verified_prior(root, size)
    if (prior_pin != scope['prior_assessment_sha256'] or prior_qids != scope['prior_qids']
            or set(prior['baseline']) != set(prior_qids)
            or any(prior_candidates[arm] != candidate or prior['decisions'][arm]['gate']['decision'] != 'ADVANCE'
                   for arm, candidate in scope['candidates'].items())):
        raise ValueError('Frozen prior assessment changed since expansion was planned')
    qids = scope['panel_qids']
    candidates = scope['candidates']
    db = root / 'events.sqlite'
    jobs = Jobs(db)
    baseline = dict(prior['baseline'])
    results = {arm: dict(prior['candidates'][arm]) for arm in candidates}
    label = {candidate['candidate_id']: arm for arm, candidate in candidates.items()}
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('BEGIN')
        measurements = settle_planned_stage(connection, plan, jobs, {'BASELINE', *label},
                                            set(qids), file_hash(scope_path))
        stage_judges = {}
        for (candidate_id, qid), (case, judge_input) in measurements.items():
            if stage_judges.setdefault(qid, judge_input) != judge_input:
                raise ValueError('Frozen Judge inputs differ across the paired stage')
            (baseline if candidate_id == 'BASELINE' else results[label[candidate_id]])[qid] = case
        for qid, pins in scope['reused_baselines'].items():
            qa = jobs.get(pins['qa_job_id'], cx=connection)
            judge = jobs.get(pins['judge_job_id'], cx=connection)
            if (qa is None or judge is None or qid not in stage_judges or qa['identity']['qid'] != qid
                    or qa['identity']['candidate_id'] != 'BASELINE' or judge['identity'] != qa['identity']
                    or judge['payload']['qa_job_id'] != qa['job_id']):
                raise ValueError('Reused baseline no longer matches the declared question')
            case = native_measurement(qa, judge, qid=qid, arm='BASELINE', judge_payload=stage_judges[qid])
            if (case.get('grade') not in GRADES or case['qa_receipt_sha256'] != pins['qa_receipt_sha256']
                    or case['judge_receipt_sha256'] != pins['judge_receipt_sha256']):
                raise ValueError('Reused baseline QA or Judge hash changed')
            baseline[qid] = case
    if set(baseline) != set(qids) or any(set(rows) != set(qids) for rows in results.values()):
        raise ValueError('A complete planned population is required, including UNKNOWN rows')
    decisions = {}
    for arm, measured in results.items():
        objective = initial_objectives()[arm]
        if arm == 'PROMPT':
            objective['minimum_effect'] = 1 / 60
        rows = [paired_row(qid, baseline[qid], measured[qid]) for qid in qids]
        gate = adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=size) if size == 160 \
            else adjudicate_pairs(phase=size, rows=rows, objective=objective)
        decisions[arm] = {'gate': gate,
                          'objective': objective, 'rows': rows}
    return {'schema': f'F5_NATIVE_FOLLOWUP_DEV{size}_V1', 'scope_sha256': file_hash(scope_path),
            'plan_sha256': digest(plan), 'stage_settled': True, 'panel_qids': qids,
            'baseline': baseline, 'candidates': results, 'decisions': decisions, 'model_calls': 0}


def archive_final_report(root, report, output):
    directory = root / ROOT_DIRECTORY
    final = read(output.with_name('scope.json'))
    panels = [directory / name / 'plan.json' for name in ('siblings', 'expand-60', 'expand-100', 'expand-160')]
    plans = [read(path) for path in panels]
    plan_sources = [{'path': str(path), 'sha256': file_hash(path)} for path in panels]
    accepted = {}
    for direction, decision in report['decisions'].items():
        if decision['gate']['decision'] != 'ADMITTED':
            continue
        binding = final['candidates'][direction]
        path = Path(binding['artifact_path'])
        candidate = read(path)
        child = binding['candidate_id']
        if file_hash(path) != binding['sha256'] or candidate['candidate_id'] != child:
            raise ValueError('Final candidate differs from evaluated artifact')
        judge_pins = {}
        for plan in plans:
            for row in plan['cases']:
                if row['identity']['candidate_id'] != child:
                    continue
                qid = row['identity']['qid']
                if qid in judge_pins:
                    raise ValueError('Candidate was scheduled twice in the final panel')
                judge_pins[qid] = row['judge']
        qids = report['panel_qids']
        if set(judge_pins) != set(qids):
            raise ValueError('Candidate Judge pins do not cover the final panel')
        assessment = {'schema': ASSESSMENT_SCHEMA, 'stage_settled': True, 'evidence_mode': 'LIVE_METERED',
                      'source_manifest_sha256': SOURCE_SHA, 'router': 'DYNAMIC/RISK_E/0.45',
                      'retrieval_deadline_seconds': 50, 'direction': direction, 'candidate_id': child,
                      'direct_parent_id': candidate['parent_id'], 'panel_qids': qids,
                      'rows': decision['rows'], 'objective': decision['objective'], 'gate': decision['gate'],
                      'judge_profile_sha256': digest([judge_pins[qid] for qid in qids]),
                      'assessment_file_sha256': file_hash(output), 'stage_plans': plan_sources,
                      'measurements': [{'qid': qid, 'parent': report['baseline'][qid],
                                        'candidate': report['candidates'][direction][qid]} for qid in qids]}
        accepted[direction] = archive_verified_assessment(root, assessment, candidate)
    return accepted


def report_expansion(root, size, *, archive=False):
    if archive and size != 160:
        raise ValueError('Only the final DEV160 stage may archive a development parent')
    output = root / ROOT_DIRECTORY / f'expand-{size}/assessment.json'
    assessment = build_assessment(root, size)
    if output.exists():
        if read(output) != assessment:
            raise ValueError('An existing stage assessment no longer matches native evidence')
    else:
        write(output, assessment)
    return {'status': 'REPORTED', 'stage': size, 'assessment': str(output),
            'archives': archive_final_report(root, assessment, output) if archive else {},
            'new_model_calls': 0}


def prepare_dev60(root):
    return prepare_expansion(root, 60)


def report_dev60(root):
    return report_expansion(root, 60)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--size', type=int, choices=SIZES, default=60)
    parser.add_argument('--report', action='store_true')
    parser.add_argument('--archive', action='store_true')
    args = parser.parse_args()
    if args.archive and not args.report:
        parser.error('--archive requires --report')
    root = args.root.resolve(strict=True)
    result = report_expansion(root, args.size, archive=args.archive) if args.report else prepare_expansion(root, args.size)
    print(json.dumps(result, ensure_ascii=False))
