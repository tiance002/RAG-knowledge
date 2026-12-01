"""Add independently verified dataset evidence to an F5 scoring request."""

from hashlib import sha256
import json
import re


REFERENCE_RULE = (
    'Verified reference evidence is independent grading material. Use it to assess '
    'whether the response answers the actual question. When that evidence establishes '
    'the requested core, a wrong answer or a refusal that leaves it unanswered has '
    'answer_grade INCORRECT. Evaluate faithfulness and citation_support using '
    'only delivered_citations. Never treat verified_reference_evidence as delivered '
    'to the QA model, cite it by delivery number, or use it to improve retrieval scores. '
    'If the reference itself is ambiguous and the response cannot be judged reliably, '
    'keep answer_grade null.'
)


def load_reference_evidence(path, pin, panel_sha, snapshot_sha, qids):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != pin:
        raise ValueError('Reference evidence digest mismatch')
    report = json.loads(raw)
    if (report.get('schema') != 'F5_SCORING_REFERENCE_V1'
            or report.get('panel_sha256') != panel_sha
            or report.get('snapshot_ready_sha256') != snapshot_sha):
        raise ValueError('Reference evidence scope mismatch')
    rows = report['rows']
    if not rows or not set(rows) <= set(qids):
        raise ValueError('Reference evidence contains an unexpected question')
    for row in rows.values():
        if (set(row) != {'source_id', 'chunk_sha256', 'excerpt'}
                or not isinstance(row['source_id'], str) or not row['source_id'].strip()
                or not isinstance(row['chunk_sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', row['chunk_sha256'])
                or not isinstance(row['excerpt'], str) or not 0 < len(row['excerpt'].strip()) <= 2048):
            raise ValueError('Reference evidence requires an identified source excerpt')
    return rows


def with_reference_evidence(item, reference, reference_sha256):
    private = {**item['private_input'], 'verified_reference_evidence': reference}
    rubric = item['rubric'] + '\n\n' + REFERENCE_RULE
    private_bytes = json.dumps(private, ensure_ascii=False, sort_keys=True,
                               separators=(',', ':')).encode()
    if len(private_bytes) > 300_000:
        raise ValueError('Reference-augmented Judge input exceeds its byte limit')
    rubric_sha = sha256(rubric.encode()).hexdigest()
    identity = sha256(private_bytes + bytes.fromhex(rubric_sha)).hexdigest()
    return {**item, 'private_input': private, 'rubric': rubric, 'public_receipt': {
        **item['public_receipt'], 'input_sha256': identity, 'rubric_sha256': rubric_sha,
        'reference_evidence_sha256': reference_sha256,
    }}
