"""Bounded, deterministic search on copies of one authorised board snapshot."""
import heapq
import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from itertools import count
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.flow_hospital_state import HospitalState, reflow
from app.hospital_ops_service import (
    _equipment_tokens, _staff_tokens, normalise_dt, review_schedule,
)


class Incident(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["overrun", "absence", "closure", "equipment", "emergency"]
    blockRef: str = Field(min_length=1)
    minutes: int = Field(strict=True, ge=1, le=720)
    offset: int = Field(strict=True, ge=-720, le=720, default=0)
    resourceRef: str | None = None


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    premisesRef: str = Field(min_length=1)
    operationalDate: date
    versions: dict[str, StrictInt] = Field(min_length=1, max_length=500)
    incidents: list[Incident] = Field(min_length=1, max_length=10)


@dataclass(frozen=True)
class Booking:
    start: int
    end: int
    block: str | None
    kind: str


def _conflict(calendar, areas):
    """Return the first over-capacity interval and all work sharing it."""
    first = None
    for (kind, ref), slots in sorted(calendar.items()):
        capacity = areas[ref].capacity if kind == "area" else 1
        active = []
        for slot in sorted(slots, key=lambda s: (s.start, s.block or "", s.end)):
            active = [s for s in active if s.end > slot.start]
            active.append(slot)
            if len(active) <= capacity:
                continue
            if not first or slot.start < first[0]:
                first = (slot.start, kind, ref, active)
            break
    return first


def _read_list(raw):
    values = json.loads(raw or "[]")
    if not isinstance(values, list):
        raise ValueError("expected a list")
    return values


def _validate(row):
    for raw, key in ((row.assistant_refs_json, "staffRef"), (row.equipment_refs_json, "equipmentRef")):
        for item in _read_list(raw):
            ref = (item.get(key) or item.get("id")) if isinstance(item, dict) else item
            if type(ref) not in (str, int) or not ref or not str(ref).strip():
                raise ValueError("unresolved resource")
    if not isinstance(json.loads(row.gates_json or "{}"), dict):
        raise ValueError("invalid gates")
    _read_list(row.pharmacy_refs_json)
    _read_list(row.required_skills_json)
    _read_list(row.dependency_refs_json)


def plan_recovery(request, state, by_id, origin, areas, edges, staff, shifts, services, notes, *, timing_only=False):
    original = {b.id: b for b in state.blocks}
    directory = {str(person.id): person for person in staff}
    # Only staff already recorded at this site on the selected day can provide cover.
    roster = set()
    blocked = set(notes)
    for key, row in by_id.items():
        try:
            _validate(row)
            _read_list(areas[row.area_ref].required_skills_json)
            if _read_list(row.blockers_json):
                blocked.add(f"{key}: unresolved blocker")
        except (ValueError, TypeError):
            blocked.add(f"{key}: invalid or incomplete resource records")
            continue
        roster.update(_staff_tokens(row))
        if not row.lead_staff_ref or _staff_tokens(row) - directory.keys():
            blocked.add(f"{key}: verify assigned staff")
    base = {"readOnly": True, "blockCount": len(original), "incidentCount": len(request.incidents),
            "plans": [], "examined": 0, "limited": False, "reasons": sorted(blocked)}
    if blocked:
        return base

    windows = defaultdict(list)
    extras = {}
    for incident in request.incidents:
        key = incident.blockRef
        if key not in original:
            raise HTTPException(409, "Case unavailable. Refresh the schedule.")
        row = by_id[key]
        kind = incident.kind
        if kind == "overrun":
            if key in extras or incident.offset or incident.resourceRef is not None:
                raise HTTPException(422, "Use one duration extension per case, without a time offset.")
            extras[key] = incident.minutes
            continue
        start = original[key].start_minute + incident.offset
        end = start + incident.minutes
        if kind in {"absence", "equipment"}:
            resource = "staff" if kind == "absence" else "equipment"
            valid = _staff_tokens(row) if kind == "absence" else _equipment_tokens(row)
            ref = incident.resourceRef
            if ref not in valid:
                raise HTTPException(422, "Select an assigned resource on the referenced block.")
        else:
            if incident.resourceRef is not None:
                raise HTTPException(422, "Room comes from the referenced block.")
            resource, ref = "area", row.area_ref
            area = areas[ref]
            if kind == "emergency":
                if area.area_type != "theatre" or area.capacity != 1:
                    raise HTTPException(422, "Reserve a single-capacity theatre for emergency use.")
                end += area.turnover_minutes
        if start < 0 or end > 1440:
            raise HTTPException(422, "Reservation and turnover must fit the operating day (UTC).")
        windows[resource, ref].append(Booking(start, end, None, kind))

    # Combine overlapping outages. Emergency reservations consume a real room and
    # cannot overlap another reservation or closure.
    for resource, intervals in windows.items():
        merged = []
        for slot in sorted(intervals, key=lambda s: (s.start, s.end, s.kind)):
            if merged and slot.start < merged[-1].end:
                if "emergency" in (slot.kind, merged[-1].kind):
                    return {**base, "reasons": [f"Emergency reservation conflicts in {resource[1]}."]}
                merged[-1] = replace(slot, end=max(slot.end, merged[-1].end))
            else:
                merged.append(slot)
        windows[resource] = merged

    fixed = {k for k, row in by_id.items() if row.status not in {"planned", "scheduled", "booked"}
             or row.block_type in {"break", "protected", "emergency", "handover"}} | extras.keys()
    initial = HospitalState(tuple(replace(b, duration_minutes=b.duration_minutes + extras.get(b.id, 0),
                                          resource_ref=by_id[b.id].area_ref) for b in state.blocks))
    if reflow(state).impacts:
        return {**base, "reasons": ["Resolve existing hard dependency violations first."]}

    queue, seen, reasons = [], set(), set()
    serial = count()
    # Bound both queue growth and evaluations, independently of the machine clock.
    limit = min(192, max(12, 12000 // len(original)))
    generated = 0

    def enqueue(candidate):
        nonlocal generated
        if generated >= 5 * limit:
            base["limited"] = True
            return
        generated += 1
        projected = reflow(candidate).state
        signature = tuple((b.start_minute, b.staff_ref, b.resource_ref) for b in projected.blocks)
        if signature in seen:
            return
        seen.add(signature)
        weighted = delay = changes = 0
        for b in projected.blocks:
            r = by_id[b.id]
            late = b.start_minute - original[b.id].start_minute
            moved = b.staff_ref != r.lead_staff_ref or b.resource_ref != r.area_ref
            if (late or moved) and b.id in fixed:
                reasons.add(f"{b.id}: fixed work would need to move")
                return
            if b.start_minute < 0 or b.end_minute + areas[b.resource_ref].turnover_minutes > 1440:
                reasons.add(f"{b.id}: outside this operating day")
                return
            weighted += late * max(1, r.priority)
            delay += late
            changes += int(moved)
        heapq.heappush(queue, ((weighted, delay, changes), next(serial), projected))

    def skills(person):
        return {s.strip().lower() for s in person.skills.replace(";", ",").split(",") if s.strip()}

    def cover(b):
        # No replacement of assistants or arbitrary swaps between professions.
        old = directory[b.staff_ref]
        row = by_id[b.id]
        if b.staff_ref != row.lead_staff_ref or not row.procedure_ref:
            return
        if not old.role or (row.lead_staff_role and row.lead_staff_role != old.role):
            return
        for ref in sorted(roster - _staff_tokens(row)):
            other = directory[ref]
            if other.role == old.role and other.skills and old.skills:
                if skills(old) and skills(old) <= skills(other):
                    yield replace(b, staff_ref=ref)

    def relocate(b):
        row = by_id[b.id]
        if not row.procedure_ref or b.resource_ref != row.area_ref:
            return
        current = areas[row.area_ref]
        for ref, area in sorted(areas.items()):
            if (ref == row.area_ref or area.capacity != 1 or current.capacity != 1
                    or area.area_type != current.area_type or area.department != current.department
                    or area.turnover_minutes < 0):
                continue
            try:
                _read_list(area.required_skills_json)
                if row.procedure_ref in _read_list(area.compatible_procedures_json):
                    yield replace(b, resource_ref=ref)
            except (ValueError, TypeError):
                continue

    def propose(projected, b, kind, ref, until):
        if b.id in fixed:
            reasons.add(f"{b.id}: fixed work conflicts with {kind} {ref}")
            return
        if until is not None and until > b.start_minute:
            enqueue(projected.replace_block(replace(b, start_minute=until)))
        if timing_only:
            return
        if kind == "staff" and ref == b.staff_ref:
            for updated in cover(b):
                enqueue(projected.replace_block(updated))
        if kind == "area":
            for updated in relocate(b):
                enqueue(projected.replace_block(updated))

    accepted = []
    enqueue(initial)
    while queue and base["examined"] < limit:
        score, _, projected = heapq.heappop(queue)
        base["examined"] += 1
        calendar = defaultdict(list)
        for resource, slots in windows.items():
            # A closure blocks all bays without duplicating large capacity counts.
            if resource[0] != "area":
                calendar[resource].extend(slots)
        copies, actions = [], []
        closed = None
        for b in projected.blocks:
            row = by_id[b.id]
            area = areas[b.resource_ref]
            start = origin + timedelta(minutes=b.start_minute)
            end = origin + timedelta(minutes=b.end_minute)
            copy = row.model_copy(update=dict(starts_at=start, ends_at=end, lead_staff_ref=b.staff_ref,
                                               area_ref=b.resource_ref, area_name=area.name))
            copies.append(copy)
            room_end = b.end_minute + area.turnover_minutes
            for slot in windows.get(("area", area.area_ref), []):
                if b.start_minute < slot.end and slot.start < room_end:
                    closed = (b, area.area_ref, slot)
                    break
            if closed:
                break
            calendar["area", area.area_ref].append(Booking(b.start_minute, room_end, b.id, "area"))
            if row.patient_ref or row.episode_ref:
                calendar["patient", row.patient_ref or row.episode_ref].append(
                    Booking(b.start_minute, b.end_minute, b.id, "patient"))
            for kind, refs in (("staff", _staff_tokens(copy)), ("equipment", _equipment_tokens(copy))):
                for ref in refs:
                    calendar[kind, ref].append(Booking(b.start_minute, b.end_minute, b.id, kind))
            if (start != normalise_dt(row.starts_at) or end != normalise_dt(row.ends_at)
                    or area.area_ref != row.area_ref or b.staff_ref != row.lead_staff_ref):
                actions.append({"blockRef": b.id, "procedure": row.procedure_name, "start": start, "end": end,
                                "oldStart": normalise_dt(row.starts_at), "oldEnd": normalise_dt(row.ends_at),
                                "fromRoom": row.area_name, "room": area.name, "fromLead": row.lead_staff_ref,
                                "lead": b.staff_ref, "leadName": directory[b.staff_ref].name})
        if closed:
            b, ref, slot = closed
            reasons.add(f"{b.id}: {slot.kind} in {ref}")
            propose(projected, b, "area", ref, slot.end)
            continue
        conflict = _conflict(calendar, areas)
        if conflict:
            _, kind, ref, active = conflict
            reasons.add(f"{kind.title()} {ref} unavailable or double-booked")
            for booking in active:
                if booking.block:
                    release = min(other.end for other in active if other is not booking)
                    propose(projected, projected.block(booking.block), kind, ref, release)
            continue
        checks = review_schedule(copies, areas, edges, staff, shifts, services)
        if checks:
            # Never recommend an unresolved flag, including amber readiness warnings.
            for check in checks:
                reasons.add(f'{check["primaryBlockRef"]}: {check["explanation"]}')
            check = checks[0]
            if check["conflictType"] in {"outside_shift", "skill_gap", "fatigue_risk"}:
                b = projected.block(check["primaryBlockRef"])
                ref = check["relatedRefs"][0]
                later = [int((normalise_dt(s.starts_at) - origin).total_seconds() // 60)
                         for s in shifts if str(s.staff_member_id) == ref and
                         normalise_dt(s.starts_at) > origin + timedelta(minutes=b.start_minute)
                         and s.status not in {"cancelled", "leave", "sick"}]
                until = min(later) if later and check["conflictType"] == "outside_shift" else None
                propose(projected, b, "staff", ref, until)
            continue
        # Skip a later version of exactly the same room/team allocation.
        assignment = tuple((b.resource_ref, b.staff_ref) for b in projected.blocks)
        starts = [b.start_minute for b in projected.blocks]
        if any(prior == assignment and all(a <= b for a, b in zip(times, starts))
               for prior, times in accepted):
            continue
        accepted.append((assignment, starts))
        base["plans"].append({"priorityDelay": score[0], "totalDelay": score[1],
                              "reassignments": score[2], "changes": actions})
        if timing_only or len(base["plans"]) == 3:
            break
    base["limited"] |= bool(queue)
    base["plans"].sort(key=lambda p: (p["priorityDelay"], p["totalDelay"], p["reassignments"]))
    base["reasons"] = sorted(reasons)[:10] if not base["plans"] else []
    return base
