"""Stage-scoped blind files for native Codex grading; no provider transport.

Use ``python -m scripts.rsi_native_codex_batches --run RUN --directory STAGE
--plan-sha256 PLAN --scope-sha256 SCOPE pack`` in WSL. Give the grader only
``blind-NNN.private.json``. Return a JSON list containing exactly one
``{trial, verdict, reason}`` per trial as ``blind-NNN-grades.private.json``.
The separate manifest and submissions contain identifying private bindings.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from rsik.codex_replay import retain
from rsik.events import canonical, digest
from rsik.locking import WorkspaceLock
from rsik.scheduling_local_f5 import _file_in_run
from scripts import rsi_native_codex_judge as bridge
from scripts.rsi_native_codex_judge import GRADES, SCHEMA, export_requests, ingest_response, load_scope


MANIFEST_SCHEMA = 'F5_LOCAL_CODEX_BLIND_BATCH_V1'


def read(path):
    return json.loads(Path(path).read_bytes())


def stage_path(directory, relative):
    """Resolve every input/output under this exact stage, including symlinks."""
    directory = Path(directory).resolve(strict=True)
    path = (directory / relative).resolve()
    if not path.is_relative_to(directory):
        raise ValueError('Blind batch path outside exact stage')
    return path


def batch_path(directory, number, suffix):
    if type(number) is not int or number < 1:
        raise ValueError('Batch number must be a positive integer')
    return stage_path(directory, f'codex-judge/blind-batches/blind-{number:03}{suffix}')


def context(run, directory, plan_sha256, scope_sha256):
    jobs, plan, scope = load_scope(run, directory, plan_sha256, scope_sha256)
    root = stage_path(directory, 'codex-judge/blind-batches')
    return jobs, plan, scope, root


def manifest_packet(run, directory, plan_sha256, scope_sha256, number):
    manifest = read(batch_path(directory, number, '-manifest.private.json'))
    if (not isinstance(manifest, dict)
            or set(manifest) != {'schema', 'number', 'directory', 'plan_sha256', 'scope_sha256', 'trials', 'packet_sha256'}
            or manifest['schema'] != MANIFEST_SCHEMA or manifest['number'] != number
            or manifest['directory'] != bridge.artifact_path(Path(directory).resolve(strict=True))
            or manifest['plan_sha256'] != plan_sha256 or manifest['scope_sha256'] != scope_sha256
            or not isinstance(manifest['trials'], list) or not 1 <= len(manifest['trials']) <= 20):
        raise ValueError('Blind manifest differs from exact frozen stage')
    packet, requests, trials, jobs = [], {}, set(), set()
    for pin in manifest['trials']:
        if (not isinstance(pin, dict) or set(pin) != {'trial', 'job_id', 'request_sha256'}
                or not isinstance(pin['trial'], str) or not re.fullmatch(r'[0-9a-f]{32}', pin['trial'])
                or not isinstance(pin['job_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]+', pin['job_id'])
                or pin['trial'] in trials or pin['job_id'] in jobs):
            raise ValueError('Invalid or duplicate blind manifest binding')
        trials.add(pin['trial'])
        jobs.add(pin['job_id'])
        path = stage_path(directory, f"codex-judge/requests/{pin['job_id']}.json")
        retained = read(_file_in_run(str(path), Path(run).resolve(strict=True)))
        request = retained['request']
        if (set(retained) != {'request', 'request_sha256'}
                or retained['request_sha256'] != pin['request_sha256']
                or digest(request) != pin['request_sha256']
                or request['job_id'] != pin['job_id'] or request['schema'] != SCHEMA
                or request['plan_sha256'] != plan_sha256 or request['scope_sha256'] != scope_sha256):
            raise ValueError('Frozen blind request binding changed')
        requests[pin['trial']] = retained
        packet.append({'trial': pin['trial'], 'messages': request['input']['messages']})
    packet.sort(key=lambda row: row['trial'])
    if digest(packet) != manifest['packet_sha256']:
        raise ValueError('Frozen blind packet binding changed')
    packet_path = batch_path(directory, number, '.private.json')
    if packet_path.exists() and read(packet_path) != packet:
        raise ValueError('Retained blind packet changed')
    return manifest, packet, requests


def manifests(root):
    return sorted(int(path.name.split('-')[1]) for path in root.glob('blind-*-manifest.private.json'))


def _pack(run, directory, plan_sha256, scope_sha256, *, number, maximum, prepare):
    if type(maximum) is not int or not 1 <= maximum <= 20:
        raise ValueError('Batch maximum must be between 1 and 20')
    _, _, _, root = context(run, directory, plan_sha256, scope_sha256)
    existing = manifests(root)
    assigned = set()
    for previous in existing:
        manifest, packet, _ = manifest_packet(run, directory, plan_sha256, scope_sha256, previous)
        ids = {row['job_id'] for row in manifest['trials']}
        if assigned & ids:
            raise ValueError('Judge assigned to multiple blind batches')
        assigned.update(ids)
        # A manifest is the allocation commit. Recover an interrupted packet write.
        retain(batch_path(directory, previous, '.private.json'), packet)
    if number is None:
        number = max(existing, default=0) + 1
    target = batch_path(directory, number, '-manifest.private.json')
    if number in existing:
        manifest, _, _ = manifest_packet(run, directory, plan_sha256, scope_sha256, number)
        return {'status': 'ALREADY_PACKED', 'number': number, 'count': len(manifest['trials'])}
    # Check the request directory before export_requests can write to it.
    stage_path(directory, 'codex-judge/requests')
    exported = export_requests(run, directory, plan_sha256, scope_sha256,
                               limit=maximum, exclude_job_ids=assigned, prepare=prepare)
    if not exported:
        return {'status': 'NO_UNASSIGNED_READY_JUDGES'}
    packet, pins = [], []
    for item in exported:
        path = _file_in_run(item['path'], Path(run).resolve(strict=True))
        if path != stage_path(directory, f"codex-judge/requests/{item['job_id']}.json"):
            raise ValueError('Exported request outside exact stage')
        retained = read(path)
        request = retained['request']
        if (retained['request_sha256'] != item['request_sha256']
                or digest(request) != item['request_sha256'] or request['job_id'] != item['job_id']
                or request['plan_sha256'] != plan_sha256 or request['scope_sha256'] != scope_sha256):
            raise ValueError('Exported request digest mismatch')
        trial = uuid4().hex
        pins.append({'trial': trial, 'job_id': item['job_id'], 'request_sha256': item['request_sha256']})
        packet.append({'trial': trial, 'messages': request['input']['messages']})
    packet.sort(key=lambda row: row['trial'])
    # Reject an orphan/conflicting packet before committing its assignment.
    packet_path = batch_path(directory, number, '.private.json')
    if packet_path.exists() and read(packet_path) != packet:
        raise ValueError('Conflicting unassigned blind packet')
    retain(target, {'schema': MANIFEST_SCHEMA, 'number': number,
                    'directory': bridge.artifact_path(Path(directory).resolve(strict=True)), 'plan_sha256': plan_sha256,
                    'scope_sha256': scope_sha256, 'trials': pins, 'packet_sha256': digest(packet)})
    retain(packet_path, packet)
    return {'status': 'PACKED', 'number': number, 'count': len(packet), 'packet': str(packet_path)}


def validate_blind_grades(trial_ids, grades):
    """Reject partial or malformed packets before sending any row to the Jobs owner."""
    if not isinstance(grades, list) or len(grades) != len(trial_ids):
        raise ValueError('Expected exact complete blind trial set')
    seen = set()
    for row in grades:
        if (not isinstance(row, dict) or set(row) != {'trial', 'verdict', 'reason'}
                or not isinstance(row['trial'], str) or row['trial'] not in trial_ids or row['trial'] in seen
                or not isinstance(row['verdict'], str) or row['verdict'] not in GRADES
                or not isinstance(row['reason'], str) or not row['reason'].strip() or len(row['reason']) > 32768):
            raise ValueError('Expected unique complete trials with valid verdict and bounded nonempty reason')
        seen.add(row['trial'])


def preflight(run, directory, plan_sha256, scope_sha256, number, prepare):
    """Validate the complete batch before retaining grades or claiming any Job."""
    jobs, plan, _, _ = context(run, directory, plan_sha256, scope_sha256)
    manifest, _, requests = manifest_packet(run, directory, plan_sha256, scope_sha256, number)
    grades = read(batch_path(directory, number, '-grades.private.json'))
    validate_blind_grades(requests, grades)
    bodies = []
    lookup = {pin['trial']: pin for pin in manifest['trials']}
    for row in grades:
        pin = lookup[row['trial']]
        job = jobs.get(pin['job_id'])
        if job is None or job['status'] not in {'READY', 'DONE', 'RUNNING'}:
            raise ValueError('Blind ingest requires READY, recoverable expired local owner, or identical DONE Judge')
        recovery = None
        if job['status'] == 'RUNNING':
            with jobs.connection() as cx:
                validate_expired_local_owner(jobs, job, cx)
            recovery = job
        frozen = requests[row['trial']]
        current = bridge.request_for(jobs, job, run, directory, plan, plan_sha256, scope_sha256, prepare=prepare)
        if current != frozen:
            raise ValueError('Frozen blind request differs from current native evidence')
        body = {'schema': SCHEMA, 'job_id': pin['job_id'], 'request_sha256': pin['request_sha256'],
                'result': {'verdict': row['verdict'], 'reason': row['reason']}}
        result = bridge.validated_result(frozen, body)
        request_path = stage_path(directory, f"codex-judge/requests/{pin['job_id']}.json")
        response_path = stage_path(directory, f"codex-judge/responses/{pin['job_id']}.json")
        result.update(request_path=bridge.artifact_path(request_path), response_path=bridge.artifact_path(response_path))
        if job['status'] == 'DONE' and job['result'] != result:
            raise ValueError('Terminal Judge result cannot be replaced')
        submission = batch_path(directory, number, f"-submissions/{pin['job_id']}.json")
        for path in (submission, response_path):
            if path.exists() and path.read_bytes() != canonical(body):
                raise ValueError('Conflicting retained grade response')
        bodies.append((submission, body, recovery))
    return bodies


def validate_expired_local_owner(jobs, job, cx):
    """Read-only eligibility check; even completed provider dispatches forbid recovery."""
    if (job['kind'] != 'judge' or job['status'] != 'RUNNING'
            or not isinstance(job['owner_token'], str) or not job['owner_token'].startswith(bridge.MODE + ':')
            or job['lease_until'] is None or job['lease_until'] > jobs.clock()
            or job['attempt_no'] >= job['max_attempts'] or job['result'] is not None
            or cx.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=?', (job['job_id'],)).fetchone()):
        raise ValueError('Expired local Judge recovery requires inactive lease, retry allowance, and no provider history')


def recover_local_owner(jobs, expected, scope):
    """Recover only the preflighted job, atomically fencing any changed owner."""
    with jobs.connection(write=True) as cx:
        raw = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (expected['job_id'],)).fetchone()
        current = jobs.get(expected['job_id'], cx=cx)
        if (current != expected or any(current['identity'].get(key) != value for key, value in scope.items())):
            raise ValueError('Expired local Judge changed after complete batch validation')
        validate_expired_local_owner(jobs, current, cx)
        # Reuse Jobs' existing attempt close/event machinery without scanning or
        # recovering any other expired job in this or another stage.
        jobs._recover(cx, raw, jobs.clock())


def _ingest(run, directory, plan_sha256, scope_sha256, number, prepare):
    bodies = preflight(run, directory, plan_sha256, scope_sha256, number, prepare)
    jobs, _, scope = load_scope(run, directory, plan_sha256, scope_sha256)
    output = []
    for path, body, recovery in bodies:
        if recovery is not None:
            recover_local_owner(jobs, recovery, scope)
        retain(path, body)
        state = ingest_response(run, directory, plan_sha256, scope_sha256, path, prepare=prepare)
        output.append({'job_id': body['job_id'], 'state': state})
    # Stable receipt permits resume after any individual fenced completion.
    retain(batch_path(directory, number, '-ingest.private.json'),
           {'number': number, 'job_ids': sorted(body['job_id'] for _, body, _ in bodies)})
    return {'status': 'INGESTED', 'number': number, 'count': len(output), 'results': output}


def pack(run, directory, plan_sha256, scope_sha256, *, number=None, maximum=4,
         prepare=bridge.prepare_native_input):
    context(run, directory, plan_sha256, scope_sha256)
    with WorkspaceLock(stage_path(directory, 'codex-judge/blind-batches/batch.lock'), plan_sha256):
        return _pack(run, directory, plan_sha256, scope_sha256, number=number, maximum=maximum, prepare=prepare)


def ingest(run, directory, plan_sha256, scope_sha256, number, *, prepare=bridge.prepare_native_input):
    context(run, directory, plan_sha256, scope_sha256)
    with WorkspaceLock(stage_path(directory, 'codex-judge/blind-batches/batch.lock'), plan_sha256):
        return _ingest(run, directory, plan_sha256, scope_sha256, number, prepare)


def pump(run, directory, plan_sha256, scope_sha256, *, maximum=4, prepare=bridge.prepare_native_input):
    _, _, _, root = context(run, directory, plan_sha256, scope_sha256)
    with WorkspaceLock(stage_path(directory, 'codex-judge/blind-batches/batch.lock'), plan_sha256):
        finished = []
        for number in manifests(root):
            if batch_path(directory, number, '-grades.private.json').is_file():
                preflight(run, directory, plan_sha256, scope_sha256, number, prepare)
                finished.append(number)
        ingested = [_ingest(run, directory, plan_sha256, scope_sha256, number, prepare) for number in finished]
        return {'ingested': ingested, 'next': _pack(run, directory, plan_sha256, scope_sha256,
                                                 number=None, maximum=maximum, prepare=prepare)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', required=True, type=Path)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--plan-sha256', required=True)
    parser.add_argument('--scope-sha256', required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('pack', 'ingest', 'pump'):
        child = commands.add_parser(command)
        if command == 'ingest':
            child.add_argument('number', type=int)
        else:
            child.add_argument('--max', dest='maximum', type=int, default=4)
            if command == 'pack':
                child.add_argument('--number', type=int)
    args = parser.parse_args()
    if os.name == 'nt':
        parser.error('Run batches in WSL so Jobs SQLite access has one host; Windows callable tests only')
    kwargs = vars(args)
    command = kwargs.pop('command')
    print(json.dumps(globals()[command](**kwargs), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
