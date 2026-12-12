"""主线一（下）：端到端场景、虚高复现、全批次不变量与参照对齐。"""

import unittest

from bearing.engines import BucketEngine, LatestStateEngine
from bearing.legacy import drop_running_naive, replaced_as_censor_km
from bearing.model import HORIZON_25K, GroupKey, State
from bearing.service import VerificationService
from bearing.synthetic import default_specs, generate_events


class TestSyntheticScenario(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = generate_events(default_specs())
        cls.svc = VerificationService(BucketEngine())
        cls.svc.ingest(cls.events)

    def test_unique_bearings_match_specs(self):
        ids = {e.bearing_id for e in self.events}
        self.assertEqual(len(ids), sum(s.n for s in default_specs()))
        for g in self.svc.groups():
            spec = next(s for s in default_specs()
                        if s.farm == g.farm and s.turbine == g.turbine)
            self.assertEqual(self.svc.snapshot(g).n_bearings, spec.n)

    def test_all_groups_pass_invariants_and_reference(self):
        for g in self.svc.groups():
            rep = self.svc.check_invariants(g)
            self.assertTrue(rep.sums_to_one, f"{g} 三项之和不为一")
            self.assertTrue(rep.monotonic, f"{g} 曲线反转")
            self.assertTrue(rep.matches_fraction_reference,
                            f"{g} 与分数参照不符")
            # 整条曲线上逐点验三项和（浮点末位容差）与单调性
            prev_f = prev_r = -1.0
            prev_s = 2.0
            for p in self.svc.snapshot(g).curve:
                self.assertAlmostEqual(
                    p.fatigue + p.replaced + p.running, 1.0, places=12
                )
                self.assertGreaterEqual(p.fatigue, prev_f)
                self.assertGreaterEqual(p.replaced, prev_r)
                self.assertLessEqual(p.running, prev_s)
                prev_f, prev_r, prev_s = p.fatigue, p.replaced, p.running

    def test_naive_batches_revert_to_simple_fraction(self):
        for farm in ("FARM_SOUTH", "FARM_WEST"):
            g = next(x for x in self.svc.groups() if x.farm == farm)
            snap = self.svc.snapshot(g)
            self.assertTrue(snap.is_degenerate)
            n_fatigue = sum(
                1 for h, s in self.svc.engine.group_records(g)
                if s == State.FATIGUE and h <= HORIZON_25K
            )
            self.assertEqual(snap.fatigue_rate_25k, n_fatigue / snap.n_bearings)
            self.assertEqual(snap.fatigue_rate_25k, snap.naive_failure_fraction)

    def test_legacy_methods_inflate_north_risk_over_half(self):
        g = GroupKey("FARM_NORTH", "GW4.5")
        correct = self.svc.fatigue_rate_25k(g)
        recs = self.svc.engine.group_records(g)
        wrong_drop = drop_running_naive(recs)
        wrong_km = replaced_as_censor_km(recs)
        # 正确口径在 14% 红线之下，两种旧口径均越线且虚高 >= 40%（"大半"量级）
        self.assertLessEqual(correct, 0.14)
        self.assertGreater(wrong_km, 0.14)
        self.assertGreater(wrong_drop, 0.14)
        self.assertGreaterEqual(wrong_km / correct - 1.0, 0.40)
        self.assertGreaterEqual(wrong_drop / correct - 1.0, 0.40)

    def test_reinspection_pushes_east_over_warning_line(self):
        g = GroupKey("FARM_EAST", "GW6.25")
        # 终态（含滞后复检 v2）越线
        self.assertGreater(self.svc.fatigue_rate_25k(g), 0.14)
        # 仅保留 v1（复检尚未补录）时在红线之内
        pre = VerificationService(BucketEngine())
        pre.ingest([e for e in self.events if e.version <= 1])
        self.assertLessEqual(pre.fatigue_rate_25k(g), 0.14)
        # 补录 v2 后版号变化且结论翻越
        self.assertNotEqual(pre.data_version(), self.svc.data_version())

    def test_two_engines_bit_identical(self):
        svc_ls = VerificationService(LatestStateEngine())
        svc_ls.ingest(self.events)
        self.assertEqual(svc_ls.data_version(), self.svc.data_version())
        for g in self.svc.groups():
            self.assertEqual(svc_ls.snapshot(g).curve,
                             self.svc.snapshot(g).curve)

    def test_deterministic_across_runs(self):
        again = generate_events(default_specs())
        svc2 = VerificationService()
        svc2.ingest(again)
        self.assertEqual(svc2.data_version(), self.svc.data_version())


if __name__ == "__main__":
    unittest.main()
