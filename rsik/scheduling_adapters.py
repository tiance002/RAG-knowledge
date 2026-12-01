"""Explicit scheduler adapters; this module never enables a native provider send.

``offline_fixture_factory`` exercises the scheduler contract with labelled fixtures.
``make_controlled_qa_adapter`` reuses the guarded F2 product worker, whose only
simulated boundary is its provider. Neither supplies model-quality evidence.
Production Responses transport and F5 host scripts are deliberately not wrapped:
the former is a credential-bearing subprocess, the latter has no stable callable
contract. A future live adapter requires a separately authorized dispatch path.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()


async def _fixture_call(job, context, role, request, result):
    """Use the same fenced call boundary while making zero external requests."""
    request = deepcopy(request)

    async def transport(actual_request):
        if actual_request != request:
            raise ValueError('fixture request changed across dispatch boundary')
        return {**deepcopy(result), 'provider_request_id': 'fixture-' + _digest(request),
                'usage': None, 'receipt': {'evidence_mode': 'OFFLINE_SCHEDULER_FIXTURE',
                'actual_external_calls': 0, 'role': role, 'request_sha256': _digest(request)}}

    return await context.call_provider(role + ':' + job['job_id'], request, transport)


def offline_fixture_factory():
    """Return trusted, deterministic QA/Judge/Control/role fixtures, never models.

    QA payload supports ``answer`` and ``sse``; Judge supports
    ``fixture_verdict``. These are fixture outputs, never inferred grades.
    An omitted Judge verdict remains UNKNOWN and Control remains INCONCLUSIVE.
    """
    async def qa(job, context):
        fixture = deepcopy(job['payload'].get('qa', {}))
        answer = fixture.get('answer', '')
        sse = fixture.get('sse', [])
        if not isinstance(answer, str) or not isinstance(sse, (str, list)):
            raise ValueError('fixture QA requires a string answer and string/list SSE')
        return await _fixture_call(job, context, 'qa', fixture,
            {'answer': answer, 'answer_sha256': _digest(answer), 'sse': sse,
             'evidence_mode': 'OFFLINE_SCHEDULER_FIXTURE'})

    async def judge(job, context):
        payload = deepcopy(job['payload'])
        prior = job['inputs']['qa_result']
        if payload['binding']['answer_sha256'] != _digest(prior['answer']):
            raise ValueError('Judge answer binding mismatch')
        verdict = payload.get('judge', {}).get('fixture_verdict', 'UNKNOWN')
        if verdict not in ('COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT', 'UNKNOWN', 'INCOMPLETE'):
            raise ValueError('invalid fixture verdict')
        return await _fixture_call(job, context, 'judge', payload,
            {'verdict': verdict, 'evidence_mode': 'OFFLINE_SCHEDULER_FIXTURE'})

    async def control(job, context):
        cases = job.get('inputs', {}).get('cases', [])
        return {'decision': 'INCONCLUSIVE', 'evidence_mode': 'OFFLINE_SCHEDULER_FIXTURE',
                'case_count': len(cases), 'actual_external_calls': 0,
                'reason': 'Synthetic wiring evidence does not establish model quality.'}

    async def role(job, context):
        return await _fixture_call(job, context, 'role', job['payload'],
                                   {'status': 'FIXTURE_RETURNED'})

    return {'qa': qa, 'judge': judge, 'control': control, 'role': role}


def _controlled_executor():
    # The existing scripts use sibling imports. Resolve only repository-local
    # modules and restore sys.path after loading rather than depending on cwd.
    scripts = Path(__file__).resolve().parents[1] / 'scripts'
    module_path = scripts / 'rsi_quality_execute.py'
    spec = importlib.util.spec_from_file_location('_rsik_controlled_quality_execute', module_path)
    module = importlib.util.module_from_spec(spec)
    original_path = list(sys.path)
    try:
        sys.path.insert(0, str(scripts))
        spec.loader.exec_module(module)
        importlib.import_module('rsi_quality_controlled_worker')
    finally:
        sys.path[:] = original_path
    return module.execute_controlled_artifact


def make_controlled_qa_adapter(*, product_root, source_fingerprint, inputs_path,
                               artifact, output_dir):
    """Bind trusted F2 inputs once; run real product QA with its offline guard.

    Source approval, isolated output, source hashes, artifact allowlist, SSE and
    provider-stub receipts remain owned and checked by the existing executor.
    Each job runs one frozen panel and selects its exact qid/repeat; this is a
    compatibility seam, not an optimized production QA transport.
    """
    product_root = Path(product_root).resolve()
    inputs_path = Path(inputs_path).resolve()
    output_dir = Path(output_dir).resolve()
    fingerprint, candidate = deepcopy(source_fingerprint), deepcopy(artifact)
    inputs_digest = hashlib.sha256(inputs_path.read_bytes()).hexdigest()

    async def qa(job, context):
        if hashlib.sha256(inputs_path.read_bytes()).hexdigest() != inputs_digest:
            raise ValueError('Controlled QA frozen inputs changed')
        request = job['payload']['qa']
        qid, repeat_id = request['qid'], request.get('repeat_id', 1)
        frozen_inputs = json.loads(inputs_path.read_text(encoding='utf-8-sig'))
        if sum(case['qid'] == qid for case in frozen_inputs['cases']) != 1:
            raise ValueError('Controlled QA qid is not unique in frozen inputs')
        if type(repeat_id) is not int or repeat_id != 1:
            raise ValueError('Controlled scheduler QA supports exactly repeat_id=1')
        executor = _controlled_executor()
        destination = output_dir / ('qa-' + _digest(job['job_id']))
        worker = await asyncio.to_thread(executor, deepcopy(candidate), inputs_path,
            destination, product_root=product_root, source_fingerprint=deepcopy(fingerprint), repeat=1)
        if (worker.get('exit_code') != 0 or worker.get('status') != 'RETURNED'
                or worker.get('evidence_mode') != 'OFFLINE_PROVIDER_STUB'
                or worker.get('actual_external_calls') != 0):
            raise ValueError('Controlled QA did not return complete offline evidence')
        rows = [row for row in worker['records']
                if row['qid'] == qid and row['repeat_id'] == repeat_id]
        if len(rows) != 1 or rows[0].get('status') != 'RETURNED':
            raise ValueError('Controlled QA requires exactly one returned matching record')
        row = rows[0]
        raw_path = Path(row['raw_record']).resolve(strict=True)
        if not raw_path.is_relative_to(destination.resolve()):
            raise ValueError('Controlled QA raw record escapes job output')
        raw = json.loads(raw_path.read_text(encoding='utf-8-sig'))
        if (raw.get('case_id') != qid or raw.get('repeat_id') != repeat_id
                or raw.get('answer') != row['answer'] or not isinstance(raw.get('raw_sse'), str)):
            raise ValueError('Controlled QA raw SSE/answer identity mismatch')
        return {'answer': row['answer'], 'answer_sha256': _digest(row['answer']),
                'sse': raw['raw_sse'], 'receipt': worker,
                'evidence_mode': 'OFFLINE_PROVIDER_STUB', 'actual_external_calls': 0}

    return qa


def make_pair_gate_control_adapter(*, phase, objective, row_builder, final_panel_size=None):
    """Bind an existing F5 gate to an explicit trusted result-to-row projection.

    The projector must return the upstream gate's actual paired-row schema;
    scheduler completion or fixture verdicts never imply pair compatibility.
    """
    from .f5_pair_gate import adjudicate_pairs
    frozen_objective = deepcopy(objective)

    async def control(job, context):
        rows = row_builder(deepcopy(job['inputs']['cases']))
        return adjudicate_pairs(phase=phase, rows=rows,
            objective=deepcopy(frozen_objective), final_panel_size=final_panel_size)

    return control
