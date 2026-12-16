# -*- coding: utf-8 -*-
"""友谊签到（多人）的数据层（只依赖标准库，可独立测试）。

与「恋爱签到（2 人）」类似，但支持 2 人及以上的多人组队：

关系与称呼
  - 2 名女生：默认「闺蜜」，可自定义「鬼蜜」等
  - 2 名男生：默认「兄弟」，备选「基友」「铁子」等
  - 3 人及以上：默认「死党」「挚友团」等，创建时可自定义

签到规则
  - 周期 30 天，团队成员每天都要签到，**当天全员签到才算当日成功**
  - 任何一天有成员漏签，连签中断（不清零、不扣分，次日继续）

积分奖励
  - 满勤 30 天当天，一次性结算：每人 = 100 + 团队人数 × 100
  - 2 人各 300、3 人各 400、4 人各 500，以此类推

数据落在 ``points.db`` 里新增三张表：
  friend_teams       好友团队
  friend_members     团队成员
  friend_checkins    友谊签到明细
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

#: 满勤周期（天）
PERIOD_DAYS = 30

#: 友谊团队全群通用：friend_teams 统一存这个 scope
GLOBAL_SCOPE = "global"
#: 基础积分（每人）
BASE_REWARD = 100
#: 每人额外积分系数（× 团队人数）
PER_PERSON_REWARD = 100


def _today(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class FriendStore:
    """友谊团队与签到存取。"""

    def __init__(self, db_path: str, period_days: int = PERIOD_DAYS, connection=None):
        self.db_path = db_path
        self.period_days = period_days
        if connection is not None:
            self._db = connection
            self._owns_connection = False
        else:
            self._db = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._owns_connection = True
        self._db.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS friend_teams (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                scope      TEXT NOT NULL,
                title      TEXT NOT NULL,
                owner_id   TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'active',
                started_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS friend_members (
                team_id    INTEGER NOT NULL,
                user_id    TEXT NOT NULL,
                name       TEXT,
                joined_at  TEXT,
                PRIMARY KEY (team_id, user_id)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS friend_checkins (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                team_id    INTEGER NOT NULL,
                user_id    TEXT NOT NULL,
                check_date TEXT NOT NULL,
                created_at TEXT,
                UNIQUE (team_id, user_id, check_date)
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fteam_scope "
            "ON friend_teams(scope, status, id)"
        )
        self._db.commit()
        self._migrate_teams_global()

    def _migrate_teams_global(self) -> None:
        """把历史上按群存的友谊团队合并为全服通用（幂等）。

        一个人只能在一个队里：按建队时间先后，后建且成员冲突的队标记为 merged，
        其签到记录并到保留的队上，避免连签丢失。
        """
        rows = self._db.execute(
            "SELECT * FROM friend_teams WHERE scope != ? AND status = 'active' "
            "ORDER BY started_at ASC, id ASC",
            (GLOBAL_SCOPE,),
        ).fetchall()
        if not rows:
            return

        owner: dict[str, int] = {}       # user_id -> team_id
        merged_to: dict[int, int] = {}   # 被合并的队 -> 保留的队
        for r in rows:
            team_id = int(r["id"])
            member_ids = [str(m["user_id"]) for m in self.members(team_id)]
            if any(uid in owner for uid in member_ids):
                self._db.execute(
                    "UPDATE friend_teams SET status = 'merged' WHERE id = ?", (team_id,)
                )
                keeper = next(
                    (owner[uid] for uid in member_ids if uid in owner), None
                )
                if keeper:
                    merged_to[team_id] = keeper
                continue
            for uid in member_ids:
                owner[uid] = team_id
            self._db.execute(
                "UPDATE friend_teams SET scope = ? WHERE id = ?",
                (GLOBAL_SCOPE, team_id),
            )
        self._db.commit()

        for merged_id, keeper_id in merged_to.items():
            self._db.execute(
                "INSERT OR IGNORE INTO friend_checkins "
                "(team_id, user_id, check_date, created_at) "
                "SELECT ?, user_id, check_date, created_at FROM friend_checkins "
                "WHERE team_id = ?",
                (keeper_id, merged_id),
            )
        self._db.commit()

    def close(self) -> None:
        if not getattr(self, "_owns_connection", True):
            return
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------ 团队
    def create_team(
        self,
        scope: str,
        title: str,
        owner_id: str,
        owner_name: str,
        member_ids: list[str],
        member_names: dict[str, str],
    ) -> dict:
        """创建团队，返回 friend_teams 行。成员含 owner 在内的去重列表。"""
        now = datetime.now()
        started = now.strftime("%Y-%m-%d %H:%M:%S")
        expires = (now + timedelta(days=self.period_days)).strftime("%Y-%m-%d %H:%M:%S")
        cur = self._db.execute(
            """
            INSERT INTO friend_teams (scope, title, owner_id, status, started_at, expires_at)
            VALUES (?, ?, ?, 'active', ?, ?)
            """,
            (GLOBAL_SCOPE, title, owner_id, started, expires),
        )
        team_id = int(cur.lastrowid)

        # 成员：owner 一定在内；member_ids 可能为空（先建队后拉人）
        ids = [owner_id]
        for uid in member_ids:
            if uid and uid != owner_id and uid not in ids:
                ids.append(uid)

        joined = _now_iso()
        for uid in ids:
            self._db.execute(
                "INSERT OR IGNORE INTO friend_members (team_id, user_id, name, joined_at) "
                "VALUES (?, ?, ?, ?)",
                (team_id, uid, member_names.get(uid, ""), joined),
            )
        self._db.commit()

        row = self._db.execute(
            "SELECT * FROM friend_teams WHERE id = ?", (team_id,)
        ).fetchone()
        return dict(row)

    def get_team(self, team_id: int) -> dict | None:
        row = self._db.execute(
            "SELECT * FROM friend_teams WHERE id = ?", (team_id,)
        ).fetchone()
        return dict(row) if row else None

    def members(self, team_id: int) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM friend_members WHERE team_id = ? ORDER BY joined_at ASC, user_id ASC",
            (team_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def add_member(self, team_id: int, user_id: str, name: str) -> bool:
        """加入团队。已存在返回 False（幂等）。"""
        self._db.execute(
            "INSERT OR IGNORE INTO friend_members (team_id, user_id, name, joined_at) "
            "VALUES (?, ?, ?, ?)",
            (team_id, user_id, name, _now_iso()),
        )
        self._db.commit()
        return True

    def remove_member(self, team_id: int, user_id: str) -> bool:
        """把成员移出团队，返回是否真的删了。"""
        cur = self._db.execute(
            "DELETE FROM friend_members WHERE team_id = ? AND user_id = ?",
            (team_id, user_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def find_active_team(self, scope: str, user_id: str) -> dict | None:
        """某人当前所在的活跃团队（过期自动标记）。"""
        self._expire_stale(scope)
        row = self._db.execute(
            """
            SELECT t.* FROM friend_teams t
            JOIN friend_members m ON m.team_id = t.id
            WHERE t.scope = ? AND t.status = 'active' AND m.user_id = ?
            ORDER BY t.id DESC LIMIT 1
            """,
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        return dict(row) if row else None

    def list_active_teams(self, scope: str) -> list[dict]:
        self._expire_stale(scope)
        rows = self._db.execute(
            "SELECT * FROM friend_teams WHERE scope = ? AND status = 'active' ORDER BY id DESC",
            (GLOBAL_SCOPE,),
        ).fetchall()
        return [dict(row) for row in rows]

    def disband(self, team_id: int) -> bool:
        cur = self._db.execute(
            "UPDATE friend_teams SET status = 'disbanded' WHERE id = ? AND status = 'active'",
            (team_id,),
        )
        self._db.commit()
        return cur.rowcount > 0

    def rename_team(self, team_id: int, title: str) -> bool:
        """改团队称呼。"""
        title = (title or "").strip()
        if not title:
            return False
        cur = self._db.execute(
            "UPDATE friend_teams SET title = ? WHERE id = ? AND status = 'active'",
            (title, team_id),
        )
        self._db.commit()
        return cur.rowcount > 0

    def _expire_stale(self, scope: str) -> int:
        """到期不失效，自动续期：把过期日往后滚一个周期，直到未来。

        只有主动 /解散团队 才会结束。
        """
        now = datetime.now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        rows = self._db.execute(
            "SELECT id, expires_at FROM friend_teams WHERE status = 'active' AND expires_at <= ?",
            (now_text,),
        ).fetchall()
        changed = 0
        for row in rows:
            try:
                exp = datetime.strptime(str(row["expires_at"]), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                exp = now
            while exp <= now:
                exp = exp + timedelta(days=self.period_days)
            self._db.execute(
                "UPDATE friend_teams SET expires_at = ? WHERE id = ?",
                (exp.strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
            )
            changed += 1
        if changed:
            self._db.commit()
        return changed

    # ------------------------------------------------------------ 签到
    def checkin(self, scope: str, user_id: str, name: str = "") -> dict:
        """友谊签到。返回结果 dict。

        关键字段：
          ok           是否签到成功
          reason       失败原因 not_in_team / already
          team_id      团队 id
          title        团队称呼
          member_count 团队人数
          my_done      今天自己是否已签
          done_count   今天已签到人数
          all_done     今天是否全员签到
          streak       全员连续满勤天数（本次签到后）
          completed    是否凑满周期（应发积分）
          days_left    距满勤还差几天
        """
        team = self.find_active_team(scope, user_id)
        if team is None:
            return {"ok": False, "reason": "not_in_team"}

        team_id = int(team["id"])
        today = _today()

        row = self._db.execute(
            "SELECT 1 FROM friend_checkins WHERE team_id = ? AND user_id = ? AND check_date = ?",
            (team_id, user_id, today),
        ).fetchone()
        if row:
            return {"ok": False, "reason": "already", "team_id": team_id, "title": team["title"]}

        self._db.execute(
            "INSERT INTO friend_checkins (team_id, user_id, check_date, created_at) "
            "VALUES (?, ?, ?, ?)",
            (team_id, user_id, today, _now_iso()),
        )
        self._db.commit()

        members = self.members(team_id)
        member_count = len(members)
        done_count = self._db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM friend_checkins "
            "WHERE team_id = ? AND check_date = ?",
            (team_id, today),
        ).fetchone()[0]
        all_done = int(done_count or 0) >= member_count

        # 今天还没签到的成员名单（用于提示）
        done_ids = {
            r["user_id"]
            for r in self._db.execute(
                "SELECT DISTINCT user_id FROM friend_checkins "
                "WHERE team_id = ? AND check_date = ?",
                (team_id, today),
            ).fetchall()
        }
        pending_names = [
            m["name"] or m["user_id"][:8]
            for m in members
            if m["user_id"] not in done_ids
        ]

        streak = self._streak(team_id, team["started_at"])
        completed = streak >= self.period_days

        return {
            "ok": True,
            "team_id": team_id,
            "title": team["title"],
            "member_count": member_count,
            "done_count": int(done_count or 0),
            "all_done": all_done,
            "pending_names": pending_names,
            "streak": streak,
            "completed": completed,
            "days_left": max(0, self.period_days - streak),
        }

    def my_gaps(self, user_id: str, today: date) -> dict:
        """从建队到昨天，自己与其他成员各自缺签的日期。"""
        team = self.find_active_team(GLOBAL_SCOPE, user_id)
        if team is None:
            return {"ok": False, "reason": "not_in_team"}
        team_id = int(team["id"])
        try:
            start = datetime.strptime(str(team["started_at"])[:10], "%Y-%m-%d").date()
        except Exception:
            return {"ok": False, "reason": "bad_start"}

        members = self.members(team_id)
        base = {
            "ok": True,
            "team_id": team_id,
            "title": team["title"],
            "member_count": len(members),
            "started_at": start.isoformat(),
        }
        end = today - timedelta(days=1)
        if start > end:
            base.update({"my_gaps": [], "others": {}})
            return base

        rows = self._db.execute(
            "SELECT user_id, check_date FROM friend_checkins "
            "WHERE team_id = ? AND check_date >= ? AND check_date <= ?",
            (team_id, start.isoformat(), end.isoformat()),
        ).fetchall()
        done: dict[str, set[str]] = {}
        for r in rows:
            done.setdefault(str(r["check_date"]), set()).add(str(r["user_id"]))

        dates: list[str] = []
        cursor = start
        while cursor <= end:
            dates.append(cursor.isoformat())
            cursor += timedelta(days=1)

        base["my_gaps"] = [d for d in dates if user_id not in done.get(d, set())]
        others: dict[str, list[str]] = {}
        for m in members:
            uid = str(m["user_id"])
            if uid == user_id:
                continue
            gaps = [d for d in dates if uid not in done.get(d, set())]
            if gaps:
                others[str(m["name"] or uid[:8])] = gaps
        base["others"] = others
        return base

    def makeup_checkin(self, user_id: str, day: date) -> dict:
        """补签某一天（用补签卡）：只允许过去、且不早于建队日。"""
        team = self.find_active_team(GLOBAL_SCOPE, user_id)
        if team is None:
            return {"ok": False, "reason": "not_in_team"}
        team_id = int(team["id"])
        start = datetime.strptime(str(team["started_at"])[:10], "%Y-%m-%d").date()
        if day < start:
            return {"ok": False, "reason": "before_start"}
        if day >= datetime.now().date():
            return {"ok": False, "reason": "not_past"}

        day_s = day.isoformat()
        exists = self._db.execute(
            "SELECT 1 FROM friend_checkins "
            "WHERE team_id = ? AND user_id = ? AND check_date = ?",
            (team_id, user_id, day_s),
        ).fetchone()
        if exists:
            return {"ok": False, "reason": "already", "team_id": team_id}

        self._db.execute(
            "INSERT INTO friend_checkins (team_id, user_id, check_date, created_at) "
            "VALUES (?, ?, ?, ?)",
            (team_id, user_id, day_s, _now_iso()),
        )
        self._db.commit()

        members = self.members(team_id)
        member_count = len(members)
        done_ids = {
            r["user_id"]
            for r in self._db.execute(
                "SELECT DISTINCT user_id FROM friend_checkins "
                "WHERE team_id = ? AND check_date = ?",
                (team_id, day_s),
            ).fetchall()
        }
        pending_names = [
            m["name"] or m["user_id"][:8] for m in members if m["user_id"] not in done_ids
        ]
        streak = self._streak(team_id, team["started_at"])
        return {
            "ok": True,
            "team_id": team_id,
            "title": team["title"],
            "member_count": member_count,
            "done_count": len(done_ids),
            "all_done": len(done_ids) >= member_count,
            "pending_names": pending_names,
            "streak": streak,
            "days_left": max(0, self.period_days - streak),
            "date": day_s,
        }

    def _streak(self, team_id: int, started_at: str) -> int:
        """全员连续满勤天数：每天全员签到才 +1，遇断即停。

        今天还没全员签完时从昨天开始数：补签补的是过去，
        不该因为「今天的签到还没发生」就把已经恢复的连签显示成 0。
        """
        start_date = datetime.strptime(started_at[:10], "%Y-%m-%d").date()
        today = datetime.now().date()
        member_count = len(self.members(team_id))
        if member_count == 0:
            return 0

        def full(day: str) -> bool:
            cnt = self._db.execute(
                "SELECT COUNT(DISTINCT user_id) FROM friend_checkins "
                "WHERE team_id = ? AND check_date = ?",
                (team_id, day),
            ).fetchone()[0]
            return int(cnt or 0) >= member_count

        cursor = today
        if not full(today.strftime("%Y-%m-%d")):
            cursor -= timedelta(days=1)

        streak = 0
        while cursor >= start_date:
            if not full(cursor.strftime("%Y-%m-%d")):
                break
            streak += 1
            cursor -= timedelta(days=1)
        return streak

    def streak_info(self, team_id: int) -> dict:
        team = self.get_team(team_id)
        if team is None:
            return {"streak": 0, "days_left": self.period_days}
        streak = self._streak(team_id, team["started_at"])
        return {"streak": streak, "days_left": max(0, self.period_days - streak)}
