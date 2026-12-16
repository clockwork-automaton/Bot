#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""life.py — 一只能“过日子”的鲸鱼娘：精力、心情、作息、熟悉度。

不是模拟器，只做三件对聊天有实际影响的事：

  1. **精力**随时间走 + 白天聊得越多掉得越快；深夜/低精力时主动开口更少、
     句子更短。没有后台循环，全靠读的时候按时间惰性结算。
  2. **心情**是一个 -1..1 的偏移量，被“谢谢/喜欢/讨厌/滚”这类词轻推，
     再按半衰期自己回落。它只影响语气，不决定立场。
  3. **熟悉度**按人累计互动，30 天半衰期；熟人面前可以更放松，生人面前收着点。

状态存在 profiles.db 的 life_state / relationships 两张表里，重启不丢。
所有数值都是“读时算”，不写定时任务 —— 机器人没运行的那几个小时也应该“过去”了。
"""

from __future__ import annotations

import datetime
import math
import time
from typing import Any

# 一天里的精力基线（小时, 0-100）。中间线性插值，避免整点跳变。
_ENERGY_POINTS = (
    (0, 18), (6, 25), (8, 85), (11, 82), (13, 62),
    (15, 55), (18, 72), (21, 68), (23, 42), (24, 18),
)

_DEFAULT_UP = ("谢谢", "喜欢", "可爱", "好耶", "不错", "厉害", "开心", "抱抱")
_DEFAULT_DOWN = ("滚", "烦", "闭嘴", "讨厌", "生气", "恶心", "傻逼", "废物")


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _energy_base(hour: float) -> float:
    for (h1, v1), (h2, v2) in zip(_ENERGY_POINTS, _ENERGY_POINTS[1:]):
        if h1 <= hour <= h2:
            span = h2 - h1
            return v1 if span <= 0 else v1 + (v2 - v1) * (hour - h1) / span
    return 50.0


class Life:
    def __init__(self, profiles, cfg: dict[str, Any] | None = None):
        self.profiles = profiles
        self.cfg = dict(cfg or {})
        self.enabled = bool(self.cfg.get("enable", True)) and profiles is not None
        self.social_drain = float(self.cfg.get("social_drain_per_chat", 1.2) or 0)
        self.mood_half_life = float(self.cfg.get("mood_half_life_hours", 6) or 6)
        self.up_words = tuple(self.cfg.get("up_words") or _DEFAULT_UP)
        self.down_words = tuple(self.cfg.get("down_words") or _DEFAULT_DOWN)

    # ---- 基础读取 ----

    def _now(self, now: float | None) -> float:
        return time.time() if now is None else float(now)

    def _chats_today(self, now: float) -> int:
        key = "chat:" + time.strftime("%Y-%m-%d", time.localtime(now))
        got = self.profiles.get_life(key) if self.profiles else None
        return int(got[0]) if got else 0

    def _mood_offset(self, now: float) -> float:
        if not self.profiles:
            return 0.0
        got = self.profiles.get_life("mood")
        if not got:
            return 0.0
        value, ts = got
        half = max(0.5, self.mood_half_life)
        decay = 0.5 ** (max(0.0, now - ts) / (half * 3600.0))
        return _clamp(float(value) * decay, -1.0, 1.0)

    @staticmethod
    def phase_of(hour: int | None = None) -> str:
        h = datetime.datetime.now().hour if hour is None else int(hour)
        if 5 <= h < 8:
            return "清晨"
        if 8 <= h < 11:
            return "上午"
        if 11 <= h < 14:
            return "中午"
        if 14 <= h < 18:
            return "下午"
        if 18 <= h < 22:
            return "傍晚"
        if 22 <= h < 24:
            return "深夜"
        return "凌晨"

    @staticmethod
    def _mood_label(mood: float) -> str:
        if mood >= 0.45:
            return "挺开心"
        if mood >= 0.15:
            return "还不错"
        if mood > -0.15:
            return "平静"
        if mood > -0.45:
            return "有点闷"
        return "低落"

    def _familiarity(self, qq: str, now: float) -> float:
        rel = self.profiles.get_relationship(qq) if self.profiles and qq else None
        if not rel:
            return 0.0
        days = max(0.0, now - float(rel["last_ts"])) / 86400.0
        # 30 天半衰期：久不联系的人会慢慢变回“不太熟”。
        return float(rel["familiarity"]) * (0.5 ** (days / 30.0))

    def _familiar_label(self, value: float) -> str:
        if value >= 30:
            return "很熟"
        if value >= 12:
            return "比较熟"
        if value >= 3:
            return "见过几次"
        return "不熟"

    # ---- 对外 ----

    def snapshot(self, qq: str = "", now: float | None = None) -> dict:
        now = self._now(now)
        local = time.localtime(now)
        hour = local.tm_hour + local.tm_min / 60.0
        chats = self._chats_today(now)
        base = _energy_base(hour)
        energy = int(round(_clamp(base - min(30.0, chats * self.social_drain), 0, 100)))
        mood = _clamp(self._mood_offset(now) + (0.12 if 6 <= local.tm_hour < 12 else
                                                -0.18 if local.tm_hour >= 23 or local.tm_hour < 6 else 0.0),
                      -1.0, 1.0)
        return {
            "phase": self.phase_of(local.tm_hour),
            "hour": local.tm_hour,
            "energy": energy,
            "mood": round(mood, 2),
            "mood_label": self._mood_label(mood),
            "chats_today": chats,
            "familiarity": round(self._familiarity(str(qq), now), 1) if qq else 0.0,
            "familiar_label": self._familiar_label(self._familiarity(str(qq), now)) if qq else "",
            "tired": energy < 35,
            "sleepy": local.tm_hour >= 23 or local.tm_hour < 7 or energy < 25,
        }

    def touch(self, qq: str = "", text: str = "", now: float | None = None) -> None:
        """每收到一条真正要回的消息记一笔：聊天计数、熟悉度、心情。"""
        if not self.enabled or not self.profiles:
            return
        now = self._now(now)
        key = "chat:" + time.strftime("%Y-%m-%d", time.localtime(now))
        self.profiles.bump_life(key, 1.0, now)
        if qq:
            self.profiles.bump_relationship(qq, 1.0, now)
        low = (text or "").lower()
        if not low:
            return
        up = sum(low.count(w) for w in self.up_words)
        down = sum(low.count(w) for w in self.down_words)
        if up or down:
            delta = 0.12 * (up - down)
            self.profiles.set_life("mood", _clamp(self._mood_offset(now) + delta, -1.0, 1.0), now)

    # ---- 底座：心情给别的层用的接口 ----

    def mood_value(self, now: float | None = None) -> float:
        """当前心情 -1..1（和 snapshot 同一口径，含时段偏移）。"""
        if not self.enabled:
            return 0.0
        return float(self.snapshot(now=now)["mood"])

    def sensitivity(self, now: float | None = None) -> float:
        """心情对情绪的放大系数：心情差一点就着，心情好不太容易被惹。

        这是"心情是底座"的第一种用法 —— 它不改事件本身，改的是**这件事有多疼**。
        """
        m = self.mood_value(now)
        if m <= -0.3:
            return 1.2
        if m >= 0.3:
            return 0.85
        return 1.0

    def nudge_mood(self, delta: float, now: float | None = None) -> float:
        """心情是情绪的慢积分：攒着的情绪会沉成底色，再按半衰期自己退。

        第二种用法：单条消息不改心情（那太跳），但几十条下来，底色确实会挪。
        幅度由调用方给（见 emotion.mood_sink_ratio），这里只负责落库和夹紧。
        """
        if not self.enabled or not self.profiles or not delta:
            return self.mood_value(now)
        now = time.time() if now is None else float(now)
        cur = self._mood_offset(now)
        new = _clamp(cur + float(delta), -1.0, 1.0)
        self.profiles.set_life("mood", new, now)
        return new

    def prompt(self, qq: str = "", name: str = "", now: float | None = None) -> str:
        """给 system prompt 末尾的一句状态。空字符串表示不注入。

        **只说体感，不报数字和档位**：报了「精力 30/100」，模型就会去演这个数字
        （「我今天只有 30 的精力」），而不是自然地显得累。
        """
        if not self.enabled:
            return ""
        st = self.snapshot(qq, now)
        energy = ("精神还行" if st["energy"] >= 65
                  else "有点累" if st["energy"] >= 40 else "快没电了")
        bits = [f"现在是{st['phase']}，{energy}，心情{st['mood_label']}"]
        if st["sleepy"]:
            bits.append("有点困，句子短一点")
        elif st["tired"]:
            bits.append("有点累，别太闹")
        if name:
            bits.append(f"你跟 {name} {st['familiar_label']}")
        chats = int(st["chats_today"])
        if chats >= 30:
            bits.append("今天已经聊了一大堆")
        elif chats >= 10:
            bits.append("今天聊了不少")
        return (
            "（你现在的状态：" + "；".join(bits) + "。带一点进语气就行，"
            "别报数字、别把「精力」「心情」这些词念出来，也别拿状态当借口拒人。）"
        )

    def stats(self) -> dict:
        st = self.snapshot()
        rels = []
        if self.profiles:
            for qq, fam, last_ts in self.profiles.top_relationships(6):
                days = max(0.0, time.time() - last_ts) / 86400.0
                rels.append((qq, round(fam * (0.5 ** (days / 30.0)), 1)))
        st["relationships"] = rels
        return st
