from hashlib import sha256

import pytest

from rsik.events import canonical, digest
from scripts.report_rsi_prompt_parameter import SOURCE_SHA, native_measurement, paired_row


@pytest.fixture
def scored_pair(tmp_path):
    answer, qid, arm = 'A grounded answer.', 'q1', 'PROMPT'
    qa_raw = {
        'source': {'source_manifest_sha256': SOURCE_SHA},
        'case_id': qid, 'arm_id': arm, 'config_sha256': 'a' * 64,
        'effective_retrieval_deadline_seconds': 50, 'status': 'RETURNED',
        'evidence_mode': 'LIVE_METERED', 'validation_errors': [],
        'events': [{'event': 'answer_chunk', 'data': {'content': answer}}],
        'end_to_end_seconds': 1.5,
    }
    path = tmp_path / 'case.json'
    path.write_bytes(canonical(qa_raw))
    qa_sha, answer_sha = digest(qa_raw), digest(answer)
    qa = {'status': 'DONE', 'result': {'receipt': qa_raw, 'receipt_path': str(path),
          'receipt_sha256': qa_sha, 'answer': answer, 'answer_sha256': answer_sha}}
    pins = {'gold_sha256': 'b' * 64, 'rubric_sha256': 'c' * 64, 'judge_prompt_sha256': 'd' * 64}
    verdict = 'CORE_ONLY'
    score = {'qid': qid, 'qa_receipt_sha256': qa_sha, 'answer_sha256': sha256(answer.encode()).hexdigest(),
             'arm_id': arm, 'config_sha256': qa_raw['config_sha256'], 'input': {'rubric_sha256': 'c' * 64},
             'schema': 'F5_LOCAL_NATIVE_JUDGE_V1', 'status': 'SCORED', 'execution_status': 'EXECUTED',
             'verdict': {'answer_grade': verdict}}
    judge = {'status': 'DONE', 'job_id': 'grade-1', 'result': {
        'receipt': score, 'receipt_sha256': digest(score), 'verdict': verdict,
        'binding': {'answer_sha256': answer_sha, **pins},
    }}
    return qa, judge, {'qid': qid, 'arm': arm, 'judge_payload': pins}


def test_paired_score_reuses_the_bound_retained_grade(scored_pair):
    qa, judge, kwargs = scored_pair
    result = native_measurement(qa, judge, **kwargs)
    assert result['judge_receipt_sha256'] == judge['result']['receipt_sha256']
    assert paired_row('q1', {'grade': 'INCORRECT'}, result)['candidate_grade'] == 'CORE_ONLY'
    assert result['metrics']['end_to_end_seconds'] == 1.5


@pytest.mark.parametrize('tampering', ['receipt_hash', 'answer', 'config', 'rubric', 'verdict'])
def test_detached_score_cannot_enter_pair_gate(scored_pair, tampering):
    qa, judge, kwargs = scored_pair
    result = judge['result']
    if tampering == 'receipt_hash':
        result['receipt_sha256'] = '0' * 64
    elif tampering == 'verdict':
        result['verdict'] = 'COMPLETE_CORRECT'
    else:
        field = {'answer': 'answer_sha256', 'config': 'config_sha256', 'rubric': 'rubric_sha256'}[tampering]
        target = result['receipt']['input'] if tampering == 'rubric' else result['receipt']
        target[field] = '0' * 64
        result['receipt_sha256'] = digest(result['receipt'])
    with pytest.raises(ValueError, match='frozen answer and rubric|retained provider result'):
        native_measurement(qa, judge, **kwargs)


def test_settled_evidence_unknown_keeps_latency_without_a_score(scored_pair):
    qa, judge, kwargs = scored_pair
    result = judge['result']
    result['receipt'].update(status='EVIDENCE_UNKNOWN', verdict={'answer_grade': None})
    result.update(verdict='UNKNOWN', receipt_sha256=digest(result['receipt']))
    entry = native_measurement(qa, judge, **kwargs)
    assert entry['grade'] is None
    assert entry['metrics']['end_to_end_seconds'] == 1.5


@pytest.fixture
def codex_pair(scored_pair, tmp_path):
    qa, judge, kwargs = scored_pair
    qa.update(job_id='qa-1', payload={'live_plan_sha256': 'e' * 64,
              'qa': {'followup_siblings_scope_sha256': 'f' * 64,
                     'followup_expansion_scope_sha256': '1' * 64}})
    judge['payload'] = {'qa_job_id': 'qa-1', 'live_plan_sha256': 'e' * 64}
    result = judge['result']
    request = {'schema': 'F5_LOCAL_CODEX_JUDGE_V1', 'evidence_mode': 'CODEX_LOCAL_JUDGE',
               'job_id': judge['job_id'], 'identity': {'qid': kwargs['qid']},
               'qa_job_id': qa['job_id'], 'binding': result['binding'],
               'plan_sha256': 'e' * 64, 'scope_sha256': '1' * 64,
               **{key: result['receipt'][key] for key in
                  ('qa_receipt_sha256', 'arm_id', 'config_sha256', 'answer_sha256')}}
    request_wrapper = {'request': request, 'request_sha256': digest(request)}
    response = {'schema': 'F5_LOCAL_CODEX_JUDGE_V1', 'job_id': judge['job_id'],
                'request_sha256': digest(request),
                'result': {'verdict': result['verdict'], 'reason': 'The core is grounded.'}}
    for name, artifact in [('request', request_wrapper), ('response', response)]:
        path = tmp_path / f'{name}.json'
        path.write_bytes(canonical(artifact))
        result[f'{name}_path'] = str(path)
    result['receipt'].update(
        schema='F5_LOCAL_CODEX_JUDGE_V1', evidence_mode='CODEX_LOCAL_JUDGE',
        execution_status='CODEX_LOCAL', qa_job_id=qa['job_id'],
        plan_sha256='e' * 64, scope_sha256='1' * 64,
        request_sha256=digest(request), response_sha256=digest(response),
        input=kwargs['judge_payload'].copy(),
        verdict={'answer_grade': result['verdict'], 'reason': response['result']['reason']})
    result.update(evidence_mode='CODEX_LOCAL_JUDGE', usage=None,
                  reason=response['result']['reason'], receipt_sha256=digest(result['receipt']))
    return qa, judge, kwargs


def test_codex_score_has_explicit_separate_provenance(codex_pair):
    qa, judge, kwargs = codex_pair
    measurement = native_measurement(qa, judge, **kwargs)
    assert measurement['grade'] == 'CORE_ONLY'
    assert measurement['evaluation_provenance'] == 'CODEX_LOCAL_JUDGE'
    assert measurement['metrics']['end_to_end_seconds'] == 1.5


def test_codex_prompt_pilot_binds_the_retained_scope(codex_pair):
    qa, judge, kwargs = codex_pair
    qa['payload']['qa'] = {'prompt_pilot_scope_sha256': '1' * 64}
    measurement = native_measurement(qa, judge, **kwargs)
    assert measurement['grade'] == 'CORE_ONLY'
    assert measurement['evaluation_provenance'] == 'CODEX_LOCAL_JUDGE'
    qa['payload']['qa']['prompt_pilot_scope_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='authorized QA'):
        native_measurement(qa, judge, **kwargs)
    qa['payload']['qa']['prompt_pilot_scope_sha256'] = '1' * 64
    qa['payload']['qa']['followup_expansion_scope_sha256'] = '1' * 64
    with pytest.raises(ValueError, match='mixed QA scopes'):
        native_measurement(qa, judge, **kwargs)


def test_paid_score_keeps_frozen_assessment_projection(scored_pair):
    qa, judge, kwargs = scored_pair
    measurement = native_measurement(qa, judge, **kwargs)
    assert measurement['grade'] == 'CORE_ONLY'
    assert 'evaluation_provenance' not in measurement


@pytest.mark.parametrize('verdict', ['UNKNOWN', 'INCOMPLETE'])
def test_codex_unresolved_score_stays_ungraded(codex_pair, verdict):
    from pathlib import Path
    import json
    qa, judge, kwargs = codex_pair
    result = judge['result']
    path = Path(result['response_path'])
    response = json.loads(path.read_bytes())
    response['result']['verdict'] = verdict
    path.write_bytes(canonical(response))
    result['receipt'].update(status='EVIDENCE_UNKNOWN', response_sha256=digest(response),
                             verdict={'answer_grade': verdict, 'reason': result['reason']})
    result.update(verdict=verdict, receipt_sha256=digest(result['receipt']))
    measurement = native_measurement(qa, judge, **kwargs)
    assert measurement['grade'] is None
    assert measurement['evaluation_provenance'] == 'CODEX_LOCAL_JUDGE'


def test_codex_binds_available_configuration_fingerprint(codex_pair):
    from pathlib import Path
    import json
    qa, judge, kwargs = codex_pair
    raw = qa['result']['receipt']
    raw.pop('config_sha256')
    raw['configuration_fingerprint'] = '2' * 64
    Path(qa['result']['receipt_path']).write_bytes(canonical(raw))
    qa['result']['receipt_sha256'] = digest(raw)
    result = judge['result']
    result['receipt'].update(config_sha256=None, configuration_fingerprint='2' * 64,
                             qa_receipt_sha256=digest(raw))
    request_path, response_path = Path(result['request_path']), Path(result['response_path'])
    wrapper = json.loads(request_path.read_bytes())
    wrapper['request'].update(config_sha256=None, configuration_fingerprint='2' * 64,
                              qa_receipt_sha256=digest(raw))
    wrapper['request_sha256'] = digest(wrapper['request'])
    request_path.write_bytes(canonical(wrapper))
    response = json.loads(response_path.read_bytes())
    response['request_sha256'] = wrapper['request_sha256']
    response_path.write_bytes(canonical(response))
    result['receipt'].update(request_sha256=wrapper['request_sha256'], response_sha256=digest(response))
    result['receipt_sha256'] = digest(result['receipt'])
    assert native_measurement(qa, judge, **kwargs)['grade'] == 'CORE_ONLY'
    result['receipt']['configuration_fingerprint'] = '3' * 64
    result['receipt_sha256'] = digest(result['receipt'])
    with pytest.raises(ValueError):
        native_measurement(qa, judge, **kwargs)


@pytest.mark.parametrize('field,value', [
    ('schema', 'F5_LOCAL_NATIVE_JUDGE_V1'), ('schema', 'FORGED'),
    ('evidence_mode', 'LIVE_METERED'), ('execution_status', 'EXECUTED'),
    ('status', 'EVIDENCE_UNKNOWN'), ('qid', 'other-q'), ('arm_id', 'BASELINE'),
    ('qa_job_id', 'qa-2'), ('qa_receipt_sha256', '0' * 64),
    ('answer_sha256', '0' * 64), ('config_sha256', '0' * 64),
    ('plan_sha256', '0' * 64), ('scope_sha256', 'f' * 64),
    ('request_sha256', 'invalid'), ('response_sha256', '0' * 64),
])
def test_codex_receipt_tampering_is_rejected(codex_pair, field, value):
    qa, judge, kwargs = codex_pair
    judge['result']['receipt'][field] = value
    judge['result']['receipt_sha256'] = digest(judge['result']['receipt'])
    with pytest.raises(ValueError):
        native_measurement(qa, judge, **kwargs)


@pytest.mark.parametrize('pin', ['gold_sha256', 'rubric_sha256', 'judge_prompt_sha256'])
def test_codex_requires_all_frozen_input_pins(codex_pair, pin):
    qa, judge, kwargs = codex_pair
    judge['result']['receipt']['input'][pin] = '0' * 64
    judge['result']['receipt_sha256'] = digest(judge['result']['receipt'])
    with pytest.raises(ValueError):
        native_measurement(qa, judge, **kwargs)


@pytest.mark.parametrize('tampering', ['usage', 'result_mode', 'result_reason', 'judge_parent',
                                     'request_artifact', 'response_artifact', 'missing_plan'])
def test_codex_result_and_artifacts_cannot_be_detached(codex_pair, tampering):
    qa, judge, kwargs = codex_pair
    result = judge['result']
    if tampering == 'usage':
        result['usage'] = {'total_tokens': 1}
    elif tampering == 'result_mode':
        result['evidence_mode'] = 'LIVE_METERED'
    elif tampering == 'result_reason':
        result['reason'] = 'A different reason.'
    elif tampering == 'judge_parent':
        judge['payload']['qa_job_id'] = 'qa-2'
    elif tampering == 'missing_plan':
        del qa['payload']['live_plan_sha256']
    else:
        from pathlib import Path
        Path(result[tampering.replace('_artifact', '_path')]).write_bytes(canonical({}))
    with pytest.raises(ValueError):
        native_measurement(qa, judge, **kwargs)
