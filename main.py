# -*- coding: utf-8 -*-
"""astrbot_plugin_points_center —— 一个插件管完所有积分玩法。

四件事合到一个插件里，共用一本账：

    签到 / 补签        每日领积分，连签有加成
    上班 / 下班        工时统计，下班按工时发积分
    兑换商城           用同一份积分换东西，管理员核销

积分账户只有一份（``data/plugin_data/astrbot_plugin_points_center/points.db``），
``scope`` 统一为 ``group:<群号>``，所有玩法都往这一个账户里写，
因此「签到赚的分」能直接在「兑换」里花掉。
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
import shutil
import time
from contextlib import suppress
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
import sys
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

try:
    from astrbot.api import AstrBotConfig
except Exception:  # pragma: no cover
    AstrBotConfig = dict  # type: ignore

from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

try:
    from astrbot.api.message_components import Image, Plain
except Exception:  # pragma: no cover
    Image = Plain = None  # type: ignore

try:  # 可视化后台依赖新版 AstrBot，没有也不影响命令
    from astrbot.api.web import error_response, json_response, request

    WEB_API_READY = True
except Exception:  # pragma: no cover
    WEB_API_READY = False
    error_response = json_response = request = None  # type: ignore

try:  # 作为包加载
    from . import (
        clock_core,
        couple_store,
        friend_store,
        identity,
        sign_core,
        weekly_core,
    )
    from .clock_core import ClockStore
    from .couple_store import CoupleStore
    from .friend_store import FriendStore
    from .points_store import PointsStore, DAILY_SOURCES
except ImportError:  # 直接按文件路径加载
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import clock_core  # type: ignore
    import couple_store  # type: ignore
    import friend_store  # type: ignore
    import identity  # type: ignore
    import sign_core  # type: ignore
    import weekly_core  # type: ignore
    from clock_core import ClockStore  # type: ignore
    from couple_store import CoupleStore  # type: ignore
    from friend_store import FriendStore  # type: ignore
    from points_store import PointsStore, DAILY_SOURCES  # type: ignore

PLUGIN_NAME = "astrbot_plugin_points_center"

#: 老插件的数据位置，用于首次启动时搬过来
LEGACY_SIGNIN = "astrbot_plugin_daily_signin"
LEGACY_CLOCK = "astrbot_plugin_work_clock"

AT_PREFIX_RE = re.compile(r"^@\S+\s*")

#: 命令识别（不带 / 也能用；带 / 的由 @filter.command 处理）
SIGN_RE = re.compile(r"^[/!！]?\s*(?:签到|打卡签到|每日签到)\s*$", re.IGNORECASE)
POINTS_RE = re.compile(
    r"^[/!！]?\s*(?:我的积分|积分|查积分|points|me)\s*$", re.IGNORECASE
)
LEDGER_RE = re.compile(r"^[/!！]?\s*(?:积分明细|积分流水|流水)\s*$", re.IGNORECASE)
RANK_RE = re.compile(r"^[/!！]?\s*(?:积分排行|积分榜|排行榜|排行|rank)\s*$", re.IGNORECASE)
SHOP_RE = re.compile(r"^[/!！]?\s*(?:兑换列表|兑换清单|积分商城)\s*$", re.IGNORECASE)
MAKEUP_RE = re.compile(r"^[/!！]?\s*补签\s*$", re.IGNORECASE)
CENTER_RE = re.compile(
    r"^[/!！]?\s*(?:积分中心|积分菜单|积分帮助)\s*$", re.IGNORECASE
)

CLOCK_IN_RE = re.compile(r"^[/!！]?\s*(?:上班|打卡上班|上工|开工)\s*$", re.IGNORECASE)
CLOCK_OUT_RE = re.compile(
    r"^[/!！]?\s*(?:下班|打卡下班|收工|下班了)\s*$", re.IGNORECASE
)
CLOCK_STATS_RE = re.compile(
    r"^[/!！]?\s*(?:工时|我的工时|打卡统计)\s*$", re.IGNORECASE
)
CLOCK_RANK_RE = re.compile(r"^[/!！]?\s*(?:工时榜|打卡榜|加班榜)\s*$", re.IGNORECASE)


#: 恋爱配对（不带 / 也能用）
SET_GENDER_RE = re.compile(
    r"^[/!！]?\s*(?:设置性别|报性别|我是)[\s:：]*(男|女|male|female)\s*$", re.IGNORECASE
)
COUPLE_CHECKIN_RE = re.compile(
    r"^[/!！]?\s*(?:恋爱签到|情侣签到|cp签到|恋爱打卡)\s*$", re.IGNORECASE
)
COUPLE_STATUS_RE = re.compile(
    r"^[/!！]?\s*(?:恋爱状态|情侣状态|cp状态)\s*$", re.IGNORECASE
)
PAIR_RE = re.compile(
    r"^[/!！]?\s*(?:配对|选对象|处对象)[\s:：]*(\S.*)$", re.IGNORECASE
)
#: 英文 cp 必须带分隔符，否则 cpu / cpdd 这类词会被误当成配对
PAIR_EN_RE = re.compile(r"^[/!！]?\s*cp[\s:：]+(\S.*)$", re.IGNORECASE)

#: 命令词后面没空格直接粘参数：/兑换检查兑换是否有效、/团踢ABC123
#: AstrBot 的命令过滤器认不出这种写法，需要在自由消息里兜底
#: AstrBot 会把未知命令的前导 “/” 去掉（真实文本是「兑换检查是否有效」），
#: 所以斜杠要写成可选；同时必须以命令词开头，避免正常聊天里的「我想兑换…」误触
GLUED_EXCHANGE_RE = re.compile(r"^(?:[/!！]\s*)?兑换(?!列表|记录)(\S.*)$")
GLUED_KICK_RE = re.compile(r"^(?:[/!！]\s*)?团踢(\S.*)$")
#: 平台 @ 标记：<qqbot-at-user id="xxx" />、<@!123>
AT_MARKUP_RE = re.compile(r"<(?:qqbot-at-user|@!?)[^>]*>", re.IGNORECASE)

#: 补签卡购买的类型别名
CARD_ALIASES = {
    "签到": "sign", "sign": "sign", "日常": "sign",
    "恋爱": "couple", "couple": "couple", "情侣": "couple", "cp": "couple",
    "友谊": "friend", "friend": "friend", "好友": "friend", "团队": "friend",
}

def _format_gaps(days: list[str]) -> str:
    """把断签日期写成可读文本：连续用区间，不连续用顿号，避免掩盖中间的已签日。"""
    days = [str(d) for d in days if d]
    if not days:
        return ""
    if len(days) == 1:
        return days[0]
    try:
        vals = [date.fromisoformat(d) for d in days]
    except ValueError:
        vals = []
    if vals and all(
        (vals[i + 1] - vals[i]).days == 1 for i in range(len(vals) - 1)
    ):
        return f"{days[0]} ~ {days[-1]}"
    if len(days) <= 5:
        return "、".join(days)
    return "、".join(days[:5]) + f" 等 {len(days)} 天"


#: /积分中心 的分组按钮：分组名 -> 该分组命令（点按钮发 /命令 或 /帮助 分组）
CENTER_GROUPS: list[tuple[str, list[str]]] = [
    ("签到", ["签到", "补签", "补签卡", "断签记录"]),
    ("账户", ["身份码", "申请积分", "我的申请", "成员码", "积分明细", "积分排行", "积分中心"]),
    ("恋爱", ["设置性别", "编号列表", "配对", "同意", "恋爱签到", "恋爱状态", "恋爱补签", "分手", "断签记录"]),
    ("友谊", ["组队", "加入团队", "友谊签到", "成员序号", "团队列表", "解散团队", "改队名", "团踢", "友谊补签", "断签记录"]),
    ("兑换", ["兑换", "购买补签卡", "兑换记录"]),
    ("物品", ["背包", "回收", "回收列表"]),
    ("抽奖", ["抽奖", "抽奖池列表", "抽奖记录"]),
    ("上下班", ["上班", "下班", "工时", "工时榜"]),
]

#: 群名 -> 家族名：去掉【】前缀、平台附加尾巴、序号/分部描述
def group_family(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    # 平台会在群名后拼 <...> / $... 的活动文案
    raw = re.split(r"[<$]", raw, maxsplit=1)[0].strip()
    raw = re.sub(r"^【[^】]*】", "", raw).strip()
    raw = re.sub(
        r"[-－—·_\s]*(?:第)?[①-⑳一二三四五六七八九十\d]+\s*"
        r"(?:组|群|区|部)?(?:分部|分群|渝家|总部)?\s*$",
        "",
        raw,
    ).strip(" -－—·_")
    raw = re.sub(r"(总部|总群|主群)$", "", raw).strip()
    return raw


#: 抽奖配置版本：2 起为多奖池结构（pools[]），旧版单池结构读盘时自动升级
#: v5：每个池增加连抽配置（multi_count / multi_cost）
LOTTERY_VERSION = 5
#: 奖池参与范围：所有会话 / 仅指定群 / 排除指定群
LOTTERY_ACCESS_MODES = ("all", "whitelist", "blacklist")
#: 奖池数量上限、单个奖池可限制的群数上限
LOTTERY_POOL_LIMIT = 50
LOTTERY_GROUP_LIMIT = 200
#: 连抽：默认次数、允许的最大次数（1 次不算连抽，0 表示关闭）
LOTTERY_MULTI_DEFAULT = 10
LOTTERY_MULTI_LIMIT = 100
#: 奖品等级：特等 / 一等 / 二等 / 三等，空字符串 = 普通奖品
LOTTERY_TIERS: dict[str, str] = {
    "special": "特等奖",
    "first": "一等奖",
    "second": "二等奖",
    "third": "三等奖",
}
LOTTERY_TIER_RANK = {"special": 4, "first": 3, "second": 2, "third": 1}
#: 中了带等级的奖，连发几条庆祝
LOTTERY_CELEBRATE_TIMES = 3
#: 抽奖消息末尾的声明，后台可改，留空则不显示
DEFAULT_LOTTERY_DISCLAIMER = "一切解释权归活动主办方所有"
LOTTERY_DISCLAIMER_LIMIT = 100
#: 群号允许的字符（QQ 群号是纯数字，兼容其他平台的非数字 ID）
GID_RE = re.compile(r"[0-9A-Za-z_.@\-]{1,40}")

#: 连签里程碑文案
STREAK_PRAISE = {
    3: "连签三天，习惯正在养成",
    7: "连签一周，稳稳的幸福",
    14: "连签两周，铁打的意志",
    30: "连签满月，群里的定海神针",
    100: "连签百天，这已经不是签到是信仰",
}

class PointsCenterPlugin(Star):
    """积分中心：签到、打卡、兑换、抽奖。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config if config is not None else {}

        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._migrate_legacy()

        self.store = PointsStore(
            str(self.data_dir / "points.db"),
            global_daily_cap=self._cfg_int("daily_points_cap", 50, minimum=0, maximum=100000),
            max_award_per_call=self._cfg_int(
                "max_award_per_call", 15, minimum=1, maximum=10000
            ),
        )
        self.clock = ClockStore(self.data_dir / "clock.json")
        self.clock.load()
        if self.clock.normalize_keys():
            self.clock.save()
            logger.info("[points] 打卡数据的群键已归一为 group:<群号>")

        self.couple = CoupleStore(
            str(self.data_dir / "points.db"),
            required_days=self._cfg_int("couple_required_days", 30, minimum=1, maximum=365),
            connection=self.store._db,
        )
        self.friend = FriendStore(
            str(self.data_dir / "points.db"),
            period_days=self._cfg_int("friend_period_days", 30, minimum=1, maximum=365),
            connection=self.store._db,
        )
        #: 待同意的配对请求：{(scope, target_openid): {...}}
        self._pending: dict[str, dict] = {}
        #: 本进程已登记过的群（避免每条消息都写库）
        self._seen_groups: set[str] = set()
        #: 成员足迹节流：{群:人: 上次记录时间}，5 分钟内同一人不重复写库
        self._speaker_seen: dict[str, float] = {}
        #: 本次命令要带的按钮行（由 _do_* 设置，命令处理完清空）
        self._request_rows: list | None = None
        #: 是否自动收集发过言的人（后台成员列表靠它）
        self.collect_members = self._cfg_bool("collect_members", True)
        #: 上次从平台拉群列表的时间
        self._groups_synced_at: float = 0.0
        #: 群管插件的群清单缓存：(时间, [群]) 
        self._group_admin_cache: tuple[float, list[dict]] | None = None

        self._register_web_apis()

        # 全服周榜：奖励配置 + 后台结算循环（每 60 秒检查一次）
        self._weekly_config = self._load_weekly()
        self._weekly_task: asyncio.Task | None = None
        self._start_weekly_loop()

        # 定时消息：每 30 秒扫一次到点任务
        self._schedule_task: asyncio.Task | None = None
        self._start_schedule_loop()

        logger.info(
            "[points] 已加载 | 签到=%s 打卡=%s | 数据=%s",
            self._cfg_bool("sign_enable", True),
            self._cfg_bool("clock_enable", True),
            self.data_dir,
        )

    # ------------------------------------------------------------------ 配置
    def _config_path(self) -> Path:
        """配置文件路径：data/config/astrbot_plugin_points_center_config.json。"""
        return (
            Path(get_astrbot_plugin_data_path()).parent
            / "config"
            / f"{PLUGIN_NAME}_config.json"
        )

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on", "开")
        return bool(value)

    def _cfg_int(
        self, key: str, default: int, minimum: int = 0, maximum: int = 10**6
    ) -> int:
        try:
            value = int(self._cfg(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(value, maximum))

    def _cfg_list(self, key: str) -> list[str]:
        """配置里的字符串列表；兼容 list、逗号分隔和换行分隔。"""
        value = self._cfg(key, [])
        if isinstance(value, str):
            value = re.split(r"[\r\n,，]+", value)
        if not isinstance(value, (list, tuple, set)):
            return []
        return [str(item).strip() for item in value if str(item).strip()]

    #: 兑换限制周期 -> 中文
    SHOP_PERIODS = {"day": "每天", "month": "每月", "year": "每年", "none": "不限"}

    def _legacy_items(self) -> dict[str, int]:
        """老格式 shop_items（名称 -> 价格）解析。"""
        raw = self._cfg("shop_items", "")
        if not raw:
            return {}
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                self._items_broken = True
                return {}
        items: dict[str, int] = {}
        for key, value in (data or {}).items():
            with suppress(TypeError, ValueError):
                items[str(key)] = int(value)
        return items

    def _shop_catalog(self) -> list[dict]:
        """商品目录：[{item, price, sell_price, recycle, limit, period, stock, groups}]。

        优先读新配置 shop_catalog（支持兑换次数限制），没有就回退老 shop_items。
        """
        self._items_broken = False
        # 优先读独立的 shop.json：插件配置保存时会丢掉未在 schema 声明的键，
        # 所以兑换限制不能存在配置里
        raw = self._load_shop_file()
        from_file = raw is not None
        if raw is None:
            raw = self._cfg("shop_catalog", None)
        catalog: list[dict] = []
        # 文件存在时以文件为准：空数组就是“一件商品都没有”，不再回退旧配置
        if isinstance(raw, list) and (raw or from_file):
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("item") or "").strip()
                if not name:
                    continue
                try:
                    price = int(entry.get("price") or 0)
                except (TypeError, ValueError):
                    price = 0
                try:
                    limit = int(entry.get("limit") or 0)
                except (TypeError, ValueError):
                    limit = 0
                period = str(entry.get("period") or "none").lower()
                if period not in self.SHOP_PERIODS:
                    period = "none"
                try:
                    stock = int(entry.get("stock") or 0)
                except (TypeError, ValueError):
                    stock = 0
                try:
                    sell_price = int(entry.get("sell_price") or 0)
                except (TypeError, ValueError):
                    sell_price = 0
                recycle = entry.get("recycle")
                if recycle is None:
                    # 老数据没有这个开关：有回收价就算可回收
                    recycle = sell_price > 0
                catalog.append(
                    {
                        "item": name,
                        # 售价 0 = 不上架商城（只在回收商店 / 背包里出现）
                        "price": max(0, price),
                        # 回收价：玩家把物品卖回系统能拿到的积分
                        "sell_price": max(0, sell_price),
                        # 是否允许回收（关掉后即使有回收价也不收）
                        "recycle": self._to_bool(recycle),
                        "limit": max(0, limit),
                        "period": period,
                        # 全服限量：0 = 不限，>0 表示所有人加起来最多换这么多件
                        "stock": max(0, stock),
                        # 限定群：空 = 所有群都能换；否则只能在这些群兑换
                        "groups": self._normalize_group_ids(entry.get("groups")),
                    }
                )
            if catalog or from_file:
                return catalog

        # 回退老格式：顺便从名字里的「（每月1次）」解析出限制
        legacy: list[dict] = []
        for name, price in self._legacy_items().items():
            limit, period = self._parse_limit_from_name(name)
            legacy.append(
                {
                    "item": name,
                    "price": price,
                    "limit": limit,
                    "period": period,
                    "stock": 0,
                    "groups": [],
                    "sell_price": 0,
                    "recycle": False,
                }
            )
        return legacy

    @staticmethod
    def _to_bool(raw: Any, default: bool = False) -> bool:
        """把配置里五花八门的布尔值统一成 bool。"""
        if raw is None:
            return default
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        text = str(raw).strip().lower()
        if text in ("1", "true", "yes", "on", "是", "开", "开启"):
            return True
        if text in ("0", "false", "no", "off", "否", "关", "关闭", ""):
            return False
        return default

    @staticmethod
    def _normalize_group_ids(raw: Any) -> list[str]:
        """把限定群配置统一成 group_id 列表（兼容字符串/逗号分隔/group: 前缀）。"""
        if not raw:
            return []
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.replace("，", ",").split(",")]
        if not isinstance(raw, (list, tuple, set)):
            return []
        out: list[str] = []
        for item in raw:
            gid = str(item or "").strip()
            if gid.startswith("group:"):
                gid = gid.split(":", 1)[-1]
            if gid and gid not in out:
                out.append(gid)
        return out

    def _scope_group_id(self, scope: str) -> str:
        return str(scope or "").split(":", 1)[-1]

    def _sold_count(self, item: str) -> int:
        """该商品全服已兑换件数。"""
        row = self.store._db.execute(
            "SELECT COUNT(*) FROM exchanges WHERE item = ?", (item,)
        ).fetchone()
        return int(row[0] or 0) if row else 0

    _LIMIT_IN_NAME_RE = re.compile(r"[（(]\s*(每天|每日|每月|每年)\s*(\d+)\s*次\s*[）)]")

    def _parse_limit_from_name(self, name: str) -> tuple[int, str]:
        """从商品名里抠出「（每月1次）」这类限制。"""
        match = self._LIMIT_IN_NAME_RE.search(name or "")
        if not match:
            return 0, "none"
        word, count = match.group(1), match.group(2)
        period = {"每天": "day", "每日": "day", "每月": "month", "每年": "year"}[word]
        try:
            limit = int(count)
        except ValueError:
            return 0, "none"
        return (max(0, limit), period if limit > 0 else "none")

    def _card_shop_path(self) -> Path:
        return self.data_dir / "card_shop.json"

    def _card_shop_data(self) -> dict[str, int]:
        """补签卡配置：三类售价 + 三类回收价（0 = 不售卖 / 不回收）。"""
        out: dict[str, int] = {}
        for k in self.store.CARD_KINDS:
            out[k] = 0
            out["sell_" + k] = 0
            # 是否允许回收（默认开；回收价为 0 时本来就不会收）
            out["recycle_" + k] = 1
        try:
            path = self._card_shop_path()
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                for k in out:
                    if k.startswith("recycle_"):
                        out[k] = 1 if self._to_bool(data.get(k), True) else 0
                    else:
                        out[k] = max(0, int(data.get(k) or 0))
        except Exception:
            pass
        return out

    def _card_prices(self) -> dict[str, int]:
        data = self._card_shop_data()
        return {k: data[k] for k in self.store.CARD_KINDS}

    def _card_sell_prices(self) -> dict[str, int]:
        data = self._card_shop_data()
        return {k: data["sell_" + k] for k in self.store.CARD_KINDS}

    def _card_recycle_flags(self) -> dict[str, bool]:
        data = self._card_shop_data()
        return {k: bool(data["recycle_" + k]) for k in self.store.CARD_KINDS}

    def _save_card_prices(self, prices: dict[str, Any]) -> bool:
        data = self._card_shop_data()
        for k in self.store.CARD_KINDS:
            if k in prices:
                data[k] = max(0, int(prices[k] or 0))
            key = "sell_" + k
            if key in prices:
                data[key] = max(0, int(prices[key] or 0))
            flag_key = "recycle_" + k
            if flag_key in prices:
                data[flag_key] = 1 if self._to_bool(prices[flag_key], True) else 0
        try:
            path = self._card_shop_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(path)
            return True
        except Exception as exc:
            logger.warning(f"[points] 写入 card_shop.json 失败：{exc}")
            return False

    def _shop_path(self) -> Path:
        return self.data_dir / "shop.json"

    def _load_shop_file(self) -> list | None:
        """读 shop.json；没有或损坏返回 None。"""
        try:
            path = self._shop_path()
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else None
        except Exception:
            return None

    def _save_shop_file(self, catalog: list[dict]) -> bool:
        try:
            path = self._shop_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(path)  # 原子替换，写一半崩了也不会毁掉原文件
            return True
        except Exception as exc:
            logger.warning(f"[points] 写入 shop.json 失败：{exc}")
            return False

    # ------------------------------------------------------------ 回收目录（独立商店）
    def _recycle_path(self) -> Path:
        return self.data_dir / "recycle.json"

    def _load_recycle_file(self) -> list | None:
        """读 recycle.json；没有或损坏返回 None。"""
        try:
            path = self._recycle_path()
            if not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else None
        except Exception:
            return None

    def _save_recycle_file(self, items: list[dict]) -> bool:
        try:
            path = self._recycle_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(path)
            return True
        except Exception as exc:
            logger.warning(f"[points] 写入 recycle.json 失败：{exc}")
            return False

    def _legacy_recycle_entries(self) -> list[dict]:
        """旧版把回收价塞在 shop.json 里，第一次读回收目录时迁移出来。"""
        out: list[dict] = []
        for e in self._shop_catalog():
            price = int(e.get("price") or 0)
            sell = max(0, int(e.get("sell_price") or 0))
            if price > 0 and sell <= 0:
                continue  # 纯兑换商品，不进回收目录
            out.append(
                {
                    "item": e["item"],
                    "price": sell,
                    "enabled": bool(e.get("recycle")) and sell > 0,
                }
            )
        return out

    def _recycle_catalog(self) -> list[dict]:
        """回收目录：[{item, price, enabled}]，和兑换商店完全独立。"""
        raw = self._load_recycle_file()
        if raw is None:
            # 文件还没建：先按旧数据推导，保存由写操作触发
            raw = self._legacy_recycle_entries()
        out: list[dict] = []
        seen: set[str] = set()
        for entry in raw:
            if isinstance(entry, str):
                name = entry.strip()
                price = 0
                enabled = False
            elif isinstance(entry, dict):
                name = str(entry.get("item") or "").strip()
                try:
                    price = max(0, int(entry.get("price", entry.get("sell_price", 0)) or 0))
                except (TypeError, ValueError):
                    price = 0
                flag = entry.get("enabled", entry.get("recycle"))
                if flag is None:
                    enabled = price > 0
                else:
                    enabled = self._to_bool(flag, price > 0)
            else:
                continue
            if not name or name in seen:
                continue
            seen.add(name)
            out.append({"item": name, "price": price, "enabled": enabled})
        return out

    def _ensure_recycle_store(self) -> bool:
        """第一次写操作前，把旧 shop.json 里的回收信息落成 recycle.json。"""
        if self._load_recycle_file() is not None:
            return True
        return self._save_recycle_file(self._recycle_catalog())

    def _recycle_price(self, item: str) -> int:
        """某物品实际能回收多少分；不在回收目录 / 未开启 / 价格为 0 都是 0。"""
        for entry in self._recycle_catalog():
            if entry["item"] == item:
                return int(entry["price"]) if entry["enabled"] else 0
        return 0

    def _sale_catalog(self) -> list[dict]:
        """兑换商店目录：只保留真正上架（售价 > 0）的商品。"""
        return [e for e in self._shop_catalog() if int(e.get("price") or 0) > 0]

    def _shop_items(self) -> dict[str, int]:
        """兼容旧调用：名称 -> 价格。"""
        return {c["item"]: c["price"] for c in self._sale_catalog()}

    @staticmethod
    def _period_start(period: str) -> str | None:
        """某个周期在本轮的开始日期（YYYY-MM-DD）；不限返回 None。"""
        now = datetime.now()
        if period == "day":
            return now.strftime("%Y-%m-%d")
        if period == "month":
            return now.strftime("%Y-%m-01")
        if period == "year":
            return now.strftime("%Y-01-01")
        return None

    def _used_count(self, user_id: str, item: str, period: str) -> int:
        """某人在当前周期内已兑换该物品的次数。"""
        start = self._period_start(period)
        if not start or not user_id:
            return 0
        row = self.store._db.execute(
            "SELECT COUNT(*) FROM exchanges "
            "WHERE user_id = ? AND item = ? AND substr(created_at, 1, 10) >= ?",
            (user_id, item, start),
        ).fetchone()
        return int(row[0] or 0)

    def _limit_text(self, entry: dict, user_id: str = "") -> str:
        """把限制描述成「每月1次，还剩 0；全服限量 10 件，剩 3」这种文本。"""
        parts: list[str] = []
        limit = int(entry.get("limit") or 0)
        if limit > 0:
            period = entry.get("period") or "none"
            text = f"{self.SHOP_PERIODS.get(period, '不限')}{limit}次"
            if user_id:
                used = self._used_count(user_id, entry["item"], period)
                text += f"，还剩 {max(0, limit - used)}"
            parts.append(text)

        stock = int(entry.get("stock") or 0)
        if stock > 0:
            left = max(0, stock - self._sold_count(entry["item"]))
            parts.append(f"全服限量 {stock} 件，剩 {left}")

        groups = entry.get("groups") or []
        if groups:
            names = self._group_names()
            parts.append(
                "仅限 "
                + "、".join(names.get(g, g[:8]) for g in groups)
                + " 兑换"
            )
        return "；".join(parts)

    def _shop_error(self) -> str:
        if getattr(self, "_items_broken", False):
            return (
                "兑换物品表格式不对，需要 JSON，例如：\n"
                '{"物品名": 100, "另一个物品": 200}\n'
                "改完在插件设置里保存即可。"
            )
        return "管理员还没有配置可兑换的物品。"

    # ------------------------------------------------------------------ 数据迁移
    def _migrate_legacy(self) -> None:
        """把老插件的积分库和打卡记录搬过来（只搬一次）。"""
        try:
            base = Path(get_astrbot_plugin_data_path())
        except Exception:
            return

        old_db = base / LEGACY_SIGNIN / "signin.db"
        new_db = self.data_dir / "points.db"
        if old_db.is_file() and not new_db.exists():
            try:
                shutil.copy2(old_db, new_db)
                logger.info(f"[points] 已迁移积分库：{old_db} -> {new_db}")
            except Exception as exc:
                logger.warning(f"[points] 迁移积分库失败：{exc}")

        old_clock = base / LEGACY_CLOCK / "clock.json"
        new_clock = self.data_dir / "clock.json"
        if old_clock.is_file() and not new_clock.exists():
            try:
                shutil.copy2(old_clock, new_clock)
                logger.info(f"[points] 已迁移打卡记录：{old_clock} -> {new_clock}")
            except Exception as exc:
                logger.warning(f"[points] 迁移打卡记录失败：{exc}")

    # ------------------------------------------------------------------ 命令：账户
    @filter.command("每日一签", alias={"签到", "sign"})
    async def cmd_sign(self, event: AstrMessageEvent):
        """每日签到领积分"""
        guard = self._guard_command(event, "每日一签")
        if guard:
            yield self._reply(event, guard)
            return
        warn = self._rate_limited(event)
        if warn:
            yield self._reply(event, warn)
            return
        yield self._reply(event, self._do_sign(event))

    @filter.command("我的积分", alias={"积分", "points", "me"})
    async def cmd_points(self, event: AstrMessageEvent):
        """查看积分、连签与工时"""
        guard = self._guard_command(event, "我的积分")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_points(event))

    @filter.command("申请积分", alias={"积分申请", "申请加分", "申请扣分"})
    async def cmd_point_request(self, event: AstrMessageEvent, arg: GreedyStr):
        """QQ 管理员申请加/扣分：/申请积分 +50 理由"""
        guard = self._guard_command(event, "申请积分")
        if guard:
            yield self._reply(event, guard)
            return
        self._request_rows = None
        text = self._do_point_request(event, str(arg))
        rows = self._request_rows or [
            [("给群友加分", "/给群友加分", 1), ("给自己 +50", "/申请积分 +50 ", 1)],
            [("我的申请", "/我的申请", 1), ("积分中心", "/积分中心", 1)],
        ]
        self._request_rows = None
        if await self._send_kb(event, text, rows):
            return
        yield self._reply(event, text)

    @filter.command("给群友加分", alias={"给别人加分", "帮加分", "加分给别人"})
    async def cmd_help_others(self, event: AstrMessageEvent):
        """选一个群友，再选加多少分"""
        guard = self._guard_command(event, "给群友加分")
        if guard:
            yield self._reply(event, guard)
            return
        self._request_rows = None
        text = self._do_help_others(event)
        rows = self._request_rows or [[("返回", "/申请积分", 0)]]
        self._request_rows = None
        if await self._send_kb(event, text, rows):
            return
        yield self._reply(event, text)

    @filter.command("成员码", alias={"成员编码", "群成员码", "查成员"})
    async def cmd_member_codes(self, event: AstrMessageEvent, arg: GreedyStr):
        """查本群成员的身份码：/成员码 洛"""
        guard = self._guard_command(event, "成员码")
        if guard:
            yield self._reply(event, guard)
            return
        text = self._do_member_codes(event, str(arg))
        rows = [
            [("申请积分", "/申请积分 ", 1), ("我的申请", "/我的申请", 1)],
        ]
        if await self._send_kb(event, text, rows):
            return
        yield self._reply(event, text)

    @filter.command("我的申请", alias={"申请记录", "积分申请记录"})
    async def cmd_my_requests(self, event: AstrMessageEvent):
        """查看自己提交过的积分申请"""
        guard = self._guard_command(event, "我的申请")
        if guard:
            yield self._reply(event, guard)
            return
        text = self._do_my_requests(event)
        rows = [
            [("给自己 +50", "/申请积分 +50 ", 1), ("给自己 -50", "/申请积分 -50 ", 1)],
            [("积分中心", "/积分中心", 1)],
        ]
        if await self._send_kb(event, text, rows):
            return
        yield self._reply(event, text)

    @filter.command("身份码", alias={"我的身份码", "我的id", "myid", "id"})
    async def cmd_identity(self, event: AstrMessageEvent):
        """查看自己的身份码（跨插件统一身份）"""
        guard = self._guard_command(event, "身份码")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_identity(event))

    @filter.command("积分明细", alias={"积分流水"})
    async def cmd_ledger(self, event: AstrMessageEvent):
        """最近 10 条积分收支"""
        guard = self._guard_command(event, "积分明细")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_ledger(event))

    @filter.command("积分排行", alias={"排行榜", "积分榜", "rank"})
    async def cmd_rank(self, event: AstrMessageEvent):
        """本群积分排行榜"""
        guard = self._guard_command(event, "积分排行")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_rank(event))

    @filter.command("积分中心", alias={"积分菜单"})
    async def cmd_center(self, event: AstrMessageEvent):
        """积分中心总览与用法（优先发分组按钮，失败回退文字）"""
        guard = self._guard_command(event, "积分中心")
        if guard:
            yield self._reply(event, guard)
            return
        sent = await self._send_center_keyboard(event)
        if sent:
            return
        yield self._reply(event, self._do_center(event))

    @filter.command("补签", alias={"makeup"})
    async def cmd_makeup(self, event: AstrMessageEvent):
        """补回昨天的签到（优先用补签卡，没卡扣积分）"""
        guard = self._guard_command(event, "补签")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_makeup(event))


    @filter.command("补签卡", alias={"我的补签卡", "补签卡余额", "cards"})
    async def cmd_my_cards(self, event: AstrMessageEvent):
        """查看自己的补签卡余额"""
        guard = self._guard_command(event, "补签卡")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_my_cards(event))

    @filter.command("断签记录", alias={"断签查询", "我的断签", "断签了几天"})
    async def cmd_break_report(self, event: AstrMessageEvent):
        """查看三种签到分别断了哪几天"""
        guard = self._guard_command(event, "断签记录")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_break_report(event))

    @filter.command(
        "购买补签卡",
        alias={"买补签卡", "买卡", "补签卡商店", "补签卡价格", "补签卡售卖"},
    )
    async def cmd_buy_card(self, event: AstrMessageEvent, arg: GreedyStr):
        """不带参数看补签卡价格，/购买补签卡 签到 2 直接买"""
        guard = self._guard_command(event, "购买补签卡")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_buy_card(event, str(arg)))

    @filter.command("背包", alias={"我的物品", "虚拟物品"})
    async def cmd_bag(self, event: AstrMessageEvent):
        """查看自己持有的虚拟物品"""
        guard = self._guard_command(event, "背包")
        if guard:
            yield self._reply(event, guard)
            return
        warn = self._rate_limited(event)
        if warn:
            yield self._reply(event, warn)
            return
        yield self._reply(event, self._do_bag(event))

    @filter.command("回收", alias={"出售物品", "卖物品", "回收物品"})
    async def cmd_recycle(self, event: AstrMessageEvent, arg: GreedyStr):
        """把虚拟物品回收成积分：/回收 物品名 [数量]"""
        guard = self._guard_command(event, "回收")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_recycle(event, str(arg)))

    @filter.command("回收列表", alias={"可回收", "回收价"})
    async def cmd_recycle_list(self, event: AstrMessageEvent):
        """看回收商店里有哪些物品、各值多少分"""
        guard = self._guard_command(event, "回收列表")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_recycle_list(event))

    @filter.command("抽奖", alias={"lottery", "抽一次"})
    async def cmd_lottery(self, event: AstrMessageEvent, target: GreedyStr):
        """抽奖：/抽奖 先看奖池大厅，/抽奖 池名 进入该池，/抽奖 池名 单|连 开抽"""
        guard = self._guard_command(event, "抽奖")
        if guard:
            yield self._reply(event, guard)
            return
        warn = self._rate_limited(event)
        if warn:
            yield self._reply(event, warn)
            return
        text, extras = self._do_lottery_full(event, str(target))
        sent = await self._send_lottery_keyboard(event, text)
        if not sent:
            yield self._reply(event, text)
        for extra in extras:
            yield event.plain_result(extra)

    @filter.command("抽奖池列表", alias={"奖品列表", "奖池", "奖池列表", "抽奖概率"})
    async def cmd_lottery_prizes(self, event: AstrMessageEvent, target: GreedyStr):
        """看奖池大厅或某个池子的完整奖池：/抽奖池列表 [池名|序号]"""
        guard = self._guard_command(event, "抽奖池列表")
        if guard:
            yield self._reply(event, guard)
            return
        text = self._do_lottery_prizes(event, str(target))
        if await self._send_lottery_keyboard(event, text):
            return
        yield self._reply(event, text)

    @filter.command("抽奖记录", alias={"我的抽奖"})
    async def cmd_lottery_records(self, event: AstrMessageEvent):
        """查看自己最近的抽奖记录"""
        guard = self._guard_command(event, "抽奖记录")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_lottery_records(event))

    @filter.command("恋爱补签", alias={"情侣补签", "cp补签"})
    async def cmd_couple_makeup(self, event: AstrMessageEvent):
        """用恋爱补签卡补齐和对象的断签"""
        guard = self._guard_command(event, "恋爱补签")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_couple_makeup(event))

    @filter.command("友谊补签", alias={"好友补签", "团补签"})
    async def cmd_friend_makeup(self, event: AstrMessageEvent):
        """用友谊补签卡补齐团队的断签"""
        guard = self._guard_command(event, "友谊补签")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_makeup(event))


    # ------------------------------------------------------------------ 命令：兑换
    def _do_buy_card(self, event: AstrMessageEvent, arg: str) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        if not (arg or "").strip():
            # 不带参数就看价目表，和购买合成一个命令
            return self._do_card_shop(event)
        prices = self._card_prices()
        kind, count = self._parse_card_purchase(arg)
        if not kind:
            return "用法：/购买补签卡 签到 2\n（类型：签到 / 恋爱 / 友谊）"
        if count < 1 or count > 20:
            return "一次买 1-20 张。"
        label = self.store.CARD_KINDS[kind]
        price = int(prices.get(kind, 0))
        if price <= 0:
            return label + "暂未开卖。"

        scope = self._scope(event)
        total = price * count
        balance = self.store.balance(scope, user_id)
        if balance < total:
            return (
                f"积分不够：{count} 张{label}需要 {total} 分，"
                f"你现在有 {balance} 分。"
            )

        result = self.store.buy_cards(scope, user_id, kind, count, price)
        if not result.get("ok"):
            if result.get("reason") == "not_enough":
                return "积分不够，购买失败。"
            return "购买失败，请稍后再试。"

        logger.info(
            f"[points] 购买补签卡 {label} x{count} 花 {total} 分 -> {user_id[:8]}"
        )
        return chr(10).join([
            f"购买成功：{count} 张{label}，花掉 {total} 分。",
            f"剩余积分 {result['points']}，现在共有 {result['count']} 张。",
            "补签时发 /断签记录 看需要几张。",
        ])

    @filter.command("兑换", alias={"exchange", "兑换列表", "兑换清单", "积分商城"})
    async def cmd_exchange(self, event: AstrMessageEvent, item: GreedyStr):
        """不带参数看兑换商店，/兑换 物品名 直接兑换"""
        guard = self._guard_command(event, "兑换")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_exchange(event, str(item)))

    @filter.command("兑换记录")
    async def cmd_exchanges(self, event: AstrMessageEvent):
        """管理员：最近谁兑换了什么"""
        guard = self._guard_command(event, "兑换记录")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_exchange_log(event))

    # ------------------------------------------------------------------ 命令：打卡
    @filter.command("上班", alias={"上工", "开工"})
    async def cmd_clock_in(self, event: AstrMessageEvent):
        """上班打卡"""
        guard = self._guard_command(event, "上班")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_clock_in(event))

    @filter.command("下班", alias={"收工"})
    async def cmd_clock_out(self, event: AstrMessageEvent):
        """下班打卡"""
        guard = self._guard_command(event, "下班")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_clock_out(event))

    @filter.command("工时", alias={"我的工时"})
    async def cmd_clock_stats(self, event: AstrMessageEvent):
        """本周工时统计"""
        guard = self._guard_command(event, "工时")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_clock_stats(event))

    @filter.command("工时榜")
    async def cmd_clock_rank(self, event: AstrMessageEvent):
        """本周群工时排行"""
        guard = self._guard_command(event, "工时榜")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_clock_rank(event))








    # ------------------------------------------------------------ 冒险场地

















































    @filter.on_llm_request()
    async def _short_reply_prompt(self, event: AstrMessageEvent, req) -> None:
        """每次请求都追加简短回复要求，不用重启就生效。"""
        try:
            req.system_prompt = (req.system_prompt or "") + (
                "\n\n【本次对话强制规则】\n"
                "- 只回一句话，最多 30 个字。\n"
                "- 不分点、不列条目、不解释原理、不反问对方想了解什么。\n"
                "- 句尾不要加任何括号内容（如（笑）、(***)）。\n"
            )
        except Exception:
            pass

    @filter.on_llm_response()
    async def _trim_reply(self, event: AstrMessageEvent, resp) -> None:
        """兜底：模型不听话时，把超长回复截到第一句。"""
        try:
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if not text:
                return
            first = text.split("\n")[0]
            first = re.sub(r"[（(][^）)]{0,12}[）)]", "", first).strip()
            if len(first) > 60:
                cut = re.split(r"[。！？!?]", first, maxsplit=1)
                first = (cut[0] + cut[1][:1]) if len(cut) > 1 else first[:60]
            if first and first != text:
                resp.completion_text = first
        except Exception:
            pass



    # ------------------------------------------------------------------ 命令：恋爱配对
    @filter.command("设置性别")
    async def cmd_set_gender(self, event: AstrMessageEvent, gender: GreedyStr):
        """声明自己的性别：/设置性别 男|女"""
        guard = self._guard_command(event, "设置性别")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_set_gender(event, str(gender)))

    @filter.command("编号列表", alias={"恋爱名单", "配对列表", "cp名单"})
    async def cmd_couple_list(self, event: AstrMessageEvent):
        """查看群内已报性别的成员编号"""
        guard = self._guard_command(event, "编号列表")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_couple_list(event))

    @filter.command("配对", alias={"选对象", "处对象", "cp"})
    async def cmd_pair(self, event: AstrMessageEvent, arg: GreedyStr):
        """发起配对：/配对 编号（查编号 /编号列表）"""
        guard = self._guard_command(event, "配对")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_pair(event, str(arg)))

    @filter.command("同意", alias={"接受配对", "同意配对"})
    async def cmd_pair_accept(self, event: AstrMessageEvent):
        """同意对方发起的配对"""
        guard = self._guard_command(event, "同意")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_pair_accept(event))

    @filter.command("恋爱签到", alias={"情侣签到", "cp签到", "恋爱打卡"})
    async def cmd_couple_checkin(self, event: AstrMessageEvent):
        """恋爱配对每日签到"""
        guard = self._guard_command(event, "恋爱签到")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_couple_checkin(event))

    @filter.command("恋爱状态", alias={"情侣状态", "cp状态"})
    async def cmd_couple_status(self, event: AstrMessageEvent):
        """查看恋爱关系与连签状态"""
        guard = self._guard_command(event, "恋爱状态")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_couple_status(event))

    @filter.command("分手", alias={"解除配对", "拆cp", "cp解除"})
    async def cmd_couple_break(self, event: AstrMessageEvent):
        """解除当前的恋爱配对"""
        guard = self._guard_command(event, "分手")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_couple_break(event))

    # ------------------------------------------------------------------ 命令：友谊签到
    @filter.command("组队", alias={"建队", "友谊组队", "好友组队"})
    async def cmd_friend_create(self, event: AstrMessageEvent, arg: GreedyStr):
        """创建好友团队：/组队 团队名 @成员1 @成员2（团队名可省略，建后可 /改队名）"""
        guard = self._guard_command(event, "组队")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_create(event, str(arg)))

    @filter.command("加入团队", alias={"进队", "加入好友团"})
    async def cmd_friend_join(self, event: AstrMessageEvent, arg: GreedyStr):
        """加入好友团队：/加入团队 团队编号"""
        guard = self._guard_command(event, "加入团队")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_join(event, str(arg)))

    @filter.command("友谊签到", alias={"好友签到", "死党签到", "团签"})
    async def cmd_friend_checkin(self, event: AstrMessageEvent):
        """好友团队每日签到"""
        guard = self._guard_command(event, "友谊签到")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_checkin(event))

    @filter.command("成员序号", alias={"团队状态", "好友团状态", "友谊状态", "团队名单"})
    async def cmd_friend_status(self, event: AstrMessageEvent):
        """查看好友团队与连签状态（含成员序号）"""
        guard = self._guard_command(event, "成员序号")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_status(event))

    @filter.command("解散团队", alias={"散队", "解散好友团"})
    async def cmd_friend_disband(self, event: AstrMessageEvent):
        """解散好友团队（仅队长）"""
        guard = self._guard_command(event, "解散团队")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_disband(event))

    @filter.command("团队列表", alias={"好友团列表"})
    async def cmd_friend_list(self, event: AstrMessageEvent):
        """查看全服好友团队"""
        guard = self._guard_command(event, "团队列表")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_list(event))

    @filter.command("改队名", alias={"设置队名", "团队改名"})
    async def cmd_friend_rename(self, event: AstrMessageEvent, arg: GreedyStr):
        """修改好友团队称呼：/改队名 新名字"""
        guard = self._guard_command(event, "改队名")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_rename(event, str(arg)))

    @filter.command("团踢", alias={"移出好友团", "踢出好友团", "团队移除"})
    async def cmd_friend_kick(self, event: AstrMessageEvent, arg: GreedyStr):
        """队长踢人：/团踢 序号（查序号发 /成员序号）"""
        guard = self._guard_command(event, "团踢")
        if guard:
            yield self._reply(event, guard)
            return
        yield self._reply(event, self._do_friend_kick(event, str(arg)))


    # ------------------------------------------------------------------ 防刷限流
    def _rate_limited(self, event: AstrMessageEvent) -> str:
        """兼容旧调用：统一走 _guard_command，这里不再重复计数。"""
        return ""

    # ------------------------------------------------------------------ 指令频率与处罚
    def _cmd_limit_map(self) -> dict:
        raw = self._cfg("rate_limits", "{}")
        if isinstance(raw, dict):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "{}"))
            except Exception:
                data = {}
        out = {}
        if isinstance(data, dict):
            for key, value in data.items():
                try:
                    out[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        return out

    def _cmd_limit(self, cmd: str) -> int:
        default = self._cfg_int("rate_default", 10, 1, 300)
        limits = self._cmd_limit_map()
        if cmd in limits:
            return max(0, min(300, limits[cmd]))
        if "*" in limits:
            return max(0, min(300, limits["*"]))
        return default

    def _ban_steps(self) -> list[int]:
        raw = str(self._cfg("rate_ban_steps", "0,60,300,1800") or "")
        steps = []
        for part in raw.replace("，", ",").split(","):
            part = part.strip()
            if part.isdigit():
                steps.append(int(part))
        return steps or [0, 60, 300, 1800]

    @staticmethod
    def _fmt_ban(seconds: int) -> str:
        if seconds < 60:
            return f"{seconds} 秒"
        if seconds < 3600:
            return f"{seconds // 60} 分钟"
        return f"{seconds / 3600:.1f} 小时".replace(".0", "")

    def _guard_command(self, event: AstrMessageEvent, cmd: str) -> str:
        """统一守卫：封禁检查 + 每分钟次数限制 + 递进处罚。返回提示文本，空表示放行。"""
        if not self._cfg_bool("rate_enable", True):
            return ""
        try:
            if self._is_admin(event) or self._is_ui_admin(event):
                return ""
        except Exception:
            pass
        uid = self._user_id(event)
        if not uid:
            return ""

        now = time.time()
        bans = getattr(self, "_rate_bans", None)
        if bans is None:
            bans = self._rate_bans = {}
        until = float(bans.get(uid) or 0)
        if until > now:
            left = int(until - now)
            return f"你还在限制中，{self._fmt_ban(left)}后自动解除。"

        window = self._cfg_int("rate_window", 60, 10, 600)
        limit = self._cmd_limit(cmd)
        if limit <= 0:
            return ""

        hits = getattr(self, "_rate_hits", None)
        if hits is None:
            hits = self._rate_hits = {}
        per_user = hits.setdefault(uid, {})
        bucket = [t for t in per_user.get(cmd, []) if now - t < window]
        if len(bucket) < limit:
            bucket.append(now)
            per_user[cmd] = bucket
            return ""

        per_user[cmd] = bucket
        viols = getattr(self, "_rate_violations", None)
        if viols is None:
            viols = self._rate_violations = {}
        recent = [t for t in viols.get(uid, []) if now - t < 1800]
        recent.append(now)
        viols[uid] = recent

        steps = self._ban_steps()
        idx = min(len(recent) - 1, len(steps) - 1)
        ban_seconds = max(0, steps[idx])
        if ban_seconds <= 0:
            return (
                f"「{cmd}」每 {window} 秒最多 {limit} 次，慢一点。"
                f"（第 {len(recent)} 次违规，再犯会临时限制）"
            )
        bans[uid] = now + ban_seconds
        return (
            f"「{cmd}」每 {window} 秒最多 {limit} 次，已超限。"
            f"第 {len(recent)} 次违规，限制 {self._fmt_ban(ban_seconds)}。"
        )

    def _unban(self, uid: str) -> bool:
        bans = getattr(self, "_rate_bans", None) or {}
        viols = getattr(self, "_rate_violations", None) or {}
        had = uid in bans or uid in viols
        bans.pop(uid, None)
        self._rate_bans = bans
        viols.pop(uid, None)
        self._rate_violations = viols
        hits = getattr(self, "_rate_hits", None) or {}
        hits.pop(uid, None)
        self._rate_hits = hits
        return had

    # ------------------------------------------------------------------ 自由消息
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """裸命令（不带 /）走这里。"""
        try:
            await self._remember_event_group(event)
            self._remember_speaker(event)
            text = self._clean_text(event)
            if not text:
                return
            raw_text = str(getattr(event, "message_str", "") or "").strip()
            if raw_text.startswith(("/", "!", "！", "\uFF0F")):
                # 带命令前缀的交给 @filter.command 处理，别在这里重复响应
                return

            # 命令词后没空格（/兑换检查兑换是否有效）：命令过滤器认不出，这里兜底
            glued_ex = GLUED_EXCHANGE_RE.match(text)
            if glued_ex:
                yield self._reply(event, self._do_exchange(event, glued_ex.group(1)))
                return
            glued_kick = GLUED_KICK_RE.match(text)
            if glued_kick:
                yield self._reply(event, self._do_friend_kick(event, glued_kick.group(1)))
                return

            # 配对后没空格（配对4 / /配对4）：命令过滤器认不出，这里兜底
            glued_pair = PAIR_RE.match(text) or PAIR_EN_RE.match(text)
            if glued_pair:
                yield self._reply(event, self._do_pair(event, glued_pair.group(1)))
                return

            if SIGN_RE.match(text):
                yield self._reply(event, self._do_sign(event))
                return
            if POINTS_RE.match(text):
                yield self._reply(event, self._do_points(event))
                return
            if LEDGER_RE.match(text):
                yield self._reply(event, self._do_ledger(event))
                return
            if RANK_RE.match(text):
                yield self._reply(event, self._do_rank(event))
                return
            if SHOP_RE.match(text):
                yield self._reply(event, self._do_shop(event))
                return
            if MAKEUP_RE.match(text):
                yield self._reply(event, self._do_makeup(event))
                return
            if CLOCK_IN_RE.match(text):
                yield self._reply(event, self._do_clock_in(event))
                return
            if CLOCK_OUT_RE.match(text):
                yield self._reply(event, self._do_clock_out(event))
                return
            if CLOCK_STATS_RE.match(text):
                yield self._reply(event, self._do_clock_stats(event))
                return
            if CLOCK_RANK_RE.match(text):
                yield self._reply(event, self._do_clock_rank(event))
                return
            if SET_GENDER_RE.match(text):
                yield self._reply(
                    event, self._do_set_gender(event, SET_GENDER_RE.match(text).group(1))
                )
                return
            if COUPLE_CHECKIN_RE.match(text):
                yield self._reply(event, self._do_couple_checkin(event))
                return
            if COUPLE_STATUS_RE.match(text):
                yield self._reply(event, self._do_couple_status(event))
                return
            if PAIR_RE.match(text):
                yield self._reply(
                    event, self._do_pair(event, PAIR_RE.match(text).group(1))
                )
                return
        except Exception as exc:  # pragma: no cover
            logger.exception(f"[points] 处理消息时出现未捕获异常：{exc}")

    @staticmethod
    def _kb(rows_spec) -> dict | None:
        """把 [(标签, 指令, 样式)] 转成 QQ 键盘；最多 5 行。"""
        if not rows_spec:
            return None
        rows: list[dict] = []
        index = 0
        for row in rows_spec[:5]:
            buttons = []
            for label, command, style in row:
                index += 1
                buttons.append(
                    {
                        "id": str(index),
                        "render_data": {
                            "label": label,
                            "visited_label": label,
                            "style": style,
                        },
                        "action": {
                            "type": 2,
                            "permission": {"type": 2},
                            "data": command,
                            "unsupported_tips": "请升级到最新版 QQ",
                        },
                    }
                )
            rows.append({"buttons": buttons})
        return {"content": {"rows": rows}}

    async def _send_kb(
        self, event: AstrMessageEvent, text: str, rows_spec
    ) -> bool:
        """把文案发成带按钮的 markdown；不支持就返回 False 走纯文本。"""
        if not text or "功能已关闭" in text or "暂未开放" in text:
            return False
        keyboard = self._kb(rows_spec)
        if keyboard is None:
            return False
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        if api is None or not hasattr(api, "post_group_message"):
            return False
        group_id = self._group_id(event)
        if not group_id:
            return False
        try:
            await api.post_group_message(
                group_openid=group_id,
                msg_type=2,
                markdown={"content": text},
                keyboard=keyboard,
                msg_id=getattr(event.message_obj, "message_id", None),
                msg_seq=random.randint(1, 10000),
            )
            event.stop_event()
            return True
        except Exception as exc:
            logger.warning(f"[points] 按钮发送失败，回退纯文本：{exc}")
            return False




    @staticmethod
    def _reply(event: AstrMessageEvent, text: str):
        event.stop_event()
        return event.plain_result(text)

    # ------------------------------------------------------------------ 按钮菜单
    async def _send_center_keyboard(self, event: AstrMessageEvent) -> bool:
        """/积分中心 发分组按钮菜单；失败或无按钮能力时返回 False 回退文字。"""
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        if api is None or not hasattr(api, "post_group_message"):
            return False
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return False

        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        data = self.store.get(scope, user_id) or {}
        today = date.today().isoformat()
        signed = "已签" if data.get("last_sign") == today else "未签"

        # 第一个按钮「我的积分」：直接发 /我的积分 一键查余额+明细
        buttons = [
            {
                "id": "0",
                "render_data": {"label": "我的积分", "visited_label": "我的积分", "style": 1},
                "action": {
                    "type": 2,
                    "permission": {"type": 2},
                    "data": "/我的积分",
                    "unsupported_tips": "请升级到最新版 QQ",
                },
            }
        ]
        # 后面是分组按钮：点「恋爱」「友谊」等发 /帮助 分组 二级展开
        for index, (gname, _cmds) in enumerate(CENTER_GROUPS, 1):
            buttons.append(
                {
                    "id": str(index),
                    "render_data": {"label": gname, "visited_label": gname, "style": 1},
                    "action": {
                        "type": 2,
                        "permission": {"type": 2},
                        "data": f"/帮助 积分中心 {gname}",
                        "unsupported_tips": "请升级到最新版 QQ",
                    },
                }
            )
        per_row = 3
        rows = [{"buttons": buttons[i : i + per_row]} for i in range(0, len(buttons), per_row)]
        keyboard = {"content": {"rows": rows}}

        content = (
            f"积分中心 · {name}：{data.get('points', 0)} 分 · 今日签到 {signed}\n"
            "日常积分每天合计最多 50 分；恋爱/友谊满勤大奖不受限。\n"
            "点「我的积分」直接查余额和明细，点分组看命令："
        )
        try:
            await api.post_group_message(
                group_openid=group_id,
                msg_type=2,
                markdown={"content": content},
                keyboard=keyboard,
                msg_id=getattr(event.message_obj, "message_id", None),
                msg_seq=random.randint(1, 10000),
            )
            logger.info("[points] /积分中心 分组按钮已发送")
            return True
        except Exception as exc:
            logger.warning(f"[points] /积分中心 按钮发送失败，回退文字：{exc}")
            return False

    # ------------------------------------------------------------------ 账户
    def _do_sign(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("sign_enable", True):
            return "签到关啦，等管理员打开再来呀 (´-ω-`)"

        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        base = self._cfg_int("sign_base", 10)
        bonus = self._cfg_int("sign_streak_bonus", 2)
        cap = self._cfg_int("sign_bonus_cap", 20)
        rand_max = self._cfg_int("sign_random_max", 5)

        result = self.store.sign(
            scope,
            user_id,
            name,
            date.today(),
            base=base,
            bonus=bonus,
            cap=cap,
            rand_max=rand_max,
        )

        if not result["ok"]:
            return (
                f"{name} 今天已经签过啦，明天再来嘛～\n"
                f"当前积分 {result['points']}，连签 {result['streak']} 天。"
            )

        lines = []
        detail = ""
        if result["gained"] > 0:
            raw = result["base"] + result["streak_points"] + result["lucky"]
            detail = (
                f"基础 {result['base']} + 连签 {result['streak_points']}"
                f" + 随机 {result['lucky']}"
            )
            if raw > result["gained"]:
                detail += f"，单次上限 {result['gained']}"

        reply = sign_core.render_reply(
            self._cfg_list("sign_replies"),
            {
                "name": name,
                "gained": result["gained"],
                "streak": result["streak"],
                "total_days": result["total_days"],
                "points": result["points"],
                "base": result["base"],
                "streak_points": result["streak_points"],
                "lucky": result["lucky"],
                "detail": detail,
            },
        )
        lines.append(reply)
        if result["gained"] > 0:
            # 模板里已经用了 {detail} 就不再重复一遍明细
            if detail and detail not in reply:
                lines.append(f"本次 +{result['gained']} 积分（{detail}）")
        else:
            cap = self._cfg_int("daily_points_cap", 50)
            lines.append(f"今天日常积分拿满 {cap} 啦，签到不加分（连签照算）～")
        lines.append(
            f"连签 {result['streak']} 天 · 累计 {result['total_days']} 天"
            f" · 总积分 {result['points']}"
        )
        if praise := STREAK_PRAISE.get(result["streak"]):
            lines.append(f"🎉 {praise}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ 身份码
    def _do_identity(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份信息。"

        lines = [
            "你的身份码",
            f"昵称：{name or '未知'}",
            f"身份码：{user_id}",
            f"短码：{identity.short(user_id)}",
        ]
        # 恋爱配对用的群内编号（如果设置过）
        code = self._my_code(scope, user_id)
        if code is not None:
            lines.append(f"群内编号：{code}（恋爱配对用）")
        lines += [
            "",
            "这个身份码在所有插件里都代表你，不会变。",
            "管理员可以用它在后台给你加分/扣分、把你移出团队。",
        ]
        return "\n".join(lines)

    def _my_code(self, scope: str, user_id: str) -> int | None:
        """取某人的全服编号（genders.code，编号已全服通用）。"""
        try:
            return self.couple.get_code(scope, user_id)
        except Exception:
            return None

    # ------------------------------------------------------------------ 积分申请
    @staticmethod
    def _parse_delta(text: str) -> tuple[int, str]:
        """从「+50 理由」里解析出数字和理由。"""
        raw = (text or "").strip()
        if not raw:
            return 0, ""
        match = re.match(r"^([+\-＋－]?\s*\d+)\s*(.*)$", raw)
        if not match:
            return 0, raw
        num = match.group(1).replace("＋", "+").replace("－", "-").replace(" ", "")
        try:
            delta = int(num)
        except ValueError:
            return 0, raw
        return delta, match.group(2).strip()

    def _do_point_request(self, event: AstrMessageEvent, arg: str) -> str:
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份。"
        # 先记一笔群成员足迹：哪怕他没有积分账户，后台也能按编码找到他
        group_id = self._group_id(event)
        if group_id and hasattr(self.store, "remember_group_member"):
            self.store.remember_group_member(group_id, user_id, name)
        if self._is_ui_admin(event):
            return "你是 UI 管理员，直接在后台改分就行，不需要申请。"
        if not self._is_qq_admin(event):
            return (
                "只有 QQ 管理员可以申请分数调整。\n"
                f"你的编码：{identity.short(user_id)}"
                "（发给管理员，可在后台「积分调整」里找到你）"
            )

        # @ 不到人时（QQ 官方常只下发 @机器人），允许用身份码/短码指定对象
        target_id, target_name = self._target_member(event)
        if target_id == user_id:
            target_id, target_name = "", ""
        body = str(arg or "").strip()
        if not target_id and body:
            # 先按 @昵称 找（QQ 有时会保留 @文本），再按身份码/短码找
            mention = re.search(r"@(\S+)", body)
            if mention:
                maybe_id, maybe_name = self._resolve_by_name(mention.group(1))
                if maybe_id and maybe_id != user_id:
                    target_id, target_name = maybe_id, maybe_name
                    body = body.replace(mention.group(0), " ", 1)
            if not target_id:
                first = body.split()[0]
                maybe_id, maybe_name = self._resolve_identity(first)
                if maybe_id and maybe_id != user_id:
                    target_id, target_name = maybe_id, maybe_name
                    body = body[len(first):].strip()

        if target_id:
            body = re.sub(r"@\S+", "", body).strip()
        if target_id and not body:
            short = identity.short(target_id)
            self._request_rows = [
                [
                    ("+50", f"/申请积分 {short} +50 ", 1),
                    ("+100", f"/申请积分 {short} +100 ", 1),
                    ("+10", f"/申请积分 {short} +10 ", 1),
                ],
                [
                    ("-50", f"/申请积分 {short} -50 ", 1),
                    ("-10", f"/申请积分 {short} -10 ", 1),
                    ("返回", "/申请积分", 0),
                ],
            ]
            return f"给「{target_name}」加多少分？点下面按钮，或发 /申请积分 {short} +50 理由"

        delta, reason = self._parse_delta(body)
        if not delta:
            return (
                "用法：/申请积分 +50 给群活动发奖\n"
                "给群友加分：/申请积分 @某人 +50 理由\n"
                "如果 @ 不到（QQ 官方常只下发 @机器人），改用身份码：\n"
                "/申请积分 5B2BB1F3 +50 理由\n"
                "不知道对方编码就发 /成员码 昵称 查。\n"
                "（正数加分，负数扣分）"
            )
        if abs(delta) > 100000:
            return "一次申请不要超过 10 万分。"
        reason = re.sub(r"@\S+", "", reason or "").strip()[:80]
        if target_id and not target_name:
            target_name = identity.short(target_id)

        pending = self.store.pending_request(user_id)
        if pending:
            return (
                f"你已经有一条待审批的申请（#{pending['id']} {pending['delta']:+d} 分），"
                "等 UI 管理员处理完再提交。"
            )

        try:
            rid = self.store.create_request(
                user_id,
                name,
                delta,
                reason,
                target_id=target_id,
                target_name=target_name,
            )
        except TypeError:
            # 兼容热重载：旧模块的 create_request 还不接受 target 参数
            cur = self.store._db.execute(
                "INSERT INTO point_requests "
                "(user_id, name, target_id, target_name, delta, reason, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    user_id,
                    name,
                    target_id,
                    target_name,
                    int(delta),
                    reason or "",
                    time.strftime("%Y-%m-%dT%H:%M:%S"),
                ),
            )
            self.store._db.commit()
            rid = int(cur.lastrowid)
        who = f"（对象：{target_name}）" if target_id else "（对象：你自己）"
        logger.info(
            f"[points] {name}({user_id[:8]}) 提交积分申请 #{rid} {delta:+d}"
            + (f" -> {target_id[:8]}" if target_id else "")
        )
        tip = ""
        if not target_id and "@" in str(arg or ""):
            tip = "\n没识别到被 @ 的群友，这次算你自己；要给别人加分请用 /申请积分 身份码 +50 理由。"
        return (
            f"已提交积分申请 #{rid}：{delta:+d} 分{who}\n"
            f"理由：{reason or '（未填）'}\n"
            f"等 UI 管理员在后台审批，通过后自动入账。{tip}"
        )

    def _do_help_others(self, event: AstrMessageEvent) -> str:
        """列出本群最近活跃的群友，点一下进入下一步选分数。"""
        group_id = self._group_id(event)
        user_id = self._user_id(event)
        if not group_id:
            return "这个命令要在群里用。"
        if not (self._is_ui_admin(event) or self._is_qq_admin(event)):
            return "只有群管理员能给别人加分。"

        try:
            rows = self.store._db.execute(
                "SELECT user_id, name FROM group_seen "
                "WHERE group_id = ? AND user_id != ? "
                "ORDER BY last_seen DESC LIMIT 12",
                (group_id, user_id),
            ).fetchall()
        except Exception:
            rows = []
        if not rows:
            return "本群还没有记录到其他成员，等他们说句话再来。"

        buttons = []
        for row in rows:
            uid = str(row["user_id"])
            name = str(row["name"] or "")
            label = (name or identity.short(uid))[:8]
            buttons.append((label, f"/申请积分 {identity.short(uid)} ", 1))
        self._request_rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        self._request_rows.append([("返回", "/申请积分", 0)])
        return "选一个人，下一步再选加多少分："

    def _do_member_codes(self, event: AstrMessageEvent, arg: str) -> str:
        """本群成员身份码，QQ 管理员拿来指定加分对象。"""
        group_id = self._group_id(event)
        if not group_id:
            return "这个命令要在群里用。"
        if not (self._is_ui_admin(event) or self._is_qq_admin(event)):
            return "只有群管理员能查成员编码。"

        keyword = str(arg or "").strip().lower()
        try:
            rows = self.store._db.execute(
                "SELECT user_id, name FROM group_seen WHERE group_id = ? "
                "ORDER BY last_seen DESC",
                (group_id,),
            ).fetchall()
        except Exception:
            rows = []
        items = [(str(r["user_id"]), str(r["name"] or "")) for r in rows]
        if keyword:
            items = [
                item
                for item in items
                if keyword in item[1].lower() or keyword in item[0].lower()
            ]
        if not items:
            hint = f"「{keyword}」" if keyword else ""
            return f"本群没有{hint}匹配的成员。让他先在群里说句话，或用 /我的申请 查看自己的编码。"

        lines = [f"本群成员编码（{len(items)} 人）"]
        for uid, name in items[:15]:
            lines.append(f"{name or '未命名'}  {identity.short(uid)}")
        if len(items) > 15:
            lines.append(f"……还有 {len(items) - 15} 人，用 /成员码 关键字 缩小范围")
        lines.append("给别人加分：/申请积分 短码 +50 理由")
        return "\n".join(lines)

    def _do_my_requests(self, event: AstrMessageEvent) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        rows = self.store._db.execute(
            "SELECT id, delta, reason, status, created_at, target_id, target_name "
            "FROM point_requests WHERE user_id = ? ORDER BY id DESC LIMIT 5",
            (user_id,),
        ).fetchall()
        if not rows:
            return "你还没提交过积分申请。"
        label = {"pending": "待审批", "approved": "已通过", "rejected": "已驳回"}
        lines = ["你的积分申请（最近 5 条）", ""]
        for r in rows:
            lines.append(
                f"#{r['id']} {int(r['delta']):+d} 分 · "
                f"{label.get(str(r['status']), r['status'])} · {str(r['created_at'])[:10]}"
            )
            if r["target_id"]:
                lines.append(
                    "   对象：" + str(r["target_name"] or identity.short(str(r["target_id"])))
                )
            if r["reason"]:
                lines.append(f"   理由：{r['reason']}")
        return "\n".join(lines)

    def _resolve_by_name(self, name: str) -> tuple[str, str]:
        """按群昵称找人：先精确，再去掉符号后比一次。"""
        want = str(name or "").strip().lstrip("@")
        if not want:
            return "", ""
        db = self.store._db
        for table in ("members", "group_seen"):
            try:
                rows = db.execute(
                    f"SELECT user_id, name FROM {table} WHERE name = ? LIMIT 2", (want,)
                ).fetchall()
            except Exception:
                continue
            if len(rows) == 1:
                return str(rows[0]["user_id"]), str(rows[0]["name"] or "")
            if len(rows) > 1:
                return "", ""
        # 昵称里常带零宽字符/特殊符号，去掉后再比
        compact = re.sub(r"[\s\u200b-\u200f\u2028\u2029\ufeff]", "", want)
        for table in ("members", "group_seen"):
            try:
                rows = db.execute(
                    f"SELECT user_id, name FROM {table} LIMIT 500"
                ).fetchall()
            except Exception:
                continue
            hits = [
                row
                for row in rows
                if re.sub(r"[\s\u200b-\u200f\u2028\u2029\ufeff]", "", str(row["name"] or ""))
                == compact
            ]
            if len(hits) == 1:
                return str(hits[0]["user_id"]), str(hits[0]["name"] or "")
            if len(hits) > 1:
                return "", ""

        # 群名片常比记录的名字多前缀（「秋家-绝代~洛er」vs「绝代~洛er」）
        fuzzy: dict[str, str] = {}
        for table in ("members", "group_seen"):
            try:
                rows = db.execute(f"SELECT user_id, name FROM {table} LIMIT 500").fetchall()
            except Exception:
                continue
            for row in rows:
                saved = str(row["name"] or "").strip()
                if len(saved) < 2:
                    continue
                if saved in want or want in saved:
                    fuzzy[str(row["user_id"])] = saved
        if len(fuzzy) == 1:
            uid = next(iter(fuzzy))
            return uid, fuzzy[uid]
        return "", ""

    def _resolve_identity(self, token: str) -> tuple[str, str]:
        """按完整身份码或短码找用户，返回 (user_id, name)。"""
        want = identity.normalize(token)
        if not want:
            return "", ""
        db = self.store._db
        row = db.execute(
            "SELECT user_id, name FROM members WHERE scope = 'global' AND UPPER(user_id) = ?",
            (want,),
        ).fetchone()
        if row:
            return str(row["user_id"]), str(row["name"] or "")
        # 前缀匹配（短码）
        rows = db.execute(
            "SELECT user_id, name FROM members WHERE scope = 'global' "
            "AND UPPER(user_id) LIKE ? LIMIT 2",
            (want + "%",),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["user_id"]), str(rows[0]["name"] or "")
        if len(rows) > 1:
            return "", ""  # 短码撞车，要求给完整码

        # 还没建积分账户、但群里说过话的人
        row = db.execute(
            "SELECT user_id, name FROM group_seen WHERE UPPER(user_id) = ? LIMIT 1",
            (want,),
        ).fetchone()
        if row:
            return str(row["user_id"]), str(row["name"] or "")
        rows = db.execute(
            "SELECT user_id, name FROM group_seen WHERE UPPER(user_id) LIKE ? LIMIT 2",
            (want + "%",),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["user_id"]), str(rows[0]["name"] or "")
        return "", ""

    def _do_points(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        data = self.store.get(scope, user_id)
        clock_line = ""
        if self._cfg_bool("clock_enable", True):
            week_start, week_end = clock_core.week_bounds()
            sessions = self.clock.sessions_between(
                scope, user_id, week_start, week_end
            )
            seconds = sum(item.seconds for item in sessions)
            if seconds:
                clock_line = f"\n本周工时 {clock_core.format_duration(seconds)}"

        if data is None:
            balance = self.store.balance(scope, user_id)
            return (
                f"{name} 的积分卡\n"
                f"积分 {balance} · 还没有签到记录\n"
                f"发「/签到」开始攒分，或「/上班」记工时。" + clock_line
            )

        lines = [
            f"{name} 的积分卡",
            f"积分 {data['points']} · 连签 {data['streak']} 天"
            f" · 累计签到 {data['total_days']} 天",
            f"上次签到 {data['last_sign'] or '从未'}"
            f"（今天 {'已签' if data['last_sign'] == date.today().isoformat() else '未签'}）",
        ]
        if clock_line:
            lines.append(clock_line.strip())

        # 附带最近 3 条积分明细
        source_label = {
            "signin": "签到",
            "makeup": "补签",
            "guess": "猜谜",
            "story": "故事接龙",
            "clock": "打卡",
            "exchange": "兑换",
            "admin": "管理员调整",
            "恋爱签到": "恋爱签到",
            "友谊签到": "友谊签到",
        }
        rows = self.store.ledger(scope, user_id, 3)
        if rows:
            lines.append("")
            lines.append("最近明细：")
            for row in rows:
                sign = "+" if row["delta"] > 0 else ""
                source = source_label.get(row["source"], row["source"])
                lines.append(f"  {row['created_at'][5:16]}  {sign}{row['delta']}  {source}")
        lines.append("完整流水：/积分明细")
        return "\n".join(lines)

    def _do_ledger(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        rows = self.store.ledger(scope, user_id, 10)
        if not rows:
            return "还没积分记录呢，先发 /签到 试试～"

        source_label = {
            "signin": "签到",
            "makeup": "补签",
            "guess": "猜谜",
            "story": "故事接龙",
            "clock": "打卡",
            "exchange": "兑换",
            "admin": "管理员调整",
        }
        lines = [f"积分明细（余额 {self.store.balance(scope, user_id)}）"]
        for row in rows:
            sign = "+" if row["delta"] > 0 else ""
            source = source_label.get(row["source"], row["source"])
            note = f" · {row['note']}" if row.get("note") else ""
            lines.append(f"{row['created_at'][5:16]}  {sign}{row['delta']}  {source}{note}")
        return "\n".join(lines)

    def _do_rank(self, event: AstrMessageEvent) -> str:
        size = self._cfg_int("rank_size", 10, minimum=1, maximum=30)
        excl = set(self._ui_admin_member_ids())
        gid = self._group_id(event)
        isolated = self._isolated_groups()
        title = "全服积分榜"
        if gid and gid in isolated:
            rows = self.store.group_rank(gid, size, exclude=excl)
            title = "本群积分榜（独立统计）"
        else:
            fam = None
            try:
                for item in self._group_options()["families"]:
                    if any(g["group_id"] == gid for g in item["groups"]):
                        fam = item
                        break
            except Exception:
                fam = None
            if fam:
                rows = self.store.family_rank(
                    [g["group_id"] for g in fam["groups"]], size, exclude=excl
                )
                title = f"{fam['family']} 家族榜"
            else:
                rows = self.store.top_all(size, exclude=excl | self._isolated_member_ids())
        if not rows:
            return "这个榜还没人攒积分诶～发个「/签到」抢第一呀 (๑•̀ㅂ•́)و✧"

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        is_group = bool(title != "全服积分榜")
        lines = [title]
        rank = 0
        last_points = None
        for index, row in enumerate(rows, start=1):
            points = int(row.get("points") or 0)
            if points != last_points:
                rank = index
                last_points = points
            prefix = medals.get(rank, f"{rank}.")
            line = f"{prefix} {row['name'] or row['user_id'][:8]} — {points}"
            if is_group:
                line += f"（获得 {int(row.get('earned') or 0)} · 消耗 {int(row.get('spent') or 0)}）"
            else:
                line += f"（连签 {row['streak']}）"
            lines.append(line)
        return "\n".join(lines)

    def _do_center(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        data = self.store.get(scope, user_id) or {}
        today = date.today().isoformat()
        signed = "已签" if data.get("last_sign") == today else "未签"

        items = self._sale_catalog()
        lines = [
            "积分中心",
            "",
            f"{name}：{data.get('points', 0)} 分 · 连签 {data.get('streak', 0)} 天"
            f" · 今日签到 {signed}",
            "",
            "攒分",
            "· 签到 —— 每天一次，连签加成",
            "· 上班 / 下班 —— 打卡工时，下班按工时加分（每小时 2 分）",
            "· 恋爱配对 —— 找对象处 CP，连签 30 天满勤各得 520 分",
            "· 友谊签到 —— 2 人或多人组队，连签 30 天每人 100+N×100 分",
            "",
            "日常积分（签到/打卡）每天合计最多 50 分；",
            "恋爱、友谊的满勤大奖不受此限制。",
            "",
            "花分",
            f"· 兑换商店 —— 当前 {len(items)} 件商品",
            "· 补签 —— 补齐断签，按天补发签到积分（有卡优先用卡，没卡才扣积分）",
            "· 补签卡 —— 查看自己的补签卡余额",
            "· 断签记录 —— 看三种签到分别断了哪几天、要几张卡",
            "· 补签卡（兑换商店内）：/购买补签卡",
            "· 背包 —— 看自己有哪些虚拟物品",
            "· 回收 —— 把物品卖回系统换积分",
            "· 恋爱补签 / 友谊补签 —— 用对应的卡补齐断签（恢复连签，不计每日分）",
            "",
            "查询：我的积分 / 身份码 / 积分明细 / 积分排行",
            "恋爱：设置性别 / 配对 / 同意 / 恋爱签到 / 恋爱状态 / 分手",
            "友谊：组队 / 加入团队 / 友谊签到 / 成员序号 / 团队列表 / 解散团队 / 团踢",
        ]
        return "\n".join(lines)

    def _do_makeup(self, event: AstrMessageEvent) -> str:
        cost = self._cfg_int("makeup_cost", 30)
        base = self._cfg_int("sign_base", 10)
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份。"

        row = self.store.get(scope, user_id)
        if row is None or not row["last_sign"]:
            return "你还没签到过，没有可以补的记录。"

        gaps = self.store.sign_gaps(user_id, date.today())
        if not gaps:
            if str(row["last_sign"])[:10] == date.today().isoformat():
                return "今天已经签到了，没有断签。"
            return "没有断签，不需要补签。"

        need = len(gaps)
        span = _format_gaps(gaps)
        cards = self.store.get_card_count(user_id, "sign")

        if cards >= need:
            consumed = 0
            for _ in range(need):
                if not self.store.consume_card(user_id, "sign"):
                    self.store.add_cards(user_id, "sign", consumed)
                    return "补签卡扣减失败，请重试。"
                consumed += 1

            result = self.store.makeup_days(
                scope, user_id, name, gaps, 0, note="补签（补签卡）",
                reward_per_day=base,
            )
            if not result["ok"]:
                self.store.add_cards(user_id, "sign", need)
                return "补签失败，补签卡已退回。"

            left = self.store.get_card_count(user_id, "sign")
            lines = [
                f"补签成功：断了 {need} 天（{span}）。",
                f"用掉 {need} 张签到补签卡，还剩 {left} 张。",
            ]
            if result.get("gained"):
                lines.append(
                    f"补发 {need} 天签到积分 +{result['gained']}（每天 {base} 分）。"
                )
            lines.append(f"连签 {result['streak']} 天，今天记得再发一次 /签到。")
            return chr(10).join(lines)

        # 只断 1 天且没卡时，保留旧的「花积分补签」方式
        if cards == 0 and need == 1 and cost > 0:
            result = self.store.makeup_days(
                scope, user_id, name, gaps, cost, note="补签", reward_per_day=base
            )
            if not result["ok"]:
                return f"补签需要 {cost} 积分，你现在只有 {result.get('points', 0)} 分。"
            gained = int(result.get("gained") or 0)
            net = int(result.get("delta") or -cost)
            lines = [f"补签成功：补上 {gaps[0]}。"]
            if gained > 0:
                lines.append(
                    f"补发当天签到积分 +{gained}，扣除补签费 {cost}，净 {net:+d} 分。"
                )
            else:
                lines.append(f"扣除 {cost} 积分。")
            lines += [
                f"当前 {result['points']} 分，连签 {result['streak']} 天。",
                "今天还没签，记得再发一次 /签到。",
            ]
            return chr(10).join(lines)

        return chr(10).join([
            f"你断了 {need} 天（{span}），需要 {need} 张签到补签卡，现在只有 {cards} 张。",
            "发 /断签记录 可以看具体断了哪几天；卡不够可以找 UI 管理员发放。",
        ])

    def _do_my_cards(self, event: AstrMessageEvent) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        c = self.store.get_cards(user_id)
        return "\n".join(
            [
                "🎟 你的补签卡",
                f"签到补签卡：{c['sign']} 张",
                f"恋爱补签卡：{c['couple']} 张",
                f"友谊补签卡：{c['friend']} 张",
                "",
                "用法（都会一次补齐所有缺口，断 N 天扣 N 张卡）：",
                "/补签 —— 补齐日常签到并补发每日积分（有卡优先用卡，没卡扣积分）",
                "/恋爱补签 —— 补齐你和对象的断签",
                "/友谊补签 —— 补齐你所在团队的断签",
                "",
                "补签卡：后台「补签卡」页发放，或在「兑换商店」上架后用 /购买补签卡 买。",
            ]
        )

    def _parse_recycle(self, text: str) -> tuple[str, int]:
        """解析「物品名 2」；物品名本身可能带空格，只从末尾取数字。"""
        raw = (text or "").strip()
        if not raw:
            return "", 1
        parts = raw.rsplit(" ", 1)
        if len(parts) == 2 and parts[1].isdigit():
            return parts[0].strip(), max(1, int(parts[1]))
        return raw, 1

    def _find_recyclable(self, keyword: str) -> dict | None:
        """按名称找回收目录里的物品；补签卡走 card_shop.json。"""
        kw = (keyword or "").strip()
        if not kw:
            return None
        catalog = self._recycle_catalog()
        for e in catalog:
            if e["item"] == kw:
                return {
                    "kind": "goods",
                    "name": e["item"],
                    "sell_price": int(e["price"]) if e["enabled"] else 0,
                }
        card_kind = CARD_ALIASES.get(kw.lower(), "")
        if not card_kind:
            for k, label in self.store.CARD_KINDS.items():
                if kw in label or label in kw:
                    card_kind = k
                    break
        if card_kind:
            enabled = self._card_recycle_flags().get(card_kind, True)
            return {
                "kind": "card",
                "card_kind": card_kind,
                "name": self.store.CARD_KINDS[card_kind],
                "sell_price": int(self._card_sell_prices().get(card_kind, 0)) if enabled else 0,
            }
        for e in catalog:
            if kw in e["item"]:
                return {
                    "kind": "goods",
                    "name": e["item"],
                    "sell_price": int(e["price"]) if e["enabled"] else 0,
                }
        # 兑换商店有、但没进回收目录：明确告诉玩家“暂不回收”，而不是“没找到”
        for e in self._sale_catalog():
            if e["item"] == kw:
                return {"kind": "goods", "name": e["item"], "sell_price": 0}
        return None

    def _do_bag(self, event: AstrMessageEvent) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        items = self.store.get_items(user_id)
        cards = self.store.get_cards(user_id)
        sell_goods = {
            e["item"]: (int(e["price"]) if e["enabled"] else 0)
            for e in self._recycle_catalog()
        }
        sell_cards = self._card_sell_prices()
        recycle_cards = self._card_recycle_flags()

        out = ["🎒 我的虚拟物品", ""]
        has_item = False
        for name in sorted(items):
            count = int(items[name])
            price = int(sell_goods.get(name, 0))
            tag = f"回收 {price} 分/个" if price > 0 else "不可回收"
            out.append(f"· {name} x{count}（{tag}）")
            has_item = True
        for kind, label in self.store.CARD_KINDS.items():
            count = int(cards.get(kind, 0))
            if count <= 0:
                continue
            price = int(sell_cards.get(kind, 0)) if recycle_cards.get(kind, True) else 0
            tag = f"回收 {price} 分/张" if price > 0 else "不可回收"
            out.append(f"· {label} x{count}（{tag}）")
            has_item = True

        if not has_item:
            out.append("背包是空的。去 /兑换 或 /购买补签卡 看看。")
        else:
            out.append("")
            out.append("回收：/回收 物品名 [数量]")
        return chr(10).join(out)

    def _do_recycle_help(self, event: AstrMessageEvent) -> str:
        """不带参数时列出背包里真正能回收的东西，比只给用法更好懂。"""
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        items = self.store.get_items(user_id)
        cards = self.store.get_cards(user_id)
        sell_goods = {
            e["item"]: (int(e["price"]) if e["enabled"] else 0)
            for e in self._recycle_catalog()
        }
        sell_cards = self._card_sell_prices()
        recycle_cards = self._card_recycle_flags()

        lines: list[str] = []
        for name in sorted(items):
            price = int(sell_goods.get(name, 0))
            if price > 0:
                lines.append(f"· {name} x{int(items[name])} —— {price} 分/个")
        for kind, label in self.store.CARD_KINDS.items():
            count = int(cards.get(kind, 0))
            price = int(sell_cards.get(kind, 0)) if recycle_cards.get(kind, True) else 0
            if count > 0 and price > 0:
                lines.append(f"· {label} x{count} —— {price} 分/张")
        if not lines:
            return "背包里没有可以回收的物品。发 /背包 看看有什么。"
        return "\n".join(["可以回收的物品："] + lines + ["", "用法：/回收 物品名 [数量]"])

    def _do_recycle_list(self, event: AstrMessageEvent) -> str:
        """回收商店价目表：只列开启回收且价格 > 0 的。"""
        lines = ["♻️ 回收商店（把物品卖回系统）", ""]
        count = 0
        for e in self._recycle_catalog():
            if not e["enabled"] or int(e["price"]) <= 0:
                continue
            lines.append(f"· {e['item']} —— {int(e['price'])} 分/个")
            count += 1
        sell_cards = self._card_sell_prices()
        flag_cards = self._card_recycle_flags()
        for kind, label in self.store.CARD_KINDS.items():
            price = int(sell_cards.get(kind, 0))
            if flag_cards.get(kind, True) and price > 0:
                lines.append(f"· {label} —— {price} 分/张")
                count += 1
        if count == 0:
            lines.append("暂时没有开启回收的物品。")
        lines.append("")
        lines.append("用法：/回收 物品名 [数量]　·　背包：/背包")
        return "\n".join(lines)

    def _do_recycle(self, event: AstrMessageEvent, arg: str) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        keyword, count = self._parse_recycle(arg)
        if not keyword:
            return self._do_recycle_help(event)

        target = self._find_recyclable(keyword)
        if target is None:
            return f"没找到「{keyword}」。发 /背包 看有什么可以回收。"
        price = int(target["sell_price"])
        if price <= 0:
            return f"「{target['name']}」暂不回收。"

        scope = self._scope(event)
        if target["kind"] == "card":
            result = self.store.recycle_cards(
                scope, user_id, target["card_kind"], count, price
            )
        else:
            result = self.store.recycle(
                scope, user_id, self._sender_name(event), target["name"], count, price
            )

        if not result.get("ok"):
            if result.get("reason") == "not_enough":
                return f"你只有 {result.get('have', 0)} 个「{target['name']}」，不够 {count} 个。"
            return "回收失败，请稍后再试。"

        logger.info(
            f"[points] 回收 {target['name']} x{count} -> +{result['earned']} 分（{user_id[:8]}）"
        )
        return chr(10).join([
            f"回收成功：{count} 个「{target['name']}」换成 {result['earned']} 积分。",
            f"剩余积分 {result['points']}，背包还剩 {result['left']} 个。",
        ])

    def _parse_card_purchase(self, text: str) -> tuple[str, int]:
        """解析「签到 2」/「2 签到」/「cp 1」这类购买参数。"""
        raw = (text or "").strip()
        if not raw:
            return "", 0
        parts = (
            raw.replace("：", " ")
            .replace("，", " ")
            .replace(",", " ")
            .split()
        )
        if not parts:
            return "", 0
        kind = CARD_ALIASES.get(parts[0].lower(), "")
        if kind:
            if len(parts) >= 2:
                try:
                    return kind, int(parts[1])
                except ValueError:
                    return kind, 0
            return kind, 1
        if len(parts) >= 2 and parts[1].lower() in CARD_ALIASES:
            try:
                return CARD_ALIASES[parts[1].lower()], int(parts[0])
            except ValueError:
                return CARD_ALIASES[parts[1].lower()], 0
        return "", 0

    def _do_card_shop(self, event: AstrMessageEvent) -> str:
        prices = self._card_prices()
        user_id = self._user_id(event)
        balance = self.store.balance(self._scope(event), user_id) if user_id else 0
        labels = self.store.CARD_KINDS
        out = ["🎟 兑换商店 · 补签卡（固定商品）", ""]
        any_on = False
        for kind in ("sign", "couple", "friend"):
            price = int(prices.get(kind, 0))
            if price > 0:
                any_on = True
                out.append(f"· {labels[kind]}：{price} 分 / 张")
            else:
                out.append(f"· {labels[kind]}：暂未开卖（售价 0）")
        out.append("")
        if not any_on:
            out.append("补签卡还没定价：在网页「兑换商店」最下面的补签卡区填价格并保存，就会开卖。")
            return chr(10).join(out)
        out.append(f"你的积分：{balance}")
        out.append("购买：/购买补签卡 签到 2")
        out.append("（类型也可以写 恋爱 / 友谊 或 sign / couple / friend）")
        return chr(10).join(out)


    def _do_break_report(self, event: AstrMessageEvent) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        today = date.today()
        cards = self.store.get_cards(user_id)
        out = ["📅 你的断签记录（截至昨天）", ""]

        row = self.store.get(self._scope(event), user_id)
        sign_gaps = self.store.sign_gaps(user_id, today)
        if row is None or not row["last_sign"]:
            out.append("日常签到：还没签到过")
        elif sign_gaps:
            span = _format_gaps(sign_gaps)
            out.append(f"日常签到：断 {len(sign_gaps)} 天（{span}），需要 {len(sign_gaps)} 张签到补签卡")
        else:
            out.append("日常签到：没有断签")

        info = self.couple.my_gaps(user_id, today)
        if not info.get("ok"):
            out.append("恋爱签到：还没有对象")
        else:
            mine = info["my_gaps"]
            partner = info["partner_name"] or "TA"
            if mine:
                span = _format_gaps(mine)
                out.append(f"恋爱签到：你断了 {len(mine)} 天（{span}），需要 {len(mine)} 张恋爱补签卡")
            else:
                out.append("恋爱签到：你没有断签")
            if info["partner_gaps"]:
                pg = info["partner_gaps"]
                span = _format_gaps(pg)
                out.append(f"　{partner} 缺 {len(pg)} 天（{span}），得 TA 自己补")

        finfo = self.friend.my_gaps(user_id, today)
        if not finfo.get("ok"):
            out.append("友谊签到：还没加入团队")
        else:
            mine = finfo["my_gaps"]
            if mine:
                span = _format_gaps(mine)
                out.append(f"友谊签到：你断了 {len(mine)} 天（{span}），需要 {len(mine)} 张友谊补签卡")
            else:
                out.append("友谊签到：你没有断签")
            for name, g in (finfo.get("others") or {}).items():
                span = _format_gaps(g)
                out.append(f"　{name} 缺 {len(g)} 天（{span}）")

        out.append("")
        out.append(
            f"你的补签卡：签到 {cards['sign']} 张 / 恋爱 {cards['couple']} 张 / 友谊 {cards['friend']} 张"
        )
        out.append("补签会一次补齐所有缺口：断 N 天就扣 N 张卡")
        out.append("补签命令：日常 /补签　恋爱 /恋爱补签　友谊 /友谊补签")
        return chr(10).join(out)

    def _do_couple_makeup(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("couple_enable", True):
            return "恋爱配对功能已关闭。"
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"

        info = self.couple.my_gaps(user_id, date.today())
        if not info.get("ok"):
            if info.get("reason") == "not_coupled":
                return "你还没对象，先 /配对 @对方。"
            return "补签失败。"

        partner = info["partner_name"] or "TA"
        gaps = info["my_gaps"]
        if not gaps:
            if info["partner_gaps"]:
                return f"你没有断签。不过 {partner} 还缺 {len(info['partner_gaps'])} 天，得 TA 自己用卡补。"
            return "你们的签到没有断，不需要补签。"

        need = len(gaps)
        span = _format_gaps(gaps)
        cards = self.store.get_card_count(user_id, "couple")
        if cards < need:
            return chr(10).join([
                f"你断了 {need} 天（{span}），需要 {need} 张恋爱补签卡，现在只有 {cards} 张。",
                "发 /断签记录 可以看具体断了哪几天。",
                "卡不够：找管理员在后台「补签卡」页发放，或在「兑换商店」买。",
            ])

        consumed = 0
        for _ in range(need):
            if not self.store.consume_card(user_id, "couple"):
                self.store.add_cards(user_id, "couple", consumed)
                return "补签卡扣减失败，请重试。"
            consumed += 1

        done = 0
        for day_s in gaps:
            r = self.couple.makeup_checkin(user_id, date.fromisoformat(day_s))
            if not r.get("ok"):
                break
            done += 1
        if done < need:
            self.store.add_cards(user_id, "couple", need - done)
            if done == 0:
                return "补签失败，补签卡已退回。"

        left = self.store.get_card_count(user_id, "couple")
        info_now = self.couple.streak_info(info["couple_id"])
        streak = info_now.get("streak", 0)
        required = self.couple.required_days
        out = [
            f"🎟 恋爱补签成功：补了 {done} 天（{span}）。",
            f"用掉 {done} 张恋爱补签卡，还剩 {left} 张。",
        ]
        # 用补签后的最新缺口，别拿补签前的旧快照吓人
        after = self.couple.my_gaps(user_id, date.today())
        partner_gaps = (after.get("partner_gaps") or []) if after.get("ok") else []
        if partner_gaps:
            out.append(
                f"注意：{partner} 还缺 {len(partner_gaps)} 天，TA 补完后连签才会接上。"
            )
        if streak >= required:
            out.append(f"🎉 已经满勤 {required} 天，发一次 /恋爱签到 领奖励。")
        else:
            out.append(
                f"当前连签 {streak} 天，还差 {max(0, required - streak)} 天满勤"
                "（今天双方都签完才会继续）。"
            )
        return chr(10).join(out)

    def _do_friend_makeup(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("friend_enable", True):
            return "友谊签到功能已关闭。"
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"

        info = self.friend.my_gaps(user_id, date.today())
        if not info.get("ok"):
            if info.get("reason") == "not_in_team":
                return "你还没加入好友团队。"
            return "补签失败。"

        gaps = info["my_gaps"]
        if not gaps:
            others = info.get("others") or {}
            if others:
                return "你没有断签。不过队里 " + "、".join(others.keys()) + " 还有缺签，得他们自己补。"
            return "团队的签到没有断，不需要补签。"

        need = len(gaps)
        span = _format_gaps(gaps)
        cards = self.store.get_card_count(user_id, "friend")
        if cards < need:
            return chr(10).join([
                f"你断了 {need} 天（{span}），需要 {need} 张友谊补签卡，现在只有 {cards} 张。",
                "发 /断签记录 可以看具体断了哪几天。",
                "卡不够：找管理员在后台「补签卡」页发放，或在「兑换商店」买。",
            ])

        consumed = 0
        for _ in range(need):
            if not self.store.consume_card(user_id, "friend"):
                self.store.add_cards(user_id, "friend", consumed)
                return "补签卡扣减失败，请重试。"
            consumed += 1

        done = 0
        for day_s in gaps:
            r = self.friend.makeup_checkin(user_id, date.fromisoformat(day_s))
            if not r.get("ok"):
                break
            done += 1
        if done < need:
            self.store.add_cards(user_id, "friend", need - done)
            if done == 0:
                return "补签失败，补签卡已退回。"

        left = self.store.get_card_count(user_id, "friend")
        streak = self.friend.streak_info(info["team_id"]).get("streak", 0)
        out = [
            f"🎟 友谊补签成功：补了 {done} 天（{span}）。",
            f"用掉 {done} 张友谊补签卡，还剩 {left} 张。",
        ]
        # 用补签后的最新缺口，别拿补签前的旧快照
        after = self.friend.my_gaps(user_id, date.today())
        others = (after.get("others") or {}) if after.get("ok") else {}
        if others:
            parts = [k + " 缺 " + str(len(v)) + " 天" for k, v in others.items()]
            who = "TA" if len(others) == 1 else "他们"
            out.append(
                "队里还有缺签：" + "、".join(parts) + f"，{who} 补完后连签才会接上。"
            )
        required = friend_store.PERIOD_DAYS
        if streak >= required:
            out.append(f"🎉 已经满勤 {required} 天，发一次 /友谊签到 领奖励。")
        else:
            out.append(
                f"当前连签 {streak} 天，还差 {max(0, required - streak)} 天满勤"
                "（今天全员签完才会继续）。"
            )
        return chr(10).join(out)

    # ------------------------------------------------------------------ 兑换
    def _do_shop(self, event: AstrMessageEvent) -> str:
        """兑换商店：商品 + 补签卡，两类都用积分换，不拆成两个商店。"""
        catalog = self._sale_catalog()
        prices = self._card_prices()
        card_on = any(int(prices.get(k, 0)) > 0 for k in self.store.CARD_KINDS)
        if not catalog and not card_on:
            return self._shop_error()

        scope = self._scope(event)
        user_id = self._user_id(event)
        balance = self.store.balance(scope, user_id)
        lines = [f"🎪 兑换商店 · 可兑换物品（我的积分 {balance}）", ""]

        if catalog:
            lines.append("【商品】")
            for entry in catalog:
                extra = self._limit_text(entry, user_id)
                suffix = f"（{extra}）" if extra else ""
                lines.append(f"· {entry['item']} — {entry['price']} 分{suffix}")
            lines.append("")

        lines.append("【补签卡】固定商品，用 /购买补签卡 购买")
        for kind, label in self.store.CARD_KINDS.items():
            price = int(prices.get(kind, 0))
            if price > 0:
                lines.append(f"· {label} — {price} 分/张")
            else:
                lines.append(f"· {label} — 暂未开卖")
        lines.append("")
        if catalog:
            lines.append("兑换：/兑换 物品名　·　买卡：/购买补签卡 签到 2")
        else:
            lines.append("买卡：/购买补签卡 签到 2")
        return "\n".join(lines)

    def _do_exchange(self, event: AstrMessageEvent, item_text: str) -> str:
        item_name = (item_text or "").strip()
        if not item_name:
            # 不带参数就看商店，和兑换合成一个命令
            return self._do_shop(event)

        catalog = self._sale_catalog()
        entry = next((c for c in catalog if c["item"] == item_name), None)
        if entry is None:
            entry = next((c for c in catalog if item_name in c["item"]), None)
        if entry is None:
            # 补签卡是兑换商店里的固定商品，但要走购买命令，这里给个明确引导
            card_kind = CARD_ALIASES.get(item_name.lower(), "")
            if not card_kind:
                for k, label in self.store.CARD_KINDS.items():
                    if item_name in label or label in item_name:
                        card_kind = k
                        break
            if card_kind:
                label = self.store.CARD_KINDS[card_kind]
                price = int(self._card_prices().get(card_kind, 0))
                if price > 0:
                    short = label.replace("补签卡", "")
                    return (
                        f"{label}是兑换商店里的固定商品，"
                        f"用 /购买补签卡 {short} 1 购买（{price} 分/张）。"
                    )
                return f"{label}暂未开卖（售价 0）。"

            if not catalog:
                return self._shop_error()
            names = "、".join(f"{c['item']}({c['price']}分)" for c in catalog)
            return f"没有这个物品。可兑换：{names}"

        matched = entry["item"]
        cost = entry["price"]
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        # 限定群：只能在该群兑换
        allowed_groups = entry.get("groups") or []
        if allowed_groups and self._scope_group_id(scope) not in allowed_groups:
            names = self._group_names()
            where = "、".join(names.get(g, g[:8]) for g in allowed_groups)
            return f"「{matched}」只能在 {where} 兑换。"

        # 全服限量：所有人加起来最多换 stock 件
        stock = int(entry.get("stock") or 0)
        if stock > 0 and self._sold_count(matched) >= stock:
            return f"「{matched}」全服限量 {stock} 件，已经兑换完了。"

        # 兑换次数限制（每天/每月/每年）
        limit = int(entry.get("limit") or 0)
        if limit > 0:
            period = entry.get("period") or "none"
            used = self._used_count(user_id, matched, period)
            if used >= limit:
                label = self.SHOP_PERIODS.get(period, "")
                return (
                    f"「{matched}」{label}最多兑换 {limit} 次，你已经换满了。\n"
                    f"{'明天' if period == 'day' else '下个周期'}再来吧。"
                )

        result = self.store.spend(scope, user_id, cost, matched)

        if not result["ok"]:
            if result["reason"] == "no_record":
                return "你还没有积分，先去 /签到 攒点分。"
            return (
                f"积分不够。{matched} 需要 {cost} 分，"
                f"你现在有 {result['points']} 分。\n"
                "（签到、打卡的分都在同一个账户里）"
            )

        self.store.add_item(user_id, matched, 1)
        logger.info(f"[points] {name} 兑换 {matched}（{cost} 分）")
        tail = ""
        if limit > 0:
            used = self._used_count(user_id, matched, entry.get("period") or "none")
            tail = f"\n{self.SHOP_PERIODS.get(entry.get('period'), '')}已兑换 {used}/{limit} 次。"
        if stock > 0:
            tail += f"\n全服还剩 {max(0, stock - self._sold_count(matched))} 件。"
        return (
            f"兑换成功！{name} 用 {cost} 积分换到了「{matched}」。\n"
            f"剩余积分 {result['points']}。已放进背包，发 /背包 查看。{tail}"
        )

    def _do_exchange_log(self, event: AstrMessageEvent) -> str:
        if not self._is_admin(event):
            return "只有群管理员能看兑换记录。"

        rows = self.store.recent_exchanges(self._scope(event), 10)
        if not rows:
            return "本群还没有兑换记录。"

        lines = ["最近兑换"]
        for row in rows:
            who = row.get("user_name") or f"{row['user_id'][:8]}…"
            lines.append(
                f"{row['created_at'][5:16]}  {who}  "
                f"{row['item']}  {row['cost']} 分"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ 打卡
    def _do_clock_in(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("clock_enable", True):
            return "打卡功能已关闭。"

        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        session = self.clock.clock_in(scope, user_id, name)
        if session is None:
            open_session = self.clock.last_open_session(scope, user_id)
            started = datetime.fromtimestamp(
                open_session.start if open_session else time.time()
            ).strftime("%m-%d %H:%M")
            return f"你 {started} 的班还没下，先发「下班」再重新上班。"

        self.clock.save()
        today_start = (
            datetime.fromtimestamp(session.start)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        today_total = self.clock.total_seconds(
            scope, user_id, today_start, today_start + 86400
        )
        logger.info(f"[points] {name} 上班打卡 {session.date}")
        return clock_core.format_clock_in(session, today_total)

    def _do_clock_out(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("clock_enable", True):
            return "打卡功能已关闭。"

        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        session = self.clock.clock_out(scope, user_id, name)
        if session is None:
            return "你还没打上班卡，先发「上班」。"

        self.clock.save()
        week_start, week_end = clock_core.week_bounds()
        sessions = self.clock.sessions_between(scope, user_id, week_start, week_end)
        week_total = sum(item.seconds for item in sessions)
        days = len({item.date for item in sessions})

        logger.info(f"[points] {name} 下班打卡 {session.date}")
        lines = [clock_core.format_clock_out(session, week_total, days)]
        points_line = self._award_clock_points(scope, user_id, name, session)
        if points_line:
            lines.append(points_line)
        return "\n".join(lines)

    def _settle_clock_points(
        self, scope: str, user_id: str, name: str, session
    ) -> dict:
        """结算一个班次的打卡积分，返回结构化结果（后台和命令共用）。"""
        per_hour = self._cfg_int("clock_points_per_hour", 2, minimum=0, maximum=20)
        if per_hour <= 0:
            return {
                "ok": False,
                "reason": "off",
                "granted": 0,
                "hours": 0,
                "per_hour": 0,
                "before": self.store.balance("global", user_id),
                "after": self.store.balance("global", user_id),
            }

        hours = int(session.seconds / 3600 + 0.5)
        before = self.store.balance("global", user_id)
        if hours <= 0:
            return {
                "ok": False,
                "reason": "too_short",
                "granted": 0,
                "hours": 0,
                "per_hour": per_hour,
                "before": before,
                "after": before,
            }

        result = self.store.award(
            scope,
            user_id,
            hours * per_hour,
            "打卡",
            note=f"工时 {clock_core.format_duration(session.seconds)}",
            mark=f"clock:{scope}:{user_id}:{session.start:.0f}",
            daily_cap=self._cfg_int(
                "clock_points_daily_cap", 10, minimum=0, maximum=10000
            ),
            name=name,
        )
        return {
            "ok": bool(result.get("ok")),
            "reason": str(result.get("reason") or ""),
            "granted": int(result.get("granted") or 0),
            "hours": hours,
            "per_hour": per_hour,
            "seconds": float(session.seconds),
            "before": before,
            "after": self.store.balance("global", user_id),
        }

    def _award_clock_points(
        self, scope: str, user_id: str, name: str, session
    ) -> str:
        """下班按工时发分：每满 1 小时 +2 分（满 30 分钟进位）。

        上班本身不发分，避免上班/下班来回打卡刷分；幂等标记绑定本次
        上班的开始时间，同一班次重复结算不会重复加分。受打卡每日上限、
        单次上限和全局每日上限三重约束。
        """
        info = self._settle_clock_points(scope, user_id, name, session)
        if info["reason"] == "off":
            return ""
        if info["reason"] == "too_short":
            return "本次不足 30 分钟，不发打卡积分。"
        if info.get("ok"):
            granted = int(info["granted"])
            tail = (
                f"打卡积分 +{granted}"
                f"（{info['hours']} 小时 × {info['per_hour']} 分/小时）"
            )
            if granted < info["hours"] * info["per_hour"]:
                tail += "，今天到上限啦"
            return tail
        if info["reason"] == "daily_cap":
            return "今天的打卡积分已经拿满了。"
        return ""

    def _do_clock_stats(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)

        week_start, week_end = clock_core.week_bounds()
        sessions = self.clock.sessions_between(scope, user_id, week_start, week_end)
        week_total = sum(item.seconds for item in sessions)
        days = len({item.date for item in sessions})
        return clock_core.format_week_report(
            name,
            week_total,
            days,
            sessions,
            self._cfg_int("clock_standard_hours", 40, minimum=1, maximum=168),
        )

    def _do_clock_rank(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        week_start, week_end = clock_core.week_bounds()
        rows = self.clock.group_ranking(scope, week_start, week_end)
        return clock_core.format_ranking(rows)

    # ------------------------------------------------------------ 种灵药































    def _broadcast_async(self, content: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            loop.create_task(self._broadcast_all(content))
        except Exception:
            pass

    async def _broadcast_all(self, content: str) -> None:
        try:
            rows = self.store._db.execute(
                "SELECT group_id FROM group_registry ORDER BY last_seen DESC LIMIT 50"
            ).fetchall()
        except Exception:
            return
        for row in rows:
            gid = str(row["group_id"] or "")
            if gid:
                await self._push_message("group", gid, content)




    SCOPES = {"daily": (1, 2, 3, 4, 5, 6, 7), "workday": (1, 2, 3, 4, 5), "weekend": (6, 7)}

    @classmethod
    def _rules_open_now(cls, rules: list) -> bool:
        now = datetime.now()
        weekday = now.isoweekday()
        hm = now.strftime("%H:%M")
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            days = cls.SCOPES.get(str(rule.get("scope") or "daily"), cls.SCOPES["daily"])
            if weekday not in days:
                continue
            if cls._in_time_window(hm, str(rule.get("start") or ""), str(rule.get("end") or "")):
                return True
        return False

    @classmethod
    def _rules_summary(cls, rules: list) -> str:
        labels = {"daily": "每天", "workday": "工作日", "weekend": "周末"}
        parts = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            parts.append(
                f"{labels.get(str(rule.get('scope') or 'daily'), '每天')} "
                f"{rule.get('start')}~{rule.get('end')}"
            )
        return " / ".join(parts)

    @staticmethod
    def _in_time_window(now_hm: str, start: str, end: str) -> bool:
        """支持跨午夜，如 22:00~02:00。"""
        if not start or not end:
            return False
        if start == end:
            return True
        if start < end:
            return start <= now_hm < end
        return now_hm >= start or now_hm < end


















    # ------------------------------------------------------------------ 恋爱配对
    @staticmethod
    def _classify(gender_a: str, gender_b: str) -> str:
        """按性别定关系类型。"""
        if gender_a == "male" and gender_b == "male":
            return couple_store.REL_MALE_MALE
        if gender_a == "female" and gender_b == "female":
            return couple_store.REL_FEMALE_FEMALE
        return couple_store.REL_MALE_FEMALE

    @staticmethod
    def _gender_label(gender: str) -> str:
        return "男" if gender == "male" else "女"

    def _do_couple_list(self, event: AstrMessageEvent) -> str:
        """群内已报性别成员的编号清单，附教程。"""
        scope = self._scope(event)
        rows = self.couple.list_codes(scope)
        if not rows:
            return (
                "群里还没有人报性别，配对名单是空的。\n\n"
                "三步配对教程：\n"
                "① 两人各发 /设置性别 男|女（系统分配编号）\n"
                "② 发 /编号列表 看对方编号\n"
                "③ 发 /配对 对方编号，对方回 /同意 即成"
            )
        lines = ["全服配对名单（编号 · 昵称 · 性别）", ""]
        for row in rows:
            name = row["name"] or row["user_id"][:8]
            gender = self._gender_label(row["gender"])
            taken = " 已配对" if self.couple.find_active_couple(scope, row["user_id"]) else ""
            lines.append(f"{row['code']} · {name} · {gender}{taken}")
        lines.append("")
        lines.append("配对：/配对 编号（例如 /配对 3）")
        lines.append("对方回 /同意 即成；双方每天 /恋爱签到 攒 520 分")
        return "\n".join(lines)

    def _do_set_gender(self, event: AstrMessageEvent, arg: str) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份，发不了。"
        try:
            gender = self.couple.set_gender(scope, user_id, arg.strip(), name)
        except ValueError:
            return "性别只能是「男」或「女」，例如：/设置性别 男"
        label = "男" if gender == "male" else "女"
        code = self.couple.get_code(scope, user_id)
        return (
            f"已记住你的性别：{label}，你的编号是 {code}。\n"
            "配对：发 /配对 你的对象编号（查编号 /编号列表）"
        )

    def _do_pair(self, event: AstrMessageEvent, arg: str = "") -> str:
        if not self._cfg_bool("couple_enable", True):
            return "恋爱配对功能已关闭。"
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份，发不了。"

        # 只用编号指定对象：/配对 编号
        keyword = (arg or "").strip()
        if not keyword.isdigit():
            return "用法：/配对 编号（例如 /配对 3）。查编号发 /编号列表"

        hit = self.couple.find_by_code(scope, int(keyword))
        if hit is None:
            return (
                f"没有编号为 {keyword} 的人。\n"
                "查编号发 /编号列表（先 /设置性别 才会分配编号）"
            )
        target = hit["user_id"]
        target_name = hit["name"] or ""

        if target == user_id:
            return "不能和自己配对哦。"

        my_gender = self.couple.get_gender(scope, user_id)
        if my_gender is None:
            return "先报一下性别：/设置性别 男 或 /设置性别 女"
        ta_gender = self.couple.get_gender(scope, target)
        if ta_gender is None:
            return (
                f"{target_name or '对方'}还没设置性别，"
                "先让 TA 发 /设置性别 男|女 再配对。"
            )

        # 已有关系
        if self.couple.find_active_couple(scope, user_id):
            return "你已经有一段关系了，先 /分手 再来。"
        if self.couple.find_active_couple(scope, target):
            return f"{target_name or '对方'}已经有对象了。"

        rel = self._classify(my_gender, ta_gender)
        # 关系已全服通用，待确认请求也按「人」存，跨群 /同意 才能生效
        self._pending[target] = {
            "from": user_id,
            "from_name": name,
            "at": time.time(),
        }
        return (
            f"@{(target_name or target)[:8]}，{name} 想和你处对象！\n"
            f"性别判定：{name}={self._gender_label(my_gender)}，"
            f"{(target_name or '对方')}={self._gender_label(ta_gender)} → "
            f"关系类型「{rel}」\n"
            f"你回一句 /同意 就成；24 小时内有效。"
        )

    def _do_pair_accept(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份，发不了。"

        pending = self._pending.pop(user_id, None)
        if pending is None or time.time() - pending["at"] > 3600 * 24:
            return "没有待你同意的配对请求（可能已超时 24 小时）。"

        initiator = pending["from"]
        initiator_name = pending["from_name"]

        if self.couple.find_active_couple(scope, user_id):
            return "你已经有对象了，不能重复同意。"
        if self.couple.find_active_couple(scope, initiator):
            return f"{initiator_name} 已经有对象了。"

        a_gender = self.couple.get_gender(scope, initiator)
        b_gender = self.couple.get_gender(scope, user_id)
        if a_gender is None or b_gender is None:
            return "双方都要先 /设置性别 才能配对。"

        rel = self._classify(a_gender, b_gender)
        couple = self.couple.create_couple(
            scope, initiator, user_id, initiator_name, name, rel
        )
        reward = self._cfg_int("couple_reward", 520)
        required = self.couple.required_days
        return (
            f"💞 配对成功！{initiator_name} × {name} 是「{rel}」\n"
            f"关系有效期 {couple_store.RELATION_DAYS} 天，双方每天发 /恋爱签到，"
            f"连续 {required} 天满勤，当天两人各得 {reward} 积分。\n"
            "漏签任何一天，连签清零重新来。"
        )

    def _do_couple_checkin(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("couple_enable", True):
            return "恋爱配对功能已关闭。"
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份，发不了。"

        result = self.couple.checkin(scope, user_id, name)
        if not result.get("ok"):
            reason = result.get("reason")
            if reason == "not_coupled":
                return "你还没对象呢，先 /配对 @对方。"
            if reason == "already":
                return "今天已经签过啦，明天再来。"
            return "签到失败。"

        rel = result["rel"]
        partner_name = result["partner_name"] or "TA"
        streak = result["streak"]
        days_left = result["days_left"]

        lines = [f"💞 恋爱签到成功！你和 {partner_name} 是「{rel}」"]
        if result["partner_done"]:
            lines.append(f"今天你们俩都签了，连签 {streak} 天。")
        else:
            lines.append(f"今天你签了，等 {partner_name} 也签，才算完成今天。")

        # 满 30 天：双方各发一份（大奖不受单次上限约束）
        if result["completed"]:
            reward = self._cfg_int("couple_reward", 520)
            required = self.couple.required_days
            partner_uid = str(result.get("partner") or "")
            my_name = name or "我"
            other_name = partner_name or "TA"
            targets = [(user_id, my_name, other_name)]
            if partner_uid and partner_uid != user_id:
                targets.append((partner_uid, other_name, my_name))
            delivered = 0
            for target_uid, target_name, opposite in targets:
                a = self.store.grant_big(
                    scope,
                    target_uid,
                    reward,
                    "恋爱签到",
                    note=f"与 {opposite} 满勤 {required} 天",
                    mark=f"couple:{result['couple_id']}:{target_uid}",
                    name=target_name,
                )
                if a.get("ok"):
                    delivered += 1
            if delivered:
                lines.append(
                    f"🎉 连签满 {required} 天！你和 {other_name} 各得 +{reward} 积分"
                )
            else:
                lines.append("🎉 满勤达成（积分已发放过，不重复发）")
        else:
            lines.append(f"距离 {self._cfg_int('couple_reward', 520)} 积分还差 {days_left} 天，别断签！")
        return "\n".join(lines)

    def _do_couple_status(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        couple = self.couple.find_active_couple(scope, user_id)
        if couple is None:
            return "你目前没有恋爱关系。"
        info = self.couple.streak_info(int(couple["id"]))
        partner = (
            couple["b_name"] if user_id == couple["a_id"] else couple["a_name"]
        ) or "TA"
        expires = str(couple["expires_at"] or "")[:10]
        reward = self._cfg_int("couple_reward", 520)
        gap_line = ""
        gaps = self.couple.my_gaps(user_id, date.today())
        if gaps.get("ok"):
            mine = gaps.get("my_gaps") or []
            if mine:
                span = _format_gaps(mine)
                gap_line = f"\n断签：你断了 {len(mine)} 天（{span}），需要 {len(mine)} 张恋爱补签卡"
            else:
                gap_line = "\n断签：你没有断签"
            partner_gaps = gaps.get("partner_gaps") or []
            if partner_gaps:
                span = _format_gaps(partner_gaps)
                gap_line += f"\n　{partner} 缺 {len(partner_gaps)} 天（{span}），得 TA 自己补"
        return (
            f"💞 你和 {partner} 是「{couple['rel']}」\n"
            f"连签 {info['streak']} 天，还差 {info['days_left']} 天满勤（{reward} 积分）\n"
            f"关系到期日：{expires}{gap_line}"
        )

    def _do_couple_break(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        couple = self.couple.find_active_couple(scope, user_id)
        if couple is None:
            return "你目前没有恋爱关系，分不了手。"
        self.couple._db.execute(
            "UPDATE couples SET status = 'broken' WHERE id = ?",
            (couple["id"],),
        )
        self.couple._db.commit()
        return "已解除恋爱关系。想再找，重新 /配对 就行。"

    # ------------------------------------------------------------------ 友谊签到
    def _default_friend_title(self, member_genders: list[str]) -> str:
        """按成员性别定默认称呼；3 人及以上用「死党」。"""
        n = len(member_genders)
        if n >= 3:
            return "死党"
        if n == 2:
            if member_genders == ["female", "female"]:
                return "闺蜜"
            if member_genders == ["male", "male"]:
                return "兄弟"
        return "死党"

    def _do_friend_create(self, event: AstrMessageEvent, arg: str = "") -> str:
        if not self._cfg_bool("friend_enable", True):
            return "友谊签到功能已关闭。"
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份，发不了。"

        if self.friend.find_active_team(scope, user_id):
            return "你已经在一个好友团队里了，先 /解散团队 或等它到期。"

        # 解析参数：/组队 [称呼] @成员1 @成员2 ...
        text = (arg or "").strip()
        # 去掉开头的称呼（如果有），称呼是第一个不含 @ 的词
        title = ""
        mentioned_ids: list[str] = []
        mentioned_names: dict[str, str] = {}

        for token in re.split(r"\s+", text):
            token = token.strip()
            if not token:
                continue
            if token.startswith("@"):
                continue
            # 尝试作为 openid（32 位十六进制）
            if re.fullmatch(r"[0-9A-Fa-f]{16,}", token):
                mentioned_ids.append(token.upper())
                mentioned_names[token.upper()] = ""
            elif not title:
                title = token
            else:
                title = f"{title} {token}"

        # 从 mentions 里也补成员（@ 方式）
        m_target, m_name = self._target_member(event)
        if m_target:
            if m_target not in mentioned_ids and m_target != user_id:
                mentioned_ids.append(m_target)
                mentioned_names[m_target] = m_name

        # 成员性别用于定默认称呼
        member_ids = [user_id] + [m for m in mentioned_ids if m != user_id]
        genders = []
        for mid in member_ids:
            g = self.couple.get_gender(scope, mid)
            genders.append(g if g else "unknown")

        if not title:
            title = self._default_friend_title(genders)

        # 全员昵称
        names: dict[str, str] = {user_id: name}
        for mid in mentioned_ids:
            if mid != user_id:
                names[mid] = mentioned_names.get(mid, "")

        team = self.friend.create_team(
            scope, title, user_id, name, mentioned_ids, names
        )
        member_list = ", ".join(
            (names.get(m["user_id"], "") or m["user_id"][:8])
            for m in self.friend.members(int(team["id"]))
        )
        return (
            f"🎉 好友团队「{title}」已创建（编号 {team['id']}）\n"
            f"成员：{member_list}\n"
            f"满勤 30 天，每人得 {friend_store.BASE_REWARD + len(self.friend.members(int(team['id'])))*friend_store.PER_PERSON_REWARD} 分"
            f"（100 + {len(self.friend.members(int(team['id'])))}人×100）\n"
            "每天全员发 /友谊签到，人齐才算当天成功。"
        )

    def _do_friend_join(self, event: AstrMessageEvent, arg: str = "") -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份。"

        if self.friend.find_active_team(scope, user_id):
            return "你已经在一个好友团队里了。"

        keyword = (arg or "").strip()
        if not keyword.isdigit():
            return "用法：/加入团队 团队编号（查编号 /团队列表）"
        team = self.friend.get_team(int(keyword))
        if team is None or team["status"] != "active" or team["scope"] != scope:
            return f"没有编号为 {keyword} 的活跃团队。"

        self.friend.add_member(int(keyword), user_id, name)
        return f"已加入团队「{team['title']}」，记得每天 /友谊签到。"

    def _do_friend_checkin(self, event: AstrMessageEvent) -> str:
        if not self._cfg_bool("friend_enable", True):
            return "友谊签到功能已关闭。"
        scope = self._scope(event)
        user_id = self._user_id(event)
        name = self._sender_name(event)
        if not user_id:
            return "取不到你的身份。"

        result = self.friend.checkin(scope, user_id, name)
        if not result.get("ok"):
            reason = result.get("reason")
            if reason == "not_in_team":
                return "你还没加入好友团队。发 /组队 建一个，或 /加入团队 编号 进别人的队。"
            if reason == "already":
                return "今天已经签过啦，明天再来。"
            return "签到失败。"

        title = result["title"]
        member_count = result["member_count"]
        done_count = result["done_count"]
        lines = [f"🤝 友谊签到成功！你在「{title}」团队（{member_count} 人）"]
        if result["all_done"]:
            lines.append(f"今天全员签到完成，连签 {result['streak']} 天。")
        else:
            left = member_count - done_count
            pending = result.get("pending_names") or []
            lines.append(f"今天已签到 {done_count}/{member_count} 人，还差 {left} 人。")
            if pending:
                lines.append(f"还没签的：{'、'.join(pending)}")
            lines.append(f"当前连签 {result['streak']} 天（今天人齐才会 +1）。")

        if result["completed"]:
            reward = friend_store.BASE_REWARD + member_count * friend_store.PER_PERSON_REWARD
            # 给每个成员发奖（幂等 mark 按成员区分）
            granted = False
            for m in self.friend.members(int(result["team_id"])):
                r = self.store.grant_big(
                    scope,
                    m["user_id"],
                    reward,
                    "友谊签到",
                    note=f"「{title}」满勤 {friend_store.PERIOD_DAYS} 天",
                    mark=f"friend:{result['team_id']}:{m['user_id']}",
                    name=m["name"] or "",
                )
                if r.get("ok"):
                    granted = True
            if granted:
                lines.append(f"🎉 满勤达成！每人 +{reward} 积分")
            else:
                lines.append("🎉 满勤达成（积分已发放过，不重复发）")
        else:
            reward = friend_store.BASE_REWARD + member_count * friend_store.PER_PERSON_REWARD
            lines.append(f"满勤 {friend_store.PERIOD_DAYS} 天每人 {reward} 分，还差 {result['days_left']} 天。")
        return "\n".join(lines)

    def _do_friend_status(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        team = self.friend.find_active_team(scope, user_id)
        if team is None:
            return "你还没加入好友团队。"
        info = self.friend.streak_info(int(team["id"]))
        members = self.friend.members(int(team["id"]))
        member_count = len(members)
        reward = friend_store.BASE_REWARD + member_count * friend_store.PER_PERSON_REWARD
        # 成员带序号，方便 /团踢 编号 指定
        name_lines = "、".join(
            f"{i}.{m['name'] or '未知'}（{identity.short(m['user_id'])}）"
            for i, m in enumerate(members, 1)
        )
        gap_lines = []
        for m in members:
            gi = self.friend.my_gaps(str(m["user_id"]), date.today())
            mine = (gi.get("my_gaps") or []) if gi.get("ok") else []
            if not mine:
                continue
            span = _format_gaps(mine)
            gap_lines.append(f"· {m['name'] or '未知'} 断 {len(mine)} 天（{span}）")
        gap_block = "\n".join(gap_lines) if gap_lines else "团队没有断签"
        return (
            f"🤝 团队「{team['title']}」（编号 {team['id']}，{member_count} 人）\n"
            f"成员：{name_lines}\n"
            f"连签 {info['streak']} 天，满勤 {friend_store.PERIOD_DAYS} 天每人 {reward} 分\n"
            f"还差 {info['days_left']} 天满勤\n"
            f"到期：{str(team['expires_at'] or '')[:10]}\n"
            f"断签：\n{gap_block}\n"
            f"踢人：/团踢 序号 或 /团踢 身份码"
        )

    def _do_friend_disband(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        team = self.friend.find_active_team(scope, user_id)
        if team is None:
            return "你还没加入好友团队。"
        if team["owner_id"] != user_id:
            return "只有队长能解散团队。"
        self.friend.disband(int(team["id"]))
        return f"已解散团队「{team['title']}」。"

    def _do_friend_list(self, event: AstrMessageEvent) -> str:
        scope = self._scope(event)
        teams = self.friend.list_active_teams(scope)
        if not teams:
            return "还没有好友团队。发 /组队 称呼 建一个。"
        lines = ["全服好友团队", ""]
        for t in teams:
            members = self.friend.members(int(t["id"]))
            names = "、".join(m["name"] or m["user_id"][:8] for m in members)
            lines.append(f"{t['id']} · {t['title']}（{len(members)}人）· {names}")
        lines.append("")
        lines.append("加入：/加入团队 编号")
        return "\n".join(lines)

    def _do_friend_rename(self, event: AstrMessageEvent, arg: str = "") -> str:
        """修改团队称呼（仅队长）。"""
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        title = (arg or "").strip()
        if not title:
            return "用法：/改队名 新名字（例如 /改队名 铁三角）"
        team = self.friend.find_active_team(scope, user_id)
        if team is None:
            return "你还没加入好友团队。"
        if team["owner_id"] != user_id:
            return "只有队长能改团队名。"
        self.friend.rename_team(int(team["id"]), title)
        return f"团队已改名「{title}」。"

    def _do_friend_kick(self, event: AstrMessageEvent, arg: str = "") -> str:
        """队长把某个成员移出团队（按团队内序号）。"""
        scope = self._scope(event)
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        team = self.friend.find_active_team(scope, user_id)
        if team is None:
            return "你还没加入好友团队。"
        if team["owner_id"] != user_id:
            return "只有队长能踢人。"

        keyword = (arg or "").strip()
        members = self.friend.members(int(team["id"]))

        target_id = ""
        target_name = ""
        # 小数字（≤3 位）→ 团队内序号；其余按身份码（完整或短码）找
        if keyword and not identity.is_probably_id(keyword):
            idx = int(keyword)
            if 1 <= idx <= len(members):
                m = members[idx - 1]
                target_id = m["user_id"]
                target_name = m["name"] or ""
        elif keyword:
            target_id, target_name = self._resolve_identity(keyword)
        # 或者 @ 指定
        if not target_id:
            t, tn = self._target_member(event)
            if t:
                target_id = t
                target_name = tn

        if not keyword and not target_id:
            return "用法：/团踢 序号 或 /团踢 身份码（发 /成员序号 查看）"

        if not target_id:
            preview = "、".join(
                f"{i}.{m['name'] or identity.short(m['user_id'])}"
                for i, m in enumerate(members, 1)
            )
            return (
                f"没找到「{keyword}」对应的成员。\n"
                f"可以用序号或身份码指定，团队成员：{preview}"
            )

        if target_id not in {m["user_id"] for m in members}:
            return "这个人不在你的团队里。"

        if target_id == team["owner_id"]:
            return "你是队长，不能踢自己。要退队请 /解散团队。"

        # 显示名优先用成员记录里的 name
        for m in members:
            if m["user_id"] == target_id:
                target_name = m["name"] or target_name
                break

        self.friend.remove_member(int(team["id"]), target_id)
        return f"已把 {target_name or target_id[:8]} 移出团队「{team['title']}」。"

    # ------------------------------------------------------------------ 管理员
    @staticmethod
    def _normalize_ids(raw: Any) -> set[str]:
        if isinstance(raw, str):
            raw = re.split(r"[,，\s]+", raw)
        if not isinstance(raw, (list, tuple, set)):
            return set()
        return {identity.normalize(item) for item in raw if identity.normalize(item)}

    def _admin_ids(self) -> set[str]:
        """旧配置项，等价于 UI 管理员（保持兼容）。"""
        return self._normalize_ids(self._cfg("admin_ids", []))

    def _ui_admin_ids(self) -> set[str]:
        """UI 管理员：最高权限，可随意改分、不上积分榜。

        只有「ui_admin_ids 这个键整个不存在」的老配置才回退到 admin_ids；
        显式清空成 [] 就是「没有 UI 管理员」，不能把旧名单或 QQ 管理员拉回来。
        """
        raw = self._cfg("ui_admin_ids", None)
        if raw is None:
            return self._admin_ids()
        return self._normalize_ids(raw)

    def _qq_admin_ids(self) -> set[str]:
        """QQ 管理员：不能改自己的分，只能提申请，可以上积分榜。"""
        return self._normalize_ids(self._cfg("qq_admin_ids", []))

    def _match_ids(self, sender: str, ids: set[str]) -> bool:
        upper = (sender or "").upper()
        return any(upper == item or upper.startswith(item) for item in ids)

    def _is_ui_admin(self, event: AstrMessageEvent) -> bool:
        sender = self._user_id(event)
        return bool(sender) and self._match_ids(sender, self._ui_admin_ids())

    def _qq_group_admin(self, event: AstrMessageEvent) -> bool:
        """群管插件名单里的人（视为 QQ 管理员）。"""
        sender = self._user_id(event)
        if not sender:
            return False
        try:
            path = (
                Path(get_astrbot_plugin_data_path()).parent
                / "config"
                / "astrbot_plugin_qq_group_admin_config.json"
            )
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            return False
        if sender in {str(item) for item in (data.get("admin_openids") or [])}:
            return True
        group_admins = data.get("group_admins") or {}
        group_id = self._group_id(event)
        members = group_admins.get(group_id) if isinstance(group_admins, dict) else []
        return sender in {str(item) for item in (members or [])}

    def _is_qq_admin(self, event: AstrMessageEvent) -> bool:
        sender = self._user_id(event)
        if not sender:
            return False
        return self._match_ids(sender, self._qq_admin_ids()) or self._qq_group_admin(event)

    def _ui_admin_member_ids(self) -> set[str]:
        """把 UI 管理员的身份码展开成完整 user_id，用于排行榜排除。"""
        prefixes = self._ui_admin_ids()
        if not prefixes:
            return set()
        rows = self.store._db.execute(
            "SELECT user_id FROM members WHERE scope = 'global'"
        ).fetchall()
        return {
            str(r["user_id"]).upper()
            for r in rows
            if any(str(r["user_id"]).upper().startswith(p) for p in prefixes)
        }

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """UI 管理员或 QQ 管理员都算管理员。"""
        return self._is_ui_admin(event) or self._is_qq_admin(event)

    # ------------------------------------------------------------------ 工具
    def _group_id(self, event: AstrMessageEvent) -> str:
        try:
            return str(event.get_group_id() or "")
        except Exception:
            return ""

    def _scope(self, event: AstrMessageEvent) -> str:
        """会话作用域：群聊按群号隔离，私聊按会话隔离。"""
        group_id = self._group_id(event)
        if group_id:
            return f"group:{group_id}"
        return f"private:{getattr(event, 'unified_msg_origin', '') or ''}"

    @staticmethod
    def _user_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.get_sender_id() or "")
        except Exception:
            return ""

    @staticmethod
    def _sender_name(event: AstrMessageEvent) -> str:
        try:
            name = str(event.get_sender_name() or "").strip()
        except Exception:
            name = ""
        return name or "这位群友"

    @staticmethod
    def _clean_text(event: AstrMessageEvent) -> str:
        text = str(getattr(event, "message_str", "") or "").strip()
        # 去掉平台 @ 标记：QQ 官方是 <qqbot-at-user id="..." />，其他框架是 <@!123>
        text = AT_MARKUP_RE.sub("", text)
        text = AT_PREFIX_RE.sub("", text)
        # 「/ 气运」这种斜杠后带空格的写法，归一化成「气运」再匹配
        text = re.sub(r"^[/!！]\s+", "", text.strip(), count=1)
        return text.strip()

    @staticmethod
    def _target_member(event: AstrMessageEvent) -> tuple[str, str]:
        """从原始消息里取被 @ 的成员 openid。

        QQ 官方机器人在「@机器人 + @群成员」时，mentions 列表有时只下发
        @机器人自己，@其他成员的 mention 会丢；但原始 content 里会保留
        ``<qqbot-at-user id="OPENID"/>`` 或 ``<@!OPENID>`` 标记，所以这里
        两层兜底：先读 mentions，读不到再解析 content 里的 @ 标记。
        """
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        mentions = getattr(raw, "mentions", None) or []
        self_id = PointsCenterPlugin._self_id(event)

        for mention in mentions:
            if isinstance(mention, dict):
                is_you = bool(mention.get("is_you"))
                openid = str(mention.get("id") or mention.get("member_openid") or "")
                name = str(mention.get("username") or "")
            else:
                is_you = bool(getattr(mention, "is_you", False))
                openid = str(
                    getattr(mention, "id", "") or getattr(mention, "member_openid", "")
                )
                name = str(getattr(mention, "username", "") or "")
            if is_you or not openid:
                continue
            if self_id and openid == self_id:
                continue
            return openid, name

        # mentions 里没有时，解析原始 content 里的 @ 标记
        content = str(getattr(raw, "content", "") or "")
        for match in re.finditer(
            r'<qqbot-at-user\s+id="([^"]+)"\s*/>|<@!?([A-Fa-f0-9]{16,})>', content
        ):
            openid = (match.group(1) or match.group(2) or "").strip()
            if openid and openid != self_id:
                return openid, ""
        return "", ""

    @staticmethod
    def _self_id(event: AstrMessageEvent) -> str:
        try:
            return str(event.message_obj.self_id or "")
        except Exception:
            return ""

    # ------------------------------------------------------------------ 全服周榜

    def _weekly_path(self) -> Path:
        return self.data_dir / "weekly.json"

    def _load_weekly(self) -> dict:
        """读 weekly.json；没有就落一份默认配置（周六 23:59，400/200/100）。"""
        path = self._weekly_path()
        if not path.is_file():
            config = weekly_core.default_config()
            self._save_weekly(config)
            return config
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"[points] 读取 weekly.json 失败，改用默认配置：{exc}")
            return weekly_core.default_config()
        config, error = weekly_core.normalize_config(raw, pools=None)
        if error:
            logger.warning(f"[points] weekly.json 配置不合法（{error}），改用默认配置")
            return weekly_core.default_config()
        if isinstance(raw.get("scopes"), dict):
            config["scopes"] = raw["scopes"]
        return config

    def _save_weekly(self, config: dict) -> bool:
        try:
            path = self._weekly_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(path)
            return True
        except Exception as exc:
            logger.warning(f"[points] 写入 weekly.json 失败：{exc}")
            return False

    def _weekly_pools(self) -> list[dict]:
        try:
            data = self._load_lottery()
        except Exception:
            return []
        pools = []
        for pool in data.get("pools") or []:
            pid = str(pool.get("id") or "").strip()
            if not pid:
                continue
            pools.append(
                {
                    "id": pid,
                    "name": str(pool.get("name") or pid),
                    "ticket_item": str(pool.get("ticket_item") or "").strip(),
                }
            )
        return pools

    def _weekly_catalog(self) -> dict:
        """奖励可选项：物品、补签卡、奖池。"""
        items: set[str] = set()
        try:
            for entry in self._sale_catalog():
                name = str(entry.get("item") or "").strip()
                if name:
                    items.add(name)
        except Exception:
            pass
        pools = self._weekly_pools()
        for pool in pools:
            if pool["ticket_item"]:
                items.add(pool["ticket_item"])
        try:
            rows = self.store._db.execute(
                "SELECT DISTINCT item FROM user_items WHERE item != ''"
            ).fetchall()
            items.update(str(row["item"]) for row in rows)
        except Exception:
            pass
        return {
            "items": sorted(items),
            "cards": [
                {"id": key, "name": label}
                for key, label in weekly_core.CARD_LABELS.items()
            ],
            "pools": pools,
        }

    def _start_weekly_loop(self) -> None:
        """在事件循环里起一个 60 秒检查一次的轻量任务。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            self._weekly_task = loop.create_task(self._weekly_loop())
        except Exception as exc:  # pragma: no cover
            logger.warning(f"[points] 启动周榜结算任务失败：{exc}")

    def _start_schedule_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            self._schedule_task = loop.create_task(self._schedule_loop())
        except Exception as exc:
            logger.warning(f"[points] 启动定时消息任务失败：{exc}")

    async def _weekly_loop(self) -> None:
        await asyncio.sleep(15)
        while True:
            try:
                self._weekly_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover
                logger.warning(f"[points] 周榜结算检查失败：{exc}")
            await asyncio.sleep(60)

    def _weekly_tick(self) -> dict | None:
        """到点就结算最近一个周期；返回结算结果（没到点/已结算返回 None）。"""
        config = self._weekly_config or {}
        if not config.get("enable", True):
            return None
        hh, mm = weekly_core.parse_time(config.get("time")) or (23, 59)
        weekday = int(config.get("weekday") or 6)
        now = datetime.now()
        due = weekly_core.latest_due(now, weekday, hh, mm)
        key = weekly_core.week_key(due)
        scopes = self._weekly_scopes()
        pending = [
            scope for scope in scopes if not self.store.weekly_settlement(key, scope)
        ]
        if not pending:
            return None

        # 新装/首次启用：把上线前最近一个周期记为基线，不补发
        if self.store.weekly_count() == 0:
            for scope in pending:
                self.store.weekly_baseline(
                    key,
                    weekly_core.period_start(due).isoformat(timespec="seconds"),
                    due.isoformat(timespec="seconds"),
                    "首次启用，跳过上线前的周期",
                    scope=scope,
                )
            logger.info(f"[points] 周榜首次启用，已建立基线 {key}（不补发）")
            return None

        results = []
        for scope in pending:
            results.append(
                self._weekly_settle_week(
                    due,
                    trigger="auto",
                    late=weekly_core.is_late(now, due),
                    scope=scope,
                )
            )
        return results[0] if results else None

    def _weekly_settle_week(
        self,
        due: datetime,
        trigger: str = "auto",
        late: bool = False,
        note: str = "",
        end_at: datetime | None = None,
        scope: str = "all",
    ) -> dict:
        """按指定范围的榜发一轮奖励；范围 + 周次唯一，重复调用不会重复发。"""
        config = self._weekly_config_for(scope)
        rewards = weekly_core.reward_by_rank(config)
        if not rewards:
            return {"ok": False, "reason": "no_rewards"}
        key = weekly_core.week_key(due)
        limit = max(3, max(rewards))
        period_start_text = weekly_core.period_start(due).isoformat(timespec="seconds")
        period_end_text = (end_at or due).isoformat(timespec="seconds")
        excl = set(self._ui_admin_member_ids())
        if scope.startswith("isolated:"):
            rows = self.store.week_signin_rank(
                "group:" + scope[len("isolated:"):],
                period_start_text,
                period_end_text,
                limit,
                exclude=excl,
            )
        else:
            excl = excl | self._isolated_member_ids()
            rows = self.store.week_signin_rank(
                "group:%", period_start_text, period_end_text, limit, exclude=excl
            )
            if not rows:
                rows = self.store.top_all(limit, exclude=excl)
        entries: list[dict] = []
        for index, row in enumerate(rows, start=1):
            reward = rewards.get(index)
            if not reward:
                continue
            if weekly_core.is_empty_reward(reward):
                # 0 积分档位只用于占位展示，不写流水、不进获奖名单
                continue
            item = dict(reward)
            item["detail"] = weekly_core.reward_text(reward)
            entries.append(
                {
                    "rank": index,
                    "user_id": str(row.get("user_id") or ""),
                    "name": str(row.get("name") or ""),
                    "points": int(row.get("points") or 0),
                    "reward": item,
                }
            )

        end_dt = end_at or due
        result = self.store.settle_weekly(
            key,
            weekly_core.period_start(due).isoformat(timespec="seconds"),
            end_dt.isoformat(timespec="seconds"),
            entries,
            trigger=trigger,
            late=late,
            note=note or ("补结算" if late else ""),
            scope=scope,
        )
        if result.get("ok"):
            logger.info(
                f"[points] 周榜结算 {key}：{len(entries)} 人获奖"
                f"（{trigger}{'，补结算' if late else ''}）"
            )
            for entry in entries:
                logger.info(
                    f"[points]   #{entry['rank']} {entry['name']} "
                    f"{entry['reward']['detail']}"
                )
        else:
            logger.info(f"[points] 周榜 {key} 已结算过，跳过")
        return result

    def _weekly_status(self, scope: str = "all") -> dict:
        scope = scope or "all"
        config = self._weekly_config_for(scope)
        now = datetime.now()
        hh, mm = weekly_core.parse_time(config.get("time")) or (23, 59)
        weekday = int(config.get("weekday") or 6)
        due = weekly_core.latest_due(now, weekday, hh, mm)
        upcoming = weekly_core.next_due(now, weekday, hh, mm)

        # 本周六还没到：当前周期看「即将到来的这次」；周六过点/周日：看刚过去的这次
        if weekly_core.week_key(now) == weekly_core.week_key(due):
            cycle_due = due
            next_at = upcoming
            pending_state = "pending"
        else:
            cycle_due = upcoming
            next_at = upcoming
            pending_state = "waiting"

        key = weekly_core.week_key(cycle_due)
        record = self.store.weekly_settlement(key, scope)
        if not config.get("enable", True):
            state = "disabled"
        elif record:
            state = "settled"
            if cycle_due == upcoming:
                next_at = upcoming + timedelta(days=7)
        else:
            state = pending_state

        return {
            "state": state,
            "week_key": key,
            "week_label": weekly_core.week_label(cycle_due),
            "period_start": weekly_core.period_start(cycle_due).isoformat(
                timespec="seconds"
            ),
            "due_at": cycle_due.isoformat(timespec="seconds"),
            "next_at": next_at.isoformat(timespec="seconds"),
            "weekday": weekday,
            "time": config.get("time") or "23:59",
            "settled_at": str(record.get("settled_at") or "") if record else "",
            "trigger": str(record.get("trigger") or "") if record else "",
            "late": bool(record.get("late")) if record else False,
            "note": str(record.get("note") or "") if record else "",
            "last": record,
            "server_time": now.isoformat(timespec="seconds"),
        }

    def _weekly_scopes(self) -> list[str]:
        """周榜范围：全服 + 每个独立群 + 每个家族。"""
        scopes = ["all"]
        scopes += [f"isolated:{gid}" for gid in self._isolated_groups()]
        try:
            families = self._group_options()["families"]
        except Exception:
            families = []
        scopes += [f"family:{item['family']}" for item in families]
        return scopes

    def _weekly_scope_label(self, scope: str) -> str:
        if scope == "all":
            return "全服榜"
        if scope.startswith("isolated:"):
            gid = scope[len("isolated:") :]
            try:
                for item in self._group_options()["groups"]:
                    if item["group_id"] == gid:
                        return f"独立群 · {item['name']}"
            except Exception:
                pass
            return f"独立群 · {gid[:8]}"
        if scope.startswith("family:"):
            return f"家族榜 · {scope[len('family:'):]}"
        return scope

    def _weekly_config_for(self, scope: str) -> dict:
        """取某个范围的奖励配置；没配就回退全服。"""
        base = self._weekly_config or weekly_core.default_config()
        if scope == "all":
            return base
        scopes = base.get("scopes") if isinstance(base, dict) else None
        override = (scopes or {}).get(scope)
        if isinstance(override, dict) and override.get("rewards"):
            merged = dict(base)
            merged["rewards"] = override.get("rewards") or []
            return merged
        return base

    def _weekly_payload(self, scope: str = "all") -> dict:
        scope = scope or "all"
        config = self._weekly_config_for(scope)
        rewards = weekly_core.reward_by_rank(config)
        top = []
        now_moment = datetime.now()
        week_start_text = weekly_core.period_start(now_moment).isoformat(timespec="seconds")
        week_now_text = now_moment.isoformat(timespec="seconds")
        if scope.startswith("isolated:"):
            rows = self.store.week_signin_rank(
                "group:" + scope[len("isolated:"):],
                week_start_text,
                week_now_text,
                weekly_core.MAX_RANKS,
                exclude=set(self._ui_admin_member_ids()),
            )
        elif scope.startswith("family:"):
            fam = scope[len("family:") :]
            fam_groups = []
            try:
                for item in self._group_options()["families"]:
                    if item["family"] == fam:
                        fam_groups = [g["group_id"] for g in item["groups"]]
                        break
            except Exception:
                fam_groups = []
            rows = self.store.family_rank(
                fam_groups, weekly_core.MAX_RANKS, exclude=self._ui_admin_member_ids()
            )
        else:
            excl = set(self._ui_admin_member_ids()) | self._isolated_member_ids()
            rows = self.store.week_signin_rank(
                "group:%", week_start_text, week_now_text, weekly_core.MAX_RANKS, exclude=excl
            )
        for index, row in enumerate(rows, start=1):
            reward = rewards.get(index)
            top.append(
                {
                    "rank": index,
                    "user_id": str(row.get("user_id") or ""),
                    "name": str(row.get("name") or ""),
                    "points": int(row.get("points") or 0),
                    "reward": weekly_core.reward_text(reward) if reward else "",
                    "empty": weekly_core.is_empty_reward(reward) if reward else False,
                }
            )

        records = []
        for rec in self.store.weekly_settlements(60):
            rec_scope = str(rec.get("scope") or "all")
            if rec_scope != scope:
                # 只显示当前选中的范围
                continue
            records.append(
                {
                    "id": int(rec.get("id") or 0),
                    "scope": rec_scope,
                    "scope_label": self._weekly_scope_label(rec_scope),
                    "week_key": str(rec.get("week_key") or ""),
                    "settled_at": str(rec.get("settled_at") or ""),
                    "trigger": str(rec.get("trigger") or ""),
                    "late": bool(rec.get("late")),
                    "status": str(rec.get("status") or ""),
                    "note": str(rec.get("note") or ""),
                    "top": rec.get("snapshot") or [],
                }
            )

        return {
            "scope": scope,
            "scope_label": self._weekly_scope_label(scope),
            "scopes": [
                {"scope": item, "label": self._weekly_scope_label(item)}
                for item in self._weekly_scopes()
            ],
            "config": config,
            "status": self._weekly_status(scope),
            "top": top,
            "records": records,
            "catalog": self._weekly_catalog(),
        }

    # ------------------------------------------------------------------ 后台 Web API
    def _register_web_apis(self) -> None:
        """注册可视化后台用到的数据接口。路由必须以插件名开头。"""
        if not WEB_API_READY:
            return
        register = getattr(self.context, "register_web_api", None)
        if not callable(register):
            return

        routes = (
            (f"/{PLUGIN_NAME}/overview", self._page_overview, ["GET"], "总览统计"),
            (f"/{PLUGIN_NAME}/ui/logo", self._page_ui_logo, ["GET"], "自定义图标"),
            (f"/{PLUGIN_NAME}/ui/logo/save", self._page_ui_logo_save, ["POST"], "保存自定义图标"),
            (f"/{PLUGIN_NAME}/groups", self._page_groups, ["GET"], "群列表"),
            (f"/{PLUGIN_NAME}/users", self._page_users, ["GET"], "群成员积分"),
            (f"/{PLUGIN_NAME}/ledger", self._page_ledger, ["GET"], "积分流水"),
            (f"/{PLUGIN_NAME}/exchanges", self._page_exchanges, ["GET"], "兑换记录"),
            (f"/{PLUGIN_NAME}/rank", self._page_rank, ["GET"], "积分排行榜"),
            (
                f"/{PLUGIN_NAME}/rank/families/save",
                self._page_rank_families_save,
                ["POST"],
                "保存家族设置",
            ),
            (
                f"/{PLUGIN_NAME}/rank/isolated/save",
                self._page_isolated_save,
                ["POST"],
                "保存独立群",
            ),
            (f"/{PLUGIN_NAME}/qq/avatar", self._page_qq_avatar, ["GET"], "QQ 成员头像"),
            (f"/{PLUGIN_NAME}/sign", self._page_sign, ["GET"], "每日签到"),
            (f"/{PLUGIN_NAME}/sign/config", self._page_sign_save, ["POST"], "保存签到配置"),
            (f"/{PLUGIN_NAME}/sign/do", self._page_sign_do, ["POST"], "后台签到"),
            (f"/{PLUGIN_NAME}/clock", self._page_clock, ["GET"], "上下班打卡"),
            (f"/{PLUGIN_NAME}/clock/config", self._page_clock_config_save, ["POST"], "保存打卡配置"),
            (f"/{PLUGIN_NAME}/clock/action", self._page_clock_action, ["POST"], "代打卡"),
            (f"/{PLUGIN_NAME}/rate/config", self._page_rate_config, ["GET"], "指令规范"),
            (f"/{PLUGIN_NAME}/rate/bans", self._page_rate_bans, ["GET"], "当前限制"),
            (f"/{PLUGIN_NAME}/rate/unban", self._page_rate_unban, ["POST"], "解除限制"),
            (
                f"/{PLUGIN_NAME}/rate/config/save",
                self._page_rate_config_save,
                ["POST"],
                "保存防刷配置",
            ),
            (f"/{PLUGIN_NAME}/schedule/runs", self._page_schedule_runs, ["GET"], "定时消息发送历史"),
            (f"/{PLUGIN_NAME}/schedule/list", self._page_schedule_list, ["GET"], "定时消息列表"),
            (f"/{PLUGIN_NAME}/schedule/create", self._page_schedule_create, ["POST"], "创建定时消息"),
            (f"/{PLUGIN_NAME}/schedule/cancel", self._page_schedule_cancel, ["POST"], "取消定时消息"),
            (f"/{PLUGIN_NAME}/schedule/delete", self._page_schedule_delete, ["POST"], "删除定时消息"),
            (f"/{PLUGIN_NAME}/schedule/send_now", self._page_schedule_send_now, ["POST"], "立即发送定时消息"),
            (f"/{PLUGIN_NAME}/notify/targets", self._page_notify_targets, ["GET"], "推送目标列表"),
            (f"/{PLUGIN_NAME}/notify/send", self._page_notify_send, ["POST"], "发送自定义消息"),
            (f"/{PLUGIN_NAME}/weekly", self._page_weekly, ["GET"], "周榜结算"),
            (f"/{PLUGIN_NAME}/weekly/save", self._page_weekly_save, ["POST"], "保存周榜奖励"),
            (f"/{PLUGIN_NAME}/weekly/settle", self._page_weekly_settle, ["POST"], "结算周榜"),
            (
                f"/{PLUGIN_NAME}/weekly/delete",
                self._page_weekly_delete,
                ["POST"],
                "删除周榜记录",
            ),
            (f"/{PLUGIN_NAME}/shop", self._page_shop, ["GET"], "兑换商品库存"),
            (f"/{PLUGIN_NAME}/shop", self._page_shop_save, ["POST"], "保存商品配置"),
            (f"/{PLUGIN_NAME}/adjust", self._page_adjust, ["POST"], "加/扣积分"),
            (
                f"/{PLUGIN_NAME}/adjust/targets",
                self._page_adjust_targets,
                ["GET"],
                "批量调整对象人数",
            ),
            (f"/{PLUGIN_NAME}/identities", self._page_identities, ["GET"], "成员身份码"),
            (f"/{PLUGIN_NAME}/admins", self._page_admins, ["GET"], "管理员列表"),
            (f"/{PLUGIN_NAME}/admins", self._page_admins_save, ["POST"], "保存管理员"),
            (f"/{PLUGIN_NAME}/requests", self._page_requests, ["GET"], "积分申请"),
            (f"/{PLUGIN_NAME}/requests/review", self._page_requests_review, ["POST"], "审批申请"),
            (f"/{PLUGIN_NAME}/makeup-cards", self._page_makeup_cards, ["GET"], "补签卡"),
            (f"/{PLUGIN_NAME}/makeup-cards", self._page_makeup_cards_save, ["POST"], "发放补签卡"),
            (f"/{PLUGIN_NAME}/card-shop", self._page_card_shop, ["GET"], "补签卡售价"),
            (f"/{PLUGIN_NAME}/card-shop", self._page_card_shop_save, ["POST"], "保存补签卡售价"),
            (f"/{PLUGIN_NAME}/items", self._page_items, ["GET"], "虚拟物品列表"),
            (f"/{PLUGIN_NAME}/recycle", self._page_recycle, ["GET"], "回收商店"),
            (f"/{PLUGIN_NAME}/recycle", self._page_recycle_save, ["POST"], "保存回收设置"),
            (f"/{PLUGIN_NAME}/items/prices", self._page_recycle_save, ["POST"], "保存回收设置（旧）"),
            (f"/{PLUGIN_NAME}/items/grant", self._page_items_grant, ["POST"], "发放物品"),
            (f"/{PLUGIN_NAME}/recycle-records", self._page_recycle_records, ["GET"], "回收记录"),
            (f"/{PLUGIN_NAME}/lottery", self._page_lottery, ["GET"], "抽奖配置"),
            (f"/{PLUGIN_NAME}/lottery", self._page_lottery_save, ["POST"], "保存抽奖配置"),
            (f"/{PLUGIN_NAME}/lottery/records", self._page_lottery_records, ["GET"], "抽奖记录"),
            (
                f"/{PLUGIN_NAME}/lottery/check",
                self._page_lottery_check,
                ["GET"],
                "检查某个群能参与哪些奖池",
            ),
            (f"/{PLUGIN_NAME}/couples", self._page_couples, ["GET"], "恋爱关系"),
            (f"/{PLUGIN_NAME}/friends", self._page_friends, ["GET"], "友谊团队"),
        )
        for route, handler, methods, desc in routes:
            try:
                register(route, handler, methods, desc)
            except Exception as exc:
                logger.warning(f"[points] 注册后台路由 {route} 失败：{exc}")

    def _group_admin_groups(self) -> list[dict]:
        """从群管插件的 state 里读全部群（群号、群名、人数），60 秒缓存。"""
        now = time.time()
        cache = getattr(self, "_group_admin_cache", None)
        if cache and now - cache[0] < 60:
            return cache[1]
        base = Path(get_astrbot_plugin_data_path()).parent
        candidates = [
            base / "plugin_data" / "astrbot_plugin_qq_group_admin" / "state.json",
            base / "config" / "astrbot_plugin_qq_group_admin_state.json",
        ]
        roster_counts: dict[str, int] = {}
        try:
            roster = Path(get_astrbot_plugin_data_path()).parent / "plugin_data" / "astrbot_plugin_qq_group_admin" / "roster.db"
            if roster.is_file():
                conn = sqlite3.connect(str(roster), timeout=2)
                try:
                    for row in conn.execute("SELECT scope, COUNT(*) FROM roster GROUP BY scope"):
                        roster_counts[str(row[0])] = int(row[1] or 0)
                finally:
                    conn.close()
        except Exception:
            roster_counts = {}
        groups: list[dict] = []
        for path in candidates:
            try:
                if not path.is_file():
                    continue
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            for gid, info in (data.get("groups") or {}).items():
                if not isinstance(info, dict):
                    continue
                try:
                    count = int(info.get("member_count") or 0)
                except (TypeError, ValueError):
                    count = 0
                groups.append(
                    {
                        "group_id": str(gid),
                        "name": str(info.get("name") or ""),
                        "member_count": count or roster_counts.get(str(gid), 0),
                    }
                )
            break
        self._group_admin_cache = (now, groups)
        return groups

    def _group_names(self) -> dict[str, str]:
        """群号 -> 群名映射，来自群管插件 state。"""
        return {
            item["group_id"]: item["name"]
            for item in self._group_admin_groups()
            if item["name"]
        }

    def _import_group_admin_groups(self) -> int:
        """把群管插件里的群并入群登记表（群名 + 人数）。"""
        try:
            return self.store.remember_groups(
                self._group_admin_groups(), source="group_admin"
            )
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[points] 导入群管群列表失败：{exc}")
            return 0

    def _scope_gid(self, scope: str) -> str:
        """scope 'group:XXXX' -> 'XXXX'。"""
        return scope.split(":", 1)[1] if scope.startswith("group:") else scope

    async def _page_ui_logo(self):
        return json_response({"data": str(self._cfg("ui_logo_data", "") or "")})

    async def _page_ui_logo_save(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        data = str(payload.get("data") or "")
        if not data.startswith("data:image/"):
            return error_response("只支持图片文件")
        if len(data) > 800_000:
            return error_response("图片太大了，换张 200KB 以内的")
        ok = await self._save_settings({"ui_logo_data": data})
        if not ok:
            return error_response("保存失败")
        return json_response({"ok": True})

    async def _page_overview(self):
        """总览：总群数/总用户数/总积分/总消耗 + 近 7 天趋势。"""
        self._import_group_admin_groups()
        db = self.store._db
        # UI 管理员 + 独立群的成员都不计入全服统计
        isolated_gids = set(self._isolated_groups())
        excl = sorted(
            {str(x).upper() for x in self._ui_admin_member_ids()}
            | self._isolated_member_ids()
        )
        ph = ",".join("?" for _ in excl) if excl else "''"
        excl_args = tuple(excl)

        # 群数按「有过积分流水的群」统计；用户数与总积分走全局钱包
        # 群数 = 有流水的群 ∪ 机器人见过的群（群登记表）
        ledger_groups = {
            self._scope_gid(str(row[0]))
            for row in db.execute(
                "SELECT DISTINCT scope FROM points_ledger WHERE scope LIKE 'group:%'"
            ).fetchall()
        }
        registry_groups = {
            str(item["group_id"]) for item in self.store.known_groups()
        }
        group_count = len((ledger_groups | registry_groups) - isolated_gids)
        user_count = db.execute(
            f"SELECT COUNT(*) FROM members WHERE scope = 'global' "
            f"AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ).fetchone()[0]
        total_points = db.execute(
            f"SELECT COALESCE(SUM(points), 0) FROM members WHERE scope = 'global' "
            f"AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ).fetchone()[0]
        # 消耗 = 玩家负向流水（兑换/补签/回收，排除后台调整）+ 抽奖花费
        # 抽奖是直接扣余额、不写 ledger 的，所以要单独加
        ledger_spent = db.execute(
            f"SELECT COALESCE(SUM(-delta), 0) FROM points_ledger "
            f"WHERE delta < 0 AND source != 'admin' AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ).fetchone()[0]
        lottery_spent = db.execute(
            f"SELECT COALESCE(SUM(cost_amount), 0) FROM lottery_records "
            f"WHERE cost_type = 'points' AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ).fetchone()[0]
        total_spent = int(ledger_spent or 0) + int(lottery_spent or 0)

        # 卡片副标题：把「总积分消耗」拆开，后台一眼看出花在哪
        spend_sources: dict[str, int] = {}
        for row in db.execute(
            f"SELECT source, SUM(-delta) AS s FROM points_ledger "
            f"WHERE delta < 0 AND source != 'admin' AND UPPER(user_id) NOT IN ({ph}) "
            f"GROUP BY source",
            excl_args,
        ):
            spend_sources[str(row["source"] or "other")] = int(row["s"] or 0)
        if int(lottery_spent or 0):
            spend_sources["lottery"] = int(spend_sources.get("lottery", 0)) + int(
                lottery_spent or 0
            )
        points_user_count = db.execute(
            f"SELECT COUNT(*) FROM members WHERE scope = 'global' AND points > 0 "
            f"AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ).fetchone()[0]

        # 趋势：按 range 切换粒度（1 天按小时 / 7 天、30 天按天 / 全部按月）
        rng = "7d"
        try:
            if request is not None and request.query:
                rng = str(request.query.get("range") or "7d").lower()
        except Exception:
            rng = "7d"
        if rng not in ("1d", "7d", "30d", "all"):
            rng = "7d"

        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if rng == "1d":
            labels = [(f"{today}T{h:02d}", f"{h:02d}") for h in range(24)]
            start = today
            gran = "hour"
            range_label = f"{today} 00:00 ~ 23:59"
        elif rng in ("7d", "30d"):
            days = 7 if rng == "7d" else 30
            start = (now - timedelta(days=days - 1)).strftime("%Y-%m-%d")
            labels = [
                (
                    (now - timedelta(days=i)).strftime("%Y-%m-%d"),
                    (now - timedelta(days=i)).strftime("%m-%d"),
                )
                for i in range(days - 1, -1, -1)
            ]
            gran = "day"
            range_label = (
                f"{today}（1 天）" if start == today else f"{start} ~ {today}"
            )
        else:
            ledger_min = db.execute(
                f"SELECT MIN(created_at) FROM points_ledger WHERE UPPER(user_id) NOT IN ({ph})",
                excl_args,
            ).fetchone()[0]
            month_start = str(ledger_min or "")[:7] or now.strftime("%Y-%m")
            labels = []
            yy, mm = int(month_start[:4]), int(month_start[5:7])
            while (yy, mm) <= (now.year, now.month):
                labels.append((f"{yy:04d}-{mm:02d}", f"{yy % 100:02d}-{mm:02d}"))
                mm += 1
                if mm > 12:
                    mm = 1
                    yy += 1
            start = month_start
            gran = "month"
            first_day = str(ledger_min or "")[:10] or today
            range_label = (
                first_day if first_day == today else f"{first_day} ~ {today}"
            )

        def _bucket(ts: str) -> str:
            ts = str(ts or "")
            if gran == "hour":
                return ts[:13]
            if gran == "month":
                return ts[:7]
            return ts[:10]

        buckets = {key: {"earned": 0, "spent": 0} for key, _ in labels}
        for row in db.execute(
            f"SELECT created_at, delta, source FROM points_ledger "
            f"WHERE UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ):
            ts = str(row["created_at"] or "")
            if not ts or ts[:10] < start:
                continue
            key = _bucket(ts)
            if key not in buckets:
                continue
            delta = int(row["delta"] or 0)
            if delta > 0:
                buckets[key]["earned"] += delta
            elif str(row["source"] or "") != "admin":
                buckets[key]["spent"] += -delta
        for row in db.execute(
            f"SELECT created_at, cost_amount FROM lottery_records "
            f"WHERE cost_type = 'points' AND UPPER(user_id) NOT IN ({ph})",
            excl_args,
        ):
            ts = str(row["created_at"] or "")
            if not ts or ts[:10] < start:
                continue
            key = _bucket(ts)
            if key in buckets:
                buckets[key]["spent"] += int(row["cost_amount"] or 0)

        trend = [
            {
                "date": label,
                "earned": buckets[key]["earned"],
                "spent": buckets[key]["spent"],
            }
            for key, label in labels
        ]

        return json_response({
            "group_count": int(group_count or 0),
            "isolated_group_count": len(self._isolated_groups()),
            "isolated_user_count": len(self._isolated_member_ids()),
            "user_count": int(user_count or 0),
            "total_points": int(total_points or 0),
            "total_spent": int(total_spent or 0),
            "spend_sources": spend_sources,
            "points_user_count": int(points_user_count or 0),
            "ledger_group_count": len(ledger_groups),
            "trend": trend,
            "trend_range": range_label,
        })

    async def _remember_event_group(self, event: AstrMessageEvent) -> None:
        """每条群消息顺手登记群号和群名，后台群下拉就能自动出现。

        QQ 官方机器人消息里的 group_name 通常为空，用 event.get_group() 走
        平台 API 拉一次（AstrBot 自带 1 小时缓存）；旧写法继续兜底。
        """
        gid = self._group_id(event)
        if not gid:
            return
        name = ""
        try:
            group = await event.get_group()
            name = str(getattr(group, "group_name", "") or "").strip()
        except Exception:
            name = ""
        if not name:
            try:
                group = getattr(getattr(event, "message_obj", None), "group", None)
                name = str(getattr(group, "group_name", "") or "").strip()
            except Exception:
                name = ""
        if gid in self._seen_groups and not name:
            return
        try:
            self.store.remember_group(gid, name, source="message")
            self._seen_groups.add(gid)
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[points] 登记群 {gid} 失败：{exc}")

    def _remember_speaker(self, event: AstrMessageEvent) -> None:
        """任何群消息都记一笔成员足迹，后台不用等他签到或申请积分。

        同一个人 5 分钟内只写一次库，避免刷屏时每条消息都落盘。
        """
        if not self.collect_members:
            return
        gid = self._group_id(event)
        uid = self._user_id(event)
        if not gid or not uid:
            return
        key = f"{gid}:{uid}"
        now = time.time()
        if now - self._speaker_seen.get(key, 0.0) < 300:
            return
        if len(self._speaker_seen) > 5000:
            self._speaker_seen.clear()
        self._speaker_seen[key] = now
        name = self._sender_name(event)
        try:
            remember = getattr(self.store, "remember_group_member", None)
            if callable(remember):
                remember(gid, uid, name)
            else:
                # 兼容热重载：旧模块还没有这个方法时直接落表
                self.store._db.execute(
                    "INSERT INTO group_seen (group_id, user_id, name, last_seen) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(group_id, user_id) DO UPDATE SET "
                    " name = CASE WHEN excluded.name != '' THEN excluded.name ELSE group_seen.name END, "
                    " last_seen = excluded.last_seen",
                    (gid, uid, name, time.strftime("%Y-%m-%dT%H:%M:%S")),
                )
                self.store._db.commit()
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[points] 记成员足迹失败：{exc}")

    async def _sync_groups_from_platform(self, force: bool = False) -> int:
        """从 OneBot 平台拉取机器人所在的群列表（5 分钟内不重复拉）。"""
        now = time.time()
        if not force and now - self._groups_synced_at < 300:
            return 0
        self._groups_synced_at = now
        context = getattr(self, "context", None)
        manager = getattr(context, "platform_manager", None) if context else None
        insts = list(getattr(manager, "platform_insts", []) or []) if manager else []
        changed = 0
        for inst in insts:
            try:
                meta = inst.meta()
                platform_name = str(getattr(meta, "name", ""))
            except Exception:
                continue
            if platform_name == "qq_official":
                # QQ 官方机器人：逐个群拉 /v2/groups/{openid}/info
                try:
                    from astrbot.core.platform.sources.qqofficial.qqofficial_group_info import (
                        get_qq_group,
                    )
                    from astrbot.api.platform import Group as _PlatformGroup
                except Exception:
                    continue
                try:
                    client = inst.get_client()
                    gids = [
                        str(r["group_id"])
                        for r in self.store._db.execute(
                            "SELECT group_id FROM group_registry ORDER BY last_seen DESC LIMIT 200"
                        )
                    ]
                except Exception:
                    continue
                payload = []
                for gid in gids:
                    try:
                        group = await asyncio.wait_for(
                            get_qq_group(client, _PlatformGroup(group_id=gid)), timeout=6
                        )
                    except Exception:
                        continue
                    gname = str(getattr(group, "group_name", "") or "").strip()
                    if gname:
                        payload.append(
                            {
                                "group_id": gid,
                                "name": gname,
                                "member_count": int(getattr(group, "member_count", 0) or 0),
                            }
                        )
                if payload:
                    changed += self.store.remember_groups(payload, source="platform")
                continue
            if platform_name != "aiocqhttp":
                continue
            try:
                client = inst.get_client()
                result = await asyncio.wait_for(
                    client.call_action("get_group_list"), timeout=8
                )
            except Exception as exc:
                logger.debug(f"[points] 拉取平台群列表失败：{exc}")
                continue
            rows = result.get("data") if isinstance(result, dict) else result
            if not isinstance(rows, list):
                continue
            payload = []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                payload.append(
                    {
                        "group_id": item.get("group_id"),
                        "name": item.get("group_name") or item.get("name") or "",
                        "member_count": item.get("member_count") or 0,
                    }
                )
            changed += self.store.remember_groups(payload, source="platform")
        if changed:
            logger.info(f"[points] 已从平台同步 {changed} 个群到群登记表")
        return changed

    async def _page_groups(self):
        """群列表：机器人所在的群 + 有过积分流水的群。"""
        self._import_group_admin_groups()
        try:
            await self._sync_groups_from_platform()
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[points] 同步群列表失败：{exc}")
        db = self.store._db
        names = self._group_names()
        excl = self._ui_admin_member_ids()
        ph = ",".join("?" for _ in excl) if excl else "''"
        rows = db.execute(
            f"SELECT scope, COUNT(DISTINCT user_id) AS users, "
            f"COALESCE(SUM(delta),0) AS points "
            f"FROM points_ledger WHERE scope LIKE 'group:%' "
            f"AND UPPER(user_id) NOT IN ({ph}) "
            f"GROUP BY scope",
            tuple(excl),
        ).fetchall()
        stats = {self._scope_gid(r["scope"]): r for r in rows}
        registry = {str(g["group_id"]): g for g in self.store.known_groups()}
        groups = []
        for gid in set(registry) | set(stats):
            reg = registry.get(gid) or {}
            stat = stats.get(gid)
            groups.append(
                {
                    "group_id": gid,
                    "name": str(reg.get("name") or "") or names.get(gid, ""),
                    "users": int(stat["users"] or 0) if stat else 0,
                    "points": int(stat["points"] or 0) if stat else 0,
                    "members": int(reg.get("member_count") or 0),
                    "source": str(reg.get("source") or ("ledger" if stat else "")),
                    "last_seen": str(reg.get("last_seen") or ""),
                }
            )
        groups.sort(key=lambda g: (-g["users"], -g["points"], g["group_id"]))
        return json_response(groups)

    async def _page_users(self):
        """某群成员的积分列表。"""
        gid = str(request.query.get("group", "") or "").strip() if request else ""
        scope = f"group:{gid}" if gid else ""
        db = self.store._db
        if not scope:
            return error_response("缺少 group 参数")
        try:
            seen = [
                str(row[0])
                for row in db.execute(
                    "SELECT user_id FROM group_seen WHERE group_id = ?", (gid,)
                )
            ]
        except Exception:
            seen = []
        ledger_ids = [
            str(row[0])
            for row in db.execute(
                "SELECT DISTINCT user_id FROM points_ledger WHERE scope = ?", (scope,)
            )
        ]
        ids = list(dict.fromkeys(seen + ledger_ids))
        if not ids:
            return json_response([])
        placeholders = ",".join("?" for _ in ids)
        rows = db.execute(
            "SELECT m.user_id, m.name, m.points, m.streak, m.total_days, m.last_sign, "
            "       COALESCE((SELECT SUM(CASE WHEN delta > 0 THEN delta ELSE 0 END) "
            "                 FROM points_ledger WHERE scope = ? AND user_id = m.user_id), 0) AS group_earned "
            f"FROM members m WHERE m.scope = 'global' AND m.user_id IN ({placeholders}) "
            "ORDER BY m.points DESC",
            (scope, *ids),
        ).fetchall()

        # 只在群里说过话、还没被建账户的人，补成 0 分展示
        known = {str(row["user_id"]) for row in rows}
        extra_ids = [uid for uid in seen if uid not in known]
        if extra_ids:
            extra_ph = ",".join("?" for _ in extra_ids)
            extra = db.execute(
                "SELECT user_id, name, 0 AS points, 0 AS streak, 0 AS total_days, "
                "NULL AS last_sign, 0 AS group_earned "
                f"FROM group_seen WHERE group_id = ? AND user_id IN ({extra_ph})",
                (gid, *extra_ids),
            ).fetchall()
            rows = list(rows) + list(extra)
        excl = self._ui_admin_member_ids()
        out = []
        for r in rows:
            item = dict(r)
            is_ui = str(item["user_id"]).upper() in excl
            item["is_ui_admin"] = is_ui
            if is_ui:
                item["points"] = None
                item["group_earned"] = None
            out.append(item)
        return json_response(out)

    async def _page_ledger(self):
        """积分流水（可按群/用户筛）。"""
        gid = str(request.query.get("group", "") or "").strip() if request else ""
        uid = str(request.query.get("user", "") or "").strip() if request else ""
        limit = 200
        db = self.store._db
        where = []
        params: list[Any] = []
        if gid:
            where.append("l.scope=?")
            params.append(f"group:{gid}")
        if uid:
            where.append("l.user_id=?")
            params.append(uid)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        rows = db.execute(
            f"SELECT l.scope, l.user_id, l.delta, l.source, l.note, l.created_at, "
            f"       m.name AS user_name "
            f"FROM points_ledger l "
            f"LEFT JOIN members m ON m.scope = l.scope AND m.user_id = l.user_id"
            f"{clause} ORDER BY l.id DESC LIMIT {limit}",
            params,
        ).fetchall()
        names = self._group_names()
        out = []
        for r in rows:
            d = dict(r)
            d["group_id"] = self._scope_gid(d["scope"])
            d["group_name"] = names.get(d["group_id"], "")
            d["user_name"] = d.get("user_name") or ""
            out.append(d)
        return json_response(out)

    async def _page_exchanges(self):
        """兑换记录（带兑换人昵称与群名）。"""
        db = self.store._db
        rows = db.execute(
            "SELECT e.scope, e.user_id, e.item, e.cost, e.created_at, "
            "       m.name AS user_name "
            "FROM exchanges e "
            "LEFT JOIN members m ON m.scope = e.scope AND m.user_id = e.user_id "
            "ORDER BY e.id DESC LIMIT 200"
        ).fetchall()
        names = self._group_names()
        out = []
        for r in rows:
            d = dict(r)
            d["group_id"] = self._scope_gid(d["scope"])
            d["group_name"] = names.get(d["group_id"], "")
            d["user_name"] = d.get("user_name") or ""
            out.append(d)
        return json_response(out)

    def _isolated_groups(self) -> list[str]:
        """被拆成独立统计范围的群：配置项 isolated_groups（JSON 数组）。"""
        raw = self._cfg("isolated_groups", "")
        if isinstance(raw, list):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "[]"))
            except Exception:
                data = []
        return (
            [str(gid).strip() for gid in data if str(gid).strip()]
            if isinstance(data, list)
            else []
        )

    def _isolated_member_map(self) -> dict[str, str]:
        """user_id -> 所属独立群（取最近活跃的那个）。"""
        gids = self._isolated_groups()
        if not gids:
            return {}
        ph = ",".join("?" for _ in gids)
        out: dict[str, str] = {}
        try:
            rows = self.store._db.execute(
                f"SELECT user_id, group_id, MAX(last_seen) AS last_seen "
                f"FROM group_seen WHERE group_id IN ({ph}) GROUP BY user_id",
                gids,
            ).fetchall()
        except Exception:
            rows = []
        for row in rows:
            out[str(row["user_id"])] = str(row["group_id"])
        return out

    def _isolated_group_member_sum(self) -> int:
        """独立群的当前人数（按群登记表汇总，不含已退群的历史成员）。"""
        total = 0
        for gid in self._isolated_groups():
            try:
                row = self.store._db.execute(
                    "SELECT member_count FROM group_registry WHERE group_id = ?",
                    (str(gid),),
                ).fetchone()
                total += int(row[0] or 0) if row else 0
            except Exception:
                continue
        return total

    def _isolated_member_ids(self) -> set[str]:
        return {uid.upper() for uid in self._isolated_member_map()}

    def _scope_members(self, scope: str) -> set[str] | None:
        """范围的成员集合：all 返回 None（用排除法），isolated:<gid> 返回该群成员。"""
        if scope.startswith("isolated:"):
            gid = scope[len("isolated:") :]
            try:
                rows = self.store._db.execute(
                    "SELECT user_id FROM group_seen WHERE group_id = ?", (gid,)
                ).fetchall()
            except Exception:
                rows = []
            return {str(row[0]) for row in rows if row[0]}
        return None

    def _group_families(self) -> list[dict]:
        """手动配置的家族：[{name, groups:[群号]}]，存在配置项 group_families。"""
        raw = self._cfg("group_families", "")
        if isinstance(raw, list):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "[]"))
            except Exception:
                data = []
        out = []
        for item in data if isinstance(data, list) else []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            groups = [
                str(gid).strip()
                for gid in (item.get("groups") or [])
                if str(gid).strip()
            ]
            if name and groups:
                out.append({"name": name, "groups": groups})
        return out

    def _family_exclude(self) -> list[str]:
        """被隐藏的自动家族名：存在配置项 family_exclude。"""
        raw = self._cfg("family_exclude", "")
        if isinstance(raw, list):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "[]"))
            except Exception:
                data = []
        return (
            [str(x).strip() for x in data if str(x).strip()]
            if isinstance(data, list)
            else []
        )

    def _family_exclude_groups(self) -> list[str]:
        """被移出自动家族的群号：存在配置项 family_exclude_groups。"""
        raw = self._cfg("family_exclude_groups", "")
        if isinstance(raw, list):
            data = raw
        else:
            try:
                data = json.loads(str(raw or "[]"))
            except Exception:
                data = []
        return (
            [str(x).strip() for x in data if str(x).strip()]
            if isinstance(data, list)
            else []
        )

    def _active_excluded_groups(self) -> list[str]:
        """只保留仍生效的「移出家族」记录。

        家族被隐藏、或该群已归到手动家族时，旧的移出记录不再展示。
        """
        hidden = set(self._family_exclude())
        manual = {
            str(gid)
            for fam in self._group_families()
            for gid in fam["groups"]
        }
        by_id = {item["group_id"]: item for item in self._group_options()["groups"]}
        raw = self._family_exclude_groups()

        # 某个家族被移出到只剩 1 个群时，家族已经名存实亡，移出记录一起失效
        fam_groups: dict[str, list[str]] = {}
        for item in by_id.values():
            fam = group_family(item["name"])
            if fam:
                fam_groups.setdefault(fam, []).append(item["group_id"])
        raw_set = set(raw)
        dead: set[str] = set()
        for fam, gids in fam_groups.items():
            if fam in hidden:
                dead.update(gids)
                continue
            remaining = [gid for gid in gids if gid not in raw_set]
            if len(remaining) < 2:
                dead.update(gids)

        out: list[str] = []
        for gid in raw:
            item = by_id.get(gid)
            if not item or gid in manual or gid in dead:
                continue
            out.append(gid)
        return out

    def _group_options(self) -> list[dict]:
        """排行页的群下拉：登记过的群 + 有积分/抽奖记录的群（新群自动出现）。"""
        db = self.store._db
        names = self._group_names()
        gids: set[str] = set()
        for row in db.execute(
            "SELECT DISTINCT scope FROM points_ledger WHERE scope LIKE 'group:%'"
        ):
            gid = self._scope_gid(str(row[0]))
            if gid:
                gids.add(gid)
        for row in db.execute(
            "SELECT DISTINCT scope FROM lottery_records WHERE scope LIKE 'group:%'"
        ):
            gid = self._scope_gid(str(row[0]))
            if gid:
                gids.add(gid)
        for item in self.store.known_groups():
            gid = str(item.get("group_id") or "")
            if not gid:
                continue
            gids.add(gid)
            if item.get("name") and not names.get(gid):
                names[gid] = str(item["name"])
        out = [
            {"group_id": gid, "name": names.get(gid) or f"群 {gid[:8]}"}
            for gid in gids
        ]
        out.sort(key=lambda item: item["name"])

        # 家族：手动配置优先，剩下的按群名自动识别（同前缀至少 2 个群）
        families = []
        assigned: set[str] = set()
        by_id = {item["group_id"]: item for item in out}
        for fam in self._group_families():
            items = [by_id[gid] for gid in fam["groups"] if gid in by_id]
            if not items:
                continue
            families.append(
                {"family": fam["name"], "groups": items, "manual": True}
            )
            assigned.update(item["group_id"] for item in items)

        fam_map: dict[str, list[dict]] = {}
        excluded_groups = set(self._family_exclude_groups())
        for item in out:
            if item["group_id"] in assigned or item["group_id"] in excluded_groups:
                continue
            fam = group_family(item["name"])
            if fam:
                fam_map.setdefault(fam, []).append(item)
        excluded = set(self._family_exclude())
        for fam, items in fam_map.items():
            if fam in excluded:
                continue
            if len(items) >= 2:
                families.append(
                    {"family": fam, "groups": items, "manual": False}
                )

        families.sort(key=lambda item: item["family"])
        return {"groups": out, "families": families}

    async def _page_isolated_save(self):
        """保存独立群：这些群从全服拆出去单独统计。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        groups = [
            str(gid).strip()
            for gid in (payload.get("groups") or [])
            if str(gid).strip()
        ]
        ok = await self._save_settings(
            {"isolated_groups": json.dumps(groups, ensure_ascii=False)}
        )
        if not ok:
            return error_response("保存失败")
        return json_response({"ok": True, "groups": groups})

    async def _page_rank_families_save(self):
        """保存手动家族配置：{families: [{name, groups: [gid]}]}。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        cleaned = []
        for item in payload.get("families") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            groups = [
                str(gid).strip()
                for gid in (item.get("groups") or [])
                if str(gid).strip()
            ]
            if name and groups:
                cleaned.append({"name": name, "groups": groups})
        exclude = [
            str(name).strip()
            for name in (payload.get("exclude") or [])
            if str(name).strip()
        ]
        exclude_groups = [
            str(gid).strip()
            for gid in (payload.get("exclude_groups") or [])
            if str(gid).strip()
        ]
        ok = await self._save_settings(
            {
                "group_families": json.dumps(cleaned, ensure_ascii=False),
                "family_exclude": json.dumps(exclude, ensure_ascii=False),
                "family_exclude_groups": json.dumps(exclude_groups, ensure_ascii=False),
            }
        )
        if not ok:
            return error_response("保存失败")
        return json_response(
            {
                "ok": True,
                "families": cleaned,
                "exclude": exclude,
                "exclude_groups": exclude_groups,
            }
        )

    async def _page_rank(self):
        """积分排行：group 为空看全服榜，传群号看该群独立的群内榜。"""
        gid = ""
        family = ""
        scope = ""
        try:
            if request is not None and request.query:
                gid = str(request.query.get("group") or "").strip()
                family = str(request.query.get("family") or "").strip()
                scope = str(request.query.get("scope") or "").strip()
        except Exception:
            gid = ""
            family = ""
            scope = ""

        options = self._group_options()
        isolated = self._isolated_groups()
        isolated_members = self._isolated_member_ids()
        fam_groups: list[dict] = []
        if scope.startswith("isolated:"):
            gid = scope[len("isolated:") :]
            items = self.store.group_rank(
                gid, 100, exclude=self._ui_admin_member_ids()
            )
        elif family:
            fam = next(
                (item for item in options["families"] if item["family"] == family),
                None,
            )
            fam_groups = list(fam["groups"]) if fam else []
            items = self.store.family_rank(
                [g["group_id"] for g in fam_groups],
                100,
                exclude=self._ui_admin_member_ids(),
            )
            gid = ""
        elif gid:
            items = self.store.group_rank(
                gid, 100, exclude=self._ui_admin_member_ids()
            )
        else:
            # 全服榜：独立群的成员不进全服，避免混算
            excl = set(self._ui_admin_member_ids()) | isolated_members
            items = self.store.top_all(100, exclude=excl)

        return json_response(
            {
                "groups": options["groups"],
                "families": options["families"],
                "manual_families": self._group_families(),
                "excluded_families": self._family_exclude(),
                "excluded_group_ids": self._active_excluded_groups(),
                "isolated_groups": [
                    {
                        "group_id": item["group_id"],
                        "name": item["name"],
                    }
                    for item in options["groups"]
                    if item["group_id"] in isolated
                ],
                "scope": scope,
                "group_id": gid,
                "family": family,
                "family_groups": fam_groups,
                "items": items,
            }
        )

    def _sign_config(self) -> dict:
        return {
            "sign_enable": self._cfg_bool("sign_enable", True),
            "sign_base": self._cfg_int("sign_base", 10, minimum=0, maximum=10000),
            "sign_streak_bonus": self._cfg_int(
                "sign_streak_bonus", 2, minimum=0, maximum=1000
            ),
            "sign_bonus_cap": self._cfg_int(
                "sign_bonus_cap", 20, minimum=0, maximum=10000
            ),
            "sign_random_max": self._cfg_int(
                "sign_random_max", 5, minimum=0, maximum=1000
            ),
            "max_award_per_call": self._cfg_int(
                "max_award_per_call", 15, minimum=1, maximum=10000
            ),
            "daily_points_cap": self._cfg_int(
                "daily_points_cap", 50, minimum=0, maximum=100000
            ),
            "sign_replies": self._cfg_list("sign_replies"),
        }

    def _member_scope(self, user_id: str) -> str:
        """流水写到该用户最近活跃的群，找不到就用 panel。"""
        row = self.store._db.execute(
            "SELECT scope FROM points_ledger "
            "WHERE user_id = ? AND scope LIKE 'group:%' ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return str(row["scope"]) if row else "panel"

    async def _page_sign(self):
        """每日签到：状态、成员预估、奖励配置、最近记录。"""
        today = date.today()
        today_s = today.isoformat()
        yesterday_s = (today - timedelta(days=1)).isoformat()
        config = self._sign_config()
        db = self.store._db

        placeholders = ",".join("?" for _ in DAILY_SOURCES)
        daily_rows = db.execute(
            f"SELECT user_id, COALESCE(SUM(delta), 0) AS used "
            f"FROM points_ledger WHERE source IN ({placeholders}) AND delta > 0 "
            f"AND substr(created_at, 1, 10) = ? GROUP BY user_id",
            (*DAILY_SOURCES, today_s),
        ).fetchall()
        daily_map = {str(row["user_id"]): int(row["used"] or 0) for row in daily_rows}

        rows = db.execute(
            "SELECT user_id, name, points, streak, total_days, last_sign "
            "FROM members WHERE scope = 'global' ORDER BY points DESC, user_id ASC"
        ).fetchall()

        members = []
        for row in rows:
            uid = str(row["user_id"])
            used = daily_map.get(uid, 0)
            remaining = max(0, int(config["daily_points_cap"]) - used)
            est = sign_core.estimate(
                base=config["sign_base"],
                bonus=config["sign_streak_bonus"],
                cap=config["sign_bonus_cap"],
                rand_max=config["sign_random_max"],
                max_award=config["max_award_per_call"],
                remaining=remaining,
                streak=int(row["streak"] or 0),
                last_sign=str(row["last_sign"] or ""),
                today=today_s,
                yesterday=yesterday_s,
            )
            members.append(
                {
                    "user_id": uid,
                    "name": str(row["name"] or ""),
                    "short": identity.short(uid),
                    "points": int(row["points"] or 0),
                    "streak": int(row["streak"] or 0),
                    "total_days": int(row["total_days"] or 0),
                    "last_sign": str(row["last_sign"] or ""),
                    "today_signed": bool(est["already"]),
                    "daily_used": used,
                    "remaining": remaining,
                    "next_streak": est["next_streak"],
                    "estimate_min": est["min"],
                    "estimate_max": est["max"],
                }
            )

        today_row = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(delta), 0) FROM points_ledger "
            "WHERE source = 'signin' AND substr(created_at, 1, 10) = ?",
            (today_s,),
        ).fetchone()
        total_row = db.execute(
            "SELECT COUNT(*) FROM points_ledger WHERE source = 'signin'"
        ).fetchone()

        recent_rows = db.execute(
            "SELECT l.user_id, l.delta, l.created_at, COALESCE(m.name, '') AS name "
            "FROM points_ledger l "
            "LEFT JOIN members m ON m.scope = 'global' AND m.user_id = l.user_id "
            "WHERE l.source = 'signin' ORDER BY l.id DESC LIMIT 12"
        ).fetchall()

        return json_response(
            {
                "today": today_s,
                "config": config,
                "stats": {
                    "today_count": int(today_row[0] or 0),
                    "today_points": int(today_row[1] or 0),
                    "total_signs": int(total_row[0] or 0),
                    "members": len(members),
                },
                "members": members,
                "recent": [
                    {
                        "user_id": str(row["user_id"]),
                        "name": str(row["name"] or ""),
                        "short": identity.short(str(row["user_id"])),
                        "delta": int(row["delta"] or 0),
                        "created_at": str(row["created_at"] or ""),
                    }
                    for row in recent_rows
                ],
            }
        )

    async def _page_sign_save(self):
        """保存签到奖励/上限/随机回复。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        updates, error = sign_core.normalize_config(payload)
        if error:
            return error_response(error)
        if not await self._save_settings(updates):
            return error_response("保存失败，请查看日志")
        self.store.max_award_per_call = int(updates["max_award_per_call"])
        self.store.global_daily_cap = int(updates["daily_points_cap"])
        logger.info(
            "[points] 签到配置已更新：基础 %s，单次上限 %s，每日上限 %s，随机回复 %s 条",
            updates["sign_base"],
            updates["max_award_per_call"],
            updates["daily_points_cap"],
            len(updates["sign_replies"]),
        )
        return json_response({"ok": True, "config": self._sign_config()})

    async def _page_sign_do(self):
        """后台代签到：给选中成员执行一次签到，立即更新商城可用余额。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return error_response("缺少成员")
        row = self.store._db.execute(
            "SELECT user_id, name, points FROM members "
            "WHERE scope = 'global' AND UPPER(user_id) = UPPER(?) LIMIT 1",
            (uid,),
        ).fetchone()
        if row is None:
            return error_response("找不到这个成员，先让他在群里发过言")

        config = self._sign_config()
        if not config["sign_enable"]:
            return error_response("签到功能已关闭")

        uid = str(row["user_id"])
        name = str(row["name"] or "")
        before = int(row["points"] or 0)
        result = self.store.sign(
            self._member_scope(uid),
            uid,
            name,
            date.today(),
            base=config["sign_base"],
            bonus=config["sign_streak_bonus"],
            cap=config["sign_bonus_cap"],
            rand_max=config["sign_random_max"],
        )

        if not result["ok"]:
            return json_response(
                {
                    "ok": True,
                    "already": True,
                    "points": int(result["points"]),
                    "streak": int(result["streak"]),
                    "message": "今天已经签过了",
                }
            )

        detail = ""
        if result["gained"] > 0:
            raw = result["base"] + result["streak_points"] + result["lucky"]
            detail = (
                f"基础 {result['base']} + 连签 {result['streak_points']}"
                f" + 随机 {result['lucky']}"
            )
            if raw > result["gained"]:
                detail += f"，单次上限 {result['gained']}"
        reply = sign_core.render_reply(
            config["sign_replies"],
            {
                "name": name,
                "gained": result["gained"],
                "streak": result["streak"],
                "total_days": result["total_days"],
                "points": result["points"],
                "base": result["base"],
                "streak_points": result["streak_points"],
                "lucky": result["lucky"],
                "detail": detail,
            },
        )
        return json_response(
            {
                "ok": True,
                "already": False,
                "user_id": uid,
                "name": name,
                "before": before,
                "points": int(result["points"]),
                "gained": int(result["gained"]),
                "base": int(result["base"]),
                "streak_points": int(result["streak_points"]),
                "lucky": int(result["lucky"]),
                "streak": int(result["streak"]),
                "total_days": int(result["total_days"]),
                "detail": detail,
                "reply": reply,
                "today": date.today().isoformat(),
            }
        )

    def _clock_config(self) -> dict:
        return {
            "clock_enable": self._cfg_bool("clock_enable", True),
            "clock_standard_hours": self._cfg_int(
                "clock_standard_hours", 40, minimum=1, maximum=168
            ),
            "clock_points_per_hour": self._cfg_int(
                "clock_points_per_hour", 2, minimum=0, maximum=20
            ),
            "clock_points_daily_cap": self._cfg_int(
                "clock_points_daily_cap", 10, minimum=0, maximum=10000
            ),
        }

    def _clock_rankings(self, selected_gid: str, now: float) -> dict:
        """本周 / 本月 / 本年的「本群」与「全服」工时榜。

        全服按 user_id 合并所有群的班次；天数取跨群去重后的打卡日期。
        """
        clock_groups = self.clock.data.get("groups") or {}
        db = self.store._db
        member_rows = db.execute(
            "SELECT user_id, name FROM members WHERE scope = 'global'"
        ).fetchall()
        names = {
            str(row["user_id"]): str(row["name"] or "") for row in member_rows
        }
        now_dt = datetime.fromtimestamp(now)
        period_starts = {
            "week": clock_core.week_bounds(now)[0],
            "month": now_dt.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            ).timestamp(),
            "year": now_dt.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            ).timestamp(),
        }
        scopes = {
            "group": [f"group:{selected_gid}"] if selected_gid else [],
            "all": [str(key) for key in clock_groups],
        }
        result: dict[str, dict[str, list]] = {"group": {}, "all": {}}
        for scope_key, scope_list in scopes.items():
            for period_key, start in period_starts.items():
                agg: dict[str, dict] = {}
                for scope in scope_list:
                    users = (clock_groups.get(scope) or {}).get("users") or {}
                    for uid, node in users.items():
                        uid = str(uid)
                        for session in self.clock.get_sessions(scope, uid):
                            if session.start < start:
                                continue
                            elapsed = (
                                session.seconds
                                if not session.running
                                else max(0.0, now - session.start)
                            )
                            if elapsed <= 0:
                                continue
                            item = agg.setdefault(
                                uid,
                                {
                                    "user_id": uid,
                                    "name": names.get(uid)
                                    or str(node.get("name") or "")
                                    or uid,
                                    "seconds": 0.0,
                                    "days": set(),
                                },
                            )
                            item["seconds"] += elapsed
                            if session.date:
                                item["days"].add(session.date)
                rows = [
                    {
                        "user_id": item["user_id"],
                        "name": item["name"],
                        "seconds": int(item["seconds"]),
                        "days": len(item["days"]),
                    }
                    for item in agg.values()
                ]
                rows.sort(key=lambda row: (-row["seconds"], row["name"]))
                result[scope_key][period_key] = rows[:10]
        return result

    async def _page_clock(self):
        """上下班打卡：按群看状态、工时、排名与代打卡。"""
        query = request.query if request else {}
        want_gid = str(query.get("group", "") or "").strip()
        now = time.time()
        today_s = clock_core.today_str(now)
        week_start, week_end = clock_core.week_bounds(now)
        config = self._clock_config()
        daily_cap = self._cfg_int("daily_points_cap", 50, minimum=0, maximum=100000)
        max_award = self._cfg_int(
            "max_award_per_call", 15, minimum=1, maximum=10000
        )
        db = self.store._db
        clock_groups = self.clock.data.get("groups") or {}
        names = self._group_names()

        gids: list[str] = []
        for key in clock_groups:
            gid = self._scope_gid(str(key))
            if gid and gid not in gids:
                gids.append(gid)
        for row in db.execute(
            "SELECT DISTINCT scope FROM points_ledger WHERE scope LIKE 'group:%'"
        ).fetchall():
            gid = self._scope_gid(str(row["scope"]))
            if gid and gid not in gids:
                gids.append(gid)

        groups = []
        for gid in gids:
            scope = f"group:{gid}"
            users = (clock_groups.get(scope) or {}).get("users") or {}
            week_seconds = 0.0
            today_seconds = 0.0
            working = 0
            for uid in users:
                for session in self.clock.get_sessions(scope, str(uid)):
                    elapsed = (
                        session.seconds
                        if not session.running
                        else max(0.0, now - session.start)
                    )
                    if session.start >= week_start:
                        week_seconds += elapsed
                    if session.date == today_s:
                        today_seconds += elapsed
                    if session.running:
                        working += 1
            groups.append(
                {
                    "id": gid,
                    "name": names.get(gid) or f"群 {gid[:8]}",
                    "working": working,
                    "week_seconds": int(week_seconds),
                    "today_seconds": int(today_seconds),
                    "members": len(users),
                }
            )
        groups.sort(key=lambda item: (-item["week_seconds"], item["name"]))

        selected = want_gid if any(g["id"] == want_gid for g in groups) else ""
        if not selected and groups:
            selected = groups[0]["id"]

        members: list[dict] = []
        records: list[dict] = []
        ranking: list[dict] = []
        today_points = 0
        today_sessions = 0
        selected_group = next((g for g in groups if g["id"] == selected), None)
        rankings = self._clock_rankings(selected, now)

        if selected:
            scope = f"group:{selected}"
            clock_users = (clock_groups.get(scope) or {}).get("users") or {}
            ledger_ids = [
                str(row["user_id"])
                for row in db.execute(
                    "SELECT DISTINCT user_id FROM points_ledger WHERE scope = ?",
                    (scope,),
                ).fetchall()
            ]
            member_rows = db.execute(
                "SELECT user_id, name, points FROM members WHERE scope = 'global'"
            ).fetchall()
            member_map = {
                str(row["user_id"]): (str(row["name"] or ""), int(row["points"] or 0))
                for row in member_rows
            }

            placeholders = ",".join("?" for _ in DAILY_SOURCES)
            daily_rows = db.execute(
                f"SELECT user_id, COALESCE(SUM(delta), 0) AS used "
                f"FROM points_ledger WHERE source IN ({placeholders}) AND delta > 0 "
                f"AND substr(created_at, 1, 10) = ? GROUP BY user_id",
                (*DAILY_SOURCES, today_s),
            ).fetchall()
            daily_map = {
                str(row["user_id"]): int(row["used"] or 0) for row in daily_rows
            }
            clock_rows = db.execute(
                "SELECT user_id, COALESCE(SUM(delta), 0) AS pts "
                "FROM points_ledger WHERE scope = ? AND source = '打卡' "
                "AND delta > 0 AND substr(created_at, 1, 10) = ? GROUP BY user_id",
                (scope, today_s),
            ).fetchall()
            clock_map = {
                str(row["user_id"]): int(row["pts"] or 0) for row in clock_rows
            }
            today_points = sum(clock_map.values())

            candidates = set(str(uid) for uid in clock_users) | set(ledger_ids)
            for uid in candidates:
                node = clock_users.get(uid) or {}
                name, points = member_map.get(
                    uid, (str(node.get("name") or ""), 0)
                )
                sessions = self.clock.get_sessions(scope, uid)
                week_seconds = 0.0
                today_seconds = 0.0
                days: set[str] = set()
                for session in sessions:
                    elapsed = (
                        session.seconds
                        if not session.running
                        else max(0.0, now - session.start)
                    )
                    if session.start >= week_start:
                        week_seconds += elapsed
                    if session.date == today_s:
                        today_seconds += elapsed
                    if elapsed > 0:
                        days.add(session.date)
                    records.append(
                        {
                            "user_id": uid,
                            "name": name,
                            "date": session.date,
                            "start_ts": session.start,
                            "start_hm": clock_core.format_hm(session.start),
                            "end_hm": (
                                clock_core.format_hm(session.end)
                                if session.end
                                else ""
                            ),
                            "running": session.running,
                            "seconds": int(elapsed),
                            "duration": clock_core.format_duration(elapsed),
                        }
                    )

                open_session = self.clock.last_open_session(scope, uid)
                working = open_session is not None
                started_at = ""
                started_hm = ""
                estimate_points = 0
                estimate_hours = 0
                if open_session:
                    started_at = datetime.fromtimestamp(
                        open_session.start
                    ).isoformat(timespec="seconds")
                    started_hm = clock_core.format_hm(open_session.start)
                    if config["clock_points_per_hour"] > 0:
                        elapsed = max(0.0, now - open_session.start)
                        estimate_hours = int(elapsed / 3600 + 0.5)
                        if estimate_hours > 0:
                            remaining_clock = max(
                                0,
                                config["clock_points_daily_cap"]
                                - clock_map.get(uid, 0),
                            )
                            remaining_global = max(
                                0, daily_cap - daily_map.get(uid, 0)
                            )
                            estimate_points = max(
                                0,
                                min(
                                    estimate_hours
                                    * config["clock_points_per_hour"],
                                    max_award,
                                    remaining_clock,
                                    remaining_global,
                                ),
                            )

                members.append(
                    {
                        "user_id": uid,
                        "name": name,
                        "short": identity.short(uid),
                        "points": points,
                        "working": working,
                        "started_at": started_at,
                        "started_hm": started_hm,
                        "today_seconds": int(today_seconds),
                        "week_seconds": int(week_seconds),
                        "week_days": len(days),
                        "today_points": clock_map.get(uid, 0),
                        "estimate_hours": estimate_hours,
                        "estimate_points": estimate_points,
                    }
                )

            members.sort(
                key=lambda item: (
                    0 if item["working"] else 1,
                    -item["week_seconds"],
                    -item["points"],
                )
            )
            today_sessions = sum(1 for item in records if item["date"] == today_s)
            records.sort(key=lambda item: item["start_ts"], reverse=True)
            records = records[:20]
            ranking = rankings["group"]["week"]

        stats = {
            "working": int(selected_group["working"]) if selected_group else 0,
            "today_sessions": int(today_sessions),
            "today_seconds": (
                int(selected_group["today_seconds"]) if selected_group else 0
            ),
            "today_points": int(today_points),
            "week_seconds": (
                int(selected_group["week_seconds"]) if selected_group else 0
            ),
            "standard_hours": config["clock_standard_hours"],
        }

        return json_response(
            {
                "today": today_s,
                "config": config,
                "groups": groups,
                "selected": selected,
                "stats": stats,
                "members": members,
                "records": records,
                "ranking": ranking,
                "rankings": rankings,
            }
        )

    async def _page_clock_config_save(self):
        """保存上下班配置。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        updates, error = clock_core.normalize_config(payload)
        if error:
            return error_response(error)
        if not await self._save_settings(updates):
            return error_response("保存失败，请查看日志")
        logger.info(
            "[points] 打卡配置已更新：标准 %s 小时，%s 分/小时，每日上限 %s",
            updates["clock_standard_hours"],
            updates["clock_points_per_hour"],
            updates["clock_points_daily_cap"],
        )
        return json_response({"ok": True, "config": self._clock_config()})

    async def _page_clock_action(self):
        """后台代打卡：action=in 上班，action=out 下班。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        gid = str(payload.get("group_id") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        action = str(payload.get("action") or "").strip().lower()
        if not GID_RE.fullmatch(gid):
            return error_response("群号不合法")
        if not uid:
            return error_response("缺少成员")
        if action not in ("in", "out"):
            return error_response("action 只能是 in 或 out")

        row = self.store._db.execute(
            "SELECT user_id, name FROM members "
            "WHERE scope = 'global' AND UPPER(user_id) = UPPER(?) LIMIT 1",
            (uid,),
        ).fetchone()
        if row is None:
            return error_response("找不到这个成员，先让他在群里发过言")
        uid = str(row["user_id"])
        name = str(row["name"] or "")
        scope = f"group:{gid}"

        if action == "in":
            session = self.clock.clock_in(scope, uid, name)
            if session is None:
                open_session = self.clock.last_open_session(scope, uid)
                started = (
                    datetime.fromtimestamp(open_session.start).isoformat(
                        timespec="seconds"
                    )
                    if open_session
                    else ""
                )
                return json_response(
                    {
                        "ok": True,
                        "already": True,
                        "action": "in",
                        "started_at": started,
                        "started_hm": (
                            clock_core.format_hm(open_session.start)
                            if open_session
                            else ""
                        ),
                    }
                )
            self.clock.save()
            return json_response(
                {
                    "ok": True,
                    "already": False,
                    "action": "in",
                    "started_at": datetime.fromtimestamp(session.start).isoformat(
                        timespec="seconds"
                    ),
                    "started_hm": clock_core.format_hm(session.start),
                }
            )

        session = self.clock.clock_out(scope, uid, name)
        if session is None:
            return error_response("还没打上班卡，先上班再下班")
        self.clock.save()

        week_start, week_end = clock_core.week_bounds()
        sessions = self.clock.sessions_between(scope, uid, week_start, week_end)
        week_seconds = sum(item.seconds for item in sessions)
        days = len({item.date for item in sessions})
        info = self._settle_clock_points(scope, uid, name, session)
        return json_response(
            {
                "ok": True,
                "already": False,
                "action": "out",
                "seconds": int(session.seconds),
                "duration": clock_core.format_duration(session.seconds),
                "start_hm": clock_core.format_hm(session.start),
                "end_hm": (
                    clock_core.format_hm(session.end) if session.end else ""
                ),
                "week_seconds": int(week_seconds),
                "week_days": days,
                "points": info,
                "today": clock_core.today_str(),
            }
        )















    async def _qq_access_token(self) -> str:
        cache = getattr(self, "_qq_token_cache", None) or {}
        now = time.time()
        if cache.get("token") and float(cache.get("expires") or 0) > now + 60:
            return str(cache["token"])
        appid = str(self._cfg("qq_appid", "") or "").strip()
        secret = str(self._cfg("qq_secret", "") or "").strip()
        if not appid or not secret:
            return ""
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    "https://bots.qq.com/app/getAppAccessToken",
                    json={"appId": appid, "clientSecret": secret},
                ) as resp:
                    data = await resp.json(content_type=None)
            token = str((data or {}).get("access_token") or "")
            ttl = int((data or {}).get("expires_in") or 7200)
            if token:
                self._qq_token_cache = {"token": token, "expires": now + ttl}
            return token
        except Exception as exc:
            logger.warning(f"[points] 获取 QQ token 失败：{exc}")
            return ""

    async def _page_qq_avatar(self):
        query = {}
        try:
            if request is not None and request.query:
                query = dict(request.query)
        except Exception:
            query = {}
        uid = str(query.get("uid") or "").strip()
        if not uid:
            return error_response("缺少 uid")
        cache = getattr(self, "_qq_avatar_cache", None)
        if cache is None:
            cache = self._qq_avatar_cache = {}
        hit = cache.get(uid)
        if hit and time.time() - hit[0] < 3600:
            return json_response({"avatar": hit[1], "name": hit[2]})
        token = await self._qq_access_token()
        if not token:
            return json_response({"avatar": "", "name": "", "reason": "未配置 AppID/Secret"})
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=10)
            headers = {"Authorization": f"QQBot {token}"}
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(
                    f"https://api.sgroup.qq.com/v2/users/{uid}/info", headers=headers
                ) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.warning(f"[points] 查头像失败 {resp.status}: {body[:120]}")
                        return json_response({"avatar": "", "name": "", "reason": f"HTTP {resp.status}"})
                    data = await resp.json(content_type=None)
            avatar = str((data or {}).get("avatar") or "")
            name = str((data or {}).get("username") or "")
            cache[uid] = (time.time(), avatar, name)
            return json_response({"avatar": avatar, "name": name})
        except Exception as exc:
            logger.warning(f"[points] 查头像异常：{exc}")
            return json_response({"avatar": "", "name": "", "reason": str(exc)[:80]})













    def _event_reward_drops(self, event_id: str) -> list[dict]:
        path = self.data_dir / "event_rewards.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        rows = data.get(str(event_id)) or []
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = str(row.get("item_id") or "")
            try:
                chance = float(row.get("chance") or 0)
            except (TypeError, ValueError):
                chance = 0
            if item_id and 0 < chance <= 100:
                out.append({"item_id": item_id, "chance": chance})
        return out

    def _all_command_groups(self) -> list[dict]:
        """按分组返回全部指令：CENTER_GROUPS 打底，源码里新加的命令自动归入「其他指令」。"""
        grouped: dict[str, list[str]] = {}
        order: list[str] = []
        for group_name, cmds in CENTER_GROUPS:
            grouped[group_name] = list(cmds)
            order.append(group_name)
        known = {c for cmds in grouped.values() for c in cmds}
        extra: list[str] = []
        try:
            import ast as _ast

            src = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
            tree = _ast.parse(src)
            for node in _ast.walk(tree):
                if not isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                    continue
                for dec in node.decorator_list:
                    if (
                        isinstance(dec, _ast.Call)
                        and isinstance(dec.func, _ast.Attribute)
                        and dec.func.attr == "command"
                        and dec.args
                        and isinstance(dec.args[0], _ast.Constant)
                    ):
                        name = str(dec.args[0].value)
                        if name not in known and name not in extra:
                            extra.append(name)
        except Exception:
            extra = []
        if extra:
            grouped["其他指令"] = extra
            order.append("其他指令")
        return [{"group": g, "cmds": grouped[g]} for g in order if grouped.get(g)]

    async def _page_rate_config(self):
        return json_response(
            {
                "enable": self._cfg_bool("rate_enable", True),
                "window": self._cfg_int("rate_window", 60, 10, 600),
                "default": self._cfg_int("rate_default", 10, 1, 300),
                "steps": str(self._cfg("rate_ban_steps", "0,60,300,1800") or ""),
                "limits": self._cmd_limit_map(),
                "groups": self._all_command_groups(),
            }
        )

    async def _page_rate_config_save(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        try:
            window = max(10, min(600, int(payload.get("window") or 60)))
            default = max(1, min(300, int(payload.get("default") or 10)))
        except (TypeError, ValueError):
            return error_response("窗口和默认次数要填整数")
        limits = payload.get("limits")
        clean = {}
        if isinstance(limits, dict):
            for key, value in limits.items():
                key = str(key).strip()
                if not key:
                    continue
                try:
                    num = int(value)
                except (TypeError, ValueError):
                    continue
                if 0 < num <= 300 and num != default:
                    clean[key] = num
        steps = str(payload.get("steps") or "").replace("，", ",")
        updates = {
            "rate_enable": bool(payload.get("enable")),
            "rate_window": window,
            "rate_default": default,
            "rate_limits": json.dumps(clean, ensure_ascii=False),
            "rate_ban_steps": steps,
        }
        if not await self._save_settings(updates):
            return error_response("保存失败，请查看日志")
        return json_response({"ok": True, "limits": clean})

    async def _page_rate_bans(self):
        now = time.time()
        bans = getattr(self, "_rate_bans", {}) or {}
        viols = getattr(self, "_rate_violations", {}) or {}
        rows = []
        for uid, until in bans.items():
            until = float(until or 0)
            if until <= now:
                continue
            rows.append(
                {
                    "user_id": uid,
                    "short": identity.short(uid),
                    "left": int(until - now),
                    "violations": len(viols.get(uid, [])),
                }
            )
        rows.sort(key=lambda r: -r["left"])
        return json_response({"bans": rows[:50], "now": now})

    async def _page_rate_unban(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        uid = str(payload.get("user_id") or "").strip()
        if not uid:
            return error_response("缺少用户")
        self._unban(uid)
        return json_response({"ok": True})












    SCHEDULE_MAX_FUTURE_DAYS = 30

    def _ensure_schedule_table(self) -> None:
        try:
            self.store._db.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_kind TEXT NOT NULL DEFAULT 'group',
                    target_id TEXT NOT NULL,
                    target_name TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    send_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    sent_at TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT '',
                    repeat_type TEXT NOT NULL DEFAULT 'none',
                    run_count INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cols = {str(r[1]) for r in self.store._db.execute("PRAGMA table_info(scheduled_messages)")}
            for col, ddl in (
                ("repeat_type", "TEXT NOT NULL DEFAULT 'none'"),
                ("run_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_status", "TEXT NOT NULL DEFAULT ''"),
                ("last_error", "TEXT NOT NULL DEFAULT ''"),
                ("last_at", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col not in cols:
                    self.store._db.execute(f"ALTER TABLE scheduled_messages ADD COLUMN {col} {ddl}")
            self.store._db.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_message_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    schedule_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    ran_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            self.store._db.commit()
        except Exception:
            pass

    def _schedule_add(
        self, kind: str, target: str, target_name: str, content: str, send_at: str, repeat_type: str = "none"
    ) -> int:
        self._ensure_schedule_table()
        with self.store._db:
            cur = self.store._db.execute(
                "INSERT INTO scheduled_messages "
                "(target_kind, target_id, target_name, content, send_at, status, created_at, repeat_type) "
                "VALUES (?, ?, ?, ?, ?, 'pending', datetime('now'), ?)",
                (kind, target, target_name, content, send_at, repeat_type),
            )
            return int(cur.lastrowid or 0)

    @staticmethod
    def _repeat_matches(repeat_type: str, day) -> bool:
        weekday = day.isoweekday()
        if repeat_type == "daily":
            return True
        if repeat_type == "workday":
            return weekday <= 5
        if repeat_type == "holiday":
            return weekday >= 6
        return False

    @classmethod
    def _next_repeat_at(cls, repeat_type: str, current):
        if repeat_type in ("", "none"):
            return None
        times = current.time()
        for offset in range(1, 400):
            day = current.date() + timedelta(days=offset)
            if cls._repeat_matches(repeat_type, day):
                return datetime.combine(day, times)
        return None

    def _schedule_list(self, limit: int = 100) -> list[dict]:
        self._ensure_schedule_table()
        try:
            rows = self.store._db.execute(
                "SELECT * FROM scheduled_messages ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        except Exception:
            return []
        return [
            {
                "id": int(r["id"]),
                "target_kind": str(r["target_kind"]),
                "target_id": str(r["target_id"]),
                "target_name": str(r["target_name"] or ""),
                "content": str(r["content"]),
                "send_at": str(r["send_at"]),
                "status": str(r["status"]),
                "sent_at": str(r["sent_at"] or ""),
                "error": str(r["error"] or ""),
                "created_at": str(r["created_at"] or ""),
                "repeat_type": str(r["repeat_type"] or "none"),
                "run_count": int(r["run_count"] or 0),
                "last_status": str(r["last_status"] or ""),
                "last_error": str(r["last_error"] or ""),
                "last_at": str(r["last_at"] or ""),
            }
            for r in rows
        ]

    def _schedule_runs(self, sid: int, limit: int = 12) -> list[dict]:
        try:
            rows = self.store._db.execute(
                "SELECT status, detail, ran_at FROM scheduled_message_runs "
                "WHERE schedule_id = ? ORDER BY id DESC LIMIT ?",
                (int(sid), int(limit)),
            ).fetchall()
        except Exception:
            return []
        return [
            {"status": str(r["status"]), "detail": str(r["detail"] or ""), "ran_at": str(r["ran_at"] or "")}
            for r in rows
        ]

    def _schedule_due(self) -> list[dict]:
        """取出到点的待发送，并原子标记为发送中，避免多个循环重复发送。"""
        self._ensure_schedule_table()
        try:
            # 卡在「发送中」超过 10 分钟的，视为异常中断，放回待发送
            with self.store._db:
                self.store._db.execute(
                    "UPDATE scheduled_messages SET status='pending' "
                    "WHERE status='sending' AND send_at <= datetime('now','localtime','-10 minutes')"
                )
        except Exception:
            pass
        try:
            with self.store._db:
                rows = self.store._db.execute(
                    "SELECT id FROM scheduled_messages WHERE status = 'pending' "
                    "AND send_at <= datetime('now', 'localtime') ORDER BY send_at ASC LIMIT 20"
                ).fetchall()
                ids = [int(r["id"]) for r in rows]
                if not ids:
                    return []
                ph = ",".join("?" for _ in ids)
                self.store._db.execute(
                    f"UPDATE scheduled_messages SET status = 'sending' "
                    f"WHERE id IN ({ph}) AND status = 'pending'",
                    ids,
                )
            rows = self.store._db.execute(
                "SELECT * FROM scheduled_messages WHERE status = 'sending' "
                "AND send_at <= datetime('now', 'localtime') ORDER BY send_at ASC LIMIT 20"
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _schedule_finish(self, sid: int, status: str, error: str = "", next_at: str = "") -> None:
        try:
            with self.store._db:
                next_status = "pending" if next_at else status
                self.store._db.execute(
                    "UPDATE scheduled_messages SET status = ?, error = ?, "
                    "sent_at = CASE WHEN ? = 'sent' THEN datetime('now','localtime') ELSE sent_at END, "
                    "run_count = run_count + 1, last_status = ?, last_error = ?, "
                    "last_at = datetime('now','localtime'), "
                    "send_at = CASE WHEN ? <> '' THEN ? ELSE send_at END "
                    "WHERE id = ?",
                    (next_status, error[:300], status, status, error[:300], next_at, next_at, int(sid)),
                )
                self.store._db.execute(
                    "INSERT INTO scheduled_message_runs (schedule_id, status, detail, ran_at) "
                    "VALUES (?, ?, ?, datetime('now','localtime'))",
                    (int(sid), status, (error or "ok")[:300]),
                )
        except Exception:
            pass

    async def _push_message(self, kind: str, target: str, content: str) -> tuple[bool, str]:
        """真正发出去；返回 (成功?, 消息ID或错误)。"""
        token = await self._qq_access_token()
        if not token:
            return False, "没拿到 QQ token，检查 AppID/Secret"
        url = (
            f"https://api.sgroup.qq.com/v2/groups/{target}/messages"
            if kind == "group"
            else f"https://api.sgroup.qq.com/v2/users/{target}/messages"
        )
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=15)
            headers = {"Authorization": f"QQBot {token}", "Content-Type": "application/json"}
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json={"content": content, "msg_type": 0}, headers=headers) as resp:
                    text = await resp.text()
                    if resp.status != 200:
                        return False, f"HTTP {resp.status}: {text[:120]}"
                    data = await resp.json(content_type=None)
            return True, str(((data or {}).get("id") or "")) or "ok"
        except Exception as exc:
            return False, str(exc)[:160]

    async def _schedule_tick(self) -> None:
        for row in self._schedule_due():
            sid = int(row["id"])
            ok, info = await self._push_message(
                str(row["target_kind"]), str(row["target_id"]), str(row["content"])
            )
            next_at = ""
            repeat_type = str(row.get("repeat_type") or "none")
            if ok and repeat_type != "none":
                try:
                    current = datetime.strptime(str(row["send_at"]), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    current = datetime.now()
                nxt = self._next_repeat_at(repeat_type, current)
                if nxt:
                    next_at = nxt.strftime("%Y-%m-%d %H:%M:%S")
            self._schedule_finish(sid, "sent" if ok else "failed", "" if ok else info, next_at)

    async def _schedule_loop(self) -> None:
        import asyncio

        await asyncio.sleep(5)
        while True:
            try:
                await self._schedule_tick()
            except Exception as exc:
                logger.warning(f"[points] 定时消息扫描失败：{exc}")
            await asyncio.sleep(30)

    async def _page_schedule_list(self):
        return json_response({"items": self._schedule_list()})

    async def _page_schedule_create(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        kind = str(payload.get("kind") or "group").strip()
        target = str(payload.get("target") or "").strip()
        target_name = str(payload.get("target_name") or "").strip()
        content = str(payload.get("content") or "").strip()
        send_at = str(payload.get("send_at") or "").strip()
        repeat_type = str(payload.get("repeat_type") or "none").strip()
        if repeat_type not in ("none", "daily", "workday", "holiday"):
            return error_response("重复规则只能是 每天/工作日/假期")
        if kind not in ("group", "c2c"):
            return error_response("发送方式只能是群聊或私聊")
        if not target:
            return error_response("请选择发送目标")
        if not content:
            return error_response("消息内容不能为空")
        if len(content) > 1800:
            return error_response("消息太长，控制在 1800 字以内")
        try:
            when = datetime.strptime(send_at.replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                when = datetime.strptime(send_at.replace("T", " "), "%Y-%m-%d %H:%M")
            except ValueError:
                return error_response("发送时间格式不对，应为 YYYY-MM-DD HH:MM")
        now = datetime.now()
        if when <= now:
            return error_response("发送时间必须晚于当前时间")
        if (when - now).days > self.SCHEDULE_MAX_FUTURE_DAYS:
            return error_response(f"最多只能提前 {self.SCHEDULE_MAX_FUTURE_DAYS} 天预约")
        sid = self._schedule_add(
            kind, target, target_name, content, when.strftime("%Y-%m-%d %H:%M:%S"), repeat_type
        )
        if not sid:
            return error_response("写入失败，请查看日志")
        repeat_label = {"daily": "每天", "workday": "工作日", "holiday": "假期"}.get(repeat_type, "")
        tail = f"（{repeat_label}重复）" if repeat_label else "（仅一次）"
        return json_response(
            {
                "ok": True,
                "id": sid,
                "message": f"已创建 #{sid}：{when.strftime('%m-%d %H:%M')} 发送到{target_name or target[:8]}{tail}",
            }
        )

    async def _page_schedule_runs(self):
        query = {}
        try:
            if request is not None and request.query:
                query = dict(request.query)
        except Exception:
            query = {}
        sid = int(query.get("id") or 0)
        if not sid:
            return error_response("缺少记录 ID")
        return json_response({"items": self._schedule_runs(sid)})

    async def _page_schedule_cancel(self):
        payload = await request.json(default={}) or {}
        sid = int(payload.get("id") or 0)
        if not sid:
            return error_response("缺少记录 ID")
        try:
            with self.store._db:
                cur = self.store._db.execute(
                    "UPDATE scheduled_messages SET status='canceled' WHERE id=? AND status='pending'",
                    (sid,),
                )
        except Exception as exc:
            return error_response(f"取消失败：{exc}")
        if not cur.rowcount:
            return error_response("只能取消还没发送的记录")
        return json_response({"ok": True})

    async def _page_schedule_delete(self):
        payload = await request.json(default={}) or {}
        sid = int(payload.get("id") or 0)
        if not sid:
            return error_response("缺少记录 ID")
        try:
            with self.store._db:
                self.store._db.execute("DELETE FROM scheduled_messages WHERE id=?", (sid,))
        except Exception as exc:
            return error_response(f"删除失败：{exc}")
        return json_response({"ok": True})

    async def _page_schedule_send_now(self):
        payload = await request.json(default={}) or {}
        sid = int(payload.get("id") or 0)
        if not sid:
            return error_response("缺少记录 ID")
        rows = [x for x in self._schedule_list(500) if x["id"] == sid]
        if not rows:
            return error_response("记录不存在")
        row = rows[0]
        if row["status"] == "sent":
            return error_response("这条已经发送过了")
        ok, info = await self._push_message(row["target_kind"], row["target_id"], row["content"])
        next_at = ""
        repeat_type = str(row.get("repeat_type") or "none")
        if ok and repeat_type != "none":
            try:
                current = datetime.strptime(str(row["send_at"]), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                current = datetime.now()
            nxt = self._next_repeat_at(repeat_type, current)
            if nxt:
                next_at = nxt.strftime("%Y-%m-%d %H:%M:%S")
        self._schedule_finish(sid, "sent" if ok else "failed", "" if ok else info, next_at)
        if not ok:
            return error_response(f"发送失败：{info}")
        return json_response({"ok": True, "message_id": info})


    async def _page_notify_targets(self):
        groups = []
        try:
            for r in self.store._db.execute(
                "SELECT group_id, name, last_seen FROM group_registry ORDER BY last_seen DESC LIMIT 200"
            ):
                groups.append(
                    {
                        "id": str(r["group_id"]),
                        "name": str(r["name"] or ""),
                        "last_seen": str(r["last_seen"] or ""),
                    }
                )
        except Exception:
            groups = []
        return json_response({"groups": groups})

    @staticmethod
    def _notify_error_brief(info: str) -> str:
        """把平台返回的长错误压成一句人话。"""
        text = str(info or "")
        if "40034105" in text or "机器人主动在群聊内发言" in text:
            return "群主没开「机器人主动在群聊内发言」"
        if "40054" in text or "群不存在" in text or "已退出" in text or "被移出" in text:
            return "群不存在或机器人已被移出"
        if "频率" in text or "limit" in text.lower() or "429" in text:
            return "触发限流，稍后再试"
        if "400" in text and "message" in text:
            return "平台拒绝（400）"
        return (text[:28] + "…") if len(text) > 28 else (text or "发送失败")

    async def _page_notify_send(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        kind = str(payload.get("kind") or "group").strip()
        target = str(payload.get("target") or "").strip()
        content = str(payload.get("content") or "").strip()
        if not target:
            return error_response("缺少发送目标")
        if not content:
            return error_response("消息内容不能为空")
        if len(content) > 1800:
            return error_response("消息太长，控制在 1800 字以内")
        if target == "__all__" and kind == "group":
            try:
                gids = [
                    str(r["group_id"] or "")
                    for r in self.store._db.execute(
                        "SELECT group_id FROM group_registry ORDER BY last_seen DESC LIMIT 200"
                    )
                ]
            except Exception as exc:
                return error_response(f"读取群列表失败：{exc}")
            gids = [g for g in gids if g]
            if not gids:
                return error_response("没有可发送的群")
            sent = 0
            failed = 0
            grouped: dict[str, list[str]] = {}
            for gid in gids:
                ok, info = await self._push_message("group", gid, content)
                await asyncio.sleep(0.2)
                if ok:
                    sent += 1
                else:
                    failed += 1
                    reason = self._notify_error_brief(info)
                    grouped.setdefault(reason, []).append(f"…{gid[-6:]}")
            failures = [
                {"reason": reason, "groups": groups_list}
                for reason, groups_list in sorted(
                    grouped.items(), key=lambda kv: -len(kv[1])
                )
            ]
            return json_response(
                {
                    "ok": sent > 0,
                    "message_id": f"广播 {sent}/{sent + failed}",
                    "sent": sent,
                    "failed": failed,
                    "failures": failures,
                }
            )
        ok, info = await self._push_message(kind, target, content)
        if not ok:
            return error_response(f"发送失败：{info}")
        return json_response({"ok": True, "message_id": info})

    async def _page_weekly(self):
        """周榜结算：按范围看配置、当前榜、状态与历史。"""
        scope = "all"
        try:
            if request is not None and request.query:
                scope = str(request.query.get("scope") or "all").strip() or "all"
        except Exception:
            scope = "all"
        self._weekly_tick()
        return json_response(self._weekly_payload(scope))

    async def _page_weekly_save(self):
        """保存周榜奖励配置。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        scope = str(payload.get("scope") or "all").strip() or "all"
        config, error = weekly_core.normalize_config(
            payload, pools=self._weekly_pools()
        )
        if error:
            return error_response(error)
        config["updated_at"] = datetime.now().isoformat(timespec="seconds")
        if scope == "all":
            saved = dict(config)
            # 保留其他范围的覆盖配置
            existing = self._weekly_config or {}
            if existing.get("scopes"):
                saved["scopes"] = existing["scopes"]
            if not self._save_weekly(saved):
                return error_response("保存失败，请查看日志")
            self._weekly_config = saved
        else:
            base = dict(self._weekly_config or weekly_core.default_config())
            scopes = dict(base.get("scopes") or {})
            scopes[scope] = {"rewards": config.get("rewards") or []}
            base["scopes"] = scopes
            if not self._save_weekly(base):
                return error_response("保存失败，请查看日志")
            self._weekly_config = base
        logger.info(
            "[points] 周榜配置已更新：%s %s，奖励 %s 档 / 覆盖 %s 个名次",
            weekly_core.WEEKDAY_NAMES.get(config["weekday"], config["weekday"]),
            config["time"],
            len(config["rewards"]),
            len(weekly_core.reward_by_rank(config)),
        )
        return json_response({"ok": True, "config": config})

    async def _page_weekly_settle(self):
        """手动结算：到点后正常结算；force=true 可提前结算本周。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        force = bool(payload.get("force"))
        config = self._weekly_config or {}
        if not config.get("enable", True):
            return error_response("周榜结算没有启用")

        week_key = str(payload.get("week") or "").strip()
        if week_key:
            try:
                year_txt, week_txt = week_key.split("-W")
                due_date = date.fromisocalendar(int(year_txt), int(week_txt), 6)
                due = datetime.combine(due_date, dtime(23, 59))
            except Exception:
                return error_response("week 格式应为 2026-W49")
            scopes = ["all"]
            for key in (self._weekly_config or {}).get("scopes", {}) or {}:
                if key not in scopes:
                    scopes.append(key)
            results = []
            for sc in scopes:
                results.append(
                    self._weekly_settle_week(
                        due, trigger="manual", late=False, note=f"后台重算 {week_key}", scope=sc
                    )
                )
            return json_response({"ok": True, "results": results})

        now = datetime.now()
        status = self._weekly_status()
        if status["state"] == "pending":
            due = datetime.fromisoformat(status["due_at"])
            note = "后台手动结算"
            end_at = None
        elif force:
            hh, mm = weekly_core.parse_time(config.get("time")) or (23, 59)
            due = weekly_core.next_due(
                now, int(config.get("weekday") or 6), hh, mm
            )
            note = "后台提前结算"
            end_at = now
        else:
            return error_response("还没到结算时间；如需提前结算，请传 force=true")

        scopes = self._weekly_scopes()
        settled: list[str] = []
        skipped: list[str] = []
        last_error = ""
        for scope in scopes:
            result = self._weekly_settle_week(
                due,
                trigger="manual",
                late=False,
                note=note,
                end_at=end_at,
                scope=scope,
            )
            if result.get("ok"):
                settled.append(scope)
            elif result.get("reason") == "already":
                skipped.append(scope)
            else:
                last_error = str(result.get("reason") or "")

        if not settled:
            if skipped:
                return error_response("这些范围都已经结算过了")
            return error_response("结算失败，请查看日志")
        if last_error:
            logger.warning(f"[points] 周榜手动结算有范围失败：{last_error}")
        return json_response(
            {
                "ok": True,
                "result": {"settled": settled, "skipped": skipped},
                "status": self._weekly_status(),
            }
        )

    async def _page_weekly_delete(self):
        """删除一条周榜发放记录：只删记录，不回收已发奖励。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        try:
            rid = int(payload.get("id"))
        except (TypeError, ValueError):
            return error_response("id 不合法")
        db = self.store._db
        row = db.execute(
            "SELECT week_key, scope FROM weekly_settlements WHERE id = ?", (rid,)
        ).fetchone()
        if row is None:
            return error_response("找不到这条记录")
        db.execute("DELETE FROM weekly_settlements WHERE id = ?", (rid,))
        db.commit()
        logger.info(
            f"[points] 删除周榜记录 #{rid} {row['week_key']} / {row['scope']}"
        )
        return json_response({"ok": True, "id": rid})

    async def _page_shop(self):
        """兑换商品（价格 + 限制 + 已兑换次数）。"""
        db = self.store._db
        out = []
        for entry in self._sale_catalog():
            name = entry["item"]
            sold = db.execute(
                "SELECT COUNT(*) FROM exchanges WHERE item=?", (name,)
            ).fetchone()[0]
            out.append(
                {
                    "item": name,
                    "price": int(entry["price"]),
                    "limit": int(entry.get("limit") or 0),
                    "period": entry.get("period") or "none",
                    "sold": int(sold or 0),
                    "stock": int(entry.get("stock") or 0),
                    "groups": list(entry.get("groups") or []),
                }
            )
        return json_response(out)

    async def _page_shop_save(self):
        """保存兑换商店：{items: [{item, price, limit, period, stock, groups}]} 或 {items: {name: price}}。

        兑换商店只存“卖什么、多少钱”，回收价和回收开关在 recycle.json 里，互不影响。
        """
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        raw_items = payload.get("items")
        if raw_items is None:
            return error_response("缺少 items 字段")

        # 旧版把回收价存在 shop.json：先迁移；迁移失败就别覆盖，避免丢回收价
        if not self._ensure_recycle_store():
            return error_response("迁移回收目录失败，已停止保存")

        catalog: list[dict] = []
        if isinstance(raw_items, dict):
            for k, v in raw_items.items():
                name = str(k).strip()
                try:
                    price = int(v)
                except (TypeError, ValueError):
                    return error_response(f"「{k}」的价格必须是整数")
                if name and price > 0:
                    catalog.append(
                        {
                            "item": name,
                            "price": price,
                            "limit": 0,
                            "period": "none",
                            "stock": 0,
                            "groups": [],
                        }
                    )
        elif isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, dict):
                    return error_response("商品格式不对")
                name = str(entry.get("item", "")).strip()
                if not name:
                    continue
                try:
                    price = int(entry.get("price", 0))
                    limit = int(entry.get("limit", 0) or 0)
                    stock = int(entry.get("stock", 0) or 0)
                except (TypeError, ValueError):
                    return error_response(f"「{name}」的价格/次数/限量必须是整数")
                if price <= 0:
                    continue
                period = str(entry.get("period") or "none").lower()
                if period not in ("day", "month", "year", "none"):
                    period = "none"
                if limit <= 0:
                    period = "none"
                catalog.append(
                    {
                        "item": name,
                        "price": price,
                        "limit": max(0, limit),
                        "period": period,
                        "stock": max(0, stock),
                        "groups": self._normalize_group_ids(entry.get("groups")),
                    }
                )
        else:
            return error_response("items 格式不对")

        # 同名商品只保留最后一条
        deduped: dict[str, dict] = {}
        for entry in catalog:
            deduped[entry["item"]] = entry
        catalog = list(deduped.values())

        if not catalog:
            return error_response("至少要保留一个上架商品")

        if not self._save_shop_file(catalog):
            return error_response("保存失败：写入 shop.json 出错")

        mirror = json.dumps(
            {c["item"]: c["price"] for c in catalog}, ensure_ascii=False
        )
        await self._save_settings({"shop_items": mirror})

        return json_response({"ok": True, "count": len(catalog)})

    async def _save_settings(self, updates: dict[str, Any]) -> bool:
        """把若干配置项写回 AstrBot 配置（优先官方接口，失败直接写文件）。"""
        saver = getattr(self.config, "save_config_async", None)
        if callable(saver):
            try:
                await saver(updates)
                for key, value in updates.items():
                    self.config[key] = value
                return True
            except Exception as exc:
                logger.warning(f"[points] 官方保存配置失败，改直接写文件：{exc}")

        try:
            for key, value in updates.items():
                self.config[key] = value
            path = self._config_path()
            data = dict(self.config) if isinstance(self.config, dict) else {}
            data.update(updates)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            return True
        except Exception as exc:
            logger.warning(f"[points] 写配置文件失败：{exc}")
            return False

    async def _page_admins(self):
        """管理员列表：UI 管理员 + QQ 管理员 + 群管插件名单（只读参考）。"""
        db = self.store._db
        admins = []
        for item in sorted(self._ui_admin_ids()):
            row = db.execute(
                "SELECT user_id, name, points FROM members "
                "WHERE scope = 'global' AND UPPER(user_id) LIKE ? LIMIT 1",
                (item + "%",),
            ).fetchone()
            admins.append(
                {
                    "id": item,
                    "user_id": str(row["user_id"]) if row else "",
                    "name": str(row["name"] or "") if row else "",
                    "points": int(row["points"] or 0) if row else 0,
                    "resolved": bool(row),
                }
            )

        members = [
            {
                "user_id": str(r["user_id"]),
                "short": identity.short(str(r["user_id"])),
                "name": str(r["name"] or ""),
                "points": int(r["points"] or 0),
            }
            for r in db.execute(
                "SELECT user_id, name, points FROM members WHERE scope = 'global' "
                "ORDER BY points DESC, user_id ASC"
            ).fetchall()
        ]

        # 群管插件的管理员（只读，便于对照）
        fallback = []
        try:
            path = (
                Path(get_astrbot_plugin_data_path()).parent
                / "config"
                / "astrbot_plugin_qq_group_admin_config.json"
            )
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            fallback = [str(x) for x in (data.get("admin_openids") or [])]
        except Exception:
            pass

        qq_admins = []
        for item in sorted(self._qq_admin_ids()):
            row = db.execute(
                "SELECT user_id, name, points FROM members "
                "WHERE scope = 'global' AND UPPER(user_id) LIKE ? LIMIT 1",
                (item + "%",),
            ).fetchone()
            qq_admins.append(
                {
                    "id": item,
                    "user_id": str(row["user_id"]) if row else "",
                    "name": str(row["name"] or "") if row else "",
                    "points": int(row["points"] or 0) if row else 0,
                    "resolved": bool(row),
                }
            )

        return json_response(
            {
                "ui_admins": admins,
                "qq_admins": qq_admins,
                "members": members,
                "fallback_admins": fallback,
            }
        )

    async def _page_admins_save(self):
        """保存管理员身份码列表：{ids: ["XXXX", ...]}。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}

        def _clean(raw) -> list[str]:
            if not isinstance(raw, (list, tuple)):
                return []
            out: list[str] = []
            for item in raw:
                code = identity.normalize(item)
                if code and code not in out:
                    out.append(code)
            return out

        has_ui = "ui" in payload or "ids" in payload
        has_qq = "qq" in payload
        if not has_ui and not has_qq:
            return error_response("请提供 ui / qq 名单")

        ui_ids = (
            _clean(payload.get("ui", payload.get("ids")))
            if has_ui
            else sorted(self._ui_admin_ids())
        )
        qq_ids = _clean(payload.get("qq")) if has_qq else sorted(self._qq_admin_ids())
        if len(ui_ids) > 50 or len(qq_ids) > 50:
            return error_response("每类管理员最多 50 个")

        # 一个人只能占一个身份：同时在两边时以 UI 为准，避免移除后「从下面冒上来」
        qq_ids = [code for code in qq_ids if code not in set(ui_ids)]
        updates: dict[str, Any] = {
            "ui_admin_ids": ui_ids,
            "qq_admin_ids": qq_ids,
            # 旧键同步成 UI 名单，避免以后又被当成回退来源
            "admin_ids": ui_ids,
        }
        if not await self._save_settings(updates):
            return error_response("保存失败，请查看日志")
        logger.info(f"[points] 管理员已更新：UI {len(ui_ids)} 人 / QQ {len(qq_ids)} 人")
        return json_response({"ok": True, "ui": len(ui_ids), "qq": len(qq_ids)})

    # ------------------------------------------------------------------ 积分申请
    async def _page_requests(self):
        """积分申请列表：待审批 + 最近处理记录。"""
        pending = self.store.list_requests("pending", 100)
        recent = [
            r for r in self.store.list_requests("", 50) if r["status"] != "pending"
        ]
        return json_response({"pending": pending, "recent": recent})

    async def _page_requests_review(self):
        """审批积分申请：{id, approve, note}。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        try:
            rid = int(payload.get("id"))
        except (TypeError, ValueError):
            return error_response("id 不合法")
        approve = bool(payload.get("approve"))
        note = str(payload.get("note") or "").strip()

        req = self.store.get_request(rid)
        if req is None:
            return error_response("找不到这条申请")
        if req["status"] != "pending":
            return error_response("这条申请已经处理过了")

        if approve:
            # 有 target_id 就加给被 @ 的群友，否则加给申请人自己
            target = str(req.get("target_id") or req["user_id"])
            result = self.store.adjust(
                "admin",
                target,
                int(req["delta"]),
                f"申请#{rid} 通过：{req['reason'] or '无理由'}",
            )
            if not result.get("ok"):
                return error_response("加分失败")

        self.store.review_request(
            rid, "approved" if approve else "rejected", "UI管理员", note
        )
        target = str(req.get("target_id") or req["user_id"])
        logger.info(
            f"[points] 申请 #{rid} {'通过' if approve else '驳回'} "
            f"{req['delta']:+d} {req['name']} -> {target[:8]}"
        )
        return json_response({"ok": True, "id": rid, "approved": approve})

    async def _page_makeup_cards(self):
        """补签卡：谁有多少张 + 全部成员（供选择）。"""
        cards = self.store.list_cards()
        db = self.store._db
        for c in cards:
            c["user_id"] = str(c["user_id"])
            c["name"] = str(c.get("name") or "")
            c["short"] = identity.short(c["user_id"])
            c["sign"] = int(c.get("sign") or 0)
            c["couple"] = int(c.get("couple") or 0)
            c["friend"] = int(c.get("friend") or 0)
            c["total"] = int(c.get("total") or 0)

        members = [
            {
                "user_id": str(r["user_id"]),
                "name": str(r["name"] or ""),
                "short": identity.short(str(r["user_id"])),
            }
            for r in db.execute(
                "SELECT user_id, name FROM members WHERE scope = 'global' "
                "ORDER BY points DESC, user_id ASC"
            ).fetchall()
        ]
        return json_response({"cards": cards, "members": members})

    async def _page_makeup_cards_save(self):
        """发放 / 扣除补签卡：{user_id, kind, delta}。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        raw = str(payload.get("user_id") or "").strip()
        kind = str(payload.get("kind") or "").strip()
        try:
            delta = int(payload.get("delta") or 0)
        except (TypeError, ValueError):
            return error_response("数量不合法")
        if kind not in self.store.CARD_KINDS:
            return error_response("补签卡类型不对")
        if delta == 0:
            return error_response("数量不能为 0")
        if abs(delta) > 99:
            return error_response("一次最多发放 / 扣除 99 张")

        uid, name = self._resolve_identity(raw)
        if not uid:
            return error_response(f"没找到身份码「{raw}」对应的用户")

        count = self.store.add_cards(uid, kind, delta)
        logger.info(
            f"[points] 补签卡 {self.store.CARD_KINDS[kind]} {delta:+d} -> "
            f"{name or uid[:8]}（剩 {count}）"
        )
        return json_response(
            {
                "ok": True,
                "user_id": uid,
                "name": name,
                "kind": kind,
                "count": count,
            }
        )

    def _card_item_rows(self) -> list[dict]:
        """补签卡在「虚拟物品 / 回收商店」里的统一行数据。"""
        prices = self._card_prices()
        sell_cards = self._card_sell_prices()
        recycle_cards = self._card_recycle_flags()
        cards: list[dict] = []
        for kind, label in self.store.CARD_KINDS.items():
            row = self.store._db.execute(
                "SELECT COALESCE(SUM(count), 0) AS total, COUNT(*) AS holders "
                "FROM makeup_cards WHERE kind = ? AND count > 0",
                (kind,),
            ).fetchone()
            cards.append(
                {
                    "kind": kind,
                    "item": label,
                    "price": int(prices.get(kind, 0)),
                    "onsale": int(prices.get(kind, 0)) > 0,
                    "sell_price": int(sell_cards.get(kind, 0)),
                    "recycle": bool(recycle_cards.get(kind, True)),
                    "held": int(row["total"] or 0),
                    "holders": int(row["holders"] or 0),
                }
            )
        return cards

    async def _page_items(self):
        """虚拟物品总览：兑换商品 + 回收目录里的物品 + 补签卡。"""
        stats = self.store.item_stats()
        sale_map = {e["item"]: e for e in self._sale_catalog()}
        recycle_map = {e["item"]: e for e in self._recycle_catalog()}
        order = list(sale_map) + [n for n in recycle_map if n not in sale_map]

        goods = []
        for name in order:
            sale = sale_map.get(name) or {}
            rec = recycle_map.get(name)
            st = stats.get(name, {})
            goods.append(
                {
                    "item": name,
                    "price": int(sale.get("price") or 0),
                    "onsale": bool(sale),
                    "sell_price": int(rec["price"]) if rec else 0,
                    "recycle": bool(rec and rec["enabled"]),
                    "limit": int(sale.get("limit") or 0),
                    "period": sale.get("period") or "none",
                    "stock": int(sale.get("stock") or 0),
                    "held": int(st.get("total") or 0),
                    "holders": int(st.get("holders") or 0),
                    "groups": list(sale.get("groups") or []),
                    "in_shop": bool(sale),
                    "in_recycle": bool(rec),
                }
            )

        return json_response({"goods": goods, "cards": self._card_item_rows()})

    def _coerce_price_flag(
        self, raw: Any, default_price: int = 0, default_flag: bool = False
    ) -> tuple[int, bool]:
        """回收配置兼容两种写法：直接数字，或 {price/sell_price, enabled/recycle}。"""
        if isinstance(raw, dict):
            raw_price = raw.get("price", raw.get("sell_price", default_price))
            flag = raw.get("enabled", raw.get("recycle"))
        else:
            raw_price = raw
            flag = None
        try:
            price = int(raw_price or 0)
        except (TypeError, ValueError):
            raise ValueError("price")
        if flag is None:
            return price, default_flag
        return price, self._to_bool(flag, default_flag)

    async def _page_recycle(self):
        """回收商店：只读回收目录 + 补签卡回收设置，不掺兑换商品。"""
        stats = self.store.item_stats()
        sale_names = {e["item"] for e in self._sale_catalog()}
        items = []
        for e in self._recycle_catalog():
            st = stats.get(e["item"], {})
            items.append(
                {
                    "item": e["item"],
                    "price": int(e["price"]),
                    "enabled": bool(e["enabled"]),
                    "held": int(st.get("total") or 0),
                    "holders": int(st.get("holders") or 0),
                    "in_shop": e["item"] in sale_names,
                }
            )
        return json_response(
            {
                "items": items,
                "cards": self._card_item_rows(),
                "shop_items": sorted(sale_names),
            }
        )

    async def _page_recycle_save(self):
        """保存回收商店。

        新报文：{items:[{item, price, enabled}], cards:{sell_sign:{price,enabled}}, delete:[...]}
        兼容旧报文：{goods:{名:价}, custom:[{item,sell_price,recycle}], cards:{...}, delete:[...]}
        """
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        cards = payload.get("cards") or {}
        if not isinstance(cards, dict):
            return error_response("参数格式不对")

        catalog = self._recycle_catalog()
        by_name = {e["item"]: e for e in catalog}
        changed = False

        def upsert(name: str, raw: Any, default_price: int, default_flag: bool) -> str:
            nonlocal changed
            name = str(name or "").strip()
            if not name:
                return "回收物品要填名字"
            if len(name) > 40:
                return "物品名最多 40 个字"
            if name in self.store.CARD_KINDS.values() or name.lower() in CARD_ALIASES:
                return f"「{name}」和补签卡重名了，换个名字"
            try:
                price, enabled = self._coerce_price_flag(
                    raw, default_price, default_flag
                )
            except ValueError:
                return f"「{name}」的回收价必须是整数"
            if price < 0 or price > 100000:
                return "回收价范围 0 - 100000"
            existing = by_name.get(name)
            if existing is None:
                existing = {"item": name, "price": price, "enabled": enabled}
                catalog.append(existing)
                by_name[name] = existing
            else:
                existing["price"] = price
                existing["enabled"] = enabled
            changed = True
            return ""

        if isinstance(payload.get("items"), list):
            for raw in payload["items"]:
                if not isinstance(raw, dict):
                    return error_response("回收物品格式不对")
                name = str(raw.get("item") or "").strip()
                old = by_name.get(name) or {}
                msg = upsert(
                    name,
                    raw,
                    int(old.get("price") or 0),
                    bool(old.get("enabled")),
                )
                if msg:
                    return error_response(msg)
        else:
            # ---- 旧报文兼容：goods / custom ----
            goods = payload.get("goods") or {}
            custom = payload.get("custom") or []
            if not isinstance(goods, dict) or not isinstance(custom, list):
                return error_response("参数格式不对")
            for name, raw in goods.items():
                old = by_name.get(name) or {}
                msg = upsert(
                    name,
                    raw,
                    int(old.get("price") or 0),
                    bool(old.get("enabled")),
                )
                if msg:
                    return error_response(msg)
            for raw in custom:
                if not isinstance(raw, dict):
                    return error_response("自定义物品格式不对")
                name = str(raw.get("item") or "").strip()
                old = by_name.get(name) or {}
                msg = upsert(
                    name,
                    raw,
                    int(old.get("price") or 0),
                    True,
                )
                if msg:
                    return error_response(msg)

        delete = payload.get("delete") or []
        if not isinstance(delete, list):
            return error_response("参数格式不对")
        if delete:
            drop = {str(x).strip() for x in delete if str(x).strip()}
            catalog = [e for e in catalog if e["item"] not in drop]
            for name in drop:
                if name in by_name:
                    changed = True
            by_name = {e["item"]: e for e in catalog}

        # 去重（同名保留最后一条）
        unique: list[dict] = []
        seen: set[str] = set()
        for entry in reversed(catalog):
            if entry["item"] in seen:
                changed = True
                continue
            seen.add(entry["item"])
            unique.append(entry)
        catalog = list(reversed(unique))

        # 先把补签卡校验完，再落盘
        card_updates: dict[str, Any] = {}
        if cards:
            sell_now = self._card_sell_prices()
            flag_now = self._card_recycle_flags()
            for kind in self.store.CARD_KINDS:
                key = "sell_" + kind
                if key not in cards:
                    continue
                try:
                    value, flag = self._coerce_price_flag(
                        cards[key],
                        int(sell_now.get(kind, 0)),
                        bool(flag_now.get(kind, True)),
                    )
                except ValueError:
                    return error_response("补签卡回收价必须是整数")
                if value < 0 or value > 100000:
                    return error_response("回收价范围 0 - 100000")
                card_updates[key] = value
                card_updates["recycle_" + kind] = flag

        if changed and not self._save_recycle_file(catalog):
            return error_response("保存失败：写入 recycle.json 出错")
        if card_updates and not self._save_card_prices(card_updates):
            return error_response("保存补签卡回收价失败")

        sale_names = {e["item"] for e in self._sale_catalog()}
        in_shop = sum(1 for e in catalog if e["item"] in sale_names)
        logger.info(
            f"[points] 回收商店已更新：{len(catalog)} 种（其中兑换商品 {in_shop} 种）"
        )
        return json_response(
            {
                "ok": True,
                "count": len(catalog),
                "custom": len(catalog) - in_shop,
            }
        )

    async def _page_items_grant(self):
        """发放 / 扣除虚拟物品：{target, item, delta}。

        target 可以是完整身份码或短码（members.user_id 的前缀）；只允许发放目录里已有的物品。
        """
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        target = str(payload.get("target") or "").strip()
        item = str(payload.get("item") or "").strip()
        try:
            delta = int(payload.get("delta", 1))
        except (TypeError, ValueError):
            return error_response("数量必须是整数")
        if not target:
            return error_response("请填身份码（前 8 位也行）")
        if not item:
            return error_response("请选择物品")
        if delta == 0:
            return error_response("数量不能是 0")
        if abs(delta) > 999:
            return error_response("一次最多 999 个")

        names = {e["item"] for e in self._sale_catalog()}
        names |= {e["item"] for e in self._recycle_catalog()}
        if item not in names:
            return error_response("没有这个物品，先在兑换商店或回收商店添加")

        user_id, name = self._resolve_identity(target)
        if not user_id:
            return error_response("没找到这个身份码，让对方先发一次 /身份码")
        if delta < 0:
            have = self.store.get_item_count(user_id, item)
            if have + delta < 0:
                return error_response(f"{name or user_id[:8]} 只有 {have} 个「{item}」")

        count = self.store.add_item(user_id, item, delta)
        logger.info(
            f"[points] 发放物品 {item} x{delta} -> {name or user_id[:8]}（余 {count}）"
        )
        return json_response(
            {
                "ok": True,
                "user_id": user_id,
                "name": name,
                "item": item,
                "count": count,
            }
        )

    async def _page_recycle_records(self):
        rows = self.store._db.execute(
            "SELECT l.created_at AS created_at, l.user_id AS user_id, "
            "       l.delta AS delta, l.note AS note, COALESCE(m.name, '') AS name "
            "FROM points_ledger l "
            "LEFT JOIN members m ON m.user_id = l.user_id AND m.scope = 'global' "
            "WHERE l.source = 'recycle' ORDER BY l.id DESC LIMIT 50"
        ).fetchall()
        return json_response([dict(r) for r in rows])

    async def _page_card_shop(self):
        """补签卡售价（0 = 不售卖）。"""
        return json_response(
            {"prices": self._card_prices(), "kinds": dict(self.store.CARD_KINDS)}
        )

    async def _page_card_shop_save(self):
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        raw = payload.get("prices") or {}
        if not isinstance(raw, dict):
            return error_response("prices 格式不对")
        prices: dict[str, int] = {}
        for kind in self.store.CARD_KINDS:
            try:
                value = int(raw.get(kind) or 0)
            except (TypeError, ValueError):
                return error_response("价格必须是整数")
            if value < 0 or value > 100000:
                return error_response("价格范围 0 - 100000")
            prices[kind] = value
        if not self._save_card_prices(prices):
            return error_response("保存失败，请查看日志")
        logger.info(f"[points] 补签卡售价已更新：{prices}")
        return json_response({"ok": True, "prices": prices})

    # ------------------------------------------------------------ 抽奖
    def _lottery_path(self) -> Path:
        return self.data_dir / "lottery.json"

    def _default_pool(self, pid: str = "main", name: str = "常驻奖池") -> dict:
        """一个奖池：自己的消耗、自己的奖品、自己的参与条件。"""
        return {
            "id": pid,
            "name": name,
            "desc": "",
            "enabled": True,
            # 参与范围：all 所有会话 / whitelist 仅列出的群 / blacklist 排除列出的群
            "access_mode": "all",
            "access_groups": [],
            # 排除名单：优先级高于主名单，命中的群一律不能参与
            "exclude_groups": [],
            # 池级免责声明：每个池各管各的，留空就只有这个池不带声明
            "disclaimer": DEFAULT_LOTTERY_DISCLAIMER,
            # 大奖解锁：本池累计抽满 unlock_after 次后，unlock_prize 才进入奖池
            # 留空 / 0 表示不启用；该规则只在后台可见，不出现在群消息里
            "unlock_prize": "",
            "unlock_after": 0,
            "cost_type": "points",
            "cost_amount": 50,
            "ticket_item": "抽奖券",
            # 连抽：multi_count 为 0 表示只支持单抽；
            # multi_cost 为 0 表示按「单抽 × 次数」原价，填更小的数就是打包价
            "multi_count": LOTTERY_MULTI_DEFAULT,
            "multi_cost": 0,
            "prizes": [],
        }

    def _default_lottery(self) -> dict:
        return {"version": LOTTERY_VERSION, "pools": [self._default_pool()]}

    @staticmethod
    def _new_pool_id() -> str:
        return f"pool{int(time.time() * 1000)}{random.randint(10, 99)}"

    @staticmethod
    def _clean_gid(value: Any) -> str:
        """群号归一：去掉空白，只留字母数字和 _ - . @，非法返回空串。"""
        text = str(value or "").strip()
        return text if GID_RE.fullmatch(text) else ""

    @staticmethod
    def _dedupe_pools(pools: list[dict]) -> list[dict]:
        """保证池 ID 唯一（手改 json 写重了也能救回来）。"""
        seen: set[str] = set()
        out: list[dict] = []
        n = 0
        for pool in pools:
            pid = str(pool.get("id") or "")
            while not pid or pid in seen:
                n += 1
                pid = f"pool{n}"
            pool["id"] = pid
            seen.add(pid)
            out.append(pool)
        return out

    def _coerce_pool(self, raw: Any, index: int = 0) -> dict:
        """宽松读盘：字段缺失或类型不对就回退默认，绝不因为一处脏数据丢掉整个奖池。"""
        pool = self._default_pool(f"pool{index + 1}", f"奖池 {index + 1}")
        if not isinstance(raw, dict):
            return pool

        pid = str(raw.get("id") or "").strip()
        if pid:
            pool["id"] = pid[:40]
        name = str(raw.get("name") or "").strip()
        if name:
            pool["name"] = name[:20]
        pool["desc"] = str(raw.get("desc") or "").strip()[:100]
        pool["enabled"] = bool(raw.get("enabled", True))

        mode = raw.get("access_mode")
        if mode is None:
            mode = raw.get("scope_mode")
        mode = str(mode or "all").strip().lower()
        pool["access_mode"] = mode if mode in LOTTERY_ACCESS_MODES else "all"

        raw_groups = raw.get("access_groups")
        if raw_groups is None:
            raw_groups = raw.get("groups")
        groups: list[str] = []
        if isinstance(raw_groups, list):
            for item in raw_groups:
                gid = self._clean_gid(item)
                if gid and gid not in groups:
                    groups.append(gid)
        pool["access_groups"] = groups[:LOTTERY_GROUP_LIMIT]

        raw_exclude = raw.get("exclude_groups")
        if raw_exclude is None:
            raw_exclude = raw.get("excluded_groups")
        excluded: list[str] = []
        if isinstance(raw_exclude, list):
            for item in raw_exclude:
                gid = self._clean_gid(item)
                if gid and gid not in excluded:
                    excluded.append(gid)
        pool["exclude_groups"] = excluded[:LOTTERY_GROUP_LIMIT]
        pool["disclaimer"] = str(raw.get("disclaimer") or "").strip()[
            :LOTTERY_DISCLAIMER_LIMIT
        ]
        pool["unlock_prize"] = str(raw.get("unlock_prize") or "").strip()[:40]
        try:
            unlock_after = int(raw.get("unlock_after") or 0)
        except (TypeError, ValueError):
            unlock_after = 0
        pool["unlock_after"] = max(0, min(1000000, unlock_after))

        cost_type = str(raw.get("cost_type") or "points").strip().lower()
        pool["cost_type"] = cost_type if cost_type in ("points", "ticket") else "points"
        try:
            amount = int(raw.get("cost_amount") or 0)
        except (TypeError, ValueError):
            amount = 50
        pool["cost_amount"] = amount if 1 <= amount <= 100000 else 50
        pool["ticket_item"] = (
            str(raw.get("ticket_item") or "抽奖券").strip()[:20] or "抽奖券"
        )

        try:
            multi_count = int(raw.get("multi_count", LOTTERY_MULTI_DEFAULT))
        except (TypeError, ValueError):
            multi_count = LOTTERY_MULTI_DEFAULT
        if multi_count < 2:
            multi_count = 0
        pool["multi_count"] = max(0, min(LOTTERY_MULTI_LIMIT, multi_count))
        try:
            multi_cost = int(raw.get("multi_cost") or 0)
        except (TypeError, ValueError):
            multi_cost = 0
        pool["multi_cost"] = max(0, min(1000000, multi_cost))

        prizes: list[dict] = []
        raw_prizes = raw.get("prizes")
        for pos, item in enumerate(raw_prizes if isinstance(raw_prizes, list) else []):
            if not isinstance(item, dict):
                continue
            ptype = str(item.get("type") or "item").strip().lower()
            if ptype not in ("item", "points", "none"):
                ptype = "item"
            try:
                weight = int(item.get("weight") or 0)
            except (TypeError, ValueError):
                weight = 0
            try:
                stock = int(item.get("stock", -1))
            except (TypeError, ValueError):
                stock = -1
            try:
                pamount = int(item.get("amount") or 0)
            except (TypeError, ValueError):
                pamount = 0
            tier = str(item.get("tier") or "").strip().lower()
            prizes.append(
                {
                    "id": str(item.get("id") or f"p{pos + 1}")[:40],
                    "name": str(item.get("name") or f"奖品 {pos + 1}").strip()[:40],
                    "tier": tier if tier in LOTTERY_TIERS else "",
                    "type": ptype,
                    "item": str(item.get("item") or "").strip()[:40],
                    "amount": max(0, pamount),
                    "weight": max(0, min(10000, weight)),
                    "stock": max(-1, stock),
                    "enabled": bool(item.get("enabled", True)),
                }
            )
        pool["prizes"] = prizes
        return pool

    def _load_lottery(self) -> dict:
        """读 lottery.json。旧结构（单池 / 全局声明）读到时自动升级并落盘。"""
        try:
            path = self._lottery_path()
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(data, dict):
                    raw_pools = data.get("pools")
                    if isinstance(raw_pools, list) and raw_pools:
                        pools = self._dedupe_pools(
                            [
                                self._coerce_pool(item, i)
                                for i, item in enumerate(
                                    raw_pools[:LOTTERY_POOL_LIMIT]
                                )
                            ]
                        )
                        return self._upgrade_lottery(data, pools)

                    if data.get("prizes") or data.get("cost_type"):
                        pool = self._coerce_pool(
                            {**data, "id": "main", "name": "常驻奖池"}, 0
                        )
                        config = self._upgrade_lottery(data, [pool])
                        logger.info(
                            "[points] lottery.json 已升级为多奖池结构："
                            f"原有 {len(pool['prizes'])} 个奖品归入「{pool['name']}」"
                        )
                        return config
        except Exception as exc:
            logger.warning(f"[points] 读取 lottery.json 失败：{exc}")
        return self._default_lottery()

    @staticmethod
    def _fold_exclude(pool: dict) -> bool:
        """把排除名单合并进主名单，语义不变。返回是否改动过。

        这样后台只保留一个群名单，少一个容易配错的地方。
        """
        excl = [str(g) for g in (pool.get("exclude_groups") or [])]
        if not excl:
            return False
        allow = [str(g) for g in (pool.get("access_groups") or [])]
        mode = pool.get("access_mode") or "all"
        if mode == "whitelist":
            # 允许但被排除的群，直接从允许名单里拿掉
            pool["access_groups"] = [g for g in allow if g not in excl]
        elif mode == "blacklist":
            # 两批都是「不让抽」，合并到主名单
            pool["access_groups"] = allow + [g for g in excl if g not in allow]
        else:
            # 所有会话 + 排除若干群，等价于黑名单
            pool["access_mode"] = "blacklist"
            pool["access_groups"] = excl[:]
        pool["exclude_groups"] = []
        return True

    def _upgrade_lottery(self, data: dict, pools: list[dict]) -> dict:
        """按版本号做一次性数据升级，升级结果立即落盘。

        v2 → v3：顶层全局 disclaimer 下沉到每个池；
        v3 → v4：排除名单折叠进主名单，后台只保留一个群名单。
        每一步只在对应版本执行一次，用户后来清空的字段不会被重新填回来。
        """
        legacy_note = data.get("disclaimer")
        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            version = 0

        changed = False
        notes: list[str] = []

        if legacy_note is not None or version < 3:
            # v2 及更早：有全局声明就下沉，没有就给默认文案
            fallback = str(legacy_note or "").strip()[:LOTTERY_DISCLAIMER_LIMIT]
            if not fallback:
                fallback = DEFAULT_LOTTERY_DISCLAIMER
            for pool in pools:
                if not str(pool.get("disclaimer") or "").strip():
                    pool["disclaimer"] = fallback
            changed = True
            notes.append("抽奖声明已拆到各奖池")

        if version < 4:
            folded = sum(1 for pool in pools if self._fold_exclude(pool))
            changed = True
            if folded:
                notes.append(f"{folded} 个奖池的排除名单已并入主名单")

        if version < 5:
            # v5：补上连抽配置。_coerce_pool 已按默认值填好，这里只负责落盘
            changed = True
            notes.append("奖池已补充连抽配置（默认 10 连，按单抽原价累计）")

        if not changed:
            return {"version": LOTTERY_VERSION, "pools": pools}

        config = {"version": LOTTERY_VERSION, "pools": pools}
        if self._save_lottery(config):
            logger.info(
                "[points] lottery.json 已升级到 v%s：%s",
                LOTTERY_VERSION,
                "；".join(notes) or "仅版本号更新",
            )
        return config
    def _save_lottery(self, config: dict) -> bool:
        try:
            path = self._lottery_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(path)
            return True
        except Exception as exc:
            logger.warning(f"[points] 写入 lottery.json 失败：{exc}")
            return False

    @staticmethod
    def _normalize_prizes(raw_prizes: Any) -> tuple[list[dict] | None, str]:
        """校验奖品列表：名字唯一、概率合计 100%、库存合法。"""
        if not isinstance(raw_prizes, list) or not raw_prizes:
            return None, "至少要配置一个奖品"

        prizes: list[dict] = []
        seen_names: set[str] = set()
        seen_ids: set[str] = set()
        total = 0
        for index, raw in enumerate(raw_prizes):
            if not isinstance(raw, dict):
                return None, f"第 {index + 1} 个奖品格式不对"
            name = str(raw.get("name") or "").strip()
            if not name:
                return None, f"第 {index + 1} 个奖品没填名字"
            if len(name) > 40:
                return None, f"奖品名「{name}」最多 40 个字"
            if name in seen_names:
                return None, f"奖品名「{name}」重复了"
            seen_names.add(name)

            pid = str(raw.get("id") or "").strip() or f"p{index + 1}"
            while pid in seen_ids:
                pid = pid + "_"
            seen_ids.add(pid)

            ptype = str(raw.get("type") or "item").strip().lower()
            if ptype not in ("item", "points", "none"):
                return None, f"「{name}」的类型只能是物品 / 积分 / 谢谢参与"
            tier = str(raw.get("tier") or "").strip().lower()
            if tier and tier not in LOTTERY_TIERS:
                return None, f"「{name}」的奖项只能选 特等奖/一等奖/二等奖/三等奖，或留空"
            try:
                weight = int(raw.get("weight") or 0)
            except (TypeError, ValueError):
                return None, f"「{name}」的概率必须是整数（万分之一）"
            if weight < 0 or weight > 10000:
                return None, f"「{name}」的概率范围 0 - 100%"
            try:
                stock = int(raw.get("stock", -1))
            except (TypeError, ValueError):
                return None, f"「{name}」的库存必须是整数"
            if stock < -1 or stock > 1000000:
                return None, f"「{name}」的库存范围 -1（不限）到 1000000"
            try:
                amount = int(raw.get("amount") or 0)
            except (TypeError, ValueError):
                amount = 0

            item = str(raw.get("item") or "").strip()
            if ptype == "item":
                if not item:
                    return None, f"「{name}」要填发放的物品名"
                if len(item) > 40:
                    return None, f"「{name}」的物品名最多 40 个字"
                if amount < 1 or amount > 9999:
                    return None, f"「{name}」的发放数量范围 1 - 9999"
            elif ptype == "points":
                item = ""
                if amount < 1 or amount > 1000000:
                    return None, f"「{name}」的积分范围 1 - 1000000"
            else:
                item = ""
                amount = 0

            enabled = bool(raw.get("enabled", True))
            if enabled and weight <= 0:
                return None, f"「{name}」已启用，概率不能是 0"
            if enabled:
                total += weight

            prizes.append(
                {
                    "id": pid,
                    "name": name,
                    "tier": tier,
                    "type": ptype,
                    "item": item,
                    "amount": amount,
                    "weight": weight,
                    "stock": stock,
                    "enabled": enabled,
                }
            )

        if not any(p["enabled"] for p in prizes):
            return None, "至少要启用一个奖品"
        if total != 10000:
            return None, (
                f"启用奖品的概率合计必须 100%，现在是 {total / 100:.2f}%"
                "（库存为 0 的奖品也要参与合计）"
            )
        return prizes, ""

    def _normalize_pool(
        self, payload: Any, others: list[dict]
    ) -> tuple[dict | None, str]:
        """校验并规范化单个奖池，返回 (pool, error)。others 是其它奖池，用于查重。"""
        if not isinstance(payload, dict):
            return None, "奖池数据格式不对"

        name = str(payload.get("name") or "").strip()
        if not name:
            return None, "奖池名字不能为空"
        if len(name) > 20:
            return None, "奖池名字最多 20 个字"
        lowered = name.casefold()
        for other in others:
            if str(other.get("name") or "").strip().casefold() == lowered:
                return None, f"已经有叫「{other.get('name')}」的奖池了，换个名字"

        pid = str(payload.get("id") or "").strip()
        if pid:
            if not GID_RE.fullmatch(pid):
                return None, "奖池 ID 只能用字母、数字、下划线、短横线，最长 40 位"
            if any(str(o.get("id")) == pid for o in others):
                return None, "奖池 ID 和别的奖池重复了"
        else:
            pid = self._new_pool_id()
            while any(str(o.get("id")) == pid for o in others):
                pid = self._new_pool_id()

        desc = str(payload.get("desc") or "").strip()
        if len(desc) > 100:
            return None, "奖池说明最多 100 个字"

        pool_note = str(payload.get("disclaimer") or "").strip()
        if len(pool_note) > LOTTERY_DISCLAIMER_LIMIT:
            return None, f"奖池声明最多 {LOTTERY_DISCLAIMER_LIMIT} 个字"

        mode = str(payload.get("access_mode") or "all").strip().lower()
        if mode not in LOTTERY_ACCESS_MODES:
            return None, "参与范围只能选「所有会话 / 仅指定群 / 排除指定群」"

        raw_groups = payload.get("access_groups")
        if raw_groups is None:
            raw_groups = []
        if not isinstance(raw_groups, list):
            return None, "群号列表格式不对"
        groups: list[str] = []
        for item in raw_groups:
            gid = self._clean_gid(item)
            if not gid:
                return None, f"群号「{str(item)[:20]}」不合法"
            if gid not in groups:
                groups.append(gid)
        if len(groups) > LOTTERY_GROUP_LIMIT:
            return None, f"一个奖池最多限制 {LOTTERY_GROUP_LIMIT} 个群"
        if mode == "whitelist" and not groups:
            return None, "参与范围选了「仅指定群」，至少要填一个群号"

        raw_exclude = payload.get("exclude_groups")
        if raw_exclude is None:
            raw_exclude = []
        if not isinstance(raw_exclude, list):
            return None, "排除群号列表格式不对"
        excluded: list[str] = []
        for item in raw_exclude:
            gid = self._clean_gid(item)
            if not gid:
                return None, f"排除群号「{str(item)[:20]}」不合法"
            if gid not in excluded:
                excluded.append(gid)
        if len(excluded) > LOTTERY_GROUP_LIMIT:
            return None, f"一个奖池最多排除 {LOTTERY_GROUP_LIMIT} 个群"
        # 允许和排除可以重叠：重叠时以排除为准，方便临时停掉允许名单里的某个群

        cost_type = str(payload.get("cost_type") or "points").strip().lower()
        if cost_type not in ("points", "ticket"):
            return None, "单抽消耗类型只能选「积分」或「抽奖券」"
        try:
            cost_amount = int(payload.get("cost_amount") or 0)
        except (TypeError, ValueError):
            return None, "单抽价格必须是整数"
        if cost_amount < 1 or cost_amount > 100000:
            return None, "单抽价格范围 1 - 100000"
        ticket_item = str(payload.get("ticket_item") or "抽奖券").strip() or "抽奖券"
        if len(ticket_item) > 20:
            return None, "抽奖券名称最多 20 个字"

        try:
            multi_count = int(payload.get("multi_count") or 0)
        except (TypeError, ValueError):
            return None, "连抽次数必须是整数"
        if multi_count and (multi_count < 2 or multi_count > LOTTERY_MULTI_LIMIT):
            return None, f"连抽次数范围 2 - {LOTTERY_MULTI_LIMIT}，填 0 表示关闭连抽"
        try:
            multi_cost = int(payload.get("multi_cost") or 0)
        except (TypeError, ValueError):
            return None, "连抽总价必须是整数"
        if multi_cost < 0 or multi_cost > 1000000:
            return None, "连抽总价范围 0 - 1000000（0 表示按单抽原价累计）"
        if not multi_count:
            multi_cost = 0
        elif multi_cost and multi_cost > cost_amount * multi_count:
            return None, (
                f"连抽总价不能高于单抽原价累计（{cost_amount} × {multi_count} = "
                f"{cost_amount * multi_count}），想原价就填 0"
            )

        prizes, error = self._normalize_prizes(payload.get("prizes"))
        if error:
            return None, error

        unlock_prize = str(payload.get("unlock_prize") or "").strip()
        if unlock_prize:
            if unlock_prize not in {str(p.get("id")) for p in prizes}:
                return None, "「大奖解锁」选的奖品不在这个奖池里，刷新页面重选"
        try:
            unlock_after = int(payload.get("unlock_after") or 0)
        except (TypeError, ValueError):
            return None, "「抽满多少次才解锁」必须是整数"
        if unlock_prize:
            if unlock_after < 1 or unlock_after > 1000000:
                return None, "解锁抽数范围 1 - 1000000"
        else:
            unlock_after = 0

        return {
            "id": pid,
            "name": name,
            "desc": desc,
            "enabled": bool(payload.get("enabled", True)),
            "access_mode": mode,
            "access_groups": groups,
            "exclude_groups": excluded,
            "disclaimer": pool_note,
            "unlock_prize": unlock_prize,
            "unlock_after": unlock_after,
            "cost_type": cost_type,
            "cost_amount": cost_amount,
            "ticket_item": ticket_item,
            "multi_count": multi_count,
            "multi_cost": multi_cost,
            "prizes": prizes,
        }, ""

    # -------------------------------------------------- 抽奖：参与条件判断
    @staticmethod
    def _pool_state(pool: dict, group_id: str) -> tuple[bool, str]:
        """这个奖池在指定会话能不能参与，返回 (能否, 不能的原因)。

        判定顺序固定为 关闭 → 排除名单 → 主名单（允许/黑名单），
        排除名单优先级最高：一个群即使出现在允许名单里，只要也在排除名单就进不去。
        """
        name = pool.get("name") or "奖池"
        if not pool.get("enabled", True):
            return False, f"奖池「{name}」已关闭。"

        excluded = [str(g) for g in (pool.get("exclude_groups") or [])]
        if group_id and group_id in excluded:
            return False, (
                f"奖池「{name}」不开放给本群。\n"
                f"本群（{group_id}）在这个奖池的排除名单里，如属误配请联系管理员调整。"
            )

        mode = pool.get("access_mode") or "all"
        groups = [str(g) for g in (pool.get("access_groups") or [])]
        if mode == "whitelist":
            if not group_id:
                return False, f"奖池「{name}」只在指定群开放，私聊不能参与。"
            if group_id not in groups:
                return False, (
                    f"奖池「{name}」未授权本群参与。\n"
                    f"已授权群号：{'、'.join(groups) or '（未配置）'}\n"
                    "需要参与的话，请管理员把本群加入该奖池的允许名单。"
                )
        elif mode == "blacklist" and group_id and group_id in groups:
            return False, (
                f"奖池「{name}」不开放给本群。\n"
                f"本群（{group_id}）被管理员排除了。"
            )
        return True, ""

    @staticmethod
    def _pool_access_text(pool: dict) -> str:
        mode = pool.get("access_mode") or "all"
        groups = [str(g) for g in (pool.get("access_groups") or [])]
        excluded = [str(g) for g in (pool.get("exclude_groups") or [])]
        if mode == "whitelist":
            text = "仅限 " + ("、".join(groups) if groups else "（未配置群号）")
        elif mode == "blacklist":
            text = ("排除 " + "、".join(groups)) if groups else "所有会话"
        else:
            text = "所有会话"
        if excluded and mode != "blacklist":
            text += "；再排除 " + "、".join(excluded)
        return text

    @staticmethod
    def _find_pool(
        pools: list[dict], target: str, ordered: list[dict] | None = None
    ) -> dict | None:
        """按 ID / 名字 / 序号 / 唯一前缀找奖池。

        序号以 ``ordered``（默认全部奖池）为基准，和玩家看到的列表顺序一致。
        """
        key = (target or "").strip()
        if not key:
            return None
        low = key.casefold()
        for pool in pools:
            if str(pool.get("id") or "").casefold() == low:
                return pool
        for pool in pools:
            if str(pool.get("name") or "").strip().casefold() == low:
                return pool
        if key.isdigit():
            seq = ordered if ordered is not None else pools
            index = int(key) - 1
            if 0 <= index < len(seq):
                return seq[index]
        matches = [
            pool for pool in pools if str(pool.get("name") or "").casefold().startswith(low)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _lottery_pool(prizes: list[dict]) -> list[dict]:
        """可抽奖品：启用且库存不为 0（-1 表示不限量）。"""
        return [
            p
            for p in prizes
            if p.get("enabled") and int(p.get("stock", -1)) != 0
        ]

    def _unlock_locked(self, pool: dict) -> set[str]:
        """还没抽到解锁次数时，返回暂时不参与抽取的奖品 ID。

        进度来自 lottery_records 的累计条数，只在后台展示，群消息里不体现。
        """
        pid = str(pool.get("unlock_prize") or "").strip()
        after = int(pool.get("unlock_after") or 0)
        if not pid or after <= 0:
            return set()
        drew = self.store.lottery_pool_count(str(pool.get("id") or ""))
        return set() if drew >= after else {pid}

    @staticmethod
    def _cost_unit_text(pool: dict, amount: int) -> str:
        """把某个数量换算成消耗文案：200 积分 / 2 张抽奖券。"""
        if (pool.get("cost_type") or "points") == "ticket":
            return f"{amount} 张{pool.get('ticket_item') or '抽奖券'}"
        return f"{amount} 积分"

    @staticmethod
    def _lottery_cost_text(config: dict) -> str:
        return PointsCenterPlugin._cost_unit_text(
            config, int(config.get("cost_amount") or 0)
        )

    @staticmethod
    def _multi_count(pool: dict) -> int:
        """连抽次数；0 表示这个池只支持单抽。"""
        try:
            count = int(pool.get("multi_count") or 0)
        except (TypeError, ValueError):
            count = 0
        return count if 2 <= count <= LOTTERY_MULTI_LIMIT else 0

    @classmethod
    def _multi_cost(cls, pool: dict) -> int:
        """连抽一次的总价；没单独配就用「单抽 × 次数」。"""
        count = cls._multi_count(pool)
        if count < 2:
            return 0
        unit = int(pool.get("cost_amount") or 0)
        try:
            price = int(pool.get("multi_cost") or 0)
        except (TypeError, ValueError):
            price = 0
        if price <= 0:
            price = unit * count
        return max(1, min(1000000, price))

    @classmethod
    def _lottery_cost_lines(cls, pool: dict) -> str:
        """「单抽 200 积分｜连抽 ×10 2000 积分」，大厅和详情共用。"""
        unit = int(pool.get("cost_amount") or 0)
        parts = [f"单抽 {cls._cost_unit_text(pool, unit)}"]
        count = cls._multi_count(pool)
        if count >= 2:
            total = cls._multi_cost(pool)
            text = f"连抽 ×{count} {cls._cost_unit_text(pool, total)}"
            if total < unit * count:
                text += f"（省 {cls._cost_unit_text(pool, unit * count - total)}）"
            parts.append(text)
        return "｜".join(parts)

    def _refund_lottery(
        self, scope: str, user_id: str, cost_type: str, cost: int, ticket_item: str
    ) -> None:
        if cost_type == "ticket":
            self.store.add_item(user_id, ticket_item, cost)
        else:
            self.store.adjust(scope, user_id, cost, note="抽奖失败退回")

    @staticmethod
    def _pool_scope_text(pool: dict) -> str:
        """群消息里的简短范围描述（不把长群号堆在消息里）。"""
        mode = pool.get("access_mode") or "all"
        groups = [str(g) for g in (pool.get("access_groups") or [])]
        if mode == "whitelist":
            if not groups:
                return "仅限指定群（未配置）"
            return f"仅限 {len(groups)} 个指定群"
        if mode == "blacklist":
            return f"排除 {len(groups)} 个群" if groups else "所有群"
        return "所有群"

    @staticmethod
    def _tier_label(tier: Any) -> str:
        """奖项代号转中文；空字符串表示普通奖品。"""
        return LOTTERY_TIERS.get(str(tier or "").strip().lower(), "")

    @classmethod
    def _prize_title(cls, prize: dict) -> str:
        """奖品展示名：有奖项时加【一等奖】前缀。"""
        name = str(prize.get("name") or "")
        tier = cls._tier_label(prize.get("tier"))
        return f"【{tier}】{name}" if tier else name

    @classmethod
    def _prize_brief(cls, prize: dict) -> str:
        """列表里一行奖品：名称 ×数量｜概率。"""
        label = cls._prize_title(prize)
        if prize.get("type") == "item":
            amount = int(prize.get("amount") or 0)
            if amount > 0:
                label = f"{label} ×{amount}"
        pct = max(0, int(prize.get("weight") or 0)) / 100
        return f"{label}｜{pct:.2f}%"

    def _pool_list_text(
        self, pools: list[dict], title: str, hidden: list[str] | None = None
    ) -> str:
        """抽奖池大厅：一个池子一张卡，先对比再选一个进去。

        hidden 是不对本群开放的池名，只列名字，不展示奖品和入口。
        """
        if not pools:
            return "当前没有可参与的奖池。"
        shown = pools[:6]
        lines = [f"🎰 {title}（{len(pools)} 个）", ""]
        for index, pool in enumerate(shown, start=1):
            name = pool.get("name") or "奖池"
            active = [p for p in (pool.get("prizes") or []) if p.get("enabled")]
            lines.append(f"{index}. {name}")
            desc = str(pool.get("desc") or "").strip()
            if desc:
                lines.append(f"   {desc}")
            lines.append(f"   {self._lottery_cost_lines(pool)}")
            scope = self._pool_scope_text(pool)
            if scope != "所有群":
                lines.append(f"   范围：{scope}")
            if active:
                for prize in active[:4]:
                    lines.append(f"   · {self._prize_brief(prize)}")
                if len(active) > 4:
                    lines.append(f"   …还有 {len(active) - 4} 个奖品")
            else:
                lines.append("   （还没配置奖品）")
            lines.append(f"   👉 进入：/抽奖 {index}")
            lines.append("")
        if len(pools) > len(shown):
            lines.append(
                f"…还有 {len(pools) - len(shown)} 个池子，用 /抽奖池列表 名字 单独查看"
            )
            lines.append("")
        if hidden:
            lines.append("未对本群开放：" + "、".join(hidden[:6]))
            lines.append("")
        lines.append("进池子后可以选单抽或连抽")
        lines.append("完整奖池：/抽奖池列表 序号")
        lines.append("我的记录：/抽奖记录")
        return "\n".join(lines)

    def _no_pool_hint(self, pools: list[dict], group_id: str) -> str:
        """没得抽时，说清楚到底是没有奖池、全关了，还是被群限制挡住。"""
        if not pools:
            return "还没有配置抽奖奖池，找管理员在网页「抽奖」页新建。"
        if not any(p.get("enabled", True) for p in pools):
            return "所有抽奖奖池都已关闭，等管理员开放。"
        lines = ["当前会话没有可参与的奖池。", ""]
        for pool in pools[:10]:
            state = (
                "已关闭"
                if not pool.get("enabled", True)
                else self._pool_access_text(pool)
            )
            lines.append(f"· {pool.get('name')}（{state}）")
        lines.append("")
        lines.append("奖池可以限定群聊参与，去它开放的群里再抽。")
        return "\n".join(lines)

    def _blocked_hint(self, pools: list[dict], group_id: str) -> str:
        """没有任何可参与奖池时的提示：只有一个池就给精确原因，多个池给汇总。"""
        if len(pools) == 1 and pools[0].get("enabled", True):
            return self._pool_state(pools[0], group_id)[1]
        return self._no_pool_hint(pools, group_id)

    @staticmethod
    def _with_disclaimer(text: str, pool: dict | None = None) -> str:
        """在文案末尾追加这个奖池自己的声明；池里没填就不加。"""
        note = str((pool or {}).get("disclaimer") or "").strip()
        if not note:
            return text
        return f"{text}\n\n{note}"

    @staticmethod
    def _lone_pool(pools: list[dict]) -> dict | None:
        """只有一个启用中的池时返回它，用来挑这条消息该用谁的声明。"""
        if len(pools) == 1 and pools[0].get("enabled", True):
            return pools[0]
        return None

    # -------------------------------------------------- 抽奖：参数解析
    @staticmethod
    def _looks_like_action(token: str) -> bool:
        text = str(token or "").strip().lower()
        if text in {
            "单", "单抽", "抽", "抽一次",
            "连", "连抽", "十连", "多抽",
            "看", "详情",
            "single", "multi", "view",
        }:
            return True
        return text.isdigit() and len(text) <= 3

    @classmethod
    def _split_lottery_args(cls, target: str) -> tuple[str, str]:
        """把「奖池名 单」拆成 (奖池选择器, 动作)。动作可以是 单/连/看/数字。"""
        raw = str(target or "").replace("　", " ").strip()
        if not raw:
            return "", ""
        parts = raw.split()
        if len(parts) >= 2 and cls._looks_like_action(parts[-1]):
            head = " ".join(parts[:-1]).strip()
            if head:
                return head, parts[-1]
        if len(parts) == 1 and cls._looks_like_action(parts[0]) and not parts[0].isdigit():
            return "", parts[0]
        return raw, ""

    def _resolve_lottery_action(self, pool: dict, token: str) -> str:
        """返回 single / multi / view / bad，空串表示还没选动作（进池子页面）。"""
        text = str(token or "").strip().lower()
        if not text:
            return ""
        if text in {"单", "单抽", "抽", "抽一次", "single", "one"}:
            return "single"
        if text in {"连", "连抽", "十连", "多抽", "multi"}:
            return "multi"
        if text in {"看", "详情", "view"}:
            return "view"
        if text.isdigit():
            number = int(text)
            if number == 1:
                return "single"
            if number == self._multi_count(pool):
                return "multi"
        return "bad"

    def _do_lottery_full(
        self, event: AstrMessageEvent, target: str = ""
    ) -> tuple[str, list[str]]:
        """抽奖并返回 (文案, 中大奖的庆祝消息)。"""
        self._last_celebrations = []
        text, pool = self._lottery_draw(event, target)
        extras = list(getattr(self, "_last_celebrations", []) or [])
        self._last_celebrations = []
        return self._with_disclaimer(text, pool), extras

    def _do_lottery(self, event: AstrMessageEvent, target: str = "") -> str:
        text, _extras = self._do_lottery_full(event, target)
        return text

    def _lottery_draw(
        self, event: AstrMessageEvent, target: str = ""
    ) -> tuple[str, dict | None]:
        """抽奖主流程，返回 (文案, 命中的奖池)。

        无参数：多个池给大厅让人挑，只有一个池就直接单抽；
        带池名：进入该池子的主页（看完整奖池，不扣费）；
        带池名 + 动作：单抽 / 连抽。
        """
        config = self._load_lottery()
        pools = config.get("pools") or []
        group_id = self._group_id(event)
        usable = [p for p in pools if self._pool_state(p, group_id)[0]]
        selector, token = self._split_lottery_args(target)

        if not selector:
            if not usable:
                return self._blocked_hint(pools, group_id), self._lone_pool(pools)

            active = [p for p in pools if p.get("enabled", True)]
            usable_ids = {str(p.get("id")) for p in usable}
            locked_names = [
                str(p.get("name") or "")
                for p in active
                if str(p.get("id")) not in usable_ids
            ]

            # 只写了动作（/抽奖 单、/抽奖 连）：本群只有一个池时才这么用
            if token and len(usable) == 1:
                pool = usable[0]
                action = self._resolve_lottery_action(pool, token)
                if action == "multi":
                    count = self._multi_count(pool)
                    if count < 2:
                        return self._multi_off_text(pool), pool
                    return self._draw_pool(event, pool, config, count), pool
                if action in ("", "view"):
                    return self._pool_detail_text(pool, group_id), pool
                if action == "bad":
                    return (
                        f"「{token}」不是有效的抽奖方式。\n\n"
                        + self._pool_detail_text(pool, group_id)
                    ), pool
                return self._draw_pool(event, pool, config, 1), pool

            # 整个机器人只有这一个池：直接进它的主页，少一步
            if len(active) <= 1:
                return self._pool_detail_text(usable[0], group_id), usable[0]

            prefix = "先选一个奖池，再决定单抽还是连抽。\n\n" if token else ""
            return (
                prefix
                + self._pool_list_text(
                    usable, "本群可参与的抽奖池", locked_names
                ),
                None,
            )

        pool = self._find_pool(pools, selector, usable)
        if pool is None:
            if not usable:
                return self._blocked_hint(pools, group_id), self._lone_pool(pools)
            return (
                f"没找到奖池「{selector}」。\n\n"
                + self._pool_list_text(usable, "本群可参与的抽奖池")
            ), None

        ok, reason = self._pool_state(pool, group_id)
        if not ok:
            return reason, pool

        action = self._resolve_lottery_action(pool, token)
        if action in ("", "view"):
            return self._pool_detail_text(pool, group_id), pool
        if action == "bad":
            return (
                f"「{token}」不是有效的抽奖方式，可以填「单」「连」，或直接留空进来看看。\n\n"
                + self._pool_detail_text(pool, group_id)
            ), pool
        if action == "multi":
            count = self._multi_count(pool)
            if count < 2:
                return self._multi_off_text(pool), pool
            return self._draw_pool(event, pool, config, count), pool
        return self._draw_pool(event, pool, config, 1), pool

    @staticmethod
    def _multi_off_text(pool: dict) -> str:
        name = pool.get("name") or "奖池"
        return (
            f"奖池「{name}」没开连抽，只能单抽：\n"
            f"/抽奖 {name} 单"
        )

    # -------------------------------------------------- 抽奖：执行
    def _lottery_drawable(self, pool: dict) -> list[dict]:
        """当前真正能抽到的奖品：启用、有库存、且没被大奖解锁锁住。"""
        drawable = self._lottery_pool(
            [p for p in (pool.get("prizes") or []) if p.get("enabled")]
        )
        locked = self._unlock_locked(pool)
        if locked:
            drawable = [p for p in drawable if str(p.get("id")) not in locked]
        return drawable

    @staticmethod
    def _pick_prize(drawable: list[dict]) -> dict | None:
        """按权重抽一个；权重合计为 0 时返回 None。"""
        total = sum(max(0, int(p.get("weight") or 0)) for p in drawable)
        if total <= 0:
            return None
        roll = random.randint(1, total)
        acc = 0
        for prize in drawable:
            acc += max(0, int(prize.get("weight") or 0))
            if roll <= acc:
                return prize
        return drawable[-1] if drawable else None

    def _grant_lottery_prize(
        self, scope: str, user_id: str, prize: dict
    ) -> tuple[str, int, bool]:
        """发一个奖品，返回 (发放文案, 获得的积分, 是否成功)。"""
        ptype = prize.get("type")
        if ptype == "item":
            amount = int(prize.get("amount") or 0)
            self.store.add_item(user_id, str(prize.get("item") or ""), amount)
            return f"{prize.get('item')} x{amount}", 0, True
        if ptype == "points":
            amount = int(prize.get("amount") or 0)
            got = self.store.adjust(
                scope, user_id, amount, note=f"抽奖奖励：{prize.get('name')}"
            )
            if not got.get("ok"):
                return "", 0, False
            return f"{amount} 积分", amount, True
        return "谢谢参与", 0, True

    @classmethod
    def _lottery_celebrations(
        cls, pool_name: str, user_name: str, results: list[tuple[dict, str]]
    ) -> list[str]:
        """中了带等级的奖，生成 3 条庆祝文案；普通奖品返回空列表。"""
        best: tuple[int, str, dict, str] | None = None
        for prize, detail in results:
            tier = str(prize.get("tier") or "").strip().lower()
            rank = LOTTERY_TIER_RANK.get(tier, 0)
            if not rank:
                continue
            if best is None or rank > best[0]:
                best = (rank, cls._tier_label(tier), prize, detail)
        if best is None:
            return []
        _, label, prize, detail = best
        name = str(prize.get("name") or "")
        count = sum(
            1
            for p, _ in results
            if str(p.get("id")) == str(prize.get("id"))
        )
        more = f"（本次共中 {count} 个）" if count > 1 else ""
        who = user_name or "这位群友"
        return [
            f"🎉 恭喜 {who} 在「{pool_name}」抽中{label}「{name}」！{more}",
            f"🎊 {label}诞生！{detail} 已经发到 {who} 手上，欧气拉满～",
            f"✨ 掌声送给 {who}！{label}「{name}」实至名归，"
            f"下一个中{label}的会是谁？",
        ]

    def _draw_pool(
        self, event: AstrMessageEvent, pool: dict, config: dict, times: int = 1
    ) -> str:
        """在指定奖池里抽 times 次：成本、概率、库存只用这个奖池自己的数据。"""
        self._last_celebrations: list[str] = []
        name = pool.get("name") or "奖池"
        prizes = [p for p in (pool.get("prizes") or []) if p.get("enabled")]
        if not prizes:
            return f"奖池「{name}」还没配置奖品，找管理员在网页「抽奖」页添加。"

        drawable = self._lottery_drawable(pool)
        if not drawable:
            locked = self._unlock_locked(pool) & {str(p.get("id")) for p in prizes}
            if locked:
                return f"奖池「{name}」暂时抽不了，等管理员调整。"
            return f"奖池「{name}」里的奖品都抽完了，等管理员补货。"

        count = self._multi_count(pool)
        times = max(1, int(times or 1))
        if count < 2:
            times = 1
        times = min(times, count) if count >= 2 else 1

        user_id = self._user_id(event)
        sender = self._sender_name(event)
        scope = self._scope(event)
        if not user_id:
            return "取不到你的身份。"

        cost_type = pool.get("cost_type") or "points"
        unit = int(pool.get("cost_amount") or 0)
        total_cost = self._multi_cost(pool) if times > 1 else unit
        ticket_item = pool.get("ticket_item") or "抽奖券"
        cost_text = self._cost_unit_text(pool, total_cost)
        multi_head = f"连抽 {times} 次" if times > 1 else f"奖池「{name}」"

        if cost_type == "ticket":
            have = self.store.get_item_count(user_id, ticket_item)
            if have < total_cost:
                if times > 1:
                    return (
                        f"{multi_head}需要 {cost_text}，你现在只有 "
                        f"{have} 张{ticket_item}，可以单抽：/抽奖 {name} 单"
                    )
                return (
                    f"奖池「{name}」需要 {cost_text}，你现在只有 "
                    f"{have} 张{ticket_item}。\n"
                    "抽奖券可以找管理员在网页「虚拟物品」页发放。"
                )
        else:
            have = self.store.balance(scope, user_id)
            if have < total_cost:
                if times > 1:
                    return (
                        f"{multi_head}需要 {cost_text}，你现在只有 {have} 分，"
                        f"可以单抽：/抽奖 {name} 单"
                    )
                return f"{multi_head}需要 {cost_text}，你现在只有 {have} 分。"

        # 先扣成本；没抽成的次数后面按比例退回
        if cost_type == "ticket":
            self.store.add_item(user_id, ticket_item, -total_cost)
        else:
            note = f"连抽 {times} 次：{name}" if times > 1 else f"抽奖消耗：{name}"
            paid = self.store.adjust(scope, user_id, -total_cost, note=note)
            if not paid.get("ok"):
                return "扣除积分失败，请稍后再试。"

        results: list[tuple[dict, str]] = []
        gained_points = 0
        done = 0
        refunded = 0
        stock_changed = False
        grant_failed = False

        for _ in range(times):
            drawable = self._lottery_drawable(pool)
            if not drawable:
                break
            picked = self._pick_prize(drawable)
            if picked is None:
                break
            detail, gained, ok = self._grant_lottery_prize(scope, user_id, picked)
            if not ok:
                grant_failed = True
                break
            done += 1
            gained_points += gained
            results.append((picked, detail))

            stock = int(picked.get("stock", -1))
            if stock >= 0:
                # picked 就是本奖池 prizes 里的同一个 dict，改它只影响这个奖池
                picked["stock"] = max(0, stock - 1)
                stock_changed = True

            self.store.add_lottery_record(
                user_id,
                sender,
                scope,
                str(picked.get("name") or ""),
                str(picked.get("type") or ""),
                detail,
                cost_type,
                total_cost if times == 1 else max(1, total_cost // times),
                pool_id=str(pool.get("id") or ""),
                pool_name=name,
            )

        if stock_changed and not self._save_lottery(config):
            logger.warning("[points] 抽奖扣库存写盘失败")

        if done < times:
            refund = int(round(total_cost * (times - done) / times))
            if refund > 0:
                self._refund_lottery(scope, user_id, cost_type, refund, ticket_item)
                refunded = refund

        if not results:
            if grant_failed:
                return "发奖失败，本次消耗已退回，请稍后再试。"
            return f"奖池「{name}」暂时抽不了，等管理员补货。"

        self._last_celebrations = self._lottery_celebrations(name, sender, results)

        if times == 1:
            picked, detail = results[0]
            stock = int(picked.get("stock", -1))
            lines = [
                f"🎰 抽奖结果 · {name}",
                f"抽中：{self._prize_title(picked)}（{detail}）",
                f"本次消耗：{cost_text}",
                f"该奖品库存：{'不限' if stock < 0 else max(0, stock - 1)}",
            ]
            if cost_type == "points":
                lines.append(f"剩余积分：{self.store.balance(scope, user_id)}")
            else:
                lines.append(
                    f"剩余{ticket_item}："
                    f"{self.store.get_item_count(user_id, ticket_item)} 张"
                )
            return "\n".join(lines)

        tally: dict[str, int] = {}
        for picked, detail in results:
            label = self._prize_title(picked)
            if picked.get("type") != "none":
                label = f"{label}（{detail}）"
            tally[label] = tally.get(label, 0) + 1

        lines = [f"🎰 连抽结果 · {name}（{times} 次）", f"共消耗：{cost_text}"]
        if refunded:
            lines.append(
                f"有 {times - done} 次没抽成，已退回 "
                f"{self._cost_unit_text(pool, refunded)}"
            )
        lines.append("")
        for label, cnt in sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"· {label} ×{cnt}")
        if gained_points:
            lines.append("")
            lines.append(f"其中积分返还：{gained_points}")
        lines.append("")
        if cost_type == "points":
            lines.append(f"剩余积分：{self.store.balance(scope, user_id)}")
        else:
            lines.append(
                f"剩余{ticket_item}：{self.store.get_item_count(user_id, ticket_item)} 张"
            )
        return "\n".join(lines)

    def _pool_detail_text(self, pool: dict, group_id: str) -> str:
        """单个池子的主页：完整奖池 + 单抽/连抽入口（进入不扣费）。"""
        name = pool.get("name") or "奖池"
        prizes = [p for p in (pool.get("prizes") or []) if p.get("enabled")]
        ok, reason = self._pool_state(pool, group_id)
        lines = [f"🎰 {name}"]
        desc = str(pool.get("desc") or "").strip()
        if desc:
            lines.append(f"说明：{desc}")
        lines.append(f"参与范围：{self._pool_scope_text(pool)}")
        lines.append(f"消耗：{self._lottery_cost_lines(pool)}")
        total = sum(max(0, int(p.get("weight") or 0)) for p in prizes) / 100
        lines.append(f"奖品 {len(prizes)} 个｜概率合计：{total:.2f}%")
        if not ok:
            lines.append(f"⚠️ {reason.splitlines()[0]}")
        lines.append("")
        if not prizes:
            lines.append("这个奖池还没配置奖品。")
        for prize in prizes:
            stock = int(prize.get("stock", -1))
            stock_text = "不限" if stock < 0 else ("已抽完" if stock == 0 else f"剩 {stock}")
            pct = max(0, int(prize.get("weight") or 0)) / 100
            label = self._prize_title(prize)
            if prize.get("type") == "item":
                amount = int(prize.get("amount") or 0)
                if amount > 0:
                    label = f"{label} ×{amount}"
            lines.append(f"· {label} —— {pct:.2f}%｜库存 {stock_text}")
        if any(int(p.get("stock", -1)) == 0 for p in prizes):
            lines.append("")
            lines.append("库存为 0 的奖品暂不参与，概率会按剩余奖品重新分配。")

        lines.append("")
        if ok:
            lines.append("🎯 选好了就开始")
            lines.append(f"单抽：/抽奖 {name} 单")
            count = self._multi_count(pool)
            if count >= 2:
                lines.append(f"连抽 ×{count}：/抽奖 {name} 连")
            else:
                lines.append("连抽：本池未开启")
        else:
            lines.append("这个池子当前不能参与，换一个试试：/抽奖")
        lines.append("奖池列表：/抽奖")
        lines.append("我的记录：/抽奖记录")
        return "\n".join(lines)

    def _do_lottery_prizes(self, event: AstrMessageEvent, target: str = "") -> str:
        text, pool = self._lottery_prize_text(event, target)
        return self._with_disclaimer(text, pool)

    def _lottery_prize_text(
        self, event: AstrMessageEvent, target: str = ""
    ) -> tuple[str, dict | None]:
        """不带参数看奖池大厅；带参数看指定奖池的完整奖池。"""
        config = self._load_lottery()
        pools = config.get("pools") or []
        group_id = self._group_id(event)
        target = (target or "").strip()
        usable = [p for p in pools if self._pool_state(p, group_id)[0]]

        if target:
            pool = self._find_pool(pools, target, usable)
            if pool is None:
                if not usable:
                    return self._blocked_hint(pools, group_id), self._lone_pool(pools)
                return (
                    f"没找到奖池「{target}」。\n\n"
                    + self._pool_list_text(usable, "本群可参与的抽奖池"),
                    None,
                )
            return self._pool_detail_text(pool, group_id), pool

        if not pools:
            return "还没有配置抽奖奖池，找管理员在网页「抽奖」页新建。", None
        if not usable:
            return self._blocked_hint(pools, group_id), self._lone_pool(pools)
        active = [p for p in pools if p.get("enabled", True)]
        if len(active) <= 1:
            return self._pool_detail_text(usable[0], group_id), usable[0]
        usable_ids = {str(p.get("id")) for p in usable}
        locked_names = [
            str(p.get("name") or "")
            for p in active
            if str(p.get("id")) not in usable_ids
        ]
        return self._pool_list_text(usable, "本群可参与的抽奖池", locked_names), None

    # -------------------------------------------------- 抽奖：按钮菜单
    @staticmethod
    def _btn_label(name: str, limit: int = 7) -> str:
        """按钮标签：过长的奖池名截断加省略号。"""
        chars = list(str(name or "奖池"))
        return "".join(chars[:limit]) + ("…" if len(chars) > limit else "")

    def _lottery_keyboard(
        self, event: AstrMessageEvent, text: str
    ) -> dict | None:
        """按回复内容给抽奖消息配按钮：大厅给「进入/连抽」，池子页给「单抽/连抽」。

        返回 QQ 键盘结构；不是抽奖类的文案（拦截提示、记录等）返回 None。
        """
        if not text:
            return None
        config = self._load_lottery()
        pools = config.get("pools") or []
        group_id = self._group_id(event)
        usable = [p for p in pools if self._pool_state(p, group_id)[0]]
        if not usable:
            return None

        first = text.splitlines()[0].strip()
        counter = {"n": 0}

        def make(label: str, command: str, style: int = 1) -> dict:
            counter["n"] += 1
            return {
                "id": str(counter["n"]),
                "render_data": {
                    "label": label,
                    "visited_label": label,
                    "style": style,
                },
                "action": {
                    "type": 2,
                    "permission": {"type": 2},
                    "data": command,
                    "unsupported_tips": "请升级到最新版 QQ",
                },
            }

        def find_pool(name: str) -> dict | None:
            for pool in usable:
                if str(pool.get("name") or "") == name:
                    return pool
            return None

        rows: list[dict] = []

        if first.startswith("🎰 本群可参与的抽奖池"):
            for pool in usable[:5]:
                name = str(pool.get("name") or "奖池")
                short = self._btn_label(name)
                # 大厅只负责「选池」；单抽/连抽的入口放在池子主页里
                rows.append(
                    {"buttons": [make(f"进入{short}", f"/抽奖 {name}")]}
                )
            # QQ 键盘最多 5 行：池子多的时候先保证每个池都有一个入口
            if rows and len(rows) < 5:
                rows.append({"buttons": [make("抽奖记录", "/抽奖记录", 0)]})
            return {"content": {"rows": rows[:5]}} if rows else None

        if "🎯 选好了就开始" in text and first.startswith("🎰 "):
            pool = find_pool(first[2:].strip())
            if pool is None:
                return None
            name = str(pool.get("name") or "奖池")
            row = [make("单抽 1 次", f"/抽奖 {name} 单")]
            count = self._multi_count(pool)
            if count >= 2:
                row.append(make(f"{count}连抽", f"/抽奖 {name} 连"))
            rows.append({"buttons": row})
            rows.append(
                {"buttons": [make("抽奖池列表", "/抽奖", 0),
                             make("抽奖记录", "/抽奖记录", 0)]}
            )
            return {"content": {"rows": rows}}

        if first.startswith("🎰 抽奖结果") or first.startswith("🎰 连抽结果"):
            name = first.split("·", 1)[-1].strip()
            if name.endswith("）"):
                name = name.rsplit("（", 1)[0].strip()
            pool = find_pool(name)
            if pool is None:
                return None
            count = self._multi_count(pool)
            again = [make("再抽一次", f"/抽奖 {name} 单")]
            if count >= 2:
                again.append(make(f"再 {count} 连", f"/抽奖 {name} 连"))
            rows.append({"buttons": again})
            rows.append(
                {"buttons": [make("抽奖池列表", "/抽奖", 0),
                             make("抽奖记录", "/抽奖记录", 0)]}
            )
            return {"content": {"rows": rows}}

        return None

    async def _send_lottery_keyboard(self, event: AstrMessageEvent, text: str) -> bool:
        """把抽奖文案发成带按钮的 markdown 消息；发不了就返回 False 走纯文本。"""
        keyboard = self._lottery_keyboard(event, text)
        if keyboard is None:
            return False
        bot = getattr(event, "bot", None)
        api = getattr(bot, "api", None)
        if api is None or not hasattr(api, "post_group_message"):
            return False
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return False
        try:
            await api.post_group_message(
                group_openid=group_id,
                msg_type=2,
                markdown={"content": text},
                keyboard=keyboard,
                msg_id=getattr(event.message_obj, "message_id", None),
                msg_seq=random.randint(1, 10000),
            )
            event.stop_event()
            return True
        except Exception as exc:
            logger.warning(f"[points] 抽奖按钮发送失败，回退纯文本：{exc}")
            return False

    def _do_lottery_records(self, event: AstrMessageEvent) -> str:
        # 记录可能混多个奖池，没有唯一归属，统一不加声明
        return self._lottery_record_text(event)

    def _lottery_record_text(self, event: AstrMessageEvent) -> str:
        user_id = self._user_id(event)
        if not user_id:
            return "取不到你的身份。"
        rows = self.store.lottery_records(user_id, 10)
        if not rows:
            return "你还没有抽奖记录。发 /抽奖 试试。"
        lines = ["🎰 你的最近抽奖记录", ""]
        for r in rows:
            ts = str(r.get("created_at") or "").replace("T", " ")[5:16]
            pool_name = str(r.get("pool_name") or "").strip()
            tag = f"[{pool_name}] " if pool_name else ""
            lines.append(
                f"· {ts} {tag}{r.get('prize_name')}（{r.get('prize_detail')}）"
            )
        return "\n".join(lines)

    async def _page_lottery(self):
        config = self._load_lottery()
        return json_response(
            {
                "version": LOTTERY_VERSION,
                "pools": config.get("pools") or [],
                "stats": self.store.lottery_stats_by_pool(),
                "counts": self.store.lottery_pool_counts(),
            }
        )

    async def _page_lottery_save(self):
        """按奖池逐个保存：只动请求里的那一个池，其它池原样不动。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        if not isinstance(payload, dict):
            return error_response("请求格式不对")

        config = self._load_lottery()
        pools: list[dict] = config.get("pools") or []
        action = str(payload.get("action") or "save").strip().lower()

        if action == "delete":
            pid = str(payload.get("id") or "").strip()
            if not pid:
                return error_response("缺少奖池 ID")
            left = [p for p in pools if str(p.get("id")) != pid]
            if len(left) == len(pools):
                return error_response("没有找到这个奖池")
            if not left:
                return error_response("至少要保留一个奖池")
            config["pools"] = left
            if not self._save_lottery(config):
                return error_response("保存失败：写入 lottery.json 出错")
            logger.info(f"[points] 抽奖奖池已删除：{pid}")
            return json_response({"ok": True, "deleted": pid, "pools": left})

        raw_pool = payload.get("pool")
        if not isinstance(raw_pool, dict):
            return error_response("缺少奖池数据")

        pid = str(raw_pool.get("id") or "").strip()
        others = [p for p in pools if str(p.get("id")) != pid]
        pool, error = self._normalize_pool(raw_pool, others)
        if error:
            return error_response(error)

        replaced = False
        for index, item in enumerate(pools):
            if pid and str(item.get("id")) == pid:
                pools[index] = pool
                replaced = True
                break
        if not replaced:
            if len(pools) >= LOTTERY_POOL_LIMIT:
                return error_response(f"最多 {LOTTERY_POOL_LIMIT} 个奖池")
            pools.append(pool)

        config["pools"] = pools
        if not self._save_lottery(config):
            return error_response("保存失败：写入 lottery.json 出错")
        logger.info(
            f"[points] 抽奖奖池已保存：{pool['name']}（{pool['id']}）"
            f" {len(pool['prizes'])} 个奖品，{self._lottery_cost_lines(pool)}，"
            f"参与范围 {self._pool_access_text(pool)}"
        )
        return json_response({"ok": True, "pool": pool, "pools": pools})

    async def _page_lottery_records(self):
        """抽奖记录：按奖池 / 奖品类型 / 关键词过滤，分页返回。"""
        query = request.query if request else {}
        pid = str(query.get("pool", "") or "").strip()
        ptype = str(query.get("type", "") or "").strip().lower()
        keyword = str(query.get("q", "") or "").strip()[:40]
        try:
            limit = int(query.get("limit", 50) or 50)
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = int(query.get("offset", 0) or 0)
        except (TypeError, ValueError):
            offset = 0
        limit = max(1, min(limit, 200))
        offset = max(0, offset)
        items = self.store.lottery_records(
            "",
            limit,
            pool_id=pid or None,
            offset=offset,
            prize_type=ptype or None,
            keyword=keyword,
        )
        total = self.store.lottery_records_count(
            "", pool_id=pid or None, prize_type=ptype or None, keyword=keyword
        )
        return json_response(
            {"items": items, "total": total, "limit": limit, "offset": offset}
        )

    async def _page_lottery_check(self):
        """群视角检查：某个群能参与哪些奖池、被哪些挡住、原因是什么。

        不带 group 参数时按私聊判定，方便确认「仅指定群」的池私聊确实进不去。
        """
        gid = str(request.query.get("group", "") or "").strip() if request else ""
        config = self._load_lottery()
        pools = config.get("pools") or []
        out = []
        for pool in pools:
            allowed, reason = self._pool_state(pool, gid)
            out.append(
                {
                    "id": str(pool.get("id") or ""),
                    "name": str(pool.get("name") or ""),
                    "enabled": bool(pool.get("enabled", True)),
                    "access_mode": str(pool.get("access_mode") or "all"),
                    "access_text": self._pool_access_text(pool),
                    "allowed": allowed,
                    "reason": reason.replace("\n", " ").strip(),
                }
            )
        return json_response(
            {
                "group_id": gid,
                "is_private": not gid,
                "allowed_count": len([x for x in out if x["allowed"]]),
                "pools": out,
            }
        )

    async def _page_couples(self):
        """全服恋爱关系：谁和谁、类型、连签、到期、今天谁签了。"""
        db = self.store._db
        today = datetime.now().strftime("%Y-%m-%d")
        rows = db.execute(
            "SELECT id, a_id, b_id, a_name, b_name, rel, started_at, expires_at, status "
            "FROM couples WHERE scope = 'global' "
            "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id DESC"
        ).fetchall()
        out = []
        for r in rows:
            info = self.couple.streak_info(int(r["id"]))
            gaps = self.couple.my_gaps(str(r["a_id"]), date.today())
            if gaps.get("ok"):
                a_gaps = [str(x) for x in (gaps.get("my_gaps") or [])]
                b_gaps = [str(x) for x in (gaps.get("partner_gaps") or [])]
            else:
                a_gaps, b_gaps = [], []
            signed = [
                str(x["user_id"])
                for x in db.execute(
                    "SELECT DISTINCT user_id FROM couple_checkins "
                    "WHERE couple_id = ? AND check_date = ?",
                    (r["id"], today),
                ).fetchall()
            ]
            out.append(
                {
                    "id": int(r["id"]),
                    "a_id": str(r["a_id"]),
                    "a_name": str(r["a_name"] or ""),
                    "b_id": str(r["b_id"]),
                    "b_name": str(r["b_name"] or ""),
                    "rel": str(r["rel"] or ""),
                    "started_at": str(r["started_at"] or ""),
                    "expires_at": str(r["expires_at"] or ""),
                    "streak": int(info.get("streak") or 0),
                    "days_left": int(info.get("days_left") or 0),
                    "signed": signed,
                    "status": str(r["status"] or "active"),
                    "a_gaps": a_gaps,
                    "b_gaps": b_gaps,
                }
            )
        return json_response(out)

    async def _page_friends(self):
        """全服友谊团队：队伍、队长、成员、连签、今天谁签了。"""
        db = self.store._db
        today = datetime.now().strftime("%Y-%m-%d")
        rows = db.execute(
            "SELECT id, title, owner_id, started_at, expires_at, status "
            "FROM friend_teams WHERE scope = 'global' "
            "ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, id DESC"
        ).fetchall()
        out = []
        for r in rows:
            tid = int(r["id"])
            members = self.friend.members(tid)
            info = self.friend.streak_info(tid)
            signed = {
                str(x["user_id"])
                for x in db.execute(
                    "SELECT DISTINCT user_id FROM friend_checkins "
                    "WHERE team_id = ? AND check_date = ?",
                    (tid, today),
                ).fetchall()
            }
            gap_map: dict[str, list[str]] = {}
            for m in members:
                uid = str(m["user_id"])
                gi = self.friend.my_gaps(uid, date.today())
                gap_map[uid] = (
                    [str(x) for x in (gi.get("my_gaps") or [])] if gi.get("ok") else []
                )
            out.append(
                {
                    "id": tid,
                    "title": str(r["title"] or ""),
                    "status": str(r["status"] or "active"),
                    "owner_id": str(r["owner_id"] or ""),
                    "member_count": len(members),
                    "members": [
                        {
                            "user_id": str(m["user_id"]),
                            "name": str(m["name"] or ""),
                            "short": identity.short(str(m["user_id"])),
                            "signed": str(m["user_id"]) in signed,
                            "gaps": gap_map.get(str(m["user_id"]), []),
                            "is_owner": str(m["user_id"]) == str(r["owner_id"]),
                        }
                        for m in members
                    ],
                    "started_at": str(r["started_at"] or ""),
                    "expires_at": str(r["expires_at"] or ""),
                    "streak": int(info.get("streak") or 0),
                    "days_left": int(info.get("days_left") or 0),
                    "signed_count": len(signed),
                }
            )
        return json_response(out)

    async def _page_identities(self):
        """成员身份码总表：每个人的完整身份码 + 所在群 + 余额。"""
        db = self.store._db
        names = self._group_names()
        gid = str(request.query.get("group", "") or "").strip() if request else ""

        members = db.execute(
            "SELECT user_id, name, points FROM members WHERE scope = 'global' "
            "ORDER BY points DESC, user_id ASC"
        ).fetchall()

        # 每个人参与过的群
        scope_map: dict[str, list[str]] = {}
        for row in db.execute(
            "SELECT user_id, GROUP_CONCAT(DISTINCT scope) AS scopes "
            "FROM points_ledger WHERE scope LIKE 'group:%' GROUP BY user_id"
        ).fetchall():
            scope_map[str(row["user_id"])] = [
                s for s in str(row["scopes"] or "").split(",") if s
            ]

        excl = self._ui_admin_member_ids()
        out = []
        for m in members:
            uid = str(m["user_id"])
            scopes = scope_map.get(uid, [])
            groups = [
                {"group_id": s.split(":", 1)[-1], "name": names.get(s.split(":", 1)[-1], "")}
                for s in scopes
            ]
            if gid and not any(g["group_id"] == gid for g in groups):
                continue
            is_ui = uid.upper() in excl
            out.append(
                {
                    "user_id": uid,
                    "short": identity.short(uid),
                    "name": str(m["name"] or ""),
                    # UI 管理员不记入统计，前端显示为「不记入」
                    "points": None if is_ui else int(m["points"] or 0),
                    "is_ui_admin": is_ui,
                    "groups": groups,
                }
            )
        return json_response(out)

    async def _page_adjust_targets(self):
        """批量调整前统计人数：本群走平台成员列表，拿不到退回积分成员。"""
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        query = request.query if request else {}
        target = str(query.get("target") or "group").strip().lower()
        gid = str(query.get("group") or "").strip()
        if target == "group":
            if not gid:
                return error_response("缺少群号")
            ids = await self._group_member_ids(gid)
        else:
            ids = self._adjust_target_ids("global")
        return json_response({"target": target, "count": len(ids)})

    async def _page_adjust(self):
        """网页端加分/扣分：单人、本群全员、全服全员。

        单人：``{target: "member", group, user_id, amount, reason}``
        本群：``{target: "group", group, amount, reason}``
        全服：``{target: "global", amount, reason}``
        """
        if not WEB_API_READY:
            return error_response("当前 AstrBot 不支持")
        payload = await request.json(default={}) or {}
        target = str(payload.get("target") or "member").strip().lower()
        if target not in ("member", "group", "global"):
            return error_response("调整对象只能是 member / group / global")
        gid = str(payload.get("group") or "").strip()
        uid = str(payload.get("user_id") or "").strip()
        try:
            amount = int(payload.get("amount") or 0)
        except (TypeError, ValueError):
            return error_response("分数必须是整数")
        if amount == 0:
            return error_response("分数不能为 0")
        reason = str(payload.get("reason") or "").strip()
        if not reason:
            reason = "网页端加分" if amount > 0 else "网页端扣分"

        if target in ("member", "group") and not gid:
            return error_response("请选择群")

        if target == "member":
            if not uid:
                return error_response("请选择用户")
            # 允许直接填短码/身份码
            if len(uid) < 16:
                resolved, _name = self._resolve_identity(uid)
                if not resolved:
                    return error_response(f"没找到身份码「{uid}」对应的用户")
                uid = resolved
            scope = f"group:{gid}"
            result = self.store.adjust(scope, uid, amount, note=reason)
            if not result.get("ok"):
                return error_response("调整失败")
            logger.info(
                f"[points] 网页端调整 {scope}/{uid[:8]} {amount:+d} -> {result['balance']}"
            )
            return json_response(
                {
                    "ok": True,
                    "target": "member",
                    "delta": int(result.get("delta") or 0),
                    "balance": int(result.get("balance") or 0),
                }
            )

        if target == "group":
            member_ids = await self._group_member_ids(gid)
        else:
            member_ids = self._adjust_target_ids(target, gid)
        if not member_ids:
            return error_response("没有可调整的成员")
        scope = f"group:{gid}" if target == "group" else "global"
        done = 0
        skipped = 0
        total = 0
        for member_id in member_ids:
            result = self.store.adjust(scope, member_id, amount, note=reason)
            if result.get("ok") and int(result.get("delta") or 0):
                done += 1
                total += int(result.get("delta") or 0)
            else:
                skipped += 1
        logger.info(
            "[points] 网页端批量调整 target=%s scope=%s %+d：%s 人，合计 %+d，跳过 %s 人",
            target,
            scope,
            amount,
            done,
            total,
            skipped,
        )
        return json_response(
            {
                "ok": True,
                "target": target,
                "scope": scope,
                "count": done,
                "skipped": skipped,
                "total": total,
                "amount": amount,
            }
        )

    def _adjust_target_ids(self, target: str, gid: str = "") -> list[str]:
        """批量调整的对象：本群按有过流水的成员，全服按全局钱包。"""
        excl = {str(x).upper() for x in self._ui_admin_member_ids()}
        db = self.store._db
        if target == "global":
            rows = db.execute(
                "SELECT user_id FROM members WHERE scope = 'global'"
            ).fetchall()
        else:
            # 有积分流水的 + 在群里发过言的，都算「本群成员」
            rows = db.execute(
                "SELECT DISTINCT user_id FROM points_ledger WHERE scope = ? "
                "UNION SELECT user_id FROM group_seen WHERE group_id = ?",
                (f"group:{gid}", gid),
            ).fetchall()
        ids: list[str] = []
        for row in rows:
            user_id = str(row["user_id"] or "").strip()
            if not user_id or user_id.upper() in excl:
                continue
            ids.append(user_id)
        return ids[:2000]

    async def _group_member_ids(self, gid: str) -> list[str]:
        """本群全员：优先问平台要成员列表，拿不到再退回「有流水的成员」。"""
        gid = str(gid or "").strip()
        if not gid:
            return []
        context = getattr(self, "context", None)
        manager = getattr(context, "platform_manager", None) if context else None
        insts = list(getattr(manager, "platform_insts", []) or []) if manager else []
        for inst in insts:
            try:
                if str(getattr(inst.meta(), "name", "")) != "aiocqhttp":
                    continue
                client = inst.get_client()
                result = await asyncio.wait_for(
                    client.call_action("get_group_member_list", group_id=int(gid)),
                    timeout=8,
                )
            except Exception as exc:
                logger.debug(f"[points] 拉取群 {gid} 成员失败：{exc}")
                continue
            rows = result.get("data") if isinstance(result, dict) else result
            if not isinstance(rows, list):
                continue
            excl = {str(x).upper() for x in self._ui_admin_member_ids()}
            ids = [
                str(item.get("user_id"))
                for item in rows
                if isinstance(item, dict) and item.get("user_id")
                and str(item.get("user_id")).upper() not in excl
            ]
            if ids:
                return ids[:2000]
        return self._adjust_target_ids("group", gid)

    # ------------------------------------------------------------------ 生命周期
    async def terminate(self) -> None:
        if self._weekly_task is not None:
            self._weekly_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._weekly_task
            self._weekly_task = None
        if getattr(self, "_schedule_task", None) is not None:
            self._schedule_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._schedule_task
            self._schedule_task = None
        self.clock.save()
        # couple/friend 复用 store 的连接，close 是 no-op；最后关 store
        self.couple.close()
        self.friend.close()
        self.store.close()
        logger.info("[points] 插件已卸载")
