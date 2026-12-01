"""Stop intake, wait for the local F5 workers to settle, then stop the supervisor."""
import json
import os
from pathlib import Path
import re
import signal
import socket
import sys
import time

from rsik.scheduling_app import create_app
from rsik.scheduling_jobs import Jobs


run=Path(sys.argv[1])
pid=int((run/"native-supervisor.lock").read_text())
process=Path(f"/proc/{pid}")
command=process.joinpath("cmdline").read_bytes()
if b"run_rsi_local_dev60.py" not in command or str(run).encode() not in command:
    raise RuntimeError("Supervisor process identity no longer matches")
targets={"rsi.generate": [], "rsi.grade": []}
for child in process.joinpath("task",str(pid),"children").read_text().split():
    try:
        arguments=Path(f"/proc/{child}/cmdline").read_bytes().decode().split("\0")
    except FileNotFoundError:
        continue
    if "scripts/run_rsi_scheduler.py" not in arguments or "worker" not in arguments:
        continue
    queue=arguments[arguments.index("--queue")+1]
    if queue in targets:
        hostname=arguments[arguments.index("--hostname")+1]
        targets[queue].append(hostname.replace("%h",socket.gethostname()))
if len(targets["rsi.generate"])!=1 or not 1<=len(targets["rsi.grade"])<=4:
    raise RuntimeError("Active supervisor QA/Judge workers could not be identified")
qa_log=(run/"qa.log").read_text(encoding="utf-8",errors="replace")
port=re.findall(r"Connected to redis://.*?127\.0\.0\.1:(\d+)/5",qa_log)[-1]
app=create_app({"RSI_BROKER_URL":f"redis://127.0.0.1:{port}/5",
    "RSI_BROKER_NAMESPACE_VERIFIED":"1","RSI_BROKER_KEY_PREFIX":"rsi.localdev60:"})
for queue,actors in targets.items():
    acknowledgement=app.control.cancel_consumer(queue,destination=actors,reply=True,timeout=250)
    for actor in actors:
        if not any(actor in row and "ok" in row[actor] for row in acknowledgement):
            raise RuntimeError(f"Failed to stop intake of {actor}; do not interrupt worker")
        print(json.dumps({"draining":actor}),flush=True)
jobs=Jobs(run/"events.sqlite")
while any(row["kind"] in {"qa","judge"} for row in jobs.list(status="RUNNING",include_results=False)):
    time.sleep(2)
if process.joinpath("cmdline").read_bytes()!=command:
    raise RuntimeError("Supervisor process identity no longer matches")
os.kill(pid,signal.SIGINT)
print(json.dumps({"status":"DRAINED","workers_interrupted":0}),flush=True)
