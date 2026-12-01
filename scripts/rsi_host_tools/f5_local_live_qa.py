"""One fresh Windows process per frozen QA attempt; no retries.

CLI: python -X utf8 -B f5_local_live_qa.py --command command.json [--restore-chroma-in-host]
Command schema v1 (all paths absolute):
 {"schema_version":1,"mode":"LIVE_METERED"|"OFFLINE_STUB",
  "run_dir":"D:/RSI-local/runs/<run>","qid":"<frozen item_id>",
  "attempt_id":"<unique safe component>","arm_id":"BASELINE"|"PROMPT"|"PARAMETER",
  "working_chroma_dir":"<isolated exact frozen Chroma copy>","timeout_seconds":30,
  "start_barrier_dir":"<optional existing unique wave directory below run_dir>",
  "expansion_size":100|160,"expansion_scope_sha256":"<optional paired scope pin>"}
timeout_seconds pins retrieval_deadline_seconds, not total answer duration.
Only dev60-native-r1 may apply its exact user-approved retrieval-deadline.json
override from 30 to 50 before host initialization; both received and effective
commands are retained. Earlier receipt revalidation uses its archived deadline.
The QA request uses the approved host 900-second live bound (outer guard 910).
The optional barrier publishes ready-<attempt_id> before waiting up to 180 seconds
for release. Controller must initialize the entire wave before releasing sends.
Live requires run_dir/f5-billing-receipts.sqlite3 and ledger-custody.json:
 {"source_path":"D:/RSI-local/historical/f5-billing-receipts.sqlite3",
  "source_sha256":"<original hash>","initial_copy_sha256":"<same hash>"}.
The controller owns ledger backup/custody, one-at-a-time admission, subprocess
hard timeout, and Chroma provisioning. The opt-in CLI flag allows the worker to
restore private manifest files only after full frozen verification. The worker
never resets budgets, retries a request, or resolves UNKNOWN. Exit 0 is validated completion;
1 is deterministic failure; 2 is pre-send nonexecution or the original settled
retrieval-deadline retry SOP; 3 is ambiguous completion. Inspect request_started
and safe_to_retry_automatically to distinguish the two exit-2 cases.
JSON stdout is the final summary;
all product stdout/stderr must be captured by the subprocess controller.
"""
import argparse
import asyncio
from contextlib import redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import traceback

ROOT = Path('D:/RSI-local')
REPOSITORY = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / 'frozen/f5-dev20-20261121-r1'
ORIGINAL_LEDGER = ROOT / 'historical/f5-billing-receipts.sqlite3'
LEDGER_SHA = '9dda694a1020a3200687642e68749dc6694eae579efefd06c3ef383ccdab077e'
MANIFEST_SHA = '0187ea2746ecffefd64c722839eac0a1a78fe4ec47df2554baab307100c6b3be'
QUESTIONS_SHA = 'f5047d37032f993120baef8690882c93daf83f126a61c37c2a5cdf44a11108a4'
CANDIDATES = {
    'PROMPT': ('prompt-candidate.json', 'b7893c7ba1eb835797e16b1fe98efda3f2fa5a6e642fbc645b0b9ff39a8de521'),
    'PARAMETER': ('fusion_weights-candidate.json', '9bc8a40bca77465bca4420c9b12a17a079be3932d16c8226dce3ce508664f702'),
}


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def pinned(path, expected):
    if sha(path) != expected:
        raise ValueError('Pinned input hash mismatch: ' + str(path))
    return json.loads(Path(path).read_bytes())


def write(path, value):
    """Exclusive durable publication, never overwrite another attempt."""
    data = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str, sort_keys=True) + '\n'
    with Path(path).open('x', encoding='utf-8', newline='') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def validate_command(command):
    allowed = {'schema_version', 'mode', 'run_dir', 'qid', 'attempt_id', 'arm_id', 'working_chroma_dir', 'timeout_seconds'}
    if set(command) - allowed - {'prompt_pilot_id', 'prompt_pilot_scope_sha256', 'prompt_pilot_size', 'active_descendant_id', 'active_descendant_scope_sha256', 'start_barrier_dir', 'followup_expansion_scope_sha256', 'followup_expansion_size', 'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256', 'latency_dev20_scope_sha256', 'descendant_authority_sha256', 'expansion_size', 'expansion_scope_sha256'} or allowed - set(command) or command['schema_version'] != 1:
        raise ValueError('Exact v1 command fields required')
    if {'prompt_pilot_id', 'prompt_pilot_scope_sha256', 'prompt_pilot_size'} & set(command):
        prompt_pilot_source(command)
    active_fields = {'active_descendant_id', 'active_descendant_scope_sha256'} & set(command)
    if active_fields:
        active_descendant_scope(command)
    followup_fields = {'followup_expansion_size', 'followup_expansion_scope_sha256'} & set(command)
    if followup_fields:
        if (len(followup_fields) != 2 or type(command['followup_expansion_size']) is not int
                or command['followup_expansion_size'] not in (60, 100, 160)
                or not isinstance(command['followup_expansion_scope_sha256'], str)
                or not re.fullmatch('[0-9a-f]{64}', command['followup_expansion_scope_sha256'])):
            raise ValueError('Followup expansion requires paired integer size and scope SHA256')
    expansion_fields = {'expansion_size', 'expansion_scope_sha256'} & set(command)
    if expansion_fields:
        if (len(expansion_fields) != 2 or type(command['expansion_size']) is not int
                or command['expansion_size'] not in (100, 160)
                or not isinstance(command['expansion_scope_sha256'], str)
                or not re.fullmatch('[0-9a-f]{64}', command['expansion_scope_sha256'])
                or command.get('descendant_authority_sha256')
                or command['arm_id'] not in ('BASELINE', 'PROMPT')):
            raise ValueError('Expansion requires paired size/scope pin and original BASELINE or PROMPT')
    if command['mode'] not in ('LIVE_METERED', 'OFFLINE_STUB') or command['arm_id'] not in ('BASELINE', *CANDIDATES):
        raise ValueError('Unsupported mode/arm')
    if type(command['timeout_seconds']) is not int or command['timeout_seconds'] not in (30, 50):
        raise ValueError('Retrieval deadline must be 30 or explicitly approved scoped 50 seconds')
    for field in ('qid', 'attempt_id'):
        if not isinstance(command[field], str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,160}', command[field]) or command[field] in ('.', '..'):
            raise ValueError('Unsafe identity: ' + field)
    # qid may contain colon; directory is identified by a hash instead.
    if ':' in command['attempt_id']:
        raise ValueError('attempt_id must be a Windows filename component')
    run = Path(command['run_dir'])
    chroma = Path(command['working_chroma_dir'])
    if not run.is_absolute() or not chroma.is_absolute():
        raise ValueError('Absolute paths required')
    run, chroma = run.resolve(strict=True), chroma.resolve(strict=True)
    if not run.is_relative_to((ROOT / 'runs').resolve()) or not run.is_dir():
        raise ValueError('Prepared private run below local runs required')
    if not chroma.is_relative_to((ROOT / 'runs').resolve()) or not chroma.is_dir():
        raise ValueError('Prepared private Chroma below local runs required')
    if expansion_fields and run != (ROOT / 'runs/dev60-native-r1').resolve(strict=True):
        raise ValueError('Expansion must retain the native run cumulative ledger')
    if command.get('start_barrier_dir'):
        barrier = Path(command['start_barrier_dir']).resolve(strict=True)
        if not Path(command['start_barrier_dir']).is_absolute() or not barrier.is_relative_to(run) or not barrier.is_dir():
            raise ValueError('Prepared start barrier must be inside run_dir')
    if 'latency_dev20_scope_sha256' in command:
        if not isinstance(command['latency_dev20_scope_sha256'], str) or not re.fullmatch('[0-9a-f]{64}', command['latency_dev20_scope_sha256']):
            raise ValueError('Latency scope SHA256 required')
        latency_source(command)
    if 'followup_baseline_scope_sha256' in command:
        followup_baseline_source(command)
    if 'followup_siblings_scope_sha256' in command:
        followup_siblings_source(command)
    if followup_fields:
        followup_expansion_source(command)
    return run, chroma


def effective_deadline_command(command, run):
    """Resolve the one user-approved run override before any host is created."""
    approved_run = (ROOT / 'runs/dev60-native-r1').resolve()
    marker = run / 'retrieval-deadline.json'
    policy = {'requested_seconds': command['timeout_seconds'], 'effective_seconds': command['timeout_seconds'],
              'scope': str(run), 'override_applied': False}
    effective = dict(command)
    if run == approved_run and marker.is_file():
        expected = {'previous_seconds': 30, 'retrieval_deadline_seconds': 50, 'reason': 'user-approved-local-cold-start'}
        if json.loads(marker.read_bytes()) != expected or marker.is_symlink():
            raise ValueError('Invalid scoped retrieval deadline approval marker')
        effective['timeout_seconds'] = 50
        policy.update(effective_seconds=50, override_applied=True, marker_path=str(marker), marker_sha256=sha(marker),
                      reason=expected['reason'])
    elif command['timeout_seconds'] != 30:
        raise ValueError('50 seconds requires the approved native run marker')
    return effective, policy


def verify_snapshot(directory, *, runtime_db_path=None):
    import f5_isolated_host as isolated
    import f5_live_selection_runner as baseline
    inventory = isolated.verified_tree_files(directory)
    directory = Path(directory).resolve(strict=True)
    if directory != SNAPSHOT.resolve(strict=True):
        raise ValueError('Only pinned migrated snapshot approved')
    marker = directory / 'snapshot-ready.json'
    data = pinned(marker, baseline.SNAPSHOT_SHA)
    if data.get('data_versions_stable') is not True or data.get('state') != 'READY_FOR_ISOLATED_READS':
        raise ValueError('Snapshot not ready')
    actual = {name: path for name, path in inventory.items() if path != marker}
    if set(actual) != set(data['files']):
        raise ValueError('Snapshot inventory mismatch')
    runtime_copied = False
    for name, path in actual.items():
        entry = data['files'][name]
        if (name == 'local.db' and runtime_db_path is not None
                and not isolated._pinned_sqlite_sidecar(directory, data)):
            isolated.prepare_runtime_database(directory, runtime_db_path, data)
            runtime_copied = True
            continue
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(directory) or path.stat().st_size != entry['bytes'] or sha(path) != entry['sha256']:
            raise ValueError('Invalid migrated snapshot file: ' + name)
    return directory, {'ready_sha256': baseline.SNAPSHOT_SHA, 'files': data['files'], 'runtime_copied': runtime_copied}


def load_expansion_case(command, manifest_path, questions_path):
    """Admit only an explicitly scoped, source-reviewed frozen question."""
    run = Path(command['run_dir']).resolve(strict=True)
    size = command['expansion_size']
    if (type(size) is not int or size not in (100, 160)
            or run != (ROOT / 'runs/dev60-native-r1').resolve(strict=True)
            or command['arm_id'] not in ('BASELINE', 'PROMPT')
            or command.get('descendant_authority_sha256')
            or command['timeout_seconds'] != 50):
        raise ValueError('Expansion requires native cumulative ledger, original arms and E50')
    scope_path = run / ('expansion-' + str(size)) / 'scope.json'
    if scope_path.is_symlink() or not scope_path.resolve(strict=True).is_relative_to(run):
        raise ValueError('Expansion scope must remain inside native run')
    scope = pinned(scope_path, command['expansion_scope_sha256'])
    if scope.get('schema') != 'F5_LOCAL_EXPANSION_SCOPE_V1' or type(scope.get('size')) is not int or scope['size'] != size:
        raise ValueError('Expansion scope identity mismatch')
    manifest = pinned(manifest_path, MANIFEST_SHA)
    if sha(questions_path) != QUESTIONS_SHA:
        raise ValueError('Original runtime question SHA256 mismatch')
    source = [json.loads(line) for line in Path(questions_path).read_bytes().splitlines() if line.strip()]
    rows = {row['item_id']: row for row in manifest['rows']}
    def qids(field, required=True):
        values = scope.get(field, None if required else [])
        if (not isinstance(values, list) or any(not isinstance(qid, str) for qid in values)
                or len(values) != len(set(values)) or any(qid not in rows for qid in values)):
            raise ValueError('Invalid expansion scope qid list: ' + field)
        return set(values)
    baseline_qids, candidate_qids = qids('baseline_qids'), qids('candidate_qids')
    missing_baseline_qids = qids('missing_baseline_qids', required=False)
    if not missing_baseline_qids <= baseline_qids or any(rows[qid]['ordinal'] > 60 for qid in missing_baseline_qids):
        raise ValueError('Invalid explicitly missing original baseline list')
    for arm, members in (('BASELINE', baseline_qids), ('PROMPT', candidate_qids)):
        for qid in members:
            row = rows[qid]
            if (row.get('historical_gold_or_source_flag') is not False
                    or (row['ordinal'] <= 60 and not (arm == 'BASELINE' and qid in missing_baseline_qids))):
                raise ValueError('Expansion contains unreviewed or out-of-scope original qid')
    if 'panel_qids' in scope:
        panel_qids = qids('panel_qids')
        if len(panel_qids) != size or not (baseline_qids | candidate_qids) <= panel_qids:
            raise ValueError('Expansion panel size or membership mismatch')
        if any(rows[qid].get('historical_gold_or_source_flag') is not False for qid in panel_qids):
            raise ValueError('Expansion panel contains source-review flagged qid')
    members = baseline_qids if command['arm_id'] == 'BASELINE' else candidate_qids
    if command['qid'] not in members:
        raise ValueError('qid outside exact expansion arm scope')
    row = rows[command['qid']]
    original = source[row['source_index']]
    if original.get('item_id') != row['item_id'] or not isinstance(original.get('question'), str) or not original['question'].strip():
        raise ValueError('Expansion original source identity/question mismatch')
    return {'ordinal': row['ordinal'], 'source_index': row['source_index'],
            'item_id': row['item_id'], 'question': original['question']}, {
                'expansion_size': size, 'expansion_scope_sha256': command['expansion_scope_sha256'],
                'expansion_scope_path': str(scope_path), 'ordinal': row['ordinal']}



LATENCY_SOURCE_SHA = '6bfe94bbf8c0c61ffc20b8edea3f4f80066c1335e1600b2a9da450cc28127e98'


def latency_source(command):
    """Authorize this code candidate only for the exact native first20 baseline run."""
    run = Path(command['run_dir']).resolve(strict=True)
    if (run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or command['arm_id'] != 'BASELINE'
            or command.get('descendant_authority_sha256')
            or 'expansion_size' in command or 'expansion_scope_sha256' in command):
        raise ValueError('Latency candidate requires exact native BASELINE DEV20 scope')
    scope_path = run/'latency-dev20/scope.json'
    if scope_path.is_symlink():
        raise ValueError('Latency scope cannot be a symlink')
    scope = pinned(scope_path, command['latency_dev20_scope_sha256'])
    first20 = SNAPSHOT/'selected-runtime-questions.json'
    qids = [row['item_id'] for row in json.loads(first20.read_bytes())]
    if (scope.get('schema') != 'F5_LOCAL_LATENCY_DEV20_V1'
            or scope.get('experiment_id') != 'f5-local-latency-dev20-r1'
            or len(qids) != 20 or len(set(qids)) != 20 or scope.get('qids') != qids
            or scope.get('first20_sha256') != sha(first20) or command['qid'] not in qids
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50):
        raise ValueError('Latency candidate scope/first20 pin mismatch')
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('Latency candidate provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


def source_spec(command):
    if {'prompt_pilot_id', 'prompt_pilot_scope_sha256', 'prompt_pilot_size'} & set(command):
        return prompt_pilot_source(command)
    if command.get('active_descendant_scope_sha256'):
        return active_descendant_source(command)
    if command.get('followup_expansion_scope_sha256'):
        return followup_expansion_source(command)
    if command.get('followup_siblings_scope_sha256'):
        return followup_siblings_source(command)
    if command.get('followup_baseline_scope_sha256'):
        return followup_baseline_source(command)
    if command.get('latency_dev20_scope_sha256'):
        return latency_source(command)
    import f5_live_selection_runner as baseline
    return (ROOT/'product-e', ROOT/'frozen/f5-dev20-20261121-runtime-r1/product-source.json', baseline.PRODUCT_SHA)


def followup_baseline_source(command):
    """Bind the two audited gaps to the optimized source and cumulative native run."""
    run = Path(command['run_dir']).resolve(strict=True)
    if (run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or command['arm_id'] != 'BASELINE'
            or any(key in command for key in ('followup_siblings_scope_sha256', 'latency_dev20_scope_sha256',
                       'descendant_authority_sha256', 'expansion_size', 'expansion_scope_sha256'))):
        raise ValueError('Followup baseline requires exclusive native BASELINE scope')
    directory = run/'stage1-prompt-parameter-next'
    scope_path = directory/'baseline-fill/scope.json'
    if scope_path.is_symlink() or not scope_path.resolve(strict=True).is_relative_to(run):
        raise ValueError('Followup baseline scope escaped native run')
    scope = pinned(scope_path, command['followup_baseline_scope_sha256'])
    readiness = pinned(directory/'readiness-r2.json', scope.get('readiness_sha256'))
    gaps = [row['qid'] for row in readiness['baseline_gaps']]
    if (scope.get('schema') != 'F5_LOCAL_FOLLOWUP_BASELINE_V1'
            or scope.get('experiment_id') != 'f5-local-followup-baseline-r1'
            or len(gaps) != 2 or len(set(gaps)) != 2 or scope.get('qids') != gaps
            or command['qid'] not in gaps
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50):
        raise ValueError('Followup baseline differs from exact audited readiness gaps')
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('Followup baseline optimized source provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


def load_followup_case(command, manifest_path, questions_path):
    if command.get('prompt_pilot_scope_sha256'):
        prompt_pilot_source(command)
    elif command.get('active_descendant_scope_sha256'):
        active_descendant_source(command)
    elif command.get('followup_expansion_scope_sha256'):
        followup_expansion_source(command)
    elif command.get('followup_siblings_scope_sha256'):
        followup_siblings_source(command)
    else:
        followup_baseline_source(command)
    if command['timeout_seconds'] != 50:
        raise ValueError('Followup QA requires native E50')
    manifest = pinned(manifest_path, MANIFEST_SHA)
    if sha(questions_path) != QUESTIONS_SHA:
        raise ValueError('Followup runtime questions pin mismatch')
    matches = [row for row in manifest['rows'] if row['item_id'] == command['qid']]
    if len(matches) != 1 or matches[0].get('historical_gold_or_source_flag') is not False:
        raise ValueError('Followup QA requires one reviewed frozen case')
    row = matches[0]
    source = [json.loads(line) for line in Path(questions_path).read_bytes().splitlines() if line.strip()]
    case = source[row['source_index']]
    if case.get('item_id') != row['item_id'] or not isinstance(case.get('question'), str) or not case['question'].strip():
        raise ValueError('Followup QA frozen case identity mismatch')
    return {'ordinal': row['ordinal'], 'source_index': row['source_index'],
            'item_id': row['item_id'], 'question': case['question']}


def followup_siblings_scope(command):
    run = Path(command['run_dir']).resolve(strict=True)
    if (run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or command['arm_id'] not in ('PROMPT', 'PARAMETER')
            or any(key in command for key in ('followup_baseline_scope_sha256', 'latency_dev20_scope_sha256',
                       'descendant_authority_sha256', 'expansion_size', 'expansion_scope_sha256'))):
        raise ValueError('Followup siblings require exclusive native candidate scope')
    directory = run/'stage1-prompt-parameter-next'
    path = directory/'siblings/scope.json'
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(run):
        raise ValueError('Sibling scope escaped native run')
    scope = pinned(path, command['followup_siblings_scope_sha256'])
    readiness = pinned(directory/'readiness-r2.json', scope.get('readiness_sha256'))
    qids = [row['qid'] for row in readiness['reuse_candidates'] + readiness['baseline_gaps']]
    if (scope.get('schema') != 'F5_LOCAL_FOLLOWUP_SIBLINGS_V1'
            or scope.get('experiment_id') != 'f5-local-followup-siblings-r1'
            or len(qids) != 20 or len(set(qids)) != 20 or scope.get('qids') != qids
            or command['qid'] not in qids
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50
            or set(scope.get('candidates', {})) != {'PROMPT', 'PARAMETER'}):
        raise ValueError('Sibling scope differs from exact audited DEV20')
    return scope


def followup_siblings_source(command):
    followup_siblings_scope(command)
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('Sibling optimized source provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


def followup_sibling_candidate(command, base_request):
    from f5_candidate_runner import validate_candidate, PARENT_ID, BASE_FINGERPRINT
    if command.get('prompt_pilot_scope_sha256'):
        binding = prompt_pilot_scope(command)['candidate']
    else:
        scope = (followup_expansion_scope(command) if command.get('followup_expansion_scope_sha256')
                 else followup_siblings_scope(command))
        binding = scope['candidates'][command['arm_id']]
    path = Path(binding['artifact_path'])
    directory = ROOT/'runs/dev60-native-r1/stage1-prompt-parameter-next'
    if path.is_symlink() or not path.resolve(strict=True).is_relative_to(directory.resolve(strict=True)):
        raise ValueError('Sibling candidate escaped prepared run')
    candidate = pinned(path, binding['sha256'])
    expected_arms = ('PROMPT',) if command['arm_id'] == 'PROMPT' else ('TOP_K', 'PARAMETER')
    if (candidate.get('candidate_id') != binding['candidate_id']
            or candidate.get('arm') not in expected_arms
            or candidate.get('parent_id') != 'F5-LOCAL-E50-LATENCY-BASELINE-R1'
            or candidate.get('base_configuration_fingerprint') != 'e31c2bf8283f6b985dfc48cb3b780cc5c5bad08ebdb87723677700c787701de3'):
        raise ValueError('Sibling must derive from exact active optimized baseline')
    # Reuse the strict change and schema validator after verifying current lineage.
    validation_form = dict(candidate, parent_id=PARENT_ID, base_configuration_fingerprint=BASE_FINGERPRINT)
    return candidate, validate_candidate(validation_form, base_request)


def followup_expansion_scope(command):
    """Bind one dispatched arm/qid to the reviewed native cumulative expansion."""
    run = Path(command['run_dir']).resolve(strict=True)
    size = command.get('followup_expansion_size')
    if (run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or type(size) is not int or size not in (60, 100, 160)
            or command['arm_id'] not in ('BASELINE', 'PROMPT', 'PARAMETER')
            or any(key in command for key in ('followup_baseline_scope_sha256',
                       'followup_siblings_scope_sha256', 'latency_dev20_scope_sha256',
                       'descendant_authority_sha256', 'expansion_size', 'expansion_scope_sha256'))):
        raise ValueError('Followup expansion requires exclusive native arm scope')
    path = run/'stage1-prompt-parameter-next'/f'expand-{size}'/'scope.json'
    if path.is_symlink() or path.resolve(strict=True) != path.absolute():
        raise ValueError('Followup expansion scope escaped exact native size path')
    scope = pinned(path, command['followup_expansion_scope_sha256'])
    manifest = pinned(ROOT/'evaluation-pins/f5-nested-dev20-60-200-manifest.json', MANIFEST_SHA)
    qids = scope.get('panel_qids')
    reviewed = {row['item_id'] for row in manifest['rows']
                if row.get('historical_gold_or_source_flag') is False}
    bindings = scope.get('candidates', {})
    arms = scope.get('qids_by_arm', {})
    if (scope.get('schema') != 'F5_LOCAL_FOLLOWUP_EXPANSION_V1'
            or scope.get('experiment_id') != f'f5-local-followup-expand-{size}-r1'
            or type(scope.get('size')) is not int or scope['size'] != size
            or scope.get('manifest_sha256') != MANIFEST_SHA
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50
            or not isinstance(qids, list) or not all(isinstance(qid, str) for qid in qids)
            or len(qids) != size or len(set(qids)) != size or not set(qids) <= reviewed
            or not isinstance(bindings, dict) or not bindings or not set(bindings) <= {'PROMPT', 'PARAMETER'}
            or not isinstance(arms, dict) or set(arms) != {'BASELINE', *bindings}
            or command['arm_id'] not in arms):
        raise ValueError('Followup expansion frozen panel/source binding mismatch')
    for values in arms.values():
        if (not isinstance(values, list) or not all(isinstance(qid, str) for qid in values)
                or len(values) != len(set(values)) or not set(values) <= set(qids)):
            raise ValueError('Invalid followup expansion arm qids')
    prior = scope.get('prior_qids', [])
    if (not isinstance(prior, list) or not all(isinstance(qid, str) for qid in prior)
            or len(prior) != len(set(prior)) or not set(prior) <= set(qids)
            or any(set(values) & set(prior) for values in arms.values())):
        raise ValueError('Followup expansion dispatch overlaps prior panel')
    dispatched = set().union(*(set(values) for values in arms.values()))
    if (command['qid'] not in arms[command['arm_id']]
            or any(row.get('historical_gold_or_source_flag') is not False
                   for row in manifest['rows'] if row['item_id'] in dispatched)):
        raise ValueError('Followup expansion qid outside reviewed dispatched arm')
    artifacts = {}
    for direction, binding in bindings.items():
        if (not isinstance(binding, dict) or not all(isinstance(binding.get(key), str) and binding[key]
                for key in ('artifact_path', 'sha256', 'candidate_id'))
                or not re.fullmatch('[0-9a-f]{64}', binding['sha256'])
                or binding['candidate_id'] == 'BASELINE' or binding['candidate_id'] in artifacts):
            raise ValueError('Invalid followup expansion candidate binding')
        artifact_path = Path(binding['artifact_path'])
        directory = run/'stage1-prompt-parameter-next'
        if (not artifact_path.is_absolute() or artifact_path.is_symlink()
                or not artifact_path.resolve(strict=True).is_relative_to(directory.resolve(strict=True))):
            raise ValueError('Followup expansion candidate escaped prepared native run')
        artifact = pinned(artifact_path, binding['sha256'])
        if artifact.get('candidate_id') != binding['candidate_id']:
            raise ValueError('Followup expansion candidate raw identity mismatch')
        artifacts[binding['candidate_id']] = binding['sha256']
    if scope.get('candidate_artifacts') != artifacts:
        raise ValueError('Followup expansion candidate artifact pins mismatch')
    return scope


def followup_expansion_source(command):
    followup_expansion_scope(command)
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('Followup expansion optimized source provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


PROMPT_PILOT_FOLDER = 'stage1-prompt-parameter-next/prompt-pilots'
PROMPT_PILOT_SCHEMA = 'F5_LOCAL_PROMPT_PILOT_SCOPE_V1'
PROMPT_PILOT_EXPANSION_SCHEMA = 'F5_LOCAL_PROMPT_PILOT_EXPANSION_SCOPE_V1'


def prompt_pilot_scope(command):
    """Admit one pinned Codex-only PROMPT pilot in the exact native directory."""
    pilot_id = command.get('prompt_pilot_id')
    pin = command.get('prompt_pilot_scope_sha256')
    expanded = 'prompt_pilot_size' in command
    if expanded and (type(command['prompt_pilot_size']) is not int or command['prompt_pilot_size'] != 60):
        raise ValueError('PROMPT pilot expansion requires exact integer size 60')
    exclusive = ('active_descendant_id', 'active_descendant_scope_sha256',
                 'followup_expansion_scope_sha256', 'followup_expansion_size',
                 'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256',
                 'latency_dev20_scope_sha256', 'descendant_authority_sha256',
                 'expansion_size', 'expansion_scope_sha256')
    run = Path(command['run_dir']).resolve(strict=True)
    if (not isinstance(pilot_id, str) or not re.fullmatch('F5-PROMPT-[a-f0-9]{12}', pilot_id)
            or not isinstance(pin, str) or not re.fullmatch('[a-f0-9]{64}', pin)
            or command.get('arm_id') != 'PROMPT'
            or type(command.get('timeout_seconds')) is not int or command['timeout_seconds'] not in (30, 50)
            or run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or any(key in command for key in exclusive)):
        raise ValueError('PROMPT pilot requires exclusive native E50 scope')
    if command['timeout_seconds'] == 30:
        # The normal bridge command carries 30 until the existing native marker
        # is applied. Admit it only through that unchanged approval policy.
        effective, _ = effective_deadline_command(command, run)
        if effective['timeout_seconds'] != 50:
            raise ValueError('PROMPT pilot requires the approved native E50 marker')
    directory = run/PROMPT_PILOT_FOLDER/pilot_id
    if expanded:
        directory = directory/'expand-60'
    path = directory/'scope.json'
    if path.is_symlink() or path.resolve(strict=True) != path.absolute():
        raise ValueError('PROMPT pilot scope escaped exact native path')
    scope = pinned(path, pin)
    manifest = pinned(ROOT/'evaluation-pins/f5-nested-dev20-60-200-manifest.json', MANIFEST_SHA)
    reviewed = {row['item_id']: row for row in manifest['rows']
                if row.get('historical_gold_or_source_flag') is False}
    qids = scope.get('qids')
    if expanded:
        panel = scope.get('panel_qids')
        pilot = scope.get('pilot_qids')
        withheld = scope.get('withheld_qids')
        groups = (panel, pilot, withheld, qids)
        if (any(not isinstance(values, list)
                or not all(isinstance(qid, str) for qid in values)
                or len(values) != len(set(values)) for values in groups)
                or type(scope.get('size')) is not int or scope['size'] != 60
                or len(panel) != 60 or len(pilot) != 20 or pilot != panel[:20]
                or not set(panel) <= reviewed.keys()
                or not set(withheld) <= set(panel[20:])
                or not 34 <= len(qids) <= 40
                or qids != [qid for qid in panel[20:] if qid not in withheld]
                or withheld != [qid for qid in panel[20:] if qid not in scope.get('baseline_cases', {})]):
            raise ValueError('PROMPT pilot expansion frozen panel/complement mismatch')
        if not re.fullmatch('[a-f0-9]{64}', str(scope.get('pilot_scope_sha256', ''))):
            raise ValueError('PROMPT pilot expansion requires original pilot scope pin')
        parent_command = dict(command, qid=pilot[0],
                              prompt_pilot_scope_sha256=scope['pilot_scope_sha256'])
        parent_command.pop('prompt_pilot_size')
        parent = prompt_pilot_scope(parent_command)
        if (pilot != parent['qids'] or scope.get('candidate') != parent['candidate']
                or scope.get('candidate_path') != parent['candidate_path']):
            raise ValueError('PROMPT pilot expansion changed original pilot or candidate')
    expected_schema = PROMPT_PILOT_EXPANSION_SCHEMA if expanded else PROMPT_PILOT_SCHEMA
    expected_experiment = 'f5-local-prompt-pilot-' + pilot_id.lower() + ('-dev60' if expanded else '')
    if (scope.get('schema') != expected_schema
            or scope.get('experiment_id') != expected_experiment
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50
            or scope.get('manifest_sha256') != MANIFEST_SHA
            or not re.fullmatch('[a-f0-9]{64}', str(scope.get('prior_assessment_sha256', '')))
            or not isinstance(qids, list) or not all(isinstance(qid, str) for qid in qids)
            or (not expanded and (len(qids) != 20 or len(set(qids)) != 20))
            or not set(qids) <= reviewed.keys()
            or command['qid'] not in qids):
        raise ValueError('PROMPT pilot frozen reviewed panel/source binding mismatch')
    baselines = scope.get('baseline_cases')
    if not isinstance(baselines, dict) or set(baselines) != set(qids):
        raise ValueError('PROMPT pilot requires exactly one frozen baseline per qid')
    for qid, baseline in baselines.items():
        if (not isinstance(baseline, dict) or set(baseline) != {'ordinal', 'judge', 'measurement'}
                or type(baseline['ordinal']) is not int or baseline['ordinal'] != reviewed[qid]['ordinal']):
            raise ValueError('PROMPT pilot baseline ordinal binding mismatch')
        judge = baseline['judge']
        measurement = baseline['measurement']
        if (not isinstance(judge, dict)
                or any(not re.fullmatch('[a-f0-9]{64}', str(judge.get(key, '')))
                       for key in ('gold_sha256', 'rubric_sha256', 'judge_prompt_sha256'))
                or not isinstance(measurement, dict)
                or not {'grade', 'metrics', 'qa_path', 'qa_receipt_sha256'} <= measurement.keys()
                or not re.fullmatch('[a-f0-9]{64}', str(measurement['qa_receipt_sha256']))):
            raise ValueError('PROMPT pilot baseline Judge/measurement pins mismatch')
    binding = scope.get('candidate')
    if (not isinstance(binding, dict) or set(binding) != {'artifact_path', 'sha256', 'candidate_id'}
            or binding.get('candidate_id') != pilot_id
            or not isinstance(binding.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', binding['sha256'])
            or not isinstance(binding.get('artifact_path'), str)):
        raise ValueError('Invalid PROMPT pilot candidate binding')
    artifact = Path(binding['artifact_path'])
    if (not artifact.is_absolute() or artifact.is_symlink()
            or artifact.resolve(strict=True) != artifact.absolute()
            or not artifact.resolve(strict=True).is_relative_to((run/'stage1-prompt-parameter-next').resolve(strict=True))
            or not isinstance(scope.get('candidate_path'), str)
            or Path(scope['candidate_path']).is_absolute()
            or (run/scope['candidate_path']).resolve(strict=True) != artifact.resolve(strict=True)):
        raise ValueError('PROMPT pilot candidate escaped exact native path')
    candidate = pinned(artifact, binding['sha256'])
    if candidate.get('candidate_id') != pilot_id:
        raise ValueError('PROMPT pilot candidate identity mismatch')
    return scope


def prompt_pilot_source(command):
    prompt_pilot_scope(command)
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('PROMPT pilot optimized source provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


def prompt_pilot_candidate(command, base_request):
    # The sibling seam enforces the exact active E50 lineage, arm and one-change schema.
    return followup_sibling_candidate(command, base_request)


def active_descendant_scope(command):
    """Verify the exclusive native DEV20 scope before constructing a host."""
    child_id = command.get('active_descendant_id')
    pin = command.get('active_descendant_scope_sha256')
    direction = command.get('arm_id')
    exclusive = ('followup_expansion_scope_sha256', 'followup_expansion_size',
                 'followup_siblings_scope_sha256', 'followup_baseline_scope_sha256',
                 'latency_dev20_scope_sha256', 'descendant_authority_sha256',
                 'expansion_size', 'expansion_scope_sha256')
    run = Path(command['run_dir']).resolve(strict=True)
    if (not isinstance(child_id, str)
            or not re.fullmatch(r'F5-(PROMPT|PARAMETER)-CHILD-[a-f0-9]{12}', child_id)
            or not isinstance(pin, str) or not re.fullmatch('[a-f0-9]{64}', pin)
            or direction not in ('PROMPT', 'PARAMETER')
            or not child_id.startswith('F5-' + direction + '-CHILD-')
            or run != (ROOT/'runs/dev60-native-r1').resolve(strict=True)
            or any(key in command for key in exclusive)
            or command.get('timeout_seconds', 50) != 50):
        raise ValueError('Active descendant requires exclusive native E50 candidate scope')
    directory = run/'stage1-prompt-parameter-next'
    path = directory/'descendants'/child_id/'scope.json'
    if path.is_symlink() or path.resolve(strict=True) != path.absolute():
        raise ValueError('Active descendant scope escaped exact child path')
    scope = pinned(path, pin)
    manifest = pinned(ROOT/'evaluation-pins/f5-nested-dev20-60-200-manifest.json', MANIFEST_SHA)
    reviewed = {row['item_id'] for row in manifest['rows']
                if row.get('historical_gold_or_source_flag') is False}
    qids = scope.get('qids')
    if (scope.get('schema') != 'F5_LOCAL_ACTIVE_DESCENDANT_SCOPE_V1'
            or scope.get('direction') != direction
            or scope.get('manifest_sha256') != MANIFEST_SHA
            or scope.get('candidate_source_sha256') != LATENCY_SOURCE_SHA
            or scope.get('retrieval_deadline_seconds') != 50
            or not isinstance(qids, list) or not all(isinstance(qid, str) for qid in qids)
            or len(qids) != 20 or len(set(qids)) != 20 or not set(qids) <= reviewed
            or command['qid'] not in qids):
        raise ValueError('Active descendant scope differs from reviewed frozen DEV20/source')
    for name in ('candidate', 'parent'):
        binding = scope.get(name)
        if (not isinstance(binding, dict) or set(binding) != {'artifact_path', 'sha256', 'candidate_id'}
                or not all(isinstance(value, str) and value for value in binding.values())
                or not re.fullmatch('[a-f0-9]{64}', binding['sha256'])):
            raise ValueError('Invalid active descendant artifact binding')
        artifact = Path(binding['artifact_path'])
        if (not artifact.is_absolute() or artifact.is_symlink()
                or artifact.resolve(strict=True) != artifact.absolute()
                or not artifact.resolve(strict=True).is_relative_to(directory.resolve(strict=True))
                or (name == 'parent' and artifact.name != 'parent.json')):
            raise ValueError('Active descendant artifact escaped native prepared directory')
        data = pinned(artifact, binding['sha256'])
        if data.get('candidate_id') != binding['candidate_id']:
            raise ValueError('Active descendant raw artifact identity mismatch')
    if scope['candidate']['candidate_id'] != child_id:
        raise ValueError('Active descendant scope child identity mismatch')
    return scope


def active_descendant_source(command):
    active_descendant_scope(command)
    manifest = ROOT/'runs/dev100-latency-diagnostic/candidate-source.json'
    source = ROOT/'runs/dev100-latency-diagnostic/candidate-product'
    data = pinned(manifest, LATENCY_SOURCE_SHA)
    if (data.get('derived_candidate') is not True
            or data.get('changed_files') != ['backend/app/services/retrieval.py']
            or Path(data['candidate_source_root']).resolve(strict=True) != source.resolve(strict=True)):
        raise ValueError('Active descendant optimized source provenance mismatch')
    return source, manifest, LATENCY_SOURCE_SHA


def active_descendant_candidate(command, base_request):
    from f5_candidate_runner import validate_candidate, PARENT_ID, BASE_FINGERPRINT
    scope = active_descendant_scope(command)
    child = pinned(scope['candidate']['artifact_path'], scope['candidate']['sha256'])
    parent_record = pinned(scope['parent']['artifact_path'], scope['parent']['sha256'])
    parent = parent_record.get('candidate', {})
    direction = scope['direction']
    arm = parent.get('arm')
    expected_arms = ('PROMPT',) if direction == 'PROMPT' else ('TOP_K', 'PARAMETER')
    fingerprint = 'e31c2bf8283f6b985dfc48cb3b780cc5c5bad08ebdb87723677700c787701de3'
    if (parent.get('candidate_id') != scope['parent']['candidate_id']
            or child.get('parent_id') != parent.get('candidate_id')
            or parent.get('parent_id') != 'F5-LOCAL-E50-LATENCY-BASELINE-R1'
            or arm not in expected_arms or child.get('arm') != arm
            or child.get('base_configuration_fingerprint') != fingerprint
            or parent.get('base_configuration_fingerprint') != fingerprint):
        raise ValueError('Active descendant direct parent/arm/base configuration mismatch')
    for candidate in (parent, child):
        validation_request = base_request
        if arm == 'PARAMETER' and candidate is parent:
            # An admitted parent may already use the root baseline pair.
            validation_request = dict(base_request, vector_weight=None, bm25_weight=None)
        if direction == 'PARAMETER' and candidate is child:
            # Descendants compare against the direct parent, including a return
            # to the original baseline settings. All other strict checks still apply.
            validation_request = {**base_request, **parent['change']}
        validate_candidate(dict(candidate, parent_id=PARENT_ID,
                                base_configuration_fingerprint=BASE_FINGERPRINT), validation_request)
    provenance = child.get('proposal_provenance', {})
    if (provenance.get('source') != 'NATIVE_F5_ACTIVE_DESCENDANT_PROPOSER'
            or provenance.get('parent_artifact_sha256') != scope['parent']['sha256']
            or provenance.get('parent_assessment_sha256') != parent_record.get('assessment_sha256')
            or not re.fullmatch('[a-f0-9]{64}', str(parent_record.get('assessment_sha256', '')))
            or not parent_record.get('frozen_cohort_id')
            or provenance.get('frozen_cohort_id') != parent_record.get('frozen_cohort_id')
            or provenance.get('parent_candidate_sha256') != parent_record.get('candidate_sha256')
            or hashlib.sha256(json.dumps(parent, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest() != parent_record.get('candidate_sha256')
            or not re.fullmatch('[a-f0-9]{64}', str(parent_record.get('candidate_sha256', '')))
            or provenance.get('parent_selection_sha256') != parent_record.get('selection_sha256')
            or not re.fullmatch('[a-f0-9]{64}', str(parent_record.get('selection_sha256', '')))):
        raise ValueError('Active descendant proposal parent pins mismatch')
    delta = provenance.get('proposed_delta')
    if not isinstance(delta, dict):
        raise ValueError('Active descendant requires explicit bounded delta')
    if direction == 'PROMPT':
        append = delta.get('append_instruction')
        original = parent['change']['prompt_addendum']
        if (set(delta) != {'append_instruction'} or not isinstance(append, str)
                or not 1 <= len(append.strip()) <= 700
                or len(original + '\n\n' + append.strip()) > 2600
                or append.strip() in original
                or re.search(r'\d|https?://|\b(?:DEV\w*|QA\w*|Gold|dataset|case[_ -]?id)\b', append, re.I)
                or child['change'] != {'prompt_addendum': original + '\n\n' + append.strip()}):
            raise ValueError('Active descendant must preserve exact inherited prompt plus bounded instruction')
    elif arm == 'PARAMETER':
        from f5_isolated_host import validate_parameter_change
        validate_parameter_change(delta, {**base_request, **parent['change']})
        if child['change'] != delta:
            raise ValueError('Active descendant fusion weights differ from exact proposed delta')
    elif (set(delta) != {'top_k'} or type(delta['top_k']) is not int
          or not 1 <= delta['top_k'] <= 100 or delta['top_k'] == parent['change']['top_k']
          or child['change'] != delta):
        raise ValueError('Active descendant requires only a changed integer top_k')
    return child, dict(child['change'])


def load_inputs(command):
    from dotenv import dotenv_values
    import f5_dev60_run as dev
    import f5_isolated_host as isolated
    import f5_live_selection_runner as baseline
    baseline.SNAPSHOT = SNAPSHOT
    isolated.verify_snapshot = verify_snapshot
    manifest = ROOT / 'evaluation-pins/f5-nested-dev20-60-200-manifest.json'
    questions = ROOT / 'frozen/qa500-20261110/artifacts/runtime/qa500_development_runtime_questions.jsonl'
    addon, pins = dev.load_addon(manifest, MANIFEST_SHA, questions, QUESTIONS_SHA)
    cases = json.loads((SNAPSHOT / 'selected-runtime-questions.json').read_bytes()) + list(addon)
    if 'expansion_size' in command or 'expansion_scope_sha256' in command:
        # load_addon above validates the entire immutable 200-row manifest,
        # original question bytes, source-index bijection and frozen first20.
        case, expansion_pins = load_expansion_case(command, manifest, questions)
        cases = [case]
        pins = dict(pins, **expansion_pins)
    if command.get('latency_dev20_scope_sha256'):
        latency_source(command)
        pins = dict(pins, latency_dev20_scope_sha256=command['latency_dev20_scope_sha256'],
                    candidate_source_sha256=LATENCY_SOURCE_SHA)
    if command.get('followup_baseline_scope_sha256'):
        cases = [load_followup_case(command, manifest, questions)]
        pins = dict(pins, followup_baseline_scope_sha256=command['followup_baseline_scope_sha256'],
                    candidate_source_sha256=LATENCY_SOURCE_SHA)
    if command.get('followup_siblings_scope_sha256'):
        cases = [load_followup_case(command, manifest, questions)]
        pins = dict(pins, followup_siblings_scope_sha256=command['followup_siblings_scope_sha256'],
                    candidate_source_sha256=LATENCY_SOURCE_SHA)
    if command.get('followup_expansion_scope_sha256'):
        cases = [load_followup_case(command, manifest, questions)]
        pins = dict(pins, followup_expansion_scope_sha256=command['followup_expansion_scope_sha256'],
                    followup_expansion_size=command['followup_expansion_size'],
                    candidate_source_sha256=LATENCY_SOURCE_SHA)
    if command.get('active_descendant_scope_sha256'):
        cases = [load_followup_case(command, manifest, questions)]
        pins = dict(pins, active_descendant_scope_sha256=command['active_descendant_scope_sha256'],
                    active_descendant_id=command['active_descendant_id'], candidate_source_sha256=LATENCY_SOURCE_SHA)
    if command.get('prompt_pilot_scope_sha256'):
        cases = [load_followup_case(command, manifest, questions)]
        pins = dict(pins, prompt_pilot_scope_sha256=command['prompt_pilot_scope_sha256'],
                    prompt_pilot_id=command['prompt_pilot_id'], candidate_source_sha256=LATENCY_SOURCE_SHA,
                    manifest_sha256=MANIFEST_SHA)
        if 'prompt_pilot_size' in command:
            pins['prompt_pilot_size'] = command['prompt_pilot_size']
    matches = [case for case in cases if case['item_id'] == command['qid']]
    if len(matches) != 1:
        raise ValueError('qid outside frozen approved DEV60')
    router_file = ROOT / 'historical/approved-router.env'
    if sha(router_file) != baseline.ROUTER_SHA:
        raise ValueError('Router hash mismatch')
    router = dict(dotenv_values(router_file, interpolate=False))
    reference = pinned(ROOT / 'frozen/router-dev200-20261117-r3/source_fingerprint.json',
        'bfbb4357eaf3bed37e7e4e7034b031d168c99f55519774b1606c265e6fb09723')
    config = pinned(ROOT / 'model-bindings.json', '8531b1f529b3a7e13dbab39b6606dbe0f26bb09f09a606d5a6fdb2fb39381b2b')
    change = {}
    arm = command['arm_id']
    if command.get('prompt_pilot_scope_sha256'):
        candidate, change = prompt_pilot_candidate(command, reference['config_body'])
        arm = candidate['candidate_id']
    elif command.get('active_descendant_scope_sha256'):
        candidate, change = active_descendant_candidate(command, reference['config_body'])
        arm = candidate['candidate_id']
    elif command.get('followup_siblings_scope_sha256') or (command.get('followup_expansion_scope_sha256') and arm != 'BASELINE'):
        candidate, change = followup_sibling_candidate(command, reference['config_body'])
        arm = candidate['candidate_id']
    elif arm in CANDIDATES:
        filename, expected = CANDIDATES[arm]
        candidate = pinned(ROOT / 'historical/dev20-r3/kit/artifacts' / filename, expected)
        if candidate['arm'] != arm or candidate['base_configuration_fingerprint'] != dev.BASE_FINGERPRINT:
            raise ValueError('Candidate identity mismatch')
        change = candidate['change']
        arm = candidate['candidate_id']
    if command.get('descendant_authority_sha256'):
        from f5_candidate_runner import validate_descendant
        run = Path(command['run_dir']).resolve(strict=True)
        if run != (ROOT/'runs/dev60-native-r1').resolve(strict=True) or command['arm_id'] != 'PROMPT':
            raise ValueError('Descendant pilot is restricted to the qualified local prompt parent')
        pilot = run/'descendant-pilot'
        proof = pinned(pilot/'authority.json', command['descendant_authority_sha256'])
        parent = pinned(pilot/'parent.json', proof['parent_sha256'])
        child = pinned(pilot/'proposer/child-candidate.json', proof['child_sha256'])
        qualification = pinned(Path(proof['qualification']), proof['qualification_sha256'])
        if (proof.get('schema') != 'F5_LOCAL_DESCENDANT_PILOT_V1'
                or not qualification['stage_settled']
                or not qualification['decisions']['PROMPT']['eligible_for_development_parent']
                or not 1 <= len(proof['pairs']) <= 2
                or command['qid'] not in {pair['qid'] for pair in proof['pairs']}
                or parent['candidate_id'] != arm
                or parent['candidate_sha256'] != CANDIDATES['PROMPT'][1]):
            raise ValueError('Descendant qid or lineage is outside the approved pilot')
        change = validate_descendant(child, parent['candidate'],reference['config_body'],
                                     parent['candidate_sha256'],parent['selection_sha256'])
        arm = child['candidate_id']
    return matches[0], pins, router_file, router, reference, config, arm, change


def offline_provider(question):
    import httpx
    def provider(request):
        body = json.loads(request.content)
        path = request.url.path
        if path == '/v1/embeddings':
            items = body['input'] if isinstance(body['input'], list) else [body['input']]
            return httpx.Response(200, request=request, json={'data': [{'index': i, 'embedding': [1.0] + [0.0] * 1023} for i, _ in enumerate(items)]})
        if path == '/v1/rerank':
            return httpx.Response(200, request=request, json={'results': [{'index': i, 'relevance_score': 0.9 - i * 0.001} for i in range(min(body['top_n'], len(body['documents'])))]})
        if path == '/v1/chat/completions':
            if body.get('stream'):
                chunk = {'choices': [{'index': 0, 'delta': {'content': 'Offline wiring fixture.'}, 'finish_reason': None}]}
                stop = {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}
                return httpx.Response(200, request=request, headers={'content-type': 'text/event-stream'}, content='data: ' + json.dumps(chunk) + '\n\ndata: ' + json.dumps(stop) + '\n\ndata: [DONE]\n\n')
            return httpx.Response(200, request=request, json={'choices': [{'message': {'content': question}, 'finish_reason': 'stop'}]})
        raise ValueError('Unexpected offline provider route')
    return provider


def local_result_errors(result, command, expected_local_fingerprint):
    """Retain original strict checks and explicitly account for host migration."""
    import f5_dev60_run as dev
    import f5_live_selection_runner as baseline
    case, pins, _, _, reference, _, arm, change = load_inputs(command)
    errors = []
    if result.get('configuration_fingerprint') != expected_local_fingerprint:
        errors.append('Local configuration fingerprint differs from verified host')
    if result.get('case_id') != command['qid'] or result.get('arm_id') != arm:
        errors.append('Frozen case/candidate identity mismatch')
    observations = result.get('observations', {})
    if observations.get('attempt_id') != command['attempt_id'] or observations.get('phase') != 'application':
        errors.append('Attempt/phase identity mismatch')
    payload = result.get('request_payload', {})
    if payload.get('kb_ids') != reference['scope_ids'] or payload.get('messages') != [{'role': 'user', 'content': case['question']}]:
        errors.append('Frozen question/scope mismatch')
    expected_options = dict(reference['config_body'], stream=True)
    expected_options.update({key: value for key, value in change.items() if key != 'prompt_addendum'})
    if any(result.get('effective_options', {}).get(key) != value for key, value in expected_options.items()):
        errors.append('Frozen effective request/candidate option mismatch')
    if result.get('source', {}).get('source_manifest_sha256') != source_spec(command)[2]:
        errors.append('Frozen product source manifest mismatch')
    if result.get('frozen_input_pins') not in (None, pins):
        errors.append('Frozen question manifest binding mismatch')
    metrics = [row.get('metrics', {}) for row in observations.get('retrieval', [])]
    if not metrics or any(row.get('retrieval_deadline_seconds') != command['timeout_seconds'] for row in metrics):
        errors.append('Actual retrieval deadline differs from archived effective command')
    if change.get('prompt_addendum') and result.get('prompt_addendum_sha256') != hashlib.sha256(change['prompt_addendum'].encode()).hexdigest():
        errors.append('Frozen prompt addendum mismatch')
    # Do not rewrite original evidence. Only normalize the one migration field
    # in a temporary view after independently checking it against the host pin.
    view = dict(result, configuration_fingerprint=dev.BASE_FINGERPRINT)
    original_errors, paths = dev.strict_result_errors(view)
    return errors + original_errors, paths


def prompt_pilot_live_authority(command):
    # The supervisor publishes this read-only authority only after checking the
    # external approval. Verify it before deadline/source loading or any writes.
    pilot_id = command.get('prompt_pilot_id')
    run = Path(command.get('run_dir', ''))
    if (not isinstance(pilot_id, str) or not re.fullmatch('F5-PROMPT-[a-f0-9]{12}', pilot_id)
            or not run.is_absolute() or run.is_symlink()
            or run.resolve(strict=True) != (ROOT/'runs/dev60-native-r1').resolve(strict=True)):
        raise ValueError('PROMPT pilot requires exact native live authority')
    marker_path = run/'live-enabled'
    if (not marker_path.is_file() or marker_path.is_symlink()
            or marker_path.resolve(strict=True) != marker_path.absolute()):
        raise ValueError('PROMPT pilot requires explicit live authority marker')
    marker = json.loads(marker_path.read_bytes())
    marker_fields = {'schema', 'plan_sha256', 'scope_sha256', 'approval_sha256', 'approval_json'}
    if (not isinstance(marker, dict) or set(marker) != marker_fields
            or marker['schema'] != 'F5_LOCAL_PROMPT_PILOT_LIVE_V1'
            or not isinstance(marker['approval_json'], str)
            or any(not re.fullmatch('[a-f0-9]{64}', str(marker[key]))
                   for key in ('plan_sha256', 'scope_sha256', 'approval_sha256'))
            or hashlib.sha256(marker['approval_json'].encode('utf-8')).hexdigest() != marker['approval_sha256']):
        raise ValueError('PROMPT pilot live authority/approval digest mismatch')
    expanded = 'prompt_pilot_size' in command
    if expanded and (type(command['prompt_pilot_size']) is not int or command['prompt_pilot_size'] != 60):
        raise ValueError('PROMPT pilot live authority requires exact expansion size 60')
    stage = run/PROMPT_PILOT_FOLDER/pilot_id
    if expanded:
        stage = stage/'expand-60'
    for name in ('scope.json', 'plan.json', 'plan.sha256'):
        path = stage/name
        if path.is_symlink() or path.resolve(strict=True) != path.absolute():
            raise ValueError('PROMPT pilot live authority escaped exact native stage')
    scope = pinned(stage/'scope.json', marker['scope_sha256'])
    plan = json.loads((stage/'plan.json').read_bytes())
    def canonical(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(',', ':'), allow_nan=False).encode('utf-8')
    plan_pin = hashlib.sha256(canonical(plan)).hexdigest()
    if (plan_pin != marker['plan_sha256']
            or (stage/'plan.sha256').read_text(encoding='ascii').strip() != plan_pin
            or command.get('prompt_pilot_scope_sha256') != marker['scope_sha256']
            or command.get('arm_id') != 'PROMPT'):
        raise ValueError('PROMPT pilot live authority plan/scope pin mismatch')
    qids = scope.get('qids')
    if (not isinstance(qids, list) or not all(isinstance(qid, str) for qid in qids)
            or len(qids) != len(set(qids)) or command.get('qid') not in qids):
        raise ValueError('PROMPT pilot live authority requires unique dispatched case')
    experiment = 'f5-local-prompt-pilot-' + pilot_id.lower() + ('-dev60' if expanded else '')
    rows = []
    for qid in qids:
        baseline = scope['baseline_cases'][qid]
        qa = {'arm': 'PROMPT', 'ordinal': baseline['ordinal'],
              'prompt_pilot_scope_sha256': marker['scope_sha256'], 'prompt_pilot_id': pilot_id}
        if expanded:
            qa['prompt_pilot_size'] = 60
        rows.append({'identity': {'experiment_id': experiment, 'round_id': 'r1',
                     'candidate_id': pilot_id, 'stage': 'prompt-pilot-dev60' if expanded else 'prompt-pilot-dev20',
                     'qid': qid, 'repeat_id': '1'}, 'qa': qa, 'judge': baseline['judge']})
    if canonical(plan) != canonical({'mode': 'LOCAL_LIVE_F5', 'cases': rows}):
        raise ValueError('PROMPT pilot live authority case membership mismatch')
    approval = json.loads(marker['approval_json'])
    workers = approval.get('max_codex_judge_concurrency') if isinstance(approval, dict) else None
    expected = {'schema': 'F5_LOCAL_PROMPT_PILOT_EXPANSION_APPROVAL_V1' if expanded
                         else 'F5_LOCAL_PROMPT_PILOT_APPROVAL_V1',
                'approved': True, 'candidate_id': pilot_id, 'plan_sha256': plan_pin,
                'max_new_qa_cases': len(rows), 'max_initial_judge': 0, 'max_qa_concurrency': 2,
                'max_codex_judge_concurrency': workers, 'confirmed_timeout_retries': 2}
    if expanded:
        expected['size'] = 60
    if (type(workers) is not int or not 1 <= workers <= 4
            or canonical(approval) != canonical(expected)):
        raise ValueError('PROMPT pilot live authority external approval limits mismatch')


async def execute(command, *, restore_chroma_in_host=False):
    if type(restore_chroma_in_host) is not bool:
        raise ValueError('restore_chroma_in_host must be an explicit boolean')
    if {'prompt_pilot_id', 'prompt_pilot_scope_sha256', 'prompt_pilot_size'} & set(command):
        if command.get('mode') == 'LIVE_METERED':
            prompt_pilot_live_authority(command)
        elif command.get('mode') != 'OFFLINE_STUB':
            raise ValueError('PROMPT pilot requires explicit LIVE_METERED or OFFLINE_STUB mode')
    run, chroma = validate_command(command)
    received_command = dict(command)
    command, deadline_policy = effective_deadline_command(command, run)
    case_key = hashlib.sha256(command['qid'].encode()).hexdigest()[:20]
    directory = run / 'qa-attempts' / command['arm_id'] / case_key / command['attempt_id']
    directory.mkdir(parents=True, exist_ok=False)
    write(directory / 'command.json', command)
    if received_command != command:
        write(directory / 'command-received.json', received_command)
    started = time.perf_counter()
    host, wire = None, None
    request_started = False
    captured_context = None
    temporary_runtime = None
    result = {'status': 'UNKNOWN', 'events': [], 'errors': [], 'actual_external_calls': None}
    validation_errors = []
    try:
        case, pins, router_file, router, reference, config, arm, change = load_inputs(command)
        import f5_isolated_host as isolated
        import f5_live_selection_runner as baseline
        models, aliases, auth = [], {}, {}
        live = command['mode'] == 'LIVE_METERED'
        if live:
            # Read only an approved existing secret; never serialize it.
            from dotenv import dotenv_values
            secrets = dotenv_values('D:/RAG knowledge/config/runtime-secrets.env', interpolate=False)
            key = secrets.get('SILICONFLOW_API_KEY')
            if not key or '\n' in key or '\r' in key:
                raise ValueError('Approved local SiliconFlow credential unavailable')
            custody = json.loads((run / 'ledger-custody.json').read_bytes())
            if Path(custody['source_path']).resolve() != ORIGINAL_LEDGER.resolve() or custody['source_sha256'] != LEDGER_SHA or custody['initial_copy_sha256'] != LEDGER_SHA or sha(ORIGINAL_LEDGER) != LEDGER_SHA:
                raise ValueError('Authoritative ledger custody mismatch')
            ledger_path = run / 'f5-billing-receipts.sqlite3'
            if not ledger_path.is_file() or ledger_path.is_symlink() or os.path.samefile(ledger_path, ORIGINAL_LEDGER):
                raise ValueError('Distinct prepared authoritative ledger copy required')
        for row in config['models']:
            model = {key: value for key, value in row.items() if key != 'credential_source'}
            alias = 'f5-scope-' + hashlib.sha256(row['id'].encode()).hexdigest()[:24]
            if row['model_type'].upper() == 'VLM':
                alias = 'f5-disabled-vlm-' + hashlib.sha256(row['id'].encode()).hexdigest()[:16]
            model.update(api_key=alias, model_type=row['model_type'].lower(), is_active=bool(row['is_active']))
            models.append(model)
            if row['model_name'] in baseline.MODEL_SCOPE and row['model_type'].upper() == baseline.MODEL_SCOPE[row['model_name']]:
                aliases[row['model_name']] = 'Bearer ' + alias
                if live:
                    auth[row['model_name']] = 'Bearer ' + key
        if live:
            baseline.RUN = run
            wire = baseline.approved_wire(aliases, auth)
        temporary_runtime = tempfile.TemporaryDirectory(prefix='runtime-', dir=directory)
        runtime_directory = Path(temporary_runtime.name)
        if deadline_policy['override_applied']:
            os.environ['RAG_RETRIEVAL_DEADLINE_SECONDS'] = str(command['timeout_seconds'])
        source_root, source_manifest, source_pin = source_spec(command)
        host = isolated.create_host(source_root, SNAPSHOT, runtime_directory / 'local.db', router_file, router,
            dict(reference['config_body'], stream=True), model_bindings=models, runtime_values=config['runtime_values'],
            runtime_chroma_dir=command['working_chroma_dir'], restore_chroma=restore_chroma_in_host, mode='LIVE_METERED' if live else isolated.MODE,
            metered_wire=wire, provider_stub=None if live else offline_provider(case['question']),
            source_manifest_path=source_manifest,
            expected_source_manifest_sha256=source_pin)
        # This attempt's host has fully rehashed the pinned frozen snapshot.
        write(directory / 'runtime-resource.json', {'owner_attempt_id': command['attempt_id'],
            'path': str(runtime_directory), 'source_db': str(SNAPSHOT / 'local.db'),
            'source_sha256': host.snapshot_proof['files']['local.db']['sha256'],
            'purpose': 'attempt-private mutable SQLite and runtime caches'})
        from app.services.retrieval_budget import RetrievalBudget
        if RetrievalBudget.from_environment().timeout_seconds != command['timeout_seconds']:
            raise ValueError('Effective retrieval deadline differs from archived command')
        # Capture every ASGI SSE body durably, including partial output on timeout.
        application = host.app
        raw_path = directory / 'raw.sse'
        with raw_path.open('xb') as raw:
            async def recording_app(scope, receive, send):
                nonlocal captured_context
                captured_context = host.context
                async def recorded(message):
                    if message['type'] == 'http.response.body':
                        raw.write(message.get('body', b''))
                        raw.flush()
                        os.fsync(raw.fileno())
                    await send(message)
                await application(scope, receive, recorded)
            host.app = recording_app
            if command.get('start_barrier_dir'):
                barrier = Path(command['start_barrier_dir'])
                write(barrier / ('ready-' + command['attempt_id']), {'pid': os.getpid(), 'attempt_id': command['attempt_id'], 'receipt_dir': str(directory)})
                deadline = time.monotonic() + 180
                while not (barrier / 'release').is_file():
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Host admission barrier expired before request')
                    await asyncio.sleep(0.1)
            request_started = True
            from app.services.provider_http import managed_provider_http
            from app.services.bounded_chroma_executor import managed_chroma_executor
            from app.services.bounded_lexical_executor import managed_lexical_executor
            # Same resource lifespan as approved app.main; no routing or budget
            # overrides. Executors must be managed for normal hybrid admission.
            async with managed_provider_http(preinitialize=True):
                async with managed_chroma_executor():
                    async with managed_lexical_executor():
                        request_started_at = time.perf_counter()
                        result = await asyncio.wait_for(host.request_case(case['item_id'], arm, case['question'], reference['scope_ids'],
                            attempt_id=command['attempt_id'], phase='application', keep_raw_sse=True, **change), timeout=910)
                        result['end_to_end_seconds'] = time.perf_counter() - request_started_at
                        result['end_to_end_scope'] = 'request_dispatch_to_final_sse_body'
        if live:
            validation_errors, _ = local_result_errors(result, command, host.configuration_fingerprint)
            result['local_configuration_migration'] = {'legacy_ecs_fingerprint_comparison': 'replaced_by_verified_local_host',
                'verified_local_host_fingerprint': host.configuration_fingerprint}
        metrics = [row.get('metrics', {}) for row in result.get('observations', {}).get('retrieval', [])]
        if not metrics or any(row.get('retrieval_deadline_seconds') != command['timeout_seconds'] for row in metrics):
            validation_errors.append('Actual retrieval deadline differs from archived effective command')
        rate_limited = any(row.get('http_status') in {429,503}
                           for row in result.get('observations',{}).get('provider',[]))
        if live and rate_limited:
            cooldown = run/'provider-cooldown-until'
            temporary = run/('cooldown-'+command['attempt_id']+'.tmp')
            write(temporary,str(time.time()+90))
            os.replace(temporary,cooldown)
        result['frozen_input_pins'] = pins
    except (Exception, asyncio.CancelledError) as exc:
        # Do not infer no charge or replay safety from a missing response.
        result.update(status='UNKNOWN' if request_started else 'NOT_EXECUTED', errors=['Local attempt interrupted: ' + type(exc).__name__], failure_type=type(exc).__name__)
        # Private diagnostic keeps original traceback without exception values,
        # which may contain credentials from a third-party exception.
        write(directory / 'failure-traceback.txt', ''.join(traceback.format_list(traceback.extract_tb(exc.__traceback__))) + type(exc).__name__ + '\n')
    finally:
        if wire is not None:
            try:
                ledger_snapshot = wire.ledger.snapshot()
                write(directory / 'ledger-after.json', ledger_snapshot)
                if captured_context is not None and 'observations' not in result:
                    result['observations'] = {key: value for key, value in captured_context.items() if key != '_scope_open'}
                    receipts = {row['wire_id']: row for row in ledger_snapshot['receipts']}
                    for provider in result['observations']['provider']:
                        if provider.get('wire_id'):
                            provider['receipt'] = receipts.get(provider['wire_id'])
                    result['actual_external_calls'] = sum(bool(row.get('send_started')) for row in result['observations']['provider'])
                    result['unknown_wire_ids'] = [row['wire_id'] for row in result['observations']['provider']
                        if row.get('wire_id') and (row.get('receipt') or {}).get('status') in ('unknown', 'pending')]
            except Exception as exc:
                validation_errors.append('Ledger snapshot unavailable: ' + type(exc).__name__)
        if host is not None:
            try:
                await host.aclose()
            except Exception as exc:
                validation_errors.append('Host close failed: ' + type(exc).__name__)
        if temporary_runtime is not None:
            try:
                if host is not None and hasattr(host, 'engine'):
                    host.engine.dispose()
                temporary_runtime.cleanup()
                write(directory / 'runtime-cleanup.json', {'removed': True, 'path': temporary_runtime.name})
            except Exception as exc:
                validation_errors.append('Temporary runtime cleanup failed: ' + type(exc).__name__)
    raw_path = directory / 'raw.sse'
    if not raw_path.exists():
        write(raw_path, '')
    # Derive available answer from original durable SSE even after cancellation.
    import f5_isolated_host as isolated
    try:
        events = isolated.parse_sse(raw_path.read_text(encoding='utf-8'))
    except (ValueError, UnicodeError):
        events = []
        validation_errors.append('Partial SSE could not be parsed')
    answer = ''.join(event['data'].get('content', '') for event in events if event['event'] == 'answer_chunk' and isinstance(event['data'], dict))
    write(directory / 'answer.txt', answer)
    result.update(qid=command['qid'], attempt_id=command['attempt_id'], phase='application', local_arm=command['arm_id'],
                  elapsed_seconds=time.perf_counter() - started, validation_errors=validation_errors,
                  effective_retrieval_deadline_seconds=command['timeout_seconds'], retrieval_deadline_policy=deadline_policy)
    write(directory / 'receipt.json', result)
    providers = result.get('observations', {}).get('provider', [])
    completion_unknown = result['status'] == 'UNKNOWN'
    if command['mode'] == 'LIVE_METERED':
        import f5_live_selection_runner as baseline
        for provider in providers:
            receipt = provider.get('receipt') or {}
            allowed_free_unknown = (provider.get('model') == baseline.RERANK
                and provider.get('status') == 'METERED_RESPONSE' and provider.get('http_status') == 200
                and receipt.get('status') == 'unknown')
            if provider.get('wire_id') and receipt.get('status') in (None, 'pending', 'unknown') and not allowed_free_unknown:
                completion_unknown = True
    summary = {'schema_version': 1, 'qid': command['qid'], 'attempt_id': command['attempt_id'], 'arm_id': command['arm_id'],
               'status': result['status'], 'evidence_mode': result.get('evidence_mode', command['mode']),
               'valid_live_answer': command['mode'] == 'LIVE_METERED' and result['status'] == 'RETURNED' and not validation_errors and bool(answer),
               'summary_path': str(directory / 'summary.json'),
               'receipt_path': str(directory / 'receipt.json'), 'answer_path': str(directory / 'answer.txt'),
               'sse_path': str(raw_path), 'provider_receipt_ids': [row['wire_id'] for row in providers if row.get('wire_id')],
               'unknown_wire_ids': result.get('unknown_wire_ids', []), 'actual_external_calls': result.get('actual_external_calls'),
               'elapsed_seconds': result['elapsed_seconds'], 'validation_errors': validation_errors,
               'safe_to_retry_automatically': False, 'request_started': request_started,
               'completion_unknown': completion_unknown, 'effective_retrieval_deadline_seconds': command['timeout_seconds']}
    if command['mode'] == 'LIVE_METERED' and request_started and not completion_unknown:
        # The original SOP distinguishes settled auxiliary calls followed by a
        # retrieval deadline from ambiguous completion. Preserve the real status.
        sys.path.append(str(REPOSITORY))
        from f5_panel_case_retry import may_retry
        summary['safe_to_retry_automatically'] = may_retry(result)
        if summary['safe_to_retry_automatically']:
            summary['retry_reason'] = 'SETTLED_RETRIEVAL_DEADLINE_GENERATION_NOT_RUN'
    write(directory / 'summary.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--command', required=True, type=Path)
    parser.add_argument('--restore-chroma-in-host', action='store_true',
                        help='Restore private Chroma from this attempt verified frozen snapshot before dispatch')
    parser.add_argument('--revalidate', type=Path, help='Read-only posthoc validation of an existing local receipt; no calls')
    args = parser.parse_args()
    # Reviewed source helpers are bundled alongside this entry point.
    command = json.loads(args.command.read_bytes())
    if args.revalidate:
        result = json.loads(args.revalidate.read_bytes())
        # Only the two observed local migration configurations can be recovered
        # posthoc. New live runs use their verified host fingerprint directly.
        accepted = {'4c261427897b6f5d652628e6f89e275f4d91ca07fa907036cb32dc746e43d187',
                    '4ff780973848648fabea2f07dc94dbe42217d5a0aa4d1f106304b1c845bdc089'}
        fingerprint = result.get('configuration_fingerprint')
        if fingerprint not in accepted:
            raise ValueError('Unreviewed posthoc local migration fingerprint')
        errors, paths = local_result_errors(result, command, fingerprint)
        proof = {'status': 'VERIFIED' if not errors else 'FAILED_CLOSED', 'valid_live_answer': not errors,
            'receipt_path': str(args.revalidate.resolve()), 'receipt_sha256': sha(args.revalidate),
            'validation_errors': errors, 'successful_provider_paths': paths, 'configuration_fingerprint': fingerprint,
            'revalidation': 'LOCAL_MIGRATION_WITH_ORIGINAL_STRICT_PROVIDER_ROUTE_SSE_CHECKS', 'actual_external_calls': 0}
        target = args.revalidate.with_name('revalidation-local-migration.json')
        write(target, proof)
        print(json.dumps(proof, ensure_ascii=False))
        return 0 if not errors else 1
    with redirect_stdout(sys.stderr):
        summary = asyncio.run(execute(command, restore_chroma_in_host=args.restore_chroma_in_host))
    print(json.dumps(summary, ensure_ascii=False))
    if summary['completion_unknown']:
        return 3
    if summary['status'] == 'NOT_EXECUTED':
        return 2
    if summary['safe_to_retry_automatically']:
        return 2
    return 0 if summary['status'] == 'RETURNED' and not summary['validation_errors'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
