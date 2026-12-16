# -*- coding: utf-8 -*-
"""统一身份码：每个用户一个稳定不变的 openid，作为跨插件的唯一身份标识。

约定：
  * 完整身份码 = 平台给的 user_id / openid（QQ 官方是 32 位十六进制）
  * 短码       = 身份码前 8 位，用于展示和口头传达
  * 所有需要「指名某个用户」的命令，都可以用完整身份码或短码指定
"""

from __future__ import annotations

import re

#: 展示用短码长度
SHORT_LEN = 8

#: 允许用户输入时带的前缀/分隔符，例如 #E0C571CA、id:E0C571CA
_PREFIX_RE = re.compile(r"^\s*(?:id|＃|#|身份码)\s*[:：]?\s*", re.IGNORECASE)


def normalize(token: str) -> str:
    """把用户输入的身份码规范化：去前缀、去空格、统一大写。"""
    text = _PREFIX_RE.sub("", str(token or "")).strip()
    return re.sub(r"\s+", "", text).upper()


def short(user_id: str) -> str:
    """展示用短码（前 8 位）。"""
    text = str(user_id or "")
    return text[:SHORT_LEN].upper()


def display(user_id: str, name: str = "") -> str:
    """「昵称（短码）」形式的展示串。"""
    label = (name or "").strip() or "未知"
    return f"{label}（{short(user_id)}）"


def is_probably_id(token: str) -> bool:
    """判断这串东西更像身份码而不是序号。

    纯数字且不超过 3 位当作序号（1、2、3…），其余一律按身份码找。
    """
    text = normalize(token)
    if not text:
        return False
    if text.isdigit() and len(text) <= 3:
        return False
    return True


def match(user_id: str, token: str) -> bool:
    """判断某个 user_id 是否匹配输入的身份码（完整或前缀）。"""
    want = normalize(token)
    if not want:
        return False
    return str(user_id or "").upper().startswith(want)
