"""Offline nested DEV binding. Private questions/Gold stay in memory; CLI emits hashes only."""
from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, field
import io
import json
from pathlib import Path

from f5_judge_inputs import (ARCHIVE_CSV, FrozenCase, FrozenDev20, InputValidationError,
                             build_judge_input, canonical, digest, load_frozen_dev20, require)

PHASES = (20, 60, 200)


def pinned_bytes(path, expected_sha256):
    raw = Path(path).read_bytes()
    require(isinstance(expected_sha256, str) and len(expected_sha256) == 64,
            'SHA256 pin required')
    require(digest(raw) == expected_sha256, 'input SHA256 mismatch')
    return raw


def safe_json(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        raise InputValidationError('invalid JSON input') from None


@dataclass(frozen=True)
class PreparedCase:
    case: FrozenCase = field(repr=False)
    ordinal: int
    first_stage: int
    review_required: bool

    def runtime_input(self):
        """Question-only metadata for a future runtime; Gold never enters this object."""
        return {'kind': 'runtime_question', 'item_id': self.case.item_id,
                'index': self.case.index, 'language': self.case.language,
                'question': self.case.question}

    def local_judge_reference(self):
        return {'kind': 'local_judge_reference', 'item_id': self.case.item_id,
                'question': self.case.question, 'gold': self.case.gold,
                'gold_is_source_evidence': False,
                'review_required': self.review_required,
                'scoring_status': 'REVIEW_REQUIRED' if self.review_required else 'UNSCORED'}

    def public_receipt(self):
        return {'item_id': self.case.item_id, 'source_index': self.case.index,
                'ordinal': self.ordinal, 'first_stage': self.first_stage,
                'review_required': self.review_required,
                'scoring_status': 'REVIEW_REQUIRED' if self.review_required else 'UNSCORED',
                'runtime_input_sha256': digest(canonical(self.runtime_input())),
                'local_judge_reference_sha256': digest(canonical(self.local_judge_reference()))}


class NestedPanels:
    def __init__(self, cases, metadata):
        self.cases = tuple(cases)
        self.metadata = metadata

    def prepare(self, expected_phase=60):
        require(type(expected_phase) is int and expected_phase in PHASES, 'unsupported phase')
        reuse = tuple(c for c in self.cases if c.first_stage < expected_phase)
        addon = tuple(c for c in self.cases if c.first_stage == expected_phase)
        return PreparedPanel(expected_phase, reuse, addon, self.metadata)


@dataclass(frozen=True)
class PreparedPanel:
    phase: int
    reused_cases: tuple = field(repr=False)
    addon_cases: tuple = field(repr=False)
    metadata: dict

    def runtime_inputs(self):
        return tuple(c.runtime_input() for c in self.addon_cases)

    def local_judge_references(self):
        return tuple(c.local_judge_reference() for c in self.addon_cases)

    def public_receipt(self):
        return {**self.metadata, 'phase': self.phase, 'status': 'PREPARED_OFFLINE_ONLY',
                'reused_count': len(self.reused_cases), 'addon_count': len(self.addon_cases),
                'panel_count': len(self.reused_cases) + len(self.addon_cases),
                'reused_item_ids': [c.case.item_id for c in self.reused_cases],
                'addon_cases': [c.public_receipt() for c in self.addon_cases],
                'historical_fixed_context_replay_is_exact_full_chain_baseline': False,
                'full_chain_baseline_status': 'MEASUREMENT_OR_PINNED_RUNTIME_AUDIT_REQUIRED',
                'model_calls': 0, 'raw_dataset_copied': False}


def load_nested_panels(manifest_path, *, expected_manifest_sha256,
                       archive_csv=ARCHIVE_CSV, expected_source_sha256,
                       dev20_selection_path=None, expected_dev20_sha256=None,
                       current_e_receipts=None):
    """Validate all 200 before preparing any stage; receipt mapping is path -> SHA256."""
    manifest_raw = pinned_bytes(manifest_path, expected_manifest_sha256)
    manifest = safe_json(manifest_raw)
    require(manifest.get('status') == 'NESTED_DEVELOPMENT_PANELS_FROZEN_MEASUREMENT_PENDING',
            'unexpected manifest status')
    require(manifest.get('larger_dev200_is_independent_holdout') is False,
            'nested development holdout declaration missing')
    require(manifest.get('paid_calls_added') == 0, 'unexpected manifest activity')
    source_raw = pinned_bytes(archive_csv, expected_source_sha256)
    require(digest(source_raw) == manifest.get('population_sha256'), 'population pin mismatch')
    try:
        source = list(csv.DictReader(io.StringIO(source_raw.decode('utf-8-sig'), newline='')))
        selected = manifest['rows']
        require(len(source) == len(selected) == 200, 'expected 200 rows')
        require(len({r['item_id'] for r in source}) == 200 and
                len({r['item_id'] for r in selected}) == 200, 'duplicate identity')
        require([int(row['index']) for row in source] == list(range(200)),
                'source order mismatch')
        require({row['source_index'] for row in selected} == set(range(200)),
                'source mapping not bijective')
        cases = []
        for offset, row in enumerate(selected):
            phase = 20 if offset < 20 else 60 if offset < 60 else 200
            require(type(row['source_index']) is int and type(row['ordinal']) is int and
                    row['ordinal'] == offset + 1 and type(row['first_stage']) is int and
                    row['first_stage'] == phase, 'nested phase or ordinal mismatch')
            original = source[row['source_index']]
            require(original['item_id'] == row['item_id'] and
                    original['language'] == row['language'] and row['language'] in ('zh', 'en'),
                    'source identity mapping mismatch')
            require(original['source_or_gold_issue'] in ('True', 'False') and
                    type(row['historical_gold_or_source_flag']) is bool and
                    row['historical_gold_or_source_flag'] == (original['source_or_gold_issue'] == 'True'),
                    'review flag mapping mismatch')
            require(row.get('current_e_baseline_status') ==
                    ('EXACT_20_ALREADY_ARCHIVED' if phase == 20 else 'MATCH_REQUIRED'),
                    'unexpected baseline status')
            require(original['question'].strip() and original['gold'].strip(), 'empty question or Gold')
            case = FrozenCase(original['item_id'], int(original['index']), original['language'],
                              original['question'], original['gold'])
            cases.append(PreparedCase(case, offset + 1, phase,
                                      row['historical_gold_or_source_flag']))
        for phase in PHASES:
            members = [c for c in cases if c.first_stage <= phase]
            panel = manifest['panels'][str(phase)]
            languages = {lang: sum(c.case.language == lang for c in members) for lang in ('zh', 'en')}
            flags = sum(c.review_required for c in members)
            require(len(members) == phase and languages == {'zh': phase // 2, 'en': phase // 2}
                    and panel['languages'] == languages, 'panel language or size mismatch')
            require(flags == (12 if phase == 200 else 0) and
                    panel['historical_gold_or_source_flags'] == flags, 'panel review count mismatch')
    except (KeyError, TypeError, IndexError, UnicodeError, ValueError) as error:
        if isinstance(error, InputValidationError):
            raise
        raise InputValidationError('malformed nested source or manifest') from None
    require(dev20_selection_path is not None and expected_dev20_sha256 is not None,
            'pinned DEV20 selection required for identity reuse')
    require(expected_dev20_sha256 == manifest.get('dev20_source_sha256'), 'DEV20 selection pin mismatch')
    frozen20 = load_frozen_dev20(dev20_selection_path,
                               expected_selection_sha256=expected_dev20_sha256, archive_csv=archive_csv)
    require(tuple(c.case for c in cases[:20]) == frozen20.cases, 'first20 selection identity mismatch')
    receipt_ids = []
    for path, pin in (current_e_receipts or {}).items():
        raw = pinned_bytes(path, pin)
        receipt = safe_json(raw)
        require(receipt.get('evidence_mode') == 'LIVE_METERED' and receipt.get('arm_id') == 'BASELINE',
                'receipt is not live E baseline')
        built = build_judge_input(frozen20, raw, expected_case_receipt_sha256=pin)
        receipt_ids.append(built['public_receipt']['item_id'])
    require(not receipt_ids or (len(receipt_ids) == len(set(receipt_ids)) == 20 and
            set(receipt_ids) == {c.case.item_id for c in cases[:20]}),
            'current E receipts must cover exact first20 once')
    return NestedPanels(cases, {'manifest_sha256': digest(manifest_raw),
                               'source_sha256': digest(source_raw),
                               'dev20_selection_sha256': expected_dev20_sha256,
                               'population_count': 200, 'review_required_population_count': 12,
                               'current_e_receipt_identity_count': len(receipt_ids),
                               'current_e_receipt_identity_verified': bool(receipt_ids),
                               'larger_dev200_is_independent_holdout': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--source-csv', type=Path, default=ARCHIVE_CSV)
    parser.add_argument('--source-sha256', required=True)
    parser.add_argument('--dev20-selection', type=Path, required=True)
    parser.add_argument('--dev20-sha256', required=True)
    parser.add_argument('--phase', type=int, choices=PHASES, default=60)
    args = parser.parse_args()
    try:
        frozen = load_nested_panels(args.manifest, expected_manifest_sha256=args.manifest_sha256,
                                   archive_csv=args.source_csv, expected_source_sha256=args.source_sha256,
                                   dev20_selection_path=args.dev20_selection,
                                   expected_dev20_sha256=args.dev20_sha256)
        print(json.dumps(frozen.prepare(args.phase).public_receipt(), ensure_ascii=False))
    except (InputValidationError, OSError):
        parser.exit(2, 'nested panel binding validation failed; no private inputs emitted\n')


if __name__ == '__main__':
    main()
