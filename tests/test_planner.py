"""排程器单元测试：对时正确性、限额、两种策略、终点敲击数。"""

import itertools
import unittest

from app import planner


def replay(plan):
    """按步骤逐步模拟，返回终点 (hand, next_strike)。"""
    h, n = plan["hand"], plan["next_strike"]
    for step in plan["steps"]:
        if step["action"] == planner.ACTION_ADVANCE_ENGAGED:
            h = planner.add_hours(h, step["hours"])
            n = planner.add_strikes(n, step["hours"])
        elif step["action"] == planner.ACTION_ADVANCE_SILENT:
            h = planner.add_hours(h, step["hours"])
        elif step["action"] == planner.ACTION_STRIKE_ONLY:
            n = planner.add_strikes(n, step["planned_strikes"])
        else:
            raise AssertionError(step["action"])
    return h, n


class PlannerTest(unittest.TestCase):
    def test_every_face_combination_feasible_at_sufficient_limit(self):
        for hand, next_strike, target in itertools.product(range(1, 13), repeat=3):
            required = planner.required_strike_rounds(next_strike, target)
            for strategy in planner.STRATEGIES:
                plan = planner.build_plan(hand, next_strike, target,
                                         required, strategy)
                self.assertTrue(plan["feasible"], (hand, next_strike, target, strategy))
                h, n = replay(plan)
                self.assertEqual((h, n), (target, planner.next_hour(target)))
                self.assertEqual(plan["total_strikes"], required)

    def test_insufficient_limit_is_infeasible(self):
        for hand, next_strike, target in itertools.product(range(1, 13), repeat=3):
            required = planner.required_strike_rounds(next_strike, target)
            if required == 0:
                continue
            plan = planner.build_plan(hand, next_strike, target, required - 1)
            self.assertFalse(plan["feasible"])
            self.assertIn("停工", plan["reason"])

    def test_zero_limit_when_already_aligned(self):
        plan = planner.build_plan(6, 7, 6, 0)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["steps"], [])

    def test_turn_sixty_degrees_min_strikes(self):
        # 针 3 点，下一次敲 5；目标 6 点：required=(7-5)%12=2，距离 3 小时
        plan = planner.build_plan(3, 5, 6, 8, planner.STRATEGY_MIN_STRIKES)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["total_strikes"], 2)
        actions = [s["action"] for s in plan["steps"]]
        self.assertEqual(actions, [planner.ACTION_ADVANCE_ENGAGED,
                                   planner.ACTION_ADVANCE_SILENT])
        self.assertEqual(plan["steps"][0]["hours"], 2)
        self.assertEqual(plan["silent_hours"], 1)

    def test_min_disengage_uses_no_silent_hours_when_budget_allows(self):
        # 针 3，下一次 5，目标 6，限额给足 14：required=2，dist=3，k0=14
        plan = planner.build_plan(3, 5, 6, 14, planner.STRATEGY_MIN_DISENGAGE)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["silent_hours"], 0)
        self.assertEqual(plan["total_strikes"], 14)
        self.assertEqual(plan["steps"][0]["action"], planner.ACTION_ADVANCE_ENGAGED)
        self.assertEqual(plan["steps"][0]["hours"], 3)
        self.assertEqual(plan["steps"][0]["planned_strikes"], 3)

    def test_min_disengage_falls_back_when_budget_short(self):
        # 限额 8：required 2，与 2 同余且 <=8 的最大 k 为 2（差 6 为 12 的倍数？不）
        plan = planner.build_plan(3, 5, 6, 8, planner.STRATEGY_MIN_DISENGAGE)
        self.assertTrue(plan["feasible"])
        self.assertEqual(plan["total_strikes"], 2)
        h, n = replay(plan)
        self.assertEqual((h, n), (6, 7))

    def test_limit_reduced_after_mismatch_still_respects_remaining(self):
        # 模拟“已用 5 轮、剩 3 轮”：required=(12-9)%12=3，限额刚好 3
        plan = planner.build_plan(10, 9, 11, 3)
        self.assertTrue(plan["feasible"])
        self.assertLessEqual(plan["total_strikes"], 3)
        h, n = replay(plan)
        self.assertEqual((h, n), (11, 12))

    def test_validation(self):
        with self.assertRaises(ValueError):
            planner.build_plan(0, 1, 2, 3)
        with self.assertRaises(ValueError):
            planner.build_plan(1, 13, 2, 3)
        with self.assertRaises(ValueError):
            planner.build_plan(1, 2, 2, -1)
        with self.assertRaises(ValueError):
            planner.build_plan(1, 2, 2, 3, "nope")

    def test_next_hour_wraps(self):
        self.assertEqual(planner.next_hour(12), 1)
        self.assertEqual(planner.next_hour(6), 7)


if __name__ == "__main__":
    unittest.main()
