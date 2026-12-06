"""老座钟调校排程器（纯逻辑，不依赖 Flask / SQLite）。

状态：(针位 h, 下一次敲击数 n)，均为 1..12。
一次“放响一轮”使 n 按 1..12 循环前进一格；顺拨一小时若报时轮啮合，
则针位前进一小时且同时放响一轮；脱开报时轮顺拨一小时只前进针位。

目标：针位到达 target，且此时 n == target 的下一小时（target % 12 + 1）。
限额：计划中放响的总轮数不得超过 limit。
"""

from __future__ import annotations

HOURS = 12
STRATEGY_MIN_STRIKES = "min_strikes"
STRATEGY_MIN_DISENGAGE = "min_disengage"
STRATEGIES = (STRATEGY_MIN_STRIKES, STRATEGY_MIN_DISENGAGE)
STRATEGY_LABELS = {
    STRATEGY_MIN_STRIKES: "省响方案（最少放响 / 步数最少）",
    STRATEGY_MIN_DISENGAGE: "省脱方案（少脱机芯，可能多放响）",
}

ACTION_ADVANCE_ENGAGED = "advance_engaged"
ACTION_ADVANCE_SILENT = "advance_silent"
ACTION_STRIKE_ONLY = "strike_only"


def mod12(value: int) -> int:
    """把 1..12 的钟面值规范到 1..12。"""
    return ((value - 1) % HOURS) + 1


def next_hour(hour: int) -> int:
    """钟面整点的下一小时（12 -> 1）。"""
    return mod12(hour + 1)


def add_hours(hand: int, hours: int) -> int:
    """顺拨若干小时后的针位。"""
    return mod12(hand + hours)


def add_strikes(next_strike: int, rounds: int) -> int:
    """放响若干轮后的“下一次敲击数”。"""
    return mod12(next_strike + rounds)


def required_strike_rounds(next_strike: int, target: int) -> int:
    """要让目标针位处的下一次敲击数等于下一小时，共需放响多少轮（模 12 取最小）。"""
    return (next_hour(target) - next_strike) % HOURS


def hours_to_target(hand: int, target: int) -> int:
    """顺拨到目标整点所需的前进小时数（0..11）。"""
    return (target - hand) % HOURS


def is_aligned(hand: int, next_strike: int, target: int) -> bool:
    """针到目标整点，并且下一次敲击数正对下一小时。"""
    return hand == target and next_strike == next_hour(target)


def _validate_face(value: int, name: str) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name}必须是整数")
    if not 1 <= value <= HOURS:
        raise ValueError(f"{name}必须在 1..12 之间")


def _infeasible(reason: str, hand: int, next_strike: int, target: int,
                limit: int, required: int, distance: int) -> dict:
    return {
        "feasible": False,
        "reason": reason,
        "hand": hand,
        "next_strike": next_strike,
        "target": target,
        "limit": limit,
        "required_strikes": required,
        "hours_to_target": distance,
        "total_strikes": 0,
        "silent_hours": 0,
        "steps": [],
    }


def _step(seq: int, action: str, hours: int, strikes: int,
          hand: int, next_strike: int) -> dict:
    """构造一步，并计算计划到达的针位与下一次敲击数。"""
    if action == ACTION_ADVANCE_ENGAGED:
        to_hand = add_hours(hand, hours)
        to_next = add_strikes(next_strike, strikes)
    elif action == ACTION_ADVANCE_SILENT:
        to_hand = add_hours(hand, hours)
        to_next = next_strike
    elif action == ACTION_STRIKE_ONLY:
        to_hand = hand
        to_next = add_strikes(next_strike, strikes)
    else:  # pragma: no cover - 内部错误
        raise AssertionError(f"未知动作 {action}")
    return {
        "seq": seq,
        "action": action,
        "hours": hours,
        "planned_strikes": strikes,
        "from_hand": hand,
        "from_next": next_strike,
        "to_hand": to_hand,
        "to_next": to_next,
    }


def _assemble(hand: int, next_strike: int, target: int, limit: int,
              strategy: str, required: int, distance: int,
              engaged_hours: int, silent_hours: int,
              strike_only_rounds: int) -> dict:
    steps: list[dict] = []
    h, n = hand, next_strike
    seq = 1

    if engaged_hours > 0:
        steps.append(_step(seq, ACTION_ADVANCE_ENGAGED, engaged_hours,
                           engaged_hours, h, n))
        h = add_hours(h, engaged_hours)
        n = add_strikes(n, engaged_hours)
        seq += 1
    if silent_hours > 0:
        steps.append(_step(seq, ACTION_ADVANCE_SILENT, silent_hours, 0, h, n))
        h = add_hours(h, silent_hours)
        seq += 1
    if strike_only_rounds > 0:
        steps.append(_step(seq, ACTION_STRIKE_ONLY, 0, strike_only_rounds, h, n))
        n = add_strikes(n, strike_only_rounds)
        seq += 1

    total_strikes = engaged_hours + strike_only_rounds
    if total_strikes > limit:
        raise AssertionError("内部错误：计划放响数超过限额")
    if not is_aligned(h, n, target):
        raise AssertionError("内部错误：计划终点未对齐目标")

    return {
        "feasible": True,
        "reason": "",
        "strategy": strategy,
        "hand": hand,
        "next_strike": next_strike,
        "target": target,
        "limit": limit,
        "required_strikes": required,
        "hours_to_target": distance,
        "total_strikes": total_strikes,
        "silent_hours": silent_hours,
        "steps": steps,
    }


def build_plan(hand: int, next_strike: int, target: int, limit: int,
               strategy: str = STRATEGY_MIN_STRIKES) -> dict:
    """在限额内排出从 (hand, next_strike) 到目标的步骤。

    两种排法：
    - min_strikes：放响数取理论最小值 required，步数也最少；不足的小时用脱开顺拨。
    - min_disengage：优先把前进小时全部用“顺拨并放响”覆盖，以减少脱机次数；
      如果额度不够覆盖，则用限额内尽量多的放响来减少脱机小时。

    返回可直接展示/落库的 dict；不可行时 feasible=False 并给出原因。
    """
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("放响限额必须是整数")
    if limit < 0:
        raise ValueError("放响限额不能为负数")
    _validate_face(hand, "当前针位")
    _validate_face(next_strike, "下一次敲击数")
    _validate_face(target, "目标整点")
    if strategy not in STRATEGIES:
        raise ValueError("未知排程方案")

    required = required_strike_rounds(next_strike, target)
    distance = hours_to_target(hand, target)

    if limit < required:
        deficit = required - limit
        return _infeasible(
            f"限额不足：至少还需 {required} 轮放响额度，当前只剩 {limit} 轮，"
            f"差 {deficit} 轮，无法在限额内对齐，应停工。",
            hand, next_strike, target, limit, required, distance,
        )

    if strategy == STRATEGY_MIN_STRIKES:
        engaged = min(distance, required)
        silent = distance - engaged
        strike_only = required - engaged
        return _assemble(hand, next_strike, target, limit, strategy,
                         required, distance, engaged, silent, strike_only)

    # 省脱方案：先求“不脱机芯”所需的最小放响数 k0（且与 required 同余）。
    if distance <= required:
        k0 = required
    else:
        # distance - required 在 1..11 之间，故再加一圈 12 即可覆盖所有前进小时。
        k0 = required + HOURS
    if k0 <= limit:
        engaged = distance
        silent = 0
        strike_only = k0 - distance
    else:
        # 额度不足以完全不脱机：取限额内与 required 同余的最大放响数。
        k = limit - ((limit - required) % HOURS)
        engaged = min(distance, k)
        silent = distance - engaged
        strike_only = k - engaged

    return _assemble(hand, next_strike, target, limit, strategy,
                     required, distance, engaged, silent, strike_only)
