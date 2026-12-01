"""Fake HTTP transport only: no credentials, network or real authorization artifacts."""
import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts/rsi_host_tools'))
import f5_descendant_proposer as proposer
from f5_provider_receipts import ReceiptLedger, RouteBinding, Rates
from rsik.events import EventLog
from scripts.prepare_rsi_local_latency_dev20 import write
from scripts.select_rsi_followup_parent import archive_verified_assessment, replay, validate_assessment
from test_f5_native_parent_selection import fixture as parent_fixture


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(proposer, 'ACTIVE_LEDGER', tmp_path / 'original-ledger.sqlite')
    candidate, assessment = parent_fixture('qualified-wire-parent', 30, 3)
    _, cohort, _ = validate_assessment(assessment, candidate)
    archive_verified_assessment(tmp_path, assessment, candidate)
    selection, parent = replay(tmp_path, cohort, 'PROMPT', 'QUALITY',
                               EventLog(tmp_path / 'events.sqlite').read())
    folder = tmp_path / 'stage1-prompt-parameter-next/selection'
    folder.mkdir(parents=True)
    write(folder / 'selection.json', selection)
    path = folder / 'parent.json'
    write(path, parent)
    pin = sha256(path.read_bytes()).hexdigest()
    # ACL behavior is covered separately; fake transport tests retain private bytes locally.
    def private(target):
        result = target / 'private-judge-responses'
        result.mkdir()
        return result
    monkeypatch.setattr(proposer, 'private_response_directory', private)
    return path, pin


def fake_options(tmp_path, setup):
    parent, pin = setup
    _, facts, body, _ = proposer.active_descendant_request_data(parent, pin)
    approval = {'schema': 'F5_ACTIVE_DESCENDANT_SINGLE_SEND_V1', 'approved': True,
        'request_sha256': proposer.digest(proposer.canonical(body)),
        'parent_artifact_sha256': pin, 'max_new_model_calls': 1}
    path = tmp_path / 'fake-test-only-approval.json'
    path.write_bytes(proposer.canonical(approval))
    ledger = tmp_path / 'original-ledger.sqlite'
    instance = ReceiptLedger(ledger, bindings=[RouteBinding(proposer.MODEL, proposer.ENDPOINT,
        proposer.DESTINATION, 'gpt_judge', Rates('0.50', '1'))])
    # Seed unrelated original history to ensure the live path preserves cumulative usage.
    permit = instance.begin('existing-history', model=proposer.MODEL, endpoint=proposer.ENDPOINT,
        destination=proposer.DESTINATION, request_bytes=b'old', input_tokens_bound=10, output_tokens_bound=10)
    instance.finish(permit, status='ok', usage={'input_tokens': 2, 'output_tokens': 2})
    proposal = {'hypothesis': 'Preserve supported coverage',
        'evidence': [{'path': 'valid_pairs', 'value': facts['valid_pairs']}],
        'delta': {'append_instruction': 'Preserve the distinctions supported by the retrieved evidence.'}}
    response = {'model': proposer.MODEL, 'status': 'completed', 'usage': {'input_tokens': 100, 'output_tokens': 100},
        'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(proposal)}]}]}
    return dict(parent_path=parent, parent_sha256=pin, ledger_path=ledger,
        run_live=True, authorization='Bearer FAKE-TEST-ONLY', operator_authorization=path,
        operator_authorization_sha256=sha256(path.read_bytes()).hexdigest()), response


def test_default_offline_never_constructs_wire(tmp_path, setup, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Offline must not send')
    path, pin = setup
    result = proposer.run_active(path, pin, tmp_path / 'offline', sender=forbidden)
    assert result['status'] == 'PREPARED_NO_SEND' and result['new_wire_count'] == 0
    assert (tmp_path / 'offline/request.json').is_file()
    assert not (tmp_path / 'offline/child-candidate.json').exists()


def test_cli_defaults_to_no_send_without_ledger_or_key(tmp_path, setup):
    path, pin = setup
    assert proposer.main(['--active', '--parent', str(path), '--parent-sha256', pin,
        '--output-dir', str(tmp_path / 'cli'), '--key-file', str(tmp_path / 'missing-key')]) == 0
    assert json.loads((tmp_path / 'cli/audit-receipt.json').read_bytes())['new_wire_count'] == 0


def test_valid_metered_child_and_cross_directory_replay(tmp_path, setup):
    options, body = fake_options(tmp_path, setup)
    calls = []
    def fake_send(request, **kwargs):
        calls.append(request.content)
        return httpx.Response(200, json=body)
    result = proposer.run_active(**options, output_dir=tmp_path / 'live', sender=fake_send)
    assert result['status'] == 'NATIVE_ACTIVE_CHILD_VALIDATED'
    assert result['new_wire_count'] == 1 and result['ledger_receipts'][0]['status'] == 'ok'
    assert len(json.loads((tmp_path / 'live/budget-after.json').read_bytes())['receipts']) == 2
    raw = Path(result['private_response']['absolute_path']).read_bytes()
    child = proposer.validate_active_descendant_response(options['parent_path'], options['parent_sha256'], raw,
        request_sha256=result['request_sha256'], response_schema_sha256=result['response_schema_sha256'],
        raw_response_sha256=result['response_sha256'], wire_id=result['wire_id'])
    assert json.loads((tmp_path / 'live/child-candidate.json').read_bytes()) == child
    with pytest.raises(FileExistsError):
        proposer.run_active(**options, output_dir=tmp_path / 'replay', sender=fake_send)
    assert len(calls) == 1


@pytest.mark.parametrize('fault', ['missing_usage', 'wrong_model', 'invalid_delta', 'http_error', 'timeout'])
def test_failure_retains_receipts_without_child(tmp_path, setup, fault):
    options, body = fake_options(tmp_path, setup)
    if fault == 'missing_usage':
        body.pop('usage')
    if fault == 'wrong_model':
        body['model'] = 'wrong-model'
    if fault == 'invalid_delta':
        body['output'][0]['content'][0]['text'] = '{}'
    def fake_send(request, **kwargs):
        if fault == 'timeout':
            raise httpx.ReadTimeout('fake transport timeout')
        return httpx.Response(500 if fault == 'http_error' else 200, json=body)
    result = proposer.run_active(**options, output_dir=tmp_path / 'failure', sender=fake_send)
    assert result['status'] == 'INVALID_OR_TECHNICAL_UNKNOWN'
    assert result['new_wire_count'] == 1
    assert not (tmp_path / 'failure/child-candidate.json').exists()
    assert (tmp_path / 'failure/budget-after.json').is_file()
    assert json.loads((tmp_path / 'failure/audit-receipt.json').read_bytes()) == result
    if fault != 'timeout':
        assert Path(result['private_response']['absolute_path']).is_file()


@pytest.mark.parametrize('field,value', [('request_sha256', 'f' * 64),
    ('parent_artifact_sha256', 'f' * 64), ('max_new_model_calls', True), ('approved', 1)])
def test_approval_must_match_exactly_before_send(tmp_path, setup, field, value):
    options, _ = fake_options(tmp_path, setup)
    approval_path = options['operator_authorization']
    approval = json.loads(approval_path.read_bytes())
    approval[field] = value
    approval_path.write_bytes(proposer.canonical(approval))
    options['operator_authorization_sha256'] = sha256(approval_path.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='Explicit approval'):
        proposer.run_active(**options, output_dir=tmp_path / 'denied', sender=lambda *a, **k: None)
    assert not (tmp_path / 'denied').exists()


def test_approval_pin_cannot_be_substituted(tmp_path, setup):
    options, _ = fake_options(tmp_path, setup)
    options['operator_authorization_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='SHA-256'):
        proposer.run_active(**options, output_dir=tmp_path / 'denied', sender=lambda *a, **k: None)
    assert not (tmp_path / 'denied').exists()


def test_missing_original_ledger_never_initializes_replacement(tmp_path, setup):
    options, _ = fake_options(tmp_path, setup)
    options['ledger_path'] = tmp_path / 'nonexistent-ledger.sqlite'
    with pytest.raises(ValueError, match='existing cumulative ledger'):
        proposer.run_active(**options, output_dir=tmp_path / 'denied', sender=lambda *a, **k: None)
    assert not options['ledger_path'].exists()


def test_existing_alternate_ledger_cannot_bypass_cumulative_budget(tmp_path, setup):
    options, _ = fake_options(tmp_path, setup)
    alternate = tmp_path / 'alternate-ledger.sqlite'
    alternate.write_bytes(options['ledger_path'].read_bytes())
    options['ledger_path'] = alternate
    with pytest.raises(ValueError, match='existing cumulative ledger'):
        proposer.run_active(output_dir=tmp_path / 'alternate', sender=lambda *args: pytest.fail('dispatched'), **options)
    assert not (tmp_path / 'alternate').exists()
    assert not (tmp_path / 'denied').exists()


def test_cumulative_cap_denial_never_dispatches(tmp_path, setup, monkeypatch):
    options, _ = fake_options(tmp_path, setup)
    original_snapshot = ReceiptLedger.snapshot
    # Restrict only the fake test ledger after validating its existing history.
    def restricted_snapshot(instance):
        value = original_snapshot(instance)
        instance.CAPS = dict(instance.CAPS, gpt_judge=Decimal('0.001'))
        return value
    monkeypatch.setattr(ReceiptLedger, 'snapshot', restricted_snapshot)
    calls = []
    result = proposer.run_active(**options, output_dir=tmp_path / 'denied',
                                sender=lambda *a, **k: calls.append(a))
    assert result['new_wire_count'] == 0 and calls == []
    assert result['status'] == 'INVALID_OR_TECHNICAL_UNKNOWN'
    assert not (tmp_path / 'denied/child-candidate.json').exists()
