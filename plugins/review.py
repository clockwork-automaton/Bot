"""插件：/复盘 —— 最近 24 小时学得怎么样（只有主人能看）。

为什么需要它：情绪、风格、语料、好感的数据都在库里，但 /状态 只看得到「此刻」。
没有这个面板，调参就是拍脑袋 —— 45 分钟半衰期是不是太短、跳过率是不是太高，
都得看一周的真实分布才知道。

config.json::

    "review": { "enable": true, "command": "/复盘" }
"""

import re
import time

from config import is_owner_actor

PLUGIN = {"name": "复盘", "enable": True, "interval": 0}

_CQ_RE = re.compile(r"\[CQ:[^\]]*\]")

_KIND_NAMES = {
    "praised": "被夸", "snapped": "被呛", "rushed": "被催", "ignored": "没人接",
    "fun": "聊到喜欢的", "done": "办成了", "failed": "办砸了", "teased": "被开玩笑",
}


def _safe(fn, *args) -> str:
    """任何一块坏了都不能让整个面板打不开 —— 复盘是看数据，不是关键路径。"""
    try:
        return fn(*args) or ""
    except Exception:
        return ""


def _cfg(ctx) -> dict:
    return (ctx.cfg.get("review") or {}) if isinstance(ctx.cfg, dict) else {}


def _owner(ctx) -> str:
    bridge = (ctx.cfg.get("cli_bridge") or {}) if isinstance(ctx.cfg, dict) else {}
    return str(bridge.get("owner_qq") or "")


def _emotion_block(bot, now: float) -> str:
    emo = getattr(bot, "emotion", None)
    if emo is None:
        return ""
    store = getattr(bot, "profiles", None)
    st = emo.stats()
    counts: dict[str, int] = {}
    if store is not None:
        for e in store.emotion_events(now - 86400, limit=200):
            kind = str(e.get("kind") or "")
            counts[kind] = counts.get(kind, 0) + 1
    detail = "、".join(f"{_KIND_NAMES.get(k, k)} {v} 次" for k, v in counts.items()) or "还没发生什么"
    return f"情绪：此刻「{st['label']}」｜近 24h：{detail}"


def _style_block(bot) -> str:
    style = getattr(bot, "style", None)
    if style is None:
        return ""
    rows = style.stats().get("rows") or []
    if not rows:
        return "风格：样本还不够（攒够 8 次才敢下结论）"
    top = "、".join(f"{r['feature']} {r['hits']:g}/{r['total']:g}" for r in rows[:5])
    note = style.stats().get("note") or ""
    line = f"风格：{top}"
    if note:
        line += "\n  " + note.strip("（）")
    return line


def _voice_block(bot, now: float) -> str:
    voice = getattr(bot, "voice", None)
    store = getattr(bot, "profiles", None)
    if voice is None or store is None:
        return ""
    try:
        total = voice.stats().get("count", 0)
        new = store.voice_new_since(now - 86400)
        return f"语料：{total} 条（近 24h +{new}）"
    except Exception:
        return ""


def _affinity_block(bot) -> str:
    aff = getattr(bot, "affinity", None)
    store = getattr(bot, "profiles", None)
    if aff is None or store is None:
        return ""
    try:
        high = store.top_affinity(3)
        low = store.top_affinity(3, ascending=True)
    except Exception:
        return ""
    parts = []
    if high:
        parts.append("最高 " + "、".join(f"{qq} {s:g}" for qq, s in high))
    # 人少的时候同一个人会同时是最高和最低 —— 那不是「最低」，只是唯一。
    top_ids = {qq for qq, _ in high}
    low = [(qq, s) for qq, s in low if qq not in top_ids]
    if low and low[0][1] < 55:
        parts.append("最低 " + "、".join(f"{qq} {s:g}" for qq, s in low))
    return "好感：" + "｜".join(parts) if parts else ""


def _behaviour_block(bot) -> str:
    store = getattr(bot, "profiles", None)
    if store is None:
        return ""
    try:
        skip = int((store.get_life("stat:skip_lite") or (0, 0))[0])
        delay = int((store.get_life("stat:delay") or (0, 0))[0])
    except Exception:
        return ""
    return f"行为：闲聊跳过 {skip} 次、回复拖慢 {delay} 次"


def _evolve_block(bot) -> str:
    ev = getattr(bot, "evolve", None)
    if ev is None:
        return ""
    try:
        note = ev.current()
        lines = len([x for x in note.splitlines() if x.strip()])
        return f"进化：笔记 {lines} 行，历史 {len(ev.versions())} 版（/进化 看全文）"
    except Exception:
        return ""


async def on_message(ctx, event):
    cfg = _cfg(ctx)
    if cfg.get("enable", True) is False:
        return None
    cmd = str(cfg.get("command") or "/复盘").strip()
    raw = _CQ_RE.sub(" ", str(event.get("raw_message") or "")).strip()
    if not cmd or not raw.startswith(cmd):
        return None

    owner = _owner(ctx)
    if owner and not is_owner_actor(ctx.cfg, event, owner):
        await ctx.reply("这个只有主人能看。", event)
        return True

    bot = ctx.bot
    now = time.time()
    blocks = [
        line for line in (
            _safe(_emotion_block, bot, now),
            _safe(_style_block, bot),
            _safe(_voice_block, bot, now),
            _safe(_affinity_block, bot),
            _safe(_behaviour_block, bot),
            _safe(_evolve_block, bot),
        ) if line
    ]

    if not blocks:
        await ctx.reply("还没什么可复盘的（情绪/风格/语料都没开）。", event)
        return True
    await ctx.reply("复盘（近 24 小时）\n" + "\n".join(blocks), event)
    return True
