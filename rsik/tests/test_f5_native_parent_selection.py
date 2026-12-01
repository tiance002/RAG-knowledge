"""Use disposable fixtures to exercise native parent evidence and selection replay."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sys

import pytest

from rsik.events import EventLog
from rsik.f5_pair_gate import adjudicate_pairs
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, write
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.select_rsi_followup_parent import (ASSESSMENT_SCHEMA, archive_verified_assessment,
                                                load_verified_active_parent, replay, validate_assessment)


def fixture(name, improved, seconds):
    candidate = {'candidate_id': name, 'parent_id': BASELINE_ID, 'arm': 'PROMPT',
                 'change': {'prompt_addendum': name}, 'base_configuration_fingerprint': 'b' * 64}
    objective = {**initial_objectives()['PROMPT'], 'minimum_effect': 1 / 60}
    rows = [{'qid': f'q{i}', 'strata': [], 'parent_grade': 'CORE_ONLY',
             'candidate_grade': 'COMPLETE_CORRECT' if i < improved else 'CORE_ONLY',
             'parent_metrics': {'end_to_end_seconds': 3}, 'candidate_metrics': {'end_to_end_seconds': seconds}}
            for i in range(150)]
    gate = adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=150)
    return candidate, {'schema': ASSESSMENT_SCHEMA, 'stage_settled': True, 'evidence_mode': 'LIVE_METERED',
                       'source_manifest_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50,
                       'router': 'DYNAMIC/RISK_E/0.45', 'candidate_id': name, 'direct_parent_id': BASELINE_ID,
                       'direction': 'PROMPT', 'rows': rows, 'panel_qids': [row['qid'] for row in rows],
                       'objective': objective, 'gate': gate, 'judge_profile_sha256': 'd' * 64}


def test_selection_replays_event_chain_and_uses_feedback(tmp_path, monkeypatch):
    quality, qa = fixture('quality-parent', 30, 3)
    fast, fb = fixture('fast-parent', 6, 2)
    _, cohort, _ = validate_assessment(qa, quality)
    assert archive_verified_assessment(tmp_path, qa, quality) == archive_verified_assessment(tmp_path, qa, quality)
    archive_verified_assessment(tmp_path, fb, fast)
    ledger = EventLog(tmp_path / 'events.sqlite')
    events = ledger.read()
    assert len(events) == 2
    quality_selection, quality_parent = replay(tmp_path, cohort, 'PROMPT', 'QUALITY', events)
    _, latency_parent = replay(tmp_path, cohort, 'PROMPT', 'LATENCY', events)
    assert quality_parent['candidate_id'] == quality['candidate_id']
    assert latency_parent['candidate_id'] == fast['candidate_id']
    _, no_parent = replay(tmp_path, 'e' * 64, 'PROMPT', 'QUALITY', events)
    assert no_parent is None
    folder = tmp_path / 'stage1-prompt-parameter-next' / 'selection'
    folder.mkdir(parents=True)
    write(folder / 'selection.json', quality_selection)
    parent_path = folder / 'parent.json'
    write(parent_path, quality_parent)
    pin = sha256(parent_path.read_bytes()).hexdigest()
    ledger.append('after', 'OTHER', {})
    assert load_verified_active_parent(parent_path, pin) == quality_parent
    helper_path = Path(__file__).resolve().parents[2] / 'scripts/rsi_host_tools'
    monkeypatch.setattr(sys, 'path', [str(helper_path), *sys.path])
    from f5_descendant_proposer import prepare_active_descendant_request
    result = prepare_active_descendant_request(parent_path, pin, folder / 'request')
    assert result['new_wire_count'] == 0
    assert result['parent_id'] == quality['candidate_id']
    assert result['request_sha256'] == sha256((folder / 'request/request.json').read_bytes()).hexdigest()
    (folder / 'selection.json').write_text('{}', encoding='utf-8')
    with pytest.raises((KeyError, ValueError)):
        load_verified_active_parent(parent_path, pin)


def test_final_admission_recalculates_gate_and_rejects_earlier_or_unknown_parent(tmp_path):
    candidate, assessment = fixture('qualified', 30, 3)
    insufficient = deepcopy(assessment)
    insufficient['rows'][0]['candidate_grade'] = None
    with pytest.raises(ValueError, match='did not admit'):
        archive_verified_assessment(tmp_path, insufficient, candidate)
    child = {**candidate, 'parent_id': 'unadmitted'}
    orphan = {**assessment, 'direct_parent_id': 'unadmitted'}
    with pytest.raises(ValueError, match='already eligible exact parent'):
        archive_verified_assessment(tmp_path, orphan, child)
    assert EventLog(tmp_path / 'events.sqlite').read() == []


@pytest.mark.parametrize('arm,change', [('TOP_K', {'top_k': 40}),
                                       ('PARAMETER', {'vector_weight': 0.6, 'bm25_weight': 0.4})])
def test_native_parameter_parent_uses_unchanged_final_gate_and_archive(tmp_path, arm, change):
    candidate, assessment = fixture('parameter-parent', 0, 1)
    candidate.update(arm=arm, change=change)
    objective = initial_objectives()['PARAMETER']
    result = adjudicate_pairs(phase=200, rows=assessment['rows'], objective=objective, final_panel_size=150)
    assert result['decision'] == 'ADMITTED'
    assessment.update(direction='PARAMETER', objective=objective, gate=result)
    _, cohort, _ = validate_assessment(assessment, candidate)
    archive_verified_assessment(tmp_path, assessment, candidate)
    _, resolved = replay(tmp_path, cohort, 'PARAMETER', 'LATENCY', EventLog(tmp_path / 'events.sqlite').read())
    assert resolved['candidate'] == candidate
    with pytest.raises(ValueError, match='native comparison'):
        validate_assessment(assessment, {**candidate, 'arm': 'PROMPT'})
