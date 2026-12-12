"""随机化属性测试：大量随机批次上验证全部数学不变量与跨实现一致性。"""

import random
import unittest
from fractions import Fraction

from bearing.engines import BucketEngine, LatestStateEngine
from bearing.model import HORIZON_25K, Event, State
from bearing.reference import reference_rates_at
from bearing.service import VerificationService


class TestFuzzProperties(unittest.TestCase):
    def test_random_batches(self):
        rng = random.Random(2026)
        states = list(State)
        for trial in range(60):
            n = rng.randint(1, 400)
            records = [
                (rng.randint(1, HORIZON_25K + 2000), rng.choice(states))
                for _ in range(n)
            ]
            # 主实现 vs 独立分数参照，在多个小时节点核对
            from bearing.estimator import build_curve
            curve = build_curve(records)
            for h in (0, 1, 5000, 12000, 24999, 25000, 30000):
                p = curve.value_at(h)
                rf, rr, rs = reference_rates_at(records, h)
                self.assertLess(abs(p.fatigue - float(rf)), 1e-12, trial)
                self.assertLess(abs(p.replaced - float(rr)), 1e-12, trial)
                self.assertLess(abs(p.running - float(rs)), 1e-12, trial)
                self.assertEqual(rf + rr + rs, Fraction(1))
                self.assertLess(abs(p.fatigue + p.replaced + p.running - 1.0), 1e-12)

            # 单调性
            pts = curve.points()
            for a, b in zip(pts, pts[1:]):
                self.assertGreaterEqual(b.fatigue + 1e-15, a.fatigue)
                self.assertGreaterEqual(b.replaced + 1e-15, a.replaced)
                self.assertLessEqual(b.running, a.running + 1e-15)

            # 顺序无关：随机重排后曲线逐位相同
            shuffled = records[:]
            rng.shuffle(shuffled)
            self.assertEqual(build_curve(shuffled).points(), pts)

    def test_random_events_two_engines_and_sharding(self):
        rng = random.Random(77)
        events = []
        for i in range(2000):
            farm = f"F{rng.randrange(4)}"
            turbine = f"T{rng.randrange(2)}"
            ver = rng.choice([0, 1, 1, 1, 2])
            events.append(Event(
                f"B{i:05d}", ver, farm, turbine,
                rng.randint(1, 26000), rng.choice(list(State)),
            ))
            if rng.random() < 0.25:  # 重传
                events.append(events[-1])

        ref = VerificationService(BucketEngine())
        ref.ingest(events)
        v_ref = ref.data_version()

        # 乱序 + 分片
        shuffled = events[:]
        rng.shuffle(shuffled)
        svc_shard = VerificationService(BucketEngine())
        for i in range(0, len(shuffled), 53):
            svc_shard.ingest(shuffled[i:i + 53])
        self.assertEqual(svc_shard.data_version(), v_ref)

        svc_ls = VerificationService(LatestStateEngine())
        svc_ls.ingest(shuffled)
        self.assertEqual(svc_ls.data_version(), v_ref)

        for g in ref.groups():
            self.assertEqual(svc_shard.snapshot(g).curve, ref.snapshot(g).curve)
            self.assertEqual(svc_ls.snapshot(g).curve, ref.snapshot(g).curve)
            rep = svc_ls.check_invariants(g)
            self.assertTrue(rep.sums_to_one and rep.monotonic
                            and rep.matches_fraction_reference)


if __name__ == "__main__":
    unittest.main()
