"""Pinned single-file CODE candidate; default preflight makes no provider calls.

The source manifest's commit denotes the formal ancestor, not candidate approval.
candidate_identity independently binds the controller proposal to the full files.
"""
import argparse
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import f5_candidate_runner as shared
from f5_isolated_host import verify_source_manifest

baseline = shared.baseline
APPROVED_PATH = 'backend/app/services/grounded_generation.py'
IDENTITY_KEYS = {'candidate_id', 'arm', 'parent_id', 'base_configuration_fingerprint', 'change'}


def validate_candidate(candidate):
    if (not isinstance(candidate, dict) or not IDENTITY_KEYS <= candidate.keys()
            or set(candidate) - IDENTITY_KEYS - {'validation_proof'}):
        raise ValueError('CODE candidate fields differ from strict schema')
    identity = candidate['candidate_id']
    if (not isinstance(identity, str) or not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,79}', identity)
            or identity in ('BASELINE', shared.PARENT_ID)):
        raise ValueError('Invalid distinct CODE candidate ID')
    if (candidate['arm'] != 'CODE' or candidate['parent_id'] != shared.PARENT_ID
            or candidate['base_configuration_fingerprint'] != shared.BASE_FINGERPRINT):
        raise ValueError('CODE candidate differs from authoritative base identity')
    change = candidate['change']
    if (not isinstance(change, dict)
            or set(change) != {'path', 'base_blob_sha256', 'candidate_blob_sha256'}
            or change['path'] != APPROVED_PATH):
        raise ValueError('Only the approved grounded generation file may change')
    for key in ('base_blob_sha256', 'candidate_blob_sha256'):
        if not isinstance(change[key], str) or not re.fullmatch('[0-9a-f]{64}', change[key]):
            raise ValueError('CODE full-file SHA-256 pin required')
    if change['base_blob_sha256'] == change['candidate_blob_sha256']:
        raise ValueError('CODE patch must change the approved file')
    if 'validation_proof' in candidate and not isinstance(candidate['validation_proof'], dict):
        raise ValueError('Validation proof must be an object')


def verify_full_inventory(root, manifest):
    root = Path(root).resolve(strict=True)
    files = manifest['files']
    if not files:
        raise ValueError('Empty full source inventory')
    for name, expected in files.items():
        parts = PurePosixPath(name)
        if (parts.is_absolute() or '..' in parts.parts or '\\' in name
                or parts.as_posix() != name or not re.fullmatch('[0-9a-f]{64}', expected)):
            raise ValueError('Invalid full source inventory path/hash')
    actual = {}
    for path in root.rglob('*'):
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError('Full source inventory escapes source root')
        if path.is_file():
            actual[path.relative_to(root).as_posix()] = shared.file_sha(path)
    if actual != files:
        raise ValueError('Full source inventory/bytes differs from pinned manifest')
    return root


def verify_code_source(candidate, source_root, manifest_path, manifest_sha256):
    validate_candidate(candidate)
    base_path = baseline.RUN / 'product-source.json'
    base = shared.pinned_json(base_path, baseline.PRODUCT_SHA)
    manifest = shared.pinned_json(manifest_path, manifest_sha256)
    verify_source_manifest(baseline.RUN / 'source', base_path, baseline.PRODUCT_SHA)
    verify_full_inventory(baseline.RUN / 'source', base)
    if (set(manifest) != set(base) | {'candidate_identity'}
            or manifest['candidate_identity'] != candidate):
        raise ValueError('CODE manifest candidate identity/schema mismatch')
    for key in set(base) - {'files', 'archive_sha256'}:
        if manifest[key] != base[key]:
            raise ValueError('CODE manifest formal ancestor provenance mismatch')
    if not isinstance(manifest['archive_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', manifest['archive_sha256']):
        raise ValueError('CODE archive SHA-256 required')
    if not isinstance(manifest['files'], dict) or set(manifest['files']) != set(base['files']):
        raise ValueError('CODE manifest must preserve the exact base file set')
    changed = {name for name in base['files'] if base['files'][name] != manifest['files'][name]}
    change = candidate['change']
    if (changed != {APPROVED_PATH} or base['files'][APPROVED_PATH] != change['base_blob_sha256']
            or manifest['files'][APPROVED_PATH] != change['candidate_blob_sha256']):
        raise ValueError('CODE manifest differs from approved patch old/new hashes')
    root = verify_full_inventory(source_root, manifest)
    base_root = (baseline.RUN / 'source').resolve(strict=True)
    if root.is_relative_to(base_root) or base_root.is_relative_to(root):
        raise ValueError('CODE source must be separate from frozen base source')
    verified = verify_source_manifest(root, manifest_path, manifest_sha256)
    return root, verified


async def execute(directory, root, chroma, candidate, inputs, source_root, manifest_path, manifest_sha256):
    from f5_isolated_host import create_host
    # Recheck full byte pins immediately before constructing the isolated host.
    verify_code_source(candidate, source_root, manifest_path, manifest_sha256)
    router_file, router, request, scope, cases, bindings, runtime, aliases, auth = inputs
    wire = baseline.approved_wire(aliases, auth)
    host = None
    try:
        host = create_host(source_root, baseline.SNAPSHOT, root / 'local.db', router_file,
            router, request, model_bindings=bindings, runtime_values=runtime, runtime_chroma_dir=chroma,
            mode='LIVE_METERED', metered_wire=wire, source_manifest_path=manifest_path,
            expected_source_manifest_sha256=manifest_sha256,
            expected_configuration_fingerprint=shared.BASE_FINGERPRINT)
        # Shared runner sends change as ChatRequest kwargs. CODE changes source only.
        request_candidate = dict(candidate, change={})
        await shared.run_cases(directory, host, cases, scope, request_candidate)
    finally:
        if host is not None:
            await host.aclose()
        snapshot = wire.ledger.snapshot()
        shared.write_json(directory / 'final-ledger.json', snapshot)
        usage = shared.attributed_usage(directory, snapshot, candidate)
        usage['code_candidate_identity'] = candidate
        shared.write_json(directory / 'candidate-usage.json', usage)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('candidate', 'baseline-receipt', 'runtime-root', 'chroma-copy', 'code-source', 'code-source-manifest'):
        parser.add_argument('--' + flag, type=Path, required=True)
    for flag in ('candidate-sha256', 'baseline-receipt-sha256', 'code-source-manifest-sha256'):
        parser.add_argument('--' + flag, required=True)
    parser.add_argument('--run-live', action='store_true')
    args = parser.parse_args(argv)
    candidate = shared.pinned_json(args.candidate, args.candidate_sha256)
    receipt = shared.pinned_json(args.baseline_receipt, args.baseline_receipt_sha256)
    source, verified = verify_code_source(candidate, args.code_source, args.code_source_manifest,
                                           args.code_source_manifest_sha256)
    inputs = baseline.measure_inputs()
    shared.verify_baseline(receipt, inputs)
    protected = [baseline.SNAPSHOT, baseline.RUN / 'baseline-working', baseline.RECEIPT_DIR,
        baseline.RUN / 'source', source, baseline.PRODUCTION_DB.parent, args.baseline_receipt.parent,
        args.code_source_manifest, args.candidate]
    root, chroma = shared.validate_runtime(args.runtime_root, args.chroma_copy, protected)
    if not args.run_live:
        print(json.dumps({'state': 'CODE_CANDIDATE_INPUTS_VERIFIED', 'candidate_id': candidate['candidate_id'],
            'captured_cases': len(inputs[4]), 'actual_model_calls': 0,
            'source_manifest_sha256': verified['source_manifest_sha256']}))
        return 0
    os.umask(0o077)
    directory = root / 'receipts'
    directory.mkdir()
    shared.write_json(directory / 'launch.json', {'candidate': candidate,
        'candidate_path': str(args.candidate.resolve()), 'candidate_sha256': args.candidate_sha256,
        'baseline_receipt': str(args.baseline_receipt.resolve()),
        'baseline_receipt_sha256': args.baseline_receipt_sha256,
        'code_source': str(source), 'code_source_manifest': str(args.code_source_manifest.resolve()),
        'code_source_manifest_sha256': args.code_source_manifest_sha256,
        'base_source_manifest_sha256': baseline.PRODUCT_SHA,
        'selected_cases': inputs[4], 'scope_ids': inputs[3], 'base_request': inputs[2],
        'runtime_root': str(root), 'chroma_copy': str(chroma),
        'runner_additional_retries': 0, 'product_additional_retries': 2,
        'retry_scope': 'Runner adds zero retries; inherited product retry loop permits two additional attempts'})
    with (directory / 'product.stdout.log').open('x', encoding='utf-8') as out, \
            (directory / 'product.stderr.log').open('x', encoding='utf-8') as err:
        try:
            with redirect_stdout(out), redirect_stderr(err):
                asyncio.run(execute(directory, root, chroma, candidate, inputs, source,
                    args.code_source_manifest, args.code_source_manifest_sha256))
        except Exception as error:
            shared.write_json(directory / 'failure-type.json', {'error_type': type(error).__name__})
            raise
    print(json.dumps({'state': 'CODE_CANDIDATE_RECEIPTS_WRITTEN', 'path': str(directory)}))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(json.dumps({'state': 'FAILED_CLOSED', 'error_type': type(error).__name__}))
        sys.exit(1)
