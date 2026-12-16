"""插件：群友持仓账本。

给模型四个工具，把「他说过的持仓/交易」变成能算账的结构化记忆：

  - member_portfolio  看自己（主人可看别人）的持仓、已实现盈亏、备注、最近成交
  - member_trade_add  记一笔本人报的买入/卖出（移动加权平均成本）
  - member_position_set  纠正/导入持仓（本人或主人）
  - member_note_set   记长期信息（风格/资金/禁忌/目标）

隐私：默认只能读写**当前发言人自己**的账；主人可以指定 QQ 或群名片查别人。
群里不要把别人的持仓数字念出来 —— system 里注入的 brief 也写了这句。
"""

from __future__ import annotations

import config

PLUGIN = {"name": "群友账本", "enable": True, "interval": 0}

TOOLS = [
    {
        "name": "member_portfolio",
        "desc": "看**群友本人**在聊天里报过的持仓、总成本、已实现盈亏、备注和最近成交"
                "（注意：这不是机器人自己的模拟仓！查机器人自己的持仓/模拟仓/盈亏必须用 simtrade）。"
                "省略 who=当前发言人自己；只有主人能看别人。只在群友问「我持仓怎么样/我还亏多少」时用。",
        "brief": "看群友自己的持仓账本（不是机器人的模拟仓）",
        "args": {"who": "QQ 号或群名片，省略=当前发言人"},
        "required": [],
        "sync": True,
        "timeout": 10,
    },
    {
        "name": "member_trade_add",
        "desc": "记一笔群友自己报的成交（买入/卖出）。有人说「我买了/我卖了 XX，多少股多少钱」时调用；"
                "缺价格或股数就问，别替他编。会按移动加权平均成本更新持仓和已实现盈亏。",
        "brief": "记一笔成交",
        "args": {
            "code": "股票代码，如 300209",
            "side": "buy 或 sell",
            "price": "成交价",
            "shares": "股数",
            "name": "股票名称（可选）",
            "note": "备注（可选）",
            "who": "给谁记，省略=当前发言人；只有主人能指定别人",
        },
        "required": ["code", "side", "price", "shares"],
        "sync": True,
        "timeout": 10,
    },
    {
        "name": "member_position_set",
        "desc": "直接设置/纠正某人的持仓（股数和平均成本），用于导入或改错账。"
                "省略 who=当前发言人；只有主人能改别人。",
        "brief": "设置/纠正持仓",
        "args": {
            "code": "股票代码",
            "shares": "持股数（0=清仓）",
            "cost": "每股平均成本",
            "name": "股票名称（可选）",
            "who": "给谁设，省略=当前发言人；只有主人能指定别人",
        },
        "required": ["code", "shares", "cost"],
        "sync": True,
        "timeout": 10,
    },
    {
        "name": "member_note_set",
        "desc": "记一条关于群友的长期信息，例如 风格=短线打板、资金=20万、禁忌=别提彩礼、目标=回本。"
                "省略 who=当前发言人；只有主人能写别人。",
        "brief": "记群友长期信息",
        "args": {
            "key": "短标签，如 风格/资金/禁忌/目标",
            "value": "内容",
            "who": "给谁记，省略=当前发言人；只有主人能指定别人",
        },
        "required": ["key", "value"],
        "sync": True,
        "timeout": 10,
    },
]


def _book(ctx):
    return getattr(ctx.bot, "members", None)


def _requester(ctx) -> str:
    return str(getattr(getattr(ctx, "tools", None), "current_uid", "") or "")


def _session(ctx) -> str:
    return str(getattr(getattr(ctx, "tools", None), "current_session", "") or "")


def _owner(ctx) -> str:
    cfg = ctx.cfg if isinstance(ctx.cfg, dict) else {}
    return str((cfg.get("cli_bridge") or {}).get("owner_qq") or "")


def _target(ctx, args):
    book = _book(ctx)
    if book is None:
        return "", "（群友账本没开：config.json 的 members.enable）"
    requester = _requester(ctx)
    if not requester:
        return "", "（这一轮不知道是谁在说话，先不记账）"
    target, err = book.resolve(_session(ctx), str((args or {}).get("who") or ""), requester)
    if err:
        return "", f"（{err}）"
    if target != requester and requester != _owner(ctx) and not config.is_owner_session(
        ctx.cfg, getattr(getattr(ctx, "tools", None), "current_session", ""),
        _owner(ctx), "member_book"
    ):
        return "", "（只能看/改自己的账；要看别人的得让主人来。）"
    return target, ""


async def _portfolio(ctx, args):
    target, err = _target(ctx, args)
    if err:
        return err
    book = _book(ctx).portfolio(target)
    return f"QQ {target}\n" + _book(ctx).format(book)


async def _trade(ctx, args):
    target, err = _target(ctx, args)
    if err:
        return err
    try:
        got = _book(ctx).apply_trade(
            target,
            str(args.get("code") or ""),
            str(args.get("name") or ""),
            str(args.get("side") or ""),
            args.get("price"),
            args.get("shares"),
            str(args.get("note") or ""),
        )
    except Exception as exc:
        return f"（没记上：{exc}）"
    pos = _book(ctx).store.get_position(target, got["code"]) or {}
    delta = got["delta_realized"]
    line = (
        f"已记录 {got['code']} {got['name'] or ''} {got['side']} "
        f"{args.get('shares')}股 @{args.get('price')}。"
        f"现持仓 {pos.get('shares', 0):g} 股 @{pos.get('cost', 0):.2f}"
    )
    if abs(delta) > 0.5:
        line += f"，本次已实现 {'+' if delta > 0 else ''}{delta:,.0f} 元"
    return line


async def _position(ctx, args):
    target, err = _target(ctx, args)
    if err:
        return err
    try:
        pos = _book(ctx).set_position(
            target,
            str(args.get("code") or ""),
            str(args.get("name") or ""),
            args.get("shares"),
            args.get("cost"),
        )
    except Exception as exc:
        return f"（没设上：{exc}）"
    return (
        f"已设置 {target} 的 {pos['code']} {pos['name'] or ''}："
        f"{pos['shares']:g} 股 @{pos['cost']:.2f}"
    )


async def _note(ctx, args):
    target, err = _target(ctx, args)
    if err:
        return err
    try:
        _book(ctx).set_note(target, str(args.get("key") or ""), str(args.get("value") or ""))
    except Exception as exc:
        return f"（没记上：{exc}）"
    return f"已记住 {target} 的 {args.get('key')}={args.get('value')}"


TOOL_HANDLERS = {
    "member_portfolio": _portfolio,
    "member_trade_add": _trade,
    "member_position_set": _position,
    "member_note_set": _note,
}
