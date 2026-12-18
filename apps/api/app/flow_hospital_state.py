from __future__ import annotations

from dataclasses import dataclass, replace
from graphlib import CycleError, TopologicalSorter


@dataclass(frozen=True)
class FlowBlock:
    id: str
    start_minute: int
    duration_minutes: int
    episode_ref: str | None = None
    staff_ref: str | None = None
    resource_ref: str | None = None
    depends_on: tuple[str, ...] = ()

    # Per-predecessor minimum gap, in addition to finish-to-start.
    lags: tuple[tuple[str, int], ...] = ()

    @property
    def end_minute(self) -> int:
        return self.start_minute + self.duration_minutes


@dataclass(frozen=True)
class HospitalState:
    blocks: tuple[FlowBlock, ...]

    def block(self, block_id: str) -> FlowBlock:
        for item in self.blocks:
            if item.id == block_id:
                return item
        raise KeyError(block_id)

    def replace_block(self, updated: FlowBlock) -> "HospitalState":
        return HospitalState(tuple(updated if item.id == updated.id else item for item in self.blocks))


@dataclass(frozen=True)
class Disruption:
    block_id: str
    delay_minutes: int
    reason: str


@dataclass(frozen=True)
class Impact:
    block_id: str
    cause_block_id: str
    reason: str
    earliest_start_minute: int
    delay_minutes: int


@dataclass(frozen=True)
class Collision:
    kind: str
    left_block_id: str
    right_block_id: str
    ref: str


@dataclass(frozen=True)
class PropagationResult:
    state: HospitalState
    impacts: tuple[Impact, ...]
    collisions: tuple[Collision, ...]


def _overlap(left: FlowBlock, right: FlowBlock) -> bool:
    return left.start_minute < right.end_minute and right.start_minute < left.end_minute


def detect_collisions(state: HospitalState) -> tuple[Collision, ...]:
    collisions: list[Collision] = []
    blocks = sorted(state.blocks, key=lambda item: (item.start_minute, item.id))
    for index, left in enumerate(blocks):
        for right in blocks[index + 1:]:
            if not _overlap(left, right):
                continue
            if left.resource_ref and left.resource_ref == right.resource_ref:
                collisions.append(Collision("resource_overlap", left.id, right.id, left.resource_ref))
            if left.staff_ref and left.staff_ref == right.staff_ref:
                collisions.append(Collision("staff_overlap", left.id, right.id, left.staff_ref))
    return tuple(collisions)


def reflow(state: HospitalState) -> PropagationResult:
    """Resolve each join once, after all incoming edges have settled."""
    blocks = {b.id: b for b in state.blocks}
    if len(blocks) != len(state.blocks):
        raise ValueError("duplicate block id")
    graph = TopologicalSorter()
    for key in sorted(blocks):
        b = blocks[key]
        if b.duration_minutes <= 0:
            raise ValueError("non-positive block duration")
        if set(b.depends_on) - blocks.keys():
            raise ValueError("missing predecessor")
        if any(parent not in b.depends_on or lag < 0 for parent, lag in b.lags):
            raise ValueError("invalid dependency lag")
        graph.add(key, *sorted(b.depends_on))

    impacts = []
    try:
        for key in graph.static_order():
            b = blocks[key]
            if not b.depends_on:
                continue
            gaps = dict(b.lags)
            earliest, cause = max(
                (blocks[parent].end_minute + gaps.get(parent, 0), parent)
                for parent in b.depends_on
            )
            if earliest > b.start_minute:
                blocks[key] = replace(b, start_minute=earliest)
                impacts.append(Impact(key, cause, f"waiting for {cause} and its required gap",
                                      earliest, earliest - b.start_minute))
    except CycleError as exc:
        raise ValueError("cyclic dependencies") from exc
    updated = HospitalState(tuple(blocks[b.id] for b in state.blocks))
    return PropagationResult(updated, tuple(impacts), detect_collisions(updated))


def apply_disruption(state: HospitalState, disruption: Disruption) -> PropagationResult:
    if disruption.delay_minutes < 0:
        raise ValueError("delay_minutes must be non-negative")
    source = state.block(disruption.block_id)
    extended = replace(source, duration_minutes=source.duration_minutes + disruption.delay_minutes)
    return reflow(state.replace_block(extended))
