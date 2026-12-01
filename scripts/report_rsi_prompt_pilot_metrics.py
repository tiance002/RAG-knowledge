"""Report exact settled prompt-pilot evidence locally, without dispatch or model calls."""
from __future__ import annotations

import argparse
from copy import deepcopy
import importlib.util
import json
import os
from math import isfinite
from pathlib import Path

from rsik.codex_replay import retain
from rsik.events import digest
from scripts import prepare_rsi_prompt_pilot as pilot
from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA, file_hash
from scripts.report_rsi_prompt_parameter import GRADES, read

NATIVE_METRICS = Path(os.environ.get('RSI_F5_HOST_TOOLS',
    str(Path(__file__).resolve().parent / 'rsi_host_tools'))) / 'report_dev60_native.py'
SIBLING_METRICS = 'stage1-prompt-parameter-next/siblings/comparison-metrics.json'


def load_metrics():
    """Import only on invocation; never invoke the external report's main()."""
    spec = importlib.util.spec_from_file_location('_f5_native_metrics', NATIVE_METRICS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.case_metrics, module.metric_summary


def finite(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def summarize(rows, metric_summary):
    result = metric_summary(rows)
    usage = result['provider_usage']
    usage['status'] = ('PARTIAL' if usage['unknown_usage_wires'] else 'MEASURED') if usage['known_unique_wires'] else 'UNKNOWN'
    if not usage['known_unique_wires']:
        usage['input_tokens'] = usage['output_tokens'] = None
    result['observed_qa_cases'] = sum(row['observed_qa'] for row in rows)
    result['unobserved_qa_cases'] = len(rows) - result['observed_qa_cases']
    stage_names = sorted({span['stage'] for row in rows for span in row.get('stage_timings', [])
                          if isinstance(span, dict) and isinstance(span.get('stage'), str)})
    result['stage_timings_ms'] = {}
    for stage in stage_names:
        measured = []
        for row in rows:
            spans = [span['duration_ms'] for span in row.get('stage_timings', [])
                     if isinstance(span, dict) and span.get('stage') == stage
                     and span.get('status') in {'RETURNED', 'RAISED', 'CANCELLED'}
                     and finite(span.get('duration_ms'))]
            if spans:
                measured.append({'metrics': {'end_to_end_seconds': sum(spans)}})
        # Reuse the native distribution implementation. Values here are milliseconds.
        result['stage_timings_ms'][stage] = metric_summary(measured)['end_to_end_seconds']
    return result


def grouped(rows, metric_summary):
    return {name: summarize([row for row in rows if
                            (row['grade'] == name if name in GRADES else row['grade'] not in GRADES)], metric_summary)
            for name in (*GRADES, 'UNGRADED')}


def load_qrels(root, scope):
    source = root / SIBLING_METRICS
    if not source.exists():
        return {}, {'status': 'UNKNOWN', 'reason': 'NO_PRIOR_QREL_BINDING'}
    binding = read(source).get('qrel_binding')
    if not binding:
        return {}, {'status': 'UNKNOWN', 'reason': 'NO_PRIOR_QREL_BINDING', 'source_sha256': file_hash(source)}
    path = Path(binding['path']).resolve(strict=True)
    if file_hash(path) != binding['sha256']:
        raise ValueError('Qrel file hash changed')
    doc = read(path)
    config = read(root / 'local-config.json')
    manifest = Path(config['panel_manifest'])
    if (file_hash(manifest) != config['panel_sha256']
            or binding.get('schema') != 'F5_REBOUND_QREL_IDS_V1'
            or any(doc.get(key) != binding.get(key) for key in ('schema', 'panel_sha256', 'snapshot_ready_sha256'))
            or doc.get('panel_sha256') != scope['manifest_sha256']
            or doc.get('panel_sha256') != config['panel_sha256']
            or not isinstance(doc.get('snapshot_ready_sha256'), str)
            or len(doc['snapshot_ready_sha256']) != 64):
        raise ValueError('Qrel manifest or snapshot binding changed')
    qrels = {}
    for row in doc['rows']:
        qid = row['qid']
        if qid in qrels:
            raise ValueError('Duplicate Qrel qid')
        qrels[qid] = {**row, 'snapshot_ready_sha256': doc['snapshot_ready_sha256']}
    for qid in scope['qids']:
        if qid in qrels and qrels[qid]['ordinal'] != scope['baseline_cases'][qid]['ordinal']:
            raise ValueError('Qrel ordinal differs from exact pilot qid')
    return qrels, {**binding, 'status': 'BOUND', 'source_path': str(source),
                   'source_sha256': file_hash(source), 'manifest_file_sha256': file_hash(manifest)}


def measured_row(root, qid, arm, measurement, qrel, case_metrics):
    row = {'qid': qid, 'grade': measurement.get('grade'), 'measurement': deepcopy(measurement),
           'grade_source': measurement.get('evaluation_provenance'), 'observed_qa': False,
           'metrics': {'end_to_end_seconds': None, 'application_first_answer_sse_ms': None,
                       'usage': None, 'qrel': None, 'qa_status': measurement.get('status', 'UNKNOWN')}}
    if not measurement.get('qa_path'):
        if measurement.get('qa_receipt_sha256') or measurement.get('grade') in GRADES:
            raise ValueError('Observed measurement lacks raw QA path')
        return row
    path = Path(measurement['qa_path']).resolve(strict=True)
    if not path.is_relative_to(root):
        raise ValueError('QA receipt escaped the native run')
    if file_hash(path) != measurement['qa_receipt_sha256']:
        raise ValueError('QA receipt hash changed')
    raw = read(path)
    if (raw.get('case_id') != qid or raw.get('arm_id') != arm
            or raw.get('status') != 'RETURNED' or raw.get('evidence_mode') != 'LIVE_METERED'
            or raw.get('effective_retrieval_deadline_seconds') != 50
            or raw.get('source', {}).get('source_manifest_sha256') != SOURCE_SHA
            or raw.get('validation_errors') != []):
        raise ValueError('QA receipt identity, status, source or E50 changed')
    if qrel and raw.get('snapshot_ready_sha256') != qrel['snapshot_ready_sha256']:
        raise ValueError('QA receipt snapshot differs from bound Qrel')
    # Native receipts do not carry this legacy reporter flag. Derive it locally
    # only after the exact native evidence and Qrel snapshot checks above.
    metric_input = dict(raw)
    if qrel:
        metric_input['dev60_guard'] = {'complete': True}
    row.update(observed_qa=True, qa_path=str(path), qa_receipt_sha256=measurement['qa_receipt_sha256'],
               stage_timings=deepcopy(raw.get('observations', {}).get('stage_timings', [])),
               metrics=case_metrics(metric_input, qrel))
    usage = row['metrics'].get('usage')
    if usage and not usage['known_wire_count']:
        usage['input_tokens'] = usage['output_tokens'] = None
    return row


def paired_summary(pairs, metric_summary):
    """Use identical qids for each metric; grade membership is a separate axis."""
    result = {'qids': [parent['qid'] for parent, _ in pairs], 'n': len(pairs)}
    for metric in ('end_to_end_seconds', 'application_first_answer_sse_ms', 'usage', 'qrel'):
        def usable(row):
            value = row['metrics'].get(metric)
            if metric == 'usage':
                return bool(value and value['known_wire_count'])
            return bool(value) if metric == 'qrel' else finite(value)
        valid = [(parent, candidate) for parent, candidate in pairs if usable(parent) and usable(candidate)]
        result[metric] = {'n': len(valid), 'qids': [parent['qid'] for parent, _ in valid]}
        for index, arm in enumerate(('parent', 'candidate')):
            summary = summarize([pair[index] for pair in valid], metric_summary)
            key = {'usage': 'provider_usage', 'qrel': 'qrel_macro_mean'}.get(metric, metric)
            result[metric][arm] = summary[key]
    return result


def report(root, candidate_id, *, size=20, metrics_functions=None):
    root = Path(root).resolve(strict=True)
    if size == 20:
        assessment = pilot.report(root, candidate_id)
        stage = root / pilot.FOLDER / candidate_id
    elif size == 60:
        from scripts import prepare_rsi_prompt_pilot_expansion as expansion
        assessment = expansion.report(root, candidate_id)
        stage = expansion.stage_directory(root, candidate_id)
    else:
        raise ValueError('Metrics size must be 20 or 60')
    if assessment.get('stage_settled') is not True:
        raise ValueError('Pilot stage is not settled')
    scope = read(stage / 'scope.json')
    cohort = scope['qids'] if size == 20 else scope['panel_qids']
    if (file_hash(stage / 'scope.json') != assessment['scope_sha256']
            or digest(read(stage / 'plan.json')) != assessment['plan_sha256']
            or [row['qid'] for row in assessment['measurements']] != cohort):
        raise ValueError('Metrics evidence differs from exact pilot assessment')
    qrel_scope = scope
    if size == 60:
        pilot_scope = read(root / pilot.FOLDER / candidate_id / 'scope.json')
        if (len(cohort) != 60 or len(set(cohort)) != 60
                or scope['pilot_qids'] != cohort[:20]
                or pilot_scope['qids'] != scope['pilot_qids']):
            raise ValueError('Metrics cohort differs from exact DEV60 panel and pilot')
        # Withheld cases have no new observations or ordinal evidence to invent.
        qrel_scope = {**scope, 'qids': [*scope['pilot_qids'], *scope['qids']],
                      'baseline_cases': {**pilot_scope['baseline_cases'], **scope['baseline_cases']}}
    case_metrics, metric_summary = metrics_functions or load_metrics()
    qrels, qrel_binding = load_qrels(root, qrel_scope)
    arms = {'parent': [], 'candidate': []}
    for pair in assessment['measurements']:
        for label, arm in (('parent', 'BASELINE'), ('candidate', candidate_id)):
            arms[label].append(measured_row(root, pair['qid'], arm, pair[label], qrels.get(pair['qid']), case_metrics))
    pairs = list(zip(arms['parent'], arms['candidate']))
    graded = [(parent, candidate) for parent, candidate in pairs if parent['grade'] in GRADES and candidate['grade'] in GRADES]
    output = {'schema': 'F5_LOCAL_PROMPT_PILOT_METRICS_V1', 'candidate_id': candidate_id,
              'stage_settled': True, 'assessment_sha256': file_hash(stage / 'assessment.json'),
              'prior_assessment_sha256': scope['prior_assessment_sha256'],
              'scope_sha256': assessment['scope_sha256'], 'plan_sha256': assessment['plan_sha256'],
              'qrel_binding': qrel_binding, 'model_calls_added': 0,
              'arms': {arm: {'summary': summarize(rows, metric_summary), 'by_grade': grouped(rows, metric_summary),
                             'rows': rows} for arm, rows in arms.items()},
              'paired': {'valid_grade_pairs': len(graded), 'all': paired_summary(graded, metric_summary),
                         'observed_qa': paired_summary([(p, c) for p, c in pairs if p['observed_qa'] and c['observed_qa']], metric_summary),
                         'by_candidate_grade': {name: paired_summary([(p, c) for p, c in pairs if
                             p['observed_qa'] and c['observed_qa'] and
                             (c['grade'] == name if name in GRADES else c['grade'] not in GRADES)], metric_summary)
                             for name in (*GRADES, 'UNGRADED')}},
              'rules': {'paired_subgroups': 'Candidate grade. Parent and candidate use the identical listed qids per metric.',
                        'usage': 'Actual known wire usage only. Partial usage remains observed with unknown wires counted. Paired usage requires known usage on both sides and may remain PARTIAL.',
                        'stage_timings': 'Original observed spans are preserved. Distributions use per-case sums of finite nonnegative observed spans in milliseconds. Stages may overlap.',
                        'qrel': 'Common usable bound Qrels only. Missing remains UNKNOWN/None.',
                        'gate': 'The retained pilot assessment gate is unchanged.'}}
    if size == 60:
        output['baseline_assessment_sha256'] = scope['baseline_assessment_sha256']
    retain(stage / 'comparison-metrics.json', output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('candidate_id')
    parser.add_argument('--size', type=int, choices=(20, 60), default=20)
    args = parser.parse_args()
    print(json.dumps(report(args.root, args.candidate_id, size=args.size), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
