"""Select an actual admitted Prompt or Parameter parent from the native event chain."""

import argparse
import json
from math import fsum
from pathlib import Path
import re

from rsik.events import EventLog, digest
from rsik.f5_direction_policy import GateRecord, UserFeedback, ValidatedObservation, select_schedule
from rsik.f5_pair_gate import adjudicate_pairs
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.rsi_candidates import get, record


EVENT_TYPE = 'F5_EXPANDED_PARENT_QUALIFIED'
ASSESSMENT_SCHEMA = 'F5_NATIVE_FINAL_PARENT_ASSESSMENT_V1'
PARENT_SCHEMA = 'F5_NATIVE_QUALIFIED_DESCENDANT_PARENT_V1'
DIRECTIONS = ('PROMPT', 'PARAMETER')
NATIVE_ARMS = {'PROMPT': {'PROMPT'}, 'PARAMETER': {'TOP_K', 'PARAMETER'}}
GRADES = {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'}


def validate_assessment(assessment, candidate):
    if (assessment['schema'] != ASSESSMENT_SCHEMA or assessment['evidence_mode'] != 'LIVE_METERED'
            or assessment['stage_settled'] is not True or assessment['source_manifest_sha256'] != SOURCE_SHA
            or assessment['retrieval_deadline_seconds'] != 50 or assessment['router'] != 'DYNAMIC/RISK_E/0.45'
            or assessment['candidate_id'] != candidate['candidate_id']
            or assessment['direct_parent_id'] != candidate['parent_id']
            or assessment['direction'] not in DIRECTIONS
            or candidate['arm'] not in NATIVE_ARMS[assessment['direction']]):
        raise ValueError('Parent record does not describe the current native comparison')
    rows, qids = assessment['rows'], assessment['panel_qids']
    if [row['qid'] for row in rows] != qids:
        raise ValueError('Final assessment must cover the exact frozen panel in order')
    direction = assessment['direction']
    objective = initial_objectives()[direction]
    if direction == 'PROMPT':
        objective['minimum_effect'] = 1 / 60
    if (assessment['objective'] != objective
            or re.fullmatch('[0-9a-f]{64}', assessment['judge_profile_sha256']) is None):
        raise ValueError('Final comparison must retain the declared objective and Judge profile')
    gate = adjudicate_pairs(phase=200, rows=rows, objective=objective, final_panel_size=len(qids))
    if gate != assessment['gate'] or gate['decision'] != 'ADMITTED':
        raise ValueError('Existing final paired gate did not admit this parent')
    paired = [row for row in rows if row['parent_grade'] in GRADES and row['candidate_grade'] in GRADES]
    cohort = digest({'panel_qids': qids, 'paired_qids': [row['qid'] for row in paired],
                     'base_configuration_fingerprint': candidate['base_configuration_fingerprint'],
                     'source_manifest_sha256': SOURCE_SHA, 'judge_profile_sha256': assessment['judge_profile_sha256']})
    times = [row['candidate_metrics'].get('end_to_end_seconds') for row in paired]
    metrics = {'quality_score': sum(row['candidate_grade'] == 'COMPLETE_CORRECT' for row in paired) / len(paired),
               'latency_ms': 1000 * fsum(times) / len(times) if all(t is not None for t in times) else None}
    return gate, cohort, metrics


def archive_verified_assessment(root, assessment, candidate):
    """Archive the native assessor's trusted rows, keeping the existing EventLog trust boundary.

    Callers must first authenticate the approved final panel, native answer and
    Judge receipts. This function recalculates the gate and has no public CLI.
    """
    gate, cohort, _ = validate_assessment(assessment, candidate)
    registry = root / 'registry'
    candidate_sha = digest(candidate)
    assessment_sha = digest(assessment)
    payload = {'schema': ASSESSMENT_SCHEMA, 'candidate_sha256': candidate_sha,
               'assessment_sha256': assessment_sha}
    ledger = EventLog(root / 'events.sqlite')
    records, _, _ = admitted_evidence(root, ledger.read())
    entry = GateRecord(candidate['candidate_id'], candidate['parent_id'], assessment['direction'],
                       'ADMITTED', 'LIVE_METERED', gate['valid_pairs'], assessment_sha, gate['expected_pairs'])
    already = next((old for old in records if old.candidate_id == entry.candidate_id), None)
    if already is None:
        select_schedule(BASELINE_ID, [*records, entry], (), frozen_cohort_id=cohort)
    elif already != entry:
        raise ValueError('Candidate already has a different final admission')
    record(registry, candidate)
    record(registry, assessment)
    key = record(registry, payload)
    ledger.append(f'f5:expanded-parent:{key}', EVENT_TYPE, payload,
                  evidence_hashes=(candidate_sha, assessment_sha))
    return key


def admitted_evidence(root, events):
    records, observations, sources = [], [], {}
    registry = root / 'registry'
    for event in events:
        payload = event['payload']
        if event['event_type'] != EVENT_TYPE or payload.get('schema') != ASSESSMENT_SCHEMA:
            continue
        candidate_sha, assessment_sha = payload['candidate_sha256'], payload['assessment_sha256']
        if event['actor'] != 'workflow' or event['evidence_hashes'] != [candidate_sha, assessment_sha]:
            raise ValueError('Final admission lacks the native evidence binding')
        candidate = json.loads(get(registry, candidate_sha))
        assessment = json.loads(get(registry, assessment_sha))
        gate, cohort, metrics = validate_assessment(assessment, candidate)
        candidate_id = candidate['candidate_id']
        records.append(GateRecord(candidate_id, candidate['parent_id'], assessment['direction'], 'ADMITTED',
                                  'LIVE_METERED', gate['valid_pairs'], assessment_sha, gate['expected_pairs']))
        observations.append(ValidatedObservation(candidate_id, cohort, assessment_sha, **metrics))
        sources[candidate_id] = (candidate, candidate_sha, assessment_sha, gate, metrics)
    return records, observations, sources


def replay(root, cohort, direction, priority, events):
    records, observations, sources = admitted_evidence(root, events)
    policy = select_schedule(BASELINE_ID, records, observations, frozen_cohort_id=cohort,
                             feedback=UserFeedback(priority), active_scope=DIRECTIONS,
                             descendant_direction=direction)
    parent = sources.get(policy.selected_parent_id)
    selection = {'schema': 'F5_NATIVE_DESCENDANT_SELECTION_V1', 'frozen_cohort_id': cohort,
                 'direction': direction, 'feedback_priority': priority,
                 'selected_candidate_id': policy.selected_parent_id if parent else None,
                 'ranked_parent_ids': list(policy.ranked_parent_ids),
                 'event_count': len(events), 'event_head': events[-1]['event_hash'] if events else None}
    if parent is None:
        return selection, None
    candidate, candidate_sha, assessment_sha, gate, metrics = parent
    return selection, {'schema': PARENT_SCHEMA, 'candidate_id': candidate['candidate_id'], 'direction': direction,
                       'candidate': candidate, 'candidate_sha256': candidate_sha,
                       'selection_sha256': digest(selection), 'assessment_sha256': assessment_sha,
                       'frozen_cohort_id': cohort, 'feedback_priority': priority,
                       'assessment_result': gate, 'aggregate_metrics': metrics}


def load_verified_active_parent(path, pin):
    """Revalidate the frozen event-chain prefix selected for this parent."""
    path = Path(path).resolve(strict=True)
    if path.name != 'parent.json' or path.parents[1].name != 'stage1-prompt-parameter-next' or file_hash(path) != pin:
        raise ValueError('Parent artifact is outside the exact native selector output or changed')
    root = path.parents[2]
    selection = json.loads(path.with_name('selection.json').read_bytes())
    events = EventLog(root / 'events.sqlite').read()
    count = selection['event_count']
    if type(count) is not int or not 0 <= count <= len(events):
        raise ValueError('Selection event-chain prefix is unavailable')
    actual, parent = replay(root, selection['frozen_cohort_id'], selection['direction'],
                            selection['feedback_priority'], events[:count])
    if parent is None or selection != actual or json.loads(path.read_bytes()) != parent:
        raise ValueError('Parent no longer matches the admitted evidence and feedback selection')
    return parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--cohort', required=True)
    parser.add_argument('--direction', choices=DIRECTIONS, required=True)
    parser.add_argument('--priority', choices=('QUALITY', 'LATENCY'), required=True)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    output = args.output.resolve()
    if output.parent != root / 'stage1-prompt-parameter-next':
        raise ValueError('Use a fresh native follow-up output directory')
    selection, parent = replay(root, args.cohort, args.direction, args.priority, EventLog(root/'events.sqlite').read())
    output.mkdir(exist_ok=False)
    write(output / 'selection.json', selection)
    if parent is not None:
        write(output / 'parent.json', parent)
    print(json.dumps({'selected_parent': selection['selected_candidate_id'], 'model_calls': 0}))


if __name__ == '__main__':
    main()
