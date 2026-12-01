"""Single frozen-panel Judge subprocess: native async transport, offline unless opted in.

Reuses the calibrated F5 input builder, rubric, parser, route and cumulative ledger.
Only proven safe failures retry; interrupted claims and ambiguous wire outcomes remain UNKNOWN.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import asyncio
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import traceback
import re
import subprocess
import tempfile
import sys
import uuid
from decimal import Decimal
import time

sys.dont_write_bytecode = True
DEFAULT_HELPERS = Path(__file__).resolve().parent
ORIGINAL_JUDGE_LEDGER = Path('C:/Users/22088/.codex/worktrees/rsi-s2/RAG knowledge/var/rsi-first-stage/f5/f5-live-openai-judge.sqlite3')
OUTPUT_BOUND = 16384
SETTLED_TERMINAL_STATUSES = frozenset({'SCORED', 'EVIDENCE_UNKNOWN', 'OUTPUT_LIMIT'})


class ConfirmedNotExecuted(ValueError):
    """Failure before obtaining a durable live claim or entering transport."""


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def pinned(path, expected):
    path = Path(path)
    require(not path.is_symlink(), 'symlink input forbidden')
    raw = path.read_bytes()
    require(isinstance(expected, str) and len(expected) == 64 and digest(raw) == expected,
            'input SHA256 mismatch')
    return raw


def helpers(directory):
    directory = Path(directory).resolve()
    # Keep the local reviewed transport; recover only missing historical helpers.
    sys.path.insert(1, str(directory))
    inputs = importlib.import_module('f5_judge_inputs')
    nested = importlib.import_module('f5_nested_panel_inputs')
    judge = importlib.import_module('f5_judge_runner')
    return inputs, nested, judge


def approved_cases(args, nested, receipt):
    panels = nested.load_nested_panels(
        args.panel_manifest, expected_manifest_sha256=args.panel_sha256,
        archive_csv=args.source_csv, expected_source_sha256=args.source_sha256,
        dev20_selection_path=args.dev20_selection, expected_dev20_sha256=args.dev20_sha256)
    scope_path = getattr(args, 'expansion_scope', None)
    scope_sha256 = getattr(args, 'expansion_scope_sha256', None)
    require(bool(scope_path) == bool(scope_sha256), 'expansion scope and SHA256 must be paired')
    latency_path = getattr(args, 'latency_dev20_scope', None)
    latency_pin = getattr(args, 'latency_dev20_scope_sha256', None)
    require(bool(latency_path) == bool(latency_pin), 'latency scope and SHA256 must be paired')
    followup_path = getattr(args, 'followup_baseline_scope', None)
    followup_pin = getattr(args, 'followup_baseline_scope_sha256', None)
    require(bool(followup_path) == bool(followup_pin), 'followup scope and SHA256 must be paired')
    siblings_path = getattr(args, 'followup_siblings_scope', None)
    siblings_pin = getattr(args, 'followup_siblings_scope_sha256', None)
    require(bool(siblings_path) == bool(siblings_pin), 'sibling scope and SHA256 must be paired')
    expansion_path = getattr(args, 'followup_expansion_scope', None)
    expansion_pin = getattr(args, 'followup_expansion_scope_sha256', None)
    require(bool(expansion_path) == bool(expansion_pin), 'followup expansion scope and SHA256 must be paired')
    descendant_path = getattr(args, 'active_descendant_scope', None)
    descendant_pin = getattr(args, 'active_descendant_scope_sha256', None)
    require(bool(descendant_path) == bool(descendant_pin), 'active descendant scope and SHA256 must be paired')
    receipt_pins = receipt.get('frozen_input_pins', {})
    pilot_path = getattr(args, 'prompt_pilot_scope', None)
    pilot_pin = getattr(args, 'prompt_pilot_scope_sha256', None)
    require(bool(pilot_path) == bool(pilot_pin), 'PROMPT pilot scope and SHA256 must be paired')
    require(bool(pilot_path) == bool(receipt_pins.get('prompt_pilot_scope_sha256'))
            and bool(pilot_path) == bool(receipt_pins.get('prompt_pilot_id')),
            'PROMPT pilot receipt requires its exact Judge scope')
    require('prompt_pilot_size' not in receipt_pins or bool(pilot_path),
            'PROMPT pilot expansion receipt requires its exact Judge scope')
    if pilot_path:
        require(not any((scope_path, latency_path, followup_path, siblings_path, expansion_path, descendant_path)),
                'PROMPT pilot scope cannot mix with other scopes')
        from f5_local_live_qa import (prompt_pilot_scope, prompt_pilot_source, prompt_pilot_candidate,
                                    ROOT, PROMPT_PILOT_FOLDER, pinned as qa_pinned, LATENCY_SOURCE_SHA)
        native = ROOT/'runs/dev60-native-r1'
        scope = json.loads(pinned(pilot_path, pilot_pin))
        pilot_id = scope.get('candidate', {}).get('candidate_id')
        command = {'run_dir': str(native), 'arm_id': 'PROMPT', 'qid': args.qid,
                   'timeout_seconds': 50, 'prompt_pilot_id': pilot_id, 'prompt_pilot_scope_sha256': pilot_pin}
        expanded = scope.get('size') == 60
        if expanded:
            command['prompt_pilot_size'] = 60
        require((type(receipt_pins.get('prompt_pilot_size')) is int
                 and receipt_pins['prompt_pilot_size'] == 60) if expanded
                else 'prompt_pilot_size' not in receipt_pins,
                'PROMPT pilot raw expansion activation size mismatch')
        prompt_pilot_scope(command)
        expected_path = native/PROMPT_PILOT_FOLDER/pilot_id
        if expanded:
            expected_path = expected_path/'expand-60'
        require(not Path(pilot_path).is_symlink()
                and Path(pilot_path).absolute() == Path(pilot_path).resolve(strict=True)
                and Path(pilot_path).resolve(strict=True) == expected_path/'scope.json',
                'PROMPT pilot Judge scope must retain exact native path')
        prompt_pilot_source(command)
        reference = qa_pinned(ROOT/'frozen/router-dev200-20261117-r3/source_fingerprint.json',
            'bfbb4357eaf3bed37e7e4e7034b031d168c99f55519774b1606c265e6fb09723')
        prompt_pilot_candidate(command, reference['config_body'])
        cases = tuple(case for case in panels.cases if case.case.item_id in scope['qids'])
        require(len(cases) == (len(scope['qids']) if expanded else 20)
                and all(not case.review_required for case in cases),
                'PROMPT pilot Judge requires reviewed frozen dispatch panel' if expanded
                else 'PROMPT pilot Judge requires reviewed frozen DEV20')
        require(receipt.get('arm_id') == pilot_id and receipt.get('case_id') == args.qid
                and receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA
                and receipt_pins.get('prompt_pilot_id') == pilot_id
                and receipt_pins.get('prompt_pilot_scope_sha256') == pilot_pin
                and receipt_pins.get('manifest_sha256') == scope['manifest_sha256']
                and receipt_pins.get('candidate_source_sha256') == LATENCY_SOURCE_SHA,
                'PROMPT pilot QA raw identity/source/scope/manifest pins mismatch')
        require(not any(key in receipt_pins for key in ('active_descendant_scope_sha256', 'active_descendant_id',
                    'followup_expansion_scope_sha256', 'followup_expansion_size',
                    'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256',
                    'latency_dev20_scope_sha256', 'expansion_scope_sha256', 'expansion_size',
                    'descendant_authority_sha256')),
                'PROMPT pilot receipt mixed scope pins')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'PROMPT pilot QA must retain native E50')
        if args.qid == 'qst_0017':
            require(getattr(args, 'reference_evidence', None)
                    and getattr(args, 'reference_evidence_sha256', None) ==
                    'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac',
                    'PROMPT pilot qst_0017 requires identical reviewed reference evidence')
        return cases, panels.metadata
    require(bool(descendant_path) == bool(receipt_pins.get('active_descendant_scope_sha256')),
            'active descendant receipt requires its exact Judge scope')
    if descendant_path:
        require(not any((scope_path, latency_path, followup_path, siblings_path, expansion_path)),
                'active descendant scope cannot mix with other scopes')
        from f5_local_live_qa import (active_descendant_scope, active_descendant_source,
                                    active_descendant_candidate, ROOT, pinned as qa_pinned, LATENCY_SOURCE_SHA)
        native = ROOT/'runs/dev60-native-r1'
        scope = json.loads(pinned(descendant_path, descendant_pin))
        child_id = scope.get('candidate', {}).get('candidate_id')
        command = {'run_dir': str(native), 'arm_id': scope.get('direction'), 'qid': args.qid,
                   'timeout_seconds': 50, 'active_descendant_id': child_id,
                   'active_descendant_scope_sha256': descendant_pin}
        active_descendant_scope(command)
        require(Path(descendant_path).resolve(strict=True) ==
                native/'stage1-prompt-parameter-next'/'descendants'/child_id/'scope.json',
                'active descendant Judge scope must retain exact native child path')
        active_descendant_source(command)
        reference = qa_pinned(ROOT/'frozen/router-dev200-20261117-r3/source_fingerprint.json',
            'bfbb4357eaf3bed37e7e4e7034b031d168c99f55519774b1606c265e6fb09723')
        active_descendant_candidate(command, reference['config_body'])
        cases = tuple(case for case in panels.cases if case.case.item_id in scope['qids'])
        require(len(cases) == 20 and all(not case.review_required for case in cases),
                'active descendant Judge requires original reviewed frozen DEV20')
        require(receipt.get('arm_id') == child_id and receipt.get('case_id') == args.qid
                and receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA
                and receipt_pins.get('active_descendant_id') == child_id
                and receipt_pins.get('active_descendant_scope_sha256') == descendant_pin
                and receipt_pins.get('manifest_sha256') == scope['manifest_sha256']
                and receipt_pins.get('candidate_source_sha256') == LATENCY_SOURCE_SHA,
                'active descendant QA raw identity/source/scope/manifest pins mismatch')
        require(not any(key in receipt_pins for key in ('followup_expansion_scope_sha256',
                    'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256',
                    'latency_dev20_scope_sha256', 'expansion_scope_sha256')),
                'active descendant receipt mixed scope pins')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'active descendant QA must retain native E50')
        if args.qid == 'qst_0017':
            require(getattr(args, 'reference_evidence', None)
                    and getattr(args, 'reference_evidence_sha256', None) ==
                    'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac',
                    'active descendant qst_0017 requires identical reviewed reference evidence')
        return cases, panels.metadata
    if expansion_path:
        require(not any((scope_path, latency_path, followup_path, siblings_path)),
                'followup expansion scope cannot mix with other scopes')
        from f5_local_live_qa import (followup_expansion_scope, followup_expansion_source,
                                    followup_sibling_candidate, LATENCY_SOURCE_SHA)
        native = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        scope = json.loads(pinned(expansion_path, expansion_pin))
        size = scope.get('size')
        require(type(size) is int and size in (60, 100, 160), 'unsupported followup expansion size')
        expected = native/'stage1-prompt-parameter-next'/f'expand-{size}'/'scope.json'
        require(Path(expansion_path).resolve(strict=True) == expected,
                'followup expansion scope must retain exact native size path')
        actual_arm = receipt.get('arm_id')
        matches = [direction for direction, binding in scope.get('candidates', {}).items()
                   if binding.get('candidate_id') == actual_arm]
        arm = 'BASELINE' if actual_arm == 'BASELINE' else (matches[0] if len(matches) == 1 else None)
        require(arm is not None, 'QA arm outside followup expansion scope')
        command = {'run_dir': str(native), 'arm_id': arm, 'qid': args.qid,
                   'followup_expansion_scope_sha256': expansion_pin, 'followup_expansion_size': size}
        followup_expansion_scope(command)
        followup_expansion_source(command)
        if arm != 'BASELINE':
            from f5_local_live_qa import ROOT, pinned as qa_pinned
            reference = qa_pinned(ROOT/'frozen/router-dev200-20261117-r3/source_fingerprint.json',
                'bfbb4357eaf3bed37e7e4e7034b031d168c99f55519774b1606c265e6fb09723')
            followup_sibling_candidate(command, reference['config_body'])
        cases = tuple(case for case in panels.cases if case.case.item_id in scope['panel_qids'])
        require(len(cases) == size and all(not case.review_required for case in cases),
                'followup expansion Judge requires reviewed original frozen cases')
        pins = receipt.get('frozen_input_pins', {})
        require(receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA
                and pins.get('followup_expansion_scope_sha256') == expansion_pin
                and pins.get('followup_expansion_size') == size
                and pins.get('manifest_sha256') == scope['manifest_sha256'],
                'followup expansion QA raw source/scope/manifest pins mismatch')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'followup expansion QA must retain native E50')
        if args.qid == 'qst_0017':
            require(getattr(args, 'reference_evidence', None)
                    and getattr(args, 'reference_evidence_sha256', None) == 'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac',
                    'followup expansion qst_0017 requires identical reviewed reference evidence')
        return cases, panels.metadata
    if siblings_path:
        require(not scope_path and not latency_path and not followup_path,
                'sibling scope cannot mix with other scopes')
        from f5_local_live_qa import followup_siblings_source, LATENCY_SOURCE_SHA
        native = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        require(Path(siblings_path).resolve(strict=True) == native/'stage1-prompt-parameter-next/siblings/scope.json',
                'sibling scope must retain native cumulative run')
        scope = json.loads(pinned(siblings_path, siblings_pin))
        matches = [arm for arm, binding in scope.get('candidates', {}).items()
                   if binding['candidate_id'] == receipt.get('arm_id')]
        require(len(matches) == 1, 'QA candidate outside sibling scope')
        command = {'run_dir': str(native), 'arm_id': matches[0], 'qid': args.qid,
                   'followup_siblings_scope_sha256': siblings_pin}
        followup_siblings_source(command)
        cases = tuple(case for case in panels.cases if case.case.item_id in scope['qids'])
        require(len(cases) == 20 and all(not case.review_required for case in cases),
                'sibling Judge requires original reviewed frozen Gold DEV20')
        require(receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA
                and receipt.get('frozen_input_pins', {}).get('followup_siblings_scope_sha256') == siblings_pin,
                'sibling QA source or scope pin mismatch')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'sibling QA must retain native E50')
        if args.qid == 'qst_0017':
            require(getattr(args, 'reference_evidence', None)
                    and getattr(args, 'reference_evidence_sha256', None) == 'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac',
                    'sibling qst_0017 requires identical reviewed reference evidence')
        return cases, panels.metadata
    if followup_path:
        require(not scope_path and not latency_path, 'followup scope cannot mix with other scopes')
        from f5_local_live_qa import followup_baseline_source, LATENCY_SOURCE_SHA
        native = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        expected = native/'stage1-prompt-parameter-next/baseline-fill/scope.json'
        require(Path(followup_path).resolve(strict=True) == expected,
                'followup scope must retain native cumulative run')
        followup_baseline_source({'run_dir': str(native), 'arm_id': 'BASELINE', 'qid': args.qid,
                                  'followup_baseline_scope_sha256': followup_pin})
        scope = json.loads(pinned(followup_path, followup_pin))
        cases = tuple(case for case in panels.cases if case.case.item_id in scope['qids'])
        require(len(cases) == 2 and all(not case.review_required for case in cases),
                'followup Judge requires exactly two reviewed original frozen Gold cases')
        require(receipt.get('arm_id') == 'BASELINE'
                and receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA
                and receipt.get('frozen_input_pins', {}).get('followup_baseline_scope_sha256') == followup_pin,
                'followup QA source or scope pin mismatch')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'followup baseline must retain native E50')
        return cases, panels.metadata
    if latency_path:
        require(not scope_path, 'latency and expansion scopes cannot mix')
        from f5_local_live_qa import latency_source, LATENCY_SOURCE_SHA, SNAPSHOT
        native = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        require(Path(latency_path).resolve(strict=True) == native/'latency-dev20/scope.json',
                'latency scope must use native cumulative run')
        latency_source({'run_dir': str(native), 'arm_id': 'BASELINE', 'qid': args.qid,
                        'latency_dev20_scope_sha256': latency_pin})
        panel = panels.prepare(20)
        scope = json.loads(pinned(latency_path, latency_pin))
        require([case.case.item_id for case in panel.addon_cases] == scope['qids'],
                'latency Judge panel differs from frozen first20')
        require(receipt.get('arm_id') == 'BASELINE'
                and receipt.get('source', {}).get('source_manifest_sha256') == LATENCY_SOURCE_SHA,
                'latency QA must bind exact optimized BASELINE source')
        metrics = [row.get('metrics', {}) for row in receipt.get('observations', {}).get('retrieval', [])]
        require(metrics and all(row.get('retrieval_deadline_seconds') == 50 for row in metrics),
                'latency QA must retain native 50-second retrieval deadline')
        return panel.addon_cases, panel.metadata
    if not scope_path:
        panel = panels.prepare(60)
        return panel.addon_cases, panel.metadata
    scope = json.loads(pinned(scope_path, scope_sha256))
    require(scope.get('schema') == 'F5_LOCAL_EXPANSION_SCOPE_V1', 'invalid expansion scope schema')
    size = scope.get('size')
    require(type(size) is int and size in (100, 160, 200), 'unsupported expansion size')
    groups = {}
    for name in ('panel_qids', 'baseline_qids', 'candidate_qids'):
        values = scope.get(name)
        require(isinstance(values, list) and all(isinstance(qid, str) and qid for qid in values)
                and len(values) == len(set(values)), 'invalid expansion qid list')
        groups[name] = set(values)
    panel_qids = groups['panel_qids']
    require(len(panel_qids) == size and groups['baseline_qids'] <= panel_qids
            and groups['candidate_qids'] <= panel_qids, 'expansion panel or arm membership mismatch')
    cases = tuple(case for case in panels.cases if case.case.item_id in panel_qids)
    require(len(cases) == size, 'expansion panel outside frozen cases')
    approved_qids = groups['baseline_qids'] | groups['candidate_qids']
    require(all(not case.review_required for case in cases if case.case.item_id in approved_qids),
            'expansion calls include unreviewed frozen cases')
    require(scope.get('candidate_id') == 'F5-PROMPT-9f348388b741', 'unsupported expansion candidate')
    arm = receipt.get('arm_id')
    require(arm in ('BASELINE', scope['candidate_id']), 'QA arm outside expansion scope')
    allowed = groups['baseline_qids' if arm == 'BASELINE' else 'candidate_qids']
    require(args.qid in allowed, 'qid outside approved expansion arm')
    return cases, panels.metadata


def prepare_case(args, inputs, nested):
    raw = pinned(args.qa_receipt, args.qa_receipt_sha256)
    receipt = json.loads(raw)
    require(receipt.get('case_id') == args.qid, 'QA receipt qid mismatch')
    events = receipt.get('events', [])
    answer = ''.join(e.get('data', {}).get('content', '') for e in events
                     if e.get('event') == 'answer_chunk')
    require(digest(answer.encode('utf-8')) == args.answer_sha256, 'QA answer digest mismatch')
    cases, metadata = approved_cases(args, nested, receipt)
    matches = [c for c in cases if c.case.item_id == args.qid]
    require(len(matches) == 1 and not matches[0].review_required, 'qid outside approved frozen panel')
    if 'frozen_input_pins' in receipt and receipt.get('ordinal') is None:
        # Native worker stores the exact frozen runtime identity instead of a
        # legacy wrapper ordinal. Derive the ordinal from the validated panel.
        pin = receipt['frozen_input_pins']
        require(receipt.get('status') == 'RETURNED'
                and pin.get('manifest_sha256') == args.panel_sha256
                and pin.get('snapshot_ready_sha256') == 'e8f7f0e6b67cc28b184fb7e2033281312228d8f569c422668154282e060ffa52',
                'Native QA panel binding mismatch')
    else:
        require(receipt.get('ordinal') == matches[0].ordinal and
                receipt.get('panel_sha256') == args.panel_sha256, 'QA panel or ordinal mismatch')
    frozen = inputs.FrozenDev20([matches[0].case], {
        'selection_sha256': args.panel_sha256, 'source_bindings': metadata})
    item = inputs.build_judge_input(frozen, raw, expected_case_receipt_sha256=args.qa_receipt_sha256)
    if args.prepared:
        supplied = json.loads(pinned(args.prepared, args.prepared_sha256))
        require(supplied == item, 'prepared input differs from rebuilt frozen input')
    return item, receipt


class Claims:
    """Durable at-most-once claim; an empty result is deliberately unrecoverable automatically."""
    def __init__(self, path):
        self.path = path
        with self.connect() as connection:
            connection.execute('CREATE TABLE IF NOT EXISTS cases (identity TEXT PRIMARY KEY, binding TEXT NOT NULL, result TEXT, result_sha256 TEXT)')

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.execute('PRAGMA synchronous=FULL')
            with connection:
                yield connection
        finally:
            connection.close()

    def claim(self, identity, binding):
        with self.connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT binding,result,result_sha256 FROM cases WHERE identity=?', (identity,)).fetchone()
            if row:
                require(row[0] == canonical(binding).decode(), 'claim binding mismatch')
                if row[1] is None:
                    return {'status': 'PRIOR_INTERRUPTED_UNKNOWN', 'execution_status': 'UNKNOWN', 'verdict': None}
                raw = row[1].encode()
                require(digest(raw) == row[2], 'stored result integrity mismatch')
                return {**json.loads(raw), 'reused_prior_result': True, 'reused_result_sha256': row[2]}
            connection.execute('INSERT INTO cases(identity,binding) VALUES (?,?)', (identity, canonical(binding).decode()))
        return None

    def finish(self, identity, result):
        raw = canonical(result)
        with self.connect() as connection:
            connection.execute('UPDATE cases SET result=?,result_sha256=? WHERE identity=? AND result IS NULL',
                               (raw.decode(), digest(raw), identity))

    def release_unsent(self, identity):
        with self.connect() as connection:
            connection.execute('DELETE FROM cases WHERE identity=? AND result IS NULL', (identity,))


def private_response_directory(target):
    private = target / 'private-judge-responses'
    private.mkdir(mode=0o700, exist_ok=False)
    if os.name == 'nt':
        system = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32'
        with tempfile.TemporaryFile() as output:
            subprocess.run([str(system / 'whoami.exe'), '/user', '/fo', 'csv', '/nh'],
                           stdout=output, stderr=subprocess.DEVNULL, check=True)
            output.seek(0)
            matches = re.findall(rb'"(S-1-(?:[0-9]+-)*[0-9]+)"', output.read())
        require(len(matches) == 1, 'cannot determine private artifact owner')
        subprocess.run([str(system / 'icacls.exe'), str(private), '/inheritance:r', '/grant:r',
                        '*' + matches[0].decode('ascii') + ':(OI)(CI)F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    else:
        private.chmod(0o700)
    return private


def publish(target, result):
    target.mkdir(parents=True, exist_ok=True)
    raw = canonical(result)
    path = target / 'result.json'
    if path.exists():
        require(path.read_bytes() == raw, 'output already contains different result')
    else:
        temporary = target / ('result-' + uuid.uuid4().hex + '.tmp')
        with temporary.open('xb') as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    sha_path = target / 'result.sha256'
    if sha_path.exists():
        require(sha_path.read_text().strip() == digest(raw), 'result hash sidecar mismatch')
    else:
        sha_path.write_text(digest(raw) + '\n', encoding='ascii')
    return {key: result.get(key) for key in ('status', 'execution_status', 'verdict')} | {
        'result_path': str(path.resolve()), 'result_sha256': digest(raw)}




def windows_process_creation(pid):
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    api.GetProcessTimes.restype = wintypes.BOOL
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        raise ValueError('Wire owner process unavailable')
    try:
        values = [wintypes.FILETIME() for _ in range(4)]
        require(api.GetProcessTimes(handle, *(ctypes.byref(value) for value in values)),
                'Wire owner creation proof unavailable')
        return (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime
    finally:
        api.CloseHandle(handle)


def windows_wire_handle(path, *, create, reuse=False):
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    api.CreateFileW.restype = wintypes.HANDLE
    # Owner denies WRITE sharing. Probes permit sharing, so concurrent probes
    # cannot themselves create a false sharing violation for a stale marker.
    handle = api.CreateFileW(str(path), 0xC0000000 if create else 0x40000000,
                             1 if create else 3, None, (4 if reuse else 1) if create else 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        return None, ctypes.get_last_error()
    return handle, 0


def scheduler_wire_owner(run, output_dir):
    target = Path(output_dir).resolve()
    require(target.is_relative_to(run/'launcher'), 'Judge owner must use native launcher')
    match = re.fullmatch(r'([0-9a-f]{16})-judge-a([1-9][0-9]*)', target.name)
    require(match is not None, 'Judge launcher identity unavailable')
    connection = sqlite3.connect((run/'events.sqlite').as_uri() + '?mode=ro', uri=True)
    try:
        rows = connection.execute("SELECT job_id,owner_token,attempt_no FROM scheduling_jobs "
                                  "WHERE kind='judge' AND status='RUNNING' AND substr(job_id,1,16)=? "
                                  "AND lease_until>?", (match[1], time.time())).fetchall()
    finally:
        connection.close()
    require(len(rows) == 1 and rows[0][2] == int(match[2]), 'Active scheduler Judge owner missing')
    return {'job_id': rows[0][0], 'owner_token': rows[0][1], 'attempt_no': rows[0][2]}


class LocalJudgeWireOwner:
    """Live Windows deny-write handle plus scheduler lease and PID creation proof."""
    def __init__(self, run, wire_id, output_dir):
        self.run = Path(run).resolve(strict=True)
        self.wire_id = wire_id
        self.output_dir = Path(output_dir)
        self.stream = None

    def acquire(self):
        require(os.name == 'nt' and re.fullmatch('[0-9a-f]{32}', self.wire_id),
                'Windows local Judge wire identity required')
        require(not standalone_regrade_active(self.run), 'Standalone regrade owns native provider admission')
        owner = scheduler_wire_owner(self.run, self.output_dir)
        directory = self.run/'judge-wire-owners'
        directory.mkdir(exist_ok=True)
        require(not directory.is_symlink() and directory.resolve(strict=True).is_relative_to(self.run),
                'Judge owner directory must remain inside native run')
        path = directory/(self.wire_id + '.json')
        handle, error = windows_wire_handle(path, create=True)
        require(handle is not None, 'Exclusive Judge wire ownership unavailable')
        import msvcrt
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR)
        self.stream = os.fdopen(descriptor, 'w', encoding='utf-8')
        json.dump({'schema': 'F5_LOCAL_JUDGE_WIRE_OWNER_V1', 'wire_id': self.wire_id,
                   'pid': os.getpid(), 'process_creation': windows_process_creation(os.getpid()),
                   **owner}, self.stream)
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def active_pending(self, row):
        if row.get('budget') != 'gpt_judge' or not re.fullmatch('[0-9a-f]{32}', row.get('wire_id', '')):
            return False
        path = self.run/'judge-wire-owners'/(row['wire_id'] + '.json')
        try:
            if path.parent.is_symlink() or path.is_symlink() or not path.resolve().is_relative_to(self.run):
                return False
            handle, error = windows_wire_handle(path, create=False)
            if handle is not None:
                import ctypes
                from ctypes import wintypes
                api = ctypes.WinDLL('kernel32', use_last_error=True)
                api.CloseHandle.argtypes = [wintypes.HANDLE]
                api.CloseHandle(handle)
                return False
            if error != 32:
                return False
            owner = json.loads(path.read_bytes())
            if (owner.get('schema') != 'F5_LOCAL_JUDGE_WIRE_OWNER_V1'
                    or owner.get('wire_id') != row['wire_id']
                    or windows_process_creation(owner['pid']) != owner['process_creation']):
                return False
            connection = sqlite3.connect((self.run/'events.sqlite').as_uri() + '?mode=ro', uri=True)
            try:
                current = connection.execute("SELECT owner_token,attempt_no FROM scheduling_jobs "
                    "WHERE job_id=? AND kind='judge' AND status='RUNNING' AND lease_until>?",
                    (owner['job_id'], time.time())).fetchone()
            finally:
                connection.close()
            return current == (owner['owner_token'], owner['attempt_no'])
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return False

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


def record_provider_cooldown(http_status, output_dir, *, run=None):
    """Reduce future Judge admission after throttling; never retry this request."""
    if http_status not in (429, 503):
        return
    run = Path(run or 'D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
    if not Path(output_dir).resolve().is_relative_to(run):
        return
    marker = run/'judge-provider-cooldown-until'
    until = time.time() + 60
    if marker.is_file():
        until = max(until, float(marker.read_text(encoding='ascii')))
    temporary = run/('judge-provider-cooldown-' + uuid.uuid4().hex + '.tmp')
    temporary.write_text(str(until), encoding='ascii')
    os.replace(temporary, marker)



def close_windows_handle(handle):
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle(handle)


def standalone_regrade_active(run):
    path = run/'standalone-regrade-owner.json'
    if not path.exists():
        return False
    handle, error = windows_wire_handle(path, create=False)
    if handle is not None:
        close_windows_handle(handle)
        return False
    # Unknown permissions/storage errors fail closed too.
    return True


class StandaloneRegradeOwner:
    def __init__(self):
        self.run = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        self.stream = None

    def acquire(self):
        require(os.name == 'nt', 'Standalone regrade requires native Windows')
        path = self.run/'standalone-regrade-owner.json'
        require(not path.is_symlink(), 'Standalone owner symlink forbidden')
        handle, error = windows_wire_handle(path, create=True, reuse=True)
        require(handle is not None, 'Another standalone regrade holds admission')
        import msvcrt
        self.stream = os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDWR), 'w', encoding='utf-8')
        try:
            require(not (self.run/'live-enabled').exists(), 'Wait for native supervisor to close before regrade')
            connection = sqlite3.connect((self.run/'events.sqlite').as_uri() + '?mode=ro', uri=True)
            try:
                running = connection.execute("SELECT count(*) FROM scheduling_jobs WHERE status='RUNNING'").fetchone()[0]
            finally:
                connection.close()
            require(running == 0, 'Wait for all scheduler claims to settle before standalone regrade')
            self.stream.truncate(0)
            json.dump({'schema': 'F5_STANDALONE_REGRADE_OWNER_V1', 'pid': os.getpid(),
                       'process_creation': windows_process_creation(os.getpid())}, self.stream)
            self.stream.flush(); os.fsync(self.stream.fileno())
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.stream is not None:
            self.stream.close(); self.stream = None


def add_reference_input(args, item, receipt):
    path = getattr(args, 'reference_evidence', None)
    pin = getattr(args, 'reference_evidence_sha256', None)
    require(bool(path) == bool(pin), 'Reference evidence and SHA256 must be paired')
    if not path:
        return item
    require(args.qid == 'qst_0017' and pin == 'dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac',
            'Only the explicitly reviewed qst_0017 reference is authorized')
    supplied = Path(path).resolve(strict=True)
    require(not Path(path).is_symlink() and supplied == Path(
        'D:/RSI-local/runs/dev60-native-r1/latency-dev20/judge-reference-qst_0017.private.json').resolve(strict=True),
        'Reference must use the exact retained reviewed artifact')
    repo = Path(__file__).resolve().parents[2]
    sys.path.insert(1, str(repo))
    from rsik.f5_reference_scoring import load_reference_evidence, with_reference_evidence
    reference = load_reference_evidence(supplied, pin, args.panel_sha256,
        receipt.get('snapshot_ready_sha256'), [args.qid])
    require(args.qid in reference, 'Reviewed reference is absent for this qid')
    return with_reference_evidence(item, reference[args.qid], pin)


def retry_request_body(body, attempt_no, claim_identity, regrade=False):
    require(type(attempt_no) is int and 1 <= attempt_no <= 3, 'bounded Judge attempt required')
    if attempt_no == 1 and not regrade:
        return body
    value = json.loads(json.dumps(body))
    identity = digest(canonical({'claim': claim_identity, 'attempt': attempt_no}))
    reminder = ('\nLocal grading attempt ' + identity + '. Return only the required compact JSON. '
                'Keep reason, claim and finding text concise; do not repeat the question or answer. '
                'Apply every original rubric check and retain all required findings.')
    value['input'][0]['content'] += reminder
    return value


def safe_retry_reason(attempt, model):
    """Return a narrow proof class; never infer safety from generic exception text."""
    rows = attempt.get('ledger_receipts', [])
    if len(rows) != 1 or rows[0].get('wire_id') != attempt.get('wire_id'):
        return None
    row = rows[0]
    if row.get('request_sha256') != attempt.get('request_sha256'):
        return None
    observations = attempt.get('wire_observations', [])
    if (row.get('status') == 'error' and row.get('usage') == {'input_tokens': 0, 'output_tokens': 0}
            and Decimal(row.get('charged', '-1')) == 0
            and any(obs.get('wire_id') == row['wire_id'] and obs.get('confirmed_not_executed') is True
                    and obs.get('error_type') in ('ConnectTimeout', 'PoolTimeout') for obs in observations)):
        return 'CONFIRMED_PRE_PROVIDER_TIMEOUT'
    retained = attempt.get('private_response')
    if row.get('status') != 'ok' or attempt.get('http_status') != 200 or not retained:
        return None
    try:
        raw = Path(retained['absolute_path']).read_bytes()
        if digest(raw) != retained['sha256']:
            return None
        value = json.loads(raw)
        usage = value.get('usage', {})
        normalized = {key: usage.get(key) for key in ('input_tokens', 'output_tokens')}
        settled = (value.get('model') == model and not value.get('error')
                and all(type(count) is int and count >= 0 for count in normalized.values())
                and 0 < normalized['output_tokens'] <= row.get('output_bound', 0)
                and normalized == row.get('usage')
                and any(obs.get('wire_id') == row['wire_id'] and obs.get('complete') is True
                        and obs.get('status') == 'ok' and obs.get('model_match') == 'MATCH'
                        and obs.get('usage') == normalized for obs in observations))
        if (settled and value.get('status') == 'incomplete'
                and value.get('incomplete_details') == {'reason': 'max_output_tokens'}):
            return 'SETTLED_PROVIDER_OUTPUT_LIMIT'
        if (settled and value.get('status') == 'completed' and not value.get('incomplete_details')
                and attempt.get('verdict_parse_failed') is True):
            # A completed response alone does not prove parsing failed. The marker
            # is written only around parse_verdict, and refusals never qualify.
            output = value.get('output', [])
            if not isinstance(output, list):
                return None
            for message in output:
                if not isinstance(message, dict):
                    return None
                if message.get('type') == 'refusal':
                    return None
                if message.get('type') == 'message':
                    content = message.get('content', [])
                    if (not isinstance(content, list)
                            or any(not isinstance(part, dict) or part.get('type') == 'refusal'
                                   for part in content)):
                        return None
            return 'SETTLED_PROVIDER_MALFORMED_VERDICT'
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def validate_regrade(args, qa_receipt, model, item, original_rubric_sha256):
    """One explicit regrade lineage for retained, fully billed output exhaustion."""
    path = Path(args.regrade_from).resolve(strict=True)
    native = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
    require(path.is_relative_to(native/'launcher') and not Path(args.regrade_from).is_symlink(),
            'Regrade proof must be retained inside native launcher')
    previous = json.loads(pinned(path, args.regrade_from_sha256))
    require(previous.get('qid') == args.qid and previous.get('qa_receipt_sha256') == args.qa_receipt_sha256
            and previous.get('answer_sha256') == args.answer_sha256 and previous.get('model') == model
            and previous.get('input', {}).get('rubric_sha256') == original_rubric_sha256
            and not previous.get('regrade_proof_sha256')
            and previous.get('status') != 'SCORED',
            'Regrade must bind one original unscored QA/answer/model result')
    attempts = previous.get('attempts', [])
    reference_regrade = bool(getattr(args, 'reference_evidence', None))
    if reference_regrade:
        require(previous.get('status') == 'EVIDENCE_UNKNOWN'
                and previous.get('verdict', {}).get('answer_grade') is None
                and attempts and attempts[-1].get('http_status') == 200
                and len(attempts[-1].get('ledger_receipts', [])) == 1
                and attempts[-1]['ledger_receipts'][0].get('status') == 'ok',
                'Reference regrade requires a settled insufficient-evidence result')
    else:
        require(previous.get('status') != 'EVIDENCE_UNKNOWN'
                and attempts and safe_retry_reason(attempts[-1], model) == 'SETTLED_PROVIDER_OUTPUT_LIMIT',
                'Historical result does not prove settled output-limit exhaustion')
    attempt = attempts[-1]
    ledger = Path(args.ledger).resolve(strict=True)
    connection = sqlite3.connect(ledger.as_uri() + '?mode=ro', uri=True)
    try:
        record = connection.execute('SELECT payload,digest FROM receipts WHERE wire_id=?',
                                    (attempt['wire_id'],)).fetchone()
    finally:
        connection.close()
    require(record is not None and digest(record[0].encode()) == record[1]
            and json.loads(record[0]) == attempt['ledger_receipts'][0], 'Regrade billing proof differs from original ledger')
    return previous



async def run_case(args):
    if getattr(args, 'prompt_pilot_scope', None):
        raise ConfirmedNotExecuted('PROMPT pilot is Codex-only; paid Judge transport is prohibited')
    owner = None
    if getattr(args, 'standalone_regrade', False):
        require(getattr(args, 'regrade_from', None) is not None, 'Standalone requires an explicit prior result proof')
        if args.execute_live:
            owner = StandaloneRegradeOwner()
            owner.acquire()
    try:
        return await _run_case(args)
    finally:
        if owner is not None:
            owner.close()

async def _run_case(args):
    require(bool(getattr(args, 'regrade_from', None)) == bool(getattr(args, 'regrade_from_sha256', None)),
            'Regrade proof and SHA256 must be paired')
    try:
        inputs, nested, judge = helpers(args.helper_dir)
        item, receipt = prepare_case(args, inputs, nested)
        if 'prompt_pilot_id' in receipt.get('frozen_input_pins', {}):
            raise ValueError('PROMPT pilot is Codex-only; paid Judge transport is prohibited')
        original_rubric_sha256 = item['public_receipt'].get('rubric_sha256')
        item = add_reference_input(args, item, receipt)
        body = judge.request_body(item, OUTPUT_BOUND)
        request_raw = inputs.canonical(body)
    except Exception as error:
        raise ConfirmedNotExecuted(type(error).__name__) from None
    regrade = validate_regrade(args, receipt, judge.MODEL, item, original_rubric_sha256) if getattr(args, 'regrade_from', None) else None
    binding = {'qid': args.qid, 'qa_receipt_sha256': args.qa_receipt_sha256,
               'answer_sha256': args.answer_sha256, 'input': item['public_receipt'],
               'request_sha256': digest(request_raw), 'model': judge.MODEL,
               'reasoning': 'max', 'max_output_tokens': OUTPUT_BOUND,
               'arm_id': receipt.get('arm_id'), 'config_sha256': receipt.get('config_sha256'),
               'retry_policy': 'F5_NATIVE_JUDGE_INITIAL_PLUS_TWO_V1',
               'regrade_proof_sha256': getattr(args, 'regrade_from_sha256', None)}
    result = {'schema': 'F5_LOCAL_NATIVE_JUDGE_V1', **binding, 'attempts': [],
              'status': 'PREPARED_NO_SEND', 'execution_status': 'NOT_EXECUTED', 'verdict': None}
    target = Path(args.output_dir).resolve()
    if not args.execute_live:
        return publish(target, result)
    # Only the original cumulative ledger has the reviewed uplift policy. A fresh
    # or copied ledger must not silently receive a new allowance.
    original = ORIGINAL_JUDGE_LEDGER.resolve()
    if not (Path(args.ledger).resolve() == original and original.is_file() and not original.is_symlink()):
        raise ConfirmedNotExecuted('live requires original cumulative Judge ledger')
    if not args.authorization_file:
        raise ConfirmedNotExecuted('explicit credential file required for live execution')
    claims = Claims(str(original) + '.native-live-state.sqlite3')
    identity = digest(canonical(binding))
    prior = claims.claim(identity, binding)
    if prior is not None:
        if prior.get('status') in SETTLED_TERMINAL_STATUSES:
            # Reuse a settled result only while the original billing and private response
            # evidence still match the exact cached attempt.
            connection = sqlite3.connect(original.as_uri() + '?mode=ro', uri=True)
            try:
                for previous_attempt in prior.get('attempts', []):
                    retained = previous_attempt.get('private_response')
                    require((retained is None and previous_attempt.get('safe_retry_reason') == 'CONFIRMED_PRE_PROVIDER_TIMEOUT')
                            or (retained is not None and digest(Path(retained['absolute_path']).read_bytes()) == retained['sha256']),
                            'retained provider response no longer matches')
                    receipts = previous_attempt.get('ledger_receipts', [])
                    require(len(receipts) == 1 and (receipts[0].get('status') == 'ok'
                            or (previous_attempt.get('safe_retry_reason') == 'CONFIRMED_PRE_PROVIDER_TIMEOUT'
                                and receipts[0].get('status') == 'error' and receipts[0].get('usage') == {'input_tokens': 0, 'output_tokens': 0}
                                and Decimal(receipts[0].get('charged', '-1')) == 0)), 'prior billing not settled')
                    row = connection.execute('SELECT payload,digest FROM receipts WHERE wire_id=?',
                                             (previous_attempt['wire_id'],)).fetchone()
                    require(row is not None and hashlib.sha256(row[0].encode()).hexdigest() == row[1]
                            and json.loads(row[0]) == receipts[0], 'prior billing receipt mismatch')
            finally:
                connection.close()
        return publish(target, {**result, **prior})
    initial_raw = inputs.canonical(retry_request_body(body, 1, identity, regrade is not None))
    # A historical or interrupted older runner may have sent this exact body.
    # Never allocate a new wire for it merely because the native claim is new.
    connection = sqlite3.connect(original.as_uri() + '?mode=ro', uri=True)
    try:
        historical = []
        for payload, expected in connection.execute('SELECT payload,digest FROM receipts'):
            require(digest(payload.encode()) == expected, 'historical receipt integrity mismatch')
            row = json.loads(payload)
            if row.get('request_sha256') == digest(initial_raw):
                historical.append({'wire_id': row['wire_id'], 'status': row['status'],
                                   'request_sha256': row['request_sha256']})
    finally:
        connection.close()
    if historical:
        claims.release_unsent(identity)
        result.update(status='HISTORICAL_REQUEST_EXISTS', historical_registry_receipts=historical,
                      historical_grade_status='RECONCILIATION_REQUIRED')
        return publish(target, result)
    attempts = []
    for attempt_no in range(1, 4):
        actual_body = retry_request_body(body, attempt_no, identity, regrade is not None)
        actual_raw = inputs.canonical(actual_body)
        one = await run_wire_attempt(args, judge, item, actual_raw, original, target, attempt_no)
        attempt = one.pop('attempt')
        attempts.append(attempt)
        result.update(one, attempts=list(attempts))
        target.mkdir(parents=True, exist_ok=True)
        checkpoint = target/f'attempt-{attempt_no}.json'
        with checkpoint.open('xb') as output:
            output.write(canonical(result)); output.flush(); os.fsync(output.fileno())
        if result['status'] in SETTLED_TERMINAL_STATUSES or not attempt['safe_retry_reason']:
            break
        if attempt_no < 3:
            await asyncio.sleep(min(attempt_no, 2))
    # Keep a terminal claim after every actual transport entry, including proven
    # unsent timeouts. This prevents a crash/relaunch from resetting retry count.
    if any(attempt.get('send_entered') for attempt in attempts) or result['execution_status'] == 'UNKNOWN':
        claims.finish(identity, result)
    else:
        claims.release_unsent(identity)
    return publish(target, result)


async def run_wire_attempt(args, judge, item, request_raw, original, target, attempt_no):
    attempt = {'wire_id': uuid.uuid4().hex, 'request_sha256': digest(request_raw),
               'attempt_no': attempt_no}
    result = {'status': 'CONFIRMED_NOT_EXECUTED', 'execution_status': 'NOT_EXECUTED', 'verdict': None,
              'error_type': None, 'error_frames': []}
    wire = ledger = None
    wire_owner = None
    send_entered = False
    failure_phase = 'WIRE_OWNER_ACQUIRE'
    try:
        native_run = Path('D:/RSI-local/runs/dev60-native-r1').resolve(strict=True)
        if not getattr(args, 'standalone_regrade', False):
            wire_owner = LocalJudgeWireOwner(native_run, attempt['wire_id'], target)
            wire_owner.acquire()
        failure_phase = 'LEDGER_STARTUP'
        ledger = judge.ReceiptLedger(original, bindings=[judge.RouteBinding(
            judge.MODEL, judge.ENDPOINT, judge.DESTINATION, 'gpt_judge', judge.Rates('0.50', '1'))],
            is_active_pending=wire_owner.active_pending if wire_owner is not None else None)
        failure_phase = 'CREDENTIAL_AND_TRANSPORT_SETUP'
        authorization = judge.read_authorization(args.authorization_file)
        proxy_value = os.environ.get('RSI_OPENAI_HTTPS_PROXY') or 'http://127.0.0.1:7890'
        proxy = judge.trusted_proxy({'RSI_OPENAI_HTTPS_PROXY': proxy_value})
        import httpx
        wire = judge.MeteredWire(ledger, input_bounds={judge.MODEL: judge.INPUT_BOUND},
                                 authorizations={judge.MODEL: authorization})
        target.mkdir(parents=True, exist_ok=True)
        attempt_dir = target/f'wire-attempt-{attempt_no}'
        attempt_dir.mkdir(exist_ok=False)
        private = private_response_directory(attempt_dir)
        request = httpx.Request('POST', judge.ENDPOINT, content=request_raw,
                                headers={'Authorization': authorization, 'Content-Type': 'application/json'})
        transport = httpx.AsyncHTTPTransport(proxy=proxy, retries=0)
        async with httpx.AsyncClient(transport=transport, trust_env=False,
                                    follow_redirects=False, timeout=httpx.Timeout(180)) as client:
            async def send_once(request, **kwargs):
                nonlocal send_entered, failure_phase
                failure_phase = 'PROVIDER_SEND'
                send_entered = True
                return await client.send(request, **kwargs)
            response = await wire.asend(send_once, request, wire_id=attempt['wire_id'],
                                        model=judge.MODEL, endpoint=judge.ENDPOINT, destination=judge.DESTINATION,
                                        confirmed_connect_timeouts=True)
            try:
                await response.aread()
                attempt['http_status'] = response.status_code
                record_provider_cooldown(response.status_code, target)
                attempt['private_response'] = judge.retain_response(private, 'response.json', response.content)
                require(response.status_code == 200, 'provider HTTP error')
                provider_value = response.json()
                try:
                    verdict = judge.parse_verdict(provider_value, item['public_receipt']['delivered_citation_count'])
                except (ValueError, TypeError, KeyError, AttributeError):
                    attempt['verdict_parse_failed'] = True
                    raise
                result.update(status='SCORED' if verdict['answer_grade'] else 'EVIDENCE_UNKNOWN',
                              execution_status='EXECUTED', verdict=verdict)
            finally:
                await response.aclose()
    except Exception as error:
        # Exception messages can contain response bodies or credentials; retain type only.
        result.update(status='PROVIDER_OR_REPLY_UNKNOWN' if send_entered else 'CONFIRMED_NOT_EXECUTED',
                      execution_status='UNKNOWN' if send_entered else 'NOT_EXECUTED',
                      error_type=type(error).__name__,
                      error_frames=[{'function': frame.name, 'line': frame.lineno, 'file': Path(frame.filename).name}
                                    for frame in traceback.extract_tb(error.__traceback__)])
    finally:
        attempt['send_entered'] = send_entered
        if not send_entered:
            attempt['nonexecution_reason'] = failure_phase
        if wire:
            attempt['wire_observations'] = [r for r in wire.observations if r['wire_id'] == attempt['wire_id']]
        if ledger:
            try:
                snapshot = ledger.snapshot()
                attempt['ledger_receipts'] = [r for r in snapshot['receipts'] if r['wire_id'] == attempt['wire_id']]
                result['cumulative_totals'] = snapshot['totals']
                result['budget_caps'] = {k: str(v) for k, v in ledger.CAPS.items()}
            except Exception as error:
                result.update(status='ACCOUNTING_UNKNOWN', execution_status='UNKNOWN', error_type=type(error).__name__)
        if wire_owner is not None:
            wire_owner.close()
    result['attempt'] = attempt
    attempt['safe_retry_reason'] = None if result['status'] == 'ACCOUNTING_UNKNOWN' else safe_retry_reason(attempt, judge.MODEL)
    if attempt['safe_retry_reason'] == 'CONFIRMED_PRE_PROVIDER_TIMEOUT':
        result.update(status='CONFIRMED_NOT_EXECUTED', execution_status='NOT_EXECUTED')
    elif attempt['safe_retry_reason'] == 'SETTLED_PROVIDER_OUTPUT_LIMIT':
        result.update(status='OUTPUT_LIMIT', execution_status='EXECUTED', verdict=None)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('qid', 'qa-receipt', 'qa-receipt-sha256', 'answer-sha256', 'panel-manifest',
                 'panel-sha256', 'source-csv', 'source-sha256', 'dev20-selection', 'dev20-sha256',
                 'output-dir', 'ledger'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--helper-dir', type=Path, default=DEFAULT_HELPERS)
    parser.add_argument('--prepared')
    parser.add_argument('--prepared-sha256')
    parser.add_argument('--expansion-scope', type=Path)
    parser.add_argument('--expansion-scope-sha256')
    parser.add_argument('--latency-dev20-scope', type=Path)
    parser.add_argument('--latency-dev20-scope-sha256')
    parser.add_argument('--followup-baseline-scope', type=Path)
    parser.add_argument('--followup-baseline-scope-sha256')
    parser.add_argument('--followup-expansion-scope', type=Path)
    parser.add_argument('--followup-expansion-scope-sha256')
    parser.add_argument('--active-descendant-scope', type=Path)
    parser.add_argument('--active-descendant-scope-sha256')
    parser.add_argument('--followup-siblings-scope', type=Path)
    parser.add_argument('--followup-siblings-scope-sha256')
    parser.add_argument('--standalone-regrade', action='store_true')
    parser.add_argument('--reference-evidence', type=Path)
    parser.add_argument('--reference-evidence-sha256')
    parser.add_argument('--regrade-from', type=Path)
    parser.add_argument('--regrade-from-sha256')
    parser.add_argument('--execute-live', action='store_true')
    parser.add_argument('--authorization-file')
    args = parser.parse_args(argv)
    try:
        output = asyncio.run(run_case(args))
    except ConfirmedNotExecuted as error:
        output = {'status': 'VALIDATION_FAILED', 'execution_status': 'NOT_EXECUTED',
                  'verdict': None, 'error_type': type(error).__name__}
    except Exception as error:
        # A storage failure after a send must never be called nonexecution.
        output = {'status': 'RUNNER_UNKNOWN' if args.execute_live else 'VALIDATION_FAILED',
                  'execution_status': 'UNKNOWN' if args.execute_live else 'NOT_EXECUTED',
                  'verdict': None, 'error_type': type(error).__name__}
    print(json.dumps(output, ensure_ascii=False, sort_keys=True))
    if output['execution_status'] == 'UNKNOWN':
        return 3
    return 0 if output['status'] == 'PREPARED_NO_SEND' or output['status'] in SETTLED_TERMINAL_STATUSES else 2


if __name__ == '__main__':
    sys.exit(main())
