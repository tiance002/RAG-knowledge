"""Prepare the one authorized optimized BASELINE DEV20; never launch providers."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from rsik.events import digest

SOURCE_SHA = "6bfe94bbf8c0c61ffc20b8edea3f4f80066c1335e1600b2a9da450cc28127e98"
EXPERIMENT = "f5-local-latency-dev20-r1"


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


def prepare(root):
    if root != Path("D:/RSI-local/runs/dev60-native-r1").resolve(strict=True):
        raise ValueError("Only the native cumulative run is authorized")
    config = json.loads((root/"local-config.json").read_bytes())
    if digest(config) != (root/"local-config.sha256").read_text():
        raise ValueError("Native configuration changed")
    source = root.parent/"dev100-latency-diagnostic/candidate-source.json"
    if file_hash(source) != SOURCE_SHA:
        raise ValueError("Exact authorized latency candidate source changed")
    first20 = Path("D:/RSI-local/frozen/f5-dev20-20261121-r1/selected-runtime-questions.json")
    rows = json.loads(first20.read_bytes())
    qids = [row["item_id"] for row in rows]
    if len(qids) != 20 or len(set(qids)) != 20:
        raise ValueError("Exact frozen DEV20 required")
    scripts = Path(os.environ.get("RSI_F5_HOST_TOOLS",
        str(Path(__file__).resolve().parent / "rsi_host_tools"))).resolve(strict=True)
    sys.path.insert(1, str(scripts))
    from f5_judge_inputs import RUBRIC
    from f5_nested_panel_inputs import load_nested_panels
    nested = load_nested_panels(Path(config["panel_manifest"]), expected_manifest_sha256=config["panel_sha256"],
        archive_csv=Path(config["source_csv"]), expected_source_sha256=config["source_sha256"],
        dev20_selection_path=Path(config["dev20_selection"]), expected_dev20_sha256=config["dev20_sha256"])
    by_id = {case.case.item_id: case for case in nested.cases}
    if {case.case.item_id for case in nested.cases if case.ordinal <= 20} != set(qids):
        raise ValueError("Frozen nested DEV20 and runtime first20 differ")
    directory = root/"latency-dev20"
    directory.mkdir(exist_ok=False)
    scope = {"schema": "F5_LOCAL_LATENCY_DEV20_V1", "experiment_id": EXPERIMENT,
             "qids": qids, "first20_sha256": file_hash(first20),
             "candidate_source_sha256": SOURCE_SHA, "retrieval_deadline_seconds": 50,
             "comparison_profile": "DYNAMIC/RISK_E/0.45", "arm": "BASELINE"}
    write(directory/"scope.json", scope)
    scope_pin = file_hash(directory/"scope.json")
    cases = []
    for ordinal, qid in enumerate(qids, 1):
        gold = by_id[qid]
        if gold.ordinal != ordinal:
            raise ValueError("Frozen first20 order differs from Judge panel")
        cases.append({"identity": {"experiment_id": EXPERIMENT, "round_id": "r1",
            "candidate_id": "BASELINE", "stage": "dev20-latency", "qid": qid, "repeat_id": "1"},
            "qa": {"arm": "BASELINE", "ordinal": ordinal, "latency_dev20_scope_sha256": scope_pin},
            "judge": {"gold_sha256": sha256(gold.case.gold.encode()).hexdigest(),
                "rubric_sha256": sha256(RUBRIC.encode()).hexdigest(),
                "judge_prompt_sha256": file_hash(scripts/"f5_judge_runner.py")}})
    plan = {"mode": "LOCAL_LIVE_F5", "cases": cases}
    write(directory/"plan.json", plan)
    (directory/"plan.sha256").write_text(digest(plan), encoding="ascii")
    print(json.dumps({"status": "PREPARED_NO_SEND", "qa": 20, "max_initial_grades": 20,
                      "plan_path": str(directory/"plan.json"), "plan_sha256": digest(plan)}))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]).resolve(strict=True))
