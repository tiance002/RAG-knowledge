"""Bind the current measured F5 baseline and aggregate proposal facts offline."""

from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from rsik.events import digest
from rsik.f5_direction_policy import UserFeedback, select_schedule
from rsik.scheduling_jobs import Jobs
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash, write


BASELINE_ID = 'F5-LOCAL-E50-LATENCY-BASELINE-R1'
FOLLOWUP_EXPERIMENT = 'f5-local-followup-baseline-r1'
SIBLINGS_EXPERIMENT = 'f5-local-followup-siblings-r1'
PARAMETER_ARTIFACTS = {
    'top_k': ('top-k-candidate.json', 'TOP_K'),
    'fusion_weights': ('fusion-weights-candidate.json', 'PARAMETER'),
}


def sibling_parameter_artifact(receipt):
    try:
        return PARAMETER_ARTIFACTS[receipt.get('parameter_seam', 'top_k')]
    except (KeyError, TypeError):
        raise ValueError('Unsupported prepared sibling parameter seam') from None


def initial_objectives():
    protections = {'protected_metrics': {'core_correct': {'direction': 'maximize', 'maximum_regression': 0}},
                   'accept_quality_tradeoff': False, 'maximum_grade_regression_rate': .1, 'critical_strata': []}
    return {'PROMPT': {**protections, 'metric': 'complete_correct', 'direction': 'maximize'},
            'PARAMETER': {**protections, 'metric': 'end_to_end_seconds', 'direction': 'minimize', 'minimum_effect': 1}}


def prepare(root):
    readiness_path = root / 'stage1-prompt-parameter-next/readiness-r2.json'
    readiness = json.loads(readiness_path.read_bytes())
    stage = root / 'latency-dev20'
    recovery_path = stage / 'judge-recovery-overlay.json'
    if file_hash(recovery_path) != readiness['judge_recovery_sha256']:
        raise ValueError('Judge recovery does not match the frozen readiness scope')
    recovery = json.loads(recovery_path.read_bytes())
    report_path = Path(recovery['original_report'])
    if file_hash(report_path) != recovery['original_report_sha256']:
        raise ValueError('Original baseline report changed')
    report = json.loads(report_path.read_bytes())
    if not report['stage_settled'] or report['experiment_id'] != 'f5-local-latency-dev20-r1':
        raise ValueError('A settled native E50 baseline is required')

    source_path = root.parent / 'dev100-latency-diagnostic/candidate-source.json'
    if file_hash(source_path) != SOURCE_SHA:
        raise ValueError('Optimized E50 source manifest changed')
    source_manifest = json.loads(source_path.read_bytes())
    cases = report['live']['cases']
    if len(cases) != 20 or {item['qid'] for item in cases} != set(report['panel_qids']):
        raise ValueError('Expected 20 distinct baseline questions')
    fingerprints, routes = set(), Counter()
    repeated_cases = repeats = repeated_chars = repeated_location = 0
    for case in cases:
        raw = Path(case['qa_source']).read_bytes()
        if sha256(raw).hexdigest() != case['qa_receipt_sha256']:
            raise ValueError('Baseline QA receipt changed')
        record = json.loads(raw)
        if (record['case_id'] != case['qid'] or record['arm_id'] != 'BASELINE'
                or record['status'] != 'RETURNED' or record['validation_errors']
                or record['source']['source_manifest_sha256'] != SOURCE_SHA
                or record['effective_retrieval_deadline_seconds'] != 50
                or record['effective_options']['top_k'] != 50):
            raise ValueError('QA receipt falls outside the measured E50 baseline')
        fingerprints.add(record['configuration_fingerprint'])
        routes[record['observations']['routes'][-1]['model']] += 1
        citations = [event['data']['citations'] for event in record['events']
                     if event['event'] == 'rag_result'][-1]
        bodies, locations = set(), set()
        before = repeats
        for citation in citations:
            body = citation['content']
            location = (citation.get('fileId'), citation.get('location'), body)
            if body in bodies:
                repeats += 1
                repeated_chars += len(body)
            if location in locations:
                repeated_location += 1
            bodies.add(body)
            locations.add(location)
        repeated_cases += repeats > before
    if len(fingerprints) != 1:
        raise ValueError('Baseline configuration is not uniform')
    fingerprint, = fingerprints
    sums = report['live']['summary']
    qrel = {
        target: {'recall': observed['recall'], 'precision': observed['precision'],
                 'reciprocal_rank': observed['rr']}
        for target, source in (('search_returned', 'search'), ('delivered_citations', 'delivered'))
        for observed in (sums['qrel_macro_mean'][source],)
    }
    output = readiness_path.parent / 'proposer-input-v1'
    output.mkdir(exist_ok=False)
    context = {'schema_version': 1, 'parent_id': BASELINE_ID,
               'configuration_fingerprint': fingerprint, 'top_k': 50,
               'source_manifest': source_manifest, 'source_manifest_sha256': digest(source_manifest),
               'feedback': {'concise_answers': True, 'direct_answers': True,
                            'avoid_repeated_citations': True, 'preserve_supported_coverage': True}}
    audit = {'parent_id': BASELINE_ID, 'configuration_fingerprint': fingerprint,
             'route_rule': 'DYNAMIC / RISK_E / 0.45', 'real_cases': len(cases),
             'all_dispatches': len(cases), 'answer_routes': dict(routes),
             'elapsed_seconds_mean_all': sums['end_to_end_seconds']['mean'],
             'elapsed_seconds_mean_except_longest': sums['end_to_end_seconds']['mean_drop_single_longest'],
             'qrel_covered_cases': sums['qrel_case_count'],
             'qrel_unknown_case_count': len(cases) - sums['qrel_case_count'],
             'qrel_metrics': qrel,
             'repeated_citation_bodies': {'cases_with_repeat': repeated_cases, 'repeat_count': repeats,
                                          'body_chars': repeated_chars,
                                          'same_location_and_body_repeat_count': repeated_location}}
    write(output / 'baseline-context.json', context)
    write(output / 'aggregate-audit.json', audit)
    write(output / 'provenance.json', {
        'baseline_report_sha256': file_hash(report_path), 'recovery_sha256': file_hash(recovery_path),
        'readiness_sha256': file_hash(readiness_path), 'source_manifest_file_sha256': file_hash(source_path),
        'baseline_context_sha256': file_hash(output / 'baseline-context.json'),
        'aggregate_audit_sha256': file_hash(output / 'aggregate-audit.json'),
        'scope': 'Development baseline for generating siblings. No optimized parent is admitted.',
        'model_calls': 0})
    write_initial_selection(output, readiness_path)
    return output


def write_initial_selection(output, readiness_path):
    readiness = json.loads(readiness_path.read_bytes())
    if readiness['actual_qualified_optimized_parent_ids']:
        raise ValueError('Initial selection must not bypass admitted optimized parents')
    cohort = file_hash(readiness_path)
    selection = {direction: asdict(select_schedule(
        BASELINE_ID, (), (), frozen_cohort_id=cohort, feedback=UserFeedback(priority),
        active_scope=('PROMPT', 'PARAMETER'), descendant_direction=direction))
        for direction, priority in (('PROMPT', 'QUALITY'), ('PARAMETER', 'LATENCY'))}
    write(output / 'parent-selection.json', {'readiness_sha256': cohort, 'selection': selection})


def prepare_baseline_fill(root):
    readiness_path = root / 'stage1-prompt-parameter-next/readiness-r2.json'
    readiness = json.loads(readiness_path.read_bytes())
    gaps = readiness['baseline_gaps']
    qids = [row['qid'] for row in gaps]
    if len(qids) != 2 or len(set(qids)) != 2:
        raise ValueError('Expected exactly two approved baseline gaps')
    config = json.loads((root / 'local-config.json').read_bytes())
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Native configuration changed')
    eligible, rubric, judge_prompt_sha = frozen_judge_inputs(config)
    if any(row['qid'] not in eligible or row['ordinal'] != eligible[row['qid']].ordinal for row in gaps):
        raise ValueError('Readiness qids do not match reviewed frozen Gold')
    output = readiness_path.parent / 'baseline-fill'
    output.mkdir(exist_ok=False)
    scope = {'schema': 'F5_LOCAL_FOLLOWUP_BASELINE_V1', 'experiment_id': FOLLOWUP_EXPERIMENT,
             'qids': qids, 'readiness_sha256': file_hash(readiness_path),
             'candidate_source_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50}
    write(output / 'scope.json', scope)
    scope_sha = file_hash(output / 'scope.json')
    cases = [{'identity': {'experiment_id': FOLLOWUP_EXPERIMENT, 'round_id': 'r1',
                           'candidate_id': 'BASELINE', 'stage': 'followup-baseline',
                           'qid': qid, 'repeat_id': '1'},
              'qa': {'arm': 'BASELINE', 'ordinal': eligible[qid].ordinal,
                     'followup_baseline_scope_sha256': scope_sha},
              'judge': {'gold_sha256': sha256(eligible[qid].case.gold.encode()).hexdigest(),
                        'rubric_sha256': sha256(rubric.encode()).hexdigest(),
                        'judge_prompt_sha256': judge_prompt_sha}}
             for qid in qids]
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': cases}
    write(output / 'plan.json', plan)
    (output / 'plan.sha256').write_text(digest(plan), encoding='ascii')
    return output


def frozen_judge_inputs(config):
    helpers = Path(os.environ.get('RSI_F5_HOST_TOOLS',
        str(Path(__file__).resolve().parent / 'rsi_host_tools'))).resolve(strict=True)
    sys.path.insert(1, str(helpers))
    from f5_judge_inputs import RUBRIC
    from f5_nested_panel_inputs import load_nested_panels

    nested = load_nested_panels(config['panel_manifest'], expected_manifest_sha256=config['panel_sha256'],
        archive_csv=config['source_csv'], expected_source_sha256=config['source_sha256'],
        dev20_selection_path=config['dev20_selection'], expected_dev20_sha256=config['dev20_sha256'])
    return ({case.case.item_id: case for case in nested.cases if not case.review_required},
            RUBRIC, file_hash(helpers / 'f5_judge_runner.py'))


def prepare_siblings(root, proposal):
    followup = root / 'stage1-prompt-parameter-next'
    readiness_path = followup / 'readiness-r2.json'
    readiness = json.loads(readiness_path.read_bytes())
    selection = json.loads((followup / 'proposer-input-v1/parent-selection.json').read_bytes())
    if selection['readiness_sha256'] != file_hash(readiness_path) or any(
            row['selected_parent_id'] != BASELINE_ID for row in selection['selection'].values()):
        raise ValueError('Initial candidates must bind the same selected baseline')
    initial_count = len(readiness['reuse_candidates'])
    gaps = {row['qid'] for row in readiness['baseline_gaps']}
    qids = [row['qid'] for row in readiness['reuse_candidates'] + readiness['baseline_gaps']]
    if len(qids) != 20 or len(set(qids)) != 20 or initial_count != 18 or len(gaps) != 2:
        raise ValueError('Sibling cohort must retain the frozen 18+2 population')
    if not proposal.is_relative_to(followup) or proposal.is_symlink():
        raise ValueError('Expected a verified proposal in the native follow-up run')
    prepare_receipt = json.loads((followup / 'proposer-native-no-send/audit-receipt.json').read_bytes())
    live = json.loads((proposal / 'audit-receipt.json').read_bytes())
    if (live['status'] != 'TWO_VALIDATED_INDEPENDENT_SIBLINGS' or live['new_wire_count'] != 1
            or live['request_sha256'] != prepare_receipt['request_sha256']):
        raise ValueError('Candidate artifacts must follow the exact prepared single proposal call')
    parameter_name, parameter_arm = sibling_parameter_artifact(prepare_receipt)
    if sibling_parameter_artifact(live) != (parameter_name, parameter_arm):
        raise ValueError('Proposed parameter seam differs from the prepared request')
    if parameter_arm == 'PARAMETER':
        for field in ('baseline_receipt', 'baseline_receipt_sha256', 'baseline_fusion_weights'):
            if field not in prepare_receipt or live.get(field) != prepare_receipt[field]:
                raise ValueError('Fusion proposal differs from the prepared baseline binding')
    candidates = {}
    for direction, name, expected_arm in (('PROMPT', 'prompt-candidate.json', 'PROMPT'),
                                          ('PARAMETER', parameter_name, parameter_arm)):
        path = proposal / name
        candidate = json.loads(path.read_bytes())
        if (candidate['parent_id'] != BASELINE_ID or candidate['arm'] != expected_arm
                or candidate['base_configuration_fingerprint'] != prepare_receipt['base_configuration_fingerprint']
                or candidate['proposal_provenance']['request_sha256'] != live['request_sha256']):
            raise ValueError('Sibling identity differs from the selected baseline or reviewed proposal')
        if expected_arm == 'PARAMETER' and (
                set(candidate['change']) != {'vector_weight', 'bm25_weight'}
                or candidate['proposal_provenance'].get('baseline_receipt_sha256')
                   != prepare_receipt['baseline_receipt_sha256']):
            raise ValueError('Fusion sibling does not bind the reviewed baseline and weight pair')
        candidates[direction] = {'artifact_path': str(path), 'sha256': file_hash(path),
                                 'candidate_id': candidate['candidate_id']}
    jobs = Jobs(root / 'events.sqlite').list(FOLLOWUP_EXPERIMENT)
    settled = {job['identity']['qid'] for job in jobs if job['kind'] == 'judge' and job['status'] == 'DONE'
               and job['result'].get('verdict') in {'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'}}
    if settled != gaps:
        raise ValueError('Complete both missing current matched baseline grades before scheduling siblings')

    config = json.loads((root / 'local-config.json').read_bytes())
    if digest(config) != (root / 'local-config.sha256').read_text().strip():
        raise ValueError('Native configuration changed')
    eligible, rubric, judge_prompt_sha = frozen_judge_inputs(config)
    reference = root / 'latency-dev20/judge-reference-qst_0017.private.json'
    reference_sha = file_hash(reference)
    if reference_sha != next(row['reference_evidence_sha256'] for row in readiness['reuse_candidates']
                             if row['qid'] == 'qst_0017'):
        raise ValueError('Verified standalone reference evidence changed')
    from rsik.f5_reference_scoring import REFERENCE_RULE
    output = followup / 'siblings'
    output.mkdir(exist_ok=False)
    scope = {'schema': 'F5_LOCAL_FOLLOWUP_SIBLINGS_V1', 'experiment_id': SIBLINGS_EXPERIMENT,
             'qids': qids, 'readiness_sha256': file_hash(readiness_path),
             'candidate_source_sha256': SOURCE_SHA, 'retrieval_deadline_seconds': 50,
             'candidates': candidates, 'objectives': initial_objectives()}
    write(output / 'scope.json', scope)
    scope_sha = file_hash(output / 'scope.json')
    cases = []
    for arm, candidate in candidates.items():
        for qid in qids:
            gold = eligible[qid]
            rubric_text = rubric + '\n\n' + REFERENCE_RULE if qid == 'qst_0017' else rubric
            cases.append({'identity': {'experiment_id': SIBLINGS_EXPERIMENT, 'round_id': 'r1',
                         'candidate_id': candidate['candidate_id'], 'stage': 'followup-siblings',
                         'qid': qid, 'repeat_id': '1'},
                          'qa': {'arm': arm, 'ordinal': gold.ordinal, 'followup_siblings_scope_sha256': scope_sha},
                          'judge': {'gold_sha256': sha256(gold.case.gold.encode()).hexdigest(),
                                    'rubric_sha256': sha256(rubric_text.encode()).hexdigest(),
                                    'judge_prompt_sha256': judge_prompt_sha}})
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': cases}
    write(output / 'plan.json', plan)
    (output / 'plan.sha256').write_text(digest(plan), encoding='ascii')
    return output


if __name__ == '__main__':
    root = Path(sys.argv[1]).resolve(strict=True)
    if '--siblings' in sys.argv[2:]:
        print(prepare_siblings(root, Path(sys.argv[3]).resolve(strict=True)))
    else:
        print(prepare_baseline_fill(root) if '--baseline-fill' in sys.argv[2:] else prepare(root))
