"""Run independent QA cases and retry only settled, explicitly degraded results."""
import asyncio
from pathlib import Path
from time import perf_counter

from f5_live_selection_runner import RERANK
from rsik.panel_dispatch import dispatch_cases
from rsik.panel_resume import publish_carried_receipt


def phase_binding(phase):
    """Stable selection identity shared by launch, resume, and terminal receipts."""
    definitions = {20: ('initial20', 1), 60: ('dev60-addon', 21), 200: ('dev200-addon', 61)}
    if type(phase) is not int or phase not in definitions:
        raise ValueError('Expected phase20, phase60 or phase200')
    label, start = definitions[phase]
    return {'panel_phase': phase, 'phase': label, 'ordinal_start': start, 'ordinal_end': phase}



def validate_case_selection(cases, phase, frozen_addon_ordinals=None):
    """Require the exact prevalidated cohort before host or receipt IO."""
    selection = phase_binding(phase)
    expected = list(range(selection['ordinal_start'], selection['ordinal_end'] + 1))
    if frozen_addon_ordinals is not None:
        if (phase != 200 or not isinstance(frozen_addon_ordinals, (list, tuple))
                or not 90 <= len(frozen_addon_ordinals) <= 140
                or any(type(ordinal) is not int or not 61 <= ordinal <= 200
                       for ordinal in frozen_addon_ordinals)):
            raise ValueError('Expected frozen phase200 addon90..140 original ordinals')
        expected = list(frozen_addon_ordinals)
        if expected != sorted(set(expected)):
            raise ValueError('Frozen addon ordinals must be sorted unique')
    if ([case['ordinal'] for case in cases] != expected
            or any(type(case['ordinal']) is not int for case in cases)
            or len({case['item_id'] for case in cases}) != len(cases)):
        raise ValueError('Expected exact ordered phase selection')
    return selection


def may_retry(result):
    observations = result.get('observations', {})
    if result.get('http_status') != 200 or observations.get('transport_denials'):
        return False
    events = result.get('events', [])
    if not events or events[-1].get('event') != 'done':
        return False
    done = events[-1].get('data', {})
    deadline = any(item.get('metrics', {}).get('retrieval_deadline_exhausted') is True
                   for item in observations.get('retrieval', []))
    if not deadline or done.get('generation_status') != 'NOT_RUN':
        return False
    permitted_usage_unknown = set()
    for row in observations.get('provider', []):
        receipt = row.get('receipt') or {}
        if row.get('status') != 'METERED_RESPONSE' or row.get('http_status') != 200:
            return False
        if receipt.get('status') == 'ok':
            continue
        if (row.get('model') == RERANK and receipt.get('status') == 'unknown'
                and isinstance(row.get('wire_id'), str)):
            permitted_usage_unknown.add(row['wire_id'])
        else:
            return False
    return not (set(result.get('unknown_wire_ids', [])) - permitted_usage_unknown)


async def run_cases(directory, host, cases, scope, attempt_id, max_inflight, *,
                    panel_sha256, arm_spec, atomic_json, strict_result_errors, file_sha,
                    capacity_limit, execution_sha256, recovery=None, phase=60,
                    frozen_addon_ordinals=None):
    selection = validate_case_selection(cases, phase, frozen_addon_ordinals)
    if max_inflight > 1 and (not host.supports_parallel_cases or host.max_inflight < max_inflight):
        raise ValueError('Parallel host capability missing')
    carried, prior_count, remaining = recovery or ({}, 0, cases)
    execution_binding = {'execution_sha256': execution_sha256, **selection}
    guard_key = 'stage_execution_guard' if phase == 200 else 'dev60_guard'
    semaphore = asyncio.Semaphore(max_inflight)
    attempts_dir = directory / 'attempts'
    attempts_dir.mkdir(mode=0o700)

    async def run_one(case):
        ordinal = case['ordinal']
        stem = f'{ordinal:02d}'
        identity = {'ordinal': ordinal, 'case_id': case['item_id'], 'attempt_id': attempt_id,
                    'arm_id': arm_spec['arm_id'],
                    'config_sha256': arm_spec['config_sha256'], 'panel_sha256': panel_sha256,
                    **execution_binding}
        state = directory / f'{stem}-state.json'
        async with semaphore:
            atomic_json(state, {**identity, 'state': 'RUNNING'}, replace=True)
            if phase == 200:
                identity.update(review_required=case['review_required'],
                                scoring_status='REVIEW_REQUIRED' if case['review_required'] else 'UNSCORED')
            history = []
            final = None
            for sequence in range(1, 4):
                label = f'{attempt_id}-try{sequence}'
                started = perf_counter()
                try:
                    result = await host.request_case(case['item_id'], arm_spec['arm_id'], case['question'],
                                                     scope, attempt_id=label, phase=selection['phase'],
                                                     **arm_spec['request_change'])
                except Exception as error:
                    final = {**identity, 'status': 'FAILED_CLOSED', 'error_type': type(error).__name__,
                             'completion_unknown': True, guard_key: {'complete': False}}
                    break
                result['end_to_end_seconds'] = perf_counter() - started
                if (result.get('case_id'), result.get('arm_id')) != (case['item_id'], arm_spec['arm_id']):
                    raise ValueError('Returned result identity mismatch')
                errors, paths = strict_result_errors(result)
                result.update({key: identity[key] for key in ('ordinal', 'config_sha256', 'panel_sha256', 'execution_sha256',
                                                            'panel_phase', 'phase', 'ordinal_start', 'ordinal_end')})
                result['nested_panel_identity'] = {**identity, 'wire_attempt_id': label}
                if phase == 200:
                    result.update(review_required=identity['review_required'], scoring_status=identity['scoring_status'])
                result['successful_provider_paths'] = paths
                result[guard_key] = {'errors': errors, 'complete': not errors}
                artifact = attempts_dir / f'{stem}-try{sequence}.json'
                atomic_json(artifact, result)
                history.append({'wire_attempt_id': label, 'sha256': file_sha(artifact),
                                'end_to_end_seconds': result['end_to_end_seconds'],
                                'complete': not errors,
                                'wire_ids': [entry['wire_id'] for entry in result.get('observations', {}).get('provider', [])
                                             if 'wire_id' in entry]})
                final = result
                if not errors or not may_retry(result) or capacity_limit() == 0:
                    break
            complete = final[guard_key]['complete']
            final['qa_attempt_history'] = history
            final['qa_total_observed_attempt_seconds'] = sum(entry.get('end_to_end_seconds', 0) for entry in history)
            atomic_json(directory / f'{stem}-case.json', final)
            atomic_json(state, {**identity, 'state': 'RETURNED' if complete else 'FAILED_CLOSED'}, replace=True)
            return complete

    for name, receipt_bytes in carried.items():
        publish_carried_receipt(directory, name, receipt_bytes)
    for case in remaining:
        atomic_json(directory / f"{case['ordinal']:02d}-state.json",
                    {'ordinal': case['ordinal'], 'case_id': case['item_id'], 'state': 'PENDING',
                     'attempt_id': attempt_id, 'arm_id': arm_spec['arm_id'],
                     'config_sha256': arm_spec['config_sha256'], 'panel_sha256': panel_sha256,
                     **execution_binding})
    outcomes, pending = await dispatch_cases(remaining, run_one, capacity_limit)
    completed = prior_count + sum(outcomes)
    files = {path.name: file_sha(path) for path in sorted(directory.glob('*-case.json'))}
    atomic_json(directory / 'case-files.json', {'cases': len(files), 'files': files})
    atomic_json(directory / 'completion.json',
                {'state': 'COMPLETED' if completed == len(cases) else 'FAILED',
                 'case_count': len(cases), 'valid_case_count': completed,
                 'cases_all_attempted': not pending,
                 'case_files_sha256': file_sha(directory / 'case-files.json'),
                 'carried_case_count': len(carried), **execution_binding,
                 'pending_ordinals': [case['ordinal'] for case in pending],
                 'capacity_paused': bool(pending),
                 'arm_id': arm_spec['arm_id'], 'config_sha256': arm_spec['config_sha256'],
                 'panel_sha256': panel_sha256, 'attempt_id': attempt_id})
