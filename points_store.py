"""积分账户的数据层（只依赖标准库，可独立测试）。

一个插件 = 一个账户：签到、打卡赚到的分全部落在
``members`` 表里，兑换、排行、明细读的也是同一行数据。

``scope`` 统一为 ``group:<群号>`` / ``private:<会话>``，所有玩法都按这个口径记账，
不再出现「签到记在 A 账户、兑换记在 B 账户」的情况。
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, datetime, timedelta

#: 单次发放上限，任何玩法调用 award() 都会被这个值截断（可通过配置调整）
MAX_AWARD_PER_CALL = 15

#: 全局每日获取积分上限（日常玩法合计：签到/打卡）
GLOBAL_DAILY_CAP = 50

#: 计入全局每日上限的「日常来源」；恋爱签到、友谊签到满勤大奖不受此限制
#: guess/story 是已下线的猜谜、接龙留下的历史流水来源，保留是为了让当天的旧记录仍然计入上限
DAILY_SOURCES = {"signin", "guess", "story", "打卡"}

#: 统一钱包作用域：所有余额/连签都存在这个 scope 下，跨群共享
#: 流水表仍然记录真实群 scope，用于「哪个群发生的」统计
GLOBAL_SCOPE = "global"

#: 补签卡种类：签到 / 恋爱签到 / 友谊签到
CARD_KINDS = {
    "sign": "签到补签卡",
    "couple": "恋爱补签卡",
    "friend": "友谊补签卡",
}


class PointsStore:
    """基于 SQLite 的积分存储。"""

    #: 补签卡种类（供后台校验）
    CARD_KINDS = CARD_KINDS

    def __init__(self, db_path: str, global_daily_cap: int = GLOBAL_DAILY_CAP,
                 max_award_per_call: int = MAX_AWARD_PER_CALL):
        self.db_path = db_path
        self.global_daily_cap = global_daily_cap
        self.max_award_per_call = max_award_per_call
        self._db = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS members (
                scope      TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                name       TEXT,
                points     INTEGER NOT NULL DEFAULT 0,
                streak     INTEGER NOT NULL DEFAULT 0,
                total_days INTEGER NOT NULL DEFAULT 0,
                last_sign  TEXT,
                updated_at TEXT,
                PRIMARY KEY (scope, user_id)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS points_ledger (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                scope      TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                delta      INTEGER NOT NULL,
                source     TEXT NOT NULL,
                note       TEXT,
                created_at TEXT
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS award_marks (
                mark       TEXT PRIMARY KEY,
                created_at TEXT
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS exchanges (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                scope      TEXT NOT NULL,
                user_id    TEXT NOT NULL,
                item       TEXT NOT NULL,
                cost       INTEGER NOT NULL,
                created_at TEXT
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_scope_user "
            "ON points_ledger(scope, user_id, id)"
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS point_requests (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     TEXT NOT NULL,
                name        TEXT,
                target_id   TEXT NOT NULL DEFAULT '',
                target_name TEXT NOT NULL DEFAULT '',
                delta       INTEGER NOT NULL,
                reason      TEXT,
                status      TEXT NOT NULL DEFAULT 'pending',
                created_at  TEXT,
                reviewed_at TEXT,
                reviewer    TEXT,
                review_note TEXT
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_requests_status "
            "ON point_requests(status, id)"
        )
        # 群维度排行：按 (scope, user_id) 聚合
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ledger_scope_user "
            "ON points_ledger(scope, user_id)"
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_items (
                user_id    TEXT NOT NULL,
                item       TEXT NOT NULL,
                count      INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (user_id, item)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS lottery_records (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      TEXT NOT NULL,
                name         TEXT DEFAULT '',
                scope        TEXT DEFAULT '',
                prize_name   TEXT DEFAULT '',
                prize_type   TEXT DEFAULT '',
                prize_detail TEXT DEFAULT '',
                cost_type    TEXT DEFAULT '',
                cost_amount  INTEGER DEFAULT 0,
                created_at   TEXT NOT NULL
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_lottery_user "
            "ON lottery_records(user_id, id DESC)"
        )
        self._ensure_lottery_pool_columns()
        self._ensure_request_target_columns()
        self._migrate_weekly_scope()
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS makeup_cards (
                user_id    TEXT NOT NULL,
                kind       TEXT NOT NULL,
                count      INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (user_id, kind)
            )
            """
        )
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_settlements (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                week_key     TEXT NOT NULL,
                scope        TEXT NOT NULL DEFAULT 'all',
                period_start TEXT,
                period_end   TEXT,
                settled_at   TEXT,
                trigger      TEXT DEFAULT 'auto',
                late         INTEGER DEFAULT 0,
                status       TEXT DEFAULT 'settled',
                note         TEXT DEFAULT '',
                snapshot     TEXT DEFAULT '[]',
                UNIQUE(week_key, scope)
            )
            """
        )
        # 群登记表：机器人见过的群 + 平台返回的群列表，后台群下拉靠它
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS group_registry (
                group_id     TEXT PRIMARY KEY,
                name         TEXT NOT NULL DEFAULT '',
                member_count INTEGER NOT NULL DEFAULT 0,
                source       TEXT NOT NULL DEFAULT 'message',
                last_seen    TEXT,
                created_at   TEXT
            )
            """
        )
        # 群成员足迹：谁在哪个群发过言/用过命令，后台才能找到没积分流水的人
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS group_seen (
                group_id  TEXT NOT NULL,
                user_id   TEXT NOT NULL,
                name      TEXT NOT NULL DEFAULT '',
                last_seen TEXT,
                PRIMARY KEY (group_id, user_id)
            )
            """
        )
        self._db.commit()
        self._migrate_wallet()

    def _migrate_weekly_scope(self) -> None:
        """老周榜表只有 week_key 唯一：重建为 (week_key, scope) 唯一。"""
        try:
            columns = {
                str(row[1])
                for row in self._db.execute("PRAGMA table_info(weekly_settlements)")
            }
        except Exception:
            return
        if not columns or "scope" in columns:
            return
        self._db.executescript(
            """
            ALTER TABLE weekly_settlements RENAME TO weekly_settlements_old;
            CREATE TABLE weekly_settlements (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                week_key     TEXT NOT NULL,
                scope        TEXT NOT NULL DEFAULT 'all',
                period_start TEXT,
                period_end   TEXT,
                settled_at   TEXT,
                trigger      TEXT DEFAULT 'auto',
                late         INTEGER DEFAULT 0,
                status       TEXT DEFAULT 'settled',
                note         TEXT DEFAULT '',
                snapshot     TEXT DEFAULT '[]',
                UNIQUE(week_key, scope)
            );
            INSERT INTO weekly_settlements
                (id, week_key, scope, period_start, period_end, settled_at,
                 trigger, late, status, note, snapshot)
            SELECT id, week_key, 'all', period_start, period_end, settled_at,
                   trigger, late, status, note, snapshot
            FROM weekly_settlements_old;
            DROP TABLE weekly_settlements_old;
            """
        )
        self._db.commit()

    def _ensure_request_target_columns(self) -> None:
        """老库补 target_id / target_name：让管理员能给别的群友申请加分。"""
        columns = {
            str(row[1]) for row in self._db.execute("PRAGMA table_info(point_requests)")
        }
        changed = False
        for name in ("target_id", "target_name"):
            if name not in columns:
                self._db.execute(
                    f"ALTER TABLE point_requests ADD COLUMN {name} TEXT NOT NULL DEFAULT ''"
                )
                changed = True
        if changed:
            self._db.commit()

    def _ensure_lottery_pool_columns(self) -> None:
        """老库补 pool_id / pool_name 两列（多奖池功能上线时新增，幂等）。"""
        columns = {
            str(row[1])
            for row in self._db.execute("PRAGMA table_info(lottery_records)").fetchall()
        }
        changed = False
        for name in ("pool_id", "pool_name"):
            if name not in columns:
                self._db.execute(
                    f"ALTER TABLE lottery_records ADD COLUMN {name} TEXT DEFAULT ''"
                )
                changed = True
        if changed:
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_lottery_pool "
                "ON lottery_records(pool_id, id DESC)"
            )
            self._db.commit()

    def _migrate_wallet(self) -> None:
        """把历史上按群分开的余额合并为一个全局钱包（幂等，只跑一次）。

        同一 openid 在各群的余额相加；连签/累计签到取最大值；最后签到取最新日期。
        合并后删除按群的那批 members 行，余额只保留 global 一行。
        """
        stale = self._db.execute(
            "SELECT COUNT(*) FROM members WHERE scope != ?", (GLOBAL_SCOPE,)
        ).fetchone()
        if not stale or int(stale[0] or 0) == 0:
            return

        rows = self._db.execute(
            "SELECT user_id, MAX(name) AS name, COALESCE(SUM(points), 0) AS points, "
            "       MAX(streak) AS streak, MAX(total_days) AS total_days, "
            "       MAX(last_sign) AS last_sign "
            "FROM members WHERE scope != ? GROUP BY user_id",
            (GLOBAL_SCOPE,),
        ).fetchall()

        now = datetime.now().isoformat(timespec="seconds")
        merged = 0
        for r in rows:
            uid = r["user_id"]
            exist = self._db.execute(
                "SELECT 1 FROM members WHERE scope = ? AND user_id = ?",
                (GLOBAL_SCOPE, uid),
            ).fetchone()
            if exist:
                self._db.execute(
                    "UPDATE members SET points = points + ?, "
                    "  name = COALESCE(NULLIF(?, ''), name), "
                    "  streak = MAX(streak, ?), total_days = MAX(total_days, ?), "
                    "  last_sign = CASE WHEN last_sign IS NULL OR last_sign < ? THEN ? ELSE last_sign END, "
                    "  updated_at = ? "
                    "WHERE scope = ? AND user_id = ?",
                    (
                        int(r["points"] or 0),
                        str(r["name"] or ""),
                        int(r["streak"] or 0),
                        int(r["total_days"] or 0),
                        r["last_sign"] or "",
                        r["last_sign"],
                        now,
                        GLOBAL_SCOPE,
                        uid,
                    ),
                )
            else:
                self._db.execute(
                    "INSERT INTO members "
                    "(scope, user_id, name, points, streak, total_days, last_sign, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        GLOBAL_SCOPE,
                        uid,
                        str(r["name"] or ""),
                        int(r["points"] or 0),
                        int(r["streak"] or 0),
                        int(r["total_days"] or 0),
                        r["last_sign"],
                        now,
                    ),
                )
            merged += 1

        self._db.execute("DELETE FROM members WHERE scope != ?", (GLOBAL_SCOPE,))
        self._db.commit()

    def close(self) -> None:
        try:
            self._db.close()
        except sqlite3.Error:
            pass

    # ------------------------------------------------------------------ 读取
    def get(self, scope: str, user_id: str) -> dict | None:
        cur = self._db.execute(
            "SELECT * FROM members WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    @staticmethod
    def _filter_excluded(rows: list[dict], exclude: set[str] | None) -> list[dict]:
        if not exclude:
            return rows
        return [r for r in rows if str(r["user_id"]).upper() not in exclude]

    def _rank_rows(
        self, scopes: list[str], exclude: set[str] | None = None
    ) -> list[dict]:
        """按一组 scope 聚合排名（单群和家族榜共用）。"""
        scopes = [str(x) for x in scopes if x]
        if not scopes:
            return []
        ph = ",".join("?" for _ in scopes)
        stats: dict[str, dict] = {}
        for row in self._db.execute(
            f"SELECT user_id, "
            f"  SUM(CASE WHEN delta > 0 THEN delta ELSE 0 END) AS earned, "
            f"  SUM(CASE WHEN delta < 0 THEN -delta ELSE 0 END) AS spent "
            f"FROM points_ledger WHERE scope IN ({ph}) GROUP BY user_id",
            scopes,
        ):
            stats[str(row["user_id"])] = {
                "earned": int(row["earned"] or 0),
                "spent": int(row["spent"] or 0),
            }
        for row in self._db.execute(
            f"SELECT user_id, SUM(cost_amount) AS c FROM lottery_records "
            f"WHERE scope IN ({ph}) AND cost_type = 'points' GROUP BY user_id",
            scopes,
        ):
            item = stats.setdefault(str(row["user_id"]), {"earned": 0, "spent": 0})
            item["spent"] += int(row["c"] or 0)

        names: dict[str, tuple[str, int]] = {}
        for row in self._db.execute(
            "SELECT user_id, name, streak FROM members WHERE scope = ?", (GLOBAL_SCOPE,)
        ):
            names[str(row["user_id"])] = (
                str(row["name"] or ""),
                int(row["streak"] or 0),
            )

        rows = []
        for uid, item in stats.items():
            name, streak = names.get(uid, ("", 0))
            earned = int(item["earned"])
            spent = int(item["spent"])
            rows.append(
                {
                    "user_id": uid,
                    "name": name,
                    "streak": streak,
                    "earned": earned,
                    "spent": spent,
                    "points": earned - spent,
                }
            )
        rows = self._filter_excluded(rows, exclude)
        rows.sort(key=lambda r: (-r["points"], -r["earned"], r["user_id"]))
        return rows

    def group_rank(
        self,
        group_id: str,
        limit: int = 10,
        exclude: set[str] | None = None,
    ) -> list[dict]:
        """群内榜：只算这个群里的获得与消耗，跨群不混算。"""
        rows = self._rank_rows([f"group:{str(group_id).strip()}"], exclude)
        return rows[: max(1, int(limit))]

    def family_rank(
        self,
        group_ids: list[str],
        limit: int = 100,
        exclude: set[str] | None = None,
    ) -> list[dict]:
        """家族榜：把同一系列下多个群的流水合并统计。"""
        scopes = [f"group:{str(gid).strip()}" for gid in group_ids if str(gid).strip()]
        rows = self._rank_rows(scopes, exclude)
        return rows[: max(1, int(limit))]

    def top(
        self, scope: str, limit: int = 10, exclude: set[str] | None = None
    ) -> list[dict]:
        """排行榜入口：群聊走群内榜，私聊/全服走全局余额榜。

        ``exclude`` 里的 user_id（大写）不上榜，用于隐藏 UI 管理员。
        """
        if scope.startswith("group:"):
            return self.group_rank(scope[len("group:") :], limit, exclude)
        return self.top_all(limit, exclude)

    def top_all(self, limit: int = 50, exclude: set[str] | None = None) -> list[dict]:
        """全服榜：全局钱包里的所有人（天然不重复，可排除指定用户）。"""
        cur = self._db.execute(
            "SELECT user_id, name, points, streak FROM members "
            "WHERE scope = ? ORDER BY points DESC, user_id ASC",
            (GLOBAL_SCOPE,),
        )
        rows = self._filter_excluded([dict(r) for r in cur.fetchall()], exclude)
        return rows[: max(1, int(limit))]









    # ------------------------------------------------------------ 周榜结算

    def weekly_count(self) -> int:
        row = self._db.execute("SELECT COUNT(*) FROM weekly_settlements").fetchone()
        return int(row[0] or 0)

    def weekly_settlement(self, week_key: str, scope: str = "all") -> dict | None:
        row = self._db.execute(
            "SELECT * FROM weekly_settlements WHERE week_key = ? AND scope = ?",
            (week_key, str(scope or "all")),
        ).fetchone()
        return self._weekly_row(row) if row else None

    def weekly_settlements(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM weekly_settlements ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [self._weekly_row(row) for row in rows]

    @staticmethod
    def _weekly_row(row: sqlite3.Row) -> dict:
        data = dict(row)
        try:
            data["snapshot"] = json.loads(data.get("snapshot") or "[]")
        except Exception:
            data["snapshot"] = []
        return data

    def weekly_baseline(
        self,
        week_key: str,
        period_start: str,
        period_end: str,
        note: str = "",
        scope: str = "all",
    ) -> bool:
        """首次启用周榜时占住最近一个周期，避免补发上线前的奖励。"""
        now = datetime.now().isoformat(timespec="seconds")
        cur = self._db.execute(
            "INSERT OR IGNORE INTO weekly_settlements "
            "(week_key, scope, period_start, period_end, settled_at, trigger, late, "
            " status, note, snapshot) "
            "VALUES (?, ?, ?, ?, ?, 'baseline', 0, 'baseline', ?, '[]')",
            (week_key, str(scope or "all"), period_start, period_end, now, note),
        )
        self._db.commit()
        return cur.rowcount > 0

    def week_signin_rank(
        self,
        scope: str,
        period_start: str,
        period_end: str,
        limit: int,
        exclude: set[str] | None = None,
    ) -> list[dict]:
        """按周期内签到得分排名（只算 signin 流水，不含管理员加分）。"""
        exclude = exclude or set()
        try:
            exclude_sources = ("weekly", "admin")
            ph = ",".join("?" for _ in exclude_sources)
            if str(scope).endswith("%"):
                rows = self._db.execute(
                    "SELECT user_id, SUM(delta) AS pts FROM points_ledger "
                    f"WHERE scope LIKE ? AND delta > 0 AND source NOT IN ({ph}) "
                    "AND created_at >= ? AND created_at < ? "
                    "GROUP BY user_id ORDER BY pts DESC LIMIT ?",
                    (str(scope), *exclude_sources, str(period_start), str(period_end), int(limit) * 5),
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT user_id, SUM(delta) AS pts FROM points_ledger "
                    f"WHERE scope = ? AND delta > 0 AND source NOT IN ({ph}) "
                    "AND created_at >= ? AND created_at < ? "
                    "GROUP BY user_id ORDER BY pts DESC LIMIT ?",
                    (str(scope), *exclude_sources, str(period_start), str(period_end), int(limit) * 3),
                ).fetchall()
        except Exception:
            return []
        out: list[dict] = []
        for r in rows:
            uid = str(r["user_id"])
            if uid in exclude:
                continue
            name = ""
            try:
                row = self._db.execute(
                    "SELECT name FROM members WHERE user_id = ?", (uid,)
                ).fetchone()
                if row:
                    name = str(row["name"] or "")
            except Exception:
                name = ""
            out.append({"user_id": uid, "name": name, "points": int(r["pts"] or 0)})
            if len(out) >= limit:
                break
        return out

    def settle_weekly(
        self,
        week_key: str,
        period_start: str,
        period_end: str,
        entries: list[dict],
        trigger: str = "auto",
        late: bool = False,
        note: str = "",
        scope: str = "all",
    ) -> dict:
        """结算一个周期 + 一个范围：插入唯一 (week_key, scope) + 发奖 + 写快照。"""
        now = datetime.now().isoformat(timespec="seconds")
        snapshot: list[dict] = []
        with self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO weekly_settlements "
                "(week_key, scope, period_start, period_end, settled_at, trigger, late, "
                " status, note, snapshot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'settled', ?, '[]')",
                (
                    week_key,
                    str(scope or "all"),
                    period_start,
                    period_end,
                    now,
                    trigger,
                    1 if late else 0,
                    note,
                ),
            )
            if cur.rowcount == 0:
                return {
                    "ok": False,
                    "reason": "already",
                    "week_key": week_key,
                    "scope": str(scope or "all"),
                }

            for entry in entries:
                reward = dict(entry.get("reward") or {})
                self._apply_weekly_reward(entry, reward, week_key)
                snapshot.append(
                    {
                        "rank": int(entry.get("rank") or 0),
                        "user_id": str(entry.get("user_id") or ""),
                        "name": str(entry.get("name") or ""),
                        "points": int(entry.get("points") or 0),
                        "reward": reward,
                        "detail": str(reward.get("detail") or ""),
                    }
                )

            self._db.execute(
                "UPDATE weekly_settlements SET snapshot = ? WHERE week_key = ? AND scope = ?",
                (json.dumps(snapshot, ensure_ascii=False), week_key, str(scope or "all")),
            )
        return {
            "ok": True,
            "week_key": week_key,
            "settled_at": now,
            "snapshot": snapshot,
        }

    def _apply_weekly_reward(
        self, entry: dict, reward: dict, week_key: str
    ) -> None:
        """在结算事务内发一份周榜奖励。"""
        user_id = str(entry.get("user_id") or "").strip()
        rank = int(entry.get("rank") or 0)
        if not user_id or rank <= 0:
            raise ValueError("invalid weekly entry")
        # 0 积分档位属于占位配置，不写流水
        if str(reward.get("type") or "") == "points":
            if int(reward.get("amount") or 0) <= 0:
                return
        self.apply_reward(
            user_id,
            str(entry.get("name") or ""),
            reward,
            source="weekly",
            note=f"周榜第{rank}名奖励（{week_key}）",
        )

    def apply_reward(
        self,
        user_id: str,
        name: str,
        reward: dict,
        source: str,
        note: str,
    ) -> None:
        """发一份奖励，不单独 commit（由调用方控制事务）。

        支持积分 / 物品 / 抽奖券 / 补签卡；unknown 类型直接抛错，
        让调用方回滚整批结算，避免出现「发了一半」。
        """
        user_id = str(user_id or "").strip()
        if not user_id:
            raise ValueError("invalid reward user")
        now = datetime.now().isoformat(timespec="seconds")
        rtype = str(reward.get("type") or "")

        if rtype == "points":
            amount = int(reward.get("amount") or 0)
            if amount <= 0:
                raise ValueError("invalid weekly points")
            row = self._db.execute(
                "SELECT points FROM members WHERE scope = ? AND user_id = ?",
                (GLOBAL_SCOPE, user_id),
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO members "
                    "(scope, user_id, name, points, streak, total_days, last_sign, updated_at) "
                    "VALUES (?, ?, ?, ?, 0, 0, NULL, ?)",
                    (GLOBAL_SCOPE, user_id, str(name or ""), amount, now),
                )
            else:
                self._db.execute(
                    "UPDATE members SET points = points + ?, updated_at = ? "
                    "WHERE scope = ? AND user_id = ?",
                    (amount, now, GLOBAL_SCOPE, user_id),
                )
            # 流水记到该用户最近活跃的群，方便 /积分明细 里看到
            scope_row = self._db.execute(
                "SELECT scope FROM points_ledger "
                "WHERE user_id = ? AND scope LIKE 'group:%' ORDER BY id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            scope = str(scope_row["scope"]) if scope_row else GLOBAL_SCOPE
            self._db.execute(
                "INSERT INTO points_ledger "
                "(scope, user_id, delta, source, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (scope, user_id, amount, str(source or "reward"), str(note or ""), now),
            )
            return

        if rtype in ("item", "ticket"):
            item = str(reward.get("item") or "").strip()
            count = int(reward.get("count") or 0)
            if not item or count <= 0:
                raise ValueError("invalid weekly item")
            self._db.execute(
                "INSERT INTO user_items (user_id, item, count, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, item) DO UPDATE SET "
                "  count = count + excluded.count, updated_at = excluded.updated_at",
                (user_id, item, count, now),
            )
            return

        if rtype == "card":
            kind = str(reward.get("card") or "")
            count = int(reward.get("count") or 0)
            if kind not in CARD_KINDS or count <= 0:
                raise ValueError("invalid weekly card")
            self._db.execute(
                "INSERT INTO makeup_cards (user_id, kind, count, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, kind) DO UPDATE SET "
                "  count = count + excluded.count, updated_at = excluded.updated_at",
                (user_id, kind, count, now),
            )
            return

        raise ValueError(f"unknown weekly reward type: {rtype}")

    def balance(self, scope: str, user_id: str) -> int:
        row = self._db.execute(
            "SELECT points FROM members WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        return int(row["points"] or 0) if row else 0

    def ledger(self, scope: str, user_id: str, limit: int = 10) -> list[dict]:
        """群内明细：本群流水 + 全服账户级流水（周榜等）。"""
        rows = self._db.execute(
            """
            SELECT delta, source, note, created_at FROM points_ledger
            WHERE scope IN (?, ?) AND user_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (scope, GLOBAL_SCOPE, user_id, max(1, min(int(limit), 50))),
        ).fetchall()
        return [dict(row) for row in rows]

    def recent_exchanges(self, scope: str, limit: int = 10) -> list[dict]:
        rows = self._db.execute(
            """
            SELECT e.user_id, e.item, e.cost, e.created_at,
                   m.name AS user_name
            FROM exchanges e
            LEFT JOIN members m ON m.scope = e.scope AND m.user_id = e.user_id
            WHERE e.scope = ? ORDER BY e.id DESC LIMIT ?
            """,
            (scope, max(1, min(int(limit), 50))),
        ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 写入
    def _upsert(
        self,
        scope: str,
        user_id: str,
        name: str,
        *,
        points: int,
        streak: int,
        total_days: int,
        last_sign: str | None,
    ) -> None:
        self._db.execute(
            """
            INSERT INTO members
                (scope, user_id, name, points, streak, total_days, last_sign, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, user_id) DO UPDATE SET
                name       = excluded.name,
                points     = excluded.points,
                streak     = excluded.streak,
                total_days = excluded.total_days,
                last_sign  = excluded.last_sign,
                updated_at = excluded.updated_at
            """,
            (
                scope,
                user_id,
                name,
                points,
                streak,
                total_days,
                last_sign,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._db.commit()

    # ------------------------------------------------------------ 群登记
    def remember_group(
        self,
        group_id: str,
        name: str = "",
        member_count: int = 0,
        source: str = "message",
    ) -> bool:
        """登记一个群；名字/人数只在新值非空时覆盖，返回是否有变化。"""
        group_id = str(group_id or "").strip()
        if not group_id:
            return False
        now = datetime.now().isoformat(timespec="seconds")
        name = str(name or "").strip()
        try:
            member_count = int(member_count or 0)
        except (TypeError, ValueError):
            member_count = 0
        row = self._db.execute(
            "SELECT name, member_count, source FROM group_registry WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        if row is None:
            self._db.execute(
                "INSERT INTO group_registry "
                "(group_id, name, member_count, source, last_seen, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (group_id, name, max(0, member_count), str(source or "message"), now, now),
            )
            self._db.commit()
            return True
        old_name = str(row["name"] or "")
        old_count = int(row["member_count"] or 0)
        old_source = str(row["source"] or "")
        new_name = name or old_name
        new_count = member_count if member_count > 0 else old_count
        new_source = str(source or old_source or "message")
        self._db.execute(
            "UPDATE group_registry SET name = ?, member_count = ?, source = ?, "
            "last_seen = ? WHERE group_id = ?",
            (new_name, new_count, new_source, now, group_id),
        )
        self._db.commit()
        return (new_name, new_count, new_source) != (old_name, old_count, old_source)

    def remember_groups(self, rows: list[dict], source: str = "platform") -> int:
        """批量登记，返回有变化的条数。"""
        changed = 0
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("group_id") or item.get("group") or "").strip()
            if not gid:
                continue
            if self.remember_group(
                gid,
                str(item.get("name") or item.get("group_name") or ""),
                int(item.get("member_count") or item.get("users") or 0),
                source=source,
            ):
                changed += 1
        return changed

    def known_groups(self) -> list[dict]:
        rows = self._db.execute(
            "SELECT group_id, name, member_count, source, last_seen "
            "FROM group_registry ORDER BY group_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def group_registry(self, group_id: str) -> dict | None:
        row = self._db.execute(
            "SELECT * FROM group_registry WHERE group_id = ?", (str(group_id),)
        ).fetchone()
        return dict(row) if row else None

    def remember_group_member(self, group_id: str, user_id: str, name: str = "") -> None:
        """记一笔「这个人在这个群出现过」，即使他还没有积分账户。"""
        gid = str(group_id or "").strip()
        uid = str(user_id or "").strip()
        if not gid or not uid:
            return
        try:
            self._db.execute(
                "INSERT INTO group_seen (group_id, user_id, name, last_seen) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(group_id, user_id) DO UPDATE SET "
                " name = CASE WHEN excluded.name != '' THEN excluded.name ELSE group_seen.name END, "
                " last_seen = excluded.last_seen",
                (gid, uid, str(name or ""), datetime.now().isoformat(timespec="seconds")),
            )
            self._db.commit()
        except Exception:
            pass

    def group_member_ids(self, group_id: str) -> list[str]:
        try:
            rows = self._db.execute(
                "SELECT user_id FROM group_seen WHERE group_id = ?", (str(group_id),)
            ).fetchall()
        except Exception:
            return []
        return [str(row[0]) for row in rows if row[0]]

    def ensure_member(self, scope: str, user_id: str, name: str = "") -> int:
        """确保成员存在，返回当前余额。"""
        row = self._db.execute(
            "SELECT points FROM members WHERE scope = ? AND user_id = ?",
            (GLOBAL_SCOPE, user_id),
        ).fetchone()
        if row is not None:
            return int(row["points"] or 0)
        self._db.execute(
            """
            INSERT INTO members
                (scope, user_id, name, points, streak, total_days, last_sign, updated_at)
            VALUES (?, ?, ?, 0, 0, 0, NULL, ?)
            """,
            (GLOBAL_SCOPE, user_id, name, datetime.now().isoformat(timespec="seconds")),
        )
        self._db.commit()
        return 0

    # ------------------------------------------------------------------ 发分
    def daily_used(self, scope: str, user_id: str) -> int:
        """今天「日常玩法」累计已获得的积分（签到/打卡合计）。"""
        today = datetime.now().strftime("%Y-%m-%d")
        placeholders = ",".join("?" for _ in DAILY_SOURCES)
        row = self._db.execute(
            f"""
            SELECT COALESCE(SUM(delta), 0) FROM points_ledger
            WHERE user_id = ?
              AND source IN ({placeholders})
              AND delta > 0 AND substr(created_at, 1, 10) = ?
            """,
            (user_id, *DAILY_SOURCES, today),
        ).fetchone()
        return int(row[0] or 0)

    def award(
        self,
        scope: str,
        user_id: str,
        amount: int,
        source: str,
        *,
        note: str = "",
        mark: str = "",
        daily_cap: int | None = None,
        name: str = "",
    ) -> dict:
        """统一发放入口：单次受 max_award_per_call（默认 15 分）与全局每日上限约束。

        ``daily_cap`` 若传入则作为该来源的额外上限（现在统一由全局
        50 分控制，各玩法通常传 None 或不再传）。
        """
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "invalid", "granted": 0, "balance": 0}
        if amount <= 0 or not scope or not user_id:
            return {"ok": False, "reason": "invalid", "granted": 0, "balance": 0}

        granted = min(amount, self.max_award_per_call)

        if mark:
            exists = self._db.execute(
                "SELECT 1 FROM award_marks WHERE mark = ?", (mark,)
            ).fetchone()
            if exists:
                return {
                    "ok": False,
                    "reason": "duplicate",
                    "granted": 0,
                    "balance": self.ensure_member(scope, user_id, name),
                }

        balance = self.ensure_member(scope, user_id, name)

        # 全局每日上限：日常玩法合计每天最多 50 分
        if source in DAILY_SOURCES:
            used = self.daily_used(scope, user_id)
            remaining = max(0, self.global_daily_cap - used)
            granted = min(granted, remaining)
            if granted <= 0:
                return {
                    "ok": False,
                    "reason": "daily_cap",
                    "granted": 0,
                    "balance": balance,
                }

        # 来源级额外上限（若调用方传了）
        if daily_cap is not None and daily_cap >= 0:
            today = datetime.now().strftime("%Y-%m-%d")
            used = self._db.execute(
                """
                SELECT COALESCE(SUM(delta), 0) FROM points_ledger
                WHERE scope = ? AND user_id = ? AND source = ?
                  AND delta > 0 AND substr(created_at, 1, 10) = ?
                """,
                (scope, user_id, source, today),
            ).fetchone()[0]
            remaining = max(0, int(daily_cap) - int(used or 0))
            granted = min(granted, remaining)
            if granted <= 0:
                return {
                    "ok": False,
                    "reason": "daily_cap",
                    "granted": 0,
                    "balance": balance,
                }

        now = datetime.now().isoformat(timespec="seconds")
        if name:
            self._db.execute(
                "UPDATE members SET name = ?, updated_at = ? "
                "WHERE scope = ? AND user_id = ?",
                (name, now, GLOBAL_SCOPE, user_id),
            )
        self._db.execute(
            "UPDATE members SET points = points + ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (granted, now, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            """
            INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scope, user_id, granted, source, note, now),
        )
        if mark:
            self._db.execute(
                "INSERT OR IGNORE INTO award_marks (mark, created_at) VALUES (?, ?)",
                (mark, now),
            )
        self._db.commit()
        return {
            "ok": True,
            "reason": "",
            "granted": granted,
            "balance": balance + granted,
        }

    def grant_big(
        self,
        scope: str,
        user_id: str,
        amount: int,
        source: str,
        *,
        note: str = "",
        mark: str = "",
        name: str = "",
    ) -> dict:
        """大额发放（不受单次上限约束），用于满勤大奖这类场景。

        仍然走幂等 mark，防止重复发放；其余与 award 一致。
        """
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "invalid", "granted": 0, "balance": 0}
        if amount <= 0 or not scope or not user_id:
            return {"ok": False, "reason": "invalid", "granted": 0, "balance": 0}

        if mark:
            exists = self._db.execute(
                "SELECT 1 FROM award_marks WHERE mark = ?", (mark,)
            ).fetchone()
            if exists:
                return {
                    "ok": False,
                    "reason": "duplicate",
                    "granted": 0,
                    "balance": self.ensure_member(scope, user_id, name),
                }

        balance = self.ensure_member(scope, user_id, name)
        now = datetime.now().isoformat(timespec="seconds")
        if name:
            self._db.execute(
                "UPDATE members SET name = ?, updated_at = ? "
                "WHERE scope = ? AND user_id = ?",
                (name, now, GLOBAL_SCOPE, user_id),
            )
        self._db.execute(
            "UPDATE members SET points = points + ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (amount, now, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            """
            INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (scope, user_id, amount, source, note, now),
        )
        if mark:
            self._db.execute(
                "INSERT OR IGNORE INTO award_marks (mark, created_at) VALUES (?, ?)",
                (mark, now),
            )
        self._db.commit()
        return {
            "ok": True,
            "reason": "",
            "granted": amount,
            "balance": balance + amount,
        }

    # ------------------------------------------------------------------ 签到
    def sign(
        self,
        scope: str,
        user_id: str,
        name: str,
        today: date,
        *,
        base: int,
        bonus: int,
        cap: int,
        rand_max: int,
        rng: random.Random | None = None,
    ) -> dict:
        """执行一次签到。``ok`` 为 False 时 ``reason`` 说明原因（目前只有 already）。"""
        rng = rng or random
        today_s = today.isoformat()
        yesterday_s = (today - timedelta(days=1)).isoformat()

        row = self.get(scope, user_id)
        if row and row["last_sign"] == today_s:
            return {
                "ok": False,
                "reason": "already",
                "points": int(row["points"]),
                "streak": int(row["streak"]),
            }

        streak = (
            int(row["streak"]) + 1 if row and row["last_sign"] == yesterday_s else 1
        )
        streak_points = min(max(streak - 1, 0) * bonus, cap)
        lucky = rng.randint(0, rand_max) if rand_max else 0
        # 统一积分体系：单次发放受 max_award_per_call 约束（签到也受约束）
        gained = min(base + streak_points + lucky, self.max_award_per_call)

        # 全局每日上限：签到也计入，超出的部分不发
        used = self.daily_used(scope, user_id)
        gained = min(gained, max(0, self.global_daily_cap - used))

        points = (int(row["points"]) if row else 0) + gained
        total_days = (int(row["total_days"]) if row else 0) + 1

        self._upsert(
            GLOBAL_SCOPE,
            user_id,
            name,
            points=points,
            streak=streak,
            total_days=total_days,
            last_sign=today_s,
        )
        self._db.execute(
            """
            INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at)
            VALUES (?, ?, ?, 'signin', ?, ?)
            """,
            (
                scope,
                user_id,
                gained,
                f"签到（连签 {streak}）",
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._db.commit()
        return {
            "ok": True,
            "gained": gained,
            "base": base,
            "streak_points": streak_points,
            "lucky": lucky,
            "streak": streak,
            "total_days": total_days,
            "points": points,
        }

    def sign_gaps(self, user_id: str, today: date) -> list[str]:
        """日常签到的断签日期（last_sign 之后到昨天），升序。"""
        row = self.get(GLOBAL_SCOPE, user_id)
        if not row or not row["last_sign"]:
            return []
        try:
            last = date.fromisoformat(str(row["last_sign"])[:10])
        except ValueError:
            return []
        start = last + timedelta(days=1)
        end = today - timedelta(days=1)
        if start > end:
            return []
        out: list[str] = []
        cursor = start
        while cursor <= end:
            out.append(cursor.isoformat())
            cursor += timedelta(days=1)
        return out

    def makeup_days(
        self,
        scope: str,
        user_id: str,
        name: str,
        days: list[str],
        cost_per_day: int = 0,
        note: str = "补签",
        reward_per_day: int = 0,
    ) -> dict:
        """按连续缺口批量补签：连签 +N、累计 +N、last_sign 落到最后一天。

        补的是过去那几天的签到，所以每天都补发 reward_per_day 的基础签到分；
        用补签卡时 cost_per_day=0，等于「卡抵补签费 + 照发当日积分」。
        """
        if not days:
            return {"ok": False, "reason": "no_gap"}
        row = self.get(GLOBAL_SCOPE, user_id)
        if not row:
            return {"ok": False, "reason": "no_record"}

        count = len(days)
        total_cost = max(0, int(cost_per_day)) * count
        reward = max(0, int(reward_per_day)) * count
        if int(row["points"]) < total_cost:
            return {
                "ok": False,
                "reason": "not_enough",
                "points": int(row["points"]),
                "cost": total_cost,
            }

        streak = int(row["streak"]) + count
        points = int(row["points"]) + reward - total_cost
        total_days = int(row["total_days"]) + count
        last_sign = str(days[-1])[:10]
        self._upsert(
            GLOBAL_SCOPE,
            user_id,
            name,
            points=points,
            streak=streak,
            total_days=total_days,
            last_sign=last_sign,
        )
        delta = reward - total_cost
        if delta != 0:
            # 只记净变动：0 分不写，免得积分明细里全是“0 分 补签”
            detail = note + f" {count} 天"
            if reward and total_cost:
                detail += f"（补发 +{reward}，补签费 -{total_cost}）"
            elif reward:
                detail += f"（补发 +{reward}）"
            self._db.execute(
                "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
                "VALUES (?, ?, ?, 'makeup', ?, ?)",
                (
                    scope,
                    user_id,
                    delta,
                    detail,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
        self._db.commit()
        return {
            "ok": True,
            "points": points,
            "streak": streak,
            "days": count,
            "cost": total_cost,
            "gained": reward,
            "delta": delta,
            "last_sign": last_sign,
        }

    def makeup(
        self,
        scope: str,
        user_id: str,
        name: str,
        today: date,
        cost: int,
        note: str = "补签",
    ) -> dict:
        """补签昨天：扣分、连签 +1、签到日期记为昨天。"""
        today_s = today.isoformat()
        yesterday_s = (today - timedelta(days=1)).isoformat()

        row = self.get(scope, user_id)
        if not row:
            return {"ok": False, "reason": "no_record"}
        if row["last_sign"] == today_s:
            return {"ok": False, "reason": "already_today"}
        if row["last_sign"] == yesterday_s:
            return {"ok": False, "reason": "already_yesterday"}
        if int(row["points"]) < cost:
            return {
                "ok": False,
                "reason": "not_enough",
                "points": int(row["points"]),
            }

        streak = int(row["streak"]) + 1
        points = int(row["points"]) - cost
        self._upsert(
            GLOBAL_SCOPE,
            user_id,
            name,
            points=points,
            streak=streak,
            total_days=int(row["total_days"]) + 1,
            last_sign=yesterday_s,
        )
        self._db.execute(
            "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
            "VALUES (?, ?, ?, 'makeup', ?, ?)",
            (
                scope,
                user_id,
                -cost,
                note,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._db.commit()
        return {"ok": True, "points": points, "streak": streak, "cost": cost}

    # ------------------------------------------------------------------ 兑换
    def spend(self, scope: str, user_id: str, cost: int, item: str) -> dict:
        """兑换：余额够就扣分并记账。"""
        row = self.get(scope, user_id)
        if not row:
            return {"ok": False, "reason": "no_record"}
        if int(row["points"]) < cost:
            return {
                "ok": False,
                "reason": "not_enough",
                "points": int(row["points"]),
            }

        now_s = datetime.now().isoformat(timespec="seconds")
        self._db.execute(
            "UPDATE members SET points = points - ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (cost, now_s, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            "INSERT INTO exchanges (scope, user_id, item, cost, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (scope, user_id, item, cost, now_s),
        )
        self._db.execute(
            "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
            "VALUES (?, ?, ?, 'exchange', ?, ?)",
            (scope, user_id, -cost, f"兑换：{item}", now_s),
        )
        self._db.commit()
        return {"ok": True, "points": int(row["points"]) - cost}

    # ------------------------------------------------------------------ 管理
    # ------------------------------------------------------------ 虚拟物品背包
    def add_item(self, user_id: str, item: str, delta: int = 1) -> int:
        """增减某人持有的虚拟物品，返回新数量（最低 0）。"""
        uid = (user_id or "").strip()
        name = (item or "").strip()
        if not uid or not name:
            return 0
        delta = int(delta)
        now = datetime.now().isoformat(timespec="seconds")
        if delta == 0:
            return self.get_item_count(uid, name)
        self._db.execute(
            """
            INSERT INTO user_items (user_id, item, count, updated_at)
            VALUES (?, ?, MAX(0, ?), ?)
            ON CONFLICT(user_id, item) DO UPDATE SET
                count = MAX(0, count + ?),
                updated_at = excluded.updated_at
            """,
            (uid, name, delta, now, delta),
        )
        self._db.commit()
        return self.get_item_count(uid, name)

    def get_item_count(self, user_id: str, item: str) -> int:
        row = self._db.execute(
            "SELECT count FROM user_items WHERE user_id = ? AND item = ?",
            (user_id, item),
        ).fetchone()
        return int(row["count"] or 0) if row else 0

    def get_items(self, user_id: str) -> dict[str, int]:
        """某人背包（只返回数量 > 0 的）。"""
        rows = self._db.execute(
            "SELECT item, count FROM user_items WHERE user_id = ? AND count > 0",
            (user_id,),
        ).fetchall()
        return {str(r["item"]): int(r["count"] or 0) for r in rows}

    def add_lottery_record(
        self,
        user_id: str,
        name: str,
        scope: str,
        prize_name: str,
        prize_type: str,
        prize_detail: str,
        cost_type: str,
        cost_amount: int,
        pool_id: str = "",
        pool_name: str = "",
    ) -> None:
        """写一条抽奖记录；pool_id/pool_name 记录抽的是哪个奖池。"""
        self._db.execute(
            "INSERT INTO lottery_records "
            "(user_id, name, scope, prize_name, prize_type, prize_detail, "
            " cost_type, cost_amount, pool_id, pool_name, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (user_id or "").strip(),
                name or "",
                scope or "",
                prize_name or "",
                prize_type or "",
                prize_detail or "",
                cost_type or "",
                int(cost_amount or 0),
                str(pool_id or ""),
                str(pool_name or ""),
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._db.commit()

    @staticmethod
    def _lottery_record_filter(
        user_id: str = "",
        pool_id: str | None = None,
        prize_type: str | None = None,
        keyword: str = "",
    ) -> tuple[str, list[object]]:
        """抽奖记录的 WHERE 片段；类型支持 item / points / none / win。"""
        clauses: list[str] = []
        args: list[object] = []
        if user_id:
            clauses.append("user_id = ?")
            args.append(user_id)
        if pool_id is not None:
            clauses.append("pool_id = ?")
            args.append(pool_id)
        if prize_type == "win":
            clauses.append("prize_type IN ('item', 'points')")
        elif prize_type in ("item", "points", "none"):
            clauses.append("prize_type = ?")
            args.append(prize_type)
        text = str(keyword or "").strip()
        if text:
            like = f"%{text}%"
            clauses.append(
                "(name LIKE ? OR prize_name LIKE ? OR prize_detail LIKE ?)"
            )
            args.extend([like, like, like])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, args

    def lottery_records(
        self,
        user_id: str = "",
        limit: int = 50,
        pool_id: str | None = None,
        offset: int = 0,
        prize_type: str | None = None,
        keyword: str = "",
    ) -> list[dict]:
        """抽奖记录；user_id 为空返回全服，可按奖池 / 类型 / 关键词过滤。"""
        limit = max(1, min(int(limit or 50), 200))
        offset = max(0, int(offset or 0))
        where, args = self._lottery_record_filter(
            user_id, pool_id, prize_type, keyword
        )
        args.extend([limit, offset])
        rows = self._db.execute(
            f"SELECT * FROM lottery_records{where} ORDER BY id DESC LIMIT ? OFFSET ?",
            tuple(args),
        ).fetchall()
        return [dict(r) for r in rows]

    def lottery_records_count(
        self,
        user_id: str = "",
        pool_id: str | None = None,
        prize_type: str | None = None,
        keyword: str = "",
    ) -> int:
        """同一组过滤条件下的总条数，用于分页。"""
        where, args = self._lottery_record_filter(
            user_id, pool_id, prize_type, keyword
        )
        row = self._db.execute(
            f"SELECT COUNT(*) AS c FROM lottery_records{where}", tuple(args)
        ).fetchone()
        return int(row["c"] or 0) if row else 0

    def lottery_stats(self) -> dict[str, int]:
        """按奖品名统计中奖次数，用于管理页展示。"""
        rows = self._db.execute(
            "SELECT prize_name, COUNT(*) AS c FROM lottery_records GROUP BY prize_name"
        ).fetchall()
        return {str(r["prize_name"] or ""): int(r["c"] or 0) for r in rows}

    def lottery_pool_counts(self) -> dict[str, int]:
        """每个奖池累计抽奖次数（所有玩家合计），用于后台进度展示。"""
        rows = self._db.execute(
            "SELECT pool_id, COUNT(*) AS c FROM lottery_records GROUP BY pool_id"
        ).fetchall()
        return {str(r["pool_id"] or ""): int(r["c"] or 0) for r in rows}

    def lottery_pool_count(self, pool_id: str) -> int:
        """单个奖池的累计抽奖次数。"""
        row = self._db.execute(
            "SELECT COUNT(*) AS c FROM lottery_records WHERE pool_id = ?",
            (str(pool_id or ""),),
        ).fetchone()
        return int(row["c"] or 0) if row else 0

    def lottery_stats_by_pool(self) -> dict[str, dict[str, int]]:
        """按奖池分组的中奖次数：{pool_id: {prize_name: count}}。

        旧记录没有 pool_id，会归到空字符串键下。
        """
        rows = self._db.execute(
            "SELECT pool_id, prize_name, COUNT(*) AS c FROM lottery_records "
            "GROUP BY pool_id, prize_name"
        ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for row in rows:
            pid = str(row["pool_id"] or "")
            name = str(row["prize_name"] or "")
            out.setdefault(pid, {})[name] = int(row["c"] or 0)
        return out

    def item_stats(self) -> dict[str, dict]:
        """每种物品的全服持有总量与持有者数。"""
        rows = self._db.execute(
            "SELECT item, SUM(count) AS total, COUNT(*) AS holders "
            "FROM user_items WHERE count > 0 GROUP BY item"
        ).fetchall()
        return {
            str(r["item"]): {
                "total": int(r["total"] or 0),
                "holders": int(r["holders"] or 0),
            }
            for r in rows
        }

    def recycle(
        self,
        scope: str,
        user_id: str,
        name: str,
        item: str,
        count: int,
        unit_price: int,
    ) -> dict:
        """回收虚拟物品换积分：扣背包、加分、记流水。"""
        count = max(1, int(count))
        unit_price = max(0, int(unit_price))
        have = self.get_item_count(user_id, item)
        if have < count:
            return {"ok": False, "reason": "not_enough", "have": have}

        total = unit_price * count
        now = datetime.now().isoformat(timespec="seconds")
        self._db.execute(
            "UPDATE user_items SET count = count - ?, updated_at = ? "
            "WHERE user_id = ? AND item = ?",
            (count, now, user_id, item),
        )
        self._db.execute(
            "UPDATE members SET points = points + ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (total, now, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
            "VALUES (?, ?, ?, 'recycle', ?, ?)",
            (scope, user_id, total, f"回收 {item} x{count}", now),
        )
        self._db.commit()
        row = self.get(scope, user_id)
        return {
            "ok": True,
            "points": int(row["points"] or 0) if row else 0,
            "earned": total,
            "left": have - count,
        }

    def recycle_cards(
        self, scope: str, user_id: str, kind: str, count: int, unit_price: int
    ) -> dict:
        """回收补签卡换积分：扣卡、加分、记流水。"""
        if kind not in CARD_KINDS:
            return {"ok": False, "reason": "bad_kind"}
        count = max(1, int(count))
        unit_price = max(0, int(unit_price))
        have = self.get_card_count(user_id, kind)
        if have < count:
            return {"ok": False, "reason": "not_enough", "have": have}

        total = unit_price * count
        now = datetime.now().isoformat(timespec="seconds")
        self._db.execute(
            "UPDATE makeup_cards SET count = count - ?, updated_at = ? "
            "WHERE user_id = ? AND kind = ?",
            (count, now, user_id, kind),
        )
        self._db.execute(
            "UPDATE members SET points = points + ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (total, now, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
            "VALUES (?, ?, ?, 'recycle', ?, ?)",
            (
                scope,
                user_id,
                total,
                f"回收 {CARD_KINDS[kind]} x{count}",
                now,
            ),
        )
        self._db.commit()
        row = self.get(scope, user_id)
        return {
            "ok": True,
            "points": int(row["points"] or 0) if row else 0,
            "earned": total,
            "left": have - count,
        }

    # ------------------------------------------------------------ 补签卡
    def buy_cards(
        self,
        scope: str,
        user_id: str,
        kind: str,
        count: int,
        unit_price: int,
        item_label: str = "",
    ) -> dict:
        """用积分购买补签卡：先扣分（写兑换流水），成功后再加卡。"""
        if kind not in CARD_KINDS:
            return {"ok": False, "reason": "bad_kind"}
        count = max(1, int(count))
        unit_price = max(0, int(unit_price))
        total = unit_price * count
        label = item_label or ("补签卡-" + CARD_KINDS[kind])
        if count > 1:
            label = label + " x" + str(count)
        spent = self.spend(scope, user_id, total, label)
        if not spent.get("ok"):
            return spent
        new_count = self.add_cards(user_id, kind, count)
        return {
            "ok": True,
            "points": spent.get("points", 0),
            "count": new_count,
            "cost": total,
            "bought": count,
        }

    def add_cards(self, user_id: str, kind: str, delta: int) -> int:
        """增减某人的补签卡，返回新数量（最低 0，不会变负）。"""
        if kind not in CARD_KINDS:
            raise ValueError("unknown card kind: " + str(kind))
        uid = (user_id or "").strip()
        if not uid:
            raise ValueError("empty user_id")
        delta = int(delta)
        now = datetime.now().isoformat(timespec="seconds")
        if delta == 0:
            return self.get_card_count(uid, kind)
        self._db.execute(
            """
            INSERT INTO makeup_cards (user_id, kind, count, updated_at)
            VALUES (?, ?, MAX(0, ?), ?)
            ON CONFLICT(user_id, kind) DO UPDATE SET
                count = MAX(0, count + ?),
                updated_at = excluded.updated_at
            """,
            (uid, kind, delta, now, delta),
        )
        self._db.commit()
        return self.get_card_count(uid, kind)

    def get_card_count(self, user_id: str, kind: str) -> int:
        row = self._db.execute(
            "SELECT count FROM makeup_cards WHERE user_id = ? AND kind = ?",
            (user_id, kind),
        ).fetchone()
        return int(row["count"] or 0) if row else 0

    def get_cards(self, user_id: str) -> dict[str, int]:
        """某人三种卡的余额。"""
        rows = self._db.execute(
            "SELECT kind, count FROM makeup_cards WHERE user_id = ?", (user_id,)
        ).fetchall()
        out = {k: 0 for k in CARD_KINDS}
        for r in rows:
            if str(r["kind"]) in out:
                out[str(r["kind"])] = int(r["count"] or 0)
        return out

    def consume_card(self, user_id: str, kind: str) -> bool:
        """原子扣一张卡；没有卡返回 False。"""
        if kind not in CARD_KINDS:
            return False
        cur = self._db.execute(
            "UPDATE makeup_cards SET count = count - 1, updated_at = ? "
            "WHERE user_id = ? AND kind = ? AND count > 0",
            (datetime.now().isoformat(timespec="seconds"), user_id, kind),
        )
        self._db.commit()
        return cur.rowcount > 0

    def list_cards(self) -> list[dict]:
        """后台用：所有持有补签卡的人（含昵称与三类数量）。"""
        rows = self._db.execute(
            """
            SELECT c.user_id AS user_id,
                   COALESCE(m.name, '') AS name,
                   SUM(CASE WHEN c.kind = 'sign'   THEN c.count ELSE 0 END) AS sign,
                   SUM(CASE WHEN c.kind = 'couple' THEN c.count ELSE 0 END) AS couple,
                   SUM(CASE WHEN c.kind = 'friend' THEN c.count ELSE 0 END) AS friend,
                   SUM(c.count) AS total
            FROM makeup_cards c
            LEFT JOIN members m
              ON m.user_id = c.user_id AND m.scope = 'global'
            GROUP BY c.user_id
            HAVING SUM(c.count) > 0
            ORDER BY SUM(c.count) DESC, c.user_id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 积分申请
    def create_request(
        self,
        user_id: str,
        name: str,
        delta: int,
        reason: str = "",
        target_id: str = "",
        target_name: str = "",
    ) -> int:
        """提交一条加/扣分申请，返回申请 id。

        target_id 为空表示加给申请人自己；填了就是给指定群友加分。
        """
        cur = self._db.execute(
            "INSERT INTO point_requests "
            "(user_id, name, target_id, target_name, delta, reason, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                user_id,
                name,
                str(target_id or ""),
                str(target_name or ""),
                int(delta),
                reason or "",
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self._db.commit()
        return int(cur.lastrowid)

    def pending_request(self, user_id: str) -> dict | None:
        """某人当前待审批的申请（同一个人只保留一条待审）。"""
        row = self._db.execute(
            "SELECT * FROM point_requests WHERE user_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None

    def list_requests(self, status: str = "", limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        if status:
            rows = self._db.execute(
                "SELECT * FROM point_requests WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM point_requests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def get_request(self, request_id: int) -> dict | None:
        row = self._db.execute(
            "SELECT * FROM point_requests WHERE id = ?", (int(request_id),)
        ).fetchone()
        return dict(row) if row else None

    def review_request(
        self, request_id: int, status: str, reviewer: str = "", note: str = ""
    ) -> bool:
        """把申请标记为 approved / rejected。"""
        if status not in ("approved", "rejected"):
            return False
        cur = self._db.execute(
            "UPDATE point_requests SET status = ?, reviewed_at = ?, "
            "reviewer = ?, review_note = ? WHERE id = ? AND status = 'pending'",
            (
                status,
                datetime.now().isoformat(timespec="seconds"),
                reviewer,
                note,
                int(request_id),
            ),
        )
        self._db.commit()
        return cur.rowcount > 0

    def adjust(self, scope: str, user_id: str, delta: int, note: str = "") -> dict:
        """管理员给某人加分/扣分（直接写流水，不走上限）。"""
        try:
            delta = int(delta)
        except (TypeError, ValueError):
            return {"ok": False, "reason": "invalid", "balance": 0}
        if not delta or not scope or not user_id:
            return {"ok": False, "reason": "invalid", "balance": 0}

        balance = self.ensure_member(scope, user_id)
        new_balance = max(0, balance + delta)
        real_delta = new_balance - balance
        now = datetime.now().isoformat(timespec="seconds")
        self._db.execute(
            "UPDATE members SET points = ?, updated_at = ? "
            "WHERE scope = ? AND user_id = ?",
            (new_balance, now, GLOBAL_SCOPE, user_id),
        )
        self._db.execute(
            "INSERT INTO points_ledger (scope, user_id, delta, source, note, created_at) "
            "VALUES (?, ?, ?, 'admin', ?, ?)",
            (scope, user_id, real_delta, note or "管理员调整", now),
        )
        self._db.commit()
        return {"ok": True, "balance": new_balance, "delta": real_delta}
