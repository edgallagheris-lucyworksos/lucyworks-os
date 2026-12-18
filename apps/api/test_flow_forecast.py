"""Independent assertions on timing, sampling, authority and repeatability."""
from datetime import timedelta
from math import sqrt
from sqlmodel import Session, select

from app.hospital_ops_models import OperationalBlock, HospitalPremises
from app.models import Shift, StaffMember
from test_flow_simulation import BoardFixture, DAY, SITE, START, area, block, link, CLEARED

URL = "/api/v11/master-board/forecast"


class ForecastTests(BoardFixture):
    def run_days(self, expected=200, **opts):
        with Session(self.db) as s:
            versions = {b.block_ref: b.version for b in s.exec(select(OperationalBlock)).all()
                        if b.status not in {"completed","done","cancelled"} and b.premises_ref == SITE}
        body = dict(versions=versions, operationalDate=DAY.isoformat(), premisesRef=SITE, trials=100,
                    emergencies=0, absencePct=0, variation=0, recoveryVariation=0)
        response = self.client.post(URL, json={**body, **opts}, headers=self.headers)
        self.assertEqual(response.status_code, expected, response.text[:300])
        return response.json()

    def change(self, **kwargs):
        with Session(self.db) as s:
            a = s.exec(select(OperationalBlock).where(OperationalBlock.block_ref == "A")).one()
            for attr, value in kwargs.items():
                setattr(a, attr, value)
            s.commit()

    def test_baseline_and_no_writes(self):
        self.seed(block("B","T",65), area("R",2), block("C","R",125), link("B","C",10))
        before = self.dump()
        result = self.run_days()
        self.assertEqual(result["baseline"]["delayMinutes"], 40)
        self.assertEqual(result["meanDelay"], 40)
        self.assertEqual(result["p90Delay"], 40)
        self.assertEqual(result["dayRiskPct"]["lateStart"], 100)
        self.assertEqual(result["p90Finish"][11:16], "12:30")
        self.assertEqual(result["windows"][0]["driver"], "upstream work")
        self.assertEqual(self.dump(),before)

    def test_late_threshold_and_once_per_hour(self):
        self.seed(block("B","T",10,15),block("C","T",30,15))
        result = self.run_days()
        self.assertEqual(result["windows"][0]["lateDays"],100)
        self.assertEqual(result["windows"][0]["riskPct"],100)
        self.assertEqual(result["firstLate"],[{"startsAt":"2026-12-18T09:10:00Z","riskPct":100}])
        self.assertEqual(self.run_days(lateMinutes=86)["dayRiskPct"]["lateStart"],0)

    def test_exact_triangular_tail_and_seed(self):
        # A lasts round(triangular(45,90,60)). B starts at 80 including turnover.
        # Delay >=15 iff unrounded duration >=74.5.
        self.seed(block("B","T",80))
        opts=dict(variation=50,trials=10000,seed=987)
        result=self.run_days(**opts)
        p=(90-74.5)**2/(45*30)
        self.assertAlmostEqual(result["dayRiskPct"]["lateStart"]/100, p,
                               delta=5*sqrt(p*(1-p)/10000))
        self.assertEqual(result,self.run_days(**opts))
        self.assertNotEqual(result,self.run_days(**{**opts,"seed":988}))

    def test_absences_are_per_person_not_per_block(self):
        self.seed(block("B","T",200,lead_staff_ref="1"))
        result=self.run_days(absencePct=100,coverMinutes=35)
        self.assertEqual(result["meanDelay"],35)
        self.assertEqual(result["dayRiskPct"]["absence"],100)
        self.assertEqual(result["dayRiskPct"]["shiftGap"],100)
        self.assertEqual(result["windows"][0]["driver"],"staff")
        rate=self.run_days(absencePct=10,trials=5000)["dayRiskPct"]["absence"]
        self.assertAlmostEqual(rate,10,delta=2)

    def test_poisson_demand_and_nonpreemption(self):
        data=self.run_days(trials=5000,emergencies=1)
        self.assertAlmostEqual(data["emergencyCount"],5000,delta=350)
        self.assertGreater(data["dayRiskPct"]["emergencyWait"],55)
        self.assertLess(data["dayRiskPct"]["emergencyWait"],68)
        self.assertGreater(data["p90Finish"],data["baseline"]["finish"])

    def test_no_theatre_no_silent_demand(self):
        with Session(self.db) as s:
            from app.hospital_ops_models import OperationalArea
            s.exec(select(OperationalArea)).one().area_type="imaging"
            s.commit()
        result=self.run_days(emergencies=2)
        self.assertEqual(result["emergencyCount"],0)
        self.assertTrue(any("excluded" in x for x in result["notes"]))

    def test_joint_resource_wait_releases_other_resources(self):
        self.seed(area("R",2),block("B","R",15,30,lead_staff_ref="1"),
                  block("C","R",20,30),block("D","R",30,30))
        data=self.run_days()
        self.assertEqual(data["meanDelay"],45)
        self.assertEqual(data["windows"][0]["driver"],"staff")

    def test_recovery_pool_and_variation(self):
        pool=area("R",2)
        pool.area_type="recovery"
        self.seed(pool,block("B","R",0),block("C","R",0),block("D","R",60))
        self.assertEqual(self.run_days()["meanDelay"],0)
        self.assertGreater(self.run_days(recoveryVariation=80,trials=1000)["meanDelay"],0)

    def test_shift_boundary_and_recorded_warnings(self):
        self.seed(StaffMember(id=1,name="Test",role="nurse",skills="nursing"),
                  Shift(staff_member_id=1,department="Ward",starts_at=START,ends_at=START+timedelta(hours=1)))
        data=self.run_days(closingHour=10)
        self.assertEqual(data["dayRiskPct"]["lateFinish"],0)
        self.assertEqual(data["dayRiskPct"]["shiftGap"],0)
        self.assertEqual(data["recordedChecks"]["governance_gate"],1)
        data=self.run_days(variation=40,closingHour=10)
        self.assertGreater(data["dayRiskPct"]["shiftGap"],0)
        self.assertEqual(data["dayRiskPct"]["shiftGap"],data["dayRiskPct"]["lateFinish"])

    def test_permissions_and_limits(self):
        self.assertEqual(self.client.post(URL,json={}).status_code,401)
        self.run_days(403,premisesRef="elsewhere")
        self.run_days(409,versions={"A":2})
        for opts in (dict(commit=True),dict(trials=10001),dict(trials=True),dict(variation=-1),
                     dict(absencePct=120),dict(emergencies=9),dict(seed=-1)):
            self.run_days(422,**opts)
        self.change(status="in_progress")
        self.run_days(409)

    def test_cycle_and_duplicate_locations(self):
        self.seed(block("B","T",100),link("A","B"),link("B","A"))
        self.run_days(409)

    def test_timezone(self):
        self.seed(HospitalPremises(premises_ref=SITE,name="Clock test",timezone_name="Europe/Paris"))
        data=self.run_days(closingHour=10)
        self.assertEqual(data["dayRiskPct"]["lateFinish"],100)
        self.assertEqual(data["windows"][0]["hour"],"10:00 CET")

    def test_thousand_days_at_scale(self):
        self.seed(*(area(str(i)) for i in range(39)),
                  *(block(str(i), str(i % 39), (i // 39)*90, lead_staff_ref=str(i+2),
                          gates_json=CLEARED) for i in range(99)),
                  *(StaffMember(id=i,name=f"Person {i}",role="nurse",skills="ward") for i in range(1,101)))
        output=self.run_days(trials=1000,variation=40,emergencies=1,absencePct=2)
        self.assertEqual(len(output["blocks"]),100)
        self.assertEqual(len({w["areaRef"] for w in output["windows"]}),40)
        self.assertTrue(all(0 <= w["riskPct"] <= 100 for w in output["windows"]))
