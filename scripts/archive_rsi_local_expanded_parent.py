"""Record an admitted DEV160 candidate in the existing content store and EventLog."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from rsik.events import EventLog
from scripts.rsi_candidates import get, put, record


CANDIDATE = "F5-PROMPT-9f348388b741"
CANDIDATE_PIN = "b7893c7ba1eb835797e16b1fe98efda3f2fa5a6e642fbc645b0b9ff39a8de521"


def admit(root):
    stage = root/"expansion-160"
    comparison = stage/"report/comparison.json"
    evidence = comparison.read_bytes()
    result = json.loads(evidence)
    if (not result.get("stage_settled") or not result.get("parent_eligible")
            or result["gate"]["decision"] != "ADMITTED" or result["gate"]["valid_pairs"] < 152
            or result["gate"]["expected_pairs"] != 160):
        return None
    scope = stage/"scope.json"
    approved = json.loads(scope.read_bytes())
    previous = root/"expansion-100/report/comparison.json"
    assert approved["candidate_id"] == CANDIDATE
    assert sha256(previous.read_bytes()).hexdigest() == approved["prior_report_sha256"]
    assert json.loads(previous.read_bytes())["screen_passed"] is True
    artifact = Path("var/rsi-first-stage/f5/f5-uplift-proposer-revalidated-r1/prompt-candidate.json")
    raw = artifact.read_bytes()
    if sha256(raw).hexdigest() != CANDIDATE_PIN:
        raise ValueError("Candidate artifact changed after evaluation")
    ledger = EventLog(root/"events.sqlite")
    registry = root/"registry"
    origin = json.loads(raw)
    obj = {"schema":"F5_LOCAL_PARENT_CANDIDATE_V1","candidate_id":CANDIDATE,
           "direct_parent_id":origin["parent_id"],"candidate_sha256":put(registry,raw),
           "comparison_sha256":put(registry,evidence),"scope_sha256":put(registry,scope.read_bytes()),
           "previous_comparison_sha256":put(registry,previous.read_bytes()),
           "valid_pairs":result["gate"]["valid_pairs"],"panel_size":160,
           "scope":"DEVELOPMENT_PARENT_SELECTION","independent_holdout":False}
    key = record(registry,obj)
    assert json.loads(get(registry,key))==obj
    ledger.append(f"f5:expanded-parent:{key}","F5_EXPANDED_PARENT_QUALIFIED",
                  {"archive_id":key,**obj},evidence_hashes=(obj["comparison_sha256"],CANDIDATE_PIN))
    (stage/"report/parent-candidate.json").write_text(json.dumps({"archive_id":key,**obj},indent=2),encoding="utf-8")
    return key


if __name__=="__main__":
    print(json.dumps({"archive_id":admit(Path(sys.argv[1]).resolve()),"new_model_calls":0}))
