"""Run with python -m unittest test_flow_simulation. SQLite is isolated per test."""
import itertools
import unittest
from datetime import date, datetime, timedelta
from os import environ
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.auth import VerifiedIdentityMiddleware, issue_local_token
from app.database import get_session
from app.flow_hospital_state import Disruption, FlowBlock, HospitalState, apply_disruption, reflow
from app.flow_recovery import propose_collision_resolutions
from app.hospital_master_board_v11_routes import router
from app.hospital_ops_models import OperationalArea, OperationalBlock, OperationalDependency
from app.hospital_ops_service import detect_constraints
from app.models import StaffMember, Shift

SITE = "bvs-bristol"
DAY = date(2026, 12, 18)
START = datetime(2026, 12, 18, 9)
URL = "/api/v11/master-board/simulate"


def block(ref, area, minute, duration=60, **extra):
    return OperationalBlock(
        premises_ref=SITE, block_ref=ref, operational_date=DAY, area_ref=area, area_name=area,
        procedure_name=ref, starts_at=START + timedelta(minutes=minute),
        ends_at=START + timedelta(minutes=minute + duration), **extra,
    )


def area(ref, capacity=1, turnover=0):
    return OperationalArea(premises_ref=SITE, area_ref=ref, name=ref, department="Surgery",
                           area_type="theatre", capacity=capacity, turnover_minutes=turnover)


def link(parent, child, lag=0):
    return OperationalDependency(premises_ref=SITE, dependency_ref=parent+"-"+child,
                                 predecessor_block_ref=parent, successor_block_ref=child, lag_minutes=lag)


class GraphTests(unittest.TestCase):
    def test_all_orderings(self):
        rows = [FlowBlock("scan", 0, 10), FlowBlock("prep", 10, 10, depends_on=("scan",)),
                FlowBlock("theatre", 20, 30, depends_on=("scan", "prep")),
                FlowBlock("recovery", 50, 20, depends_on=("theatre",))]
        for sequence in itertools.permutations(rows):
            result = apply_disruption(HospitalState(sequence), Disruption("scan", 45, "late"))
            self.assertEqual(result.state.block("recovery").start_minute, 95)
            self.assertEqual(len(result.impacts), 3)

    def test_repair_preserves_scan_before_surgery(self):
        state = HospitalState((FlowBlock("scan", 0, 60, resource_ref="MRI"),
                               FlowBlock("other", 30, 60, resource_ref="MRI"),
                               FlowBlock("surgery", 60, 30, depends_on=("scan",))))
        plans = propose_collision_resolutions(state)
        self.assertEqual(len(plans), 2)
        for plan in plans:
            result = plan.resulting_state
            self.assertGreaterEqual(result.block("surgery").start_minute, result.block("scan").end_minute)

    def test_bad_graphs(self):
        a = FlowBlock("A", 0, 10)
        for rows in [(a, a), (FlowBlock("B", 0, 5, depends_on=("missing",)),),
                     (FlowBlock("A", 0, 1, depends_on=("A",)),), (FlowBlock("B", 0, 0),)]:
            with self.assertRaises(ValueError):
                reflow(HospitalState(rows))


class BoardFixture(unittest.TestCase):
    def setUp(self):
        env = patch.dict(environ, AUTH_MODE="local", AUTH_ENFORCEMENT="required",
                         V26_CONTEXT_BOOTSTRAP_ENABLED="true", AUTH_JWT_SECRET="test-only-" + "x"*40)
        env.start()
        self.addCleanup(env.stop)
        self.db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(self.db.dispose)
        SQLModel.metadata.create_all(self.db)

        def sessions():
            with Session(self.db) as session:
                yield session

        app = FastAPI()
        app.add_middleware(VerifiedIdentityMiddleware)
        app.dependency_overrides[get_session] = sessions
        app.include_router(router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        token, _ = issue_local_token(user_id=1, name="Test", role="ops_manager", email=None)
        self.headers = {"Authorization": "Bearer " + token}
        self.seed(area("T", turnover=20), block("A", "T", 0, lead_staff_ref="1"))

    def seed(self, *rows):
        with Session(self.db) as s:
            s.add_all(rows)
            s.commit()

    def run_preview(self, expected=200, **params):
        body = dict(premisesRef=SITE, operationalDate=DAY.isoformat(), blockRef="A",
                    expectedVersion=1, overrunMinutes=45)
        response = self.client.post(URL, json={**body, **params}, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text[:500])
        return response.json()

    def dump(self):
        with self.db.connect() as c:
            return list(c.connection.driver_connection.iterdump())


class BoardTests(BoardFixture):
    def test_three_cases_with_turnover_and_spare_time(self):
        self.seed(*(block(str(i), "T", 110+i*80) for i in range(3)))
        before = self.dump()
        for minutes, total in [(15, 0), (45, 45), (75, 135)]:
            result = self.run_preview(overrunMinutes=minutes)
            self.assertTrue(result["readOnly"])
            self.assertEqual(result["linked"]["startDelayMinutes"], 0)
            self.assertEqual(result["roomOrder"]["startDelayMinutes"], total)
            flags = [i["kind"] for i in result["linked"]["issues"]]
            self.assertEqual("area" in flags, minutes > 30)
        self.assertEqual(before, self.dump())

    def test_dependencies_lag_staff_equipment_and_shift(self):
        self.seed(area("R", 2), area("C"), block("B", "R", 75, lead_staff_ref="1",
                  equipment_refs_json='["pump"]'), link("A", "B", 15),
                  block("C", "C", 140, assistant_refs_json='[{"staffRef":"1"}]',
                        equipment_refs_json='["pump"]'),
                  StaffMember(id=1, name="Test", role="nurse", skills="surgery"),
                  Shift(staff_member_id=1, department="Surgery", starts_at=START,
                        ends_at=START+timedelta(minutes=150)))
        result = self.run_preview()
        self.assertEqual(result["linked"]["startDelayMinutes"], 45)
        kinds = {i["kind"] for i in result["linked"]["issues"]}
        self.assertTrue({"staff", "equipment", "outside_shift", "governance_gate"} <= kinds)
        with Session(self.db) as s:
            conflicts = detect_constraints(s, SITE, DAY, persist=False)
            self.assertTrue(any(c["conflictType"] == "governance_gate" for c in conflicts))

    def test_shared_capacity_counts_concurrent_work(self):
        self.seed(area("R", 2), block("B", "R", 60, 120), block("C", "R", 75, 15),
                  block("D", "R", 90, 15), link("A", "C"))
        result = self.run_preview(overrunMinutes=35)
        self.assertFalse(any(i["kind"] == "area" for i in result["baseline"]["issues"]))
        self.assertTrue(any(i["kind"] == "area" for i in result["linked"]["issues"]))

    def test_permissions_and_inputs(self):
        self.assertEqual(self.client.post(URL, json={}).status_code, 401)
        self.run_preview(403, premisesRef="other")
        self.run_preview(409, expectedVersion=2)
        self.run_preview(409, operationalDate="2026-12-19")
        self.run_preview(422, commit=True)
        for invalid in [0, -1, 721, 1.5, True]:
            self.run_preview(422, overrunMinutes=invalid)

    def test_fixed_work_and_cancelled(self):
        self.seed(block("B", "T", 80, status="in_progress"), block("C", "T", 90, status="cancelled"))
        result = self.run_preview()
        self.assertEqual(result["blockCount"], 2)
        self.assertIn("unavailable", result["roomOrder"])

    def test_missing_predecessor(self):
        self.seed(link("missing", "A"))
        self.run_preview(409)

    def test_scale(self):
        self.seed(*(area(str(i)) for i in range(39)),
                  *(block(str(i), str(i % 39), (i // 39) * 90, lead_staff_ref=str(i+2))
                    for i in range(99)),
                  *(StaffMember(id=i, name=f"Person {i}", role="nurse", skills="ward")
                    for i in range(1, 101)))
        result = self.run_preview()
        self.assertEqual(result["blockCount"], 100)
        self.assertEqual(len(result["roomOrder"]["changes"]), 1)


RECOVERY = "/api/v11/master-board/recovery-options"
CLEARED = '{"consent":"approved","estimate":"approved"}'
EVENTS = [
    dict(kind="overrun", blockRef="A", minutes=45),
    dict(kind="absence", blockRef="B", resourceRef="2", minutes=60),
    dict(kind="emergency", blockRef="D", minutes=60),
]


def recovery_fixture():
    other = area("T2", turnover=20)
    other.compatible_procedures_json = '["dental"]'
    rows = [other, area("Recovery", capacity=2),
            block("B", "T", 110, lead_staff_ref="2", procedure_ref="dental",
                  gates_json=CLEARED, equipment_refs_json='["tray"]'),
            block("C", "Recovery", 170, lead_staff_ref="3", gates_json=CLEARED),
            block("D", "T", 190, lead_staff_ref="4", gates_json=CLEARED),
            link("B", "C")]
    for i, role in enumerate(["surgeon", "surgeon", "nurse", "consultant"], 1):
        rows.extend([StaffMember(id=i, name=f"Staff {i}", role=role, skills="surgery,dental"),
                     Shift(staff_member_id=i, department="Surgery", starts_at=START,
                           ends_at=START+timedelta(hours=9))])
    return rows


class RecoveryTests(BoardFixture):
    def prepare(self):
        self.seed(*recovery_fixture())
        self.edit("A", gates_json=CLEARED)

    def edit(self, ref, **values):
        with Session(self.db) as s:
            row = s.exec(select(OperationalBlock).where(OperationalBlock.block_ref == ref)).one()
            for key, value in values.items():
                setattr(row, key, value)
            s.commit()

    def search(self, incidents=EVENTS, expected=200, **options):
        body = dict(premisesRef=SITE, operationalDate=DAY.isoformat(),
                    versions={k: 1 for k in "ABCD"}, incidents=incidents)
        response = self.client.post(RECOVERY, json={**body, **options}, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text[:500])
        return response.json()

    def test_combined_recovery_is_repeatable_and_read_only(self):
        self.prepare()
        before = self.dump()
        result = self.search()
        self.assertTrue(result["readOnly"])
        self.assertEqual(self.dump(), before)
        for order in itertools.permutations(EVENTS):
            self.assertEqual(result, self.search(list(order)))
        plans = result["plans"]
        self.assertEqual([p["totalDelay"] for p in plans], [80, 200, 480])
        self.assertEqual(result["timingOnly"]["totalDelay"], 480)
        self.assertEqual(result["timingOnly"]["reassignments"], 0)
        self.assertEqual(plans[0]["totalDelay"], 80)
        self.assertEqual(plans[0]["reassignments"], 1)
        actions = {c["blockRef"]: c for c in plans[0]["changes"]}
        self.assertEqual((actions["B"]["room"], actions["B"]["lead"]), ("T2", "1"))
        self.assertEqual(actions["D"]["start"][11:16], "13:30")
        self.assertNotIn("C", actions)
        for plan in plans:
            changes = {c["blockRef"]: c for c in plan["changes"]}
            if "C" in changes:
                self.assertGreaterEqual(changes["C"]["start"], changes["B"]["end"])

    def test_insufficient_skills_and_missing_shift(self):
        self.prepare()
        with Session(self.db) as s:
            s.get(StaffMember, 1).skills = "surgery"
            s.commit()
        result = self.search()
        self.assertTrue(result["plans"])
        for plan in result["plans"]:
            dental = next(c for c in plan["changes"] if c["blockRef"] == "B")
            self.assertEqual(dental["lead"], "2")
            self.assertGreaterEqual(dental["start"][11:16], "11:50")
        with Session(self.db) as s:
            s.exec(select(Shift).where(Shift.staff_member_id == 2)).one().status = "sick"
            s.commit()
        self.assertFalse(self.search()["plans"])

    def test_equipment_and_room_windows(self):
        self.prepare()
        result = self.search([dict(kind="closure", blockRef="B", minutes=50),
                              dict(kind="equipment", blockRef="B", resourceRef="tray", minutes=20)])
        best = result["plans"][0]
        self.assertEqual(best["totalDelay"], 40)
        self.assertEqual(best["changes"][0]["room"], "T2")
        self.assertEqual(best["changes"][1]["start"][11:16], "12:10")

    def test_unavailable_and_fixed_works(self):
        self.prepare()
        for extra in [dict(kind="absence", blockRef="A", resourceRef="1", minutes=30),
                      dict(kind="closure", blockRef="D", minutes=30)]:
            result = self.search(EVENTS+[extra])
            self.assertFalse(result["plans"])
            self.assertTrue(result["reasons"])
        self.edit("D", status="in_progress")
        self.assertFalse(self.search()["plans"])

    def test_hard_constraints(self):
        self.prepare()
        for change in [dict(gates_json='{"consent":"pending"}'), dict(blockers_json='["hold"]'),
                       dict(lead_staff_ref="unknown"), dict(equipment_refs_json="broken")]:
            self.edit("B", **change)
            self.assertFalse(self.search()["plans"])
            self.edit("B", gates_json=CLEARED, blockers_json=None, lead_staff_ref="2", equipment_refs_json='["tray"]')

    def test_versions_permissions_and_limits(self):
        self.prepare()
        self.assertEqual(self.client.post(RECOVERY, json={}).status_code, 401)
        self.search(expected=403, premisesRef="another")
        self.search(expected=409, versions={"A":1})
        self.search(expected=409, versions={"A":1,"B":2,"C":1,"D":1})
        self.search(expected=422, commit=True)
        for cases in [[], EVENTS * 4, [EVENTS[0], EVENTS[0]],
                      [dict(kind="closure", blockRef="A", minutes=-1)],
                      [dict(kind="absence", blockRef="B", minutes=20, resourceRef="3")]]:
            self.search(cases, 422)

    def test_two_overruns_resequence_or_refuse_when_fixed(self):
        self.prepare()
        result = self.search([EVENTS[0],dict(kind="overrun", blockRef="D", minutes=20)])
        self.assertTrue(result["plans"])
        self.edit("B", procedure_ref=None)
        two = [EVENTS[0], dict(kind="overrun", blockRef="D", minutes=20)]
        later = self.search(two)["plans"][0]
        self.assertEqual(later["totalDelay"], 360)
        self.assertEqual([c["start"][11:16] for c in later["changes"] if c["blockRef"] in "BC"],
                         ["13:50", "14:50"])
        self.edit("B", status="started")
        self.assertFalse(self.search(two)["plans"])

    def test_protected_time_and_combined_windows(self):
        self.prepare()
        self.edit("B", block_type="break")
        self.assertFalse(self.search()["plans"])
        self.edit("B", block_type="procedure")
        outages = [dict(kind="equipment", blockRef="B", resourceRef="tray", minutes=20, offset=m)
                   for m in (0, 10)]
        result = self.search(outages)
        self.assertEqual(result["plans"][0]["totalDelay"], 60)
        self.assertEqual(result, self.search(outages[::-1]))

    def test_large_board(self):
        self.prepare()
        self.seed(*(area(str(i)) for i in range(37)),
                  *(block(str(i), str(i % 37), (i // 37) * 90, lead_staff_ref=str(i+5),
                          gates_json=CLEARED) for i in range(96)),
                  *(StaffMember(id=i, name=f"Person {i}", role="nurse", skills="ward")
                    for i in range(5, 101)),
                  *(Shift(staff_member_id=i, department="Ward", starts_at=START,
                          ends_at=START+timedelta(hours=9)) for i in range(5, 101)))
        versions = {k: 1 for k in "ABCD"} | {str(i):1 for i in range(96)}
        before = self.dump()
        result = self.search(versions=versions)
        self.assertEqual(result["blockCount"], 100)
        self.assertEqual(result["plans"][0]["totalDelay"], 80)
        self.assertEqual(self.dump(), before)

    def test_compare_against_exhaustive_small_case(self):
        """Five-minute enumeration independent of the event search for this fixture."""
        self.prepare()
        for extra, absence in [(45, 60), (15, 0), (30, 15), (65, 30), (90, 80)]:
            events = [dict(EVENTS[0], minutes=extra), EVENTS[2]]
            if absence:
                events.append(dict(EVENTS[1], minutes=absence))
            result = self.search(events)
            # A ends at 60+extra. Room occupied another 20 min. Emergency locks
            # the room from 190 to 270. Dental B requires 60 min plus turnover.
            scores = []
            for dental in range(110, 481, 5):
                for ortho in range(270, 481, 5):
                    if dental < 60 + extra and dental < 110 + absence:
                        continue  # neither the original lead nor the covering surgeon is free here if absent
                    same_room = dental >= 80 + extra and (dental + 80 <= 190 or dental >= 270)
                    same_room &= dental + 80 <= ortho or ortho + 80 <= dental
                    scores.append((2*(dental-110)+ortho-190, same_room and dental >= 110+absence))
            self.assertEqual(result["plans"][0]["totalDelay"], min(total for total, _ in scores))
            self.assertEqual(result["timingOnly"]["totalDelay"], min(total for total, same in scores if same))

    def test_no_staff_from_unrelated_site_and_no_partial_coverage(self):
        self.prepare()
        self.seed(StaffMember(id=5, name="Other", role="surgeon", skills="surgery,dental"),
                  Shift(staff_member_id=5, department="Surgery", starts_at=START,
                        ends_at=START+timedelta(hours=9)))
        with Session(self.db) as s:
            s.exec(select(Shift).where(Shift.staff_member_id == 1)).one().ends_at = START+timedelta(minutes=120)
            s.commit()
        result = self.search()
        self.assertEqual(result["plans"][0]["totalDelay"], 200)
        self.assertFalse(any(c["lead"] == "5" for p in result["plans"] for c in p["changes"]))

    def test_retry_context_resolution_still_checks_site(self):
        from sqlalchemy.exc import IntegrityError
        from app.operating_context_v26_service import resolve_context
        self.prepare()
        calls = []
        def racing(session, auth):
            calls.append(auth.subject)
            if len(calls) == 1:
                raise IntegrityError("", {}, Exception("UNIQUE constraint failed: organisationv26.organisation_ref"))
            return resolve_context(session, auth)
        with patch("app.hospital_master_board_v11_routes.resolve_context", racing):
            self.search(expected=403, premisesRef="not-my-site")
        self.assertEqual(len(calls), 2)

    def test_priority_can_outweigh_total_delay(self):
        self.prepare()
        # One tray must serve B or D first. B's recovery follows it.
        self.edit("D", equipment_refs_json='["tray"]', priority=100)
        self.edit("B", priority=1)
        self.edit("C", priority=1)
        result = self.search([dict(kind="equipment", blockRef="B", resourceRef="tray", minutes=50)])
        best = result["plans"][0]
        self.assertNotIn("D", [c["blockRef"] for c in best["changes"]])
        self.assertTrue(any(p["totalDelay"] < best["totalDelay"] and
                            p["priorityDelay"] > best["priorityDelay"] for p in result["plans"]))

    def test_patient_and_clinical_authority(self):
        self.prepare()
        self.edit("A", patient_ref="P")
        self.edit("B", patient_ref="P")
        result = self.search([dict(kind="overrun", blockRef="A", minutes=70)])
        for plan in result["plans"]:
            b = next(c for c in plan["changes"] if c["blockRef"] == "B")
            self.assertGreaterEqual(b["start"][11:16], "11:10")
        self.assertTrue(result["plans"])
        self.edit("B", pharmacy_refs_json='["drug"]')
        self.assertFalse(self.search()["plans"])
