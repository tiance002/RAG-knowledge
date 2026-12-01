"""Controller tests use local fake subprocesses only; no provider is constructed."""
from argparse import Namespace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from rsik.events import digest
from rsik.scheduling_jobs import Jobs
from scripts import prepare_rsi_prompt_parameter as preparation, run_rsi_prompt_parameter as controller


def test_default_preflight_never_invokes_runner(tmp_path, monkeypatch):
    expected = {'status': 'PREFLIGHT_ONLY', 'new_provider_calls': 0}
    monkeypatch.setattr(controller, 'preflight', lambda root, repo: expected)
    args = Namespace(root=tmp_path, repo=tmp_path, live=False)
    def forbidden(*args, **kwargs):
        raise AssertionError('preflight must never dispatch')
    assert controller.run(args, runner=forbidden) == expected
    assert list(tmp_path.iterdir()) == []


def test_approval_requires_external_pins_and_exact_counts(tmp_path):
    stage = tmp_path / 'stage1-prompt-parameter-next/proposer-native-no-send'
    stage.mkdir(parents=True)
    controller.write(stage / 'audit-receipt.json', {
        'request_sha256': 'request', 'audit_sha256': 'audit', 'baseline_context_sha256': 'context'})
    batch = tmp_path / 'external-batch.json'
    proposer = tmp_path / 'external-proposer.json'
    controller.write(batch, {'schema': 'F5_PROMPT_PARAMETER_BATCH_APPROVAL_V1', 'approved': True,
        'dispatch_manifest_sha256': 'manifest', 'batch': controller.BATCH})
    controller.write(proposer, {'schema': 'F5_ACTIVE_SIBLING_SINGLE_SEND_V1', 'approved': True,
        'request_sha256': 'request', 'audit_sha256': 'audit',
        'baseline_context_sha256': 'context', 'max_new_model_calls': 1})
    status = {'dispatch_manifest_sha256': 'manifest'}
    controller.authorize(tmp_path, batch, controller.file_hash(batch), proposer, controller.file_hash(proposer), status)
    with pytest.raises(ValueError, match='Pinned'):
        controller.authorize(tmp_path, batch, 'wrong', proposer, controller.file_hash(proposer), status)
    value = controller.read(batch)
    value['batch']['sibling_qa'] = 41
    controller.write(batch, value)
    with pytest.raises(ValueError, match='exact manifest and counts'):
        controller.authorize(tmp_path, batch, controller.file_hash(batch), proposer, controller.file_hash(proposer), status)


def test_phase_reuses_only_verified_success_and_never_replays_started(tmp_path):
    receipts = tmp_path / 'receipts'
    output = tmp_path / 'output.json'
    calls = []
    def fake(command, **kwargs):
        calls.append(command)
        output.write_text('{}')
        kwargs['stdout'].write(b'fake local success\n')
        return SimpleNamespace(returncode=0)
    options = dict(cwd=tmp_path, runner=fake)
    controller.phase(receipts, 'one', ['fake'], [output], **options)
    controller.phase(receipts, 'one', ['fake'], [output], resume=True, **options)
    assert len(calls) == 1
    output.write_text('changed')
    with pytest.raises(ValueError, match='cannot be replayed'):
        controller.phase(receipts, 'one', ['fake'], [output], resume=True, **options)
    controller.write(receipts / 'started.json', {'status': 'STARTED', 'binding': {'command': ['fake'], 'cwd': str(tmp_path)}})
    with pytest.raises(ValueError, match='cannot be replayed'):
        controller.phase(receipts, 'started', ['fake'], [output], resume=True, **options)
    assert len(calls) == 1


def test_failed_phase_persists_exit_and_cannot_retry(tmp_path):
    def fake(*args, **kwargs):
        kwargs['stdout'].write(b'original failure evidence\n')
        return SimpleNamespace(returncode=7)
    with pytest.raises(RuntimeError, match='exited 7'):
        controller.phase(tmp_path / 'receipts', 'failure', ['fake'], [], cwd=tmp_path, runner=fake)
    receipt = controller.read(tmp_path / 'receipts/failure.json')
    assert receipt['exit_code'] == 7
    assert Path(receipt['log']).read_bytes() == b'original failure evidence\n'
    with pytest.raises(ValueError, match='cannot be replayed'):
        controller.phase(tmp_path / 'receipts', 'failure', ['fake'], [], cwd=tmp_path, resume=True, runner=fake)


def test_native_launch_uses_windows_python_and_exact_plan_pin():
    command = controller.native_command(Path('D:/run folder'), Path('C:/repo folder'),
        Path('D:/env/python.exe'), '/home/user/redis-server', 'plan-pin', '--followup-siblings')
    assert command[:4] == ['wsl.exe', '--', 'sh', '-lc']
    assert "'/mnt/c/repo folder'" in command[4]
    assert '/mnt/d/env/python.exe plan-pin --resume --followup-siblings' in command[4]


def test_settled_guard_rejects_unknown_and_duplicate_jobs(tmp_path, monkeypatch):
    identity = {'qid': 'q1'}
    plan = tmp_path / 'plan.json'
    controller.write(plan, {'cases': [{'identity': identity}]})
    monkeypatch.setattr(controller, 'saved_jobs', lambda *args: [('qa', identity, 'DONE'), ('judge', identity, 'UNKNOWN')])
    with pytest.raises(ValueError, match='finish successfully'):
        controller.guard_settled(tmp_path, 'exp', plan)
    monkeypatch.setattr(controller, 'saved_jobs', lambda *args: [('qa', identity, 'DONE'), ('judge', identity, 'DONE'), ('qa', identity, 'DONE')])
    with pytest.raises(ValueError, match='duplicate'):
        controller.guard_settled(tmp_path, 'exp', plan)


def test_sibling_report_keeps_settled_pairs_with_partial_grading(tmp_path, monkeypatch):
    good, unscored, unanswered = ({'qid': qid} for qid in ('good', 'unscored', 'unanswered'))
    plan = tmp_path / 'plan.json'
    controller.write(plan, {'cases': [{'identity': row} for row in (good, unscored, unanswered)]})
    states = [('qa', good, 'DONE'), ('judge', good, 'DONE'),
              ('qa', unscored, 'DONE'), ('judge', unscored, 'UNKNOWN'),
              ('qa', unanswered, 'FAILED')]
    monkeypatch.setattr(controller, 'saved_jobs', lambda *args: states)
    controller.guard_settled(tmp_path, 'exp', plan, allow_unscored=True)
    states[3] = ('judge', unscored, 'RUNNING')
    with pytest.raises(ValueError, match='finish successfully'):
        controller.guard_settled(tmp_path, 'exp', plan, allow_unscored=True)
    states.pop(3)
    with pytest.raises(ValueError, match='Missing'):
        controller.guard_settled(tmp_path, 'exp', plan, allow_unscored=True)


@pytest.mark.parametrize('seam', ['top_k', 'fusion_weights'])
def test_live_sequence_and_successful_resume_with_fakes_only(tmp_path, monkeypatch, seam):
    stage = tmp_path / 'stage1-prompt-parameter-next'
    no_send = stage / 'proposer-native-no-send'
    no_send.mkdir(parents=True)
    prepared = {'audit_sha256': 'audit', 'baseline_context_sha256': 'context'}
    baseline_answer = tmp_path / 'native-baseline.json'
    if seam == 'fusion_weights':
        controller.write(baseline_answer, {'evidence_mode': 'test fixture'})
        prepared.update(parameter_seam=seam, baseline_receipt=str(baseline_answer),
                        baseline_receipt_sha256=controller.file_hash(baseline_answer))
    controller.write(no_send / 'audit-receipt.json', prepared)
    controller.write(stage / 'readiness-r2.json', {})
    baseline = stage / 'baseline-fill'
    baseline.mkdir()
    controller.write(baseline / 'plan.json', {})
    from scripts.rsi_host_tools import f5_budget_policy as budget

    original_ledger = tmp_path / 'original-host' / 'ledger.sqlite'
    original_ledger.parent.mkdir()
    original_ledger.write_bytes(b'frozen cumulative ledger')
    monkeypatch.setattr(budget, 'UPLIFT_LEDGER', original_ledger)
    config = {'judge_ledger': str(original_ledger)}
    controller.write(tmp_path / 'local-config.json', config)
    (tmp_path / 'local-config.sha256').write_text(digest(config))
    monkeypatch.setattr(controller.sys, 'platform', 'win32')
    monkeypatch.setattr(controller, 'preflight', lambda *args: {'config_sha256': digest(config)})
    monkeypatch.setattr(controller, 'authorize', lambda *args: None)
    monkeypatch.setattr(controller, 'guard_plan', lambda *args, **kwargs: 'plan-pin')
    monkeypatch.setattr(controller, 'saved_jobs', lambda *args: [])
    monkeypatch.setattr(controller, 'guard_settled', lambda *args, **kwargs: None)
    monkeypatch.setattr(controller, 'native_command', lambda *args: ['fake-native', args[-1]])
    calls = []
    def fake(command, **kwargs):
        calls.append(command)
        if '--run-live' in command:
            proposal = stage / 'proposer-native-live'
            proposal.mkdir()
            selected_artifact = ('fusion-weights-candidate.json' if seam == 'fusion_weights'
                                 else 'top-k-candidate.json')
            for filename in ('audit-receipt.json', 'prompt-candidate.json', selected_artifact):
                controller.write(proposal / filename, {})
        elif 'scripts.prepare_rsi_prompt_parameter' in command:
            siblings = stage / 'siblings'
            siblings.mkdir()
            for filename in ('scope.json', 'plan.json', 'plan.sha256'):
                controller.write(siblings / filename, {})
        elif 'scripts.report_rsi_prompt_parameter' in command:
            controller.write(stage / 'siblings/initial-assessment.json', {})
        elif str(controller.METRICS_REPORTER) in command:
            controller.write(stage / 'siblings/comparison-metrics.json', {})
            (stage / 'siblings/comparison-metrics.zh.md').write_text('Fake four-arm table', encoding='utf-8')
        kwargs['stdout'].write(b'FAKE ONLY\n')
        return SimpleNamespace(returncode=0)
    args = Namespace(root=tmp_path, repo=tmp_path, live=True, approval=tmp_path / 'external',
        approval_sha256='pin', proposer_approval=tmp_path / 'external-proposer',
        proposer_approval_sha256='pin', windows_python=Path('D:/python.exe'), redis='/redis', resume=False)
    result = controller.run(args, runner=fake)
    assert result['status'] == 'REPORTED'
    assert Path(result['table']).read_text(encoding='utf-8') == 'Fake four-arm table'
    assert len(calls) == 6
    assert '--run-live' in calls[0]
    assert calls[0][calls[0].index('--ledger') + 1] == str(original_ledger)
    if seam == 'fusion_weights':
        assert calls[0][-6:] == ['--parameter-seam', seam, '--baseline-receipt', str(baseline_answer),
                                '--baseline-receipt-sha256', prepared['baseline_receipt_sha256']]
    else:
        assert '--parameter-seam' not in calls[0]
    assert calls[1] == ['fake-native', '--followup-baseline']
    assert 'scripts.prepare_rsi_prompt_parameter' in calls[2]
    assert calls[3] == ['fake-native', '--followup-siblings']
    assert 'scripts.report_rsi_prompt_parameter' in calls[4]
    assert str(controller.METRICS_REPORTER) in calls[5]
    args.resume = True
    assert controller.run(args, runner=fake)['status'] == 'REPORTED'
    assert len(calls) == 6


def test_fusion_baseline_outside_frozen_run_or_changed_is_rejected(tmp_path):
    run = tmp_path / 'native'
    run.mkdir()
    external = tmp_path / 'elsewhere.json'
    controller.write(external, {})
    approved = {'parameter_seam': 'fusion_weights', 'baseline_receipt': str(external),
                'baseline_receipt_sha256': controller.file_hash(external)}
    with pytest.raises(ValueError, match='escaped the frozen run'):
        controller.proposer_parameter_args(run, approved)
    answer = run / 'baseline.json'
    controller.write(answer, {'changed': True})
    with pytest.raises(ValueError, match='Pinned file changed'):
        controller.proposer_parameter_args(run, {**approved, 'baseline_receipt': str(answer)})


@pytest.mark.parametrize('tamper', [None, 'instead_top_k', 'baseline_sha', 'mixed_change'])
def test_fusion_output_becomes_exact_isolated_sibling_plan(tmp_path, monkeypatch, tamper):
    stage = tmp_path / 'stage1-prompt-parameter-next'
    facts, prepared, proposal = (stage / name for name in
                                 ('proposer-input-v1', 'proposer-native-no-send', 'proposer-native-live'))
    reference = tmp_path / 'latency-dev20/judge-reference-qst_0017.private.json'
    for output in (facts, prepared, proposal, reference.parent):
        output.mkdir(parents=True)
    controller.write(reference, {})
    qids = ['qst_0017', *(f'dev-{n:02d}' for n in range(19))]
    readiness = {'reuse_candidates': [{'qid': qid, 'reference_evidence_sha256': controller.file_hash(reference)}
                                      for qid in qids[:18]],
                 'baseline_gaps': [{'qid': qid} for qid in qids[18:]]}
    readiness_path = stage / 'readiness-r2.json'
    controller.write(readiness_path, readiness)
    controller.write(facts / 'parent-selection.json', {'readiness_sha256': controller.file_hash(readiness_path),
        'selection': {'QUALITY': {'selected_parent_id': preparation.BASELINE_ID}}})
    original = {'request_sha256': 'a' * 64, 'base_configuration_fingerprint': 'b' * 64,
                'parameter_seam': 'fusion_weights', 'baseline_receipt': str(tmp_path / 'baseline.json'),
                'baseline_receipt_sha256': 'c' * 64,
                'baseline_fusion_weights': {'vector_weight': 0.7, 'bm25_weight': 0.3}}
    controller.write(prepared / 'audit-receipt.json', original)
    live = {**original, 'status': 'TWO_VALIDATED_INDEPENDENT_SIBLINGS', 'new_wire_count': 1}
    if tamper == 'instead_top_k':
        live['parameter_seam'] = 'top_k'
    if tamper == 'baseline_sha':
        live['baseline_receipt_sha256'] = '0' * 64
    controller.write(proposal / 'audit-receipt.json', live)
    for arm, name, change in (('PROMPT', 'prompt-candidate.json', {'prompt_addendum': 'Answer directly'}),
                              ('PARAMETER', 'fusion-weights-candidate.json', {'vector_weight': 0.6, 'bm25_weight': 0.4})):
        if arm == 'PARAMETER' and tamper == 'mixed_change':
            change['top_k'] = 40
        controller.write(proposal / name, {'candidate_id': 'candidate-' + arm, 'arm': arm,
            'parent_id': preparation.BASELINE_ID, 'base_configuration_fingerprint': 'b' * 64,
            'change': change, 'proposal_provenance': {'request_sha256': 'a' * 64,
                                                      'baseline_receipt_sha256': 'c' * 64}})
    jobs = Jobs(tmp_path / 'events.sqlite')
    for qid in qids[18:]:
        job_id = jobs.enqueue('judge', {'experiment_id': preparation.FOLLOWUP_EXPERIMENT, 'qid': qid}, {})
        claim = jobs.claim(job_id)
        jobs.complete(job_id, claim['owner_token'], {'verdict': 'COMPLETE_CORRECT'})
    controller.write(tmp_path / 'local-config.json', {})
    (tmp_path / 'local-config.sha256').write_text(digest({}), encoding='ascii')
    inputs = {qid: SimpleNamespace(ordinal=index + 1, case=SimpleNamespace(gold='Gold answer'))
              for index, qid in enumerate(qids)}
    monkeypatch.setattr(preparation, 'frozen_judge_inputs', lambda _: (inputs, 'rubric', 'd' * 64))
    scope = stage / 'siblings'
    if tamper is not None:
        with pytest.raises(ValueError, match='parameter seam differs|prepared baseline binding|reviewed baseline'):
            preparation.prepare_siblings(tmp_path, proposal)
        assert not scope.exists()
        return
    preparation.prepare_siblings(tmp_path, proposal)
    plan = controller.read(scope / 'plan.json')
    assert controller.guard_plan(scope, readiness, siblings=True) == digest(plan)
    assert {row['identity']['candidate_id'] for row in plan['cases']} == {'candidate-PROMPT', 'candidate-PARAMETER'}
    assert len({row['identity']['qid'] for row in plan['cases']}) == 20


def test_relocated_controller_uses_existing_ledger_from_frozen_run(tmp_path, monkeypatch):
    from scripts.rsi_host_tools import f5_budget_policy as budget
    from rsik.events import digest

    existing = tmp_path / "old-host" / "original.sqlite"
    existing.parent.mkdir()
    existing.write_bytes(b"existing budget ledger")
    monkeypatch.setattr(budget, "UPLIFT_LEDGER", existing)
    run = tmp_path / "run"
    run.mkdir()
    config_path = run / "local-config.json"
    config_hash = run / "local-config.sha256"
    config = {"judge_ledger": str(existing)}
    config_path.write_text(json.dumps(config))
    config_hash.write_text(digest(config))
    assert budget.bound_run_ledger(run, expected_config_sha256=digest(config)) == existing
    new = tmp_path / "new-repo" / "new.sqlite"
    config["judge_ledger"] = str(new)
    config_path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="configuration changed"):
        budget.bound_run_ledger(run)
    config_hash.write_text(digest(config))
    with pytest.raises(ValueError, match="cumulative ledger required"):
        budget.bound_run_ledger(run)
    assert not new.exists() and existing.read_bytes() == b"existing budget ledger"
