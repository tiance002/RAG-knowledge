"""One frozen Prompt, top_k or fusion-weight candidate; preflight constructs no live host.

Run only in the staged kit on the approved host. Each live invocation owns one
fresh runtime directory with an already prepared exact Chroma copy. Existing
receipts are never resumed or overwritten. Billing remains experiment-wide.
An explicit serial retry may reuse only an untouched snapshot SQLite copy.
"""
import argparse
import asyncio
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from time import perf_counter
from urllib.parse import urlsplit

# The staged tools and frozen source remain read-only, including import caches.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import f5_live_selection_runner as baseline

BASE_FINGERPRINT = '403087418fe6cc6fecb2cccef3a2670cf74145e86cd711be55e111dabbb5817a'
PARENT_ID = 'E242E91A-DEV20-BASELINE-R2'


def file_sha(path):
    with path.open('rb') as stream:
        result = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def pinned_json(path, expected):
    if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
        raise ValueError('Explicit lowercase SHA-256 pin required')
    raw = Path(path).read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError('Artifact SHA-256 differs from approved pin')
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique_pairs)


def validate_candidate(candidate, base_request):
    required = {'candidate_id', 'arm', 'parent_id', 'change', 'base_configuration_fingerprint'}
    if not isinstance(candidate, dict) or not required <= candidate.keys() or set(candidate) - required - {'proposal_provenance'}:
        raise ValueError('Candidate fields differ from strict schema')
    candidate_id = candidate['candidate_id']
    if not isinstance(candidate_id, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', candidate_id) or candidate_id in ('BASELINE', PARENT_ID):
        raise ValueError('Invalid distinct candidate ID')
    if candidate['parent_id'] != PARENT_ID or candidate['base_configuration_fingerprint'] != BASE_FINGERPRINT:
        raise ValueError('Candidate is not based on authoritative E configuration')
    change = candidate['change']
    if not isinstance(change, dict):
        raise ValueError('Exactly one approved change required')
    if candidate['arm'] == 'PROMPT':
        if set(change) != {'prompt_addendum'} or not isinstance(change['prompt_addendum'], str) or not change['prompt_addendum'].strip():
            raise ValueError('PROMPT requires only nonempty prompt_addendum')
    elif candidate['arm'] == 'TOP_K':
        if set(change) != {'top_k'} or type(change['top_k']) is not int or not 1 <= change['top_k'] <= 100 or change['top_k'] == base_request['top_k']:
            raise ValueError('TOP_K requires only a changed integer in [1,100]')
    elif candidate['arm'] == 'PARAMETER':
        from f5_isolated_host import validate_parameter_change
        validate_parameter_change(change, base_request)
    else:
        raise ValueError('Only PROMPT, TOP_K and PARAMETER candidates are supported')
    if 'proposal_provenance' in candidate and not isinstance(candidate['proposal_provenance'], dict):
        raise ValueError('Proposal provenance must be an object')
    return dict(change)



def validate_descendant(candidate, parent, base_request, parent_sha256, selection_sha256):
    """Validate one cumulative same-direction development change against its root parent."""
    validate_candidate(parent, base_request)
    direction = parent['arm']
    if (direction not in ('PROMPT', 'PARAMETER') or candidate.get('arm') != direction
            or candidate.get('parent_id') != parent['candidate_id']
            or candidate.get('candidate_id') == parent['candidate_id']):
        raise ValueError('Expected a distinct same-direction direct descendant')
    root_form = dict(candidate, parent_id=PARENT_ID)
    change = validate_candidate(root_form, base_request)
    provenance = candidate.get('proposal_provenance', {})
    if (provenance.get('source') != 'NATIVE_F5_DESCENDANT_PROPOSER'
            or provenance.get('parent_candidate_sha256') != parent_sha256
            or provenance.get('parent_selection_sha256') != selection_sha256):
        raise ValueError('Descendant parent and selection pins differ')
    delta = provenance.get('proposed_delta')
    if not isinstance(delta, dict):
        raise ValueError('Expected explicit bounded descendant delta')
    if direction == 'PROMPT':
        append = delta.get('append_instruction')
        original = parent['change']['prompt_addendum']
        if (set(delta) != {'append_instruction'} or not isinstance(append, str)
                or not 1 <= len(append.strip()) <= 700 or len(original) + len(append) + 2 > 2600
                or append.strip() in original
                or re.search(r'\d|https?://|\b(?:DEV\w*|QA\w*|Gold|dataset|case[_ -]?id)\b', append, re.I)
                or change != {'prompt_addendum': original + '\n\n' + append.strip()}):
            raise ValueError('Descendant must preserve the exact inherited prompt and bounded delta')
    else:
        from f5_isolated_host import validate_parameter_change
        validate_parameter_change(delta, parent['change'])
        validate_parameter_change(delta, base_request)
        if change != delta:
            raise ValueError('Descendant fusion weights differ from proposed delta')
    return change


def load_descendant(candidate, base_request, direct_parent, direct_parent_sha256,
                    parent_selection, parent_selection_sha256):
    """Revalidate the content-addressed development selection and exact parent bytes."""
    parent_sha256 = direct_parent_sha256
    selection_sha256 = parent_selection_sha256
    parent = pinned_json(direct_parent, parent_sha256)
    selection = pinned_json(parent_selection, selection_sha256)
    path = Path(parent_selection).resolve(strict=True)
    required = {'schema', 'direction', 'supplied_archive_ids', 'eligible_archive_ids',
                'selected_archive_id', 'policy', 'development_only', 'formal_admitted', 'independent_holdout'}
    if (not isinstance(selection, dict) or set(selection) != required
            or selection.get('schema') != 'F5_DEV60_DEVELOPMENT_SELECTION_V1'
            or selection.get('development_only') is not True
            or selection.get('formal_admitted') is not False
            or selection.get('independent_holdout') is not False
            or path.parent.name != 'objects' or path.name != selection_sha256
            or selection.get('direction') not in ('PROMPT', 'PARAMETER')):
        raise ValueError('Expected exact content-addressed development parent selection')
    from scripts.rsi_candidates import get, canonical
    registry = path.parent.parent
    if (selection['policy'] != 'valid_pairs_desc/improvement_desc/archive_sha256_asc'
            or not isinstance(selection['supplied_archive_ids'], list)
            or not 1 <= len(selection['supplied_archive_ids']) <= 64
            or selection['supplied_archive_ids'] != sorted(set(selection['supplied_archive_ids']))
            or not isinstance(selection['eligible_archive_ids'], list)
            or not selection['eligible_archive_ids']
            or len(set(selection['eligible_archive_ids'])) != len(selection['eligible_archive_ids'])
            or not set(selection['eligible_archive_ids']) <= set(selection['supplied_archive_ids'])
            or selection['eligible_archive_ids'][0] != selection['selected_archive_id']):
        raise ValueError('Invalid frozen development selection membership')
    archive = json.loads(get(registry, selection['selected_archive_id']))
    assessment_raw = get(registry, archive['assessment'])
    assessment = json.loads(assessment_raw)
    report = json.loads(get(registry, archive['report']))
    if (archive.get('schema') != 'F5_DEV60_DEVELOPMENT_PARENT_V1'
            or archive.get('direction') != selection['direction']
            or archive.get('candidate_id') != parent['candidate_id']
            or archive.get('parent_id') != PARENT_ID
            or archive.get('candidate_bytes') != parent_sha256
            or archive.get('qa_config_sha256') != parent_sha256
            or archive.get('base_configuration_fingerprint') != BASE_FINGERPRINT
            or archive.get('development_only') is not True
            or archive.get('formal_admitted') is not False
            or archive.get('independent_holdout') is not False
            or get(registry, archive['candidate_bytes']) != Path(direct_parent).read_bytes()
            or canonical(report.get('candidate_decisions', {}).get(parent['candidate_id'])) != assessment_raw
            or report.get('schema') != 'F5_DEV60_R7_FOUR_ARM_REPORT_V1'
            or report.get('phase') != 60 or report.get('denominator_per_arm') != 60
            or report.get('model_calls_added') != 0
            or assessment.get('phase') != 'DEV60' or assessment.get('decision') != 'ADVANCE'
            or assessment.get('reason_codes') != []
            or assessment.get('expected_pairs') != 60 or assessment.get('observed_pairs') != 60
            or type(assessment.get('valid_pairs')) is not int or not 54 <= assessment['valid_pairs'] <= 60
            or assessment.get('missing_pairs') != 0
            or assessment.get('primary_effect', {}).get('paired_count') != assessment['valid_pairs']
            or type(assessment.get('primary_effect', {}).get('improvement')) not in (int, float)
            or not 0 < assessment['primary_effect']['improvement'] < float('inf')
            or archive.get('qualification') != 'NOT_ESTABLISHED_MIXED_BASELINE_REVIEW_ORIGINS'
            or assessment.get('formal_qualification') != archive['qualification']):
        raise ValueError('Direct parent differs from frozen development archive and assessment')
    return validate_descendant(candidate, parent, base_request, parent_sha256, selection_sha256)


def verify_baseline(receipt, inputs):
    _, _, request, scope, cases, *_ = inputs
    if (receipt.get('arm_id') != 'BASELINE' or receipt.get('evidence_mode') != 'LIVE_METERED'
            or receipt.get('status') != 'RETURNED' or receipt.get('errors') != []
            or receipt.get('configuration_fingerprint') != BASE_FINGERPRINT
            or receipt.get('snapshot_ready_sha256') != baseline.SNAPSHOT_SHA
            or receipt.get('case_id') != cases[0]['item_id']):
        raise ValueError('Authoritative baseline receipt mismatch')
    payload = receipt.get('request_payload', {})
    if (payload.get('kb_ids') != scope or payload.get('messages') != [{'role': 'user', 'content': cases[0]['question']}]
            or any(payload.get(key) != value for key, value in request.items())):
        raise ValueError('Baseline request/scope/order differs from measured inputs')
    if len(cases) != 20 or len({case['item_id'] for case in cases}) != 20:
        raise ValueError('Exactly 20 selected distinct cases required')


def validate_runtime(runtime_root, chroma, protected, reuse_runtime_db=False):
    if any(path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
           for selected in (Path(runtime_root), Path(chroma))
           for path in (selected, *selected.parents)):
        raise ValueError('Runtime symlinks are forbidden')
    root = Path(runtime_root).resolve(strict=True)
    chroma = Path(chroma).resolve(strict=True)
    for frozen in protected:
        frozen = Path(frozen).resolve()
        if root.is_relative_to(frozen) or frozen.is_relative_to(root):
            raise ValueError('Runtime overlaps a baseline/source/frozen root')
    if not root.is_dir() or chroma.parent != root or not chroma.is_dir():
        raise ValueError('Existing Chroma copy must be an immediate child of isolated runtime')
    allowed = {chroma, root / 'local.db'} if reuse_runtime_db else {chroma}
    if set(root.iterdir()) != allowed:
        raise ValueError('Fresh runtime required; existing output/SQL/receipts cannot be resumed')
    if any(path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
           for path in root.rglob('*')):
        raise ValueError('Runtime symlinks are forbidden')
    if reuse_runtime_db:
        if chroma.name != 'chroma':
            raise ValueError('Reusable runtime must contain chroma and local.db only')
        marker = pinned_json(baseline.SNAPSHOT / 'snapshot-ready.json', baseline.SNAPSHOT_SHA)
        expected_db_sha = marker['files']['local.db']['sha256']
        database = root / 'local.db'
        if (not database.is_file() or os.path.samefile(database, baseline.SNAPSHOT / 'local.db')
                or file_sha(database) != expected_db_sha
                or file_sha(baseline.SNAPSHOT / 'local.db') != expected_db_sha):
            raise ValueError('Reusable runtime SQLite differs from immutable snapshot')
    original = baseline.SNAPSHOT / 'chroma'
    if not original.is_dir():
        original = baseline.SNAPSHOT / 'chroma_db'
    expected = {path.relative_to(original).as_posix(): file_sha(path) for path in original.rglob('*') if path.is_file()}
    actual = {path.relative_to(chroma).as_posix(): file_sha(path) for path in chroma.rglob('*') if path.is_file()}
    if not expected or actual != expected:
        raise ValueError('Prepared Chroma copy differs from immutable snapshot')
    for path in chroma.rglob('*'):
        if path.is_file() and os.path.samefile(path, original / path.relative_to(chroma)):
            raise ValueError('Chroma copy must not share baseline inodes')
    return root, chroma


def write_json(path, value):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, default=str, sort_keys=True)
        stream.write('\n')


async def run_cases(directory, host, cases, scope, candidate, execution_attempt=None):
    for index, case in enumerate(cases, 1):
        started = perf_counter()
        attempt_options = {'attempt_id': execution_attempt} if execution_attempt is not None else {}
        result = await host.request_case(case['item_id'], candidate['candidate_id'], case['question'], scope,
                                         **attempt_options, **candidate['change'])
        result['end_to_end_seconds'] = perf_counter() - started
        reached = {urlsplit(row['endpoint']).path for row in result.get('observations', {}).get('provider', [])
                   if row.get('status') == 'METERED_RESPONSE' and 200 <= row.get('http_status', 0) < 300}
        result['successful_provider_paths'] = sorted(reached)
        routes = result.get('observations', {}).get('routes', [])
        route_verified = bool(routes) and all(route.get('mode') == 'DYNAMIC'
            and route.get('rule_version') == 'rule-router-v9-e-three-slots'
            and route.get('threshold') == 0.45 for route in routes)
        result['candidate_guard'] = {'candidate_id': candidate['candidate_id'], 'arm': candidate['arm'],
            'parent_id': candidate['parent_id'], 'change': candidate['change'],
            'base_configuration_fingerprint': candidate['base_configuration_fingerprint'],
            'actual_route_verified': route_verified}
        write_json(directory / f'{index:02}-case.json', result)
        if result['status'] == 'RETURNED' and not route_verified:
            raise RuntimeError('Returned candidate case did not use the authoritative E route')
        if index == 1 and (result['status'] != 'RETURNED' or not result.get('actual_external_calls')
                          or not {'/v1/embeddings', '/v1/rerank', '/v1/chat/completions'} <= reached):
            raise RuntimeError('First candidate case did not complete at metered live boundary')
    write_json(directory / 'case-files.json', {'files': {
        f'{index:02}-case.json': file_sha(directory / f'{index:02}-case.json')
        for index in range(1, len(cases) + 1)}, 'cases': len(cases),
        'candidate_id': candidate['candidate_id'], 'arm': candidate['arm'], 'parent_id': candidate['parent_id'],
        'change': candidate['change'], 'configuration_fingerprint': candidate['base_configuration_fingerprint'],
        'scope': 'DYNAMIC / RISK_E / 0.45'})
    write_json(directory / 'completion.json', {'state': 'ALL_CASES_RECORDED', 'case_count': len(cases)})


def attributed_usage(directory, shared_snapshot, candidate):
    """Select only observed wire IDs; shared experiment totals are not arm cost."""
    ledger = {row['wire_id']: row for row in shared_snapshot.get('receipts', [])}
    attributed, cases, missing = {}, [], []
    for path in sorted(directory.glob('[0-9][0-9]-case.json')):
        result = json.loads(path.read_bytes())
        wire_ids = [row['wire_id'] for row in result.get('observations', {}).get('provider', []) if 'wire_id' in row]
        for wire_id in wire_ids:
            if wire_id in attributed:
                raise RuntimeError('Wire ID attributed to multiple candidate observations')
            if wire_id not in ledger:
                missing.append(wire_id)
            attributed[wire_id] = ledger.get(wire_id)
        cases.append({'file': path.name, 'case_id': result.get('case_id'), 'wire_ids': wire_ids})
    rows = [row for row in attributed.values() if row is not None]
    budgets = {}
    for row in rows:
        budget = row['budget']
        entry = budgets.setdefault(budget, {'currency': row['currency'], 'charged': Decimal(0),
            'reserved': Decimal(0), 'input_tokens_known': 0, 'output_tokens_known': 0,
            'unknown_or_pending_wire_ids': [], 'missing_usage_wire_ids': []})
        if entry['currency'] != row['currency']:
            raise RuntimeError('Mixed currencies in one reviewed budget')
        entry['charged'] += Decimal(row['charged'])
        entry['reserved'] += Decimal(row['reserved'])
        if row['status'] in ('pending', 'unknown'):
            entry['unknown_or_pending_wire_ids'].append(row['wire_id'])
        usage = row.get('usage')
        if usage is None:
            entry['missing_usage_wire_ids'].append(row['wire_id'])
        else:
            entry['input_tokens_known'] += usage['input_tokens']
            entry['output_tokens_known'] += usage['output_tokens']
    return {'candidate_id': candidate['candidate_id'], 'arm': candidate['arm'],
        'scope': 'Only per-case observed wire_ids matched to shared central ledger; unknown charges retain ledger reservations',
        'recorded_case_count': len(cases), 'cases': cases, 'wire_count': len(attributed),
        'unmatched_wire_ids': missing, 'budget_totals': budgets, 'receipts': rows,
        'shared_ledger_receipt_count': len(ledger)}


async def execute(directory, root, chroma, candidate, inputs, execution_attempt=None, reuse_runtime_db=False):
    if reuse_runtime_db and execution_attempt != 'serial-attempt-3':
        raise ValueError('Clean runtime DB reuse requires the explicit serial retry')
    from f5_isolated_host import create_host
    router_file, router, request, scope, cases, bindings, runtime, aliases, auth = inputs
    wire = baseline.approved_wire(aliases, auth)
    host = None
    try:
        reuse_options = {'reuse_runtime_db': True} if reuse_runtime_db else {}
        host = create_host(baseline.RUN / 'source', baseline.SNAPSHOT, root / 'local.db', router_file,
            router, request, model_bindings=bindings, runtime_values=runtime, runtime_chroma_dir=chroma,
            mode='LIVE_METERED', metered_wire=wire,
            source_manifest_path=baseline.RUN / 'product-source.json',
            expected_source_manifest_sha256=baseline.PRODUCT_SHA,
            expected_configuration_fingerprint=BASE_FINGERPRINT, **reuse_options)
        attempt_options = {'execution_attempt': execution_attempt} if execution_attempt is not None else {}
        await run_cases(directory, host, cases, scope, candidate, **attempt_options)
    finally:
        if host is not None:
            await host.aclose()
        snapshot = wire.ledger.snapshot()
        write_json(directory / 'final-ledger.json', snapshot)
        write_json(directory / 'candidate-usage.json', attributed_usage(directory, snapshot, candidate))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--candidate-sha256', required=True)
    parser.add_argument('--baseline-receipt', type=Path, required=True)
    parser.add_argument('--baseline-receipt-sha256', required=True)
    parser.add_argument('--runtime-root', type=Path, required=True)
    parser.add_argument('--chroma-copy', type=Path, required=True)
    parser.add_argument('--run-live', action='store_true')
    parser.add_argument('--execution-attempt', choices=['serial-attempt-3'])
    parser.add_argument('--reuse-clean-runtime-db', action='store_true')
    args = parser.parse_args(argv)
    if args.reuse_clean_runtime_db and args.execution_attempt is None:
        parser.error('--reuse-clean-runtime-db requires an explicit --execution-attempt')
    candidate = pinned_json(args.candidate, args.candidate_sha256)
    receipt = pinned_json(args.baseline_receipt, args.baseline_receipt_sha256)
    inputs = baseline.measure_inputs()
    validate_candidate(candidate, inputs[2])
    verify_baseline(receipt, inputs)
    protected = [baseline.SNAPSHOT, baseline.RUN / 'baseline-working', baseline.RECEIPT_DIR,
                 baseline.RUN / 'source', baseline.PRODUCTION_DB.parent, args.baseline_receipt.parent]
    root, chroma = validate_runtime(args.runtime_root, args.chroma_copy, protected,
                                    reuse_runtime_db=args.reuse_clean_runtime_db)
    if not args.run_live:
        print(json.dumps({'state': 'CANDIDATE_INPUTS_VERIFIED', 'candidate_id': candidate['candidate_id'],
                          'captured_cases': len(inputs[4]), 'actual_model_calls': 0}))
        return 0
    os.umask(0o077)
    directory = root / 'receipts'
    directory.mkdir()
    write_json(directory / 'launch.json', {'candidate': candidate, 'candidate_path': str(args.candidate.resolve()),
        'candidate_sha256': args.candidate_sha256, 'baseline_receipt': str(args.baseline_receipt.resolve()),
        'baseline_receipt_sha256': args.baseline_receipt_sha256,
        'selected_cases': inputs[4], 'scope_ids': inputs[3], 'base_request': inputs[2],
        'runtime_root': str(root), 'chroma_copy': str(chroma),
        'execution_attempt': args.execution_attempt or 'attempt-1',
        'reuse_runtime_db': args.reuse_clean_runtime_db,
        'runner_additional_retries': 0, 'product_additional_retries': 2,
        'retry_scope': 'Runner adds zero retries; inherited product retry loop permits two additional attempts'})
    with (directory / 'product.stdout.log').open('x', encoding='utf-8') as out, \
            (directory / 'product.stderr.log').open('x', encoding='utf-8') as err:
        try:
            with redirect_stdout(out), redirect_stderr(err):
                asyncio.run(execute(directory, root, chroma, candidate, inputs,
                                    execution_attempt=args.execution_attempt,
                                    reuse_runtime_db=args.reuse_clean_runtime_db))
        except Exception as error:
            write_json(directory / 'failure-type.json', {'error_type': type(error).__name__})
            raise
    print(json.dumps({'state': 'CANDIDATE_RECEIPTS_WRITTEN', 'path': str(directory)}))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(json.dumps({'state': 'FAILED_CLOSED', 'error_type': type(error).__name__}))
        sys.exit(1)
