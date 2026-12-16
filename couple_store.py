# -*- coding: utf-8 -*-
"""恋爱配对的数据层（只依赖标准库，可独立测试）。

「选对象」玩法：
  1. 双方先自报性别（``/设置性别 男|女``）。
  2. 一方 ``/配对 @对方``，对方 ``/同意`` 后建立关系。
  3. 关系类型：男男=给给、女女=拉拉、男女=情侣。
  4. 关系有效期 1 个月（30 天）。
  5. 双方每天在「恋爱签到」里都签到，才算完成这一天；连续 30 天
     满勤的当天，两人各一次性获得 520 积分；任何一天漏签，连签清零
     重来（已发积分不退回、不补发）。

数据落在 ``points.db`` 里新增的三张表，与积分账户共用同一个 SQLite：
  genders        用户自报的性别
  couples        配对关系
  couple_checkins  恋爱签到明细
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

#: 关系有效期（天）
RELATION_DAYS = 30

#: 恋爱关系全群通用：couples 表统一存到这个 scope，配对照样按群记流水
GLOBAL_SCOPE = "global"
#: 满勤签到发多少分（两人各得）
CHECKIN_REWARD = 520
#: 满勤需要连续签到的天数（== 关系有效期，正好能拿一次）
REQUIRED_DAYS = 30
#: 配对请求多久未同意自动失效（小时）
PENDING_TTL_HOURS = 24

#: 关系类型文案
REL_MALE_MALE = "给给"
REL_FEMALE_FEMALE = "拉拉"
REL_MALE_FEMALE = "情侣"


def _today(dt: datetime | None = None) -> str:
    return (dt or datetime.now()).strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class CoupleStore:
    """配对关系与恋爱签到的存取。"""

    def __init__(self, db_path: str, required_days: int = REQUIRED_DAYS, connection=None):
        self.db_path = db_path
        self.required_days = required_days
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
            CREATE TABLE IF NOT EXISTS genders (
                scope      TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                gender     TEXT NOT NULL,
                name       TEXT,
                code       INTEGER,
                updated_at TEXT,
                PRIMARY KEY (scope, user_id)
            )
            """
        )
        # 兼容旧表：老版本的 genders 只有 scope/user_id/gender/updated_at，
        # 没有 name 和 code，需要 ALTER 补列（CREATE IF NOT EXISTS 不会加列）
        self._migrate_genders()
        self._migrate_genders_global()
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS couples (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                scope      TEXT NOT NULL,
                a_id       TEXT NOT NULL,
                b_id       TEXT NOT NULL,
                a_name     TEXT,
                b_name     TEXT,
                rel        TEXT NOT NULL,
                status     TEXT NOT NULL DEFAULT 'active',
                started_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS couple_checkins (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                couple_id  INTEGER NOT NULL,
                user_id    TEXT NOT NULL,
                check_date TEXT NOT NULL,
                created_at TEXT,
                UNIQUE (couple_id, user_id, check_date)
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_couples_scope "
            "ON couples(scope, status, id)"
        )
        self._db.commit()
        self._migrate_couples_global()

    def _migrate_couples_global(self) -> None:
        """把历史上按群存的恋爱关系合并为全群通用（幂等）。

        同一个人只保留最早的一段关系，重复的标记为 merged，
        并把它们的签到记录搬到保留的那条上，避免连签丢失。
        """
        rows = self._db.execute(
            "SELECT * FROM couples WHERE scope != ? AND status = 'active' "
            "ORDER BY started_at ASC, id ASC",
            (GLOBAL_SCOPE,),
        ).fetchall()
        if not rows:
            return

        kept: dict[str, int] = {}  # user_id -> couple_id（已占用）
        for row in rows:
            a, b = str(row["a_id"]), str(row["b_id"])
            if a in kept or b in kept:
                self._db.execute(
                    "UPDATE couples SET status = 'merged' WHERE id = ?", (row["id"],)
                )
                continue
            kept[a] = int(row["id"])
            kept[b] = int(row["id"])
            self._db.execute(
                "UPDATE couples SET scope = ? WHERE id = ?",
                (GLOBAL_SCOPE, row["id"]),
            )
        self._db.commit()

        # 被合并掉的重复关系：签到记录并到保留的关系上
        merged = self._db.execute(
            "SELECT id, a_id, b_id FROM couples WHERE status = 'merged'"
        ).fetchall()
        for m in merged:
            keeper = kept.get(str(m["a_id"])) or kept.get(str(m["b_id"]))
            if not keeper:
                continue
            self._db.execute(
                "INSERT OR IGNORE INTO couple_checkins "
                "(couple_id, user_id, check_date, created_at) "
                "SELECT ?, user_id, check_date, created_at FROM couple_checkins "
                "WHERE couple_id = ?",
                (keeper, m["id"]),
            )
        self._db.commit()

    def _migrate_genders(self) -> None:
        """给旧版 genders 表补 name / code 列。"""
        cols = {row[1] for row in self._db.execute("PRAGMA table_info(genders)")}
        if "name" not in cols:
            self._db.execute("ALTER TABLE genders ADD COLUMN name TEXT")
        if "code" not in cols:
            self._db.execute("ALTER TABLE genders ADD COLUMN code INTEGER")
        self._db.commit()

    def _migrate_genders_global(self) -> None:
        """把按群存的编号/性别合并成全服一份（幂等）。

        同一个人在多群有多条时取最新一条，然后按旧编号重新连续编号 1..N，
        避免不同群的编号撞车。
        """
        rows = self._db.execute(
            "SELECT * FROM genders WHERE scope != ? "
            "ORDER BY COALESCE(code, 9999) ASC, updated_at ASC",
            (GLOBAL_SCOPE,),
        ).fetchall()
        if not rows:
            return

        # 同一个人多条时：性别取「多数票」（并列则取最新那条），
        # 避免某群一次误设把整体性别改掉
        groups: dict[str, list[dict]] = {}
        for r in rows:
            groups.setdefault(str(r["user_id"]), []).append(dict(r))

        best: dict[str, dict] = {}
        for uid, items in groups.items():
            tally: dict[str, int] = {}
            for it in items:
                tally[str(it["gender"])] = tally.get(str(it["gender"]), 0) + 1
            top = max(tally.values())
            winners = [g for g, c in tally.items() if c == top]
            items_sorted = sorted(
                items, key=lambda it: str(it["updated_at"] or ""), reverse=True
            )
            chosen = next(
                (it for it in items_sorted if str(it["gender"]) in winners),
                items_sorted[0],
            )
            best[uid] = chosen

        ordered = sorted(
            best.values(),
            key=lambda r: (int(r["code"] or 9999), str(r["name"] or "")),
        )
        for idx, r in enumerate(ordered, 1):
            self._db.execute(
                """
                INSERT INTO genders (scope, user_id, gender, name, code, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope, user_id) DO UPDATE SET
                    gender = excluded.gender,
                    name = excluded.name,
                    code = excluded.code,
                    updated_at = excluded.updated_at
                """,
                (
                    GLOBAL_SCOPE,
                    r["user_id"],
                    r["gender"],
                    r["name"] or "",
                    idx,
                    r["updated_at"] or _now_iso(),
                ),
            )
        self._db.execute("DELETE FROM genders WHERE scope != ?", (GLOBAL_SCOPE,))
        self._db.commit()

    def close(self) -> None:
        if not getattr(self, "_owns_connection", True):
            return
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    # ---------------------------------------------------------------- 性别
    def set_gender(self, scope: str, user_id: str, gender: str, name: str = "") -> str:
        """设置性别，返回归一化后的 'male' / 'female'。首次会分配一个短编号。"""
        g = (gender or "").strip().lower()
        if g in ("男", "male", "m", "1"):
            g = "male"
        elif g in ("女", "female", "f", "0"):
            g = "female"
        else:
            raise ValueError("性别只能是「男」或「女」")

        # 已有记录？保留原编号；没有则分配新的（当前群里最大编号 + 1）
        existing = self._db.execute(
            "SELECT code FROM genders WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        if existing is None or existing["code"] is None:
            max_code = self._db.execute(
                "SELECT COALESCE(MAX(code), 0) FROM genders WHERE scope = ?",
                (GLOBAL_SCOPE,),
            ).fetchone()[0]
            code = int(max_code or 0) + 1
        else:
            code = int(existing["code"])

        self._db.execute(
            """
            INSERT INTO genders (scope, user_id, gender, name, code, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, user_id) DO UPDATE SET
                gender = excluded.gender,
                name = CASE WHEN excluded.name != '' THEN excluded.name ELSE genders.name END,
                code = excluded.code,
                updated_at = excluded.updated_at
            """,
            (GLOBAL_SCOPE, user_id, g, name, code, _now_iso()),
        )
        self._db.commit()
        return g

    def get_gender(self, scope: str, user_id: str) -> str | None:
        row = self._db.execute(
            "SELECT gender FROM genders WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        return row["gender"] if row else None

    def get_code(self, scope: str, user_id: str) -> int | None:
        row = self._db.execute(
            "SELECT code FROM genders WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        return int(row["code"]) if row and row["code"] is not None else None

    def find_by_name(self, scope: str, keyword: str) -> list[dict]:
        """按昵称或 openid 模糊找「已报过性别」的人，用于文字指定配对对象。"""
        if not keyword:
            return []
        like = f"%{keyword}%"
        rows = self._db.execute(
            """
            SELECT user_id, name, gender, code FROM genders
            WHERE scope = ? AND (name LIKE ? OR user_id LIKE ?)
            ORDER BY updated_at DESC LIMIT 20
            """,
            (GLOBAL_SCOPE, like, like),
        ).fetchall()
        return [dict(row) for row in rows]

    def find_by_code(self, scope: str, code: int) -> dict | None:
        """按短编号找人。"""
        row = self._db.execute(
            "SELECT user_id, name, gender, code FROM genders "
            "WHERE scope = ? AND code = ?",
            (GLOBAL_SCOPE, int(code)),
        ).fetchone()
        return dict(row) if row else None

    def list_codes(self, scope: str) -> list[dict]:
        """全服已报性别的人及其编号，按编号排序。"""
        rows = self._db.execute(
            "SELECT user_id, name, gender, code FROM genders "
            "WHERE scope = ? ORDER BY code ASC",
            (GLOBAL_SCOPE,),
        ).fetchall()
        return [dict(row) for row in rows]

    # ---------------------------------------------------------------- 配对
    def find_active_couple(self, scope: str, user_id: str) -> dict | None:
        """某人的当前有效关系；顺带把过期的标记掉。"""
        self._expire_stale(scope)
        row = self._db.execute(
            """
            SELECT * FROM couples
            WHERE scope = ? AND status = 'active'
              AND (a_id = ? OR b_id = ?)
            ORDER BY id DESC LIMIT 1
            """,
            (GLOBAL_SCOPE, user_id, user_id),
        ).fetchone()
        return dict(row) if row else None

    def create_couple(
        self,
        scope: str,
        a_id: str,
        b_id: str,
        a_name: str,
        b_name: str,
        rel: str,
    ) -> dict:
        """建立关系，返回 couples 行（dict）。"""
        now = datetime.now()
        started = now.strftime("%Y-%m-%d %H:%M:%S")
        expires = (now + timedelta(days=RELATION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        cur = self._db.execute(
            """
            INSERT INTO couples
                (scope, a_id, b_id, a_name, b_name, rel, status, started_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (GLOBAL_SCOPE, a_id, b_id, a_name, b_name, rel, started, expires),
        )
        self._db.commit()
        row = self._db.execute(
            "SELECT * FROM couples WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)

    def get_couple(self, couple_id: int) -> dict | None:
        row = self._db.execute(
            "SELECT * FROM couples WHERE id = ?", (couple_id,)
        ).fetchone()
        return dict(row) if row else None

    def _expire_stale(self, scope: str) -> int:
        """到期不失效，而是自动续期：把过期日往后滚 30 天，直到未来。

        只有主动 /分手 才会结束关系。
        """
        now = datetime.now()
        now_text = now.strftime("%Y-%m-%d %H:%M:%S")
        rows = self._db.execute(
            "SELECT id, expires_at FROM couples WHERE status = 'active' AND expires_at <= ?",
            (now_text,),
        ).fetchall()
        changed = 0
        for row in rows:
            try:
                exp = datetime.strptime(str(row["expires_at"]), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                exp = now
            while exp <= now:
                exp = exp + timedelta(days=self.required_days)
            self._db.execute(
                "UPDATE couples SET expires_at = ? WHERE id = ?",
                (exp.strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
            )
            changed += 1
        if changed:
            self._db.commit()
        return changed

    # ------------------------------------------------------------ 恋爱签到
    def checkin(
        self, scope: str, user_id: str, name: str = ""
    ) -> dict:
        """恋爱签到。返回结果 dict。

        结果字段：
          ok         是否成功
          reason      失败原因（not_coupled / already / not_today_complete）
          couple_id  关系 id
          rel         关系类型
          partner     对方 id
          partner_name 对方昵称
          my_done     今天自己是否已签
          partner_done 今天对方是否已签
          streak      双方连续满勤天数（本次签到后）
          completed   本次是否正好凑满 30 天（应发 520）
          days_left   距离 30 天满勤还差几天（0 表示已满）
        """
        couple = self.find_active_couple(scope, user_id)
        if couple is None:
            return {"ok": False, "reason": "not_coupled"}

        couple_id = int(couple["id"])
        today = _today()

        # 今天是否已签
        row = self._db.execute(
            "SELECT 1 FROM couple_checkins WHERE couple_id = ? AND user_id = ? AND check_date = ?",
            (couple_id, user_id, today),
        ).fetchone()
        if row:
            return {
                "ok": False,
                "reason": "already",
                "couple_id": couple_id,
                "rel": couple["rel"],
            }

        self._db.execute(
            """
            INSERT INTO couple_checkins (couple_id, user_id, check_date, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (couple_id, user_id, today, _now_iso()),
        )
        self._db.commit()

        # 对方当天是否已签
        partner = (
            couple["b_id"] if user_id == couple["a_id"] else couple["a_id"]
        )
        partner_name = (
            couple["b_name"] if user_id == couple["a_id"] else couple["a_name"]
        )
        partner_done = self._db.execute(
            "SELECT 1 FROM couple_checkins WHERE couple_id = ? AND user_id = ? AND check_date = ?",
            (couple_id, partner, today),
        ).fetchone() is not None

        # 计算双方连续满勤天数（从今天往前数，每天都双方签到）
        streak = self._streak(couple_id, couple["started_at"])
        # 只有今天「双方都签了」才算这一轮满勤：
        # 否则先签的那个人会把周期提前重置，后签的人就领不到奖
        completed = bool(partner_done) and streak >= self.required_days
        if completed:
            # 满勤：本轮发奖后开新一轮，关系继续有效
            next_start = datetime.now()
            next_exp = next_start + timedelta(days=self.required_days)
            self._db.execute(
                "UPDATE couples SET started_at = ?, expires_at = ? WHERE id = ?",
                (
                    next_start.strftime("%Y-%m-%d %H:%M:%S"),
                    next_exp.strftime("%Y-%m-%d %H:%M:%S"),
                    couple_id,
                ),
            )
            self._db.commit()

        result = {
            "ok": True,
            "couple_id": couple_id,
            "rel": couple["rel"],
            "my_name": name or "",
            "partner": partner,
            "partner_name": partner_name or "",
            "partner_done": partner_done,
            "streak": streak,
            "completed": completed,
            "days_left": max(0, self.required_days - streak) if not completed else 0,
        }
        return result

    def my_gaps(self, user_id: str, today: date) -> dict:
        """从关系开始到昨天，双方各自缺签的日期（用于断签展示与批量补签）。"""
        couple = self.find_active_couple(GLOBAL_SCOPE, user_id)
        if couple is None:
            return {"ok": False, "reason": "not_coupled"}
        couple_id = int(couple["id"])
        try:
            start = datetime.strptime(str(couple["started_at"])[:10], "%Y-%m-%d").date()
        except Exception:
            return {"ok": False, "reason": "bad_start"}

        partner = couple["b_id"] if user_id == couple["a_id"] else couple["a_id"]
        partner_name = couple["b_name"] if user_id == couple["a_id"] else couple["a_name"]
        base = {
            "ok": True,
            "couple_id": couple_id,
            "rel": couple["rel"],
            "partner": partner,
            "partner_name": partner_name or "",
            "started_at": start.isoformat(),
        }

        end = today - timedelta(days=1)
        if start > end:
            base.update({"my_gaps": [], "partner_gaps": []})
            return base

        rows = self._db.execute(
            "SELECT user_id, check_date FROM couple_checkins "
            "WHERE couple_id = ? AND check_date >= ? AND check_date <= ?",
            (couple_id, start.isoformat(), end.isoformat()),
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
        base["partner_gaps"] = [d for d in dates if partner not in done.get(d, set())]
        return base

    def makeup_checkin(self, user_id: str, day: date) -> dict:
        """补签某一天（用补签卡）：只允许过去、且不早于关系开始日。"""
        couple = self.find_active_couple(GLOBAL_SCOPE, user_id)
        if couple is None:
            return {"ok": False, "reason": "not_coupled"}
        couple_id = int(couple["id"])
        start = datetime.strptime(str(couple["started_at"])[:10], "%Y-%m-%d").date()
        if day < start:
            return {"ok": False, "reason": "before_start"}
        if day >= datetime.now().date():
            return {"ok": False, "reason": "not_past"}

        day_s = day.isoformat()
        exists = self._db.execute(
            "SELECT 1 FROM couple_checkins "
            "WHERE couple_id = ? AND user_id = ? AND check_date = ?",
            (couple_id, user_id, day_s),
        ).fetchone()
        if exists:
            return {"ok": False, "reason": "already", "couple_id": couple_id}

        self._db.execute(
            "INSERT INTO couple_checkins (couple_id, user_id, check_date, created_at) "
            "VALUES (?, ?, ?, ?)",
            (couple_id, user_id, day_s, _now_iso()),
        )
        self._db.commit()

        partner = couple["b_id"] if user_id == couple["a_id"] else couple["a_id"]
        partner_name = couple["b_name"] if user_id == couple["a_id"] else couple["a_name"]
        partner_done = self._db.execute(
            "SELECT 1 FROM couple_checkins "
            "WHERE couple_id = ? AND user_id = ? AND check_date = ?",
            (couple_id, partner, day_s),
        ).fetchone() is not None
        streak = self._streak(couple_id, couple["started_at"])
        return {
            "ok": True,
            "couple_id": couple_id,
            "rel": couple["rel"],
            "partner": partner,
            "partner_name": partner_name or "",
            "partner_done": partner_done,
            "streak": streak,
            "days_left": max(0, self.required_days - streak),
            "date": day_s,
        }

    def _streak(self, couple_id: int, started_at: str) -> int:
        """双方连续满勤天数：每天双方都签到则 +1，遇断即停。

        今天还没双方签完时从昨天开始数：补签补的是过去，
        不该因为「今天的签到还没发生」就把已经恢复的连签显示成 0。
        """
        start_date = datetime.strptime(started_at[:10], "%Y-%m-%d").date()
        today = datetime.now().date()

        def full(day: str) -> bool:
            cnt = self._db.execute(
                """
                SELECT COUNT(DISTINCT user_id) FROM couple_checkins
                WHERE couple_id = ? AND check_date = ?
                """,
                (couple_id, day),
            ).fetchone()[0]
            return int(cnt or 0) >= 2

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

    def streak_info(self, couple_id: int) -> dict:
        """某个关系的连签概况，用于「恋爱状态」查询。"""
        couple = self.get_couple(couple_id)
        if couple is None:
            return {"streak": 0, "days_left": self.required_days}
        streak = self._streak(couple_id, couple["started_at"])
        return {"streak": streak, "days_left": max(0, self.required_days - streak)}

    def checkin_history(self, couple_id: int, limit: int = 30) -> list[dict]:
        rows = self._db.execute(
            """
            SELECT * FROM couple_checkins WHERE couple_id = ?
            ORDER BY check_date DESC, id DESC LIMIT ?
            """,
            (couple_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]
