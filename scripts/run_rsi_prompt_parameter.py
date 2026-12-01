"""Fail-closed Windows entry point for the frozen initial sibling batch.

Default execution is read-only preflight. Approval documents are external inputs;
this controller never creates them. Interrupted/failed phases require independent
receipt reconciliation, rather than a second provider dispatch.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys

from rsik.events import digest
from scripts.rsi_host_tools.f5_budget_policy import bound_run_ledger
from scripts.prepare_rsi_prompt_parameter import sibling_parameter_artifact


BATCH = {'proposal_initial': 1, 'baseline_qa': 2, 'sibling_qa': 40,
         'judge_initial_max': 42, 'reruns_previous_baselines': 0,
         'qa_concurrency': 2, 'judge_concurrency_max': 4, 'confirmed_timeout_retries': 2}
BASELINE = 'f5-local-followup-baseline-r1'
SIBLINGS = 'f5-local-followup-siblings-r1'
HOST_TOOLS = Path(os.environ.get('RSI_F5_HOST_TOOLS',
    str(Path(__file__).resolve().parent / 'rsi_host_tools')))
METRICS_REPORTER = HOST_TOOLS / 'report_prompt_parameter_metrics.py'


def read(path):
    return json.loads(Path(path).read_bytes())


def file_hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def write(path, value, *, exclusive=False):
    with Path(path).open('x' if exclusive else 'w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        import os
        os.fsync(stream.fileno())


def pinned(path, expected):
    if not expected or file_hash(path) != expected:
        raise ValueError(f'Pinned file changed: {path}')
    return read(path)


def proposer_parameter_args(root, receipt):
    filename, arm = sibling_parameter_artifact(receipt)
    if arm == 'TOP_K':
        return filename, []
    path = Path(receipt['baseline_receipt'])
    if not path.is_absolute() or path.is_symlink() or not path.resolve(strict=True).is_relative_to(root.resolve()):
        raise ValueError('Fusion baseline receipt escaped the frozen run')
    expected = receipt['baseline_receipt_sha256']
    pinned(path, expected)
    return filename, ['--parameter-seam', 'fusion_weights', '--baseline-receipt', str(path),
                      '--baseline-receipt-sha256', expected]


def guard_plan(directory, readiness, *, siblings):
    plan = read(directory / 'plan.json')
    if digest(plan) != (directory / 'plan.sha256').read_text().strip():
        raise ValueError('Plan canonical hash changed')
    scope = read(directory / 'scope.json')
    qids = [row['qid'] for row in readiness['baseline_gaps']]
    if siblings:
        qids = [row['qid'] for row in readiness['reuse_candidates']] + qids
    arms = ('PROMPT', 'PARAMETER') if siblings else ('BASELINE',)
    expected = Counter((arm, qid) for arm in arms for qid in qids)
    entries = plan['cases']
    actual = Counter((entry['qa']['arm'], entry['identity']['qid']) for entry in entries)
    experiment = SIBLINGS if siblings else BASELINE
    scope_key = 'followup_siblings_scope_sha256' if siblings else 'followup_baseline_scope_sha256'
    if (len(qids) != (20 if siblings else 2) or len(set(qids)) != len(qids)
            or len(entries) != (40 if siblings else 2) or actual != expected
            or scope['qids'] != qids or scope['experiment_id'] != experiment
            or scope['readiness_sha256'] != file_hash(directory.parent / 'readiness-r2.json')
            or plan['mode'] != 'LOCAL_LIVE_F5'):
        raise ValueError('Plan differs from the exact frozen initial cohort')
    for entry in entries:
        identity, qa = entry['identity'], entry['qa']
        candidate = scope['candidates'][qa['arm']]['candidate_id'] if siblings else 'BASELINE'
        if (identity['experiment_id'] != experiment or identity['candidate_id'] != candidate
                or qa.get(scope_key) != file_hash(directory / 'scope.json')):
            raise ValueError('Plan identity or scope binding changed')
    if siblings:
        for candidate in scope['candidates'].values():
            pinned(candidate['artifact_path'], candidate['sha256'])
    return digest(plan)


def preflight(root, repo):
    directory = root / 'stage1-prompt-parameter-next'
    manifest_path = directory / 'dispatch-manifest.json'
    manifest = read(manifest_path)
    if (manifest['schema'] != 'F5_PROMPT_PARAMETER_NATIVE_DISPATCH_V1'
            or manifest['state'] != 'AWAITING_BATCH_APPROVAL'
            or manifest['batch'] != BATCH or manifest['direction_scope'] != ['PROMPT', 'PARAMETER']
            or manifest['new_provider_calls'] != 0 or manifest['source_production_action'] is not None):
        raise ValueError('Unexpected dispatch manifest or batch')
    for key in ('readiness', 'selection', 'proposal_request', 'proposal_no_send_receipt',
                'baseline_fill_scope', 'baseline_fill_plan'):
        pinned(manifest[key]['path'], manifest[key]['sha256'])
    prepared = read(directory / 'proposer-native-no-send/audit-receipt.json')
    if sibling_parameter_artifact(prepared)[1] == 'PARAMETER':
        if (Path(manifest['proposal_no_send_receipt']['path']).resolve()
                != (directory / 'proposer-native-no-send/audit-receipt.json').resolve()
                or manifest['proposal_request']['sha256'] != prepared['request_sha256']):
            raise ValueError('Dispatch manifest does not bind the prepared fusion proposal')
        proposer_parameter_args(root, prepared)
    for tool in manifest['tools']:
        pinned_path = repo / Path(tool['path'].replace('\\', '/'))
        if file_hash(pinned_path) != tool['sha256']:
            raise ValueError(f'Dispatch tool changed: {pinned_path}')
    readiness = read(directory / 'readiness-r2.json')
    baseline_pin = guard_plan(directory / 'baseline-fill', readiness, siblings=False)
    if baseline_pin != manifest['baseline_fill_plan_canonical_sha256']:
        raise ValueError('Baseline plan manifest binding changed')
    config_pin = (root / 'local-config.sha256').read_text().strip()
    if digest(read(root / 'local-config.json')) != config_pin:
        raise ValueError('Local configuration changed')
    return {'status': 'PREFLIGHT_ONLY', 'new_provider_calls': 0, 'batch': BATCH,
            'dispatch_manifest_sha256': file_hash(manifest_path), 'config_sha256': config_pin}


def authorize(root, approval, approval_sha256, proposer_approval, proposer_sha256, preflight_result):
    expected = {'schema': 'F5_PROMPT_PARAMETER_BATCH_APPROVAL_V1', 'approved': True,
                'dispatch_manifest_sha256': preflight_result['dispatch_manifest_sha256'],
                'batch': BATCH}
    value = pinned(approval, approval_sha256)
    # JSON booleans compare equal to integers; require exact serialized types too.
    if digest(value) != digest(expected):
        raise ValueError('Explicit batch approval must bind the exact manifest and counts')
    directory = root / 'stage1-prompt-parameter-next'
    receipt = read(directory / 'proposer-native-no-send/audit-receipt.json')
    expected_proposer = {'schema': 'F5_ACTIVE_SIBLING_SINGLE_SEND_V1', 'approved': True,
                        'request_sha256': receipt['request_sha256'], 'audit_sha256': receipt['audit_sha256'],
                        'baseline_context_sha256': receipt['baseline_context_sha256'], 'max_new_model_calls': 1}
    if digest(pinned(proposer_approval, proposer_sha256)) != digest(expected_proposer):
        raise ValueError('Active proposer approval differs from the frozen request')


def saved_jobs(root, experiment):
    """Read without constructing Jobs, which initializes/writes the event database."""
    path = root / 'events.sqlite'
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as connection:
        return [(kind, json.loads(identity), status) for kind, identity, status in connection.execute(
            'SELECT kind,identity_json,status FROM scheduling_jobs')
            if json.loads(identity)['experiment_id'] == experiment]


def guard_settled(root, experiment, plan, *, allow_unscored=False):
    identities = {digest(row['identity']) for row in read(plan)['cases']}
    rows = [(kind, digest(identity), status) for kind, identity, status in saved_jobs(root, experiment)
            if kind in {'qa', 'judge'}]
    states = {(kind, identity): status for kind, identity, status in rows}
    expected = {('qa', identity) for identity in identities}
    expected.update(('judge', identity) for identity in identities
                    if not allow_unscored or states.get(('qa', identity)) == 'DONE')
    if len(rows) != len(states) or states.keys() != expected:
        raise ValueError('Missing or duplicate QA/Judge jobs')
    accepted = {'DONE', 'FAILED', 'UNKNOWN'} if allow_unscored else {'DONE'}
    if any(status not in accepted for status in states.values()):
        raise ValueError('QA/Judge did not all finish successfully; review raw receipts')


def phase(directory, name, command, outputs, *, cwd, resume=False, runner=subprocess.run):
    """STARTED is durable before execution; only a pinned successful exit is reusable."""
    directory.mkdir(exist_ok=True)
    receipt_path = directory / f'{name}.json'
    binding = {'command': command, 'cwd': str(cwd)}
    if receipt_path.exists():
        previous = read(receipt_path)
        if (not resume or previous.get('binding') != binding or previous.get('exit_code') != 0
                or previous.get('status') != 'DONE' or not previous.get('outputs')
                or set(previous['outputs']) != {str(path) for path in outputs}
                or file_hash(previous['log']) != previous.get('log_sha256')
                or any(file_hash(path) != pin for path, pin in previous['outputs'].items())):
            raise ValueError(f'Phase {name} cannot be replayed; reconcile existing receipts')
        return
    write(receipt_path, {'status': 'STARTED', 'binding': binding}, exclusive=True)
    log_path = directory / f'{name}.log'
    with log_path.open('xb') as stream:
        result = runner(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT, check=False)
    receipt = {'status': 'FAILED', 'binding': binding, 'exit_code': result.returncode,
               'log': str(log_path), 'log_sha256': file_hash(log_path)}
    if result.returncode == 0:
        receipt['outputs'] = {str(path): file_hash(path) for path in outputs}
        receipt['status'] = 'DONE'
    write(receipt_path, receipt)
    if result.returncode:
        raise RuntimeError(f'Phase {name} exited {result.returncode}; review {log_path}')


def wsl_path(path):
    text = str(path).replace('\\', '/')
    if len(text) < 3 or text[1:3] != ':/':
        raise ValueError('Expected absolute Windows drive path')
    return '/mnt/' + text[0].lower() + text[2:]


def native_command(root, repo, windows_python, redis, plan_pin, flag):
    args = ['python3', '-B', 'scripts/run_rsi_local_dev60.py', wsl_path(root), redis,
            wsl_path(windows_python), plan_pin, '--resume', flag]
    script = ('cd ' + shlex.quote(wsl_path(repo))
              + ' && export PYTHONPATH="$HOME/.cache/rag-rsi-next-stage/t2-deps:."'
              + ' && RSI_JUDGE_CONCURRENCY=4 RSI_JUDGE_PUBLISH_WINDOW=4 '
              + shlex.join(args))
    return ['wsl.exe', '--', 'sh', '-lc', script]


def run(args, *, runner=subprocess.run):
    root, repo = args.root.resolve(strict=True), args.repo.resolve(strict=True)
    status = preflight(root, repo)
    if not args.live:
        return status
    if sys.platform != 'win32':
        raise ValueError('Live controller requires native Windows Python')
    authorize(root, args.approval, args.approval_sha256, args.proposer_approval,
              args.proposer_approval_sha256, status)
    directory = root / 'stage1-prompt-parameter-next'
    receipts = directory / 'controller-initial-v1'
    proposal = directory / 'proposer-native-live'
    prepare = directory / 'proposer-native-no-send/audit-receipt.json'
    frozen = read(prepare)
    parameter_filename, parameter_args = proposer_parameter_args(root, frozen)
    command = [str(args.windows_python), '-B', str(HOST_TOOLS / 'f5_sibling_proposer.py'),
               '--audit', str(directory / 'proposer-input-v1/aggregate-audit.json'),
               '--audit-sha256', frozen['audit_sha256'], '--baseline-context',
               str(directory / 'proposer-input-v1/baseline-context.json'),
               '--baseline-context-sha256', frozen['baseline_context_sha256'],
               '--ledger', str(bound_run_ledger(root, expected_config_sha256=status['config_sha256'])),
               '--output-dir', str(proposal), '--run-live', '--operator-authorization', str(args.proposer_approval),
               '--operator-authorization-sha256', args.proposer_approval_sha256, *parameter_args]
    if proposal.exists() and not (receipts / '01-proposer.json').exists():
        raise ValueError('Existing untracked proposer output requires reconciliation')
    phase(receipts, '01-proposer', command, [proposal / name for name in (
        'audit-receipt.json', 'prompt-candidate.json', parameter_filename)],
        cwd=repo, resume=args.resume, runner=runner)
    for name, experiment, folder, flag in (
            ('02-baseline', BASELINE, 'baseline-fill', '--followup-baseline'),
            ('04-siblings', SIBLINGS, 'siblings', '--followup-siblings')):
        if folder == 'siblings':
            phase(receipts, '03-prepare-siblings', [str(args.windows_python), '-B', '-m',
                'scripts.prepare_rsi_prompt_parameter', str(root), '--siblings', str(proposal)],
                [directory / folder / filename for filename in ('scope.json', 'plan.json', 'plan.sha256')],
                cwd=repo, resume=args.resume, runner=runner)
        preflight(root, repo)
        plan_pin = guard_plan(directory / folder, read(directory / 'readiness-r2.json'), siblings=folder == 'siblings')
        if not (receipts / f'{name}.json').exists() and saved_jobs(root, experiment):
            raise ValueError('Existing untracked jobs require reconciliation; refusing duplicate dispatch')
        command = native_command(root, repo, args.windows_python, args.redis, plan_pin, flag)
        phase(receipts, name, command, [directory / folder / 'plan.json'],
              cwd=repo, resume=args.resume, runner=runner)
        guard_settled(root, experiment, directory / folder / 'plan.json',
                      allow_unscored=folder == 'siblings')
    report = directory / 'siblings/initial-assessment.json'
    phase(receipts, '05-report', [str(args.windows_python), '-B', '-m',
          'scripts.report_rsi_prompt_parameter', str(root)], [report],
          cwd=repo, resume=args.resume, runner=runner)
    metrics = report.parent / 'comparison-metrics.json'
    table = report.parent / 'comparison-metrics.zh.md'
    phase(receipts, '06-metrics', [str(args.windows_python), '-B', str(METRICS_REPORTER), str(root)],
          [metrics, table], cwd=repo, resume=args.resume, runner=runner)
    return {'status': 'REPORTED', 'report': str(report), 'report_sha256': file_hash(report),
            'metrics': str(metrics), 'metrics_sha256': file_hash(metrics), 'table': str(table)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--repo', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--windows-python', type=Path, default=Path('D:/RAG knowledge/.venv/Scripts/python.exe'))
    parser.add_argument('--redis', default='/root/.cache/rag-rsi-next-stage/t2-deps/redislite/bin/redis-server')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--approval', type=Path)
    parser.add_argument('--approval-sha256')
    parser.add_argument('--proposer-approval', type=Path)
    parser.add_argument('--proposer-approval-sha256')
    args = parser.parse_args()
    if args.live and not all((args.approval, args.approval_sha256, args.proposer_approval, args.proposer_approval_sha256)):
        parser.error('--live requires both external approval files and their SHA256 pins')
    print(json.dumps(run(args), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
