"""主线二：备件采购签发台全部裁定路径与历史只读回查。"""

import unittest

from bearing.model import Event, GroupKey, State
from bearing.procurement import (
    Decision,
    ProcurementDesk,
    StaleSnapshotError,
)
from bearing.service import VerificationService


def _fatigue_event(bid, hours, farm, turbine, ver=1):
    return Event(bid, ver, farm, turbine, hours, State.FATIGUE)


def _running_event(bid, hours, farm, turbine, ver=1):
    return Event(bid, ver, farm, turbine, hours, State.RUNNING)


def _service_with_rate(farm, turbine, n_fatigue, n_running):
    """构造一个朴素批次，疲劳率 = n_fatigue / (n_fatigue + n_running)。"""
    svc = VerificationService()
    evs = [_fatigue_event(f"{farm}-F{i}", 5000, farm, turbine)
           for i in range(n_fatigue)]
    evs += [_running_event(f"{farm}-R{i}", 25000, farm, turbine)
            for i in range(n_running)]
    svc.ingest(evs)
    return svc


class TestProcurementRules(unittest.TestCase):
    def setUp(self):
        # 100 台里 15 台疲劳 -> 15% 越线；另一批次 5% 安全
        self.hot = GroupKey("FARM_HOT", "GW6")
        self.cool = GroupKey("FARM_COOL", "GW6")
        svc_hot = _service_with_rate("FARM_HOT", "GW6", 15, 85)
        svc_cool = _service_with_rate("FARM_COOL", "GW6", 5, 95)
        self.svc = VerificationService()
        self.svc.ingest(self._events(svc_hot))
        self.svc.ingest(self._events(svc_cool))
        self.desk = ProcurementDesk(
            self.svc,
            audit_frozen={"FARM_HOT": False, "FARM_COOL": False},
            budget_wan={"FARM_HOT": 800.0, "FARM_COOL": 800.0},
        )

    @staticmethod
    def _events(svc):
        return [
            Event(b.bearing_id, b.version, b.group.farm, b.group.turbine,
                  b.hours, b.state)
            for b in svc.engine.all_latest()
        ]

    def test_below_line_holds_safety_stock(self):
        rec = self.desk.adjudicate(self.cool, 500.0)
        self.assertEqual(rec.decision, Decision.HOLD_SAFETY_STOCK)
        self.assertEqual(self.desk.budget("FARM_COOL"), 800.0)  # 不扣预算

    def test_above_line_approved_and_budget_deducted(self):
        rec = self.desk.adjudicate(self.hot, 500.0)
        self.assertEqual(rec.decision, Decision.APPROVED)
        self.assertEqual(self.desk.budget("FARM_HOT"), 300.0)
        self.assertEqual(rec.budget_after_wan, 300.0)
        self.assertEqual(rec.data_version, self.svc.data_version())

    def test_audit_freeze_blocks_even_above_line(self):
        self.desk.set_audit_freeze("FARM_HOT", True)
        rec = self.desk.adjudicate(self.hot, 500.0)
        self.assertEqual(rec.decision, Decision.DELAYED_AUDIT_FROZEN)
        self.assertEqual(self.desk.budget("FARM_HOT"), 800.0)
        # 解锁后同批次可正常签发
        self.desk.set_audit_freeze("FARM_HOT", False)
        rec2 = self.desk.adjudicate(self.hot, 500.0)
        self.assertEqual(rec2.decision, Decision.APPROVED)

    def test_budget_below_two_million_threshold_delays(self):
        self.desk.set_budget("FARM_HOT", 199.0)
        rec = self.desk.adjudicate(self.hot, 150.0)
        self.assertEqual(rec.decision, Decision.DELAYED_BUDGET)
        self.assertEqual(self.desk.budget("FARM_HOT"), 199.0)

    def test_budget_above_threshold_but_insufficient_for_request(self):
        self.desk.set_budget("FARM_HOT", 250.0)
        rec = self.desk.adjudicate(self.hot, 300.0)
        self.assertEqual(rec.decision, Decision.DELAYED_BUDGET)

    def test_neighbor_farm_still_approved_when_one_frozen(self):
        # 邻场也越线但不冻结、预算充沛
        nb = GroupKey("FARM_NEIGHBOR", "GW6")
        svc_nb = _service_with_rate("FARM_NEIGHBOR", "GW6", 20, 80)
        self.svc.ingest(self._events(svc_nb))
        self.desk.set_audit_freeze("FARM_HOT", True)
        self.desk.set_budget("FARM_NEIGHBOR", 900.0)
        rec = self.desk.adjudicate(nb, 400.0)
        self.assertEqual(rec.decision, Decision.APPROVED)
        self.assertEqual(self.desk.budget("FARM_NEIGHBOR"), 500.0)

    def test_historical_order_immutable_on_review(self):
        rec = self.desk.adjudicate(self.hot, 500.0)
        code = rec.code
        # 后续数据修订（新版本）改变失效率
        self.svc.ingest_one(_fatigue_event("FARM_HOT-X99", 6000,
                                           "FARM_HOT", "GW6"))
        reviewed = self.desk.review(code)
        self.assertEqual(reviewed, rec)               # 内容逐字段不变
        self.assertEqual(reviewed.fatigue_rate, rec.fatigue_rate)
        # 不可变：frozen dataclass 禁止改写
        with self.assertRaises(Exception):
            reviewed.decision = Decision.HOLD_SAFETY_STOCK  # type: ignore[misc]

    def test_stale_snapshot_cross_check_rejected(self):
        rec = self.desk.adjudicate(self.hot, 500.0)
        self.assertTrue(self.desk.cross_check(rec))
        self.svc.ingest_one(_fatigue_event("FARM_HOT-X98", 6000,
                                           "FARM_HOT", "GW6"))
        with self.assertRaises(StaleSnapshotError):
            self.desk.cross_check(rec)
        info = self.desk.reconcile(rec)
        self.assertTrue(info["stale_snapshot"])
        self.assertNotEqual(info["rate_drift"], 0.0)

    def test_reinspection_flips_hold_to_approval(self):
        # 复检前 5% 维持安全库存；补录疲劳后越线 -> 批复采购
        rec1 = self.desk.adjudicate(self.cool, 500.0)
        self.assertEqual(rec1.decision, Decision.HOLD_SAFETY_STOCK)
        for i in range(12):  # 补录 12 台疲劳 -> 17/107 ≈ 15.9%
            self.svc.ingest_one(
                _fatigue_event(f"FARM_COOL-LATE{i}", 8000,
                               "FARM_COOL", "GW6", ver=2)
            )
        rec2 = self.desk.adjudicate(self.cool, 500.0)
        self.assertEqual(rec2.decision, Decision.APPROVED)
        # 第一张签单维持原裁定不变
        self.assertEqual(self.desk.review(rec1.code).decision,
                         Decision.HOLD_SAFETY_STOCK)

    def test_order_codes_unique_and_ledger_append_only(self):
        r1 = self.desk.adjudicate(self.hot, 100.0)
        r2 = self.desk.adjudicate(self.hot, 100.0)
        self.assertNotEqual(r1.code, r2.code)
        self.assertEqual(len(self.desk.all_orders()), 2)


if __name__ == "__main__":
    unittest.main()
