"""Offline rolling-slot safety; no provider or live ledger is used."""
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import rsik.scheduling_runtime as runtime
from rsik.events import digest
from rsik.scheduling_adapters import offline_fixture_factory
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import execute_job, run_delivery, submit_plan
from rsik.tests.test_scheduling_runtime import plan


class RollingQATests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.path = self.root / 'jobs.sqlite'
        self.frozen = plan(['quick', 'slow', 'next', 'last'])
        self.frozen['mode'] = 'LOCAL_LIVE_F5'
        self.frozen['cases'][1]['identity']['candidate_id'] = 'OTHER'
        self.env = patch.dict(os.environ, {
            'RSI_APPROVED_LOCAL_PLAN_SHA256': digest(self.frozen),
            'RSI_F5_LOCAL_RUN': str(self.root),
            'RSI_F5_PLAN_PATH': str(self.root / 'plan.json'),
            'RSI_QA_CONCURRENCY': '2',
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        (self.root / 'plan.json').write_text(json.dumps(self.frozen))
        (self.root / 'live-enabled').touch()
        self.ids = submit_plan(self.frozen, self.path)
        self.jobs = Jobs(self.path)
        self.fixtures = offline_fixture_factory()

    async def deliver(self, handlers=None, guard=lambda *_: True, **kwargs):
        return await run_delivery(self.jobs, self.ids[0], 'rsi.generate', 'worker',
            handlers or self.fixtures, guard, qa_refill_seconds=kwargs.pop('window', 10),
            **kwargs)

    async def test_successor_reuses_only_cleaned_slot_before_slow_sibling(self):
        slow_started, release_slow = asyncio.Event(), asyncio.Event()
        next_started, cleanup_started, release_cleanup = (asyncio.Event() for _ in range(3))
        active, seen = {}, []
        async def qa(job, context):
            name, slot = job['identity']['qid'], job['qa_slot']
            self.assertNotIn('wave', job)
            self.assertNotIn(slot, active)
            active[slot] = name
            seen.append((name, slot))
            try:
                if name == 'slow':
                    slow_started.set()
                    await release_slow.wait()
                elif name == 'quick':
                    await slow_started.wait()
                elif name == 'next':
                    self.assertEqual(active[1], 'slow')
                    self.assertTrue(any(row['payload']['qa_job_id'] == self.ids[0]
                                        for row in self.jobs.list(kind='judge')))
                    next_started.set()
                return await self.fixtures['qa'](job, context)
            finally:
                if name == 'quick':
                    cleanup_started.set()
                    await release_cleanup.wait()
                del active[slot]
        task = asyncio.create_task(self.deliver({**self.fixtures, 'qa': qa}))
        try:
            await asyncio.wait_for(cleanup_started.wait(), 2)
            self.assertFalse(next_started.is_set())
            release_cleanup.set()
            await asyncio.wait_for(next_started.wait(), 2)
            self.assertFalse(release_slow.is_set())
            release_slow.set()
            self.assertEqual(set(await asyncio.wait_for(task, 2)), set(self.ids))
        finally:
            release_cleanup.set()
            release_slow.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(seen[:3], [('quick', 0), ('slow', 1), ('next', 0)])
        self.assertEqual(active, {})

    async def test_capacity_drop_stops_replacements_and_drains(self):
        cap = [2]
        slow_started, quick_done = asyncio.Event(), asyncio.Event()
        async def qa(job, context):
            if job['identity']['qid'] == 'quick':
                await slow_started.wait()
                cap[0] = 1
                quick_done.set()
            else:
                slow_started.set()
                await quick_done.wait()
                # Give the runtime an opportunity to try the freed slot.
                await asyncio.sleep(0.05)
                self.assertEqual(self.jobs.get(self.ids[2])['attempt_no'], 0)
                cap[0] = 0
            return await self.fixtures['qa'](job, context)
        picked = await self.deliver({**self.fixtures, 'qa': qa},
                                    lambda _, slots: slots <= cap[0])
        self.assertEqual(set(picked), set(self.ids[:2]))
        self.assertEqual(self.jobs.get(self.ids[2])['status'], 'READY')

    async def test_claim_rechecks_hold_and_hard_limit_with_open_snapshot(self):
        original = self.jobs.claim
        calls = []
        def claim(job_id, *args, **kwargs):
            calls.append(job_id)
            if len(calls) > 1:
                self.assertFalse(kwargs['admission']('rsi.generate', 3))
                return original(job_id, *args, **{**kwargs, 'admission': lambda *_: False})
            return original(job_id, *args, **kwargs)
        with patch.object(self.jobs, 'claim', side_effect=claim):
            self.assertEqual(await self.deliver(), [self.ids[0]])
        self.assertTrue(all(self.jobs.get(job_id)['status'] == 'READY' for job_id in self.ids[1:]))

    async def test_invalid_duplicate_and_closed_delivery_never_start_siblings(self):
        with patch.dict(os.environ, {'RSI_APPROVED_LOCAL_PLAN_SHA256': '0' * 64}):
            self.assertEqual(await self.deliver(), [])
        (self.root / 'live-enabled').unlink()
        self.assertEqual(await self.deliver(), [])
        (self.root / 'live-enabled').touch()
        self.jobs.claim(self.ids[0], 'other')
        self.assertEqual(await self.deliver(), [])
        self.assertTrue(all(self.jobs.get(job_id)['attempt_no'] == 0 for job_id in self.ids[1:]))

    async def test_original_claim_denial_does_not_dispatch_other_ready_jobs(self):
        original = self.jobs.claim
        def claim(job_id, *args, **kwargs):
            if job_id == self.ids[0]:
                return None
            return original(job_id, *args, **kwargs)
        with patch.object(self.jobs, 'claim', side_effect=claim):
            self.assertEqual(await self.deliver(), [])
        self.assertTrue(all(row['attempt_no'] == 0 for row in self.jobs.list(kind='qa')))

    async def test_plan_mismatch_stops_before_claim(self):
        frozen = json.loads((self.root / 'plan.json').read_text())
        frozen['cases'][0]['qa']['answer'] = 'changed'
        (self.root / 'plan.json').write_text(json.dumps(frozen))
        self.assertEqual(await self.deliver(), [])
        self.assertTrue(all(row['attempt_no'] == 0 for row in self.jobs.list(kind='qa')))

    async def test_deadline_stops_refill_and_default_wave_remains(self):
        clock = [0.0]
        async def qa(job, context):
            # Both initial claims complete before handlers run; slow disk cannot
            # consume this synthetic visibility window during their setup.
            self.assertTrue(all(self.jobs.get(job_id)['attempt_no'] == 1
                                for job_id in self.ids[:2]))
            clock[0] = 1.0
            return await self.fixtures['qa'](job, context)
        with patch.object(runtime, '_qa_monotonic', side_effect=lambda: clock[0]):
            picked = await self.deliver({**self.fixtures, 'qa': qa}, window=0.2)
        self.assertEqual(set(picked), set(self.ids[:2]))
        seen = []
        async def wave(job, context):
            self.assertNotIn('qa_slot', job)
            seen.append(job['wave']['slot'])
            return await self.fixtures['qa'](job, context)
        picked = await run_delivery(self.jobs, self.ids[2], 'rsi.generate', 'worker',
                                   {**self.fixtures, 'qa': wave}, lambda *_: True,
                                   qa_refill_seconds=0)
        self.assertEqual(set(picked), set(self.ids[2:]))
        self.assertEqual(seen, [0, 1])

    async def test_cancellation_drains_original_tasks(self):
        started, cleaned = asyncio.Event(), []
        async def qa(job, context):
            if job['qa_slot'] == 1:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.append(job['qa_slot'])
        task = asyncio.create_task(self.deliver({**self.fixtures, 'qa': qa}))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(set(cleaned), {0, 1})
        self.assertTrue(all(self.jobs.get(job_id)['attempt_no'] == 0 for job_id in self.ids[2:]))

    async def test_busy_os_slot_lock_prevents_any_claim(self):
        from rsik.locking import WorkspaceLock
        with WorkspaceLock(self.root / 'rolling-qa-slots.lock', 'other-worker'):
            self.assertEqual(await self.deliver(), [])
        self.assertTrue(all(row['attempt_no'] == 0 for row in self.jobs.list(kind='qa')))

    def test_only_trusted_private_qa_worker_receives_safe_window(self):
        environment = {
            'RSI_ADAPTER_FACTORY': 'rsik.scheduling_local_f5:local_factory',
            'RSI_LOCAL_QA_ROLLING': '1', 'RSI_VISIBILITY_TIMEOUT': '1900',
            'RSI_SCHEDULER_TIMEOUT_SECONDS': '1100', 'RSI_SCHEDULER_DB': str(self.path),
        }
        fake_app = SimpleNamespace(send_job=lambda *_: None)
        fake_adapter = SimpleNamespace(local_factory=lambda: self.fixtures)
        with patch.dict(os.environ, environment), patch.dict('sys.modules', {
                'rsik.scheduling_app': fake_app}), patch(
                'rsik.scheduling_runtime.importlib.import_module', return_value=fake_adapter):
            for queue, updates, expected in (
                ('rsi.generate', {}, 740),
                ('rsi.grade', {}, None),
                ('rsi.generate', {'RSI_LOCAL_QA_ROLLING': '0'}, None),
                ('rsi.generate', {'RSI_VISIBILITY_TIMEOUT': '1160'}, None),
                ('rsi.generate', {'RSI_ADAPTER_FACTORY': 'rsik.other:local_factory'}, None),
            ):
                with self.subTest(queue=queue, updates=updates), patch.dict(os.environ, updates), patch.object(
                        runtime, 'run_delivery', new_callable=AsyncMock) as delivery:
                    execute_job(self.ids[0], queue, 'worker')
                    self.assertEqual(delivery.call_args.kwargs['qa_refill_seconds'], expected)

    async def test_exception_drains_sibling_before_releasing_slot_lock(self):
        slow_started, cleaned = asyncio.Event(), asyncio.Event()
        async def run_one(jobs, job, *args):
            if job['qa_slot'] == 0:
                await slow_started.wait()
                raise RuntimeError('publication failed')
            slow_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
        with patch.object(runtime, '_run_one', side_effect=run_one):
            with self.assertRaisesRegex(RuntimeError, 'publication failed'):
                await asyncio.wait_for(self.deliver(), 2)
        self.assertTrue(cleaned.is_set())
        from rsik.locking import WorkspaceLock
        with WorkspaceLock(self.root / 'rolling-qa-slots.lock', 'next-worker'):
            pass

    async def test_approval_change_blocks_refill(self):
        async def qa(job, context):
            os.environ['RSI_APPROVED_LOCAL_PLAN_SHA256'] = '0' * 64
            return await self.fixtures['qa'](job, context)
        picked = await self.deliver({**self.fixtures, 'qa': qa})
        self.assertEqual(set(picked), set(self.ids[:2]))
        self.assertTrue(all(self.jobs.get(job_id)['attempt_no'] == 0 for job_id in self.ids[2:]))
