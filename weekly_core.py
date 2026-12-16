# -*- coding: utf-8 -*-
"""全服周榜结算的纯逻辑层。

只依赖标准库，不导入 AstrBot，方便离线测试。负责：

- 周次、结算时间、周期范围的换算
- 奖励配置的默认值与校验
- 奖励文案

真正的发奖与落库在 :meth:`points_store.PointsStore.settle_weekly`。
"""

from __future__ import annotations

import re
from datetime import datetime, time as dtime, timedelta
from typing import Any

WEEKDAY_NAMES = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}

CARD_LABELS = {
    "sign": "签到补签卡",
    "couple": "恋爱补签卡",
    "friend": "友谊补签卡",
}

REWARD_TYPES = {
    "points": "积分",
    "item": "物品",
    "card": "补签卡",
    "ticket": "抽奖券",
}

#: 最多支持奖励到第几名（后台榜单也只展示到这一名）
MAX_RANKS = 100

#: 积分奖励上限（单次），避免配置成天文数字
MAX_POINTS = 1_000_000

#: 物品 / 补签卡 / 抽奖券一次发放上限
MAX_COUNT = 999

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def default_config() -> dict:
    """默认：每周六 23:59 结算，前三名 400 / 200 / 100 积分。"""
    return {
        "version": 1,
        "enable": True,
        "weekday": 6,
        "time": "23:59",
        "rewards": [
            {"rank": 1, "rank_end": 1, "type": "points", "amount": 400, "count": 400,
             "item": "", "card": "", "pool_id": "", "pool_name": ""},
            {"rank": 2, "rank_end": 2, "type": "points", "amount": 200, "count": 200,
             "item": "", "card": "", "pool_id": "", "pool_name": ""},
            {"rank": 3, "rank_end": 3, "type": "points", "amount": 100, "count": 100,
             "item": "", "card": "", "pool_id": "", "pool_name": ""},
        ],
        "updated_at": "",
    }


def rank_text(rank: int, rank_end: int | None = None) -> str:
    """名次文案：单名次「第 1 名」，区间「第 5~10 名」。"""
    try:
        start = int(rank)
        end = int(rank_end if rank_end is not None else start)
    except (TypeError, ValueError):
        return "该名次"
    return f"第 {start}~{end} 名" if end > start else f"第 {start} 名"


def is_empty_reward(reward: dict) -> bool:
    """0 积分的档位是「上榜但不发奖」的占位，不写流水。"""
    if str(reward.get("type") or "") != "points":
        return False
    try:
        return int(reward.get("amount") or 0) <= 0
    except (TypeError, ValueError):
        return True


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


def parse_time(text: Any) -> tuple[int, int] | None:
    """解析 ``HH:MM``，返回 (时, 分)；非法返回 None。"""
    match = TIME_RE.match(str(text or "").strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def normalize_config(
    raw: Any,
    pools: list[dict] | None = None,
) -> tuple[dict, str]:
    """把后台提交的配置校验成标准结构。

    返回 ``(config, error)``；``error`` 为空串表示通过。``pools`` 传入时
    会校验抽奖券对应的奖池是否存在，并把票券名固化到配置里。
    """
    if not isinstance(raw, dict):
        return default_config(), "配置格式不对"

    config = default_config()
    config["enable"] = _as_bool(raw.get("enable"), True)
    config["weekday"] = _as_int(raw.get("weekday"), 6, 1, 7)
    hh, mm = parse_time(raw.get("time")) or (23, 59)
    config["time"] = f"{hh:02d}:{mm:02d}"

    raw_rewards = raw.get("rewards")
    if not isinstance(raw_rewards, list) or not raw_rewards:
        return config, "至少要配置一个名次的奖励"

    pool_map: dict[str, dict] = {}
    for pool in pools or []:
        pid = str(pool.get("id") or "").strip()
        if pid:
            pool_map[pid] = pool

    rewards: list[dict] = []
    seen_ranks: dict[int, tuple[int, int]] = {}
    for index, item in enumerate(raw_rewards[:MAX_RANKS]):
        if not isinstance(item, dict):
            return config, f"第 {index + 1} 条奖励格式不对"
        rank = _as_int(item.get("rank"), index + 1, 1, MAX_RANKS)
        rank_end = _as_int(
            item.get("rank_end", item.get("rank_to")), rank, rank, MAX_RANKS
        )
        duplicated = [n for n in range(rank, rank_end + 1) if n in seen_ranks]
        if duplicated:
            first = duplicated[0]
            first_span = seen_ranks[first]
            if len(duplicated) > 1:
                return config, (
                    f"{rank_text(rank, rank_end)}里有多个名次已配置过"
                    f"（第 {first} 名与「{rank_text(*first_span)}」重叠）"
                )
            if first_span == (rank, rank_end):
                return config, f"{rank_text(rank, rank_end)}重复配置了"
            return config, (
                f"第 {first} 名已经配置过（与「{rank_text(*first_span)}」重叠）"
            )

        rtype = str(item.get("type") or "points").strip().lower()
        if rtype not in REWARD_TYPES:
            return config, f"{rank_text(rank, rank_end)}的奖励类型不支持：{rtype}"

        reward = {
            "rank": rank,
            "rank_end": rank_end,
            "type": rtype,
            "amount": 0,
            "count": 1,
            "item": "",
            "card": "",
            "pool_id": "",
            "pool_name": "",
        }

        if rtype == "points":
            raw_amount = item.get("amount")
            if raw_amount in (None, ""):
                raw_amount = item.get("count")
            # 允许 0：表示这个名次上榜但不发奖
            amount = _as_int(raw_amount, 0, 0, MAX_POINTS)
            reward["amount"] = amount
            # count 同步存一份，读盘时两种字段都能还原
            reward["count"] = amount
        else:
            count = _as_int(item.get("count"), 0, 0, MAX_COUNT)
            if count <= 0:
                return config, f"{rank_text(rank, rank_end)}的发放数量要在 1~{MAX_COUNT} 之间"
            reward["count"] = count

        if rtype == "item":
            name = str(item.get("item") or item.get("target") or "").strip()
            if not name:
                return config, f"{rank_text(rank, rank_end)}没有选择物品"
            if len(name) > 40:
                return config, f"{rank_text(rank, rank_end)}的物品名太长"
            reward["item"] = name

        elif rtype == "card":
            kind = str(item.get("card") or item.get("target") or "").strip().lower()
            if kind not in CARD_LABELS:
                return config, f"{rank_text(rank, rank_end)}的补签卡类型不对"
            reward["card"] = kind

        elif rtype == "ticket":
            pid = str(item.get("pool_id") or item.get("target") or "").strip()
            if not pid:
                return config, f"{rank_text(rank, rank_end)}没有选择奖池"
            if pools is not None:
                pool = pool_map.get(pid)
                if pool is None:
                    return config, f"{rank_text(rank, rank_end)}的奖池不存在"
                ticket = str(pool.get("ticket_item") or "").strip()
                if not ticket:
                    return config, f"奖池「{pool.get('name') or pid}」没有配置抽奖券"
                reward["pool_id"] = pid
                reward["pool_name"] = str(pool.get("name") or pid)
                reward["item"] = ticket
            else:
                # 读盘时不做奖池校验，沿用保存时固化的票券名
                reward["pool_id"] = pid
                reward["pool_name"] = str(item.get("pool_name") or "").strip()
                reward["item"] = str(item.get("item") or "").strip()

        for n in range(rank, rank_end + 1):
            seen_ranks[n] = (rank, rank_end)
        rewards.append(reward)

    rewards.sort(key=lambda r: r["rank"])
    if not rewards:
        return config, "至少要配置一个名次的奖励"
    config["rewards"] = rewards
    config["updated_at"] = str(raw.get("updated_at") or "")
    return config, ""


def reward_by_rank(config: dict) -> dict[int, dict]:
    """把档位（可能是 5~10 这样的区间）摊成「名次 -> 奖励」。"""
    out: dict[int, dict] = {}
    for reward in config.get("rewards") or []:
        try:
            start = int(reward.get("rank") or 0)
            end = int(reward.get("rank_end") or start)
        except (TypeError, ValueError):
            continue
        if start <= 0:
            continue
        end = max(start, end)
        for rank in range(start, end + 1):
            item = dict(reward)
            item["rank"] = rank
            item["rank_end"] = rank
            out[rank] = item
    return out


def reward_text(reward: dict) -> str:
    """给人看的奖励文案，如「+400 积分」。"""
    rtype = str(reward.get("type") or "")
    if rtype == "points":
        amount = int(reward.get("amount") or 0)
        return f"+{amount} 积分" if amount > 0 else "0 积分"
    if rtype == "item":
        return f"物品「{reward.get('item') or ''}」×{int(reward.get('count') or 1)}"
    if rtype == "card":
        label = CARD_LABELS.get(str(reward.get("card") or ""), "补签卡")
        return f"{label} ×{int(reward.get('count') or 1)}"
    if rtype == "ticket":
        name = reward.get("pool_name") or "抽奖"
        return f"「{name}」抽奖券 ×{int(reward.get('count') or 1)}"
    return "奖励"


def week_key(moment: datetime) -> str:
    """ISO 周次，如 ``2026-W46``。"""
    iso = moment.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def week_label(moment: datetime) -> str:
    """给人看的周次，如「2026 第 46 周（11-09 ~ 11-15）」。"""
    iso = moment.isocalendar()
    monday = moment.date() - timedelta(days=moment.isoweekday() - 1)
    sunday = monday + timedelta(days=6)
    return (
        f"{iso[0]} 第 {iso[1]:02d} 周"
        f"（{monday.strftime('%m-%d')} ~ {sunday.strftime('%m-%d')}）"
    )


def period_start(moment: datetime) -> datetime:
    """该周周一 00:00。"""
    monday = moment.date() - timedelta(days=moment.isoweekday() - 1)
    return datetime.combine(monday, dtime.min)


def latest_due(now: datetime, weekday: int, hh: int, mm: int) -> datetime:
    """最近一次已经到点的结算时间（<= now）。"""
    days_back = (now.isoweekday() - weekday) % 7
    day = now.date() - timedelta(days=days_back)
    due = datetime.combine(day, dtime(hh, mm))
    if due > now:
        due -= timedelta(days=7)
    return due


def next_due(now: datetime, weekday: int, hh: int, mm: int) -> datetime:
    """下一次结算时间（> now）。"""
    due = latest_due(now, weekday, hh, mm)
    if due <= now:
        due += timedelta(days=7)
    return due


def is_late(now: datetime, due: datetime) -> bool:
    """超过 2 小时才结的，标记为补结算。"""
    return now - due > timedelta(hours=2)
