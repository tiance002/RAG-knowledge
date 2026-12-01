"""Reconcile a pinned final native panel and archive a parent only if the gate admits it.

The final scope identifies the candidate artifact, direct parent, ordered qids,
objective and stage plans. Each plan references its own frozen run scope;
that scope binds the candidate artifacts and must also appear in each QA receipt.
An optional initial assessment pin reuses the verified baseline and sibling DEV20.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from rsik.events import EventLog, canonical, digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.scheduling_jobs import Jobs
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.report_rsi_prompt_parameter import initial_assessment, native_measurement, paired_row
from scripts.select_rsi_followup_parent import (ASSESSMENT_SCHEMA, NATIVE_ARMS, admitted_evidence,
                                               archive_verified_assessment, validate_assessment)


SCOPE_SCHEMA = 'F5_NATIVE_FINAL_PANEL_V1'
TERMINAL = {'DONE', 'UNKNOWN', 'FAILED'}
ROUTER = 'DYNAMIC/RISK_E/0.45'


def pinned_json(path, pin):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != pin:
        raise ValueError(f'Frozen input changed: {path}')
    return json.loads(raw)


def inside(root, relative):
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f'Frozen input escaped the native run: {relative}')
    return path


def settle_planned_stage(connection, plan, jobs, accepted_arms, qids, scope_pin):
    if plan['mode'] != 'LOCAL_LIVE_F5' or not plan['cases']:
        raise ValueError('Final evidence requires a live native plan')
    rows = plan['cases']
    stages = {tuple(row['identity'][key] for key in ('experiment_id', 'round_id', 'stage')) for row in rows}
    if len(stages) != 1:
        raise ValueError('One declared native stage is required per plan')
    stage = stages.pop()
    canonical_plan = digest(plan)
    enrolled = connection.execute('SELECT plan_sha FROM rsi_schedule_plans '
        'WHERE experiment_id=? AND round_id=? AND stage=?', stage).fetchone()
    if enrolled is None or enrolled[0] != canonical_plan:
        raise ValueError('Plan is absent from the authoritative scheduler ledger')
    results = {}
    for row in rows:
        identity = row['identity']
        candidate_id, qid = identity['candidate_id'], identity['qid']
        key = (candidate_id, qid)
        if candidate_id not in accepted_arms or qid not in qids or key in results:
            raise ValueError('Unexpected or duplicate final case identity')
        job_identity = {'schema': 'rsi-scheduled-job/v1', 'identity': identity}
        qa = jobs.get(digest({**job_identity, 'kind': 'qa'}), cx=connection)
        judge = jobs.get(digest({**job_identity, 'kind': 'judge'}), cx=connection)
        scope_keys = {key for key, value in row['qa'].items()
                      if key.endswith('_scope_sha256') and value == scope_pin}
        if (qa is None or qa['identity'] != identity or qa['status'] not in TERMINAL
                or not scope_keys
                or qa['payload'] != {'qa': row['qa'], 'judge': row['judge'], 'live_plan_sha256': canonical_plan}
                or (qa['status'] == 'DONE' and judge is None)):
            raise ValueError('Final QA is not settled under the declared plan')
        if qa['status'] == 'DONE':
            frozen_pins = qa['result']['receipt'].get('frozen_input_pins', {})
            if any(frozen_pins.get(key) != scope_pin for key in scope_keys):
                raise ValueError('Final QA was executed under a different scope')
        if judge is not None and (judge['identity'] != identity or judge['status'] not in TERMINAL
                or judge['payload']['qa_job_id'] != qa['job_id']
                or judge['payload']['judge'] != row['judge']
                or judge['payload'].get('live_plan_sha256') != canonical_plan):
            raise ValueError('Final Judge is not settled under the declared parent/candidate plan')
        results[key] = (native_measurement(qa, judge, qid=qid, arm=candidate_id,
                                          judge_payload=row['judge']), row['judge'])
    return results


def assemble(root, scope_path, scope_sha256):
    scope = pinned_json(scope_path, scope_sha256)
    direction, qids = scope['direction'], scope['panel_qids']
    objective = initial_objectives()[direction]
    if direction == 'PROMPT':
        objective['minimum_effect'] = 1 / 60
    if (scope['schema'] != SCOPE_SCHEMA or not 150 <= len(qids) <= 200 or len(set(qids)) != len(qids)
            or scope['objective'] != objective
            or scope['source_manifest_sha256'] != SOURCE_SHA or scope['router'] != ROUTER
            or scope['retrieval_deadline_seconds'] != 50):
        raise ValueError('Invalid frozen final panel or objective')
    candidate = pinned_json(inside(root, scope['candidate_path']), scope['candidate_sha256'])
    child, parent = candidate['candidate_id'], candidate['parent_id']
    if (child == parent or child != scope['candidate_id'] or parent != scope['direct_parent_id']
            or candidate['arm'] not in NATIVE_ARMS[direction]):
        raise ValueError('Final case scope differs from candidate identity')
    parent_arm = 'BASELINE' if parent == BASELINE_ID else parent
    db = root / 'events.sqlite'
    if not db.is_file():
        raise ValueError('Existing authoritative native ledger required')
    if parent != BASELINE_ID:
        parent_artifact = pinned_json(inside(root, scope['parent_candidate_path']), scope['parent_candidate_sha256'])
        _, _, archive = admitted_evidence(root, EventLog(db).read())
        if parent not in archive or digest(parent_artifact) != archive[parent][1]:
            raise ValueError('Direct parent does not match the admitted artifact')
    measurements, judge_pins = {}, {}
    if scope.get('initial_assessment_sha256'):
        initial_path = root / 'stage1-prompt-parameter-next/siblings/initial-assessment.json'
        initial = pinned_json(initial_path, scope['initial_assessment_sha256'])
        sibling = json.loads(initial_path.with_name('scope.json').read_bytes())['candidates'][direction]
        if (parent != BASELINE_ID or initial != initial_assessment(root)
                or sibling['candidate_id'] != child or sibling['sha256'] != scope['candidate_sha256']
                or initial['decisions'][direction]['gate']['decision'] != 'ADVANCE'
                or not set(initial['baseline']).issubset(qids)):
            raise ValueError('Initial assessment did not qualify this candidate and cohort for expansion')
        measurements.update({(parent_arm, qid): row for qid, row in initial['baseline'].items()})
        measurements.update({(child, qid): row for qid, row in initial['candidates'][direction].items()})
        initial_plans = json.loads(initial_path.with_name('plan.json').read_bytes())['cases']
        judge_pins.update({row['identity']['qid']: row['judge'] for row in initial_plans
                           if row['identity']['candidate_id'] == child})
    jobs = Jobs(db)
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute('BEGIN')
        for source in scope['stage_plans']:
            plan = pinned_json(inside(root, source['path']), source['sha256'])
            scope_pin = source['scope_sha256']
            stage_scope = pinned_json(inside(root, source['scope_path']), scope_pin)
            if (stage_scope['candidate_artifacts'].get(child) != scope['candidate_sha256']
                    or (parent_arm != 'BASELINE'
                        and stage_scope['candidate_artifacts'].get(parent) != scope['parent_candidate_sha256'])):
                raise ValueError('Final native scope is bound to a different artifact')
            rows = settle_planned_stage(connection, plan, jobs, {parent_arm, child}, set(qids), scope_pin)
            for key, (measurement, judge) in rows.items():
                qid = key[1]
                if key in measurements or judge_pins.setdefault(qid, judge) != judge:
                    raise ValueError('Repeated case or different frozen Judge inputs across arms')
                measurements[key] = measurement
    if set(measurements) != {(arm, qid) for arm in (parent_arm, child) for qid in qids}:
        raise ValueError('Final assessment must cover both arms across the exact frozen panel')
    rows = [paired_row(qid, measurements[parent_arm, qid], measurements[child, qid]) for qid in qids]
    gate = adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=len(qids))
    assessment = {'schema': ASSESSMENT_SCHEMA, 'stage_settled': True, 'evidence_mode': 'LIVE_METERED',
                  'source_manifest_sha256': SOURCE_SHA, 'router': ROUTER, 'retrieval_deadline_seconds': 50,
                  'direction': direction, 'candidate_id': child, 'direct_parent_id': parent,
                  'panel_qids': qids, 'rows': rows, 'objective': objective, 'gate': gate,
                  'judge_profile_sha256': digest([judge_pins[qid] for qid in qids]),
                  'final_scope_sha256': scope_sha256, 'stage_plans': scope['stage_plans'],
                  'initial_assessment_sha256': scope.get('initial_assessment_sha256'), 'measurements': [
                      {'qid': qid, 'parent': measurements[parent_arm, qid],
                       'candidate': measurements[child, qid]} for qid in qids]}
    return assessment, candidate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--scope', required=True, type=Path)
    parser.add_argument('--scope-sha256', required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--archive', action='store_true')
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    assessment, candidate = assemble(root, inside(root, args.scope), args.scope_sha256)
    gate = assessment['gate']
    if args.output is not None:
        output = (root / args.output).resolve()
        if not output.is_relative_to(root):
            raise ValueError('Final comparison report must stay inside the native run')
        raw = canonical(assessment)
        try:
            with output.open('xb') as stream:
                stream.write(raw)
        except FileExistsError:
            if output.read_bytes() != raw:
                raise ValueError('Existing final comparison does not match this assessment')
    key, cohort = None, None
    if gate['decision'] == 'ADMITTED':
        _, cohort, _ = validate_assessment(assessment, candidate)
        if args.archive:
            key = archive_verified_assessment(root, assessment, candidate)
    print(json.dumps({'gate': gate, 'assessment_sha256': digest(assessment),
                      'frozen_cohort_id': cohort, 'archive_id': key, 'model_calls': 0}))


if __name__ == '__main__':
    main()
