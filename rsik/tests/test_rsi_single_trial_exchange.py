"""Isolated file exchange regression; no live grade or ledger access."""
import json
from pathlib import Path

import pytest

from rsik.codex_replay import retain
from scripts.rsi_single_trial_exchange import exchange


def packet(stage, number, trials):
    root = stage / 'codex-judge/blind-batches'
    root.mkdir(parents=True, exist_ok=True)
    rows = [{'trial': trial, 'messages': [{'role': 'user', 'content': 'Blind grading fixture.'}]}
            for trial in trials]
    retain(root / f'blind-{number:03}.private.json', rows)
    return rows


def score(review, filename_trial, **overrides):
    lane = 1 + int(filename_trial[:8], 16) % 3
    path = review / f'lane-{lane}/score-{filename_trial}.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {'trial': filename_trial, 'verdict': 'COMPLETE_CORRECT', 'reason': 'Supported by supplied evidence.'}
    value.update(overrides)
    path.write_text(json.dumps(value), encoding='utf-8')
    return path


def test_exchange_publishes_only_one_opaque_task_per_trial_and_commits_complete_batch(tmp_path):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    trials = ['0' * 32, '1' * 32, '2' * 32]
    rows = packet(stage, 1, trials)
    first = exchange(stage, review)
    assert first['pending_batches'] == [1]
    assert first['committed_batches'] == []
    tasks = sorted(review.glob('lane-*/task-*.json'))
    assert len(tasks) == 3
    for row in rows:
        trial = row['trial']
        lane = 1 + int(trial[:8], 16) % 3
        path = review / f'lane-{lane}/task-{trial}.json'
        assert json.loads(path.read_bytes()) == row
        assert set(json.loads(path.read_bytes())) == {'trial', 'messages'}
        score(review, trial)
    result = exchange(stage, review)
    assert result['committed_batches'] == [1]
    output = stage / 'codex-judge/blind-batches/blind-001-grades.private.json'
    previous = output.read_bytes()
    assert [row['trial'] for row in json.loads(previous)] == trials
    assert exchange(stage, review) == result
    assert output.read_bytes() == previous


def test_swapped_trial_is_rejected_while_healthy_batch_commits_and_partial_waits(tmp_path):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    a, b, c, d = [str(index) * 32 for index in range(4)]
    packet(stage, 1, [a])
    packet(stage, 2, [b])
    packet(stage, 3, [c, d])
    exchange(stage, review)
    rejected = score(review, a, trial=b)
    score(review, b)
    score(review, c)
    original = rejected.read_bytes()
    result = exchange(stage, review)
    assert result['rejected_trials'] == [a]
    assert result['committed_batches'] == [2]
    assert result['pending_batches'] == [1, 3]
    assert rejected.read_bytes() == original
    assert not (stage / 'codex-judge/blind-batches/blind-001-grades.private.json').exists()
    assert not (stage / 'codex-judge/blind-batches/blind-003-grades.private.json').exists()


@pytest.mark.parametrize('change', ['task', 'packet', 'stage'])
def test_tampered_retained_artifact_or_stage_binding_fails(tmp_path, change):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    trial = 'a' * 32
    packet(stage, 1, [trial])
    exchange(stage, review)
    if change == 'stage':
        other = tmp_path / 'other'
        packet(other, 1, [trial])
        stage = other
    else:
        target = (next(review.glob('lane-*/task-*.json')) if change == 'task' else
                  stage / 'codex-judge/blind-batches/blind-001.private.json')
        value = json.loads(target.read_bytes())
        row = value if change == 'task' else value[0]
        row['messages'][0]['content'] = 'Changed retained content.'
        target.write_text(json.dumps(value), encoding='utf-8')
    with pytest.raises(ValueError, match='Conflicting retained artifact'):
        exchange(stage, review)


def test_existing_committed_grades_are_never_replaced(tmp_path):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    trial = 'b' * 32
    packet(stage, 1, [trial])
    exchange(stage, review)
    score(review, trial)
    exchange(stage, review)
    output = stage / 'codex-judge/blind-batches/blind-001-grades.private.json'
    previous = output.read_bytes()
    score(review, trial, verdict='INCORRECT')
    with pytest.raises(ValueError, match='Conflicting retained artifact'):
        exchange(stage, review)
    assert output.read_bytes() == previous


@pytest.mark.parametrize('malformation', ['extra', 'verdict', 'blank', 'list', 'duplicate'])
def test_invalid_score_schema_is_reported_and_preserved(tmp_path, malformation):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    trial = 'c' * 32
    packet(stage, 1, [trial])
    exchange(stage, review)
    path = score(review, trial)
    value = json.loads(path.read_bytes())
    if malformation == 'extra':
        value['qid'] = 'not-allowed'
    elif malformation == 'verdict':
        value['verdict'] = 'GUESS'
    elif malformation == 'blank':
        value['reason'] = ' '
    elif malformation == 'list':
        value = [value]
    if malformation == 'duplicate':
        raw = '{"trial":"' + trial + '","trial":"' + trial + '","verdict":"UNKNOWN","reason":"Missing"}'
    else:
        raw = json.dumps(value)
    path.write_text(raw, encoding='utf-8')
    result = exchange(stage, review)
    assert result['rejected_trials'] == [trial]
    assert result['committed_batches'] == []
    assert path.read_text(encoding='utf-8') == raw


def test_duplicate_trial_across_batches_is_rejected_before_publication(tmp_path):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    packet(stage, 1, ['d' * 32])
    packet(stage, 2, ['d' * 32])
    with pytest.raises(ValueError, match='unique opaque'):
        exchange(stage, review)
    assert not list(review.glob('lane-*/task-*.json'))


def test_symlink_escape_is_rejected(tmp_path):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    packet(stage, 1, ['0' * 32])
    review.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    try:
        (review / 'lane-1').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Host does not permit creating symbolic links')
    with pytest.raises(ValueError, match='symlinks or junctions'):
        exchange(stage, review)
    assert list(outside.iterdir()) == []


def test_redirected_score_is_rejected_without_blocking_another_batch(tmp_path, monkeypatch):
    stage, review = tmp_path / 'stage', tmp_path / 'review'
    a, b = '0' * 32, '1' * 32
    packet(stage, 1, [a])
    packet(stage, 2, [b])
    exchange(stage, review)
    rejected = score(review, a)
    score(review, b)
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda path: path == rejected or original(path))
    result = exchange(stage, review)
    assert result['rejected_trials'] == [a]
    assert result['committed_batches'] == [2]
