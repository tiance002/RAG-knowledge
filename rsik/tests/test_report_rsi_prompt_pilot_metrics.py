from copy import deepcopy

import pytest

from rsik.events import canonical, digest
from scripts import prepare_rsi_prompt_pilot_expansion as expansion
from scripts import report_rsi_prompt_pilot_metrics as metrics


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    root = tmp_path
    candidate = 'F5-PROMPT-0123456789ab'
    stage = root / metrics.pilot.FOLDER / candidate
    manifest = root / 'manifest.json'
    write(manifest, {'frozen': True})
    panel = metrics.file_hash(manifest)
    snapshot = 'b' * 64
    qids = ['q1', 'q2', 'q3', 'q4']
    scope = {'qids': qids, 'manifest_sha256': panel, 'prior_assessment_sha256': 'c' * 64,
             'baseline_cases': {qid: {'ordinal': index} for index, qid in enumerate(qids, 1)}}
    write(stage / 'scope.json', scope)
    write(stage / 'plan.json', {'cases': qids})
    write(root / 'local-config.json', {'panel_manifest': str(manifest), 'panel_sha256': panel})
    qrel = {'schema': 'F5_REBOUND_QREL_IDS_V1', 'panel_sha256': panel,
            'snapshot_ready_sha256': snapshot,
            'rows': [{'qid': qid, 'ordinal': index, 'qrel_defined': True,
                      'relevant_chunk_ids': ['evidence']} for index, qid in enumerate(qids, 1)]}
    qrel_path = root / 'qrels.json'
    write(qrel_path, qrel)
    write(root / metrics.SIBLING_METRICS, {'qrel_binding': {
        **{key: qrel[key] for key in ('schema', 'panel_sha256', 'snapshot_ready_sha256')},
        'path': str(qrel_path), 'sha256': metrics.file_hash(qrel_path)}})
    measurements = []
    for index, qid in enumerate(qids, 1):
        pair = {'qid': qid}
        for label, arm in (('parent', 'BASELINE'), ('candidate', candidate)):
            raw = {'case_id': qid, 'arm_id': arm, 'status': 'RETURNED', 'evidence_mode': 'LIVE_METERED',
                   'validation_errors': [], 'effective_retrieval_deadline_seconds': 50,
                   'source': {'source_manifest_sha256': metrics.SOURCE_SHA},
                   'snapshot_ready_sha256': snapshot,
                   'end_to_end_seconds': index * (10 if label == 'parent' else 1),
                   'observations': {'stage_timings': [
                       {'stage': 'retrieval', 'duration_ms': index * 100, 'status': 'RETURNED'},
                       {'stage': 'generation', 'duration_ms': index * 200, 'status': 'RETURNED'}],
                                    'retrieval': [{'returned_ids': ['evidence'],
                                                 'metrics': {'retrieval_deadline_seconds': 50}}]},
                   'events': [{'event': 'rag_result', 'data': {'citations': [{'chunk_id': 'evidence'}]}}]}
            if qid == 'q2' and label == 'candidate':
                raw['end_to_end_seconds'] = None
                raw['observations']['retrieval'] = []
            if qid == 'q1':
                raw['unknown_wire_ids'] = [f'{label}-unknown']
            else:
                wire = f'{label}-{qid}'
                raw['observations']['provider'] = [{'wire_id': wire, 'receipt': {
                    'wire_id': wire, 'usage': {'input_tokens': index, 'output_tokens': index + 1}}}]
            path = root / 'qa' / f'{label}-{qid}.json'
            write(path, raw)
            pair[label] = {'qa_path': str(path), 'qa_receipt_sha256': metrics.file_hash(path),
                           'grade': None if qid == 'q3' and label == 'candidate' else
                           'INCORRECT' if qid == 'q4' else 'COMPLETE_CORRECT',
                           'judge_receipt_sha256': None}
        measurements.append(pair)
    assessment = {'stage_settled': True, 'candidate_id': candidate,
                  'scope_sha256': metrics.file_hash(stage / 'scope.json'),
                  'plan_sha256': digest(metrics.read(stage / 'plan.json')),
                  'gate': {'unchanged': True}, 'measurements': measurements}
    write(stage / 'assessment.json', assessment)
    monkeypatch.setattr(metrics.pilot, 'report', lambda *args: deepcopy(assessment))
    return root, candidate, stage, assessment


def test_actual_matched_denominators_and_ungraded_retained(evidence):
    root, candidate, stage, assessment = evidence
    result = metrics.report(root, candidate)
    assert result['paired']['valid_grade_pairs'] == 3
    latency = result['paired']['all']['end_to_end_seconds']
    assert latency['qids'] == ['q1', 'q4']
    assert latency['parent']['n'] == latency['candidate']['n'] == 2
    assert latency['parent']['mean'] == 25
    assert latency['parent']['mean_drop_single_longest'] == 10
    assert latency['candidate']['p95'] == 4
    assert result['arms']['candidate']['summary']['observed_qa_cases'] == 4
    assert result['arms']['candidate']['by_grade']['UNGRADED']['observed_qa_cases'] == 1
    ungraded = result['arms']['candidate']['rows'][2]
    assert ungraded['measurement'] == assessment['measurements'][2]['candidate']
    assert ungraded['qa_receipt_sha256']
    assert result['paired']['by_candidate_grade']['UNGRADED']['end_to_end_seconds']['qids'] == ['q3']
    assert metrics.read(stage / 'assessment.json') == assessment
    assert metrics.report(root, candidate) == result


def test_common_qrel_and_usage_unknown(evidence):
    root, candidate, _, _ = evidence
    result = metrics.report(root, candidate)
    qrel = result['paired']['all']['qrel']
    assert qrel['qids'] == ['q1', 'q4']
    assert qrel['parent'] == qrel['candidate']
    assert qrel['parent']['search']['recall'] == 1
    assert qrel['parent']['delivered']['precision'] == 1
    unknown = result['arms']['candidate']['by_grade']['COMPLETE_CORRECT']['provider_usage']
    assert unknown['status'] == 'PARTIAL'
    assert unknown['unknown_usage_wires'] == 1
    pair_usage = result['paired']['all']['usage']
    assert pair_usage['qids'] == ['q2', 'q4']
    assert pair_usage['candidate']['input_tokens'] == 6


def test_native_receipt_qrel_contract_and_raw_stages_preserved(evidence):
    root, candidate, _, assessment = evidence
    path = metrics.Path(assessment['measurements'][0]['candidate']['qa_path'])
    original = path.read_bytes()
    raw = metrics.read(path)
    assert 'dev60_guard' not in raw
    result = metrics.report(root, candidate)
    row = result['arms']['candidate']['rows'][0]
    assert row['metrics']['qrel']['search']['recall'] == 1
    assert row['metrics']['qrel']['delivered']['precision'] == 1
    assert row['stage_timings'] == raw['observations']['stage_timings']
    stages = result['arms']['candidate']['summary']['stage_timings_ms']
    assert stages['retrieval']['n'] == 4
    assert stages['retrieval']['p50'] == 250
    assert stages['generation']['p95'] == 800
    assert stages['retrieval']['mean_drop_single_longest'] == 200
    assert path.read_bytes() == original


def test_partial_wire_usage_remains_in_same_qid_pairs(evidence):
    root, candidate, _, assessment = evidence
    for label in ('parent', 'candidate'):
        measurement = assessment['measurements'][1][label]
        path = metrics.Path(measurement['qa_path'])
        raw = metrics.read(path)
        raw['unknown_wire_ids'] = [label + '-reranker-unknown']
        write(path, raw)
        measurement['qa_receipt_sha256'] = metrics.file_hash(path)
    result = metrics.report(root, candidate)
    usage = result['paired']['all']['usage']
    assert usage['qids'] == ['q2', 'q4']
    assert usage['n'] == 2
    for label in ('parent', 'candidate'):
        assert usage[label]['input_tokens'] == 6
        assert usage[label]['output_tokens'] == 8
        assert usage[label]['status'] == 'PARTIAL'
        assert usage[label]['unknown_usage_wires'] == 1


def test_no_qrels_or_pairs_remain_unknown(evidence):
    root, candidate, _, assessment = evidence
    (root / metrics.SIBLING_METRICS).unlink()
    for pair in assessment['measurements']:
        pair['candidate']['grade'] = None
    result = metrics.report(root, candidate)
    assert result['paired']['all']['n'] == 0
    assert result['paired']['all']['end_to_end_seconds']['parent']['mean'] is None
    assert result['paired']['all']['qrel']['parent'] is None
    assert result['paired']['all']['usage']['candidate']['input_tokens'] is None
    assert result['qrel_binding']['status'] == 'UNKNOWN'
    assert result['arms']['candidate']['summary']['qrel_macro_mean'] is None


@pytest.mark.parametrize('mutation', ['hash', 'qid', 'arm', 'deadline', 'status', 'snapshot', 'escape'])
def test_changed_receipt_or_identity_rejected(evidence, tmp_path, mutation):
    root, candidate, _, assessment = evidence
    measurement = assessment['measurements'][0]['candidate']
    path = metrics.Path(measurement['qa_path'])
    raw = metrics.read(path)
    if mutation == 'hash':
        raw['changed'] = True
    elif mutation == 'escape':
        outside = tmp_path.parent / (tmp_path.name + '-outside.json')
        write(outside, raw)
        measurement['qa_path'] = str(outside)
    else:
        key, value = {'qid': ('case_id', 'wrong'), 'arm': ('arm_id', 'PROMPT'),
                      'deadline': ('effective_retrieval_deadline_seconds', 30),
                      'status': ('status', 'FAILED'), 'snapshot': ('snapshot_ready_sha256', 'a' * 64)}[mutation]
        raw[key] = value
    write(path, raw)
    if mutation != 'hash':
        measurement['qa_receipt_sha256'] = metrics.file_hash(path)
    with pytest.raises(ValueError):
        metrics.report(root, candidate)


def test_qrel_hash_rejected(evidence):
    root, candidate, _, _ = evidence
    write(root / 'qrels.json', {})
    with pytest.raises(ValueError, match='Qrel file hash'):
        metrics.report(root, candidate)


def test_entirely_unknown_usage_is_not_zero(evidence):
    root, candidate, _, _ = evidence
    result = metrics.report(root, candidate)
    _, metric_summary = metrics.load_metrics()
    row = result['arms']['candidate']['rows'][0]
    summary = metrics.summarize([row], metric_summary)
    assert row['metrics']['usage']['input_tokens'] is None
    assert summary['provider_usage'] == {
        'known_unique_wires': 0, 'unknown_usage_wires': 1,
        'input_tokens': None, 'output_tokens': None, 'status': 'UNKNOWN'}


@pytest.mark.parametrize('field', ['panel_sha256', 'snapshot_ready_sha256'])
def test_rehashed_qrel_identity_does_not_bypass_binding(evidence, field):
    root, candidate, _, _ = evidence
    doc = metrics.read(root / 'qrels.json')
    doc[field] = 'a' * 64
    write(root / 'qrels.json', doc)
    sibling = metrics.read(root / metrics.SIBLING_METRICS)
    sibling['qrel_binding'].update({field: doc[field], 'sha256': metrics.file_hash(root / 'qrels.json')})
    write(root / metrics.SIBLING_METRICS, sibling)
    with pytest.raises(ValueError, match='manifest or snapshot|snapshot differs'):
        metrics.report(root, candidate)


@pytest.fixture
def expanded_evidence(evidence, monkeypatch):
    root, candidate, pilot_stage, pilot_assessment = evidence
    qids = [f'q{index}' for index in range(1, 61)]
    pilot_scope = metrics.read(pilot_stage / 'scope.json')
    pilot_scope.update(qids=qids[:20], baseline_cases={
        qid: {'ordinal': index} for index, qid in enumerate(qids[:20], 1)})
    write(pilot_stage / 'scope.json', pilot_scope)
    stage = expansion.stage_directory(root, candidate)
    scope = {'qids': qids[20:59], 'panel_qids': qids, 'pilot_qids': qids[:20],
             'withheld_qids': qids[59:], 'manifest_sha256': pilot_scope['manifest_sha256'],
             'prior_assessment_sha256': metrics.file_hash(pilot_stage / 'assessment.json'),
             'baseline_assessment_sha256': 'd' * 64,
             'baseline_cases': {qid: {'ordinal': index} for index, qid in enumerate(qids, 1)
                                if qid in qids[20:59]}}
    write(stage / 'scope.json', scope)
    write(stage / 'plan.json', {'cases': scope['qids']})
    unknown = {'status': 'UNKNOWN', 'grade': None, 'qa_path': None, 'qa_receipt_sha256': None}
    measurements = deepcopy(pilot_assessment['measurements'])
    for qid in qids[4:]:
        pair = {'qid': qid, 'parent': deepcopy(unknown), 'candidate': deepcopy(unknown)}
        if qid == 'q21':
            for label in ('parent', 'candidate'):
                measurement = deepcopy(pilot_assessment['measurements'][3][label])
                raw = metrics.read(metrics.Path(measurement['qa_path']))
                raw['case_id'] = qid
                raw['unknown_wire_ids'] = [label + '-new-unknown']
                path = root / 'qa' / f'{label}-{qid}.json'
                write(path, raw)
                measurement.update(qa_path=str(path), qa_receipt_sha256=metrics.file_hash(path))
                pair[label] = measurement
        measurements.append(pair)
    assessment = {'stage_settled': True, 'candidate_id': candidate,
                  'scope_sha256': metrics.file_hash(stage / 'scope.json'),
                  'plan_sha256': digest(metrics.read(stage / 'plan.json')),
                  'measurements': measurements}
    write(stage / 'assessment.json', assessment)
    qrel = metrics.read(root / 'qrels.json')
    qrel['rows'].extend({'qid': qid, 'ordinal': index, 'qrel_defined': True,
                        'relevant_chunk_ids': ['evidence']}
                       for index, qid in enumerate(qids, 1) if index > 4)
    write(root / 'qrels.json', qrel)
    binding = metrics.read(root / metrics.SIBLING_METRICS)
    binding['qrel_binding']['sha256'] = metrics.file_hash(root / 'qrels.json')
    write(root / metrics.SIBLING_METRICS, binding)
    monkeypatch.setattr(expansion, 'report', lambda *args: deepcopy(assessment))
    return root, candidate, stage, scope, assessment


def test_dev60_retained_new_and_unknown_cohorts(expanded_evidence):
    root, candidate, stage, scope, assessment = expanded_evidence
    result = metrics.report(root, candidate, size=60)
    assert result['baseline_assessment_sha256'] == scope['baseline_assessment_sha256']
    assert result['prior_assessment_sha256'] == scope['prior_assessment_sha256']
    assert result['paired']['valid_grade_pairs'] == 4
    assert result['paired']['all']['qids'] == ['q1', 'q2', 'q4', 'q21']
    assert result['paired']['observed_qa']['qids'] == ['q1', 'q2', 'q3', 'q4', 'q21']
    assert result['paired']['all']['qrel']['qids'] == ['q1', 'q4', 'q21']
    assert result['paired']['all']['usage']['qids'] == ['q2', 'q4', 'q21']
    assert result['paired']['all']['usage']['candidate']['status'] == 'PARTIAL'
    for label in ('parent', 'candidate'):
        arm = result['arms'][label]
        assert [row['qid'] for row in arm['rows']] == scope['panel_qids']
        assert arm['summary']['observed_qa_cases'] == 5
        assert arm['summary']['unobserved_qa_cases'] == 55
        assert arm['rows'][-1]['qid'] == 'q60'
        assert arm['rows'][-1]['metrics']['qrel'] is None
        assert arm['rows'][-1]['metrics']['usage'] is None
        assert arm['rows'][20]['measurement'] == assessment['measurements'][20][label]
    assert metrics.read(stage / 'comparison-metrics.json') == result
    assert metrics.read(stage / 'assessment.json') == assessment


@pytest.mark.parametrize('mutation', ['order', 'qid', 'duplicate', 'pilot'])
def test_dev60_exact_cohort_rejected(expanded_evidence, mutation):
    root, candidate, stage, scope, assessment = expanded_evidence
    if mutation == 'order':
        assessment['measurements'][20:22] = reversed(assessment['measurements'][20:22])
    elif mutation == 'qid':
        assessment['measurements'][-1]['qid'] = 'unbound'
    elif mutation == 'duplicate':
        scope['panel_qids'][-1] = scope['panel_qids'][-2]
        assessment['measurements'][-1]['qid'] = scope['panel_qids'][-1]
    else:
        scope['pilot_qids'] = list(reversed(scope['pilot_qids']))
    write(stage / 'scope.json', scope)
    assessment['scope_sha256'] = metrics.file_hash(stage / 'scope.json')
    with pytest.raises(ValueError, match='Metrics evidence|Metrics cohort'):
        metrics.report(root, candidate, size=60)


@pytest.mark.parametrize('qid', ['q1', 'q21'])
def test_dev60_qrel_ordinal_uses_original_pilot_and_expansion(expanded_evidence, qid):
    root, candidate, _, _, _ = expanded_evidence
    qrel_path = root / 'qrels.json'
    qrels = metrics.read(qrel_path)
    next(row for row in qrels['rows'] if row['qid'] == qid)['ordinal'] = 999
    write(qrel_path, qrels)
    sibling = metrics.read(root / metrics.SIBLING_METRICS)
    sibling['qrel_binding']['sha256'] = metrics.file_hash(qrel_path)
    write(root / metrics.SIBLING_METRICS, sibling)
    with pytest.raises(ValueError, match='Qrel ordinal'):
        metrics.report(root, candidate, size=60)


def test_default_dev20_output_has_no_expansion_binding(evidence):
    root, candidate, _, _ = evidence
    result = metrics.report(root, candidate)
    assert 'baseline_assessment_sha256' not in result
    assert metrics.report(root, candidate, size=20) == result


def test_dev60_missing_qrel_does_not_fabricate_retrieval_metrics(expanded_evidence):
    root, candidate, _, _, _ = expanded_evidence
    qrel_path = root / 'qrels.json'
    qrels = metrics.read(qrel_path)
    qrels['rows'] = [row for row in qrels['rows'] if row['qid'] != 'q21']
    write(qrel_path, qrels)
    sibling = metrics.read(root / metrics.SIBLING_METRICS)
    sibling['qrel_binding']['sha256'] = metrics.file_hash(qrel_path)
    write(root / metrics.SIBLING_METRICS, sibling)
    result = metrics.report(root, candidate, size=60)
    assert result['paired']['all']['qrel']['qids'] == ['q1', 'q4']
    assert result['paired']['all']['usage']['qids'] == ['q2', 'q4', 'q21']
    for label in ('parent', 'candidate'):
        row = result['arms'][label]['rows'][20]
        assert row['observed_qa'] is True
        assert row['metrics']['qrel'] is None
