"""Explicit opt-in Judge runner. Default mode validates offline and sends nothing.

Public artifacts contain grades, independent axes, hashes and wire metadata only.
Provider replies are retained in an owner-restricted private directory for review.
Prompts are never exported. Private input and provider text are never printed.
"""
from __future__ import annotations

import argparse
import csv
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid
from urllib.parse import urlsplit

import httpx

from f5_judge_inputs import (ARCHIVE_CSV, InputValidationError, build_judge_input,
                             canonical, digest, load_frozen_dev20)
from f5_provider_receipts import ReceiptError, ReceiptLedger, RouteBinding, Rates
from f5_wire_transport import MeteredWire

MODEL = 'gpt-6-luna'
ENDPOINT = 'https://api.openai.com/v1/responses'
DESTINATION = 'api.openai.com'
INPUT_BOUND = 1_050_000
OUTPUT_BOUND = 4096
GRADES = {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'}
AXES = ('core_correctness', 'faithfulness', 'citation_support')
FORMAT = '''Return one JSON object only, with fields answer_grade (COMPLETE_CORRECT,
CORE_ONLY, INCORRECT, or null), reason (nonempty string), evidence_status
(SUFFICIENT or INSUFFICIENT), core_correctness, faithfulness, citation_support
(each PASS, FAIL, or UNKNOWN), and findings (list of objects with claim, finding
as nonempty strings, and citation_numbers as a list of positive integers matching
the actual supplied citations; use [] where no supplied citation supports it).
Explain concrete requested claims and distinguish Gold from supplied evidence.
When reliable overall grading is impossible use null and INSUFFICIENT.
The three axes are independent; never infer one axis from the overall grade.
'''


def write_json(path, value):
    with Path(path).open('xb') as handle:
        handle.write(canonical(value))
        handle.flush()
        os.fsync(handle.fileno())


def private_response_directory(target):
    """Apply real owner-only ACLs on Windows before writing any response text."""
    private = target / 'private-judge-responses'
    private.mkdir(mode=0o700, exist_ok=False)
    if os.name == 'nt':
        identity = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'],
                                  check=True, capture_output=True, text=True)
        rows = list(csv.reader(identity.stdout.strip().splitlines()))
        sid = rows[0][1] if len(rows) == 1 and len(rows[0]) == 2 else ''
        if not sid.startswith('S-1-') or any(not v.isdigit() for v in sid.split('-')[2:]):
            raise ValueError('cannot determine private artifact owner')
        subprocess.run(['icacls', str(private), '/inheritance:r', '/grant:r',
                        '*' + sid + ':(OI)(CI)F'], check=True, capture_output=True)
    else:
        private.chmod(0o700)
    return private


def retain_response(private, name, raw):
    path = private / name
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    return {'relative_path': 'private-judge-responses/' + name,
            'absolute_path': str(path.resolve()),
            'sha256': digest(raw), 'bytes': len(raw)}


def prepare(receipt_dir, frozen):
    """Hash-bind all receipts before any credential access or actual send."""
    root = Path(receipt_dir).resolve()
    manifest_raw = (root / 'case-files.json').read_bytes()
    manifest = json.loads(manifest_raw)
    files = manifest.get('files')
    if not isinstance(files, dict) or not files:
        raise InputValidationError('receipt manifest missing files')
    prepared = []
    for name, expected in sorted(files.items()):
        if (not isinstance(name, str) or Path(name).name != name or
                name in {'.', '..', 'case-files.json'} or not name.endswith('.json')):
            raise InputValidationError('unsafe manifest path')
        path = root / name
        if path.is_symlink() or path.resolve().parent != root:
            raise InputValidationError('unsafe receipt path')
        raw = path.read_bytes()
        if digest(raw) != expected:
            raise InputValidationError('case receipt hash mismatch')
        try:
            item = build_judge_input(frozen, raw, expected_case_receipt_sha256=expected)
        except (InputValidationError, KeyError, TypeError, ValueError, IndexError):
            receipt = json.loads(raw)
            case_id = receipt.get('case_id')
            if case_id not in {c.item_id for c in frozen.cases}:
                raise InputValidationError('case outside frozen selection')
            item = {'public_receipt': {'item_id': case_id, 'case_receipt_sha256': expected,
                                      'selection_sha256': frozen.metadata['selection_sha256']},
                    'invalid': True}
        prepared.append(item)
    identities = [v['public_receipt']['item_id'] for v in prepared]
    if len(identities) != len(set(identities)):
        raise InputValidationError('duplicate case identity')
    return prepared, digest(manifest_raw)


def request_body(item, output_bound=OUTPUT_BOUND):
    return {'model': MODEL, 'store': False, 'reasoning': {'effort': 'max'},
            'max_output_tokens': output_bound,
            'input': [{'role': 'system', 'content': item['rubric'] + '\n' + FORMAT},
                      {'role': 'user', 'content': canonical(item['private_input']).decode('utf-8')}]}


def parse_verdict(response, citation_count):
    if (response.get('model') != MODEL or response.get('status') != 'completed'
            or response.get('error') or response.get('incomplete_details')):
        raise ValueError('unusable provider response')
    chunks = []
    for output in response.get('output', []):
        if output.get('type') == 'message':
            for part in output.get('content', []):
                if part.get('type') == 'refusal':
                    raise ValueError('refusal')
                if part.get('type') == 'output_text':
                    chunks.append(part['text'])
    verdict = json.loads(''.join(chunks))
    if (not isinstance(verdict, dict) or verdict.get('answer_grade') not in GRADES | {None}
            or verdict.get('evidence_status') not in {'SUFFICIENT', 'INSUFFICIENT'}
            or any(verdict.get(axis) not in {'PASS', 'FAIL', 'UNKNOWN'} for axis in AXES)
            or not isinstance(verdict.get('reason'), str) or not verdict['reason'].strip()):
        raise ValueError('malformed verdict')
    if (verdict['answer_grade'] is None) != (verdict['evidence_status'] == 'INSUFFICIENT'):
        raise ValueError('inconsistent insufficiency')
    findings = verdict.get('findings')
    if not isinstance(findings, list) or not findings:
        raise ValueError('concrete findings required')
    for finding in findings:
        if (not isinstance(finding, dict) or
                any(not isinstance(finding.get(k), str) or not finding[k].strip()
                    for k in ('claim', 'finding')) or
                not isinstance(finding.get('citation_numbers'), list) or
                any(type(n) is not int or not 1 <= n <= citation_count
                    for n in finding['citation_numbers'])):
            raise ValueError('invalid evidence findings')
    if citation_count == 0 and (verdict['citation_support'] != 'UNKNOWN'
                                or verdict['faithfulness'] != 'UNKNOWN'):
        raise ValueError('missing source evidence must remain unknown')
    return {**{key: verdict[key] for key in ('answer_grade', 'evidence_status', *AXES)},
            'reason_sha256': digest(verdict['reason'].encode()),
            'findings_sha256': digest(canonical(findings)), 'finding_count': len(findings)}


def unknown(classification):
    return {'terminal': classification, 'answer_grade': None, 'evidence_status': 'INSUFFICIENT',
            **{axis: 'UNKNOWN' for axis in AXES}}


class CaseState:
    """Persistent claims prevent duplicate sends even after an interrupted run."""
    def __init__(self, ledger_path):
        self.path = Path(str(ledger_path) + '.judge-state.sqlite3')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS cases (identity TEXT PRIMARY KEY, result TEXT)')

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute('PRAGMA synchronous=FULL')
            with conn:
                yield conn
        finally:
            conn.close()

    def claim(self, identity):
        with self.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT result FROM cases WHERE identity=?', (identity,)).fetchone()
            if row is not None:
                return json.loads(row[0]) if row[0] else unknown('PRIOR_INTERRUPTED_UNKNOWN')
            conn.execute('INSERT INTO cases VALUES (?,NULL)', (identity,))
        return None

    def finish(self, identity, result):
        with self.connect() as conn:
            conn.execute('UPDATE cases SET result=? WHERE identity=?',
                         (canonical(result).decode(), identity))

    def release_unsent(self, identity):
        with self.connect() as conn:
            conn.execute('DELETE FROM cases WHERE identity=? AND result IS NULL', (identity,))


def proven_exhaustion(prior_dir, index, item, prior, manifest_sha, ledger):
    """Authorize one new configuration claim only with complete original evidence."""
    root = Path(prior_dir).resolve(strict=True)
    run_raw = (root / 'run.json').read_bytes()
    old_run = json.loads(run_raw)
    if (old_run.get('mode') != 'LIVE' or old_run.get('model') != MODEL
            or old_run.get('reasoning') != 'max' or old_run.get('store') is not False
            or old_run.get('max_output_tokens') != 4096
            or old_run.get('manifest_sha256') != manifest_sha
            or old_run.get('selection_sha256') != item['public_receipt']['selection_sha256']):
        raise ValueError('recovery run configuration mismatch')
    result_raw = (root / f'{index:02d}-result.json').read_bytes()
    original = json.loads(result_raw)
    if (original != prior or original.get('terminal') != 'JUDGE_REPLY_UNKNOWN'
            or original.get('input') != item['public_receipt']):
        raise ValueError('recovery original case mismatch')
    attempts = original.get('attempts')
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= 3:
        raise ValueError('recovery attempts missing')
    rows = {row['wire_id']: row for row in ledger.snapshot()['receipts']}
    request_sha = digest(canonical(request_body(item, 4096)))
    wire_ids = set()
    links = []
    for ordinal, attempt in enumerate(attempts, 1):
        attempt_raw = (root / f'{index:02d}-attempt-{ordinal}.json').read_bytes()
        if json.loads(attempt_raw) != attempt or attempt.get('attempt') != ordinal:
            raise ValueError('recovery attempt mismatch')
        wire_id = attempt['wire_id']
        if wire_id in wire_ids:
            raise ValueError('duplicate recovery wire')
        wire_ids.add(wire_id)
        row = rows[wire_id]
        if (attempt.get('classification') != 'MALFORMED_REPLY' or attempt.get('http_status') != 200
                or attempt.get('request_sha256') != request_sha
                or attempt.get('ledger_receipts') != [row] or row.get('status') != 'ok'
                or row.get('model') != MODEL or row.get('output_bound') != 4096
                or row.get('request_sha256') != request_sha or not isinstance(row.get('usage'), dict)):
            raise ValueError('recovery ledger mismatch or unknown billing')
        link = attempt['private_response']
        response_path = (root / link['relative_path']).resolve(strict=True)
        if response_path.parent != root / 'private-judge-responses' or response_path.is_symlink():
            raise ValueError('recovery private response outside original directory')
        raw = response_path.read_bytes()
        if digest(raw) != link['sha256'] or len(raw) != link['bytes']:
            raise ValueError('recovery private response hash mismatch')
        value = json.loads(raw)
        usage = value.get('usage', {})
        if (value.get('model') != MODEL or value.get('status') != 'incomplete'
                or value.get('incomplete_details') != {'reason': 'max_output_tokens'}
                or value.get('error') or any(type(usage.get(key)) is not int for key in ('input_tokens', 'output_tokens'))
                or {key: usage[key] for key in ('input_tokens', 'output_tokens')} != row['usage']
                or not 0 < usage['output_tokens'] <= 4096):
            raise ValueError('recovery does not prove known output-limit exhaustion')
        observations = attempt.get('wire_observations', [])
        if (len(observations) != 1 or observations[0].get('wire_id') != wire_id
                or observations[0].get('model_match') != 'MATCH'
                or observations[0].get('response_sha256') != digest(raw)
                or observations[0].get('usage') != row['usage']
                or observations[0].get('complete') is not True):
            raise ValueError('recovery wire observation mismatch')
        links.append({'attempt_sha256': digest(attempt_raw), 'response_sha256': digest(raw), 'wire_id': wire_id})
    return {'reason': 'PROVEN_4096_OUTPUT_LIMIT_EXHAUSTION', 'prior_run_sha256': digest(run_raw),
            'prior_result_sha256': digest(result_raw), 'prior_directory': str(root), 'prior_attempts': links,
            'corrected_output_bound': 16384}


def run(receipt_dir, frozen, output_dir, ledger_path, *, run_live=False,
        sender=None, authorization=None, transport_metadata=None, output_bound=16384,
        recover_exhausted_from=None, shutdown_flag=None):
    if type(output_bound) is not int or output_bound not in (4096, 16384):
        raise ValueError('approved output bound required')
    if recover_exhausted_from is not None and output_bound != 16384:
        raise ValueError('recovery requires corrected output bound')
    prepared, manifest_sha = prepare(receipt_dir, frozen)
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=False)
    metadata = {'model': MODEL, 'reasoning': 'max', 'store': False,
                'max_output_tokens': output_bound, 'input_bound': INPUT_BOUND,
                'rates_usd_per_million': {'input': '0.50', 'output': '1'}, 'cap_usd': '8',
                'manifest_sha256': manifest_sha, 'selection_sha256': frozen.metadata['selection_sha256'],
                'mode': 'LIVE' if run_live else 'NO_SEND', 'transport': transport_metadata}
    write_json(target / 'run.json', metadata)
    wire = state = private = None
    initial_wire_count = 0
    if run_live:
        if not callable(sender) or not isinstance(authorization, str) or not authorization:
            raise ValueError('explicit live sender and authorization required')
        private = private_response_directory(target)
        ledger = ReceiptLedger(ledger_path, bindings=[RouteBinding(MODEL, ENDPOINT, DESTINATION,
                                'gpt_judge', Rates('0.50', '1'))])
        state = CaseState(ledger_path)
        wire = MeteredWire(ledger, input_bounds={MODEL: INPUT_BOUND},
                           authorizations={MODEL: authorization})
        initial_wire_count = len(ledger.snapshot()['receipts'])
    results = []
    paused = False
    for index, item in enumerate(prepared, 1):
        if shutdown_flag is not None and Path(shutdown_flag).exists():
            paused = True
            break
        public = item['public_receipt']
        result = {'input': public, 'attempts': []}
        if item.get('invalid'):
            result.update(unknown('INVALID_CASE_UNKNOWN'))
        elif not run_live:
            result.update(unknown('PREPARED_NO_SEND'))
        else:
            identity = digest(canonical({'selection': public['selection_sha256'],
                                          'case': public['case_receipt_sha256'],
                                          'input': public['input_sha256'], 'model': MODEL}))
            prior = state.claim(identity)
            if prior is not None and recover_exhausted_from is not None and prior.get('terminal') == 'JUDGE_REPLY_UNKNOWN':
                try:
                    recovery = proven_exhaustion(recover_exhausted_from, index, item, prior, manifest_sha, wire.ledger)
                except (ValueError, KeyError, TypeError, OSError):
                    recovery = None
                    prior = {**prior, 'recovery_check': 'NOT_PROVEN_OUTPUT_LIMIT_EXHAUSTION'}
                if recovery is not None:
                    identity = digest(canonical({'original_identity': identity,
                                                  'correction': 'KNOWN_OUTPUT_EXHAUSTION_16384_V1'}))
                    prior = state.claim(identity)
                    result['recovery_provenance'] = recovery
            if prior is not None:
                result = {**prior, 'reused_prior_result': True}
            else:
                result.update(unknown('JUDGE_REPLY_UNKNOWN'))
                for attempt_index in range(3):
                    if shutdown_flag is not None and Path(shutdown_flag).exists():
                        paused = True
                        break
                    attempt = {'attempt': attempt_index + 1, 'wire_id': uuid.uuid4().hex}
                    result['attempts'].append(attempt)
                    request = httpx.Request('POST', ENDPOINT, content=canonical(request_body(item, output_bound)),
                                            headers={'Authorization': authorization,
                                                     'Content-Type': 'application/json'})
                    attempt['request_sha256'] = digest(request.content)
                    retry = False
                    try:
                        response = wire.send(sender, request, wire_id=attempt['wire_id'], model=MODEL,
                                             endpoint=ENDPOINT, destination=DESTINATION)
                        try:
                            response.read()
                            attempt['http_status'] = response.status_code
                            attempt['private_response'] = retain_response(
                                private, f'{index:02d}-attempt-{attempt_index + 1}-response.json',
                                response.content)
                            if response.status_code != 200:
                                attempt['classification'] = 'HTTP_ERROR'
                                result.update(unknown('HTTP_ERROR_UNKNOWN'))
                                retry = response.status_code in {408, 409, 429} or response.status_code >= 500
                            else:
                                verdict = parse_verdict(response.json(), public['delivered_citation_count'])
                                result.update(verdict, terminal='SCORED' if verdict['answer_grade'] else 'EVIDENCE_UNKNOWN')
                                result['private_response'] = attempt['private_response']
                                attempt['classification'] = 'USABLE_VERDICT'
                        finally:
                            response.close()
                    except httpx.TransportError:
                        attempt['classification'] = 'TRANSPORT_UNKNOWN'
                        result.update(unknown('TRANSPORT_UNKNOWN'))
                        retry = True
                    except (ValueError, KeyError, TypeError, AttributeError):
                        attempt['classification'] = 'MALFORMED_REPLY'
                        result.update(unknown('JUDGE_REPLY_UNKNOWN'))
                        retry = True
                    except ReceiptError:
                        attempt['classification'] = 'LEDGER_FAIL_CLOSED'
                        result.update(unknown('LEDGER_FAIL_CLOSED'))
                    finally:
                        attempt['wire_observations'] = [v for v in wire.observations if v['wire_id'] == attempt['wire_id']]
                        attempt['ledger_receipts'] = [v for v in wire.ledger.snapshot()['receipts']
                                                      if v['wire_id'] == attempt['wire_id']]
                        write_json(target / f'{index:02d}-attempt-{attempt_index + 1}.json', attempt)
                    if not retry:
                        break
                if paused and not result['attempts']:
                    state.release_unsent(identity)
                    break
                state.finish(identity, result)
        write_json(target / f'{index:02d}-result.json', result)
        results.append(result)
    summary = {**metadata, 'case_count': len(results), 'selected_case_count': len(prepared),
               'paused': paused, 'remaining_untouched_case_count': len(prepared) - len(results),
               'scored_count': sum(v.get('terminal') == 'SCORED' for v in results),
               'new_wire_count': len(wire.ledger.snapshot()['receipts']) - initial_wire_count if wire else 0,
               'ledger': wire.ledger.snapshot() if wire else None}
    write_json(target / 'summary.json', summary)
    return summary


def trusted_proxy(environ):
    proxy = environ.get('RSI_OPENAI_HTTPS_PROXY', '')
    if proxy:
        parsed = urlsplit(proxy)
        try:
            local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        except (ValueError, TypeError):
            local = False
        if (parsed.scheme != 'http' or not local or parsed.username is not None or
                parsed.password is not None or parsed.path not in ('', '/') or
                parsed.query or parsed.fragment or not parsed.port):
            raise ValueError('invalid trusted OpenAI proxy configuration')
    return proxy or None


def read_authorization(path):
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        name, separator, value = line.strip().removeprefix('export ').partition('=')
        if separator and name.strip() == 'OPENAI_API_KEY':
            key = value.strip().strip('\"\'')
            if key.startswith('sk-'):
                return 'Bearer ' + key
    raise ValueError('credential unavailable')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt-dir', required=True)
    parser.add_argument('--selection', required=True)
    parser.add_argument('--selection-sha256', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--ledger', required=True)
    parser.add_argument('--archive-csv', default=str(ARCHIVE_CSV))
    parser.add_argument('--run-live', action='store_true')
    parser.add_argument('--output-bound', type=int, choices=(4096, 16384), default=16384)
    parser.add_argument('--recover-exhausted-from')
    parser.add_argument('--shutdown-flag')
    parser.add_argument('--key-file', default='D:/RAG knowledge/config/runtime-secrets.env')
    args = parser.parse_args(argv)
    frozen = load_frozen_dev20(args.selection, expected_selection_sha256=args.selection_sha256,
                               archive_csv=args.archive_csv)
    # Validate exact inputs before opening the credential file or a network client.
    prepare(args.receipt_dir, frozen)
    options = dict(receipt_dir=args.receipt_dir, frozen=frozen, output_dir=args.output_dir,
                   ledger_path=args.ledger, output_bound=args.output_bound,
                   recover_exhausted_from=args.recover_exhausted_from, shutdown_flag=args.shutdown_flag)
    if args.run_live:
        proxy = trusted_proxy(os.environ)
        authorization = read_authorization(args.key_file)
        transport = httpx.HTTPTransport(proxy=proxy, retries=0)
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(180)) as client:
            summary = run(**options, run_live=True, sender=client.send, authorization=authorization,
                          transport_metadata={'mode': 'LOOPBACK_PROXY' if proxy else 'DIRECT',
                                              'proxy_sha256': digest(proxy.encode()) if proxy else None})
    else:
        summary = run(**options)
    print(json.dumps({'mode': summary['mode'], 'cases': summary['case_count'],
                      'scored': summary['scored_count'], 'new_wires': summary['new_wire_count']}))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        print('Judge runner failed closed; inspect local hash-only artifacts.', file=sys.stderr)
        sys.exit(1)
