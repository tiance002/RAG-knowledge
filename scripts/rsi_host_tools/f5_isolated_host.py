"""F5 isolated host. Run in a fresh disposable process, never in a service.

The unchanged approved chat router, dependencies, retrieval and router execute.
Offline substitution is the default. LIVE_METERED requires an injected reviewed
MeteredWire; only that boundary can temporarily grant exact-origin socket access.
The caller owns runtime files and their eventual cleanup; the snapshot is read-only.
"""
import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar, copy_context
from decimal import Decimal
from functools import partial, wraps
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import inspect
import json
import math
import os
import re
from pathlib import Path
import socket
import stat
import sqlite3
import subprocess
import sys
import threading
import tempfile
import time
from urllib.parse import urlsplit


MODE = 'OFFLINE_PROVIDER_STUB'
LIVE_MODE = 'LIVE_METERED'
APPROVED_COMMIT = 'e242e91a082fe0e28242f172c81bfb25a540dfda'

FUSION_WEIGHT_SUM_TOLERANCE = Decimal('1e-9')


def validate_parameter_change(change, base_request):
    """Validate the two fusion weights as one hybrid-only parameter seam."""
    if not isinstance(change, dict) or set(change) != {'vector_weight', 'bm25_weight'}:
        raise ValueError('PARAMETER requires exactly vector_weight and bm25_weight')
    if base_request.get('search_mode', 'hybrid') != 'hybrid':
        raise ValueError('PARAMETER requires a hybrid baseline request')
    weights = []
    for value in change.values():
        if type(value) not in (int, float) or not 0 <= value <= 1 or not math.isfinite(value):
            raise ValueError('Fusion weights must be finite numeric values in [0,1]')
        weights.append(Decimal(str(value)))
    if abs(sum(weights) - Decimal('1')) > FUSION_WEIGHT_SUM_TOLERANCE:
        raise ValueError('Fusion weights must sum to 1 within decimal tolerance 1e-9')
    if (change['vector_weight'] == base_request.get('vector_weight', 0.7)
            and change['bm25_weight'] == base_request.get('bm25_weight', 0.3)):
        raise ValueError('PARAMETER requires changed fusion weights')
    return dict(change)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_hash(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as source:
        for block in iter(lambda: source.read(4 * 1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def _plain_path(path):
    """Reject indirection before resolving a path, including Windows junctions."""
    path = Path(path).absolute()
    for entry in (path, *path.parents):
        info = entry.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError('Verified tree contains a link or reparse point')
    return path


def verified_tree_files(directory, *, reject_hardlinks=False, directories=None):
    """Inventory without following links, junctions, hardlinks or special files."""
    root = _plain_path(directory).resolve(strict=True)
    if not root.is_dir():
        raise ValueError('Verified tree root must be a directory')
    files = {}
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                # DirEntry.stat reports st_nlink=0 on Windows; lstat queries real link count.
                info = path.lstat()
                if (stat.S_ISLNK(info.st_mode)
                        or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or not path.resolve(strict=True).is_relative_to(root)):
                    raise ValueError('Verified tree contains a link or escaped entry')
                if stat.S_ISDIR(info.st_mode):
                    if directories is not None:
                        directories.add(path.relative_to(root).as_posix())
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and (not reject_hardlinks or info.st_nlink == 1):
                    files[path.relative_to(root).as_posix()] = path
                else:
                    raise ValueError('Verified tree contains a hardlink or special entry')
    return files


def verify_prepared_chroma(snapshot, snapshot_proof, chroma, *, repair=False):
    """Hash each original working file once against this attempt's frozen proof.

    The caller must have just completed verify_snapshot. Repair may replace only
    missing/corrupt manifest files, after verifying a fresh same-volume stage.
    Stages live outside the working tree so interrupted copies cannot poison it.
    No proof or digest is persisted for skipping verification on another attempt.
    """
    if type(repair) is not bool:
        raise ValueError('repair must be an explicit boolean')
    snapshot = _plain_path(snapshot).resolve(strict=True)
    root = _plain_path(chroma).resolve(strict=True)
    stage_parent = _plain_path(root.parent).resolve(strict=True)
    if root.stat().st_dev != stage_parent.stat().st_dev:
        raise ValueError('Chroma stage parent must be on the working tree volume')
    if root.is_relative_to(snapshot) or snapshot.is_relative_to(root):
        raise ValueError('Working Chroma must be distinct from frozen snapshot')
    prefix = 'chroma/' if (snapshot / 'chroma').is_dir() else 'chroma_db/'
    expected = {name[len(prefix):]: entry
                for name, entry in snapshot_proof['files'].items()
                if name.startswith(prefix)}
    if not expected:
        raise ValueError('Verified snapshot Chroma inventory missing')
    directories = set()
    for name in expected:
        relative = Path(name)
        if (relative.is_absolute() or '..' in relative.parts or ':' in name
                or relative.as_posix() != name or not relative.parts):
            raise ValueError('Unsafe frozen Chroma manifest path')
        directories.update(parent.as_posix() for parent in relative.parents if parent != Path('.'))
    actual_directories = set()
    inventory = verified_tree_files(root, reject_hardlinks=True, directories=actual_directories)
    if set(inventory) - set(expected) or actual_directories - directories:
        raise ValueError('Prepared isolated Chroma has unexpected entries')
    mismatches = []
    for name, record in expected.items():
        path = inventory.get(name)
        if path is None:
            mismatches.append(name)
        else:
            actual_hash = file_hash(path)
            if actual_hash != record['sha256'] or path.stat().st_size != record['bytes']:
                mismatches.append(name)
    if mismatches and not repair:
        raise ValueError('Prepared isolated Chroma differs from verified snapshot')
    for name in mismatches:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        _plain_path(target.parent)
        if not target.parent.resolve(strict=True).is_relative_to(root):
            raise ValueError('Chroma repair target escapes private working tree')
        source = snapshot / prefix / name
        _plain_path(source)
        if source.stat().st_nlink != 1:
            raise ValueError('Chroma repair source must not be a hardlink')
        _plain_path(stage_parent)
        stage = None
        try:
            with tempfile.NamedTemporaryFile(prefix='.f5-chroma-', suffix='.stage',
                                             dir=stage_parent, delete=False) as staged:
                stage = Path(staged.name)
                with source.open('rb') as original:
                    for block in iter(lambda: original.read(4 * 1024 * 1024), b''):
                        staged.write(block)
                staged.flush()
                os.fsync(staged.fileno())
            record = expected[name]
            if stage.stat().st_size != record['bytes'] or file_hash(stage) != record['sha256']:
                raise ValueError('Staged Chroma repair differs from verified snapshot')
            _plain_path(target.parent)
            if target.exists() or target.is_symlink():
                _plain_path(target)
                if not target.is_file() or target.stat().st_nlink != 1:
                    raise ValueError('Chroma repair target is no longer a private file')
            os.replace(stage, target)
        finally:
            if stage is not None and stage.exists():
                stage.unlink()
    return {'verified_original_files': len(inventory), 'restored_files': len(mismatches),
            'manifest_files': len(expected)}


def verify_snapshot(directory, *, runtime_db_path=None):
    inventory = verified_tree_files(directory)
    root = Path(directory).resolve(strict=True)
    marker = root / 'snapshot-ready.json'
    data = json.loads(marker.read_bytes())
    if (data.get('state') != 'READY_FOR_ISOLATED_READS'
            or data.get('target') != str(root) or not data.get('data_versions_stable')):
        raise ValueError('Snapshot readiness/version proof missing')
    actual = {name: path for name, path in inventory.items() if path != marker}
    if not data.get('files') or set(actual) != set(data['files']):
        raise ValueError('Snapshot inventory mismatch')
    runtime_copied = False
    for name, path in actual.items():
        record = data['files'][name]
        if name == 'local.db' and runtime_db_path is not None and not _pinned_sqlite_sidecar(root, data):
            prepare_runtime_database(root, runtime_db_path, data)
            runtime_copied = True
            continue
        if (path.is_symlink() or not path.resolve(strict=True).is_relative_to(root)
                or path.stat().st_size != record['bytes'] or file_hash(path) != record['sha256']):
            raise ValueError('Snapshot file verification failed: ' + name)
    if not (root / 'local.db').is_file():
        raise ValueError('Snapshot SQLite missing')
    return root, {'ready_sha256': file_hash(marker), 'files': data['files'], 'runtime_copied': runtime_copied}


def _sqlite_sidecars(source):
    return [source.with_name(source.name + suffix) for suffix in ('-wal', '-shm', '-journal')]


def _pinned_sqlite_sidecar(snapshot, proof):
    return any(path.name in proof['files'] for path in _sqlite_sidecars(snapshot / 'local.db'))


def prepare_runtime_database(snapshot, runtime, proof):
    # Copy verified content before any application write can reach the private DB.
    source = snapshot / 'local.db'
    sidecars = _sqlite_sidecars(source)
    if _pinned_sqlite_sidecar(snapshot, proof):
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
            with closing(sqlite3.connect(runtime)) as destination:
                original.backup(destination)
        return

    # Hash the exact bytes being copied. A private output with changed bytes or
    # newly appeared SQLite state must fail before any application starts.
    if any(path.exists() or path.is_symlink() for path in sidecars):
        raise ValueError('Unexpected frozen SQLite sidecar')
    expected = proof['files']['local.db']
    hasher = hashlib.sha256()
    with source.open('rb') as original, runtime.open('xb') as destination:
        for block in iter(lambda: original.read(4 * 1024 * 1024), b''):
            destination.write(block)
            hasher.update(block)
    if (hasher.hexdigest() != expected['sha256'] or runtime.stat().st_size != expected['bytes']
            or any(path.exists() or path.is_symlink() for path in sidecars)):
        raise ValueError('Private runtime SQLite copy differs from verified snapshot')


def verify_approved_source(root, git_repository=None):
    """F2 blob verification with separate object store and staged source paths."""
    root = Path(root).resolve(strict=True)
    repository = Path(git_repository or Path(__file__).resolve().parents[2]).resolve(strict=True)
    listing = subprocess.check_output(['git', '-C', str(repository), 'ls-tree', '-r',
                                      '--full-tree', '--name-only', APPROVED_COMMIT], text=True)
    expected = sorted(name for name in listing.splitlines()
                      if (name.startswith('backend/app/') and name.endswith('.py'))
                      or name == 'scripts/rsi_quality_worker.py')
    actual = sorted([p.relative_to(root).as_posix() for p in (root / 'backend/app').rglob('*.py')]
                    + ['scripts/rsi_quality_worker.py'])
    if not expected or expected != actual:
        raise ValueError('Approved product Python inventory mismatch')
    queries = ''.join(APPROVED_COMMIT + ':' + name + '\n' for name in expected).encode()
    batch = subprocess.run(['git', '-C', str(repository), 'cat-file', '--batch'],
                           input=queries, capture_output=True, check=True).stdout
    cursor, hashes = 0, {}
    for name in expected:
        path = root / name
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError('Product source escapes approved root')
        header_end = batch.index(b'\n', cursor)
        header = batch[cursor:header_end].split()
        if len(header) != 3 or header[1] != b'blob':
            raise ValueError('Approved Git blob missing: ' + name)
        size = int(header[2])
        blob = batch[header_end + 1:header_end + 1 + size]
        cursor = header_end + 1 + size + 1
        content = path.read_bytes().replace(b'\r\n', b'\n')
        if content != blob.replace(b'\r\n', b'\n'):
            raise ValueError('Approved product source mismatch: ' + name)
        hashes[name] = digest(content)
    return {'approved_commit': APPROVED_COMMIT, 'files': hashes,
            'inventory_sha256': digest(canonical(hashes))}


def verify_source_manifest(root, manifest_path, expected_sha256):
    """Pinned controller-generated exact-archive manifest for hosts without Git."""
    raw = Path(manifest_path).resolve(strict=True).read_bytes()
    if not expected_sha256 or digest(raw) != expected_sha256:
        raise ValueError('Pinned source manifest SHA-256 mismatch')
    data = json.loads(raw)
    if (data.get('state') != 'APPROVED_PRODUCT_CODE_STAGED'
            or data.get('commit') != APPROVED_COMMIT or data.get('model_calls') != 0
            or not data.get('archive_sha256') or not isinstance(data.get('files'), dict)):
        raise ValueError('Approved source manifest provenance missing')
    root = Path(root).resolve(strict=True)
    expected = {name: value for name, value in data['files'].items()
                if (name.startswith('backend/app/') and name.endswith('.py'))
                or name == 'scripts/rsi_quality_worker.py'}
    actual = {p.relative_to(root).as_posix(): p for p in (root / 'backend/app').rglob('*.py')}
    actual['scripts/rsi_quality_worker.py'] = root / 'scripts/rsi_quality_worker.py'
    if not expected or set(expected) != set(actual):
        raise ValueError('Manifest product Python inventory mismatch')
    hashes = {}
    for name, path in actual.items():
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError('Manifest source escapes approved root')
        raw_source = path.read_bytes()
        if digest(raw_source) != expected[name]:
            raise ValueError('Manifest source bytes mismatch: ' + name)
        hashes[name] = digest(raw_source.replace(b'\r\n', b'\n'))
    return {'approved_commit': APPROVED_COMMIT, 'files': hashes,
            'inventory_sha256': digest(canonical(hashes)), 'source_manifest_sha256': digest(raw)}


def _install_source(root, approved):
    class VerifiedLoader(importlib.machinery.SourceFileLoader):
        def get_code(self, fullname):
            path = Path(self.path).resolve(strict=True)
            content = path.read_bytes().replace(b'\r\n', b'\n')
            name = path.relative_to(root).as_posix()
            if approved['files'].get(name) != digest(content):
                raise ValueError('Approved source changed before import: ' + name)
            return compile(content, str(path), 'exec')

    class Finder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname != 'app' and not fullname.startswith('app.'):
                return None
            source = root / 'backend' / Path(*fullname.split('.'))
            package = source / '__init__.py'
            module = source.with_suffix('.py')
            if package.is_file():
                return importlib.util.spec_from_file_location(fullname, package,
                    loader=VerifiedLoader(fullname, str(package)),
                    submodule_search_locations=[str(source)])
            if module.is_file():
                return importlib.util.spec_from_file_location(fullname, module,
                    loader=VerifiedLoader(fullname, str(module)))
            raise ModuleNotFoundError('Missing approved application module: ' + fullname)
    sys.meta_path.insert(0, Finder())
    sys.dont_write_bytecode = True


class _SocketGate:
    """Task-local authority for one reviewed TLS origin and its resolved IPs."""

    def __init__(self):
        self.permission = ContextVar('f5_reviewed_tls_origin', default=None)
        self.internal = threading.local()

    @contextmanager
    def allow(self, origin):
        token = self.permission.set({'host': origin[0], 'port': origin[1], 'addresses': set()})
        try:
            yield
        finally:
            self.permission.reset(token)

    def install(self):
        original_pair, original_getaddrinfo = socket.socketpair, socket.getaddrinfo
        gate = self

        def socketpair(*args, **kwargs):
            gate.internal.pair = True
            try:
                return original_pair(*args, **kwargs)
            finally:
                gate.internal.pair = False

        def getaddrinfo(host, port, *args, **kwargs):
            permission = gate.permission.get()
            if not getattr(gate.internal, 'pair', False):
                gate.check_address(host, port, permission)
            rows = original_getaddrinfo(host, port, *args, **kwargs)
            if permission is not None and not getattr(gate.internal, 'pair', False):
                permission['addresses'].update(row[4][0] for row in rows)
            return rows

        def audit(event, args):
            if getattr(gate.internal, 'pair', False):
                return  # Windows asyncio self-pipe, not application network.
            permission = gate.permission.get()
            if event == 'socket.getaddrinfo':
                gate.check_address(args[0], args[1], permission)
            elif event == 'socket.connect':
                address = args[1]
                if (not isinstance(address, tuple) or len(address) < 2
                        or args[0].type & 0xF != socket.SOCK_STREAM):
                    raise RuntimeError('F5 denied non-TLS socket destination')
                gate.check_address(address[0], address[1], permission)
            elif event in ('socket.sendto', 'socket.sendmsg', 'socket.gethostbyname', 'socket.gethostbyaddr',
                           'socket.getnameinfo', 'socket.bind'):
                raise RuntimeError('F5 denied unmetered network operation')
        socket.socketpair, socket.getaddrinfo = socketpair, getaddrinfo

        async def loop_getaddrinfo(loop, host, port, *, family=0, type=0, proto=0, flags=0):
            # asyncio's default resolver executor does not propagate ContextVar
            # authority. Copy only this resolver invocation's context, never a
            # process-wide or worker-thread origin allowlist.
            gate.check_address(host, port, gate.permission.get())
            resolver = partial(socket.getaddrinfo, host, port, family, type, proto, flags)
            return await loop.run_in_executor(None, copy_context().run, resolver)

        asyncio.BaseEventLoop.getaddrinfo = loop_getaddrinfo
        self.loop_getaddrinfo = loop_getaddrinfo
        sys.addaudithook(audit)
        return self

    @staticmethod
    def check_address(host, port, permission):
        if isinstance(host, bytes):
            host = host.decode('ascii')
        if (permission is None or port != permission['port']
                or host not in {permission['host'], *permission['addresses']}):
            raise RuntimeError('F5 denied unmetered or unreviewed socket destination')


def _gate_response(response, gate, origin):
    """Grant only each actual stream pull/close; never across a yielded chunk."""
    import httpx
    if response.is_stream_consumed:
        return response
    original = response.stream

    class SyncStream(httpx.SyncByteStream):
        def __iter__(self):
            with gate.allow(origin):
                iterator = iter(original)
            while True:
                try:
                    with gate.allow(origin):
                        chunk = next(iterator)
                except StopIteration:
                    return
                yield chunk

        def close(self):
            with gate.allow(origin):
                original.close()

    class AsyncStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            with gate.allow(origin):
                iterator = original.__aiter__()
            while True:
                try:
                    with gate.allow(origin):
                        chunk = await iterator.__anext__()
                except StopAsyncIteration:
                    return
                yield chunk

        async def aclose(self):
            with gate.allow(origin):
                await original.aclose()
    response.stream = SyncStream() if isinstance(original, httpx.SyncByteStream) else AsyncStream()
    return response


def _protect_inputs(*roots):
    def protected(value):
        if not isinstance(value, (str, bytes, os.PathLike)):
            return False
        path = Path(os.fsdecode(value)).resolve()
        return any(path.is_relative_to(root) for root in roots)

    def audit(event, args):
        if event == 'open':
            flags = args[2] or 0
            writing = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            if writing and protected(args[0]):
                raise RuntimeError('F5 denied immutable input write')
        if event in ('os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.replace'):
            targets = args[:2] if event in ('os.rename', 'os.replace') else args[:1]
            if any(protected(value) for value in targets):
                raise RuntimeError('F5 denied immutable input mutation')
    sys.addaudithook(audit)


def parse_sse(raw):
    events = []
    for block in raw.replace('\r\n', '\n').split('\n\n'):
        names = [line[6:].strip() for line in block.splitlines() if line.startswith('event:')]
        values = [line[5:].strip() for line in block.splitlines() if line.startswith('data:')]
        if names and values:
            events.append({'event': names[0], 'data': json.loads('\n'.join(values))})
    return events


class _AnswerSSEObservation:
    """Observe complete answer frames before ASGI send; never client/network TTFT.

    The product may itself buffer generation before yielding an answer. This
    measures that application event, not the provider's first generated token.
    """

    def __init__(self, clock=None):
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.previous = self.started
        self.pending = b''
        self.first_ms = None
        self.reason = 'answer_event_absent'
        self.invalid = not math.isfinite(self.started)
        self.is_sse = False

    def observe(self, message):
        if message['type'] == 'http.response.start':
            self.is_sse = any(name.lower() == b'content-type'
                              and value.lower().split(b';', 1)[0].strip() == b'text/event-stream'
                              for name, value in message.get('headers', []))
            return
        if message['type'] != 'http.response.body':
            return
        now = self.clock()
        if not math.isfinite(now) or now < self.previous or now < self.started:
            self.invalid = True
        self.previous = now
        if not self.is_sse:
            return
        self.pending += message.get('body', b'')
        blocks = re.split(br'\r?\n\r?\n', self.pending)
        self.pending = blocks.pop()
        events = []
        for block in blocks:
            try:
                events.extend(parse_sse(block.decode('utf-8')))
            except (UnicodeDecodeError, ValueError):
                # Observation must never change application bytes or exceptions.
                self.invalid = True
        if self.first_ms is None and self.reason == 'answer_event_absent':
            answer = any(event['event'] == 'answer_chunk'
                         and isinstance(event['data'], dict)
                         and isinstance(event['data'].get('content'), str)
                         and bool(event['data']['content']) for event in events)
            if answer:
                if not message.get('more_body', False) or any(event['event'] == 'done' for event in events):
                    self.reason = 'buffered_or_terminal_body'
                else:
                    self.first_ms = (now - self.started) * 1000
                    self.reason = None

    async def dispatch(self, app, scope, receive, send):
        async def observed_send(message):
            self.observe(message)
            await send(message)
        await app(scope, receive, observed_send)

    def result(self):
        value = None if self.invalid else self.first_ms
        return {'status': 'MEASURED' if value is not None else 'UNKNOWN',
                'application_first_answer_sse_ms': value,
                'reason': 'invalid_monotonic_timing_or_sse' if self.invalid else self.reason,
                'boundary': 'request_dispatch_to_complete_first_nonempty_answer_chunk_at_asgi_send',
                'client_network_ttft_ms': None,
                'scope': 'application event only; excludes client/network and is not provider token TTFT'}


class IsolatedHost:
    """Bounded same-loop ASGI requests; one immutable arm per process."""

    supports_parallel_cases = True

    def __init__(self, max_inflight=1):
        if type(max_inflight) is not int or max_inflight < 1:
            raise ValueError('max_inflight must be a positive integer')
        self.max_inflight = max_inflight
        self._request_context = ContextVar('f5_request_context', default=None)
        self._inflight = 0
        self._active_identities = set()
        self._arm = None
        self._request_loop = None
        self._admission_lock = threading.Lock()
        self._closed = False

    @property
    def context(self):
        context = self._request_context.get()
        return context if context is not None and context['_scope_open'] else {}

    @property
    def busy(self):
        return self._inflight > 0

    @property
    def arm(self):
        return self._arm

    async def request_case(self, case_id, arm_id, question, kb_ids, *, history=(),
                           prompt_addendum=None, top_k=None, keep_raw_sse=False,
                           vector_weight=None, bm25_weight=None,
                           require_retrieval=True, require_route=True,
                           attempt_id='attempt-1', phase='application'):
        if self._request_context.get() is not None:
            raise RuntimeError('Nested or inherited request scope is forbidden')
        if not all(isinstance(x, str) and x for x in (case_id, arm_id, question, attempt_id, phase)):
            raise ValueError('case_id, arm_id, question, attempt_id and phase are required')
        parameter_changed = vector_weight is not None or bm25_weight is not None
        if sum((prompt_addendum is not None, top_k is not None, parameter_changed)) > 1:
            raise ValueError('Only one approved seam may change')
        parameter_change = (validate_parameter_change(
            {'vector_weight': vector_weight, 'bm25_weight': bm25_weight}, self.baseline_options)
            if parameter_changed else {})
        if prompt_addendum is not None and (not isinstance(prompt_addendum, str) or not prompt_addendum):
            raise ValueError('Prompt addendum must be nonempty')
        if top_k is not None and (type(top_k) is not int or not 1 <= top_k <= 100):
            raise ValueError('top_k outside approved range')
        arm = (arm_id, prompt_addendum or '', top_k, vector_weight, bm25_weight)
        self._assert_frozen()
        payload = dict(self.baseline)
        payload.update(messages=[*history, {'role': 'user', 'content': question}], kb_ids=list(kb_ids))
        if top_k is not None:
            payload['top_k'] = top_k
        payload.update(parameter_change)
        from app.schemas import ChatRequest
        effective = ChatRequest.model_validate(payload).model_dump(mode='json')
        static = {key: value for key, value in effective.items() if key not in ('messages', 'kb_ids')}
        expected = dict(self.baseline_options)
        if top_k is not None:
            expected['top_k'] = top_k
        expected.update(parameter_change)
        if static != expected:
            raise RuntimeError('Effective request options differ outside approved seam')
        identity = (case_id, arm_id, attempt_id, phase)
        loop = asyncio.get_running_loop()
        with self._admission_lock:
            if self._closed:
                raise RuntimeError('Host is closed')
            if self._request_loop is not None and self._request_loop is not loop:
                raise RuntimeError('One event loop per host process is required')
            if self.arm is not None and self.arm != arm:
                raise RuntimeError('Fresh host process required for another arm')
            if self._inflight >= self.max_inflight:
                raise RuntimeError('Concurrent requests exceed max_inflight')
            if identity in self._active_identities:
                raise RuntimeError('Concurrent duplicate case/arm/attempt/phase identity')
            if self.mode == LIVE_MODE and identity in self.used_attempts:
                raise RuntimeError('Live attempt identity already used; explicit new attempt_id required')
            self._request_loop = loop
            self._arm = arm
            self._inflight += 1
            self._active_identities.add(identity)
            if self.mode == LIVE_MODE:
                self.used_attempts.add(identity)
        context = {'case_id': case_id, 'arm_id': arm_id, 'attempt_id': attempt_id, 'phase': phase,
                        'prompt_addendum': prompt_addendum or '', 'retrieval': [], 'routes': [],
                        'provider': [], 'prompt_consumer': [], 'transport_denials': [],
                        'stage_timings': [], '_scope_open': True}
        token = self._request_context.set(context)
        try:
            import httpx
            timing = None

            async def observed_app(scope, receive, send):
                await timing.dispatch(self.app, scope, receive, send)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observed_app), base_url='http://f5-asgi') as client:
                timing = _AnswerSSEObservation()
                response = await asyncio.wait_for(client.post('/api/v1/chat/completions', json=effective),
                                                  900 if self.mode == LIVE_MODE else 180)
            events = parse_sse(response.text)
            errors = []
            if self.mode == LIVE_MODE:
                receipts = {row['wire_id']: row for row in self.metered_wire.ledger.snapshot()['receipts']}
                for row in self.context['provider']:
                    if 'wire_id' in row:
                        receipt = receipts.get(row['wire_id'])
                        row['receipt'] = receipt
                        if receipt is None or receipt['status'] == 'pending':
                            errors.append('Metered receipt absent or still pending')
            if response.status_code != 200 or not any(e['event'] == 'done' for e in events):
                errors.append('HTTP/SSE did not complete')
            if any(e['event'] == 'error' for e in events):
                errors.append('Product emitted error SSE')
            if self.context['transport_denials']:
                errors.append('Unmetered or unknown provider transport denied')
            if (require_retrieval or parameter_changed) and not self.context['retrieval']:
                errors.append('Actual retrieval consumer proof absent')
            if require_route and not self.context['routes']:
                errors.append('Actual router decision proof absent')
            for observation in self.context['retrieval']:
                if observation['status'] != 'RETURNED':
                    errors.append('Actual retrieval did not return')
                for key in ('search_mode', 'top_k', 'score_threshold', 'vector_weight', 'bm25_weight'):
                    if observation['kwargs'].get(key) != static[key]:
                        errors.append('Actual retrieval option mismatch: ' + key)
            if prompt_addendum and not any(x['addendum'] == prompt_addendum for x in self.context['prompt_consumer']):
                errors.append('Actual prompt consumer proof absent')
            if prompt_addendum and not any(x.get('prompt_addendum_present') for x in self.context['provider']):
                errors.append('Prompt addendum absent at actual provider request boundary')
            self._assert_frozen()
            result = {'evidence_mode': self.mode, 'status': 'FAILED_CLOSED' if errors else 'RETURNED',
                      'errors': errors, 'case_id': case_id, 'arm_id': arm_id,
                      'request_payload': effective, 'request_sha256': digest(canonical(effective)),
                      'effective_options': static, 'effective_options_sha256': digest(canonical(static)),
                      'prompt_addendum_sha256': digest((prompt_addendum or '').encode()),
                      'http_status': response.status_code, 'events': events,
                      'application_answer_timing': timing.result(),
                      'sse_sha256': digest(response.content),
                      'observations': {key: value for key, value in self.context.items() if key != '_scope_open'},
                      'actual_external_calls': sum(bool(row.get('send_started')) for row in self.context['provider']),
                      'external_call_count_scope': 'reviewed send callable invocations; injected fake sends are not provider proof',
                      'wire_sender_identity': self.wire_sender_identity,
                      'metered_wire_attempts': sum('wire_id' in row for row in self.context['provider']),
                      'unknown_wire_ids': [row['wire_id'] for row in self.context['provider']
                                           if (row.get('receipt') or {}).get('status') == 'unknown'],
                      'runtime_db_reused': self.runtime_db_reused,
                      'source': self.approved,
                      'configuration_fingerprint': self.configuration_fingerprint,
                      'snapshot_ready_sha256': self.snapshot_proof['ready_sha256']}
            if keep_raw_sse:
                result['raw_sse'] = response.text
            return result
        finally:
            context['_scope_open'] = False
            self._request_context.reset(token)
            with self._admission_lock:
                self._active_identities.remove(identity)
                self._inflight -= 1

    def _assert_frozen(self):
        from app.core.config import get_settings
        if (dict(os.environ) != self.frozen_env or file_hash(self.router_env_file) != self.router_file_hash
                or digest(canonical(get_settings().model_dump(mode='json'))) != self.settings_hash):
            raise RuntimeError('Environment/router/settings changed during run')
        from sqlmodel import Session, select
        from app.models import CustomModel
        from app.services.runtime_settings import PersistedSystemSettings
        with Session(self.engine) as session:
            models = [row.model_dump(mode='json') for row in session.exec(select(CustomModel)).all()]
            runtime = [row.model_dump(mode='json') for row in session.exec(select(PersistedSystemSettings)).all()]
        if digest(canonical([models, runtime])) != self.binding_hash:
            raise RuntimeError('Model bindings/runtime settings changed during run')
        if self.mode == LIVE_MODE and self.metered_wire.ledger.config_hash != self.wire_config_hash:
            raise RuntimeError('Reviewed wire route/rate configuration changed during run')

    async def aclose(self):
        """Release only host-owned clients; caller still owns its ledger/files."""
        with self._admission_lock:
            if self.busy:
                raise RuntimeError('Cannot close host with active requests')
            if self._closed:
                return
            self._closed = True
        if self.sync_wire_client is not None:
            self.sync_wire_client.close()
        if self.async_wire_client is not None:
            await self.async_wire_client.aclose()


def create_host(source_root, snapshot_dir, runtime_db_path, router_env_file, risk_e_env,
                baseline_request, *, model_bindings, runtime_values,
                runtime_chroma_dir=None, provider_stub=None, mode=MODE, git_repository=None,
                source_manifest_path=None, expected_source_manifest_sha256=None,
                expected_configuration_fingerprint=None, metered_wire=None,
                wire_send=None, wire_asend=None, reuse_runtime_db=False, max_inflight=1, restore_chroma=False):
    """Create unchanged FastAPI router and isolated file-backed runtime.

    provider_stub receives actual httpx.Request and returns httpx.Response (no
    network). No callback means provider requests fail. Synthetic responses are
    wiring evidence only. Source and snapshot verification cannot be bypassed.
    """
    if mode not in (MODE, LIVE_MODE):
        raise ValueError('Unknown isolated host mode')
    if type(restore_chroma) is not bool:
        raise ValueError('restore_chroma must be an explicit boolean')
    if type(reuse_runtime_db) is not bool:
        raise ValueError('reuse_runtime_db must be an explicit boolean')
    if mode == MODE and any(value is not None for value in (metered_wire, wire_send, wire_asend)):
        raise ValueError('Offline host cannot accept live transport authority')
    if mode == LIVE_MODE:
        from f5_wire_transport import MeteredWire
        if not isinstance(metered_wire, MeteredWire) or provider_stub is not None:
            raise ValueError('LIVE_METERED requires reviewed MeteredWire and no provider_stub')
    if any(name == 'app' or name.startswith('app.') for name in sys.modules):
        raise RuntimeError('A fresh process without imported product modules is required')
    host = IsolatedHost(max_inflight=max_inflight)
    host.mode, host.metered_wire = mode, metered_wire
    host.runtime_db_reused = reuse_runtime_db
    host.used_attempts = set()
    host.wire_config_hash = metered_wire.ledger.config_hash if metered_wire else None
    host.sync_wire_client, host.async_wire_client = None, None
    host.wire_sender_identity = {'sync': 'OFFLINE_STUB', 'async': 'OFFLINE_STUB'}
    source = Path(source_root).resolve(strict=True)
    if source_manifest_path is not None:
        host.approved = verify_source_manifest(source, source_manifest_path, expected_source_manifest_sha256)
    else:
        if expected_source_manifest_sha256 is not None:
            raise ValueError('Source manifest path required with pinned hash')
        host.approved = verify_approved_source(source, git_repository)
    snapshot = Path(snapshot_dir).resolve(strict=True)
    runtime = Path(runtime_db_path).resolve()
    if runtime.is_relative_to(snapshot) or runtime.is_relative_to(source):
        raise ValueError('Fresh isolated runtime DB must be outside snapshot and product source')
    if runtime.exists() and not reuse_runtime_db:
        raise ValueError('Runtime DB already exists; explicit verified reuse required')
    if not runtime.parent.is_dir() or any(Path(str(runtime) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('Runtime parent/sidecars invalid')
    snapshot, host.snapshot_proof = verify_snapshot(snapshot_dir, runtime_db_path=None if reuse_runtime_db else runtime)
    if reuse_runtime_db:
        if (not runtime.is_file() or os.path.samefile(runtime, snapshot / 'local.db')
                or file_hash(runtime) != host.snapshot_proof['files']['local.db']['sha256']):
            raise ValueError('Reused runtime DB must be a distinct exact snapshot copy')
    host.router_env_file = Path(router_env_file).resolve(strict=True)
    host.router_file_hash = file_hash(host.router_env_file)
    if not isinstance(risk_e_env, dict) or not risk_e_env:
        raise ValueError('Explicit RISK_E environment required')
    if any(not isinstance(k, str) or not isinstance(v, str) for k, v in risk_e_env.items()):
        raise ValueError('Environment must contain string pairs')
    for required, value in {'RAG_MODEL_ROUTER_MODE': 'DYNAMIC',
                            'RAG_MODEL_ROUTER_SELECTION_POLICY': 'RISK_E',
                            'RAG_ROUTER_ALLOW_MODEL_CALLS': 'true'}.items():
        if risk_e_env.get(required) != value:
            raise ValueError('Explicit RISK_E control missing: ' + required)
    chroma = Path(runtime_chroma_dir).resolve(strict=True) if runtime_chroma_dir else runtime.parent / 'chroma-disabled'
    if baseline_request.get('search_mode', 'hybrid') != 'fulltext':
        if not runtime_chroma_dir or chroma.is_relative_to(snapshot) or chroma.is_relative_to(source):
            raise ValueError('Hybrid requires isolated prepared Chroma copy')
        host.chroma_preparation_proof = verify_prepared_chroma(
            snapshot, host.snapshot_proof, runtime_chroma_dir, repair=restore_chroma)
    _install_source(source, host.approved)
    host.socket_gate = _SocketGate().install()
    _protect_inputs(source, snapshot)
    os.environ.update(ENV='test', DATABASE_URL='sqlite:///' + runtime.as_posix(),
        RAG_MODEL_ROUTER_ENV_FILE=str(host.router_env_file),
        RAG_RUNTIME_SECRETS_FILE=str(runtime.parent / 'absent-runtime-secrets.env'),
        CHROMA_HOST='', CHROMA_DB_DIR=str(chroma),
        UPLOAD_DIR=str(runtime.parent / 'uploads'), IMAGE_DIR=str(runtime.parent / 'images'),
        PDF_AUDIT_DIR=str(runtime.parent / 'pdf-audit'),
        REDIS_URL='redis://127.0.0.1:1/0', MEMORY_REDIS_URL='redis://127.0.0.1:1/0',
        LANGFUSE_ENABLED='false', RAG_OBSERVABILITY_ENABLED='false',
        RAG_METRICS_ENABLED='false', RAG_SNAPSHOTS_ENABLED='false',
        ANONYMIZED_TELEMETRY='False', JIEBA_TMP_DIR=str(runtime.parent))
    # Remove inherited router controls so a different deployment cannot win.
    from app.core.router_environment import ROUTER_ENV_KEYS, load_router_environment
    if set(risk_e_env) - ROUTER_ENV_KEYS:
        raise ValueError('Unexpected RISK_E control')
    for key in ROUTER_ENV_KEYS:
        os.environ.pop(key, None)
    load_router_environment(host.router_env_file)
    if any(os.environ.get(key) not in (None, value) for key, value in risk_e_env.items()):
        raise ValueError('Router env file conflicts with explicit RISK_E controls')
    os.environ.update(risk_e_env)
    from app.core import config
    config.Settings.model_config['env_file'] = None
    config.get_settings.cache_clear()
    from app.services.model_router import RouterConfig
    effective_router = RouterConfig.from_env()
    if effective_router.mode != 'DYNAMIC' or effective_router.selection_policy != 'RISK_E':
        raise ValueError('Effective router is not RISK_E')
    if not reuse_runtime_db and not host.snapshot_proof['runtime_copied']:
        prepare_runtime_database(snapshot, runtime, host.snapshot_proof)
    from fastapi import FastAPI
    from sqlmodel import SQLModel, Session, select
    from app.core.database import engine
    from app.models import CustomModel
    from app.services.runtime_settings import PersistedSystemSettings, RuntimeValues, _encode, get_runtime_settings
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        if session.exec(select(CustomModel)).first() or session.exec(select(PersistedSystemSettings)).first():
            raise ValueError('Snapshot contains model/runtime rows; refusing to overwrite')
        for binding in model_bindings:
            session.add(CustomModel(**binding))
        session.add(PersistedSystemSettings(data=_encode(RuntimeValues(**runtime_values).model_dump(), 1)))
        session.commit()
        settings = get_runtime_settings(session)
        if settings.degraded or settings.config_error:
            raise RuntimeError('Isolated runtime settings unhealthy')
    host.engine = engine
    host.baseline = dict(baseline_request)
    from app.schemas import ChatRequest
    validated = ChatRequest.model_validate({**host.baseline, 'messages': [], 'kb_ids': []}).model_dump(mode='json')
    host.baseline_options = {key: value for key, value in validated.items() if key not in ('messages', 'kb_ids')}
    if validated['mode'] != 'chat' or not validated['stream'] or validated['web_search_enabled']:
        raise ValueError('Only ordinary streamed chat without web search is supported')
    _instrument(host, provider_stub, wire_send=wire_send, wire_asend=wire_asend)
    from app.api.chat import router
    host.app = FastAPI()
    host.app.include_router(router, prefix='/api/v1')
    if not any(route.path == '/api/v1/chat/completions' for route in host.app.routes):
        raise RuntimeError('Unchanged chat route not mounted')
    host.frozen_env = dict(os.environ)
    host.settings_hash = digest(canonical(config.get_settings().model_dump(mode='json')))
    with Session(engine) as session:
        models = [row.model_dump(mode='json') for row in session.exec(select(CustomModel)).all()]
        runtime_rows = [row.model_dump(mode='json') for row in session.exec(select(PersistedSystemSettings)).all()]
    host.binding_hash = digest(canonical([models, runtime_rows]))
    # Runtime paths vary between isolated arms; all behavioral settings, model
    # bindings and RAG controls must agree with the baseline host fingerprint.
    isolation_keys = {'DATABASE_URL', 'CHROMA_DB_DIR', 'UPLOAD_DIR', 'IMAGE_DIR', 'PDF_AUDIT_DIR'}
    behavioral_settings = {key: value for key, value in config.get_settings().model_dump(mode='json').items()
                           if key not in isolation_keys}
    model_options = [{key: value for key, value in row.items() if key not in ('created_at', 'updated_at')}
                     for row in models]
    controls = {key: value for key, value in os.environ.items()
                if key.startswith('RAG_') and key not in ('RAG_MODEL_ROUTER_ENV_FILE', 'RAG_RUNTIME_SECRETS_FILE')}
    host.configuration_fingerprint = digest(canonical([behavioral_settings, model_options,
                                                       dict(runtime_values), controls, host.router_file_hash,
                                                       mode, host.wire_config_hash]))
    if expected_configuration_fingerprint is not None and host.configuration_fingerprint != expected_configuration_fingerprint:
        raise ValueError('Behavioral configuration differs from baseline host')
    return host


def _instrument(host, provider_stub, *, wire_send=None, wire_asend=None):
    import httpx
    from app.services import retrieval, llm, grounded_generation, chat

    def timed(original, stage):
        def record(context, started, status):
            if context is not None and context.get('_scope_open'):
                context['stage_timings'].append({
                    'stage': stage, 'duration_ms': (time.perf_counter() - started) * 1000,
                    'status': status})

        if inspect.iscoroutinefunction(original):
            @wraps(original)
            async def asynchronous(*args, **kwargs):
                context = host._request_context.get()
                started, status = time.perf_counter(), 'RAISED'
                try:
                    result = await original(*args, **kwargs)
                    status = 'RETURNED'
                    return result
                except asyncio.CancelledError:
                    status = 'CANCELLED'
                    raise
                finally:
                    record(context, started, status)
            return asynchronous

        @wraps(original)
        def synchronous(*args, **kwargs):
            context = host._request_context.get()
            started, status = time.perf_counter(), 'RAISED'
            try:
                result = original(*args, **kwargs)
                status = 'RETURNED'
                return result
            except asyncio.CancelledError:
                status = 'CANCELLED'
                raise
            finally:
                record(context, started, status)
        return synchronous

    # Patch the bindings consumed by chat, including its function-local imports.
    for owner, name, stage in (
            (llm.LLMService, 'understand_query', 'query_understanding'),
            (chat, 'async_batch_rerank', 'rerank'),
            (chat, 'expand_context', 'context_expansion'),
            (grounded_generation, 'generate_grounded_candidate', 'grounded_generation')):
        original = getattr(owner, name, None)
        if original is not None:
            setattr(owner, name, timed(original, stage))
    # Older approved snapshots may predate the separate context-builder module.
    try:
        context_builder_spec = importlib.util.find_spec('app.services.context_builder')
    except ModuleNotFoundError:
        context_builder_spec = None
    if context_builder_spec is not None:
        from app.services import context_builder
        original_builder = getattr(context_builder, 'build_chat_context', None)
        if original_builder is not None:
            context_builder.build_chat_context = timed(original_builder, 'context_build')

    original_search = retrieval.RetrievalService.search
    signature = inspect.signature(original_search)

    @wraps(original_search)
    async def search(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        observed = {key: value for key, value in bound.arguments.items() if key not in ('self', 'session')}
        row = {'kwargs': observed, 'kwargs_sha256': digest(canonical(observed)), 'status': 'STARTED'}
        host.context['retrieval'].append(row)
        try:
            hits, metrics = await original_search(*args, **kwargs)
        except asyncio.CancelledError:
            row['status'] = 'CANCELLED'
            raise
        except BaseException:
            row['status'] = 'RAISED'
            raise
        row.update(status='RETURNED', returned_ids=[hit['id'] for hit in hits], metrics=metrics)
        return hits, metrics
    retrieval.RetrievalService.search = timed(search, 'retrieval')
    original_init = llm.LLMService.__init__

    def init(service, *args, **kwargs):
        original_init(service, *args, **kwargs)
        service._grounded_prompt_addendum = host.context.get('prompt_addendum', '')
    llm.LLMService.__init__ = init
    original_prompt = grounded_generation.build_grounded_prompt

    def prompt(evidence, *, addendum=''):
        rendered = original_prompt(evidence, addendum=addendum)
        host.context['prompt_consumer'].append({'addendum': addendum, 'prompt_sha256': digest(rendered.encode())})
        return rendered
    grounded_generation.build_grounded_prompt = prompt
    original_event = grounded_generation.event

    def event(name, **kwargs):
        if name == 'router.decision':
            host.context['routes'].append(dict(kwargs, case_id=host.context['case_id'],
                                               arm_id=host.context['arm_id']))
        return original_event(name, **kwargs)
    grounded_generation.event = event

    _install_provider_transport(host, provider_stub, wire_send=wire_send, wire_asend=wire_asend)


def _message_content_contains_addendum(payload, addendum):
    """Match exact decoded text within one message, never JSON serialization."""
    if not isinstance(addendum, str) or not addendum or not isinstance(payload, dict):
        return False
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        return False
    if any(not isinstance(message, dict) or not isinstance(message.get('content'), str)
           for message in messages):
        return False
    return any(addendum in message['content'] for message in messages)


def _install_provider_transport(host, provider_stub, *, wire_send=None, wire_asend=None):
    import httpx

    def stub(request):
        if not host.busy or not all(host.context.get(key) for key in ('case_id', 'arm_id', 'attempt_id', 'phase')):
            deny('case/arm/phase attempt scope absent')
        addendum = host.context.get('prompt_addendum', '')
        try:
            payload = json.loads(request.content)
        except (ValueError, UnicodeDecodeError):
            payload = {}
        row = {'case_id': host.context.get('case_id'), 'arm_id': host.context.get('arm_id'),
               'method': request.method, 'url': str(request.url),
               'request_sha256': digest(request.content), 'status': 'DENIED',
               'prompt_addendum_present': _message_content_contains_addendum(payload, addendum)}
        host.context.setdefault('provider', []).append(row)
        if provider_stub is None:
            raise RuntimeError('OFFLINE provider substitute was not supplied')
        response = provider_stub(request)
        if not isinstance(response, httpx.Response):
            raise TypeError('OFFLINE substitute must return httpx.Response')
        row.update(status='OFFLINE_STUB_RETURNED', response_sha256=digest(response.content))
        return response
    original_sync_send, original_async_send = httpx.Client.send, httpx.AsyncClient.send
    if host.mode == LIVE_MODE:
        host.wire_sender_identity = {
            'sync': 'INJECTED_REVIEWED_SEND' if wire_send is not None else 'HOST_HTTPX_ZERO_RETRY',
            'async': 'INJECTED_REVIEWED_SEND' if wire_asend is not None else 'HOST_HTTPX_ZERO_RETRY'}
        if wire_send is None:
            host.sync_wire_client = httpx.Client(transport=httpx.HTTPTransport(retries=0, trust_env=False),
                                                trust_env=False, follow_redirects=False, timeout=120)
            wire_send = lambda request, **options: original_sync_send(host.sync_wire_client, request, **options)
        if wire_asend is None:
            host.async_wire_client = httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
                                                      trust_env=False, follow_redirects=False, timeout=120)

            async def default_asend(request, **options):
                return await original_async_send(host.async_wire_client, request, **options)
            wire_asend = default_asend

    def deny(reason):
        host.context.setdefault('transport_denials', []).append({'reason': reason})
        raise RuntimeError('F5 provider transport denied: ' + reason)

    def admit(client, request, args, kwargs):
        if not host.busy or not all(host.context.get(key) for key in ('case_id', 'arm_id', 'attempt_id', 'phase')):
            deny('case/arm/phase attempt scope absent')
        if args or set(kwargs) - {'stream', 'auth', 'follow_redirects'}:
            deny('unreviewed send options')
        options = dict(kwargs)
        auth = options.pop('auth', httpx.USE_CLIENT_DEFAULT)
        if auth not in (None, httpx.USE_CLIENT_DEFAULT) or getattr(client, '_auth', None) is not None:
            deny('unreviewed client authentication')
        redirects = options.pop('follow_redirects', httpx.USE_CLIENT_DEFAULT)
        if redirects is httpx.USE_CLIENT_DEFAULT:
            redirects = client.follow_redirects
        if redirects is not False:
            deny('redirects forbidden')
        if set(request.extensions) - {'timeout'}:
            deny('unreviewed request transport extensions')
        try:
            payload = json.loads(request.content)
            model = payload.get('model') if isinstance(payload, dict) else None
        except (ValueError, UnicodeDecodeError, httpx.RequestNotRead):
            deny('buffered JSON model required')
        binding = host.metered_wire.ledger.bindings.get(model)
        if binding is None or str(request.url) != binding.endpoint or request.method != 'POST':
            deny('model/endpoint outside reviewed ledger routes')
        parsed = urlsplit(binding.endpoint)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            deny('reviewed HTTPS origin required')
        origin = (parsed.hostname, parsed.port or 443)
        sequence = 1 + sum('wire_id' in row for row in host.context['provider'])
        identity = {key: host.context[key] for key in ('case_id', 'arm_id', 'attempt_id', 'phase')}
        identity.update(sequence=sequence, model=model, endpoint=binding.endpoint,
                        provider_phase=('embedding' if parsed.path.endswith('/embeddings') else
                                        'rerank' if parsed.path.endswith('/rerank') else 'generation'),
                        request_sha256=digest(request.content))
        wire_id = 'f5-' + digest(canonical(identity))
        addendum = host.context.get('prompt_addendum', '')
        row = {**identity, 'wire_id': wire_id, 'status': 'METERED_STARTING',
               'prompt_addendum_present': _message_content_contains_addendum(payload, addendum)}
        host.context['provider'].append(row)
        route = dict(wire_id=wire_id, model=model, endpoint=binding.endpoint, destination=binding.destination)
        return row, route, options, origin

    def metered_send(client, request, args, kwargs):
        row, route, options, origin = admit(client, request, args, kwargs)

        def scoped_sender(actual_request, **actual_options):
            # This function is entered by MeteredWire only after reservation.
            row['send_started'] = True
            with host.socket_gate.allow(origin):
                response = wire_send(actual_request, **actual_options)
                if 300 <= response.status_code < 400:
                    response.close()
                    raise RuntimeError('Provider redirect response denied')
            return _gate_response(response, host.socket_gate, origin)
        try:
            response = host.metered_wire.send(scoped_sender, request, **route, **options)
        except BaseException:
            row['status'] = 'UNKNOWN'
            timing = getattr(host.metered_wire, 'timings', {}).get(route['wire_id'])
            if timing is not None:
                row['wire_timing'] = timing.value
            raise
        row.update(status='METERED_RESPONSE', http_status=response.status_code)
        timing = getattr(host.metered_wire, 'timings', {}).get(route['wire_id'])
        if timing is not None:
            row['wire_timing'] = timing.value
        return response

    async def metered_asend(client, request, args, kwargs):
        row, route, options, origin = admit(client, request, args, kwargs)

        async def scoped_sender(actual_request, **actual_options):
            row['send_started'] = True
            if getattr(type(asyncio.get_running_loop()), 'getaddrinfo') is not host.socket_gate.loop_getaddrinfo:
                raise RuntimeError('Unreviewed asynchronous DNS resolver implementation')
            with host.socket_gate.allow(origin):
                response = await wire_asend(actual_request, **actual_options)
                if 300 <= response.status_code < 400:
                    await response.aclose()
                    raise RuntimeError('Provider redirect response denied')
            return _gate_response(response, host.socket_gate, origin)
        try:
            response = await host.metered_wire.asend(scoped_sender, request, **route, **options)
        except BaseException:
            row['status'] = 'UNKNOWN'
            timing = getattr(host.metered_wire, 'timings', {}).get(route['wire_id'])
            if timing is not None:
                row['wire_timing'] = timing.value
            raise
        row.update(status='METERED_RESPONSE', http_status=response.status_code)
        timing = getattr(host.metered_wire, 'timings', {}).get(route['wire_id'])
        if timing is not None:
            row['wire_timing'] = timing.value
        return response

    def send(client, request, *args, **kwargs):
        return stub(request) if host.mode == MODE else metered_send(client, request, args, kwargs)

    async def async_send(client, request, *args, **kwargs):
        if isinstance(client._transport, httpx.ASGITransport):
            if request.url.host != 'f5-asgi' or request.url.path != '/api/v1/chat/completions':
                deny('unreviewed ASGI child route')
            return await original_async_send(client, request, *args, **kwargs)
        return stub(request) if host.mode == MODE else await metered_asend(client, request, args, kwargs)
    httpx.Client.send = send
    httpx.AsyncClient.send = async_send

    # Exact product Doubao multimodal embedding uses requests.post rather than
    # httpx. It has no reviewed adapter here, so fail before an unmetered send.
    import requests

    def deny_requests(*args, **kwargs):
        deny('requests.Session.send has no reviewed MeteredWire adapter')
    requests.sessions.Session.send = deny_requests
