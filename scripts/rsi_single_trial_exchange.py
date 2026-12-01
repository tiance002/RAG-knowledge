"""One-shot Windows-safe blind trial file exchange, without Jobs or model calls.

Run: python -m scripts.rsi_single_trial_exchange STAGE REVIEW_DIRECTORY
Repeat after graders publish lane-L/score-TRIAL.json. Only complete, validated
batches are committed; existing retained artifacts must match exactly.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from rsik.codex_replay import retain
from rsik.events import digest
from scripts.rsi_native_codex_batches import validate_blind_grades


TRIAL = re.compile(r'[0-9a-f]{32}')
BATCH = re.compile(r'blind-([0-9]{3,})\.private\.json')


def bound_path(root, relative):
    """Forbid redirected components, including Windows directory junctions."""
    path = root / relative
    current = root
    for part in Path(relative).parts:
        if part in ('..', '.'):
            raise ValueError('Exchange path must remain under its exact root')
        current = current / part
        if current.is_symlink() or getattr(current, 'is_junction', lambda: False)():
            raise ValueError('Exchange paths cannot traverse symlinks or junctions')
    if not path.resolve().is_relative_to(root):
        raise ValueError('Exchange path outside exact root')
    return path


def read_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def exchange(stage_path, review_dir):
    """Publish opaque tasks and assemble complete batches, without ledger access."""
    stage = Path(stage_path).resolve(strict=True)
    if not stage.is_dir():
        raise ValueError('Stage must be a directory')
    review = Path(review_dir).resolve()
    review.mkdir(parents=True, exist_ok=True)
    source = bound_path(stage, 'codex-judge/blind-batches')
    if not source.is_dir():
        raise ValueError('Native blind batch directory is unavailable')
    packets, assigned = [], set()
    for listed in sorted(source.glob('blind-*.private.json')):
        match = BATCH.fullmatch(listed.name)
        if match is None:
            continue
        if int(match[1]) < 1 or match[1] != f'{int(match[1]):03}':
            raise ValueError('Noncanonical blind batch number')
        path = bound_path(stage, 'codex-judge/blind-batches/' + listed.name)
        packet = read_json(path)
        if not isinstance(packet, list) or not 1 <= len(packet) <= 20:
            raise ValueError('Expected a nonempty bounded native blind packet')
        for row in packet:
            if (not isinstance(row, dict) or set(row) != {'trial', 'messages'}
                    or not isinstance(row['trial'], str) or TRIAL.fullmatch(row['trial']) is None
                    or row['trial'] in assigned or not isinstance(row['messages'], list)
                    or not row['messages']):
                raise ValueError('Expected unique opaque trials and messages only')
            assigned.add(row['trial'])
        packets.append((match[1], packet))

    # Keep stage/batch bindings outside grader lanes. Task files contain only
    # the original trial and messages, with no arm, question or batch labels.
    private = bound_path(review, '.exchange-private')
    private.mkdir(exist_ok=True)
    retain(bound_path(review, '.exchange-private/stage.json'), {'stage': str(stage)})
    result = {'published_trials': [], 'committed_batches': [], 'pending_batches': [],
              'rejected_trials': []}
    for number, packet in packets:
        retain(bound_path(review, f'.exchange-private/batch-{number}.json'),
               {'packet_sha256': digest(packet)})
        grades, invalid = [], False
        for row in packet:
            trial = row['trial']
            lane = 1 + int(trial[:8], 16) % 3
            lane_dir = bound_path(review, f'lane-{lane}')
            lane_dir.mkdir(exist_ok=True)
            retain(bound_path(review, f'lane-{lane}/task-{trial}.json'), row)
            result['published_trials'].append(trial)
            try:
                score = bound_path(review, f'lane-{lane}/score-{trial}.json')
                if not score.exists():
                    continue
                grade = read_json(score)
                validate_blind_grades({trial}, [grade])
            except (ValueError, OSError, TypeError):
                result['rejected_trials'].append(trial)
                invalid = True
                continue
            grades.append(grade)
        if invalid or len(grades) != len(packet):
            result['pending_batches'].append(int(number))
            continue
        validate_blind_grades({row['trial'] for row in packet}, grades)
        target = bound_path(stage, f'codex-judge/blind-batches/blind-{number}-grades.private.json')
        retain(target, grades)
        result['committed_batches'].append(int(number))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage_path', type=Path)
    parser.add_argument('review_dir', type=Path)
    args = parser.parse_args()
    print(json.dumps(exchange(args.stage_path, args.review_dir), indent=2))


if __name__ == '__main__':
    main()
