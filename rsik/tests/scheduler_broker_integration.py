"""Opt-in real Redis/Celery acceptance using only local offline task adapters."""
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import submit_plan
from rsik.tests.test_scheduling_runtime import plan


def run(output, redis_binary):
    output.mkdir(exist_ok=False,parents=True)
    with TemporaryDirectory(prefix='rsik-scheduler-') as scratch:
        home = Path(scratch)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        env = {
            'RSI_BROKER_URL':f'redis://127.0.0.1:{port}/5','RSI_BROKER_NAMESPACE_VERIFIED':'1',
            'RSI_BROKER_KEY_PREFIX':'rsi.acceptance:', 'RSI_SCHEDULER_DB':str(home/'events.sqlite'),
            'RSI_ADAPTER_FACTORY':'rsik.tests.test_scheduling_runtime:fault_factory',
            'RSI_SCHEDULER_CAPACITY':str(home/'capacity.json'),'RSI_SCHEDULER_LEASE_SECONDS':'3',
            'RSI_RECONCILE_SECONDS':'1','RSI_QA_CONCURRENCY':'2',
        }
        os.environ.update(env)
        import redis
        from rsik.scheduling_app import send_job
        client = redis.Redis.from_url(env['RSI_BROKER_URL'],socket_connect_timeout=1,socket_timeout=1)
        processes = []
        logs = []
        samples = {}

        def child(name, args, extra=None):
            log = (output/f'{name}.log').open('x')
            logs.append(log)
            process = subprocess.Popen(args,stdout=log,stderr=subprocess.STDOUT,
                                       env=dict(os.environ,**(extra or {})))
            processes.append(process)
            return process

        def worker(label, queue, count=2):
            return child(label,[sys.executable,'-B','-m','celery','-A','rsik.scheduling_app:app',
                'worker','--pool=solo','--concurrency=1','-Q',queue,'--hostname',label+'@%h',
                '--without-gossip','--without-mingle','--without-heartbeat','--loglevel=INFO'],
                {'RSI_QA_CONCURRENCY':str(count)})

        def observe(safe=True):
            disk = shutil.disk_usage(home)
            data = {'observed_unix_ns':time.time_ns(),
                'available_memory_bytes':8*1024**3 if safe else 1024**3-1,
                'disk_total_bytes':disk.total,'disk_free_bytes':disk.free,'projected_write_bytes':1024**2,
                'database_slots':4,'provider_slots':4,'budget_slots':4,'judge_backlog':0}
            fresh = home/'capacity.tmp'
            fresh.write_text(json.dumps(data))
            fresh.replace(home/'capacity.json')
            for proc in processes:
                if proc.poll() is not None:
                    continue
                try:
                    memory = Path(f'/proc/{proc.pid}/smaps_rollup').read_text()
                    pss = next(int(row.split()[1]) for row in memory.splitlines() if row.startswith('Pss:'))
                    samples[proc.pid] = max(pss,samples.get(proc.pid,0))
                except (OSError,StopIteration):
                    pass

        def wait(predicate, *, safe=True, seconds=40):
            stop = time.monotonic()+seconds
            while time.monotonic()<stop:
                observe(safe)
                try:
                    if predicate():
                        return
                except redis.ConnectionError:
                    pass
                time.sleep(.15)
            raise AssertionError('Acceptance condition timed out')

        def close(proc):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

        try:
            redis_proc = child('redis',[redis_binary,'--bind','127.0.0.1','--port',str(port),
                '--save','','--appendonly','no','--dir',scratch])
            wait(client.ping)
            control = worker('control','rsi.control')
            qa = worker('qa','rsi.generate')
            judge = worker('judge','rsi.grade')
            beat = child('beat',[sys.executable,'-B','-m','celery','-A','rsik.scheduling_app:app',
                'beat','--schedule',str(home/'beat'),'--loglevel=INFO'])
            wait(lambda:all('ready.' in (output/f'{name}.log').read_text()
                            for name in ('qa','judge','control')))
            for foreign in ('document.parse','document.index'):
                client.rpush('rsi.acceptance:'+foreign,'foreign-queue-sentinel')
            database = Jobs(home/'events.sqlite')
            def terminal(experiment):
                rows = database.list(experiment)
                return bool(rows) and any(row['kind']=='control' for row in rows) and all(
                    row['status'] in ('DONE','UNKNOWN','FAILED') for row in rows)

            ids = submit_plan(plan(['fast','slow'],'parallel'),home/'events.sqlite')
            for _ in range(6):
                send_job(ids[0],'rsi.generate')
            def early():
                rows = database.list('parallel')
                return (database.get(ids[1])['status']=='RUNNING' and
                        any(row['kind']=='judge' and row['status']=='DONE'
                            and row['identity']['qid']=='fast' for row in rows))
            wait(early)
            wait(lambda:terminal('parallel'))
            assert all(row['attempt_no']==1 and row['status']=='DONE' for row in database.list('parallel'))

            qa_job,=submit_plan(plan(['qa-crash'],'recover-qa'),home/'events.sqlite')
            wait(lambda:qa.poll()==71)
            qa = worker('qa-restarted','rsi.generate')
            wait(lambda:terminal('recover-qa'))
            assert database.get(qa_job)['attempt_no']==2 and database.get(qa_job)['status']=='DONE'

            submit_plan(plan(['judge-crash'],'recover-judge'),home/'events.sqlite')
            wait(lambda:judge.poll()==72)
            judge = worker('judge-restarted','rsi.grade')
            wait(lambda:terminal('recover-judge'))
            recovered,=database.list('recover-judge',kind='judge')
            assert recovered['attempt_no']==2 and recovered['status']=='DONE'

            job,=submit_plan(plan(['provider-unknown'],'unknown'),home/'events.sqlite')
            wait(lambda:qa.poll()==73)
            qa = worker('qa-after-unknown','rsi.generate')
            wait(lambda:terminal('unknown'))
            send_job(job,'rsi.generate')
            assert database.get(job)['status']=='UNKNOWN' and database.get(job)['attempt_no']==1

            observe(False)
            paused,=submit_plan(plan(['pause'],'pressure'),home/'events.sqlite')
            send_job(paused,'rsi.generate')
            start=time.monotonic()
            wait(lambda:time.monotonic()-start>=2,safe=False)
            assert database.get(paused)['status']=='READY' and database.get(paused)['attempt_no']==0
            wait(lambda:terminal('pressure'))

            foreign_depth={key:client.llen('rsi.acceptance:'+key) for key in ('document.parse','document.index')}
            assert all(count==1 for count in foreign_depth.values())
            usage=database.usage_summary()
            assert usage['unknown_request_count']==1
            report={'status':'PASS','real_redis':True,'offline_provider':True,'external_model_calls':0,
                'duplicate_deliveries':6,'judge_completed_before_slow_qa':True,
                'qa_restart_attempts':2,'judge_restart_attempts':2,'unknown_attempts':1,
                'capacity_pause_retained_ready':True,'foreign_queue_depth':foreign_depth,
                'process_peak_pss_kib':{name:samples.get(proc.pid) for name,proc in
                      [('redis',redis_proc),('qa',qa),('judge',judge),('control',control),('beat',beat)]},
                'jobs':dict(Counter(row['status'] for row in database.list()))}
            (output/'receipt.json').write_text(json.dumps(report,sort_keys=True,indent=2))
            print(json.dumps(report,sort_keys=True))
        finally:
            for process in reversed(processes):
                close(process)
            for log in logs:
                log.close()


if __name__ == '__main__':
    if sys.platform!='linux' or len(sys.argv)!=2:
        raise SystemExit('Usage: Linux RSI_TEST_REDIS_BINARY=/path/to/redis-server python -m ... OUTPUT')
    run(Path(sys.argv[1]),os.environ['RSI_TEST_REDIS_BINARY'])
