"""Seeded, read-only discrete-event trials on one canonical, planned operating day."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from heapq import heapify, heappop, heappush, heapreplace
from math import ceil
from random import Random
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from app.flow_hospital_state import reflow
from app.flow_planner import _validate
from app.hospital_ops_service import _staff_tokens, _equipment_tokens, normalise_dt, review_schedule


class ForecastRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    premisesRef: str = Field(min_length=1)
    operationalDate: date
    versions: dict[str, StrictInt] = Field(min_length=1, max_length=500)
    trials: StrictInt = Field(default=2000, ge=100, le=10000)
    seed: StrictInt = Field(default=132, ge=0, le=2**31-1)
    variation: StrictInt = Field(default=40, ge=0, le=100)
    recoveryVariation: StrictInt = Field(default=60, ge=0, le=100)
    emergencies: float = Field(default=0.5, ge=0, le=8, strict=True)
    emergencyMinutes: StrictInt = Field(default=60, ge=15, le=360)
    absencePct: float = Field(default=2, ge=0, le=100, strict=True)
    coverMinutes: StrictInt = Field(default=60, ge=15, le=480)
    lateMinutes: StrictInt = Field(default=15, ge=1, le=180)
    closingHour: StrictInt = Field(default=19, ge=1, le=24)


def _percentile(values, quantile):
    return sorted(values)[ceil(quantile * len(values)) - 1]


def forecast(req, state, rows, areas, edges, staff, shifts, services, notes, origin, timezone_name):
    blocks = state.blocks
    n = len(blocks)
    if req.trials * n > 1_200_000:
        raise HTTPException(422, f"Use at most {1_200_000 // n} trials for this board.")
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(409, "Check the hospital time zone before forecasting.")
    local_day = origin.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
    close = int(((local_day + timedelta(hours=req.closingHour)).astimezone(origin.tzinfo)
                 - origin).total_seconds() / 60)
    if any(r.status in {"in_progress", "started"} for r in rows.values()):
        raise HTTPException(409, "Use a planned list. Work in progress needs actual remaining times.")
    if any(b.start_minute < 0 or b.end_minute > 1440 for b in blocks):
        raise HTTPException(409, "This projection covers one recorded operating day only.")
    # Validate the graph once. Each trial releases a successor after the last parent finishes.
    reflow(state)
    index = {b.id: i for i, b in enumerate(blocks)}
    children = [[] for _ in blocks]
    parents = []
    room, resources, spread, names, priority = [], [], [], {}, []
    people = {}
    protected = set()
    for i, b in enumerate(blocks):
        row = rows[b.id]
        _validate(row)
        a = areas[row.area_ref]
        names[row.area_ref] = a.name
        room.append(row.area_ref)
        priority.append(row.priority)
        refs = sorted(_staff_tokens(row))
        for ref in refs:
            people[ref] = min(people.get(ref, 1440), b.start_minute)
        keys = [("staff", x) for x in refs] + [("equipment", x) for x in sorted(_equipment_tokens(row))]
        if row.patient_ref or row.episode_ref:
            keys.append(("patient", row.patient_ref or row.episode_ref))
        resources.append(keys)
        parents.append(len(b.depends_on))
        lag = dict(b.lags)
        for p in b.depends_on:
            children[index[p]].append((i, lag.get(p, 0)))
        if row.block_type in {"break", "handover", "protected"}:
            protected.add(i)
        recovery = a.area_type == "recovery" or row.block_type == "recovery"
        spread.append(0 if i in protected else (req.recoveryVariation if recovery else req.variation)/100)
    complexity = sum(map(len, resources)) + sum(parents)
    if complexity * req.trials > 6_000_000:
        raise HTTPException(422, "Too many linked resources for that trial count. Reduce the runs.")
    if not any(parents):
        notes.add("No hard dependencies recorded. Downstream delays may be understated.")
    if len(people) == 0:
        notes.add("No named team recorded. Staff absence cannot be modelled.")
    issues = review_schedule(list(rows.values()), areas, edges, staff, shifts, services)
    checks = Counter(c["conflictType"] for c in issues)
    theatres = sorted(k for k in names if areas[k].area_type == "theatre")
    if not theatres and req.emergencies:
        notes.add("No scheduled theatre. Emergency demand is excluded.")
    first = min(b.start_minute for b in blocks)
    last = max(b.end_minute for b in blocks)
    starts = [b.start_minute for b in blocks]
    turnover = {k: areas[k].turnover_minutes for k in names}
    bays = {k: min(areas[k].capacity, n+100) for k in names}
    # Replicate the shared shift rule without querying SQL per draw.
    coverage = defaultdict(list)
    for s in shifts:
        if str(s.staff_member_id) in people and s.status not in {"cancelled", "leave", "sick"}:
            coverage[str(s.staff_member_id)].append(
                ((normalise_dt(s.starts_at)-origin).total_seconds()/60,
                 (normalise_dt(s.ends_at)-origin).total_seconds()/60))
    hours = [(origin + timedelta(minutes=t)).astimezone(zone).strftime("%H:00 %Z") for t in starts]
    # Independent streams keep duration draws comparable when only emergency demand changes.
    durations_rng, arrivals_rng, staff_rng = (Random(req.seed * 4 + j) for j in range(3))
    staff_order = sorted(people)
    samples = [Counter() for _ in blocks]
    late_count, waiting, causes = Counter(), Counter(), defaultdict(Counter)
    lost_cover = Counter()
    day_flags = Counter()
    totals, finishes, emergencies = [], [], []
    starts_late = [0]*n
    first_events = Counter()

    for trial in range(-1, req.trials):
        baseline = trial == -1
        duration = [b.duration_minutes if baseline or variation == 0 else
                    max(1, round(b.duration_minutes * durations_rng.triangular(
                        1-variation/2, 1+variation, 1)))
                    for b, variation in zip(blocks, spread)]
        free = {k: [0]*bays[k] for k in names}
        until = {}
        flags = set()
        if not baseline and req.absencePct:
            for ref in staff_order:
                if staff_rng.random()*100 < req.absencePct:
                    until["staff", ref] = people[ref] + req.coverMinutes
                    flags.add("absence")
        remaining, ready = parents.copy(), starts.copy()
        cause = ["schedule"]*n
        # Min-heap of earliest requests. Once a resource becomes free, recheck all
        # requirements. Waiting work cannot reserve unrelated resources in advance.
        queue = [(starts[i], 1, -priority[i], i) for i in range(n) if not remaining[i]]
        arrivals = 0
        if not baseline and theatres and req.emergencies:
            t = first
            while True:
                t += arrivals_rng.expovariate(req.emergencies / (last-first))
                if t >= last:
                    break
                arrivals += 1
                queue.append((int(t), 0, 0, -arrivals))
        heapify(queue)
        delays = [0]*n
        finish = first
        hit, uncovered = set(), set()
        while queue:
            t, regular, rank, i = heappop(queue)
            if not regular:
                k = min(theatres, key=lambda x: (free[x][0], x))
                if free[k][0] > t:
                    flags.add("emergencyWait")
                    heappush(queue, (free[k][0], 0, 0, i))
                    continue
                end = t + req.emergencyMinutes
                heapreplace(free[k], end + turnover[k])
                finish = max(finish, end)
                continue
            k = room[i]
            available = t
            if free[k][0] > available:
                available, cause[i] = free[k][0], "room / turnover"
            for resource in resources[i]:
                release = until.get(resource, 0)
                if release > available:
                    available, cause[i] = release, resource[0]
            if available > t:
                heappush(queue, (available, 1, rank, i))
                continue
            end = t + duration[i]
            finish = max(finish, end)
            heapreplace(free[k], end + turnover[k])
            for resource in resources[i]:
                until[resource] = end
                if resource[0] == "staff":
                    if not any(lo <= t and hi >= end for lo, hi in coverage[resource[1]]):
                        flags.add("shiftGap")
                        uncovered.add((k, hours[i]))
            delay = t - starts[i]
            delays[i] = delay
            if i in protected and delay:
                flags.add("protectedAtRisk")
            if not baseline:
                samples[i][delay] += 1
                if delay >= req.lateMinutes:
                    starts_late[i] += 1
                    window = (k, hours[i])
                    hit.add(window)
                    waiting[window] += delay
                    causes[window][cause[i]] += 1
            for child, lag in children[i]:
                remaining[child] -= 1
                if end + lag > ready[child]:
                    ready[child] = end + lag
                    cause[child] = "upstream work"
                if remaining[child] == 0:
                    heappush(queue, (ready[child], 1, -priority[child], child))

        if finish > close:
            flags.add("lateFinish")
        if baseline:
            reference = {"delayMinutes": sum(delays), "lateBlocks": sum(d >= req.lateMinutes for d in delays),
                         "finish": origin + timedelta(minutes=finish), "flags": sorted(flags)}
            continue
        if hit:
            flags.add("lateStart")
            first_events[min(starts[i] for i,d in enumerate(delays) if d >= req.lateMinutes)] += 1
        late_count.update(hit)
        lost_cover.update(uncovered)
        day_flags.update(flags)
        totals.append(sum(delays))
        finishes.append(finish)
        emergencies.append(arrivals)

    def rate(count):
        return round(100 * count / req.trials, 2)

    windows = []
    for k, hour in sorted(set(zip(room, hours))):
        key = k, hour
        counts = causes[key]
        windows.append({"area": names[k], "areaRef": k, "hour": hour,
                        "lateDays": late_count[key], "riskPct": rate(late_count[key]),
                        "shiftGapPct": rate(lost_cover[key]), "meanDelay": round(waiting[key]/req.trials, 2),
                        "driver": min(counts, key=lambda c: (-counts[c], c)) if counts else None})
    windows.sort(key=lambda w: (-w["lateDays"], -w["meanDelay"], w["hour"], w["areaRef"]))
    cases = []
    for i, b in enumerate(blocks):
        seen = 0
        for value, count in sorted(samples[i].items()):
            seen += count
            if seen >= ceil(.9 * req.trials):
                break
        cases.append({"blockRef": b.id, "area": names[room[i]], "startsAt": origin+timedelta(minutes=starts[i]),
                      "procedure": rows[b.id].procedure_name, "riskPct": rate(starts_late[i]),
                      "p90Delay": value})
    cases.sort(key=lambda c: (-c["riskPct"], -c["p90Delay"], c["blockRef"]))
    return {
        "readOnly": True, "model": "planned-day-v1", "assumptionBased": True,
        "operationalDate": req.operationalDate, "timezone": timezone_name, "blockCount": n,
        "assumptions": req.model_dump(exclude={"versions", "premisesRef"}),
        "notes": sorted(notes), "recordedChecks": dict(checks), "baseline": reference,
        "dayRiskPct": {key: rate(day_flags[key]) for key in
                       ("lateStart","lateFinish","absence","emergencyWait","protectedAtRisk","shiftGap")},
        "meanDelay": round(sum(totals)/req.trials, 2), "p90Delay": _percentile(totals, .9),
        "medianFinish": origin + timedelta(minutes=_percentile(finishes, .5)),
        "p90Finish": origin + timedelta(minutes=_percentile(finishes, .9)),
        "emergencyCount": sum(emergencies),
        "firstLate": [{"startsAt": origin+timedelta(minutes=t), "riskPct": rate(c)}
                      for t,c in sorted(first_events.items())],
        "windows": windows, "blocks": cases,
    }
