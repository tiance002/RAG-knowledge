"""Read a settled follow-up cohort and apply the existing DEV20 gates."""

from hashlib import sha256
import json
import re
from math import isfinite
from pathlib import Path
import sys

from rsik.events import digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.scheduling_jobs import Jobs
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write
from scripts.prepare_rsi_prompt_parameter import FOLLOWUP_EXPERIMENT, SIBLINGS_EXPERIMENT


GRADES = {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'}


def codex_judge_provenance(qa, judge, evidence, judge_payload):
    """Verify local grading independently of the paid provider receipt format."""
    result = judge['result']
    qa_payload = qa.get('payload', {})
    settings = qa_payload.get('qa', {})
    scope_keys = ('prompt_pilot_scope_sha256', 'active_descendant_scope_sha256',
                  'followup_expansion_scope_sha256',
                  'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256',
                  'latency_dev20_scope_sha256', 'expansion_scope_sha256')
    scope = next((settings[key] for key in scope_keys if settings.get(key)), None)
    if settings.get('prompt_pilot_scope_sha256') and any(settings.get(key) for key in scope_keys[1:]):
        raise ValueError('Prompt pilot Codex Judge receipt contains mixed QA scopes')
    verdict = evidence.get('verdict')
    hashes = ('qa_receipt_sha256', 'answer_sha256', 'plan_sha256',
              'scope_sha256', 'request_sha256', 'response_sha256')
    if (evidence.get('evidence_mode') != 'CODEX_LOCAL_JUDGE'
            or result.get('evidence_mode') != 'CODEX_LOCAL_JUDGE'
            or 'usage' not in result or result['usage'] is not None
            or evidence.get('usage') is not None
            or evidence.get('status') != (
                'SCORED' if result.get('verdict') in GRADES else 'EVIDENCE_UNKNOWN')
            or evidence.get('execution_status') != 'CODEX_LOCAL'
            or evidence.get('configuration_fingerprint') != qa['result']['receipt'].get('configuration_fingerprint')
            or any(value is not None and (not isinstance(value, str)
                   or re.fullmatch('[0-9a-f]{64}', value) is None)
                   for value in (evidence.get('config_sha256'), evidence.get('configuration_fingerprint')))
            or not qa.get('job_id') or evidence.get('qa_job_id') != qa['job_id']
            or not qa_payload.get('live_plan_sha256')
            or evidence.get('plan_sha256') != qa_payload['live_plan_sha256']
            or not scope or evidence.get('scope_sha256') != scope
            or any(not isinstance(evidence.get(key), str)
                   or re.fullmatch('[0-9a-f]{64}', evidence[key]) is None for key in hashes)
            or evidence.get('input') != {key: judge_payload[key] for key in
                                       ('gold_sha256', 'rubric_sha256', 'judge_prompt_sha256')}
            or any(not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None
                   for value in evidence.get('input', {}).values())
            or not isinstance(verdict, dict) or set(verdict) != {'answer_grade', 'reason'}
            or verdict.get('answer_grade') not in GRADES | {'UNKNOWN', 'INCOMPLETE'}
            or result.get('verdict') != verdict['answer_grade']
            or not isinstance(verdict.get('reason'), str) or not verdict['reason'].strip()
            or result.get('reason') != verdict['reason']):
        raise ValueError('Codex Judge result does not bind the authorized QA and frozen inputs')
    payload = judge.get('payload', {})
    if (('qa_job_id' in payload and payload['qa_job_id'] != qa['job_id'])
            or ('live_plan_sha256' in payload
                and payload['live_plan_sha256'] != evidence['plan_sha256'])):
        raise ValueError('Codex Judge job belongs to another QA or plan')
    for kind in ('request', 'response'):
        artifact = result.get(kind)
        if f'{kind}_path' in result:
            retained = read(Path(result[f'{kind}_path']))
            if artifact is not None and artifact != retained:
                raise ValueError('Codex Judge artifact changed')
            artifact = retained
        if artifact is None:
            raise ValueError('Codex Judge artifact missing')
        if kind == 'request':
            if (not isinstance(artifact, dict)
                    or artifact.get('request_sha256') != evidence['request_sha256']
                    or digest(artifact.get('request')) != evidence['request_sha256']):
                raise ValueError('Codex Judge artifact hash changed')
            request = artifact['request']
            bindings = ('qa_job_id', 'qa_receipt_sha256', 'arm_id', 'config_sha256',
                        'configuration_fingerprint', 'plan_sha256', 'scope_sha256', 'answer_sha256')
            if (request.get('schema') != 'F5_LOCAL_CODEX_JUDGE_V1'
                    or request.get('evidence_mode') != 'CODEX_LOCAL_JUDGE'
                    or request.get('job_id') != judge['job_id']
                    or request.get('identity', {}).get('qid') != evidence['qid']
                    or request.get('binding') != result['binding']
                    or any(request.get(key) != evidence.get(key) for key in bindings)):
                raise ValueError('Codex Judge request belongs to another QA or plan')
        elif (digest(artifact) != evidence['response_sha256']
              or artifact.get('schema') != 'F5_LOCAL_CODEX_JUDGE_V1'
              or artifact.get('job_id') != judge['job_id']
              or artifact.get('request_sha256') != evidence['request_sha256']
              or artifact.get('result') != {'verdict': verdict['answer_grade'], 'reason': verdict['reason']}):
            raise ValueError('Codex Judge response differs from the retained verdict')
    return 'CODEX_LOCAL_JUDGE'


def read(path):
    return json.loads(path.read_bytes())


def paired_row(qid, baseline, candidate):
    return {'qid': qid, 'strata': [], 'parent_grade': baseline.get('grade'),
            'candidate_grade': candidate.get('grade'), 'parent_metrics': baseline.get('metrics', {}),
            'candidate_metrics': candidate.get('metrics', {})}


def timing(value):
    return {'end_to_end_seconds': value} if type(value) in (int, float) and isfinite(value) and value >= 0 else {}


def native_measurement(qa, judge, *, qid, arm, judge_payload):
    if qa['status'] != 'DONE':
        return {'status': qa['status']}
    result = qa['result']
    path = Path(result['receipt_path'])
    raw = read(path)
    answer = ''.join(event['data']['content'] for event in raw['events']
                     if event.get('event') == 'answer_chunk')
    if (file_hash(path) != result['receipt_sha256'] or raw != result['receipt']
            or raw['source']['source_manifest_sha256'] != SOURCE_SHA or raw['case_id'] != qid
            or raw['arm_id'] != arm or raw['effective_retrieval_deadline_seconds'] != 50
            or raw.get('status') != 'RETURNED' or raw.get('evidence_mode') != 'LIVE_METERED'
            or raw.get('validation_errors') != [] or not answer.strip()
            or answer != result['answer'] or digest(answer) != result['answer_sha256']):
        raise ValueError('Native QA receipt differs from the exact sibling cohort')
    grade = None
    judge_sha = None
    provenance = None
    if judge and judge['status'] == 'DONE':
        result_grade = judge['result']
        evidence = result_grade['receipt']
        judge_sha = digest(evidence)
        announced = result_grade['verdict']
        codex = evidence.get('schema') == 'F5_LOCAL_CODEX_JUDGE_V1'
        if (result_grade['binding'] != {'answer_sha256': result['answer_sha256'], **judge_payload}
                or judge_sha != result_grade.get('receipt_sha256')
                or evidence.get('schema') not in {'F5_LOCAL_NATIVE_JUDGE_V1', 'F5_LOCAL_CODEX_JUDGE_V1'}
                or evidence['qid'] != qid or evidence['qa_receipt_sha256'] != result['receipt_sha256']
                or evidence.get('answer_sha256') != sha256(answer.encode('utf-8')).hexdigest()
                or evidence.get('arm_id') != arm
                or evidence.get('config_sha256') != raw.get('config_sha256')
                or evidence.get('input', {}).get('rubric_sha256') != judge_payload['rubric_sha256']):
            raise ValueError('Native Judge result does not bind the frozen answer and rubric')
        if codex:
            provenance = codex_judge_provenance(qa, judge, evidence, judge_payload)
        elif result_grade.get('evidence_mode') == 'CODEX_LOCAL_JUDGE' or evidence.get('evidence_mode') == 'CODEX_LOCAL_JUDGE':
            raise ValueError('Codex Judge evidence cannot claim the paid native schema')
        else:
            provenance = 'PAID_NATIVE_JUDGE'
        embedded = (evidence.get('verdict') or {}).get('answer_grade')
        if announced in GRADES:
            if (evidence.get('status') != 'SCORED'
                    or evidence.get('execution_status') != ('CODEX_LOCAL' if codex else 'EXECUTED')
                    or embedded != announced):
                raise ValueError('Native Judge grade differs from the retained provider result')
            grade = announced
        elif embedded in GRADES:
            raise ValueError('Native Judge dropped a usable retained grade')
    measurement = {'grade': grade, 'metrics': timing(raw.get('end_to_end_seconds')),
            'qa_receipt_sha256': result['receipt_sha256'], 'qa_path': str(path),
            'judge_job_id': judge['job_id'] if judge else None, 'judge_receipt_sha256': judge_sha}
    if provenance == 'CODEX_LOCAL_JUDGE':
        measurement['evaluation_provenance'] = provenance
    return measurement


def native_cohort(jobs, directory, experiment, scope):
    plan = read(directory / 'plan.json')
    if digest(plan) != (directory / 'plan.sha256').read_text().strip():
        raise ValueError('Native plan digest changed')
    saved = jobs.list(experiment)
    if not saved or any(job['status'] in {'READY', 'RUNNING'} for job in saved):
        raise ValueError('Wait for native QA and Judge tasks to settle')
    lookup = {(job['kind'], digest(job['identity'])): job for job in saved}
    scope_key = ('followup_baseline_scope_sha256' if experiment == FOLLOWUP_EXPERIMENT
                 else 'followup_siblings_scope_sha256')
    scope_pin = file_hash(directory / 'scope.json')
    output = {}
    for entry in plan['cases']:
        identity = entry['identity']
        qid = identity['qid']
        arm = entry['qa']['arm']
        key = digest(identity)
        qa = lookup['qa', key]
        judge = lookup.get(('judge', key))
        if (qid not in scope['qids'] or qa['payload']['qa'] != entry['qa']
                or entry['qa'].get(scope_key) != scope_pin
                or qa['payload']['judge'] != entry['judge']):
            raise ValueError('Native job and paired scope differ')
        actual_arm = identity['candidate_id'] if arm in {'PROMPT', 'PARAMETER'} else 'BASELINE'
        output.setdefault(arm, {})[qid] = native_measurement(qa, judge, qid=qid,
                                          arm=actual_arm, judge_payload=entry['judge'])
    return output


def initial_assessment(root):
    directory = root / 'stage1-prompt-parameter-next'
    readiness_path = directory / 'readiness-r2.json'
    readiness = read(readiness_path)
    recovery_path = root / 'latency-dev20/judge-recovery-overlay.json'
    recovery = read(recovery_path)
    report_path = Path(recovery['original_report'])
    if (file_hash(recovery_path) != readiness['judge_recovery_sha256']
            or file_hash(report_path) != recovery['original_report_sha256']):
        raise ValueError('Reused QA or supplemental grade evidence changed')
    history = {row['qid']: row for row in read(report_path)['live']['cases']}
    repairs = {row['qid']: row for row in recovery['outcomes']}
    old = {}
    for row in readiness['reuse_candidates']:
        qid = row['qid']
        case = history[qid]
        grade = recovery['grade_by_qid'][qid]
        if (row['grade'] != grade or grade not in GRADES or case['qa_receipt_sha256'] != row['qa_receipt_sha256']
                or file_hash(Path(case['qa_source'])) != row['qa_receipt_sha256']):
            raise ValueError('One reused baseline measurement no longer matches')
        if qid in repairs and file_hash(Path(repairs[qid]['result'])) != row['independent_regrade_sha256']:
            raise ValueError('Supplemental score evidence changed')
        old[qid] = {'grade': grade, 'metrics': timing(case['metrics']['end_to_end_seconds']),
                    'qa_receipt_sha256': row['qa_receipt_sha256'], 'qa_path': case['qa_source']}

    jobs = Jobs(root / 'events.sqlite')
    filled = directory / 'baseline-fill'
    old.update(native_cohort(jobs, filled, FOLLOWUP_EXPERIMENT, read(filled / 'scope.json'))['BASELINE'])
    siblings = directory / 'siblings'
    scope = read(siblings / 'scope.json')
    if scope['readiness_sha256'] != file_hash(readiness_path) or set(old) != set(scope['qids']):
        raise ValueError('Baseline and sibling populations differ')
    new = native_cohort(jobs, siblings, SIBLINGS_EXPERIMENT, scope)
    decisions = {}
    for direction in ('PROMPT', 'PARAMETER'):
        if set(new[direction]) != set(scope['qids']):
            raise ValueError('One sibling is missing planned cohort rows')
        rows = [paired_row(qid, old[qid], new[direction][qid]) for qid in scope['qids']]
        decisions[direction] = {'gate': adjudicate_pairs(phase=20, rows=rows,
                                       objective=scope['objectives'][direction]), 'rows': rows}
    return {'schema': 'F5_LOCAL_FOLLOWUP_SCREEN_V1', 'scope_sha256': file_hash(siblings / 'scope.json'),
            'decisions': decisions, 'baseline': old, 'candidates': new,
            'development_parent_admitted': False, 'model_calls': 0}


def report_initial(root):
    output = root / 'stage1-prompt-parameter-next/siblings/initial-assessment.json'
    write(output, initial_assessment(root))
    return output


if __name__ == '__main__':
    print(report_initial(Path(sys.argv[1]).resolve(strict=True)))
