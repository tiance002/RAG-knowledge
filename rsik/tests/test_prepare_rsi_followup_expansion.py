from hashlib import sha256
import csv
import json
from types import SimpleNamespace

import pytest

from rsik.events import digest
from scripts import prepare_rsi_followup_expansion as expansion
from scripts.prepare_rsi_local_latency_dev20 import file_hash, write
from rsik.events import EventLog
from rsik.scheduling_jobs import Jobs
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID
from scripts.select_rsi_followup_parent import EVENT_TYPE, replay, validate_assessment
from scripts.rsi_candidates import get


@pytest.fixture
def screened(tmp_path, monkeypatch):
    directory = tmp_path / expansion.ROOT_DIRECTORY
    siblings = directory / 'siblings'
    siblings.mkdir(parents=True)
    qids = [f'q{i}' for i in range(100)]
    prior = [*qids[:18], qids[61], qids[86]]
    candidates = {}
    for arm, candidate_id in (('PROMPT', 'prompt-x'), ('PARAMETER', 'top-k-x')):
        artifact = directory / f'{arm}.json'
        write(artifact, {'candidate_id': candidate_id})
        candidates[arm] = {'candidate_id': candidate_id, 'artifact_path': str(artifact),
                           'sha256': file_hash(artifact)}
    write(siblings / 'scope.json', {'qids': prior, 'candidates': candidates})
    initial = {'decisions': {'PROMPT': {'gate': {'decision': 'ADVANCE'}},
                             'PARAMETER': {'gate': {'decision': 'REJECTED'}}}}
    write(siblings / 'initial-assessment.json', initial)
    monkeypatch.setattr(expansion, 'initial_assessment', lambda root: initial)
    config = {'panel_sha256': 'f' * 64}
    write(tmp_path / 'local-config.json', config)
    (tmp_path / 'local-config.sha256').write_text(digest(config), encoding='ascii')
    rows = [{'qid': qid, 'gold_review_required': qid == 'q19'} for qid in qids]
    write(tmp_path / 'dev100-200-expansion-preflight.json',
          {'manifest_sha256': config['panel_sha256'], 'new_retrieval_deadline_seconds': 50,
           'plans': {'100': {'cases': rows}}})
    monkeypatch.setattr(expansion, 'frozen_judge_inputs',
        lambda data: ({qid: SimpleNamespace(case=SimpleNamespace(gold='gold'), ordinal=index)
                       for index, qid in enumerate(qids, 1)}, 'rubric', 'd' * 64))
    monkeypatch.setattr(expansion, 'compatible_baselines', lambda *args: {
        'q18': {'qa_job_id': 'q', 'judge_job_id': 'j', 'qa_receipt_sha256': 'a' * 64,
                'judge_receipt_sha256': 'b' * 64}})
    monkeypatch.setattr(expansion, 'unresolved_historical_grades', lambda root: ['q20'])
    return tmp_path, prior


def test_expansion_appends_only_eligible_new_cases_and_reuses_measured_baseline(screened):
    root, prior = screened
    result = expansion.prepare_dev60(root)
    stage = root / expansion.ROOT_DIRECTORY / 'expand-60'
    scope = expansion.read(stage / 'scope.json')
    plan = expansion.read(stage / 'plan.json')
    assert result['new_qa_by_arm'] == {'BASELINE': 39, 'PROMPT': 40}
    assert result['max_initial_judge'] == 79 and result['new_model_calls'] == 0
    assert scope['panel_qids'][:20] == prior
    assert not {'q19', 'q20'} & set(scope['panel_qids'])
    assert 'q18' in scope['qids_by_arm']['PROMPT'] and 'q18' not in scope['qids_by_arm']['BASELINE']
    assert expansion.guard_expansion_plan(root, 60, plan) == scope
    duplicate = {'mode': plan['mode'], 'cases': [*plan['cases'], plan['cases'][0]]}
    with pytest.raises(ValueError, match='duplicate'):
        expansion.guard_expansion_plan(root, 60, duplicate)


def test_expansion_requires_external_approval_bound_to_current_request_limits(screened):
    root, _ = screened
    result = expansion.prepare_dev60(root)
    plan = expansion.read(root / expansion.ROOT_DIRECTORY / 'expand-60/plan.json')
    auth = root / 'approval.json'
    authorization = {'schema': 'F5_LOCAL_FOLLOWUP_EXPANSION_APPROVAL_V1', 'approved': True,
                     'plan_sha256': result['plan_sha256'], 'stage': 60, 'qa_cases': 79,
                     'max_initial_judge': 79, 'max_qa_concurrency': 2, 'max_judge_concurrency': 4,
                     'confirmed_timeout_retries': 2}
    write(auth, authorization)
    expansion.validate_expansion_authorization(root, 60, plan, auth, file_hash(auth), 4)
    with pytest.raises(ValueError, match='authorization'):
        expansion.validate_expansion_authorization(root, 60, plan, auth, sha256(b'wrong').hexdigest(), 4)
    with pytest.raises(ValueError, match='authorization'):
        expansion.validate_expansion_authorization(root, 60, plan, auth, file_hash(auth), 3)


@pytest.mark.parametrize(('unknown', 'decision'), [(6, 'ADVANCE'), (7, 'INCONCLUSIVE')])
def test_dev60_report_keeps_prior_rows_and_counts_only_valid_pairs(screened, monkeypatch, unknown, decision):
    root, prior = screened
    directory = root / expansion.ROOT_DIRECTORY
    initial_path = directory / 'siblings/initial-assessment.json'
    initial = expansion.read(initial_path)
    initial.update(baseline={qid: {'grade': 'CORE_ONLY'} for qid in prior},
                   candidates={'PROMPT': {qid: {'grade': 'COMPLETE_CORRECT'} for qid in prior}})
    initial_path.unlink()
    write(initial_path, initial)
    monkeypatch.setattr(expansion, 'initial_assessment', lambda root: initial)
    monkeypatch.setattr(expansion, 'compatible_baselines', lambda *args: {})
    expansion.prepare_dev60(root)
    stage = directory / 'expand-60'
    planned_qids = expansion.read(stage / 'scope.json')['qids_by_arm']['PROMPT']
    pending = set(planned_qids[:unknown])

    def settled(connection, plan, jobs, accepted_arms, qids, scope_pin):
        return {('BASELINE' if row['qa']['arm'] == 'BASELINE' else 'prompt-x', row['identity']['qid']):
                ({'grade': 'CORE_ONLY' if row['qa']['arm'] == 'BASELINE' else
                  (None if row['identity']['qid'] in pending else 'COMPLETE_CORRECT')}, row['judge'])
                for row in plan['cases']}

    monkeypatch.setattr(expansion, 'settle_planned_stage', settled)
    assert expansion.report_dev60(root)['new_model_calls'] == 0
    data = expansion.read(stage / 'assessment.json')
    assert data['panel_qids'][:20] == prior
    gate = data['decisions']['PROMPT']['gate']
    assert gate['decision'] == decision and gate['valid_pairs'] == 60 - unknown


def test_offline_incremental_workflow_reaches_final_gate_and_replays_one_parent(tmp_path, monkeypatch):
    """Synthetic receipt-boundary coverage; no model calls or live receipt claims."""
    directory = tmp_path / expansion.ROOT_DIRECTORY
    siblings = directory / 'siblings'
    siblings.mkdir(parents=True)
    qids = [f'q{index:03}' for index in range(200)]
    source = tmp_path / 'synthetic-source.csv'
    with source.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=[
            'item_id', 'index', 'language', 'question', 'gold', 'source_or_gold_issue'])
        writer.writeheader()
        for index, qid in enumerate(qids):
            writer.writerow({'item_id': qid, 'index': index, 'language': 'zh' if index % 2 == 0 else 'en',
                             'question': f'Synthetic question {index}', 'gold': f'Synthetic gold {index}',
                             'source_or_gold_issue': str(index >= 188)})
    selection = tmp_path / 'synthetic-dev20.json'
    write(selection, {'validation_errors': [], 'source_stable_during_read': True, 'selected_count': 20,
                      'source_bindings': {str(source): {'sha256': file_hash(source),
                                                        'bytes': source.stat().st_size}},
                      'selection': [{'item_id': qid, 'index': index,
                                     'language': 'zh' if index % 2 == 0 else 'en',
                                     'old_source_or_gold_issue': False, 'checks': {'identity': True}}
                                    for index, qid in enumerate(qids[:20])]})
    manifest = tmp_path / 'synthetic-panel.json'
    write(manifest, {'status': 'NESTED_DEVELOPMENT_PANELS_FROZEN_MEASUREMENT_PENDING',
                     'larger_dev200_is_independent_holdout': False, 'paid_calls_added': 0,
                     'population_sha256': file_hash(source), 'dev20_source_sha256': file_hash(selection),
                     'rows': [{'item_id': qid, 'source_index': index, 'ordinal': index + 1,
                               'language': 'zh' if index % 2 == 0 else 'en',
                               'first_stage': 20 if index < 20 else 60 if index < 60 else 200,
                               'historical_gold_or_source_flag': index >= 188,
                               'current_e_baseline_status': 'EXACT_20_ALREADY_ARCHIVED'
                               if index < 20 else 'MATCH_REQUIRED'} for index, qid in enumerate(qids)],
                     'panels': {str(size): {'languages': {'zh': size // 2, 'en': size // 2},
                                           'historical_gold_or_source_flags': 12 if size == 200 else 0}
                                for size in (20, 60, 200)}})
    config = {'panel_manifest': str(manifest), 'panel_sha256': file_hash(manifest),
              'source_csv': str(source), 'source_sha256': file_hash(source),
              'dev20_selection': str(selection), 'dev20_sha256': file_hash(selection)}
    write(tmp_path / 'local-config.json', config)
    (tmp_path / 'local-config.sha256').write_text(digest(config), encoding='ascii')
    write(tmp_path / 'dev100-200-expansion-preflight.json',
          {'manifest_sha256': config['panel_sha256'], 'new_retrieval_deadline_seconds': 50,
           'plans': {str(size): {'cases': [{'qid': qid, 'gold_review_required': index >= 188}
                                         for index, qid in enumerate(qids[:size])]}
                     for size in (100, 160, 200)}})
    recovery = tmp_path / 'latency-dev20/judge-recovery-overlay.json'
    recovery.parent.mkdir()
    write(recovery, {'unknown_live_qids': []})
    write(directory / 'readiness-r2.json', {'judge_recovery_sha256': file_hash(recovery)})
    candidates = {}
    for arm, candidate_id in (('PROMPT', 'prompt-x'), ('PARAMETER', 'top-k-x')):
        artifact = directory / f'{arm}.json'
        write(artifact, {'candidate_id': candidate_id, 'parent_id': BASELINE_ID,
                         'arm': 'TOP_K' if arm == 'PARAMETER' else arm,
                         'change': {'top_k': 30} if arm == 'PARAMETER' else {'prompt_addendum': 'Concise'},
                         'base_configuration_fingerprint': digest(config)})
        candidates[arm] = {'candidate_id': candidate_id, 'artifact_path': str(artifact),
                           'sha256': file_hash(artifact)}
    write(siblings / 'scope.json', {'qids': qids[:20], 'candidates': candidates})
    eligible, rubric, prompt_sha = expansion.frozen_judge_inputs(config)
    judge_pins = {qid: {'gold_sha256': sha256(eligible[qid].case.gold.encode()).hexdigest(),
                        'rubric_sha256': sha256(rubric.encode()).hexdigest(),
                        'judge_prompt_sha256': prompt_sha} for qid in qids[:20]}
    write(siblings / 'plan.json', {'mode': 'LOCAL_LIVE_F5', 'cases': [
        {'identity': {'candidate_id': candidate['candidate_id'], 'qid': qid}, 'judge': judge_pins[qid]}
        for candidate in candidates.values() for qid in qids[:20]]})
    baseline = {'grade': 'CORE_ONLY', 'metrics': {'end_to_end_seconds': 3}}
    prompt = {'grade': 'COMPLETE_CORRECT', 'metrics': {'end_to_end_seconds': 3}}
    initial = {'baseline': {qid: baseline for qid in qids[:20]},
               'candidates': {arm: {qid: prompt if arm == 'PROMPT' else baseline for qid in qids[:20]}
                              for arm in candidates},
               'decisions': {arm: {'gate': {'decision': 'ADVANCE'}} for arm in candidates}}
    write(siblings / 'initial-assessment.json', initial)
    monkeypatch.setattr(expansion, 'initial_assessment', lambda root: initial)
    jobs = Jobs(tmp_path / 'events.sqlite')
    assert jobs.list() == []
    extra_unknown = set()

    def settled(connection, plan, stage_jobs, accepted_arms, panel_qids, scope_pin):
        assert stage_jobs.path == jobs.path
        measurements = {}
        for row in plan['cases']:
            candidate_id, qid = row['identity']['candidate_id'], row['identity']['qid']
            assert candidate_id in accepted_arms and qid in panel_qids
            assert row['qa']['followup_expansion_scope_sha256'] == scope_pin
            case = baseline if candidate_id != 'prompt-x' else prompt
            if candidate_id == 'prompt-x' and (qid in set(qids[92:100]) | extra_unknown):
                case = {'status': 'UNKNOWN'}
            measurements[candidate_id, qid] = (case, row['judge'])
        return measurements

    monkeypatch.setattr(expansion, 'settle_planned_stage', settled)
    seen = set(qids[:20])
    for size, increment in ((60, 40), (100, 40), (160, 60)):
        prepared = expansion.prepare_expansion(tmp_path, size)
        stage = directory / f'expand-{size}'
        scope = expansion.read(stage / 'scope.json')
        new = scope['panel_qids'][len(scope['prior_qids']):]
        assert len(new) == increment and not seen.intersection(new)
        assert scope['panel_qids'] == qids[:size]
        seen.update(new)
        assert set(scope['candidates']) == ({'PROMPT', 'PARAMETER'} if size == 60 else {'PROMPT'})
        assert prepared['new_model_calls'] == 0
        assert prepared['new_qa_by_arm'] == {
            arm: increment for arm in ('BASELINE', *scope['candidates'])}
        if size in (100, 160):
            extra_unknown.add(qids[size - 9] if size == 100 else qids[159])
            failing = expansion.build_assessment(tmp_path, size)['decisions']['PROMPT']['gate']
            assert failing['decision'] == 'INCONCLUSIVE'
            assert failing['valid_pairs'] == (91 if size == 100 else 151)
            assert 'INSUFFICIENT_VALID_PAIRS' in failing['reason_codes']
            extra_unknown.clear()
        result = expansion.report_expansion(tmp_path, size, archive=size == 160)
        assessment = expansion.read(stage / 'assessment.json')
        gate = assessment['decisions']['PROMPT']['gate']
        assert gate['valid_pairs'] == {60: 60, 100: 92, 160: 152}[size]
        assert gate['expected_pairs'] == size
        assert gate['decision'] == ('ADMITTED' if size == 160 else 'ADVANCE')
        if size == 60:
            assert assessment['decisions']['PARAMETER']['gate']['decision'] == 'REJECTED'
        assert result['new_model_calls'] == 0
    ledger = EventLog(tmp_path / 'events.sqlite')
    events = ledger.read()
    assert len(events) == 1 and events[0]['event_type'] == EVENT_TYPE
    archived = json.loads(get(tmp_path / 'registry', events[0]['payload']['assessment_sha256']))
    candidate = expansion.read(directory / 'PROMPT.json')
    _, cohort, _ = validate_assessment(archived, candidate)
    selection, parent = replay(tmp_path, cohort, 'PROMPT', 'QUALITY', events)
    assert selection['selected_candidate_id'] == parent['candidate_id'] == 'prompt-x'
    assert parent['assessment_result']['valid_pairs'] == 152
    assert expansion.report_expansion(tmp_path, 160, archive=True) == result
    assert ledger.read() == events
    assert jobs.list() == []
