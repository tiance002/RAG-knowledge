"""Run isolated native rsik scheduling; never consumes document queues."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Absolute scheduler SQLite path; or RSI_SCHEDULER_DB")
    parser.add_argument("--adapter-factory", help="Trusted deployment module:factory")
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker")
    worker.add_argument("--queue", choices=("rsi.generate", "rsi.grade", "rsi.control"), required=True)
    worker.add_argument("--hostname", default=None)
    worker.add_argument("--loglevel", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default="INFO")
    beat = commands.add_parser("beat")
    beat.add_argument("--schedule", required=True, help="Dedicated local Beat schedule file")
    commands.add_parser("reconcile")
    commands.add_parser("check")
    submit = commands.add_parser("submit")
    submit.add_argument("--plan", required=True, help="Prepared plan JSON; submission does not authorize model calls")
    args = parser.parse_args(argv)

    db = args.db or os.environ.get("RSI_SCHEDULER_DB", "")
    if not db or not Path(db).is_absolute():
        parser.error("--db or RSI_SCHEDULER_DB must be an absolute SQLite path")
    os.environ["RSI_SCHEDULER_DB"] = str(Path(db).resolve())
    if args.adapter_factory:
        os.environ["RSI_ADAPTER_FACTORY"] = args.adapter_factory

    from rsik.scheduling_app import get_app, send_job
    app = get_app()
    if args.command == "check":
        print(json.dumps({"status": "configuration_valid", "database": str(Path(db).resolve()),
                          "queues": list(app.amqp.queues), "broker_contacted": False}))
        return 0
    if args.command == "worker":
        worker_args = ["worker", "--pool=solo", "--concurrency=1", "--prefetch-multiplier=1",
                       "--queues=" + args.queue, "--loglevel=" + args.loglevel]
        if args.hostname:
            worker_args.append("--hostname=" + args.hostname)
        app.worker_main(worker_args)
    elif args.command == "beat":
        if not Path(args.schedule).is_absolute():
            parser.error("Beat --schedule must be an absolute dedicated file path")
        app.start(["beat", "--schedule=" + str(Path(args.schedule).resolve()), "--loglevel=INFO"])
    else:
        from rsik import scheduling_runtime
        if args.command == "submit":
            plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
            result = scheduling_runtime.submit_plan(plan, str(Path(db).resolve()))
        else:
            result = scheduling_runtime.reconcile(send_job)
        print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
