"""服务层与网页流程测试：对时、回填、异常续排、限额扣除、停工。"""

import os
import tempfile
import unittest

from app.app import create_app
from app import planner, service


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.app = create_app(self.db)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # ---------- helpers ----------
    def _create(self, hand, next_strike, target, limit,
                strategy=planner.STRATEGY_MIN_STRIKES):
        resp = self.client.post("/sessions", data={
            "hand": hand, "next_strike": next_strike, "target": target,
            "limit": limit, "strategy": strategy,
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, resp.data)
        sid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        return sid, service.get_session(sid)

    def _confirm(self, sid, actual_hand, actual_next, actual_strikes, step_id=None):
        data = {
            "actual_hand": actual_hand,
            "actual_next": actual_next,
            "actual_strikes": actual_strikes,
        }
        if step_id is not None:
            data["step_id"] = step_id
        return self.client.post(f"/sessions/{sid}/confirm", data=data,
                                follow_redirects=False)

    def _step_as_planned(self, sid, session):
        pending = session["pending"]
        return self._confirm(sid, pending["to_hand"], pending["to_next"],
                             pending["planned_strikes"], step_id=pending["id"])

    def _complete_all(self, sid):
        session = service.get_session(sid)
        while session["status"] == "active" and session["pending"]:
            self._step_as_planned(sid, session)
            session = service.get_session(sid)
        return session

    # ---------- tests ----------
    def test_create_and_complete_plan(self):
        sid, session = self._create(3, 5, 6, 8)
        self.assertEqual(session["status"], "active")
        self.assertEqual(len(session["steps"]), 2)  # 顺拨2, 脱开顺拨1
        self.assertEqual(session["steps"][0]["action"],
                         planner.ACTION_ADVANCE_ENGAGED)
        self.assertEqual(session["steps"][1]["action"],
                         planner.ACTION_ADVANCE_SILENT)
        final = self._complete_all(sid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final["hand"], final["next_strike"]), (6, 7))
        self.assertEqual(final["used"], 2)

    def test_min_disengage_plan_uses_strikes_for_hours(self):
        sid, session = self._create(
            3, 5, 6, 14, strategy=planner.STRATEGY_MIN_DISENGAGE)
        self.assertEqual(session["steps"][0]["action"],
                         planner.ACTION_ADVANCE_ENGAGED)
        self.assertEqual(session["steps"][0]["hours"], 3)
        self.assertEqual(session["steps"][0]["planned_strikes"], 3)
        self.assertEqual(session["steps"][1]["action"],
                         planner.ACTION_STRIKE_ONLY)
        final = self._complete_all(sid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final["hand"], final["next_strike"]), (6, 7))
        self.assertEqual(final["used"], 14)

    def test_insufficient_limit_stops_at_creation(self):
        sid, session = self._create(1, 1, 2, 0)
        self.assertEqual(session["status"], "stalled")
        self.assertIn("停工", session["stop_reason"])
        self.assertEqual(session["steps"], [])

    def test_mismatch_rescinds_and_replans_with_deducted_budget(self):
        sid, session = self._create(3, 5, 6, 8)
        # 第一步计划顺拨2并放响2轮；实际只拨1小时、放响1轮，下一次变6。
        resp = self._confirm(sid, actual_hand=4, actual_next=6,
                             actual_strikes=1)
        self.assertEqual(resp.status_code, 302)
        session = service.get_session(sid)
        self.assertEqual(session["revision"], 2)
        self.assertEqual(session["used"], 1)
        self.assertEqual(session["remaining"], 7)
        # 旧修订的待做步骤被收起
        old = [s for s in service.get_session(sid)["history"]
               if s["revision"] == 1]
        self.assertTrue(all(s["status"] == "superseded" for s in old[1:]))
        # 新计划从实况 4 点 / 下一次6 续排到 6 点/下一次7
        self.assertTrue(session["steps"])
        final = self._complete_all(sid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final["hand"], final["next_strike"]), (6, 7))
        self.assertEqual(final["used"], 1 + sum(
            s["actual_strikes"] for s in service.get_session(sid)["steps"]
            if s["status"] == "confirmed"))

    def test_mismatch_can_lead_to_stall(self):
        # required=3, limit=3；第一步计划顺拨3放响3。
        # 实际只拨到 11 点、下一次仍为 10，但已放响 3 轮：剩余 0，
        # 而按实况仍需 3 轮，续排无解 -> 停工。
        sid, session = self._create(9, 10, 12, 3)
        self.assertEqual(session["status"], "active")
        self._confirm(sid, actual_hand=11, actual_next=10, actual_strikes=3)
        session = service.get_session(sid)
        self.assertEqual(session["used"], 3)
        self.assertEqual(session["status"], "stalled")
        self.assertIn("限额不足", session["stop_reason"])

    def test_mismatch_already_aligned_completes(self):
        sid, session = self._create(3, 5, 6, 8)
        # 实际直接已经对齐（针6、下一次7），虽然与第一步计划不同
        self._confirm(sid, actual_hand=6, actual_next=7, actual_strikes=2)
        session = service.get_session(sid)
        self.assertEqual(session["status"], "completed")
        self.assertEqual(session["used"], 2)

    def test_stale_step_id_is_rejected(self):
        sid, session = self._create(3, 5, 6, 8)
        pending = session["pending"]
        # 第一次用正确 step_id 回填，但给错实况，触发续排
        self._confirm(sid, 4, 6, 1, step_id=pending["id"])
        # 同一旧 step_id 再提交一次（例如浏览器重复提交）必须被拒绝
        resp = self._confirm(sid, 4, 6, 1, step_id=pending["id"])
        self.assertEqual(resp.status_code, 400)
        session = service.get_session(sid)
        self.assertEqual(session["used"], 1)
        self.assertEqual(session["revision"], 2)
        # 用新的 step_id 继续则正常
        resp = self._step_as_planned(sid, session)
        self.assertEqual(resp.status_code, 302)

    def test_double_submit_does_not_double_count(self):
        sid, session = self._create(3, 5, 6, 8)
        pending = session["pending"]
        payload = {"actual_hand": pending["to_hand"],
                   "actual_next": pending["to_next"],
                   "actual_strikes": pending["planned_strikes"],
                   "step_id": pending["id"]}
        first = self.client.post(f"/sessions/{sid}/confirm", data=payload)
        second = self.client.post(f"/sessions/{sid}/confirm", data=payload)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 400)
        session = service.get_session(sid)
        self.assertEqual(session["used"], pending["planned_strikes"])

    def test_actual_over_limit_stops(self):
        sid, session = self._create(9, 10, 12, 3)
        # 计划第一步放响3；实际放响 5，覆盖限额后仍不对齐
        self._confirm(sid, actual_hand=11, actual_next=9, actual_strikes=5)
        session = service.get_session(sid)
        self.assertEqual(session["status"], "stalled")
        self.assertIn("超过限额", session["stop_reason"])
        self.assertEqual(session["used"], 5)

    def test_aligned_but_over_limit_still_stops(self):
        # 限额 2，实况已对齐（针6/下一次7）但实际放响 5 轮，超限须停工核对
        sid, session = self._create(3, 5, 6, 2)
        self._confirm(sid, actual_hand=6, actual_next=7, actual_strikes=5)
        session = service.get_session(sid)
        self.assertEqual(session["status"], "stalled")
        self.assertEqual(session["used"], 5)
        self.assertIn("超过限额", session["stop_reason"])

    def test_validation_rejects_bad_input(self):
        resp = self.client.post("/sessions", data={
            "hand": 0, "next_strike": 5, "target": 6, "limit": 8,
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不能小于", resp.get_data(as_text=True))
        resp = self.client.post("/sessions", data={
            "hand": 3, "next_strike": 5, "target": 6, "limit": -1,
        })
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/sessions", data={
            "hand": 3, "next_strike": 5, "target": 6, "limit": "abc",
        })
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/sessions", data={
            "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
            "strategy": "bogus",
        })
        self.assertEqual(resp.status_code, 400)

    def test_seeded_demo_state_persists(self):
        sid, session = self._create(3, 5, 6, 8)
        # 新增进程级连接后记录仍在（SQLite 文件持久化）
        again = service.get_session(sid)
        self.assertEqual(again["created_at"], session["created_at"])

    def test_cannot_confirm_after_terminal(self):
        sid, session = self._create(9, 10, 12, 3)
        self._confirm(sid, actual_hand=11, actual_next=10, actual_strikes=3)
        session = service.get_session(sid)
        self.assertEqual(session["status"], "stalled")
        resp = self._confirm(sid, 1, 2, 0)
        self.assertEqual(resp.status_code, 400)

    def test_api_returns_plan_and_mismatch_flags(self):
        sid, _ = self._create(3, 5, 6, 8)
        resp = self.client.get(f"/api/sessions/{sid}")
        self.assertEqual(resp.status_code, 200)
        payload = resp.get_json()
        self.assertEqual(len(payload["steps"]), 2)
        self.assertEqual(payload["steps"][0]["action_label"], "顺拨并放响")
        self.assertTrue(payload["steps"][0]["planned_strikes"])

    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"ok": True})


if __name__ == "__main__":
    unittest.main()
