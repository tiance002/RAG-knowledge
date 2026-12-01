"""Source-linked ordinary-chat context selection; never a retriever or judge."""
import hashlib
from app.services.request_stage_timing import benchmark_timed
from pathlib import PurePath
from app.services import rsi_code_policy


def content_hash(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest() if isinstance(text, str) else None


def source_member(chunk, seed, relation, source_path=None):
    """Describe an actually selected DB chunk; unknown locators stay unknown."""
    is_seed = str(chunk.id) == str(seed.get('id'))
    metadata = dict(seed.get('source_metadata') or {}) if is_seed else {}
    if not is_seed and getattr(chunk, 'source_metadata_json', None):
        import json
        metadata = json.loads(chunk.source_metadata_json)
    elif not is_seed and source_path and PurePath(source_path).suffix.lower() in {'.xlsx', '.csv'}:
        from app.services.pdf_provenance import source_metadata
        metadata = source_metadata(source_path, chunk.content, chunk.page_number, chunk.content_type)
    # Office/TXT index page placeholders are not verified source pagination.
    page = chunk.page_number if PurePath(seed.get('file_name') or '').suffix.lower() == '.pdf' else None
    if page is not None:
        metadata['page'] = page
    elif 'page' in metadata:
        metadata['indexed_page_number'] = metadata.pop('page')
    return {
        'id': str(chunk.id), 'content': chunk.content, 'content_hash': content_hash(chunk.content),
        'file_id': chunk.file_id, 'file_name': seed.get('file_name', ''),
        'kb_id': seed.get('kb_id'), 'kb_name': seed.get('kb_name', ''),
        'page_number': page, 'indexed_page_number': chunk.page_number, 'source_metadata': metadata,
        'content_type': chunk.content_type, 'image_path': chunk.image_path,
        'heading_text': getattr(chunk, 'heading_text', None),
        'heading_level': getattr(chunk, 'heading_level', None),
        'chunk_type': getattr(chunk, 'chunk_type', None),
        'parent_id': getattr(chunk, 'parent_id', None), 'relation': 'seed' if is_seed else relation,
        'original_index': getattr(chunk, 'original_index', None),
    }


def _verified_members(row):
    group = row.get('context_group') or {}
    members = group.get('source_members') or []
    expected_group_id = row.get('context_group_id') or 'group:' + str(row.get('id'))
    if not members or group.get('context_group_id') != expected_group_id:
        return None
    if row.get('context_group_id'):
        # A group ID denotes its parent (or standalone seed), not a scored hit.
        identity = group.get('parent_chunk_id') or row.get('representative_child_id')
        if expected_group_id != 'group:' + str(identity):
            return None
        hit_children = row.get('hit_children')
        seed_ids = row.get('seed_child_ids')
        if not isinstance(hit_children, list) or not isinstance(seed_ids, list) or not seed_ids:
            return None
        for hit in hit_children:
            if (not isinstance(hit, dict) or not hit.get('id')
                    or hit.get('file_id') != row.get('file_id')
                    or hit.get('kb_id') != row.get('kb_id')
                    or hit.get('content_hash') != content_hash(hit.get('content'))):
                return None
        hit_ids = {hit['id'] for hit in hit_children}
        if (set(seed_ids) != hit_ids
                or set(group.get('seed_child_ids') or []) != hit_ids
                or set(group.get('seed_evidence_ids') or []) != hit_ids
                or row.get('representative_child_id') not in hit_ids
                or row.get('score_child_id') not in hit_ids):
            return None
    if group.get('original_expanded_hash') != content_hash(row.get('content', '')):
        return None
    for member in members:
        if (not isinstance(member, dict) or not member.get('id')
                or member.get('file_id') != row.get('file_id')
                or not isinstance(member.get('content'), str)
                or member.get('content_hash') != content_hash(member['content'])):
            return None
    if '\n'.join(m['content'] for m in members if m['content']) != row.get('content', ''):
        return None
    # A single original ID must not stand for conflicting source bytes/locations.
    identities = {}
    for m in members:
        identity = (m['content_hash'], m.get('file_id'), m.get('page_number'))
        if m['id'] in identities and identities[m['id']] != identity:
            return None
        identities[m['id']] = identity
    return members


@benchmark_timed('context_build')
def build_chat_context(results, format_citation, strategy='EXPANDED_CONTENT'):
    """Return real member citations and a body-free context diagnostic summary.

    ORIGINAL_CONTENT preserves the historical A arm. EXPANDED_CONTENT consumes
    only members annotated by the real expander, never inferred adjacent chunks.
    Missing provenance falls back to the known seed and reports UNKNOWN.
    No input clipping rule or token budget is added here.
    """
    if strategy not in ('ORIGINAL_CONTENT', 'EXPANDED_CONTENT'):
        raise ValueError('unsupported context strategy')
    from app.services.agent_workflow import evidence_text, generated_image_description_provenance
    citations, groups, changes = [], [], []
    delivered_by_id = {}
    omitted_images = omitted_expanded = mapping_unknown = False
    seed_ids, expanded_ids = [], []
    for row in results:
        seed = row.get('id')
        expanded = bool(row.get('is_expanded') or (row.get('metadata') or {}).get('is_expanded'))
        group = row.get('context_group') or {}
        actual_seeds = group.get('seed_evidence_ids') or [seed]
        for sid in actual_seeds:
            if sid and sid not in seed_ids:
                seed_ids.append(sid)
        members = _verified_members(row) if expanded else None
        group_id = (group.get('context_group_id') or 'group:' + str(seed)) if expanded else None
        if expanded:
            for m in members or []:
                if m['id'] not in actual_seeds and m['id'] not in expanded_ids:
                    expanded_ids.append(m['id'])
        mapping_status = ('UNKNOWN' if row.get('source_mapping_status') == 'UNKNOWN'
                          else 'VERIFIED' if not expanded or members is not None else 'UNKNOWN')
        mapping_unknown |= mapping_status == 'UNKNOWN'
        if expanded and strategy == 'EXPANDED_CONTENT' and members is not None:
            selected = members
            if mapping_status == 'VERIFIED':
                optional_positions = []
                first_source_pending = not citations
                for i, member in enumerate(members):
                    if first_source_pending:
                        text, has_image = evidence_text(member)
                        if member.get('id') and text and not has_image and member.get('content_type') != 'image':
                            first_source_pending = False
                        continue
                    if member['id'] not in actual_seeds and member.get('relation') == 'neighbor':
                        optional_positions.append(i)
                ordered = rsi_code_policy.order_candidates(
                    rsi_code_policy.order_context_builder,
                    [members[i] for i in optional_positions],
                    priority=lambda member: member.get('original_index'))
                selected = list(members)
                for i, member in zip(optional_positions, ordered):
                    selected[i] = member
        elif expanded:
            original = row.get('original_content')
            selected = [{**row, 'content': original}] if isinstance(original, str) and original.strip() else []
            omitted_expanded |= not bool(selected)
        else:
            selected = [row]
        member_ids = []
        for member in selected:
            text, has_image = evidence_text(member)
            has_image |= member.get('content_type') == 'image'
            omitted_images |= has_image
            mid = member.get('id')
            if not mid or not text or has_image:
                continue
            source_name = member.get('file_name') or row.get('file_name') or ''
            verified_page = member.get('page_number') if PurePath(source_name).suffix.lower() == '.pdf' else None
            if mid in delivered_by_id:
                existing = delivered_by_id[mid]
                if (existing['content'] != text or existing.get('fileId') != member.get('file_id')
                        or existing.get('page_number') != verified_page):
                    mapping_unknown = True
                    continue
                if group_id and group_id not in existing.get('context_group_ids', []):
                    existing.setdefault('context_group_ids', []).append(group_id)
                existing['seed_evidence_ids'] = list(dict.fromkeys(existing.get('seed_evidence_ids', []) + actual_seeds))
                member_ids.append(mid)
                continue
            mapped = {**row, **member}
            if expanded and (mid != seed or row.get('score_child_id', seed) != mid):
                # Group membership is not an independent retrieval/rerank score.
                mapped.update(score=None, rerank_score=None, vector_score=None, bm25_score=None)
            citation = {**format_citation(mapped, text), 'content': text,
                        'page_number': verified_page}
            description_provenance = generated_image_description_provenance(member)
            if description_provenance:
                citation.update(description_provenance, content_type='text',
                    source_content_hash=content_hash(member['content']),
                    evidence_rendering='model_generated_image_description_v1')
            if group_id and strategy == 'EXPANDED_CONTENT' and members is not None:
                citation.update(context_group_id=group_id, context_group_ids=[group_id],
                                seed_evidence_ids=actual_seeds, seed_child_ids=actual_seeds,
                                parent_chunk_id=group.get('parent_chunk_id') or member.get('parent_id'),
                                evidence_relation=member.get('relation', 'seed'),
                                content_hash=content_hash(text), source_mapping_status=mapping_status)
            citations.append(citation)
            delivered_by_id[mid] = citation
            member_ids.append(mid)
        if expanded:
            groups.append({
                'context_group_id': group_id, 'seed_evidence_ids': actual_seeds,
                'parent_chunk_id': group.get('parent_chunk_id'),
                'selected_parent_id': group.get('selected_parent_id'),
                'parent_selection': group.get('parent_selection'),
                'degradation_reason': group.get('degradation_reason'),
                'omitted_seed_ids': group.get('omitted_seed_ids', []),
                'expanded_evidence_ids': list(dict.fromkeys(m['id'] for m in members or [] if m['id'] not in actual_seeds)),
                'delivered_evidence_ids': list(dict.fromkeys(member_ids)),
                'source_members': [{k: m.get(k) for k in ('id', 'content_hash', 'file_id', 'page_number',
                    'parent_id', 'relation', 'original_index')} for m in members or []],
                'source_locations': [{'evidence_id': m['id'], 'page': m.get('page_number'),
                    'position': m.get('source_metadata') or {}} for m in members or []],
                'content_hash': content_hash(row.get('content', '')),
                'source_mapping_status': mapping_status,
                'truncation_status': group.get('truncation_status', 'UNKNOWN'),
            })
        changes.append({'candidate_id': seed,
            'reason_code': ('missing_source' if not selected else 'replaced_by_original_content' if expanded and strategy == 'ORIGINAL_CONTENT'
                            else 'source_mapping_unknown' if mapping_status == 'UNKNOWN' else None),
            'selected_content_sha256': content_hash(row.get('content', '')),
            'delivered_evidence_ids': list(dict.fromkeys(member_ids)),
            'delivered_content_sha256': (content_hash(delivered_by_id[member_ids[0]]['content']) if len(member_ids) == 1 else None),
            'used_original_content': bool(expanded and (strategy == 'ORIGINAL_CONTENT' or members is None)),
            'omitted_from_llm': not bool(member_ids)})
    context = '\n\n'.join(c['content'] for c in citations)
    summary = {
        'context_strategy': strategy, 'seed_evidence_ids': seed_ids,
        'expanded_evidence_ids': expanded_ids, 'delivered_evidence_ids': list(delivered_by_id),
        'context_groups': groups, 'context_group_count': len(groups),
        'context_char_count': len(context), 'content_hash': content_hash(context),
        'context_token_count': None, 'token_count_status': 'UNKNOWN',
        'token_count_method': 'model_tokenizer_not_configured',
        'truncation_status': ('SEED_OMITTED_OVER_LIMIT' if any(g['truncation_status'] == 'SEED_OMITTED_OVER_LIMIT' for g in groups) else 'CHAR_LIMIT_APPLIED' if any(g['truncation_status'] == 'CHAR_LIMIT_APPLIED' for g in groups)
                              else 'UNKNOWN' if any(g['truncation_status'] == 'UNKNOWN' for g in groups) else 'NOT_APPLIED'),
        'delivery_status': 'SELECTED_NOT_YET_SENT',
        'expansion_delivery_status': ('NOT_REQUESTED' if not groups else
            'OMITTED' if omitted_expanded else
            'SEED_ONLY' if strategy == 'ORIGINAL_CONTENT' or any(g['source_mapping_status'] == 'UNKNOWN' for g in groups) else
            'PARTIAL' if any(g['truncation_status'] != 'NOT_APPLIED' for g in groups) else 'DELIVERED'),
        'source_mapping_status': 'UNKNOWN' if mapping_unknown else 'VERIFIED',
        'omitted_images': omitted_images, 'omitted_expanded': omitted_expanded, 'changes': changes,
    }
    return citations, summary
