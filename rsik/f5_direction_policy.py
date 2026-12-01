"""Pure F5 scheduling projection over a trusted evidence gate's decisions.

This module neither assesses performance nor authenticates gate decisions. The
caller must verify the assessment report, frozen_panel_size and its DEV200 population binding before
supplying records. A digest here is only a reference to that external report.
"""

from dataclasses import dataclass
import math
import re
from typing import Literal, Sequence


Direction = Literal['PROMPT', 'PARAMETER', 'CODE']
DIRECTIONS: tuple[Direction, ...] = ('PROMPT', 'PARAMETER', 'CODE')


@dataclass(frozen=True)
class GateRecord:
    candidate_id: str
    parent_id: str
    direction: Direction
    verdict: str
    evidence_mode: str
    paired_cases: int
    assessment_sha256: str
    frozen_panel_size: int = 200


@dataclass(frozen=True)
class DirectionRetirement:
    direction: Direction
    parent_id: str
    candidate_id: str


@dataclass(frozen=True)
class DirectionProjection:
    # Each active direction receives exactly one scheduling slot.
    active_directions: tuple[Direction, ...]
    qualified_parent_ids: tuple[str, ...]
    retirements: tuple[DirectionRetirement, ...]
    records: tuple[GateRecord, ...]


def _require_identifier(value: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError('F5 identifiers must be nonempty canonical strings')


def project_directions(
    baseline_id: str, records: Sequence[GateRecord],
    *, active_scope: Sequence[Direction] | None = None,
) -> DirectionProjection:
    """Replay ordered canonical gate records without changing external state.

    The baseline starts eligible. Only ADMITTED records add eligible parents;
    they require LIVE_METERED evidence and max(150, ceil(0.95 * size)) paired
    cases from an externally verified frozen final panel of 150..200. The default
    panel size remains 200, requiring 190 paired cases. Other
    verdicts remain diagnostic records, including UNKNOWN and synthetic runs.
    An admitted child retires its direction only when its exact direct parent
    was also admitted in that direction. Retired parents remain reusable across
    directions. Input order is authoritative; forward parent references fail.
    """
    _require_identifier(baseline_id)
    scope = DIRECTIONS if active_scope is None else tuple(active_scope)
    if (not scope or any(direction not in DIRECTIONS for direction in scope)
            or len(set(scope)) != len(scope)):
        raise ValueError('F5 active_scope must contain distinct canonical directions')
    ordered = tuple(records)
    seen = {baseline_id}
    eligible: dict[str, GateRecord | None] = {baseline_id: None}
    retirements: dict[Direction, DirectionRetirement] = {}

    for record in ordered:
        if not isinstance(record, GateRecord):
            raise ValueError('F5 requires canonical GateRecord values')
        _require_identifier(record.candidate_id)
        _require_identifier(record.parent_id)
        if record.candidate_id in seen:
            raise ValueError('F5 duplicate candidate or baseline ID')
        seen.add(record.candidate_id)
        if record.parent_id == record.candidate_id:
            raise ValueError('F5 candidate cannot be its own parent')
        if record.direction not in DIRECTIONS:
            raise ValueError('F5 invalid direction')
        for value in (record.verdict, record.evidence_mode):
            _require_identifier(value)
        if type(record.frozen_panel_size) is not int or not 150 <= record.frozen_panel_size <= 200:
            raise ValueError('F5 frozen_panel_size must be an integer within [150,200]')
        if type(record.paired_cases) is not int or not 0 <= record.paired_cases <= record.frozen_panel_size:
            raise ValueError('F5 paired_cases must be an integer within the frozen final panel')
        if (not isinstance(record.assessment_sha256, str)
                or re.fullmatch(r'[0-9a-f]{64}', record.assessment_sha256) is None):
            raise ValueError('F5 assessment_sha256 must be canonical lowercase SHA-256')

        if record.verdict != 'ADMITTED':
            continue
        # The host authenticates the pre-frozen size; this projection checks math only.
        required_pairs = max(150, (95 * record.frozen_panel_size + 99) // 100)
        if record.evidence_mode != 'LIVE_METERED' or record.paired_cases < required_pairs:
            raise ValueError(f'F5 admission requires LIVE_METERED and {required_pairs} paired final cases')
        if record.parent_id not in eligible:
            raise ValueError('F5 admitted candidate requires an already eligible exact parent')
        parent = eligible[record.parent_id]
        eligible[record.candidate_id] = record
        if parent is not None and parent.direction == record.direction:
            retirements.setdefault(record.direction, DirectionRetirement(
                record.direction, parent.candidate_id, record.candidate_id,
            ))

    return DirectionProjection(
        active_directions=tuple(direction for direction in DIRECTIONS if direction in scope and direction not in retirements),
        qualified_parent_ids=tuple(eligible),
        retirements=tuple(retirements[direction] for direction in DIRECTIONS if direction in retirements),
        records=ordered,
    )


@dataclass(frozen=True)
class UserFeedback:
    """Structured scheduling preference; it never changes evidence gates."""

    priority: Literal['QUALITY', 'LATENCY'] = 'QUALITY'


@dataclass(frozen=True)
class ValidatedObservation:
    """Caller-authenticated metrics for one frozen questions/configuration cohort.

    The caller must verify metric provenance, denominator, and cohort identity.
    For admitted candidates assessment_sha256 must reference their gate report;
    this binding is a consistency check, never authentication. Missing metrics
    are UNKNOWN, not zero. quality_score is normalized to [0, 1].
    """

    candidate_id: str
    frozen_cohort_id: str
    assessment_sha256: str
    quality_score: float | None = None
    latency_ms: float | None = None


@dataclass(frozen=True)
class ScheduleSelection:
    projection: DirectionProjection
    selected_parent_id: str
    ranked_parent_ids: tuple[str, ...]
    frozen_cohort_id: str
    feedback: UserFeedback
    reason: str


def select_schedule(
    baseline_id: str,
    records: Sequence[GateRecord],
    observations: Sequence[ValidatedObservation],
    *,
    frozen_cohort_id: str,
    feedback: UserFeedback = UserFeedback(),
    active_scope: Sequence[Direction] | None = None,
    descendant_direction: Direction | None = None,
) -> ScheduleSelection:
    """Select an eligible parent using comparable trusted measurements only.

    Existing qualification and exact-chain retirement rules run first. Scope
    pauses scheduling slots only, preserving eligibility and retirement history.
    Only observations from the requested frozen cohort participate. A known
    primary metric outranks UNKNOWN; candidates with UNKNOWN primary metrics do
    not participate. Known secondary metrics break primary ties, then canonical
    candidate ID ensures deterministic ordering. Without a comparable optimized
    parent, the baseline remains the starting parent, not an optimized admission.
    For a same-direction validation, rank admitted parents of that direction
    ahead of the baseline so a selected descendant inherits a verified change.
    """
    projection = project_directions(baseline_id, records, active_scope=active_scope)
    _require_identifier(frozen_cohort_id)
    if not isinstance(feedback, UserFeedback) or feedback.priority not in ('QUALITY', 'LATENCY'):
        raise ValueError('F5 requires canonical structured UserFeedback priority')
    if descendant_direction is not None and descendant_direction not in projection.active_directions:
        raise ValueError('F5 descendant direction must be active')
    admitted = {record.candidate_id: record for record in projection.records
                if record.verdict == 'ADMITTED'}
    comparable: list[ValidatedObservation] = []
    seen: set[tuple[str, str]] = set()
    for observation in observations:
        if not isinstance(observation, ValidatedObservation):
            raise ValueError('F5 requires canonical ValidatedObservation values')
        _require_identifier(observation.candidate_id)
        _require_identifier(observation.frozen_cohort_id)
        if (not isinstance(observation.assessment_sha256, str)
                or re.fullmatch(r'[0-9a-f]{64}', observation.assessment_sha256) is None):
            raise ValueError('F5 observation requires canonical assessment_sha256')
        identity = (observation.candidate_id, observation.frozen_cohort_id)
        if identity in seen:
            raise ValueError('F5 duplicate candidate observation within frozen cohort')
        seen.add(identity)
        for metric, value in (('quality_score', observation.quality_score), ('latency_ms', observation.latency_ms)):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                      or value < 0 or (metric == 'quality_score' and value > 1)):
                raise ValueError(f'F5 invalid observation {metric}')
        candidate = admitted.get(observation.candidate_id)
        if candidate is None and observation.candidate_id != baseline_id:
            continue
        if candidate is not None and observation.assessment_sha256 != candidate.assessment_sha256:
            raise ValueError('F5 observation assessment does not match admitted gate report')
        if observation.frozen_cohort_id != frozen_cohort_id:
            continue
        primary = observation.quality_score if feedback.priority == 'QUALITY' else observation.latency_ms
        if primary is not None:
            comparable.append(observation)

    def rank(observation: ValidatedObservation) -> tuple:
        quality = observation.quality_score
        latency = observation.latency_ms
        if feedback.priority == 'QUALITY':
            return (-quality, latency is None, latency if latency is not None else 0, observation.candidate_id)
        return (latency, quality is None, -quality if quality is not None else 0, observation.candidate_id)

    ranked = tuple(observation.candidate_id for observation in sorted(comparable, key=rank))
    if descendant_direction is not None:
        ranked = tuple(candidate_id for candidate_id in ranked if candidate_id in admitted
                       and admitted[candidate_id].direction == descendant_direction)
    has_optimized = any(parent_id != baseline_id for parent_id in ranked)
    selected = ranked[0] if has_optimized else baseline_id
    return ScheduleSelection(
        projection, selected, ranked, frozen_cohort_id, feedback,
        'RANKED_COMPARABLE_PARENTS' if has_optimized else 'BASELINE_FALLBACK',
    )
