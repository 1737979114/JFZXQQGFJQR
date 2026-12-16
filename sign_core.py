# -*- coding: utf-8 -*-
"""每日签到的纯逻辑层：随机回复、奖励预估、后台配置校验。

不导入 AstrBot，方便离线测试。
"""

from __future__ import annotations

import random
import re
from typing import Any

DEFAULT_REPLY = "签到成功，{name}！"

#: 后台最多保存多少条随机回复
MAX_REPLIES = 20
#: 单条回复最大长度
MAX_REPLY_LEN = 120

PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def render_reply(
    templates: list[str] | None,
    values: dict[str, Any],
    rng: random.Random | None = None,
) -> str:
    """从随机回复里挑一条并替换占位符；没配置时用内置文案。"""
    items = [str(item).strip() for item in (templates or []) if str(item).strip()]
    template = (rng or random).choice(items) if items else DEFAULT_REPLY

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values and values[key] is not None:
            return str(values[key])
        return match.group(0)

    return PLACEHOLDER_RE.sub(replace, template).strip()


def estimate(
    *,
    base: int,
    bonus: int,
    cap: int,
    rand_max: int,
    max_award: int,
    remaining: int,
    streak: int,
    last_sign: str,
    today: str,
    yesterday: str,
) -> dict:
    """预估今天签到能拿多少分（min~max），并给出连签变化。

    实际发分会同时受单次上限与每日剩余额度约束，所以区间可能退化成同一个数。
    """
    if str(last_sign or "") == today:
        return {
            "already": True,
            "next_streak": int(streak),
            "streak_points": 0,
            "min": 0,
            "max": 0,
            "remaining": max(0, int(remaining)),
        }

    next_streak = int(streak) + 1 if str(last_sign or "") == yesterday else 1
    streak_points = min(max(next_streak - 1, 0) * int(bonus), int(cap))
    low = max(0, min(int(base) + streak_points, int(max_award), int(remaining)))
    high = max(
        0,
        min(int(base) + streak_points + int(rand_max), int(max_award), int(remaining)),
    )
    return {
        "already": False,
        "next_streak": next_streak,
        "streak_points": streak_points,
        "min": low,
        "max": high,
        "remaining": max(0, int(remaining)),
    }


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on", "开")
    if value is None:
        return default
    return bool(value)


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def normalize_config(payload: Any) -> tuple[dict, str]:
    """校验后台提交的签到配置，返回 ``(updates, error)``。"""
    if not isinstance(payload, dict):
        return {}, "配置格式不对"

    updates = {
        "sign_enable": _as_bool(payload.get("sign_enable"), True),
        "sign_base": _as_int(payload.get("sign_base"), 10, 0, 10000),
        "sign_streak_bonus": _as_int(payload.get("sign_streak_bonus"), 2, 0, 1000),
        "sign_bonus_cap": _as_int(payload.get("sign_bonus_cap"), 20, 0, 10000),
        "sign_random_max": _as_int(payload.get("sign_random_max"), 5, 0, 1000),
        "max_award_per_call": _as_int(
            payload.get("max_award_per_call"), 15, 1, 10000
        ),
        "daily_points_cap": _as_int(
            payload.get("daily_points_cap"), 50, 0, 100000
        ),
    }

    raw_replies = payload.get("sign_replies")
    if raw_replies is None:
        raw_replies = []
    if isinstance(raw_replies, str):
        raw_replies = re.split(r"[\r\n]+", raw_replies)
    if not isinstance(raw_replies, (list, tuple)):
        return updates, "随机回复格式不对"

    replies: list[str] = []
    for item in raw_replies:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > MAX_REPLY_LEN:
            return updates, f"单条随机回复最多 {MAX_REPLY_LEN} 个字"
        if text not in replies:
            replies.append(text)
    if len(replies) > MAX_REPLIES:
        return updates, f"随机回复最多 {MAX_REPLIES} 条"
    updates["sign_replies"] = replies

    return updates, ""
