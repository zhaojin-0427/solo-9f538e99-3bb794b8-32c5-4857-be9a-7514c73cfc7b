"""会话编排：建单、排程落库、逐步回填、偏差收起旧步骤并按实况续排。"""

from __future__ import annotations

import os
import sqlite3

from . import db, planner

STATUS_ACTIVE = "active"
STATUS_COMPLETED = "completed"
STATUS_STALLED = "stalled"

STEP_PENDING = "pending"
STEP_CONFIRMED = "confirmed"
STEP_SUPERSEDED = "superseded"

ACTION_LABELS = {
    planner.ACTION_ADVANCE_ENGAGED: "顺拨并放响",
    planner.ACTION_ADVANCE_SILENT: "脱开报时轮顺拨",
    planner.ACTION_STRIKE_ONLY: "只放响不拨针",
}


class ServiceError(Exception):
    """可直接展示给师傅的业务错误。"""


def _int_field(data, name: str, label: str, minimum: int, maximum: int | None = None) -> int:
    raw = data.get(name)
    if raw is None or str(raw).strip() == "":
        raise ServiceError(f"请填写{label}")
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise ServiceError(f"{label}必须是整数") from exc
    if value < minimum:
        raise ServiceError(f"{label}不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ServiceError(f"{label}不能大于 {maximum}")
    return value


def _event(conn, session_id: int, kind: str, message: str) -> None:
    conn.execute(
        "INSERT INTO events (session_id, created_at, kind, message) VALUES (?, ?, ?, ?)",
        (session_id, db.now_iso(), kind, message),
    )


def _insert_plan(conn, session_id: int, revision: int, plan: dict) -> None:
    for step in plan["steps"]:
        conn.execute(
            """
            INSERT INTO steps
                (session_id, revision, seq, action, hours, planned_strikes,
                 from_hand, from_next, to_hand, to_next)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, revision, step["seq"], step["action"], step["hours"],
             step["planned_strikes"], step["from_hand"], step["from_next"],
             step["to_hand"], step["to_next"]),
        )


def _session_row(conn, session_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise ServiceError("找不到这次调校记录")
    return row


def _pending_step(conn, session_id: int, revision: int) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT * FROM steps
        WHERE session_id = ? AND revision = ? AND status = ?
        ORDER BY seq LIMIT 1
        """,
        (session_id, revision, STEP_PENDING),
    ).fetchone()


def _mark_stalled(conn, row: sqlite3.Row, hand: int, next_strike: int,
                  used: int, reason: str) -> None:
    conn.execute(
        """
        UPDATE sessions
        SET hand = ?, next_strike = ?, used_rounds = ?, status = ?,
            stop_reason = ?, needs_replan = 0, replan_prefix = '', updated_at = ?
        WHERE id = ?
        """,
        (hand, next_strike, used, STATUS_STALLED, reason, db.now_iso(), row["id"]),
    )
    _event(conn, row["id"], "stalled", f"停工：{reason}")


def _mark_completed(conn, row: sqlite3.Row, hand: int, next_strike: int,
                    used: int, note: str) -> None:
    conn.execute(
        """
        UPDATE sessions
        SET hand = ?, next_strike = ?, used_rounds = ?, status = ?,
            stop_reason = '', needs_replan = 0, replan_prefix = '', updated_at = ?
        WHERE id = ?
        """,
        (hand, next_strike, used, STATUS_COMPLETED, db.now_iso(), row["id"]),
    )
    _event(conn, row["id"], "completed", note)


def create_session(data) -> int:
    hand = _int_field(data, "hand", "当前针位", 1, 12)
    next_strike = _int_field(data, "next_strike", "下一次敲击数", 1, 12)
    target = _int_field(data, "target", "目标整点", 1, 12)
    limit = _int_field(data, "limit", "允许再放响的轮数", 0, 999)
    strategy = (data.get("strategy") or planner.STRATEGY_MIN_STRIKES).strip()
    if strategy not in planner.STRATEGIES:
        raise ServiceError("未知排程方案")

    plan = planner.build_plan(hand, next_strike, target, limit, strategy)

    conn = db.connect()
    try:
        db.init_db(conn)
        with db.transaction(conn):
            cur = conn.execute(
                """
                INSERT INTO sessions
                    (created_at, updated_at, initial_hand, initial_next, target,
                     limit_rounds, strategy, hand, next_strike, used_rounds,
                     revision, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)
                """,
                (db.now_iso(), db.now_iso(), hand, next_strike, target,
                 limit, strategy, hand, next_strike, STATUS_ACTIVE),
            )
            session_id = int(cur.lastrowid)
            _event(conn, session_id, "created",
                   f"建单：针位 {hand} 点，下一次敲 {next_strike} 下，"
                   f"目标 {target} 点，限额 {limit} 轮。")

            if not plan["feasible"]:
                _mark_stalled(conn, _session_row(conn, session_id), hand,
                              next_strike, 0, plan["reason"])
            elif not plan["steps"]:
                _mark_completed(conn, _session_row(conn, session_id), hand,
                                next_strike, 0,
                                "起点已在目标整点且报时对位，无需调校。")
            else:
                _insert_plan(conn, session_id, 1, plan)
                _event(conn, session_id, "planned",
                       f"按「{planner.STRATEGY_LABELS[strategy]}」排出 "
                       f"{len(plan['steps'])} 步，计划放响 {plan['total_strikes']} 轮，"
                       f"脱开顺拨 {plan['silent_hours']} 小时。")
        return session_id
    finally:
        conn.close()


def get_session(session_id: int) -> dict:
    conn = db.connect()
    try:
        db.init_db(conn)
        row = _session_row(conn, session_id)
        steps = conn.execute(
            """
            SELECT * FROM steps WHERE session_id = ? AND revision = ?
            ORDER BY seq
            """,
            (session_id, row["revision"]),
        ).fetchall()
        history = conn.execute(
            """
            SELECT * FROM steps WHERE session_id = ? AND revision < ?
            ORDER BY revision DESC, seq
            """,
            (session_id, row["revision"]),
        ).fetchall()
        events = conn.execute(
            "SELECT * FROM events WHERE session_id = ? ORDER BY id DESC LIMIT 40",
            (session_id,),
        ).fetchall()
        pending = next((s for s in steps if s["status"] == STEP_PENDING), None)
        remaining = max(row["limit_rounds"] - row["used_rounds"], 0)
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "initial_hand": row["initial_hand"],
            "initial_next": row["initial_next"],
            "target": row["target"],
            "limit": row["limit_rounds"],
            "used": row["used_rounds"],
            "remaining": remaining,
            "strategy": row["strategy"],
            "strategy_label": planner.STRATEGY_LABELS.get(row["strategy"], row["strategy"]),
            "hand": row["hand"],
            "next_strike": row["next_strike"],
            "descendant_hour": planner.next_hour(row["hand"]),
            "aligned": planner.is_aligned(row["hand"], row["next_strike"], row["target"]),
            "required_now": planner.required_strike_rounds(row["next_strike"], row["target"]),
            "hours_now": planner.hours_to_target(row["hand"], row["target"]),
            "revision": row["revision"],
            "status": row["status"],
            "stop_reason": row["stop_reason"],
            "needs_replan": bool(row["needs_replan"]),
            "replan_prefix": row["replan_prefix"],
            "steps": [dict(s) for s in steps],
            "history": [dict(s) for s in history],
            "events": [dict(e) for e in events],
            "pending": dict(pending) if pending else None,
            "action_labels": ACTION_LABELS,
        }
    finally:
        conn.close()


def list_sessions() -> list[dict]:
    conn = db.connect()
    try:
        db.init_db(conn)
        rows = conn.execute(
            """
            SELECT id, created_at, updated_at, initial_hand, initial_next,
                   target, limit_rounds, used_rounds, status, revision
            FROM sessions ORDER BY id DESC LIMIT 50
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def confirm_step(session_id: int, data) -> dict:
    """回填当前步的实际结果；拆成两个独立提交的事务，实况登记绝不因续排中断而回滚。

    事务一（登记，先落盘）：写入本步实况、照扣放响轮数、更新实测针位/敲击数、
    收起后续旧步骤；若还需续排则置 ``needs_replan=1`` 并提交。
    事务二（续排，可重试）：仅当挂起标记存在时按实况生成新修订，幂等且只生效一版。
    即使服务在两事务之间重启，重开原单仍能看到实况与剩余额度，从这笔登记接着排。
    """
    actual_hand = _int_field(data, "actual_hand", "实际针位", 1, 12)
    actual_next = _int_field(data, "actual_next", "实际下一次敲击数", 1, 12)
    actual_strikes = _int_field(data, "actual_strikes", "本步实际放响轮数", 0, 999)

    conn = db.connect()
    try:
        db.init_db(conn)

        # ---- 事务一：实况登记（独立提交，先于续排持久化）----
        with db.transaction(conn):
            row = _session_row(conn, session_id)
            if row["status"] != STATUS_ACTIVE:
                raise ServiceError("这次调校已结束，不能再回填")
            if row["needs_replan"]:
                raise ServiceError(
                    "上一步的实况已登记、续排尚未完成，请先点「继续续排」再回填。"
                )
            pending = _pending_step(conn, session_id, row["revision"])
            if pending is None:
                raise ServiceError("当前没有待回填的步骤")

            requested = data.get("step_id")
            if requested is not None and str(requested).strip() != "":
                try:
                    requested_id = int(str(requested).strip())
                except ValueError as exc:
                    raise ServiceError("步骤编号无效") from exc
                if requested_id != pending["id"]:
                    raise ServiceError(
                        "这一步已回填、已被收起或不再是当前步骤，请刷新页面查看最新步骤。"
                    )

            planned_strikes = pending["planned_strikes"]
            mismatch = (actual_hand != pending["to_hand"]
                        or actual_next != pending["to_next"]
                        or actual_strikes != planned_strikes)
            used = row["used_rounds"] + actual_strikes

            # 原子地把该步从“待回填”置为“已确认”；并发/重复提交只有一笔生效，
            # 实况只记一次、放响轮数只扣一次。
            conn.execute(
                """
                UPDATE steps
                SET status = ?, actual_hand = ?, actual_next = ?,
                    actual_strikes = ?, mismatched = ?, confirmed_at = ?
                WHERE id = ? AND status = ?
                """,
                (STEP_CONFIRMED, actual_hand, actual_next, actual_strikes,
                 1 if mismatch else 0, db.now_iso(), pending["id"], STEP_PENDING),
            )
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise ServiceError("这一步已被其他窗口回填，请刷新页面查看最新步骤。")

            # 实测针位、下一次敲击数、已放响轮数立即落到调校单主记录上。
            conn.execute(
                """
                UPDATE sessions
                SET hand = ?, next_strike = ?, used_rounds = ?, updated_at = ?
                WHERE id = ?
                """,
                (actual_hand, actual_next, used, db.now_iso(), session_id),
            )

            need_replan, prefix = _settle_registration(
                conn, row, pending, actual_hand, actual_next, actual_strikes, used,
                mismatch,
            )
        # 事务一已提交：此刻重启，实况、扣减、收起状态都已在原单上。

        if not need_replan:
            return {
                "mismatch": False,
                "message": f"第 {pending['seq']} 步回填一致，继续下一步。",
            }

        # ---- 事务二：按实况续排（中断后可安全重试，幂等）----
        if os.environ.get("CLOCK_CRASH_BEFORE_REPLAN") == "1":
            # 仅演示/自测用：登记事务已提交、续排事务尚未开始时强制中断进程，
            # 模拟服务在此窗口重启。正常部署不设置该环境变量即完全不触发。
            raise SystemExit(99)
        message = _run_replan(conn, session_id)
        return {"mismatch": mismatch, "message": message}
    finally:
        conn.close()


def _settle_registration(conn, row: sqlite3.Row, pending: sqlite3.Row,
                         actual_hand: int, actual_next: int, actual_strikes: int,
                         used: int, mismatch: bool) -> tuple[bool, str]:
    """登记事务内的收尾判断：决定是否挂起续排，并写对应流水。

    返回 ``(是否需要续排, 续排说明前缀)``。需要续排时把后续待做步骤收起、
    置 ``needs_replan=1``；新方案生成前不会回填任何新步骤。
    """
    session_id = row["id"]
    if mismatch:
        superseded = conn.execute(
            """
            UPDATE steps SET status = ?
            WHERE session_id = ? AND revision = ? AND seq > ? AND status = ?
            """,
            (STEP_SUPERSEDED, session_id, row["revision"], pending["seq"],
             STEP_PENDING),
        ).rowcount
        prefix = "结果有出入，已收起旧步骤并按实况续排。"
        conn.execute(
            "UPDATE sessions SET needs_replan = 1, replan_prefix = ? WHERE id = ?",
            (prefix, session_id),
        )
        _event(
            conn, session_id, "mismatch",
            f"第 {pending['seq']} 步结果有出入：实际针位 {actual_hand} 点、"
            f"下一次敲 {actual_next} 下、实际放响 {actual_strikes} 轮"
            f"（计划 {pending['planned_strikes']} 轮）。收起后续 "
            f"{superseded} 步，按实况续排；已放响轮数照扣，累计 {used} 轮。",
        )
        return True, prefix

    _event(
        conn, session_id, "confirmed",
        f"第 {pending['seq']} 步（{ACTION_LABELS[pending['action']]}）"
        f"与计划一致；本步放响 {actual_strikes} 轮，累计 {used} 轮。",
    )

    refreshed = _session_row(conn, session_id)
    step_after = _pending_step(conn, session_id, refreshed["revision"])
    if used > refreshed["limit_rounds"]:
        conn.execute(
            """
            UPDATE steps SET status = ?
            WHERE session_id = ? AND revision = ? AND status = ?
            """,
            (STEP_SUPERSEDED, session_id, refreshed["revision"], STEP_PENDING),
        )
        prefix = "本步实际放响已超出限额。"
        conn.execute(
            "UPDATE sessions SET needs_replan = 1, replan_prefix = ? WHERE id = ?",
            (prefix, session_id),
        )
        return True, prefix
    if step_after is None:
        if planner.is_aligned(actual_hand, actual_next, refreshed["target"]):
            prefix = "全部步骤完成，针位与下一次敲击已对齐目标。"
        else:
            # 理论上计划终点必然对齐；若数据异常，按实况补排。
            prefix = "计划走完但实况未对齐，按实况补排。"
        conn.execute(
            "UPDATE sessions SET needs_replan = 1, replan_prefix = ? WHERE id = ?",
            (prefix, session_id),
        )
        return True, prefix
    return False, ""


def resume_replan(session_id: int) -> dict:
    """从已落盘的实况登记继续续排（重启恢复入口）。

    幂等：挂起标记不存在时直接返回当前状态，重复点击/重复请求只生效一版新方案。
    排不出就停工，实况与已扣轮数保留不动。
    """
    conn = db.connect()
    try:
        db.init_db(conn)
        message = _run_replan(conn, session_id)
        return {"message": message}
    finally:
        conn.close()


def _run_replan(conn, session_id: int) -> str:
    """在独立事务里执行一次续排；靠 ``needs_replan`` 标记保证幂等。"""
    with db.transaction(conn):
        row = _session_row(conn, session_id)
        if not row["needs_replan"]:
            # 幂等：重复续排请求直接返回当前状态，不再生成新修订。
            if row["status"] == STATUS_COMPLETED:
                return "续排已完成，本单已完工。"
            if row["status"] == STATUS_STALLED:
                return f"无解，停工：{row['stop_reason']}"
            return "新方案已生效，无需重复续排，请直接回填当前步骤。"
        prefix = row["replan_prefix"] or "按实况续排。"
        return _reschedule(conn, row, row["hand"], row["next_strike"],
                           row["used_rounds"], prefix)


def _reschedule(conn, row: sqlite3.Row, hand: int, next_strike: int,
                used: int, prefix: str) -> str:
    """按实况从新修订续排；无解则停工。返回展示消息。

    本函数运行在续排事务内，所有出口都会清掉 ``needs_replan`` 挂起标记；
    无论调用几次，同一笔登记只产生一版新修订。
    """
    session_id = row["id"]
    limit = row["limit_rounds"]
    remaining = limit - used

    # 无论续排还是停工，当前修订里尚未做的步骤都作废（重试时为幂等空操作）。
    conn.execute(
        """
        UPDATE steps SET status = ?
        WHERE session_id = ? AND revision = ? AND status = ?
        """,
        (STEP_SUPERSEDED, session_id, row["revision"], STEP_PENDING),
    )

    # 放响轮数照扣；已超出限额则没有继续操作的余地，一律停工核对。
    if used > limit:
        reason = (f"已放响 {used} 轮，超过限额 {limit} 轮，超出 {used - limit} 轮，"
                  f"无额度继续，应停工核对。")
        _mark_stalled(conn, row, hand, next_strike, used, reason)
        return f"无解，停工：{reason}"

    if planner.is_aligned(hand, next_strike, row["target"]):
        _mark_completed(conn, row, hand, next_strike, used,
                        f"{prefix} 实况已在目标整点且报时对位，无需再排步骤。")
        return "实况已对齐目标，无需再排步骤。"

    plan = planner.build_plan(hand, next_strike, row["target"], remaining, row["strategy"])
    revision = row["revision"] + 1
    if not plan["feasible"]:
        _mark_stalled(conn, row, hand, next_strike, used, plan["reason"])
        return f"无解，停工：{plan['reason']}"
    if not plan["steps"]:
        _mark_completed(conn, row, hand, next_strike, used,
                        f"{prefix} 按实况核对后已对齐，无需更多步骤。")
        return "按实况核对后已对齐，无需更多步骤。"

    conn.execute(
        """
        UPDATE sessions
        SET revision = ?, needs_replan = 0, replan_prefix = '', updated_at = ?
        WHERE id = ?
        """,
        (revision, db.now_iso(), session_id),
    )
    _insert_plan(conn, session_id, revision, plan)
    _event(
        conn, session_id, "replanned",
        f"{prefix} 新修订 v{revision}：{len(plan['steps'])} 步，"
        f"计划再放响 {plan['total_strikes']} 轮，脱开顺拨 {plan['silent_hours']} 小时；"
        f"剩余额度 {remaining} 轮。",
    )
    return (f"已收起旧步骤并按实况续排：新计划 {len(plan['steps'])} 步，"
            f"再放响 {plan['total_strikes']} 轮，脱开顺拨 {plan['silent_hours']} 小时。")


def delete_session(session_id: int) -> None:
    conn = db.connect()
    try:
        db.init_db(conn)
        with db.transaction(conn):
            conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    finally:
        conn.close()
