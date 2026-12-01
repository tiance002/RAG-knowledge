"""Pinned DEV60 addon baseline harness. Default no-send; no Gold or raw questions in stdout."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

sys.dont_write_bytecode = True
import f5_live_selection_runner as baseline
import f5_candidate_runner as shared
from f5_candidate_runner import BASE_FINGERPRINT, file_sha, pinned_json, validate_runtime


def ensure(condition, message):
    if not condition:
        raise ValueError(message)


def pinned_question_bytes(path, expected_sha256):
    ensure(isinstance(expected_sha256, str) and re.fullmatch('[0-9a-f]{64}', expected_sha256),
           'Explicit runtime question SHA256 required')
    raw = Path(path).read_bytes()
    ensure(baseline.digest(raw) == expected_sha256, 'Runtime question source SHA256 mismatch')
    return raw


def load_addon(manifest_path, manifest_sha256, questions_path, questions_sha256):
    """Bind nested IDs to original ECS JSONL bytes and pinned frozen first20."""
    manifest = pinned_json(manifest_path, manifest_sha256)
    raw = pinned_question_bytes(questions_path, questions_sha256)
    source = [json.loads(line) for line in raw.splitlines() if line.strip()]
    rows = manifest.get('rows', [])
    ensure(manifest.get('status') == 'NESTED_DEVELOPMENT_PANELS_FROZEN_MEASUREMENT_PENDING'
           and manifest.get('larger_dev200_is_independent_holdout') is False,
           'Expected frozen nested development manifest')
    ensure(len(source) == len(rows) == 200 and len({r['item_id'] for r in source}) == 200
           and len({r['item_id'] for r in rows}) == 200, 'Expected exact 200 unique source identities')
    ensure({r['source_index'] for r in rows} == set(range(200)), 'Source ordinal mapping not bijective')
    ensure(sum(r.get('historical_gold_or_source_flag') is True for r in rows) == 12,
           'Expected explicit 12 review-required population rows')
    for ordinal, row in enumerate(rows, 1):
        phase = 20 if ordinal <= 20 else 60 if ordinal <= 60 else 200
        ensure(type(row.get('source_index')) is int and row.get('ordinal') == ordinal
               and type(row.get('first_stage')) is int and row['first_stage'] == phase,
               'Nested phase or ordinal mismatch')
        original = source[row['source_index']]
        ensure(original.get('item_id') == row.get('item_id')
               and isinstance(original.get('question'), str) and original['question'].strip(),
               'Original runtime source identity or question mismatch')
        ensure(type(row.get('historical_gold_or_source_flag')) is bool,
               'Explicit review flag required')
        ensure(phase == 200 or row['historical_gold_or_source_flag'] is False,
               'Review-required row cannot silently enter initial60')
    for phase in (20, 60, 200):
        members = [r for r in rows if r['first_stage'] <= phase]
        ensure({lang: sum(r.get('language') == lang for r in members) for lang in ('zh', 'en')}
               == {'zh': phase // 2, 'en': phase // 2}, 'Nested language balance mismatch')
    marker = pinned_json(baseline.SNAPSHOT / 'snapshot-ready.json', baseline.SNAPSHOT_SHA)
    first20_path = baseline.SNAPSHOT / 'selected-runtime-questions.json'
    first20 = pinned_json(first20_path, marker['files']['selected-runtime-questions.json']['sha256'])
    binding_path = baseline.SNAPSHOT / 'snapshot-input-binding.json'
    binding = pinned_json(binding_path, marker['files']['snapshot-input-binding.json']['sha256'])
    ensure(binding.get('dataset_sha256') == questions_sha256, 'Runtime source differs from frozen snapshot')
    ensure(len(first20) == 20, 'Frozen first20 count mismatch')
    for selected, old in zip(rows[:20], first20):
        original = source[selected['source_index']]
        ensure(old.get('item_id') == selected['item_id'] and old.get('question') == original['question'],
               'First20 question or identity differs from frozen inputs')
        for record in (old, original):
            if 'index' in record:
                ensure(str(record['index']) == str(selected['source_index']), 'First20 source index mismatch')
    addon = tuple({'ordinal': row['ordinal'], 'source_index': row['source_index'],
                   'item_id': row['item_id'], 'question': source[row['source_index']]['question']}
                  for row in rows[20:60])
    ensure(len(addon) == 40, 'Expected exact addon40')
    return addon, {'manifest_sha256': manifest_sha256, 'runtime_questions_sha256': questions_sha256,
                   'snapshot_ready_sha256': baseline.SNAPSHOT_SHA, 'first20_reused_count': 20,
                   'addon_count': 40, 'ordinal_start': 21, 'ordinal_end': 60,
                   'historical_fixed_context_replay_is_exact_full_chain_baseline': False}



def load_arm(args):
    """Pin the existing candidate identity; no model credential lookup occurs here."""
    if args.candidate is None:
        ensure(not any((args.candidate_sha256, args.baseline_receipt, args.baseline_receipt_sha256,
                        args.code_source, args.code_source_manifest, args.code_source_manifest_sha256)),
               'Candidate options require a pinned candidate')
        return {'candidate': None, 'arm_id': 'BASELINE', 'arm': 'BASELINE',
                'config_sha256': BASE_FINGERPRINT, 'request_change': {},
                'source_root': baseline.RUN / 'source',
                'source_manifest': baseline.RUN / 'product-source.json',
                'source_manifest_sha256': baseline.PRODUCT_SHA}
    ensure(args.candidate_sha256 and args.baseline_receipt and args.baseline_receipt_sha256,
           'Candidate and original baseline receipt pins required')
    candidate = pinned_json(args.candidate, args.candidate_sha256)
    receipt = pinned_json(args.baseline_receipt, args.baseline_receipt_sha256)
    reference = baseline.file_json(baseline.REFERENCE)
    base_request = dict(reference['config_body'], stream=True)
    frozen20 = baseline.file_json(baseline.SNAPSHOT / 'selected-runtime-questions.json')
    shared.verify_baseline(receipt, (None, None, base_request, reference['scope_ids'], frozen20))
    arm = candidate.get('arm')
    source_root = baseline.RUN / 'source'
    source_manifest = baseline.RUN / 'product-source.json'
    source_sha = baseline.PRODUCT_SHA
    if arm == 'CODE':
        ensure(args.code_source and args.code_source_manifest and args.code_source_manifest_sha256,
               'CODE requires pinned source and source manifest')
        import f5_code_candidate_runner as code
        code.validate_candidate(candidate)
        source_root, _ = code.verify_code_source(candidate, args.code_source,
                                                 args.code_source_manifest, args.code_source_manifest_sha256)
        source_manifest, source_sha = args.code_source_manifest, args.code_source_manifest_sha256
        change = {}
    else:
        ensure(not any((args.code_source, args.code_source_manifest, args.code_source_manifest_sha256)),
               'Source override is reserved for CODE')
        change = shared.validate_candidate(candidate, base_request)
    return {'candidate': candidate, 'arm_id': candidate['candidate_id'], 'arm': arm,
            'config_sha256': args.candidate_sha256, 'request_change': change,
            'source_root': source_root, 'source_manifest': source_manifest,
            'source_manifest_sha256': source_sha}

def validate_receipt_directory(directory, runtime_root, protected):
    directory = Path(directory)
    ensure(not directory.exists(), 'Receipt directory must be new; completed receipts cannot be resumed')
    for path in (directory, *directory.parents):
        ensure(not path.is_symlink() and not (hasattr(path, 'is_junction') and path.is_junction()),
               'Receipt directory symlinks forbidden')
    resolved = directory.resolve()
    for frozen in [runtime_root, *protected]:
        frozen = Path(frozen).resolve()
        ensure(not resolved.is_relative_to(frozen) and not frozen.is_relative_to(resolved),
               'Receipt directory overlaps scratch or frozen input')
    ensure(directory.parent.is_dir(), 'Existing receipt parent required')
    return resolved


def atomic_json(path, value, *, replace=False):
    """Durable, exclusive final receipt publication; replace applies only to own state file."""
    path = Path(path)
    temporary = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, default=str, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def strict_result_errors(result):
    errors = []
    if (result.get('status') != 'RETURNED' or result.get('errors') != []
            or result.get('http_status') != 200 or result.get('evidence_mode') != 'LIVE_METERED'
            or result.get('configuration_fingerprint') != BASE_FINGERPRINT
            or result.get('snapshot_ready_sha256') != baseline.SNAPSHOT_SHA):
        errors.append('Live baseline result identity/completion failed')
    observations = result.get('observations', {})
    routes = observations.get('routes', [])
    if not routes or not all(route.get('mode') == 'DYNAMIC' and route.get('threshold') == 0.45
                            and route.get('rule_version') == 'rule-router-v9-e-three-slots'
                            and route.get('enabled') is True
                            and 'FALLBACK' not in str(route.get('reason', '')).upper() for route in routes):
        errors.append('Actual DYNAMIC/RISK_E/0.45 route absent or fallback')
    providers = observations.get('provider', [])
    reached = {urlsplit(row.get('endpoint', '')).path for row in providers
               if row.get('status') == 'METERED_RESPONSE' and 200 <= row.get('http_status', 0) < 300}
    if not {'/v1/embeddings', '/v1/rerank', '/v1/chat/completions'} <= reached:
        errors.append('Full-chain metered provider paths missing')
    allowed_usage_unknown = {row.get('wire_id') for row in providers
        if row.get('model') == baseline.RERANK
        and urlsplit(row.get('endpoint', '')).path == '/v1/rerank'
        and row.get('status') == 'METERED_RESPONSE' and 200 <= row.get('http_status', 0) < 300
        and isinstance(row.get('receipt'), dict) and row['receipt'].get('status') == 'unknown'
        and row['receipt'].get('usage') is None and row.get('wire_id')}
    if not result.get('actual_external_calls') or set(result.get('unknown_wire_ids', [])) - allowed_usage_unknown:
        errors.append('External calls absent or unsettled outside expected reranker usage UNKNOWN')
    if any(row.get('status') != 'METERED_RESPONSE' or not 200 <= row.get('http_status', 0) < 300
           or not isinstance(row.get('receipt'), dict)
           or (row['receipt'].get('status') != 'ok' and row.get('wire_id') not in allowed_usage_unknown)
           for row in providers):
        errors.append('Provider failure/fallback or unresolved billing receipt')
    events = result.get('events', [])
    if (not events or events[-1].get('event') != 'done'
            or sum(event.get('event') == 'done' for event in events) != 1
            or any('error' in event.get('event', '').lower() or 'fallback' in event.get('event', '').lower()
                   for event in events)
            or not any(event.get('event') == 'answer_chunk' and event.get('data', {}).get('content') for event in events)):
        errors.append('Incomplete/error/fallback answer SSE')
    return errors, sorted(reached)


async def run_cases(directory, host, cases, scope, attempt_id, max_inflight=1, *, panel_sha256, arm_spec=None):
    arm_spec = arm_spec or {'arm_id': 'BASELINE', 'config_sha256': BASE_FINGERPRINT, 'request_change': {}}
    ensure(type(max_inflight) is int and 1 <= max_inflight <= 40, 'max_inflight outside [1,40]')
    if max_inflight > 1:
        ensure(getattr(host, 'supports_parallel_cases', False) is True
               and getattr(host, 'max_inflight', 0) >= max_inflight,
               'Parallel host capability does not match requested max_inflight')
    ensure([case.get('ordinal') for case in cases] == list(range(21, 61))
           and len({case.get('item_id') for case in cases}) == 40, 'Expected exact ordered addon40')
    semaphore = asyncio.Semaphore(max_inflight)

    async def one(case):
        ordinal = case['ordinal']
        state_path = directory / f'{ordinal:02}-state.json'
        identity = {'ordinal': ordinal, 'case_id': case['item_id'], 'attempt_id': attempt_id, 'phase': 'dev60-addon',
                    'arm_id': arm_spec['arm_id'], 'config_sha256': arm_spec['config_sha256'], 'panel_sha256': panel_sha256}
        published = False
        try:
            async with semaphore:
                atomic_json(state_path, {**identity, 'state': 'RUNNING'}, replace=True)
                started = perf_counter()
                result = await host.request_case(case['item_id'], arm_spec['arm_id'], case['question'], scope,
                                                 attempt_id=attempt_id, phase='dev60-addon',
                                                 **arm_spec['request_change'])
                result['end_to_end_seconds'] = perf_counter() - started
                ensure(result.get('case_id') == case['item_id'] and result.get('arm_id') == arm_spec['arm_id'],
                       'Returned case identity differs from scheduled addon')
                result.update({key: identity[key] for key in ('ordinal', 'config_sha256', 'panel_sha256')})
                result['nested_panel_identity'] = identity
                errors, reached = strict_result_errors(result)
                result['successful_provider_paths'] = reached
                result['dev60_guard'] = {'errors': errors, 'complete': not errors}
                atomic_json(directory / f'{ordinal:02}-case.json', result)
                published = True
                atomic_json(state_path, {**identity, 'state': 'RETURNED' if not errors else 'FAILED_CLOSED'}, replace=True)
                ensure(not errors, 'Addon case failed strict live baseline completion')
        except BaseException as error:
            if not published:
                state = 'CANCELLED' if isinstance(error, asyncio.CancelledError) else 'FAILED_CLOSED'
                atomic_json(directory / f'{ordinal:02}-case.json',
                            {**identity, 'status': state, 'error_type': type(error).__name__,
                             'completion_unknown': True})
                atomic_json(state_path, {**identity, 'state': state}, replace=True)
            raise

    for case in cases:
        atomic_json(directory / f"{case['ordinal']:02}-state.json",
                    {'ordinal': case['ordinal'], 'case_id': case['item_id'], 'attempt_id': attempt_id, 'state': 'PENDING'})
    tasks = [asyncio.create_task(one(case)) for case in cases]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    failed = any(task.cancelled() or task.exception() is not None for task in done)
    if failed:
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        atomic_json(directory / 'completion.json', {'state': 'FAILED', 'case_count': len(cases),
                    'attempt_id': attempt_id, 'arm_id': arm_spec['arm_id'], 'config_sha256': arm_spec['config_sha256'],
                    'panel_sha256': panel_sha256, 'partial_receipts_preserved': True})
        raise RuntimeError('Addon baseline failed; partial/pending/cancelled receipts preserved')
    await asyncio.gather(*tasks)
    atomic_json(directory / 'case-files.json', {'cases': len(cases), 'files': {
        f"{case['ordinal']:02}-case.json": file_sha(directory / f"{case['ordinal']:02}-case.json") for case in cases}})
    atomic_json(directory / 'completion.json', {'state': 'COMPLETED', 'case_count': len(cases),
                                              'arm_id': arm_spec['arm_id'], 'config_sha256': arm_spec['config_sha256'],
                                              'panel_sha256': panel_sha256,
                                              'attempt_id': attempt_id, 'ordinal_start': 21, 'ordinal_end': 60})


async def wait_for_start_barrier(directory, barrier, timeout_seconds, identity):
    """No ledger/SQLite transaction is opened while waiting for controller release."""
    barrier = Path(barrier)
    ensure(barrier.is_absolute() and timeout_seconds > 0, 'Absolute bounded start barrier required')
    ensure(not barrier.is_symlink(), 'Barrier symlink forbidden')
    atomic_json(directory / 'ready.json', {**identity, 'state': 'READY_AT_START_BARRIER',
                                         'barrier': str(barrier)})
    started = perf_counter()
    while not barrier.exists():
        ensure(perf_counter() - started < timeout_seconds, 'Start barrier timeout; no provider calls started')
        await asyncio.sleep(0.1)
    ensure(barrier.is_file() and not barrier.is_symlink() and barrier.stat().st_size == 0,
           'Start barrier release must be an empty regular file')


async def execute(directory, root, chroma, cases, inputs, attempt_id, max_inflight, panel_sha256, arm_spec, start_barrier=None, barrier_timeout_seconds=300, retrieval_lock=None):
    from f5_isolated_host import create_host
    router_file, router, request, scope, first20, bindings, runtime, aliases, auth = inputs
    ensure(router.get('RAG_MODEL_ROUTER_MODE') == 'DYNAMIC'
           and router.get('RAG_MODEL_ROUTER_SELECTION_POLICY') == 'RISK_E'
           and router.get('RAG_MODEL_ROUTER_THRESHOLD') == '0.45', 'Authoritative E route required')
    wire = baseline.approved_wire(aliases, auth)
    host = None
    try:
        parallel = {'max_inflight': max_inflight} if max_inflight > 1 else {}
        if arm_spec['arm'] == 'CODE':
            import f5_code_candidate_runner as code
            code.verify_code_source(arm_spec['candidate'], arm_spec['source_root'],
                                    arm_spec['source_manifest'], arm_spec['source_manifest_sha256'])
        elif arm_spec['candidate'] is not None:
            shared.validate_candidate(arm_spec['candidate'], request)
        host = create_host(arm_spec['source_root'], baseline.SNAPSHOT, root / 'local.db', router_file,
                           router, request, model_bindings=bindings, runtime_values=runtime,
                           runtime_chroma_dir=chroma, mode='LIVE_METERED', metered_wire=wire,
                           source_manifest_path=arm_spec['source_manifest'],
                           expected_source_manifest_sha256=arm_spec['source_manifest_sha256'],
                           expected_configuration_fingerprint=BASE_FINGERPRINT, reuse_runtime_db=True, **parallel)
        if max_inflight > 1:
            ensure(getattr(host, 'supports_parallel_cases', False) is True
                   and getattr(host, 'max_inflight', 0) >= max_inflight, 'Parallel host capability missing')
        if retrieval_lock is not None:
            import f5_retrieval_admission
            f5_retrieval_admission.install(host, Path(retrieval_lock))
        if start_barrier is not None:
            await wait_for_start_barrier(directory, start_barrier, barrier_timeout_seconds,
                                        {'arm_id': arm_spec['arm_id'], 'attempt_id': attempt_id,
                                         'config_sha256': arm_spec['config_sha256'], 'panel_sha256': panel_sha256})
        await run_cases(directory, host, cases, scope, attempt_id, max_inflight, panel_sha256=panel_sha256, arm_spec=arm_spec)
    finally:
        if host is not None:
            await host.aclose()
        snapshot = wire.ledger.snapshot()
        atomic_json(directory / 'final-ledger.json', snapshot)
        usage_identity = arm_spec['candidate'] or {'candidate_id': 'BASELINE', 'arm': 'BASELINE', 'parent_id': shared.PARENT_ID}
        atomic_json(directory / 'arm-usage.json', shared.attributed_usage(directory, snapshot, usage_identity))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--runtime-questions', type=Path, required=True)
    parser.add_argument('--runtime-questions-sha256', required=True)
    parser.add_argument('--runtime-root', type=Path, required=True)
    parser.add_argument('--chroma-copy', type=Path, required=True)
    parser.add_argument('--receipt-dir', type=Path, required=True)
    parser.add_argument('--attempt-id', default='dev60-' + uuid4().hex)
    parser.add_argument('--max-inflight', type=int, default=1)
    for name in ('candidate', 'baseline-receipt', 'code-source', 'code-source-manifest'):
        parser.add_argument('--' + name, type=Path)
    for name in ('candidate-sha256', 'baseline-receipt-sha256', 'code-source-manifest-sha256'):
        parser.add_argument('--' + name)
    parser.add_argument('--start-barrier', type=Path)
    parser.add_argument('--barrier-timeout-seconds', type=float, default=300)
    parser.add_argument('--retrieval-lock', type=Path)
    parser.add_argument('--run-live', action='store_true')
    args = parser.parse_args(argv)
    ensure(re.fullmatch(r'dev60-[A-Za-z0-9_-]{8,80}', args.attempt_id), 'Safe distinct dev60 attempt ID required')
    ensure(1 <= args.max_inflight <= 40, 'max_inflight outside [1,40]')
    for control in (args.start_barrier, args.retrieval_lock):
        ensure(control is None or control.is_absolute(), 'Barrier/lock control path must be absolute')
    ensure(args.barrier_timeout_seconds > 0, 'Positive barrier timeout required')
    cases, binding = load_addon(args.manifest, args.manifest_sha256,
                                args.runtime_questions, args.runtime_questions_sha256)
    arm_spec = load_arm(args)
    protected = [baseline.SNAPSHOT, baseline.RUN / 'source', baseline.PRODUCTION_DB.parent,
                 args.manifest, args.runtime_questions, baseline.RECEIPT_DIR, arm_spec['source_root'],
                 arm_spec['source_manifest']]
    protected.extend(path for path in (args.candidate, args.baseline_receipt) if path is not None)
    root, chroma = validate_runtime(args.runtime_root, args.chroma_copy, protected, reuse_runtime_db=True)
    directory = validate_receipt_directory(args.receipt_dir, root, protected)
    ensure(directory.name == arm_spec['arm_id'], 'Receipt directory basename must preserve exact arm candidate_id')
    if not args.run_live:
        print(json.dumps({**binding, 'state': 'DEV60_ADDON_INPUTS_VERIFIED_NO_SEND',
                          'actual_model_calls': 0, 'max_inflight': args.max_inflight,
                          'arm_id': arm_spec['arm_id'], 'config_sha256': arm_spec['config_sha256']}))
        return 0
    inputs = baseline.measure_inputs()
    if args.baseline_receipt is not None:
        shared.verify_baseline(pinned_json(args.baseline_receipt, args.baseline_receipt_sha256), inputs)
    os.umask(0o077)
    directory.mkdir(mode=0o700)
    atomic_json(directory / 'launch.json', {**binding, 'attempt_id': args.attempt_id,
                'max_inflight': args.max_inflight, 'command_argv': list(sys.argv if argv is None else argv),
                'arm_id': arm_spec['arm_id'], 'arm': arm_spec['arm'],
                'config_sha256': arm_spec['config_sha256'], 'candidate': arm_spec['candidate'],
                'start_barrier': str(args.start_barrier) if args.start_barrier else None,
                'retrieval_lock': str(args.retrieval_lock) if args.retrieval_lock else None,
                'source_manifest_sha256': arm_spec['source_manifest_sha256'], 'scope': 'DYNAMIC/RISK_E/0.45'})
    try:
        with (directory / 'product.stdout.log').open('x', encoding='utf-8') as out, \
                (directory / 'product.stderr.log').open('x', encoding='utf-8') as err:
            with redirect_stdout(out), redirect_stderr(err):
                asyncio.run(execute(directory, root, chroma, cases, inputs, args.attempt_id, args.max_inflight, args.manifest_sha256, arm_spec, args.start_barrier,
                                    args.barrier_timeout_seconds, args.retrieval_lock))
    except Exception as error:
        atomic_json(directory / 'failure.json', {'state': 'FAILED_CLOSED', 'error_type': type(error).__name__})
        if not (directory / 'completion.json').exists():
            atomic_json(directory / 'completion.json', {'state': 'FAILED', 'arm_id': arm_spec['arm_id'],
                        'config_sha256': arm_spec['config_sha256'], 'panel_sha256': args.manifest_sha256,
                        'attempt_id': args.attempt_id, 'error_type': type(error).__name__})
        raise
    print(json.dumps({'state': 'DEV60_ADDON_RECEIPTS_WRITTEN', 'case_count': 40, 'path': str(directory)}))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(json.dumps({'state': 'FAILED_CLOSED', 'error_type': type(error).__name__}))
        sys.exit(1)
