"""Optional cross-process slot for the 2-vCPU evaluation host's search stage."""
import asyncio
from contextlib import asynccontextmanager
from functools import wraps
import os
from pathlib import Path
import stat
from time import monotonic_ns


@asynccontextmanager
async def retrieval_slot(lock_file):
    # Linux and ECS only. Scope is a dedicated file in the isolated panel run.
    import fcntl

    fd = os.open(lock_file, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('Retrieval slot requires a regular file')
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def install(host, path):
    from app.services.retrieval import RetrievalService

    lock_file = Path(path)
    if lock_file.resolve(strict=True) != lock_file or not lock_file.is_file():
        raise ValueError('Expected dedicated absolute retrieval slot file')
    current_search = RetrievalService.search
    if getattr(current_search, 'f5_retrieval_slot', False):
        raise ValueError('Retrieval slot already installed in this process')

    @wraps(current_search)
    async def queued_search(*args, **kwargs):
        arrival = monotonic_ns()
        record = {'arrival_monotonic_ns': arrival,
                  'scope': 'ISOLATED_SHARED_RETRIEVAL_SLOT'}
        host.context.setdefault('retrieval_queue', []).append(record)
        async with retrieval_slot(lock_file):
            start = monotonic_ns()
            record.update(start_monotonic_ns=start, wait_ms=(start-arrival)/1e6)
            try:
                return await current_search(*args, **kwargs)
            finally:
                record['finish_monotonic_ns'] = monotonic_ns()

    queued_search.f5_retrieval_slot = True
    RetrievalService.search = queued_search
