# -*- coding: utf-8 -*-
"""打卡的纯逻辑 + 本地 JSON 存储。

数据结构（``scope`` 与积分账户一致，都是 ``group:<群号>``）：

    {
      "groups": {
        "group:<群号>": {
          "users": {
            "<openid>": {
              "name": "小明",
              "sessions": [{"date": "2026-10-20", "start": 1710000000, "end": 1710036000}]
            }
          }
        }
      }
    }
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

#: 一周从周一开始
WEEK_START_WEEKDAY = 0


@dataclass
class Session:
    date: str
    start: float
    end: float | None = None

    @property
    def seconds(self) -> float:
        if self.end is None:
            return 0.0
        return max(0.0, self.end - self.start)

    @property
    def running(self) -> bool:
        return self.end is None


def now_ts() -> float:
    return time.time()


def today_str(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or now_ts()).strftime("%Y-%m-%d")


def format_hm(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def format_duration(seconds: float) -> str:
    """秒 -> ``9 小时 23 分``。"""
    total = int(max(0, seconds))
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours} 小时 {minutes} 分"
    if hours:
        return f"{hours} 小时"
    return f"{minutes} 分钟"


def week_bounds(now: float | None = None) -> tuple[float, float]:
    """本周一 00:00 到下周一 00:00 的时间戳。"""
    current = datetime.fromtimestamp(now or now_ts())
    monday = current - timedelta(days=(current.weekday() - WEEK_START_WEEKDAY) % 7)
    start = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=7)).timestamp()


def normalize_scope_key(key: str) -> str:
    """把旧的 ``QQ机器人:GroupMessage:xxx`` 归一成 ``group:xxx``。"""
    raw = str(key or "").strip()
    if not raw or raw.startswith(("group:", "private:")):
        return raw
    if ":" in raw:
        return f"group:{raw.rsplit(':', 1)[-1]}"
    return raw


class ClockStore:
    """打卡记录存储，落盘为 JSON。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"groups": {}}

    # ---------------------------------------------------------------- 读写

    def load(self) -> None:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("groups"), dict):
                    self.data = raw
        except Exception:
            self.data = {"groups": {}}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def normalize_keys(self) -> bool:
        """把历史上按 umo 存的群键改成 ``group:<群号>``，返回是否有改动。"""
        groups = self.data.get("groups")
        if not isinstance(groups, dict):
            self.data = {"groups": {}}
            return False

        changed = False
        merged: dict[str, Any] = {}
        for key, node in groups.items():
            new_key = normalize_scope_key(key)
            if new_key != key:
                changed = True
            if not isinstance(node, dict):
                continue
            target = merged.setdefault(new_key, {"users": {}})
            users = target.setdefault("users", {})
            for user_id, user_node in (node.get("users") or {}).items():
                if user_id not in users:
                    users[user_id] = user_node
                else:
                    sessions = users[user_id].setdefault("sessions", [])
                    sessions.extend(user_node.get("sessions") or [])
        if changed:
            self.data["groups"] = merged
        return changed

    # ---------------------------------------------------------------- 结构

    def _user(self, group: str, user_id: str, name: str = "") -> dict[str, Any]:
        groups = self.data.setdefault("groups", {})
        group_node = groups.setdefault(group, {"users": {}})
        users = group_node.setdefault("users", {})
        node = users.setdefault(user_id, {"name": "", "sessions": []})
        if name:
            node["name"] = name
        node.setdefault("sessions", [])
        return node

    def get_sessions(self, group: str, user_id: str) -> list[Session]:
        node = (
            self.data.get("groups", {}).get(group, {}).get("users", {}).get(user_id, {})
        )
        result = []
        for item in node.get("sessions") or []:
            if not isinstance(item, dict):
                continue
            result.append(
                Session(
                    date=str(item.get("date") or ""),
                    start=float(item.get("start") or 0),
                    end=float(item["end"]) if item.get("end") else None,
                )
            )
        return result

    def last_open_session(self, group: str, user_id: str) -> Session | None:
        for session in reversed(self.get_sessions(group, user_id)):
            if session.running:
                return session
        return None

    # ---------------------------------------------------------------- 打卡

    def clock_in(
        self, group: str, user_id: str, name: str, ts: float | None = None
    ) -> Session | None:
        """上班打卡。已经有未下班的记录时返回 None。"""
        if self.last_open_session(group, user_id):
            return None

        moment = ts or now_ts()
        node = self._user(group, user_id, name)
        node["sessions"].append(
            {"date": today_str(moment), "start": moment, "end": None}
        )
        return Session(date=today_str(moment), start=moment)

    def clock_out(
        self, group: str, user_id: str, name: str, ts: float | None = None
    ) -> Session | None:
        """下班打卡。没有未结束的记录时返回 None。"""
        moment = ts or now_ts()
        node = self._user(group, user_id, name)
        for item in reversed(node.get("sessions") or []):
            if isinstance(item, dict) and not item.get("end"):
                item["end"] = moment
                return Session(
                    date=str(item.get("date") or ""),
                    start=float(item.get("start") or 0),
                    end=moment,
                )
        return None

    # ---------------------------------------------------------------- 统计

    def sessions_between(
        self, group: str, user_id: str, start: float, end: float
    ) -> list[Session]:
        return [
            session
            for session in self.get_sessions(group, user_id)
            if start <= session.start < end
        ]

    def total_seconds(
        self, group: str, user_id: str, start: float, end: float
    ) -> float:
        return sum(
            session.seconds
            for session in self.sessions_between(group, user_id, start, end)
        )

    def group_ranking(
        self, group: str, start: float, end: float
    ) -> list[tuple[str, float, int]]:
        """返回 [(昵称, 总秒数, 天数)]，按工时降序。"""
        users = self.data.get("groups", {}).get(group, {}).get("users", {})
        rows: list[tuple[str, float, int]] = []
        for user_id, node in users.items():
            sessions = self.sessions_between(group, user_id, start, end)
            seconds = sum(session.seconds for session in sessions)
            if seconds <= 0:
                continue
            days = len({session.date for session in sessions if session.seconds > 0})
            name = str(node.get("name") or user_id)
            rows.append((name, seconds, days))
        rows.sort(key=lambda item: item[1], reverse=True)
        return rows


def format_clock_in(session: Session, total_today: float) -> str:
    return (
        f"上班打卡成功：{format_hm(session.start)}\n"
        f"今天累计在岗 {format_duration(total_today)}，别忘了下班打卡。"
    )


def format_clock_out(session: Session, week_total: float, days: int) -> str:
    return (
        f"下班打卡成功：{format_hm(session.end or session.start)}\n"
        f"本次 {format_duration(session.seconds)}，本周累计 {format_duration(week_total)}（{days} 天）。"
    )


def format_week_report(
    name: str, week_total: float, days: int, sessions: list[Session], standard: float
) -> str:
    if not sessions:
        return f"{name} 本周还没有打卡记录，发「上班」开始记录。"

    overtime = week_total - standard * 3600
    lines = [
        f"{name} 的本周工时",
        "",
        f"累计：{format_duration(week_total)}",
        f"打卡：{days} 天",
    ]
    if overtime > 0:
        lines.append(f"超出标准工时 {format_duration(overtime)}")
    else:
        lines.append(f"距离标准工时还差 {format_duration(-overtime)}")

    lines.append("")
    lines.append("最近 5 次：")
    for session in sessions[-5:]:
        if session.running:
            lines.append(f"{session.date}  {format_hm(session.start)} - 未下班")
        else:
            lines.append(
                f"{session.date}  {format_hm(session.start)} - "
                f"{format_hm(session.end or session.start)}  {format_duration(session.seconds)}"
            )
    return "\n".join(lines)


def format_ranking(rows: list[tuple[str, float, int]], limit: int = 10) -> str:
    if not rows:
        return "本周还没有人打卡，发「上班」开个头。"

    lines = ["本周工时榜", ""]
    for index, (name, seconds, days) in enumerate(rows[:limit], 1):
        lines.append(f"{index}. {name}  {format_duration(seconds)}  {days} 天")
    return "\n".join(lines)


def format_usage() -> str:
    return "打卡用法：\n上班 / 下班 —— 打卡\n工时 —— 看本周统计\n工时榜 —— 看群排行"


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
    """校验后台提交的上下班配置。"""
    if not isinstance(payload, dict):
        return {}, "配置格式不对"
    return (
        {
            "clock_enable": _as_bool(payload.get("clock_enable"), True),
            "clock_standard_hours": _as_int(
                payload.get("clock_standard_hours"), 40, 1, 168
            ),
            "clock_points_per_hour": _as_int(
                payload.get("clock_points_per_hour"), 2, 0, 20
            ),
            "clock_points_daily_cap": _as_int(
                payload.get("clock_points_daily_cap"), 10, 0, 10000
            ),
        },
        "",
    )
