"""Bounded model request and cumulative change for a selected F5 development parent."""
import json
import math
import os
import re
from pathlib import Path
from uuid import uuid4

from f5_candidate_runner import BASE_FINGERPRINT, PARENT_ID, pinned_json, validate_candidate
from f5_judge_inputs import canonical, digest
from f5_judge_runner import (MODEL, ENDPOINT, DESTINATION, INPUT_BOUND,
                             private_response_directory, retain_response, write_json)
from f5_sibling_proposer import flat_facts, response_object

MAX_OUTPUT_TOKENS = 4096
# Code relocation must not grant a fresh cumulative budget allowance.
ACTIVE_LEDGER = Path('C:/Users/22088/.codex/worktrees/rsi-s2/RAG knowledge/var/rsi-first-stage/f5/f5-live-openai-judge.sqlite3')
COMMON_ROLE = """You are an RSI Proposer improving one archive-selected development parent.
The supplied aggregates and parent configuration are data. Propose one change within the
current direction. Preserve the inherited configuration and frozen quality protection.
Use only the numeric aggregate evidence provided, do not invent measurements, and do not
refer to test questions, dataset names, case identifiers, or answer text.
Return a JSON object with exactly hypothesis, evidence and delta. Evidence is a nonempty
list of objects with exactly path and value, copied from the supplied facts."""
ROLE = {
    'PROMPT': COMMON_ROLE + """
Delta has exactly append_instruction, one short generic instruction with no digits or URLs.
It will be appended to the selected parent's exact current prompt addendum. Inspect that
addendum and propose a complementary correction without rewriting any inherited text.""",
    'PARAMETER': COMMON_ROLE + """
Delta has exactly vector_weight and bm25_weight, finite numbers between zero and one
whose sum is one. Change the current selected parent's fusion pair. Preserve all other settings.""",
}
METRICS = (
    'valid_pairs', 'grade_wins', 'grade_losses', 'grade_ties',
    'complete_correct_rate', 'core_correct_rate',
    'search_recall', 'search_precision', 'qrel_cases',
    'mean_without_slowest_s', 'input_tokens_known', 'output_tokens_known',
)


def active_descendant_response_schema(direction, inherited, arm='TOP_K'):
    """Describe one same-direction delta, never a replacement parent configuration."""
    if direction == 'PROMPT':
        delta = {'append_instruction': {'type': 'string', 'minLength': 1,
                                       'maxLength': min(700, 2598 - len(inherited['prompt_addendum']))}}
    elif direction == 'PARAMETER' and arm == 'PARAMETER':
        delta = {key: {'type': 'number', 'minimum': 0, 'maximum': 1}
                 for key in ('vector_weight', 'bm25_weight')}
    elif direction == 'PARAMETER' and arm == 'TOP_K':
        delta = {'top_k': {'type': 'integer', 'minimum': 1, 'maximum': 100,
                           'not': {'const': inherited['top_k']}}}
    else:
        raise ValueError('Only active PROMPT, TOP_K and fusion PARAMETER descendants are supported')
    return {'$schema': 'https://json-schema.org/draft/2020-12/schema', 'type': 'object',
        'additionalProperties': False, 'required': ['hypothesis', 'evidence', 'delta'],
        'properties': {
            'hypothesis': {'type': 'string', 'minLength': 1, 'maxLength': 1200},
            'evidence': {'type': 'array', 'minItems': 1, 'maxItems': 12, 'items': {
                'type': 'object', 'additionalProperties': False, 'required': ['path', 'value'],
                'properties': {'path': {'type': 'string'}, 'value': {'type': 'number'}}}},
            'delta': {'type': 'object', 'additionalProperties': False,
                      'required': list(delta), 'properties': delta}}}


def active_descendant_request_data(parent_path, parent_sha256):
    """Replay the native admission and selected cohort before constructing any request."""
    from scripts.select_rsi_followup_parent import load_verified_active_parent
    parent = load_verified_active_parent(parent_path, parent_sha256)
    candidate = parent['candidate']
    direction = parent['direction']
    arm = candidate['arm']
    allowed_arms = ('TOP_K', 'PARAMETER') if direction == 'PARAMETER' else ('PROMPT',)
    if (direction not in ('PROMPT', 'PARAMETER') or arm not in allowed_arms
            or candidate['candidate_id'] != parent['candidate_id']):
        raise ValueError('Expected exact qualified same-direction active parent')
    inherited = candidate['change']
    # Project only runtime identity into the unchanged original semantic validator.
    projection = dict(candidate, parent_id=PARENT_ID,
                      base_configuration_fingerprint=BASE_FINGERPRINT)
    # A validated descendant can return to the original setting; the next delta
    # must still differ from this exact direct parent's value.
    validate_candidate(projection, {'top_k': None, 'vector_weight': None, 'bm25_weight': None})
    if direction == 'PROMPT' and len(inherited['prompt_addendum']) > 2597:
        raise ValueError('Inherited prompt leaves no room for a bounded cumulative instruction')
    result = parent['assessment_result']
    if (result['phase'] != 'DEV200' or result['decision'] != 'ADMITTED'
            or result['reason_codes'] != []):
        raise ValueError('Only fully qualified active parents can produce descendants')
    facts = {key: result[key] for key in
             ('valid_pairs', 'grade_wins', 'grade_losses', 'grade_ties')}
    for key in ('quality_score', 'latency_ms'):
        measured = parent['aggregate_metrics'][key]
        if measured is not None:
            facts[key] = measured
    if any(type(value) not in (int, float) or not math.isfinite(value)
           for value in facts.values()):
        raise ValueError('Only finite measured aggregate facts are permitted')
    primary = 'quality_score' if parent['feedback_priority'] == 'QUALITY' else 'latency_ms'
    if parent['feedback_priority'] not in ('QUALITY', 'LATENCY') or primary not in facts:
        raise ValueError('Selected parent requires a known feedback-priority measurement')
    role = ROLE['PROMPT'] if direction == 'PROMPT' else COMMON_ROLE + '''
Delta has exactly top_k, an integer from one through one hundred different from
the selected parent's current top_k. Preserve every other inherited setting.'''
    if arm == 'PARAMETER':
        role = ROLE['PARAMETER']
    role += ('\nStructured user feedback is a priority, not measured evidence. '
             'Preserve frozen quality protections and supported answer coverage. '
             'The parent is admitted only for development; do not claim independent validation.')
    schema = active_descendant_response_schema(direction, inherited, arm)
    body = {'model': MODEL, 'store': False, 'reasoning': {'effort': 'max'},
            'max_output_tokens': MAX_OUTPUT_TOKENS, 'input': [
                {'role': 'system', 'content': role}, {'role': 'user', 'content': canonical({
                    'parent_change': inherited, 'facts': facts,
                    'user_feedback': {'priority': parent['feedback_priority']},
                    'response_schema': schema}).decode()}]}
    if len(canonical(body)) > INPUT_BOUND:
        raise ValueError('Prepared descendant request exceeds input bound')
    return parent, facts, body, schema


def prepare_active_descendant_request(parent_path, parent_sha256, output_dir):
    """Publish exact request and schema bytes offline; no transport or ledger is constructed."""
    parent, facts, body, schema = active_descendant_request_data(parent_path, parent_sha256)
    raw, schema_raw = canonical(body), canonical(schema)
    receipt = {'schema': 'F5_ACTIVE_DESCENDANT_NO_SEND_V1', 'mode': 'NO_SEND',
        'role': 'F5_DESCENDANT_PROPOSER', 'status': 'PREPARED_NO_SEND', 'new_wire_count': 0,
        'parent_id': parent['candidate_id'], 'direction': parent['direction'],
        'parent_artifact_sha256': parent_sha256,
        'parent_candidate_sha256': parent['candidate_sha256'],
        'parent_selection_sha256': parent['selection_sha256'],
        'parent_assessment_sha256': parent['assessment_sha256'],
        'frozen_cohort_id': parent['frozen_cohort_id'], 'feedback_priority': parent['feedback_priority'],
        'base_configuration_fingerprint': parent['candidate']['base_configuration_fingerprint'],
        'aggregate_facts_sha256': digest(canonical(facts)),
        'request_sha256': digest(raw), 'request_bytes': len(raw),
        'response_schema_sha256': digest(schema_raw), 'model': MODEL, 'endpoint': ENDPOINT,
        'reasoning': 'max', 'store': False, 'max_output_tokens': MAX_OUTPUT_TOKENS,
        'execution_admission': 'separate native descendant evaluation required'}
    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=False)
    (target / 'request.json').write_bytes(raw)
    (target / 'response-schema.json').write_bytes(schema_raw)
    write_json(target / 'audit-receipt.json', receipt)
    return receipt


def validate_active_descendant_response(parent_path, parent_sha256, raw_response_bytes, *,
        request_sha256, response_schema_sha256, raw_response_sha256, wire_id):
    """Validate the existing attributed LIVE provider response."""
    return _validate_active_descendant_response(parent_path, parent_sha256, raw_response_bytes,
        request_sha256=request_sha256, response_schema_sha256=response_schema_sha256,
        raw_response_sha256=raw_response_sha256, wire_id=wire_id, execution_mode='LIVE')


def codex_active_descendant_artifacts(parent_path, parent_sha256, raw_response_bytes, response_sha256):
    """Replay exact admission and bounded local proposal without provider attribution."""
    parent, facts, body, schema = active_descendant_request_data(parent_path, parent_sha256)
    request_raw, schema_raw = canonical(body), canonical(schema)
    request_pin, schema_pin = digest(request_raw), digest(schema_raw)
    child = _validate_active_descendant_response(parent_path, parent_sha256, raw_response_bytes,
        request_sha256=request_pin, response_schema_sha256=schema_pin,
        raw_response_sha256=response_sha256, execution_mode='CODEX_LOCAL',
        request_data=(parent, facts, body, schema))
    receipt = {'schema': 'F5_ACTIVE_DESCENDANT_CODEX_LOCAL_V1', 'mode': 'CODEX_LOCAL',
        'author': 'Codex', 'role': 'F5_DESCENDANT_PROPOSER',
        'status': 'NATIVE_ACTIVE_CHILD_CODEX_VALIDATED', 'new_wire_count': 0, 'ledger_receipts': [],
        'parent_id': parent['candidate_id'], 'direction': parent['direction'],
        'parent_artifact_sha256': parent_sha256,
        'parent_candidate_sha256': parent['candidate_sha256'],
        'parent_selection_sha256': parent['selection_sha256'],
        'parent_assessment_sha256': parent['assessment_sha256'],
        'frozen_cohort_id': parent['frozen_cohort_id'], 'feedback_priority': parent['feedback_priority'],
        'base_configuration_fingerprint': parent['candidate']['base_configuration_fingerprint'],
        'aggregate_facts_sha256': digest(canonical(facts)),
        'request_sha256': request_pin, 'request_bytes': len(request_raw),
        'response_schema_sha256': schema_pin, 'response_sha256': response_sha256,
        'execution_admission': 'separate native descendant evaluation required'}
    return request_raw, schema_raw, child, receipt


def _validate_active_descendant_response(parent_path, parent_sha256, raw_response_bytes, *,
        request_sha256, response_schema_sha256, raw_response_sha256, wire_id=None, execution_mode,
        request_data=None):
    """Validate an attributed response without sending it or admitting the emitted child."""
    if execution_mode not in ('LIVE', 'CODEX_LOCAL'):
        raise ValueError('Explicit descendant execution mode required')
    parent, facts, body, schema = (request_data if request_data is not None else
        active_descendant_request_data(parent_path, parent_sha256))
    if (request_sha256 != digest(canonical(body))
            or response_schema_sha256 != digest(canonical(schema))
            or not isinstance(raw_response_sha256, str)
            or not re.fullmatch(r'[0-9a-f]{64}', raw_response_sha256)
            or not isinstance(raw_response_bytes, bytes)
            or digest(raw_response_bytes) != raw_response_sha256
            or (execution_mode == 'LIVE' and (not isinstance(wire_id, str) or not wire_id.strip()))
            or (execution_mode == 'CODEX_LOCAL' and wire_id is not None)):
        raise ValueError('Missing exact active request, schema and response attribution')
    def unique_fields(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError('Duplicate provider response field')
            result[key] = item
        return result
    def reject_nonfinite(value):
        raise ValueError('Nonfinite provider response value')
    provider_response = json.loads(raw_response_bytes, object_pairs_hook=unique_fields,
                                   parse_constant=reject_nonfinite)
    value = response_object(provider_response) if execution_mode == 'LIVE' else provider_response
    if not isinstance(value, dict) or set(value) != {'hypothesis', 'evidence', 'delta'}:
        raise ValueError('Expected one bounded same-direction proposal')
    hypothesis, evidence, delta = value['hypothesis'], value['evidence'], value['delta']
    if not isinstance(hypothesis, str) or not 1 <= len(hypothesis.strip()) <= 1200:
        raise ValueError('A bounded hypothesis is required')
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 12:
        raise ValueError('Expected bounded aggregate evidence')
    for fact in evidence:
        if (not isinstance(fact, dict) or set(fact) != {'path', 'value'}
                or not isinstance(fact['path'], str) or fact['path'] not in facts
                or type(fact['value']) not in (int, float)
                or not math.isfinite(fact['value']) or fact['value'] != facts[fact['path']]):
            raise ValueError('Active proposal referenced an unmeasured value')
    if not isinstance(delta, dict):
        raise ValueError('A typed candidate delta is required')
    inherited = parent['candidate']['change']
    direction = parent['direction']
    if direction == 'PROMPT':
        append = delta.get('append_instruction')
        original = inherited['prompt_addendum']
        if (set(delta) != {'append_instruction'} or not isinstance(append, str)
                or not 1 <= len(append.strip()) <= 700 or len(original) + len(append.strip()) + 2 > 2600
                or append.strip() in original
                or re.search(r'\d|https?://|\b(?:DEV\w*|QA\w*|Gold|dataset|case[_ -]?id)\b', append, re.I)
                or parent['candidate_id'] in append or parent['frozen_cohort_id'] in append):
            raise ValueError('Expected one new bounded dataset-independent instruction')
        change = {'prompt_addendum': original + '\n\n' + append.strip()}
    elif parent['candidate']['arm'] == 'PARAMETER':
        from f5_isolated_host import validate_parameter_change
        validate_parameter_change(delta, inherited)
        change = dict(delta)
    else:
        if (set(delta) != {'top_k'} or type(delta['top_k']) is not int
                or not 1 <= delta['top_k'] <= 100 or delta['top_k'] == inherited['top_k']):
            raise ValueError('Expected only a changed inherited integer top_k in [1,100]')
        change = dict(delta)
    identity = digest(canonical([parent_sha256, request_sha256, raw_response_sha256, change]))
    candidate = {'candidate_id': f'F5-{direction}-CHILD-{identity[:12]}',
        'arm': parent['candidate']['arm'], 'parent_id': parent['candidate_id'],
        'base_configuration_fingerprint': parent['candidate']['base_configuration_fingerprint'],
        'change': change, 'proposal_provenance': {
            'source': 'NATIVE_F5_ACTIVE_DESCENDANT_PROPOSER', 'hypothesis': hypothesis,
            'evidence': evidence, 'proposed_delta': delta, 'model': MODEL,
            'parent_artifact_sha256': parent_sha256,
            'parent_candidate_sha256': parent['candidate_sha256'],
            'parent_selection_sha256': parent['selection_sha256'],
            'parent_assessment_sha256': parent['assessment_sha256'],
            'frozen_cohort_id': parent['frozen_cohort_id'],
            'feedback_priority': parent['feedback_priority'],
            'request_sha256': request_sha256, 'response_schema_sha256': response_schema_sha256,
            'response_sha256': raw_response_sha256, 'wire_id': wire_id,
            'execution_admission': 'separate native descendant evaluation required'}}

    if execution_mode == 'CODEX_LOCAL':
        provenance = candidate['proposal_provenance']
        provenance.pop('model')
        provenance.pop('wire_id')
        provenance.update(execution_mode='CODEX_LOCAL', author='Codex')
    return candidate


def check_active_operator_authorization(path, pin, request_sha256, parent_sha256):
    """Require externally supplied, byte-pinned approval for exactly one request."""
    approval = pinned_json(path, pin)
    expected = {'schema': 'F5_ACTIVE_DESCENDANT_SINGLE_SEND_V1', 'approved': True,
                'request_sha256': request_sha256, 'parent_artifact_sha256': parent_sha256,
                'max_new_model_calls': 1}
    if (approval != expected or type(approval.get('approved')) is not bool
            or type(approval.get('max_new_model_calls')) is not int):
        raise ValueError('Explicit approval must bind exact request and selected parent artifact')


def active_ledger(path):
    if path is None:
        raise ValueError('Live descendant requires the existing cumulative ledger')
    supplied = Path(path)
    if supplied.is_symlink() or supplied.resolve() != ACTIVE_LEDGER.resolve() or not supplied.is_file():
        raise ValueError('Live descendant requires the existing cumulative ledger')
    return supplied.resolve()


def run_active(parent_path, parent_sha256, output_dir, ledger_path=None, *, run_live=False,
        sender=None, authorization=None, operator_authorization=None,
        operator_authorization_sha256=None, transport_metadata=None):
    """Prepare offline by default; send at most once through the original metered ledger."""
    if not run_live:
        return prepare_active_descendant_request(parent_path, parent_sha256, output_dir)
    _, _, body, _ = active_descendant_request_data(parent_path, parent_sha256)
    request_sha256 = digest(canonical(body))
    check_active_operator_authorization(operator_authorization, operator_authorization_sha256,
                                        request_sha256, parent_sha256)
    ledger_file = active_ledger(ledger_path)
    if not callable(sender) or not isinstance(authorization, str) or not authorization:
        raise ValueError('Live descendant requires an authorized sender')
    import httpx
    from f5_provider_receipts import ReceiptLedger, RouteBinding, Rates
    from f5_wire_transport import MeteredWire

    # Preserve precisely the same prepared bytes and parent admission audit in both modes.
    receipt = prepare_active_descendant_request(parent_path, parent_sha256, output_dir)
    target = Path(output_dir)
    if receipt['request_sha256'] != request_sha256:
        raise ValueError('Selected parent changed while preparing the authorized request')
    raw = (target / 'request.json').read_bytes()
    private = private_response_directory(target)
    ledger = ReceiptLedger(ledger_file, bindings=[RouteBinding(MODEL, ENDPOINT, DESTINATION,
                         'gpt_judge', Rates('0.50', '1'))])
    before = ledger.snapshot()
    wire = MeteredWire(ledger, input_bounds={MODEL: INPUT_BOUND},
                       authorizations={MODEL: authorization})
    request = httpx.Request('POST', ENDPOINT, headers={'Authorization': authorization,
                            'Content-Type': 'application/json'}, content=raw)
    receipt.update(mode='LIVE', status='UNKNOWN', wire_id=uuid4().hex,
        operator_authorization_sha256=operator_authorization_sha256,
        ledger_path=str(ledger_file), transport=transport_metadata)
    write_json(target / 'send-intent.json', receipt)
    write_json(target / 'budget-before.json', before)
    # Claims survive crashes, failed calls and new output directories. Never release them.
    claim_root = ledger_file.parent / (ledger_file.name + '.active-descendant-claims')
    claim_root.mkdir(exist_ok=True)
    with (claim_root / (request_sha256 + '.json')).open('x', encoding='utf-8') as claim:
        claim.write(canonical({'request_sha256': request_sha256, 'wire_id': receipt['wire_id'],
            'parent_artifact_sha256': parent_sha256,
            'operator_authorization_sha256': operator_authorization_sha256}).decode())
        claim.flush()
        os.fsync(claim.fileno())
    child = None
    try:
        response = wire.send(sender, request, wire_id=receipt['wire_id'], model=MODEL,
                             endpoint=ENDPOINT, destination=DESTINATION)
        try:
            response.read()
            receipt['http_status'] = response.status_code
            receipt['private_response'] = retain_response(private, 'proposer-response.json', response.content)
            receipt['response_sha256'] = digest(response.content)
            if response.status_code != 200:
                raise ValueError('Non-success native active descendant response')
            child = validate_active_descendant_response(parent_path, parent_sha256, response.content,
                request_sha256=request_sha256, response_schema_sha256=receipt['response_schema_sha256'],
                raw_response_sha256=receipt['response_sha256'], wire_id=receipt['wire_id'])
        finally:
            response.close()
    except Exception as exc:
        receipt.update(status='INVALID_OR_TECHNICAL_UNKNOWN', error_type=type(exc).__name__)
    finally:
        after = ledger.snapshot()
        rows = [row for row in after['receipts'] if row['wire_id'] == receipt['wire_id']]
        receipt.update(ledger_receipts=rows, new_wire_count=len(rows), observations=wire.observations)
        write_json(target / 'budget-after.json', after)
        settled = (len(rows) == 1 and rows[0]['status'] == 'ok'
            and rows[0]['request_sha256'] == request_sha256 and rows[0]['usage'] is not None
            and len(wire.observations) == 1 and wire.observations[0]['status'] == 'ok'
            and wire.observations[0]['model_match'] == 'MATCH'
            and wire.observations[0]['response_sha256'] == receipt.get('response_sha256'))
        if child is not None and settled and receipt['status'] == 'UNKNOWN':
            write_json(target / 'child-candidate.json', child)
            receipt['status'] = 'NATIVE_ACTIVE_CHILD_VALIDATED'
        else:
            receipt['status'] = 'INVALID_OR_TECHNICAL_UNKNOWN'
        # Offline receipt is immutable; the separate final audit replaces no existing evidence.
        write_json(target / 'live-audit-receipt.json', receipt)
        os.replace(target / 'live-audit-receipt.json', target / 'audit-receipt.json')
    return receipt


def check_parent(parent, base_request):
    candidate = parent['candidate']
    direction = parent['direction']
    if (direction not in ROLE or candidate['arm'] != direction
            or candidate['candidate_id'] != parent['candidate_id']
            or candidate['parent_id'] != PARENT_ID
            or not re.fullmatch(r'[0-9a-f]{64}', parent.get('candidate_sha256', ''))
            or not re.fullmatch(r'[0-9a-f]{64}', parent.get('selection_sha256', ''))):
        raise ValueError('Expected a pinned initial development parent')
    return validate_candidate(candidate, base_request)


def request_body(parent, base_request):
    change = check_parent(parent, base_request)
    result = parent['assessment_result']
    metrics = parent['aggregate_metrics']
    quality = result['quality_effects']
    search = metrics['qrel']['search']
    aggregates = {
        **{key:result[key] for key in ('valid_pairs','grade_wins','grade_losses','grade_ties')},
        'complete_correct_rate':quality['complete_correct']['candidate_mean'],
        'core_correct_rate':quality['core_correct']['candidate_mean'],
        'search_recall':(search['means'] or {}).get('recall'),
        'search_precision':(search['means'] or {}).get('precision'),
        'qrel_cases':search['denominator'],
        'mean_without_slowest_s':metrics['qa_latency']['mean_without_slowest_s'],
        'input_tokens_known':metrics['provider_usage']['input_tokens'],
        'output_tokens_known':metrics['provider_usage']['output_tokens'],
    }
    facts = {key: aggregates[key] for key in METRICS
             if type(aggregates.get(key)) in (int, float) and math.isfinite(aggregates[key])}
    if facts.get('valid_pairs', 0) < 54:
        raise ValueError('Insufficient verified development parent data')
    return {
        'model': MODEL, 'store': False, 'reasoning': {'effort': 'max'},
        'max_output_tokens': MAX_OUTPUT_TOKENS,
        'input': [{'role':'system','content':ROLE[parent['direction']]},
                  {'role':'user','content':canonical({'parent_change':change,'facts':facts}).decode()}],
    }, facts


def derive(parent, provider_response, base_request, *, raw_response_sha256, request_sha256, wire_id):
    body, facts = request_body(parent, base_request)
    if (digest(canonical(body)) != request_sha256
            or not re.fullmatch(r'[0-9a-f]{64}', raw_response_sha256)
            or not isinstance(wire_id, str) or not wire_id):
        raise ValueError('Missing exact native proposal request/response attribution')
    value = response_object(provider_response)
    if not isinstance(value, dict) or set(value) != {'hypothesis','evidence','delta'}:
        raise ValueError('Expected one bounded same-direction proposal')
    hypothesis = value['hypothesis']
    if not isinstance(hypothesis, str) or not 1 <= len(hypothesis.strip()) <= 1200:
        raise ValueError('A bounded hypothesis is required')
    evidence = value['evidence']
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 12:
        raise ValueError('Expected bounded aggregate evidence')
    allowed = flat_facts(facts)
    for fact in evidence:
        if (not isinstance(fact, dict) or set(fact) != {'path','value'}
                or not isinstance(fact['path'], str) or fact['path'] not in allowed
                or type(fact['value']) not in (int, float) or fact['value'] != allowed[fact['path']]):
            raise ValueError('Native proposal referenced an unmeasured value')
    delta = value['delta']
    if not isinstance(delta, dict):
        raise ValueError('A typed candidate delta is required')
    inherited = parent['candidate']['change']
    direction = parent['direction']
    if direction == 'PROMPT':
        append = delta.get('append_instruction')
        original = inherited['prompt_addendum']
        if (set(delta) != {'append_instruction'} or not isinstance(append, str)
                or not 1 <= len(append.strip()) <= 700 or len(original) + len(append) + 2 > 2600
                or append.strip() in original
                or re.search(r'\d|https?://|\b(?:DEV\w*|QA\w*|Gold|dataset|case[_ -]?id)\b', append, re.I)):
            raise ValueError('Expected one new bounded dataset-independent instruction')
        change = {'prompt_addendum': original+'\n\n'+append.strip()}
    else:
        from f5_isolated_host import validate_parameter_change
        validate_parameter_change(delta, inherited)
        validate_parameter_change(delta, base_request)
        change = dict(delta)
    identity = digest(canonical([parent['selection_sha256'], raw_response_sha256, change]))
    return {'candidate_id':f'F5-{direction}-CHILD-{identity[:12]}', 'arm':direction,
            'parent_id':parent['candidate_id'], 'base_configuration_fingerprint':BASE_FINGERPRINT,
            'change':change,
            'proposal_provenance':{'source':'NATIVE_F5_DESCENDANT_PROPOSER','hypothesis':hypothesis,
                'evidence':evidence,'parent_candidate_sha256':parent['candidate_sha256'],
                'parent_selection_sha256':parent['selection_sha256'],'proposed_delta':delta,
                'model':MODEL,'request_sha256':request_sha256,'response_sha256':raw_response_sha256,
                'wire_id':wire_id}}


def run_selection(parent, base_request, target, ledger_path, *, run_live=False, sender=None, authorization=None):
    body, _ = request_body(parent, base_request)
    raw = canonical(body)
    target = Path(target)
    if run_live and (not callable(sender) or not authorization or not Path(ledger_path).is_file()):
        raise ValueError('Live proposer requires an authorized sender and the existing budget ledger')
    target.mkdir(parents=True, exist_ok=False)
    intent = {'role':'F5_DESCENDANT_PROPOSER','parent_id':parent['candidate_id'],
              'parent_candidate_sha256':parent['candidate_sha256'],
              'parent_selection_sha256':parent['selection_sha256'],'direction':parent['direction'],
              'request_sha256':digest(raw),'request_bytes':len(raw),'model':MODEL,'reasoning':'max',
              'max_output_tokens':MAX_OUTPUT_TOKENS,'store':False,'status':'PREPARED_NO_SEND','new_wire_count':0}
    if not run_live:
        write_json(target/'audit-receipt.json', intent)
        return intent
    import httpx
    from f5_provider_receipts import ReceiptLedger, RouteBinding, Rates
    from f5_wire_transport import MeteredWire

    private = private_response_directory(target)
    ledger = ReceiptLedger(ledger_path, bindings=[RouteBinding(MODEL, ENDPOINT, DESTINATION,
                         'gpt_judge', Rates('0.50','1'))])
    wire = MeteredWire(ledger, input_bounds={MODEL:INPUT_BOUND}, authorizations={MODEL:authorization})
    request = httpx.Request('POST', ENDPOINT,headers={'Authorization':authorization,
                            'Content-Type':'application/json'},content=raw)
    intent.update(wire_id=uuid4().hex,status='UNKNOWN')
    write_json(target/'send-intent.json', intent)
    try:
        response = wire.send(sender, request, wire_id=intent['wire_id'],model=MODEL,
                             endpoint=ENDPOINT,destination=DESTINATION)
        try:
            response.read()
            intent['http_status'] = response.status_code
            intent['private_response'] = retain_response(private,'proposer-response.json',response.content)
            intent['response_sha256'] = digest(response.content)
            if response.status_code != 200:
                raise ValueError('Non-success native proposal response')
            child = derive(parent,response.json(),base_request,
                           raw_response_sha256=intent['response_sha256'],
                           request_sha256=intent['request_sha256'],wire_id=intent['wire_id'])
            write_json(target/'child-candidate.json',child)
            intent['status'] = 'NATIVE_CHILD_VALIDATED'
        finally:
            response.close()
    except Exception as exc:
        intent['status'] = 'INVALID_OR_TECHNICAL_UNKNOWN'
        intent['error_type'] = type(exc).__name__
    finally:
        receipts = [row for row in ledger.snapshot()['receipts'] if row['wire_id']==intent['wire_id']]
        intent.update(ledger_receipts=receipts,new_wire_count=len(receipts))
        write_json(target/'audit-receipt.json',intent)
    return intent


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--active', action='store_true', required=True)
    parser.add_argument('--parent', required=True)
    parser.add_argument('--parent-sha256', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--ledger')
    parser.add_argument('--run-live', action='store_true')
    parser.add_argument('--operator-authorization')
    parser.add_argument('--operator-authorization-sha256')
    parser.add_argument('--key-file', default='D:/RAG knowledge/config/runtime-secrets.env')
    args = parser.parse_args(argv)
    options = dict(parent_path=args.parent, parent_sha256=args.parent_sha256,
                   output_dir=args.output_dir, ledger_path=args.ledger)
    if args.run_live:
        # Validate request approval and ledger before touching credentials or transport.
        _, _, body, _ = active_descendant_request_data(args.parent, args.parent_sha256)
        check_active_operator_authorization(args.operator_authorization,
            args.operator_authorization_sha256, digest(canonical(body)), args.parent_sha256)
        active_ledger(args.ledger)
        import httpx
        from f5_judge_runner import read_authorization, trusted_proxy
        proxy = trusted_proxy(os.environ)
        authorization = read_authorization(args.key_file)
        with httpx.Client(transport=httpx.HTTPTransport(proxy=proxy, retries=0), trust_env=False,
                          follow_redirects=False, timeout=httpx.Timeout(180)) as client:
            receipt = run_active(**options, run_live=True, sender=client.send, authorization=authorization,
                operator_authorization=args.operator_authorization,
                operator_authorization_sha256=args.operator_authorization_sha256,
                transport_metadata={'mode': 'LOOPBACK_PROXY' if proxy else 'DIRECT',
                                    'proxy_sha256': digest(proxy.encode()) if proxy else None})
    else:
        receipt = run_active(**options)
    print(receipt['mode'] + ': ' + receipt['status'])
    return 0 if receipt['status'] in {'PREPARED_NO_SEND', 'NATIVE_ACTIVE_CHILD_VALIDATED'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
