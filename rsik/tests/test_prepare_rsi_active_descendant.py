from copy import deepcopy
import json

import pytest

from rsik.events import EventLog, digest
from rsik.f5_pair_gate import adjudicate_pairs
from rsik.scheduling_jobs import Jobs
from scripts import prepare_rsi_active_descendant as descendant
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.select_rsi_followup_parent import ASSESSMENT_SCHEMA, archive_verified_assessment, replay, validate_assessment


@pytest.fixture
def parent_evidence(tmp_path, monkeypatch):
    root = tmp_path
    qids = [f'q{n:03}' for n in range(150)]
    parent_id, child_id = 'optimized-parent', 'F5-PROMPT-CHILD-123456789abc'
    artifact = {'candidate_id': parent_id, 'arm': 'PROMPT', 'parent_id': BASELINE_ID,
                'base_configuration_fingerprint': 'b' * 64, 'change': {'prompt_addendum': 'Support claims.'}}
    measure, rows, plan = [], [], []
    for ordinal, qid in enumerate(qids, 1):
        grade = 'CORE_ONLY' if ordinal > 140 else 'COMPLETE_CORRECT'
        path = root / f'{qid}.json'
        write(path, {'case_id': qid, 'arm_id': parent_id, 'status': 'RETURNED', 'evidence_mode': 'LIVE_METERED',
                     'validation_errors': [], 'effective_retrieval_deadline_seconds': 50,
                     'source': {'source_manifest_sha256': SOURCE_SHA}, 'end_to_end_seconds': ordinal})
        observed = {'grade': grade, 'qa_path': str(path), 'qa_receipt_sha256': file_hash(path),
                    'judge_receipt_sha256': 'a' * 64, 'metrics': {'end_to_end_seconds': ordinal}}
        measure.append({'qid': qid, 'candidate': observed})
        rows.append({'qid': qid, 'strata': [], 'parent_grade': 'CORE_ONLY', 'candidate_grade': grade,
                     'parent_metrics': {'end_to_end_seconds': 15}, 'candidate_metrics': observed['metrics']})
        plan.append({'identity': {'qid': qid, 'candidate_id': parent_id}, 'qa': {'ordinal': ordinal},
                     'judge': {'gold_sha256': '1' * 64, 'rubric_sha256': '2' * 64, 'judge_prompt_sha256': '3' * 64}})
    plan_path = root / 'parent-plan.json'
    write(plan_path, {'cases': plan})
    objective = {**initial_objectives()['PROMPT'], 'minimum_effect': 1 / 60}
    assessment = {'schema': ASSESSMENT_SCHEMA, 'stage_settled': True, 'evidence_mode': 'LIVE_METERED',
        'source_manifest_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50, 'router': 'DYNAMIC/RISK_E/0.45',
        'candidate_id': parent_id, 'direct_parent_id': BASELINE_ID, 'direction': 'PROMPT',
        'objective': objective, 'judge_profile_sha256': '4' * 64, 'panel_qids': qids, 'rows': rows,
        'gate': adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=150),
        'measurements': measure, 'stage_plans': [{'path': str(plan_path), 'sha256': file_hash(plan_path)}]}
    archive_verified_assessment(root, assessment, artifact)
    _, cohort, _ = validate_assessment(assessment, artifact)
    selection, parent = replay(root, cohort, 'PROMPT', 'QUALITY', EventLog(root / 'events.sqlite').read())
    directory = root / 'stage1-prompt-parameter-next/quality-selection'
    directory.mkdir(parents=True)
    write(directory / 'selection.json', selection)
    parent_path = directory / 'parent.json'
    write(parent_path, parent)
    config = {'panel_sha256': '5' * 64}
    write(root / 'local-config.json', config)
    (root / 'local-config.sha256').write_text(digest(config), encoding='ascii')
    proposal = directory / 'proposal'
    proposal.mkdir()
    child_path = proposal / 'child-candidate.json'
    child = {'candidate_id': child_id, 'parent_id': parent_id}
    write(child_path, child)
    monkeypatch.setattr(descendant, 'confirmed_proposal', lambda *args: (child, child_path))
    Jobs(root / 'events.sqlite')
    return root, parent_path, proposal, child_id


def test_plan_reuses_selected_parent_and_report_keeps_unknown(parent_evidence, monkeypatch):
    root, parent_path, proposal, child_id = parent_evidence
    result = descendant.prepare(root, parent_path, file_hash(parent_path), proposal)
    stage = root / descendant.FOLDER / child_id
    plan = descendant.read(stage / 'plan.json')
    scope = descendant.guard_plan(root, child_id, plan)
    assert result['reused_parent_cases'] == result['new_qa_cases'] == 20
    assert {case['identity']['candidate_id'] for case in plan['cases']} == {child_id}
    assert scope['qids'] == [*(f'q{n:03}' for n in range(10)), *(f'q{n:03}' for n in range(140, 150))]
    changed = deepcopy(plan)
    changed['cases'][0]['identity']['qid'] = 'different-question'
    with pytest.raises(ValueError, match='same-question'):
        descendant.guard_plan(root, child_id, changed)

    def settled(*args):
        return {(child_id, qid): ({'grade': None if index < 2 else 'COMPLETE_CORRECT'}, {})
                for index, qid in enumerate(scope['qids'])}

    monkeypatch.setattr(descendant, 'settle_planned_stage', settled)
    comparison = descendant.report(root, child_id)
    assert comparison['direct_parent_id'] == scope['parent']['candidate_id']
    assert comparison['gate']['decision'] == 'ADVANCE' and comparison['gate']['valid_pairs'] == 18
    assert comparison['gate']['grade_wins'] == 10 and not comparison['development_parent_admitted']
    assert descendant.report(root, child_id) == comparison


def test_changed_parent_receipt_cannot_be_reused(parent_evidence):
    root, parent_path, proposal, _ = parent_evidence
    path = root / 'q000.json'
    path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='Frozen input changed'):
        descendant.prepare(root, parent_path, file_hash(parent_path), proposal)


# Reuse the fully archived synthetic parent; no real run or provider is inspected.
from test_f5_active_descendant_wire import setup as codex_parent


@pytest.fixture
def local_proposal(tmp_path, codex_parent):
    import json
    parent, pin = codex_parent
    raw = json.dumps({'hypothesis': 'Preserve supported coverage',
        'evidence': [{'path': 'valid_pairs', 'value': 150}],
        'delta': {'append_instruction': 'Preserve the distinctions supported by the retrieved evidence.'}}).encode()
    response = tmp_path / 'codex-response.json'
    response.write_bytes(raw)
    # Derive the actual finite aggregate rather than assuming the fixture panel size.
    import f5_descendant_proposer as proposer
    _, facts, _, _ = proposer.active_descendant_request_data(parent, pin)
    value = json.loads(raw)
    value['evidence'][0]['value'] = facts['valid_pairs']
    response.write_bytes(json.dumps(value).encode())
    return parent, pin, response, tmp_path / 'codex-proposal'


def test_codex_proposal_record_and_replay_without_proposer_ledger(tmp_path, local_proposal, monkeypatch):
    parent, pin, response, output = local_proposal
    original_connect = descendant.sqlite3.connect

    def guarded_connect(database, *args, **kwargs):
        # Native archived admission may read its synthetic events DB. Proposer ledger may not open.
        if 'events.sqlite' not in str(database):
            raise AssertionError('Local proposal attempted to access provider ledger')
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(descendant.sqlite3, 'connect', guarded_connect)
    proof = descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response), output)
    assert proof['mode'] == 'CODEX_LOCAL'
    assert proof['status'] == 'NATIVE_ACTIVE_CHILD_CODEX_VALIDATED'
    assert proof['new_wire_count'] == 0 and proof['ledger_receipts'] == []
    assert {path.name for path in output.iterdir()} == {
        'request.json', 'response-schema.json', 'response.json', 'child-candidate.json', 'audit-receipt.json'}
    child, artifact = descendant.confirmed_proposal(tmp_path, parent, pin, output)
    provenance = child['proposal_provenance']
    assert provenance['source'] == 'NATIVE_F5_ACTIVE_DESCENDANT_PROPOSER'
    assert provenance['execution_mode'] == 'CODEX_LOCAL' and provenance['author'] == 'Codex'
    assert not {'model', 'wire_id', 'usage', 'provider'}.intersection(provenance)
    assert descendant.read(artifact) == child
    import f5_descendant_proposer as proposer
    with pytest.raises(ValueError):
        proposer.validate_active_descendant_response(parent, pin, response.read_bytes(),
            request_sha256=proof['request_sha256'], response_schema_sha256=proof['response_schema_sha256'],
            raw_response_sha256=proof['response_sha256'], wire_id='invented-wire')
    with pytest.raises(FileExistsError):
        descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response), output)


@pytest.mark.parametrize('target', ['request.json', 'response-schema.json', 'response.json',
                                    'child-candidate.json', 'audit-receipt.json'])
def test_codex_proposal_rejects_artifact_tampering(tmp_path, local_proposal, target):
    parent, pin, response, output = local_proposal
    descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response), output)
    path = output / target
    if target in ('request.json', 'response-schema.json', 'response.json'):
        path.write_bytes(path.read_bytes() + b' ')
    else:
        value = descendant.read(path)
        value['model'] = 'fabricated-provider-model'
        path.write_text(json.dumps(value), encoding='utf-8')
    with pytest.raises(ValueError):
        descendant.confirmed_proposal(tmp_path, parent, pin, output)


@pytest.mark.parametrize('fault', ['model', 'usage', 'wire_id', 'provider_envelope',
                                   'duplicate', 'nonfinite', 'wrong_pin', 'unmeasured', 'invalid_delta'])
def test_codex_proposal_rejects_fabricated_or_invalid_response(tmp_path, local_proposal, fault):
    import json
    parent, pin, response, output = local_proposal
    value = json.loads(response.read_bytes())
    if fault in ('model', 'usage', 'wire_id'):
        value[fault] = 'fabricated'
    elif fault == 'provider_envelope':
        value = {'model': 'fake', 'output': [{'type': 'message', 'content': [
            {'type': 'output_text', 'text': json.dumps(value)}]}]}
    elif fault == 'unmeasured':
        value['evidence'][0]['value'] = -1
    elif fault == 'invalid_delta':
        value['delta']['append_instruction'] = 'Use dataset QA123.'
    raw = json.dumps(value).encode()
    if fault == 'duplicate':
        raw = raw.replace(b'{', b'{"hypothesis":"duplicate",', 1)
    elif fault == 'nonfinite':
        raw = json.dumps(value).replace(str(value['evidence'][0]['value']), 'NaN', 1).encode()
    response.write_bytes(raw)
    response_pin = '0' * 64 if fault == 'wrong_pin' else file_hash(response)
    with pytest.raises(ValueError):
        descendant.record_codex_proposal(tmp_path, parent, pin, response, response_pin, output)
    assert not output.exists()


def test_codex_proposal_paths_stay_inside_native_root(tmp_path, local_proposal):
    parent, pin, response, output = local_proposal
    with pytest.raises(ValueError, match='escaped'):
        descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response),
                                          tmp_path.parent / 'escaped-output')
    assert not output.exists()


def test_codex_proposal_cli_records_exact_pins(tmp_path, local_proposal):
    import subprocess
    import sys
    parent, pin, response, output = local_proposal
    result = subprocess.run([sys.executable, '-m', 'scripts.prepare_rsi_active_descendant',
        str(tmp_path), 'record-codex-proposal', '--parent', str(parent), '--parent-sha256', pin,
        '--response', str(response), '--response-sha256', file_hash(response), '--output', str(output)],
        capture_output=True, text=True, check=True)
    proof = json.loads(result.stdout)
    assert proof['parent_artifact_sha256'] == pin
    assert proof['response_sha256'] == file_hash(response)
    assert proof['request_sha256'] == file_hash(output / 'request.json')
    assert proof['response_schema_sha256'] == file_hash(output / 'response-schema.json')
    descendant.confirmed_proposal(tmp_path, parent, pin, output)


@pytest.mark.parametrize('name', ['request.json', 'response-schema.json', 'response.json',
                                 'child-candidate.json', 'audit-receipt.json'])
def test_codex_proposal_rejects_inside_run_artifact_redirect(tmp_path, local_proposal, monkeypatch, name):
    parent, pin, response, output = local_proposal
    descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response), output)
    redirected = tmp_path / ('redirected-' + name)
    redirected.write_bytes((output / name).read_bytes())
    original_inside = descendant.inside

    def resolve_redirect(root, path):
        # Model a resolved symlink without requiring Windows symlink privileges.
        resolved = original_inside(root, path)
        return redirected if resolved == output / name else resolved

    monkeypatch.setattr(descendant, 'inside', resolve_redirect)
    with pytest.raises(ValueError, match='escaped the proposal directory'):
        descendant.confirmed_proposal(tmp_path, parent, pin, output)


def test_codex_proposal_replays_parent_once_per_operation(tmp_path, local_proposal, monkeypatch):
    import f5_descendant_proposer as proposer
    parent, pin, response, output = local_proposal
    original_request_data = proposer.active_descendant_request_data
    calls = []

    def tracked_request_data(*args):
        calls.append(args)
        return original_request_data(*args)

    monkeypatch.setattr(proposer, 'active_descendant_request_data', tracked_request_data)
    descendant.record_codex_proposal(tmp_path, parent, pin, response, file_hash(response), output)
    assert len(calls) == 1
    descendant.confirmed_proposal(tmp_path, parent, pin, output)
    assert len(calls) == 2
