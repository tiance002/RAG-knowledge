"""Offline adapter proof for candidate-only prompt pilot dispatch."""
import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pytest

from rsik.events import digest
from rsik import scheduling_local_f5 as local


def save(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture(params=[None, 60])
def pilot_adapter(tmp_path, monkeypatch, request):
    snapshot = tmp_path / 'snapshot'
    (snapshot / 'chroma').mkdir(parents=True)
    seed = snapshot / 'chroma/index.bin'
    seed.write_bytes(b'offline snapshot')
    save(snapshot / 'snapshot-ready.json', {'files': {
        'chroma/index.bin': {'sha256': local._file_hash(seed)}}})
    save(tmp_path / 'local-config.json', {'snapshot_ws_path': str(snapshot)})
    candidate_id = 'F5-PROMPT-123456789abc'
    scope_pin = 'a' * 64
    rows = [{'identity': {'experiment_id': 'f5-local-prompt-pilot-' + candidate_id.lower(),
             'round_id': 'r1', 'candidate_id': candidate_id, 'stage': 'prompt-pilot-dev20',
             'qid': qid, 'repeat_id': '1'},
             'qa': {'arm': 'PROMPT', 'ordinal': ordinal,
                    'prompt_pilot_scope_sha256': scope_pin, 'prompt_pilot_id': candidate_id},
             'judge': {'gold_sha256': 'b' * 64, 'rubric_sha256': 'c' * 64,
                       'judge_prompt_sha256': 'd' * 64}}
            for ordinal, qid in enumerate(('pilot-q1', 'pilot-q2'), 1)]
    if request.param == 60:
        for row in rows:
            row['identity']['experiment_id'] += '-dev60'
            row['identity']['stage'] = 'prompt-pilot-dev60'
            row['qa']['prompt_pilot_size'] = 60
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': rows}
    save(tmp_path / 'plan.json', plan)
    (tmp_path / 'live-enabled').touch()
    monkeypatch.setenv('RSI_F5_LOCAL_RUN', str(tmp_path))
    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', digest(plan))
    monkeypatch.setenv('RSI_F5_PLAN_PATH', str(tmp_path / 'plan.json'))
    monkeypatch.setattr(local, '_windows_path', str)
    jobs = [{'job_id': str(index + 1) * 64, 'attempt_no': 1,
             'identity': deepcopy(row['identity']),
             'payload': {'qa': deepcopy(row['qa']), 'judge': deepcopy(row['judge']),
                         'live_plan_sha256': digest(plan)}} for index, row in enumerate(rows)]
    attempt_ids = [f"{job['job_id'][:16]}-a1" for job in jobs]
    for slot, job in enumerate(jobs):
        job['wave'] = {'id': 'offline-pilot-wave', 'slot': slot, 'attempt_ids': attempt_ids}
    return tmp_path, local.local_factory(), jobs, scope_pin, candidate_id


@pytest.mark.parametrize("restore_in_host", [False, True])
def test_two_prompt_pilot_slots_keep_scope_timeout_and_separate_chroma(pilot_adapter, monkeypatch, restore_in_host):
    root, adapter, jobs, scope_pin, candidate_id = pilot_adapter
    commands = []
    monkeypatch.setenv("RSI_F5_RESTORE_IN_HOST", "1" if restore_in_host else "0")

    async def fake_runner(name, arguments, attempt, *, before_launch=None):
        assert name == 'f5_local_live_qa.py'
        assert arguments[0] == '--command'
        command = json.loads(Path(arguments[1]).read_bytes())
        commands.append(command)
        assert ("--restore-chroma-in-host" in arguments) is restore_in_host
        assert "restore_chroma_in_host" not in command
        if restore_in_host:
            assert before_launch is None
        else:
            assert before_launch is not None
            await before_launch()
        receipt = attempt / 'qa-receipt.json'
        save(receipt, {'case_id': command['qid'], 'status': 'RETURNED',
                       'events': [{'event': 'answer_chunk', 'data': {'content': 'Offline answer'}}]})
        return {'receipt_path': str(receipt), 'receipt_sha256': local._file_hash(receipt)}

    monkeypatch.setattr(local, '_runner', fake_runner)
    receipt_reads = {}
    original_read_bytes = Path.read_bytes

    def count_receipt_reads(path):
        if path.name == 'qa-receipt.json':
            receipt_reads[path] = receipt_reads.get(path, 0) + 1
        return original_read_bytes(path)

    monkeypatch.setattr(Path, 'read_bytes', count_receipt_reads)

    async def run_wave():
        return await asyncio.gather(*(adapter['qa'](job, None) for job in jobs))

    results = asyncio.run(run_wave())
    assert {command['qid'] for command in commands} == {'pilot-q1', 'pilot-q2'}
    assert {command['prompt_pilot_scope_sha256'] for command in commands} == {scope_pin}
    assert {command['prompt_pilot_id'] for command in commands} == {candidate_id}
    assert {command['timeout_seconds'] for command in commands} == {30}
    assert {command['arm_id'] for command in commands} == {'PROMPT'}
    assert {command.get('prompt_pilot_size') for command in commands} == {jobs[0]['payload']['qa'].get('prompt_pilot_size')}
    assert {Path(command['working_chroma_dir']) for command in commands} == {
        root / 'chroma/PROMPT', root / 'chroma/PROMPT-slot2'}
    for slot_name in ('PROMPT', 'PROMPT-slot2'):
        index = root / 'chroma' / slot_name / 'index.bin'
        if restore_in_host:
            assert not index.exists()
        else:
            assert index.read_bytes() == b'offline snapshot'
    assert all(result['answer'] == 'Offline answer' for result in results)
    assert len(receipt_reads) == 2 and set(receipt_reads.values()) == {1}
    assert not (root / 'events.sqlite').exists()


def test_provider_judge_rejected_before_runner_or_attempt_artifact(pilot_adapter, monkeypatch):
    root, adapter, jobs, _, _ = pilot_adapter

    async def forbidden_runner(*args, **kwargs):
        pytest.fail('Prompt pilot must never dispatch a provider Judge')

    monkeypatch.setattr(local, '_runner', forbidden_runner)
    for job in jobs:
        with pytest.raises(ValueError, match='Prompt pilot grades must be imported from Codex'):
            asyncio.run(adapter['judge'](job, None))
    assert not (root / 'launcher').exists()
    assert not (root / 'barriers').exists()
    assert not (root / 'events.sqlite').exists()


@pytest.mark.parametrize("tools, requested, expected", [
    (None, None, True),
    (str(Path(__file__).resolve().parents[2] / "scripts/rsi_host_tools"), None, True),
    ("D:\\RSI-local\\local-f5-tools\\", None, True),
    ("D:/custom/older-tools", None, False),
    (None, "0", False),
    ("D:/custom/older-tools", "1", True),
    ("D:/custom/older-tools", "0", False),
])
def test_host_restore_mode_respects_rollback_and_custom_tools(monkeypatch, tools, requested, expected):
    for key, value in (("RSI_F5_HOST_TOOLS", tools), ("RSI_F5_RESTORE_IN_HOST", requested)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    assert local._restore_in_host() is expected
