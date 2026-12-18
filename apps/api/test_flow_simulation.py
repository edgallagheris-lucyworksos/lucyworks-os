"""Run with python -m unittest test_flow_simulation. SQLite is isolated per test."""
import itertools
import unittest
from datetime import date, datetime, timedelta
from os import environ
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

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


class BoardTests(unittest.TestCase):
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
