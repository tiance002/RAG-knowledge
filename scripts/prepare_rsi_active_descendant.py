"""Prepare and assess a child against the selected native parent without rerunning it."""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from rsik.events import canonical, digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.scheduling_jobs import Jobs
from scripts.finalize_rsi_native_parent import inside, pinned_json, settle_planned_stage
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write
from scripts.prepare_rsi_prompt_parameter import initial_objectives
from scripts.report_rsi_prompt_parameter import GRADES, paired_row, read, timing
from scripts.rsi_candidates import get
from scripts.select_rsi_followup_parent import load_verified_active_parent, validate_assessment


SCHEMA = 'F5_LOCAL_ACTIVE_DESCENDANT_SCOPE_V1'
FOLDER = 'stage1-prompt-parameter-next/descendants'
CHILD = re.compile(r'F5-(PROMPT|PARAMETER)-CHILD-[a-f0-9]{12}')


def experiment_id(child_id):
    if CHILD.fullmatch(child_id) is None:
        raise ValueError('Unexpected descendant identity')
    return 'f5-local-active-descendant-' + child_id.lower()


def parent_panel(root, parent):
    assessment = json.loads(get(root / 'registry', parent['assessment_sha256']))
    _, cohort, _ = validate_assessment(assessment, parent['candidate'])
    if cohort != parent['frozen_cohort_id']:
        raise ValueError('Selected parent no longer matches the final evaluation cohort')
    scores = {row['qid']: row['candidate_grade'] for row in assessment['rows']}
    measures = {row['qid']: row['candidate'] for row in assessment['measurements']}
    if len(measures) != len(assessment['measurements']) or set(scores) != set(measures):
        raise ValueError('Final parent measurements are not unique and complete')
    known = []
    for qid in assessment['panel_qids']:
        row = measures[qid]
        if row.get('grade') != scores[qid]:
            raise ValueError('Final parent score differs from its archived measurement')
        if scores[qid] in GRADES and row.get('judge_receipt_sha256'):
            known.append(qid)
    if len(known) < 20:
        raise ValueError('Selected parent has fewer than 20 reusable scored answers')
    if parent['feedback_priority'] == 'LATENCY':
        timed = [qid for qid in known if measures[qid]['metrics'].get('end_to_end_seconds') is not None]
        focus = sorted(timed, key=lambda qid: -measures[qid]['metrics']['end_to_end_seconds'])[:10]
    else:
        focus = [qid for qid in known if scores[qid] != 'COMPLETE_CORRECT'][:10]
    selected = set((focus + [qid for qid in known if qid not in focus])[:20])
    plan_cases = {}
    for source in assessment['stage_plans']:
        plan = pinned_json(inside(root, source['path']), source['sha256'])
        for row in plan['cases']:
            qid = row['identity']['qid']
            if qid in selected and row['identity']['candidate_id'] == parent['candidate_id']:
                if qid in plan_cases:
                    raise ValueError('Repeated archived parent case')
                plan_cases[qid] = row
    evidence = {}
    for qid in assessment['panel_qids']:
        if qid not in selected:
            continue
        row = measures[qid]
        qa = pinned_json(inside(root, row['qa_path']), row['qa_receipt_sha256'])
        if (qa.get('case_id') != qid or qa.get('arm_id') != parent['candidate_id']
                or qa.get('status') != 'RETURNED' or qa.get('evidence_mode') != 'LIVE_METERED'
                or qa.get('validation_errors') != [] or qa.get('effective_retrieval_deadline_seconds') != 50
                or qa.get('source', {}).get('source_manifest_sha256') != SOURCE_SHA
                or row['metrics'] != timing(qa.get('end_to_end_seconds'))):
            raise ValueError('Selected parent QA does not match the final archive')
        plan_case = plan_cases[qid]
        evidence[qid] = {'measurement': row, 'judge': plan_case['judge'],
                         'ordinal': plan_case['qa']['ordinal']}
    return evidence


def codex_proposal_artifacts(parent_path, parent_pin, response_bytes, response_pin):
    helpers = Path(os.environ.get('RSI_F5_HOST_TOOLS',
        str(Path(__file__).resolve().parent / 'rsi_host_tools')))
    sys.path.insert(1, str(helpers))
    try:
        from f5_descendant_proposer import codex_active_descendant_artifacts
        return codex_active_descendant_artifacts(parent_path, parent_pin, response_bytes, response_pin)
    finally:
        sys.path.remove(str(helpers))


def record_codex_proposal(root, parent_path, parent_pin, response_path, response_pin, output):
    """Retain a pinned local Codex proposal in a fresh directory; never send it."""
    root = root.resolve(strict=True)
    parent_path, response_path = inside(root, parent_path), inside(root, response_path)
    output = (root / output).resolve()
    if not output.is_relative_to(root):
        raise ValueError('Proposal output escaped the native run')
    raw = response_path.read_bytes()
    request, schema, child, proof = codex_proposal_artifacts(parent_path, parent_pin, raw, response_pin)
    output.mkdir(parents=True, exist_ok=False)
    (output / 'request.json').write_bytes(request)
    (output / 'response-schema.json').write_bytes(schema)
    (output / 'response.json').write_bytes(raw)
    write(output / 'child-candidate.json', child)
    write(output / 'audit-receipt.json', proof)
    return proof


def confirmed_codex_proposal(root, parent_path, parent_pin, proposal, proof):
    proposal = (root / proposal).resolve(strict=True)
    if not proposal.is_relative_to(root) or not proposal.is_dir():
        raise ValueError('Local Codex proposal directory escaped the native run')
    artifacts = {}
    for name in ('request.json', 'response-schema.json', 'response.json',
                 'child-candidate.json', 'audit-receipt.json'):
        path = inside(root, proposal / name)
        if not path.is_relative_to(proposal):
            raise ValueError('Local Codex artifact escaped the proposal directory')
        artifacts[name] = path
    parent_path = inside(root, parent_path)
    raw = artifacts['response.json'].read_bytes()
    request, schema, child, expected = codex_proposal_artifacts(
        parent_path, parent_pin, raw, proof.get('response_sha256'))
    # Byte comparison also rejects added provider attribution and altered artifact fields.
    if canonical(proof) != canonical(expected):
        raise ValueError('Local Codex proposal proof differs from exact replay')
    if (artifacts['request.json'].read_bytes() != request
            or artifacts['response-schema.json'].read_bytes() != schema):
        raise ValueError('Local Codex request or response schema changed')
    artifact = artifacts['child-candidate.json']
    if canonical(read(artifact)) != canonical(child):
        raise ValueError('Child artifact differs from the verified proposal')
    return child, artifact


def confirmed_proposal(root, parent_path, parent_pin, proposal):
    proof = read(inside(root, proposal / 'audit-receipt.json'))
    if proof.get('mode') == 'CODEX_LOCAL':
        return confirmed_codex_proposal(root, parent_path, parent_pin, proposal, proof)
    if (proof['status'] != 'NATIVE_ACTIVE_CHILD_VALIDATED' or proof['mode'] != 'LIVE'
            or proof['parent_artifact_sha256'] != parent_pin or proof['new_wire_count'] != 1
            or len(proof['ledger_receipts']) != 1):
        raise ValueError('A settled live proposal for the selected parent is required')
    settled = proof['ledger_receipts'][0]
    if (settled['status'] != 'ok' or settled['wire_id'] != proof['wire_id']
            or settled['request_sha256'] != proof['request_sha256']):
        raise ValueError('Descendant proposal has an incomplete provider receipt')
    from scripts.rsi_host_tools.f5_budget_policy import bound_run_ledger

    helpers = Path(__file__).resolve().with_name('rsi_host_tools')
    ledger = bound_run_ledger(root)
    with closing(sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True)) as conn:
        stored = conn.execute('SELECT payload,digest FROM receipts WHERE wire_id=?',
                              (proof['wire_id'],)).fetchone()
    if stored is None or json.loads(stored[0]) != settled or sha256(stored[0].encode('utf-8')).hexdigest() != stored[1]:
        raise ValueError('Descendant proposal is not settled in the cumulative ledger')
    private = proof['private_response']
    response_path = inside(root, private['absolute_path'])
    if (private['sha256'] != proof['response_sha256'] or file_hash(response_path) != private['sha256']
            or not response_path.is_relative_to(proposal)):
        raise ValueError('Descendant proposer response provenance changed')
    sys.path.insert(1, str(helpers))
    try:
        from f5_descendant_proposer import validate_active_descendant_response
        candidate = validate_active_descendant_response(parent_path, parent_pin, response_path.read_bytes(),
            request_sha256=proof['request_sha256'], response_schema_sha256=proof['response_schema_sha256'],
            raw_response_sha256=proof['response_sha256'], wire_id=proof['wire_id'])
    finally:
        sys.path.remove(str(helpers))
    artifact = inside(root, proposal / 'child-candidate.json')
    if read(artifact) != candidate:
        raise ValueError('Child artifact differs from the verified proposal')
    return candidate, artifact


def guard_plan(root, child_id, plan):
    experiment = experiment_id(child_id)
    stage = root / FOLDER / child_id
    scope_path = stage / 'scope.json'
    scope = read(scope_path)
    pin = file_hash(scope_path)
    direction, qids = scope['direction'], scope['qids']
    if (scope['schema'] != SCHEMA or scope['candidate']['candidate_id'] != child_id
            or experiment != scope['experiment_id'] or direction != CHILD.fullmatch(child_id)[1]
            or scope['candidate_source_sha256'] != SOURCE_SHA or scope['retrieval_deadline_seconds'] != 50
            or scope['manifest_sha256'] != read(root / 'local-config.json')['panel_sha256']
            or len(qids) != 20 or len(set(qids)) != 20 or set(qids) != set(scope['parent_cases'])
            or plan['mode'] != 'LOCAL_LIVE_F5' or len(plan['cases']) != 20):
        raise ValueError('Invalid frozen descendant case scope')
    expected = [{'identity': {'experiment_id': experiment, 'round_id': 'r1',
                              'candidate_id': child_id, 'stage': 'descendant-dev20', 'qid': qid, 'repeat_id': '1'},
                 'qa': {'arm': direction, 'ordinal': scope['parent_cases'][qid]['ordinal'],
                        'active_descendant_scope_sha256': pin, 'active_descendant_id': child_id},
                 'judge': scope['parent_cases'][qid]['judge']} for qid in qids]
    if plan['cases'] != expected:
        raise ValueError('Descendant jobs differ from the same-question parent scope')
    return scope


def prepare(root, parent_path, parent_pin, proposal):
    parent = load_verified_active_parent(parent_path, parent_pin)
    if not parent_path.is_relative_to(root) or not proposal.is_relative_to(root):
        raise ValueError('Parent and proposal must belong to this native run')
    child, artifact = confirmed_proposal(root, parent_path, parent_pin, proposal)
    child_id = child['candidate_id']
    stage = root / FOLDER / child_id
    identity = experiment_id(child_id)
    cases = parent_panel(root, parent)
    config = read(root / 'local-config.json')
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Frozen native configuration changed')
    scope = {'schema': SCHEMA, 'experiment_id': identity, 'direction': parent['direction'],
             'candidate': {'artifact_path': str(artifact), 'sha256': file_hash(artifact), 'candidate_id': child_id},
             'parent': {'artifact_path': str(parent_path), 'sha256': parent_pin, 'candidate_id': parent['candidate_id']},
             'qids': list(cases), 'parent_cases': cases, 'candidate_source_sha256': SOURCE_SHA,
             'retrieval_deadline_seconds': 50, 'manifest_sha256': config['panel_sha256']}
    stage.mkdir(parents=True, exist_ok=False)
    scope_path = stage / 'scope.json'
    write(scope_path, scope)
    scope_pin = file_hash(scope_path)
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': [
        {'identity': {'experiment_id': identity, 'round_id': 'r1', 'candidate_id': child_id,
                      'stage': 'descendant-dev20', 'qid': qid, 'repeat_id': '1'},
         'qa': {'arm': parent['direction'], 'ordinal': data['ordinal'],
                'active_descendant_scope_sha256': scope_pin, 'active_descendant_id': child_id}, 'judge': data['judge']}
        for qid, data in cases.items()]}
    guard_plan(root, child_id, plan)
    write(stage / 'plan.json', plan)
    (stage / 'plan.sha256').write_text(digest(plan), encoding='ascii')
    return {'status': 'PREPARED_NO_SEND', 'candidate_id': child_id, 'direct_parent_id': parent['candidate_id'],
            'plan_sha256': digest(plan), 'reused_parent_cases': 20, 'new_qa_cases': 20,
            'max_initial_judge': 20, 'model_calls_added': 0}


def validate_execution_authorization(root, child_id, plan, approval, pin, judge_workers):
    guard_plan(root, child_id, plan)
    expected = {'schema': 'F5_LOCAL_ACTIVE_DESCENDANT_APPROVAL_V1', 'approved': True,
                'candidate_id': child_id, 'plan_sha256': digest(plan), 'max_new_qa_cases': 20,
                'max_initial_judge': 20, 'max_qa_concurrency': 2, 'max_judge_concurrency': judge_workers,
                'confirmed_timeout_retries': 2}
    if canonical(pinned_json(approval, pin)) != canonical(expected):
        raise ValueError('External authorization must bind the exact direct-parent comparison')


def report(root, child_id):
    experiment_id(child_id)
    stage = root / FOLDER / child_id
    plan = read(stage / 'plan.json')
    scope = guard_plan(root, child_id, plan)
    parent = load_verified_active_parent(Path(scope['parent']['artifact_path']), scope['parent']['sha256'])
    parent_cases = parent_panel(root, parent)
    if parent_cases != scope['parent_cases']:
        raise ValueError('Reused parent evidence no longer matches the evaluation scope')
    db = root / 'events.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = settle_planned_stage(conn, plan, Jobs(db), {child_id}, set(scope['qids']),
                                    file_hash(stage / 'scope.json'))
    results = [paired_row(qid, parent_cases[qid]['measurement'], rows[child_id, qid][0]) for qid in scope['qids']]
    gate = adjudicate_pairs(phase=20, rows=results, objective=initial_objectives()[scope['direction']])
    assessment = {'schema': 'F5_LOCAL_ACTIVE_DESCENDANT_RESULT_V1', 'scope_sha256': file_hash(stage / 'scope.json'),
                  'candidate_id': child_id, 'direct_parent_id': parent['candidate_id'],
                  'selection_sha256': parent['selection_sha256'], 'gate': gate, 'rows': results,
                  'measurements': [{'qid': qid, 'parent': parent_cases[qid]['measurement'],
                                    'candidate': rows[child_id, qid][0]} for qid in scope['qids']],
                  'development_parent_admitted': False, 'model_calls_added': 0}
    output = stage / 'assessment.json'
    if output.exists():
        if read(output) != assessment:
            raise ValueError('Existing descendant report no longer matches native evidence')
    else:
        write(output, assessment)
    return assessment


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    commands = parser.add_subparsers(dest='action', required=True)
    draft = commands.add_parser('prepare')
    draft.add_argument('--parent', required=True, type=Path)
    draft.add_argument('--parent-sha256', required=True)
    draft.add_argument('--proposal', required=True, type=Path)
    recorded = commands.add_parser('record-codex-proposal')
    recorded.add_argument('--parent', required=True, type=Path)
    recorded.add_argument('--parent-sha256', required=True)
    recorded.add_argument('--response', required=True, type=Path)
    recorded.add_argument('--response-sha256', required=True)
    recorded.add_argument('--output', required=True, type=Path)
    assessed = commands.add_parser('report')
    assessed.add_argument('--candidate-id', required=True)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    if args.action == 'prepare':
        result = prepare(root, inside(root, args.parent), args.parent_sha256, args.proposal.resolve(strict=True))
    elif args.action == 'record-codex-proposal':
        result = record_codex_proposal(root, args.parent, args.parent_sha256,
            args.response, args.response_sha256, args.output)
    else:
        experiment_id(args.candidate_id)
        result = report(root, args.candidate_id)
    print(json.dumps(result, ensure_ascii=False))
