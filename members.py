#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""members.py — 群友持仓账本：持仓、成交、已实现盈亏、长期备注。

定位：`profiles.py` 已经记「他说过什么」和人物画像；这里只记**能算账的结构化数据**。
两者互补，不重复：

  - facts / persona：叙事（他在群里聊什么、说话风格）
  - member_positions / member_trades / member_notes：数字（持仓、成本、盈亏、偏好）

盈亏口径：**移动加权平均成本**。买入更新平均成本；卖出按「(卖价 - 平均成本) × 股数」
累进已实现盈亏，剩余持仓成本不变。浮盈需要现价，这里不算 —— 交给行情工具。
"""

from __future__ import annotations

import time
from typing import Any


class MemberError(ValueError):
    """参数/账目错误，调用方直接把 message 给模型。"""


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}¥{abs(value):,.0f}"


def _num(value: float) -> str:
    return str(int(value)) if abs(value - round(value)) < 1e-9 else f"{value:g}"


class MemberBook:
    def __init__(self, store, cfg: dict[str, Any] | None = None):
        self.store = store
        self.cfg = dict(cfg or {})
        self.enabled = store is not None and bool(self.cfg.get("enable", True))
        self.max_positions = int(self.cfg.get("max_positions", 50) or 50)
        self.brief_chars = int(self.cfg.get("brief_chars", 400) or 400)

    # ---- 解析「说的是谁」 ----

    @staticmethod
    def _is_qq(text: str) -> bool:
        return str(text or "").isdigit() and 5 <= len(str(text)) <= 12

    def resolve(self, session: str, who: str, requester: str) -> tuple[str, str]:
        """who → QQ。空/我/自己=当前发言人；名字走群成员索引。返回 (qq, 错误)。"""
        text = str(who or "").strip()
        if not text or text in ("我", "自己", "本人", "me"):
            return str(requester or ""), ("" if requester else "不知道当前是谁在问")
        if self._is_qq(text):
            return text, ""
        gid = str(session or "")[1:] if str(session or "").startswith("g") else ""
        if not gid:
            return "", "私聊里没法按名字找人，请直接给 QQ 号"
        rows = self.store.search_members(gid, text, 5)
        if not rows:
            return "", f"群里没找到「{text}」（索引里没有这个名字）"
        if len(rows) == 1:
            return str(rows[0]["uid"]), ""
        names = "、".join(f"{r['name']}({r['uid']})" for r in rows[:5])
        return "", f"「{text}」对上了好几个人：{names}；请用 QQ 号再确认"

    # ---- 写 ----

    def apply_trade(self, qq: str, code: str, name: str, side: str,
                    price: float, shares: float, note: str = "") -> dict:
        if not self.enabled:
            raise MemberError("群友数据库没开（config.json 的 members.enable）")
        qq = str(qq or "").strip()
        code = str(code or "").strip().upper()
        side = str(side or "").strip().lower()
        if not qq:
            raise MemberError("缺 qq")
        if not code:
            raise MemberError("缺股票代码")
        if side not in ("buy", "sell"):
            raise MemberError("side 只能是 buy 或 sell")
        try:
            price = float(price)
            shares = float(shares)
        except (TypeError, ValueError):
            raise MemberError("price / shares 必须是数字")
        if price <= 0 or shares <= 0:
            raise MemberError("price / shares 必须大于 0")

        pos = self.store.get_position(qq, code) or {
            "name": "", "shares": 0.0, "cost": 0.0, "realized": 0.0, "opened_ts": 0.0,
        }
        held = float(pos["shares"])
        avg = float(pos["cost"])
        realized = float(pos["realized"])
        opened = float(pos["opened_ts"]) or time.time()
        display = str(name or pos.get("name") or "").strip()

        if side == "buy":
            if held <= 0:
                active = sum(1 for p in self.store.positions(qq) if p["shares"] > 1e-9)
                if active >= self.max_positions:
                    raise MemberError(f"持仓数量到上限（{self.max_positions} 只），先清掉一些再记")
            new_shares = held + shares
            new_avg = (held * avg + shares * price) / new_shares
            new_realized = realized
        else:
            if held <= 0:
                raise MemberError(f"没有 {code} 的持仓，卖不了")
            if shares > held + 1e-9:
                raise MemberError(f"卖出 {_num(shares)} 股超过持仓 {_num(held)} 股")
            new_shares = held - shares
            new_avg = avg if new_shares > 1e-9 else 0.0
            new_realized = realized + (price - avg) * shares

        self.store.save_position(qq, code, display, new_shares, new_avg, new_realized, opened)
        self.store.add_trade(qq, code, display, side, price, shares, note)
        return {
            "qq": qq, "code": code, "name": display, "side": side,
            "shares": new_shares, "cost": new_avg, "realized": new_realized,
            "delta_realized": new_realized - realized,
        }

    def set_position(self, qq: str, code: str, name: str, shares: float, cost: float) -> dict:
        if not self.enabled:
            raise MemberError("群友数据库没开（config.json 的 members.enable）")
        code = str(code or "").strip().upper()
        if not code:
            raise MemberError("缺股票代码")
        try:
            shares = float(shares)
            cost = float(cost)
        except (TypeError, ValueError):
            raise MemberError("shares / cost 必须是数字")
        if shares < 0 or cost < 0:
            raise MemberError("shares / cost 不能为负")
        pos = self.store.get_position(qq, code) or {"realized": 0.0, "opened_ts": 0.0}
        display = str(name or pos.get("name") or "").strip()
        self.store.save_position(qq, code, display, shares, cost,
                                 float(pos["realized"]), float(pos["opened_ts"]) or time.time())
        return self.store.get_position(qq, code) or {}

    def set_note(self, qq: str, key: str, value: str) -> None:
        if not self.enabled:
            raise MemberError("群友数据库没开（config.json 的 members.enable）")
        key = str(key or "").strip()
        if not key:
            raise MemberError("缺备注名（比如 风格/资金/禁忌）")
        self.store.set_member_note(qq, key, str(value or "").strip())

    # ---- 读 ----

    def portfolio(self, qq: str) -> dict:
        all_pos = self.store.positions(qq)
        active = [p for p in all_pos if p["shares"] > 1e-9]
        total_cost = sum(p["shares"] * p["cost"] for p in active)
        realized = sum(p["realized"] for p in all_pos)
        return {
            "qq": str(qq),
            "positions": active,
            "total_cost": total_cost,
            "realized": realized,
            "notes": self.store.member_notes(qq)[:10],
            "trades": self.store.recent_trades(qq, 5),
        }

    def format(self, book: dict) -> str:
        """给模型/本人看的紧凑账单。"""
        poss = book.get("positions") or []
        lines = [
            f"持仓 {len(poss)} 只，总成本 {_money(book.get('total_cost') or 0)}，"
            f"已实现盈亏 {_money(book.get('realized') or 0)}"
        ]
        for p in poss[:20]:
            lines.append(
                f"- {p['code']} {p['name'] or ''} {_num(p['shares'])} 股 @{p['cost']:.2f}"
                f"（成本 {_money(p['shares'] * p['cost'])}）"
            )
        if not poss:
            lines.append("- 暂无持仓")
        notes = book.get("notes") or []
        if notes:
            lines.append("备注：" + "；".join(f"{k}={v}" for k, v in notes[:8]))
        trades = book.get("trades") or []
        if trades:
            last = trades[0]
            side = "买" if last["side"] == "buy" else "卖"
            lines.append(
                f"最近成交：{last['code']} {side} {_num(last['shares'])}股 @{last['price']:.2f}"
            )
        return "\n".join(lines)

    def brief(self, qq: str) -> str:
        """塞进 system 的一句话记忆；没有数据返回空串。"""
        if not self.enabled or not qq:
            return ""
        book = self.portfolio(qq)
        poss = book.get("positions") or []
        notes = book.get("notes") or []
        if not poss and not notes:
            return ""
        bits: list[str] = []
        if poss:
            bits.append(f"持仓 {len(poss)} 只、总成本 {_money(book['total_cost'])}")
            top = sorted(poss, key=lambda p: p["shares"] * p["cost"], reverse=True)[:2]
            bits.append("重仓 " + "、".join(
                f"{p['code']}{(' ' + p['name']) if p['name'] else ''} "
                f"{_num(p['shares'])}股@{p['cost']:.2f}" for p in top
            ))
        if abs(book.get("realized") or 0) > 0.5:
            bits.append(f"已实现 {_money(book['realized'])}")
        if notes:
            bits.append("备注 " + "、".join(f"{k}={v}" for k, v in notes[:4]))
        body = "；".join(bits)
        if len(body) > self.brief_chars:
            body = body[: self.brief_chars - 1] + "…"
        return (
            f"【你记得这位群友的持仓】{body}。\n"
            "（这是他的隐私：别主动在群里报数字，只有他本人问起或他让你分析时再用。）"
        )
