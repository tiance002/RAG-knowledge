"""SYNTHETIC mechanism replay: invented outcomes, isolated stores, no model calls.

Set RSI_SYNTHETIC_PARENT_REPORT_DIR to export the exact fixtures and assertions.
The native trusted archive boundary requires LIVE_METERED-shaped records. Here
that field is simulated input only; these tests authenticate no real execution.
"""
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from rsik.events import EventLog
from rsik.f5_direction_policy import (GateRecord, UserFeedback, ValidatedObservation,
                                     project_directions, select_schedule)
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.lineage import LineagePolicy, ParentPool
from rsik.state import digest
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, write
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.select_rsi_followup_parent import (ASSESSMENT_SCHEMA, admitted_evidence,
    archive_verified_assessment, load_verified_active_parent, replay, validate_assessment)


def export_report(name, data):
    destination = os.environ.get('RSI_SYNTHETIC_PARENT_REPORT_DIR')
    if destination:
        folder = Path(destination)
        folder.mkdir(parents=True, exist_ok=True)
        report = {
            'schema': 'SYNTHETIC_MULTIGENERATION_MECHANISM_REPLAY_V1',
            'evidence_mode': 'SYNTHETIC_CONTROL', 'real_model_calls': 0,
            'real_parent_registry_writes': 0, 'real_business_improvement_proven': False,
            'warning': 'All grades, metrics and trusted LIVE_METERED-shaped archive inputs '
                       'are invented fixtures in a disposable local store.',
            **data}
        (folder / (name + '.json')).write_text(json.dumps(report, indent=2), encoding='utf-8')


def assessment_fixture(name, correct, seconds=3, *, parent=None, candidate=None):
    """Keep actual parent grades when evaluating an invented second generation."""
    parent_id = parent['candidate_id'] if parent else BASELINE_ID
    candidate = candidate or {
        'candidate_id': name, 'parent_id': parent_id, 'arm': 'PROMPT',
        'change': {'prompt_addendum': 'Preserve every requested fact.'},
        'base_configuration_fingerprint': 'b' * 64}
    rows = []
    for index in range(150):
        parent_grade = parent['rows'][index]['candidate_grade'] if parent else 'CORE_ONLY'
        rows.append({'qid': f'SYNTHETIC-q{index:03}', 'strata': [],
            'parent_grade': parent_grade,
            'candidate_grade': 'COMPLETE_CORRECT' if index < correct else 'CORE_ONLY',
            'parent_metrics': {'end_to_end_seconds': 3},
            'candidate_metrics': {} if seconds is None else {'end_to_end_seconds': seconds}})
    objective = {**initial_objectives()['PROMPT'], 'minimum_effect': 1 / 60}
    gate = adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=150)
    return candidate, {'schema': ASSESSMENT_SCHEMA, 'stage_settled': True,
        'evidence_mode': 'LIVE_METERED', 'fixture_origin': 'SYNTHETIC_CONTROL',
        'source_manifest_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50,
        'router': 'DYNAMIC/RISK_E/0.45', 'candidate_id': candidate['candidate_id'],
        'direct_parent_id': parent_id, 'direction': 'PROMPT', 'rows': rows,
        'panel_qids': [row['qid'] for row in rows], 'objective': objective,
        'gate': gate, 'judge_profile_sha256': 'd' * 64}


def test_synthetic_native_selection_mutation_and_second_generation(tmp_path, monkeypatch):
    quality, qa = assessment_fixture('SYNTHETIC-quality-root', 30, 3)
    fast, fa = assessment_fixture('SYNTHETIC-fast-root', 6, 2)
    unknown, ua = assessment_fixture('SYNTHETIC-latency-unknown-root', 9, None)
    fixtures = [(quality, qa), (fast, fa), (unknown, ua)]
    for candidate, assessment in fixtures:
        assert assessment['gate']['decision'] == 'ADMITTED'
        archive_verified_assessment(tmp_path, assessment, candidate)
    _, cohort, _ = validate_assessment(qa, quality)
    events = EventLog(tmp_path / 'events.sqlite').read()
    selection, selected = replay(tmp_path, cohort, 'PROMPT', 'QUALITY', events)
    latency_selection, latency_parent = replay(tmp_path, cohort, 'PROMPT', 'LATENCY', events)
    assert selected['candidate_id'] == quality['candidate_id']
    assert latency_parent['candidate_id'] == fast['candidate_id']
    assert unknown['candidate_id'] not in latency_selection['ranked_parent_ids']
    assert replay(tmp_path, cohort, 'PROMPT', 'QUALITY', events) == (selection, selected)
    assert replay(tmp_path, 'e' * 64, 'PROMPT', 'QUALITY', events)[1] is None

    folder = tmp_path / 'stage1-prompt-parameter-next' / 'SYNTHETIC-selection'
    folder.mkdir(parents=True)
    write(folder / 'selection.json', selection)
    parent_path = folder / 'parent.json'
    write(parent_path, selected)
    pin = sha256(parent_path.read_bytes()).hexdigest()
    helper = Path(__file__).resolve().parents[2] / 'scripts/rsi_host_tools'
    monkeypatch.syspath_prepend(str(helper))
    from f5_descendant_proposer import (active_descendant_request_data,
                                      codex_active_descendant_artifacts)
    _, facts, _, _ = active_descendant_request_data(parent_path, pin)
    evidence_path = next(key for key, value in facts.items() if type(value) in (int, float))
    response = {'hypothesis': 'SYNTHETIC: an added instruction preserves more required details.',
        'evidence': [{'path': evidence_path, 'value': facts[evidence_path]}],
        'delta': {'append_instruction': 'Check that the response covers each requested detail.'}}
    raw = json.dumps(response).encode()
    request_raw, schema_raw, child, proposal_receipt = codex_active_descendant_artifacts(
        parent_path, pin, raw, sha256(raw).hexdigest())
    assert child['parent_id'] == selected['candidate_id']
    assert child['change']['prompt_addendum'] == (
        quality['change']['prompt_addendum'] + '\n\n' + response['delta']['append_instruction'])
    assert proposal_receipt['new_wire_count'] == 0
    assert proposal_receipt['parent_assessment_sha256'] == selected['assessment_sha256']
    child, ca = assessment_fixture(child['candidate_id'], 45, parent=qa, candidate=child)
    assert ca['gate']['primary_effect']['parent_mean'] == .2
    assert ca['gate']['primary_effect']['candidate_mean'] == pytest.approx(.3)
    assert ca['gate']['decision'] == 'ADMITTED'
    archive_verified_assessment(tmp_path, ca, child)
    records, _, _ = admitted_evidence(tmp_path, EventLog(tmp_path / 'events.sqlite').read())
    projection = project_directions(BASELINE_ID, records, active_scope=('PROMPT', 'PARAMETER'))
    assert child['candidate_id'] in projection.qualified_parent_ids
    assert len(projection.retirements) == 1
    assert projection.retirements[0].parent_id == selected['candidate_id']
    assert projection.retirements[0].candidate_id == child['candidate_id']
    assert projection.active_directions == ('PARAMETER',)
    with pytest.raises(ValueError, match='direction must be active'):
        replay(tmp_path, cohort, 'PROMPT', 'QUALITY', EventLog(tmp_path / 'events.sqlite').read())

    # The frozen prefix remains replayable; altered artifacts fail exact binding.
    assert load_verified_active_parent(parent_path, pin) == selected
    (folder / 'selection.json').write_text(json.dumps(
        {**selection, 'selected_candidate_id': 'SYNTHETIC-forged'}), encoding='utf-8')
    with pytest.raises(ValueError, match='no longer matches'):
        load_verified_active_parent(parent_path, pin)
    export_report('SYNTHETIC-native-multigeneration', {
        'fixtures': [{'candidate': candidate, 'assessment': assessment} for candidate, assessment in fixtures],
        'quality_selection': selection, 'latency_selection': latency_selection,
        'selected_parent': selected, 'mutation_response': response,
        'mutation_request': json.loads(request_raw), 'mutation_schema': json.loads(schema_raw),
        'mutation_receipt': proposal_receipt, 'child': child, 'child_assessment': ca,
        'projection': asdict(projection), 'archive_events': EventLog(tmp_path / 'events.sqlite').read(),
        'checks': ['quality and latency choose different eligible roots',
                   'UNKNOWN latency excluded', 'stale cohort has no optimized parent',
                   'mutator inherits exact selected parent and cumulative prompt',
                   'child gains fifteen complete answers over its selected parent',
                   'qualified same-direction child retires PROMPT',
                   'tampered selection rejected']})


def test_synthetic_rejected_unknown_and_orphan_never_enter_archive(tmp_path):
    cases = []
    for name, correct, unknown in [('no-gain', 0, False), ('unknown', 30, True)]:
        candidate, assessment = assessment_fixture('SYNTHETIC-' + name, correct)
        if unknown:
            assessment['rows'][0]['candidate_grade'] = None
            assessment['gate'] = adjudicate_pairs(phase=200, rows=assessment['rows'],
                objective=assessment['objective'], final_panel_size=150)
        assert assessment['gate']['decision'] == ('INCONCLUSIVE' if unknown else 'REJECTED')
        with pytest.raises(ValueError, match='did not admit'):
            archive_verified_assessment(tmp_path, assessment, candidate)
        cases.append({'candidate': candidate, 'assessment': assessment})
    orphan, oa = assessment_fixture('SYNTHETIC-orphan', 30)
    orphan['parent_id'] = oa['direct_parent_id'] = 'SYNTHETIC-unqualified-parent'
    with pytest.raises(ValueError, match='already eligible exact parent'):
        archive_verified_assessment(tmp_path, oa, orphan)
    assert EventLog(tmp_path / 'events.sqlite').read() == []
    # Diagnostic records and attractive observations confer no admission.
    diagnostic = [GateRecord(item['candidate']['candidate_id'], BASELINE_ID, 'PROMPT',
        item['assessment']['gate']['decision'], 'SYNTHETIC_CONTROL',
        item['assessment']['gate']['valid_pairs'], digest(item['assessment']), 150) for item in cases]
    observations = [ValidatedObservation(record.candidate_id, 'synthetic-cohort',
        record.assessment_sha256, quality_score=1, latency_ms=1) for record in diagnostic]
    schedule = select_schedule(BASELINE_ID, diagnostic, observations,
        frozen_cohort_id='synthetic-cohort', feedback=UserFeedback('QUALITY'))
    assert schedule.selected_parent_id == BASELINE_ID
    assert schedule.ranked_parent_ids == ()
    export_report('SYNTHETIC-rejected-and-unknown', {'fixtures': cases,
        'orphan_candidate': orphan, 'orphan_assessment': oa,
        'schedule': asdict(schedule), 'archive_events': [],
        'checks': ['no gain rejected', 'UNKNOWN inconclusive', 'orphan parent rejected',
                   'diagnostic metrics cannot create eligibility']})


@pytest.mark.parametrize('outcome', ['NO_GAIN', 'UNKNOWN', 'REGRESSION'])
def test_synthetic_second_generation_rejection_preserves_parent(tmp_path, outcome):
    parent, pa = assessment_fixture('SYNTHETIC-qualified-parent', 30)
    archive_verified_assessment(tmp_path, pa, parent)
    _, cohort, _ = validate_assessment(pa, parent)
    selection, selected = replay(tmp_path, cohort, 'PROMPT', 'QUALITY',
                                 EventLog(tmp_path / 'events.sqlite').read())
    assert selected['candidate_id'] == parent['candidate_id']
    child, assessment = assessment_fixture('SYNTHETIC-child-' + outcome,
        15 if outcome == 'REGRESSION' else 30, parent=pa)
    child['change']['prompt_addendum'] = parent['change']['prompt_addendum'] + '\n\nSynthetic mutation.'
    if outcome == 'UNKNOWN':
        assessment['rows'][0]['candidate_grade'] = None
        assessment['gate'] = adjudicate_pairs(phase=200, rows=assessment['rows'],
            objective=assessment['objective'], final_panel_size=150)
    assert assessment['gate']['decision'] == ('INCONCLUSIVE' if outcome == 'UNKNOWN' else 'REJECTED')
    with pytest.raises(ValueError, match='did not admit'):
        archive_verified_assessment(tmp_path, assessment, child)
    events = EventLog(tmp_path / 'events.sqlite').read()
    assert len(events) == 1
    assert replay(tmp_path, cohort, 'PROMPT', 'QUALITY', events) == (selection, selected)
    records, _, _ = admitted_evidence(tmp_path, events)
    projection = project_directions(BASELINE_ID, records)
    assert not projection.retirements
    assert child['candidate_id'] not in projection.qualified_parent_ids
    export_report('SYNTHETIC-second-generation-' + outcome.lower(), {
        'parent_candidate': parent, 'parent_assessment': pa, 'selected_parent': selected,
        'child_candidate': child, 'child_assessment': assessment,
        'projection': asdict(projection), 'archive_events': events,
        'checks': ['second generation compares with exact selected parent',
                   'unqualified child not archived', 'parent remains selected',
                   'failed child does not retire direction']})


def test_synthetic_seeded_pool_is_deterministic_and_rejects_stale_receipt(tmp_path):
    pool = ParentPool(tmp_path / 'pool', evidence_mode='SYNTHETIC_CONTROL')
    policy = LineagePolicy(tmp_path / 'policy')
    for name, chars, seconds in [('branch-a', 100, 2), ('branch-b', 120, 1), ('dominated', 200, 3)]:
        receipt = tmp_path / (name + '.json')
        write(receipt, {'verdict': 'VERIFIED', 'candidate_id': name, 'fixture_origin': 'SYNTHETIC'})
        pool.admit(name, 'SYNTHETIC-lineage', receipt, kind='VERIFIED', chars=chars, replay_seconds=seconds)
    seeds = {}
    for seed in (0, 1, 7, 23):
        first = pool.select(policy, seed=seed)['candidate_id']
        assert pool.select(policy, seed=seed)['candidate_id'] == first
        assert first in {'branch-a', 'branch-b'}
        expected = min(('branch-a', 'branch-b'), key=lambda name: digest({'seed': seed, 'candidate_id': name}))
        assert first == expected
        seeds[str(seed)] = first
    (tmp_path / 'branch-a.json').write_text(json.dumps({'verdict': 'UNKNOWN'}), encoding='utf-8')
    with pytest.raises(RuntimeError, match='PARENT_RECEIPT_CHANGED'):
        pool.select(policy, seed=23)
    export_report('SYNTHETIC-seeded-pool', {'seed_choices': seeds,
        'metrics': {'branch-a': [100, 2], 'branch-b': [120, 1], 'dominated': [200, 3]},
        'pool_events': pool.log.read(), 'checks': ['same seed deterministic',
            'Pareto dominated root not selected', 'changed receipt aborts selection']})


def test_synthetic_failures_and_no_gain_are_not_effective_gain(tmp_path):
    policy = LineagePolicy(tmp_path)
    fixtures = []
    for index, result in enumerate([
        {'verdict': 'UNKNOWN', 'candidate_decisions': []},
        {'verdict': 'REJECTED', 'qualified': ['child'], 'attempted_replays': ['child'],
         'candidate_decisions': [{'gates_passed': False, 'delta_total': -100,
                                 'reason_codes': ['EXECUTION_FAILED']}]},
        {'verdict': 'NO_ADOPTION', 'qualified': ['child'], 'attempted_replays': ['child'],
         'candidate_decisions': [{'gates_passed': False, 'delta_total': 0,
            'reason_codes': ['NO_GAIN'], 'eligible_count': 1,
            'per_question': [{'pair_status': 'PAIRED', 'pair_identity': True,
                              'provenance_A': 'PRESENT', 'provenance_B': 'PRESENT'}]}]},
    ]):
        round_id = 'SYNTHETIC-round-' + str(index)
        policy.start_round('SYNTHETIC-lineage', round_id, input_hash=digest(result))
        policy.finish_round('SYNTHETIC-lineage', round_id, result, result_hash=digest(result))
        fixtures.append(result)
    outcomes = [event['payload'] for event in policy.log.read() if event['event_type'] == 'ROUND_FINISHED']
    assert all(outcome['observed_effective_gain'] is False for outcome in outcomes)
    assert [outcome['complete_trusted_no_gain'] for outcome in outcomes] == [False, False, True]
    assert policy.state('SYNTHETIC-lineage')['no_gain_streak'] == 1
    export_report('SYNTHETIC-lineage-failure-accounting', {'round_inputs': fixtures,
        'outcomes': outcomes, 'state': policy.state('SYNTHETIC-lineage'),
        'checks': ['UNKNOWN and failure count as neither gain nor trusted no-gain',
                   'complete no-gain counts only toward diagnosis streak']})
