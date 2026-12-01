"""Read-only all-attempt consumption supplement for a frozen LOCAL prompt pilot.

This does not settle jobs, repair eligibility, price usage, or make provider calls.
Run only against a closed run or an offline consistent copy of its billing ledger.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from rsik.events import digest
from scripts.report_rsi_prompt_parameter import GRADES, read


def checked(condition, message):
    if not condition:
        raise ValueError(message)


def local(path, root):
    path = path.resolve(strict=True)
    checked(path.is_relative_to(root), 'Evidence escaped run')
    return path


def command_run(value):
    supplied = value.replace('\\', '/')
    if os.name != 'nt' and re.match(r'^[A-Za-z]:/', supplied):
        supplied = f'/mnt/{supplied[0].lower()}{supplied[2:]}'
    return Path(supplied).resolve()


def usage_summary(wires):
    # Same receipt rules as native extract_usage: complete nonnegative integer pairs.
    known = {wire: row['usage'] for wire, row in wires.items() if row.get('usage') is not None}
    unknown = sorted(set(wires) - set(known))
    return {'status': 'PARTIAL' if known and unknown else ('MEASURED' if known else 'UNKNOWN'),
            'known_unique_wires': len(known), 'unknown_usage_wires': len(unknown),
            'input_tokens': sum(row['input_tokens'] for row in known.values()) if known else None,
            'output_tokens': sum(row['output_tokens'] for row in known.values()) if known else None,
            'wire_usage': known, 'unknown_wire_ids': unknown}


def audit(run: Path, stage: Path):
    run = Path(run).resolve(strict=True)
    stage = local(Path(stage), run)
    plan, scope = read(stage / 'plan.json'), read(stage / 'scope.json')
    pin = sha256((stage / 'scope.json').read_bytes()).hexdigest()
    plan_pin = digest(plan)
    checked(plan_pin == (stage / 'plan.sha256').read_text().strip(), 'Plan SHA changed')
    candidate = scope['candidate']['candidate_id']
    checked(re.fullmatch(r'F5-PROMPT-[a-f0-9]{12}', candidate), 'Invalid pilot ID')
    checked(plan.get('mode') == 'LOCAL_LIVE_F5' and plan.get('cases'), 'Expected LOCAL prompt pilot plan')
    rows = plan['cases']
    qids = [row['identity']['qid'] for row in rows]
    checked(len(qids) == len(set(qids)), 'Duplicate planned qid')
    checked(len(scope['qids']) == len(set(scope['qids'])) and set(qids) == set(scope['qids']), 'Scope qids changed')
    expected = {}
    for row in rows:
        identity, qa = row['identity'], row['qa']
        checked(identity['candidate_id'] == candidate and identity['experiment_id'] == scope['experiment_id']
                and qa['arm'] == 'PROMPT' and qa['prompt_pilot_id'] == candidate
                and qa['prompt_pilot_scope_sha256'] == pin, 'Plan scope identity mismatch')
        # Exactly Jobs.enqueue identity calculation, without constructing its writable store.
        job = digest({'schema': 'rsi-scheduled-job/v1', 'kind': 'qa', 'identity': identity})
        checked(job[:16] not in expected, 'Ambiguous job prefix')
        expected[job[:16]] = (job, row)
    assessment_path = stage / 'assessment.json'
    formal = {}
    assessment = read(assessment_path) if assessment_path.exists() else None
    if assessment:
        checked(assessment.get('plan_sha256') == plan_pin and assessment.get('scope_sha256') == pin
                and assessment.get('candidate_id') == candidate, 'Assessment scope mismatch')
        for row in assessment.get('rows', []):
            checked(row['qid'] not in formal, 'Duplicate formal qid')
            formal[row['qid']] = row['parent_grade'] in GRADES and row['candidate_grade'] in GRADES
    commands = []
    for path in sorted((run / 'launcher').glob('*/command.json')):
        command = read(local(path, run))
        prefix = path.parent.name.split('-a')[0]
        if prefix not in expected and command.get('prompt_pilot_scope_sha256') != pin:
            continue
        checked(prefix in expected, 'Unplanned attempt claims this scope')
        job, row = expected[prefix]
        attempt = path.parent.name
        checked(re.fullmatch(re.escape(prefix) + r'-a[1-9][0-9]*', attempt), 'Invalid attempt number')
        checked(command.get('attempt_id') == attempt and command.get('qid') == row['identity']['qid']
                and command.get('arm_id') == 'PROMPT' and command.get('mode') == 'LIVE_METERED'
                and command.get('schema_version') == 1 and command_run(command['run_dir']) == run
                and command.get('prompt_pilot_id') == candidate
                and command.get('prompt_pilot_scope_sha256') == pin
                and command.get('prompt_pilot_size') == row['qa'].get('prompt_pilot_size'),
                'Launcher identity mismatch')
        commands.append((job, row, attempt, command))
    wires, wire_owners, attempts = {}, {}, []
    # SQLite URI mode=ro forbids initialization and all writes. Never instantiate Jobs.
    with closing(sqlite3.connect((run / 'f5-billing-receipts.sqlite3').as_uri() + '?mode=ro', uri=True)) as ledger:
        ledger.execute('BEGIN')
        ledger_has_digest = 'digest' in {row[1] for row in ledger.execute('PRAGMA table_info(receipts)')}
        for job, row, attempt, command in commands:
            qid = row['identity']['qid']
            directory = run / 'qa-attempts/PROMPT' / sha256(qid.encode()).hexdigest()[:20] / attempt
            item = {'job_id': job, 'qid': qid, 'attempt_id': attempt,
                    'formal_pair_eligible': formal.get(qid, 'UNKNOWN'),
                    'observed_answer_terminal': False, 'observation_status': 'ATTEMPTED_BUT_UNOBSERVABLE',
                    'usage': usage_summary({}),
                    'generation_http_statuses': [], 'wire_ids': []}
            attempts.append(item)
            if not (directory / 'receipt.json').exists():
                continue
            local(directory, run)
            effective = read(directory / 'command.json')
            received = directory / 'command-received.json'
            checked(read(received) == command if received.exists() else effective == command,
                    'Raw received command differs from launcher')
            checked({**effective, 'timeout_seconds': command['timeout_seconds']} == command
                    and effective.get('timeout_seconds') in (30, 50), 'Effective command changed beyond deadline')
            raw = read(local(directory / 'receipt.json', run))
            checked(raw.get('qid') == qid and raw.get('attempt_id') == attempt and raw.get('local_arm') == 'PROMPT'
                    and raw.get('case_id', qid) == qid and raw.get('arm_id', candidate) == candidate,
                    'Raw QA identity mismatch')
            observations = raw.get('observations', {})
            checked(not observations or (observations.get('attempt_id') == attempt
                    and observations.get('phase') == 'application'), 'Provider observation identity mismatch')
            item.update(observation_status='OBSERVED', raw_status=raw.get('status'),
                        qa_receipt_sha256=sha256((directory / 'receipt.json').read_bytes()).hexdigest())
            events = raw.get('events', [])
            answer = ''.join(event.get('data', {}).get('content', '') for event in events if event.get('event') == 'answer_chunk')
            if raw.get('status') == 'RETURNED' and answer.strip() and events and events[-1].get('event') == 'done':
                stream = (directory / 'raw.sse').read_bytes()
                checked(sha256(stream).hexdigest() == raw.get('sse_sha256'), 'SSE hash mismatch')
                parsed = []
                for block in stream.decode().replace('\r\n', '\n').split('\n\n'):
                    names = [line[6:].strip() for line in block.splitlines() if line.startswith('event:')]
                    data = [line[5:].strip() for line in block.splitlines() if line.startswith('data:')]
                    if names and data:
                        parsed.append({'event': names[0], 'data': json.loads('\n'.join(data))})
                checked(parsed == events and (directory / 'answer.txt').read_text(encoding='utf-8') == answer,
                        'Answer SSE evidence mismatch')
                item['observed_answer_terminal'] = (sum(event.get('event') == 'done' for event in events) == 1
                                                    and not any(event.get('event') == 'error' for event in events))
            own_wires = {}
            for call in observations.get('provider', []):
                if not call.get('send_started'):
                    continue
                wire, receipt = call.get('wire_id'), call.get('receipt')
                if not wire:
                    item['unobservable_provider_requests'] = item.get('unobservable_provider_requests', 0) + 1
                    continue
                checked(isinstance(receipt, dict), 'Missing attributed billing receipt')
                saved = ledger.execute('SELECT payload' + (',digest' if ledger_has_digest else '')
                                       + ' FROM receipts WHERE wire_id=?', (wire,)).fetchone()
                if saved is not None and ledger_has_digest:
                    checked(sha256(saved[0].encode()).hexdigest() == saved[1], 'Billing payload digest mismatch')
                checked(saved is not None and json.loads(saved[0]) == receipt, 'Billing ledger receipt mismatch')
                checked(receipt.get('wire_id') == wire and receipt.get('model') == call.get('model')
                        and receipt.get('request_sha256') == call.get('request_sha256')
                        and re.fullmatch('[a-f0-9]{64}', str(call.get('request_sha256'))), 'Wire request identity mismatch')
                usage = receipt.get('usage')
                checked(usage is None or (isinstance(usage, dict) and all(type(usage.get(key)) is int
                        and usage[key] >= 0 for key in ('input_tokens', 'output_tokens'))), 'Invalid token counts')
                if usage and receipt.get('budget') in {'glm', 'gpt_judge'}:
                    checked(all(type(receipt.get(bound)) is int and usage[key] <= receipt[bound]
                                for key, bound in (('input_tokens', 'input_bound'), ('output_tokens', 'output_bound'))),
                            'Usage exceeds receipt bounds')
                checked(wire not in wire_owners or wire_owners[wire] == attempt, 'Wire attributed across attempts')
                checked(wire not in wires or wires[wire] == receipt, 'Conflicting duplicate wire')
                wire_owners[wire], wires[wire], own_wires[wire] = attempt, receipt, receipt
                if call.get('provider_phase') == 'generation' and type(call.get('http_status')) is int:
                    status = {'wire_id': wire, 'http_status': call['http_status']}
                    checked(100 <= status['http_status'] <= 599, 'Invalid HTTP status')
                    if status not in item['generation_http_statuses']:
                        item['generation_http_statuses'].append(status)
            checked(set(raw.get('unknown_wire_ids', [])) <= set(own_wires), 'Unbound unknown wire')
            item['wire_ids'] = sorted(own_wires)
            item['usage'] = usage_summary(own_wires)
    observed_ids = {item['attempt_id'] for item in attempts}
    for qid in qids:
        directory = run / 'qa-attempts/PROMPT' / sha256(qid.encode()).hexdigest()[:20]
        for path in directory.glob('*/command.json'):
            raw_command = read(path)
            if raw_command.get('prompt_pilot_scope_sha256') == pin:
                checked(path.parent.name in observed_ids, 'Raw attempt lacks a bound launcher')
    return {'schema': 'F5_LOCAL_PROMPT_PILOT_ALL_ATTEMPTS_V1', 'candidate_id': candidate,
            'plan_sha256': plan_pin, 'scope_sha256': pin, 'official_gate_changed': False,
            'formal_gate': assessment.get('gate') if assessment else None,
            'planned_cases': len(qids), 'attempt_count': len(attempts),
            'unattempted_qids': sorted(set(qids) - {item['qid'] for item in attempts}),
            'attempted_but_unobservable': sum(item['observation_status'] != 'OBSERVED' for item in attempts),
            'usage': usage_summary(wires), 'attempts': attempts, 'model_calls_added': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('stage', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = json.dumps(audit(args.run, args.stage), ensure_ascii=False, indent=2)
    if args.output:
        # Explicit opt-in artifact; never overwrite retained evidence.
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(result + '\n')
    else:
        print(result)


if __name__ == '__main__':
    main()
