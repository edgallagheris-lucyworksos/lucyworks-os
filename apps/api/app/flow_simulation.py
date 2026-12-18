"""Shared single-day projections for overrun previews and recovery searches."""
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, select

from app.control_plane_models import ServiceAvailability
from app.flow_hospital_state import Disruption, FlowBlock, HospitalState, apply_disruption, reflow
from app.flow_forecast import ForecastRequest, forecast
from app.hospital_ops_models import HospitalPremises, OperationalArea, OperationalBlock, OperationalDependency
from app.hospital_ops_service import (
    _equipment_tokens, _staff_tokens, normalise_dt, parse_json, review_schedule,
)
from app.flow_planner import RecoveryRequest, plan_recovery
from app.models import Shift, StaffMember


class SimulationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    premisesRef: str = Field(min_length=1)
    operationalDate: date
    blockRef: str = Field(min_length=1)
    expectedVersion: int = Field(ge=1, strict=True)
    overrunMinutes: int = Field(ge=1, le=720, strict=True)


def _pressure(rows, areas):
    """Measure actual simultaneous use. Turnover occupies a bay, not the team."""
    busy = defaultdict(list)
    issues = []
    for row in sorted(rows, key=lambda r: (r.starts_at, r.block_ref)):
        area = areas[row.area_ref]
        resources = [("area", row.area_ref, area.capacity, area.turnover_minutes)]
        resources.extend(("staff", ref, 1, 0) for ref in sorted(_staff_tokens(row)))
        resources.extend(("equipment", ref, 1, 0) for ref in sorted(_equipment_tokens(row)))
        for kind, ref, capacity, turnover in resources:
            key = kind, ref
            active = [(end, other) for end, other in busy[key] if end > row.starts_at]
            if len(active) >= capacity:
                issues.append({
                    "kind": kind, "blockRef": row.block_ref,
                    "detail": f"{kind.title()} {ref} above capacity with " +
                              ", ".join(other for _, other in active),
                })
            busy[key] = active + [(row.ends_at + timedelta(minutes=turnover), row.block_ref)]
    return issues


def simulate_day(session: Session, site: str, request: SimulationRequest | RecoveryRequest | ForecastRequest) -> dict:
    day = request.operationalDate
    rows = session.exec(select(OperationalBlock).where(
        OperationalBlock.premises_ref == site, OperationalBlock.operational_date == day,
        OperationalBlock.status.notin_(["cancelled", "done", "completed"]),
    ).order_by(OperationalBlock.starts_at, OperationalBlock.block_ref)).all()
    by_id = {r.block_ref: r for r in rows}
    if isinstance(request, (RecoveryRequest, ForecastRequest)):
        if request.versions != {k: r.version for k, r in by_id.items()}:
            raise HTTPException(409, "Schedule changed. Refresh before comparing plans.")
    else:
        source = by_id.get(request.blockRef)
        if not source or source.version != request.expectedVersion:
            raise HTTPException(409, "Case unavailable or changed. Refresh the hospital board.")
    areas = {a.area_ref: a for a in session.exec(select(OperationalArea).where(
        OperationalArea.premises_ref == site, OperationalArea.active == True
    )).all()}
    edges = session.exec(select(OperationalDependency).where(
        OperationalDependency.premises_ref == site
    )).all()
    # Completed predecessors are historical facts. Do not invent missing links.
    finished = set(session.exec(select(OperationalBlock.block_ref).where(
        OperationalBlock.premises_ref == site, OperationalBlock.operational_date == day,
        OperationalBlock.status.in_(["done", "completed"]),
    )).all())
    staff = session.exec(select(StaffMember).where(StaffMember.active == True)).all()
    shifts = list(session.exec(select(Shift)).all())
    services = session.exec(select(ServiceAvailability).where(ServiceAvailability.premises_ref == site)).all()
    origin = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
    links = defaultdict(dict)
    notes = set()
    for edge in edges:
        parent, child = edge.predecessor_block_ref, edge.successor_block_ref
        if child not in by_id:
            if parent in by_id:
                notes.add("Linked work outside the active day was excluded.")
            continue
        if parent in finished:
            continue
        if parent not in by_id or edge.dependency_type != "finish_to_start" or edge.lag_minutes < 0:
            raise HTTPException(409, f"Resolve missing or unsupported dependency for {child}.")
        if edge.hard_constraint:
            links[child][parent] = max(links[child].get(parent, 0), edge.lag_minutes)

    blocks = []
    previous = {}
    room_links = {}
    for r in rows:
        key = r.block_ref
        area = areas.get(r.area_ref)
        if not area or area.capacity < 1 or area.turnover_minutes < 0:
            raise HTTPException(409, f"Check capacity and availability for {key}.")
        start, end = normalise_dt(r.starts_at), normalise_dt(r.ends_at)
        if any(t.second or t.microsecond for t in (start, end)):
            raise HTTPException(409, f"Align {key} to whole minutes before simulation.")
        if not r.lead_staff_ref:
            notes.add(f"{key} has no recorded lead.")
        if parse_json(r.blockers_json, []):
            notes.add(f"{key} has recorded blockers. Review them on the board.")
        recorded_links = parse_json(r.dependency_refs_json, [])
        if not isinstance(recorded_links, list) or not all(isinstance(p, str) for p in recorded_links):
            raise HTTPException(409, f"Reconcile dependency records for {key}.")
        for parent in recorded_links:
            if parent not in finished and parent not in links[key] and not any(
                e.successor_block_ref == key and e.predecessor_block_ref == parent for e in edges
            ):
                raise HTTPException(409, f"Reconcile dependency records for {key}.")
        blocks.append(FlowBlock(
            key, int((start - origin).total_seconds() // 60), int((end - start).total_seconds() // 60),
            r.episode_ref, r.lead_staff_ref, area.area_ref if area.capacity == 1 else None,
            tuple(sorted(links[key])), tuple(sorted(links[key].items())),
        ))
        if area.capacity == 1 and area.area_ref in previous:
            room_links[key] = previous[area.area_ref], area.turnover_minutes
        previous[area.area_ref] = key

    state = HospitalState(tuple(blocks))
    if isinstance(request, ForecastRequest):
        site_row = session.exec(select(HospitalPremises).where(HospitalPremises.premises_ref == site)).first()
        if not site_row:
            notes.add("Site timezone unavailable. Using Europe/London.")
        try:
            return forecast(request, state, by_id, areas, edges, staff, shifts, services, notes,
                            origin, site_row.timezone_name if site_row else "Europe/London")
        except (ValueError, TypeError) as error:
            raise HTTPException(409, f"Check schedule records before forecasting: {error}") from error
    original = {b.id: b for b in blocks}
    if isinstance(request, RecoveryRequest):
        try:
            inputs = (request, state, by_id, origin, areas, edges, staff, shifts, services, notes)
            result = plan_recovery(*inputs)
            if result["plans"]:
                timing = plan_recovery(*inputs, timing_only=True)
                result["timingOnly"] = timing["plans"][0] if timing["plans"] else None
                result["timingExamined"] = timing["examined"]
            return result
        except (ValueError, TypeError) as error:
            raise HTTPException(409, f"Check the schedule before searching: {error}") from error

    disruption = Disruption(source.block_ref, request.overrunMinutes, "overrun")
    if not any(links.values()):
        notes.add("No active hard links recorded. Check patient pathways manually.")

    def describe(projected, impacts):
        copies, changes = [], []
        reasons = {i.block_id: i.cause_block_id for i in impacts}
        for b in projected.blocks:
            row, old = by_id[b.id], original[b.id]
            start = origin + timedelta(minutes=b.start_minute)
            end = origin + timedelta(minutes=b.end_minute)
            copies.append(row.model_copy(update={"starts_at": start, "ends_at": end}))
            if (old.start_minute, old.end_minute) == (b.start_minute, b.end_minute):
                continue
            if end > origin + timedelta(days=1):
                notes.add("Work crosses midnight UTC. The following day was not checked.")
            changes.append({
                "blockRef": b.id, "procedure": row.procedure_name, "area": row.area_name,
                "oldStart": normalise_dt(row.starts_at), "oldEnd": normalise_dt(row.ends_at),
                "start": start, "end": end, "delayMinutes": b.start_minute - old.start_minute,
                "cause": reasons.get(b.id, "overrun"),
            })
        issues = _pressure(copies, areas)
        for check in review_schedule(copies, areas, edges, staff, shifts, services):
            issues.append({"kind": check["conflictType"], "blockRef": check["primaryBlockRef"],
                           "detail": check["explanation"]})
        return {"changes": changes, "startDelayMinutes": sum(c["delayMinutes"] for c in changes),
                "issues": issues}

    try:
        if reflow(state).impacts:
            raise HTTPException(409, "Resolve existing hard dependency violations before simulation.")
        direct = apply_disruption(state, disruption)
        ordered = []
        for b in blocks:
            gaps = dict(b.lags)
            if b.id in room_links:
                parent, turnover = room_links[b.id]
                gaps[parent] = max(gaps.get(parent, 0), turnover)
            ordered.append(replace(b, depends_on=tuple(sorted(gaps)), lags=tuple(sorted(gaps.items()))))
        sequence = HospitalState(tuple(ordered))
        # Do not count existing room overlaps as delays caused by this overrun.
        sequenced = None if reflow(sequence).impacts else apply_disruption(sequence, disruption)
    except ValueError as error:
        raise HTTPException(409, f"Check the schedule before simulation: {error}") from error

    def alternative(result):
        if result is None:
            return {"unavailable": "Existing room or turnover clashes prevent this comparison."}
        for impact in result.impacts:
            row = by_id[impact.block_id]
            if row.status in {"started", "in_progress"} or row.block_ref == source.block_ref:
                return {"unavailable": f"Would move fixed work {row.block_ref}. Review manually."}
        return describe(result.state, result.impacts)

    return {
        "readOnly": True, "operationalDate": day, "blockCount": len(rows),
        "baseline": describe(state, ()), "linked": alternative(direct),
        "roomOrder": alternative(sequenced), "notes": sorted(notes),
    }
