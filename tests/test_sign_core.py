# -*- coding: utf-8 -*-
"""每日签到面板的纯逻辑测试。"""

import random
import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import sign_core  # noqa: E402


class TestReply(unittest.TestCase):
    def test_default(self):
        text = sign_core.render_reply([], {"name": "小明"})
        self.assertEqual(text, "签到成功，小明！")

    def test_placeholders(self):
        text = sign_core.render_reply(
            ["欢迎回来，{name}！连签 {streak} 天，+{gained} 分"],
            {"name": "小红", "streak": 7, "gained": 18},
        )
        self.assertEqual(text, "欢迎回来，小红！连签 7 天，+18 分")

    def test_unknown_placeholder_kept(self):
        text = sign_core.render_reply(["{name} {unknown}"], {"name": "A"})
        self.assertEqual(text, "A {unknown}")

    def test_random_choice(self):
        text = sign_core.render_reply(
            ["A {name}", "B {name}"], {"name": "X"}, rng=random.Random(1)
        )
        self.assertIn(text, {"A X", "B X"})


class TestEstimate(unittest.TestCase):
    def _estimate(self, **kwargs):
        data = dict(
            base=10,
            bonus=2,
            cap=20,
            rand_max=5,
            max_award=15,
            remaining=50,
            streak=0,
            last_sign="",
            today="2026-11-11",
            yesterday="2026-11-10",
        )
        data.update(kwargs)
        return sign_core.estimate(**data)

    def test_first_sign(self):
        est = self._estimate()
        self.assertFalse(est["already"])
        self.assertEqual(est["next_streak"], 1)
        self.assertEqual(est["min"], 10)
        self.assertEqual(est["max"], 15)  # 10+5，但受单次上限 15

    def test_streak_continue(self):
        est = self._estimate(streak=5, last_sign="2026-11-10")
        self.assertEqual(est["next_streak"], 6)
        self.assertEqual(est["streak_points"], 10)
        self.assertEqual(est["min"], 15)
        self.assertEqual(est["max"], 15)

    def test_streak_reset(self):
        est = self._estimate(streak=5, last_sign="2026-11-01")
        self.assertEqual(est["next_streak"], 1)
        self.assertEqual(est["streak_points"], 0)

    def test_daily_remaining(self):
        est = self._estimate(remaining=3)
        self.assertEqual(est["min"], 3)
        self.assertEqual(est["max"], 3)

    def test_already_signed(self):
        est = self._estimate(last_sign="2026-11-11", streak=3)
        self.assertTrue(est["already"])
        self.assertEqual(est["min"], 0)
        self.assertEqual(est["max"], 0)


class TestConfig(unittest.TestCase):
    def test_valid(self):
        updates, err = sign_core.normalize_config(
            {
                "sign_enable": True,
                "sign_base": 12,
                "sign_streak_bonus": 3,
                "sign_bonus_cap": 30,
                "sign_random_max": 8,
                "max_award_per_call": 20,
                "daily_points_cap": 80,
                "sign_replies": ["  A {name}  ", "", "B"],
            }
        )
        self.assertEqual(err, "")
        self.assertEqual(updates["sign_base"], 12)
        self.assertEqual(updates["daily_points_cap"], 80)
        self.assertEqual(updates["sign_replies"], ["A {name}", "B"])

    def test_reply_too_long(self):
        _, err = sign_core.normalize_config(
            {"sign_replies": ["x" * (sign_core.MAX_REPLY_LEN + 1)]}
        )
        self.assertIn("最多", err)

    def test_too_many_replies(self):
        _, err = sign_core.normalize_config(
            {"sign_replies": [f"x{i}" for i in range(sign_core.MAX_REPLIES + 1)]}
        )
        self.assertIn("最多", err)

    def test_clamp_negative(self):
        updates, err = sign_core.normalize_config(
            {"sign_base": -10, "max_award_per_call": 0}
        )
        self.assertEqual(err, "")
        self.assertEqual(updates["sign_base"], 0)
        self.assertEqual(updates["max_award_per_call"], 1)


if __name__ == "__main__":
    unittest.main()
