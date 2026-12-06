"""中断恢复与幂等续排测试：实况登记独立落盘，重启后可从原单接着排。

覆盖需求：
- 续排事务前中断，实测针位/下一次敲击数/已扣放响轮数仍在原单，步骤不回退为待做；
- 重开原单能核对实况与剩余额度，「继续续排」从这笔登记接着排；
- 同一步实况只记一次、放响轮数只扣一次；
- 重复续排幂等，只生效一版新方案；
- 排不出就停工，但实况与已扣轮数保留。
"""

import os
import tempfile
import unittest

from app.app import create_app
from app import planner, service


class RestartRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        # 设到环境变量，模拟“另起进程”用同一个库文件重开服务。
        os.environ["CLOCK_DB"] = self.db_path
        self.app = create_app(self.db_path)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("CLOCK_DB", None)

    def _create(self, hand=3, next_strike=5, target=6, limit=8,
                strategy=planner.STRATEGY_MIN_STRIKES):
        resp = self.client.post("/sessions", data={
            "hand": hand, "next_strike": next_strike, "target": target,
            "limit": limit, "strategy": strategy,
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302, resp.data)
        return int(resp.headers["Location"].rstrip("/").split("/")[-1])

    def _confirm(self, sid, hand, nxt, strikes, step_id=None):
        data = {"actual_hand": hand, "actual_next": nxt,
                "actual_strikes": strikes}
        if step_id is not None:
            data["step_id"] = step_id
        return self.client.post(f"/sessions/{sid}/confirm", data=data,
                                follow_redirects=False)

    def test_crash_between_registration_and_replan_keeps_actuals(self):
        sid = self._create()
        before = service.get_session(sid)
        step_id = before["pending"]["id"]

        # 模拟续排事务执行前进程被杀死：登记事务已提交，续排事务还没开始。
        original_run_replan = service._run_replan

        def crash_then_replan(conn, session_id):
            raise _SimulatedRestart("续排前中断")

        service._run_replan = crash_then_replan
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original_run_replan

        # 重开原单（新的服务实例/连接，同一库文件）核对实况。
        reopened = create_app(self.db_path)
        self.assertNotEqual(reopened, self.app)
        snapshot = service.get_session(sid)

        self.assertEqual(snapshot["status"], "active")
        self.assertTrue(snapshot["needs_replan"])
        # 实测针位、下一次敲击数、已放响轮数都留在原单。
        self.assertEqual(snapshot["hand"], 4)
        self.assertEqual(snapshot["next_strike"], 6)
        self.assertEqual(snapshot["used"], 1)
        self.assertEqual(snapshot["remaining"], 7)
        # 刚回填的一步是“已确认”，不会退回“待回填”。
        current_steps = snapshot["steps"]
        self.assertEqual(current_steps[0]["status"], service.STEP_CONFIRMED)
        self.assertEqual(current_steps[0]["actual_hand"], 4)
        self.assertEqual(current_steps[0]["actual_next"], 6)
        self.assertEqual(current_steps[0]["actual_strikes"], 1)
        # 后续旧步骤已收起；新方案生效前没有新的待回填步骤。
        self.assertTrue(all(s["status"] != service.STEP_PENDING
                            for s in current_steps))
        self.assertIsNone(snapshot["pending"])

    def test_resume_replan_after_restart_continues_from_registration(self):
        sid = self._create()
        step_id = service.get_session(sid)["pending"]["id"]
        original = service._run_replan
        service._run_replan = lambda c, i: (_ for _ in ()).throw(
            _SimulatedRestart("中断"))
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original

        # 重启后通过页面入口继续续排。
        resp = self.client.post(f"/sessions/{sid}/replan",
                                follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        after = service.get_session(sid)
        self.assertFalse(after["needs_replan"])
        self.assertEqual(after["revision"], 2)
        # 新修订从实况 4 点/敲6 续排，且存在可回填步骤。
        self.assertTrue(after["steps"])
        self.assertIsNotNone(after["pending"])
        self.assertEqual(after["pending"]["from_hand"], 4)
        self.assertEqual(after["pending"]["from_next"], 6)
        self.assertEqual(after["used"], 1)
        self.assertEqual(after["remaining"], 7)

        # 接着按新计划走完，最终对齐。
        while service.get_session(sid)["status"] == "active":
            s = service.get_session(sid)
            if not s["pending"]:
                break
            self._confirm(sid, s["pending"]["to_hand"],
                          s["pending"]["to_next"],
                          s["pending"]["planned_strikes"],
                          step_id=s["pending"]["id"])
        final = service.get_session(sid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual((final["hand"], final["next_strike"]), (6, 7))

    def test_repeated_resume_replan_is_idempotent_single_new_revision(self):
        sid = self._create()
        step_id = service.get_session(sid)["pending"]["id"]
        original = service._run_replan
        service._run_replan = lambda c, i: (_ for _ in ()).throw(
            _SimulatedRestart("中断"))
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original

        service.resume_replan(sid)
        revision_once = service.get_session(sid)["revision"]
        plan_steps_once = len(service.get_session(sid)["steps"])
        # 重复续排（重复点击/重复请求）不再产生新修订、不重复建步骤。
        for _ in range(3):
            service.resume_replan(sid)
        again = service.get_session(sid)
        self.assertEqual(again["revision"], revision_once)
        self.assertEqual(len(again["steps"]), plan_steps_once)
        self.assertFalse(again["needs_replan"])
        # 实况仍只记一次、轮数只扣一次。
        self.assertEqual(again["used"], 1)
        confirmed = [s for s in again["history"]
                     if s["status"] == service.STEP_CONFIRMED]
        self.assertEqual(len(confirmed), 1)

    def test_confirm_while_replan_pending_is_rejected(self):
        sid = self._create()
        step_id = service.get_session(sid)["pending"]["id"]
        original = service._run_replan
        service._run_replan = lambda c, i: (_ for _ in ()).throw(
            _SimulatedRestart("中断"))
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original

        # 新方案生效前暂停回填：再提交同一步必须被拒绝，不能重复扣轮。
        resp = self._confirm(sid, 4, 6, 1, step_id=step_id)
        self.assertEqual(resp.status_code, 400)
        snap = service.get_session(sid)
        self.assertEqual(snap["used"], 1)
        self.assertTrue(snap["needs_replan"])

    def test_replan_page_shows_resume_banner_and_no_backfill_form(self):
        sid = self._create()
        step_id = service.get_session(sid)["pending"]["id"]
        original = service._run_replan
        service._run_replan = lambda c, i: (_ for _ in ()).throw(
            _SimulatedRestart("中断"))
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 4, "actual_next": 6, "actual_strikes": 1,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original

        page = self.client.get(f"/sessions/{sid}").get_data(as_text=True)
        self.assertIn("实况已登记，等待续排", page)
        self.assertIn("/replan", page)
        self.assertIn("继续续排", page)
        # 回填表单（含 step_id 隐藏域）在新方案生效前不渲染。
        self.assertNotIn('name="step_id"', page)

        # JSON 接口同样带挂起标记，便于核对。
        payload = self.client.get(f"/api/sessions/{sid}").get_json()
        self.assertTrue(payload["needs_replan"])
        self.assertEqual(payload["hand"], 4)
        self.assertEqual(payload["used"], 1)

    def test_infeasible_after_resume_stalls_but_keeps_actuals(self):
        # required=3, limit=3；第一步实况只走到 11 点/敲10 但已放响 3 轮，
        # 剩余额度 0 而仍需 3 轮，续排无解 -> 停工，实况与已扣轮数保留。
        sid = self._create(hand=9, next_strike=10, target=12, limit=3)
        step_id = service.get_session(sid)["pending"]["id"]
        original = service._run_replan
        service._run_replan = lambda c, i: (_ for _ in ()).throw(
            _SimulatedRestart("中断"))
        try:
            with self.assertRaises(_SimulatedRestart):
                service.confirm_step(sid, {
                    "actual_hand": 11, "actual_next": 10, "actual_strikes": 3,
                    "step_id": step_id,
                })
        finally:
            service._run_replan = original

        registered = service.get_session(sid)
        self.assertTrue(registered["needs_replan"])
        self.assertEqual(registered["used"], 3)

        service.resume_replan(sid)
        stalled = service.get_session(sid)
        self.assertEqual(stalled["status"], "stalled")
        self.assertIn("限额不足", stalled["stop_reason"])
        self.assertFalse(stalled["needs_replan"])
        # 停工不抹掉实况与已扣轮数。
        self.assertEqual(stalled["hand"], 11)
        self.assertEqual(stalled["next_strike"], 10)
        self.assertEqual(stalled["used"], 3)
        self.assertEqual(stalled["remaining"], 0)
        # 终态不能再续排/回填。
        resp = self.client.post(f"/sessions/{sid}/replan")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(service.get_session(sid)["status"], "stalled")

    def test_normal_completion_keeps_single_revision_no_pending_flag(self):
        sid = self._create()
        # 全程与计划一致：不应挂起续排，也不应产生额外修订。
        while True:
            s = service.get_session(sid)
            if s["status"] != "active" or not s["pending"]:
                break
            p = s["pending"]
            resp = self._confirm(sid, p["to_hand"], p["to_next"],
                                 p["planned_strikes"], step_id=p["id"])
            self.assertEqual(resp.status_code, 302)
        final = service.get_session(sid)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["revision"], 1)
        self.assertFalse(final["needs_replan"])
        self.assertEqual((final["hand"], final["next_strike"]), (6, 7))
        # 已完工再点续排是幂等空操作，不改变终态。
        service.resume_replan(sid)
        self.assertEqual(service.get_session(sid)["status"], "completed")

    def test_migration_adds_columns_to_legacy_database(self):
        # 用旧结构（无 needs_replan/replan_prefix）建库，init_db 应自动补列。
        import sqlite3
        legacy = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, updated_at TEXT,
                initial_hand INTEGER, initial_next INTEGER, target INTEGER,
                limit_rounds INTEGER, strategy TEXT, hand INTEGER, next_strike INTEGER,
                used_rounds INTEGER DEFAULT 0, revision INTEGER DEFAULT 1,
                status TEXT DEFAULT 'active', stop_reason TEXT DEFAULT ''
            );
            CREATE TABLE steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER, revision INTEGER,
                seq INTEGER, action TEXT, hours INTEGER, planned_strikes INTEGER,
                from_hand INTEGER, from_next INTEGER, to_hand INTEGER, to_next INTEGER,
                status TEXT DEFAULT 'pending', actual_hand INTEGER, actual_next INTEGER,
                actual_strikes INTEGER, mismatched INTEGER DEFAULT 0, confirmed_at TEXT,
                UNIQUE (session_id, revision, seq)
            );
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER,
                created_at TEXT, kind TEXT, message TEXT
            );
            """
        )
        conn.commit()
        conn.close()

        app = create_app(legacy)
        client = app.test_client()
        resp = client.post("/sessions", data={
            "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
            "strategy": planner.STRATEGY_MIN_STRIKES,
        })
        self.assertEqual(resp.status_code, 302)
        sid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        snap = service.get_session(sid)
        self.assertFalse(snap["needs_replan"])
        self.assertTrue(snap["steps"])


class _SimulatedRestart(RuntimeError):
    """模拟服务在实况登记提交后、续排事务前被重启。"""


if __name__ == "__main__":
    unittest.main()
