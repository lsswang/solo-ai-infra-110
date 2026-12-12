"""主线一（上）：估计器数学性质手算核验。"""

import unittest
from fractions import Fraction

from bearing.estimator import build_curve
from bearing.model import HORIZON_25K, State
from bearing.reference import reference_curve, reference_rates_at


class TestEstimatorHandCalc(unittest.TestCase):
    def setUp(self):
        # 4 台：100h 换新、200h 疲劳、300h 在役删失、满期在役
        self.records = [
            (100, State.REPLACED),
            (200, State.FATIGUE),
            (300, State.RUNNING),
            (HORIZON_25K, State.RUNNING),
        ]
        self.curve = build_curve(self.records)

    def test_hand_calculated_steps(self):
        # t=100: n=4, R = 1/4 = 0.25
        # t=200: 300h 删失尚未发生, n=3, F = 0.75 * 1/3 = 0.25
        p100 = self.curve.value_at(100)
        p200 = self.curve.value_at(200)
        self.assertAlmostEqual(p100.replaced, 0.25, places=12)
        self.assertAlmostEqual(p100.fatigue, 0.0, places=12)
        self.assertAlmostEqual(p200.fatigue, 0.25, places=12)
        self.assertAlmostEqual(p200.replaced, 0.25, places=12)
        # t=300 纯删失，比例不变
        p300 = self.curve.value_at(300)
        self.assertEqual((p300.fatigue, p300.replaced), (0.25, 0.25))

    def test_three_parts_sum_to_one_everywhere(self):
        for h in (0, 50, 100, 150, 200, 300, 999, 25000, 99999):
            p = self.curve.value_at(h)
            self.assertEqual(p.fatigue + p.replaced + p.running, 1.0)

    def test_monotonicity(self):
        fs, rs, ss = [], [], []
        for p in self.curve.points():
            fs.append(p.fatigue)
            rs.append(p.replaced)
            ss.append(p.running)
        self.assertEqual(fs, sorted(fs))
        self.assertEqual(rs, sorted(rs))
        self.assertEqual(ss, sorted(ss, reverse=True))

    def test_before_first_event_is_fully_running(self):
        p = self.curve.value_at(0)
        self.assertEqual((p.fatigue, p.replaced, p.running), (0.0, 0.0, 1.0))

    def test_ties_at_same_hour(self):
        recs = [
            (100, State.FATIGUE),
            (100, State.FATIGUE),
            (100, State.REPLACED),
            (100, State.RUNNING),
        ]
        c = build_curve(recs)
        p = c.value_at(100)
        # 删失先退：n=3；F = 2/3, R = 1/3
        self.assertAlmostEqual(p.fatigue, 2 / 3, places=12)
        self.assertAlmostEqual(p.replaced, 1 / 3, places=12)
        self.assertEqual(p.fatigue + p.replaced + p.running, 1.0)

    def test_degenerate_reverts_to_naive_fraction(self):
        # 无换新、在役均满 25k（不在窗口内删失）
        recs = [
            (500, State.FATIGUE),
            (900, State.FATIGUE),
            (1200, State.FATIGUE),
            (25000, State.RUNNING),
            (25000, State.RUNNING),
        ]
        c = build_curve(recs)
        self.assertTrue(c.is_degenerate)
        p = c.value_at(25000)
        self.assertEqual(p.fatigue, 3 / 5)          # 精确朴素占比
        self.assertEqual(c.naive_failure_fraction, 3 / 5)

    def test_degenerate_with_failure_at_horizon(self):
        recs = [(25000, State.FATIGUE), (25000, State.RUNNING)]
        c = build_curve(recs)
        self.assertTrue(c.is_degenerate)
        self.assertEqual(c.value_at(25000).fatigue, 0.5)

    def test_empty_group(self):
        c = build_curve([])
        self.assertEqual(c.total, 0)
        self.assertEqual(c.value_at(100).running, 1.0)

    def test_matches_fraction_reference(self):
        ref = reference_curve(self.records)
        for (t, rf, rr), p in zip(ref, self.curve.points()):
            self.assertEqual(t, p.hours)
            self.assertAlmostEqual(p.fatigue, float(rf), places=12)
            self.assertAlmostEqual(p.replaced, float(rr), places=12)
        rf, rr, rs = reference_rates_at(self.records, 25000)
        self.assertEqual(rf + rr + rs, Fraction(1))
        p = self.curve.value_at(25000)
        self.assertAlmostEqual(p.fatigue, float(rf), places=12)
        self.assertAlmostEqual(p.running, float(rs), places=12)

    def test_order_independence_in_estimator(self):
        rev = list(reversed(self.records))
        shuffled = [self.records[i] for i in (2, 0, 3, 1)]
        for other in (rev, shuffled):
            c2 = build_curve(other)
            self.assertEqual(c2.times, self.curve.times)
            self.assertEqual(c2.fatigue, self.curve.fatigue)
            self.assertEqual(c2.replaced, self.curve.replaced)


if __name__ == "__main__":
    unittest.main()
