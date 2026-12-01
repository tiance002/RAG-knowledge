from dataclasses import replace

import pytest

from rsik.f5_direction_policy import (
    DIRECTIONS, DirectionRetirement, GateRecord, project_directions,
    UserFeedback, ValidatedObservation, select_schedule,
)


def admitted(candidate_id, parent_id='baseline', direction='PROMPT', **changes):
    record = GateRecord(candidate_id, parent_id, direction, 'ADMITTED', 'LIVE_METERED', 190, 'a' * 64)
    return replace(record, **changes)


def test_initial_has_one_slot_for_each_direction_and_only_baseline_parent():
    projection = project_directions('baseline', [])
    assert projection.active_directions == DIRECTIONS
    assert projection.qualified_parent_ids == ('baseline',)
    assert projection.retirements == projection.records == ()


def test_independent_directions_retire_only_on_their_exact_same_direction_chain():
    records = [admitted('p1'), admitted('c1', direction='CODE'),
               admitted('q1', direction='PARAMETER')]
    assert project_directions('baseline', records).active_directions == DIRECTIONS
    records.extend([admitted('c2', 'c1', 'CODE'), admitted('p2', 'p1'),
                    admitted('q2', 'q1', 'PARAMETER')])
    projection = project_directions('baseline', records)
    assert projection.active_directions == ()
    assert projection.qualified_parent_ids == ('baseline', 'p1', 'c1', 'q1', 'c2', 'p2', 'q2')
    assert projection.retirements == (
        DirectionRetirement('PROMPT', 'p1', 'p2'),
        DirectionRetirement('PARAMETER', 'q1', 'q2'),
        DirectionRetirement('CODE', 'c1', 'c2'),
    )
    assert projection.records == tuple(records)
    assert project_directions('baseline', records) == projection


def test_retired_parents_remain_eligible_for_other_directions():
    records = [admitted('p1'), admitted('p2', 'p1'), admitted('c1', 'p1', 'CODE')]
    projection = project_directions('baseline', records)
    assert projection.active_directions == ('PARAMETER', 'CODE')
    assert projection.qualified_parent_ids == ('baseline', 'p1', 'p2', 'c1')
    # A cross-direction child alone does not retire CODE, but its CODE child does.
    records.append(admitted('c2', 'c1', 'CODE'))
    assert project_directions('baseline', records).active_directions == ('PARAMETER',)


@pytest.mark.parametrize('verdict,evidence_mode', [
    ('UNKNOWN', 'LIVE_METERED'), ('REJECTED', 'LIVE_METERED'),
    ('UNKNOWN', 'SYNTHETIC'), ('FAILED', 'SYNTHETIC'),
])
def test_nonadmitted_records_preserve_diagnostics_without_eligibility_or_retirement(verdict, evidence_mode):
    diagnostic = admitted('diagnostic', 'p1', verdict=verdict, evidence_mode=evidence_mode, paired_cases=0)
    records = [admitted('p1'), diagnostic]
    projection = project_directions('baseline', records)
    assert projection.active_directions == DIRECTIONS
    assert projection.qualified_parent_ids == ('baseline', 'p1')
    assert projection.records == tuple(records)
    with pytest.raises(ValueError, match='already eligible exact parent'):
        project_directions('baseline', records + [admitted('child', 'diagnostic')])


@pytest.mark.parametrize('changes', [
    {'evidence_mode': 'SYNTHETIC'}, {'evidence_mode': 'REAL_REPLAY'},
    {'paired_cases': 189}, {'paired_cases': 201}, {'paired_cases': True},
    {'paired_cases': 190.0}, {'assessment_sha256': ''},
    {'assessment_sha256': 'A' * 64}, {'assessment_sha256': 'g' * 64},
    {'assessment_sha256': 'a' * 63}, {'assessment_sha256': None},
    {'direction': 'prompt'}, {'direction': None}, {'candidate_id': ''},
    {'candidate_id': ' p1'}, {'candidate_id': 'baseline'}, {'parent_id': ''},
    {'parent_id': 'p1'}, {'verdict': ''}, {'evidence_mode': None},
])
def test_invalid_canonical_records_and_admission_bindings_are_rejected(changes):
    with pytest.raises(ValueError):
        project_directions('baseline', [replace(admitted('p1'), **changes)])


@pytest.mark.parametrize('parent', ['unknown', 'later'])
def test_unknown_and_forward_parent_references_are_rejected(parent):
    with pytest.raises(ValueError, match='already eligible exact parent'):
        project_directions('baseline', [admitted('child', parent), admitted('later')])


def test_duplicate_diagnostic_ids_are_also_rejected():
    record = admitted('unknown', verdict='UNKNOWN')
    with pytest.raises(ValueError, match='duplicate'):
        project_directions('baseline', [record, record])


@pytest.mark.parametrize('baseline', ['', ' baseline', None])
def test_invalid_baseline_is_rejected(baseline):
    with pytest.raises(ValueError):
        project_directions(baseline, [])


def test_untyped_record_is_rejected():
    with pytest.raises(ValueError, match='canonical GateRecord'):
        project_directions('baseline', [{}])


def test_retirement_keeps_first_exact_chain_and_input_order_is_not_mutated():
    records = [admitted('p1'), admitted('p2', 'p1'), admitted('p3', 'p2', paired_cases=200)]
    before = records.copy()
    projection = project_directions('baseline', records)
    assert records == before
    assert projection.retirements == (DirectionRetirement('PROMPT', 'p1', 'p2'),)
    assert projection.qualified_parent_ids == ('baseline', 'p1', 'p2', 'p3')


@pytest.mark.parametrize('size,required', [(150, 150), (157, 150), (158, 151),
                                         (159, 152), (199, 190), (200, 190)])
def test_verified_frozen_final_size_uses_exact_valid_pair_threshold(size, required):
    record = admitted('p1', paired_cases=required, frozen_panel_size=size)
    projection = project_directions('baseline', [record])
    assert projection.qualified_parent_ids == ('baseline', 'p1')
    assert projection.records == (record,)
    with pytest.raises(ValueError, match=f'{required} paired final cases'):
        project_directions('baseline', [replace(record, paired_cases=required - 1)])
    with pytest.raises(ValueError, match='LIVE_METERED'):
        project_directions('baseline', [replace(record, evidence_mode='SYNTHETIC')])


def test_legacy_positional_record_keeps_200_panel_and_190_threshold():
    record = GateRecord('p1', 'baseline', 'PROMPT', 'ADMITTED', 'LIVE_METERED', 190, 'a' * 64)
    assert record.frozen_panel_size == 200
    assert project_directions('baseline', [record]).qualified_parent_ids == ('baseline', 'p1')
    for insufficient in (150, 189):
        with pytest.raises(ValueError, match='190 paired final cases'):
            project_directions('baseline', [replace(record, paired_cases=insufficient)])


@pytest.mark.parametrize('size', [149, 201, True, False, 150.0, '150', None])
@pytest.mark.parametrize('verdict', ['ADMITTED', 'UNKNOWN'])
def test_frozen_panel_size_is_validated_for_all_canonical_records(size, verdict):
    record = admitted('p1', paired_cases=0, frozen_panel_size=size, verdict=verdict)
    with pytest.raises(ValueError, match='frozen_panel_size'):
        project_directions('baseline', [record])


def test_paired_count_cannot_exceed_declared_frozen_panel():
    for verdict in ('ADMITTED', 'UNKNOWN'):
        record = admitted('p1', paired_cases=151, frozen_panel_size=150, verdict=verdict)
        with pytest.raises(ValueError, match='within the frozen final panel'):
            project_directions('baseline', [record])


@pytest.mark.parametrize('verdict', ['ADVANCE', 'SCREENED', 'UNKNOWN', 'INCONCLUSIVE', 'REJECTED'])
def test_shorter_final_population_does_not_admit_early_or_diagnostic_status(verdict):
    record = admitted('early', paired_cases=150, frozen_panel_size=150, verdict=verdict)
    projection = project_directions('baseline', [record])
    assert projection.qualified_parent_ids == ('baseline',)
    assert projection.active_directions == DIRECTIONS
    assert projection.records == (record,)
    with pytest.raises(ValueError, match='already eligible exact parent'):
        project_directions('baseline', [record, admitted('child', 'early', paired_cases=150, frozen_panel_size=150)])


# These fixtures exercise pure scheduling logic, not actual optimized parents.
def observation(candidate_id, quality=.8, latency=100, cohort='frozen-dev200-config-a', **changes):
    return replace(ValidatedObservation(candidate_id, cohort, 'a' * 64, quality, latency), **changes)


def select(records, observations=(), **kwargs):
    return select_schedule('baseline', records, observations,
                           frozen_cohort_id='frozen-dev200-config-a', **kwargs)


def test_explicit_scope_pauses_code_without_changing_history_or_eligibility():
    records = [admitted('c1', direction='CODE'), admitted('c2', 'c1', 'CODE'), admitted('p1')]
    default = project_directions('baseline', records)
    scoped = project_directions('baseline', records, active_scope=('PROMPT', 'PARAMETER'))
    assert scoped.active_directions == ('PROMPT', 'PARAMETER')
    assert scoped.qualified_parent_ids == default.qualified_parent_ids
    assert scoped.retirements == default.retirements
    assert scoped.records == default.records
    assert select(records, [observation('c2')], active_scope=('PROMPT', 'PARAMETER')).selected_parent_id == 'c2'


@pytest.mark.parametrize('scope', [(), ('CODE', 'CODE'), ('prompt',), ('INVALID',)])
def test_scope_rejects_noncanonical_or_duplicate_directions(scope):
    with pytest.raises(ValueError, match='active_scope'):
        project_directions('baseline', [], active_scope=scope)


def test_feedback_changes_parent_priority_without_changing_gate_projection():
    records = [admitted('quality'), admitted('fast', direction='PARAMETER')]
    observations = [observation('quality', .95, 200), observation('fast', .9, 50)]
    quality = select(records, observations)
    latency = select(records, observations, feedback=UserFeedback('LATENCY'))
    assert quality.selected_parent_id == 'quality'
    assert latency.selected_parent_id == 'fast'
    assert quality.ranked_parent_ids == ('quality', 'fast')
    assert latency.ranked_parent_ids == ('fast', 'quality')
    assert quality.projection == latency.projection == project_directions('baseline', records)


def test_diagnostic_synthetic_and_other_cohort_observations_cannot_win():
    records = [admitted('real'), admitted('other'),
               admitted('synthetic', verdict='UNKNOWN', evidence_mode='SYNTHETIC', paired_cases=0)]
    result = select(records, [observation('real', .7), observation('synthetic', 1),
                              observation('unregistered', 1), observation('other', 1, cohort='different-config')])
    assert result.ranked_parent_ids == ('real',)
    assert result.selected_parent_id == 'real'


@pytest.mark.parametrize('records,observations', [
    ([], []),
    ([], [observation('unregistered', 1)]),
    ([admitted('p1')], []),
    ([admitted('p1')], [observation('p1', cohort='different-questions')]),
    ([admitted('p1')], [observation('p1', quality=None)]),
])
def test_baseline_fallback_when_no_comparable_admitted_optimized_parent(records, observations):
    result = select(records, observations)
    assert result.selected_parent_id == 'baseline'
    assert result.reason == 'BASELINE_FALLBACK'


def test_baseline_can_win_comparable_ranking_and_unknown_is_not_zero():
    records = [admitted('p1'), admitted('p2')]
    observations = [observation('baseline', .99), observation('p1', .8), observation('p2', None, 1)]
    result = select(records, observations)
    assert result.selected_parent_id == 'baseline'
    assert result.ranked_parent_ids == ('baseline', 'p1')
    latency = select(records, [observation('p1', .99, None), observation('p2', .8, 500)],
                     feedback=UserFeedback('LATENCY'))
    assert latency.ranked_parent_ids == ('p2',)


def test_secondary_metric_and_stable_id_break_ties_without_input_order_bias():
    records = [admitted('a'), admitted('b'), admitted('c'), admitted('d')]
    observations = [observation('c', .9, None), observation('b', .9, 10),
                    observation('a', .9, 10), observation('d', .8, 1)]
    result = select(records, observations)
    assert result.ranked_parent_ids == ('a', 'b', 'c', 'd')
    assert select(records, list(reversed(observations))) == result


@pytest.mark.parametrize('changes', [
    {'quality_score': float('nan')}, {'quality_score': float('inf')},
    {'quality_score': -.1}, {'quality_score': 1.1}, {'quality_score': True},
    {'latency_ms': float('nan')}, {'latency_ms': -1}, {'latency_ms': False},
    {'assessment_sha256': 'A' * 64}, {'assessment_sha256': 'b' * 64},
    {'frozen_cohort_id': ''},
])
def test_invalid_observations_and_report_mismatch_fail_closed(changes):
    with pytest.raises(ValueError):
        select([admitted('p1')], [observation('p1', **changes)])


def test_duplicate_observation_requires_explicit_resolution_by_trusted_caller():
    with pytest.raises(ValueError, match='duplicate'):
        select([admitted('p1')], [observation('p1'), observation('p1', .9)])


@pytest.mark.parametrize('feedback', [UserFeedback('INVALID'), {'priority': 'QUALITY'}, None])
def test_unstructured_or_unknown_feedback_rejected(feedback):
    with pytest.raises(ValueError, match='UserFeedback'):
        select([], feedback=feedback)


def test_selector_still_enforces_gate_qualification_before_ranking():
    with pytest.raises(ValueError, match='190 paired final cases'):
        select([admitted('p1', paired_cases=189)], [observation('p1', 1, 1)])


def test_scope_does_not_reactivate_retired_prompt_direction():
    result = select([admitted('p1'), admitted('p2', 'p1')],
                    active_scope=('PROMPT', 'PARAMETER'))
    assert result.projection.active_directions == ('PARAMETER',)
    assert result.projection.retirements == (DirectionRetirement('PROMPT', 'p1', 'p2'),)


def test_latency_priority_uses_known_quality_only_as_tiebreaker():
    result = select([admitted('a'), admitted('b'), admitted('c')],
                    [observation('a', None, 10), observation('b', .8, 10),
                     observation('c', .9, 10)], feedback=UserFeedback('LATENCY'))
    assert result.ranked_parent_ids == ('c', 'b', 'a')


def test_same_candidate_in_distinct_cohorts_uses_only_requested_cohort():
    result = select([admitted('a'), admitted('b')],
                    [observation('a', 1, cohort='old-config'), observation('a', .7),
                     observation('b', .8)])
    assert result.ranked_parent_ids == ('b', 'a')


def test_descendant_keeps_verified_same_direction_parent_under_feedback():
    records = [admitted('p1'), admitted('p2'), admitted('parameter', direction='PARAMETER')]
    observations = [observation('baseline', 1, 10), observation('parameter', 1, 10),
                    observation('p1', .9, 180), observation('p2', .88, 100)]
    quality = select(records, observations, descendant_direction='PROMPT')
    latency = select(records, observations, descendant_direction='PROMPT', feedback=UserFeedback('LATENCY'))
    assert quality.selected_parent_id == 'p1'
    assert latency.selected_parent_id == 'p2'
    assert select(records, observations[:2], descendant_direction='PROMPT').reason == 'BASELINE_FALLBACK'
