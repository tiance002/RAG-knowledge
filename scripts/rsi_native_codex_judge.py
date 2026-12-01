"""Export native READY Judge jobs for Codex; ingest locally bound scores without API calls.

Run as ``python -m scripts.rsi_native_codex_judge --help``. Export never claims
work. Ingest uses the existing Jobs lease and completion fence, and never edits
the frozen plan, QA receipts, provider dispatches, or terminal provider grades.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
from types import SimpleNamespace

from rsik.codex_replay import retain
from rsik.events import canonical, digest
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_local_f5 import _file_in_run, _windows_path
from rsik.scheduling_runtime import BINDINGS, _handler_input

MODE = 'CODEX_LOCAL_JUDGE'
SCHEMA = 'F5_LOCAL_CODEX_JUDGE_V1'
GRADES = {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT', 'UNKNOWN', 'INCOMPLETE'}
MAX_PACKET_BYTES = 262144
DEFAULT_TOOLS = Path(os.environ.get('RSI_F5_HOST_TOOLS',
    str(Path(__file__).resolve().parent / 'rsi_host_tools')))
DEFAULT_HELPERS = DEFAULT_TOOLS
WINDOWS_PYTHON = '/mnt/d/RAG knowledge/.venv/Scripts/python.exe'


def windows_path(path):
    """Preserve existing host spellings; translate only WSL mount paths."""
    value = str(path)
    if re.match(r'^[A-Za-z]:[\\/]', value):
        return value
    return _windows_path(Path(path))


def artifact_path(path):
    # Match original Windows Path.resolve spelling for already-ingested results,
    # so moving SQLite ownership to WSL preserves byte-for-byte idempotency.
    return str(PureWindowsPath(windows_path(Path(path).resolve())))


def read(path):
    return json.loads(Path(path).read_bytes())


def file_hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def load_scope(run, directory, plan_sha256, scope_sha256):
    run, directory = Path(run).resolve(strict=True), Path(directory).resolve(strict=True)
    if not directory.is_relative_to(run):
        raise ValueError('Judge directory outside native run')
    plan = read(directory / 'plan.json')
    if (plan.get('mode') != 'LOCAL_LIVE_F5' or digest(plan) != plan_sha256
            or (directory / 'plan.sha256').read_text().strip() != plan_sha256
            or file_hash(directory / 'scope.json') != scope_sha256):
        raise ValueError('Frozen native plan or scope digest mismatch')
    if not (run / 'events.sqlite').is_file():
        raise ValueError('Native ledger missing')
    jobs = Jobs(run / 'events.sqlite')
    scope = jobs.plan_scope(plan_sha256)
    if scope is None or not plan.get('cases'):
        raise ValueError('Native ledger plan scope missing or ambiguous')
    for row in plan['cases']:
        if (any(row['identity'].get(key) != value for key, value in scope.items())
                or scope_sha256 not in [value for key, value in row['qa'].items()
                                        if key.endswith('_scope_sha256')]):
            raise ValueError('Plan case outside exact native scope')
    return jobs, plan, scope


def prepare_native_input(run, directory, row, qa, tools=DEFAULT_TOOLS, helpers=DEFAULT_HELPERS):
    if os.name == 'nt':
        return prepare_windows_input(run, directory, row, qa, tools, helpers)
    # Only this process owns Jobs/SQLite. The Windows child receives copied
    # immutable input and can only rebuild evidence using local pinned files.
    body = {'run': windows_path(run), 'directory': windows_path(directory),
            'row': row, 'qa': {**qa, 'receipt_path': windows_path(qa['receipt_path'])},
            'tools': windows_path(tools), 'helpers': windows_path(helpers)}
    bootstrap = ('import sys; sys.path.insert(0,sys.argv[1]); '
                 'from scripts.rsi_native_codex_judge import prepare_only; prepare_only()')
    completed = subprocess.run([WINDOWS_PYTHON, '-c', bootstrap,
                               windows_path(Path(__file__).resolve().parents[1])],
                              input=canonical(body), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              check=True, timeout=120)
    if len(completed.stdout) > MAX_PACKET_BYTES:
        raise ValueError('Windows prepared input exceeds Codex packet bound')
    return json.loads(completed.stdout)


def prepare_only():
    """Windows stdin/stdout entry point. Does not construct or open Jobs."""
    body = json.loads(sys.stdin.buffer.read(MAX_PACKET_BYTES * 4 + 1))
    if set(body) != {'run', 'directory', 'row', 'qa', 'tools', 'helpers'}:
        raise ValueError('Expected exact prepare-only fields')
    result = prepare_windows_input(**body)
    sys.stdout.buffer.write(canonical(result))


def prepare_windows_input(run, directory, row, qa, tools=DEFAULT_TOOLS, helpers=DEFAULT_HELPERS):
    """Reuse only the reviewed prepare functions; never call run_case or transport."""
    tools = Path(tools).resolve(strict=True)
    # approved_cases imports its sibling QA validator lazily. Loading the Judge
    # by file location alone does not make that reviewed sibling importable.
    if str(tools) not in sys.path:
        sys.path.insert(1, str(tools))
    spec = importlib.util.spec_from_file_location('_rsi_codex_native_prepare', tools / 'f5_local_live_judge.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = read(Path(run) / 'local-config.json')
    values = {key: config[key] for key in ('panel_manifest', 'panel_sha256', 'source_csv',
                                         'source_sha256', 'dev20_selection', 'dev20_sha256')}
    for key in ('expansion_scope', 'latency_dev20_scope', 'followup_baseline_scope',
                'followup_siblings_scope', 'followup_expansion_scope', 'active_descendant_scope',
                'prompt_pilot_scope', 'reference_evidence', 'prepared'):
        values[key] = values[key + '_sha256'] = None
    settings = row['qa']
    pins = [key for key in settings if key.endswith('_scope_sha256')]
    if len(pins) != 1:
        raise ValueError('Exactly one native QA scope pin required')
    key = pins[0]
    values[key] = settings[key]
    values[key.removesuffix('_sha256')] = str(Path(directory) / 'scope.json')
    qid = row['identity']['qid']
    if qid == 'qst_0017' and key in {'followup_siblings_scope_sha256',
                                   'followup_expansion_scope_sha256', 'active_descendant_scope_sha256',
                                   'prompt_pilot_scope_sha256'}:
        values['reference_evidence'] = str(Path(run) / 'latency-dev20/judge-reference-qst_0017.private.json')
        values['reference_evidence_sha256'] = 'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac'
    args = SimpleNamespace(**values, qid=qid, qa_receipt=qa['receipt_path'],
                           qa_receipt_sha256=qa['receipt_sha256'],
                           answer_sha256=sha256(qa['answer'].encode()).hexdigest())
    inputs, nested, runner = module.helpers(helpers)
    if file_hash(Path(helpers) / 'f5_judge_runner.py') != row['judge']['judge_prompt_sha256']:
        raise ValueError('Frozen Judge prompt source changed')
    item, receipt = module.prepare_case(args, inputs, nested)
    item = module.add_reference_input(args, item, receipt)
    if (sha256(item['private_input']['gold'].encode()).hexdigest() != row['judge']['gold_sha256']
            or sha256(item['rubric'].encode()).hexdigest() != row['judge']['rubric_sha256']):
        raise ValueError('Prepared Gold or rubric differs from plan')
    return {'prepared': item, 'messages': runner.request_body(item)['input']}


def request_for(jobs, job, run, directory, plan, plan_sha256, scope_sha256,
                *, prepare=prepare_native_input):
    if job is None or job['kind'] != 'judge':
        raise ValueError('Expected an existing native Judge job')
    matches = [row for row in plan['cases'] if row['identity'] == job['identity']]
    if len(matches) != 1:
        raise ValueError('Judge identity outside frozen plan')
    row = matches[0]
    _handler_input(jobs, job)
    qa_job = jobs.get(job['payload']['qa_job_id'])
    if (qa_job['payload'] != {'qa': row['qa'], 'judge': row['judge'], 'live_plan_sha256': plan_sha256}
            or job['payload'].get('live_plan_sha256') != plan_sha256):
        raise ValueError('Native QA or Judge payload differs from plan')
    qa = qa_job['result']
    path = _file_in_run(qa['receipt_path'], Path(run).resolve(strict=True))
    raw = read(path)
    answer = ''.join(event.get('data', {}).get('content', '') for event in raw.get('events', [])
                     if event.get('event') == 'answer_chunk')
    if (not path.is_relative_to(Path(run).resolve()) or file_hash(path) != qa['receipt_sha256']
            or raw != qa['receipt'] or raw.get('case_id') != row['identity']['qid']
            or raw.get('status') != 'RETURNED' or raw.get('evidence_mode') != 'LIVE_METERED'
            or raw.get('validation_errors') != [] or not answer.strip() or answer != qa['answer']
            or qa['answer_sha256'] != digest(answer)
            or raw.get('effective_retrieval_deadline_seconds') != 50):
        raise ValueError('Native QA receipt or exact answer mismatch')
    prepared = prepare(run, directory, row, qa)
    request = {'schema': SCHEMA, 'evidence_mode': MODE, 'job_id': job['job_id'],
               'identity': job['identity'], 'qa_job_id': qa_job['job_id'],
               'qa_receipt_sha256': qa['receipt_sha256'],
               'arm_id': raw['arm_id'], 'config_sha256': raw.get('config_sha256'),
               'configuration_fingerprint': raw.get('configuration_fingerprint'),
               'plan_sha256': plan_sha256, 'scope_sha256': scope_sha256,
               'answer_sha256': sha256(answer.encode()).hexdigest(),
               'binding': job['payload']['binding'], 'input': prepared}
    packet = {'request': request, 'request_sha256': digest(request)}
    if len(canonical(packet)) > MAX_PACKET_BYTES:
        raise ValueError('Codex Judge packet exceeds bound; truncation forbidden')
    return packet


def export_requests(run, directory, plan_sha256, scope_sha256, *, limit=8, prepare=prepare_native_input,
                    exclude_job_ids=()):
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('Export limit must be between 1 and 20')
    jobs, plan, scope = load_scope(run, directory, plan_sha256, scope_sha256)
    excluded = set(exclude_job_ids)
    output = []
    for job in jobs.list(kind='judge', status='READY', scope=scope):
        if job['job_id'] in excluded:
            continue
        packet = request_for(jobs, job, run, directory, plan, plan_sha256, scope_sha256, prepare=prepare)
        path = Path(directory) / 'codex-judge/requests' / (job['job_id'] + '.json')
        retain(path, packet)
        output.append({'path': artifact_path(path), 'job_id': job['job_id'], 'qid': job['identity']['qid'],
                       'request_sha256': packet['request_sha256']})
        if len(output) == limit:
            break
    return output


def validated_result(packet, body):
    if (not isinstance(body, dict) or set(body) != {'schema', 'job_id', 'request_sha256', 'result'}
            or body['schema'] != SCHEMA or body['job_id'] != packet['request']['job_id']
            or body['request_sha256'] != packet['request_sha256']):
        raise ValueError('Codex response does not bind exact request')
    result = body['result']
    if (not isinstance(result, dict) or set(result) != {'verdict', 'reason'}
            or result['verdict'] not in GRADES or not isinstance(result['reason'], str)
            or not result['reason'].strip() or len(result['reason']) > 32768):
        raise ValueError('Expected a supported verdict and bounded nonempty reason')
    request = packet['request']
    receipt = {key: request[key] for key in ('qa_job_id', 'qa_receipt_sha256', 'arm_id',
               'config_sha256', 'configuration_fingerprint', 'plan_sha256', 'scope_sha256', 'answer_sha256')}
    receipt.update(schema=SCHEMA, evidence_mode=MODE, status='SCORED' if result['verdict'] in
                   {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'} else 'EVIDENCE_UNKNOWN',
                   execution_status='CODEX_LOCAL', qid=request['identity']['qid'],
                   request_sha256=packet['request_sha256'], response_sha256=digest(body),
                   input={key: request['binding'][key] for key in BINDINGS},
                   verdict={'answer_grade': result['verdict'], 'reason': result['reason']})
    return {**result, 'binding': request['binding'], 'evidence_mode': MODE,
            'receipt': receipt, 'receipt_sha256': digest(receipt), 'usage': None}


def ingest_response(run, directory, plan_sha256, scope_sha256, response_path, *, prepare=prepare_native_input,
                    terminal_recovery=None):
    if terminal_recovery is not None and (
            not isinstance(terminal_recovery, Mapping)
            or set(terminal_recovery) != {'status', 'attempt_no', 'failure_reason'}
            or type(terminal_recovery['attempt_no']) is not int
            or terminal_recovery['attempt_no'] < 1
            or (terminal_recovery['status'], terminal_recovery['failure_reason']) not in {
                ('UNKNOWN', 'UnknownProvider'), ('FAILED', 'RetryBeforeDispatch')}):
        raise ValueError('Expected an exact eligible terminal Judge lifecycle')
    jobs, plan, scope = load_scope(run, directory, plan_sha256, scope_sha256)
    body = read(response_path)
    if not isinstance(body, dict) or not isinstance(body.get('job_id'), str):
        raise ValueError('Expected Codex Judge response object')
    job = jobs.get(body['job_id'])
    allowed = {'READY', 'DONE'} if terminal_recovery is None else {'UNKNOWN', 'FAILED', 'DONE'}
    if job is None or job['status'] not in allowed:
        raise ValueError('Codex ingest requires READY work or an identical completed local result')
    packet = request_for(jobs, job, run, directory, plan, plan_sha256, scope_sha256, prepare=prepare)
    exported = Path(directory) / 'codex-judge/requests' / (job['job_id'] + '.json')
    if read(exported) != packet:
        raise ValueError('Retained Codex request missing or modified')
    result = validated_result(packet, body)
    response_export = Path(directory) / 'codex-judge/responses' / (job['job_id'] + '.json')
    result.update(request_path=artifact_path(exported), response_path=artifact_path(response_export))
    if job['status'] == 'DONE':
        if job['result'] != result:
            raise ValueError('Terminal Judge result cannot be replaced')
        return 'ALREADY_DONE'
    retain(response_export, body)
    if terminal_recovery is not None:
        jobs.complete_terminal_local_judge(job['job_id'], result, terminal_recovery=terminal_recovery,
                                          request=packet['request'], scope=scope)
        return 'DONE'
    claim = jobs.claim(job['job_id'], MODE, lease_seconds=120, scope=scope)
    if claim is None:
        raise ValueError('Native Judge job is no longer READY')
    # Revalidate the immutable input after obtaining the existing Jobs fence.
    if request_for(jobs, claim, run, directory, plan, plan_sha256, scope_sha256, prepare=prepare) != packet:
        raise ValueError('Claim differs from retained Codex input')
    jobs.complete(claim['job_id'], claim['owner_token'], result)
    return 'DONE'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--plan-sha256', required=True)
    parser.add_argument('--scope-sha256', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    export = commands.add_parser('export')
    export.add_argument('--limit', type=int, default=8)
    ingest = commands.add_parser('ingest')
    ingest.add_argument('response', type=Path)
    args = parser.parse_args()
    if os.name == 'nt':
        parser.error('Run export/ingest in WSL so all Jobs SQLite access has one host; Windows is prepare-only')
    if args.command == 'export':
        result = export_requests(args.run, args.directory, args.plan_sha256, args.scope_sha256, limit=args.limit)
    else:
        result = ingest_response(args.run, args.directory, args.plan_sha256, args.scope_sha256, args.response)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
