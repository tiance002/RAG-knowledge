import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json
import time

from rsik.events import EventLog, digest
from rsik.scheduling_adapters import offline_fixture_factory
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import capacity_from_observation, run_delivery, submit_plan, publish_available, capacity, reconcile


def plan(case_names, experiment='test'):
    return {'mode':'OFFLINE','cases':[
        {'identity':{'experiment_id':experiment,'round_id':'R','candidate_id':'P',
                     'stage':'DEV20','qid':name,'repeat_id':'1'},
         'qa':{'answer':'answer for '+name,'sse':['fragment for '+name]},
         'judge':{'gold_sha256':'a'*64,'rubric_sha256':'b'*64,
                  'judge_prompt_sha256':'c'*64,'fixture_verdict':'COMPLETE_CORRECT'}}
        for name in case_names]}


def fault_factory():
    """Offline Redis integration fault injections. No provider endpoints exist."""
    fixtures = offline_fixture_factory()
    async def qa(job, context):
        if job['identity']['qid']=='qa-crash' and job['attempt_no']==1:
            os._exit(71)
        if job['identity']['qid']=='slow':
            await asyncio.sleep(2)
        if job['identity']['qid']=='provider-unknown':
            async def transport(_):
                os._exit(73)
            return await context.call_provider('uncertain',{'fixture':True},transport)
        return await fixtures['qa'](job,context)
    async def judge(job, context):
        result = await fixtures['judge'](job,context)
        if job['identity']['qid']=='judge-crash' and job['attempt_no']==1:
            os._exit(72)
        return result
    return {**fixtures,'qa':qa,'judge':judge}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)/'events.sqlite'
        self.jobs = Jobs(self.path)

    def _submit_live_stage(self, stage, names):
        frozen = plan(names, experiment='shared-experiment')
        frozen['mode'] = 'LOCAL_LIVE_F5'
        for case in frozen['cases']:
            case['identity']['stage'] = stage
        with patch.dict(os.environ, {'RSI_APPROVED_LOCAL_PLAN_SHA256': digest(frozen)}):
            ids = submit_plan(frozen, self.path)
        return frozen, ids

    def _pinned_environment(self, frozen):
        return patch.dict(os.environ, {
            'RSI_APPROVED_LOCAL_PLAN_SHA256': digest(frozen),
            'RSI_SCHEDULER_DB': str(self.path),
            'RSI_QA_CONCURRENCY': '2',
            'RSI_JUDGE_CONCURRENCY': '1',
            'RSI_JUDGE_PUBLISH_WINDOW': '1',
        })

    def test_pinned_reconcile_does_not_touch_neighboring_stages(self):
        _, (foreign_ready,) = self._submit_live_stage('OTHER_READY', ['ready'])
        _, (foreign_stale,) = self._submit_live_stage('OTHER_STALE', ['stale'])
        _, (foreign_terminal,) = self._submit_live_stage('OTHER_TERMINAL', ['terminal'])
        expired_jobs = Jobs(self.path, clock=lambda: time.time() - 300)
        expired_jobs.claim(foreign_stale, 'old-worker', lease_seconds=1)
        terminal = self.jobs.claim(foreign_terminal, 'finished-worker')
        self.jobs.fail(foreign_terminal, terminal['owner_token'], 'fixture failure')
        selected_plan, (selected,) = self._submit_live_stage('SELECTED', ['selected'])
        neighbors = {job_id: self.jobs.get(job_id) for job_id in
                     (foreign_ready, foreign_stale, foreign_terminal)}
        published = []
        with self._pinned_environment(selected_plan), patch(
                'rsik.scheduling_runtime.capacity', return_value=True):
            result = reconcile(lambda job_id, queue: published.append((job_id, queue)))
            again = publish_available(self.jobs, lambda *args: published.append(args), lambda *_: True)
        self.assertEqual(result['recovered'], 0)
        self.assertEqual(result['outbox']['published'], [selected])
        self.assertEqual(again['published'], [])
        self.assertEqual(published, [(selected, 'rsi.generate')])
        self.assertEqual({job_id: self.jobs.get(job_id) for job_id in neighbors}, neighbors)
        self.assertEqual(self.jobs.list(kind='control'), [])

    def test_pinned_delivery_excludes_other_stage_siblings_and_direct_deliveries(self):
        _, (foreign,) = self._submit_live_stage('OTHER', ['foreign'])
        selected_plan, selected = self._submit_live_stage('SELECTED', ['one', 'two'])
        fixtures = offline_fixture_factory()
        foreign_before = self.jobs.get(foreign)
        with self._pinned_environment(selected_plan):
            self.assertEqual(asyncio.run(run_delivery(
                self.jobs, foreign, 'rsi.generate', 'foreign-delivery', fixtures,
                lambda *_: True)), [])
            picked = asyncio.run(run_delivery(
                self.jobs, selected[0], 'rsi.generate', 'selected-delivery', fixtures,
                lambda *_: True))
        self.assertEqual(set(picked), set(selected))
        self.assertEqual(self.jobs.get(foreign), foreign_before)
        self.assertTrue(all(self.jobs.get(job_id)['status'] == 'DONE' for job_id in selected))
        self.assertEqual({row['payload']['qa_job_id'] for row in self.jobs.list(kind='judge')},
                         set(selected))

    def test_pinned_recovery_and_terminal_control_still_complete_selected_plan(self):
        _, (foreign,) = self._submit_live_stage('OTHER', ['foreign'])
        selected_plan, (selected,) = self._submit_live_stage('SELECTED', ['selected'])
        expired_jobs = Jobs(self.path, clock=lambda: time.time() - 300)
        expired_jobs.claim(selected, 'old-worker', lease_seconds=1)
        foreign_before = self.jobs.get(foreign)
        fixtures = offline_fixture_factory()
        published = []
        send = lambda job_id, queue: published.append((job_id, queue))
        with self._pinned_environment(selected_plan), patch(
                'rsik.scheduling_runtime.capacity', return_value=True):
            recovered = reconcile(send)
            self.assertEqual(recovered['recovered'], 1)
            self.assertEqual(recovered['outbox']['published'], [selected])
            asyncio.run(run_delivery(self.jobs, selected, 'rsi.generate', 'qa', fixtures,
                                     lambda *_: True, publish=send))
            judge, = self.jobs.list(kind='judge')
            self.assertEqual(published[-1], (judge['job_id'], 'rsi.grade'))
            asyncio.run(run_delivery(self.jobs, judge['job_id'], 'rsi.grade', 'judge', fixtures,
                                     lambda *_: True, publish=send))
            control, = self.jobs.list(kind='control')
            self.assertEqual(control['payload']['qa_ids'], [selected])
            self.assertEqual(published[-1], (control['job_id'], 'rsi.control'))
            self.assertEqual(asyncio.run(run_delivery(
                self.jobs, control['job_id'], 'rsi.control', 'control', fixtures,
                lambda *_: True)), [control['job_id']])
        self.assertEqual(self.jobs.get(foreign), foreign_before)
        self.assertEqual(self.jobs.get(selected)['attempt_no'], 2)
        self.assertTrue(all(self.jobs.get(job_id)['status'] == 'DONE'
                            for job_id in (selected, judge['job_id'], control['job_id'])))

    def test_unregistered_pin_fails_closed_without_mutating_registered_work(self):
        _, (ready,) = self._submit_live_stage('OTHER_READY', ['ready'])
        _, (stale,) = self._submit_live_stage('OTHER_STALE', ['stale'])
        Jobs(self.path, clock=lambda: time.time() - 300).claim(stale, 'old-worker', lease_seconds=1)
        unregistered = plan(['not-submitted'], experiment='absent')
        unregistered['mode'] = 'LOCAL_LIVE_F5'
        before = self.jobs.list()
        events_before = EventLog(self.path).read()
        published = []
        with self._pinned_environment(unregistered), patch(
                'rsik.scheduling_runtime.capacity', return_value=True):
            result = reconcile(lambda *args: published.append(args))
            self.assertEqual(publish_available(self.jobs, lambda *args: published.append(args),
                                              lambda *_: True)['published'], [])
            self.assertEqual(asyncio.run(run_delivery(
                self.jobs, ready, 'rsi.generate', 'worker', offline_fixture_factory(),
                lambda *_: True)), [])
        self.assertEqual(result['recovered'], 0)
        self.assertEqual(result['outbox']['published'], [])
        self.assertEqual(published, [])
        self.assertEqual(self.jobs.list(), before)
        self.assertEqual(EventLog(self.path).read(), events_before)

    def test_next_qa_slot_prefers_another_candidate(self):
        grouped = plan(['prompt-one', 'prompt-two', 'parameter-one'])
        grouped['cases'][2]['identity']['candidate_id'] = 'PARAMETER'
        first, same_arm, other_arm = submit_plan(grouped, self.path)
        picked = asyncio.run(run_delivery(self.jobs, first, 'rsi.generate', 'qa',
            offline_fixture_factory(), lambda *_: True))
        self.assertEqual(picked, [first, other_arm])
        self.assertEqual(self.jobs.get(same_arm)['status'], 'READY')

    def test_two_concurrent_cases_and_early_independent_judge(self):
        ids = submit_plan(plan(['one','two']),self.path)
        fixtures = offline_fixture_factory()
        async def run():
            started = asyncio.Event()
            unblock = asyncio.Event()
            first_done = asyncio.Event()
            async def qa(job, context):
                if job['job_id'] == ids[1]:
                    started.set()
                    await unblock.wait()
                else:
                    await started.wait()
                return await fixtures['qa'](job,context)
            task = asyncio.create_task(run_delivery(self.jobs,ids[0],'rsi.generate','qa',
                {**fixtures,'qa':qa},lambda *_:True))
            while not self.jobs.list(kind='judge'):
                await asyncio.sleep(.01)
            judge, = self.jobs.list(kind='judge')
            assert self.jobs.get(ids[1])['status']=='RUNNING'
            await run_delivery(self.jobs,judge['job_id'],'rsi.grade','judge',fixtures,lambda *_:True)
            first_done.set()
            unblock.set()
            await task
            for row in self.jobs.list(kind='judge',status='READY'):
                await run_delivery(self.jobs,row['job_id'],'rsi.grade','judge',fixtures,lambda *_:True)
            control, = self.jobs.list(kind='control')
            await run_delivery(self.jobs,control['job_id'],'rsi.control','control',fixtures,lambda *_:True)
            assert first_done.is_set() and self.jobs.get(control['job_id'])['result']['decision']=='INCONCLUSIVE'
        asyncio.run(asyncio.wait_for(run(),10))
        self.assertTrue(all(job['status']=='DONE' for job in self.jobs.list()))
        self.assertTrue(EventLog(self.path).read())

    def test_wrong_queue_pressure_and_second_scheduler(self):
        job,=submit_plan(plan(['one']),self.path)
        fixtures=offline_fixture_factory()
        self.assertEqual(asyncio.run(run_delivery(self.jobs,job,'rsi.grade','bad',fixtures,lambda *_:True)),[])
        self.assertEqual(asyncio.run(run_delivery(self.jobs,job,'rsi.generate','qa',fixtures,lambda *_:False)),[])
        self.assertEqual(self.jobs.get(job)['status'],'READY')
        with self.assertRaises((ValueError,RuntimeError)):
            self.jobs.claim_scheduler('test','LEGACY')
        modified = plan(['one','two'])
        with self.assertRaises(ValueError):
            submit_plan(modified,self.path)
        self.assertEqual(len(self.jobs.list()),1)

    def test_four_independent_judge_deliveries_and_resource_downgrade(self):
        qa_ids = submit_plan(plan([str(i) for i in range(5)]), self.path)
        fixtures = offline_fixture_factory()
        async def run():
            for qa_id in qa_ids:
                await run_delivery(self.jobs, qa_id, 'rsi.generate', 'qa', fixtures, lambda *_: True)
            judge_ids = [row['job_id'] for row in self.jobs.list(kind='judge')]
            entered = []
            release = asyncio.Event()
            async def judge(job, context):
                entered.append(job['job_id'])
                await release.wait()
                return await fixtures['judge'](job, context)
            tasks = [asyncio.create_task(run_delivery(self.jobs, job_id, 'rsi.grade', str(i),
                      {**fixtures, 'judge': judge}, lambda queue, slots: slots <= 4))
                     for i, job_id in enumerate(judge_ids)]
            while len(entered) < 4:
                await asyncio.sleep(.01)
            self.assertEqual(len(self.jobs.list(kind='judge', status='RUNNING')), 4)
            await asyncio.sleep(.02)
            self.assertEqual(len(entered), 4)
            release.set()
            await asyncio.gather(*tasks)
            self.assertEqual(len(self.jobs.list(kind='judge', status='READY')), 1)
            remaining = self.jobs.list(kind='judge', status='READY')[0]
            await run_delivery(self.jobs, remaining['job_id'], 'rsi.grade', 'last', fixtures,
                               lambda queue, slots: slots <= 1)
            self.assertEqual(len(self.jobs.list(kind='judge', status='DONE')), 5)
        asyncio.run(asyncio.wait_for(run(), 10))

    def test_judge_publish_window_defaults_one_and_scales_to_four(self):
        for number in range(6):
            self.jobs.enqueue('judge', {'qid': str(number)}, {})
        with patch.dict(os.environ, {}, clear=True):
            result = publish_available(self.jobs, lambda *_: None, lambda *_: True)
        self.assertEqual(len(result['published']), 1)
        with patch.dict(os.environ, {'RSI_JUDGE_CONCURRENCY': '4', 'RSI_JUDGE_PUBLISH_WINDOW': '4'}):
            result = publish_available(self.jobs, lambda *_: None, lambda *_: True)
        self.assertEqual(len(result['published']), 3)

    def test_judge_queue_resources_independent_and_fail_closed(self):
        frame = {'observed_unix_ns': time.time_ns(), 'available_memory_bytes': 8*1024**3,
                 'disk_total_bytes': 1000, 'disk_free_bytes': 800, 'projected_write_bytes': 0,
                 'database_slots': 2, 'provider_slots': 2, 'budget_slots': 2, 'judge_backlog': 8,
                 'queue_caps': {'rsi.generate': 2, 'rsi.grade': 4},
                 'queue_resources': {'rsi.grade': {'database_slots': 4, 'provider_slots': 4, 'budget_slots': 4}}}
        target = self.path.parent/'capacity.json'
        env = {'RSI_JUDGE_CONCURRENCY': '4', 'RSI_SCHEDULER_CAPACITY': str(target),
               'RSI_SCHEDULER_DB': str(self.path)}
        with patch.dict(os.environ, env), patch('rsik.scheduling_runtime.shutil.disk_usage',
                return_value=type('Disk', (), {'free': 800, 'total': 1000})()):
            target.write_text(json.dumps(frame))
            self.assertTrue(capacity('rsi.grade', 4))
            self.assertFalse(capacity('rsi.generate', 3))
            frame['queue_resources']['rsi.grade']['provider_slots'] = 1
            target.write_text(json.dumps(frame))
            self.assertFalse(capacity('rsi.grade', 2))
            frame['queue_resources']['rsi.grade']['provider_slots'] = '4'
            target.write_text(json.dumps(frame))
            self.assertFalse(capacity('rsi.grade', 1))

    def test_capacity_protects_memory_disk_and_unknown(self):
        data = {'observed_unix_ns':100,'available_memory_bytes':1024**3,
                'disk_total_bytes':1000,'disk_free_bytes':220,'projected_write_bytes':20,
                'database_slots':4,'provider_slots':3,'budget_slots':2,'judge_backlog':0}
        self.assertEqual(capacity_from_observation(data,now_ns=101),2)
        for change in ({'available_memory_bytes':1024**3-1},{'disk_free_bytes':219},
                       {'provider_slots':None},{'judge_backlog':120}):
            self.assertEqual(capacity_from_observation({**data,**change},now_ns=101),0)
        self.assertEqual(capacity_from_observation(data,now_ns=31_000_000_100),0)


if __name__=='__main__':
    unittest.main()
