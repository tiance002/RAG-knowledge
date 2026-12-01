"""Synthetic offline attempt reconciliation fixtures; never open a live run."""
from hashlib import sha256
import json
import sqlite3

import pytest

from rsik.events import digest
from scripts.reconcile_rsi_prompt_pilot_attempts import audit


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def evidence(tmp_path):
    run, stage = tmp_path, tmp_path / 'stage'
    candidate = 'F5-PROMPT-abcdef123456'
    scope = {'candidate': {'candidate_id': candidate}, 'experiment_id': 'pilot', 'qids': ['qst_0074']}
    write(stage / 'scope.json', scope)
    pin = sha256((stage / 'scope.json').read_bytes()).hexdigest()
    identity = {'experiment_id': 'pilot', 'round_id': 'r1', 'candidate_id': candidate,
                'stage': 'prompt-pilot-dev20', 'qid': 'qst_0074', 'repeat_id': '1'}
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': [{'identity': identity, 'judge': {}, 'qa': {
        'arm': 'PROMPT', 'prompt_pilot_id': candidate, 'prompt_pilot_scope_sha256': pin}}]}
    write(stage / 'plan.json', plan)
    (stage / 'plan.sha256').write_text(digest(plan))
    write(stage / 'assessment.json', {'candidate_id': candidate, 'scope_sha256': pin,
        'plan_sha256': digest(plan), 'gate': {'decision': 'STOP'}, 'rows': [
            {'qid': 'qst_0074', 'parent_grade': 'COMPLETE_CORRECT', 'candidate_grade': None}]})
    prefix = digest({'schema': 'rsi-scheduled-job/v1', 'kind': 'qa', 'identity': identity})[:16]
    attempt = prefix + '-a1'
    command = {'schema_version': 1, 'mode': 'LIVE_METERED', 'run_dir': str(run), 'arm_id': 'PROMPT',
        'qid': 'qst_0074', 'attempt_id': attempt, 'prompt_pilot_id': candidate,
        'prompt_pilot_scope_sha256': pin, 'timeout_seconds': 30}
    write(run / 'launcher' / attempt / 'command.json', command)
    directory = run / 'qa-attempts/PROMPT' / sha256(b'qst_0074').hexdigest()[:20] / attempt
    write(directory / 'command-received.json', command)
    write(directory / 'command.json', {**command, 'timeout_seconds': 50})
    events = [{'event': 'answer_chunk', 'data': {'content': 'recovered answer'}}, {'event': 'done', 'data': {}}]
    stream = ''.join('event: ' + e['event'] + '\ndata: ' + json.dumps(e['data']) + '\n\n' for e in events).encode()
    (directory / 'raw.sse').write_bytes(stream)
    (directory / 'answer.txt').write_text('recovered answer', encoding='utf-8')
    calls = []
    for number, status, usage in [(1, 503, None), (2, 200, {'input_tokens': 17, 'output_tokens': 9})]:
        wire = 'wire-' + str(number)
        receipt = {'wire_id': wire, 'model': 'generation', 'request_sha256': str(number) * 64,
            'status': 'unknown' if usage is None else 'ok', 'usage': usage,
            'budget': 'glm', 'input_bound': 100, 'output_bound': 100}
        calls.append({'wire_id': wire, 'receipt': receipt, 'model': receipt['model'],
            'request_sha256': receipt['request_sha256'], 'send_started': True,
            'provider_phase': 'generation', 'http_status': status})
    raw = {'qid': 'qst_0074', 'case_id': 'qst_0074', 'local_arm': 'PROMPT', 'arm_id': candidate,
        'attempt_id': attempt, 'status': 'RETURNED', 'events': events,
        'sse_sha256': sha256(stream).hexdigest(), 'unknown_wire_ids': ['wire-1'],
        'observations': {'attempt_id': attempt, 'phase': 'application', 'provider': calls}}
    write(directory / 'receipt.json', raw)
    with sqlite3.connect(run / 'f5-billing-receipts.sqlite3') as cx:
        cx.execute('CREATE TABLE receipts(wire_id PRIMARY KEY,payload)')
        cx.executemany('INSERT INTO receipts VALUES (?,?)', [(c['wire_id'], json.dumps(c['receipt'])) for c in calls])
    return run, stage, directory, raw, command


def test_recovered_answer_keeps_official_ineligibility_and_known_partial_usage(evidence):
    run, stage, _, _, _ = evidence
    result = audit(run, stage)
    assert result['usage']['input_tokens'] == 17
    assert result['usage']['output_tokens'] == 9
    assert result['usage']['status'] == 'PARTIAL'
    assert result['usage']['unknown_usage_wires'] == 1
    attempt = result['attempts'][0]
    assert attempt['observed_answer_terminal'] is True
    assert attempt['formal_pair_eligible'] is False
    assert [call['http_status'] for call in attempt['generation_http_statuses']] == [503, 200]
    assert result['formal_gate'] == {'decision': 'STOP'}
    assessment = json.loads((stage / 'assessment.json').read_text())
    assessment['rows'][0]['candidate_grade'] = 'COMPLETE_CORRECT'
    write(stage / 'assessment.json', assessment)
    qualified = audit(run, stage)
    assert qualified['attempts'][0]['formal_pair_eligible'] is True
    assert qualified['usage'] == result['usage']


def test_duplicate_wire_is_counted_once_and_mismatched_ledger_rejected(evidence):
    run, stage, directory, raw, _ = evidence
    raw['observations']['provider'].append(raw['observations']['provider'][1])
    write(directory / 'receipt.json', raw)
    assert audit(run, stage)['usage']['input_tokens'] == 17
    raw['observations']['provider'][1]['receipt']['usage']['input_tokens'] = 18
    write(directory / 'receipt.json', raw)
    with pytest.raises(ValueError, match='ledger receipt mismatch'):
        audit(run, stage)


def test_entirely_unknown_is_not_zero_and_missing_attempt_is_reported(evidence):
    run, stage, directory, raw, command = evidence
    raw['observations']['provider'] = raw['observations']['provider'][:1]
    write(directory / 'receipt.json', raw)
    result = audit(run, stage)
    assert result['usage']['status'] == 'UNKNOWN'
    assert result['usage']['input_tokens'] is None
    second = {**command, 'attempt_id': command['attempt_id'].replace('-a1', '-a2')}
    write(run / 'launcher' / second['attempt_id'] / 'command.json', second)
    result = audit(run, stage)
    assert result['attempted_but_unobservable'] == 1
    assert result['attempt_count'] == 2


def test_identity_mismatch_fails_and_unrelated_attempt_is_excluded(evidence):
    run, stage, directory, raw, command = evidence
    write(run / 'launcher/unrelated-a1/command.json', {**command, 'prompt_pilot_scope_sha256': 'other'})
    assert audit(run, stage)['attempt_count'] == 1
    raw['observations']['provider'][1]['request_sha256'] = 'f' * 64
    write(directory / 'receipt.json', raw)
    with pytest.raises(ValueError, match='request identity mismatch'):
        audit(run, stage)


def test_empty_attempts_preserve_unknown_and_planned_cases(evidence, tmp_path):
    run, stage, _, _, _ = evidence
    empty = tmp_path / 'empty'
    empty_stage = empty / 'stage'
    for filename in ('scope.json', 'plan.json', 'assessment.json'):
        write(empty_stage / filename, json.loads((stage / filename).read_text()))
    (empty_stage / 'plan.sha256').write_text((stage / 'plan.sha256').read_text())
    with sqlite3.connect(empty / 'f5-billing-receipts.sqlite3') as cx:
        cx.execute('CREATE TABLE receipts(wire_id PRIMARY KEY,payload)')
    result = audit(empty, empty_stage)
    assert result['attempt_count'] == 0
    assert result['unattempted_qids'] == ['qst_0074']
    assert result['usage']['input_tokens'] is None


@pytest.mark.parametrize('fault', ['extra', 'range'])
def test_unplanned_scope_attempt_and_invalid_usage_bounds_fail(evidence, fault):
    run, stage, directory, raw, command = evidence
    if fault == 'extra':
        write(run / 'launcher/unplanned-a1/command.json', command)
        message = 'Unplanned attempt'
    else:
        raw['observations']['provider'][1]['receipt']['input_bound'] = 1
        write(directory / 'receipt.json', raw)
        with sqlite3.connect(run / 'f5-billing-receipts.sqlite3') as cx:
            cx.execute('UPDATE receipts SET payload=? WHERE wire_id=?', (
                json.dumps(raw['observations']['provider'][1]['receipt']), 'wire-2'))
        message = 'exceeds receipt bounds'
    with pytest.raises(ValueError, match=message):
        audit(run, stage)
