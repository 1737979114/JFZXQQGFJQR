# -*- coding: utf-8 -*-
"""全服周榜结算的离线测试。

运行：python -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import weekly_core  # noqa: E402
from points_store import PointsStore  # noqa: E402


class TestWeekMath(unittest.TestCase):
    def test_saturday_before_time(self):
        now = datetime(2026, 11, 14, 22, 0)  # 周六
        due = weekly_core.latest_due(now, 6, 23, 59)
        self.assertEqual(due, datetime(2026, 11, 7, 23, 59))
        self.assertEqual(
            weekly_core.next_due(now, 6, 23, 59), datetime(2026, 11, 14, 23, 59)
        )

    def test_sunday_after_settlement(self):
        now = datetime(2026, 11, 15, 1, 0)
        due = weekly_core.latest_due(now, 6, 23, 59)
        self.assertEqual(due, datetime(2026, 11, 14, 23, 59))
        self.assertEqual(
            weekly_core.next_due(now, 6, 23, 59), datetime(2026, 11, 21, 23, 59)
        )

    def test_week_key_and_period(self):
        moment = datetime(2026, 11, 14, 23, 59)
        self.assertEqual(weekly_core.week_key(moment), "2026-W46")
        self.assertEqual(
            weekly_core.period_start(moment), datetime(2026, 11, 9, 0, 0)
        )
        self.assertIn("第 46 周", weekly_core.week_label(moment))


class TestConfig(unittest.TestCase):
    def test_default(self):
        cfg = weekly_core.default_config()
        self.assertEqual([r["amount"] for r in cfg["rewards"]], [400, 200, 100])
        self.assertEqual(cfg["weekday"], 6)
        self.assertEqual(cfg["time"], "23:59")

    def test_points_survive_reload(self):
        cfg, err = weekly_core.normalize_config(
            {"rewards": [{"rank": 1, "type": "points", "count": 400}]}
        )
        self.assertEqual(err, "")
        self.assertEqual(cfg["rewards"][0]["amount"], 400)
        again, err = weekly_core.normalize_config(cfg)
        self.assertEqual(err, "")
        self.assertEqual(again["rewards"][0]["amount"], 400)

    def test_ticket_requires_pool(self):
        pools = [{"id": "p1", "name": "测试池", "ticket_item": "测试券"}]
        cfg, err = weekly_core.normalize_config(
            {
                "rewards": [
                    {"rank": 1, "type": "ticket", "count": 2, "target": "p1"}
                ]
            },
            pools=pools,
        )
        self.assertEqual(err, "")
        reward = cfg["rewards"][0]
        self.assertEqual(reward["item"], "测试券")
        self.assertEqual(reward["pool_name"], "测试池")

        _, err = weekly_core.normalize_config(
            {"rewards": [{"rank": 1, "type": "ticket", "count": 1, "target": "nope"}]},
            pools=pools,
        )
        self.assertIn("奖池不存在", err)

    def test_item_and_card(self):
        cfg, err = weekly_core.normalize_config(
            {
                "rewards": [
                    {"rank": 1, "type": "item", "count": 3, "target": "免禁言1次"},
                    {"rank": 2, "type": "card", "count": 2, "target": "sign"},
                ]
            }
        )
        self.assertEqual(err, "")
        self.assertEqual(cfg["rewards"][0]["item"], "免禁言1次")
        self.assertEqual(cfg["rewards"][0]["count"], 3)
        self.assertEqual(cfg["rewards"][1]["card"], "sign")

    def test_bad_type(self):
        _, err = weekly_core.normalize_config(
            {"rewards": [{"rank": 1, "type": "cash", "count": 1}]}
        )
        self.assertIn("不支持", err)

    def test_reward_text(self):
        self.assertEqual(
            weekly_core.reward_text({"type": "points", "amount": 400}), "+400 积分"
        )
        self.assertEqual(
            weekly_core.reward_text({"type": "card", "card": "sign", "count": 1}),
            "签到补签卡 ×1",
        )
        self.assertEqual(
            weekly_core.reward_text({"type": "points", "amount": 0}), "0 积分"
        )


class TestRankRanges(unittest.TestCase):
    """自定义名次：允许 1~20 名、允许 5~10 这样的区间、允许 0 积分占位。"""

    def test_existing_rewards_untouched(self):
        raw = {
            "enable": True,
            "weekday": 6,
            "time": "23:59",
            "rewards": [
                {"rank": 1, "type": "points", "amount": 400, "count": 400},
                {"rank": 2, "type": "points", "amount": 200, "count": 200},
                {"rank": 3, "type": "points", "amount": 100, "count": 100},
            ],
        }
        cfg, err = weekly_core.normalize_config(raw)
        self.assertEqual(err, "")
        self.assertEqual([r["amount"] for r in cfg["rewards"]], [400, 200, 100])
        self.assertEqual([r["rank_end"] for r in cfg["rewards"]], [1, 2, 3])

    def test_add_extra_ranks(self):
        cfg, err = weekly_core.normalize_config(
            {
                "rewards": [
                    {"rank": 1, "type": "points", "amount": 400},
                    {"rank": 2, "type": "points", "amount": 200},
                    {"rank": 3, "type": "points", "amount": 100},
                    {"rank": 4, "type": "points", "amount": 1},
                    {"rank": 5, "rank_end": 10, "type": "points", "amount": 0},
                ]
            }
        )
        self.assertEqual(err, "")
        mapping = weekly_core.reward_by_rank(cfg)
        self.assertEqual(sorted(mapping), list(range(1, 11)))
        self.assertEqual(mapping[1]["amount"], 400)
        self.assertEqual(mapping[4]["amount"], 1)
        self.assertTrue(weekly_core.is_empty_reward(mapping[10]))
        self.assertFalse(weekly_core.is_empty_reward(mapping[4]))

    def test_range_overlap_rejected(self):
        _, err = weekly_core.normalize_config(
            {
                "rewards": [
                    {"rank": 2, "rank_end": 5, "type": "points", "amount": 0},
                    {"rank": 5, "type": "points", "amount": 3},
                ]
            }
        )
        self.assertIn("第 5 名", err)

    def test_rank_end_clamped_to_start(self):
        cfg, err = weekly_core.normalize_config(
            {"rewards": [{"rank": 7, "rank_end": 2, "type": "points", "amount": 5}]}
        )
        self.assertEqual(err, "")
        self.assertEqual(cfg["rewards"][0]["rank"], 7)
        self.assertEqual(cfg["rewards"][0]["rank_end"], 7)

    def test_rank_out_of_range_clamped(self):
        cfg, err = weekly_core.normalize_config(
            {
                "rewards": [
                    {
                        "rank": 1,
                        "rank_end": weekly_core.MAX_RANKS + 5,
                        "type": "points",
                        "amount": 5,
                    }
                ]
            }
        )
        self.assertEqual(err, "")
        self.assertEqual(cfg["rewards"][0]["rank_end"], weekly_core.MAX_RANKS)

    def test_rank_text(self):
        self.assertEqual(weekly_core.rank_text(1), "第 1 名")
        self.assertEqual(weekly_core.rank_text(5, 10), "第 5~10 名")


class TestSettlement(unittest.TestCase):
    def setUp(self):
        self.store = PointsStore(str(Path(tempfile.mkdtemp()) / "points.db"))
        for uid, points in (("U1", 900), ("U2", 600), ("U3", 300), ("U4", 100)):
            self.store.adjust("group:G1", uid, points, "seed")

    def tearDown(self):
        self.store.close()

    def _entries(self):
        return [
            {
                "rank": 1,
                "user_id": "U1",
                "name": "第一名",
                "points": 900,
                "reward": {"type": "points", "amount": 400, "detail": "+400 积分"},
            },
            {
                "rank": 2,
                "user_id": "U2",
                "name": "第二名",
                "points": 600,
                "reward": {"type": "points", "amount": 200, "detail": "+200 积分"},
            },
            {
                "rank": 3,
                "user_id": "U3",
                "name": "第三名",
                "points": 300,
                "reward": {"type": "points", "amount": 100, "detail": "+100 积分"},
            },
        ]

    def test_points_settlement_and_idempotent(self):
        first = self.store.settle_weekly(
            "2026-W46", "2026-11-09T00:00:00", "2026-11-14T23:59:00", self._entries()
        )
        self.assertTrue(first["ok"])
        self.assertEqual(self.store.balance("global", "U1"), 1300)
        self.assertEqual(self.store.balance("global", "U2"), 800)
        self.assertEqual(self.store.balance("global", "U3"), 400)
        self.assertEqual(len(first["snapshot"]), 3)
        self.assertEqual(first["snapshot"][0]["detail"], "+400 积分")

        second = self.store.settle_weekly(
            "2026-W46", "2026-11-09T00:00:00", "2026-11-14T23:59:00", self._entries()
        )
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "already")
        self.assertEqual(self.store.balance("global", "U1"), 1300)

        ledger = self.store.ledger("group:G1", "U1", 5)
        self.assertEqual(ledger[0]["source"], "weekly")
        self.assertIn("周榜第1名", ledger[0]["note"])

    def test_item_card_ticket_rewards(self):
        entries = [
            {
                "rank": 1,
                "user_id": "U1",
                "name": "A",
                "points": 900,
                "reward": {
                    "type": "item",
                    "item": "免禁言1次",
                    "count": 2,
                    "detail": "物品「免禁言1次」×2",
                },
            },
            {
                "rank": 2,
                "user_id": "U2",
                "name": "B",
                "points": 600,
                "reward": {
                    "type": "card",
                    "card": "sign",
                    "count": 1,
                    "detail": "签到补签卡 ×1",
                },
            },
            {
                "rank": 3,
                "user_id": "U3",
                "name": "C",
                "points": 300,
                "reward": {
                    "type": "ticket",
                    "item": "S1抽奖券",
                    "count": 3,
                    "detail": "「测试池」抽奖券 ×3",
                },
            },
        ]
        result = self.store.settle_weekly(
            "2026-W47", "2026-11-16T00:00:00", "2026-11-21T23:59:00", entries
        )
        self.assertTrue(result["ok"])
        self.assertEqual(self.store.get_item_count("U1", "免禁言1次"), 2)
        self.assertEqual(self.store.get_card_count("U2", "sign"), 1)
        self.assertEqual(self.store.get_item_count("U3", "S1抽奖券"), 3)

    def test_invalid_reward_rolls_back(self):
        entries = [
            {
                "rank": 1,
                "user_id": "U1",
                "name": "A",
                "points": 900,
                "reward": {"type": "cash", "count": 1},
            }
        ]
        with self.assertRaises(ValueError):
            self.store.settle_weekly(
                "2026-W48", "2026-11-23T00:00:00", "2026-11-28T23:59:00", entries
            )
        self.assertIsNone(self.store.weekly_settlement("2026-W48"))
        self.assertEqual(self.store.balance("global", "U1"), 900)

    def test_zero_point_entry_pays_nothing(self):
        """0 积分档位只占名次，不加分、不写流水。"""
        entries = [
            {
                "rank": 1,
                "user_id": "U1",
                "name": "A",
                "points": 900,
                "reward": {"type": "points", "amount": 400, "detail": "+400 积分"},
            },
            {
                "rank": 4,
                "user_id": "U4",
                "name": "D",
                "points": 100,
                "reward": {"type": "points", "amount": 0, "detail": "0 积分"},
            },
        ]
        result = self.store.settle_weekly(
            "2026-W49", "2026-11-30T00:00:00", "2026-12-05T23:59:00", entries
        )
        self.assertTrue(result["ok"])
        self.assertEqual(self.store.balance("global", "U1"), 1300)
        self.assertEqual(self.store.balance("global", "U4"), 100)
        self.assertEqual(
            [x for x in self.store.ledger("group:G1", "U4", 5) if x["source"] == "weekly"],
            [],
        )

    def test_baseline_does_not_pay(self):
        ok = self.store.weekly_baseline(
            "2026-W45", "2026-11-02T00:00:00", "2026-11-07T23:59:00"
        )
        self.assertTrue(ok)
        record = self.store.weekly_settlement("2026-W45")
        self.assertEqual(record["status"], "baseline")
        self.assertEqual(record["snapshot"], [])
        self.assertFalse(
            self.store.weekly_baseline(
                "2026-W45", "2026-11-02T00:00:00", "2026-11-07T23:59:00"
            )
        )


if __name__ == "__main__":
    unittest.main()
