#!/usr/bin/env python3
"""Offline DEV20 latency and correctness report. Never dispatches provider calls."""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from report_dev60_native import (GRADES, case_metrics, distribution, finite_number,
                                read_json, sha256_file)
from report_expansion import group_summary, pin, read_jobs_snapshot, require

DEFAULT_RUN = Path('D:/RSI-local/runs/dev60-native-r1')
DEFAULT_PANEL = Path('D:/RSI-local/frozen/f5-dev20-20261121-r1/selected-runtime-questions.json')
STAGES = ('query_understanding', 'retrieval', 'rerank', 'context_expansion',
          'context_build', 'grounded_generation')
TERMINAL = {'DONE', 'FAILED', 'UNKNOWN', 'CANCELLED'}


def answer_hash(receipt):
    answer = ''.join(event.get('data', {}).get('content', '')
                     for event in receipt.get('events', []) if event.get('event') == 'answer_chunk')
    return hashlib.sha256(answer.encode('utf-8')).hexdigest()



def hybrid_log_timing(path):
    if not path.is_file():
        return {}
    measured = {}
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        if not line.startswith('HYBRID_STAGE '):
            continue
        record = json.loads(line.removeprefix('HYBRID_STAGE '))
        elapsed = record.get('wall_ms')
        if finite_number(elapsed) and elapsed >= 0:
            measured[record['stage']] = measured.get(record['stage'], 0) + elapsed
    return measured


def stages(receipt):
    """Only observed elapsed spans; missing stages stay missing and spans may overlap."""
    rows = receipt.get('observations', {}).get('stage_timings', [])
    result = {}
    for stage in STAGES:
        selected = [row for row in rows if row.get('stage') == stage]
        valid = [row for row in selected if finite_number(row.get('duration_ms'))
                 and row['duration_ms'] >= 0 and row.get('status') in {'RETURNED', 'RAISED', 'CANCELLED'}]
        result[stage] = {'observations': selected, 'valid_span_count': len(valid),
                         'invalid_span_count': len(selected)-len(valid),
                         'total_measured_ms': sum(row['duration_ms'] for row in valid) if valid else None,
                         'returned_span_count': sum(row['status'] == 'RETURNED' for row in valid)}
    return result


def augment(row, receipt):
    row['stage_timings'] = stages(receipt)
    row['runtime_evidence'] = {key: receipt.get(key) for key in
        ('configuration_fingerprint', 'snapshot_ready_sha256', 'source', 'effective_options_sha256',
         'request_sha256', 'application_answer_timing')}
    retrievals = receipt.get('observations', {}).get('retrieval', [])
    rag = next((event.get('data') for event in reversed(receipt.get('events', []))
                if event.get('event') == 'rag_result'), {})
    row['retrieval_depth_evidence'] = {
        'search_returned_counts': [len(r['returned_ids']) if isinstance(r.get('returned_ids'), list)
                                   else None for r in retrievals],
        'delivered_citation_count': len(rag['citations']) if isinstance(rag.get('citations'), list) else None,
        'effective_options': receipt.get('effective_options')}
    row['nested_retrieval_timings_ms'] = [
        {key: value for key, value in retrieval.get('metrics', {}).items()
         if key in ('total_latency_ms', 'vector_latency_ms', 'bm25_latency_ms') and finite_number(value)}
        for retrieval in retrievals]
    row['answer_sha256'] = answer_hash(receipt)


def summary(rows):
    result = group_summary(rows)
    result['stage_ms'] = {stage: distribution([
        row['stage_timings'][stage]['total_measured_ms'] for row in rows
        if finite_number(row.get('stage_timings', {}).get(stage, {}).get('total_measured_ms'))])
        for stage in STAGES}
    result['nested_retrieval_timings_ms'] = {key: distribution([
        value[key] for row in rows for value in row.get('nested_retrieval_timings_ms', [])
        if finite_number(value.get(key))]) for key in ('total_latency_ms', 'vector_latency_ms', 'bm25_latency_ms')}
    result['hybrid_log_ms'] = {key: distribution([
        row['hybrid_log_ms'][key] for row in rows if key in row.get('hybrid_log_ms', {})])
        for key in ('embedding', 'vector_sql_scope', 'chroma_await', 'lexical_initial',
                    'lexical_supplement', 'routes_wall_including_admission')}
    result['qrel_unavailable_cases'] = len(rows)-result['qrel_case_count']
    return result


def paired_summary(pairs):
    known = [row for row in pairs if row['historical_grade'] in GRADES and row['live_grade'] in GRADES]
    rank = {'INCORRECT': 0, 'CORE_ONLY': 1, 'COMPLETE_CORRECT': 2}
    counts = {name: sum((rank[row['live_grade']]-rank[row['historical_grade']]) * sign > 0
                       for row in known) for name, sign in [('improved', 1), ('regressed', -1)]}
    counts.update(unchanged=sum(row['live_grade'] == row['historical_grade'] for row in known),
                  valid_pairs=len(known), unavailable_pairs=len(pairs)-len(known))
    counts['grade_count_deltas_live_minus_historical'] = {
        grade: sum(row['live_grade'] == grade for row in known)-sum(row['historical_grade'] == grade for row in known)
        for grade in GRADES}
    counts['transition_counts'] = {f'{old}->{new}': sum(row['historical_grade'] == old and row['live_grade'] == new
                                                      for row in known)
                                  for old in GRADES for new in GRADES}
    return counts



def usage_from_attempts(run_dir, jobs):
    calls = {'qa': {}, 'judge': {}}

    def record(kind, wire_id, receipt):
        if not wire_id:
            return
        usage = (receipt or {}).get('usage')
        if wire_id in calls[kind] and usage is None:
            return
        if wire_id in calls[kind] and calls[kind][wire_id] is not None:
            require(calls[kind][wire_id] == usage, 'Conflicting observed usage for one wire')
        calls[kind][wire_id] = usage

    for (kind, _identity), job in jobs.items():
        prefix = job['job_id'][:16]
        if kind == 'qa':
            for path in (run_dir/'qa-attempts/BASELINE').glob(f'**/{prefix}-a*/receipt.json'):
                for wire in read_json(path).get('observations', {}).get('provider', []):
                    if wire.get('send_started'):
                        record(kind, wire.get('wire_id'), wire.get('receipt'))
        elif kind == 'judge':
            for path in (run_dir/'launcher').glob(f'{prefix}-judge-a*/result.json'):
                for attempt in read_json(path).get('attempts', []):
                    if attempt.get('send_entered'):
                        wire_id = attempt['wire_id']
                        record(kind, wire_id, next((item for item in attempt.get('ledger_receipts', [])
                                                    if item.get('wire_id') == wire_id), None))
    orphan_path = run_dir/'latency-dev20/expired-judge-wire-unknown.json'
    if orphan_path.is_file():
        orphan = read_json(orphan_path)
        receipt = orphan['terminal_payload']
        require(orphan.get('action') == 'TERMINALIZE_ORPHAN_AS_UNKNOWN'
                and receipt.get('status') == 'unknown' and receipt.get('usage') is None,
                'Invalid operator UNKNOWN receipt')
        record('judge', receipt['wire_id'], receipt)
    result = {}
    for kind, wires in calls.items():
        known = [v for v in wires.values() if isinstance(v, dict)
                 and type(v.get('input_tokens')) is int and type(v.get('output_tokens')) is int]
        result[kind] = {'observed_sent_wires': len(wires), 'unknown_usage_wires': len(wires)-len(known),
                        'input_tokens': sum(v['input_tokens'] for v in known),
                        'output_tokens': sum(v['output_tokens'] for v in known)}
    return result


def build_report(run_dir, experiment_id, historical_path, panel_path):
    history = read_json(historical_path)
    panel = read_json(panel_path)
    qids = [row['item_id'] for row in panel]
    require(len(qids) == 20 and len(set(qids)) == 20, 'Expected exact unique frozen DEV20')
    historical = {row['qid']: row for row in history['arms']['BASELINE']['cases']}
    require(set(qids) <= set(historical), 'Historical baseline missing selected qid')
    qrel_binding = history['qrel_binding']
    qrel_path = Path(qrel_binding['path'])
    require(sha256_file(qrel_path) == qrel_binding['sha256'], 'Qrel hash mismatch')
    qrel_document = read_json(qrel_path)
    qrels = {row['qid']: row for row in qrel_document['rows']}
    require(len(qrels) == len(qrel_document['rows']), 'Duplicate Qrel qid')
    scope_path, plan_path = run_dir/'latency-dev20/scope.json', run_dir/'latency-dev20/plan.json'
    scope, plan = read_json(scope_path), read_json(plan_path)
    require(scope.get('experiment_id') == experiment_id and scope.get('qids') == qids
            and scope.get('first20_sha256') == sha256_file(panel_path), 'Scope panel pin mismatch')
    entries = {entry['identity']['qid']: entry for entry in plan['cases']}
    require(len(entries) == 20 and set(entries) == set(qids), 'Plan differs from frozen DEV20')
    jobs, statuses, data_version, retries = read_jobs_snapshot(run_dir/'events.sqlite', experiment_id)
    sources = [pin(path) for path in (historical_path, panel_path, qrel_path, scope_path, plan_path,
                                     Path(__file__), Path(__file__).with_name('report_dev60_native.py'),
                                     Path(__file__).with_name('report_expansion.py'))]
    old_rows, new_rows, pairs, job_rows = [], [], [], []
    for qid in qids:
        old = deepcopy(historical[qid])
        old_path = Path(old['qa_source'])
        require(sha256_file(old_path) == old['qa_receipt_sha256'], f'Historical QA hash mismatch: {qid}')
        old_raw = read_json(old_path)
        require(old_raw.get('case_id') == qid and old_raw.get('arm_id') == 'BASELINE', 'Historical identity mismatch')
        sources.append(pin(old_path))
        if old.get('source'):
            sources.append(pin(old['source']))
            grade_document = read_json(Path(old['source']))
            grade_rows = [item for item in grade_document.get('per_case', []) if item.get('ordinal') == old['ordinal']]
            require(len(grade_rows) == 1 and grade_rows[0].get('grade') == old.get('grade'),
                    'Historical verified grade source mismatch')
        augment(old, old_raw)
        old['grade_reuse'] = 'Historical verified grade retained for historical answer only'
        entry = entries[qid]
        identity = entry['identity']
        require(identity['experiment_id'] == experiment_id and identity['candidate_id'] == 'BASELINE',
                'Plan experiment/candidate mismatch')
        require(entry['qa']['ordinal'] == old['ordinal'], 'Historical ordinal mismatch')
        key = json.dumps(identity, sort_keys=True)
        qa, judge = jobs.get(('qa', key)), jobs.get(('judge', key))
        row = {'qid': qid, 'ordinal': old['ordinal'], 'grade': None, 'grade_source': None,
               'grade_state': 'QA_'+(qa['status'] if qa else 'MISSING'), 'metrics': {}}
        job_rows.append({'qid': qid, 'qa_status': qa['status'] if qa else 'MISSING',
                         'judge_status': judge['status'] if judge else 'MISSING'})
        if qa and qa['status'] == 'DONE':
            output = json.loads(qa['output_json'])
            receipt_path = Path(output['receipt_path'])
            require(sha256_file(receipt_path) == output['receipt_sha256'], 'Live QA hash mismatch')
            raw = read_json(receipt_path)
            frozen = raw.get('frozen_input_pins', {})
            require(raw == output['receipt'] and raw.get('case_id') == qid and raw.get('arm_id') == 'BASELINE'
                    and scope['qids'][old['ordinal'] - 1] == qid
                    and frozen.get('ordinal', old['ordinal']) == old['ordinal']
                    and frozen.get('latency_dev20_scope_sha256') == sha256_file(scope_path)
                    and frozen.get('manifest_sha256') == qrel_document['panel_sha256']
                    and frozen.get('candidate_source_sha256') == scope['candidate_source_sha256']
                    and raw.get('source', {}).get('source_manifest_sha256') == scope['candidate_source_sha256'], 'Live QA identity/pin mismatch')
            answer = output['answer']
            ledger_hash = hashlib.sha256(json.dumps(answer, ensure_ascii=False, sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode('utf-8')).hexdigest()
            require(answer_hash(raw) == hashlib.sha256(answer.encode('utf-8')).hexdigest()
                    and ledger_hash == output['answer_sha256'], 'Live QA answer hash mismatch')
            qrel = qrels.get(qid)
            require(qrel and qrel['ordinal'] == old['ordinal'], 'Qrel ordinal mismatch')
            bound = {**qrel, 'snapshot_ready_sha256': qrel_document['snapshot_ready_sha256']}
            valid = raw.get('status') == 'RETURNED' and raw.get('validation_errors') == []
            row.update(metrics=case_metrics({**raw, 'dev60_guard': {'complete': valid}}, bound),
                       qa_source=str(receipt_path), qa_receipt_sha256=output['receipt_sha256'],
                       grade_state='JUDGE_'+(judge['status'] if judge else 'MISSING'))
            augment(row, raw)
            row['qrel_evidence'] = {'defined': qrel['qrel_defined'],
                'snapshot_matches': raw.get('snapshot_ready_sha256') == bound['snapshot_ready_sha256'],
                'raw_validation_passed': valid, 'measured': row['metrics']['qrel'] is not None}
            sources.append(pin(receipt_path))
            sse_path = receipt_path.with_name('raw.sse')
            require(sse_path.is_file() and sha256_file(sse_path) == raw['sse_sha256'], 'Live raw SSE hash mismatch')
            sources.append(pin(sse_path))
            launcher_log = run_dir/'launcher'/receipt_path.parent.name/'stderr.log'
            if launcher_log.is_file():
                row['hybrid_log_ms'] = hybrid_log_timing(launcher_log)
                sources.append(pin(launcher_log))
            if judge and judge['status'] == 'DONE':
                graded = json.loads(judge['output_json'])
                detail = graded['receipt']
                require(graded['binding'] == {'answer_sha256': output['answer_sha256'], **entry['judge']}
                        and detail['answer_sha256'] == answer_hash(raw)
                        and detail['qid'] == qid and detail['qa_receipt_sha256'] == output['receipt_sha256'],
                        'Live Judge binding mismatch')
                verdict = graded['verdict']
                grade = verdict.get('answer_grade') if isinstance(verdict, dict) else verdict
                if grade in GRADES:
                    row.update(grade=grade, grade_source='NATIVE_PAID_JUDGE', grade_state='SCORED')
                else:
                    require(grade in {'UNKNOWN', 'INCOMPLETE', None}, 'Invalid DONE Judge grade')
                    row['grade_state'] = detail.get('status') or 'JUDGE_EVIDENCE_UNKNOWN'
                row.update(judge_evidence=graded, judge_job_id=judge['job_id'])
        elif qa and qa['status'] in TERMINAL:
            row['exclusion_reason'] = qa.get('failure_reason') or qa['status']
            row['excluded_receipt_paths'] = [str(path) for path in
                (run_dir/'qa-attempts/BASELINE').glob(f'**/{qa["job_id"][:16]}-a*/receipt.json')]
        old_rows.append(old)
        new_rows.append(row)
        om, nm = old.get('metrics', {}), row.get('metrics', {})
        od, nd = om.get('retrieval_deadline_seconds'), nm.get('retrieval_deadline_seconds')
        pair = {'qid': qid, 'historical_grade': old.get('grade'), 'live_grade': row.get('grade'),
                'historical_deadline_seconds': od, 'live_deadline_seconds': nd,
                'same_deadline': finite_number(od) and od == nd,
                'strict_same_runtime_pair': False,
                'latency_delta_seconds_diagnostic_only': nm.get('end_to_end_seconds')-om['end_to_end_seconds']
                if finite_number(nm.get('end_to_end_seconds')) and finite_number(om.get('end_to_end_seconds')) else None,
                'qrel_delta': {stage: {metric: nm['qrel'][stage][metric]-om['qrel'][stage][metric]
                                      for metric in ('recall', 'precision', 'rr')}
                               for stage in ('search', 'delivered')}
                if nm.get('qrel') and om.get('qrel') else None}
        pairs.append(pair)
    matched_latency = [(old['metrics']['end_to_end_seconds'], new['metrics']['end_to_end_seconds'])
        for old, new, pair in zip(old_rows, new_rows, pairs)
        if finite_number(pair['latency_delta_seconds_diagnostic_only'])]
    paired_latency = {'pairs': len(matched_latency),
        'old_seconds': distribution([old for old, _new in matched_latency]),
        'new_seconds': distribution([new for _old, new in matched_latency]),
        'new_minus_old_seconds': distribution([new-old for old, new in matched_latency]),
        'faster': sum(new < old for old, new in matched_latency),
        'slower': sum(new > old for old, new in matched_latency)}
    unique_sources = {source['path']: source for source in sources}
    settled = all(job['qa_status'] in TERMINAL and (job['qa_status'] != 'DONE'
                  or job['judge_status'] in TERMINAL) for job in job_rows)
    return {'schema': 'F5_DEV20_LOCAL_LATENCY_REPORT_V1', 'created_utc': datetime.now(timezone.utc).isoformat(),
            'experiment_id': experiment_id, 'model_calls': 0, 'stage_settled': settled,
            'panel_qids': qids, 'historical': {'summary': summary(old_rows), 'cases': old_rows},
            'live': {'summary': summary(new_rows), 'cases': new_rows},
            'paired_correctness_diagnostic': paired_summary(pairs), 'paired_rows': pairs,
            'strict_same_runtime_pairs': 0,
            'paired_latency_diagnostic': paired_latency,
            'native_queue_snapshot': {'read_only': True, 'statuses': statuses, 'data_version': data_version,
                                      'read_retries': retries, 'jobs': job_rows},
            'qrel_binding': qrel_binding, 'source_lookups': list(unique_sources.values()),
            'live_attempt_usage': usage_from_attempts(run_dir, jobs),
            'limitations': [
                'Same-qid historical comparison is diagnostic: historical host/runtime and 30s deadline differ from local optimized runtime/50s deadline; no causal speedup claim.',
                'Historical grades belong only to pinned historical answers. Live answers require separately bound DONE Judge evidence; missing/UNKNOWN is ungraded.',
                'Search Recall@k/Precision@k use actual returned depth; delivered metrics use verified citation/seed groups. No Qrel or mismatched snapshot is unavailable, not zero.',
                'Tokens sum unique wire-linked actual QA usage; no estimates. Missing usage is unknown and partial coverage is reported. Judge usage is excluded from QA tokens.',
                'E2E drops exactly one longest measured case for trimmed mean; P95 is nearest rank. Stage spans are measured independently, may overlap, and must not be summed into E2E.',
                'Non-DONE QA is excluded from main accuracy, latency and usage summaries; raw attempt paths remain recorded for reconciliation.',
                'DEV20 is exposed development data, not independent final validation. No gate/policy/release decision is changed.']}


def markdown(report):
    lines = ['# DEV20 本地延迟与历史对照', '', f"实验：{report['experiment_id']}；已结算：{report['stage_settled']}。", '',
             '| 组别 | 已判/20 | 完整正确 | 核心正确 | 错误 | UNKNOWN/未判 | Qrel有效 | 实测tokens输入/输出 | usage完整/部分 | E2E P50/P95(s) | 删除单次最大值均值(s) |',
             '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    def number(value):
        return f'{value:.3f}' if finite_number(value) else 'N/A'
    for key, label in [('historical', '历史Baseline'), ('live', '本地优化Baseline')]:
        s = report[key]['summary']; g = s['grade_counts']; u = s['provider_usage']; t = s['end_to_end_seconds']
        tokens = f"{u['input_tokens']}/{u['output_tokens']}" if u['known_unique_wires'] else 'N/A'
        lines.append(f"| {label} | {s['graded_cases']}/20 | {g['COMPLETE_CORRECT']} | {g['CORE_ONLY']} | {g['INCORRECT']} | {s['unknown_or_ungraded_cases']} | {s['qrel_case_count']}/20 | {tokens} | {u['fully_measured_cases']}/{u['measured_cases']} | {number(t['p50'])}/{number(t['p95'])} (n={t['n']}) | {number(t['mean_drop_single_longest'])} (n={t['trimmed_n']}) |")
    lines += ['', '逐题三档变化：'+json.dumps(report['paired_correctness_diagnostic'], ensure_ascii=False), '',
              '历史与本地的运行主机、检索时限及实现配置存在差异，以上仅为同题诊断对照；不能归因为单项优化收益。', '',
              '六阶段实测、Recall/Precision、逐题哈希与证据路径、UNKNOWN及usage缺失情况见 comparison.json。缺失值均保留为 N/A。', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-dir', type=Path, default=DEFAULT_RUN)
    parser.add_argument('--experiment-id', default='f5-local-latency-dev20-r1')
    parser.add_argument('--historical-report', type=Path, default=DEFAULT_RUN/'expansion-100/report/comparison.json')
    parser.add_argument('--panel', type=Path, default=DEFAULT_PANEL)
    parser.add_argument('--output-root', type=Path, default=DEFAULT_RUN/'latency-dev20/reports')
    args = parser.parse_args()
    report = build_report(args.run_dir, args.experiment_id, args.historical_report, args.panel)
    destination = args.output_root/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    destination.mkdir(parents=True, exist_ok=False)
    (destination/'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    (destination/'comparison.md').write_text(markdown(report), encoding='utf-8')
    print(json.dumps({'report_dir': str(destination), 'stage_settled': report['stage_settled'], 'model_calls': 0}))


if __name__ == '__main__':
    main()
